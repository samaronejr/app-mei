"""22-05 date basis: a verified authorization date versus the conservative issue date.

The module is resolved inside each test, not at collection, so a parent without the
date basis fails on this contract's assertion instead of an import error.
"""

from __future__ import annotations

import importlib
import importlib.util
from datetime import UTC, date, datetime
from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from types import ModuleType

DATES_MODULE = "apps.obligations.fiscal_dates"


def fiscal_dates() -> ModuleType:
    """The date-basis module this part delivers."""
    assert importlib.util.find_spec(DATES_MODULE) is not None, (
        "AXRM-022 22-05 must deliver the Ciencia date basis."
    )
    return importlib.import_module(DATES_MODULE)


@pytest.mark.parametrize(
    ("authorized_on", "expected"),
    [
        (date(2026, 5, 31), date(2026, 8, 29)),
        (date(2026, 6, 1), date(2026, 8, 30)),
        (date(2026, 9, 16), date(2026, 12, 15)),
        (date(2026, 11, 30), date(2027, 2, 28)),
        (date(2028, 2, 29), date(2028, 5, 29)),
    ],
)
def test_nt_2020_001_v160_uses_90_calendar_days_from_authorization(
    authorized_on: date, expected: date
) -> None:
    assert fiscal_dates().conclusive_deadline(authorized_on) == expected


def test_a_verified_authorization_controls_every_ciencia_date() -> None:
    dates = fiscal_dates().CienciaDates(date(2026, 9, 15), date(2026, 9, 16))
    assert dates.basis_date == date(2026, 9, 16)
    assert dates.deadline_basis == "authorization"
    assert dates.admission_deadline == date(2026, 9, 26)
    assert dates.admission_end == datetime(2026, 9, 27, 3, tzinfo=UTC)
    assert dates.general_deadline == date(2026, 12, 15)
    assert dates.deadline == date(2026, 12, 15)
    assert dates.deadline_rule == "general_90_days"


def test_without_authorization_the_earlier_issue_date_is_the_labelled_basis() -> None:
    dates = fiscal_dates().CienciaDates(date(2026, 9, 15))
    assert dates.basis_date == date(2026, 9, 15)
    assert dates.deadline_basis == "issue_date"
    assert dates.admission_deadline == date(2026, 9, 25)
    assert dates.admission_end == datetime(2026, 9, 26, 3, tzinfo=UTC)
    assert dates.general_deadline == date(2026, 12, 14)


def test_annex_ii_uses_the_shortest_possible_deadline() -> None:
    dates = fiscal_dates().CienciaDates(
        date(2026, 9, 15), date(2026, 9, 16), annex_ii=True
    )
    assert dates.deadline == date(2026, 9, 26)
    assert dates.general_deadline == date(2026, 12, 15)
    assert dates.deadline_rule == "annex_ii_minimum"


def _document(issued: date | None, provenance: object) -> object:
    from apps.obligations.models import FiscalDocument, FiscalRevision  # noqa: PLC0415

    return FiscalDocument(
        issue_date=issued, current_revision=FiscalRevision(provenance=provenance)
    )


@pytest.mark.parametrize(
    ("issued", "provenance"),
    [
        (date(2026, 9, 15), {"authorized_on": "16/09/2026"}),
        (date(2026, 9, 15), {"authorized_on": 20260916}),
        (None, {}),
        (date(9999, 12, 30), {}),
        (date(2026, 9, 15), []),
        (date(2026, 9, 15), "2026-09-16"),
    ],
    ids=[
        "malformed-text",
        "malformed-type",
        "no-day",
        "deadline-past-calendar",
        "provenance-array",
        "provenance-scalar",
    ],
)
def test_an_unusable_date_basis_is_an_explicit_unavailable_outcome(
    issued: date | None, provenance: object
) -> None:
    outcome: object
    try:
        outcome = fiscal_dates().CienciaDates.from_document(
            _document(issued, provenance)
        )
    except Exception as error:  # noqa: BLE001 - the outcome is the assertion
        outcome = error
    assert outcome is None, outcome


def test_a_verified_day_without_an_issue_day_still_works() -> None:
    dates = fiscal_dates().CienciaDates.from_document(
        _document(None, {"authorized_on": "2026-09-16"})
    )
    assert dates is not None
    assert dates.deadline_basis == "authorization"
    assert dates.general_deadline == date(2026, 12, 15)
