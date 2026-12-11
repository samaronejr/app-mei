"""Select and independently approve a received batch at both browser widths."""

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from django.urls import reverse
from django.utils import timezone
from playwright.sync_api import expect
from pytest_django.fixtures import SettingsWrapper
from pytest_django.live_server_helper import LiveServer

from apps.accounts.models import User
from apps.core.tenancy import tenant_context
from apps.cycles.models import ActionProposal, Approval
from tests.browser.harness import BrowserPage, LiveFirm, axe_check
from tests.integrations.capture_fixtures import START
from tests.integrations.ciencia_fixtures import (
    CienciaWorld,
    ciencia_world,
    install_ciencia,
    register_ciencia,
)
from tests.ui.factories import Firm

pytestmark = pytest.mark.browser


@pytest.fixture
def desk(
    browser_server: LiveServer,
    settings: SettingsWrapper,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[CienciaWorld, LiveFirm]:
    register_ciencia(monkeypatch)
    install_ciencia(monkeypatch)
    world = ciencia_world(settings, tmp_path, monkeypatch, received=3)
    graph = world.graph
    return world, LiveFirm(
        firm=Firm(
            tenant=graph.tenant,
            owner=graph.actor,
            accountant=graph.staff,
            clients=[graph.client],
        ),
        port=browser_server.thread.port,
    )


def _open_chooser(opened: BrowserPage, live: LiveFirm, world: CienciaWorld) -> None:
    path = reverse("proposal-create", args=[world.capture.setup.cycle.pk])
    assert opened.goto(live.url(path + "?acao=fiscal_manifestation")).status == 200


def _snapshot(opened: BrowserPage, name: str) -> None:
    assert opened.page.evaluate(
        "document.documentElement.scrollWidth <= document.documentElement.clientWidth"
    )
    axe_check(opened.page)
    opened.assert_clean_console()
    opened.screenshot(name)


def test_initiator_freezes_exact_choices_and_a_second_member_approves(
    open_page: Callable[[LiveFirm, User | None], BrowserPage],
    desk: tuple[CienciaWorld, LiveFirm],
) -> None:
    world, live = desk
    initiator = open_page(live, world.graph.staff)
    _open_chooser(initiator, live, world)
    selection = initiator.page.locator('input[name="fiscal_documents"]')
    expect(selection).to_have_count(3)
    for document in world.documents[::2]:
        initiator.page.locator(
            f'input[name="fiscal_documents"][value="{document.pk}"]'
        ).check()
    _snapshot(initiator, "AXRM-022-exact-chooser")
    initiator.page.get_by_role(
        "button", name="Congelar efeitos e conferir cartão"
    ).click()
    expect(initiator.page.locator("[data-approval-card]")).to_be_visible()
    expect(
        initiator.page.get_by_role("button", name="Aprovar estes efeitos")
    ).to_have_count(0)
    with tenant_context(world.tenant_id):
        proposal = ActionProposal.objects.get()
        frozen = bytes(proposal.manifest_bytes)
    world.ingest_summary(2, total="9021.25")
    approver = open_page(live, world.graph.actor)
    approver.goto(initiator.page.url)
    rows = approver.page.locator("[data-frozen-fiscal-document]")
    expect(rows).to_have_count(2)
    for document in world.documents[::2]:
        expect(rows.filter(has_text=document.document_key)).to_have_count(1)
    expect(rows.filter(has_text=world.documents[1].document_key)).to_have_count(0)
    approver.page.get_by_role("button", name="Aprovar estes efeitos").click()
    expect(approver.page.locator('[data-proposal-state="aprovada"]')).to_be_visible()
    with tenant_context(world.tenant_id):
        proposal.refresh_from_db()
        approval = Approval.objects.get(proposal=proposal)
        assert approval.approver_id == world.graph.actor.pk != proposal.initiator_id
        assert approval.digest == proposal.digest
        assert bytes(proposal.manifest_bytes) == frozen
    assert world.provider_rows() == (0, 0, 0)
    _snapshot(approver, "AXRM-022-exact-chooser-approved")


def test_expired_legal_window_is_unselectable_at_both_widths(
    open_page: Callable[[LiveFirm, User | None], BrowserPage],
    desk: tuple[CienciaWorld, LiveFirm],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world, live = desk
    cutoff = datetime(2026, 9, 26, 3, tzinfo=UTC)
    monkeypatch.setattr(timezone, "now", lambda: cutoff)
    owner = open_page(live, world.graph.actor)
    _open_chooser(owner, live, world)
    expect(
        owner.page.get_by_role("heading", name="Prazo de Ciência encerrado")
    ).to_be_visible()
    expect(owner.page.locator('input[name="fiscal_documents"]')).to_have_count(0)
    _snapshot(owner, "AXRM-022-approval-card-expired-chooser")


def test_expired_choices_have_the_private_xml_alternative(
    open_page: Callable[[LiveFirm, User | None], BrowserPage],
    desk: tuple[CienciaWorld, LiveFirm],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world, live = desk
    monkeypatch.setattr(timezone, "now", lambda: START + timedelta(days=6))
    opened = open_page(live, world.graph.staff)
    _open_chooser(opened, live, world)
    expect(opened.page.locator('input[name="fiscal_documents"]')).to_have_count(0)
    expect(
        opened.page.get_by_role("heading", name="Prazo de Ciência encerrado")
    ).to_be_visible()
    links = opened.page.get_by_role("link", name="Importar XML obtido desta chave")
    expect(links).to_have_count(3)
    _snapshot(opened, "AXRM-022-exact-chooser-expired")
    document = world.documents[0]
    path = reverse(
        "ciencia-xml-import", args=[world.capture.setup.cycle.pk, document.document_key]
    )
    expect(links.first).to_have_attribute("href", path)
    links.first.click()
    expect(opened.page.locator('input[name="xml"]')).to_be_visible()
