"""Capture one material transition under the register's client and document locks."""

import hashlib
from dataclasses import dataclass, replace
from datetime import date
from uuid import UUID

from apps.cycles.fiscal_material import snapshot_rows, working_date
from apps.cycles.fiscal_period_inputs import refresh_periods
from apps.cycles.fiscal_records import FiscalDocumentReview
from apps.obligations.models import FiscalDocument, FiscalEffectiveChange


@dataclass(frozen=True, slots=True)
class MaterialCut:
    """Only the effective head and its retained inputs, never derived work."""

    revision: UUID | None
    state: str
    material: str
    day: date | None
    eligible: bool


def snapshot(document: FiscalDocument) -> MaterialCut:
    """Read the persisted projection, including artifacts linked without a head move."""
    row = (
        snapshot_rows(FiscalDocument.objects.filter(pk=document.pk))
        .annotate(day=working_date())
        .get()
    )
    return MaterialCut(
        row.current_revision_id,
        row.fiscal_state,
        row.review_material,
        row.day,
        row.current_revision_id is not None and row.role_verification != "divergent",
    )


def record_change(
    document: FiscalDocument, before: MaterialCut, reporting: UUID | None
) -> None:
    """Close the cut once, after any enclosing capture entry finished its writes."""
    after = snapshot(document)
    if before.material == after.material:
        return
    # The first head initializes the period but is not a transition from a
    # prior revision. A move can remove an input as well as introduce one.
    if before.revision is not None:
        _append(document, before, after, reporting)
    refresh_periods(
        document,
        {cut.day for cut in (before, after) if cut.eligible and cut.day is not None},
    )


def _decision_digest(review: FiscalDocumentReview, decision: str) -> str:
    value = f"{review.cycle_id}:{review.revision_id}:{review.input_digest}:{decision}"
    return hashlib.sha256(value.encode()).hexdigest()


def record_review_change(
    document: FiscalDocument,
    review: FiscalDocumentReview,
    previous: FiscalDocumentReview | None,
) -> None:
    """Append a changed decision without changing the material the review binds."""
    prior = ""
    if previous is not None and previous.input_digest == review.input_digest:
        prior = previous.decision
    if prior == review.decision:
        return
    current = snapshot(document)
    _append(
        document,
        replace(current, material=_decision_digest(review, prior)),
        replace(current, material=_decision_digest(review, review.decision)),
        review.revision_id,
        review,
    )
    if current.day is not None:
        refresh_periods(document, {current.day}, review_cycle=review.cycle_id)


def _append(
    document: FiscalDocument,
    before: MaterialCut,
    after: MaterialCut,
    reporting: UUID | None,
    review: FiscalDocumentReview | None = None,
) -> None:
    if review is not None:
        cause, revision = "review", reporting
    elif before.revision != after.revision:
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
        review=review,
        sequence=(last or 0) + 1,
        cause=cause,
        old_material=before.material,
        new_material=after.material,
        old_working_date=before.day,
        new_working_date=after.day,
    )
