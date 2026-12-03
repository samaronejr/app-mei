"""Two-session races between a finalizer and an admission (AXRM-045, D-i-1a).

A race runs two real entry points on two connections to the worst interleaving their
lock order allows (review :2145 condition 3). X runs to its pause and holds the
cycle's first lock. Y, the finalizer, signals ready at the first of two named points:
where it holds the cycle's second lock on the parent, or where it first waits for X
on the head; the gate records which (:2306 point 2). Main then releases X. Every wait
is an event or a lock, each bounded, so no sleep decides an outcome.
"""

from __future__ import annotations

import re
import threading
from contextlib import ExitStack
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Final

from django.db import connection, connections, transaction

from apps.integrations import call_protocol
from tests.integrations import lifecycle_support

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

    import pytest
    from django.db.models import Model

WAIT: Final = 60
Outcome = tuple[object, ...]
RETURNED: Final[Outcome] = ("returned",)
BUDGET: Final = r"pg_advisory_xact_lock\("


def lock_on(model: type[Model]) -> str:
    """A pattern for a locking SELECT whose first table is `model`'s."""
    return rf'FROM "?{model._meta.db_table}"?\b.*\bFOR\b'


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

    def __init__(self, name: str, target: Callable[[], object]) -> None:
        super().__init__(name=name, daemon=True)
        self.target = target
        self.outcome: Outcome = ("running",)

    def run(self) -> None:
        try:
            with connection.cursor() as cursor:
                cursor.execute("SET ROLE app_runtime")
                cursor.execute("SET lock_timeout = '20s'")
            self.target()
            self.outcome = RETURNED
        except Exception as error:  # noqa: BLE001 - every end is the witness's evidence
            code = getattr(error.__cause__, "sqlstate", None)
            self.outcome = ("raised", type(error).__name__, code or str(error))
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


@dataclass
class Recorder(lifecycle_support.Recorder):
    """Part A's recorder for two sessions: one capture at a time, one snapshot each."""

    lock: threading.Lock = field(default_factory=threading.Lock)

    def capture(self, kind: str, label: str, **seen: Any) -> None:  # noqa: ANN401
        with self.lock, transaction.atomic():
            with connection.cursor() as cursor:
                cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
            super().capture(kind, label, **seen)
