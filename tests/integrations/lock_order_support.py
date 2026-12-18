"""Two-session races, and the lock recorder (AXRM-045, D-i-1a to D-ii-2).

A race runs two real entry points on two connections to the worst interleaving their
lock order allows (review :2145 condition 3). X runs to its pause and holds the
cycle's first lock. Y, the finalizer, signals ready at the first of two named points:
where it holds the cycle's second lock on the parent, or where it first waits for X
on the head; the gate records which (:2306 point 2). Main then releases X. Every wait
is an event or a lock, each bounded, so no sleep decides an outcome.

`LockRecorder` maps each watched transaction's statements to the order's positions:
every table a locking SELECT locks, an insert's and a second update's KEY SHARE on
their immediate foreign keys' parents, and the budget lock; a ROLLBACK TO SAVEPOINT
drops what it undid (D-i-2, :2804). It judges R1 (never go back), R2 (the
finalizers' controls FOR SHARE, before the call row), R3 (no connection, link,
report, query or client FOR UPDATE), R4 (call rows), R5 (the budget last), no
upgrade of a held lock (D-ii-1, :2974), and that the owner step and `keep` never
both act in one finalization. D-ii-2's multi-row rule (:2900, :3250) judges each
row a statement names, not a table's first; `transactions()` splits a thread's
statements where each transaction begins, so after-commit work is judged where it
runs.
"""

from __future__ import annotations

import re
import threading
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from functools import cache
from typing import TYPE_CHECKING, Any, Final

from django.db import connection, connections, transaction
from psycopg.pq import TransactionStatus

from apps.clients.models import ClientCompany
from apps.cycles.models import CycleEvent, ServiceCycle
from apps.cycles.models import Exception as CycleException
from apps.integrations import call_protocol
from apps.integrations.budget import BUDGET_LOCK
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
    IssueReason,
    ProviderConnection,
)
from apps.integrations.platform_models import OperatorAlert, SerproPlatformHold
from apps.integrations.serpro.models import (
    FirmIntegrationIssue,
    FirmProviderReservation,
    PaymentPage,
    PaymentQuery,
)
from apps.integrations.serpro.work import own_recorded_denial
from apps.obligations.models import FederalConsultation, FiscalSituationReport
from apps.tenants.models import Tenant
from tests.integrations import lifecycle_support

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Iterator, Mapping

    import pytest
    from django.db.models import Model

WAIT: Final = 60
Outcome = tuple[object, ...]
RETURNED: Final[Outcome] = ("returned",)
BUDGET: Final = r"pg_advisory_xact_lock\("
# Review :2145's order, by table; an uncertainty issue is 11 (`position`).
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
ISSUES: Final = {IntegrationIssue._meta.db_table, FirmIntegrationIssue._meta.db_table}
RECEIPT: Final = ProviderCallAttempt._meta.db_table
LOCK: Final = re.compile(
    r"\bFOR (NO KEY UPDATE|KEY SHARE|UPDATE|SHARE)(?: OF ([^;]+?))?"
    r"(?: (NOWAIT|SKIP LOCKED))?\s*$"
)
# A locking SELECT without OF locks every table it reads from or joins, never its
# WHERE clause's subqueries.
LOCKED: Final = re.compile(r'\b(?:FROM|JOIN) "?(\w+)"?')
# The row a locking SELECT names: an id its WHERE compares (after a tenant filter).
KEY: Final = re.compile(
    r'\bWHERE\b.*?(?:"(\w+)"\."id"|(?<![\w.])"?id"?) = %s', re.DOTALL
)
# A second save's parent its own row names, a key the save did not set (F2).
STORED: Final = "?"
INSERT: Final = re.compile(r'^\s*INSERT INTO "?(\w+)"? \(([^)]*)\)')
UPDATE: Final = re.compile(
    r'^\s*UPDATE "?(\w+)"? SET (.*) WHERE "?\w+"?\."?id"? = %s$', re.DOTALL
)
SAVEPOINT: Final = re.compile(
    r'^(SAVEPOINT|RELEASE SAVEPOINT|ROLLBACK TO SAVEPOINT) "?(\w+)'
)
CONTROLS: Final = [(1, "SHARE"), (2, "SHARE"), (3, "SHARE")]
# Row lock modes, weakest first; KEY SHARE may be raised to SHARE or NO KEY UPDATE,
# which no other KEY SHARE holder waits for, and to nothing stronger.
STRENGTH: Final = ("KEY SHARE", "SHARE", "NO KEY UPDATE", "UPDATE")
RAISED: Final = {("KEY SHARE", "SHARE"), ("KEY SHARE", "NO KEY UPDATE")}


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
    """One acquisition: the order's position, the statement's table, mode and phase.

    `wait` is False under SKIP LOCKED or NOWAIT, which never wait. `via` names the
    child table whose immediate foreign key took this KEY SHARE on its parent. `row`
    is the id the statement names, or None when it may lock any rows.
    """

    position: int
    table: str
    mode: str
    phase: str = "body"
    wait: bool = True
    via: str = ""
    row: str | None = None


Parent = tuple[str, tuple[str, ...], str | None]


@cache
def _checks() -> tuple[dict[str, tuple[Parent, ...]], ...]:
    """The live schema's immediate foreign keys by child, in the order PostgreSQL
    checks them: for an insert, then for an update.

    Each key has an INSERT and an UPDATE check trigger, named with its own OID, and
    a row's triggers fire in the byte order of their names. So the two orders can
    differ, and neither is the order the catalog returns its rows in.
    A deferred key is checked at commit, outside the order (:2145 condition 4).
    """
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT c.conrelid::regclass::text, c.confrelid::regclass::text,"
            " array_agg(a.attname::text),"
            " max(a.attname::text) FILTER (WHERE f.attname = 'id'),"
            " (SELECT t.tgname::text FROM pg_trigger t WHERE t.tgconstraint = c.oid"
            " AND t.tgfoid = '\"RI_FKey_check_ins\"'::regproc),"
            " (SELECT t.tgname::text FROM pg_trigger t WHERE t.tgconstraint = c.oid"
            " AND t.tgfoid = '\"RI_FKey_check_upd\"'::regproc)"
            " FROM pg_constraint c"
            " CROSS JOIN LATERAL unnest(c.conkey, c.confkey) AS k(child, parent)"
            " JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = k.child"
            " JOIN pg_attribute f ON f.attrelid = c.confrelid AND f.attnum = k.parent"
            " WHERE c.contype = 'f' AND NOT c.condeferred GROUP BY c.oid"
        )
        rows = cursor.fetchall()
    orders = []
    for name in (4, 5):  # the INSERT check's name, then the UPDATE check's
        keys: dict[str, list[Parent]] = {}
        for _, child, parent, columns, row in sorted(
            (each[name].encode(), *each[:4]) for each in rows
        ):
            keys.setdefault(child, []).append((parent, tuple(columns), row))
        orders.append({child: tuple(found) for child, found in keys.items()})
    return tuple(orders)


def parents() -> dict[str, tuple[Parent, ...]]:
    """Each child's immediate parents in the order an insert locks them: each
    parent, its columns, and the column that holds the parent row's id."""
    return _checks()[0]


def update_parents() -> dict[str, tuple[Parent, ...]]:
    """The same keys in the order a re-checking update locks them."""
    return _checks()[1]


def position(table: str, values: list[object]) -> int:
    """`table`'s position; an uncertainty issue's row is 11 (:2145, :2804)."""
    uncertain = table in ISSUES and IssueReason.CHAMADA_PROVEDOR_INCERTA in values
    return 11 if uncertain else POSITIONS.get(table, 0)


@dataclass
class LockRecorder:
    """Each watched entry point's acquisitions, in order, one list per call.

    Every watched entry point opens its own transaction, so a call is a transaction.
    """

    calls: dict[str, list[list[Lock]]] = field(default_factory=dict)
    phase: str = "body"
    current: list[Lock] = field(default_factory=list)
    # Each row this transaction wrote, with the values it wrote.
    written: dict[tuple[str, object], dict[str, object]] = field(default_factory=dict)
    marks: list[tuple[str, int, dict[tuple[str, object], dict[str, object]]]] = field(
        default_factory=list
    )

    def __call__(
        self,
        execute: Callable[..., object],
        sql: str,
        params: object,
        many: bool,
        context: object,
    ) -> object:
        """Record each lock, write, savepoint and budget lock as it runs."""
        values = list(params) if isinstance(params, list | tuple) and not many else []
        if found := SAVEPOINT.match(sql):
            self.savepoint(*found.groups())
        elif found := LOCK.search(sql):
            mode, named, skip = found.groups()
            head = sql.split(" WHERE ", maxsplit=1)[0]
            tables = re.findall(r"\w+", named) if named else LOCKED.findall(head)
            key = KEY.search(sql)
            for table in tables:
                row = None
                if key and (key[1] or tables[0]) == table:
                    row = str(values[sql[: key.end()].count("%s") - 1])
                at = position(table, values)
                self.current.append(
                    Lock(at, table, mode, self.phase, not skip, row=row)
                )
        elif found := INSERT.match(sql):
            self.inserted(found[1], found[2], values)
        elif found := UPDATE.match(sql):
            self.updated(found[1], found[2], values)
        elif re.search(BUDGET, sql) and values == [BUDGET_LOCK]:
            self.current.append(Lock(10, "240110", "ADVISORY", self.phase, row=""))
        return execute(sql, params, many, context)

    def inserted(self, table: str, columns: str, values: list[object]) -> None:
        """An insert acquires its table, and each row's set keys their parents."""
        names = re.findall(r"\w+", columns)
        rows = [
            dict(zip(names, values[start : start + len(names)], strict=False))
            for start in range(0, len(values), len(names) or 1)
        ]
        new = rows[0].get("id") if len(rows) == 1 else None
        new = None if new is None else str(new)
        at = position(table, values)
        self.current.append(Lock(at, table, "INSERT", self.phase, row=new))
        for row in rows:
            self.written[table, row.get("id")] = row
            self.keyed(table, row)

    def updated(self, table: str, assignments: str, values: list[object]) -> None:
        """A model save; a second write of one row re-checks its foreign keys (F2)."""
        names = re.findall(r'"(\w+)" = %s', assignments)
        if len(names) != len(values) - 1:
            return  # not a plain save: its row and values are unknown
        row, saved = (table, values[-1]), dict(zip(names, values, strict=False))
        if row in self.written:
            saved = {**self.written[row], **saved}
            self.keyed(table, saved, absent=True)
        self.written[row] = saved

    def keyed(
        self, table: str, row: Mapping[str, object], absent: object = None
    ) -> None:
        """KEY SHARE on each immediate foreign key's parent whose columns are all set.

        An insert's absent column is NULL; a save's keeps its stored, set value,
        which the recorder cannot read (STORED). The save, which alone passes
        `absent`, takes them in the update's order.
        """
        checked = update_parents() if absent else parents()
        for parent, columns, key in checked.get(table, ()):
            if all(row.get(column, absent) is not None for column in columns):
                at, value = POSITIONS.get(parent, 0), row.get(key or "", absent)
                held = (
                    STORED if value is True else None if value is None else str(value)
                )
                lock = Lock(at, parent, "KEY SHARE", self.phase, via=table, row=held)
                self.current.append(lock)

    def savepoint(self, verb: str, name: str) -> None:
        """ROLLBACK TO drops what was taken and written since; RELEASE forgets it."""
        if verb == "SAVEPOINT":
            self.marks.append((name, len(self.current), dict(self.written)))
            return
        found = [index for index, mark in enumerate(self.marks) if mark[0] == name]
        if not found:
            return  # set before this entry point began
        _, size, written = self.marks[found[-1]]
        if verb == "RELEASE SAVEPOINT":
            del self.marks[found[-1] :]
        else:
            del self.current[size:]
            self.written = dict(written)

    def watch(
        self,
        monkeypatch: pytest.MonkeyPatch,
        owner: object,
        name: str,
        keep_at: int | None = None,
    ) -> None:
        """Record every call of `owner.name`; its `keep` argument runs as keep."""
        real = getattr(owner, name)
        parents()

        def watched(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
            if keep_at is not None and len(args) > keep_at and args[keep_at]:
                keep = self.phased("keep", args[keep_at])
                args = (*args[:keep_at], keep, *args[keep_at + 1 :])
            self.current, self.written, self.marks = [], {}, []
            self.calls.setdefault(name, []).append(self.current)
            with connection.execute_wrapper(self):
                return real(*args, **kwargs)

        monkeypatch.setattr(owner, name, watched)

    @contextmanager
    def everything(self) -> Iterator[list[Lock]]:
        """This thread's every statement as one list: R3 judges each one alone."""
        parents()
        with connection.execute_wrapper(self):
            yield self.current

    @contextmanager
    def transactions(self) -> Iterator[list[list[Lock]]]:
        """This thread's every transaction, one list each (D-ii-2, :2974).

        A statement run with no transaction open begins one, so the daily's phases
        and the work deferred to after a commit are each judged where they run.
        """
        parents()
        connection.ensure_connection()
        found: list[list[Lock]] = []

        def split(execute: Callable[..., object], *statement: Any) -> object:  # noqa: ANN401
            status = connection.connection.info.transaction_status
            if status == TransactionStatus.IDLE:
                self.current, self.written, self.marks = [], {}, []
                found.append(self.current)
            return self(execute, *statement)

        with connection.execute_wrapper(split):
            yield found

    def phased(self, phase: str, real: Callable[..., Any]) -> Callable[..., Any]:
        """Tag what `real` acquires with `phase` (the owner step, or keep)."""

        def run(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
            before, self.phase = self.phase, phase
            try:
                return real(*args, **kwargs)
            finally:
                self.phase = before

        return run


def protocol(monkeypatch: pytest.MonkeyPatch, caller: object) -> LockRecorder:
    """A recorder on every transaction of a caller's protocol run (:2306).

    The caller's reserve and claim, perform's retry claim, each dispatch start and
    finalization (its owner step, the second 401's too, and keep phased).
    """
    locks = LockRecorder()
    for owner, name in (
        (caller, "reserve"),
        (caller, "claim"),
        (call_protocol, "claim"),
        (call_protocol, "begin_io"),
    ):
        locks.watch(monkeypatch, owner, name)
    locks.watch(monkeypatch, call_protocol, "finalize", keep_at=2)
    owner = locks.phased("owner", own_recorded_denial)
    monkeypatch.setattr(
        "apps.integrations.call_finalization.own_recorded_denial", owner
    )
    return locks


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
    """R3: connection, link, report, query and client never FOR UPDATE (K1, K6, K7).

    Their mutex modes conflict with no KEY SHARE: a child insert never waits on them.
    """
    return [
        f"R3: {lock.table} FOR UPDATE"
        for lock in locks
        if lock.position in {2, 3, 5, 6} and lock.mode == "UPDATE"
    ]


def _same(held: Lock, lock: Lock) -> bool:
    """Whether `held` may hold a row `lock` takes: the row it names, or rows unknown."""
    rows = {held.row, lock.row}
    return held.table == lock.table and (
        None in rows or STORED in rows or len(rows) == 1
    )


def upgrades(locks: list[Lock]) -> list[str]:
    """No held row is locked again in a stronger mode its hold conflicts with.

    Two sessions holding it would each wait for the other: the client-403 upgrade,
    the receipt's KEY SHARE then FOR UPDATE (:2306 point 4, :2900). Holds are kept
    by row (:3250): a stronger lock on one row never hides another row's upgrade,
    and a lock whose rows are unknown is compared with every hold of its table.
    """
    held: list[Lock] = []
    found = []
    for lock in locks:
        if not lock.position or lock.mode not in STRENGTH:
            continue
        modes = [each.mode for each in held if _same(each, lock)]
        was = max(modes, key=STRENGTH.index, default=lock.mode)
        stronger = STRENGTH.index(lock.mode) > STRENGTH.index(was)
        if lock.wait and stronger and (was, lock.mode) not in RAISED:
            found.append(f"upgrade: {lock.table} {was} to {lock.mode}")
        held.append(lock)
    return found


def recorded(locks: LockRecorder) -> Iterator[Lock]:
    """Every acquisition of every recorded transaction."""
    return (lock for calls in locks.calls.values() for each in calls for lock in each)


def named(locks: Iterable[Lock], *positions: int) -> set[tuple[str, str]]:
    """Each table at `positions`, in each row lock mode a statement named it in."""
    return {
        (lock.table, lock.mode)
        for lock in locks
        if lock.position in positions and lock.mode in STRENGTH and not lock.via
    }


def first(locks: list[Lock]) -> Iterator[tuple[Lock, int, list[Lock]]]:
    """Each row's first acquisition, the top position before it, and what is held.

    The multi-row rule (:2900, :3250): a row the transaction already holds is no
    acquisition, and every other row is, so a second row of a held table is judged
    as the first one is; a lock whose rows are unknown is always one. A second
    save's stored key counts as held when its table is, as D-i-2 read every table.
    A stronger re-lock is the upgrade rule's. An insert's new row is held, not
    acquired: its keys' KEY SHARE are (:2145 condition 4).
    """
    held: list[Lock] = []
    for lock in locks:
        named, stored = lock.row is not None, lock.row == STORED
        if lock.position and not any(
            each.table == lock.table and (stored or (named and each.row == lock.row))
            for each in held
        ):
            if lock.mode != "INSERT":
                acquired = [each.position for each in held if each.mode != "INSERT"]
                yield lock, max(acquired, default=0), held
            held = [*held, lock]


def _receipt_before_keep(lock: Lock, held: list[Lock]) -> bool:
    """:2306 point 3's one pair: a success's receipt takes KEY SHARE on the client (6)
    before keep's consumer rows (5)."""
    return (lock.phase, lock.position) == ("keep", 5) and all(
        each.mode == "INSERT"
        or each.position <= 5
        or (each.position, each.via) == (6, RECEIPT)
        for each in held
    )


def r1(locks: list[Lock]) -> list[str]:
    """R1: never go back. A lock that cannot wait may; R4 judges call rows after 5-6."""
    return [
        f"R1: {lock.table} ({lock.position}) after {top}"
        for lock, top, held in first(locks)
        if lock.wait
        and lock.position < top
        and not (lock.position == 4 and top in {5, 6})
        and not _receipt_before_keep(lock, held)
    ]


def r4(locks: list[Lock]) -> list[str]:
    """R4: after 5-6 a call row is taken without waiting, without exceptions."""
    return [
        f"R4: {lock.table} {lock.mode} after {top}"
        for lock, top, _ in first(locks)
        if lock.wait and lock.position == 4 and top in {5, 6}
    ]


def r5(locks: list[Lock]) -> list[str]:
    """R5: after the budget lock, only budget and reservation rows, and position 11."""
    return [
        f"R5: {lock.table} ({lock.position}) after 240110"
        for lock, _, held in first(locks)
        if lock.wait
        and lock.position < 10
        and any(each.table == "240110" for each in held)
    ]


def owners_with_keep(locks: list[Lock]) -> list[str]:
    """The owner step and `keep` never both act in one finalization (:2306 point 3).

    R1's one exception rests on this: a success's receipt takes KEY SHARE on the
    client (6) before keep's consumer row (5).
    """
    phases = {lock.phase for lock in locks}
    return (
        ["owners and keep in one finalization"] if {"owner", "keep"} <= phases else []
    )


def conform(locks: list[Lock]) -> list[str]:
    """Every protocol transaction's rules: R1, R3, R4, R5 and no upgrade."""
    return [*r1(locks), *r3(locks), *r4(locks), *r5(locks), *upgrades(locks)]


def judge(locks: list[Lock], controls: int = 3) -> list[str]:
    """A finalization's: R2 and owners vs keep, with every transaction's rules."""
    return [*r2(locks, controls), *conform(locks), *owners_with_keep(locks)]


def faults(locks: LockRecorder) -> dict[str, list[str]]:
    """Each recorded transaction's faults by entry point and call; none is {}."""
    found = {
        f"{name}[{index}]": judge(each) if name == "finalize" else conform(each)
        for name, calls in locks.calls.items()
        for index, each in enumerate(calls)
    }
    return {where: each for where, each in found.items() if each}
