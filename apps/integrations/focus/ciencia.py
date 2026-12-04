"""Run only exact approved Ciencia writes; ambiguity is reconciled by GET only."""

from __future__ import annotations

from typing import TYPE_CHECKING

from apps.clients.models import ClientCompany
from apps.core.tenancy import tenant_context
from apps.integrations.call_models import CallState, ProviderCall
from apps.integrations.ciencia_models import CienciaRecord
from apps.integrations.focus.adapter import request_digest
from apps.integrations.focus.capture_wire import digest
from apps.obligations.fiscal_dates import conclusive_deadline

if TYPE_CHECKING:
    from uuid import UUID

    from apps.integrations.transport_types import ProviderRequest

__all__ = [
    "conclusive_deadline",
]


def _load(tenant_id: UUID, call_id: UUID) -> ProviderCall:
    with tenant_context(tenant_id):
        return (
            ProviderCall.objects.select_related(
                "link__connection", "client", "fiscal_revision__document"
            )
            .filter(operation="FC-CIE")
            .get(pk=call_id)
        )


def _read_call(call: ProviderCall, request: ProviderRequest) -> ProviderCall:
    """Reuse a confirmed read; unsuccessful GETs never permit a POST retry."""
    with tenant_context(call.tenant_id):
        ClientCompany.objects.select_for_update(no_key=True).get(pk=call.client_id)
        record = (
            CienciaRecord.objects.select_for_update(of=("self",))
            .select_related("read_call")
            .get(call=call)
        )
        latest = record.read_call
        if latest is not None and latest.state not in {
            CallState.FAILED,
            CallState.DENIED,
            CallState.UNCERTAIN,
            CallState.CANCELLED,
        }:
            return latest
        ordinal = record.read_sequence + 1
        read = ProviderCall.objects.create(
            tenant_id=call.tenant_id,
            client_id=call.client_id,
            link=call.link,
            proposal_id=call.proposal_id,
            fiscal_revision_id=call.fiscal_revision_id,
            operation="FC-CIE-R",
            operation_revision="v1",
            operation_class="read",
            provider="focus",
            environment=call.environment,
            request_key=digest(str(call.pk), "readback", str(ordinal)),
            business_effect_key=digest(
                call.business_effect_key, "readback", str(ordinal)
            ),
            request_digest=request_digest(request),
            billing_class="incluido_no_plano",
            connection_version=call.link.connection.version,
            link_version=call.link.version,
            credential_generation=call.link.credential_generation,
        )
        record.read_call = read
        record.read_sequence = ordinal
        record.save(update_fields=["read_call", "read_sequence"])
        return read
