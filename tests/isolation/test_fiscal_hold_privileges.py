"""The review tables have one privilege policy in all three places that set it.

Migration 0030, the reapplied bootstrap (ops/sql/roles.sql) and the test roles
(tests/conftest.py) must agree: SELECT and INSERT on the case and member tables,
plus UPDATE of a case's resolution and version only. No DELETE, no TRUNCATE and no
rebinding UPDATE anywhere.
"""

import re
from importlib import import_module
from importlib.util import find_spec
from pathlib import Path

import pytest

from tests import conftest

ROOT = Path(__file__).resolve().parents[2]
CASE = "obligations_fiscalauthorizationhold"
MEMBER = "obligations_fiscalholdmember"
MIGRATION = "apps.obligations.migrations.0030_fiscal_authorization_hold"
UPDATABLE = {CASE: ("resolution", "version"), MEMBER: ()}
TABLES = pytest.mark.parametrize("table", [CASE, MEMBER], ids=["case", "member"])


def _grants(sql: str, table: str) -> tuple[set[str], tuple[str, ...]]:
    whole = {
        privilege.strip()
        for match in re.findall(rf"GRANT ([A-Z, ]+) ON {table}\b", sql)
        for privilege in match.split(",")
    }
    columns = re.findall(rf"GRANT UPDATE \(([a-z_, ]+)\) ON {table}\b", sql)
    assert len(columns) <= 1, columns
    updatable = tuple(
        column.strip() for found in columns for column in found.split(",")
    )
    return whole, updatable


@TABLES
def test_migration_0030_grants_exactly_the_append_only_policy(table: str) -> None:
    assert find_spec(MIGRATION) is not None, "obligations 0030 holds the policy"
    module = import_module(MIGRATION)
    sql = " ".join(
        str(operation.sql)
        for operation in module.Migration.operations
        if type(operation).__name__ == "RunSQL"
    )
    assert f"REVOKE ALL ON {table} FROM app_runtime" in sql
    assert _grants(sql, table) == ({"SELECT", "INSERT"}, UPDATABLE[table])


@TABLES
def test_the_bootstrap_reapplies_the_same_policy(table: str) -> None:
    sql = (ROOT / "ops/sql/roles.sql").read_text()
    loop = re.search(r"FOREACH receipt_table IN ARRAY ARRAY\[(.*?)\]", sql, re.DOTALL)
    assert loop is not None
    assert f"'{table}'" in loop.group(1)
    assert "GRANT SELECT, INSERT ON %I TO app_runtime" in sql
    assert _grants(sql, table)[1] == UPDATABLE[table]


@TABLES
def test_the_test_roles_apply_the_same_policy(table: str) -> None:
    assert table in conftest.APPEND_ONLY_TABLES
    assert table not in conftest.NO_DELETE_TABLES
    assert conftest.APPEND_ONLY_COLUMN_UPDATE.get(table, ()) == UPDATABLE[table]
