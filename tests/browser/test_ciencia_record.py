"""The private record form refuses an early date and offers a way back."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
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
