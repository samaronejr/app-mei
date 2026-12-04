"""Keep R1's authority-first lock order before provider control and call locks."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, cast

from django.utils import timezone

from apps.cycles.models import ActionExecution
from apps.cycles.services.approvals import revalidate
from apps.integrations.authority import authority_for
from apps.integrations.budget import BudgetPolicy
from apps.integrations.budget_settlement import release
from apps.integrations.call_contracts import Operation, register_operation
from apps.integrations.call_models import CallState, ProviderCall, ProviderEffectBarrier
from apps.integrations.ciencia_models import CienciaRecord
from apps.integrations.focus.adapter import request_digest
from apps.integrations.focus.capture_wire import digest
from apps.integrations.focus.ciencia_recovery import before_io, recover
from apps.integrations.transport_types import ProviderRequest
from apps.obligations.fiscal_dates import CienciaDates

if TYPE_CHECKING:
    from datetime import datetime

    from apps.obligations.models import FiscalRevision


def _admission_end(revision: FiscalRevision) -> datetime:
    # No guard: R1's rebuild behind the lock refuses an undatable key on this same
    # locked document, so `from_document` cannot return None here (22-07 answer 5).
    dates = cast("CienciaDates", CienciaDates.from_document(revision.document))
    return dates.admission_end


def decision_lock(call: ProviderCall) -> bool:
    """Hold R1 decision locks through reservation, claim, or dispatch-start commit.

    The protocol calls this before tenant/connection/link/call locks, inside its
    short transaction. Reversing those orders would deadlock with human approval.
    Invalidations commit before the protocol returns a refusal, without a socket.
    """
    if call.proposal_id is None:
        return False
    if (
        call.state in {CallState.CLAIMED, CallState.STARTED}
        and call.dispatch_started_at is not None
    ):
        # claim() can only quarantine this already-started lease, never send again.
        return True
    result = revalidate(None, call.proposal_id)
    revision = call.fiscal_revision
    if (
        result.executable
        and revision is not None
        and timezone.now() < _admission_end(revision)
    ):
        return True
    current = ProviderCall.objects.select_for_update().get(pk=call.pk)
    if current.dispatch_started_at is None and current.attempts == 0:
        release(current)
        current.state = CallState.CANCELLED
        current.version += 1
        current.save(update_fields=["state", "version"])
    call.state = current.state
    return False


def _referents(call: ProviderCall) -> bool:
    proposal, revision = call.proposal, call.fiscal_revision
    if proposal is None or revision is None:
        return False
    frozen = json.loads(bytes(proposal.manifest_bytes))
    binding = frozen["payload"]["binding"]
    return (
        call.client_id == proposal.client_id == revision.client_id
        and call.environment == frozen["payload"]["environment"]
        and call.environment == call.link.connection.environment
        and str(call.link_id) == binding["link_id"]
        and str(call.link.connection_id) == binding["connection_id"]
        and call.link.provider_company_ref == binding["company_ref"]
        and any(
            row["fiscal_revision_id"] == str(revision.pk)
            and row["semantic_digest"] == revision.semantic_digest
            and row["chave"] == revision.document.document_key
            and row["environment"] == call.environment
            for row in frozen["documents"]
        )
        and ActionExecution.objects.filter(
            proposal=proposal, digest=proposal.digest
        ).exists()
    )


def write_authority(call: ProviderCall) -> bool:
    """Repeat exact referents and live authority after the R1 decision fence."""
    revision = call.fiscal_revision
    return (
        _referents(call)
        and revision is not None
        and revision.document.current_revision_id == revision.pk
        and timezone.now() < _admission_end(revision)
        and authority_for(call.client, "FC-CIE", link=call.link).usable
    )


def read_authority(call: ProviderCall) -> bool:
    """Permit only a GET of the exact historical target of a started write."""
    record = (
        CienciaRecord.objects.select_related("call")
        .filter(
            read_call=call,
            client_id=call.client_id,
            environment=call.environment,
        )
        .first()
    )
    if record is None:
        return False
    original = record.call
    return (
        original.operation == "FC-CIE"
        and original.dispatch_started_at is not None
        and original.link_id == call.link_id
        and original.environment == call.environment == call.link.connection.environment
        and call.request_digest
        == request_digest(
            ProviderRequest(
                subject=record.document_key,
                query=(("cnpj", call.client.cnpj), ("completa", "1")),
            )
        )
        and call.request_key
        == digest(str(original.pk), "readback", str(record.read_sequence))
        and call.business_effect_key
        == digest(original.business_effect_key, "readback", str(record.read_sequence))
        and ProviderEffectBarrier.objects.filter(
            client_id=call.client_id,
            call=original,
            business_effect_key=original.business_effect_key,
        ).exists()
    )


def register() -> None:
    """Register one irreversible write and its separately journaled state read."""
    register_operation(
        Operation(
            "FC-CIE",
            "focus",
            "v1",
            "registration",
            "document_capture",
            "incluido_no_plano",
            BudgetPolicy(write_authority),
            decision_lock=decision_lock,
            before_io=before_io,
            recover=recover,
        )
    )
    register_operation(
        Operation(
            "FC-CIE-R",
            "focus",
            "v1",
            "read",
            "document_capture",
            "incluido_no_plano",
            BudgetPolicy(read_authority),
            before_io=before_io,
            recover=recover,
        )
    )
