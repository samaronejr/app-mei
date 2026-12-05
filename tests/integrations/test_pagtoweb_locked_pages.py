"""PAGTOWEB's locked page and skipped-reservation witnesses (AXRM-045)."""

from __future__ import annotations

import hashlib
import re
import threading
from datetime import timedelta
from typing import TYPE_CHECKING, Any

import pytest
from django.db import OperationalError, connection
from django.db.models import F
from django.utils import timezone

from apps.core.tenancy import tenant_context
from apps.integrations import call_protocol
from apps.integrations.budget_models import ProviderReservation
from apps.integrations.call_contracts import CallRequest, VersionMovedError
from apps.integrations.call_models import CallState, ProviderCall
from apps.integrations.models import ClientProviderLink, LinkStatus
from apps.integrations.serpro import payments
from apps.integrations.serpro.codec import build_request
from apps.integrations.serpro.pagtoweb import PAGE_OPERATION, page_data
from apps.integrations.serpro.parties import termo_parties
from apps.integrations.serpro.termo_state import termo_head
from apps.tenants.models import TenantRole
from tests.integrations.lifecycle_support import Recorder, assert_call_invariants
from tests.integrations.lock_order_support import RETURNED, Gate, Session, edge, lock_on
from tests.integrations.pagtoweb_support import WINDOW, World, page, world
from tests.integrations.test_pagtoweb import runner, scheduled_query
from tests.integrations.test_pagtoweb_ownership import (
    FAILED,
    access,
    lease_runs_out,
    run,
    stored,
    untouched,
)

if TYPE_CHECKING:
    from collections.abc import Callable
    from uuid import UUID

    from apps.integrations.call_contracts import Claim
    from apps.integrations.serpro.models import PaymentQuery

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
        with tenant_context(query.tenant_id):
            head = termo_head(world.link.connection_id)
            assert head is not None
            assert head.valid_until is not None
            expired = head.valid_until + timedelta(days=1)
        monkeypatch.setattr(timezone, "localdate", lambda: expired)
    recorder = _record(query, monkeypatch)
    assert recorder.run("redeliver", lambda: run(query)) == "falha"
    assert stored(world, query.pk).failure_code == code
    assert _slot(call).state == "released"
    assert world.sent() == []
    recorder.settle()
    assert_call_invariants(recorder.trace, passes=[("returned", "falha")], sends=0)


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
