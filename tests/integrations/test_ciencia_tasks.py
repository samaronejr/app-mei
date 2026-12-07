"""The scheduled dispatcher visits only the finite queue of stored Ciência approvals."""

from __future__ import annotations

from copy import copy
from datetime import timedelta
from typing import TYPE_CHECKING, cast
from uuid import UUID

import pytest
from django.db import (
    DEFAULT_DB_ALIAS,
    IntegrityError,
    connection,
    connections,
    transaction,
)

from apps.core.tasks import PlatformTask
from apps.core.tenancy import current_tenant_id, tenant_context
from apps.cycles.effects.build import FISCAL_EFFECTS
from apps.cycles.effects.manifest import ActionKind
from apps.cycles.models import CycleEvent
from apps.delivery.jobs import registered_jobs
from apps.delivery.models import AutomationPause
from apps.integrations import call_dispatch
from apps.integrations.call_models import CallState, ProviderCall
from apps.integrations.focus import ciencia_binding, tasks
from config.celery import app
from tests.fakes.focus import FakeFocus
from tests.fakes.provider import Reply
from tests.integrations.capture_fixtures import START, key
from tests.integrations.ciencia_fixtures import (
    accepted,
    ciencia_world,
    install_ciencia,
    provider_state,
    register_ciencia,
)
from tests.obligations import ingest_fixtures
from tests.portal.request_fixtures import portal_setup

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from pytest_django.fixtures import SettingsWrapper

    from tests.integrations.ciencia_fixtures import CienciaWorld

pytestmark = pytest.mark.django_db(transaction=True)
TASK_NAME = "apps.integrations.focus.tasks.dispatch_ciencia"


def dispatcher() -> Callable[[], int]:
    """Collect on the true parent and report the absent entry at call time."""
    entry = vars(tasks).get("dispatch_ciencia")
    assert callable(entry), "AXRM-022 22-12a needs the fresh Ciencia dispatcher"
    return cast("Callable[[], int]", entry)


@pytest.fixture
def world(
    settings: SettingsWrapper, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> CienciaWorld:
    register_ciencia(monkeypatch)
    install_ciencia(monkeypatch)
    monkeypatch.setattr(call_dispatch, "_ISSUED", {})
    return ciencia_world(settings, tmp_path, monkeypatch, received=2)


@pytest.fixture
def another_world(
    settings: SettingsWrapper,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    world: CienciaWorld,
) -> CienciaWorld:
    """The ordinary fixtures use one fixed slug; give the other firm its own."""
    with monkeypatch.context() as names:
        names.setattr(
            ingest_fixtures, "portal_setup", lambda _: portal_setup("sweep-second")
        )
        other = ciencia_world(settings, tmp_path, monkeypatch, received=1)
    assert other.tenant_id != world.tenant_id
    return other


def test_startup_registers_the_exact_ciencia_effect() -> None:
    assert FISCAL_EFFECTS.get(ActionKind.FISCAL_MANIFESTATION) is ciencia_binding


def test_dispatch_entry_is_the_bound_platform_task() -> None:
    task = app.tasks.get(TASK_NAME)
    assert isinstance(task, PlatformTask)
    assert task.run == getattr(tasks.dispatch_ciencia, "run", None)
    assert getattr(task.run, "__self__", None) is task


def test_beat_schedules_the_dispatcher_once_every_minute(
    settings: SettingsWrapper,
) -> None:
    assert [
        (name, entry["schedule"])
        for name, entry in settings.CELERY_BEAT_SCHEDULE.items()
        if entry["task"] == TASK_NAME
    ] == [("dispatch-ciencia", 60.0)]


def test_jobs_names_the_registered_ciencia_sweep() -> None:
    assert [
        job.label for job in registered_jobs() if job.name == "dispatch-ciencia"
    ] == ["Registro de Ciência em lotes aprovados"]


def test_scheduled_dispatch_runs_only_the_frozen_finite_queue(
    world: CienciaWorld, settings: SettingsWrapper
) -> None:
    run = dispatcher()
    world.documents = world.documents[:1]
    world.queued()
    (before,) = world.calls()
    world.ingest_summary(index=4, version=104)
    with FakeFocus((accepted(), provider_state())) as fake:
        settings.FOCUS_FAKE_ORIGIN = fake.origin
        assert run() == 1
        assert run() == 0
    assert [(r.method, r.path.split("?")[0]) for r in fake.requests] == [
        ("POST", f"/v2/nfes_recebidas/{key(1)}/manifesto"),
        ("GET", f"/v2/nfes_recebidas/{key(1)}"),
    ]
    (after,) = world.calls()
    assert (after.pk, after.state, after.attempts) == (before.pk, CallState.SUCCESS, 1)
    with tenant_context(world.tenant_id):
        assert CycleEvent.objects.filter(type="ciencia_registrada").count() == 1


def test_scheduled_uncertain_write_is_reconciled_without_another_post(
    world: CienciaWorld, settings: SettingsWrapper
) -> None:
    run = dispatcher()
    world.documents = world.documents[:1]
    world.queued()
    with FakeFocus((Reply(reset=True), provider_state())) as fake:
        settings.FOCUS_FAKE_ORIGIN = fake.origin
        assert run() == 1
        (write,) = world.calls()
        assert (write.state, write.attempts) == (CallState.UNCERTAIN, 1)

        # Recovered history can retain the record after losing the old approval.
        peer = connections.create_connection(DEFAULT_DB_ALIAS)
        try:
            peer.set_autocommit(False)
            with peer.cursor() as cursor:
                cursor.execute("SET LOCAL ROLE app_runtime")
                cursor.execute(
                    "SELECT set_config('app.tenant_id', %s, true)",
                    [str(world.tenant_id)],
                )
                cursor.execute(
                    "UPDATE integrations_providercall"
                    " SET proposal_id = NULL, fiscal_revision_id = NULL WHERE id = %s",
                    [write.pk],
                )
                assert cursor.rowcount == 1
            peer.commit()
        finally:
            peer.close()
        assert run() == 1, "record-backed uncertainty needs its own exact GET"
        (recovered,) = world.calls()
        (read,) = world.calls(operation="FC-CIE-R")
        assert (recovered.pk, recovered.state, recovered.attempts) == (
            write.pk,
            CallState.RECONCILED,
            1,
        )
        assert (read.state, read.proposal_id, read.fiscal_revision_id) == (
            CallState.SUCCESS,
            None,
            None,
        )
        assert run() == 0
        with tenant_context(world.tenant_id):
            ProviderCall.objects.filter(pk=write.pk).update(state=CallState.UNCERTAIN)
        assert run() == 0, "already verified history must not be visited"
    assert [(request.method, request.path) for request in fake.requests] == [
        ("POST", f"/v2/nfes_recebidas/{key(1)}/manifesto"),
        (
            "GET",
            f"/v2/nfes_recebidas/{key(1)}?cnpj={world.graph.client.cnpj}&completa=1",
        ),
    ]


@pytest.mark.parametrize("switch", ["PROVIDERS_PAUSED", "FOCUS_PAUSED"])
def test_scheduled_queue_obeys_closed_provider_switches(
    world: CienciaWorld,
    settings: SettingsWrapper,
    monkeypatch: pytest.MonkeyPatch,
    switch: str,
) -> None:
    run = dispatcher()
    world.queued()
    called: list[UUID] = []
    monkeypatch.setattr(tasks, "process_registration", lambda _, pk: called.append(pk))
    setattr(settings, switch, True)
    with FakeFocus(()) as fake:
        settings.FOCUS_FAKE_ORIGIN = fake.origin
        assert run() == 0
    assert (called, fake.requests) == ([], [])
    assert all(call.state == CallState.QUEUED for call in world.calls())


@pytest.mark.parametrize("gate", ["inactive", "feature", "tenant-pause"])
def test_a_closed_firm_does_not_hold_another_firms_queue(
    world: CienciaWorld,
    another_world: CienciaWorld,
    monkeypatch: pytest.MonkeyPatch,
    gate: str,
) -> None:
    run = dispatcher()
    world.queued()
    another_world.queued()
    tenant = world.graph.tenant
    if gate == "inactive":
        tenant.is_active = False
        tenant.save(update_fields=["is_active"])
    elif gate == "feature":
        tenant.features.remove("document_capture")
        tenant.save(update_fields=["features"])
    else:
        with tenant_context(tenant.pk):
            AutomationPause.objects.create(tenant=tenant, paused=True)

    enumerate_firms = PlatformTask.tenant_ids

    def closed_first(*, include_inactive: bool = False) -> list[UUID]:
        return sorted(
            enumerate_firms(include_inactive=include_inactive),
            key=lambda pk: pk != tenant.pk,
        )

    visited: list[tuple[UUID, UUID]] = []
    monkeypatch.setattr(PlatformTask, "tenant_ids", closed_first)
    monkeypatch.setattr(
        tasks, "process_registration", lambda firm, pk: visited.append((firm, pk))
    )
    assert run() == 1
    assert visited == [(another_world.tenant_id, another_world.calls()[0].pk)]
    assert all(
        (row.state, row.attempts) == (CallState.QUEUED, 0) for row in world.calls()
    )


def test_dispatch_refuses_an_enclosing_transaction_even_when_paused(
    settings: SettingsWrapper,
) -> None:
    run = dispatcher()
    settings.PROVIDERS_PAUSED = True
    refused = None
    with transaction.atomic():
        try:
            run()
        except RuntimeError as error:
            refused = str(error)
    assert refused == "External I/O is forbidden inside a database transaction."


def _candidate(original: ProviderCall, identity: int) -> ProviderCall:
    row = copy(original)
    row.pk = UUID(int=identity)
    row.request_key = f"{identity:064x}"
    return row


def test_dispatch_caps_each_tenants_snapshot_in_creation_and_key_order(
    world: CienciaWorld, another_world: CienciaWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = dispatcher()
    world.documents = world.documents[:1]
    world.queued()
    another_world.queued()
    (original,) = world.calls()
    (other,) = another_world.calls()
    # Insert the tie in reverse PK order. Its lowest PK was created after the
    # original and the highest PK predates the original.
    tied = [_candidate(original, i) for i in range(101, 0, -1)]
    oldest, *tie = tied
    oldest.created_at = START - timedelta(seconds=1)
    for row in tie:
        row.created_at = START + timedelta(seconds=1)
    with tenant_context(world.tenant_id):
        ProviderCall.objects.bulk_create(tied)

    visits: dict[UUID, list[UUID]] = {}
    scopes: set[tuple[bool, UUID | None]] = set()

    def visit(tenant_id: UUID, pk: UUID) -> None:
        scopes.add((connection.in_atomic_block, current_tenant_id.get()))
        visits.setdefault(tenant_id, []).append(pk)

    monkeypatch.setattr(tasks, "process_registration", visit)
    assert run() == 101
    assert scopes == {(False, None)}
    assert visits == {
        world.tenant_id: [
            oldest.pk,
            original.pk,
            *(row.pk for row in reversed(tie[2:])),
        ],
        another_world.tenant_id: [other.pk],
    }


def test_sweep_visits_eligible_write_states_but_not_reads_or_other_states(
    world: CienciaWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = dispatcher()
    world.documents = world.documents[:1]
    world.queued()
    (queued,) = world.calls()
    other_states = [
        _candidate(queued, index) for index in range(1, len(CallState.values) + 1)
    ]
    for row, state in zip(other_states, CallState.values, strict=True):
        row.state = state
    for row in other_states:
        if row.state in {CallState.QUEUED, CallState.RESERVED}:
            row.operation, row.operation_class = "FC-CIE-R", "read"
    with tenant_context(world.tenant_id):
        ProviderCall.objects.bulk_create(other_states)
    visited: list[UUID] = []
    monkeypatch.setattr(tasks, "process_registration", lambda _, pk: visited.append(pk))
    eligible = {
        queued.pk,
        *(
            row.pk
            for row in other_states
            if row.state in {CallState.CLAIMED, CallState.STARTED, CallState.SUCCESS}
        ),
    }
    assert (run(), set(visited)) == (len(eligible), eligible)


@pytest.mark.parametrize("missing", ["proposal", "revision"])
def test_a_second_session_cannot_publish_half_a_fiscal_pair(
    world: CienciaWorld, missing: str
) -> None:
    world.documents = world.documents[:1]
    world.queued()
    (original,) = world.calls()
    edit = (
        "UPDATE integrations_providercall SET proposal_id = NULL WHERE id = %s"
        if missing == "proposal"
        else "UPDATE integrations_providercall SET fiscal_revision_id = NULL"
        " WHERE id = %s"
    )
    peer = connections.create_connection(DEFAULT_DB_ALIAS)
    try:
        peer.set_autocommit(False)
        with peer.cursor() as cursor:
            cursor.execute("SET LOCAL ROLE app_runtime")
            cursor.execute(
                "SELECT set_config('app.tenant_id', %s, true)", [str(world.tenant_id)]
            )
            cursor.execute("SET CONSTRAINTS ALL DEFERRED")
            with pytest.raises(IntegrityError) as refused:
                cursor.execute(edit, [original.pk])
        peer.rollback()
    finally:
        peer.close()
    cause = refused.value.__cause__
    assert getattr(cause, "sqlstate", None) == "23514"
    assert (
        getattr(getattr(cause, "diag", None), "constraint_name", None)
        == "providercall_ciencia_exact_refs"
    )
    (after,) = world.calls()
    assert (after.proposal_id, after.fiscal_revision_id) == (
        original.proposal_id,
        original.fiscal_revision_id,
    )


@pytest.mark.parametrize(
    "state",
    [
        CallState.QUEUED,
        CallState.RESERVED,
        CallState.CLAIMED,
        CallState.STARTED,
        CallState.SUCCESS,
        CallState.UNCERTAIN,
    ],
)
def test_dispatch_ignores_accounting_rows_without_exact_fiscal_referents(
    world: CienciaWorld, settings: SettingsWrapper, state: str
) -> None:
    run = dispatcher()
    world.documents = world.documents[:1]
    world.queued()
    (call,) = world.calls()
    with tenant_context(world.tenant_id):
        ProviderCall.objects.filter(pk=call.pk).update(
            proposal=None, fiscal_revision=None, state=state
        )
    with FakeFocus(()) as fake:
        settings.FOCUS_FAKE_ORIGIN = fake.origin
        assert run() == 0
    assert fake.requests == []
    (after,) = world.calls()
    assert (after.pk, after.state, after.attempts) == (call.pk, state, 0)
