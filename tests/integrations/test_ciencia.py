"""Ciencia dates, and the owned per-key duty of every proven registration.

The 22-05 date basis is resolved inside each test, not at collection, so a parent
without it fails on this contract's assertion instead of an import error. The 22-08
witnesses prove each registration through `CienciaWorld.prove`, which records
nothing on a parent without owned duties.
"""

from __future__ import annotations

import importlib
import importlib.util
import json
from contextlib import nullcontext
from datetime import UTC, date, datetime, timedelta
from itertools import count
from typing import TYPE_CHECKING

import pytest
from django.core.files.storage import default_storage
from django.db import transaction
from django.utils import timezone

from apps.clients.models import ClientCompany
from apps.core.tenancy import tenant_context
from apps.cycles.models import CycleEvent, ExceptionInternal, InternalNote
from apps.cycles.models import Exception as CycleException
from apps.cycles.services.exceptions import transition_exception
from apps.integrations import call_dispatch, call_protocol, provider_journal
from apps.integrations.budget_models import ProviderReservation
from apps.integrations.call_models import (
    CallState,
    ProviderCall,
    ProviderCallAttempt,
    ProviderEffectBarrier,
)
from apps.integrations.ciencia_models import CienciaRecord
from apps.integrations.focus.adapter import request_digest
from apps.integrations.focus.capture_lock import (
    CaptureLockLostError,
    SharedTokenRateLimiter,
    token_guard,
)
from apps.integrations.focus.capture_wire import company_token, digest, response_key
from apps.integrations.models import (
    AuthorityRecord,
    ClientProviderLink,
    ProviderConnection,
)
from apps.integrations.transport_types import ProviderRequest
from tests.fakes.focus import FakeFocus
from tests.fakes.provider import Reply
from tests.integrations.capture_fixtures import START, key
from tests.integrations.ciencia_fixtures import (
    AUTHORIZATION_AT,
    FOLLOW_UP,
    CienciaWorld,
    accepted,
    ciencia_api,
    ciencia_world,
    install_ciencia,
    outcome,
    provider_state,
    register_ciencia,
)
from tests.obligations.fiscal_fixtures import CLIENT

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path
    from types import ModuleType
    from uuid import UUID

    from pytest_django.fixtures import SettingsWrapper

    from apps.integrations.call_contracts import CallResult, Claim
    from apps.integrations.focus.ciencia_wire import CienciaAdapter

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


# 22-10a: the exact historical read, driven by 22-10b's `reconcile_ciencia`
# (`CienciaWorld.reconcile`); `uncertain` stands for a crash after the start and
# `post` for 22-11's POST. Each resolves the module at call time, so a parent fails
# on these assertions.


def _readback(body: object) -> object:
    wire = importlib.import_module("apps.integrations.focus.ciencia_wire")
    raw = json.dumps(body).encode()
    return outcome(lambda: wire.readback(raw, chave=key(1), recipient=CLIENT))


def _state(**changes: object) -> dict[str, object]:
    return {**json.loads(provider_state().body), **changes}


@pytest.mark.parametrize(
    "body",
    [
        [_state()],
        _state(chave_nfe=key(2)),
        _state(cnpj_destinatario="11444777000161"),
        _state(manifestacao_destinatario=None),
        _state(manifestacao_destinatario="confirmacao"),
    ],
    ids=["not-an-object", "another-key", "another-recipient", "absent", "other-event"],
)
def test_a_read_is_attributed_only_to_this_key_recipient_and_ciencia(
    body: object,
) -> None:
    result = _readback(body)
    assert isinstance(result, ValueError), result
    assert str(result) == "ciencia_nao_confirmada"


@pytest.mark.parametrize(
    ("protocol", "day"),
    [
        ({}, date(2026, 9, 16)),
        ({"data_recebimento": "2026-09-16T01:30:00+00:00"}, date(2026, 9, 15)),
        ({"status": "150"}, date(2026, 9, 16)),
        ({"status": 100}, date(2026, 9, 16)),
        ({"status": "101"}, None),
        ({"chave_nfe": key(2)}, None),
        ({"data_recebimento": 1_789_560_000}, None),
        ({"data_recebimento": "2026-09-16T08:00:00"}, None),
        ({"data_recebimento": "16/09/2026 08:00"}, None),
        (None, None),
    ],
    ids=[
        "verified",
        "after-midnight-utc",
        "status-150",
        "status-int-100",
        "status-101",
        "another-key",
        "time-not-text",
        "naive-time",
        "unparseable-time",
        "no-protocol-object",
    ],
)
def test_the_authorization_day_comes_only_from_this_keys_authorized_protocol(
    protocol: dict[str, object] | None, day: date | None
) -> None:
    body = _state()
    stored = body["protocolo_nota_fiscal"]
    assert isinstance(stored, dict)
    body["protocolo_nota_fiscal"] = "100" if protocol is None else stored | protocol
    assert getattr(_readback(body), "authorized_on", "refused") == day


def test_an_authorized_protocol_without_its_time_gives_no_day() -> None:
    protocol = {"chave_nfe": key(1), "status": "100"}
    result = _readback(_state(protocolo_nota_fiscal=protocol))
    assert getattr(result, "authorized_on", "refused") is None


def _uncertain(world: CienciaWorld, monkeypatch: pytest.MonkeyPatch) -> ProviderCall:
    world.documents = world.documents[:1]
    world.queued()
    (call,) = world.calls()
    world.uncertain(call, monkeypatch)
    return call


def _read_key(call: ProviderCall, ordinal: int) -> str:
    return digest(str(call.pk), "readback", str(ordinal))


def test_an_uncertain_write_is_read_back_by_its_exact_get_only(
    world: CienciaWorld, settings: SettingsWrapper, monkeypatch: pytest.MonkeyPatch
) -> None:
    call = _uncertain(world, monkeypatch)
    once = iter([True])  # one shared-quota slot: the adapter never takes a second
    monkeypatch.setattr(SharedTokenRateLimiter, "acquire", lambda *_: next(once, False))
    with FakeFocus((provider_state(),)) as fake:
        settings.FOCUS_FAKE_ORIGIN = fake.origin
        assert world.reconcile(call) is True
    cnpj = world.graph.client.cnpj
    assert [(request.method, request.path) for request in fake.requests] == [
        ("GET", f"/v2/nfes_recebidas/{key(1)}?cnpj={cnpj}&completa=1")
    ]
    (read,) = world.calls(operation="FC-CIE-R")
    query = (("cnpj", cnpj), ("completa", "1"))
    assert (read.state, read.operation_class, read.link_id, read.environment) == (
        CallState.SUCCESS,
        "read",
        call.link_id,
        "fake",
    )
    assert (read.proposal_id, read.fiscal_revision_id, read.billing_class) == (
        call.proposal_id,
        call.fiscal_revision_id,
        "incluido_no_plano",
    )
    assert (read.request_key, read.business_effect_key, read.request_digest) == (
        _read_key(call, 1),
        digest(call.business_effect_key, "readback", "1"),
        request_digest(ProviderRequest(subject=key(1), query=query)),
    )
    with tenant_context(world.tenant_id):
        record = CienciaRecord.objects.get(call=call)
        original = ProviderCall.objects.get(pk=call.pk)
        with default_storage.open(response_key(read, page=True), "rb") as page:
            assert page.read() == provider_state().body
    assert (record.read_call_id, record.read_sequence, record.verified_at) == (
        read.pk,
        1,
        read.finalized_at,
    )
    assert (original.state, original.attempts) == (CallState.RECONCILED, 1)
    journal = provider_journal.read(world.tenant_id)
    assert sorted(
        (row.result and row.result.state for row in journal if row.call_id == read.pk),
        key=str,
    ) == [None, CallState.SUCCESS]
    # A read is never itself a write to reconcile.
    assert isinstance(world.reconcile(read), ProviderCall.DoesNotExist)


@pytest.mark.parametrize("reading", ["absent", "different_key", "different_client"])
def test_get_without_attributable_ciencia_never_certifies_or_reposts(
    world: CienciaWorld,
    settings: SettingsWrapper,
    monkeypatch: pytest.MonkeyPatch,
    reading: str,
) -> None:
    call = _uncertain(world, monkeypatch)
    observed = {
        "absent": provider_state(manifestation=None),
        "different_key": provider_state(index=2),
        "different_client": provider_state(recipient="11444777000161"),
    }[reading]
    with FakeFocus((observed,)) as fake:
        settings.FOCUS_FAKE_ORIGIN = fake.origin
        assert world.reconcile(call) is False
    assert [request.method for request in fake.requests] == ["GET"]
    (read,) = world.calls(operation="FC-CIE-R")
    assert (read.state, read.provider_code) == (
        CallState.FAILED,
        "ciencia_nao_confirmada",
    )
    assert world.calls()[0].state == CallState.UNCERTAIN
    with tenant_context(world.tenant_id):
        assert not CycleEvent.objects.filter(type="ciencia_registrada").exists()
        assert not CycleException.objects.filter(reason_code=FOLLOW_UP).exists()


def _moved_link(call: ProviderCall) -> None:
    twin = ClientProviderLink.objects.get(pk=call.link_id)
    twin.connection = ProviderConnection.objects.create(
        tenant_id=call.tenant_id,
        provider="focus",
        environment="homologacao",
        secret_ref=twin.connection.secret_ref,
        status="ativa",
    )
    twin.pk, twin._state.adding = None, True
    twin.save()
    ProviderCall.objects.filter(pk=call.pk).update(link=twin)


OTHER = request_digest(ProviderRequest(subject=key(2), query=(("cnpj", CLIENT),)))
BINDINGS: dict[str, Callable[[ProviderCall, UUID], object]] = {
    "unbound-record": lambda call, _read: CienciaRecord.objects.update(read_call=None),
    "record-environment": lambda call, _read: CienciaRecord.objects.update(
        environment="homologacao"
    ),
    "unstarted-write": lambda call, _read: ProviderCall.objects.filter(
        pk=call.pk
    ).update(dispatch_started_at=None),
    "write-link": lambda call, _read: _moved_link(call),
    "write-environment": lambda call, _read: ProviderCall.objects.filter(
        pk=call.pk
    ).update(environment="homologacao"),
    "connection-environment": lambda call, _read: ProviderConnection.objects.update(
        environment="homologacao"
    ),
    "request-digest": lambda call, read: ProviderCall.objects.filter(pk=read).update(
        request_digest=OTHER
    ),
    "request-key": lambda call, read: ProviderCall.objects.filter(pk=read).update(
        request_key=_read_key(call, 2)
    ),
    "effect-key": lambda call, read: ProviderCall.objects.filter(pk=read).update(
        business_effect_key=digest(call.business_effect_key, "readback", "2")
    ),
    "write-effect": lambda call, read: (
        ProviderCall.objects.filter(pk=call.pk).update(business_effect_key=OTHER),
        ProviderCall.objects.filter(pk=read).update(
            business_effect_key=digest(OTHER, "readback", "1")
        ),
    ),
}


@pytest.mark.parametrize("edit", list(BINDINGS))
def test_a_read_off_its_historical_target_is_refused_before_any_byte(
    world: CienciaWorld,
    settings: SettingsWrapper,
    monkeypatch: pytest.MonkeyPatch,
    edit: str,
) -> None:
    """A stored row moves between the reservation and the claim: claim refuses."""
    call = _uncertain(world, monkeypatch)
    claim = call_protocol.claim

    def claim_after_edit(tenant_id: UUID, read: UUID) -> object:
        with tenant_context(tenant_id):
            BINDINGS[edit](call, read)
        return claim(tenant_id, read)

    monkeypatch.setattr(call_protocol, "claim", claim_after_edit)
    with FakeFocus((provider_state(),)) as fake:
        settings.FOCUS_FAKE_ORIGIN = fake.origin
        assert world.reconcile(call) is False
    assert fake.requests == []
    (read,) = world.calls(operation="FC-CIE-R")
    assert (read.state, read.attempts, read.dispatch_started_at) == (
        CallState.RESERVED,
        0,
        None,
    )
    assert [row.call_id for row in provider_journal.read(world.tenant_id)] == [call.pk]


MOVED = "99888777000166"


def _lose_guard(_call: ProviderCall, _read: UUID, adapter: CienciaAdapter) -> None:
    adapter.guard.connection.close()  # the session is lost, as in the capture sweep


def _move_request(call: ProviderCall, read: UUID, _adapter: CienciaAdapter) -> None:
    query = (("cnpj", MOVED), ("completa", "1"))
    moved = request_digest(ProviderRequest(subject=key(1), query=query))
    with tenant_context(call.tenant_id):
        ClientCompany.objects.filter(pk=call.client_id).update(cnpj=MOVED)
        ProviderCall.objects.filter(pk=read).update(request_digest=moved)


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        (_lose_guard, ("CaptureLockLostError(", CallState.STARTED)),
        (_move_request, ("False", CallState.FAILED)),
    ],
    ids=["guard-lost", "request-moved"],
)
def test_a_read_no_longer_owned_or_exact_at_its_send_sends_no_byte(
    world: CienciaWorld,
    settings: SettingsWrapper,
    monkeypatch: pytest.MonkeyPatch,
    change: Callable[[ProviderCall, UUID, CienciaAdapter], None],
    expected: tuple[str, str],
) -> None:
    call = _uncertain(world, monkeypatch)
    perform = call_protocol.perform

    def perform_after(ticket: Claim, adapter: CienciaAdapter) -> CallResult:
        change(call, ticket.call_id, adapter)
        return perform(ticket, adapter)

    monkeypatch.setattr(call_protocol, "perform", perform_after)
    with FakeFocus((provider_state(),)) as fake:
        settings.FOCUS_FAKE_ORIGIN = fake.origin
        result = world.reconcile(call)
    refusal, state = expected
    assert fake.requests == []
    assert repr(result).startswith(refusal), result
    (read,) = world.calls(operation="FC-CIE-R")
    assert (read.state, read.attempts) == (state, 1)


def test_an_unsuccessful_read_is_never_reused_and_a_pending_one_is(
    world: CienciaWorld, settings: SettingsWrapper, monkeypatch: pytest.MonkeyPatch
) -> None:
    call = _uncertain(world, monkeypatch)
    acquire = SharedTokenRateLimiter.acquire
    replies = (Reply(reset=True), provider_state(manifestation=None), provider_state())
    with FakeFocus(replies) as fake:
        settings.FOCUS_FAKE_ORIGIN = fake.origin
        assert world.reconcile(call) is False  # 1: reset, uncertain
        monkeypatch.setattr(SharedTokenRateLimiter, "acquire", lambda *_: False)
        assert world.reconcile(call) is False  # 2: pending, unsent
        monkeypatch.setattr(SharedTokenRateLimiter, "acquire", acquire)
        assert world.reconcile(call) is False  # 2 again: unattributable
        assert world.reconcile(call) is True  # 3: attributable
        assert world.reconcile(call) is True  # 3 again, without a GET
    assert [request.method for request in fake.requests] == ["GET"] * 3
    reads = world.calls(operation="FC-CIE-R")
    assert {read.request_key: (read.state, read.attempts) for read in reads} == {
        _read_key(call, 1): (CallState.UNCERTAIN, 1),
        _read_key(call, 2): (CallState.FAILED, 1),
        _read_key(call, 3): (CallState.SUCCESS, 1),
    }
    with tenant_context(world.tenant_id):
        record = CienciaRecord.objects.get(call=call)
    assert record.read_sequence == 3
    assert record.read_call_id == next(
        read.pk for read in reads if read.request_key == _read_key(call, 3)
    )
    assert world.calls()[0].state == CallState.RECONCILED  # only by the third read


def test_a_write_that_failed_its_own_start_is_never_read(
    world: CienciaWorld, settings: SettingsWrapper, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.documents = world.documents[:1]
    world.queued()
    (call,) = world.calls()
    with tenant_context(world.tenant_id):
        ProviderCall.objects.filter(pk=call.pk).update(business_effect_key=OTHER)
    (call,) = world.calls()
    assert type(outcome(lambda: world.start(call))).__name__ == "JournalError"
    monkeypatch.setattr(timezone, "now", lambda: START + timedelta(hours=1))
    assert call_protocol.claim(world.tenant_id, call.pk) is None
    with FakeFocus((provider_state(),)) as fake:
        settings.FOCUS_FAKE_ORIGIN = fake.origin
        refused = world.reconcile(call)
    assert fake.requests == []
    assert type(refused).__name__ == "JournalError", refused


@pytest.mark.parametrize(
    ("reply", "state"),
    [(Reply(body=b"{}"), CallState.UNCERTAIN), (accepted(), CallState.SUCCESS)],
    ids=["unconfirmed", "registered"],
)
def test_the_adapter_settles_a_ciencia_post_by_its_event_contract(
    world: CienciaWorld, settings: SettingsWrapper, reply: Reply, state: str
) -> None:
    world.documents = world.documents[:1]
    world.queued()
    (call,) = world.calls()
    with FakeFocus((reply,)) as fake:
        settings.FOCUS_FAKE_ORIGIN = fake.origin
        result = outcome(lambda: world.post(call))
    assert getattr(result, "state", result) == state
    assert [request.method for request in fake.requests] == ["POST"]
    assert world.calls()[0].state == state
    assert [
        (row.result.state, row.result.http_status)
        for row in provider_journal.read(world.tenant_id)
        if row.result is not None
    ] == [(state, 200)]


# 22-10b: confirmation by exact GET, through the real `reconcile_ciencia`. `post`
# stands for 22-11's POST; P1's import-verified day stays until 22-11 (answer 2).


def _ticking(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every reading of the clock is a later instant, so each row keeps its own."""
    ticks = count(1)
    monkeypatch.setattr(
        timezone, "now", lambda: START + timedelta(microseconds=next(ticks))
    )


def _posted(world: CienciaWorld, monkeypatch: pytest.MonkeyPatch) -> ProviderCall:
    world.documents = world.documents[:1]
    world.queued()
    _ticking(monkeypatch)
    return world.calls()[0]


def _record(call: ProviderCall) -> CienciaRecord:
    with tenant_context(call.tenant_id):
        return CienciaRecord.objects.get(call=call)


def _due(world: CienciaWorld) -> list[date | None]:
    with tenant_context(world.tenant_id):
        return list(
            CycleException.objects.filter(reason_code=FOLLOW_UP).values_list(
                "due_on", flat=True
            )
        )


ATTEMPT = ("attempt_id", "attempt_number", "fence", "outcome", "http_status")
SETTLED = ("provider_code", "billed", "response_digest", "settled_microbrl")


def test_reset_after_post_stays_uncertain_without_retry_then_get_reconciles(
    world: CienciaWorld, settings: SettingsWrapper, monkeypatch: pytest.MonkeyPatch
) -> None:
    call = _posted(world, monkeypatch)
    with FakeFocus((Reply(reset=True), provider_state())) as fake:
        settings.FOCUS_FAKE_ORIGIN = fake.origin
        assert getattr(world.post(call), "state", None) == CallState.UNCERTAIN
        uncertain, before = world.calls()[0], _record(call)
        assert world.reconcile(call) is True
        assert world.reconcile(call) is True  # reconciled: no second GET, no POST
    assert [request.method for request in fake.requests] == ["POST", "GET"]
    (read,) = world.calls(operation="FC-CIE-R")
    original, record = world.calls()[0], _record(call)
    assert (original.state, original.provider_code, original.attempts) == (
        CallState.RECONCILED,
        "ciencia_por_get",
        1,
    )
    assert original.version == uncertain.version + 1
    assert (record.confirmed_at, record.verified_at, record.authorized_on) == (
        read.finalized_at,
        read.finalized_at,
        date(2026, 9, 16),
    )
    assert (record.read_call_id, record.version) == (read.pk, before.version + 1)
    with tenant_context(world.tenant_id):
        attempts = list(
            ProviderCallAttempt.objects.filter(
                call=call, observation="reconciliation"
            ).values_list(*ATTEMPT, *SETTLED)
        )
        reservations = ProviderReservation.objects.filter(call=call)
        held = list(reservations.values_list("state", flat=True))
        events = CycleEvent.objects.filter(type="ciencia_registrada").count()
        keys = [
            row["chave"]
            for internal in ExceptionInternal.objects.filter(
                exception__reason_code=FOLLOW_UP
            )
            for row in internal.manifestation_documents
        ]
        barriers = ProviderEffectBarrier.objects.filter(call=call).count()
    expected = (read.pk, 1, original.fence, CallState.RECONCILED, 200)
    assert attempts == [(*expected, "ciencia_por_get", "nao", read.response_digest, 0)]
    # Focus settles every attempt unbilled; one event, one duty and one barrier.
    assert (held, events, keys, barriers) == (["released"], 1, [key(1)], 1)
    assert _due(world) == [date(2026, 12, 15)]


def test_a_registered_post_is_verified_by_its_later_get_without_settling_again(
    world: CienciaWorld, settings: SettingsWrapper, monkeypatch: pytest.MonkeyPatch
) -> None:
    call = _posted(world, monkeypatch)
    token = company_token(world.capture.link)
    assert token is not None
    with FakeFocus((accepted(), provider_state())) as fake:
        settings.FOCUS_FAKE_ORIGIN = fake.origin
        assert getattr(world.post(call), "state", None) == CallState.SUCCESS
        posted, before = world.calls()[0], _record(call)
        assert world.reconcile(call) is True
        with token_guard(token):  # verified: true with the token held, and no I/O
            assert world.reconcile(call) is True
    assert [request.method for request in fake.requests] == ["POST", "GET"]
    (read,) = world.calls(operation="FC-CIE-R")
    original, record = world.calls()[0], _record(call)
    assert (original.state, original.version) == (CallState.SUCCESS, posted.version)
    assert (before.confirmed_at is not None, before.verified_at) == (True, None)
    assert (record.confirmed_at, record.verified_at, record.authorized_on) == (
        before.confirmed_at,
        read.finalized_at,
        date(2026, 9, 16),
    )
    assert (record.version, record.cycle_exception_id) == (
        before.version + 1,
        before.cycle_exception_id,
    )
    with tenant_context(world.tenant_id):
        assert not ProviderCallAttempt.objects.filter(observation="reconciliation")
    assert _due(world) == [date(2026, 12, 15)]  # the GET's day replaced the issue date


@pytest.mark.parametrize(
    "dates",
    [
        (None, AUTHORIZATION_AT, date(2026, 9, 16)),
        (date(2026, 9, 17), AUTHORIZATION_AT, date(2026, 9, 16)),
        (date(2026, 9, 17), None, date(2026, 9, 17)),
        (None, None, None),
    ],
    ids=["read-day", "read-day-first", "known-day-kept", "no-day"],
)
def test_the_reads_authorization_day_dates_the_duty_and_an_absent_one_keeps_it(
    world: CienciaWorld,
    settings: SettingsWrapper,
    monkeypatch: pytest.MonkeyPatch,
    dates: tuple[date | None, str | None, date | None],
) -> None:
    known, observed, day = dates
    call = _uncertain(world, monkeypatch)
    with tenant_context(world.tenant_id):  # as a later full XML sets it (P4)
        CienciaRecord.objects.update(authorized_on=known)
    with FakeFocus((provider_state(authorized_at=observed),)) as fake:
        settings.FOCUS_FAKE_ORIGIN = fake.origin
        assert world.reconcile(call) is True
    assert _record(call).authorized_on == day
    assert _due(world) == [(day or date(2026, 9, 15)) + timedelta(days=90)]


def _verified_meanwhile(world: CienciaWorld, monkeypatch: pytest.MonkeyPatch) -> None:
    """Another confirmation lands between the command's check and its read."""
    api = ciencia_api()
    token = vars(api).get("company_token")

    def confirm_first(link: ClientProviderLink) -> str | None:
        with tenant_context(world.tenant_id):
            CienciaRecord.objects.update(verified_at=START)
        assert token is not None
        found: str | None = token(link)
        return found

    monkeypatch.setattr(api, "company_token", confirm_first, raising=False)


GUARDS: dict[str, tuple[bool | type[RuntimeError], str]] = {
    "in-flight": (False, CallState.STARTED),
    "reconciled": (True, CallState.RECONCILED),
    "in-transaction": (RuntimeError, CallState.QUEUED),
    "no-token": (False, CallState.UNCERTAIN),
    "token-held": (False, CallState.UNCERTAIN),
    "verified-meanwhile": (True, CallState.UNCERTAIN),
}


@pytest.mark.parametrize("guard", list(GUARDS))
def test_reconciliation_settles_its_preconditions_without_any_io(
    world: CienciaWorld,
    settings: SettingsWrapper,
    monkeypatch: pytest.MonkeyPatch,
    guard: str,
) -> None:
    expected, state = GUARDS[guard]
    world.documents = world.documents[:1]
    world.queued()
    (call,) = world.calls()
    if state == CallState.STARTED:  # its lease is live: the POST may be in flight
        world.start(call)
    elif state != CallState.QUEUED:
        world.uncertain(call, monkeypatch)
    token = company_token(world.capture.link)
    assert token is not None
    with tenant_context(world.tenant_id):
        if guard == "reconciled":  # the call's state alone answers
            ProviderCall.objects.filter(pk=call.pk).update(state=state)
        elif guard == "no-token":  # no company secret outside the fake environment
            ProviderConnection.objects.update(environment="homologacao")
    if guard == "verified-meanwhile":
        _verified_meanwhile(world, monkeypatch)
    held = token_guard(token) if guard == "token-held" else nullcontext()
    atomic = transaction.atomic() if guard == "in-transaction" else nullcontext()
    with FakeFocus((provider_state(),)) as fake, held, atomic:
        settings.FOCUS_FAKE_ORIGIN = fake.origin
        result = world.reconcile(call)
    assert (result if isinstance(expected, bool) else type(result)) is expected, result
    assert (fake.requests, world.calls(operation="FC-CIE-R")) == ([], [])
    assert world.calls()[0].state == state


@pytest.mark.parametrize("evidence", ["failed-read", "moved-target", "the-write"])
def test_only_the_records_own_successful_read_confirms_it(
    world: CienciaWorld,
    settings: SettingsWrapper,
    monkeypatch: pytest.MonkeyPatch,
    evidence: str,
) -> None:
    """The evidence changes between the GET and its confirmation (a wrapper seam)."""
    if evidence == "the-write":
        call = _posted(world, monkeypatch)
        replies = (accepted(), provider_state())
    else:
        call = _uncertain(world, monkeypatch)
        unattributable = provider_state(manifestation=None)
        replies = (
            unattributable if evidence == "failed-read" else provider_state(),
            provider_state(),
        )
    api = ciencia_api()
    keep = vars(api).get("keep_confirmation")

    def swapped(tenant_id: UUID, original: UUID, read: UUID, proof: object) -> None:
        with tenant_context(tenant_id):
            if evidence == "failed-read":  # the record's earlier read, which failed
                read = ProviderCall.objects.get(request_key=_read_key(call, 1)).pk
            elif evidence == "the-write":  # the registered write itself
                read = original
            else:  # a newer read took the record over
                CienciaRecord.objects.update(read_call=None)
        assert keep is not None
        keep(tenant_id, original, read, proof)

    with FakeFocus(replies) as fake:
        settings.FOCUS_FAKE_ORIGIN = fake.origin
        if evidence == "the-write":
            world.post(call)
        elif evidence == "failed-read":
            assert world.reconcile(call) is False
        before = world.calls()[0].state
        with monkeypatch.context() as seam:
            seam.setattr(api, "keep_confirmation", swapped, raising=False)
            refused = world.reconcile(call)
        assert (_record(call).verified_at, world.calls()[0].state) == (None, before)
        assert world.reconcile(call) is True  # by its own read: no further GET
    moved = evidence == "moved-target"
    assert isinstance(refused, ValueError if moved else ProviderCall.DoesNotExist)
    assert not moved or str(refused) == "ciencia_read_target_changed"
    assert len(fake.requests) == 2
    assert _record(call).verified_at is not None


def test_a_read_whose_guard_was_lost_after_the_get_confirms_nothing(
    world: CienciaWorld, settings: SettingsWrapper, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The token's session is lost after the GET (as test_capture_sweep.py:195)."""
    call = _uncertain(world, monkeypatch)
    perform = call_protocol.perform

    def perform_then_lose(ticket: Claim, adapter: CienciaAdapter) -> CallResult:
        result = perform(ticket, adapter)
        adapter.guard.connection.close()
        return result

    with FakeFocus((provider_state(),)) as fake:
        settings.FOCUS_FAKE_ORIGIN = fake.origin
        with monkeypatch.context() as lost:
            lost.setattr(call_protocol, "perform", perform_then_lose)
            refused = world.reconcile(call)
        assert (_record(call).verified_at, world.calls()[0].state) == (
            None,
            CallState.UNCERTAIN,
        )
        assert world.reconcile(call) is True  # a held guard confirms the stored read
    assert isinstance(refused, CaptureLockLostError), refused
    assert [request.method for request in fake.requests] == ["GET"]
    assert world.calls()[0].state == CallState.RECONCILED


def test_a_read_that_crashed_after_its_start_is_never_trusted_and_read_anew(
    world: CienciaWorld, settings: SettingsWrapper, monkeypatch: pytest.MonkeyPatch
) -> None:
    call = _uncertain(world, monkeypatch)

    def crash(*_: object) -> bool:
        message = "simulated_after_get"
        raise RuntimeError(message)

    with FakeFocus((provider_state(), provider_state())) as fake:
        settings.FOCUS_FAKE_ORIGIN = fake.origin
        with monkeypatch.context() as crashed:
            crashed.setattr(call_protocol, "finalize", crash)
            assert isinstance(world.reconcile(call), RuntimeError)
        monkeypatch.setattr(timezone, "now", lambda: START + timedelta(hours=2))
        assert world.reconcile(call) is False  # the lapsed read is quarantined, unsent
        assert world.reconcile(call) is True  # and the next ordinal reads again
    assert [request.method for request in fake.requests] == ["GET", "GET"]
    reads = world.calls(operation="FC-CIE-R")
    assert [(read.request_key, read.state) for read in reads] == [
        (_read_key(call, 1), CallState.UNCERTAIN),
        (_read_key(call, 2), CallState.SUCCESS),
    ]
    assert world.calls()[0].state == CallState.RECONCILED
