"""Real snapshots of the disposable database, independent of object storage."""

from __future__ import annotations

from contextlib import contextmanager
from typing import TYPE_CHECKING
from uuid import uuid4

import psycopg
from django.db import connection, connections
from psycopg import sql

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator


def _runtime() -> None:
    with connection.cursor() as cursor:
        cursor.execute("SET ROLE app_runtime")


@contextmanager
def snapshot() -> Iterator[Callable[[], None]]:
    """Clone only the current test database, as its owner."""
    assert not connection.in_atomic_block
    parameters = connection.get_connection_params()
    name = str(parameters["dbname"])
    assert name.startswith("test_"), "Only a test database can be replaced."
    clone = sql.Identifier(f"test_axrm022_snapshot_{uuid4().hex}")
    source = sql.Identifier(name)
    admin_parameters = {**parameters, "dbname": "postgres"}
    connections.close_all()
    with psycopg.connect(**admin_parameters, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE DATABASE {} TEMPLATE {}").format(clone, source))

    def restore() -> None:
        assert not connection.in_atomic_block
        connections.close_all()
        with psycopg.connect(**admin_parameters, autocommit=True) as admin:
            admin.execute(sql.SQL("DROP DATABASE {}").format(source))
            admin.execute(
                sql.SQL("CREATE DATABASE {} TEMPLATE {}").format(source, clone)
            )
        _runtime()

    try:
        _runtime()
        yield restore
    finally:
        with psycopg.connect(**admin_parameters, autocommit=True) as admin:
            admin.execute(sql.SQL("DROP DATABASE {}").format(clone))
