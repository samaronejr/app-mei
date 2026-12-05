"""A separate test worker dies after the recovery UPDATE and before commit."""

import os
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Never
from uuid import UUID

import django
from django.db import connection

CRASH_AFTER_WRITE = 23


@contextmanager
def after_recovery_write(stop: Callable[[], Never]) -> Iterator[None]:
    def execute_and_stop(
        execute: Callable[..., object],
        sql: str,
        params: object,
        many: bool,
        context: object,
    ) -> object:
        result = execute(sql, params, many, context)
        if sql.startswith('UPDATE "integrations_providercall" SET '):
            assert connection.in_atomic_block
            stop()
        return result

    with connection.execute_wrapper(execute_and_stop):
        yield


def _die() -> Never:
    os._exit(CRASH_AFTER_WRITE)


def crash_worker(database: str, tenant: UUID, call: UUID) -> None:
    assert database.startswith("test_"), database
    django.setup()
    from apps.integrations.call_protocol import claim  # noqa: PLC0415

    connection.settings_dict["NAME"] = database
    with connection.cursor() as cursor:
        cursor.execute("SET ROLE app_runtime")
    with after_recovery_write(_die):
        claim(tenant, call)
    message = "worker did not reach the in-transaction recovery UPDATE"
    raise AssertionError(message)
