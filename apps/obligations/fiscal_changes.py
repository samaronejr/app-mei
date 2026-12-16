"""Capture one material transition under the register's client and document locks."""

from dataclasses import dataclass
from datetime import date
from uuid import UUID

from apps.cycles.fiscal_material import snapshot_rows, working_date
from apps.obligations.models import FiscalDocument, FiscalEffectiveChange


@dataclass(frozen=True, slots=True)
class MaterialCut:
    """Only the effective head and its retained inputs, never derived work."""

    revision: UUID | None
    state: str
    material: str
    day: date | None


def snapshot(document: FiscalDocument) -> MaterialCut:
    """Read the persisted projection, including artifacts linked without a head move."""
    row = (
        snapshot_rows(FiscalDocument.objects.filter(pk=document.pk))
        .annotate(day=working_date())
        .get()
    )
    return MaterialCut(
        row.current_revision_id, row.fiscal_state, row.review_material, row.day
    )


def record_change(
    document: FiscalDocument, before: MaterialCut, reporting: UUID | None
) -> None:
    """Close the cut once, after any enclosing capture entry finished its writes."""
    # The first head establishes the baseline. The empty projection created by
    # get_or_create was never a prior fiscal revision or a reviewed input.
    if before.revision is None:
        return
    after = snapshot(document)
    if before.material == after.material:
        return
    if before.revision != after.revision:
        cause, revision = "head", after.revision
    elif before.state != after.state:
        cause = "incident" if after.state == "incerta" else "terminal"
        revision = reporting
    else:
        cause, revision = "artifact", after.revision
    # The document is locked across both reads and this append. A repeated
    # transition is distinct; never look up an occurrence by its digest pair.
    last = (
        FiscalEffectiveChange.objects.filter(document=document)
        .order_by("-sequence")
        .values_list("sequence", flat=True)
        .first()
    )
    FiscalEffectiveChange.objects.create(
        tenant_id=document.tenant_id,
        client_id=document.client_id,
        document=document,
        revision_id=revision,
        sequence=(last or 0) + 1,
        cause=cause,
        old_material=before.material,
        new_material=after.material,
        old_working_date=before.day,
        new_working_date=after.day,
    )
