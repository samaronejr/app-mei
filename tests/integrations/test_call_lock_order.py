"""45-call-lifecycle D-i-1a: a finalizer meets an admission at the controls (AXRM-045).

Each witness races two real entry points (`lock_order_support`). On the parent,
PostgreSQL ends one session with `deadlock detected`; at the head, the finalizer
waits at the tenant row, or at the report, and both commit. Each then asserts the
committed outcome and ends with the shared check (review :2145, :2306, :2535).
"""

from __future__ import annotations

import hashlib
from dataclasses import replace
from typing import TYPE_CHECKING, Any, Final

import pytest

from apps.audit.models import Event
from apps.core.tenancy import tenant_context
from apps.integrations import call_finalization, call_protocol
from apps.integrations.call_contracts import AdmissionDeniedError, CallRequest
from apps.integrations.call_models import CallState, ProviderCall
from apps.integrations.serpro import pgmei
from apps.integrations.serpro.codec import build_request
from apps.obligations.models import FiscalSituationReport
from apps.tenants.models import Tenant
from tests.fakes.provider import Reply
from tests.fakes.serpro import FakeSerpro
from tests.integrations import pgmei_support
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
from tests.integrations.pgmei_support import GuideWorld, guide_world
from tests.integrations.sitfis_support import (
    World,
    clock,
    envelope,
    protocol_reply,
    report_reply,
    sitfis,
    world,
)

if TYPE_CHECKING:
    from uuid import UUID

pytestmark = pytest.mark.django_db(transaction=True)
__all__ = ["clock", "guide_world", "world"]


def _keyed(*keys: str) -> set[UUID]:
    return set(
        ProviderCall.objects.filter(request_key__in=keys).values_list("pk", flat=True)
    )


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
    body = build_request(emission.operation, emission.parties, emission.data).body
    request = CallRequest(
        emission.operation, emission.key, hashlib.sha256(body).hexdigest(), emission.key
    )
    row = call_protocol.reserve(world.tenant_id, emission.link_id, request)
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
