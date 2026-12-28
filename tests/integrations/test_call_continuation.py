"""AXRM-045: an abandoned receipt is recovered by beat, never sent by it."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from datetime import timedelta
from typing import TYPE_CHECKING, Final
from uuid import UUID, uuid4

import pytest
import sentry_sdk
from celery import current_app
from django.conf import settings
from django.core.cache import cache
from django.db import connection, transaction
from django.utils import timezone

from apps.audit.models import Event
from apps.clients.models import ClientCompany
from apps.core.tenancy import tenant_context
from apps.cycles.models import Exception as CycleException
from apps.delivery.models import AutomationPause
from apps.integrations import call_protocol
from apps.integrations.budget_models import ProviderBudget, ProviderReservation
from apps.integrations.call_models import CallState, ProviderCall
from apps.integrations.models import (
    ClientProviderLink,
    IntegrationIssue,
    ProviderConnection,
)
from apps.integrations.operator_alerts import hold_serpro
from apps.integrations.serpro import payments, sweeps, tasks
from apps.integrations.serpro.pagtoweb import RECEIPT_OPERATION
from apps.obligations.models import (
    FederalConsultation,
    FederalPayment,
    SchedulerHeartbeat,
)
from apps.tenants.models import Tenant, TenantRole
from tests.fakes.provider import Reply
from tests.integrations import lock_order_support as locks
from tests.integrations import pagtoweb_support
from tests.integrations import test_call_lifecycle as lifecycle
from tests.integrations import test_call_lock_modes as modes
from tests.integrations import test_pagtoweb_locked_pages as pages
from tests.integrations.lifecycle_support import Recorder, assert_call_invariants
from tests.integrations.pagtoweb_support import World, world
from tests.integrations.pgmei_support import GuideWorld, _member, guide_world
from tests.integrations.test_federal_sweeps import cnpj
from tests.integrations.test_serpro_denials import _second_client

if TYPE_CHECKING:
    from datetime import datetime

    from pytest_django.fixtures import SettingsWrapper

    from tests.integrations.lifecycle_support import Queued

pytestmark = pytest.mark.django_db(transaction=True)
__all__ = ["guide_world", "world"]

RESUME: Final = "federal-resume-work"
JOB: Final = "resume_federal_work"
REQUEST: Final = "integrations.payment_receipt_requested"
OLD: Final = timedelta(minutes=5)
Message = tuple[str, str, str]


@dataclass(frozen=True, slots=True)
class Receipt:
    world: World
    call: ProviderCall
    slot: ProviderReservation
    message: Message
    rec: Recorder

    def row(self) -> ProviderCall:
        with tenant_context(self.call.tenant_id):
            return ProviderCall.objects.get(pk=self.call.pk)

    def messages(self) -> list[Queued]:
        return [
            item
            for item in self.rec.queued
            if item[0] == tasks.emit_payment_receipt_task.name
        ]

    @property
    def expected(self) -> Queued:
        return (tasks.emit_payment_receipt_task.name, self.message, {}, None, None)

    def deliver(self) -> None:
        self.world.script(modes._receipt_reply())
        result = self.rec.run(
            "delivery", lambda: tasks.emit_payment_receipt_task(*self.message)
        )
        assert result == CallState.SUCCESS
        assert len(self.world.sent("/Emitir")) == 1
        with tenant_context(self.call.tenant_id):
            slot = ProviderReservation.objects.get(call=self.call)
            assert (slot.pk, slot.state) == (self.slot.pk, "known")


def _stop(tenant_id: UUID, call_id: UUID) -> None:
    raise SystemExit


def _requests(world: World, payment: UUID, rec: Recorder) -> Message:
    """Two actual clicks; discard their original handoffs, not their audit trail."""
    firm = world.termo
    later = _member(firm, f"{payment}@example.test", TenantRole.OWNER)
    with tenant_context(firm.tenant.pk):
        for actor in (firm.actor, later):
            payments.queue_payment_receipt(actor, firm.client.pk, payment)
        events = Event.objects.filter(
            action=REQUEST, object_type="FederalPayment", object_id=str(payment)
        ).order_by("created_at")
        earlier, last = events
        assert earlier.created_at < last.created_at
        assert (earlier.actor_id, last.actor_id) == (firm.actor.pk, later.pk)
    args = (str(firm.tenant.pk), str(payment))
    assert [q[1] for q in rec.queued] == [
        (*args, str(a.pk)) for a in (firm.actor, later)
    ]
    rec.queued.clear()
    return (*args, str(later.pk))


@pytest.fixture
def receipt(world: World, monkeypatch: pytest.MonkeyPatch) -> Receipt:
    [payment] = modes._receipts(world, "DAS000000000045")
    client = world.termo.client
    key = lifecycle._sha(f"pagtoweb-comprovante\x1f{payment}")

    def bound() -> set[UUID]:
        calls = ProviderCall.objects.filter(
            client_id=client.pk,
            operation=RECEIPT_OPERATION,
            request_key=payments.receipt_request_key(payment),
        )
        return set(calls.values_list("pk", flat=True))

    rec = Recorder(
        monkeypatch, client.tenant_id, lambda: key, bound, receipt_client=client.pk
    )
    args = _requests(world, payment, rec)
    with monkeypatch.context() as cut:
        cut.setattr(payments, "claim", _stop)
        with pytest.raises(SystemExit):
            tasks.emit_payment_receipt_task(*args)
    with tenant_context(client.tenant_id):
        [pk] = bound()
        call = ProviderCall.objects.get(pk=pk)
        slot = ProviderReservation.objects.get(call=call)
    assert (call.request_key, call.state, slot.state) == (
        key,
        CallState.RESERVED,
        "reserved",
    )
    rec.capture("cut", "reserved")
    assert rec.trace[-1].target == call.pk
    return Receipt(world, call, slot, args, rec)


def _clock(patch: pytest.MonkeyPatch, instant: datetime) -> None:
    patch.setattr(timezone, "now", lambda: instant)


def _claim(item: Receipt, *, start: bool = False) -> ProviderCall:
    ticket = call_protocol.claim(item.call.tenant_id, item.call.pk)
    assert ticket is not None
    if start:
        call_protocol.begin_io(ticket)
    row = item.row()
    assert row.state == (CallState.STARTED if start else CallState.CLAIMED)
    item.rec.capture("cut", row.state)
    return row


def _daily() -> None:
    entry = settings.CELERY_BEAT_SCHEDULE["open-exceptions"]
    assert entry["task"] == "apps.cycles.tasks.open_deterministic_exceptions"
    current_app.tasks[entry["task"]]()


def _beat(item: Receipt) -> None:
    """On the parent no new entry is required: observe everything already scheduled."""
    _daily()
    for name, entry in settings.CELERY_BEAT_SCHEDULE.items():
        if entry["task"].startswith("apps.integrations.serpro.") and name != RESUME:
            current_app.tasks[entry["task"]]()
    if RESUME in settings.CELERY_BEAT_SCHEDULE:
        item.rec.sweep()
    else:
        item.rec.capture("beat", "existing schedule")


def _receipt_locks(item: Receipt, phases: list[list[locks.Lock]]) -> None:
    """One decision for precisely this receipt, with no earlier budget in its turn."""
    decisions = [
        phase
        for phase in phases
        if any(
            lock.table == ProviderCall._meta.db_table
            and lock.row == str(item.call.pk)
            and not lock.wait
            for lock in phase
        )
    ]
    [decision] = decisions
    assert locks.conform(decision) == []
    assert locks.named(decision, 1, 2, 3, 4) == {
        (Tenant._meta.db_table, "NO KEY UPDATE"),
        (ProviderConnection._meta.db_table, "NO KEY UPDATE"),
        (ClientProviderLink._meta.db_table, "NO KEY UPDATE"),
        (ProviderCall._meta.db_table, "UPDATE"),
    }


def _foreign(item: Receipt) -> ProviderCall:
    """Earlier PK, same tenant and key, but neither this client nor this operation."""
    client = _second_client(item.world)
    with tenant_context(client.tenant_id):
        link = ClientProviderLink.objects.get(client=client)
        return ProviderCall.objects.create(
            pk=UUID(int=1),
            tenant_id=client.tenant_id,
            client=client,
            link=link,
            operation="SP-PAG",
            operation_revision="v1",
            operation_class="read",
            provider="serpro",
            environment="fake",
            request_key=item.call.request_key,
            business_effect_key=item.call.request_key,
            request_digest="a" * 64,
            billing_class="consulta",
            state=CallState.CLAIMED,
            lease_owner=uuid4(),
            lease_until=timezone.now(),
        )


def _uncertain(item: Receipt) -> None:
    assert item.row().state == CallState.UNCERTAIN
    assert item.messages() == []
    with tenant_context(item.call.tenant_id):
        slot = ProviderReservation.objects.get(call=item.call)
        assert (slot.pk, slot.state, slot.microbrl) == (
            item.slot.pk,
            "uncertain",
            item.slot.microbrl,
        )
        assert item.world.budget().uncertain_exposure == slot.microbrl > 0
        issue = IntegrationIssue.objects.get(
            client_id=item.call.client_id,
            reason="chamada_provedor_incerta",
            service=RECEIPT_OPERATION,
            evidence_refs__contains=[str(item.call.pk)],
        )
        assert (issue.owner_id, issue.state) == (item.world.termo.actor.pk, "aberta")
    assert item.world.sent("/Emitir") == []


@pytest.mark.parametrize(
    "cut", ["receipt-reserved", "receipt-claimed", "receipt-started"]
)
def test_fa_the_beat_resumes_what_lost_its_message(
    receipt: Receipt, monkeypatch: pytest.MonkeyPatch, cut: str
) -> None:
    claimed = cut == "receipt-claimed"
    started = cut == "receipt-started"
    foreign = None
    if claimed or started:
        _claim(receipt, start=started)
    else:
        foreign = _foreign(receipt)
    with monkeypatch.context() as clock, locks.LockRecorder().transactions() as phases:
        _clock(clock, timezone.now() + OLD)
        _beat(receipt)
    row = receipt.row()
    if claimed:
        assert row.state == CallState.RESERVED, (
            f"state {row.state} instead of reservada"
        )
        assert row.abandoned_leases == 1
        with tenant_context(row.tenant_id):
            assert (
                ProviderReservation.objects.get(pk=receipt.slot.pk).state == "released"
            )
    if started:
        assert row.state == CallState.UNCERTAIN, f"state {row.state} instead of incerta"
        _uncertain(receipt)
    else:
        messages = receipt.messages()
        assert messages == [receipt.expected], (
            f"receipt messages: {messages} instead of one"
        )
        assert receipt.world.sent("/Emitir") == []
        if foreign is not None:
            with tenant_context(row.tenant_id):
                before = lifecycle._stored(foreign)
                foreign.refresh_from_db()
                assert lifecycle._stored(foreign) == before
        receipt.deliver()
    _receipt_locks(receipt, phases)
    receipt.rec.settle()
    assert_call_invariants(
        receipt.rec.trace,
        passes=[] if started else [("returned", CallState.SUCCESS)],
        sends=int(not started),
        owned=frozenset({lifecycle.CLIENT_UNCERTAIN} if started else ()),
    )


@pytest.mark.parametrize("case", ["live", "held", "receipt-in-window"])
def test_fa_a_live_or_held_call_is_left_alone(
    receipt: Receipt, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    live, held = case == "live", case == "held"
    before = _claim(receipt) if live else receipt.row()
    with monkeypatch.context() as clock:
        if held:
            _clock(clock, timezone.now() + OLD)
            holder, probe = pages._hold(before), pages._skip_gate()
            ends = locks.edge(holder, lambda: _beat(receipt), probe)
            assert holder[1].fired == "page"
            assert ends == {"actor": locks.RETURNED, "page-holder": locks.RETURNED}
            if RESUME in settings.CELERY_BEAT_SCHEDULE:
                assert probe.fired == "skip"
                assert _stamp().last_error_code == ""
        else:
            _beat(receipt)
        assert receipt.messages() == []
        assert lifecycle._stored(receipt.row()) == lifecycle._stored(before)
        if live:
            assert before.lease_until is not None
            later = before.lease_until + timedelta(seconds=60)
            assert later - before.updated_at > timedelta(seconds=120)
            _clock(clock, later)
            _beat(receipt)
            assert lifecycle._stored(receipt.row()) == lifecycle._stored(before)
            assert receipt.messages() == []
    with tenant_context(before.tenant_id):
        slot = ProviderReservation.objects.get(pk=receipt.slot.pk)
        assert lifecycle._stored(slot) == lifecycle._stored(receipt.slot)
    # Without a sweep on M3, an in-window or held call still has its first handoff.
    if not live:
        receipt.deliver()
    receipt.rec.settle()
    assert_call_invariants(
        receipt.rec.trace,
        passes=[] if live else [("returned", CallState.SUCCESS)],
        sends=int(not live),
    )


def test_fa_a_restored_guide_403_is_owned_by_the_daily_pass(
    guide_world: GuideWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    rec, click = lifecycle._guide(
        guide_world, monkeypatch, Reply(status=401), lifecycle.DENIED
    )
    lifecycle._at_the_403(monkeypatch, firm=False, decide=None, restored=True)
    assert isinstance(rec.run("guide", click), SystemExit)
    assert rec.run("replay", lifecycle._replay) == 1
    restored = rec.trace[-1]
    assert restored.target is not None
    assert restored.calls[restored.target]["state"] == CallState.DENIED
    assert lifecycle._observed(restored)[0] == lifecycle.FIRST_401
    assert not restored.owned
    assert rec.run("daily", _daily) is None
    with tenant_context(guide_world.tenant_id):
        work = CycleException.objects.filter(
            cycle=guide_world.cycle,
            subject_ref=restored.target,
            reason_code="guia_das_nao_obtida",
            owner=guide_world.owner,
        )
        assert work.count() == 1, "daily pass did not own the restored 403 exactly once"
    rec.settle()
    assert_call_invariants(
        rec.trace,
        sends=2,
        passes=[lifecycle.GRANT_DIED, ("returned", 1), ("returned", None)],
        owned_at={1: frozenset()},
        owned=frozenset({lifecycle.NOT_OBTAINED}),
        resolvers={"replay"},
    )


def _stamp() -> SchedulerHeartbeat:
    return SchedulerHeartbeat.objects.get(name=JOB)


@pytest.mark.parametrize("reason", [sweeps.PAUSED, sweeps.HELD, sweeps.UNAPPROVED])
def test_fa_a_platform_refusal_starts_nothing(
    receipt: Receipt,
    settings: SettingsWrapper,
    reason: str,
) -> None:
    with pytest.MonkeyPatch.context() as clock:
        _clock(clock, timezone.now() + OLD)
        if reason == sweeps.PAUSED:
            settings.SERPRO_PAUSED = True
        if reason == sweeps.HELD:
            hold_serpro(
                "credencial_plataforma",
                lifecycle.PLATFORM_403,
                dispatched_at=timezone.now(),
            )
        if reason == sweeps.UNAPPROVED:
            settings.SERPRO_ENVIRONMENT = "producao"
            settings.PROVIDER_REAL_DATA_APPROVED = False
        with locks.LockRecorder().everything() as taken:
            receipt.rec.sweep()
    assert receipt.messages() == []
    assert not [lock for lock in taken if lock.table == ProviderCall._meta.db_table]
    assert lifecycle._stored(receipt.row()) == lifecycle._stored(receipt.call)
    assert (_stamp().last_error_code, _stamp().last_success_at) == (reason, None)
    receipt.rec.settle()
    assert_call_invariants(receipt.rec.trace, passes=[], sends=0, swept=receipt.call.pk)


def _extra(firm: World, index: int, *, elsewhere: bool = False) -> ClientCompany:
    """Clients 1 and 2 sort first, irrespective of database insertion order."""
    org = firm.termo.tenant
    client = ClientCompany.objects.create(
        pk=UUID(int=index * 2**64 + (org.pk.int & (2**64 - 1)))
        if index <= 2
        else uuid4(),
        tenant=org,
        legal_name=f"Extra {index}",
        cnpj=cnpj(f"FA{index:06d}0001"),
    )
    provider = firm.termo.connection
    if elsewhere:
        provider = ProviderConnection.objects.create(
            tenant=org, provider="serpro", environment="homologacao", status="ativa"
        )
    ClientProviderLink.objects.create(
        tenant=org,
        client=client,
        connection=provider,
        provider_company_ref=f"extra-{index}",
        status="ativa",
    )
    return client


def _placed(
    client: ClientCompany,
    actor: UUID,
    state: CallState = CallState.RESERVED,
) -> tuple[ProviderCall, Message]:
    """A synthetic outstanding request, including its own payment, audit and slot."""
    tenant = client.tenant_id
    link = ClientProviderLink.objects.select_related("connection").get(client=client)
    environment = link.connection.environment
    today = timezone.localdate()
    query = FederalConsultation.objects.create(
        tenant_id=tenant,
        client=client,
        kind="pagamentos",
        scope_digest="a" * 64,
        range_start=today,
        range_end=today,
        consulted_at=timezone.now(),
        outcome="encontrado",
        environment=environment,
    )
    payment = FederalPayment.objects.create(
        tenant_id=tenant,
        client=client,
        consultation=query,
        numero_documento=uuid4().hex,
        tipo="DAS",
        periodo_apuracao=today,
        data_arrecadacao=today,
        receita_codigo="1",
        valor_total=1,
    )
    Event.objects.create(
        tenant_id=tenant,
        action=REQUEST,
        actor_id=actor,
        object_type="FederalPayment",
        object_id=str(payment.pk),
    )
    key = payments.receipt_request_key(payment.pk)
    row = ProviderCall.objects.create(
        tenant_id=tenant,
        client=client,
        link=link,
        operation=RECEIPT_OPERATION,
        operation_revision="v1",
        operation_class="issuance",
        provider="serpro",
        environment=environment,
        request_key=key,
        business_effect_key=key,
        request_digest="b" * 64,
        billing_class="emissao",
        state=state,
    )
    ProviderReservation.objects.create(
        tenant_id=tenant,
        client=client,
        call=row,
        budget=ProviderBudget.objects.get(),
        tariff_revision="serpro-free-v1",
        state={
            CallState.RESERVED: "reserved",
            CallState.UNCERTAIN: "uncertain",
            CallState.SUCCESS: "known",
        }[state],
    )
    return row, (str(tenant), str(payment.pk), str(actor))


def _population(firm: World) -> dict[UUID, list[Message]]:
    members: dict[UUID, list[Message]] = {}
    with tenant_context(firm.termo.tenant.pk):
        for index in range(1, 24):
            client = _extra(firm, index)
            state = {1: CallState.SUCCESS, 2: CallState.UNCERTAIN}.get(
                index, CallState.RESERVED
            )
            _, args = _placed(client, firm.termo.actor.pk, state)
            if state == CallState.RESERVED:
                members[client.pk] = [args]
        members[firm.termo.client.pk] = [
            _placed(firm.termo.client, firm.termo.actor.pk)[1]
        ]
    return members


@pytest.fixture
def second(world: World) -> World:
    """Finish the other firm's setup sends before the process-wide wire recorder."""
    return pagtoweb_support.admit(world.gateway)


@pytest.fixture
def second_payment(second: World) -> tuple[World, UUID]:
    [payment] = modes._receipts(second, "DAS000000000046")
    return second, payment


def test_fa_each_firm_gets_a_bounded_turn_in_cursor_order(
    second: World,
    receipt: Receipt,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first = receipt.world
    members = {w.termo.tenant.pk: _population(w) for w in (first, second)}
    members[first.termo.tenant.pk][first.termo.client.pk].append(receipt.message)
    advance = sweeps._advance
    visits: list[UUID] = []
    cursors: list[tuple[UUID | None, UUID]] = []

    def seen(control: UUID, field: str, client: UUID) -> None:
        visits.append(client)
        advance(control, field, client)

    monkeypatch.setattr(sweeps, "_advance", seen)
    now = timezone.now() + OLD
    for turn in range(2):
        visits.clear()
        receipt.rec.queued.clear()
        _clock(monkeypatch, now + timedelta(minutes=31 * turn))
        with locks.LockRecorder().transactions() as phases:
            receipt.rec.sweep()
        assert all(pk.int >> 64 > 2 for pk in visits)
        expected: list[Message] = []
        for tenant, people in members.items():
            ordered = sorted(people)
            start = turn * 20
            segment = (ordered * 2)[start : start + 20]
            assert [pk for pk in visits if pk in people] == segment
            expected.extend(msg for pk in segment for msg in people[pk])
            with tenant_context(tenant):
                control = AutomationPause.objects.get(tenant_id=tenant)
                cursors.append((vars(control)["federal_resume_cursor"], segment[-1]))
                assert (
                    control.federal_payments_cursor,
                    control.federal_sitfis_cursor,
                ) == (None, None)
        assert len(visits) == 40
        assert Counter(q[1] for q in receipt.messages()) == Counter(expected)
        decisions = [
            [lock for lock in phase if lock.table == ProviderCall._meta.db_table]
            for phase in phases
        ]
        assert [len(rows) for rows in decisions if rows] == [1] * len(expected)
        assert not [fault for phase in phases for fault in locks.conform(phase)]
    assert all(actual == expected_pk for actual, expected_pk in cursors)
    assert not any(snap.kind == "send" for snap in receipt.rec.trace)
    receipt.rec.settle()
    assert_call_invariants(receipt.rec.trace, passes=[], sends=0, swept=receipt.call.pk)


def _other(item: Receipt, firm: World, payment: UUID) -> tuple[ProviderCall, Message]:
    """Another enabled firm, before either loss of entitlement or delivery failure."""
    args = _requests(firm, payment, item.rec)
    with pytest.MonkeyPatch.context() as cut:
        cut.setattr(payments, "claim", _stop)
        with pytest.raises(SystemExit):
            tasks.emit_payment_receipt_task(*args)
    [row] = firm.calls(RECEIPT_OPERATION)
    assert row.state == CallState.RESERVED
    return row, args


def test_fa_a_failed_resume_never_stops_the_other_firms(
    second_payment: tuple[World, UUID],
    receipt: Receipt,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    other, args = _other(receipt, *second_payment)
    ordered = [receipt.call.tenant_id, other.tenant_id]
    job = current_app.tasks[settings.CELERY_BEAT_SCHEDULE[RESUME]["task"]]
    monkeypatch.setattr(job, "tenant_ids", lambda: ordered)
    _clock(monkeypatch, timezone.now() + OLD)
    failure = ConnectionError("receipt broker unavailable")
    captured: list[Exception] = []
    delay = tasks.emit_payment_receipt_task.delay

    def enqueue(tenant: str, payment: str, actor: str) -> None:
        if tenant == str(receipt.call.tenant_id):
            assert not connection.in_atomic_block
            raise failure
        delay(tenant, payment, actor)

    monkeypatch.setattr(sentry_sdk, "capture_exception", captured.append)
    monkeypatch.setattr(tasks.emit_payment_receipt_task, "delay", enqueue)
    propagated: list[ConnectionError] = []
    try:
        receipt.rec.sweep()
    except ConnectionError as escaped:
        propagated.append(escaped)
    assert [msg[1] for msg in receipt.messages()] == [args]
    assert not propagated
    assert captured == [failure]
    assert (_stamp().last_error_code, _stamp().last_success_at) == (sweeps.FAILED, None)
    assert not any(snap.kind == "send" for snap in receipt.rec.trace)
    receipt.rec.settle()
    assert_call_invariants(receipt.rec.trace, passes=[], sends=0, swept=receipt.call.pk)


@pytest.mark.parametrize("kind", ["receipt"])
def test_fa_a_swept_message_is_not_queued_again(
    receipt: Receipt, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    now = timezone.now()
    with monkeypatch.context() as clock:
        _clock(clock, now + OLD)
        receipt.rec.sweep()
        _clock(clock, now + OLD * 2)
        receipt.rec.sweep()
        assert receipt.messages() == [receipt.expected]
    receipt.deliver()
    _clock(monkeypatch, now + timedelta(minutes=40))
    receipt.rec.sweep()
    assert receipt.messages() == [receipt.expected]
    receipt.rec.settle()
    assert_call_invariants(
        receipt.rec.trace, passes=[("returned", CallState.SUCCESS)], sends=1
    )


def _outage(item: Receipt, method: str, log: pytest.LogCaptureFixture) -> None:
    attempted: list[str] = []

    def fail(*args: object, **kwargs: object) -> None:
        attempted.append(method)
        raise ConnectionError(method)

    cache.clear()
    log.clear()
    item.rec.queued.clear()
    with pytest.MonkeyPatch.context() as broken:
        broken.setattr(cache, method, fail)
        item.rec.sweep()
    assert item.messages() == [item.expected]
    stamp = _stamp()
    assert stamp.last_error_code == ""
    assert stamp.last_success_at is not None
    if hasattr(tasks, "SWEPT_RUN_BOUND"):
        assert attempted == [method]
        assert any(record.levelno >= 30 for record in log.records)


@pytest.mark.parametrize("case", ["swept-lost", "cache-unreadable"])
def test_fa_a_marker_never_stops_a_run(
    receipt: Receipt,
    monkeypatch: pytest.MonkeyPatch,
    case: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    now = timezone.now() + OLD
    _clock(monkeypatch, now)
    if case == "swept-lost":
        receipt.rec.sweep()
        assert receipt.messages() == [receipt.expected]
        receipt.rec.queued.clear()
        _clock(monkeypatch, now + timedelta(minutes=30, seconds=1))
        receipt.rec.sweep()
        assert receipt.messages() == [receipt.expected]
    else:
        for method in ("get", "set"):
            _outage(receipt, method, caplog)
    receipt.rec.settle()
    assert_call_invariants(receipt.rec.trace, passes=[], sends=0, swept=receipt.call.pk)


def test_fa_a_call_claimed_during_the_pass_is_left_alone(
    receipt: Receipt,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    advance = sweeps._advance
    claimed: list[ProviderCall] = []

    def race(control: UUID, field: str, client: UUID) -> None:
        advance(control, field, client)
        transaction.on_commit(lambda: claimed.append(_claim(receipt)))

    _clock(monkeypatch, timezone.now() + OLD)
    monkeypatch.setattr(sweeps, "_advance", race)
    with locks.LockRecorder().transactions() as phases:
        receipt.rec.sweep()
    [snapshot] = claimed
    assert receipt.messages() == []
    assert lifecycle._stored(receipt.row()) == lifecycle._stored(snapshot)
    assert (
        sum(
            lock.row == str(snapshot.pk) and not lock.wait
            for phase in phases
            for lock in phase
            if lock.table == ProviderCall._meta.db_table
        )
        == 2
    )
    receipt.rec.settle()
    assert_call_invariants(receipt.rec.trace, passes=[], sends=0)


def test_fa_a_firm_without_federal_checks_is_not_swept(
    second_payment: tuple[World, UUID],
    receipt: Receipt,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    disabled, _ = _other(receipt, *second_payment)
    with tenant_context(receipt.call.tenant_id):
        client = _extra(receipt.world, 50, elsewhere=True)
        foreign, _ = _placed(client, receipt.world.termo.actor.pk)
    # PLATFORM_QUERY_OK: remove only the second test firm's federal entitlement.
    Tenant.objects.filter(pk=disabled.tenant_id).update(
        features=["cycles_r1", "scan_required"]
    )
    _clock(monkeypatch, timezone.now() + OLD)
    receipt.rec.sweep()
    assert receipt.messages() == [receipt.expected]
    for row in (disabled, foreign):
        with tenant_context(row.tenant_id):
            assert lifecycle._stored(
                ProviderCall.objects.get(pk=row.pk)
            ) == lifecycle._stored(row)
    assert not any(snap.kind == "send" for snap in receipt.rec.trace)
    receipt.rec.settle()
    assert_call_invariants(receipt.rec.trace, passes=[], sends=0, swept=receipt.call.pk)


def test_fa_a_pending_marker_never_delays_the_disposition(
    receipt: Receipt,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = timezone.now() + OLD
    _clock(monkeypatch, now)
    receipt.rec.sweep()
    assert receipt.messages() == [receipt.expected]
    receipt.rec.queued.clear()
    with monkeypatch.context() as worker:
        worker.setattr(call_protocol, "transmit", _stop)
        with pytest.raises(SystemExit):
            tasks.emit_payment_receipt_task(*receipt.message)
    assert receipt.row().state == CallState.STARTED
    receipt.rec.capture("cut", "swept worker died")
    _clock(monkeypatch, now + OLD)
    receipt.rec.sweep()
    _uncertain(receipt)
    receipt.rec.settle()
    assert_call_invariants(
        receipt.rec.trace,
        passes=[],
        sends=0,
        owned=frozenset({lifecycle.CLIENT_UNCERTAIN}),
    )
