"""The refused-stage column of a payments consultation round-trips (AXRM-045)."""

from importlib import import_module
from types import SimpleNamespace
from uuid import UUID

import pytest
from django.db import connection, transaction
from django.db.migrations.exceptions import IrreversibleError
from django.db.migrations.executor import MigrationExecutor
from django.db.migrations.recorder import MigrationRecorder

from apps.core.tenancy import tenant_context
from apps.integrations.serpro.models import PaymentQuery
from apps.integrations.serpro.payments_panel import query_detail
from apps.integrations.serpro.work import ADMISSION_REFUSED, CLIENT_ABSENT
from tests.integrations.pagtoweb_support import World, page, world
from tests.integrations.test_migration_rollback import _as_migrator

__all__ = ["world"]
pytestmark = pytest.mark.django_db(transaction=True)
# Terminal refusals recorded before 0013, and their exact c667761 history.
LEGACY = (
    (
        "sem_procuracao",
        CLIENT_ABSENT,
        (
            "A admissão recusou a consulta: a procuração eletrônica do cliente "
            "(00004) não estava em vigor. Nenhuma página foi enviada."
        ),
    ),
    (
        "falha",
        "termo_ausente",
        (
            "A consulta parou: não havia termo de autorização do escritório em "
            "vigor; a procuração do cliente não foi alterada. Nenhuma página foi "
            "enviada."
        ),
    ),
    (
        "falha",
        ADMISSION_REFUSED,
        (
            "A admissão recusou a consulta sem registrar a causa; a procuração do "
            "cliente não foi alterada. Nenhuma página foi enviada."
        ),
    ),
)

BEFORE = ("integrations", "0012_sitfis_issue_reason")
ADDED = ("integrations", "0013_payment_query_refused_stage")


def _columns() -> set[str]:
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_name = 'integrations_paymentquery'"
        )
        return {row[0] for row in cursor.fetchall()}


def test_the_refused_stage_column_round_trips() -> None:
    graph = MigrationExecutor(connection).loader.graph
    # Given the stage's migration, right after the SITFIS issue reason.
    assert ADDED in graph.nodes
    assert graph.node_map[ADDED].parents == {graph.node_map[BEFORE]}
    leaves = graph.leaf_nodes()
    with _as_migrator():
        try:
            # When the column's migration is reversed, then it is gone.
            MigrationExecutor(connection).migrate([BEFORE])
            assert "refused_stage" not in _columns()
            # When it is applied again, then the column is back.
            MigrationExecutor(connection).migrate([ADDED])
            assert "refused_stage" in _columns()
        finally:
            MigrationExecutor(connection).migrate(leaves)


def _graph_has_0013() -> None:
    graph = MigrationExecutor(connection).loader.graph
    assert ADDED in graph.nodes


def _rows(world: World, ids: list[UUID]) -> list[tuple[object, ...]]:
    with tenant_context(world.termo.tenant.pk):
        rows = PaymentQuery._base_manager.filter(pk__in=ids).order_by("request_key")
        return [
            (
                row.pk,
                row.state,
                row.failure_code,
                row.version,
                getattr(row, "refused_stage", None),
                getattr(row, "refused_retry", None),
                query_detail(row, []),
            )
            for row in rows
        ]


def test_existing_refusals_keep_their_identity_and_wording(world: World) -> None:
    # Given three terminal refusals recorded through the 0012 historical model.
    _graph_has_0013()
    world.script(page([]))
    seed = world.consult()
    with _as_migrator():
        MigrationExecutor(connection).migrate([BEFORE])
        legacy = (
            MigrationExecutor(connection)
            .loader.project_state([BEFORE])
            .apps.get_model("integrations", "PaymentQuery")
        )
        ids = [
            legacy._base_manager.create(
                tenant_id=seed.tenant_id,
                client_id=seed.client_id,
                link_id=seed.link_id,
                request_key=f"legado-{n}",
                range_start=seed.range_start,
                range_end=seed.range_end,
                environment=seed.environment,
                state=state,
                failure_code=code,
            ).pk
            for n, (state, code, _text) in enumerate(LEGACY)
        ]
        # When 0013 is applied, reversed, and applied again.
        MigrationExecutor(connection).migrate([ADDED])
        upgraded = _rows(world, ids)
        MigrationExecutor(connection).migrate([BEFORE])
        assert legacy._base_manager.filter(pk__in=ids).count() == len(LEGACY)
        MigrationExecutor(connection).migrate([ADDED])
        reapplied = _rows(world, ids)
    # Then each keeps its id, outcome and version, no stage, and its exact wording.
    expected = [
        (pk, state, code, 1, "", False, text)
        for pk, (state, code, text) in zip(ids, LEGACY, strict=True)
    ]
    assert upgraded == expected
    assert reapplied == expected


def test_the_reverse_refuses_while_a_stage_is_recorded(world: World) -> None:
    # Given a consultation recording the stage its refusal happened at.
    _graph_has_0013()
    world.script(page([]))
    query = world.consult()
    with tenant_context(world.termo.tenant.pk):
        PaymentQuery._base_manager.filter(pk=query.pk).update(refused_stage="claim")
    refusals: list[str] = []
    with _as_migrator():
        try:
            MigrationExecutor(connection).migrate([BEFORE])
        except IrreversibleError as error:
            refusals.append(str(error))
        # Then 0013 refuses before dropping the column: the stage is evidence.
        assert len(refusals) == 1
        assert "forward repair" in refusals[0]
        assert "refused_stage" in _columns()
        assert ADDED in MigrationRecorder(connection).applied_migrations()
    with tenant_context(world.termo.tenant.pk):
        stored = PaymentQuery._base_manager.values_list("refused_stage", flat=True)
        assert list(stored.filter(pk=query.pk)) == ["claim"]


def test_the_reverse_guard_blocks_writes_before_it_reads_every_firm() -> None:
    # Given 0013's reverse guard, run as the migration runs it: in one transaction.
    _graph_has_0013()
    module = import_module(
        "apps.integrations.migrations.0013_payment_query_refused_stage"
    )
    guard = getattr(module, "refuse_reverse_with_stages", None)
    assert callable(guard)
    with _as_migrator(), transaction.atomic():
        guard(None, SimpleNamespace(connection=connection))
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT l.mode FROM pg_locks l JOIN pg_class c ON c.oid = l.relation "
                "WHERE c.relname = 'integrations_paymentquery' "
                "AND l.pid = pg_backend_pid() AND l.granted"
            )
            modes = {row[0] for row in cursor.fetchall()}
    # Then it holds a lock that every write conflicts with until the drop commits.
    assert modes & {
        "ShareLock",
        "ShareRowExclusiveLock",
        "ExclusiveLock",
        "AccessExclusiveLock",
    }
