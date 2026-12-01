"""NF-e issue declarations are counted before any day is chosen (ruling R2)."""

from datetime import date

import pytest

from apps.cycles.extraction.v2 import FiscalExtraction, extract
from apps.cycles.parsing import UnsafeDocument
from tests.cycles.test_extractor_v2 import clean
from tests.obligations.fiscal_fixtures import KEY, dated, nfe

STAMP = b"<dhEmi>2026-09-15T12:30:00-03:00</dhEmi>"
OTHER_STAMP = b"<dhEmi>2026-10-25T12:30:00-03:00</dhEmi>"
LEGACY = b"<dEmi>2026-09-14</dEmi>"
RECEIVED = "2026-09-16T08:00:00-03:00"
SUMMARY = '<resNFe xmlns="http://www.portalfiscal.inf.br/nfe">'


def _invoice(declarations: bytes) -> bytes:
    return nfe().replace(STAMP, declarations)


def _summary(declarations: bytes) -> bytes:
    head = f"{SUMMARY}<chNFe>{KEY}</chNFe>".encode()
    return head + declarations + b"<cSitNFe>1</cSitNFe></resNFe>"


def _observe(raw: bytes) -> FiscalExtraction | UnsafeDocument:
    try:
        return extract(clean(), raw)
    except UnsafeDocument as error:
        return error


def _issue(result: FiscalExtraction | UnsafeDocument) -> list[str]:
    assert isinstance(result, FiscalExtraction), result
    return [field.value for field in result.fields if field.name == "issue_date"]


@pytest.mark.parametrize(
    "raw",
    [
        pytest.param(_invoice(STAMP + OTHER_STAMP), id="timestamps-forward"),
        pytest.param(_invoice(OTHER_STAMP + STAMP), id="timestamps-backward"),
        pytest.param(_invoice(STAMP + LEGACY), id="mixed-forward"),
        pytest.param(_invoice(LEGACY + OTHER_STAMP), id="mixed-backward"),
        pytest.param(_invoice(LEGACY * 2), id="equal-legacy"),
        pytest.param(_invoice(STAMP * 2), id="equal-timestamps"),
        pytest.param(_invoice(STAMP + b"</ide><ide>" + LEGACY), id="across-ide"),
        pytest.param(_invoice(b"<dhEmi/>" + LEGACY), id="blank-competitor"),
        pytest.param(_invoice(STAMP + b"<dEmi>bad</dEmi>"), id="bad-competitor"),
        pytest.param(dated(RECEIVED, _invoice(STAMP * 2)), id="good-protocol"),
    ],
)
def test_invoice_refuses_a_second_direct_issue_declaration(raw: bytes) -> None:
    outcome = _observe(raw)
    assert isinstance(outcome, UnsafeDocument), outcome
    assert outcome.code == "ambiguous_issue_date"


@pytest.mark.parametrize(
    "declarations",
    [
        pytest.param(STAMP + OTHER_STAMP, id="forward"),
        pytest.param(OTHER_STAMP + STAMP, id="backward"),
        pytest.param(STAMP * 2, id="equal"),
        pytest.param(b"<dhEmi/>" + STAMP, id="blank"),
        pytest.param(STAMP + LEGACY, id="mixed"),
    ],
)
def test_raw_summary_refuses_a_second_issue_declaration(declarations: bytes) -> None:
    outcome = _observe(_summary(declarations))
    assert isinstance(outcome, UnsafeDocument), outcome
    assert outcome.code == "ambiguous_issue_date"


@pytest.mark.parametrize(
    "declaration",
    [
        pytest.param(b"<dhEmi>2026-09-15Tnot-a-time</dhEmi>", id="sliced-prefix"),
        pytest.param(b"<dhEmi>2026-09-15T12:30:00</dhEmi>", id="naive"),
        pytest.param(b"<dhEmi>2026-W38-2T12:30:00-03:00</dhEmi>", id="week"),
        pytest.param(b"<dEmi>20260914</dEmi>", id="compact-legacy"),
        pytest.param(b"<dEmi>2026-09-14T00:00:00-03:00</dEmi>", id="timed-legacy"),
    ],
)
def test_a_lone_malformed_declaration_is_refused_not_sliced(declaration: bytes) -> None:
    outcome = _observe(_invoice(declaration))
    assert isinstance(outcome, UnsafeDocument), outcome
    assert outcome.code == "invalid_issue_date"


def test_a_lone_blank_declaration_is_absent() -> None:
    assert _issue(_observe(_invoice(b"<dhEmi/>"))) == []


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        pytest.param(nfe(), "2026-09-15", id="timestamp"),
        pytest.param(_invoice(LEGACY), "2026-09-14", id="legacy"),
        pytest.param(_summary(STAMP), "2026-09-15", id="summary"),
    ],
)
def test_one_usable_declaration_keeps_its_civil_day(raw: bytes, expected: str) -> None:
    assert _issue(_observe(raw)) == [expected]


def test_absent_issue_day_keeps_its_bound_authorization_day() -> None:
    result = _observe(dated(RECEIVED, _invoice(b"")))
    assert _issue(result) == []
    assert getattr(result, "authorized_on", None) == date(2026, 9, 16)
