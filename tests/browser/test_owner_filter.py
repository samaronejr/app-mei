"""Choosing a person in "Filtrar fila" narrows the Hoje queue and stays chosen."""

from collections.abc import Callable
from urllib.parse import parse_qs, urlsplit

import pytest
from playwright.sync_api import Locator, Page, Response, expect

from apps.accounts.models import User
from apps.core.tenancy import tenant_context
from apps.obligations.models import Obligation, ObligationStatus
from tests.briefing.fixtures import NOW
from tests.browser.harness import (
    BrowserPage,
    LiveFirm,
    assert_policed_roles,
    axe_check,
)
from tests.ui.factories import add_client, assign

pytestmark = pytest.mark.browser

OpenPage = Callable[[LiveFirm, User | None], BrowserPage]
URL = "/?periodo=2026-09"
EVERYONE = "Todos os responsáveis"


def _two_people(live_firm: Callable[..., LiveFirm]) -> LiveFirm:
    live = live_firm(features=("cycles_r1", "briefing_r1"))
    firm = live.firm
    for legal_name, base, person in (
        ("Cliente do contador", "112223330001", firm.accountant),
        ("Cliente do titular", "445556660001", firm.owner),
    ):
        client = add_client(firm, legal_name=legal_name, base=base)
        assign(firm, client, person)
        with tenant_context(firm.tenant.pk):
            Obligation.objects.create(
                tenant=firm.tenant,
                client=client,
                obligation_type_id="DAS",
                competence_month=NOW.date().replace(day=1),
                nominal_due_date=NOW.date(),
                resolved_due_date=NOW.date(),
                status=ObligationStatus.DUE,
            )
    return live


def _open_filters(page: Page) -> Locator:
    page.locator("#briefing-filters").click()
    page.locator("form[hx-get] details > summary").click()
    return page.locator('form[hx-get] select[name="responsavel"]')


def _apply(page: Page, person: str) -> None:
    """Submit the filters and return once HTMX has settled that person's answer."""

    def answered(response: Response) -> bool:
        query = parse_qs(urlsplit(response.url).query, keep_blank_values=True)
        return (
            response.status == 200
            and response.request.headers.get("hx-request") == "true"
            and query.get("responsavel") == [person]
        )

    # Subscribed before the click: the next one acts on a form HTMX has wired.
    page.evaluate(
        "document.addEventListener('htmx:afterSettle',"
        " () => console.info('t75-settled'), {once: true})"
    )
    with (
        page.expect_console_message(
            predicate=lambda message: message.text == "t75-settled"
        ),
        page.expect_response(answered),
    ):
        page.get_by_role("button", name="Aplicar filtros").click()


def test_choosing_a_person_filters_the_queue(
    live_firm: Callable[..., LiveFirm],
    open_page: OpenPage,
) -> None:
    live = _two_people(live_firm)
    owner, accountant = live.firm.owner, live.firm.accountant
    opened = open_page(live, None)
    page = opened.page
    total = page.locator("[data-briefing-total]")
    items = page.locator("[data-briefing-item]")
    opened.goto(live.url(URL))
    expect(total).to_have_attribute("data-briefing-total", "2")

    select = _open_filters(page)
    expect(select.locator("option")).to_have_text(
        [EVERYONE, owner.email, accountant.email]
    )
    select.select_option(label=accountant.email)
    _apply(page, str(accountant.pk))

    expect(total).to_have_attribute("data-briefing-total", "1")
    expect(items).to_have_count(1)
    expect(items).to_contain_text(accountant.email)
    select = _open_filters(page)
    expect(select).to_have_value(str(accountant.pk))
    expect(select.locator("option:checked")).to_have_text(accountant.email)

    select.select_option(label=EVERYONE)
    _apply(page, "")

    expect(total).to_have_attribute("data-briefing-total", "2")
    expect(items).to_have_count(2)
    axe_check(page)
    opened.assert_clean_console()
    assert_policed_roles()
