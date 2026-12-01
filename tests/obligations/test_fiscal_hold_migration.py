"""The real 0030 reverse against independent sessions on a disposable database.

Ruling R6: the reverse takes ACCESS EXCLUSIVE NOWAIT on the case and member tables
before its first emptiness read; busy and populated are distinct refusals.
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from typing import TYPE_CHECKING
from uuid import uuid4

import psycopg
import pytest
from django.db import DatabaseError, OperationalError, connection
from django.db.migrations.exceptions import IrreversibleError
from django.db.migrations.executor import MigrationExecutor
from django.db.migrations.recorder import MigrationRecorder
from psycopg import sql

from tests.integrations.test_migration_rollback import _as_migrator
from tests.obligations.fiscal_fixtures import nfe
from tests.obligations.test_fiscal_authorization_evidence import prepare, register
from tests.obligations.test_fiscal_documents import document, setup

if TYPE_CHECKING:
    from collections.abc import Callable

    from psycopg.rows import TupleRow

    from tests.portal.request_fixtures import PortalSetup

__all__ = ["setup"]

pytestmark = pytest.mark.django_db(transaction=True)
BEFORE = ("obligations", "0029_fiscal_register")
HOLD = ("obligations", "0030_fiscal_authorization_hold")
CASE_TABLE = "obligations_fiscalauthorizationhold"
MEMBER_TABLE = "obligations_fiscalholdmember"
# Django's `exists()` on the case table: the reverse's first emptiness read.
EMPTINESS_READ = 'SELECT %s AS "a" FROM "obligations_fiscalauthorizationhold"'


def _reverse() -> BaseException | None:
    try:
        MigrationExecutor(connection).migrate([BEFORE])
    except (IrreversibleError, DatabaseError) as error:
        return error
    return None


def _applied() -> bool:
    return HOLD in MigrationRecorder(connection).applied_migrations()


def _first_case_columns(writer: psycopg.Connection[TupleRow]) -> tuple[str, ...]:
    with writer.cursor() as cursor:
        cursor.execute(
            sql.SQL("SELECT * FROM {} LIMIT 0").format(sql.Identifier(CASE_TABLE))
        )
        assert cursor.description is not None
        return tuple(column.name for column in cursor.description)


@pytest.mark.parametrize("commit", [True, False], ids=["commit", "rollback"])
def test_a_first_uncommitted_case_makes_the_reverse_busy_before_any_read(
    setup: PortalSetup, commit: bool
) -> None:
    held = prepare(setup, nfe())
    register(setup, held)
    fiscal = document(setup)
    assert connection.settings_dict["NAME"].startswith("test_")
    assert _applied(), "0030 is absent"
    uid = uuid4()
    graph = setup.graph
    values: dict[str, object] = {
        "id": uid,
        "tenant_id": graph.tenant.pk,
        "client_id": graph.client.pk,
        "revision_id": fiscal.current_revision_id,
        "offered_on": date(2026, 9, 16),
        "resolution": "",
        "version": 1,
        "created_at": datetime.now(UTC),
    }
    with (
        _as_migrator(),
        psycopg.connect(**connection.get_connection_params()) as writer,
    ):
        with connection.cursor() as cursor:
            # A guard against hanging forever if the fence ever waited.
            cursor.execute("SET lock_timeout TO '1s'")
        try:
            if "document_id" in _first_case_columns(writer):
                # The rejected design bound its first original on the case row.
                values["document_id"] = held.original.pk
            # A real insert in another session already holds the conflicting lock;
            # no scheduling race or timeout is the witness.
            writer.execute(
                sql.SQL("INSERT INTO {} ({}) VALUES ({})").format(
                    sql.Identifier(CASE_TABLE),
                    sql.SQL(",").join(map(sql.Identifier, values)),
                    sql.SQL(",").join(sql.Placeholder() for _ in values),
                ),
                tuple(values.values()),
            )
            statements: list[str] = []

            def trace(
                execute: Callable[..., object],
                statement: str,
                params: object,
                many: bool,
                context: object,
            ) -> object:
                statements.append(statement)
                return execute(statement, params, many, context)

            with connection.execute_wrapper(trace):
                busy = _reverse()
            if commit:
                writer.commit()
            else:
                writer.rollback()
            assert isinstance(busy, IrreversibleError), busy
            assert "quiesce and retry" in str(busy)
            assert any("NOWAIT" in statement.upper() for statement in statements)
            assert not any(EMPTINESS_READ in statement for statement in statements)
            assert _applied()
            if commit:
                with writer.cursor() as reader:
                    reader.execute(
                        sql.SQL("SELECT id FROM {} WHERE id = %s").format(
                            sql.Identifier(CASE_TABLE)
                        ),
                        (uid,),
                    )
                    assert reader.fetchone() == (uid,)
                # End that read: an open reader also holds a conflicting lock.
                writer.rollback()
                populated = _reverse()
                assert isinstance(populated, IrreversibleError), populated
                assert "forward repair" in str(populated)
                assert _applied()
            else:
                assert _reverse() is None
                assert not _applied()
        finally:
            with connection.cursor() as cursor:
                cursor.execute("RESET lock_timeout")
    assert _applied()


def test_only_a_refused_fence_lock_is_reported_as_busy() -> None:
    assert _applied(), "0030 is absent"

    def cancel_the_fence(
        execute: Callable[..., object],
        statement: str,
        params: object,
        many: bool,
        context: object,
    ) -> object:
        if "NOWAIT" in statement.upper():
            reason = "synthetic cancellation"
            try:
                raise psycopg.errors.QueryCanceled(reason)
            except psycopg.Error as cause:
                raise OperationalError(str(cause)) from cause
        return execute(statement, params, many, context)

    with _as_migrator(), connection.execute_wrapper(cancel_the_fence):
        failure = _reverse()
        assert _applied()
    assert isinstance(failure, OperationalError), failure
    assert not isinstance(failure, IrreversibleError)


def test_the_empty_fence_admits_no_first_writer_on_either_table() -> None:
    assert connection.settings_dict["NAME"].startswith("test_")
    assert _applied(), "0030 is absent"
    observed: dict[str, str | None] = {}
    with (
        _as_migrator(),
        psycopg.connect(**connection.get_connection_params()) as writer,
    ):

        def attempt_after_the_empty_read(
            execute: Callable[..., object],
            statement: str,
            params: object,
            many: bool,
            context: object,
        ) -> object:
            result = execute(statement, params, many, context)
            if EMPTINESS_READ in statement:
                for table in (CASE_TABLE, MEMBER_TABLE):
                    try:
                        with writer.transaction():
                            writer.execute(
                                sql.SQL(
                                    "LOCK TABLE {} IN ROW EXCLUSIVE MODE NOWAIT"
                                ).format(sql.Identifier(table))
                            )
                    except psycopg.Error as error:
                        observed[table] = error.sqlstate
                    else:
                        observed[table] = None
            return result

        with connection.execute_wrapper(attempt_after_the_empty_read):
            assert _reverse() is None
        assert not _applied()
    assert observed == {CASE_TABLE: "55P03", MEMBER_TABLE: "55P03"}
    assert _applied()
