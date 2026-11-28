"""The refused-stage column of a payments consultation round-trips (AXRM-045)."""

import pytest
from django.db import connection
from django.db.migrations.executor import MigrationExecutor

from tests.integrations.test_migration_rollback import _as_migrator

pytestmark = pytest.mark.django_db(transaction=True)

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
