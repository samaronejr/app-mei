"""45-lock-order-helper W1: the recorder's parent order is PostgreSQL's (AXRM-045).

PostgreSQL 16 fires a child's foreign-key check triggers in the byte order of their
names, `RI_ConstraintTrigger_c_<oid>`. An insert takes KEY SHARE on its parents in
the order of its keys' INSERT checks, a re-checking update in the order of their
UPDATE checks (review :1199-1225). `parents()` returned them as the catalog scan
did, so one execution could record two orders: L1 and L2 are red on that. K1 shows
the server's order without the helper, K2 the keys read, K3 a child of one parent.

What the helper commit conforms to, fixed here (:1247-1249):

- One catalog read serves both orders. It is made when `parents()` is called,
  through `lock_order_support.connection`'s cursor and that cursor's `fetchall`.
  Its rows are `(child, parent, columns, id column, INSERT check name, UPDATE check
  name)`.
- `parents()` returns each child's parents in the INSERT-check order;
  `update_parents()`, the added accessor, takes no argument and returns the same
  shape in the UPDATE-check order. Each is ordered after the fetch.
- What the helper keeps between calls, it keeps in a `functools.cache` of one of
  its own functions.
"""

from __future__ import annotations

import re
import threading
from collections import Counter
from contextlib import contextmanager
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, Final

import pytest
from django.db import OperationalError, connection, connections, transaction
from psycopg.errors import LockNotAvailable

from apps.clients.models import ClientCompany, Engagement
from apps.core.tenancy import tenant_context
from apps.cycles.models import CycleEvent, InternalNote, ServiceCycle
from apps.cycles.services.cycle import emit
from tests.cycles.cycle_fixtures import PERIOD, CycleSetup, cycle_setup
from tests.integrations import lock_order_support
from tests.integrations.lock_order_support import WAIT, Lock, LockRecorder, conform

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
    from uuid import UUID

Row = tuple[Any, ...]
Key = tuple[str, tuple[str, ...], str | None]
Order = dict[str, list[Key]]
Trace = list[tuple[str, str, str]]
ACCESSOR: Final = "update_parents"
INSERTS: Final = "RI_FKey_check_ins"
UPDATES: Final = "RI_FKey_check_upd"
# Every immediate foreign key, read without the helper: child, parent, the child's
# columns, and the one that names the parent's id.
KEYS: Final = (
    "SELECT c.conrelid::regclass::text, c.confrelid::regclass::text,"
    " ARRAY(SELECT a.attname::text FROM pg_attribute a"
    " WHERE a.attrelid = c.conrelid AND a.attnum = ANY (c.conkey)),"
    " (SELECT a.attname::text FROM generate_subscripts(c.conkey, 1) AS i"
    " JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = c.conkey[i]"
    " JOIN pg_attribute f ON f.attrelid = c.confrelid AND f.attnum = c.confkey[i]"
    " WHERE f.attname = 'id'){more}"
    " FROM pg_constraint c{joined} WHERE c.contype = 'f' AND c.condeferred IS FALSE"
)
# Each key twice, with its INSERT and its UPDATE check trigger's function and name.
CHECKS: Final = KEYS.format(
    more=", p.proname::text, t.tgname::text",
    joined=(
        " JOIN pg_trigger t ON t.tgconstraint = c.oid AND t.tgrelid = c.conrelid"
        " JOIN pg_proc p ON p.oid = t.tgfoid"
        f" AND p.proname IN ('{INSERTS}', '{UPDATES}')"
    ),
)
CLIENT: Final = ClientCompany._meta.db_table
CYCLE: Final = ServiceCycle._meta.db_table
EVENT: Final = CycleEvent._meta.db_table
NOTE: Final = InternalNote._meta.db_table
TIMEOUT: Final = "canceling statement due to lock timeout"
WAITED: Final = re.compile(r'while locking tuple \(\d+,\d+\) in relation "(\w+)"')
CLIENT_KEY: Final[Key] = (CLIENT, ("tenant_id", "client_id"), "client_id")
CYCLE_KEY: Final[Key] = (CYCLE, ("tenant_id", "client_id", "cycle_id"), "cycle_id")


def _rows(client: tuple[int, int], cycle: tuple[int, int]) -> list[Row]:
    """A note's two keys as the head's catalog read returns them, with these OIDs."""
    return [
        (
            NOTE,
            parent,
            list(columns),
            row,
            *(f"RI_ConstraintTrigger_c_{oid}" for oid in oids),
        )
        for (parent, columns, row), oids in ((CLIENT_KEY, client), (CYCLE_KEY, cycle))
    ]


# Synthetic catalog rows, with the INSERT-check and the UPDATE-check order of each.
# Names compare as bytes, so 10000 sorts before 9998. The read carries no constraint
# name, so the second case sets the trigger names against what else could order a
# key: its parent's table name and its position (client 6, cycle 7) say client first.
# A pair that straddles a digit boundary gives the two events different orders.
SUBCUTS: Final[dict[str, tuple[list[Row], list[Key], list[Key]]]] = {
    "name-not-number": (
        _rows((9998, 9999), (10000, 10001)),
        [CYCLE_KEY, CLIENT_KEY],
        [CYCLE_KEY, CLIENT_KEY],
    ),
    "name-not-constraint": (
        _rows((20002, 20003), (20000, 20001)),
        [CYCLE_KEY, CLIENT_KEY],
        [CYCLE_KEY, CLIENT_KEY],
    ),
    "insert-not-update": (
        _rows((9999, 10000), (5000, 5001)),
        [CYCLE_KEY, CLIENT_KEY],
        [CLIENT_KEY, CYCLE_KEY],
    ),
}
# An insert and a second save of one note, fed to the recorder and never run.
STATEMENTS: Final = (
    (
        f'INSERT INTO "{NOTE}" ("id", "tenant_id", "client_id", "cycle_id")',
        [1, 2, 3, 4],
    ),
    (f'UPDATE "{NOTE}" SET "body" = %s WHERE "{NOTE}"."id" = %s', ["b", 1]),  # noqa: S608 - fed to the recorder, never run
)


def catalog(sql: str) -> list[Row]:
    with connection.cursor() as cursor:
        cursor.execute(sql)
        return list(cursor.fetchall())


def live() -> dict[str, Order]:
    """Each event's truth: a child's keys in the byte order of its check triggers'
    names, read from the trigger catalog without the helper."""
    found: dict[str, Order] = {INSERTS: {}, UPDATES: {}}
    for child, parent, columns, row, event, _ in sorted(
        catalog(CHECKS), key=lambda each: each[5].encode()
    ):
        found[event].setdefault(child, []).append((parent, tuple(columns), row))
    return found


def several(order: Mapping[str, Sequence[Key]]) -> Order:
    """The children of two or more parents, each key's columns sorted."""
    return {
        child: [(parent, tuple(sorted(columns)), row) for parent, columns, row in keys]
        for child, keys in order.items()
        if len(keys) > 1
    }


def turned(rows: list[Row]) -> list[Row]:
    return rows[::-1]


def given(rows: list[Row]) -> Callable[[list[Row]], list[Row]]:
    """A change that puts `rows` in the place of whatever the catalog returned."""
    return lambda _: rows


def forget() -> None:
    """Empty every cache the helper keeps, whichever of its functions holds the read."""
    for value in vars(lock_order_support).values():
        clear = getattr(value, "cache_clear", None)
        if clear and value.__module__ == lock_order_support.__name__:
            clear()


@contextmanager
def arriving(change: Callable[[list[Row]], list[Row]]) -> Iterator[None]:
    """`parents()` read with the catalog's rows changed as they arrive, kept while open.

    The seam is the helper's own: its module's `connection`, and that cursor's
    `fetchall`. Nothing else is patched, and the cache is emptied before and after.
    """

    @contextmanager
    def cursor() -> Iterator[SimpleNamespace]:
        with connection.cursor() as opened:

            def fetchall() -> list[Row]:
                return change(list(opened.fetchall()))

            yield SimpleNamespace(execute=opened.execute, fetchall=fetchall)

    forget()
    try:
        with pytest.MonkeyPatch.context() as patch:
            seam = SimpleNamespace(cursor=cursor)
            patch.setattr(lock_order_support, "connection", seam)
            lock_order_support.parents()
        yield
    finally:
        forget()


def _cycle(setup: CycleSetup, *, other: bool = False) -> ServiceCycle:
    """A cycle of the setup's client, or of another client of the same firm."""
    client, engagement = setup.client, setup.engagement
    if other:
        client = ClientCompany.objects.create(
            tenant=setup.tenant,
            legal_name="Other synthetic client",
            cnpj="11444777000161",
            status="active",
        )
        engagement = Engagement.objects.create(
            tenant=setup.tenant,
            client=client,
            service_kind="mei_mensal",
            starts_on=PERIOD,
            responsible=setup.actor,
            provenance="staff_entry",
        )
    return ServiceCycle.objects.create(
        tenant=setup.tenant,
        client=client,
        engagement=engagement,
        playbook_id=setup.definition.playbook_id,
        playbook_version_id=setup.definition.pk,
        period_start=PERIOD,
        period_end=PERIOD.replace(day=30),
        owner=setup.actor,
    )


def traced(locks: Iterable[Lock]) -> Trace:
    return [(lock.table, lock.mode, lock.via) for lock in locks]


@pytest.mark.django_db
def test_parents_follow_the_trigger_order_whatever_the_catalog_returns(
    record_property: Callable[[str, object], None],
) -> None:
    # Given each event's truth for every child of two or more immediate parents.
    truth = live()
    inserts, updates = several(truth[INSERTS]), several(truth[UPDATES])
    differing = sorted(child for child in inserts if inserts[child] != updates[child])
    record_property("children_of_several_parents", len(inserts))
    record_property("children_whose_two_orders_differ", len(differing))
    # When the catalog's rows arrive as read, and when they arrive reversed.
    with arriving(list):
        read = several(lock_order_support.parents())
    with arriving(turned):
        back = several(lock_order_support.parents())
    # Then parents() is the INSERT-check order both times (L1's red).
    assert (read, back) == (inserts, inserts)
    assert inserts
    # Head only from here: the accessor exists once the helper orders both events.
    update_parents = getattr(lock_order_support, ACCESSOR)
    with arriving(list):
        read = several(update_parents())
    with arriving(turned):
        back = several(update_parents())
    assert (read, back) == (updates, updates)
    # The accessor reads the same keys as parents() for every child, in any order.
    keys = {c: Counter(found) for c, found in lock_order_support.parents().items()}
    assert {c: Counter(found) for c, found in update_parents().items()} == keys
    # And the read itself names each key's INSERT check, then its UPDATE check.
    seen: list[Row] = []

    def kept(rows: list[Row]) -> list[Row]:
        seen.extend(rows)
        return rows

    with arriving(kept):
        pass
    names = {
        (child, parent, tuple(sorted(columns)), event): name
        for child, parent, columns, _, event, name in catalog(CHECKS)
    }
    assert names
    assert {
        (row[0], row[1], tuple(sorted(row[2])), event): row[at]
        for row in seen
        for at, event in ((4, INSERTS), (5, UPDATES))
    } == names
    # And synthetic rows are ordered by name, not number, not table or position,
    # and each event by its own trigger, whichever way they arrive.
    for case, (rows, first, second) in SUBCUTS.items():
        for arrival in (rows, turned(rows)):
            with arriving(given(arrival)):
                found = lock_order_support.parents()[NOTE], update_parents()[NOTE]
            assert (case, found) == (case, (tuple(first), tuple(second)))


@pytest.mark.django_db
def test_an_insert_records_its_parents_in_the_order_postgres_locks_them(
    record_property: Callable[[str, object], None],
) -> None:
    # Given a cycle, neither it nor its client held, and the live INSERT-check order
    # of a cycle event's parents. Client first is recorded, never asserted (:858).
    setup = cycle_setup("lock-order-insert")
    with tenant_context(setup.tenant.pk):
        cycle = _cycle(setup)
    truth = live()
    order = [parent for parent, _, _ in truth[INSERTS][EVENT]]
    record_property("cycle_event_insert_order", ",".join(order))
    wanted = [
        (EVENT, "INSERT", ""),
        *((parent, "KEY SHARE", EVENT) for parent in order),
    ]

    def insert() -> tuple[Trace, list[str]]:
        locks = LockRecorder()
        with tenant_context(setup.tenant.pk), locks.everything() as taken:
            emit(cycle, setup.actor, "witness.recorded")
        return traced(taken), conform(taken)

    # When a real insert of a cycle event is recorded under each arrival order.
    with arriving(list):
        read, verdict = insert()
    with arriving(turned):
        back, again = insert()
    # Then both traces are the live order's, and the two verdicts agree (L2's red).
    assert (read, back, verdict) == (wanted, wanted, again)
    # Head only from here. A note's insert and second save in one transaction record
    # the INSERT-check order, then the UPDATE-check order.
    both = [
        parent for event in (INSERTS, UPDATES) for parent, _, _ in truth[event][NOTE]
    ]

    def resave() -> list[str]:
        locks = LockRecorder()
        with tenant_context(setup.tenant.pk), locks.everything() as taken:
            note = InternalNote.objects.create(
                tenant=setup.tenant,
                client=setup.client,
                cycle=cycle,
                author=setup.actor,
                body="a",
            )
            note.body = "b"
            note.save()
        return [lock.table for lock in taken if lock.via == NOTE]

    with arriving(list):
        first = resave()
    with arriving(turned):
        second = resave()
    assert (first, second) == (both, both)
    # And where the two orders disagree, the recorder gives each event its own.
    rows, inserts, updates = SUBCUTS["insert-not-update"]
    for arrival in (rows, turned(rows)):
        with arriving(given(arrival)):
            locks = LockRecorder()
            for sql, params in STATEMENTS:
                locks(lambda *_: None, sql, params, many=False, context=None)
        keyed = [lock.table for lock in locks.current if lock.via == NOTE]
        assert keyed == [key[0] for key in (*inserts, *updates)]


class Holder(threading.Thread):
    """A session holding one row FOR UPDATE, which KEY SHARE waits for, until freed."""

    def __init__(self, table: str, row: UUID) -> None:
        super().__init__(daemon=True)
        self.table, self.row, self.locked = table, row, False
        self.held, self.free = threading.Event(), threading.Event()

    def run(self) -> None:
        try:
            with transaction.atomic(), connection.cursor() as cursor:
                cursor.execute(
                    f'SELECT 1 FROM "{self.table}" WHERE id = %s FOR UPDATE',  # noqa: S608 - a model's table name
                    [self.row],
                )
                self.locked = cursor.fetchone() is not None
                self.held.set()
                self.free.wait(WAIT)
        finally:
            self.held.set()
            connections.close_all()


def waited_for(act: Callable[[], object]) -> str:
    """The relation whose row `act` waits to lock, named by the lock timeout it ends in.

    The wait is an event, the server's own error; the timeout only ends it. No such
    error is a HOLD, and the English diagnostic is asserted before it is read.
    """
    ended: BaseException | None = None
    try:
        with transaction.atomic():
            with connection.cursor() as cursor:
                cursor.execute("SET LOCAL lock_timeout = '500ms'")
            act()
    except OperationalError as error:
        ended = error.__cause__
    assert isinstance(ended, LockNotAvailable), "HOLD: no lock wait was signalled"
    assert ended.diag.message_primary == TIMEOUT
    found = WAITED.search(ended.diag.context or "")
    assert found, ended.diag.context
    return found[1]


def blockers(act: Callable[[], object], rows: Mapping[str, UUID]) -> list[str]:
    """Each relation `act` waits at in turn, with every row held in its own session;
    the holder it waited for is freed and joined before the next attempt."""
    holders = {table: Holder(table, row) for table, row in rows.items()}
    seen: list[str] = []
    try:
        for holder in holders.values():
            holder.start()
            assert holder.held.wait(WAIT)
            assert holder.locked
        while (at := waited_for(act)) in holders and at not in seen:
            seen.append(at)
            holders[at].free.set()
            holders[at].join(WAIT)
            if len(seen) == len(holders):
                break
    finally:
        for holder in holders.values():
            holder.free.set()
            holder.join(WAIT)
    return seen


@pytest.mark.django_db(transaction=True)
def test_postgres_checks_an_inserts_parents_in_trigger_name_order(
    record_property: Callable[[str, object], None],
) -> None:
    # Given two clients of one firm, a cycle each, and each event's truth. Where the
    # two orders agree, this cannot tell the events apart (:1217).
    setup = cycle_setup("lock-order-truth")
    with tenant_context(setup.tenant.pk):
        cycle, other = _cycle(setup), _cycle(setup, other=True)
    truth = live()

    def insert() -> None:
        with tenant_context(setup.tenant.pk):
            emit(cycle, setup.actor, "witness.recorded")

    def update() -> None:
        # A row this transaction inserted, moved to parents it does not hold: its
        # own keys' KEY SHARE would let no other session block the re-check.
        with tenant_context(setup.tenant.pk):
            note = InternalNote.objects.create(
                tenant=setup.tenant,
                client=setup.client,
                cycle=cycle,
                author=setup.actor,
                body="a",
            )
            moved = InternalNote.objects.filter(pk=note.pk)
            moved.update(client_id=other.client_id, cycle_id=other.pk)

    arms = ((INSERTS, EVENT, insert, cycle), (UPDATES, NOTE, update, other))
    for event, child, act, held in arms:
        order = [parent for parent, _, _ in truth[event][child]]
        # When two sessions each hold one parent and a third inserts, or updates.
        seen = blockers(act, {CLIENT: held.client_id, CYCLE: held.pk})
        record_property(f"{event}_blockers", ",".join(seen))
        # Then it waits at each parent in the order of that event's trigger names.
        assert (event, seen) == (event, order)
        assert sorted(order) == [CLIENT, CYCLE]


@pytest.mark.django_db
def test_the_helper_reads_the_same_keys_as_before() -> None:
    # Given every immediate key from the catalog; a deferred key is not one.
    keys = Counter(
        (child, parent, tuple(sorted(columns)), row)
        for child, parent, columns, row in catalog(KEYS.format(more="", joined=""))
    )
    # Then the helper reads those keys, each once; their order is not compared.
    read = Counter(
        (child, parent, tuple(sorted(columns)), row)
        for child, found in lock_order_support.parents().items()
        for parent, columns, row in found
    )
    assert read == keys
    assert keys


@pytest.mark.django_db
def test_a_single_parent_insert_records_the_same_trace_in_both_orders() -> None:
    # Given an engagement, whose one immediate parent is its client.
    setup = cycle_setup("lock-order-single")
    child = Engagement._meta.db_table
    wanted = [(child, "INSERT", ""), (CLIENT, "KEY SHARE", child)]

    def insert(kind: str) -> Trace:
        locks = LockRecorder()
        with tenant_context(setup.tenant.pk), locks.everything() as taken:
            Engagement.objects.create(
                tenant=setup.tenant,
                client=setup.client,
                service_kind=kind,
                starts_on=PERIOD,
                provenance="staff_entry",
            )
        return traced(taken)

    # When its insert is recorded under each arrival order.
    with arriving(list):
        read = insert("outro")
    with arriving(turned):
        back = insert("consultoria")
    # Then the two traces are the same one.
    assert [parent for parent, _, _ in live()[INSERTS][child]] == [CLIENT]
    assert (read, back) == (wanted, wanted)
