"""PAGTOWEB's locked page and skipped-reservation witnesses (AXRM-045)."""

from __future__ import annotations

import hashlib
import re
import threading
from datetime import timedelta
from typing import TYPE_CHECKING, Any
from uuid import uuid4

import pytest
from django.db import OperationalError, connection
from django.db.models import F
from django.utils import timezone

from apps.core.tenancy import tenant_context
from apps.integrations import call_protocol
from apps.integrations.budget_models import ProviderReservation
from apps.integrations.call_contracts import CallRequest, VersionMovedError
from apps.integrations.call_models import CallState, ProviderCall
from apps.integrations.models import ClientProviderLink, IntegrationIssue, LinkStatus
from apps.integrations.serpro import payments
from apps.integrations.serpro.codec import build_request
from apps.integrations.serpro.models import PaymentQuery
from apps.integrations.serpro.pagtoweb import PAGE_OPERATION, page_data
from apps.integrations.serpro.parties import termo_parties
from apps.integrations.serpro.termo_state import termo_head
from apps.obligations.models import FederalConsultation
from apps.tenants.models import TenantRole
from tests.integrations.lifecycle_support import Recorder, assert_call_invariants
from tests.integrations.lock_order_support import (
    RETURNED,
    Gate,
    LockRecorder,
    Session,
    conform,
    edge,
    lock_on,
)
from tests.integrations.pagtoweb_support import WINDOW, World, page, world
from tests.integrations.test_pagtoweb import runner, scheduled_query
from tests.integrations.test_pagtoweb_ownership import (
    FAILED,
    access,
    lease_runs_out,
    run,
    staff_query,
    stored,
    untouched,
)

if TYPE_CHECKING:
    from collections.abc import Callable
    from contextlib import AbstractContextManager
    from uuid import UUID

    from apps.integrations.call_contracts import Claim
    from apps.integrations.serpro.codec import Parties

__all__ = ["world"]
pytestmark = pytest.mark.django_db(transaction=True)


def _page_call(world: World, query: PaymentQuery, index: int = 0) -> ProviderCall:
    with tenant_context(query.tenant_id):
        parties = termo_parties(world.link.connection_id, world.termo.client.cnpj)
        assert parties is not None
        request = build_request(PAGE_OPERATION, parties, page_data(query.window, index))
    key = payments._page_key(query, index)
    digest = hashlib.sha256(request.body).hexdigest()
    return call_protocol.reserve(
        query.tenant_id,
        query.link_id,
        CallRequest(PAGE_OPERATION, key, digest, key),
    )


def _slot(call: ProviderCall) -> ProviderReservation:
    with tenant_context(call.tenant_id):
        return ProviderReservation.objects.get(call=call, attempt_number=1)


def _expire(ticket: Claim) -> None:
    with tenant_context(ticket.tenant_id):
        assert (
            ProviderCall.objects.filter(pk=ticket.call_id).update(
                lease_until=timezone.now() - timedelta(seconds=1)
            )
            == 1
        )


def _hold(call: ProviderCall) -> tuple[Session, Gate]:
    gate = Gate("page-holder", pause=True)

    def hold() -> None:
        with tenant_context(call.tenant_id):
            ProviderCall.objects.select_for_update().get(pk=call.pk)
            gate.hit("page")

    return Session("page-holder", hold), gate


def _skip_gate() -> Gate:
    return Gate(
        "MainThread", {"skip": ("after", lock_on(ProviderCall) + r".*SKIP LOCKED")}
    )


def _record(query: PaymentQuery, monkeypatch: pytest.MonkeyPatch) -> Recorder:
    key = payments._page_key(query, 0)
    return Recorder(
        monkeypatch,
        query.tenant_id,
        lambda: key,
        lambda: set(
            ProviderCall.objects.filter(
                client_id=query.client_id, request_key=key
            ).values_list("pk", flat=True)
        ),
    )


@pytest.mark.parametrize("state", [CallState.RESERVED, CallState.AUTHORITY])
def test_a_held_page_yields_at_the_call_sql_without_writing(
    world: World, monkeypatch: pytest.MonkeyPatch, state: str
) -> None:
    query = scheduled_query(world)
    call = _page_call(world, query)
    if state == CallState.AUTHORITY:
        with tenant_context(query.tenant_id):
            ClientProviderLink.objects.filter(pk=query.link_id).update(
                version=F("version") + 1
            )
        with pytest.raises(VersionMovedError):
            call_protocol.claim(query.tenant_id, call.pk)
        assert world.calls()[0].state == CallState.AUTHORITY
    before = untouched(world, query.pk)
    holder, held = _hold(call)
    # The SQL gate records the real call acquisition; a blocking call gives 55P03.
    sql = Gate(
        "MainThread",
        {
            "blocking federal NO KEY UPDATE": (
                "before",
                lock_on(ProviderCall) + r" NO KEY UPDATE\s*$",
            ),
            "call": ("before", lock_on(ProviderCall)),
        },
    )
    outcome = edge((holder, held), lambda: run(query), sql)
    assert held.fired == "page"
    assert sql.fired in {"call", "blocking federal NO KEY UPDATE"}
    assert outcome["actor"] == RETURNED, (sql.fired, outcome)
    assert untouched(world, query.pk) == before
    assert world.sent() == []
    world.script(page([]))
    recorder = _record(query, monkeypatch)
    expected = "falha" if state == CallState.AUTHORITY else "nada_localizado"
    assert recorder.run("redeliver", lambda: run(query)) == expected
    recorder.settle()
    assert_call_invariants(
        recorder.trace,
        passes=[("returned", expected)],
        sends=int(state == CallState.RESERVED),
    )


def test_a_skipped_claim_does_not_turn_the_page_into_a_blank_failure(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    query = scheduled_query(world)
    real = call_protocol.claim

    def skip_claim(tenant: UUID, call_id: UUID) -> Claim | None:
        [call] = world.calls()
        assert call.pk == call_id
        holder, held = _hold(call)
        sql = _skip_gate()
        granted: list[Claim | None] = []
        outcome = edge(
            (holder, held), lambda: granted.append(real(tenant, call_id)), sql
        )
        assert (held.fired, sql.fired, granted, outcome["actor"]) == (
            "page",
            "skip",
            [None],
            RETURNED,
        )
        return None

    monkeypatch.setattr(payments, "claim", skip_claim)
    assert run(query) == "em_andamento"
    current = stored(world, query.pk)
    assert (current.failure_code, current.finished_at) == ("", None)
    [call] = world.calls()
    assert call.state == CallState.RESERVED
    assert _slot(call).state == "reserved"
    assert world.sent() == []


def test_a_pre_dispatch_page_lapse_defers_until_the_bound_ends_it(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    query = scheduled_query(world)
    real = call_protocol.claim

    def expire_at_claim(tenant: UUID, call_id: UUID) -> Claim | None:
        ticket = real(tenant, call_id)
        assert ticket is not None
        _expire(ticket)
        assert real(tenant, call_id) is None
        return None

    monkeypatch.setattr(payments, "claim", expire_at_claim)
    recorder = _record(query, monkeypatch)
    for attempt, expected in enumerate(
        ("em_andamento", "em_andamento", "falha"), start=1
    ):
        if attempt > 1:
            lease_runs_out(world, query.pk)
        actual = (
            recorder.run("third lapse", lambda: run(query))
            if expected == "falha"
            else run(query)
        )
        assert actual == expected
        [current] = world.calls()
        assert (current.abandoned_leases, current.attempts) == (attempt, 0)
    [ended] = world.calls()
    ending = untouched(world, query.pk)
    assert stored(world, query.pk).failure_code == "limite_pre_despacho"
    assert ending["finished_events"] == 1
    assert ending["issues"] == [(FAILED, "aberta", PAGE_OPERATION)]
    assert _slot(ended).state == "released"
    assert world.sent() == []
    recorder.settle()
    assert_call_invariants(recorder.trace, passes=[("returned", "falha")], sends=0)


def test_a_possibly_sent_page_with_uncertain_work_is_not_a_query_ending(
    world: World,
) -> None:
    query = scheduled_query(world)
    call = _page_call(world, query)
    ticket = call_protocol.claim(query.tenant_id, call.pk)
    assert ticket is not None
    call_protocol.begin_io(ticket)
    _expire(ticket)
    assert call_protocol.claim(query.tenant_id, call.pk) is None
    assert world.calls()[0].state == CallState.UNCERTAIN
    before = untouched(world, query.pk)
    assert run(query) == query.state
    assert untouched(world, query.pk) == before
    assert _slot(call).state == "uncertain"
    assert untouched(world, query.pk)["finished_events"] == 0
    assert world.sent() == []


def _expire_termo(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    with tenant_context(world.termo.tenant.pk):
        head = termo_head(world.link.connection_id)
        assert head is not None
        assert head.valid_until is not None
        expired = head.valid_until + timedelta(days=1)
    monkeypatch.setattr(timezone, "localdate", lambda: expired)


@pytest.mark.parametrize(
    ("cut", "code"),
    [
        ("link-lost", "integracao_bloqueada"),
        ("termo-lost", "termo_ausente"),
        ("actor-lost", "solicitante_sem_permissao"),
    ],
)
def test_access_loss_ends_and_releases_an_unsent_page(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    django_capture_on_commit_callbacks: Any,  # noqa: ANN401 - pytest-django fixture
    cut: str,
    code: str,
) -> None:
    with tenant_context(world.termo.tenant.pk), django_capture_on_commit_callbacks():
        query = payments.queue_payment_consultation(
            world.termo.actor,
            world.termo.client.pk,
            WINDOW,
            expected_latest=None,
            nonce="loss",
        )
    call = _page_call(world, query)
    if cut == "actor-lost":
        access(world, TenantRole.STAFF_ACCOUNTANT)
    elif cut == "link-lost":
        with tenant_context(query.tenant_id):
            ClientProviderLink.objects.filter(pk=query.link_id).update(
                status=LinkStatus.REVOGADA, version=F("version") + 1
            )
    else:
        _expire_termo(world, monkeypatch)
    recorder = _record(query, monkeypatch)
    assert recorder.run("redeliver", lambda: run(query)) == "falha"
    assert stored(world, query.pk).failure_code == code
    assert _slot(call).state == "released"
    assert world.sent() == []
    recorder.settle()
    assert_call_invariants(recorder.trace, passes=[("returned", "falha")], sends=0)


def _orphan_grant(
    world: World, query: PaymentQuery, grant: str, prior: int
) -> tuple[ProviderCall, ProviderReservation]:
    call = _page_call(world, query)
    dead = uuid4()  # No session ever holds this runner's liveness lock.
    with tenant_context(query.tenant_id):
        PaymentQuery.objects.filter(pk=query.pk).update(
            state="em_andamento", started_at=timezone.now(), version=F("version") + 1
        )
        if prior:
            # The core already proves the earlier lapses; seed only their count.
            ProviderCall.objects.filter(pk=call.pk).update(abandoned_leases=prior)
    assert payments._own(query, 0, dead)
    ticket = call_protocol.claim(query.tenant_id, call.pk)
    assert ticket is not None
    started = grant == "started"
    if started:
        call_protocol.begin_io(ticket)
    if grant != "live":
        _expire(ticket)
    lease_runs_out(world, query.pk)
    with tenant_context(query.tenant_id):
        owner = PaymentQuery.objects.filter(pk=query.pk, settlement_owner=dead)
        assert owner.filter(payments._free(uuid4())).exists()
        call.refresh_from_db()
    ticket_id = (ticket.call_id, ticket.fence, ticket.owner, ticket.execution_epoch)
    assert (call.pk, call.fence, call.lease_owner, call.execution_epoch) == ticket_id
    claimed = CallState.STARTED if started else CallState.CLAIMED
    grant_shape = (claimed, int(started), prior)
    assert (call.state, call.attempts, call.abandoned_leases) == grant_shape
    assert (call.dispatch_started_at is not None) == started
    assert call.lease_until is not None
    assert (call.lease_until > timezone.now()) == (grant == "live")
    slot = _slot(call)
    reserved = (call.pk, 1, "reserved", call.reserved_microbrl)
    assert (slot.call_id, slot.attempt_number, slot.state, slot.microbrl) == reserved
    assert world.sent() == []
    return call, slot


def _lose_access(world: World, monkeypatch: pytest.MonkeyPatch, cut: str) -> None:
    if cut == "termo":
        _expire_termo(world, monkeypatch)
    elif cut == "actor":
        access(world, TenantRole.STAFF_ACCOUNTANT)
    else:
        real = payments._page

        def page_after_loss(
            query: PaymentQuery, parties: Parties, index: int, runner: UUID
        ) -> PaymentQuery | None:
            access(world, TenantRole.STAFF_ACCOUNTANT)
            return real(query, parties, index, runner)

        monkeypatch.setattr(payments, "_page", page_after_loss)


def _grant_outcome(
    cut: str, grant: str, prior: int
) -> tuple[str, str, CallState, str, str]:
    active = "em_andamento"
    failed = "falha"
    if grant == "started":
        item = "chamada_provedor_incerta"
        return active, "", CallState.UNCERTAIN, "uncertain", item
    if grant == "live":
        return active, "", CallState.CLAIMED, "reserved", ""
    if prior == 2:
        return failed, "limite_pre_despacho", CallState.FAILED, "released", FAILED
    if cut == "termo":
        return failed, "termo_ausente", CallState.CANCELLED, "released", ""
    return failed, "solicitante_sem_permissao", CallState.CANCELLED, "released", FAILED


@pytest.mark.parametrize(
    "case",
    [
        pytest.param(("actor", "claimed", 0), id="actor-claimed"),
        pytest.param(("actor", "started", 0), id="actor-started"),
        pytest.param(("termo", "claimed", 0), id="termo-claimed"),
        pytest.param(("termo", "started", 0), id="termo-started"),
        pytest.param(("page", "claimed", 0), id="page-preflight"),
        pytest.param(("termo", "claimed", 2), id="third-lapse"),
        pytest.param(("actor", "live", 0), id="live-grant"),
    ],
)
def test_denial_decides_the_orphaned_page_grant(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    django_capture_on_commit_callbacks: Callable[[], AbstractContextManager[object]],
    case: tuple[str, str, int],
) -> None:
    cut, grant, prior = case
    query = staff_query(world, django_capture_on_commit_callbacks, "denied-grant")
    call, held = _orphan_grant(world, query, grant, prior)
    _lose_access(world, monkeypatch, cut)
    recorder = _record(query, monkeypatch)
    with LockRecorder().transactions() as transactions:
        delivered = recorder.run("denied grant", lambda: run(query))
    current = stored(world, query.pk)
    [decided] = world.calls()
    slot = _slot(decided)
    after = untouched(world, query.pk)
    state, code, call_state, slot_state, issue = _grant_outcome(cut, grant, prior)
    ended = state == "falha"
    assert (
        (delivered, current.state, current.failure_code, after["finished_events"]),
        (decided.pk, decided.state, decided.attempts, decided.abandoned_leases),
        (slot.pk, slot.state, slot.version, slot.microbrl),
        after["issues"],
    ) == (
        (state, state, code, int(ended)),
        (call.pk, call_state, int(grant == "started"), prior + int(ended)),
        (held.pk, slot_state, held.version + int(grant != "live"), held.microbrl),
        [(issue, "aberta", PAGE_OPERATION)] if issue else [],
    )
    assert [fault for phase in transactions for fault in conform(phase)] == []
    if grant == "live":
        # A live answer returns, not even a second locked preflight.
        table = PaymentQuery._meta.db_table
        visits = [tx for tx in transactions if any(lock.table == table for lock in tx)]
        assert len(visits) == 2
    if cut == "page":
        assert access(world) == TenantRole.STAFF_ACCOUNTANT
    with tenant_context(query.tenant_id):
        if grant == "started":
            owned = IntegrationIssue.objects.get(reason=issue)
            assert owned.owner_id is not None
            assert owned.evidence_refs == [str(call.pk)]
        if prior:
            receipt = FederalConsultation.objects.get()
            assert receipt.provider_ref == str(call.pk)
            assert receipt.scope_digest == call.request_digest
    assert recorder.run("repeat", lambda: run(query)) == state
    assert untouched(world, query.pk) == after
    assert world.calls()[0].version == decided.version
    assert _slot(decided).version == slot.version
    assert world.sent() == []
    recorder.settle()
    owners = {f"issue:{issue}:aberta"} if grant == "started" else set()
    assert_call_invariants(
        recorder.trace,
        passes=[("returned", state)] * 2,
        sends=0,
        owned=frozenset(owners),
    )


class ReserveRolledBackError(Exception):
    """The delivery holding the real reserve SELECT aborts its transaction."""


def _rollback_reservation(
    monkeypatch: pytest.MonkeyPatch, before: Gate, held: Gate, modes: list[str]
) -> None:
    real = call_protocol.reserve

    def rollback_after_lock(
        execute: Callable[..., object],
        sql: str,
        params: object,
        many: bool,
        context: object,
    ) -> object:
        result = execute(sql, params, many, context)
        if re.search(lock_on(ProviderCall), sql, re.DOTALL):
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT mode FROM pg_locks WHERE pid=pg_backend_pid() "
                    "AND granted AND relation=%s::regclass",
                    [ProviderCall._meta.db_table],
                )
                modes.extend(mode for (mode,) in cursor.fetchall())
            held.hit("reserve SQL")
            raise ReserveRolledBackError
        return result

    def reserve(tenant: UUID, link: UUID, request: CallRequest) -> ProviderCall:
        if not threading.current_thread().name.startswith("reserve-holder_"):
            return real(tenant, link, request)
        before.hit("preflight passed")
        with connection.execute_wrapper(rollback_after_lock):
            return real(tenant, link, request)

    monkeypatch.setattr(payments, "reserve", reserve)


def _released_once(world: World, query: PaymentQuery, call: ProviderCall) -> None:
    original = _slot(call)
    assert original.state == "reserved"
    first = run(query)
    released = _slot(call)
    assert released.state == "released"
    assert (released.pk, released.version) == (original.pk, original.version + 1)
    after = untouched(world, query.pk)
    assert run(query) == first
    assert untouched(world, query.pk) == after
    assert _slot(call).version == released.version


def test_a_reserve_holder_rollback_leaves_the_exact_slot_releasable(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    django_capture_on_commit_callbacks: Any,  # noqa: ANN401 - pytest-django fixture
) -> None:
    with tenant_context(world.termo.tenant.pk), django_capture_on_commit_callbacks():
        query = payments.queue_payment_consultation(
            world.termo.actor,
            world.termo.client.pk,
            WINDOW,
            expected_latest=None,
            nonce="r",
        )
    call = _page_call(world, query)
    before = Gate("reserve-holder_0", pause=True)
    held = Gate("reserve-holder_0", pause=True)
    modes: list[str] = []
    _rollback_reservation(monkeypatch, before, held, modes)
    pool, first = runner("reserve-holder", lambda: run(query))
    try:
        assert before.reached.wait(timeout=10)
        # Revoke after runner A's preflight but before it holds the tenant mutex.
        access(world, TenantRole.STAFF_ACCOUNTANT)
        before.go.set()
        assert held.reached.wait(timeout=10)
        assert (held.fired, modes) == ("reserve SQL", ["RowShareLock"])
        with (
            pytest.raises(OperationalError) as conflict,
            tenant_context(query.tenant_id),
        ):
            ProviderCall.objects.select_for_update(nowait=True).get(pk=call.pk)
        assert getattr(conflict.value.__cause__, "sqlstate", None) == "55P03"
        skip = _skip_gate()
        with connection.execute_wrapper(skip):
            run(query)
        assert skip.fired == "skip"
        assert _slot(call).state == "reserved"
    finally:
        before.go.set()
        held.go.set()
        pool.shutdown(wait=True)
    with pytest.raises(ReserveRolledBackError):
        first.result(timeout=20)
    _released_once(world, query, call)
    assert world.sent() == []


def test_a_terminal_query_can_release_an_unused_slot_it_previously_skipped(
    world: World,
) -> None:
    query = scheduled_query(world)
    unused = _page_call(world, query, 1)
    world.script(page([]))
    holder, held = _hold(unused)
    sql = _skip_gate()
    assert edge((holder, held), lambda: run(query), sql)["actor"] == RETURNED
    assert (held.fired, sql.fired) == ("page", "skip")
    before = untouched(world, query.pk)
    assert stored(world, query.pk).state == "nada_localizado"
    _released_once(world, query, unused)
    after = untouched(world, query.pk)
    assert (after["row"], after["finished_events"], after["receipts"]) == (
        before["row"],
        before["finished_events"],
        before["receipts"],
    )
    assert len(world.sent()) == 1
