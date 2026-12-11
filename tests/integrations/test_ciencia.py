"""Ciencia dates, and the owned per-key duty of every proven registration.

The 22-05 date basis is resolved inside each test, not at collection, so a parent
without it fails on this contract's assertion instead of an import error. The 22-08
witnesses register each key through the worker (`CienciaWorld.registered`), whose
own GET reads it back.
"""

from __future__ import annotations

import importlib
import importlib.util
import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from copy import copy
from datetime import UTC, date, datetime, timedelta
from hashlib import sha256
from itertools import count
from typing import TYPE_CHECKING
from uuid import uuid4

import pytest
from django.core.files.storage import default_storage
from django.db import connection, connections, transaction
from django.utils import timezone

from apps.clients.models import ClientCompany
from apps.core.tenancy import tenant_context
from apps.cycles.effects.manifest import canonicalize
from apps.cycles.models import (
    ActionProposal,
    CycleEvent,
    ExceptionInternal,
    InternalNote,
)
from apps.cycles.models import Exception as CycleException
from apps.cycles.services.cycle import open_cycle
from apps.cycles.services.exceptions import transition_exception
from apps.integrations import call_dispatch, call_protocol, provider_journal
from apps.integrations.budget_models import ProviderReservation
from apps.integrations.call_contracts import IntentConflictError
from apps.integrations.call_models import (
    CallState,
    ProviderCall,
    ProviderCallAttempt,
    ProviderEffectBarrier,
)
from apps.integrations.ciencia_models import CienciaRecord
from apps.integrations.focus import ciencia_recovery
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
from apps.integrations.transport import ProviderTransport
from apps.integrations.transport_types import ProviderRequest
from tests.briefing.provider_fixtures import second_client
from tests.cycles.cycle_fixtures import PERIOD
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
    worker,
)
from tests.obligations.fiscal_fixtures import CLIENT

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path
    from types import ModuleType
    from uuid import UUID

    from pytest_django.fixtures import SettingsWrapper

    from apps.integrations.call_contracts import CallResult, Claim
    from apps.integrations.call_dispatch import Dispatch
    from apps.integrations.focus.capture_lock import TokenGuard
    from apps.integrations.focus.ciencia_wire import CienciaAdapter
    from apps.integrations.journal_schema import JournalRecord
    from apps.integrations.transport_types import ProviderResponse

pytestmark = pytest.mark.django_db(transaction=True)

DATES_MODULE = "apps.obligations.fiscal_dates"
FIRST_KEY_GET = f"/v2/nfes_recebidas/{key(1)}?cnpj={CLIENT}&completa=1"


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


def _single(world: CienciaWorld) -> tuple[ModuleType, ActionProposal]:
    world.documents = world.documents[:1]
    return worker(), world.queued()


def _batch(api: ModuleType, world: CienciaWorld, proposal: ActionProposal) -> None:
    """One worker pass over the batch; a product exception fails here, as a value."""
    assert outcome(lambda: api.process_batch(world.tenant_id, proposal.pk)) is None


def test_registered_keys_own_one_follow_up_and_a_replay_adds_nothing(
    world: CienciaWorld, settings: SettingsWrapper, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The worker POSTs each key once and reads it back (22-11a; ref TC :123-:198)."""
    api = worker()
    proposal = world.queued()
    calls = world.calls()
    # Key 3 is proved first, then the batch; the entries are still kept in key order.
    chave = {row.current_revision_id: row.document_key for row in world.documents}
    third = next(call for call in calls if chave[call.fiscal_revision_id] == key(3))
    order = (3, 1, 2)
    _ticking(monkeypatch)
    replies = tuple(r for i in order for r in (accepted(), provider_state(i)))
    with FakeFocus(replies) as fake:
        settings.FOCUS_FAKE_ORIGIN = fake.origin
        alone = outcome(lambda: api.process_registration(world.tenant_id, third.pk))
        _batch(api, world, proposal)
        followup, entries = _entries(world)
        _batch(api, world, proposal)
        # Every key again, under a later clock: nothing is sent or materialized.
        monkeypatch.setattr(timezone, "now", lambda: START + timedelta(days=1))
        _batch(api, world, proposal)
    assert alone is None, alone
    assert [(row.method, row.path.split("?")[0]) for row in fake.requests] == [
        route
        for index in order
        for route in (
            ("POST", f"/v2/nfes_recebidas/{key(index)}/manifesto"),
            ("GET", f"/v2/nfes_recebidas/{key(index)}"),
        )
    ]
    posts = [json.loads(row.body) for row in fake.requests if row.method == "POST"]
    assert posts == [{"tipo": "ciencia"}] * 3
    replayed, replayed_entries = _entries(world)
    assert (replayed.pk, replayed.version) == (followup.pk, followup.version)
    assert replayed_entries == entries
    journal = provider_journal.read(world.tenant_id)
    reads = {str(row.pk): row.finalized_at for row in world.calls(operation="FC-CIE-R")}
    with tenant_context(world.tenant_id):
        records = {
            str(record.call_id): record
            for record in CienciaRecord.objects.filter(call__proposal_id=proposal.pk)
        }
        internal = ExceptionInternal.objects.get(exception=followup)
        events = list(CycleEvent.objects.filter(type="ciencia_registrada"))
        barriers = list(
            ProviderEffectBarrier.objects.values_list("call_id", "business_effect_key")
        )
    keyed = {record.document_key: record for record in records.values()}
    assert followup.subject_ref == proposal.pk
    assert followup.owner_id == world.graph.engagement.responsible_id
    assert followup.client_visible is False
    assert (followup.due_on, followup.review_on) == (date(2026, 12, 15), None)
    assert entries == [
        {
            "record_id": str(keyed[key(index)].pk),
            "chave": key(index),
            "authorized_on": "2026-09-16",
            "basis_date": "2026-09-16",
            "deadline_basis": "authorization",
            "deadline": "2026-12-15",
            "general_deadline": "2026-12-15",
            "deadline_rule": "general_90_days",
            "resolution": None,
            "resolved_by": None,
            "resolved_at": None,
        }
        for index in range(1, 4)
    ]
    assert internal.evidence_refs == sorted(records)
    assert {row.cycle_exception_id for row in records.values()} == {followup.pk}
    for call in world.calls():  # one start and one result; the write's own proof
        record = records[str(call.pk)]
        receipts = [row.result for row in journal if row.call_id == call.pk]
        assert sorted((row and row.state for row in receipts), key=str) == [
            None,
            CallState.SUCCESS,
        ]
        assert (call.state, call.attempts) == (CallState.SUCCESS, 1)
        assert _dispatch_pair_state(call, journal) == CallState.SUCCESS
        assert (record.confirmed_at, record.verified_at) == (
            call.finalized_at,
            reads[str(record.read_call_id)],
        )
    assert sorted(barriers) == sorted((c.pk, c.business_effect_key) for c in calls)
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


@pytest.mark.parametrize("first", ["proof", "read"])
def test_a_proof_after_a_crash_keeps_the_first_confirmation_time(
    world: CienciaWorld,
    settings: SettingsWrapper,
    monkeypatch: pytest.MonkeyPatch,
    first: str,
) -> None:
    """The POST registered, then the worker crashed before its proof (KR-2, KR-1).

    A later pass proves the key at its write's own finalization; when the exact
    GET confirmed it first, the read's time stays.
    """
    api, proposal = _single(world)

    def crash(*_: object) -> None:
        message = "simulated_after_finalize"
        raise RuntimeError(message)

    with FakeFocus((accepted(), provider_state())) as fake:
        settings.FOCUS_FAKE_ORIGIN = fake.origin
        with monkeypatch.context() as crashed:
            crashed.setattr(api, "keep_registered", crash)
            refused = outcome(lambda: api.process_batch(world.tenant_id, proposal.pk))
        (call,) = world.calls()
        assert (call.state, _record(call).confirmed_at) == (CallState.SUCCESS, None)
        monkeypatch.setattr(timezone, "now", lambda: START + timedelta(days=1))
        if first == "read":
            assert world.reconcile(call) is True
        monkeypatch.setattr(timezone, "now", lambda: START + timedelta(days=2))
        _batch(api, world, proposal)
    assert isinstance(refused, RuntimeError), refused
    assert [request.method for request in fake.requests] == ["POST", "GET"]
    (read,) = world.calls(operation="FC-CIE-R")
    record = _record(call)
    confirmed = read.finalized_at if first == "read" else call.finalized_at
    assert (record.confirmed_at, record.verified_at) == (confirmed, read.finalized_at)
    assert (call.finalized_at, read.finalized_at) == (
        START,
        START + timedelta(days=2 if first == "proof" else 1),
    )
    assert _due(world) == [date(2026, 12, 15)]


def test_a_record_naming_another_clients_cycle_opens_no_duty_there(
    world: CienciaWorld, settings: SettingsWrapper, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A stored edit names another client's open cycle before the proof (MZ-3)."""
    api, proposal = _single(world)
    other = second_client(world.graph)
    with tenant_context(world.tenant_id):
        foreign = open_cycle(
            world.graph.actor,
            other.engagement.pk,
            PERIOD,
            other.definition.pk,
            idempotency_key="ciencia-another-clients-cycle",
        ).id
    keep = api.keep_registered

    def moved(tenant_id: UUID, call_id: UUID) -> None:
        with tenant_context(tenant_id):
            CienciaRecord.objects.update(cycle_ref=foreign)
        keep(tenant_id, call_id)

    monkeypatch.setattr(api, "keep_registered", moved)
    with FakeFocus((accepted(), provider_state())) as fake:
        settings.FOCUS_FAKE_ORIGIN = fake.origin
        _batch(api, world, proposal)
    record = _record(world.calls()[0])
    assert (record.cycle_exception_id, record.issue_id is not None) == (None, True)
    with tenant_context(world.tenant_id):
        assert not CycleException.objects.filter(cycle_id=foreign).exists()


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


def _professional_annex_ii(world: CienciaWorld) -> None:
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


def test_professional_annex_ii_note_shortens_the_unconditional_followup(
    world: CienciaWorld,
) -> None:
    _professional_annex_ii(world)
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
# (`CienciaWorld.reconcile`); `uncertain` stands for a crash after the start, and the
# worker POSTs. Each resolves the module at call time, so a parent fails on these
# assertions.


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


READBACK_MISMATCHES = ("absent", "different_key", "different_client")


@pytest.mark.parametrize(
    "reading",
    [*READBACK_MISMATCHES, *(f"reset-{n}" for n in READBACK_MISMATCHES)],
)
def test_get_without_attributable_ciencia_never_certifies_or_reposts(
    world: CienciaWorld,
    settings: SettingsWrapper,
    monkeypatch: pytest.MonkeyPatch,
    reading: str,
) -> None:
    reset = reading.startswith("reset-")
    if reset:
        api, proposal = _single(world)
        (call,) = world.calls()
    else:
        call = _uncertain(world, monkeypatch)
    observed = {
        "absent": provider_state(manifestation=None),
        "different_key": provider_state(index=2),
        "different_client": provider_state(recipient="11444777000161"),
    }[reading.removeprefix("reset-")]
    with FakeFocus((Reply(reset=True), observed) if reset else (observed,)) as fake:
        settings.FOCUS_FAKE_ORIGIN = fake.origin
        if reset:
            _batch(api, world, proposal)
        assert world.reconcile(call) is False
        if reset:
            _batch(api, world, proposal)
    assert [request.method for request in fake.requests] == (
        ["POST", "GET"] if reset else ["GET"]
    )
    if reset:
        assert fake.requests[-1].path == FIRST_KEY_GET
        (persisted,) = world.calls()
        assert (persisted.pk, persisted.attempts) == (call.pk, 1)
        record = _record(persisted)
        assert (record.verified_at, record.cycle_exception_id) == (None, None)
    (read,) = world.calls(operation="FC-CIE-R")
    assert (read.state, read.provider_code) == (
        CallState.FAILED,
        "ciencia_nao_confirmada",
    )
    assert world.calls()[0].state == CallState.UNCERTAIN
    with tenant_context(world.tenant_id):
        assert not CycleEvent.objects.filter(type="ciencia_registrada").exists()
        assert not CycleException.objects.filter(reason_code=FOLLOW_UP).exists()


def _dispatch_pair_state(call: ProviderCall, journal: list[JournalRecord]) -> str:
    rows = [r for r in journal if r.call_id == call.pk]
    start, end = sorted(rows, key=lambda row: row.result is not None)
    assert start.result is None
    assert end.result is not None
    assert call.dispatch_started_at == start.occurred_at
    assert start.attempt_id == end.attempt_id
    return end.result.state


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
    failed = _registration(world, call)
    assert type(failed).__name__ == "JournalError", failed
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
    with FakeFocus((reply, provider_state())) as fake:
        settings.FOCUS_FAKE_ORIGIN = fake.origin
        result = _registration(world, call)
    assert result is None, result
    registered = state == CallState.SUCCESS  # only a registered POST is read back
    methods = [request.method for request in fake.requests]
    assert methods == ["POST", "GET"][: 1 + registered]
    assert world.calls()[0].state == state
    assert [
        (row.result.state, row.result.http_status)
        for row in provider_journal.read(world.tenant_id)
        if row.result is not None and row.call_id == call.pk
    ] == [(state, 200)]


# 22-10b: confirmation by exact GET, through the real `reconcile_ciencia`; the worker
# POSTs, and its own GET reads a registered key back (22-11b closes P1).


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


def _registration(world: CienciaWorld, call: ProviderCall) -> object:
    """One worker pass over one key: None, or its refusal as a value."""
    return outcome(lambda: worker().process_registration(world.tenant_id, call.pk))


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
    world: CienciaWorld, settings: SettingsWrapper
) -> None:
    api, proposal = _single(world)
    (call,) = world.calls()
    with FakeFocus((Reply(reset=True), provider_state())) as fake:
        settings.FOCUS_FAKE_ORIGIN = fake.origin
        assert _registration(world, call) is None
        uncertain, before = world.calls()[0], _record(call)
        assert uncertain.state == CallState.UNCERTAIN
        _batch(api, world, proposal)
        assert [row.method for row in fake.requests] == ["POST"]
        assert world.reconcile(call) is True
        assert world.reconcile(call) is True  # reconciled: no second GET, no POST
    assert [request.method for request in fake.requests] == ["POST", "GET"]
    assert fake.requests[-1].path == FIRST_KEY_GET
    journal = provider_journal.read(world.tenant_id)
    assert _dispatch_pair_state(uncertain, journal) == CallState.UNCERTAIN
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
    """The worker's own read-back verifies it; a seam sees the key just before."""
    call = _posted(world, monkeypatch)
    token = company_token(world.capture.link)
    assert token is not None
    api = worker()
    read = api._reconcile
    seen: list[tuple[ProviderCall, CienciaRecord]] = []

    def first(posted: ProviderCall, guard: TokenGuard) -> bool:
        seen.append((world.calls()[0], _record(call)))
        return bool(read(posted, guard))

    monkeypatch.setattr(api, "_reconcile", first)
    with FakeFocus((accepted(), provider_state())) as fake:
        settings.FOCUS_FAKE_ORIGIN = fake.origin
        assert _registration(world, call) is None
        with token_guard(token):  # verified: true with the token held, and no I/O
            assert world.reconcile(call) is True
    ((posted, before),) = seen
    assert posted.state == CallState.SUCCESS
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

    written = evidence == "the-write"  # the worker's own read-back meets the seam
    with FakeFocus(replies) as fake:
        settings.FOCUS_FAKE_ORIGIN = fake.origin
        if evidence == "failed-read":
            assert world.reconcile(call) is False
        before = CallState.SUCCESS if written else world.calls()[0].state
        with monkeypatch.context() as seam:
            seam.setattr(api, "keep_confirmation", swapped, raising=False)
            refused = _registration(world, call) if written else world.reconcile(call)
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


# 22-11a: the single-POST worker (ref TC :266-:490), every pass's outcome captured.


@pytest.mark.parametrize("request_bytes", ["same", "other"])
def test_permanent_barrier_refuses_a_second_request_identity_for_the_same_key(
    world: CienciaWorld, settings: SettingsWrapper, request_bytes: str
) -> None:
    api, proposal = _single(world)
    with FakeFocus((accepted(), provider_state())) as fake:
        settings.FOCUS_FAKE_ORIGIN = fake.origin
        _batch(api, world, proposal)
        original = world.calls()[0]
        duplicate = copy(original)
        duplicate.pk = uuid4()
        duplicate.request_key = sha256(
            b"another-delivery-of-the-same-ciencia"
        ).hexdigest()
        duplicate.state = CallState.QUEUED
        duplicate.version = 1
        duplicate.fence = 0
        duplicate.lease_owner = None
        duplicate.lease_until = None
        duplicate.attempts = 0
        duplicate.dispatch_started_at = None
        duplicate.finalized_at = None
        duplicate.x_request_tag = None
        duplicate.http_status = None
        duplicate.provider_code = ""
        duplicate.response_digest = ""
        duplicate.tariff_revision = ""
        duplicate.settled_microbrl = None
        if request_bytes == "other":  # a stored edit: other bytes for the same key
            duplicate.request_digest = sha256(b"other-ciencia-request").hexdigest()
        with tenant_context(world.tenant_id):
            duplicate.save(force_insert=True)
        second = outcome(
            lambda: api.process_registration(world.tenant_id, duplicate.pk)
        )
    conflict = request_bytes == "other"  # 22-11b: P-5's digest check (BB-3)
    assert isinstance(second, IntentConflictError) if conflict else second is None, (
        second
    )
    assert [request.method for request in fake.requests] == ["POST", "GET"]
    with tenant_context(world.tenant_id):
        assert (
            ProviderEffectBarrier.objects.filter(
                business_effect_key=original.business_effect_key
            ).count()
            == 1
        )
        kept = ProviderCall.objects.get(pk=duplicate.pk).state
    assert kept == (CallState.CLAIMED if conflict else CallState.UNCERTAIN), kept


def _process_in_thread(api: ModuleType, tenant_id: UUID, proposal_id: UUID) -> None:
    try:
        api.process_batch(tenant_id, proposal_id)
    finally:
        connections.close_all()


def test_another_approved_batch_for_the_same_key_hits_the_permanent_barrier(
    world: CienciaWorld,
    settings: SettingsWrapper,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    api, proposal = _single(world)
    expected_effect = sha256(
        canonicalize(
            [
                str(world.tenant_id),
                str(world.capture.link.client_id),
                world.documents[0].environment,
                "ciencia",
                world.documents[0].document_key,
            ]
        )
    ).hexdigest()
    validate_target = ciencia_recovery._validate_target
    observed: list[str] = []

    def observe_barrier(data: dict[str, object], receipt: JournalRecord) -> None:
        if receipt.operation == "FC-CIE":
            with tenant_context(receipt.tenant_id):
                barrier = ProviderEffectBarrier.objects.get(call_id=receipt.call_id)
                assert barrier.business_effect_key == expected_effect
                assert barrier.request_digest == receipt.request_digest
                observed.append(barrier.business_effect_key)
        validate_target(data, receipt)

    monkeypatch.setattr(ciencia_recovery, "_validate_target", observe_barrier)
    with FakeFocus((accepted(), provider_state())) as fake:
        settings.FOCUS_FAKE_ORIGIN = fake.origin
        _batch(api, world, proposal)
        assert observed == [expected_effect]
        second = world.queued(occurrence=2)
        calls = world.calls()
        assert len(calls) == 2
        assert calls[0].business_effect_key == calls[1].business_effect_key
        _batch(api, world, second)
    assert [request.method for request in fake.requests] == ["POST", "GET"]
    assert world.calls()[1].state == CallState.UNCERTAIN
    with tenant_context(world.tenant_id):
        assert ProviderEffectBarrier.objects.count() == 1


def test_concurrent_workers_meet_at_the_held_post_and_send_only_once(
    world: CienciaWorld, settings: SettingsWrapper
) -> None:
    api, proposal = _single(world)
    first = accepted()
    held = Reply(status=first.status, body=first.body, held=True)
    with (
        FakeFocus((held, provider_state())) as fake,
        ThreadPoolExecutor(max_workers=1) as executor,
    ):
        settings.FOCUS_FAKE_ORIGIN = fake.origin
        future = executor.submit(_process_in_thread, api, world.tenant_id, proposal.pk)
        try:
            assert fake.received.wait(5), "The first worker must reach the POST seam."
            assert fake.requests[0].method == "POST"
            _batch(api, world, proposal)
            assert len(fake.requests) == 1
        finally:
            fake.release.set()
        future.result(timeout=15)
    assert [request.method for request in fake.requests] == ["POST", "GET"]
    assert world.calls()[0].attempts == 1


def test_revision_changed_at_dispatch_invalidates_without_opening_the_socket(
    world: CienciaWorld, settings: SettingsWrapper, monkeypatch: pytest.MonkeyPatch
) -> None:
    api, proposal = _single(world)
    begin = call_protocol.begin_io
    changed: list[bool] = []

    def change_before_start(ticket: Claim) -> Dispatch:
        if not changed:
            changed.append(True)
            world.ingest_summary(total="1900.25")
        return begin(ticket)

    monkeypatch.setattr(call_protocol, "begin_io", change_before_start)
    with FakeFocus(()) as fake:
        settings.FOCUS_FAKE_ORIGIN = fake.origin
        _batch(api, world, proposal)
    assert changed == [True]
    assert fake.requests == []
    assert world.calls()[0].state == CallState.CANCELLED
    with tenant_context(world.tenant_id):
        assert ActionProposal.objects.get(pk=proposal.pk).state == "invalidada"
        assert not ProviderEffectBarrier.objects.exists()


def test_expired_queued_approval_does_not_start_a_provider_attempt(
    world: CienciaWorld,
    settings: SettingsWrapper,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    api, proposal = _single(world)
    monkeypatch.setattr(timezone, "now", lambda: START + timedelta(hours=72))
    with FakeFocus(()) as fake:
        settings.FOCUS_FAKE_ORIGIN = fake.origin
        _batch(api, world, proposal)
    assert fake.requests == []
    token = company_token(world.capture.link)
    assert token is not None  # revalidated before any shared quota was taken
    assert all(SharedTokenRateLimiter().acquire(token) for _ in range(60))
    assert world.calls()[0].attempts == 0
    assert world.calls()[0].state == CallState.CANCELLED
    with tenant_context(world.tenant_id):
        assert ActionProposal.objects.get(pk=proposal.pk).state == "invalidada"
        assert not ProviderEffectBarrier.objects.exists()


def test_shared_quota_refuses_before_a_permanent_barrier_and_resumes_unsent_work(
    world: CienciaWorld,
    settings: SettingsWrapper,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    api, proposal = _single(world)
    token = company_token(world.capture.link)
    assert token is not None
    limiter = SharedTokenRateLimiter()
    assert all(limiter.acquire(token) for _ in range(60))
    with FakeFocus((accepted(), provider_state())) as fake:
        settings.FOCUS_FAKE_ORIGIN = fake.origin
        _batch(api, world, proposal)
        assert fake.requests == []
        call = world.calls()[0]
        assert call.state == CallState.QUEUED
        assert call.attempts == 0
        with tenant_context(world.tenant_id):
            assert not ProviderEffectBarrier.objects.exists()
        monkeypatch.setattr(timezone, "now", lambda: START + timedelta(seconds=61))
        _batch(api, world, proposal)
    assert [request.method for request in fake.requests] == ["POST", "GET"]
    assert world.calls()[0].pk == call.pk
    assert world.calls()[0].attempts == 1


def test_every_provider_send_occurs_after_the_database_transaction_commits(
    world: CienciaWorld, settings: SettingsWrapper, monkeypatch: pytest.MonkeyPatch
) -> None:
    api, proposal = _single(world)
    send = ProviderTransport.send
    sent: list[bool] = []

    def assert_outside(
        transport: ProviderTransport, operation: str, request: ProviderRequest
    ) -> ProviderResponse:
        assert not connection.in_atomic_block
        sent.append(True)
        return send(transport, operation, request)

    monkeypatch.setattr(ProviderTransport, "send", assert_outside)
    with FakeFocus((accepted(), provider_state())) as fake:
        settings.FOCUS_FAKE_ORIGIN = fake.origin
        _batch(api, world, proposal)
    assert sent == [True, True]


def test_http_success_without_a_registered_event_is_not_a_success(
    world: CienciaWorld, settings: SettingsWrapper
) -> None:
    api, proposal = _single(world)
    rejected = Reply(body=b'{"status":"erro","status_sefaz":"596","tipo":"ciencia"}')
    with FakeFocus((rejected,)) as fake:
        settings.FOCUS_FAKE_ORIGIN = fake.origin
        _batch(api, world, proposal)
    assert [request.method for request in fake.requests] == ["POST"]
    assert world.calls()[0].state == CallState.FAILED
    with tenant_context(world.tenant_id):
        assert not CycleEvent.objects.filter(type="ciencia_registrada").exists()


# The worker's own guards (22-11a): each refusal is a value, and nothing is sent.
WORKER_GUARDS: dict[str, tuple[str, type[RuntimeError] | None]] = {
    "batch-in-transaction": ("batch", RuntimeError),
    "key-in-transaction": ("key", RuntimeError),
    "no-batch-in-transaction": ("none", RuntimeError),
    "no-token": ("batch", None),
    "token-held": ("batch", None),
}


@pytest.mark.parametrize("guard", list(WORKER_GUARDS))
def test_the_worker_settles_its_preconditions_without_any_io(
    world: CienciaWorld,
    settings: SettingsWrapper,
    monkeypatch: pytest.MonkeyPatch,
    guard: str,
) -> None:
    """An open transaction refuses before any write, even the cancellation of a
    lapsed approval; no company token, or one held elsewhere, leaves the key queued."""
    api, proposal = _single(world)
    (call,) = world.calls()
    entry, refusal = WORKER_GUARDS[guard]
    token = company_token(world.capture.link)
    assert token is not None
    if refusal is not None:
        monkeypatch.setattr(timezone, "now", lambda: START + timedelta(hours=72))
    if guard == "no-token":
        monkeypatch.setattr(api, "company_token", lambda _link: None)
    commands: dict[str, Callable[[], object]] = {
        "batch": lambda: api.process_batch(world.tenant_id, proposal.pk),
        "key": lambda: api.process_registration(world.tenant_id, call.pk),
        "none": lambda: api.process_batch(world.tenant_id, uuid4()),
    }
    held = token_guard(token) if guard == "token-held" else nullcontext()
    atomic = transaction.atomic() if refusal is not None else nullcontext()
    with FakeFocus((accepted(), provider_state())) as fake, held, atomic:
        settings.FOCUS_FAKE_ORIGIN = fake.origin
        result = outcome(commands[entry])
    assert type(result) is (refusal or type(None)), result
    assert fake.requests == []
    assert [(row.state, row.attempts) for row in world.calls()] == [
        (CallState.QUEUED, 0)
    ]


@pytest.mark.parametrize("seam", ["claim-held", "lease-lost", "crashed"])
def test_a_pass_that_loses_its_claim_sends_nothing_and_a_crashed_one_resumes(
    world: CienciaWorld,
    settings: SettingsWrapper,
    monkeypatch: pytest.MonkeyPatch,
    seam: str,
) -> None:
    """Between the reservation and the start: another worker's claim, or a lease
    quarantined before its start, sends nothing, and the next pass leaves the key
    uncertain; a pass that crashed after its reservation is resumed, with one POST."""
    api, proposal = _single(world)
    claim, perform = call_protocol.claim, call_protocol.perform

    def raced(tenant_id: UUID, call_id: UUID) -> Claim | None:
        if seam == "crashed":
            message = "simulated_after_reserve"
            raise RuntimeError(message)
        assert claim(tenant_id, call_id) is not None  # another worker's lease
        return claim(tenant_id, call_id)

    def lapsed(ticket: Claim, adapter: CienciaAdapter) -> CallResult:
        monkeypatch.setattr(timezone, "now", lambda: START + timedelta(hours=1))
        assert claim(ticket.tenant_id, ticket.call_id) is None  # quarantined
        return perform(ticket, adapter)

    with FakeFocus((accepted(), provider_state())) as fake:
        settings.FOCUS_FAKE_ORIGIN = fake.origin
        with monkeypatch.context() as seams:
            if seam == "lease-lost":
                seams.setattr(call_protocol, "perform", lapsed)
            else:
                seams.setattr(call_protocol, "claim", raced)
            first = outcome(lambda: api.process_batch(world.tenant_id, proposal.pk))
        monkeypatch.setattr(timezone, "now", lambda: START + timedelta(hours=2))
        _batch(api, world, proposal)  # the next pass, once every lease lapsed
    crashed = seam == "crashed"
    assert type(first) is (RuntimeError if crashed else type(None)), first
    assert [request.method for request in fake.requests] == ["POST", "GET"] * crashed
    state = CallState.SUCCESS if crashed else CallState.UNCERTAIN
    assert [(row.state, row.attempts) for row in world.calls()] == [(state, crashed)]


def test_a_batch_runs_only_its_own_queued_keys(
    world: CienciaWorld, settings: SettingsWrapper
) -> None:
    api = worker()
    documents = world.documents
    world.documents = documents[:1]
    proposal = world.queued()
    world.documents = documents[1:2]
    world.queued(occurrence=2)
    with FakeFocus((accepted(), provider_state())) as fake:
        settings.FOCUS_FAKE_ORIGIN = fake.origin
        _batch(api, world, proposal)
    assert [(row.method, row.path.split("?")[0]) for row in fake.requests] == [
        ("POST", f"/v2/nfes_recebidas/{key(1)}/manifesto"),
        ("GET", f"/v2/nfes_recebidas/{key(1)}"),
    ]
    assert [row.state for row in world.calls()] == [CallState.SUCCESS, CallState.QUEUED]
