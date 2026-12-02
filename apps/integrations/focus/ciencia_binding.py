"""Supply Focus's exact client authority and destination to a Ciencia batch."""

from __future__ import annotations

from hashlib import sha256
from typing import TYPE_CHECKING, cast

from django.utils import timezone

from apps.core.flags import tenant_row_has
from apps.cycles.effects.build import BuildError, FiscalBinding
from apps.integrations.authority import authority_for
from apps.integrations.models import ClientProviderLink, ProviderConnection
from apps.tenants.models import Tenant

if TYPE_CHECKING:
    from datetime import datetime
    from uuid import UUID

    from apps.cycles.effects.inputs import ProposalInput
    from apps.cycles.models import ServiceCycle


def bind(cycle: ServiceCycle, spec: ProposalInput, now: datetime) -> FiscalBinding:
    """Read after the R1 client fence; lock the exact connection and client link."""
    # PLATFORM_QUERY_OK: feature flags for the tenant of the authorized cycle.
    tenant = Tenant.objects.get(pk=cycle.tenant_id)
    candidate = ClientProviderLink.objects.filter(
        pk=cast("UUID", spec.provider_link_id), client_id=cycle.client_id
    ).first()
    if candidate is None or not tenant_row_has(tenant, "document_capture"):
        code = "ciencia_binding_unavailable"
        raise BuildError(code)
    connection = ProviderConnection.objects.select_for_update(no_key=True).get(
        pk=candidate.connection_id
    )
    link = ClientProviderLink.objects.select_for_update(no_key=True).get(
        pk=candidate.pk
    )
    if (
        link.connection_id != connection.pk
        or connection.provider != "focus"
        or connection.status != "ativa"
        or link.status != "ativa"
        or link.disablement_state != "ativa"
        or "nfe_recebidas" not in link.streams
    ):
        code = "ciencia_binding_unavailable"
        raise BuildError(code)
    decision = authority_for(
        cycle.client, "FC-CIE", today=timezone.localdate(now), link=link
    )
    record = decision.record
    if not decision.usable or record is None or record.evidence_document is None:
        code = "ciencia_authority_missing"
        raise BuildError(code)
    evidence = record.evidence_document
    if (
        record.kind != "autorizacao_ciencia"
        or evidence.client_id != cycle.client_id
        or evidence.client_upload
        or evidence.portal_visible
    ):
        code = "ciencia_authority_evidence_invalid"
        raise BuildError(code)
    return FiscalBinding(
        environment=connection.environment,
        destination={
            "provider": "focus",
            "account_id": str(connection.pk),
            "operation": "FC-CIE",
        },
        authority={
            "id": str(record.pk),
            "version": record.version,
            "evidence_document_id": str(evidence.pk),
        },
        payload={
            "event_type": "ciencia",
            "environment": connection.environment,
            "maximum_cost_microbrl": 0,
            "conclusive_manifestation_annex_ii": (
                record.conclusive_manifestation_annex_ii
            ),
            "conclusive_manifestation_note": record.conclusive_manifestation_note,
            "binding": {
                "link_id": str(link.pk),
                "version": link.version,
                "connection_id": str(connection.pk),
                "connection_version": connection.version,
                "company_ref": link.provider_company_ref,
                "credential_generation": link.credential_generation,
                "disable_epoch": link.disable_epoch,
                "credential_ref_hash": sha256(
                    connection.secret_ref.encode()
                ).hexdigest(),
            },
        },
    )
