"""22-05 ii(b) gap 9: the private XML import, submitted through the real form.

At both widths a staff accountant selects the file, meets the environment choice and
its refusal, has a certificate file refused before storage, and imports the XML. No
provider is called on any step: the scoped journal of every operation and the
provider transport both stay empty.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING

import pytest
from django.urls import reverse
from django.utils import timezone
from playwright.sync_api import FilePayload, expect

from apps.core.tenancy import tenant_context
from apps.obligations.models import FiscalDocument
from tests.browser.harness import BrowserPage, LiveFirm, axe_check
from tests.integrations.capture_fixtures import key, xml
from tests.integrations.ciencia_fixtures import ciencia_world
from tests.integrations.ciencia_import_support import (
    journal,
    observed,
    path,
    quarantined,
)
from tests.ui.factories import Firm

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from pytest_django.fixtures import SettingsWrapper
    from pytest_django.live_server_helper import LiveServer

    from apps.accounts.models import User

pytestmark = pytest.mark.browser

ADMITTED = datetime(2026, 9, 26, 3, tzinfo=UTC)


def _file(name: str) -> FilePayload:
    """The received invoice, as the operator selects it under `name`."""
    return FilePayload(name=name, mimeType="application/xml", buffer=xml(1))


def _checked(opened: BrowserPage, refusals: int = 0) -> None:
    """No overflow and no axe finding; the console logs only each refusal's 422."""
    page = opened.page
    assert page.evaluate(
        "document.documentElement.scrollWidth <= document.documentElement.clientWidth"
    )
    axe_check(page)
    errors = opened.console_errors
    assert len(errors) == refusals, errors
    assert all("status of 422" in error for error in errors), errors


def test_a_staff_accountant_imports_a_received_xml_at_both_widths(  # noqa: PLR0913, PLR0917 - fixtures
    browser_server: LiveServer,
    open_page: Callable[[LiveFirm, User | None], BrowserPage],
    settings: SettingsWrapper,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    viewport: str,
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: ADMITTED)
    world = ciencia_world(settings, tmp_path, monkeypatch, received=3)
    graph = world.capture.setup.graph
    with tenant_context(world.tenant_id):
        twin = FiscalDocument.objects.get(pk=world.documents[0].pk)
        twin.pk = None
        twin._state.adding = True
        twin.environment = "producao"
        twin.current_revision = None
        twin.save()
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
    page = opened.page
    form = live.url(path(world))
    with observed() as seen:
        opened.goto(form)
        expect(
            page.get_by_role("heading", name="Importar XML recebido")
        ).to_be_visible()
        _checked(opened)
        upload = page.get_by_label("XML original da NF-e")
        upload.set_input_files(files=[_file("nota.xml")])
        page.get_by_role("button", name="Importar XML desta chave").click()
        expect(page.get_by_role("alert")).to_contain_text(
            "Selecione o ambiente desta chave."
        )
        _checked(opened, refusals=1)
        page.get_by_label("Ambiente").select_option("fake")
        page.get_by_label("XML original da NF-e").set_input_files(
            files=[_file("nota.p12")]
        )
        page.get_by_role("button", name="Importar XML desta chave").click()
        expect(page.get_by_role("alert")).to_contain_text(
            "Arquivos de certificado digital ou de chave privada não são aceitos"
        )
        _checked(opened, refusals=2)
        assert seen.saves == []
        page.get_by_label("Ambiente").select_option("fake")
        page.get_by_label("XML original da NF-e").set_input_files(
            files=[_file("nota.xml")]
        )
        page.get_by_role("button", name="Importar XML desta chave").click()
        expect(page).to_have_url(
            live.url(reverse("cycle-detail", args=[world.capture.setup.cycle.pk]))
        )
        panel = page.locator("[data-fiscal-documents]")
        expect(panel).to_contain_text(key(1))
        expect(
            panel.locator('[data-current-origin="importacao_equipe"]')
        ).to_have_count(1)
        panel.scroll_into_view_if_needed()
        _checked(opened, refusals=2)
    assert len(quarantined(seen)) == 1
    assert (seen.sends, journal(world)) == ([], [])
