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
from datetime import UTC, date, datetime, timedelta
from typing import TYPE_CHECKING

import pytest
from django.core.files.storage import default_storage
from django.utils import timezone

from apps.clients.models import ClientCompany
from apps.core.tenancy import tenant_context
from apps.cycles.models import CycleEvent, ExceptionInternal, InternalNote
from apps.cycles.models import Exception as CycleException
from apps.cycles.services.exceptions import transition_exception
from apps.integrations import call_dispatch, call_protocol, provider_journal
from apps.integrations.call_models import CallState, ProviderCall
from apps.integrations.ciencia_models import CienciaRecord
from apps.integrations.focus.adapter import request_digest
from apps.integrations.focus.capture_lock import SharedTokenRateLimiter
from apps.integrations.focus.capture_wire import digest, response_key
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
    FOLLOW_UP,
    CienciaWorld,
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


# 22-10a: the exact historical read. `CienciaWorld.read` stands for 22-10b's
# `reconcile_ciencia` up to its GET (it reads and never confirms), `uncertain` for
# a crash after the start and `post` for 22-11's POST; each resolves the new module
# at call time, so a parent fails on these assertions.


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
        assert outcome(lambda: world.read(call)) is True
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
        None,
    )
    assert (original.state, original.attempts) == (CallState.UNCERTAIN, 1)
    journal = provider_journal.read(world.tenant_id)
    assert sorted(
        (row.result and row.result.state for row in journal if row.call_id == read.pk),
        key=str,
    ) == [None, CallState.SUCCESS]
    # A read is never itself a write to reconcile.
    assert isinstance(outcome(lambda: world.read(read)), ProviderCall.DoesNotExist)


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
        assert outcome(lambda: world.read(call)) is False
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
        assert outcome(lambda: world.read(call)) is False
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
        result = outcome(lambda: world.read(call))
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
        assert outcome(lambda: world.read(call)) is False  # 1: reset, uncertain
        monkeypatch.setattr(SharedTokenRateLimiter, "acquire", lambda *_: False)
        assert outcome(lambda: world.read(call)) is False  # 2: pending, unsent
        monkeypatch.setattr(SharedTokenRateLimiter, "acquire", acquire)
        assert outcome(lambda: world.read(call)) is False  # 2 again: unattributable
        assert outcome(lambda: world.read(call)) is True  # 3: attributable
        assert outcome(lambda: world.read(call)) is True  # 3 again, without a GET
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
        refused = outcome(lambda: world.read(call))
    assert fake.requests == []
    assert type(refused).__name__ == "JournalError", refused
