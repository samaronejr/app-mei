"""45-call-lifecycle D-i and D-ii-1: two transactions meet at a lock (AXRM-045).

Each witness races two real entry points (`lock_order_support`). On the parent,
PostgreSQL ends one session with `deadlock detected`; at the head, the finalizer
waits at the tenant row, or at the report, and both commit. Each then asserts the
committed outcome and ends with the shared check (review :2145, :2306, :2535).
The finalize cells record R2, R3 and owners vs keep (D-i-1b); the protocol cells
record every transaction of a run, and a lapsed claim, under R1-R5 (D-i-2). Labels:
ub (a1), (a2), (b), (b3) and (b'), and (f), which is architect (e); the notice
witness (:2145 condition 2) has neither consult's label. D-ii-1 (:2974): ub (k)
and (e) meet at the client's mutex, a review is inserted beside held reports, and
the report run and the guide click name client, report and consultation only in
their modes (K6, K7). D-ii-2 (:2974, :3250): the consumers own their work before
the budget, ub (h) and a keep adopting its report meet a client owner at the cycle,
a stalled report's owner shares the client before a notice's cycle, a budget alert
waits in its own transaction after commit (and ub (g), K5's killer), and the daily
task runs each evaluator in its own transaction (K11). B-1 (:2931, :3506): a wire
veto closes its attempt in the order, and the call goes back to its retry. B-2
(:3506): a late 403's owner acts before the quarantine (C4), and the notice witness
is a probe: the second 401's owner, in finalize now, waits at the tenant first.
"""

from __future__ import annotations

import hashlib
from contextlib import suppress
from dataclasses import replace
from datetime import date, timedelta
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, Final

import pytest
from django.db import connection
from django.db.models import F
from django.utils import timezone

from apps.audit.models import Event
from apps.audit.services import ObjectRef, record_event
from apps.clients.models import ClientCompany
from apps.core.tenancy import tenant_context
from apps.cycles.evidence import EvidenceLink
from apps.cycles.models import (
    CycleEvent,
    FederalReportReview,
    ServiceCycle,
)
from apps.cycles.models import Exception as CycleException
from apps.cycles.services.federal_review import (
    record_federal_report_review,
    report_input_digest,
)
from apps.cycles.tasks import open_exceptions_for_tenant
from apps.delivery.notice_authority import NoticeOrigin, lock_notice_scope
from apps.integrations import call_finalization, call_protocol
from apps.integrations.budget_pricing import BudgetDeniedError
from apps.integrations.call_contracts import (
    AdmissionDeniedError,
    CallRequest,
    Claim,
    StaleClaimError,
)
from apps.integrations.call_models import CallState, ProviderCall
from apps.integrations.models import ClientProviderLink, IntegrationIssue, IssueReason
from apps.integrations.serpro import pgmei, sitfis_tasks, work
from apps.integrations.serpro import tasks as serpro_tasks
from apps.integrations.serpro.adapter import SerproAdapter
from apps.integrations.serpro.codec import build_request
from apps.integrations.serpro.models import PaymentQuery
from apps.obligations.models import FederalConsultation, FiscalSituationReport
from apps.tenants.models import Tenant
from tests.fakes.provider import Reply
from tests.fakes.serpro import FakeSerpro
from tests.integrations import pgmei_support
from tests.integrations.lifecycle_support import assert_call_invariants
from tests.integrations.lock_order_support import (
    BUDGET,
    RETURNED,
    Gate,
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
    protocol,
    r3,
    race,
    recorded,
)
from tests.integrations.pgmei_support import GuideWorld, guide_world
from tests.integrations.sitfis_support import (
    World,
    clock,
    denied_403,
    envelope,
    protocol_reply,
    report_reply,
    sitfis,
    world,
)
from tests.integrations.test_sitfis_unopened import Veto, veto

if TYPE_CHECKING:
    from collections.abc import Callable
    from uuid import UUID

    from pytest_django.fixtures import SettingsWrapper

pytestmark = pytest.mark.django_db(transaction=True)
__all__ = ["clock", "guide_world", "veto", "world"]


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _keyed(*keys: str) -> set[UUID]:
    return set(
        ProviderCall.objects.filter(request_key__in=keys).values_list("pk", flat=True)
    )


def _request(step: Any) -> CallRequest:  # noqa: ANN401 - sitfis' private step
    """The call request a SITFIS step's run reserves."""
    body = build_request(step.operation, step.parties, step.data).body
    digest = hashlib.sha256(body).hexdigest()
    return CallRequest(step.operation, step.key, digest, step.key)


def _protocol(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> tuple[Any, Any, Recorder]:
    """A requested report, its protocol step, and a recorder bound to its call."""
    mod = sitfis()
    report = world.request()
    step = mod._decide(world.tenant_id, report.pk)
    assert step is not None
    keys = mod._call_keys(report)
    recorder = Recorder(
        monkeypatch, world.tenant_id, lambda: keys[0], lambda: _keyed(*keys)
    )
    return report, step, recorder


def _reports(world: World, report: Any) -> tuple[str, list[str]]:  # noqa: ANN401
    with tenant_context(world.tenant_id):
        state = FiscalSituationReport.objects.get(pk=report.pk).state
    calls = [*world.calls("SP-SIT-P"), *world.calls("SP-SIT-R")]
    return state, [call.state for call in calls]


def test_a1_a_redelivered_runner_and_the_protocol_finalize_meet_at_the_tenant(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a protocol call about to finalize its success, and a redelivered
    # runner that accepted the recorded protocol, holding the report in reserve.
    mod = sitfis()
    report, step, recorder = _protocol(world, monkeypatch)
    world.script(protocol_reply(0), report_reply())
    runner = Gate("runner", pause=True)
    runner.at(monkeypatch, mod, "admit_emission", "report", after=True)
    y0, ready = finalizer(
        monkeypatch,
        {"budget": ("after", BUDGET), "tenant": ("before", lock_on(Tenant))},
    )
    # When the finalization reaches the budget (parent) or the tenant row (head).
    outcome = recorder.run(
        "race",
        lambda: race(
            (Session("runner", lambda: world.advance(report)), runner),
            (
                Session("finalize", lambda: mod._run(world.tenant_id, report.pk, step)),
                ready,
            ),
            y0,
        ),
    )
    recorder.settle()
    # Then it waited at the tenant row, and both committed: the protocol and the
    # paid report the runner went on to emit.
    assert (runner.fired, ready.fired) == (
        "report",
        "budget" if deadlocked(outcome) else "tenant",
    )
    assert outcome == {"runner": RETURNED, "finalize": RETURNED}
    assert _reports(world, report) == ("emitido", ["sucesso", "sucesso"])
    assert_call_invariants(recorder.trace, passes=[("returned", outcome)], sends=1)


def test_a2_a_refused_emission_and_the_protocol_finalize_meet_at_the_report(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a protocol call about to finalize its success, and `_refused` holding
    # the report over a reserved emission it is about to release.
    mod = sitfis()
    report, step, recorder = _protocol(world, monkeypatch)
    emission = replace(
        step,
        operation="SP-SIT-R",
        key=mod.emission_request_key(report.pk, 1),
        attempt=1,
        data={"protocoloRelatorio": "x"},
    )
    row = call_protocol.reserve(world.tenant_id, emission.link_id, _request(emission))
    world.script(protocol_reply(0))
    refused = Gate("refused", pause=True)
    refused.at(monkeypatch, mod, "release", "release")
    y0, ready = finalizer(
        monkeypatch,
        {
            "budget": ("after", BUDGET),
            "report": ("before", lock_on(FiscalSituationReport)),
        },
    )
    error = AdmissionDeniedError(CallState.AUTHORITY, reason="autorizacao_ausente")
    # When the finalization reaches the budget (parent) or the report (head).
    outcome = recorder.run(
        "race",
        lambda: race(
            (
                Session(
                    "refused",
                    lambda: mod._refused(
                        world.tenant_id, report.pk, emission, error, row.pk
                    ),
                ),
                refused,
            ),
            (
                Session("finalize", lambda: mod._run(world.tenant_id, report.pk, step)),
                ready,
            ),
            y0,
        ),
    )
    recorder.settle()
    # Then `keep` waited for the report before the budget: the emission is
    # cancelled with its slot released, and the protocol is accepted.
    assert (refused.fired, ready.fired) == (
        "release",
        "budget" if deadlocked(outcome) else "report",
    )
    assert outcome == {"refused": RETURNED, "finalize": RETURNED}
    assert _reports(world, report) == ("protocolo_recebido", ["sucesso", "cancelada"])
    assert world.budget().reserved == 0
    assert_call_invariants(recorder.trace, passes=[("returned", outcome)], sends=1)


UNCERTAIN: Final = "issue:chamada_provedor_incerta:aberta"
FIRM: Final = "firm-issue:autorizacao_procurador_ausente:aberta"
FINALIZE: Final = {
    # case: (the protocol's reply, whether its lease lapses before it finalizes,
    # the phases that act, in order, the work it owns)
    "success": (protocol_reply(0), False, ["keep"], set()),
    "client-403": (denied_403(), False, ["owner"], set()),
    "termo-403": (
        denied_403("AcessoNegado-ICGERENCIADOR-019"),
        False,
        ["owner"],
        {FIRM},
    ),
    # The platform's: its owner holds SERPRO and raises the operator alert (:2900).
    "platform-403": (
        denied_403("AcessoNegado-ICGERENCIADOR-021"),
        False,
        ["owner"],
        set(),
    ),
    # A late 403's owner acts before the call turns uncertain (C4; :2145).
    "late client-403": (denied_403(), True, ["owner", "uncertain"], {UNCERTAIN}),
    "late termo-403": (
        denied_403("AcessoNegado-ICGERENCIADOR-019"),
        True,
        ["owner", "uncertain"],
        {FIRM, UNCERTAIN},
    ),
}


@pytest.mark.parametrize("case", sorted(FINALIZE))
def test_finalize_shares_its_controls_before_the_call_row(
    world: World, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    # Given a recorder on finalize, its owner step, its keep and its quarantine
    # (R2, R3; :2306), and in the late cases a lease lapsed before it finalizes.
    reply, lapsed, acting, work = FINALIZE[case]
    mod = sitfis()
    report, step, recorder = _protocol(world, monkeypatch)
    locks = LockRecorder()
    locks.watch(monkeypatch, call_protocol, "finalize", keep_at=2)
    for name, phase in (("own_recorded_denial", "owner"), ("uncertain", "uncertain")):
        real = getattr(call_finalization, name)
        monkeypatch.setattr(call_finalization, name, locks.phased(phase, real))
    record = call_protocol.record_result

    def recorded(dispatch: Any, result: Any) -> None:  # noqa: ANN401
        record(dispatch, result)
        with tenant_context(world.tenant_id):
            lapsed_at = timezone.now() - timedelta(seconds=1)
            calls = ProviderCall.objects.filter(pk=dispatch.claim.call_id)
            calls.update(lease_until=lapsed_at)

    if lapsed:
        monkeypatch.setattr(call_protocol, "record_result", recorded)
    world.script(reply)
    # When the report's protocol call is sent and finalized.
    recorder.run("protocol", lambda: mod._run(world.tenant_id, report.pk, step))
    recorder.settle()
    # Then tenant, connection and link came first, FOR SHARE, the owner step and
    # keep never both acted, and a late 403's owner acted before the quarantine.
    [finalized] = locks.calls["finalize"]
    assert judge(finalized) == []
    phases = dict.fromkeys(lock.phase for lock in finalized)
    assert [phase for phase in phases if phase != "body"] == acting
    assert_call_invariants(
        recorder.trace, passes=[("returned", None)], sends=1, owned=frozenset(work)
    )


AUTH_FAILED: Final = "exception:autenticacao_serpro_recusada:aberta"
PROTOCOL: Final = {
    # case: (the protocol's replies, its sends, the work it owns)
    "success": ((protocol_reply(0),), 1, set()),
    "uncertain": ((Reply(reset=True),), 1, {UNCERTAIN}),
    "401-twice": ((Reply(status=401), Reply(status=401)), 2, {AUTH_FAILED}),
}


@pytest.mark.parametrize("case", sorted(PROTOCOL))
def test_each_protocol_transaction_keeps_the_order(
    world: World, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    # Given a recorder on every transaction of a report's protocol run (:2306).
    replies, sends, owned = PROTOCOL[case]
    mod = sitfis()
    report, step, recorder = _protocol(world, monkeypatch)
    locks = protocol(monkeypatch, mod)
    world.script(*replies)
    # When it is reserved, claimed, sent and finalized: a first 401 claimed again
    # and its reservation inserted, a second 401 owned on the open cycle.
    recorder.run("protocol", lambda: mod._run(world.tenant_id, report.pk, step))
    recorder.settle()
    # Then each took the client before its work rows and the budget (R1-R5), only
    # in KEY SHARE: the protocol shares the client, never as its mutex (:2974).
    assert faults(locks) == {}
    assert named(recorded(locks), 6) == {(CLIENT, "KEY SHARE")}
    assert_call_invariants(
        recorder.trace, passes=[("returned", None)], sends=sends, owned=frozenset(owned)
    )


def test_a_lapsed_claim_takes_the_client_before_its_quarantine(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a real dispatch receipt and no recorded reply, past its lease (:2306).
    _, step, recorder = _protocol(world, monkeypatch)
    locks = LockRecorder()
    locks.watch(monkeypatch, call_protocol, "claim")
    tenant = world.tenant_id

    def claimed() -> object:
        row = call_protocol.reserve(tenant, step.link_id, _request(step))
        return call_protocol.claim(tenant, row.pk)

    ticket = recorder.run("claim", claimed)
    assert isinstance(ticket, Claim)
    call_protocol.begin_io(ticket)
    [call] = world.calls(step.operation)
    world.clock.advance(seconds=121)
    # When another claim finds the lease lapsed.
    recorder.run("lapsed", lambda: call_protocol.claim(tenant, call.pk))
    recorder.settle()
    # Then it quarantined the call with the client taken first (R1, R5), and never
    # sent it.
    assert faults(locks) == {}
    assert [call.state for call in world.calls(step.operation)] == [CallState.UNCERTAIN]
    assert_call_invariants(
        recorder.trace,
        passes=[("returned", ticket), ("returned", None)],
        sends=0,
        owned=frozenset({UNCERTAIN}),
    )


@pytest.mark.parametrize("site", ["claim", "dispatch"])
def test_a_held_call_yields_without_writing(
    world: World, monkeypatch: pytest.MonkeyPatch, site: str
) -> None:
    _, step, recorder = _protocol(world, monkeypatch)
    tenant = world.tenant_id
    row = call_protocol.reserve(tenant, step.link_id, _request(step))
    ticket = call_protocol.claim(tenant, row.pk)
    assert ticket is not None
    held = Gate("holder", pause=True)
    ready = Gate("MainThread", {"call": ("before", lock_on(ProviderCall))})
    modes: list[str] = []
    recorder.capture("before", "holder")

    def hold() -> None:
        with tenant_context(tenant):
            ProviderCall.objects.select_for_update().get(pk=row.pk)
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT l.mode FROM pg_locks l "
                    "JOIN pg_stat_activity a ON a.pid=l.pid "
                    "WHERE a.pid=pg_backend_pid() AND l.granted "
                    "AND l.relation=%s::regclass",
                    [ProviderCall._meta.db_table],
                )
                modes.extend(mode for (mode,) in cursor.fetchall())
            held.hit("call")

    def attempt() -> None:
        if site == "dispatch":
            with pytest.raises(StaleClaimError):
                call_protocol.begin_io(ticket)
        else:
            assert call_protocol.claim(tenant, row.pk) is None
        recorder.capture("after", "holder")

    outcome = recorder.run(
        "busy", lambda: edge((Session("holder", hold), held), attempt, ready)
    )
    assert (held.fired, ready.fired, modes) == ("call", "call", ["RowShareLock"])
    assert outcome == {"actor": RETURNED, "holder": RETURNED}
    before, after = [s for s in recorder.trace if s.label == "holder"]
    assert (before.calls, before.slots, before.budgets) == (
        after.calls,
        after.slots,
        after.budgets,
    )
    passes: list[tuple[object, ...]] = [("returned", outcome)]
    if site == "dispatch":
        # The skipped dispatch left the grant intact. After the holder has
        # left, the same now-expired grant is recovered, not made uncertain.
        world.clock.advance(seconds=121)
        assert call_protocol.claim(tenant, row.pk) is None
        [recovered] = world.calls(step.operation)
        assert (recovered.pk, recovered.state, recovered.attempts) == (
            row.pk,
            CallState.RESERVED,
            0,
        )
        assert recovered.abandoned_leases == 1
        assert all(UNCERTAIN not in snap.owned for snap in recorder.trace)
        reclaimed = recorder.run(
            "new grant", lambda: call_protocol.claim(tenant, row.pk)
        )
        assert isinstance(reclaimed, Claim)
        assert (reclaimed.call_id, reclaimed.fence) == (row.pk, ticket.fence + 2)
        passes.append(("returned", reclaimed))
    recorder.settle()
    assert_call_invariants(recorder.trace, passes=passes, sends=0)


def test_notice_a_second_401_owner_waits_at_the_tenant_a_notice_holds(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a protocol call answered 401 twice, about to finalize the second, whose
    # owner is now finalize's owner step, and a notice holding the client row
    # before its cycle (the probe :3506 asked for, as the holder probe, :2535).
    mod = sitfis()
    report, step, recorder = _protocol(world, monkeypatch)
    world.script(Reply(status=401), Reply(status=401))
    notice = Gate("notice", {"client": ("after", lock_on(ClientCompany))}, pause=True)
    tenant = lock_on(Tenant)
    y0, ready = Gate("owner", pause=True), Gate("owner", {"tenant": ("before", tenant)})
    passed = Gate("owner", {"passed": ("after", tenant)})
    finalize, finalized = call_protocol.finalize, list[object]()

    def second(*args: Any) -> bool:  # noqa: ANN401
        finalized.append(args)
        if len(finalized) == 1:
            return finalize(*args)
        y0.hit("owner")
        with connection.execute_wrapper(ready), connection.execute_wrapper(passed):
            return finalize(*args)

    monkeypatch.setattr(call_protocol, "finalize", second)
    origin = NoticeOrigin("notice", world.termo.client.pk, world.cycle.pk)

    def scope() -> object:
        with tenant_context(world.tenant_id):
            return lock_notice_scope(world.termo.actor, origin)

    def run() -> object:
        with connection.cursor() as cursor:
            cursor.execute("SET lock_timeout = '2s'")
        return mod._run(world.tenant_id, report.pk, step)

    # When the second 401's finalization reaches the tenant row under a 2 s
    # lock_timeout.
    outcome = recorder.run(
        "probe",
        lambda: race(
            (Session("notice", scope, notice), notice),
            (Session("owner", run), ready),
            y0,
            hold=True,
        ),
    )
    recorder.settle()
    # Then it timed out there and nowhere later, holding nothing: the owner waits
    # before the client and the cycle, so it can no longer meet the notice.
    assert (notice.fired, ready.fired, passed.fired) == ("client", "tenant", "")
    timed_out = ("raised", "OperationalError", "55P03")
    assert outcome == {"notice": RETURNED, "owner": timed_out}
    assert [call.state for call in world.calls(step.operation)] == [CallState.STARTED]
    assert_call_invariants(recorder.trace, passes=[("returned", outcome)], sends=2)


def _guide(world: GuideWorld, monkeypatch: pytest.MonkeyPatch) -> Recorder:
    """A recorder bound to the cycle's guide call, as Part A binds it."""
    competence = f"{pgmei_support.COMPETENCE}:{pgmei.consolidation_day().isoformat()}"
    key = f"pgmei-guide:{world.termo.client.pk}:{competence}:0"
    key = hashlib.sha256(key.encode()).hexdigest()
    return Recorder(
        monkeypatch,
        world.tenant_id,
        lambda: key,
        lambda: _keyed(
            *Event.objects.filter(
                action=pgmei.REQUESTED_EVENT, object_id=str(world.cycle.pk)
            ).values_list("metadata__request_key", flat=True)
        ),
    )


def _guide_call(world: GuideWorld) -> UUID:
    with tenant_context(world.tenant_id):
        return ProviderCall.objects.get(operation="SP-DAS").pk


TERMO_403: Final = "[AcessoNegado-ICGERENCIADOR-019]"
B: Final = {
    # case: (the reply, the point that holds the cycle's second lock on the parent,
    # the call's end, the work it owns)
    "uncertain": (
        Reply(reset=True),
        "uncertain",
        CallState.UNCERTAIN,
        {"issue:chamada_provedor_incerta:aberta"},
    ),
    "termo-403": (
        Reply(status=403, body=envelope(403, "", (TERMO_403,))),
        "owner",
        CallState.DENIED,
        {
            "exception:guia_das_nao_obtida:aberta",
            "firm-issue:autorizacao_procurador_ausente:aberta",
        },
    ),
    "call-row": (
        Reply(reset=True),
        "call-row",
        CallState.UNCERTAIN,
        {"issue:chamada_provedor_incerta:aberta"},
    ),
}
HOOKS: Final = {
    "uncertain": (call_finalization, "uncertain"),
    "owner": (call_finalization, "own_recorded_denial"),
}


@pytest.mark.parametrize("case", sorted(B))
def test_b_a_guide_finalize_and_the_guide_settlement_meet_at_the_tenant(
    guide_world: GuideWorld, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    # Given a guide click about to finalize, and the guide's settlement holding
    # the controls (ub (b) before `uncertain()`, (b') before the owner, (b3)
    # after the call row).
    world, (reply, point, state, work) = guide_world, B[case]
    recorder = _guide(world, monkeypatch)
    settle = Gate("settle", pause=True)
    settle.at(monkeypatch, pgmei, "lock_controls", "controls", after=True)
    points = {"tenant": ("before", lock_on(Tenant))}
    if point == "call-row":
        points[point] = ("after", lock_on(ProviderCall))
    y0, ready = finalizer(monkeypatch, points)
    if point in HOOKS:
        ready.at(monkeypatch, *HOOKS[point], point)
    # When the finalization reaches its point (parent) or the tenant row (head).
    with FakeSerpro((reply,)) as peer:
        click = Session(
            "finalize",
            lambda: pgmei.obtain_das_guide(
                world.owner, world.tenant_id, world.cycle.pk, origin=peer.origin
            ),
        )
        outcome = recorder.run(
            "race",
            lambda: race(
                (
                    Session(
                        "settle",
                        lambda: pgmei.settle_guide(world.tenant_id, _guide_call(world)),
                    ),
                    settle,
                ),
                (click, ready),
                y0,
            ),
        )
    recorder.settle()
    # Then the finalization waited at the tenant row, and the guide's call ends
    # owned once, its exposure kept.
    assert (settle.fired, ready.fired) == (
        "controls",
        point if deadlocked(outcome) else "tenant",
    )
    assert outcome == {"settle": RETURNED, "finalize": RETURNED}
    with tenant_context(world.tenant_id):
        assert ProviderCall.objects.get(operation="SP-DAS").state == state
    assert_call_invariants(
        recorder.trace,
        passes=[("returned", outcome)],
        sends=1,
        owned=frozenset(work),
    )


def test_f_a_staff_payments_request_and_a_guide_claim_meet_at_the_link(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a reserved guide, and a staff payments request holding the client
    # row (ub (f), architect (e)).
    from apps.integrations.serpro.pagtoweb import PaymentRange  # noqa: PLC0415
    from apps.integrations.serpro.payments import (  # noqa: PLC0415
        queue_payment_consultation,
    )

    guide = _reserved_guide(world, "lock-order-f")
    key = guide.request_key
    recorder = Recorder(monkeypatch, world.tenant_id, lambda: key, lambda: _keyed(key))
    # The request's run, enqueued on commit, is held here at the module attribute
    # it is imported from: never through a task object another test may shadow.
    runs: list[tuple[object, ...]] = []
    held = SimpleNamespace(delay=lambda *args: runs.append(args))
    monkeypatch.setattr(serpro_tasks, "run_payment_query_task", held)
    staff = Gate("payments", {"client": ("after", lock_on(ClientCompany))}, pause=True)
    ready = Gate("claim", {"controls": ("after", lock_on(ClientProviderLink))})
    window = PaymentRange(date(2026, 9, 1), date(2026, 10, 27))

    def request() -> object:
        with tenant_context(world.tenant_id):
            return queue_payment_consultation(
                world.termo.actor,
                world.termo.client.pk,
                window,
                expected_latest=None,
                nonce="lock-order-f",
            )

    # When the claim holds its controls and the request inserts its query.
    outcome = recorder.run(
        "race",
        lambda: race(
            (Session("payments", request, staff), staff),
            (
                Session(
                    "claim",
                    lambda: call_protocol.claim(world.tenant_id, guide.pk),
                    ready,
                ),
                ready,
            ),
        ),
    )
    recorder.settle()
    # Then the query is inserted under the link's mutex, and the guide is claimed.
    assert (staff.fired, ready.fired) == ("client", "controls")
    assert outcome == {"payments": RETURNED, "claim": RETURNED}
    with tenant_context(world.tenant_id):
        query = PaymentQuery.objects.get()
        assert ProviderCall.objects.get(pk=guide.pk).state == CallState.CLAIMED
    assert runs == [(str(world.tenant_id), str(query.pk))]
    assert_call_invariants(recorder.trace, passes=[("returned", outcome)], sends=0)


def _reserved_guide(world: World | GuideWorld, label: str) -> ProviderCall:
    """A guide reserved for the open cycle, its request recorded first."""
    request = _guide_request(world, label)
    return call_protocol.reserve(world.tenant_id, world.link.pk, request)


def _guide_request(world: World | GuideWorld, label: str) -> CallRequest:
    """A paid guide's request for the open cycle, recorded first."""
    key = _sha(f"{label}:{world.link.pk}")
    with tenant_context(world.tenant_id):
        record_event(
            action=pgmei.REQUESTED_EVENT,
            tenant_id=world.tenant_id,
            actor=world.termo.actor,
            obj=ObjectRef("ServiceCycle", str(world.cycle.pk)),
            metadata={"request_key": key},
        )
    return CallRequest("SP-DAS", key, _sha(key), key)


CLIENT: Final = ClientCompany._meta.db_table
EXCEPTION: Final = rf'^\s*INSERT INTO "?{CycleException._meta.db_table}"?'
REVIEW: Final = rf'^\s*INSERT INTO "?{FederalReportReview._meta.db_table}"?'


def test_k_a_client_owner_and_a_stalled_report_owner_meet_at_the_client(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a protocol call answered 403/022, its owner holding the client to
    # append the absence it then opens on the open cycle, and a stalled report's
    # owner holding that cycle (ub (k); :2974).
    mod = sitfis()
    report, step, recorder = _protocol(world, monkeypatch)
    world.script(denied_403())
    owner = Gate("owner", {"client": ("after", lock_on(ClientCompany))}, pause=True)
    owner.at(monkeypatch, work, "record_authority_denial", armed=True)
    ready = Gate("stalled", {"exception": ("before", EXCEPTION)})
    # When the stalled report's owner inserts its exception, a child of the client.
    outcome = recorder.run(
        "race",
        lambda: race(
            (
                Session("owner", lambda: mod._run(world.tenant_id, report.pk, step)),
                owner,
            ),
            (
                Session(
                    "stalled",
                    lambda: mod.own_stalled_report(world.tenant_id, report.pk),
                    ready,
                ),
                ready,
            ),
        ),
    )
    recorder.settle()
    # Then that insert never waited for the client's mutex: the call is denied, and
    # both owners opened their work on the cycle.
    assert (owner.fired, ready.fired) == ("client", "exception")
    assert outcome == {"owner": RETURNED, "stalled": RETURNED}
    assert [call.state for call in world.calls(step.operation)] == [CallState.DENIED]
    with tenant_context(world.tenant_id):
        opened = CycleException.objects.filter(cycle_id=world.cycle.pk)
        assert set(opened.values_list("reason_code", flat=True)) == {
            "autorizacao_ausente",
            mod.REPORT_FAILED,
        }
    assert_call_invariants(recorder.trace, passes=[("returned", outcome)], sends=1)


def test_e_a_guide_claim_and_a_refused_report_meet_at_the_client(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a reserved guide, and a report whose protocol call was refused for the
    # client's absent authority: `_refused` holds the budget once it released the
    # call, before it owns the report's failure on the open cycle (ub (e); :2974).
    mod = sitfis()
    report, step, recorder = _protocol(world, monkeypatch)
    row = call_protocol.reserve(world.tenant_id, step.link_id, _request(step))
    guide = _reserved_guide(world, "lock-order-e")
    refused = Gate("refused", pause=True)
    refused.at(monkeypatch, mod, "release", "release", after=True)
    ready = Gate("claim", {"client": ("after", lock_on(ClientCompany))})
    error = AdmissionDeniedError(CallState.AUTHORITY, reason="autorizacao_ausente")
    # When the guide's claim locks the client as the guide's mutex.
    outcome = recorder.run(
        "race",
        lambda: race(
            (
                Session(
                    "refused",
                    lambda: mod._refused(
                        world.tenant_id, report.pk, step, error, row.pk
                    ),
                ),
                refused,
            ),
            (
                Session(
                    "claim",
                    lambda: call_protocol.claim(world.tenant_id, guide.pk),
                    ready,
                ),
                ready,
            ),
        ),
    )
    recorder.settle()
    # Then the report's exception never waited for that mutex: the report is denied
    # with its call cancelled, and the guide is claimed.
    assert (refused.fired, ready.fired) == ("release", "client")
    assert outcome == {"refused": RETURNED, "claim": RETURNED}
    assert _reports(world, report) == ("negado", ["cancelada"])
    with tenant_context(world.tenant_id):
        assert ProviderCall.objects.get(pk=guide.pk).state == CallState.CLAIMED
    assert_call_invariants(recorder.trace, passes=[("returned", outcome)], sends=0)


def _emitted(world: World) -> FiscalSituationReport:
    """A report run from its protocol to its emitted PDF."""
    world.script(protocol_reply(30_000))
    report = world.advance(world.request())
    world.clock.advance(seconds=30)
    world.script(report_reply())
    return world.advance(report)


def _review(world: World, report: FiscalSituationReport) -> Callable[[], object]:
    """The responsible's review of an emitted report, as the cycle's form posts it."""

    def review() -> object:
        with tenant_context(world.tenant_id):
            current = FiscalSituationReport.objects.get(pk=report.pk)
            cycle = ServiceCycle.objects.get(pk=world.cycle.pk)
            return record_federal_report_review(
                world.responsible,
                cycle.pk,
                current.pk,
                outcome="sem_pendencias_nas_fontes",
                pendencias=[],
                expected_version=cycle.version,
                input_digest=report_input_digest(current),
            )

    return review


def test_a_review_is_recorded_beside_the_next_reports_admission(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given an emitted, scanned report, and the next report's emission admitted at
    # its reservation, holding every report of the client (claim x SITFIS; K7).
    mod = sitfis()
    first = _emitted(world)
    world.scan()
    world.script(protocol_reply(30_000))
    second = world.advance(world.request())
    world.clock.advance(seconds=30)
    keys, key = mod._call_keys(second), mod.emission_request_key(second.pk, 1)
    recorder = Recorder(
        monkeypatch, world.tenant_id, lambda: key, lambda: _keyed(*keys)
    )
    world.script(report_reply())
    runner = Gate("runner", pause=True)
    runner.at(monkeypatch, mod, "admit_emission", "reports", after=True)
    insert = Gate("MainThread", {"insert": ("before", REVIEW)})
    # When the first report's review is inserted, under a 2 s lock_timeout.
    outcome = recorder.run(
        "edge",
        lambda: edge(
            (Session("runner", lambda: world.advance(second)), runner),
            _review(world, first),
            insert,
        ),
    )
    recorder.settle()
    # Then the review never waits on the reports' mutex, and the next one is emitted.
    assert (runner.fired, insert.fired) == ("reports", "insert")
    assert outcome == {"actor": RETURNED, "runner": RETURNED}
    assert world.reload(second).state == "emitido"
    assert_call_invariants(recorder.trace, passes=[("returned", outcome)], sends=1)


REPORTS: Final = {
    FiscalSituationReport._meta.db_table,
    FederalConsultation._meta.db_table,
}


def test_a_report_run_names_reports_and_consultation_no_key(world: World) -> None:
    # Given every statement of a report's run, from its protocol to its emitted
    # PDF: its decisions, admissions, keep and ending (K7; :2974).
    with LockRecorder().everything() as locks:
        report = _emitted(world)
    # Then it never locked a report or the consultation FOR UPDATE (R3).
    assert r3(locks) == []
    assert (report.state, named(locks, 5)) == (
        "emitido",
        {(table, "NO KEY UPDATE") for table in REPORTS},
    )


def test_a_guide_click_names_the_client_in_its_two_modes(
    guide_world: GuideWorld,
) -> None:
    # Given every statement of a guide click its provider never answers: its claim
    # and dispatch take the client as the guide's mutex (K6; :2974).
    world = guide_world
    with FakeSerpro((Reply(reset=True),)) as peer, LockRecorder().everything() as locks:
        pgmei.obtain_das_guide(
            world.owner, world.tenant_id, world.cycle.pk, origin=peer.origin
        )
    # Then it never locked the client FOR UPDATE (R3): the mutex, or KEY SHARE.
    assert r3(locks) == []
    assert named(locks, 6) == {(CLIENT, "NO KEY UPDATE"), (CLIENT, "KEY SHARE")}


CYCLE: Final = lock_on(ServiceCycle)
CYCLES: Final = ServiceCycle._meta.db_table
EVENT: Final = rf'^\s*INSERT INTO "?{CycleEvent._meta.db_table}"?'


def _refusing(world: World) -> tuple[FiscalSituationReport, Any, Callable[[], object]]:
    """A report's reserved protocol call refused for the client's authority, and its
    `_refused`: it releases the call and owns the report's failure on the cycle."""
    mod = sitfis()
    report = world.request()
    step = mod._decide(world.tenant_id, report.pk)
    assert step is not None
    row = call_protocol.reserve(world.tenant_id, step.link_id, _request(step))
    error = AdmissionDeniedError(CallState.AUTHORITY, reason="autorizacao_ausente")
    return (
        report,
        step,
        lambda: mod._refused(world.tenant_id, report.pk, step, error, row.pk),
    )


def _second_reserved(world: World) -> tuple[FiscalSituationReport, Any]:
    """A report's first emission due while another runner reserved its second: that
    emission's keep adopts the report and cancels the second (`_adopt`)."""
    mod = sitfis()
    world.script(protocol_reply(30_000))
    report = world.advance(world.request())
    world.clock.advance(seconds=30)
    step = mod._decide(world.tenant_id, report.pk)
    assert step is not None
    second = replace(step, key=mod.emission_request_key(report.pk, 2), attempt=2)
    call_protocol.reserve(world.tenant_id, second.link_id, _request(second))
    return report, step


def _bare_owner(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    step: Any,  # noqa: ANN401 - sitfis' private step
) -> tuple[Session, Gate]:
    """A call of the report's client with no keep, answered 403/022: its owner
    appends the absence and pauses holding the open cycle (ub (h)'s bare finalize)."""
    other = replace(step, key=_sha(f"lock-order-owner:{world.link.pk}"))
    owner = Gate("owner", {"cycle": ("after", CYCLE)}, pause=True)
    owner.at(monkeypatch, work, "record_authority_denial", armed=True)

    def perform() -> object:
        row = call_protocol.reserve(world.tenant_id, other.link_id, _request(other))
        ticket = call_protocol.claim(world.tenant_id, row.pk)
        assert ticket is not None
        transport = sitfis()._transport(other.environment)
        adapter = SerproAdapter(transport, other.parties, other.data)
        return call_protocol.perform(ticket, adapter)

    return Session("owner", perform), owner


def test_h_a_refused_report_and_a_client_owner_meet_at_the_cycle(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a 403/022 owner holding the open cycle, and `_refused` over a report's
    # reserved protocol call (ub (h), architect (g); :2974).
    report, step, refused = _refusing(world)
    keys = sitfis()._call_keys(report)
    recorder = Recorder(
        monkeypatch, world.tenant_id, lambda: keys[0], lambda: _keyed(*keys)
    )
    world.script(denied_403())
    owner = _bare_owner(world, monkeypatch, step)
    ready = Gate("refused", {"budget": ("after", BUDGET), "cycle": ("before", CYCLE)})
    # When `_refused` holds the budget (parent) or reaches the cycle (head).
    outcome = recorder.run(
        "race", lambda: race(owner, (Session("refused", refused, ready), ready))
    )
    recorder.settle()
    # Then it waited at the cycle with the budget free: the report is denied with
    # its call released, and the owner's call is denied.
    assert (owner[1].fired, ready.fired) == (
        "cycle",
        "budget" if deadlocked(outcome) else "cycle",
    )
    assert outcome == {"owner": RETURNED, "refused": RETURNED}
    assert _reports(world, report) == (
        "negado",
        [CallState.CANCELLED, CallState.DENIED],
    )
    assert_call_invariants(recorder.trace, passes=[("returned", outcome)], sends=0)


def test_an_adopting_keep_and_a_client_owner_meet_at_the_cycle(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given an emission about to finalize its PDF, its keep adopting the report over
    # a second emission another runner reserved, and a 403/022 owner of the same
    # client holding the open cycle (:3250 condition 1).
    mod = sitfis()
    report, step = _second_reserved(world)
    keys = mod._call_keys(report)
    recorder = Recorder(
        monkeypatch, world.tenant_id, lambda: step.key, lambda: _keyed(*keys)
    )
    world.script(report_reply(), denied_403())
    y0, ready = finalizer(
        monkeypatch, {"budget": ("after", BUDGET), "event": ("before", EVENT)}
    )
    owner = _bare_owner(world, monkeypatch, step)
    emit = Session("finalize", lambda: mod._run(world.tenant_id, report.pk, step))
    # When the keep holds the budget (parent) or records the emission on the cycle.
    outcome = recorder.run("race", lambda: race(owner, (emit, ready), y0))
    recorder.settle()
    # Then it wrote its work before the budget: the report is emitted, the second
    # emission cancelled and released, and the owner's call denied.
    assert (owner[1].fired, ready.fired) == (
        "cycle",
        "budget" if deadlocked(outcome) else "event",
    )
    assert outcome == {"owner": RETURNED, "finalize": RETURNED}
    assert world.reload(report).state == "emitido"
    assert [call.state for call in world.calls("SP-SIT-R")] == [
        CallState.CANCELLED,
        CallState.SUCCESS,
        CallState.DENIED,
    ]
    assert_call_invariants(recorder.trace, passes=[("returned", outcome)], sends=1)


def test_notice_a_notice_and_a_stalled_report_owner_meet_at_the_client(
    world: World,
) -> None:
    # Given a stalled report's owner about to open its failure on the open cycle,
    # and a notice holding the client row before that cycle (:2145 condition 2). It
    # makes no provider call, so it ends without the shared check, as a mode cell.
    mod = sitfis()
    report = world.request()
    notice = Gate("notice", {"client": ("after", lock_on(ClientCompany))}, pause=True)
    client = ("before", lock_on(ClientCompany))
    ready = Gate("stalled", {"cycle": ("after", CYCLE), "client": client})
    origin = NoticeOrigin("notice", world.termo.client.pk, world.cycle.pk)

    def scope() -> object:
        with tenant_context(world.tenant_id):
            return lock_notice_scope(world.termo.actor, origin)

    stalled = Session(
        "stalled", lambda: mod.own_stalled_report(world.tenant_id, report.pk), ready
    )
    # When the owner holds the cycle (parent) or reaches the client (head).
    outcome = race((Session("notice", scope, notice), notice), (stalled, ready))
    # Then it waited at the client: the notice commits, and the report's failure
    # is owned once on the cycle.
    assert (notice.fired, ready.fired) == (
        "client",
        "cycle" if deadlocked(outcome) else "client",
    )
    assert outcome == {"notice": RETURNED, "stalled": RETURNED}
    with tenant_context(world.tenant_id):
        owned = CycleException.objects.filter(reason_code=mod.REPORT_FAILED)
        assert owned.count() == 1


def _near_cap(world: World, guides: int = 4) -> None:
    """The open cycle moved to this month, where an alert materializes (ub (g)), and
    `guides` guides reserved: a fifth crosses 80% of the budget, a seventh its cap."""
    start = timezone.now().date().replace(day=1)
    end = (start + timedelta(days=31)).replace(day=1) - timedelta(days=1)
    with tenant_context(world.tenant_id):
        cycle = ServiceCycle.objects.filter(pk=world.cycle.pk)
        cycle.update(period_start=start, period_end=end)
    for number in range(guides):
        _reserved_guide(world, f"lock-order-cap-{number}")


def _alerts(world: World) -> list[str]:
    with tenant_context(world.tenant_id):
        return list(IntegrationIssue.objects.values_list("reason", flat=True))


def test_a_budget_alert_waits_for_a_held_cycle_after_commit(world: World) -> None:
    # Given the open cycle held, and a reservation about to cross 80% of the budget
    # (the alert witness, architect section 7; :2145 condition 6). Its reservations
    # are left reserved, so it ends without the shared check, as a mode cell.
    _near_cap(world)
    request, later = _guide_request(world, "alert"), _guide_request(world, "later")
    held = Gate("holder", {"cycle": ("after", CYCLE)}, pause=True)

    def hold() -> None:
        with tenant_context(world.tenant_id):
            ServiceCycle.objects.select_for_update().get(pk=world.cycle.pk)

    bound = ("before", r"^SET LOCAL lock_timeout")
    alert = Gate("MainThread", {"bound": bound, "cycle": ("before", CYCLE)})
    tenant, link = world.tenant_id, world.link.pk
    # When the reservation crosses 80%, under a 2 s lock_timeout.
    outcome = edge(
        (Session("holder", hold, held), held),
        lambda: call_protocol.reserve(tenant, link, request),
        alert,
    )
    # Then it committed: its alert ran in its own transaction under its own bound,
    # gave up at the held cycle and raised nothing (K5).
    assert outcome == {"actor": RETURNED, "holder": RETURNED}
    assert (held.fired, alert.fired, _alerts(world)) == ("cycle", "bound", [])
    # When the next reservation crosses it, no row held, the alert opens (residual).
    call_protocol.reserve(tenant, link, later)
    assert _alerts(world) == [IssueReason.COTA_PROVEDOR_PROXIMA]


def test_g_a_budget_alert_and_a_refused_report_meet_after_commit(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given `_refused` holding the open cycle as it owns a refused report's failure,
    # and a reservation over 80% about to take the budget (ub (g): K5's killer, with
    # no red credit, :2974).
    _near_cap(world)
    report, _, refused = _refusing(world)
    keys = sitfis()._call_keys(report)
    recorder = Recorder(
        monkeypatch, world.tenant_id, lambda: keys[0], lambda: _keyed(*keys)
    )
    held = Gate("refused", {"cycle": ("after", CYCLE)}, pause=True)
    ready = Gate("reserve", {"budget": ("after", BUDGET)})
    request = _guide_request(world, "lock-order-g")

    def reserve() -> object:
        return call_protocol.reserve(world.tenant_id, world.link.pk, request)

    # When the reservation holds the budget, and `_refused` goes on to release.
    outcome = recorder.run(
        "race",
        lambda: race(
            (Session("refused", refused, held), held),
            (Session("reserve", reserve, ready), ready),
        ),
    )
    recorder.settle()
    # Then the alert waited until the reservation committed: both commit, the report
    # is denied with its call released, and the alert is open.
    assert (held.fired, ready.fired) == ("cycle", "budget")
    assert outcome == {"refused": RETURNED, "reserve": RETURNED}
    assert _reports(world, report) == ("negado", [CallState.CANCELLED])
    assert _alerts(world) == [IssueReason.COTA_PROVEDOR_PROXIMA]
    assert_call_invariants(recorder.trace, passes=[("returned", outcome)], sends=0)


def _stalled(world: World) -> Callable[[], object]:
    report = world.request()
    return lambda: sitfis().own_stalled_report(world.tenant_id, report.pk)


def _over(guides: int) -> Callable[[World], Callable[[], object]]:
    """A reservation over 80% of the budget, or refused at its cap: its alert."""

    def given(world: World) -> Callable[[], object]:
        _near_cap(world, guides)
        request = _guide_request(world, "lock-order-over")

        def reserve() -> None:
            with suppress(BudgetDeniedError):
                call_protocol.reserve(world.tenant_id, world.link.pk, request)

        return reserve

    return given


CONSUMERS: Final[dict[str, Callable[[World], Callable[[], object]]]] = {
    # case: the entry point, given the world (K5, K8, condition 2; :2974)
    "refused report": lambda world: _refusing(world)[2],
    "stalled report": _stalled,
    "alert": _over(4),
    "quota": _over(6),
}


@pytest.mark.parametrize("case", sorted(CONSUMERS))
def test_each_consumer_owns_its_work_before_the_budget(world: World, case: str) -> None:
    # Given a consumer's step, an owner of client work, or a reservation's alert.
    action = CONSUMERS[case](world)
    # When it runs, each transaction recorded where it runs: an alert's after commit.
    with LockRecorder().transactions() as found:
        action()
    # Then each shared the client before its cycles and took the budget last, row
    # by row (R1-R5), and the work on the cycle was recorded.
    assert [each for each in map(conform, found) if each] == []
    assert any(lock.table == CYCLES for each in found for lock in each)


def test_an_adopting_keep_owns_its_work_before_the_budget(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given an emission's keep about to adopt its report over a second emission
    # another runner reserved (K8; :2974).
    mod = sitfis()
    report, _ = _second_reserved(world)
    locks = protocol(monkeypatch, mod)
    world.script(report_reply())
    # When the report advances: its emission is reserved, claimed, sent and kept.
    world.advance(report)
    # Then the keep wrote the ending and its work before the budget (R1-R5).
    assert faults(locks) == {}
    assert world.reload(report).state == "emitido"


def test_a_vetoed_retry_owns_its_guide_before_the_budget(
    guide_world: GuideWorld,
    monkeypatch: pytest.MonkeyPatch,
    settings: SettingsWrapper,
) -> None:
    # Given a guide answered 401, its retry's claim refused by a pause: the click
    # cancels the sent guide, owns it and releases its slot (K9; :2974).
    world = guide_world
    recorder = _guide(world, monkeypatch)
    real = call_protocol.claim

    def paused(tenant_id: UUID, call_id: UUID) -> object:
        settings.SERPRO_PAUSED = True
        return real(tenant_id, call_id)

    monkeypatch.setattr(call_protocol, "claim", paused)
    # When the click runs, each transaction recorded.
    with (
        FakeSerpro((Reply(status=401),)) as peer,
        LockRecorder().transactions() as found,
    ):
        recorder.run(
            "click",
            lambda: pgmei.obtain_das_guide(
                world.owner, world.tenant_id, world.cycle.pk, origin=peer.origin
            ),
        )
    recorder.settle()
    # Then the guide was owned before its slot was released (R5), and every other
    # transaction kept the order.
    assert [each for each in map(conform, found) if each] == []
    assert_call_invariants(
        recorder.trace,
        passes=[("raised", "GuideRefused", "provedor_pausado")],
        sends=1,
        owned=frozenset({"exception:guia_das_nao_obtida:aberta"}),
    )


def _second_client(world: GuideWorld) -> UUID:
    """Another client of the firm on its SERPRO connection, with no open cycle and
    no authority: the daily owns work for two clients (the multi-row rule)."""
    tenant = world.termo.tenant
    with tenant_context(tenant.pk):
        client = ClientCompany.objects.create(
            tenant=tenant, legal_name="Segunda", cnpj="11444777000161", status="active"
        )
        ClientProviderLink.objects.create(
            tenant=tenant,
            client=client,
            connection_id=world.link.connection_id,
            provider_company_ref="lock-order-daily",
            status="ativa",
        )
    return client.pk


def _die(*_: object, **__: object) -> str:
    raise SystemExit


def test_the_daily_task_runs_each_evaluator_in_its_own_transaction(
    guide_world: GuideWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given two clients' SERPRO links lacking authority, one with an open cycle and
    # a certificate about to expire, a guide refused at its claim, and another whose
    # settlement died after its success: the cycle rules and the provider and guide
    # evaluators all have work.
    world = guide_world
    second = _second_client(world)
    real = pgmei.settle_guide
    monkeypatch.setattr(pgmei, "settle_guide", _die)
    with FakeSerpro((pgmei_support.das_reply(),)) as peer, pytest.raises(SystemExit):
        pgmei.obtain_das_guide(
            world.owner, world.tenant_id, world.cycle.pk, origin=peer.origin
        )
    monkeypatch.setattr(pgmei, "settle_guide", real)
    refused = _reserved_guide(world, "lock-order-daily")
    with tenant_context(world.tenant_id):
        moved = ClientProviderLink.objects.filter(pk=world.link.pk)
        moved.update(version=F("version") + 1)
        expiring = ClientCompany.objects.filter(pk=world.termo.client.pk)
        expiring.update(certificate_expires_on=timezone.localdate() + timedelta(10))
    with pytest.raises(AdmissionDeniedError):
        call_protocol.claim(world.tenant_id, refused.pk)
    # When the daily task runs, each transaction recorded where it runs.
    with LockRecorder().transactions() as found:
        open_exceptions_for_tenant(str(world.tenant_id))
    # Then each kept the order row by row: every client shared before any cycle,
    # and each guide settled in its own, after its evaluator committed (K11).
    assert [each for each in map(conform, found) if each] == []
    with tenant_context(world.tenant_id):
        owned = set(CycleException.objects.values_list("reason_code", flat=True))
        issues = IntegrationIssue.objects.filter(client_id=second)
        linked = EvidenceLink.objects.filter(request__cycle=world.cycle).count()
        assert set(issues.values_list("reason", flat=True)) == {
            IssueReason.AUTORIZACAO_AUSENTE
        }
    assert linked == 1
    assert {
        "certificado_vencendo",
        pgmei.GUIDE_NOT_OBTAINED,
        IssueReason.AUTORIZACAO_AUSENTE,
    } <= owned


def test_a_wire_veto_closes_its_attempt_in_the_order(
    veto: Veto, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a report's emission whose wire guard vetoes it before the first byte
    # (a reply received meanwhile set a wait): `abort_unopened` (:2931).
    world, keys = veto.world, sitfis()._call_keys(veto.report)
    recorder = Recorder(
        monkeypatch, world.tenant_id, lambda: keys[1], lambda: _keyed(*keys)
    )
    locks = LockRecorder()
    locks.watch(monkeypatch, sitfis(), "abort_unopened")
    # When the report's task runs it, and later the continuation it queued.
    ids = (str(world.tenant_id), str(veto.report.pk))
    recorder.run("advance", lambda: sitfis_tasks._advance(*ids))
    [(name, args, _, _, _)] = queued = recorder.trace[-1].queued
    world.clock.advance(seconds=300)
    recorder.run("continue", lambda: sitfis_tasks._advance(*ids))
    recorder.settle()
    # Then the veto's one transaction kept the order (R1, R3-R5), and the call
    # went back to its retry, nothing sent, until the continuation emitted it:
    # the live rewind of a STARTED row, which I3 does not judge (:2365, :3506).
    assert (len(locks.calls["abort_unopened"]), faults(locks)) == (1, {})
    task = sitfis_tasks.advance_situation_report_task
    assert (name, args) == (task.name, ids)
    assert [call.state for call in world.calls("SP-SIT-R")] == [CallState.SUCCESS]
    assert_call_invariants(
        recorder.trace,
        passes=[("returned", "aguardando"), ("returned", "emitido")],
        sends=1,
        queued={0: queued},
    )


# D-ii's cells in Part A's caller x cut table (review :1988, F-2; :2974).
CELLS: Final[dict[tuple[str, str], Callable[..., None]]] = {
    (
        "claim-contention",
        "guide",
    ): test_e_a_guide_claim_and_a_refused_report_meet_at_the_client,
    (
        "claim-contention",
        "sitfis",
    ): test_a_review_is_recorded_beside_the_next_reports_admission,
    (
        "settlement-contention",
        "guide",
    ): test_a_vetoed_retry_owns_its_guide_before_the_budget,
    (
        "settlement-contention",
        "sitfis",
    ): test_h_a_refused_report_and_a_client_owner_meet_at_the_cycle,
}
