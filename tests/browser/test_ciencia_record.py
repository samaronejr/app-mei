"""The private record form refuses an early date and offers a way back."""

from __future__ import annotations

from io import StringIO
from typing import TYPE_CHECKING
from uuid import uuid4

import pytest
from django.core.management import call_command
from django.test import override_settings
from django.urls import reverse
from playwright.sync_api import expect

from apps.core.tenancy import tenant_context
from apps.integrations.ciencia_models import CienciaRecord
from tests.browser.harness import BrowserPage, LiveFirm, axe_check
from tests.integrations.ciencia_fixtures import (
    ciencia_world,
    install_ciencia,
    register_ciencia,
)
from tests.ui.factories import Firm

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from pytest_django.fixtures import SettingsWrapper
    from pytest_django.live_server_helper import LiveServer

    from apps.accounts.models import User

pytestmark = pytest.mark.browser


def test_record_date_refusal_returns_to_the_form_at_both_widths(  # noqa: PLR0913, PLR0917 - fixtures
    browser_server: LiveServer,
    open_page: Callable[[LiveFirm, User | None], BrowserPage],
    settings: SettingsWrapper,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    viewport: str,
) -> None:
    register_ciencia(monkeypatch)
    install_ciencia(monkeypatch)
    world = ciencia_world(settings, tmp_path, monkeypatch, received=1)
    world.registered({1: 17})
    graph = world.graph
    with tenant_context(world.tenant_id):
        record = CienciaRecord.objects.get()
    live = LiveFirm(
        firm=Firm(
            tenant=graph.tenant,
            owner=graph.actor,
            accountant=graph.staff,
            clients=[world.capture.link.client],
        ),
        port=browser_server.thread.port,
    )
    opened = open_page(live, graph.staff)
    link = live.url(f"/integracoes/ciencia/{record.pk}/")
    opened.goto(link)
    page = opened.page
    title = "Ciência e acompanhamento da chave"
    expect(page.get_by_role("heading", name=title)).to_be_visible()
    axe_check(page)

    for day in ("2026-09-15", "2026-09-17"):
        event = page.get_by_label("Evento registrado no sistema oficial")
        event.select_option("confirmacao")
        page.get_by_label("Data do registro oficial").fill(day)
        page.get_by_label("Protocolo oficial").fill("135000000000001")
        page.get_by_role("button", name="Registrar evidência desta chave").click()
        if day.endswith("15"):
            expect(page.get_by_role("alert")).to_contain_text(
                "A data do evento não pode ser anterior à autorização verificada."
            )
            axe_check(page)
            page.get_by_role("link", name="Voltar à chave").click()
            expect(page).to_have_url(link)
    expect(page.get_by_role("heading", name="Resolução registrada")).to_be_visible()
    expect(page.get_by_text("protocolo 135000000000001")).to_be_visible()
    expect(page.get_by_label("Data do registro oficial")).to_have_count(0)
    assert page.evaluate(
        "document.documentElement.scrollWidth <= document.documentElement.clientWidth"
    )
    axe_check(page)
    assert len(opened.console_errors) == 1
    assert "status of 422" in opened.console_errors[0]


def test_workspace_opens_the_exact_recovered_key(  # noqa: PLR0913, PLR0917 - fixtures
    browser_server: LiveServer,
    open_page: Callable[[LiveFirm, User | None], BrowserPage],
    settings: SettingsWrapper,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    viewport: str,
) -> None:
    register_ciencia(monkeypatch)
    install_ciencia(monkeypatch)
    world = ciencia_world(settings, tmp_path, monkeypatch, received=2)
    world.registered({1: 16, 2: 17})
    with override_settings(PROVIDERS_PAUSED=True):
        call_command(
            "reconcile_provider_operations", restore_ref=str(uuid4()), stdout=StringIO()
        )
    graph = world.graph
    # Existing recovered work remains visible after new capture is switched off.
    graph.tenant.features.remove("document_capture")
    graph.tenant.save(update_fields=["features"])
    with tenant_context(world.tenant_id):
        records = list(
            CienciaRecord.objects.filter(recovered=True).order_by("document_key")
        )
    assert len(records) == 2
    other, record = records
    live = LiveFirm(
        firm=Firm(
            tenant=graph.tenant,
            owner=graph.actor,
            accountant=graph.staff,
            clients=[graph.client],
        ),
        port=browser_server.thread.port,
    )
    opened = open_page(live, graph.staff)
    page = opened.page
    opened.goto(
        live.url(reverse("client-detail", args=[graph.client.pk]) + "?periodo=2026-09")
    )
    region = page.get_by_role("region", name="Ciências recuperadas e acompanhamento")
    expect(region.get_by_role("link", name=other.document_key)).to_be_visible()
    key_link = region.get_by_role("link", name=record.document_key)
    expect(region).to_contain_text(graph.actor.email)
    expect(region).to_contain_text("manifestação conclusiva pendente")
    assert page.evaluate(
        "document.documentElement.scrollWidth <= document.documentElement.clientWidth"
    )
    axe_check(page)
    key_link.click()
    expect(page).to_have_url(
        live.url(reverse("ciencia-record-detail", args=[record.pk]))
    )
    expect(page.get_by_text(record.document_key, exact=True)).to_be_visible()
    axe_check(page)
    opened.assert_clean_console()
