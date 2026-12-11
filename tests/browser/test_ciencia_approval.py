"""Fiscal approval and conclusive evidence at both browser widths."""

from collections.abc import Callable
from pathlib import Path

import pytest
from django.urls import reverse
from playwright.sync_api import expect
from pytest_django.fixtures import SettingsWrapper
from pytest_django.live_server_helper import LiveServer

from apps.accounts.models import User
from apps.core.tenancy import tenant_context
from apps.cycles.models import ActionProposal, Approval
from apps.integrations import call_dispatch
from apps.integrations.call_models import CallState, ProviderEffectBarrier
from config.celery import app
from tests.browser.harness import BrowserPage, LiveFirm, axe_check
from tests.fakes.focus import FakeFocus
from tests.fakes.provider import Reply
from tests.integrations.ciencia_fixtures import (
    CienciaWorld,
    accepted,
    ciencia_world,
    install_ciencia,
    provider_state,
    register_ciencia,
    worker,
)
from tests.ui.factories import Firm

pytestmark = pytest.mark.browser


@pytest.fixture
def world(
    settings: SettingsWrapper, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> CienciaWorld:
    register_ciencia(monkeypatch)
    install_ciencia(monkeypatch)
    monkeypatch.setattr(call_dispatch, "_ISSUED", {})
    return ciencia_world(settings, tmp_path, monkeypatch, received=3)


def _live(browser_server: LiveServer, world: CienciaWorld) -> LiveFirm:
    graph = world.graph
    return LiveFirm(
        firm=Firm(
            tenant=graph.tenant,
            owner=graph.actor,
            accountant=graph.staff,
            clients=[graph.client],
        ),
        port=browser_server.thread.port,
    )


def _snapshot(opened: BrowserPage, name: str) -> None:
    assert opened.page.evaluate(
        "document.documentElement.scrollWidth <= document.documentElement.clientWidth"
    )
    axe_check(opened.page)
    opened.assert_clean_console()
    opened.screenshot(name)


def test_second_member_reads_approves_and_queues_the_exact_batch(
    browser_server: LiveServer,
    open_page: Callable[[LiveFirm, User | None], BrowserPage],
    world: CienciaWorld,
) -> None:
    proposal = world.proposal()
    live = _live(browser_server, world)
    path = live.url(reverse("approval-card", args=[proposal.pk]))
    initiator = open_page(live, world.graph.staff)
    initiator.goto(path)
    expect(
        initiator.page.get_by_text("Quem propôs não pode aprovar esta versão.")
    ).to_be_visible()
    expect(
        initiator.page.get_by_role("button", name="Aprovar estes efeitos")
    ).to_have_count(0)
    expect(
        initiator.page.get_by_text(
            "Outra pessoa autorizada precisa aprovar esta versão.", exact=True
        )
    ).to_be_visible()
    _snapshot(initiator, "AXRM-022-approval-card-initiator")

    opened = open_page(live, world.graph.actor)
    opened.goto(path)
    page = opened.page
    expect(page.locator("[data-approval-card]")).to_be_visible()
    expect(
        page.get_by_role("heading", name="Registrar ciencia (lote)", exact=True)
    ).to_be_visible()
    expect(
        page.get_by_text("Quem propôs não pode aprovar esta versão.")
    ).to_be_visible()
    rows = page.locator("[data-frozen-fiscal-document]")
    expect(rows).to_have_count(3)
    for document in world.documents:
        expect(rows.filter(has_text=document.document_key)).to_have_count(1)
    expect(rows.filter(has_text="2026-09-25")).to_have_count(3)
    _snapshot(opened, "AXRM-022-approval-card")
    page.get_by_role("button", name="Aprovar estes efeitos").click()
    expect(page.locator('[data-proposal-state="aprovada"]')).to_be_visible()
    expect(
        page.get_by_role("link", name="Criar nova versão com efeitos atualizados")
    ).to_have_attribute(
        "href",
        reverse("proposal-create", args=[proposal.cycle_id])
        + f"?revisao_de={proposal.pk}",
    )
    page.get_by_role("button", name="Executar efeitos aprovados").click()
    expect(page.get_by_text("Na fila", exact=True)).to_have_count(3)
    expect(page.get_by_text("Ciência registrada", exact=True)).to_have_count(0)
    expect(page.get_by_text("Lote colocado na fila em")).to_be_visible()
    _snapshot(opened, "AXRM-022-approval-card-queued")


def test_mixed_batch_keeps_conclusive_evidence_with_its_key(
    browser_server: LiveServer,
    open_page: Callable[[LiveFirm, User | None], BrowserPage],
    world: CienciaWorld,
    settings: SettingsWrapper,
) -> None:
    proposal = world.queued()
    revisions = {row.current_revision_id: row.document_key for row in world.documents}
    calls = sorted(world.calls(), key=lambda row: revisions[row.fiscal_revision_id])
    live = _live(browser_server, world)
    with FakeFocus((accepted(), provider_state(), Reply(reset=True))) as fake:
        settings.FOCUS_FAKE_ORIGIN = fake.origin
        for call in calls[:2]:
            worker().process_registration(world.tenant_id, call.pk)
        opened = open_page(live, world.graph.actor)
        page = opened.page
        opened.goto(live.url(reverse("approval-card", args=[proposal.pk])))
        for status in ("Ciência registrada", "Incerta", "Na fila"):
            expect(page.get_by_text(status, exact=True)).to_have_count(1)
        panel = page.locator('section[aria-labelledby="frozen-documents"]')
        follow_up = panel.locator("[data-conclusive-key]")
        expect(follow_up).to_have_count(1)
        confirmed_key = revisions[calls[0].fiscal_revision_id]
        confirmed = panel.locator("[data-frozen-fiscal-document]").filter(
            has_text=confirmed_key
        )
        expect(confirmed).to_contain_text("Último dia para Ciência: 2026-09-25")
        expect(confirmed).to_contain_text("Ciência registrada")
        expect(follow_up).to_have_attribute("data-conclusive-key", confirmed_key)
        expect(follow_up).to_contain_text("Autorização: 2026-09-16")
        assert (
            "a data da autorização não havia sido verificada "
            "quando esta versão foi congelada" in confirmed.inner_text()
        )
        _snapshot(opened, "AXRM-022-approval-card-mixed")
        follow_up.get_by_label("Evento registrado no sistema oficial").select_option(
            "confirmacao"
        )
        follow_up.get_by_label("Data do registro oficial").fill("2026-09-20")
        follow_up.get_by_label("Protocolo oficial").fill("891170005150285")
        follow_up.get_by_role("button", name="Registrar evidência desta chave").click()
        expect(follow_up.locator("[data-conclusive-resolved]")).to_be_visible()
        expect(follow_up.locator("[data-conclusive-resolved]")).to_contain_text(
            "Evento oficial: Confirmação da operação"
        )
        _snapshot(opened, "AXRM-022-approval-card-evidence")
    assert [request.method for request in fake.requests] == ["POST", "GET", "POST"]


def test_cycle_batch_reaches_the_scheduled_worker_after_approval(
    browser_server: LiveServer,
    open_page: Callable[[LiveFirm, User | None], BrowserPage],
    settings: SettingsWrapper,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = ciencia_world(settings, tmp_path, monkeypatch, received=1)
    live = _live(browser_server, world)
    with FakeFocus((accepted(), provider_state())) as peer:
        settings.FOCUS_FAKE_ORIGIN = peer.origin
        initiator = open_page(live, world.graph.staff)
        path = reverse("cycle-detail", args=[world.capture.setup.cycle.pk])
        assert initiator.goto(live.url(path)).status == 200
        link = initiator.page.get_by_role("link", name="Registrar ciencia (lote)")
        expect(link).to_be_visible()
        _snapshot(initiator, "AXRM-022-activated-cycle")
        link.click()
        selection = initiator.page.locator('input[name="fiscal_documents"]')
        expect(selection).to_have_count(1)
        selection.check()
        initiator.page.get_by_role(
            "button", name="Congelar efeitos e conferir cartão"
        ).click()
        expect(initiator.page.locator("[data-approval-card]")).to_be_visible()
        owner = open_page(live, world.graph.actor)
        owner.goto(initiator.page.url)
        owner.page.get_by_role("button", name="Aprovar estes efeitos").click()
        expect(owner.page.locator('[data-proposal-state="aprovada"]')).to_be_visible()
        assert world.provider_rows() == (0, 0, 0)
        with tenant_context(world.tenant_id):
            proposal = ActionProposal.objects.get()
            approval = Approval.objects.get(proposal=proposal)
            assert approval.approver_id == world.graph.actor.pk != proposal.initiator_id
            assert approval.digest == proposal.digest
        owner.page.get_by_role("button", name="Executar efeitos aprovados").click()
        expect(owner.page.get_by_text("Na fila", exact=True)).to_have_count(1)
        expect(owner.page.get_by_text("Ciência registrada", exact=True)).to_have_count(
            0
        )
        expect(owner.page.get_by_text("Lote colocado na fila em")).to_be_visible()
        (queued,) = world.calls()
        assert (queued.state, peer.requests) == (CallState.QUEUED, [])
        _snapshot(owner, "AXRM-022-activated-queued")

        schedule = settings.CELERY_BEAT_SCHEDULE.get("dispatch-ciencia")
        assert schedule is not None
        dispatch = app.tasks.get(schedule["task"])
        assert dispatch is not None
        assert dispatch() == 1
        assert dispatch() == 0
        owner.goto(owner.page.url)
        expect(owner.page.get_by_text("Ciência registrada", exact=True)).to_have_count(
            1
        )
        expect(owner.page.get_by_text("Lote colocado na fila em")).to_be_visible()
        _snapshot(owner, "AXRM-022-activated-confirmed")

    (saved,) = world.calls()
    assert (saved.pk, saved.state, saved.attempts) == (queued.pk, CallState.SUCCESS, 1)
    with tenant_context(world.tenant_id):
        assert ProviderEffectBarrier.objects.filter(call=saved).count() == 1
    key = world.documents[0].document_key
    cnpj = world.graph.client.cnpj
    assert [(request.method, request.path) for request in peer.requests] == [
        ("POST", f"/v2/nfes_recebidas/{key}/manifesto"),
        ("GET", f"/v2/nfes_recebidas/{key}?cnpj={cnpj}&completa=1"),
    ]
