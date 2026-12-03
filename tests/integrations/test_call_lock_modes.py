"""45-call-lifecycle D-i-1a: the finalizer's controls are shared (AXRM-045).

(c) races a receipt's client-cause 403 finalization against another receipt's
dispatch barrier (ub (c), architect (c), barrier form). The holder probe pins the
mode: a finalization times out at the tenant row an admission holds (review :2535).
Each witness ends with the shared check (:2145, :2306).
"""

from __future__ import annotations

import base64
import json
from typing import TYPE_CHECKING, Final

import pytest
from django.db import connection

from apps.clients.models import ClientCompany
from apps.core.tenancy import tenant_context
from apps.integrations import call_protocol, call_reservation
from apps.integrations.call_models import CallState, ProviderCall
from apps.integrations.serpro import payments
from apps.obligations.models import FederalPayment
from apps.tenants.models import Tenant
from tests.fakes.provider import Reply
from tests.integrations import pagtoweb_support
from tests.integrations.lifecycle_support import assert_call_invariants
from tests.integrations.lock_order_support import (
    BUDGET,
    RETURNED,
    Gate,
    Recorder,
    Session,
    deadlocked,
    finalizer,
    lock_on,
    race,
)
from tests.integrations.pagtoweb_support import World, world

if TYPE_CHECKING:
    from collections.abc import Callable
    from uuid import UUID

pytestmark = pytest.mark.django_db(transaction=True)
__all__ = ["world"]


def _receipts(world: World, *numbers: str) -> list[UUID]:
    """Payments the consultation found, one receipt each to emit."""
    world.script(pagtoweb_support.page([pagtoweb_support.item(n) for n in numbers]))
    world.consult()
    with tenant_context(world.termo.tenant.pk):
        found = FederalPayment.objects.order_by("numero_documento")
        return list(found.values_list("pk", flat=True))


def _emit(world: World, payment: UUID) -> Callable[[], object]:
    tenant, actor = world.termo.tenant.pk, world.termo.actor.pk
    return lambda: payments.emit_payment_receipt(tenant, payment, actor)


def _bound(world: World, monkeypatch: pytest.MonkeyPatch, payment: UUID) -> Recorder:
    """A recorder bound to one payment's receipt call."""
    key = payments.receipt_request_key(payment)
    calls = ProviderCall.objects
    return Recorder(
        monkeypatch,
        world.termo.tenant.pk,
        lambda: key,
        lambda: set(calls.filter(request_key=key).values_list("pk", flat=True)),
    )


def _receipt_reply() -> Reply:
    pdf = base64.b64encode(pagtoweb_support.PDF).decode()
    return Reply(body=pagtoweb_support.receipt_body(json.dumps({"pdf": pdf})))


def _states(world: World) -> list[str]:
    return [call.state for call in world.calls("SP-COMP")]


def test_c_finalize_meets_a_dispatch_barrier(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given one client's two receipts: the first about to finalize a 403/022,
    # whose owner locks the client; the second's dispatch holding the budget
    # before its effect barrier's insert (ub (c), architect (c)).
    first, second = _receipts(world, "DAS000000000045", "DAS000000000046")
    recorder = _bound(world, monkeypatch, first)
    world.script(pagtoweb_support.denied(), _receipt_reply())
    dispatch = Gate("dispatch", {"budget": ("after", BUDGET)}, pause=True)
    dispatch.at(monkeypatch, call_protocol, "begin_io", armed=True)
    y0, ready = finalizer(
        monkeypatch,
        {
            "client": ("after", lock_on(ClientCompany)),
            "tenant": ("before", lock_on(Tenant)),
        },
    )
    # When the finalization locks the client (parent) or reaches the tenant (head).
    outcome = recorder.run(
        "race",
        lambda: race(
            (Session("dispatch", _emit(world, second)), dispatch),
            (Session("finalize", _emit(world, first)), ready),
            y0,
        ),
    )
    recorder.settle()
    # Then it waited at the tenant row: the dispatch commits its barrier and both
    # receipts end, the denied one owned by its client's absent authority.
    assert (dispatch.fired, ready.fired) == (
        "budget",
        "client" if deadlocked(outcome) else "tenant",
    )
    assert outcome == {"dispatch": RETURNED, "finalize": RETURNED}
    assert _states(world) == [CallState.DENIED, CallState.SUCCESS]
    assert_call_invariants(recorder.trace, passes=[("returned", outcome)], sends=1)


def test_finalize_times_out_at_the_tenant_an_admission_holds(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a receipt about to finalize, and another receipt's reservation paused
    # in the real `lock_controls`, its controls held (the holder probe, :2535).
    first, second = _receipts(world, "DAS000000000045", "DAS000000000046")
    recorder = _bound(world, monkeypatch, first)
    world.script(_receipt_reply(), _receipt_reply())
    held = Gate("admission", pause=True)
    held.at(monkeypatch, call_reservation, "lock_controls", "controls", after=True)
    tenant = lock_on(Tenant)
    y0, ready = finalizer(monkeypatch, {"tenant": ("before", tenant)})
    passed = Gate("finalize", {"passed": ("after", tenant)})
    passed.at(monkeypatch, call_protocol, "finalize", armed=True)

    def emit() -> object:
        with connection.cursor() as cursor:
            cursor.execute("SET lock_timeout = '2s'")
        return _emit(world, first)()

    # When the finalization reaches the tenant row under a 2 s lock_timeout.
    outcome = recorder.run(
        "probe",
        lambda: race(
            (Session("admission", _emit(world, second)), held),
            (Session("finalize", emit), ready),
            y0,
            hold=True,
        ),
    )
    recorder.settle()
    # Then it timed out at that statement and no other: the controls are FOR
    # SHARE, which an admission's lock excludes. The admission's receipt
    # completes, and the first call stays sent under its live lease.
    assert (held.fired, ready.fired, passed.fired) == ("controls", "tenant", "")
    timed_out = ("raised", "OperationalError", "55P03")
    assert outcome == {"admission": RETURNED, "finalize": timed_out}
    assert _states(world) == [CallState.STARTED, CallState.SUCCESS]
    assert_call_invariants(recorder.trace, passes=[("returned", outcome)], sends=1)


# D-i-1a's cell in Part A's caller x cut table (review :1988, F-2 condition 2).
CELLS: Final = {
    ("settlement-contention", "receipt"): test_c_finalize_meets_a_dispatch_barrier,
}
