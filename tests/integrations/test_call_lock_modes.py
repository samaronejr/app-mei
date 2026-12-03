"""45-call-lifecycle D-i-1: the controls' lock modes, and the finalizers' (AXRM-045).

(c) races a receipt's client-cause 403 finalization against another receipt's
dispatch barrier (ub (c), architect (c), barrier form). The holder probe pins the
mode: a finalization times out at the tenant row an admission holds (review :2535).
The two edge witnesses hold the connection in the controls, or in the firm `_lock`,
while a firm issue is inserted beside it (architect (f), no ub label). The termo
cell records the firm finalizer and its restore (D-i-1b). The receipt, page and
restore cells record every transaction of a run under R1-R5, and the statement
cases self-test the recorder (D-i-2). Each witness ends with the shared check
(:2145, :2306).
"""

from __future__ import annotations

import base64
import json
from typing import TYPE_CHECKING, Final
from uuid import UUID, uuid4

import pytest
from django.db import connection
from django.test import override_settings

from apps.clients.models import ClientCompany
from apps.core.tenancy import tenant_context
from apps.cycles.models import ServiceCycle
from apps.integrations import (
    call_protocol,
    call_reservation,
    firm_calls,
    provider_replay,
)
from apps.integrations.budget import BUDGET_LOCK
from apps.integrations.budget_models import ProviderReservation
from apps.integrations.call_models import (
    CallState,
    FirmProviderCall,
    ProviderCall,
    ProviderCallAttempt,
    ProviderEffectBarrier,
)
from apps.integrations.models import (
    FirmAuthorization,
    IntegrationIssue,
    IssueReason,
    ProviderConnection,
)
from apps.integrations.serpro import authorization, payments
from apps.integrations.serpro.authorization import TermoSubmission, submit_termo
from apps.integrations.serpro.models import FirmIntegrationIssue, PaymentQuery
from apps.integrations.serpro.work import PROC_MISSING, own_firm_condition
from apps.obligations.models import FederalPayment, FiscalSituationReport
from apps.tenants.models import Tenant
from tests.fakes.provider import Reply
from tests.integrations import pagtoweb_support
from tests.integrations.lifecycle_support import assert_call_invariants
from tests.integrations.lock_order_support import (
    BUDGET,
    RETURNED,
    Gate,
    Lock,
    LockRecorder,
    Recorder,
    Session,
    conform,
    deadlocked,
    edge,
    faults,
    finalizer,
    judge,
    lock_on,
    owners_with_keep,
    protocol,
    r1,
    r2,
    r3,
    r4,
    r5,
    race,
)
from tests.integrations.pagtoweb_support import World, world

if TYPE_CHECKING:
    from collections.abc import Callable

    from django.db.models import Model

pytestmark = pytest.mark.django_db(transaction=True)
__all__ = ["world"]

ISSUE: Final = rf'^\s*INSERT INTO "?{FirmIntegrationIssue._meta.db_table}"?'
CONNECTION: Final = {"connection": ("after", lock_on(ProviderConnection))}
TERMO_019: Final = "AcessoNegado-ICGERENCIADOR-019"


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


def _open_firm_issue(world: World) -> Callable[[], object]:
    """The firm-issue insert outside the controls (`own_firm_condition`)."""

    def open_issue() -> None:
        with tenant_context(world.termo.tenant.pk):
            connection = ProviderConnection.objects.get(pk=world.termo.connection.pk)
            own_firm_condition(connection, PROC_MISSING, ["lock-order-edge"])

    return open_issue


def _issues(world: World) -> list[str]:
    with tenant_context(world.termo.tenant.pk):
        return list(FirmIntegrationIssue.objects.values_list("reason", flat=True))


def test_a_firm_issue_opens_beside_held_controls(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a receipt's dispatch start holding the controls, after its connection.
    [payment] = _receipts(world, "DAS000000000045")
    recorder = _bound(world, monkeypatch, payment)
    world.script(_receipt_reply())  # sent only where the issue cannot open first
    held = Gate("receipt", CONNECTION, pause=True)
    held.at(monkeypatch, call_protocol, "begin_io", armed=True)
    insert = Gate("MainThread", {"insert": ("before", ISSUE)})
    # When a firm issue is inserted beside it, under a 2 s lock_timeout.
    outcome = recorder.run(
        "edge",
        lambda: edge(
            (Session("receipt", _emit(world, payment)), held),
            _open_firm_issue(world),
            insert,
        ),
    )
    recorder.settle()
    # Then the insert never waits on the connection's mutex, and the dispatch is
    # refused on the block that issue names.
    assert (held.fired, insert.fired) == ("connection", "insert")
    assert outcome == {"actor": RETURNED, "receipt": RETURNED}
    assert _issues(world) == [PROC_MISSING]
    assert _states(world) == [CallState.AUTHORITY]
    assert_call_invariants(recorder.trace, passes=[("returned", outcome)], sends=0)


def _termo(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> tuple[Recorder, Callable[[], object]]:
    """The firm's termo sent again, and a recorder bound to its new firm call."""
    termo, connection = world.termo, world.termo.connection.pk
    with tenant_context(termo.tenant.pk):
        version = ProviderConnection.objects.get().version
        old = list(FirmAuthorization.objects.values_list("pk", flat=True))
    calls = FirmProviderCall.objects

    def key() -> str:
        sent = calls.exclude(authorization__in=old).values_list("request_key")
        return next((found for (found,) in sent), "")

    recorder = Recorder(
        monkeypatch,
        termo.tenant.pk,
        key,
        lambda: set(calls.exclude(authorization__in=old).values_list("pk", flat=True)),
    )
    world.script(pagtoweb_support.termo_reply())
    submission = TermoSubmission(
        connection, termo.document.pk, version, termo.parties, world.gateway.origin
    )
    return (
        recorder,
        lambda: submit_termo(termo.actor, termo.tenant.pk, submission).state,
    )


def test_a_firm_issue_opens_beside_a_held_firm_lock(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a termo submission's firm reservation holding its `_lock`.
    recorder, submit = _termo(world, monkeypatch)
    held = Gate("termo", CONNECTION, pause=True)
    held.at(monkeypatch, firm_calls, "_lock", armed=True)
    insert = Gate("MainThread", {"insert": ("before", ISSUE)})
    # When a firm issue is inserted beside it, under a 2 s lock_timeout.
    outcome = recorder.run(
        "edge",
        lambda: edge((Session("termo", submit), held), _open_firm_issue(world), insert),
    )
    recorder.settle()
    # Then the insert never waits on the connection's mutex, and the termo is sent.
    assert (held.fired, insert.fired) == ("connection", "insert")
    assert outcome == {"actor": RETURNED, "termo": RETURNED}
    assert _issues(world) == [PROC_MISSING]
    assert_call_invariants(recorder.trace, passes=[("returned", outcome)], sends=1)


def test_the_firm_finalizer_shares_its_controls(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a recorder on every firm transaction and `_restore_firm` (:2145).
    locks = LockRecorder()
    for owner, name in (
        (authorization, "firm_reserve"),
        (authorization, "firm_claim"),
        (firm_calls, "firm_begin_io"),
        (firm_calls, "firm_finalize"),
        (provider_replay, "_restore_firm"),
    ):
        locks.watch(monkeypatch, owner, name)
    recorder, submit = _termo(world, monkeypatch)
    # When the termo is sent again, and the journal is replayed after a restore.
    recorder.run("submit", submit)
    with override_settings(PROVIDERS_PAUSED=True):
        recorder.run("replay", lambda: provider_replay.reconcile(uuid4()))
    recorder.settle()
    # Then the firm finalizer took tenant and connection FOR SHARE before its row,
    # and every transaction kept the order: no connection FOR UPDATE (R1, R3-R5).
    [finalized] = locks.calls["firm_finalize"]
    assert (r2(finalized, 2), faults(locks)) == ([], {})
    assert_call_invariants(
        recorder.trace,
        passes=[("returned", CallState.SUCCESS), ("returned", 0)],
        sends=1,
    )


def test_each_receipt_transaction_keeps_the_order(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a recorder on every transaction of a found payment's receipt: its
    # dispatch inserts the effect barrier, a child of the client, before the budget.
    [payment] = _receipts(world, "DAS000000000045")
    recorder = _bound(world, monkeypatch, payment)
    locks = protocol(monkeypatch, payments)
    world.script(_receipt_reply())
    # When the receipt is emitted.
    emitted = recorder.run("emit", _emit(world, payment))
    recorder.settle()
    # Then each transaction took the client before the budget (R1, R5).
    assert faults(locks) == {}
    assert isinstance(emitted, ProviderCall)
    assert _states(world) == [CallState.SUCCESS]
    passes = [("returned", emitted.pk, CallState.SUCCESS)]
    assert_call_invariants(recorder.trace, passes=passes, sends=1)


def test_each_page_transaction_keeps_the_order(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a recorder on every transaction of a consultation's page call, its
    # claim among them (claim-contention x page; review :2535).
    def keys() -> list[str]:
        return [payments._page_key(query, 0) for query in PaymentQuery.objects.all()]

    calls = ProviderCall.objects
    recorder = Recorder(
        monkeypatch,
        world.termo.tenant.pk,
        lambda: next(iter(keys()), ""),
        lambda: set(calls.filter(request_key__in=keys()).values_list("pk", flat=True)),
    )
    locks = protocol(monkeypatch, payments)
    world.script(pagtoweb_support.page([pagtoweb_support.item("DAS000000000045")]))
    # When the page is reserved, claimed, sent and kept.
    query = recorder.run("consult", world.consult)
    recorder.settle()
    # Then each transaction kept the order (R1-R5).
    assert faults(locks) == {}
    assert_call_invariants(recorder.trace, passes=[("returned", query)], sends=1)


def _forget_attempts() -> None:
    """A backup older than every attempt's observation, its calls kept (as
    `test_provider_restore` restores a horizon; the table is append-only)."""
    with connection.cursor() as cursor:
        cursor.execute("RESET ROLE")
        try:
            cursor.execute("TRUNCATE integrations_providercallattempt")
        finally:
            cursor.execute("SET ROLE app_runtime")


def test_the_restore_owns_each_attempt_before_it_settles_any(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a receipt whose first 401 was claimed again and answered 403/019 (the
    # firm's termo), back from a backup taken before either result (K4).
    [payment] = _receipts(world, "DAS000000000045")
    recorder = _bound(world, monkeypatch, payment)
    world.script(Reply(status=401), pagtoweb_support.denied(code=TERMO_019))
    emitted = recorder.run("emit", _emit(world, payment))
    assert isinstance(emitted, ProviderCall)
    recorder.backup("backup", _forget_attempts)
    locks = LockRecorder()
    locks.watch(monkeypatch, provider_replay, "_restore")
    # When the journal is replayed.
    with override_settings(PROVIDERS_PAUSED=True):
        recorder.run("replay", lambda: provider_replay.reconcile(uuid4()))
    recorder.settle()
    # Then both attempts were owned before either was settled: the termo's firm
    # issue, then the budget (R1, R5).
    assert faults(locks) == {}
    assert_call_invariants(
        recorder.trace,
        # The receipt's two attempts and the page's one are observed again.
        passes=[("returned", emitted.pk, CallState.DENIED), ("returned", 3)],
        sends=2,
        owned=frozenset({"firm-issue:autorizacao_procurador_ausente:aberta"}),
    )


# D-i's cells in Part A's caller x cut table (review :1988, F-2 condition 2).
CELLS: Final = {
    ("claim-contention", "page"): test_each_page_transaction_keeps_the_order,
    ("claim-contention", "receipt"): test_a_firm_issue_opens_beside_held_controls,
    ("claim-contention", "termo"): test_a_firm_issue_opens_beside_a_held_firm_lock,
    ("settlement-contention", "receipt"): test_c_finalize_meets_a_dispatch_barrier,
    ("settlement-contention", "termo"): test_the_firm_finalizer_shares_its_controls,
}
GOOD: Final = [
    Lock(1, "tenants_tenant", "SHARE"),
    Lock(2, "integrations_providerconnection", "SHARE"),
    Lock(3, "integrations_clientproviderlink", "SHARE"),
    Lock(4, "integrations_providercall", "UPDATE"),
]
NEGATIVES: Final = {
    # negative: (the rule that must reject it, the acquisitions)
    "missing controls": (r2, [GOOD[3]]),
    "late controls": (r2, [GOOD[3], *GOOD[:3]]),
    "wrong mode": (r2, [Lock(1, "tenants_tenant", "NO KEY UPDATE"), *GOOD[1:]]),
    "connection FOR UPDATE": (
        r3,
        [*GOOD, Lock(2, "integrations_providerconnection", "UPDATE")],
    ),
    "owners and keep": (
        owners_with_keep,
        [
            *GOOD,
            Lock(6, "clients_clientcompany", "UPDATE", "owner"),
            Lock(5, "obligations_fiscalsituationreport", "UPDATE", "keep"),
        ],
    ),
}


@pytest.mark.parametrize("negative", sorted(NEGATIVES))
def test_the_recorder_rejects_each_negative(negative: str) -> None:
    # Given a finalization in the order, and one way each rule can be broken.
    # Then the order passes, and the rule it breaks rejects each negative
    # (self-tests, no red credit; :2145 condition 4).
    rule, locks = NEGATIVES[negative]
    assert judge(GOOD) == []
    assert rule(locks) != []


Statement = tuple[str, list[object]] | str
ROW: Final = uuid4()
KEY: Final = {"tenant_id": ROW, "client_id": ROW}
ADVISORY: Final[Statement] = ("SELECT pg_advisory_xact_lock(%s)", [BUDGET_LOCK])
SAVEPOINT: Final[Statement] = ('SAVEPOINT "s1"', [])


def _lock(
    model: type[Model], tail: str = "FOR UPDATE", joined: str = "", *values: object
) -> Statement:
    """A locking SELECT of one row, joining `joined` when named."""
    join = f' INNER JOIN "{joined}" ON (true)' if joined else ""
    table = model._meta.db_table
    sql = f'SELECT 1 FROM "{table}"{join} WHERE "id" = %s {tail}'  # noqa: S608 - fed to the recorder, never run
    return sql, [ROW, *values]


def _insert(model: type[Model], **row: object) -> Statement:
    names, marks = ", ".join(f'"{name}"' for name in row), ", ".join(["%s"] * len(row))
    sql = f'INSERT INTO "{model._meta.db_table}" ({names}) VALUES ({marks})'  # noqa: S608 - fed to the recorder, never run
    return sql, [*row.values()]


def _save(model: type[Model], **row: object) -> Statement:
    table, sets = model._meta.db_table, ", ".join(f'"{name}" = %s' for name in row)
    sql = f'UPDATE "{table}" SET {sets} WHERE "{table}"."id" = %s'  # noqa: S608 - fed to the recorder, never run
    return sql, [*row.values(), ROW]


def _recorded(*statements: Statement) -> list[Lock]:
    """Statements through the recorder as one transaction runs them; a name, a phase."""
    locks = LockRecorder()
    for each in statements:
        if isinstance(each, str):
            locks.phase = each
        else:
            locks(lambda *_: None, *each, many=False, context=None)
    return locks.current


CONNECTED: Final = ProviderConnection._meta.db_table
SAVE: Final = _save(ProviderCall, **KEY, link_id=ROW, retry_of_id=None)
RECEIPT: Final = _insert(ProviderCallAttempt, **KEY, call_id=ROW)
CONFORMING: Final[dict[str, list[Statement]]] = {
    "a joined row outside OF": [
        _lock(ProviderCall, f'FOR UPDATE OF "{ProviderCall._meta.db_table}"', CONNECTED)
    ],
    "a null key": [
        _lock(ClientCompany, "FOR KEY SHARE"),
        _lock(ServiceCycle),
        _insert(IntegrationIssue, **KEY, link_id=None),
    ],
    "a first save": [ADVISORY, SAVE],
    "a new row under the budget": [
        ADVISORY,
        _insert(ProviderEffectBarrier, tenant_id=ROW),
    ],
    "another advisory lock": [(ADVISORY[0], [BUDGET_LOCK + 1]), _lock(ServiceCycle)],
    "a savepoint rolled back": [
        *(_lock(ServiceCycle), SAVEPOINT, _lock(ClientCompany)),
        *(('ROLLBACK TO SAVEPOINT "s1"', []), ('RELEASE SAVEPOINT "s1"', [])),
    ],
    "a call row that never waits": [
        _lock(FiscalSituationReport),
        _lock(ProviderCall, "FOR UPDATE SKIP LOCKED"),
    ],
    "a call row in _resolve_call": [
        *(_lock(FiscalSituationReport), "_resolve_call", _lock(ProviderCall)),
    ],
    "an uncertainty issue after the budget": [
        ADVISORY,
        _lock(IntegrationIssue, "FOR UPDATE", "", IssueReason.CHAMADA_PROVEDOR_INCERTA),
    ],
    "the receipt before keep": [
        *(_lock(ProviderCall), RECEIPT, "keep", _lock(FiscalSituationReport)),
    ],
}
REJECTED: Final[
    dict[str, tuple[Callable[[list[Lock]], list[str]], list[Statement]]]
] = {
    "a joined row": (r3, [_lock(ProviderCall, joined=CONNECTED)]),
    "a key after the budget": (r1, [ADVISORY, _insert(ProviderReservation, **KEY)]),
    "a second save's keys": (r1, [ADVISORY, SAVE, SAVE]),
    "a savepoint released": (
        r1,
        [
            _lock(ServiceCycle),
            SAVEPOINT,
            _lock(ClientCompany),
            ('RELEASE SAVEPOINT "s1"', []),
        ],
    ),
    "a blocking call row after the report": (
        r4,
        [_lock(FiscalSituationReport), _lock(ProviderCall)],
    ),
    "a work row after the budget": (r5, [ADVISORY, _lock(ServiceCycle)]),
    "keep after another client lock": (
        r1,
        [
            _lock(ProviderCall),
            _lock(ClientCompany),
            "keep",
            _lock(FiscalSituationReport),
        ],
    ),
    "the receipt before a body row": (
        r1,
        [_lock(ProviderCall), RECEIPT, _lock(FiscalSituationReport)],
    ),
}


@pytest.mark.django_db
def test_the_recorder_reads_each_statement() -> None:
    # Given statements as a transaction runs them: joins and OF lists, the keys an
    # insert or a second save takes, savepoints, locks that never wait, R1's pair.
    # Then each conforming case conforms, and each negative is rejected by the rule
    # it breaks (self-tests, no red credit; :2145 condition 4, :2804).
    read = {case: conform(_recorded(*each)) for case, each in CONFORMING.items()}
    assert read == {case: [] for case in CONFORMING}
    missed = [
        case for case, (rule, each) in REJECTED.items() if not rule(_recorded(*each))
    ]
    assert missed == []
