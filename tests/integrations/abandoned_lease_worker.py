"""A separate test worker dies after the recovery UPDATE and before commit."""

import json
import os
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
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


def terminal_facts(call: UUID) -> dict[str, object]:
    """What the writing backend holds at its terminal UPDATE, before any commit."""
    from apps.cycles.models import ExceptionInternal  # noqa: PLC0415
    from apps.integrations.budget_models import ProviderReservation  # noqa: PLC0415
    from apps.integrations.call_models import ProviderCall  # noqa: PLC0415
    from apps.integrations.models import IntegrationIssue  # noqa: PLC0415

    row = ProviderCall.objects.get(pk=call)
    slots = ProviderReservation.objects.filter(call_id=call).order_by("attempt_number")
    work = IntegrationIssue.objects.filter(
        client_id=row.client_id, reason="comprovante_nao_emitido"
    )
    cycle = ExceptionInternal.objects.filter(
        client_id=row.client_id, exception__reason_code="comprovante_nao_emitido"
    )
    return {
        "state": row.state,
        "slots": list(slots.values_list("state", flat=True)),
        "work": list(work.values_list("evidence_refs", flat=True)),
        "cycle_work": list(cycle.values_list("evidence_refs", flat=True)),
    }


def crash_worker(database: str, tenant: UUID, call: UUID, report: str) -> None:
    assert database.startswith("test_"), database
    django.setup()
    from apps.integrations.call_protocol import claim  # noqa: PLC0415

    connection.settings_dict["NAME"] = database
    with connection.cursor() as cursor:
        cursor.execute("SET ROLE app_runtime")

    def die() -> Never:
        Path(report).write_text(json.dumps(terminal_facts(call)))
        os._exit(CRASH_AFTER_WRITE)

    with after_recovery_write(die):
        claim(tenant, call)
    message = "worker did not reach the in-transaction recovery UPDATE"
    raise AssertionError(message)
