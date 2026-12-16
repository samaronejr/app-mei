"""Recompute a private period cut inside the client-fenced fiscal transaction."""

from __future__ import annotations

from typing import TYPE_CHECKING
from uuid import UUID

from django.contrib.postgres.expressions import ArraySubquery
from django.db.models import OuterRef, Q
from django.db.models.functions import JSONArray

from apps.cycles.evidence import RequestInternal, RequestPurpose
from apps.cycles.fiscal_scope import period_reviews
from apps.cycles.records import CycleState, ServiceCycle
from apps.cycles.services.cycle import OPEN_STATES
from apps.cycles.services.requests import advance_period_request
from apps.obligations.models import RevisionArtifact

if TYPE_CHECKING:
    from datetime import date

    from apps.obligations.models import FiscalDocument


def _local(cycle: ServiceCycle) -> dict[str, object]:
    links = (
        RevisionArtifact.objects.filter(
            revision_id=OuterRef("current_revision_id"),
            document__purged_at__isnull=True,
        )
        .values(pair=JSONArray("role", "document__sha256"))
        .distinct()
        .order_by("pair")
    )
    rows = period_reviews(cycle).annotate(retained=ArraySubquery(links))
    return {
        str(row.pk): {
            "revision": str(row.current_revision_id),
            "semantic_digest": row.current_revision.semantic_digest,
            "material": row.review_material,
            "state": row.fiscal_state,
            "attribution": row.role_verification,
            "client_role": row.client_role,
            "artifacts": row.retained,
            "decision": row.current_decision,
        }
        for row in rows
        if row.current_revision is not None
    }


def _shared(cycle: ServiceCycle, source: str) -> dict[str, object]:
    """Validate the source reference before projecting any accepted shared facts."""
    try:
        source_id = UUID(source)
    except ValueError:
        return {}
    designated = ServiceCycle.objects.filter(
        pk=source_id,
        tenant_id=cycle.tenant_id,
        client_id=cycle.client_id,
        period_start=cycle.period_start,
        state__in=OPEN_STATES,
    ).first()
    if designated is None:
        return {}
    accepted = period_reviews(designated).filter(
        Q(client_role="prestador") | Q(client_role="tomador", iss_withheld_flag=True),
        fiscal_state="autorizada",
        current_decision="aceito",
        competence__range=(cycle.period_start, cycle.period_end),
    )
    return {
        str(row.pk): {
            "cycle": str(designated.pk),
            "revision": str(row.current_revision_id),
            "material": row.review_material,
            "decision": row.current_decision,
        }
        for row in accepted
    }


def refresh_periods(
    document: FiscalDocument,
    days: set[date],
    *,
    review_cycle: UUID | None = None,
) -> None:
    """Visit both sides of a move once, or only consumers of this decision."""
    if not days:
        return
    periods = Q()
    for day in sorted(days):
        periods |= Q(period_start__lte=day, period_end__gte=day)
    cycles = ServiceCycle.objects.filter(
        periods, tenant_id=document.tenant_id, client_id=document.client_id
    ).exclude(state=CycleState.CANCELLED)
    companions = RequestInternal.objects.filter(
        client_id=document.client_id,
        request__purpose=RequestPurpose.PERIOD_FISCAL_DOCUMENTS,
    )
    if review_cycle is not None:
        peers = companions.filter(period_checkpoint__source_cycle=str(review_cycle))
        cycles = cycles.filter(
            Q(pk=review_cycle) | Q(pk__in=peers.values("request__cycle_id"))
        )
    for cycle in cycles.select_for_update().order_by("pk"):
        previous = (
            companions.filter(request__cycle=cycle)
            .values_list("period_checkpoint", flat=True)
            .first()
        )
        source = previous.get("source_cycle") if isinstance(previous, dict) else None
        checkpoint: dict[str, object] = {"local": _local(cycle), "shared": {}}
        if isinstance(source, str):
            checkpoint["source_cycle"] = source
            checkpoint["shared"] = _shared(cycle, source)
        advance_period_request(cycle, checkpoint)
