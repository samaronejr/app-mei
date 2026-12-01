"""22-05 REJECT blocker 4: the XML import re-admits caller and target after the scan.

The scan runs outside any transaction. Registration then takes the tenant write
fence and the fresh flag, the visible client, the selected fiscal identity and the
cycle, in that order, and decides from those locked rows. The seam is the scan
call itself: the real scan runs, then the competing change commits, before the
locked phase starts. No sleep or timing is involved.
"""

from __future__ import annotations

import importlib
import importlib.util
from datetime import UTC, datetime
from typing import TYPE_CHECKING
from unittest.mock import patch

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.utils import timezone

from apps.authz.models import GrantLevel, Role, RoleGrant
from apps.clients.models import ClientAssignment
from apps.core.tenancy import tenant_context
from apps.cycles.capabilities import CYCLES_OPERATE
from apps.cycles.scanning import FakeScanner
from apps.obligations.models import FiscalDocument, FiscalRevision
from apps.tenants.models import BillingAccount, BillingStatus
from tests.integrations.capture_fixtures import key, xml
from tests.integrations.ciencia_fixtures import CienciaWorld, ciencia_world

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from django.test.client import _MonkeyPatchedWSGIResponse
    from pytest_django.fixtures import SettingsWrapper

pytestmark = pytest.mark.django_db(transaction=True)

# Inside the received key's admission window (see test_ciencia_revised_contract).
ADMITTED = datetime(2026, 9, 26, 3, tzinfo=UTC)


@pytest.fixture
def world(
    settings: SettingsWrapper, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> CienciaWorld:
    monkeypatch.setattr(timezone, "now", lambda: ADMITTED)
    return ciencia_world(settings, tmp_path, monkeypatch, received=3)


def _path(world: CienciaWorld) -> str:
    return f"/ciclos/{world.capture.setup.cycle.pk}/ciencia/{key(1)}/importar-xml/"


def _post(
    world: CienciaWorld,
    monkeypatch: pytest.MonkeyPatch,
    body: bytes,
    *,
    between: Callable[[], None] | None = None,
) -> _MonkeyPatchedWSGIResponse:
    """POST as the assigned staff accountant; `between` runs after the real scan."""
    name = "apps.integrations.ciencia_import"
    assert importlib.util.find_spec(name) is not None, "the private XML import route"
    module = importlib.import_module(name)
    real = module.prepare_fiscal_document

    def scan_then_compete(*args: object, **kwargs: object) -> object:
        prepared = real(*args, **kwargs)
        if between is not None:
            between()
        return prepared

    monkeypatch.setattr(module, "prepare_fiscal_document", scan_then_compete)
    browser = world.capture.setup.firm(world.capture.setup.graph.staff)
    browser.raise_request_exception = False
    with patch(
        "apps.obligations.fiscal_ingest.scanner_from_settings",
        return_value=FakeScanner(),
    ):
        return browser.post(
            _path(world),
            {
                "xml": SimpleUploadedFile(
                    "nota.xml", body, content_type="application/xml"
                )
            },
        )


def _history(world: CienciaWorld) -> tuple[int, object, object]:
    with tenant_context(world.tenant_id):
        document = FiscalDocument.objects.get(pk=world.documents[0].pk)
        return (
            FiscalRevision.objects.count(),
            document.current_revision_id,
            document.summary_only,
        )


def _discloses_nothing(world: CienciaWorld, text: str) -> None:
    assert key(1) not in text
    assert world.capture.setup.graph.client.legal_name not in text
    assert 'name="environment"' not in text


def _lose(world: CienciaWorld, access: str) -> None:
    graph = world.capture.setup.graph
    with tenant_context(world.tenant_id):
        if access == "flag":
            graph.tenant.features = [
                name for name in graph.tenant.features if name != "document_capture"
            ]
            graph.tenant.save(update_fields=["features"])
        elif access == "portfolio":
            ClientAssignment.objects.filter(
                client=graph.client, user=graph.staff
            ).delete()
        elif access == "capability":
            RoleGrant.objects.filter(
                role=Role.STAFF_ACCOUNTANT, capability__slug=CYCLES_OPERATE
            ).update(level=GrantLevel.NONE)
        else:
            BillingAccount.objects.create(
                tenant=graph.tenant, status=BillingStatus.SUSPENDED
            )


def _move_out_of_period(world: CienciaWorld) -> None:
    with tenant_context(world.tenant_id):
        FiscalDocument.objects.filter(pk=world.documents[0].pk).update(
            issue_date="2026-08-31"
        )


def test_the_import_page_is_absent_while_document_capture_is_off(
    world: CienciaWorld,
) -> None:
    _lose(world, "flag")
    response = world.capture.setup.firm().get(_path(world))
    assert response.status_code == 404
    _discloses_nothing(world, response.content.decode())


LOSSES = {"flag": 404, "portfolio": 404, "capability": 403, "writable": 403}


@pytest.mark.parametrize("access", list(LOSSES))
def test_access_lost_during_the_scan_refuses_before_any_fiscal_write(
    world: CienciaWorld, monkeypatch: pytest.MonkeyPatch, access: str
) -> None:
    before = _history(world)
    response = _post(world, monkeypatch, xml(1), between=lambda: _lose(world, access))
    assert response.status_code == LOSSES[access], response.status_code
    _discloses_nothing(world, response.content.decode())
    assert _history(world) == before
    assert world.calls() == []


def test_an_early_refusal_after_lost_access_shows_no_saved_details(
    world: CienciaWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The XML for another key is refused before the locks; access went meanwhile."""
    before = _history(world)
    response = _post(
        world, monkeypatch, xml(2), between=lambda: _lose(world, "capability")
    )
    assert response.status_code == 403, response.status_code
    _discloses_nothing(world, response.content.decode())
    assert _history(world) == before


def test_a_target_moved_out_of_the_period_during_the_scan_is_a_409(
    world: CienciaWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = _history(world)
    response = _post(
        world, monkeypatch, xml(1), between=lambda: _move_out_of_period(world)
    )
    assert response.status_code == 409, response.status_code
    assert "Esta chave mudou enquanto o arquivo era verificado." in (
        response.content.decode()
    )
    assert _history(world) == before
    assert world.calls() == []


def test_a_moved_target_is_not_a_409_to_a_caller_who_lost_access(
    world: CienciaWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    def both() -> None:
        _move_out_of_period(world)
        _lose(world, "capability")

    before = _history(world)
    response = _post(world, monkeypatch, xml(1), between=both)
    assert response.status_code == 403, response.status_code
    _discloses_nothing(world, response.content.decode())
    assert _history(world) == before


def test_an_unchanged_target_still_imports_as_the_staff_accountant(
    world: CienciaWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    revisions, head, _ = _history(world)
    response = _post(world, monkeypatch, xml(1))
    assert response.status_code == 302, response.status_code
    after, moved, summary_only = _history(world)
    assert (after, summary_only) == (revisions + 1, False)
    assert moved != head
    assert world.calls() == []


def test_the_recheck_binds_the_selected_identity_not_just_the_key(
    world: CienciaWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The selected target leaves the period; its twin in another environment stays."""
    with tenant_context(world.tenant_id):
        twin = FiscalDocument.objects.get(pk=world.documents[0].pk)
        twin.pk = None
        twin._state.adding = True
        twin.environment = "producao"
        twin.current_revision = None
        twin.save()
    browser = world.capture.setup.firm(world.capture.setup.graph.staff)
    browser.raise_request_exception = False
    name = "apps.integrations.ciencia_import"
    assert importlib.util.find_spec(name) is not None, "the private XML import route"
    module = importlib.import_module(name)
    real = module.prepare_fiscal_document

    def scan_then_move(*args: object, **kwargs: object) -> object:
        prepared = real(*args, **kwargs)
        _move_out_of_period(world)
        return prepared

    monkeypatch.setattr(module, "prepare_fiscal_document", scan_then_move)
    before = _history(world)
    with patch(
        "apps.obligations.fiscal_ingest.scanner_from_settings",
        return_value=FakeScanner(),
    ):
        response = browser.post(
            _path(world),
            {
                "environment": "fake",
                "xml": SimpleUploadedFile(
                    "nota.xml", xml(1), content_type="application/xml"
                ),
            },
        )
    assert response.status_code == 409, response.status_code
    assert _history(world) == before
    assert world.calls() == []
