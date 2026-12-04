"""45-call-lifecycle D-i-1: the controls' lock modes, and the finalizers' (AXRM-045).

(c) races a receipt's client-cause 403 finalization against another receipt's
dispatch barrier (ub (c), architect (c), barrier form). The holder probe pins the
mode: a finalization times out at the tenant row an admission holds (review :2535).
The two edge witnesses hold the connection in the controls, or in the firm `_lock`,
while a firm issue is inserted beside it (architect (f), no ub label). The termo
cell records the firm finalizer and its restore (D-i-1b). The receipt, page and
restore cells record every transaction of a run under R1-R5, and the statement
cases self-test the recorder (D-i-2). Each witness ends with the shared check
(:2145, :2306). D-ii-1 (:2974): two client-403 owners, and architect (d)'s
sibling, meet at the client; a page is kept beside a held consultation; and each
consumer names client and consultation only in their modes (K6, K7). D-ii-2: a
refused page owns its work before the budget, and the statement cases judge the
multi-row rule (K10; :2974, :3250). B-2 (:3643): the firm finalizer owns a termo
403 itself, and a termo accepted meanwhile waits at the connection the owner reads
the termo head under.
"""

from __future__ import annotations

import base64
import json
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, Final, cast
from uuid import UUID, uuid4

import pytest
from django.db import connection
from django.test import override_settings

from apps.clients.models import ClientCompany
from apps.core.tenancy import tenant_context
from apps.cycles.models import Exception as CycleException
from apps.cycles.models import ServiceCycle
from apps.integrations import (
    call_protocol,
    call_reservation,
    firm_calls,
    provider_replay,
)
from apps.integrations.authority import head_record, revoke_authority
from apps.integrations.budget import BUDGET_LOCK
from apps.integrations.budget_models import ProviderReservation
from apps.integrations.call_contracts import (
    CLAIM_SITE,
    AdmissionDeniedError,
    CallRequest,
)
from apps.integrations.call_models import (
    CallState,
    FirmProviderCall,
    ProviderCall,
    ProviderCallAttempt,
    ProviderEffectBarrier,
)
from apps.integrations.models import (
    AuthorityRecord,
    AuthorityStatus,
    FirmAuthorization,
    IntegrationIssue,
    IssueReason,
    ProviderConnection,
)
from apps.integrations.serpro import authorization, payments, work
from apps.integrations.serpro import tasks as serpro_tasks
from apps.integrations.serpro.authorization import TermoSubmission, submit_termo
from apps.integrations.serpro.models import (
    FirmIntegrationIssue,
    PaymentPage,
    PaymentQuery,
    PaymentQueryState,
)
from apps.integrations.serpro.pagtoweb import PAGE_OPERATION, PAGE_SIZE
from apps.integrations.serpro.work import (
    CLIENT_ABSENT,
    PROC_MISSING,
    own_firm_condition,
    own_firm_result,
)
from apps.obligations import federal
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
    named,
    owners_with_keep,
    protocol,
    r1,
    r2,
    r3,
    r4,
    r5,
    race,
    recorded,
)
from tests.integrations.pagtoweb_support import WINDOW, World, world
from tests.integrations.sitfis_support import _open_cycle

if TYPE_CHECKING:
    from collections.abc import Callable

    from django.db.models import Model

    from apps.integrations.serpro.pagtoweb import PageAdapter

pytestmark = pytest.mark.django_db(transaction=True)
__all__ = ["world"]

ISSUE: Final = rf'^\s*INSERT INTO "?{FirmIntegrationIssue._meta.db_table}"?'
CONNECTION: Final = {"connection": ("after", lock_on(ProviderConnection))}
TERMO_019: Final = "AcessoNegado-ICGERENCIADOR-019"
FIRM: Final = "firm-issue:autorizacao_procurador_ausente:aberta"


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


def test_two_client_403_owners_meet_at_the_client(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given one client's two receipts, both answered 403/022: each finalization
    # holds its receipt's KEY SHARE on the client before its owner locks the client
    # to append the absence (:2306 point 4; :2974).
    first, second = _receipts(world, "DAS000000000045", "DAS000000000046")
    recorder = _bound(world, monkeypatch, first)
    world.script(pagtoweb_support.denied(), pagtoweb_support.denied())
    client = {"client": ("before", lock_on(ClientCompany))}
    held = Gate("first", client, pause=True)
    held.at(monkeypatch, call_protocol, "finalize", armed=True)
    y0, ready = finalizer(monkeypatch, client)
    # When the second owner locks the client the first one is about to lock.
    outcome = recorder.run(
        "race",
        lambda: race(
            (Session("first", _emit(world, first)), held),
            (Session("finalize", _emit(world, second)), ready),
            y0,
        ),
    )
    recorder.settle()
    # Then neither owner waited for the other's key: both receipts are denied, and
    # the client's absence is appended once.
    assert (held.fired, ready.fired) == ("client", "client")
    assert outcome == {"first": RETURNED, "finalize": RETURNED}
    assert _states(world) == [CallState.DENIED, CallState.DENIED]
    with tenant_context(world.termo.tenant.pk):
        absent = AuthorityRecord.objects.filter(
            status=AuthorityStatus.AUSENTE_DETECTADA
        )
        assert absent.count() == 1
    assert_call_invariants(recorder.trace, passes=[("returned", outcome)], sends=1)


def _unused_page(world: World) -> tuple[PaymentQuery, Callable[[], object]]:
    """A consultation's first page, reserved, then refused at its claim for the
    client's absent authority; that refusal rolled back, so the page stays reserved
    until its settlement releases it (architect (d), its sibling)."""
    tenant = world.termo.tenant.pk
    with tenant_context(tenant):
        client = ClientCompany.objects.get(pk=world.termo.client.pk)
        query = payments.open_payment_query(client, WINDOW, actor=None, nonce="d")
    key = payments._page_key(query, 0)
    request = CallRequest(PAGE_OPERATION, key, key, key)
    row = call_protocol.reserve(tenant, query.link_id, request)
    error = AdmissionDeniedError(CallState.AUTHORITY, reason=CLIENT_ABSENT)
    refusal = error.at(CLAIM_SITE, retry=False, call_id=row.pk)
    return query, lambda: payments._refused(query, 0, key, refusal, runner=uuid4())


def _ended(world: World, query: PaymentQuery) -> tuple[str, str]:
    with tenant_context(world.termo.tenant.pk):
        page = ProviderCall.objects.get(request_key=payments._page_key(query, 0))
        return PaymentQuery.objects.get(pk=query.pk).state, page.state


def test_d_a_refused_page_and_a_receipt_finalize_meet_at_the_client(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a receipt about to finalize, and a refused page's settlement holding the
    # budget once it released its unused page, before `_still_absent` locks the
    # client (architect (d), its sibling; :2974).
    [payment] = _receipts(world, "DAS000000000045")
    recorder = _bound(world, monkeypatch, payment)
    query, settle = _unused_page(world)
    world.script(_receipt_reply())
    refused = Gate("refused", {"budget": ("after", BUDGET)}, pause=True)
    y0, ready = finalizer(monkeypatch, {"budget": ("before", BUDGET)})
    # When the finalization, holding its receipt's KEY SHARE on the client, reaches
    # that budget.
    outcome = recorder.run(
        "race",
        lambda: race(
            (Session("refused", settle, refused), refused),
            (Session("finalize", _emit(world, payment)), ready),
            y0,
        ),
    )
    recorder.settle()
    # Then the settlement's client lock never waited for that key: the consultation
    # ends sem procuracao, its page released, and the receipt is kept.
    assert (refused.fired, ready.fired) == ("budget", "budget")
    assert outcome == {"refused": RETURNED, "finalize": RETURNED}
    assert _states(world) == [CallState.SUCCESS]
    assert _ended(world, query) == (PaymentQueryState.SEM_PROCURACAO, "cancelada")
    assert_call_invariants(recorder.trace, passes=[("returned", outcome)], sends=1)


PAGE: Final = rf'^\s*INSERT INTO "?{PaymentPage._meta.db_table}"?'


def _keep_next_page(world: World, query: PaymentQuery) -> Callable[[], object]:
    """A page call's keep of the consultation's next page (`payments._keeper`)."""
    adapter = cast("PageAdapter", SimpleNamespace(records=()))

    def keep() -> None:
        with tenant_context(world.termo.tenant.pk):
            call = ProviderCall.objects.get(request_key=payments._page_key(query, 0))
            payments._keeper(query, 1, adapter)(call)

    return keep


def test_a_page_is_kept_beside_a_held_consultation(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a refused page's settlement holding its consultation (K7; :2974).
    query, settle = _unused_page(world)
    key = payments._page_key(query, 0)
    calls = ProviderCall.objects
    recorder = Recorder(
        monkeypatch,
        world.termo.tenant.pk,
        lambda: key,
        lambda: set(calls.filter(request_key=key).values_list("pk", flat=True)),
    )
    held = Gate("refused", {"query": ("after", lock_on(PaymentQuery))}, pause=True)
    insert = Gate("MainThread", {"insert": ("before", PAGE)})
    # When the consultation's next page is kept, under a 2 s lock_timeout.
    outcome = recorder.run(
        "edge",
        lambda: edge(
            (Session("refused", settle, held), held),
            _keep_next_page(world, query),
            insert,
        ),
    )
    recorder.settle()
    # Then the keep never waits on the consultation's mutex, and the settlement
    # ends it sem procuracao.
    assert (held.fired, insert.fired) == ("query", "insert")
    assert outcome == {"actor": RETURNED, "refused": RETURNED}
    assert _ended(world, query) == (PaymentQueryState.SEM_PROCURACAO, "cancelada")
    assert_call_invariants(recorder.trace, passes=[("returned", outcome)], sends=0)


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
    world: World, monkeypatch: pytest.MonkeyPatch, reply: Reply | None = None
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
    world.script(pagtoweb_support.termo_reply() if reply is None else reply)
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


FIRM_ENDS: Final = {
    # reply: (the reply, the call's end, the work its owner takes inside the finalizer)
    "accepted": (pagtoweb_support.termo_reply(), CallState.SUCCESS, set()),
    "refused": (pagtoweb_support.denied(code=TERMO_019), CallState.DENIED, {FIRM}),
    "reset": (
        Reply(reset=True),
        CallState.UNCERTAIN,
        {"firm-issue:chamada_provedor_incerta:aberta"},
    ),
}


@pytest.mark.parametrize("case", sorted(FIRM_ENDS))
def test_the_firm_finalizer_shares_its_controls(
    world: World, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    # Given a recorder on every firm transaction and `_restore_firm` (:2145), its
    # owner phased, and the termo accepted, refused 403/019 or reset (:3643).
    locks = LockRecorder()
    for owner, name in (
        (authorization, "firm_reserve"),
        (authorization, "firm_claim"),
        (firm_calls, "firm_begin_io"),
        (firm_calls, "firm_finalize"),
        (provider_replay, "_restore_firm"),
    ):
        locks.watch(monkeypatch, owner, name)
    owned = locks.phased("owner", own_firm_result)
    monkeypatch.setattr(firm_calls, "own_firm_result", owned)
    reply, state, work = FIRM_ENDS[case]
    recorder, submit = _termo(world, monkeypatch, reply)
    # When the termo is sent again, and the journal is replayed after a restore.
    recorder.run("submit", submit)
    with override_settings(PROVIDERS_PAUSED=True):
        recorder.run("replay", lambda: provider_replay.reconcile(uuid4()))
    recorder.settle()
    # Then the firm finalizer took tenant and connection FOR SHARE before its row,
    # and every transaction kept the order: no connection FOR UPDATE (R1, R3-R5).
    # Its result was owned inside it: a 403 before the reservation, an
    # uncertainty issue after it.
    [finalized] = locks.calls["firm_finalize"]
    assert (r2(finalized, 2), faults(locks)) == ([], {})
    assert ("owner" in {lock.phase for lock in finalized}) is bool(work)
    assert_call_invariants(
        recorder.trace,
        passes=[("returned", state), ("returned", 0)],
        sends=1,
        owned=frozenset(work),
        resolvers={"replay"},
    )


# The modes this transaction holds on a table, from `pg_locks` for its own pid.
HELD: Final = (
    "SELECT l.mode FROM pg_locks l JOIN pg_class c ON c.oid = l.relation"
    " WHERE l.pid = pg_backend_pid() AND l.granted AND c.relname = %s"
)


def test_a_termo_accepted_meanwhile_waits_at_the_connection_its_owner_reads_under(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a newer termo sent and accepted, its worker about to record the
    # acceptance (the connection FOR UPDATE), and the termo sent again, refused
    # 403/019, its owner paused right after reading the termo head (:3643).
    termo, tenant = world.termo, world.termo.tenant.pk
    with tenant_context(tenant):
        version = ProviderConnection.objects.get().version
    accepted, refused = (
        TermoSubmission(
            termo.connection.pk,
            termo.document.pk,
            version + bump,
            termo.parties,
            world.gateway.origin,
        )
        for bump in (0, 1)
    )
    world.script(
        pagtoweb_support.termo_reply(), pagtoweb_support.denied(code=TERMO_019)
    )

    def bound() -> str:  # the refused call, once its 403 is recorded
        found = FirmProviderCall.objects.filter(provider_code=TERMO_019)
        return next(iter(found.values_list("request_key", flat=True)), "")

    recorder = Recorder(
        monkeypatch,
        tenant,
        bound,
        lambda: set(FirmProviderCall.objects.values_list("pk", flat=True)),
    )
    sent, held = Gate("accept", pause=True), Gate("termo", pause=True)
    ready = Gate("accept")  # armed once the acceptance's worker has sent
    perform, read, modes = firm_calls.firm_perform, work._accepted_since, list[str]()

    def performed(*args: Any) -> object:  # noqa: ANN401
        result = perform(*args)
        ready.points = {"connection": ("before", lock_on(ProviderConnection))}
        sent.hit("sent")  # the acceptance's worker, holding nothing
        return result

    def accepted_since(*args: Any) -> bool:  # noqa: ANN401
        accepted = read(*args)
        with connection.cursor() as cursor:
            cursor.execute(HELD, [ProviderConnection._meta.db_table])
            modes.extend(mode for (mode,) in cursor.fetchall())
        held.hit("read")
        return bool(accepted)

    monkeypatch.setattr(authorization, "firm_perform", performed)
    monkeypatch.setattr(work, "_accepted_since", accepted_since)

    def accept() -> object:
        with connection.cursor() as cursor:
            cursor.execute("SET lock_timeout = '2s'")
        return submit_termo(termo.actor, tenant, accepted)

    # When the acceptance takes the connection, under a 2 s lock_timeout, while the
    # owner holds what it read the head under.
    outcome = recorder.run(
        "probe",
        lambda: race(
            (
                Session("termo", lambda: submit_termo(termo.actor, tenant, refused)),
                held,
            ),
            (Session("accept", accept, ready), ready),
            sent,
            hold=True,
        ),
    )
    recorder.settle()
    # Then the owner read under the connection's row lock, the finalizer's FOR
    # SHARE, and the acceptance timed out at exactly that lock: they serialize.
    assert (sent.fired, held.fired, ready.fired) == ("sent", "read", "connection")
    assert modes == ["RowShareLock"]
    timed_out = ("raised", "OperationalError", "55P03")
    assert outcome == {"termo": RETURNED, "accept": timed_out}
    assert_call_invariants(
        recorder.trace, passes=[("returned", outcome)], sends=1, owned=frozenset({FIRM})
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
    # Then each transaction took the client before the budget (R1, R5), sharing it.
    assert faults(locks) == {}
    assert named(recorded(locks), 6) == {(CLIENT, "KEY SHARE")}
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


CLIENT: Final = ClientCompany._meta.db_table
QUERY: Final = PaymentQuery._meta.db_table
CYCLES: Final = ServiceCycle._meta.db_table


def _revoke(world: World, _: pytest.MonkeyPatch) -> Callable[[], object]:
    """Staff revoke the client's PAGTOWEB authority (`_locked_head`)."""
    client, tenant = world.termo.client.pk, world.termo.tenant.pk

    def revoke() -> object:
        with tenant_context(tenant):
            head = head_record(client, "pagtoweb")
            assert head is not None
            return revoke_authority(
                world.termo.actor,
                client,
                service="pagtoweb",
                expected_version=head.version,
            )

    return revoke


def _request(world: World, monkeypatch: pytest.MonkeyPatch) -> Callable[[], object]:
    """Staff ask for a consultation; its run, enqueued on commit, is held here."""
    held = SimpleNamespace(delay=lambda *_: None)
    monkeypatch.setattr(serpro_tasks, "run_payment_query_task", held)

    def request() -> object:
        with tenant_context(world.termo.tenant.pk):
            return payments.queue_payment_consultation(
                world.termo.actor,
                world.termo.client.pk,
                WINDOW,
                expected_latest=None,
                nonce="modes",
            )

    return request


def _consult(world: World, _: pytest.MonkeyPatch) -> Callable[[], object]:
    """A scheduled consultation of two pages, the first one full."""
    world.script(
        pagtoweb_support.page(pagtoweb_support.darfs(PAGE_SIZE)),
        pagtoweb_support.page([pagtoweb_support.item("DAS000000000045")]),
    )
    return world.consult


def _refused_page(world: World, _: pytest.MonkeyPatch) -> Callable[[], object]:
    return _unused_page(world)[1]


MODES: Final = {
    # case: (the entry point, given the world; what it names at 5 and 6)
    "staff authority": (_revoke, {(CLIENT, "NO KEY UPDATE")}),
    "staff consultation": (_request, {(CLIENT, "NO KEY UPDATE")}),
    "scheduled consultation": (
        _consult,
        {(CLIENT, "NO KEY UPDATE"), (CLIENT, "KEY SHARE"), (QUERY, "NO KEY UPDATE")},
    ),
    "refused page": (
        _refused_page,
        {(CLIENT, "NO KEY UPDATE"), (QUERY, "NO KEY UPDATE")},
    ),
}


def test_a_refused_page_owns_its_work_before_the_budget(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a refused page's settlement: its receipt resolves the page's call (R4's
    # named exception), and `_finish` releases the unused page and owns the absence,
    # revoked since, on an open cycle (K10; :2974).
    _open_cycle(world.termo, world.termo.actor)
    query, settle = _unused_page(world)
    _revoke(world, monkeypatch)()
    key = payments._page_key(query, 0)
    calls = ProviderCall.objects
    recorder = Recorder(
        monkeypatch,
        world.termo.tenant.pk,
        lambda: key,
        lambda: set(calls.filter(request_key=key).values_list("pk", flat=True)),
    )
    locks = LockRecorder()
    resolve = locks.phased("_resolve_call", federal._resolve_call)
    monkeypatch.setattr(federal, "_resolve_call", resolve)
    # When it runs, each transaction recorded.
    with locks.transactions() as found:
        recorder.run("settle", settle)
    recorder.settle()
    # Then it owned the client's absence before the budget, and took the unused
    # page without waiting for its row (R4, R5).
    assert [each for each in map(conform, found) if each] == []
    assert any(lock.table == CYCLES for each in found for lock in each)
    assert _ended(world, query) == (PaymentQueryState.SEM_PROCURACAO, "cancelada")
    assert_call_invariants(recorder.trace, passes=[("returned", query)], sends=0)


@pytest.mark.parametrize("case", sorted(MODES))
def test_each_consumer_names_client_and_consultation_no_key(
    world: World, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    # Given a staff command or a consultation step that takes the client or the
    # consultation as its mutex (K6, K7; :2974).
    entry, modes = MODES[case]
    action = entry(world, monkeypatch)
    # When it runs, every statement recorded.
    with LockRecorder().everything() as locks:
        action()
    # Then it never locked either FOR UPDATE (R3), only in their modes.
    assert r3(locks) == []
    assert named(locks, 5, 6) == modes


# D-i's cells in Part A's caller x cut table (review :1988, F-2 condition 2).
CELLS: Final[dict[tuple[str, str], Callable[..., None]]] = {
    ("claim-contention", "page"): test_each_page_transaction_keeps_the_order,
    ("claim-contention", "receipt"): test_a_firm_issue_opens_beside_held_controls,
    ("claim-contention", "termo"): test_a_firm_issue_opens_beside_a_held_firm_lock,
    ("settlement-contention", "receipt"): test_c_finalize_meets_a_dispatch_barrier,
    ("settlement-contention", "termo"): test_the_firm_finalizer_shares_its_controls,
    (
        "settlement-contention",
        "page",
    ): test_a_refused_page_owns_its_work_before_the_budget,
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


OTHER: Final = uuid4()


def _other(model: type[Model], tail: str = "FOR UPDATE") -> Statement:
    """A locking SELECT of another row of `model` (the multi-row rule, :3250)."""
    sql = f'SELECT 1 FROM "{model._meta.db_table}" WHERE "id" = %s {tail}'  # noqa: S608 - fed to the recorder, never run
    return sql, [OTHER]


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
REPORT: Final = _lock(FiscalSituationReport, "FOR NO KEY UPDATE")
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
        REPORT,
        _lock(ProviderCall, "FOR UPDATE SKIP LOCKED"),
    ],
    "a call row in _resolve_call": [REPORT, "_resolve_call", _lock(ProviderCall)],
    "an uncertainty issue after the budget": [
        ADVISORY,
        _lock(IntegrationIssue, "FOR UPDATE", "", IssueReason.CHAMADA_PROVEDOR_INCERTA),
    ],
    "the receipt before keep": [_lock(ProviderCall), RECEIPT, "keep", REPORT],
    "the receipt's key, then the client's mutex": [
        *(_lock(ProviderCall), RECEIPT, _lock(ClientCompany, "FOR NO KEY UPDATE")),
    ],
    "a held row locked again, and its key": [
        *(_lock(ClientCompany, "FOR KEY SHARE"), _lock(ServiceCycle)),
        *(_lock(ClientCompany, "FOR KEY SHARE"), _insert(CycleException, **KEY)),
    ],
    "another row of a held table": [_lock(ServiceCycle), _other(ServiceCycle)],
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
    "a client FOR UPDATE": (r3, [_lock(ClientCompany)]),
    "a report FOR UPDATE": (r3, [_lock(FiscalSituationReport)]),
    "a consultation FOR UPDATE": (r3, [_lock(PaymentQuery)]),
    "a key raised to FOR UPDATE": (
        conform,
        [_lock(ServiceCycle, "FOR KEY SHARE"), _lock(ServiceCycle)],
    ),
    "a share raised to NO KEY UPDATE": (
        conform,
        [_lock(Tenant, "FOR SHARE"), _lock(Tenant, "FOR NO KEY UPDATE")],
    ),
    "another client after the cycle": (
        r1,
        [
            *(_lock(ClientCompany, "FOR KEY SHARE"), _lock(ServiceCycle)),
            _other(ClientCompany, "FOR KEY SHARE"),
        ],
    ),
    "another blocking call row after the report": (
        r4,
        [_lock(ProviderCall), REPORT, _other(ProviderCall)],
    ),
    "another cycle after the budget": (
        r5,
        [_lock(ServiceCycle), ADVISORY, _other(ServiceCycle)],
    ),
    "another row raised behind a stronger hold": (
        conform,
        [
            *(_lock(ServiceCycle), _other(ServiceCycle, "FOR KEY SHARE")),
            _other(ServiceCycle),
        ],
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
