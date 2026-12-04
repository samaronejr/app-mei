"""Verified private recovery identity, beside the minimized independent journal."""

from __future__ import annotations

import hashlib
import json
from datetime import date
from typing import TYPE_CHECKING, Any

from apps.clients.models import ClientCompany
from apps.core.tenancy import tenant_context
from apps.cycles.effects.build import NFE_KEY_LENGTH
from apps.cycles.effects.manifest import canonicalize
from apps.integrations import provider_journal
from apps.integrations.call_models import ProviderCall
from apps.integrations.ciencia_models import CienciaRecord
from apps.integrations.focus.adapter import request_digest
from apps.integrations.focus.capture_wire import digest
from apps.integrations.focus.ciencia_binding import registration_request
from apps.integrations.journal_schema import JournalError

if TYPE_CHECKING:
    from apps.integrations.call_dispatch import Dispatch
    from apps.integrations.journal_schema import JournalRecord


def object_path(receipt: JournalRecord) -> str:
    """Bind the private recovery object's path to its exact start receipt."""
    return (
        f"provider-recovery/ciencia/{receipt.tenant_id}/"
        f"{receipt.call_id}-{receipt.attempt_id}.json"
    )


def _prepare(receipt: JournalRecord) -> CienciaRecord:
    """Freeze the winning dispatch's approved target before any external I/O."""
    with tenant_context(receipt.tenant_id):
        ClientCompany.objects.select_for_update(no_key=True).get(pk=receipt.client_id)
        if receipt.operation == "FC-CIE-R":
            return CienciaRecord.objects.select_related("call").get(
                client_id=receipt.client_id, read_call_id=receipt.call_id
            )
        call = ProviderCall.objects.select_related(
            "proposal__cycle__engagement", "fiscal_revision__document"
        ).get(pk=receipt.call_id, client_id=receipt.client_id, operation="FC-CIE")
        proposal, revision = call.proposal, call.fiscal_revision
        if proposal is None or revision is None:
            raise JournalError
        frozen = json.loads(bytes(proposal.manifest_bytes))
        details = next(
            row
            for row in frozen["payload"]["document_details"]
            if row["chave"] == revision.document.document_key
        )
        cycle = proposal.cycle
        if cycle.engagement.responsible_id is None:
            raise JournalError
        record, _created = CienciaRecord.objects.get_or_create(
            tenant_id=receipt.tenant_id,
            client_id=receipt.client_id,
            environment=receipt.environment,
            document_key=revision.document.document_key,
            defaults={
                "call": call,
                "proposal_ref": proposal.pk,
                "cycle_ref": cycle.pk,
                "fiscal_revision_ref": revision.pk,
                "engagement_ref": cycle.engagement_id,
                "owner_id": cycle.engagement.responsible_id,
                "issued_on": date.fromisoformat(details["date"]),
                "authorized_on": (
                    date.fromisoformat(details["authorized_on"])
                    if details["authorized_on"]
                    else None
                ),
                "annex_ii": frozen["payload"]["conclusive_manifestation_annex_ii"],
            },
        )
        if record.call_id != receipt.call_id:
            raise JournalError
        record.call = call
        return record


def _payload(record: CienciaRecord, receipt: JournalRecord) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "tenant_id": str(receipt.tenant_id),
        "client_id": str(receipt.client_id),
        "environment": record.environment,
        "chave": record.document_key,
        "issued_on": record.issued_on.isoformat(),
        "authorized_on": (
            record.authorized_on.isoformat() if record.authorized_on else None
        ),
        "date_basis": "authorization_date" if record.authorized_on else "issue_date",
        "annex_ii": record.annex_ii,
        "owner_ref": str(record.owner_id),
        "engagement_ref": str(record.engagement_ref),
        "proposal_ref": str(record.proposal_ref),
        "cycle_ref": str(record.cycle_ref),
        "fiscal_revision_ref": str(record.fiscal_revision_ref),
        "registration_call_id": str(record.call_id),
        "record_id": str(record.pk),
        "read_sequence": record.read_sequence,
        "call_id": str(receipt.call_id),
        "attempt_id": str(receipt.attempt_id),
        "link_id": str(receipt.link_id),
        "operation": receipt.operation,
        "request_key": receipt.request_key,
        "request_digest": receipt.request_digest,
        "business_effect_key": receipt.business_effect_key,
    }


def _validate_target(data: dict[str, Any], receipt: JournalRecord) -> None:
    """Bind the protected key to the exact journaled request and permanent effect."""
    if (
        not isinstance(data["chave"], str)
        or len(data["chave"]) != NFE_KEY_LENGTH
        or not data["chave"].isascii()
        or not data["chave"].isalnum()
    ):
        raise JournalError
    effect = hashlib.sha256(
        canonicalize(
            [
                str(receipt.tenant_id),
                str(receipt.client_id),
                receipt.environment,
                "ciencia",
                data["chave"],
            ]
        )
    ).hexdigest()
    if receipt.operation == "FC-CIE":
        if (
            data["registration_call_id"] != str(receipt.call_id)
            or receipt.request_digest
            != request_digest(registration_request(data["chave"]))
            or receipt.business_effect_key != effect
        ):
            raise JournalError
    elif (
        data["read_sequence"] < 1
        or receipt.business_effect_key
        != digest(effect, "readback", str(data["read_sequence"]))
        or receipt.request_key
        != digest(data["registration_call_id"], "readback", str(data["read_sequence"]))
    ):
        raise JournalError


def before_io(dispatch: Dispatch) -> None:
    """Write and read-verify identity before begin_io can issue a wire permit."""
    record = _prepare(dispatch.receipt)
    data = _payload(record, dispatch.receipt)
    _validate_target(data, dispatch.receipt)
    raw = json.dumps(data, sort_keys=True).encode()
    provider_journal.save_protected(object_path(dispatch.receipt), raw)
