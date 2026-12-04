"""45-call-lifecycle Part A: replay never rewrites a finished call (AXRM-045, C1).

Witnesses drive real callers past a complete first 401 and its refused or answered
retry, replay the journal (review :882) and end with `assert_call_invariants`; its
self-test and the caller x cut table follow (:666, :667, :720; :1988, F-2).
"""

from __future__ import annotations

import hashlib
import inspect
from dataclasses import replace
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, Final
from uuid import UUID, uuid4

import pytest
from django.db.models import F
from django.test import override_settings
from django.utils import timezone

from apps.audit.models import Event
from apps.core.tenancy import tenant_context
from apps.integrations import call_protocol, firm_calls, provider_replay
from apps.integrations.budget_models import ProviderBudget
from apps.integrations.call_models import CallState, FirmProviderCall, ProviderCall
from apps.integrations.models import FirmAuthorization, ProviderConnection
from apps.integrations.serpro import payments, pgmei, reauthentication, sitfis_tasks
from apps.integrations.serpro.authorization import TermoSubmission, submit_termo
from apps.obligations.models import FederalPayment
from tests.fakes.provider import Reply
from tests.fakes.serpro import FakeSerpro
from tests.integrations import pagtoweb_support, pgmei_support
from tests.integrations import test_call_lock_modes as modes
from tests.integrations import test_call_lock_order as order
from tests.integrations.lifecycle_support import (
    Recorder,
    Snapshot,
    assert_call_invariants,
)
from tests.integrations.pagtoweb_support import World, world
from tests.integrations.pgmei_support import GuideWorld, guide_world

if TYPE_CHECKING:
    from collections.abc import Callable

    from pytest_django.fixtures import SettingsWrapper

    from apps.integrations.call_contracts import CallResult, Claim

pytestmark = pytest.mark.django_db(transaction=True)
__all__ = ["guide_world", "world"]

# Where the live controls refuse the retry a complete first 401 opened (:882).
REFUSED: Final = {
    "moved": CallState.AUTHORITY,  # the connection moved before the retry's claim
    "quota": CallState.QUOTA,  # no cap left for the retry's slot at its claim
    "paused": CallState.PAUSED,  # SERPRO paused after the claim, at dispatch
}
FIRST_401: Final = (1, "result", CallState.FAILED, 401, "serpro_401")
OBSERVED: Final = ("attempt_number", "observation", "outcome", "http_status")
QUOTA_ISSUE: Final = "issue:cota_provedor_esgotada:aberta"
NOT_OBTAINED: Final = "exception:guia_das_nao_obtida:aberta"
AUTH_FAILED: Final = "exception:autenticacao_serpro_recusada:aberta"
DENIED: Final = pagtoweb_support.denied(code="AcessoNegado-ICGERENCIADOR-033")


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _refuse_the_retry(
    monkeypatch: pytest.MonkeyPatch,
    settings: SettingsWrapper,
    refusal: str,
    site: tuple[object, str] = (call_protocol, "claim"),
) -> None:
    """Refuse the retry: perform's own claim is only ever the retry's here."""
    real = getattr(*site)

    def claim(tenant_id: UUID, call_id: UUID) -> object:
        with tenant_context(tenant_id):
            if refusal == "moved":
                ProviderConnection.objects.update(version=F("version") + 1)
            if refusal == "quota":
                ProviderBudget.objects.update(cap_microbrl=0)
        ticket = real(tenant_id, call_id)
        settings.SERPRO_PAUSED = refusal == "paused"
        return ticket

    monkeypatch.setattr(*site, claim)


def _replay() -> int:
    """The restore procedure's replay of the whole journal, under the pause."""
    with override_settings(PROVIDERS_PAUSED=True):
        return provider_replay.reconcile(uuid4())


def _observed(snap: Snapshot) -> list[tuple[object, ...]]:
    """The bound target's observations, in attempt order."""
    rows = [row for key, row in snap.observations.items() if key[0] == snap.target]
    return sorted((*(r[k] for k in OBSERVED), r["provider_code"]) for r in rows)


def _keyed(*keys: str) -> set[UUID]:
    """The calls an aggregate's request keys name (read in the tenant's context)."""
    calls = ProviderCall.objects.filter(request_key__in=keys)
    return set(calls.values_list("pk", flat=True))


def _receipt(world: World, monkeypatch: pytest.MonkeyPatch) -> tuple[Recorder, Any]:
    """One found payment's receipt, recorded from before its first claim."""
    world.script(pagtoweb_support.page([pagtoweb_support.item("DAS000000000045")]))
    world.consult()
    with tenant_context(world.termo.tenant.pk):
        das = FederalPayment.objects.get()
    key = _sha(f"pagtoweb-comprovante\x1f{das.pk}")
    tenant, actor = world.termo.tenant.pk, world.termo.actor.pk
    recorder = Recorder(
        monkeypatch,
        tenant,
        lambda: key,
        lambda: _keyed(payments.receipt_request_key(das.pk)),
    )
    world.script(Reply(status=401))
    return recorder, lambda: payments.emit_payment_receipt(tenant, das.pk, actor)


def _see_the_reopen(monkeypatch: pytest.MonkeyPatch, recorder: Recorder) -> None:
    """Capture just before the real reopen, so it is judged at its own boundary."""

    def reopened(ticket: Claim, result: CallResult) -> bool:
        recorder.capture("reopen", "schedule_client_retry")
        return reauthentication.schedule_client_retry(ticket, result)

    monkeypatch.setattr(call_protocol, "schedule_client_retry", reopened)


def _moved_at_a_replay(retry: Snapshot, target: UUID) -> dict[str, list[Snapshot]]:
    """Finished rows a declared replay moves to attempt 2 (review :2365).

    `in held`: a first 401 whose observations hold no attempt 2. `first and`: a
    refusal, which is no first 401, whose observations do.
    """
    one = next(r for k, r in retry.observations.items() if k[0] == target)
    two = {(target, uuid4(), "result"): {**one, "attempt_number": 2}}
    tails: dict[str, list[Snapshot]] = {}
    for clause, state, observations in (
        ("in held", CallState.FAILED, retry.observations),
        ("first and", CallState.AUTHORITY, {**retry.observations, **two}),
    ):
        row = {**retry.calls[target], "state": state}
        base = replace(
            retry, calls={**retry.calls, target: row}, observations=observations
        )
        moved = replace(base, calls={**base.calls, target: {**row, "attempts": 2}})
        tails[clause] = [base, moved, replace(moved, kind="pass", label="replay")]
    return tails


@pytest.mark.parametrize("refusal", sorted(REFUSED))
def test_a_receipt_refused_after_its_401_survives_the_replay(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    settings: SettingsWrapper,
    refusal: str,
) -> None:
    # Given a receipt whose complete first 401 opened a retry the live controls
    # refused, that refusal committed on the call.
    _refuse_the_retry(monkeypatch, settings, refusal)
    recorder, emit = _receipt(world, monkeypatch)
    recorder.run("emit", emit)
    # When the journal is replayed after a restore.
    recorder.run("replay", _replay)
    recorder.settle()
    # Then the refusal stands field for field over the older 401 (I3).
    final = recorder.trace[-1]
    assert _observed(final) == [FIRST_401]
    assert_call_invariants(
        recorder.trace,
        passes=[("returned", final.target, REFUSED[refusal]), ("returned", 0)],
        sends=1,
        owned=frozenset({QUOTA_ISSUE} if refusal == "quota" else ()),
    )


GUIDE: Final = {
    # case: (replies after the first 401, the click's code, owned work)
    "moved": ((), "sem_autorizacao", {NOT_OBTAINED}),
    "quota": ((), "cota_esgotada", {QUOTA_ISSUE}),
    "paused": ((), "provedor_pausado", set()),
    "401-twice": ((Reply(status=401),), "guia_nao_obtida", {AUTH_FAILED, NOT_OBTAINED}),
    "denied": ((DENIED,), "guia_falha_procuracoes", {NOT_OBTAINED}),
    "succeeded": ((pgmei_support.das_reply(),), "guia_obtida", set()),
}


@pytest.mark.parametrize("case", sorted(GUIDE))
def test_a_guide_finished_after_its_401_survives_the_replay(
    guide_world: GuideWorld,
    monkeypatch: pytest.MonkeyPatch,
    settings: SettingsWrapper,
    case: str,
) -> None:
    # Given a guide click whose complete first 401 opened a retry the live
    # controls refused, or SERPRO answered.
    world, (later, code, work) = guide_world, GUIDE[case]
    if case in REFUSED:
        _refuse_the_retry(monkeypatch, settings, case)
    competence = f"{pgmei_support.COMPETENCE}:{pgmei.consolidation_day().isoformat()}"
    key = _sha(f"pgmei-guide:{world.termo.client.pk}:{competence}:0")
    recorder = Recorder(
        monkeypatch,
        world.tenant_id,
        lambda: key,
        lambda: _keyed(
            *Event.objects.filter(
                action=pgmei.REQUESTED_EVENT, object_id=str(world.cycle.pk)
            ).values_list("metadata__request_key", flat=True)
        ),
    )
    with FakeSerpro((Reply(status=401), *later)) as peer:
        clicked = recorder.run(
            "click",
            lambda: pgmei.obtain_das_guide(
                world.owner, world.tenant_id, world.cycle.pk, origin=peer.origin
            ),
        )
    # When the journal is replayed after a restore.
    recorder.run("replay", _replay)
    recorder.settle()
    # Then the guide's finished call stands field for field (I3).
    click: tuple[object, ...] = ("raised", "GuideRefused", code)
    if case not in REFUSED:
        assert isinstance(clicked, pgmei.GuideOutcome)
        assert (clicked.code, clicked.call_id) == (code, recorder.trace[-1].target)
        click = ("returned", clicked)
    assert_call_invariants(
        recorder.trace,
        passes=[click, ("returned", 0)],
        sends=1 + len(later),
        owned=frozenset(work),
    )


def test_a_termo_refused_after_its_401_survives_the_replay(
    world: World, monkeypatch: pytest.MonkeyPatch, settings: SettingsWrapper
) -> None:
    # Given the firm's termo sent again: its complete first 401 opened a retry
    # that SERPRO's pause refused at dispatch, after the retry's claim.
    termo, connection = world.termo, world.termo.connection.pk
    _refuse_the_retry(monkeypatch, settings, "paused", (firm_calls, "firm_claim"))
    with tenant_context(termo.tenant.pk):
        version = ProviderConnection.objects.get().version
        old = list(FirmAuthorization.objects.values_list("pk", flat=True))

    def key() -> str:
        sent = FirmAuthorization.objects.exclude(pk__in=old).values_list("pk")
        return "".join(_sha(f"{pk}:{connection}") for (pk,) in sent)

    calls = FirmProviderCall.objects
    recorder = Recorder(
        monkeypatch,
        termo.tenant.pk,
        key,
        lambda: set(calls.exclude(authorization__in=old).values_list("pk", flat=True)),
    )
    world.script(Reply(status=401))
    origin = world.gateway.origin
    submission = TermoSubmission(
        connection, termo.document.pk, version, termo.parties, origin
    )
    recorder.run(
        "submit", lambda: submit_termo(termo.actor, termo.tenant.pk, submission)
    )
    # When the journal is replayed after a restore.
    recorder.run("replay", _replay)
    recorder.settle()
    # Then the firm call's refusal stands field for field over the 401 (I3).
    assert _observed(recorder.trace[-1]) == [FIRST_401]
    refused = ("raised", "AdmissionDeniedError", CallState.PAUSED)
    assert_call_invariants(recorder.trace, passes=[refused, ("returned", 0)], sends=1)


def _die(*_args: object) -> bool:
    raise SystemExit


def _lapse(real: Callable[..., None]) -> Callable[..., None]:
    def record(dispatch: call_protocol.Dispatch, result: object) -> None:
        real(dispatch, result)
        with tenant_context(dispatch.claim.tenant_id):
            ProviderCall.objects.filter(pk=dispatch.claim.call_id).update(
                lease_until=timezone.now() - timedelta(seconds=1)
            )

    return record


LACKED: Final = {
    # cut: (the emit's own end, as raised or as the call's state; the owned work)
    "died-before-finalizing": ("SystemExit", ""),
    "lease-lapsed": (CallState.UNCERTAIN, "issue:chamada_provedor_incerta:aberta"),
    "backup": (CallState.FAILED, "issue:autenticacao_serpro_recusada:aberta"),
}


@pytest.mark.parametrize("cut", sorted(LACKED))
def test_replay_still_applies_what_the_database_lacks(
    world: World, monkeypatch: pytest.MonkeyPatch, cut: str
) -> None:
    # Given a receipt whose complete 401 was journaled but whose worker died
    # before finalizing it, or whose lease lapsed first (finalized as uncertain),
    # or whose call came back from a backup taken before a second 401 ended it.
    (ending, work), sends = LACKED[cut], 1 + (cut == "backup")
    recorder, emit = _receipt(world, monkeypatch)
    world.script(*[Reply(status=401)] * (sends - 1))
    if cut == "died-before-finalizing":
        monkeypatch.setattr(call_protocol, "finalize", _die)
    if cut == "lease-lapsed":
        record = _lapse(call_protocol.record_result)
        monkeypatch.setattr(call_protocol, "record_result", record)
    recorder.run("emit", emit)
    if cut == "backup":
        retry = next(s for s in recorder.trace if s.label == "call_protocol.claim")
        assert retry.target is not None
        pk, backed = retry.target, {**retry.calls[retry.target], "state": "falhou"}
        recorder.backup(
            "backup", lambda: ProviderCall.objects.filter(pk=pk).update(**backed)
        )
    # When the journal is replayed after a restore.
    recorder.run("replay", _replay)
    recorder.settle()
    # Then replay applies the journaled 401 the database lacked.
    final = recorder.trace[-1]
    assert final.target is not None
    row = final.calls[final.target]
    assert (row["state"], row["attempts"]) == (CallState.FAILED, sends)
    assert FIRST_401 in _observed(final)
    first: tuple[object, ...] = ("raised", ending, "")
    if ending != "SystemExit":
        first = ("returned", final.target, ending)
    assert_call_invariants(
        recorder.trace,
        passes=[first, ("returned", 2 - sends)],
        sends=sends,
        owned=frozenset({work} - {""}),
        resolvers={"replay"},
    )


def test_the_check_rejects_each_counterfactual_of_a_real_trace(
    world: World, monkeypatch: pytest.MonkeyPatch, settings: SettingsWrapper
) -> None:
    # Given the SITFIS task as an undone patch of its `apply_async` leaves it, and
    # a real receipt trace: a 401, a retry refused as moved, a redelivery, and a
    # real SITFIS continuation queued with its kwargs and ETA (:698).
    task = sitfis_tasks.advance_situation_report_task
    with pytest.MonkeyPatch.context() as earlier:
        earlier.setattr(task, "apply_async", None)
    monkeypatch.setitem(vars(task), "apply_async", vars(task).pop("apply_async"))
    _refuse_the_retry(monkeypatch, settings, "moved")
    recorder, emit = _receipt(world, monkeypatch)
    # The real reopen, seen at a boundary of its own, pins REOPEN's names (:2365).
    _see_the_reopen(monkeypatch, recorder)
    recorder.run("emit", emit)
    recorder.run("redeliver", emit)
    tenant, report, before = str(world.termo.tenant.pk), str(uuid4()), timezone.now()
    recorder.run("continue", lambda: sitfis_tasks._after_failure(tenant, report, 0))
    recorder.settle()
    trace, target = recorder.trace, recorder.trace[-1].target
    assert target is not None
    first, second, third = [i for i, snap in enumerate(trace) if snap.kind == "pass"]
    send = next(i for i, snap in enumerate(trace) if snap.kind == "send")
    entry = next(i for i, s in enumerate(trace) if s.label == "call_protocol.claim")
    [(name, args, kwargs, eta, countdown)] = queued = trace[third].queued
    assert name == task.name
    assert (args, kwargs, countdown) == ((tenant, report), {"failures": 1}, None)
    assert isinstance(eta, datetime)
    assert before + timedelta(minutes=1) <= eta <= timezone.now() + timedelta(minutes=1)
    refused = ("returned", target, CallState.AUTHORITY)
    passes = [refused, refused, ("returned", None)]

    def at(index: int, **changes: Any) -> list[Snapshot]:  # noqa: ANN401
        return [replace(s, **changes) if i == index else s for i, s in enumerate(trace)]

    def faults(changed: list[Snapshot], **declared: Any) -> set[str]:  # noqa: ANN401
        declared = {"queued": {2: queued}, **declared}
        try:
            assert_call_invariants(changed, passes=passes, sends=1, **declared)
        except AssertionError as error:
            return {line.split()[0] for line in str(error).splitlines()}
        return set()

    snap, sent, retry = trace[second], trace[send].calls, trace[entry]
    [held] = [slot for slot in snap.slots if slot["call_id"] == target]
    row, money = snap.calls[target], held["microbrl"]

    def call(base: Snapshot = snap, **changes: object) -> dict[UUID, object]:
        return {**base.calls, target: {**base.calls[target], **changes}}

    timeout, failed = ("raised", "OperationalError", "55P03"), ("raised", "Error", "")
    was = {"calls": call(retry, state=CallState.FAILED), "slots": retry.slots}
    unsure: dict[str, Any] = {"calls": call(retry, state=CallState.UNCERTAIN)}
    cases: list[tuple[str, int, dict[str, Any], dict[str, Any]]] = [
        # The four counterfactuals the withdrawn oracle accepted (review :666).
        ("passes", first, {"outcome": timeout}, {}),
        ("I2", second, {"slots": [*snap.slots, {**held, "state": "released"}]}, {}),
        ("I3", second, {"calls": call(billed="sim", lease_owner=uuid4())}, {}),
        ("passes", second, {"outcome": failed}, {}),
        # Each other rule on its own: none passes vacuously.
        ("I1", send, {"calls": {**sent, target: {**sent[target], "fence": 9}}}, {}),
        ("I2", second, {"budgets": [{**b, "reserved": 1} for b in snap.budgets]}, {}),
        ("I3", second, {"observations": {}}, {}),
        ("I4", second, {"calls": {**snap.calls, uuid4(): row}}, {}),
        ("I4", second, {"calls": call(request_key="")}, {}),
        ("lifecycle", second, {"calls": call(state="reservada", lease_owner=None)}, {}),
        ("lifecycle", second, {"referenced": False}, {}),
        ("lifecycle", second, {}, {"owned": frozenset({"exception:x"})}),
        # A continuation that lost its kwargs or moved its ETA (review :720).
        ("lifecycle", third, {}, {"queued": {2: [(name, args, {}, eta, None)]}}),
        ("lifecycle", third, {}, {"queued": {2: [(*queued[0][:3], before, None)]}}),
        # D5 as narrowed (:2233): an uncertain call changed at a pass that resolves
        # nothing, and what no first 401 does, even at a declared resolver.
        ("I3", entry, unsure, {}),
        ("I3", send, {**was, "calls": call(retry, state="falhou", billed="sim")}, {}),
        ("I3", entry, was, {"resolvers": {"emit"}}),
    ]
    held_too = [{**s, "state": "reserved"} if s is held else s for s in snap.slots]
    budgets = [{**b, "reserved": b["reserved"] + money} for b in snap.budgets]
    cases.append(("I2", second, {"slots": held_too, "budgets": budgets}, {}))
    # Then the check accepts the real trace, its continuation declared exactly, and
    # rejects each counterfactual for the invariant it breaks.
    assert faults(trace) == set()
    for fault, index, changes, declared in cases:
        found = faults(at(index, **changes), **declared)
        assert fault in found, (*changes, *declared)
    # A first 401 rewritten in place at attempt 1, its state alone, is an I3 fault.
    assert "I3" in faults([*at(send, **was)[: send + 1], replace(retry, **unsure)])
    # At a declared resolver a first 401 moves only to an attempt its observations
    # hold, and a finished row that is no first 401 never moves (:2365).
    for clause, tail in _moved_at_a_replay(retry, target).items():
        assert "I3" in faults(tail, resolvers={"replay"}), clause


CALLERS: Final = ("page", "receipt", "guide", "sitfis", "termo")
CLIENTS: Final = CALLERS[:4]
# Each cut and the part that answers it unless a cell below says otherwise, in the
# owner's order A, D-i-1a, D-i-1b, D-i-2, D-ii-1, D-ii-2, B, C, E, F, G (plan :1341;
# review :1988, :2145, :2306, :2535, :2974).
CUTS: Final = {
    "restore": "B",  # the page and SITFIS restore controls (scope section 4)
    "second-401-death": "B",  # C3
    "late-403": "B",  # C4
    "restored-403-after-a-decision": "B",  # C2
    "renewal-401": "C",  # C5
    "termo-uncertain-item": "C",  # C6
    "claim-contention": "D-ii-1",  # every caller's cell below (K1, K6, K7)
    "settlement-contention": "D-ii-2",  # consumer settlement (K5, K8-K10)
    "lease-expiry": "E",  # C8, with every cut down to scanner-off
    "busy": "E",
    "link-lost": "E",
    "termo-lost": "E",
    "actor-lost": "E",
    "scanner-off": "E",
    "pause-at-first-claim": "F",  # C9 and D2, a pause or a hold
    "pause-at-first-dispatch": "F",
    "pause-at-retry-claim": "F",
    "pause-at-retry-dispatch": "F",
}
LATER: Final = frozenset({"B", "C", "D-ii-2", "E", "F", "G"})
CELLS: Final[dict[tuple[str, str], Callable[..., None] | str]] = {
    ("restore", "receipt"): test_a_receipt_refused_after_its_401_survives_the_replay,
    ("restore", "guide"): test_a_guide_finished_after_its_401_survives_the_replay,
    ("restore", "termo"): test_a_termo_refused_after_its_401_survives_the_replay,
    **modes.CELLS,  # D-i: the modes (K1), the finalizers (K2, K3), the page's claim
    **order.CELLS,  # D-ii-1: the guide's client (K6), SITFIS's reports (K7)
    ("lease-expiry", "termo"): "C",  # C6 (i)
    **{("renewal-401", c): "N/A: only SP-TERMO renews a termo" for c in CLIENTS},
    **{("termo-uncertain-item", c): "N/A: a firm submission's item" for c in CLIENTS},
    ("link-lost", "termo"): "N/A: a firm call has no client link",
    ("termo-lost", "termo"): "N/A: the call is the termo's own submission",
    ("scanner-off", "page"): "N/A: a page stores no document",
    ("scanner-off", "termo"): "N/A: a termo reply stores no document",
}


def test_every_caller_and_cut_has_one_answer() -> None:
    # Given the caller x cut grid (review :667; :1988, F-2 condition 2).
    grid = {(cut, caller) for cut in CUTS for caller in CALLERS}
    assert set(CELLS) <= grid
    # Then each cell is a witness that ends with the shared check, N/A with its
    # reason, or a later part.
    for cell in sorted(grid):
        answer = CELLS.get(cell, CUTS[cell[0]])
        if callable(answer):
            assert "assert_call_invariants(" in inspect.getsource(answer), cell
        elif answer.startswith("N/A: "):
            assert answer.removeprefix("N/A: "), cell
        else:
            assert answer in LATER, cell
