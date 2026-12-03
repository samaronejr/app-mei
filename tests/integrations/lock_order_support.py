"""Two-session races, and the finalizers' lock recorder (AXRM-045, D-i-1a, D-i-1b).

A race runs two real entry points on two connections to the worst interleaving their
lock order allows (review :2145 condition 3). X runs to its pause and holds the
cycle's first lock. Y, the finalizer, signals ready at the first of two named points:
where it holds the cycle's second lock on the parent, or where it first waits for X
on the head; the gate records which (:2306 point 2). Main then releases X. Every wait
is an event or a lock, each bounded, so no sleep decides an outcome.

`LockRecorder` maps each finalizer's statements to the order's positions. It judges
R2 (the controls FOR SHARE, before the call row), R3 (no connection or link FOR
UPDATE), and that the owner step and `keep` never both act in one finalization.
"""

from __future__ import annotations

import re
import threading
from contextlib import ExitStack
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Final

from django.db import connection, connections, transaction

from apps.clients.models import ClientCompany
from apps.cycles.models import CycleEvent, ServiceCycle
from apps.cycles.models import Exception as CycleException
from apps.integrations import call_protocol
from apps.integrations.budget_models import ProviderBudget, ProviderReservation
from apps.integrations.call_models import (
    FirmProviderCall,
    FirmProviderCallAttempt,
    ProviderCall,
    ProviderCallAttempt,
    ProviderEffectBarrier,
)
from apps.integrations.models import (
    ClientProviderLink,
    IntegrationIssue,
    ProviderConnection,
)
from apps.integrations.platform_models import OperatorAlert, SerproPlatformHold
from apps.integrations.serpro.models import (
    FirmIntegrationIssue,
    FirmProviderReservation,
    PaymentPage,
    PaymentQuery,
)
from apps.obligations.models import FederalConsultation, FiscalSituationReport
from apps.tenants.models import Tenant
from tests.integrations import lifecycle_support

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    import pytest
    from django.db.models import Model

WAIT: Final = 60
Outcome = tuple[object, ...]
RETURNED: Final[Outcome] = ("returned",)
BUDGET: Final = r"pg_advisory_xact_lock\("
# Review :2145's order, by table. D-i-2 moves the uncertainty issues to 11.
ORDER: Final = {
    1: (Tenant,),
    2: (ProviderConnection,),
    3: (ClientProviderLink,),
    4: (
        *(ProviderCall, FirmProviderCall, ProviderEffectBarrier),
        *(ProviderCallAttempt, FirmProviderCallAttempt),
    ),
    5: (FiscalSituationReport, FederalConsultation, PaymentQuery, PaymentPage),
    6: (ClientCompany,),
    7: (ServiceCycle, CycleEvent, CycleException, IntegrationIssue),
    8: (FirmIntegrationIssue,),
    9: (SerproPlatformHold, OperatorAlert),
    10: (ProviderBudget, ProviderReservation, FirmProviderReservation),
}
POSITIONS: Final = {
    model._meta.db_table: position
    for position, models in ORDER.items()
    for model in models
}
LOCK: Final = re.compile(
    r'\bFROM "?(\w+)"?.*?\bFOR (NO KEY UPDATE|KEY SHARE|UPDATE|SHARE)\b', re.DOTALL
)
INSERT: Final = re.compile(r'^\s*INSERT INTO "?(\w+)"?')
CONTROLS: Final = [(1, "SHARE"), (2, "SHARE"), (3, "SHARE")]


def lock_on(model: type[Model]) -> str:
    """A pattern for a locking SELECT whose first table is `model`'s."""
    return rf'FROM "?{model._meta.db_table}"?\b.*\bFOR\b'


def ended(error: BaseException) -> Outcome:
    code = getattr(error.__cause__, "sqlstate", None)
    return ("raised", type(error).__name__, code or str(error))


def deadlocked(outcome: object) -> bool:
    """Whether a race's sessions ended with PostgreSQL's deadlock detector."""
    ends = outcome.values() if isinstance(outcome, dict) else ()
    return any(end[2:] == ("40P01",) for end in ends)


@dataclass(eq=False)
class Gate:
    """Named points in one session; the first to occur fires, and is recorded."""

    session: str
    points: Mapping[str, tuple[str, str]] = field(default_factory=dict)
    pause: bool = False
    fired: str = ""
    reached: threading.Event = field(default_factory=threading.Event)
    go: threading.Event = field(default_factory=threading.Event)

    def hit(self, label: str) -> None:
        if self.fired or threading.current_thread().name != self.session:
            return
        self.fired = label
        self.reached.set()
        if self.pause and not self.go.wait(WAIT):
            message = f"{self.session} never released at {label}"
            raise AssertionError(message)

    def __call__(
        self,
        execute: Callable[..., object],
        sql: str,
        params: object,
        many: bool,
        context: object,
    ) -> object:
        """Fire before or after the first statement that matches a point."""
        for label, (when, pattern) in self.points.items():
            if when == "before" and re.search(pattern, sql, re.DOTALL):
                self.hit(label)
        value = execute(sql, params, many, context)
        for label, (when, pattern) in self.points.items():
            if when == "after" and re.search(pattern, sql, re.DOTALL):
                self.hit(label)
        return value

    def at(  # noqa: PLR0913 - where, which point, and how
        self,
        monkeypatch: pytest.MonkeyPatch,
        owner: object,
        name: str,
        label: str = "",
        *,
        after: bool = False,
        armed: bool = False,
    ) -> None:
        """Fire `label` at a call of `owner.name`; `armed` gates its statements."""
        real = getattr(owner, name)

        def hooked(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
            if label and not after:
                self.hit(label)
            with ExitStack() as stack:
                if armed and threading.current_thread().name == self.session:
                    stack.enter_context(connection.execute_wrapper(self))
                value = real(*args, **kwargs)
            if label and after:
                self.hit(label)
            return value

        monkeypatch.setattr(owner, name, hooked)


def finalizer(
    monkeypatch: pytest.MonkeyPatch, points: Mapping[str, tuple[str, str]]
) -> tuple[Gate, Gate]:
    """Y0 pauses at finalize's entry; ready is armed only inside finalize."""
    y0, ready = Gate("finalize", pause=True), Gate("finalize", points)
    y0.at(monkeypatch, call_protocol, "finalize", "finalize")
    ready.at(monkeypatch, call_protocol, "finalize", armed=True)
    return y0, ready


class Session(threading.Thread):
    """One entry point on its own connection, as the runtime role; its end is kept."""

    def __init__(self, name: str, target: Callable[[], object], *gates: Gate) -> None:
        super().__init__(name=name, daemon=True)
        self.target, self.gates = target, gates
        self.outcome: Outcome = ("running",)

    def run(self) -> None:
        try:
            with connection.cursor() as cursor:
                cursor.execute("SET ROLE app_runtime")
                cursor.execute("SET lock_timeout = '20s'")
            with ExitStack() as stack:
                for gate in self.gates:
                    stack.enter_context(connection.execute_wrapper(gate))
                self.target()
            self.outcome = RETURNED
        except Exception as error:  # noqa: BLE001 - every end is the witness's evidence
            self.outcome = ended(error)
        finally:
            connections.close_all()


def race(
    x: tuple[Session, Gate],
    y: tuple[Session, Gate],
    y0: Gate | None = None,
    *,
    hold: bool = False,
) -> dict[str, Outcome]:
    """X to its pause, then Y to ready, then release X; both joined, ends kept.

    With `y0`, Y starts first and pauses at finalize's entry, holding nothing,
    so that its own reserve, claim and dispatch never queue behind X. With
    `hold`, X stays paused until Y has ended.
    """
    (first, held), (second, ready) = x, y
    started: list[Session] = []
    order = [(first, held)] if y0 is None else [(second, y0), (first, held)]
    try:
        for session, gate in order:
            session.start()
            started.append(session)
            gate.reached.wait(WAIT)
        if y0 is None:
            second.start()
            started.append(second)
        else:
            y0.go.set()
        ready.reached.wait(WAIT)
        if hold:
            second.join(WAIT)
    finally:
        for paused in (held, y0):
            if paused is not None:
                paused.go.set()
        for session in started:
            session.join(WAIT)
    return {session.name: session.outcome for session in (first, second)}


def edge(
    holder: tuple[Session, Gate], actor: Callable[[], object], insert: Gate
) -> dict[str, Outcome]:
    """Hold one lock in a session; run `actor` here under a short lock_timeout."""
    session, held = holder
    session.start()
    try:
        held.reached.wait(WAIT)
        with connection.cursor() as cursor:
            cursor.execute("SET lock_timeout = '2s'")
        try:
            with connection.execute_wrapper(insert):
                actor()
            acted = RETURNED
        except Exception as error:  # noqa: BLE001 - every end is the witness's evidence
            acted = ended(error)
        with connection.cursor() as cursor:
            cursor.execute("RESET lock_timeout")
    finally:
        held.go.set()
        session.join(WAIT)
    return {"actor": acted, session.name: session.outcome}


@dataclass
class Recorder(lifecycle_support.Recorder):
    """Part A's recorder for two sessions: one capture at a time, one snapshot each."""

    lock: threading.Lock = field(default_factory=threading.Lock)

    def capture(self, kind: str, label: str, **seen: Any) -> None:  # noqa: ANN401
        with self.lock, transaction.atomic():
            with connection.cursor() as cursor:
                cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
            super().capture(kind, label, **seen)


@dataclass(frozen=True)
class Lock:
    """One acquisition: the order's position, the statement's table, mode and phase."""

    position: int
    table: str
    mode: str
    phase: str = "body"


@dataclass
class LockRecorder:
    """Each watched entry point's acquisitions, in order, one list per call."""

    calls: dict[str, list[list[Lock]]] = field(default_factory=dict)
    phase: str = "body"
    current: list[Lock] = field(default_factory=list)

    def __call__(
        self,
        execute: Callable[..., object],
        sql: str,
        params: object,
        many: bool,
        context: object,
    ) -> object:
        """Record each lock statement, insert and budget lock as it runs."""
        if found := LOCK.search(sql):
            table, mode = found.groups()
            self.current.append(Lock(POSITIONS.get(table, 0), table, mode, self.phase))
        elif found := INSERT.match(sql):
            table = found.group(1)
            self.current.append(
                Lock(POSITIONS.get(table, 0), table, "INSERT", self.phase)
            )
        elif re.search(BUDGET, sql):
            self.current.append(Lock(10, "240110", "ADVISORY", self.phase))
        return execute(sql, params, many, context)

    def watch(
        self,
        monkeypatch: pytest.MonkeyPatch,
        owner: object,
        name: str,
        keep_at: int | None = None,
    ) -> None:
        """Record every call of `owner.name`; its `keep` argument runs as keep."""
        real = getattr(owner, name)

        def watched(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
            if keep_at is not None and len(args) > keep_at and args[keep_at]:
                keep = self.phased("keep", args[keep_at])
                args = (*args[:keep_at], keep, *args[keep_at + 1 :])
            self.current = []
            self.calls.setdefault(name, []).append(self.current)
            with connection.execute_wrapper(self):
                return real(*args, **kwargs)

        monkeypatch.setattr(owner, name, watched)

    def phased(self, phase: str, real: Callable[..., Any]) -> Callable[..., Any]:
        """Tag what `real` acquires with `phase` (the owner step, or keep)."""

        def run(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
            before, self.phase = self.phase, phase
            try:
                return real(*args, **kwargs)
            finally:
                self.phase = before

        return run


def r2(locks: list[Lock], controls: int = 3) -> list[str]:
    """R2: the controls FOR SHARE, in order, first and before the call row."""
    row = next(
        (
            i
            for i, lock in enumerate(locks)
            if lock.position == 4 and lock.mode != "INSERT"
        ),
        len(locks),
    )
    before = [(lock.position, lock.mode) for lock in locks[:row]]
    want = CONTROLS[:controls]
    return [] if before == want else [f"R2: {before} before the call row, not {want}"]


def r3(locks: list[Lock]) -> list[str]:
    """R3 (connection and link): a mutex mode, never FOR UPDATE, in the protocol."""
    return [
        f"R3: {lock.table} FOR UPDATE"
        for lock in locks
        if lock.position in {2, 3} and lock.mode == "UPDATE"
    ]


def owners_with_keep(locks: list[Lock]) -> list[str]:
    """The owner step and `keep` never both act in one finalization (:2306 point 3).

    D-i-2's R1 names one exception on this ground and no other: a success's receipt
    takes KEY SHARE on the client (6) before keep's consumer row (5).
    """
    phases = {lock.phase for lock in locks}
    return (
        ["owners and keep in one finalization"] if {"owner", "keep"} <= phases else []
    )


def judge(locks: list[Lock], controls: int = 3) -> list[str]:
    return [*r2(locks, controls), *r3(locks), *owners_with_keep(locks)]
