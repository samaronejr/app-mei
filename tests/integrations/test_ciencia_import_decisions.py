"""22-05 ii(b): the import decides at its locked admissions (gap 1, gap 3, gap 4; R2).

Intake, fiscal disposition and a protected refusal page each re-read the live human,
then the writable tenant and its flag, the visible client and the capability, in the
established user-first lock order. The seams wrap functions the route already calls,
so a competing change commits at an exact point; nothing sleeps.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.utils import timezone

from apps.accounts.models import User
from apps.authz.models import GrantLevel, Role, RoleGrant
from apps.core.tenancy import tenant_context
from apps.cycles import intake
from apps.cycles.capabilities import CYCLES_OPERATE
from apps.obligations.models import FiscalDocument
from apps.tenants.models import BillingAccount, BillingStatus
from tests.integrations.capture_fixtures import key, xml
from tests.integrations.ciencia_fixtures import CienciaWorld, ciencia_world
from tests.integrations.ciencia_import_support import (
    after_scan,
    delta,
    journal,
    observed,
    post,
    route,
)
from tests.obligations.fiscal_fixtures import COUNTERPART

if TYPE_CHECKING:
    from pathlib import Path

    from pytest_django.fixtures import SettingsWrapper

pytestmark = pytest.mark.django_db(transaction=True)

# Inside the received key's admission window (see test_ciencia_revised_contract).
ADMITTED = datetime(2026, 9, 26, 3, tzinfo=UTC)
MISMATCH = "O XML deve corresponder a esta chave, cliente destinatario e periodo."
REPEATED = (
    "Envie um único arquivo XML e escolha um único ambiente."
    " Nenhum arquivo foi guardado."
)
FISCAL = ("fields", "revisions", "artifacts", "holds", "heads", "events")


@pytest.fixture
def world(
    settings: SettingsWrapper, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> CienciaWorld:
    monkeypatch.setattr(timezone, "now", lambda: ADMITTED)
    return ciencia_world(settings, tmp_path, monkeypatch, received=3)


def _fiscal(world: CienciaWorld) -> dict[str, object]:
    """The fiscal half of the delta; a lawfully admitted private original may stay."""
    return {name: value for name, value in delta(world).items() if name in FISCAL}


def _discloses_nothing(world: CienciaWorld, text: str) -> None:
    assert key(1) not in text
    assert world.capture.setup.graph.client.legal_name not in text
    assert 'name="environment"' not in text


def _capability(world: CienciaWorld, level: str) -> None:
    with tenant_context(world.tenant_id):
        RoleGrant.objects.filter(
            role=Role.STAFF_ACCOUNTANT, capability__slug=CYCLES_OPERATE
        ).update(level=level)


def _level(world: CienciaWorld) -> str:
    with tenant_context(world.tenant_id):
        return RoleGrant.objects.get(
            role=Role.STAFF_ACCOUNTANT, capability__slug=CYCLES_OPERATE
        ).level


def _move_out_of_period(world: CienciaWorld) -> None:
    with tenant_context(world.tenant_id):
        FiscalDocument.objects.filter(pk=world.documents[0].pk).update(
            issue_date="2026-08-31"
        )


def _twin(world: CienciaWorld, environment: str) -> None:
    """The same received key in a second environment: the form must ask for one."""
    with tenant_context(world.tenant_id):
        twin = FiscalDocument.objects.get(pk=world.documents[0].pk)
        twin.pk = None
        twin._state.adding = True
        twin.environment = environment
        twin.current_revision = None
        twin.save()


def test_a_denial_at_the_locked_decision_stays_403_when_access_returns(
    world: CienciaWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """II-F-04: the target moved AND the capability was lost at the decision.

    Restoring the capability after that decision, before any page renders, must not
    turn the decision-time denial into the stale-target 409.
    """
    module = route()
    granted = _level(world)

    def lose(_prepared: object) -> None:
        _move_out_of_period(world)
        _capability(world, GrantLevel.NONE)

    after_scan(monkeypatch, lose)
    decide = module._import_xml

    def decide_then_restore(*args: object, **kwargs: object) -> object:
        try:
            return decide(*args, **kwargs)
        finally:
            _capability(world, granted)

    monkeypatch.setattr(module, "_import_xml", decide_then_restore)
    before = _fiscal(world)
    with observed() as seen:
        response = post(world, xml(1))
    assert response.status_code == 403, response.status_code
    _discloses_nothing(world, response.content.decode())
    assert _fiscal(world) == before
    assert (seen.sends, journal(world)) == ([], [])


def test_a_disabled_human_with_a_live_seat_is_refused_at_the_decision(
    world: CienciaWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The membership stays active; the account itself was disabled during the scan."""
    staff = world.capture.setup.graph.staff
    after_scan(
        monkeypatch,
        lambda _prepared: User.objects.filter(pk=staff.pk).update(is_active=False),
    )
    before = _fiscal(world)
    with observed() as seen:
        response = post(world, xml(1))
    assert response.status_code == 403, response.status_code
    _discloses_nothing(world, response.content.decode())
    assert _fiscal(world) == before
    assert (seen.sends, journal(world)) == ([], [])


def _before_the_upload(monkeypatch: pytest.MonkeyPatch, change: object) -> None:
    """Commit `change` inside the stager, after its reads and before any admission."""
    route()
    real = intake.read_capped

    def compete_then_read(upload: object) -> object:
        change()  # type: ignore[operator]
        return real(upload)  # type: ignore[arg-type]

    monkeypatch.setattr(intake, "read_capped", compete_then_read)


def test_a_suspension_before_the_private_upload_stores_and_scans_nothing(
    world: CienciaWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    graph = world.capture.setup.graph

    def suspend() -> None:
        with tenant_context(world.tenant_id):
            BillingAccount.objects.create(
                tenant=graph.tenant, status=BillingStatus.SUSPENDED
            )

    _before_the_upload(monkeypatch, suspend)
    before = delta(world)
    with observed() as seen:
        response = post(world, xml(1))
    assert response.status_code == 403, response.status_code
    _discloses_nothing(world, response.content.decode())
    assert (seen.saves, seen.scans, seen.sends) == ([], [], [])
    assert delta(world) == before


def test_a_flag_lost_before_staging_is_the_routes_404_with_nothing_stored(
    world: CienciaWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The shared writer's generic refusal must not answer first with a 403."""
    module = route()
    graph = world.capture.setup.graph
    real = module.prepare_fiscal_document

    def lose_flag_then_stage(*args: object, **kwargs: object) -> object:
        with tenant_context(world.tenant_id):
            graph.tenant.features = [
                name for name in graph.tenant.features if name != "document_capture"
            ]
            graph.tenant.save(update_fields=["features"])
        return real(*args, **kwargs)

    monkeypatch.setattr(module, "prepare_fiscal_document", lose_flag_then_stage)
    before = delta(world)
    with observed() as seen:
        response = post(world, xml(1))
    assert response.status_code == 404, response.status_code
    _discloses_nothing(world, response.content.decode())
    assert (seen.saves, seen.scans, seen.sends) == ([], [], [])
    assert delta(world) == before


REPEATS = {
    "equal-choice": (["fake", "fake"], True),
    "conflicting-choice": (["fake", "producao"], True),
    "equal-hidden-value": (["fake", "fake"], False),
}


@pytest.mark.parametrize("case", list(REPEATS))
def test_a_repeated_environment_is_refused_before_staging(
    world: CienciaWorld, case: str
) -> None:
    values, twinned = REPEATS[case]
    if twinned:
        _twin(world, "producao")
    before = delta(world)
    with observed() as seen:
        response = post(world, xml(1), data={"environment": values})
    assert response.status_code == 422, response.status_code
    assert REPEATED in response.content.decode()
    assert (seen.saves, seen.scans, seen.sends) == ([], [], [])
    assert delta(world) == before


def test_several_xml_file_parts_are_refused_before_staging(world: CienciaWorld) -> None:
    parts = [
        SimpleUploadedFile("nota.xml", xml(1), content_type="application/xml"),
        SimpleUploadedFile("outra.xml", xml(2), content_type="application/xml"),
    ]
    before = delta(world)
    with observed() as seen:
        response = post(world, files=parts)
    assert response.status_code == 422, response.status_code
    assert REPEATED in response.content.decode()
    assert (seen.saves, seen.scans, seen.sends) == ([], [], [])
    assert delta(world) == before


def test_a_structural_mismatch_answers_before_a_moved_target(
    world: CienciaWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Precedence (P05-10): another key is refused by its bytes, before any lock."""
    after_scan(monkeypatch, lambda _prepared: _move_out_of_period(world))
    before = _fiscal(world)
    response = post(world, xml(2))
    assert response.status_code == 422, response.status_code
    assert MISMATCH in response.content.decode()
    assert _fiscal(world) == before


def test_a_recipient_mismatch_after_a_moved_target_is_the_stale_409(
    world: CienciaWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Precedence (P05-18): the recipient is read under the locks, after staleness."""
    after_scan(monkeypatch, lambda _prepared: _move_out_of_period(world))
    before = _fiscal(world)
    response = post(world, xml(1, recipient=COUNTERPART))
    assert response.status_code == 409, response.status_code
    assert "Esta chave mudou enquanto o arquivo era verificado." in (
        response.content.decode()
    )
    assert _fiscal(world) == before
