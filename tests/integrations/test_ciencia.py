"""Ciencia dates, and the owned per-key duty of every proven registration.

The 22-05 date basis is resolved inside each test, not at collection, so a parent
without it fails on this contract's assertion instead of an import error. The 22-08
witnesses prove each registration through `CienciaWorld.prove`, which records
nothing on a parent without owned duties.
"""

from __future__ import annotations

import importlib
import importlib.util
from datetime import UTC, date, datetime, timedelta
from typing import TYPE_CHECKING

import pytest
from django.utils import timezone

from apps.core.tenancy import tenant_context
from apps.cycles.models import CycleEvent, ExceptionInternal, InternalNote
from apps.cycles.models import Exception as CycleException
from apps.cycles.services.exceptions import transition_exception
from apps.integrations import call_dispatch
from apps.integrations.ciencia_models import CienciaRecord
from apps.integrations.models import AuthorityRecord
from tests.integrations.capture_fixtures import START, key
from tests.integrations.ciencia_fixtures import (
    FOLLOW_UP,
    CienciaWorld,
    ciencia_world,
    install_ciencia,
    register_ciencia,
)

if TYPE_CHECKING:
    from pathlib import Path
    from types import ModuleType

    from pytest_django.fixtures import SettingsWrapper

pytestmark = pytest.mark.django_db(transaction=True)

DATES_MODULE = "apps.obligations.fiscal_dates"


def fiscal_dates() -> ModuleType:
    """The date-basis module this part delivers."""
    assert importlib.util.find_spec(DATES_MODULE) is not None, (
        "AXRM-022 22-05 must deliver the Ciencia date basis."
    )
    return importlib.import_module(DATES_MODULE)


@pytest.mark.parametrize(
    ("authorized_on", "expected"),
    [
        (date(2026, 5, 31), date(2026, 8, 29)),
        (date(2026, 6, 1), date(2026, 8, 30)),
        (date(2026, 9, 16), date(2026, 12, 15)),
        (date(2026, 11, 30), date(2027, 2, 28)),
        (date(2028, 2, 29), date(2028, 5, 29)),
    ],
)
def test_nt_2020_001_v160_uses_90_calendar_days_from_authorization(
    authorized_on: date, expected: date
) -> None:
    assert fiscal_dates().conclusive_deadline(authorized_on) == expected


def test_a_verified_authorization_controls_every_ciencia_date() -> None:
    dates = fiscal_dates().CienciaDates(date(2026, 9, 15), date(2026, 9, 16))
    assert dates.basis_date == date(2026, 9, 16)
    assert dates.deadline_basis == "authorization"
    assert dates.admission_deadline == date(2026, 9, 26)
    assert dates.admission_end == datetime(2026, 9, 27, 3, tzinfo=UTC)
    assert dates.general_deadline == date(2026, 12, 15)
    assert dates.deadline == date(2026, 12, 15)
    assert dates.deadline_rule == "general_90_days"


def test_without_authorization_the_earlier_issue_date_is_the_labelled_basis() -> None:
    dates = fiscal_dates().CienciaDates(date(2026, 9, 15))
    assert dates.basis_date == date(2026, 9, 15)
    assert dates.deadline_basis == "issue_date"
    assert dates.admission_deadline == date(2026, 9, 25)
    assert dates.admission_end == datetime(2026, 9, 26, 3, tzinfo=UTC)
    assert dates.general_deadline == date(2026, 12, 14)


def test_annex_ii_uses_the_shortest_possible_deadline() -> None:
    dates = fiscal_dates().CienciaDates(
        date(2026, 9, 15), date(2026, 9, 16), annex_ii=True
    )
    assert dates.deadline == date(2026, 9, 26)
    assert dates.general_deadline == date(2026, 12, 15)
    assert dates.deadline_rule == "annex_ii_minimum"


def _document(issued: date | None, provenance: object) -> object:
    from apps.obligations.models import FiscalDocument, FiscalRevision  # noqa: PLC0415

    return FiscalDocument(
        issue_date=issued, current_revision=FiscalRevision(provenance=provenance)
    )


@pytest.mark.parametrize(
    ("issued", "provenance"),
    [
        (date(2026, 9, 15), {"authorized_on": "16/09/2026"}),
        (date(2026, 9, 15), {"authorized_on": 20260916}),
        (None, {}),
        (date(9999, 12, 30), {}),
        (date(2026, 9, 15), []),
        (date(2026, 9, 15), "2026-09-16"),
    ],
    ids=[
        "malformed-text",
        "malformed-type",
        "no-day",
        "deadline-past-calendar",
        "provenance-array",
        "provenance-scalar",
    ],
)
def test_an_unusable_date_basis_is_an_explicit_unavailable_outcome(
    issued: date | None, provenance: object
) -> None:
    outcome: object
    try:
        outcome = fiscal_dates().CienciaDates.from_document(
            _document(issued, provenance)
        )
    except Exception as error:  # noqa: BLE001 - the outcome is the assertion
        outcome = error
    assert outcome is None, outcome


def test_a_verified_day_without_an_issue_day_still_works() -> None:
    dates = fiscal_dates().CienciaDates.from_document(
        _document(None, {"authorized_on": "2026-09-16"})
    )
    assert dates is not None
    assert dates.deadline_basis == "authorization"
    assert dates.general_deadline == date(2026, 12, 15)


@pytest.fixture
def world(
    settings: SettingsWrapper, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> CienciaWorld:
    register_ciencia(monkeypatch)
    install_ciencia(monkeypatch)
    monkeypatch.setattr(call_dispatch, "_ISSUED", {})
    return ciencia_world(settings, tmp_path, monkeypatch, received=3)


def _entries(world: CienciaWorld) -> tuple[CycleException, list[dict[str, object]]]:
    """The one follow-up that the proven registrations own, and its entries."""
    with tenant_context(world.tenant_id):
        followups = list(CycleException.objects.filter(reason_code=FOLLOW_UP))
        assert len(followups) == 1, followups
        internal = ExceptionInternal.objects.get(exception=followups[0])
    return followups[0], internal.manifestation_documents


def test_registered_keys_own_one_follow_up_and_a_replay_adds_nothing(
    world: CienciaWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    proposal = world.queued()
    calls = world.calls()
    # Proven in reverse key order; the entries are still kept in key order.
    chave = {row.current_revision_id: row.document_key for row in world.documents}
    for call in sorted(calls, key=lambda row: chave[row.fiscal_revision_id])[::-1]:
        world.start(call)
        world.prove(call)
    followup, entries = _entries(world)
    # Every proof again, under a later clock: nothing new is materialized.
    monkeypatch.setattr(timezone, "now", lambda: START + timedelta(days=1))
    for call in calls:
        world.prove(call)
    replayed, replayed_entries = _entries(world)
    assert (replayed.pk, replayed.version) == (followup.pk, followup.version)
    assert replayed_entries == entries
    with tenant_context(world.tenant_id):
        records = {
            str(record.call_id): record
            for record in CienciaRecord.objects.filter(call__proposal_id=proposal.pk)
        }
        internal = ExceptionInternal.objects.get(exception=followup)
        events = list(CycleEvent.objects.filter(type="ciencia_registrada"))
    keyed = {record.document_key: record for record in records.values()}
    assert followup.subject_ref == proposal.pk
    assert followup.owner_id == world.graph.engagement.responsible_id
    assert followup.client_visible is False
    assert (followup.due_on, followup.review_on) == (
        date(2026, 12, 14),
        date(2026, 9, 20),
    )
    assert entries == [
        {
            "record_id": str(keyed[key(index)].pk),
            "chave": key(index),
            "authorized_on": None,
            "basis_date": "2026-09-15",
            "deadline_basis": "issue_date",
            "deadline": "2026-12-14",
            "general_deadline": "2026-12-14",
            "deadline_rule": "general_90_days",
            "resolution": None,
            "resolved_by": None,
            "resolved_at": None,
        }
        for index in range(1, 4)
    ]
    assert internal.evidence_refs == sorted(records)
    assert {row.cycle_exception_id for row in records.values()} == {followup.pk}
    assert {row.confirmed_at for row in records.values()} == {START}
    assert len(events) == 3
    for event in events:
        record = records[event.payload["call_id"]]
        assert (event.cycle_id, event.aggregate_type, event.aggregate_id) == (
            followup.cycle_id,
            "FiscalRevision",
            record.fiscal_revision_ref,
        )
        assert event.payload == {
            "proposal_id": str(proposal.pk),
            "call_id": str(record.call_id),
            "record_id": str(record.pk),
            "recovered": False,
        }


def test_missing_authorization_date_uses_the_conservative_issue_date_and_owned_review(
    world: CienciaWorld,
) -> None:
    world.documents = world.documents[:1]
    proposal = world.registered()
    followup, entries = _entries(world)
    assert followup.due_on == date(2026, 12, 14)
    assert followup.review_on == date(2026, 9, 20)
    with tenant_context(world.tenant_id):
        record = CienciaRecord.objects.get(
            call__proposal_id=proposal.pk, document_key=key(1)
        )
    assert entries == [
        {
            "record_id": str(record.pk),
            "chave": key(1),
            "authorized_on": None,
            "basis_date": "2026-09-15",
            "deadline_basis": "issue_date",
            "deadline": "2026-12-14",
            "general_deadline": "2026-12-14",
            "deadline_rule": "general_90_days",
            "resolution": None,
            "resolved_by": None,
            "resolved_at": None,
        }
    ]
    # The card shows the key's conservative basis (22-08 D-3; P4: the exact lines).
    html = world.card(proposal)
    assert "Autorização: não obtida · prazo: 2026-12-14." in html
    assert "Base conservadora: emissão em 2026-09-15. O prazo será atualizado" in html


def test_professional_annex_ii_note_shortens_the_unconditional_followup(
    world: CienciaWorld,
) -> None:
    with tenant_context(world.tenant_id):
        world.authority = AuthorityRecord.objects.create(
            tenant_id=world.tenant_id,
            client_id=world.capture.link.client_id,
            kind="autorizacao_ciencia",
            service="ciencia",
            code="autorizacao_cliente",
            status="ativa",
            valid_from=world.authority.valid_from,
            declared_by=world.capture.setup.graph.actor,
            evidence_document=world.authority.evidence_document,
            supersedes=world.authority,
            version=2,
            conclusive_manifestation_annex_ii=True,
            conclusive_manifestation_note=(
                "Nota OG-R6 sintetica: cliente com operacoes do Anexo II."
            ),
        )
    world.documents = world.documents[:1]
    proposal = world.registered()
    followup, entries = _entries(world)
    assert followup.client_visible is False
    assert followup.due_on == date(2026, 9, 25)
    assert entries[0]["deadline"] == "2026-09-25"
    assert entries[0]["general_deadline"] == "2026-12-14"
    assert entries[0]["deadline_rule"] == "annex_ii_minimum"
    assert "prazo mais curto possivel (Anexo II)" in world.card(proposal)


def test_staff_records_the_external_conclusive_resolution_without_a_provider_write(
    world: CienciaWorld,
) -> None:
    world.documents = world.documents[:1]
    proposal = world.registered()
    actor = world.graph.actor
    followup, _rows = _entries(world)
    with tenant_context(world.tenant_id):
        handling = transition_exception(
            actor, followup.pk, "em_tratamento", expected_version=followup.version
        )
    evidence = {
        "outcome": "official_event",
        "event": "confirmacao",
        "registered_on": "2026-09-20",
        "protocol": "891170005150285",
    }
    resolved = world.resolve(proposal, 1, evidence, version=handling.version)
    assert isinstance(resolved, CycleException), resolved
    assert resolved.state == "resolvida"
    _resolved, entries = _entries(world)
    assert (entries[0]["resolution"], entries[0]["resolved_by"]) == (
        evidence,
        str(actor.pk),
    )
    assert entries[0]["resolved_at"] == START.isoformat()
    with tenant_context(world.tenant_id):
        record = CienciaRecord.objects.get(document_key=key(1))
        notes = InternalNote.objects.filter(cycle_id=resolved.cycle_id)
        bodies = list(notes.values_list("body", flat=True))
    assert (record.resolution, record.resolved_by_id, record.resolved_at) == (
        evidence,
        actor.pk,
        START,
    )
    assert bodies == [
        "Todas as chaves têm resolução conclusiva registrada individualmente."
    ]
