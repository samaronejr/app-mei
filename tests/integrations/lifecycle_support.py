"""The one invariant check every SERPRO call lifecycle witness ends with (AXRM-045).

A `Recorder` snapshots the tenant at each claim's entry and exit, every wire send,
each pass's return or exception, and the final settle, its target bound by a key
from the caller's input; `assert_call_invariants` judges the trace (review :1988,
F-2). I1: each send under its ticket's live lease. I2: one slot per attempt, none
reserved once finished, budgets equal to their slots. I3 (D5, :2233): a finished
call changes only by a lease release, its first 401's reopen, replay's rewind of a
first 401 to the unopened SITFIS retry its journal proves (:3506) or, at a pass
declared a resolver, an uncertain call's resolution or a first 401's replayed
attempt. I4: one call per key. And the lifecycle outcome, with its continuations
(:698, :720).
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from importlib import import_module
from typing import TYPE_CHECKING, Any, Final

from celery import current_app
from celery.app.task import Task
from django.conf import settings
from django.utils import timezone

from apps.core.tenancy import tenant_context
from apps.cycles.models import Exception as CycleException
from apps.integrations import call_dispatch, transport
from apps.integrations.budget_models import ProviderBudget, ProviderReservation
from apps.integrations.call_models import CallState, FirmProviderCall, ProviderCall
from apps.integrations.call_models import FirmProviderCallAttempt as FirmAttempt
from apps.integrations.call_models import ProviderCallAttempt as Attempt
from apps.integrations.call_state import current_epoch
from apps.integrations.call_unopened import UNOPENED_RESULT
from apps.integrations.models import IntegrationIssue
from apps.integrations.serpro.models import FirmIntegrationIssue
from apps.integrations.serpro.models import FirmProviderReservation as FirmSlot

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Sequence
    from datetime import datetime
    from uuid import UUID

    import pytest

    from apps.integrations.call_contracts import Claim
    from apps.integrations.firm_calls import FirmClaim

Row = Mapping[str, Any]
Queued = tuple[object, ...]

# D5's finished states (review :1988): all but the six a call passes through.
PASSING: Final = {CallState.QUEUED, CallState.RESERVED, CallState.CLAIMED}
SENDING: Final = {CallState.STARTED, CallState.WAITING, CallState.RETRY}
FINISHED: Final = frozenset(CallState) - PASSING - SENDING
RELEASE: Final = {"fence", "lease_owner", "lease_until", "version", "updated_at"}
# The definitive 401 whose one retry reopens a finished call, and all its reopen
# writes: its second attempt then runs on an unfinished call (reauthentication.py).
FIRST_401: Final = (CallState.FAILED, 1, 401, "serpro_401")
REOPEN: Final = {"state", "next_attempt_at", "version", "updated_at"}
# U4's replay analogue (:2420, :3506): replay over a first 401 whose journal ends in an
# unopened SITFIS attempt N rewinds it to RETRY at N - 1, its lease cleared. What
# `_restore` changes there, measured on its real writer (the SITFIS restore cell).
REWOUND: Final = {
    *("state", "http_status", "provider_code", "response_digest", "version"),
    *("fence", "lease_owner", "lease_until", "x_request_tag", "next_attempt_at"),
    *("dispatch_started_at", "finalized_at", "reserved_microbrl"),
}
# Only these fields change when the live wire guard proves a rewind.
LIVE_REWIND: Final = {
    *("attempts", "state", "reserved_microbrl", "dispatch_started_at"),
    *("lease_owner", "lease_until", "http_status", "provider_code"),
    *("response_digest", "next_attempt_at", "version"),
}
VETOED: Final = ("attempt_number", "outcome", "http_status", "provider_code")
# What `reserve` and `firm_reserve` compare to find one intent.
INTENT: Final = (
    *("id", "request_key", "request_digest", "business_effect_key", "link_id"),
    *("authorization_id", "connection_id", "operation", "operation_revision"),
)
# Every binding a caller claims through (the protocol's own is the retry's).
CLAIMS: Final = (
    *("call_protocol.claim", "serpro.payments.claim", "serpro.pgmei.claim"),
    *("serpro.sitfis.claim", "firm_calls.firm_claim"),
    "serpro.authorization.firm_claim",
)


@dataclass(frozen=True)
class Snapshot:
    """The tenant as one boundary left it, and what that boundary did."""

    kind: str
    label: str
    now: datetime
    epoch: int
    target: UUID | None
    calls: dict[UUID, Row]
    observations: dict[tuple[UUID, UUID, str], Row]
    slots: list[Row]
    budgets: list[Row]
    owned: frozenset[str]
    referenced: bool
    ticket: Claim | FirmClaim | None = None
    wire_observed: bool = False
    outcome: tuple[object, ...] = ()
    queued: tuple[Queued, ...] = ()


@dataclass
class Recorder:
    """Snapshot one tenant at every lifecycle boundary of one bound target."""

    monkeypatch: pytest.MonkeyPatch
    tenant_id: UUID
    key: Callable[[], str]
    aggregate: Callable[[], set[UUID]]
    trace: list[Snapshot] = field(default_factory=list)
    queued: list[Queued] = field(default_factory=list)
    receipt_client: UUID | None = field(default=None, kw_only=True)

    def __post_init__(self) -> None:
        for site in CLAIMS:
            name, attribute = site.rsplit(".", 1)
            module = import_module(f"apps.integrations.{name}")
            claim = self._claim(site, getattr(module, attribute))
            self.monkeypatch.setattr(module, attribute, claim)
        opened = call_dispatch.open_wire

        def open_wire(provider: str, environment: str, operation: str) -> None:
            opened(provider, environment, operation)
            permit = call_dispatch._WIRE.get()
            issued = None if permit is None else permit.issued
            ticket = None if issued is None else issued.claim
            self.capture("send", operation, ticket=ticket)

        def apply_async(
            task: Task,
            args: Sequence[object] = (),
            kwargs: Mapping[str, object] | None = None,
            **options: object,
        ) -> None:
            eta, countdown = options.get("eta"), options.get("countdown")
            self.queued.append(
                (task.name, tuple(args), dict(kwargs or {}), eta, countdown)
            )

        self.monkeypatch.setattr(transport, "open_wire", open_wire)
        # A property: no instance attribute an undone task patch left can shadow it.
        self.monkeypatch.setattr(Task, "apply_async", property(apply_async.__get__))
        self.capture("seed", "seed")

    def _claim(self, site: str, real: Callable[..., object]) -> Callable[..., object]:
        def claim(*args: object, **kwargs: object) -> object:
            self.capture("claim-entry", site)
            try:
                return real(*args, **kwargs)
            finally:
                self.capture("claim-exit", site)

        return claim

    def run(self, label: str, action: Callable[[], object]) -> object:
        """Run one public pass; its return or exception is kept, never raised."""
        start = len(self.queued)
        try:
            value: object = action()
            ended: tuple[object, ...] = ("returned", value)
            if isinstance(value, ProviderCall | FirmProviderCall):
                ended = ("returned", value.pk, value.state)
        except (Exception, SystemExit) as error:  # noqa: BLE001 - judged as declared
            code = getattr(error.__cause__, "sqlstate", None)
            value, ended = error, ("raised", type(error).__name__, code or str(error))
        self.capture("pass", label, outcome=ended, queued=tuple(self.queued[start:]))
        return value

    def settle(self) -> None:
        self.capture("settle", "settle")

    def sweep(self) -> None:
        """Record only a completed invocation of the registered receipt sweep."""
        name = settings.CELERY_BEAT_SCHEDULE["federal-resume-work"]["task"]
        assert name == "apps.integrations.serpro.tasks.resume_federal_work"
        start = len(self.queued)
        result = current_app.tasks[name]()
        self.capture(
            "sweep",
            name,
            outcome=("returned", result),
            queued=tuple(self.queued[start:]),
        )

    def backup(self, label: str, action: Callable[[], object]) -> None:
        """Put rows back as a restore from an older backup does: I3 restarts."""
        with tenant_context(self.tenant_id):
            action()
        self.capture("backup", label)

    def capture(self, kind: str, label: str, **seen: Any) -> None:  # noqa: ANN401
        with tenant_context(self.tenant_id):
            calls = [*ProviderCall.objects.values(), *FirmProviderCall.objects.values()]
            key = self.key()
            matches = (r for r in calls if r["request_key"] == key)
            if self.receipt_client is not None:
                matches = (
                    r
                    for r in matches
                    if r.get("client_id") == self.receipt_client
                    and r["operation"] == "SP-COMP"
                )
            target = next((r["id"] for r in matches), None)
            attempts = [*Attempt.objects.values(), *FirmAttempt.objects.values()]
            snapshot = Snapshot(
                kind,
                label,
                timezone.now(),
                current_epoch(),
                target,
                {row["id"]: row for row in calls},
                {
                    (r["call_id"], r["attempt_id"], r["observation"]): r
                    for r in attempts
                },
                [
                    *ProviderReservation.objects.order_by("pk").values(),
                    *FirmSlot.objects.order_by("pk").values(),
                ],
                list(ProviderBudget.objects.values()),
                _owned(target),
                target is not None and target in self.aggregate(),
                **seen,
            )
        self.trace.append(snapshot)


def _owned(target: UUID | None) -> frozenset[str]:
    """Owned work bound to the target by its evidence refs or as its subject."""
    if target is None:
        return frozenset()
    refs = [str(target)]
    issues = IntegrationIssue.objects.filter(evidence_refs__contains=refs)
    firm = FirmIntegrationIssue.objects.filter(evidence_refs__contains=refs)
    work = CycleException.objects.filter(subject_ref=target)
    return frozenset(
        [
            *(f"issue:{r}:{s}" for r, s in issues.values_list("reason", "state")),
            *(f"firm-issue:{r}:{s}" for r, s in firm.values_list("reason", "state")),
            *(
                f"exception:{r}:{s}"
                for r, s in work.values_list("reason_code", "state")
            ),
        ]
    )


def _i1(snap: Snapshot, where: str, faults: list[str]) -> int:
    """The sending call holds its ticket's live lease: its attempt, or 0."""
    ticket = snap.ticket
    row = snap.calls.get(ticket.call_id, {}) if ticket is not None else {}
    lease = (row.get("fence"), row.get("lease_owner"), row.get("execution_epoch"))
    if (
        ticket is None
        or row.get("state") != CallState.STARTED
        or lease != (ticket.fence, ticket.owner, ticket.execution_epoch)
        or ticket.execution_epoch != snap.epoch
        or not row["lease_until"]
        or row["lease_until"] <= snap.now
        or row["x_request_tag"] != ticket.owner
    ):
        faults.append(f"I1 {where}: a send outside its ticket's live lease: {lease}")
        return 0
    return int(row["attempts"])


def _i2(snap: Snapshot, where: str, faults: list[str]) -> None:
    """One slot per attempt, none reserved on a finished call, budgets = slots."""
    attempts = Counter((slot["call_id"], slot["attempt_number"]) for slot in snap.slots)
    if doubled := sorted(str(pair) for pair, n in attempts.items() if n > 1):
        faults.append(f"I2 {where}: two slots for one attempt: {doubled}")
    if held := [
        slot["call_id"]
        for slot in snap.slots
        if slot["state"] == "reserved"
        and snap.calls[slot["call_id"]]["state"] in FINISHED
    ]:
        faults.append(f"I2 {where}: finished calls hold reserved slots: {held}")
    for budget in snap.budgets:
        sums: Counter[str] = Counter()
        for slot in snap.slots:
            if slot["budget_id"] == budget["id"]:
                sums[slot["state"]] += slot["microbrl"]
        balance = [
            budget[k] for k in ("reserved", "known_liability", "uncertain_exposure")
        ]
        if balance != [sums["reserved"], sums["known"], sums["uncertain"]]:
            faults.append(f"I2 {where}: budget {balance} is not its slots {sums}")


def _rewound(snap: Snapshot, pk: UUID, row: Row) -> bool:
    """A SITFIS retry at RETRY, its lease cleared, that the journal proves unopened:
    the unopened result for attempt N under the replayed tag, and no slot for N."""
    attempt, code = row.get("attempts", 0) + 1, UNOPENED_RESULT.provider_code
    veto = (attempt, UNOPENED_RESULT.state, None, code)
    proven = any(
        key[:3] == (pk, row.get("x_request_tag"), "result")
        and tuple(seen[name] for name in VETOED) == veto
        for key, seen in snap.observations.items()
    )
    slotted = any(
        (slot["call_id"], slot["attempt_number"]) == (pk, attempt)
        for slot in snap.slots
    )
    shape = (row.get(k) for k in ("operation", "state", "lease_owner", "lease_until"))
    retry = (*shape, row.get("provider_code")) == (
        "SP-SIT-R",
        CallState.RETRY,
        None,
        None,
        code,
    )
    return retry and proven and not slotted


def _i3(
    before: Snapshot, after: Snapshot, where: str, faults: list[str], resolving: bool
) -> None:
    """A finished call changes only by D5's exceptions; observations only grow."""
    for key, row in before.observations.items():
        if after.observations.get(key) != row:
            faults.append(f"I3 {where}: observation {key} changed or vanished")
    held = {(key[0], row["attempt_number"]) for key, row in after.observations.items()}
    for pk, old in before.calls.items():
        if old["state"] not in FINISHED:
            continue
        new = after.calls.get(pk, {})
        changed = {name for name, value in old.items() if new.get(name) != value}
        released = (
            changed <= RELEASE
            and "version" in changed
            and new["fence"] == old["fence"] + 1
            and new["lease_owner"] is None
            and new["lease_until"] is None
        )
        shape = tuple(
            old[k] for k in ("state", "attempts", "http_status", "provider_code")
        )
        first = shape == FIRST_401
        reopened = first and changed <= REOPEN and new.get("state") == CallState.RETRY
        moved = first and "attempts" in changed and (pk, new.get("attempts")) in held
        rewound = first and changed <= REWOUND and _rewound(after, pk, new)
        # Only a pass declared a resolver (D5's replay or reconciliation) resolves an
        # uncertain call, or takes a first 401 to a later attempt its journal holds.
        resolved = resolving and (old["state"] == CallState.UNCERTAIN or moved)
        slots = [
            [s for s in snap.slots if s["call_id"] == pk] for snap in (before, after)
        ]
        live_rewind = old["state"] == CallState.UNCERTAIN and _live_rewind(
            old, new, changed, after, slots
        )
        if changed and not (released or reopened or resolved or rewound or live_rewind):
            faults.append(f"I3 {where}: finished call {pk} rewrote {sorted(changed)}")
        if (
            not (resolved or live_rewind)
            and slots[0] != slots[1]
            and not (not changed and _live_release(before, old, slots))
        ):
            faults.append(f"I3 {where}: finished call {pk} changed its slots")


def _live_release(before: Snapshot, row: Row, slots: list[list[Row]]) -> bool:
    """U5 admits just the previously issued attempt's release, not a rewind."""
    ticket = before.ticket
    if (
        before.kind != "u5"
        or ticket is None
        or before.wire_observed
        or (ticket.call_id, ticket.owner, ticket.fence, ticket.execution_epoch)
        != (row["id"], row["lease_owner"], row["fence"], row["execution_epoch"])
    ):
        return False
    eligible = [
        slot
        for slot in slots[0]
        if slot["attempt_number"] == row["attempts"]
        and slot["state"] in {"reserved", "uncertain"}
    ]
    if len(eligible) != 1:
        return False
    [slot] = eligible
    returned = {**slot, "state": "released", "version": slot["version"] + 1}
    return slots[1] == [returned if old is slot else old for old in slots[0]]


def _live_rewind(
    old: Row,
    new: Row,
    changed: set[str],
    after: Snapshot,
    slots: list[list[Row]],
) -> bool:
    """U4: only the former owner's exact unopened receipt permits this rewind."""
    attempt = old["attempts"]
    pk = old["id"]
    proof = after.observations.get((pk, old["lease_owner"], "result"), {})
    return (
        changed <= LIVE_REWIND
        and new.get("attempts") == attempt - 1
        and old["lease_owner"] is not None
        and proof.get("fence") == old["fence"]
        and tuple(proof.get(name) for name in VETOED)
        == (attempt, UNOPENED_RESULT.state, None, UNOPENED_RESULT.provider_code)
        and (
            proof.get("billed"),
            proof.get("settled_microbrl"),
            proof.get("response_digest"),
        )
        == ("nao", 0, "")
        and _rewound(after, pk, new)
        and len(slots[0]) == len(slots[1]) + 1
        and slots[1] == [s for s in slots[0] if s["attempt_number"] != attempt]
    )


def _i4(
    snap: Snapshot, intents: dict[UUID, Queued], where: str, faults: list[str]
) -> None:
    """One call per request key, and every call keeps the intent it began with."""
    keys = Counter(
        (row.get("client_id"), row["request_key"]) for row in snap.calls.values()
    )
    if doubled := sorted(str(key) for key, n in keys.items() if n > 1):
        faults.append(f"I4 {where}: one request key, two calls: {doubled}")
    for pk, row in snap.calls.items():
        intent = tuple(row.get(name) for name in INTENT)
        if intents.setdefault(pk, intent) != intent:
            faults.append(f"I4 {where}: call {pk} changed its intent")


def _lifecycle(
    snap: Snapshot,
    bound: UUID | None,
    owned: frozenset[str],
    queued: Sequence[Queued],
    *,
    continued: bool = False,
) -> list[str]:
    """What is wrong with the target after a pass or at the settle, if anything."""
    row = snap.calls.get(snap.target) if snap.target is not None else None
    if row is None or snap.target != bound:
        return [f"target {snap.target} is not {bound}"]
    live = (
        row["lease_owner"] is not None
        and row["lease_until"] is not None
        and row["lease_until"] > snap.now
        and row["execution_epoch"] == snap.epoch
    )
    finished = row["state"] in FINISHED
    return [
        message
        for wrong, message in (
            (snap.queued != tuple(queued), f"queued {snap.queued} != {queued}"),
            (not snap.referenced, "its aggregate does not reference the target"),
            (finished and snap.owned != owned, f"owned {sorted(snap.owned)}"),
            (
                not finished and not live and not queued and not continued,
                "no lease or continuation",
            ),
        )
        if wrong
    ]


def assert_call_invariants(  # noqa: PLR0913 - the trace, then one argument per declaration
    trace: Sequence[Snapshot],
    *,
    passes: Sequence[tuple[object, ...]],
    sends: int,
    owned: frozenset[str] = frozenset(),
    owned_at: Mapping[int, frozenset[str]] | None = None,
    queued: Mapping[int, Sequence[Queued]] | None = None,
    resolvers: Collection[str] = (),
    swept: UUID | None = None,
) -> None:
    """Judge I1-I4 and the lifecycle outcome at every boundary of one witness."""
    faults: list[str] = []
    done = [snap.outcome for snap in trace if snap.kind == "pass"]
    if done != list(passes):
        faults.append(f"passes {done} != declared {list(passes)}")
    bound = next((snap.target for snap in trace if snap.target is not None), None)
    if swept is not None:
        run, end = trace[-2:]
        assert run.kind == "sweep"
        assert end.kind == "settle"
        assert run.label == "apps.integrations.serpro.tasks.resume_federal_work"
        assert run.outcome[0] == "returned"
        assert run.target == end.target == bound == swept
        assert run.calls[swept]["operation"] == "SP-COMP"
        assert run.calls[swept] == end.calls[swept]
        assert run.referenced
        assert end.referenced
    intents: dict[UUID, Queued] = {}
    sent: list[int] = []
    wire_tickets = [s.ticket for s in trace if s.kind == "send"]
    for index, snap in enumerate(trace):
        where = f"{snap.kind} {snap.label} #{index}"
        _i2(snap, where, faults)
        _i4(snap, intents, where, faults)
        if index and snap.kind != "backup":
            step = next((s.label for s in trace[index:] if s.kind == "pass"), "")
            before = trace[index - 1]
            if before.kind == "u5" and before.ticket in wire_tickets:
                before = replace(before, wire_observed=True)
            _i3(before, snap, where, faults, step in resolvers)
        if snap.kind == "send":
            attempt = _i1(snap, where, faults)
            if snap.ticket is not None and snap.ticket.call_id == bound:
                sent.append(attempt)
        if snap.kind in {"pass", "settle"}:
            number = sum(prior.kind == "pass" for prior in trace[:index])
            declared = (queued or {}).get(number, ()) if snap.kind == "pass" else ()
            step_owned = (
                (owned_at or {}).get(number, owned) if snap.kind == "pass" else owned
            )
            faults += [
                f"lifecycle {where}: {wrong}"
                for wrong in _lifecycle(
                    snap,
                    bound,
                    step_owned,
                    declared,
                    continued=swept is not None and index == len(trace) - 1,
                )
            ]
    if sent != list(range(1, sends + 1)):
        faults.append(f"I1: the target's sends by attempt {sent}, declared {sends}")
    assert not faults, "\n".join(faults)
