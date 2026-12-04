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
their modes (K6, K7).
"""

from __future__ import annotations

import hashlib
from dataclasses import replace
from datetime import date
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, Final

import pytest

from apps.audit.models import Event
from apps.audit.services import ObjectRef, record_event
from apps.clients.models import ClientCompany
from apps.core.tenancy import tenant_context
from apps.cycles.models import Exception as CycleException
from apps.cycles.models import FederalReportReview, ServiceCycle
from apps.cycles.services.federal_review import (
    record_federal_report_review,
    report_input_digest,
)
from apps.delivery.notice_authority import NoticeOrigin, lock_notice_scope
from apps.integrations import call_finalization, call_protocol, call_reservation
from apps.integrations.call_contracts import AdmissionDeniedError, CallRequest
from apps.integrations.call_models import CallState, ProviderCall
from apps.integrations.serpro import pgmei, work
from apps.integrations.serpro import tasks as serpro_tasks
from apps.integrations.serpro.codec import build_request
from apps.integrations.serpro.models import PaymentQuery
from apps.integrations.serpro.work import own_recorded_denial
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

if TYPE_CHECKING:
    from collections.abc import Callable
    from uuid import UUID

pytestmark = pytest.mark.django_db(transaction=True)
__all__ = ["clock", "guide_world", "world"]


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


FINALIZE: Final = {
    # case: (the protocol's reply, the phase that acts, the work it owns)
    "success": (protocol_reply(0), "keep", set()),
    "client-403": (denied_403(), "owner", set()),
    "termo-403": (
        denied_403("AcessoNegado-ICGERENCIADOR-019"),
        "owner",
        {"firm-issue:autorizacao_procurador_ausente:aberta"},
    ),
}


@pytest.mark.parametrize("case", sorted(FINALIZE))
def test_finalize_shares_its_controls_before_the_call_row(
    world: World, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    # Given a recorder on finalize, its owner step and its keep (R2, R3; :2306).
    reply, acting, work = FINALIZE[case]
    mod = sitfis()
    report, step, recorder = _protocol(world, monkeypatch)
    locks = LockRecorder()
    locks.watch(monkeypatch, call_protocol, "finalize", keep_at=2)
    owner = locks.phased("owner", own_recorded_denial)
    monkeypatch.setattr(
        "apps.integrations.call_finalization.own_recorded_denial", owner
    )
    world.script(reply)
    # When the report's protocol call is sent and finalized.
    recorder.run("protocol", lambda: mod._run(world.tenant_id, report.pk, step))
    recorder.settle()
    # Then tenant, connection and link came first, FOR SHARE, and the owner step
    # and keep never both acted.
    [finalized] = locks.calls["finalize"]
    assert judge(finalized) == []
    assert acting in {lock.phase for lock in finalized}
    assert_call_invariants(
        recorder.trace, passes=[("returned", None)], sends=1, owned=frozenset(work)
    )


AUTH_FAILED: Final = "exception:autenticacao_serpro_recusada:aberta"
UNCERTAIN: Final = "issue:chamada_provedor_incerta:aberta"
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
    # Given a protocol call claimed, its lease lapsed before it was sent (:2306).
    _, step, recorder = _protocol(world, monkeypatch)
    locks = LockRecorder()
    locks.watch(monkeypatch, call_protocol, "claim")
    tenant = world.tenant_id

    def claimed() -> object:
        row = call_protocol.reserve(tenant, step.link_id, _request(step))
        return call_protocol.claim(tenant, row.pk)

    ticket = recorder.run("claim", claimed)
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


def test_notice_a_notice_and_a_second_401_owner_meet_at_the_client(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a protocol call answered 401 twice, its owner about to open the failure
    # on the open cycle, and a notice holding the client row before that cycle.
    mod = sitfis()
    report, step, recorder = _protocol(world, monkeypatch)
    world.script(Reply(status=401), Reply(status=401))
    notice = Gate("notice", {"client": ("after", lock_on(ClientCompany))}, pause=True)
    y0, ready = (
        Gate("owner", pause=True),
        Gate(
            "owner",
            {
                "cycle": ("after", lock_on(ServiceCycle)),
                "client": ("before", lock_on(ClientCompany)),
            },
        ),
    )
    y0.at(monkeypatch, work, "own_client_result", "owner")
    ready.at(monkeypatch, work, "own_client_result", armed=True)
    origin = NoticeOrigin("notice", world.termo.client.pk, world.cycle.pk)

    def scope() -> object:
        with tenant_context(world.tenant_id):
            return lock_notice_scope(world.termo.actor, origin)

    # When the owner holds the cycle (parent) or reaches the client (head).
    outcome = recorder.run(
        "race",
        lambda: race(
            (Session("notice", scope, notice), notice),
            (
                Session("owner", lambda: mod._run(world.tenant_id, report.pk, step)),
                ready,
            ),
            y0,
        ),
    )
    recorder.settle()
    # Then the owner waited at the client: the notice commits, and the second 401
    # is owned once on the cycle.
    assert (notice.fired, ready.fired) == (
        "client",
        "cycle" if deadlocked(outcome) else "client",
    )
    assert outcome == {"notice": RETURNED, "owner": RETURNED}
    assert [call.state for call in world.calls(step.operation)] == [CallState.FAILED]
    assert_call_invariants(
        recorder.trace,
        passes=[("returned", outcome)],
        sends=2,
        owned=frozenset({AUTH_FAILED}),
    )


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
    ready = Gate("claim")
    ready.at(monkeypatch, call_reservation, "lock_controls", "controls", after=True)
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
                    "claim", lambda: call_protocol.claim(world.tenant_id, guide.pk)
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


def _reserved_guide(world: World, label: str) -> ProviderCall:
    """A guide reserved for the open cycle, its request recorded first."""
    key = _sha(f"{label}:{world.link.pk}")
    with tenant_context(world.tenant_id):
        record_event(
            action=pgmei.REQUESTED_EVENT,
            tenant_id=world.tenant_id,
            actor=world.termo.actor,
            obj=ObjectRef("ServiceCycle", str(world.cycle.pk)),
            metadata={"request_key": key},
        )
    request = CallRequest("SP-DAS", key, _sha(key), key)
    return call_protocol.reserve(world.tenant_id, world.link.pk, request)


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


# D-ii-1's cells in Part A's caller x cut table (review :1988, F-2; :2974).
CELLS: Final = {
    (
        "claim-contention",
        "guide",
    ): test_e_a_guide_claim_and_a_refused_report_meet_at_the_client,
    (
        "claim-contention",
        "sitfis",
    ): test_a_review_is_recorded_beside_the_next_reports_admission,
}
