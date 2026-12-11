"""The bulk rehearsal and per-item result flow on both real browser viewports."""

from collections.abc import Callable

import pytest
from playwright.sync_api import expect
from pytest_django.fixtures import SettingsWrapper
from pytest_django.live_server_helper import LiveServer

from apps.accounts.models import User
from apps.clients.models import ClientAssignment
from apps.core.tenancy import tenant_context
from apps.cycles.bulk import BulkItem, BulkKind, BulkOperation
from apps.cycles.bulk_contracts import Selection
from apps.cycles.models import ServiceCycle
from apps.cycles.services.bulk import preview_bulk
from apps.cycles.services.proposed_transitions import propose_waiver
from apps.cycles.services.requests import RequestFields, create_request
from apps.cycles.tasks import run_bulk_operation
from tests.browser.harness import BrowserPage, LiveFirm, assert_policed_roles, axe_check
from tests.cycles.bulk_fixtures import (
    BulkSetup,
    bulk_setup,
    notice_preview_with_reservations,
    reserve_today,
)
from tests.portal.request_fixtures import portal_setup
from tests.support import enrol_totp
from tests.ui.factories import Firm, make_firm

OpenPage = Callable[[LiveFirm, User | None], BrowserPage]


@pytest.fixture
def bulk_desk(browser_server: LiveServer) -> tuple[BulkSetup, LiveFirm]:
    setup = bulk_setup("bulk-browser")
    enrol_totp(setup.graph.actor)
    firm = Firm(
        tenant=setup.graph.tenant,
        owner=setup.graph.actor,
        accountant=setup.graph.staff,
        clients=[setup.graph.client],
    )
    return setup, LiveFirm(firm=firm, port=browser_server.thread.port)


def test_count_exclusion_and_committed_results_are_visible_and_accessible(
    bulk_desk: tuple[BulkSetup, LiveFirm], open_page: OpenPage
) -> None:
    setup, live = bulk_desk
    opened = open_page(live, setup.graph.actor)
    page = opened.page
    opened.goto(live.url("/ciclos/lotes/"))
    opened.screenshot("t20-start")
    page.locator('select[name="kind"]').select_option(BulkKind.OPEN_CYCLES)
    page.locator('input[name="periodo"][type="month"]').fill("2026-09")
    page.locator('select[name="playbook_version_id"]').select_option(
        str(setup.graph.definition.pk)
    )
    page.locator('button[value="select"]').click()
    for engagement in setup.engagements:
        page.locator(f'[name="subject_ids"][value="{engagement.pk}"]').check()
    page.locator('button[value="preview"]').click()
    expect(page.locator("[data-bulk-preview]")).to_be_visible()
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    axe_check(page)
    opened.screenshot("t20-preview")
    page.locator(f'[name="exclusions"][value="{setup.engagements[2].pk}"]').check()
    page.locator('[name="confirm_count"]').fill("1")
    with page.expect_response(
        lambda response: (
            response.request.method == "POST" and "/ciclos/lotes/" in response.url
        )
    ) as refused:
        page.locator('button[value="confirm"]').click()
    assert refused.value.status == 422
    expect(page.get_by_role("alert")).to_be_visible()
    with tenant_context(setup.graph.tenant.pk):
        assert not BulkItem.objects.exists()
    # The exclusion survives the validation error rather than silently broadening.
    expect(
        page.locator(f'[name="exclusions"][value="{setup.engagements[2].pk}"]')
    ).to_be_checked()
    page.locator('[name="confirm_count"]').fill("2")
    page.locator('button[value="confirm"]').focus()
    page.keyboard.press("Enter")
    expect(page.locator("[data-bulk-state]")).to_have_attribute(
        "data-bulk-state", "queued"
    )
    with tenant_context(setup.graph.tenant.pk):
        operation = BulkOperation.objects.get()
    cancellation = page.locator("#bulk-cancel")
    with page.expect_response(lambda response: response.url.endswith("/progresso/")):
        cancellation.focus()
    expect(cancellation).to_be_focused()
    page.locator('a[href="/ciclos/lotes/"]').focus()
    with page.expect_response(
        lambda response: (
            response.url.endswith("/progresso/") and response.request.method == "GET"
        )
    ):
        run_bulk_operation(str(operation.tenant_id), str(operation.pk))
    expect(page.locator("[data-bulk-state]")).to_have_attribute(
        "data-bulk-state", "completed"
    )
    expect(page.locator('[hx-trigger="every 2s"]')).to_have_count(0)
    expect(page.locator('a[href="/ciclos/lotes/"]')).to_be_focused()
    with tenant_context(setup.graph.tenant.pk):
        assert set(ServiceCycle.objects.values_list("engagement_id", flat=True)) == {
            setup.engagements[0].pk,
            setup.engagements[1].pk,
        }
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    axe_check(page)
    opened.screenshot("t20-completed")
    with page.expect_download() as download:
        page.locator('a[href$="relatorio.csv"]').click()
    assert download.value.suggested_filename.endswith(".csv")
    assert_policed_roles()
    assert all("status of 422" in error for error in opened.console_errors)


def test_notice_preview_shows_the_remaining_daily_quota_of_the_queue(
    browser_server: LiveServer, open_page: OpenPage, settings: SettingsWrapper
) -> None:
    settings.DELIVERY_DAILY_CAP = 100
    setup, preview = notice_preview_with_reservations("bulk-browser-quota", reserved=97)
    foreign = make_firm("bulk-browser-quota-foreign")
    graph = setup.graph
    firm = Firm(
        tenant=graph.tenant,
        owner=graph.actor,
        accountant=graph.staff,
        clients=[graph.client],
    )
    live = LiveFirm(firm=firm, port=browser_server.thread.port)
    opened = open_page(live, graph.actor)
    page = opened.page
    opened.goto(live.url("/comunicacao/"))
    expect(page.get_by_text("Reservas disponíveis hoje: 3.")).to_be_visible()
    opened.goto(live.url(f"/ciclos/lotes/{preview.pk}/"))
    quota = page.locator("[data-bulk-quota]")
    over_quota = page.locator("[data-bulk-quota-short]")
    expect(quota).to_be_visible()
    expect(quota).to_have_text("3")
    expect(over_quota).to_have_count(0)
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    axe_check(page)
    opened.screenshot("t20-notice-quota")

    def reload() -> None:
        response = page.reload()
        assert_policed_roles()
        assert response is not None
        assert response.ok

    # Another firm exhausting its own quota leaves this firm's value alone.
    reserve_today(foreign.tenant.pk, 100)
    reload()
    expect(quota).to_have_text("3")
    # Reloading the same preview after this firm's reservations rise is current.
    reserve_today(graph.tenant.pk, 100)
    reload()
    expect(quota).to_have_text("0")
    expect(over_quota).to_be_visible()
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    axe_check(page)
    opened.screenshot("t20-notice-quota-exhausted")
    opened.goto(live.url("/comunicacao/"))
    expect(page.get_by_text("Reservas disponíveis hoje: 0.")).to_be_visible()
    opened.assert_clean_console()


def test_same_client_frozen_approvals_have_distinct_regions(
    browser_server: LiveServer, open_page: OpenPage
) -> None:
    setup = portal_setup("bulk-same-client")
    graph, cycle = setup.graph, setup.cycle
    graph.tenant.features.append("bulk_r1")
    graph.tenant.save(update_fields=["features"])
    tenant, actor, staff, client = graph.tenant, graph.actor, graph.staff, graph.client
    with tenant_context(tenant.pk):
        ClientAssignment.objects.create(tenant=tenant, client=client, user=staff)
        fields = RequestFields("Extrato")
        second = create_request(actor, cycle.pk, fields, expected_version=cycle.version)
        proposals = tuple(
            propose_waiver(staff, r.pk, reason="Aceito", expected_version=r.version).pk
            for r in (setup.request, second)
        )
        preview = preview_bulk(actor, BulkKind.APPROVE_ITEMS, Selection(proposals))
    live = LiveFirm(Firm(tenant, actor, staff, [client]), browser_server.thread.port)
    opened = open_page(live, actor)
    opened.goto(live.url(f"/ciclos/lotes/{preview.pk}/"))
    page = opened.page
    expect(page.locator("[data-snapshot-item]")).to_have_count(2)
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    opened.assert_clean_console()
    opened.screenshot("two-frozen-legacy-approvals")
    assert not [rule for rule in axe_check(page) if rule["id"] == "landmark-unique"]
    for i, proposal in enumerate(proposals, 1):
        name = page.locator(f"#item-{i}").inner_text()
        region = page.get_by_role("region", name=name, exact=True)
        expect(region).to_have_attribute("aria-labelledby", f"item-{i}")
        link = region.get_by_role("link")
        expect(link).to_have_attribute("href", f"/acoes/{proposal}/")
