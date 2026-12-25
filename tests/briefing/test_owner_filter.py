"""The Hoje filter by responsible person offers people and keeps the chosen one."""

from datetime import timedelta
from html.parser import HTMLParser

import pytest
from django import forms
from django.urls import reverse

from apps.briefing import providers, queries
from apps.briefing.forms import BriefingFilterForm
from apps.core.tenancy import tenant_context
from apps.cycles.models import SavedView
from apps.obligations.models import Obligation, ObligationStatus
from tests.briefing.fixtures import NOW
from tests.briefing.http_fixtures import http_firm
from tests.briefing.test_provider_failures import _broken_coverage, _broken_query
from tests.ui.factories import Firm, add_client, assign, client_base, make_firm

pytestmark = pytest.mark.django_db(transaction=True)

EVERYONE = "Todos os responsáveis"
OUTSIDE = "Responsável fora desta lista"

Option = tuple[str, str, bool]


class _Selects(HTMLParser):
    """Each select of a page as its options: value, label and whether chosen."""

    def __init__(self) -> None:
        super().__init__()
        self.selects: dict[str, list[Option]] = {}
        self._name = ""
        self._open: tuple[str, bool] | None = None
        self._label = ""

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = dict(attrs)
        if tag == "select":
            self._name = values.get("name") or ""
            self.selects[self._name] = []
        elif tag == "option":
            self._open = (values.get("value") or "", "selected" in values)
            self._label = ""

    def handle_data(self, data: str) -> None:
        if self._open is not None:
            self._label += data

    def handle_endtag(self, tag: str) -> None:
        if tag == "option" and self._open is not None:
            value, chosen = self._open
            self.selects[self._name].append((value, self._label, chosen))
            self._open = None


def _selects(content: bytes) -> dict[str, list[Option]]:
    parser = _Selects()
    parser.feed(content.decode())
    return parser.selects


def _two_people() -> Firm:
    """One item in the accountant's care and a second one in the owner's."""
    firm = http_firm()
    second = add_client(
        firm, legal_name="Briefing-Http Cliente 2 MEI", base=client_base(1, "second")
    )
    assign(firm, second, firm.owner)
    due = NOW.date() + timedelta(days=2)
    with tenant_context(firm.tenant.pk):
        subject = Obligation.objects.create(
            tenant=firm.tenant,
            client=second,
            obligation_type_id="DAS",
            competence_month=NOW.date().replace(day=1),
            nominal_due_date=due,
            resolved_due_date=due,
            status=ObligationStatus.DUE,
        )
        Obligation.objects.filter(pk=subject.pk).update(
            created_at=NOW - timedelta(days=2), updated_at=NOW - timedelta(days=1)
        )
    return firm


def _people(firm: Firm, chosen: str = "") -> list[Option]:
    """Everyone, then both people by e-mail, with `chosen` selected."""
    options = [
        ("", EVERYONE),
        (str(firm.owner.pk), firm.owner.email),
        (str(firm.accountant.pk), firm.accountant.email),
    ]
    return [(value, label, value == chosen) for value, label in options]


def _choices(name: str) -> list[tuple[str, str]]:
    field = BriefingFilterForm.base_fields[name]
    assert isinstance(field, forms.ChoiceField)
    assert isinstance(field.choices, list)
    return [(str(value), str(label)) for value, label in field.choices]


def test_plain_page_offers_everyone() -> None:
    firm = _two_people()

    response = firm.as_owner().get(reverse("dashboard"))

    assert response.status_code == 200
    assert response.context["page"].total == 2
    assert _selects(response.content)["responsavel"] == _people(firm)


def test_a_link_shows_and_filters_by_its_person() -> None:
    firm = _two_people()
    person = str(firm.accountant.pk)

    response = firm.as_owner().get(reverse("dashboard"), {"responsavel": person})

    assert response.status_code == 200
    assert response.context["page"].total == 1
    assert _selects(response.content)["responsavel"] == _people(firm, person)


def test_a_saved_view_shows_its_person() -> None:
    firm = _two_people()
    session = firm.as_owner()
    person = str(firm.accountant.pk)
    saved = session.post(
        reverse("briefing-save-view"),
        {"name": "Do contador", "expected_version": "0", "responsavel": person},
    )
    assert saved.status_code == 302
    with tenant_context(firm.tenant.pk):
        view = SavedView.objects.get(user=firm.owner)

    response = session.get(reverse("dashboard"), {"vista": str(view.pk)})

    assert response.status_code == 200
    assert response.context["page"].total == 1
    assert _selects(response.content)["responsavel"] == _people(firm, person)


@pytest.mark.parametrize("case", ["narrowed", "other-firm"])
def test_a_person_outside_the_list_stays_chosen(case: str) -> None:
    firm = _two_people()
    if case == "narrowed":
        person = str(firm.accountant.pk)
        query = {"responsavel": person, "uf": "AC"}
        listed = [("", EVERYONE, False)]
        hidden = None
    else:
        stranger = make_firm("briefing-other").owner
        person = str(stranger.pk)
        query = {"responsavel": person}
        listed = _people(firm, person)
        hidden = stranger.email

    response = firm.as_owner().get(reverse("dashboard"), query)

    assert response.status_code == 200
    assert response.context["page"].total == 0
    assert _selects(response.content)["responsavel"] == [
        *listed,
        (person, OUTSIDE, True),
    ]
    if hidden is not None:
        assert hidden.encode() not in response.content


@pytest.mark.parametrize(
    "case", ["sources-failed", "other-filter-refused", "refused-save"]
)
def test_the_person_survives_a_page_without_a_list(
    case: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    firm = _two_people()
    session = firm.as_owner()
    person = str(firm.accountant.pk)
    unlisted = [("", EVERYONE, False), (person, OUTSIDE, True)]

    if case == "sources-failed":
        for kind in providers.PROVIDERS:
            monkeypatch.setitem(providers.PROVIDERS, kind, _broken_query)
        monkeypatch.setattr(queries, "COVERAGE_PROVIDER", _broken_coverage)
        response = session.get(reverse("dashboard"), {"responsavel": person})
        status, expected = 503, unlisted
    elif case == "other-filter-refused":
        response = session.get(
            reverse("dashboard"), {"responsavel": person, "periodo": "2026-13"}
        )
        status, expected = 422, unlisted
    else:
        # The refused save names no view; its filters are valid, so people are read.
        response = session.post(
            reverse("briefing-save-view"),
            {"expected_version": "0", "responsavel": person},
        )
        status, expected = 422, _people(firm, person)

    assert response.status_code == status
    assert _selects(response.content)["responsavel"] == expected


def test_an_invalid_person_is_refused_and_not_offered() -> None:
    firm = _two_people()

    response = firm.as_owner().get(reverse("dashboard"), {"responsavel": "not-a-uuid"})

    assert response.status_code == 422
    assert "responsavel" in response.context["filter_form"].errors
    assert _selects(response.content)["responsavel"] == [("", EVERYONE, False)]


def test_the_other_filters_are_unchanged() -> None:
    firm = _two_people()
    query = {"servico": _choices("servico")[1][0]}

    response = firm.as_owner().get(reverse("dashboard"), query)

    assert response.status_code == 200
    drawn = _selects(response.content)
    for name in ("escopo", "servico", "regime", "estado", "motivo", "fonte"):
        # Nothing is sent for the queue, so neither of its options is marked.
        assert drawn[name] == [
            (value, label, value == query.get(name, ""))
            for value, label in _choices(name)
        ], name
