"""A fiscal proposal (cycles 0027) and a fiscal marker (cycles 0028) can be stored.

AXRM-022 (re-scoped 22-04): cycles 0026 closed both kinds; 22-06a lifted the proposal
check and 22-07a the execution check, each with a populated reverse guard. Every
storage case runs as the runtime role and as the owner; the legacy controls still
insert, and an unknown marker kind is still refused.
"""

from __future__ import annotations

from contextlib import contextmanager
from typing import TYPE_CHECKING

import pytest
from django.core.exceptions import ValidationError
from django.db import IntegrityError, connection
from django.db.migrations.exceptions import IrreversibleError
from django.db.migrations.executor import MigrationExecutor
from django.db.migrations.recorder import MigrationRecorder
from django.test.utils import CaptureQueriesContext

from apps.core.tenancy import tenant_context
from apps.cycles import errors as cycle_errors
from apps.cycles.effects.executors import execute
from apps.cycles.effects.manifest import ActionKind
from apps.cycles.models import ActionProposal, ProposalState
from apps.cycles.publications import ActionExecution
from apps.cycles.services.approvals import approve, cancel, revalidate
from tests.cycles.test_execution_marker_kind import marker
from tests.integrations.ciencia_fixtures import manifestation_kind
from tests.integrations.ciencia_storage_rows import (
    RowShape,
    fiscal_execution,
    fiscal_proposal,
    legacy_proposal,
    storage_world,
    stored_row,
    waiver_inputs,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from pathlib import Path

    from pytest_django.fixtures import SettingsWrapper

    from tests.integrations.ciencia_storage_rows import StorageWorld

pytestmark = pytest.mark.django_db(transaction=True)

CYCLES_0025 = ("cycles", "0025_manifestation_followup")
CYCLES_0026 = ("cycles", "0026_fiscal_kind_closed")
CYCLES_0027 = ("cycles", "0027_fiscal_proposals_open")
CYCLES_0028 = ("cycles", "0028_fiscal_executions_open")
PROPOSAL_CHECK = "actionproposal_fiscal_closed"
EXECUTION_CHECK = "actionexecution_fiscal_closed"
WRITES = ("INSERT", "UPDATE", "DELETE")
ROLES = ["runtime", "owner"]


@pytest.fixture
def world(
    settings: SettingsWrapper, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> StorageWorld:
    return storage_world(settings, tmp_path, monkeypatch)


@contextmanager
def _as(role: str) -> Iterator[None]:
    """The runtime role is the session default; the owner is RESET ROLE."""
    with connection.cursor() as cursor:
        cursor.execute("SELECT current_user")
        assert cursor.fetchone() == ("app_runtime",)
        if role == "owner":
            cursor.execute("RESET ROLE")
    try:
        yield
    finally:
        if role == "owner":
            with connection.cursor() as cursor:
                cursor.execute("SET ROLE app_runtime")


def _insert(role: str, call: Callable[[], object]) -> object:
    with _as(role):
        try:
            return call()
        except IntegrityError as error:
            return error


def _refused_by(outcome: object, constraint: str) -> None:
    assert isinstance(outcome, IntegrityError), outcome
    cause = outcome.__cause__
    assert getattr(cause, "sqlstate", None) == "23514", cause
    assert getattr(getattr(cause, "diag", None), "constraint_name", None) == constraint


def _counts(world: StorageWorld) -> tuple[int, int]:
    with tenant_context(world.tenant_id):
        return ActionProposal.objects.count(), ActionExecution.objects.count()


@pytest.mark.parametrize("role", ROLES)
def test_a_fiscal_proposal_row_is_stored(world: StorageWorld, role: str) -> None:
    """22-06a lifts the proposal check: the row is stored; every reader refuses it."""
    stored = _insert(role, lambda: fiscal_proposal(world))
    assert isinstance(stored, ActionProposal), stored
    with tenant_context(world.tenant_id):
        kept = ActionProposal.objects.get(pk=stored.pk)
    assert kept.action_kind == manifestation_kind()


@pytest.mark.parametrize("role", ROLES)
def test_a_legacy_proposal_row_is_still_stored(world: StorageWorld, role: str) -> None:
    """Control."""
    stored = _insert(
        role, lambda: fiscal_proposal(world, kind=ActionKind.REQUEST_WAIVER)
    )
    assert isinstance(stored, ActionProposal), stored


@pytest.mark.parametrize("role", ROLES)
def test_a_fiscal_execution_marker_is_stored(world: StorageWorld, role: str) -> None:
    """22-07a lifts the execution check: a fiscal marker under another intent."""
    proposal = legacy_proposal(world)
    graph = world.graph
    before = _counts(world)

    def create() -> ActionExecution:
        with tenant_context(world.tenant_id):
            return ActionExecution.objects.create(
                tenant=graph.tenant,
                client=graph.client,
                cycle=proposal.cycle,
                proposal=proposal,
                proposal_revision=proposal.revision,
                digest=proposal.digest,
                business_intent_key="f" * 64,
                action_kind=manifestation_kind(),
                executed_by=graph.staff,
            )

    assert isinstance(_insert(role, create), ActionExecution)
    assert _counts(world) == (before[0], before[1] + 1)


@pytest.mark.parametrize("role", ROLES)
def test_a_fiscal_marker_on_a_legacy_proposal_is_stored(
    world: StorageWorld, role: str
) -> None:
    """Every field exact to the legacy proposal except the fiscal kind.

    Its readers call it a conflict (tests/cycles/test_execution_marker_kind.py).
    """
    proposal = legacy_proposal(world)
    graph = world.graph
    before = _counts(world)

    def create() -> ActionExecution:
        with tenant_context(world.tenant_id):
            return ActionExecution.objects.create(
                tenant=graph.tenant,
                client=graph.client,
                cycle=proposal.cycle,
                proposal=proposal,
                proposal_revision=proposal.revision,
                digest=proposal.digest,
                business_intent_key=proposal.business_intent_key,
                action_kind=manifestation_kind(),
                executed_by=graph.staff,
            )

    assert isinstance(_insert(role, create), ActionExecution)
    assert _counts(world) == (before[0], before[1] + 1)


@pytest.mark.parametrize("role", ROLES)
def test_a_stored_fiscal_proposal_takes_its_own_exact_fiscal_marker(
    world: StorageWorld, role: str
) -> None:
    """The row's own exact marker, as the executor writes it."""
    proposal = fiscal_proposal(world)
    before = _counts(world)
    assert isinstance(_insert(role, lambda: marker(proposal)), ActionExecution)
    assert _counts(world) == (before[0], before[1] + 1)


@pytest.mark.parametrize("role", ROLES)
def test_an_unknown_marker_kind_is_still_refused(
    world: StorageWorld, role: str
) -> None:
    """Control: the lift drops the fiscal check only."""
    proposal = legacy_proposal(world)
    before = _counts(world)
    refused = _insert(role, lambda: marker(proposal, action_kind="unknown_kind"))
    _refused_by(refused, "execution_known_kind")
    assert _counts(world) == before


@pytest.mark.parametrize("role", ROLES)
def test_a_legacy_marker_is_still_stored(world: StorageWorld, role: str) -> None:
    """Control."""
    proposal = legacy_proposal(world)
    graph = world.graph

    def create() -> ActionExecution:
        with tenant_context(world.tenant_id):
            return ActionExecution.objects.create(
                tenant=graph.tenant,
                client=graph.client,
                cycle=proposal.cycle,
                proposal=proposal,
                proposal_revision=proposal.revision,
                digest=proposal.digest,
                business_intent_key=proposal.business_intent_key,
                action_kind=proposal.action_kind,
                executed_by=graph.staff,
            )

    assert isinstance(_insert(role, create), ActionExecution)


# The closure refuses existing fiscal rows and rewrites nothing.


def _applied(node: tuple[str, str]) -> bool:
    return node in MigrationRecorder(connection).applied_migrations()


@contextmanager
def _closure_unapplied() -> Iterator[None]:
    """As migrator: 0026 unapplied; in `finally` the rows go (TRUNCATE: frozen
    proposals refuse a row DELETE) and the leaves are re-applied.
    """
    leaves = MigrationExecutor(connection).loader.graph.leaf_nodes()
    with connection.cursor() as cursor:
        cursor.execute("RESET ROLE")
    try:
        MigrationExecutor(connection).migrate([CYCLES_0025])
        yield
    finally:
        with connection.cursor() as cursor:
            cursor.execute(
                "TRUNCATE cycles_actionexecution, cycles_actionproposal CASCADE"
            )
        MigrationExecutor(connection).migrate(leaves)
        with connection.cursor() as cursor:
            cursor.execute("SET ROLE app_runtime")


@pytest.mark.parametrize("row", ["proposal", "marker"])
def test_the_closure_migration_refuses_existing_fiscal_rows(
    world: StorageWorld, row: str
) -> None:
    graph = MigrationExecutor(connection).loader.graph
    assert CYCLES_0026 in graph.nodes, "no closure migration"
    with _closure_unapplied():
        stored = (
            fiscal_proposal(world) if row == "proposal" else fiscal_execution(world)
        )
        model = ActionProposal if row == "proposal" else ActionExecution
        outcome: object = None
        try:
            MigrationExecutor(connection).migrate([CYCLES_0026])
        except Exception as error:  # noqa: BLE001 - the outcome is the assertion
            outcome = error
        applied = _applied(CYCLES_0026)
        with tenant_context(world.tenant_id):
            kept = model.objects.get(pk=stored.pk)
    assert outcome is not None, "the closure accepted an existing fiscal row"
    assert "Fiscal manifestation rows exist" in str(outcome), outcome
    assert applied is False
    assert kept.action_kind == stored.action_kind


# Each lift's populated reverse guard: refused while a row of its fiscal kind exists.


@contextmanager
def _lift_unapplied(lift: tuple[str, str], target: tuple[str, str]) -> Iterator[object]:
    """As migrator, reverse to `target` and yield the outcome; restore the leaves."""
    leaves = MigrationExecutor(connection).loader.graph.leaf_nodes()
    assert lift in MigrationExecutor(connection).loader.graph.nodes, "no lift"
    with connection.cursor() as cursor:
        cursor.execute("RESET ROLE")
    outcome: object = None
    try:
        try:
            MigrationExecutor(connection).migrate([target])
        except Exception as error:  # noqa: BLE001 - the outcome is the assertion
            outcome = error
        yield outcome
    finally:
        MigrationExecutor(connection).migrate(leaves)
        with connection.cursor() as cursor:
            cursor.execute("SET ROLE app_runtime")


def test_reversing_the_lift_refuses_while_a_fiscal_proposal_exists(
    world: StorageWorld,
) -> None:
    """The guard refuses before the check could return, and rewrites nothing."""
    row = fiscal_proposal(world)
    with _lift_unapplied(CYCLES_0027, CYCLES_0026) as outcome:
        applied = _applied(CYCLES_0027)
        with tenant_context(world.tenant_id):
            kept = ActionProposal.objects.get(pk=row.pk)
    assert isinstance(outcome, IrreversibleError), outcome
    assert applied is True
    assert (kept.action_kind, kept.state, kept.version, kept.input_spec) == (
        row.action_kind,
        row.state,
        row.version,
        row.input_spec,
    )
    assert bytes(kept.manifest_bytes) == bytes(row.manifest_bytes)


def test_reversing_the_lift_over_no_fiscal_proposal_restores_the_check(
    world: StorageWorld,
) -> None:
    """Control: the empty reversal round-trips, and the restored check refuses."""
    with _lift_unapplied(CYCLES_0027, CYCLES_0026) as outcome:
        applied = _applied(CYCLES_0027)
        try:
            restored: object = fiscal_proposal(world)
        except IntegrityError as error:
            restored = error
    assert outcome is None, outcome
    assert applied is False
    _refused_by(restored, PROPOSAL_CHECK)
    assert _applied(CYCLES_0027)


def test_reversing_the_execution_lift_refuses_while_a_fiscal_marker_exists(
    world: StorageWorld,
) -> None:
    """The guard refuses before the execution check could return; nothing changes."""
    assert CYCLES_0028 in MigrationExecutor(connection).loader.graph.nodes, "no lift"
    fields = ("proposal_id", "proposal_revision", "digest", "business_intent_key")
    row = fiscal_execution(world)
    with _lift_unapplied(CYCLES_0028, CYCLES_0027) as outcome:
        applied = _applied(CYCLES_0028)
        with tenant_context(world.tenant_id):
            kept = ActionExecution.objects.filter(pk=row.pk)
            stored = list(kept.values_list(*fields, "action_kind"))
    assert isinstance(outcome, IrreversibleError), outcome
    assert applied is True
    assert stored == [(*(getattr(row, name) for name in fields), manifestation_kind())]


def test_reversing_the_execution_lift_over_no_fiscal_marker_restores_the_check(
    world: StorageWorld,
) -> None:
    """Control: the empty reversal round-trips, and the restored check refuses."""
    with _lift_unapplied(CYCLES_0028, CYCLES_0027) as outcome:
        applied = _applied(CYCLES_0028)
        try:
            restored: object = fiscal_execution(world)
        except IntegrityError as error:
            restored = error
    assert outcome is None, outcome
    assert applied is False
    _refused_by(restored, EXECUTION_CHECK)
    assert _applied(CYCLES_0028)


# No fiscal path through a legacy row: its blob may name the kind, nothing runs.

LEGACY_COMMANDS = ["approve", "cancel", "revalidate-system", "execute"]


def _fiscal_blob(world: StorageWorld) -> dict[str, object]:
    return {**waiver_inputs(world).as_data(), "action_kind": "fiscal_manifestation"}


@pytest.mark.parametrize("command", LEGACY_COMMANDS)
def test_a_legacy_row_whose_blob_names_the_fiscal_kind_runs_nothing(
    world: StorageWorld, command: str
) -> None:
    """Control at edacd36; at the re-scoped head the parent decoder refuses it."""
    state = ProposalState.APPROVED if command == "execute" else ProposalState.AWAITING
    row = stored_row(
        world.graph,
        world.capture.setup.cycle,
        RowShape(kind=ActionKind.REQUEST_WAIVER, blob=_fiscal_blob(world)),
        state,
    )
    graph = world.graph
    calls: dict[str, Callable[[], object]] = {
        "approve": lambda: approve(graph.actor, row.pk, expected_version=row.version),
        "cancel": lambda: cancel(graph.actor, row.pk, expected_version=row.version),
        "revalidate-system": lambda: revalidate(None, row.pk),
        "execute": lambda: execute(graph.actor, row.pk, expected_version=row.version),
    }
    before = _counts(world)
    outcome: object
    with (
        tenant_context(world.tenant_id),
        CaptureQueriesContext(connection) as queries,
    ):
        try:
            outcome = calls[command]()
        except Exception as error:  # noqa: BLE001 - the outcome is the assertion
            outcome = error
    assert isinstance(outcome, ValidationError | cycle_errors.IllegalTransition), (
        outcome
    )
    written = [
        query["sql"]
        for query in queries.captured_queries
        if query["sql"].lstrip().upper().startswith(WRITES)
    ]
    assert written == [], written
    assert _counts(world) == before
    with tenant_context(world.tenant_id):
        assert ActionProposal.objects.get(pk=row.pk).state == state
