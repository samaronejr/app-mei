"""Bind a Ciencia batch to Focus's exact authority and destination; queue its calls."""

from __future__ import annotations

import json
from hashlib import sha256
from typing import TYPE_CHECKING, cast

from django.db.models import Exists, OuterRef
from django.utils import timezone

from apps.core.flags import tenant_row_has
from apps.cycles.effects.build import BuildError, FiscalBinding
from apps.cycles.effects.manifest import canonicalize
from apps.integrations.authority import authority_for
from apps.integrations.call_models import CallState, ProviderCall
from apps.integrations.ciencia_models import CienciaRecord
from apps.integrations.focus.adapter import request_digest
from apps.integrations.models import ClientProviderLink, ProviderConnection
from apps.integrations.transport_types import ProviderRequest
from apps.tenants.models import Tenant

if TYPE_CHECKING:
    from datetime import datetime
    from uuid import UUID

    from apps.cycles.effects.inputs import ProposalInput
    from apps.cycles.models import ActionProposal, ServiceCycle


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


def registration_request(chave: str) -> ProviderRequest:
    """Build the only manifestation body the closed FC-CIE route accepts."""
    return ProviderRequest(subject=chave, body=b'{"tipo":"ciencia"}')


def link_choices(
    cycle: ServiceCycle, now: datetime
) -> tuple[tuple[str, str, str], ...]:
    """Project eligible links; the locked bind repeats the admission checks."""
    # PLATFORM_QUERY_OK: feature flags for the tenant of the authorized cycle.
    tenant = Tenant.objects.get(pk=cycle.tenant_id)
    if not tenant_row_has(tenant, "document_capture"):
        return ()
    choices = []
    links = (
        ClientProviderLink.objects.filter(
            client_id=cycle.client_id,
            connection__provider="focus",
            connection__status="ativa",
            status="ativa",
            disablement_state="ativa",
            streams__contains=["nfe_recebidas"],
        )
        .select_related("connection")
        .order_by("pk")
    )
    for link in links:
        decision = authority_for(
            cycle.client, "FC-CIE", today=timezone.localdate(now), link=link
        )
        record = decision.record
        if (
            not decision.usable
            or record is None
            or record.kind != "autorizacao_ciencia"
            or (evidence := record.evidence_document) is None
            or evidence.client_id != cycle.client_id
            or evidence.portal_visible
            or evidence.client_upload
        ):
            continue
        environment = link.connection.environment
        label = f"Focus · {environment} · {link.provider_company_ref}"
        choices.append((str(link.pk), label, environment))
    return tuple(choices)


def queue_batch(proposal: ActionProposal) -> None:
    """Persist one unsent registration per approved key inside the R1 transaction."""
    frozen = json.loads(bytes(proposal.manifest_bytes))
    binding = frozen["payload"]["binding"]
    for document in frozen["documents"]:
        chave = document["chave"]
        effect_key = sha256(
            canonicalize(
                [
                    str(proposal.tenant_id),
                    str(proposal.client_id),
                    document["environment"],
                    "ciencia",
                    chave,
                ]
            )
        ).hexdigest()
        request_key = sha256(
            canonicalize([str(proposal.pk), proposal.revision, proposal.digest, chave])
        ).hexdigest()
        ProviderCall.objects.get_or_create(
            tenant_id=proposal.tenant_id,
            client_id=proposal.client_id,
            request_key=request_key,
            defaults={
                "link_id": binding["link_id"],
                "proposal": proposal,
                "fiscal_revision_id": document["fiscal_revision_id"],
                "operation": "FC-CIE",
                "operation_revision": "v1",
                "operation_class": "registration",
                "provider": "focus",
                "environment": document["environment"],
                "business_effect_key": effect_key,
                "request_digest": request_digest(registration_request(chave)),
                "state": CallState.QUEUED,
                "connection_version": binding["connection_version"],
                "link_version": binding["version"],
                "credential_generation": binding["credential_generation"],
                "billing_class": "incluido_no_plano",
            },
        )


def statuses(proposal: ActionProposal) -> dict[str, str]:
    """Read the exact writes and their attributable verification in one query."""
    # A definitive POST can open the duty before the confirming GET comes back.
    verified = CienciaRecord.objects.filter(
        call_id=OuterRef("pk"), verified_at__isnull=False
    )
    result: dict[str, str] = {}
    for chave, state, has_verified_read in (
        ProviderCall.objects.filter(proposal=proposal, operation="FC-CIE")
        .annotate(has_verified_read=Exists(verified))
        .values_list(
            "fiscal_revision__document__document_key", "state", "has_verified_read"
        )
    ):
        if has_verified_read:
            label = "Ciência registrada"
        elif state in {CallState.SUCCESS, CallState.RECONCILED}:
            label = "Aguardando confirmação por consulta"
        else:
            label = CallState(state).label
        result[chave] = label
    return result
