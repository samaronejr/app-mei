"""22-05 REJECT finding 1, replay half: an import retry is exact and never re-promotes.

A retry is the same staff receipt AND the same retained original; it reuses that
revision. A new staff intake takes the next staff version under the identity lock,
whatever the clock says. A replayed revision is linked but never moved back over a
later head, whichever producer's head that is.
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

from apps.core.tenancy import tenant_context
from apps.cycles.scanning import FakeScanner
from apps.obligations.models import FiscalDocument, FiscalRevision
from tests.integrations.capture_fixtures import key, xml
from tests.integrations.ciencia_fixtures import CienciaWorld, ciencia_world
from tests.obligations.fiscal_fixtures import summary

if TYPE_CHECKING:
    from pathlib import Path

    from pytest_django.fixtures import SettingsWrapper

pytestmark = pytest.mark.django_db(transaction=True)

ADMITTED = datetime(2026, 9, 26, 3, tzinfo=UTC)
STAFF = "equipe:nfe_recebidas"


@pytest.fixture
def world(
    settings: SettingsWrapper, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> CienciaWorld:
    monkeypatch.setattr(timezone, "now", lambda: ADMITTED)
    return ciencia_world(settings, tmp_path, monkeypatch, received=3)


def _import(world: CienciaWorld, body: bytes) -> None:
    browser = world.capture.setup.firm()
    with patch(
        "apps.obligations.fiscal_ingest.scanner_from_settings",
        return_value=FakeScanner(),
    ):
        response = browser.post(
            f"/ciclos/{world.capture.setup.cycle.pk}/ciencia/{key(1)}/importar-xml/",
            {
                "xml": SimpleUploadedFile(
                    "nota.xml", body, content_type="application/xml"
                )
            },
        )
    assert response.status_code == 302, response.status_code


def _state(world: CienciaWorld) -> tuple[list[str], object, int, str, bool]:
    with tenant_context(world.tenant_id):
        document = FiscalDocument.objects.select_related("current_revision").get(
            pk=world.documents[0].pk
        )
        staff = sorted(
            FiscalRevision.objects.filter(
                document=document, source_namespace=STAFF
            ).values_list("provider_version", flat=True),
            key=int,
        )
        head = document.current_revision
        assert head is not None
        return (
            staff,
            head.pk,
            document.version,
            head.source_namespace,
            document.summary_only,
        )


def test_an_exact_retry_reuses_its_revision_and_moves_nothing(
    world: CienciaWorld,
) -> None:
    _import(world, xml(1))
    first = _state(world)
    assert first[0] == ["1"]
    assert first[3] == STAFF
    _import(world, xml(1))
    assert _state(world) == first


def test_a_new_staff_intake_takes_the_next_version_whatever_the_clock(
    world: CienciaWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    name = "apps.integrations.ciencia_import"
    assert importlib.util.find_spec(name) is not None, "the private XML import route"
    # An equal (or backwards) clock must not merge two staff intakes.
    monkeypatch.setattr(
        importlib.import_module(name), "time_ns", lambda: 7, raising=False
    )
    _import(world, xml(1))
    _, first_head, *_ = _state(world)
    _import(world, xml(1) + b"\n")
    versions, head, _, namespace, _ = _state(world)
    assert versions == ["1", "2"]
    assert (namespace, head != first_head) == (STAFF, True)


def test_a_staff_retry_after_a_later_focus_head_does_not_re_promote_it(
    world: CienciaWorld,
) -> None:
    _import(world, xml(1))
    world.capture.ingest(version=2)
    focus = _state(world)
    assert focus[3].startswith("focus:")
    _import(world, xml(1))
    assert _state(world) == focus


def test_a_focus_replay_does_not_re_promote_its_older_head_over_staff(
    world: CienciaWorld,
) -> None:
    _import(world, xml(1))
    staff = _state(world)
    assert (staff[3], staff[4]) == (STAFF, False)
    # The world's own first capture of key 1, offered again exactly.
    world.capture.ingest(version=1, summary={**summary(), "chNFe": key(1)})
    assert _state(world) == staff
