"""One proposal-relative four-state marker classification, read by every surface.

AXRM-022 22-05b1. Every marker is compared with the TARGET proposal: CONFLICT when any
marker attached to it disagrees with it (this takes precedence, even beside an exact
marker); EXACT when one agrees; OCCUPIED when none is attached but one holds its
(tenant, client, business intent); otherwise ABSENT. Reviewer rulings 1-3 (2026-11-27)
fix what each state permits: 22-05b1 covers the readers, 22-05b2a the human commands,
22-05b2b the predecessor and send-history checks of revision, withdrawal and reopening,
22-05b3a the executor, which decides on the same locked state before any write,
22-05b3b completion, which consumes only its own stored row's exact receipt, and 22-05b4
the outbox, which maps that locked state to its own pre-start refusal codes. 22-06a's
stored fiscal proposals are refused at each of those doors, after authorization.
"""

from __future__ import annotations

import importlib
import importlib.util
from dataclasses import replace
from datetime import timedelta
from typing import TYPE_CHECKING, Any, NamedTuple
from uuid import uuid4

import pytest
from django.core import mail
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import connection
from django.http import Http404
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import User
from apps.clients.models import ClientAssignment, ClientContact
from apps.core.tenancy import tenant_context
from apps.cycles import bulk_views
from apps.cycles import errors as cycle_errors
from apps.cycles.bulk import BulkItem, BulkItemState, BulkKind
from apps.cycles.bulk_contracts import Selection
from apps.cycles.completion_checks import completion_items
from apps.cycles.display_completion import display_completion_items
from apps.cycles.display_reads import load_cycle_detail
from apps.cycles.effects import build
from apps.cycles.effects.build import BuildError
from apps.cycles.effects.executors import execute
from apps.cycles.effects.guards import actions_terminal, effects_started
from apps.cycles.effects.inputs import ProposalDraft, ProposalInput
from apps.cycles.effects.manifest import ActionKind
from apps.cycles.evidence_index import capture_index
from apps.cycles.index_projection import collect_index
from apps.cycles.models import (
    ActionExecution,
    ActionProposal,
    Approval,
    ClientPublication,
    CycleEvent,
    CycleState,
    EvidenceRequest,
    ProposalState,
    PublicationState,
    RequestState,
    ServiceCycle,
)
from apps.cycles.models import Exception as CycleException
from apps.cycles.services.approvals import (
    _intent,
    approve,
    cancel,
    propose,
    reject,
    revalidate,
)
from apps.cycles.services.bulk import preview_bulk
from apps.cycles.services.cycle import open_cycle, transition_cycle
from apps.cycles.services.proposed_transitions import propose_waiver
from apps.cycles.services.requests import RequestFields, create_request, waive_request
from apps.cycles.tasks import run_bulk_operation
from apps.delivery.errors import IntentConflict
from apps.delivery.models import MessageState, OutboundMessage
from apps.delivery.tasks import dispatch_tenant
from apps.tenants.models import Membership, Tenant, TenantRole
from tests.authz.test_support_grant import _grant_for, _session_for, _staff
from tests.cycles.approval_fixtures import approval_graph
from tests.cycles.bulk_history import (
    _as_eligible_before_this_part,
    _queued_before_this_part,
)
from tests.cycles.completion_fixtures import completion_setup
from tests.cycles.publication_fixtures import publication_graph
from tests.cycles.test_approval_revocation import reviewable
from tests.cycles.test_execution_marker_kind import (
    OTHER_INTENT,
    _attempt,
    _consume,
    _no_dml,
    _reopening,
    _session,
    _withdrawal,
    marker,
    wrong_kind,
)
from tests.integrations.ciencia_storage_rows import (
    RowShape,
    fiscal_proposal,
    legacy_proposal,
    storage_world,
    stored_row,
    waiver_inputs,
)
from tests.portal.request_fixtures import portal_setup
from tests.ui.refusal_contract import assert_readable_refusal

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path
    from uuid import UUID

    from pytest_django.fixtures import SettingsWrapper

    from tests.cycles.approval_fixtures import ApprovalGraph
    from tests.cycles.completion_fixtures import CompletionSetup
    from tests.cycles.cycle_fixtures import CycleSetup
    from tests.cycles.publication_fixtures import PublicationGraph
    from tests.integrations.ciencia_storage_rows import StorageWorld

pytestmark = pytest.mark.django_db(transaction=True)
REFUSAL = "fiscal_manifestation_unavailable"


def part_api(module: str, name: str) -> Any:  # noqa: ANN401 - whatever the part adds
    """Return a name this part adds, asserting first that it exists.

    The true parent has neither the classification module nor the typed integrity
    refusal; a witness that reads them directly then fails on this assertion instead
    of on an import error at collection.
    """
    found = importlib.util.find_spec(module) is not None
    value = getattr(importlib.import_module(module), name, None) if found else None
    assert value is not None, f"{module}.{name} is absent"
    return value


@pytest.fixture
def world(
    settings: SettingsWrapper, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> StorageWorld:
    return storage_world(settings, tmp_path, monkeypatch)


def _state(tenant: UUID, proposal: ActionProposal) -> tuple[object, ...]:
    """The row and every table a refused command could have written."""
    with tenant_context(tenant):
        row = ActionProposal.objects.get(pk=proposal.pk)
        return (
            row.state,
            row.version,
            row.invalidation_reasons,
            sorted(
                ActionExecution.objects.values_list(
                    "pk", "proposal_id", "business_intent_key", "action_kind"
                )
            ),
            ActionProposal.objects.count(),
            Approval.objects.count(),
            CycleEvent.objects.count(),
            OutboundMessage.objects.count(),
            CycleException.objects.count(),
        )


def _email_blob(setup: ApprovalGraph) -> dict[str, object]:
    """An email input that no longer decodes: its body is gone."""
    data: dict[str, object] = dict(
        ProposalInput(
            action_kind=ActionKind.EMAIL_NOTICE,
            step_key="notice-broken",
            recipient_ids=(setup.contact.pk,),
            subject="Aviso",
            body="Corpo.",
        ).as_data()
    )
    del data["body"]
    return data


STATES = {
    "absent": "absent",
    "exact": "exact",
    "lone-wrong": "conflict",
    "exact-wrong-kind": "conflict",
    "exact-same-kind": "conflict",
    "occupied": "occupied",
    "wrong-cycle": "conflict",
    "other-client": "absent",
}


def _history(history: str, setup: ApprovalGraph, slug: str) -> None:
    proposal = setup.proposal
    if history == "exact":
        marker(proposal)
    elif history == "lone-wrong":
        marker(proposal, action_kind=wrong_kind(proposal))
    elif history == "exact-wrong-kind":
        marker(proposal)
        marker(
            proposal,
            action_kind=wrong_kind(proposal),
            business_intent_key=OTHER_INTENT,
        )
    elif history == "exact-same-kind":
        marker(proposal)
        marker(proposal, business_intent_key=OTHER_INTENT)
    elif history == "occupied":
        # The superseded revision under the same natural intent holds the key.
        with tenant_context(setup.graph.tenant.pk):
            previous = ActionProposal.objects.get(pk=proposal.previous_id or uuid4())
        marker(previous)
    elif history == "wrong-cycle":
        graph = setup.graph
        with tenant_context(graph.tenant.pk):
            other = open_cycle(
                graph.actor,
                graph.engagement.pk,
                setup.cycle.period_start.replace(
                    month=setup.cycle.period_start.month + 1
                ),
                graph.definition.pk,
                idempotency_key=f"{slug}-next",
            )
        marker(proposal, cycle_id=other.id)
    elif history == "other-client":
        foreign = reviewable(f"{slug}-foreign")
        marker(foreign.proposal, business_intent_key=proposal.business_intent_key)


@pytest.mark.parametrize("history", list(STATES))
def test_one_classification_decides_every_reader(history: str) -> None:
    slug = f"state-{history}"
    setup = reviewable(slug)
    proposal = setup.proposal
    tenant = setup.graph.tenant.pk
    _history(history, setup, slug)
    state = STATES[history]
    key = f"actions:{proposal.pk}:{proposal.version}"
    with tenant_context(tenant):
        cycle = ServiceCycle.objects.get(pk=setup.cycle.pk)
        locked = key in {item.key for item in completion_items(cycle)}
        reads = load_cycle_detail(setup.graph.actor, cycle.pk)
        displayed = key in {item.key for item in display_completion_items(reads)}
        terminal = actions_terminal(cycle)
        raw = len(collect_index(cycle)["executions"])  # type: ignore[arg-type]
        stored = ActionExecution.objects.filter(cycle=cycle).count()
    assert (locked, displayed, terminal) == (
        state != "exact",
        state != "exact",
        state == "exact",
    )
    assert raw == stored  # X1: the raw evidence index keeps every marker, unclassified
    annotate = part_api("apps.cycles.effects.markers", "with_marker_state")
    classify = part_api("apps.cycles.effects.markers", "marker_state")
    with tenant_context(tenant):
        single = classify(proposal)[0]
        with CaptureQueriesContext(connection) as queries:
            rows = dict(
                annotate(
                    ActionProposal.objects.filter(cycle_id=proposal.cycle_id)
                ).values_list("pk", "marker_state")
            )
    assert len(queries.captured_queries) == 1
    assert single == rows[proposal.pk] == state


# A conflict is refused by every human command, under the locks, with no DML.

CONFLICTS = ["lone-wrong", "mixed", "email-other-key"]
AWAITING_COMMANDS = [
    "approve",
    "reject",
    "cancel",
    "revalidate-actor",
    "revalidate-system",
    "supersede",
]
SERVICE = "apps.cycles.services.approvals"


def _conflict(history: str, proposal: ActionProposal) -> None:
    if history == "lone-wrong":
        marker(proposal, action_kind=wrong_kind(proposal))
    elif history == "mixed":
        marker(proposal)
        marker(proposal, business_intent_key=OTHER_INTENT)
    else:
        marker(proposal, business_intent_key=OTHER_INTENT)


def _revision(setup: ApprovalGraph, previous: ActionProposal) -> ProposalDraft:
    return ProposalDraft(
        ProposalInput.from_data(previous.input_spec),
        previous.expires_at,
        previous_id=previous.pk,
        previous_version=previous.version,
    )


@pytest.mark.parametrize("history", CONFLICTS)
@pytest.mark.parametrize("command", AWAITING_COMMANDS)
def test_a_conflicted_proposal_refuses_every_command_without_writing(
    command: str, history: str
) -> None:
    setup = approval_graph(f"conflict-{command}-{history}")
    proposal = setup.proposal
    graph = setup.graph
    tenant = graph.tenant.pk
    _conflict(history, proposal)
    before = _state(tenant, proposal)
    version = proposal.version
    calls: dict[str, Callable[[], object]] = {
        "approve": lambda: approve(graph.actor, proposal.pk, expected_version=version),
        "reject": lambda: reject(
            graph.actor, proposal.pk, expected_version=version, reason="Não."
        ),
        "cancel": lambda: cancel(graph.staff, proposal.pk, expected_version=version),
        "revalidate-actor": lambda: revalidate(graph.actor, proposal.pk),
        "revalidate-system": lambda: revalidate(None, proposal.pk),
        "supersede": lambda: propose(
            graph.staff,
            setup.cycle.pk,
            _revision(setup, proposal),
            expected_version=ServiceCycle.objects.get(pk=setup.cycle.pk).version,
        ),
    }
    outcome, statements = _attempt(tenant, calls[command])
    assert isinstance(outcome, IntentConflict), outcome
    _no_dml(statements)
    assert _state(tenant, proposal) == before


def test_an_expired_conflicted_proposal_is_refused_before_its_expiry_is_written(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    setup = approval_graph("conflict-expired")
    proposal = setup.proposal
    tenant = setup.graph.tenant.pk
    _conflict("lone-wrong", proposal)
    before = _state(tenant, proposal)
    later = timezone.now() + timedelta(days=3)
    monkeypatch.setattr(timezone, "now", lambda: later)
    outcome, statements = _attempt(
        tenant,
        lambda: approve(
            setup.graph.actor, proposal.pk, expected_version=proposal.version
        ),
    )
    monkeypatch.undo()
    assert isinstance(outcome, IntentConflict), outcome
    _no_dml(statements)
    assert _state(tenant, proposal) == before


@pytest.mark.parametrize("history", CONFLICTS)
@pytest.mark.parametrize("command", ["execute", "cancel"])
def test_an_approved_conflicted_proposal_is_neither_run_nor_withdrawn(
    command: str, history: str
) -> None:
    setup = reviewable(f"conflict-approved-{command}-{history}")
    proposal = setup.proposal
    graph = setup.graph
    _conflict(history, proposal)
    before = _state(graph.tenant.pk, proposal)
    calls: dict[str, Callable[[], object]] = {
        "execute": lambda: execute(
            graph.actor, proposal.pk, expected_version=proposal.version
        ),
        "cancel": lambda: cancel(
            graph.actor, proposal.pk, expected_version=proposal.version
        ),
    }
    outcome, statements = _attempt(graph.tenant.pk, calls[command])
    assert isinstance(outcome, cycle_errors.MarkerConflict), outcome
    _no_dml(statements)
    assert _state(graph.tenant.pk, proposal) == before


def test_a_conflicted_reopening_is_refused_before_any_write() -> None:
    _setup, reviewer, decided, cycle = _reopening("conflicted-reopening")
    marker(decided, business_intent_key=OTHER_INTENT)
    tenant = cycle.tenant_id
    before = _state(tenant, decided)
    outcome, statements = _attempt(
        tenant,
        lambda: execute(reviewer, decided.pk, expected_version=decided.version),
    )
    assert isinstance(outcome, cycle_errors.MarkerConflict), outcome
    _no_dml(statements)
    assert _state(tenant, decided) == before


@pytest.mark.parametrize(
    "action", ["approve", "reject", "cancel", "revalidate", "execute"]
)
def test_a_forged_decision_on_a_conflicted_card_is_a_handled_refusal(
    settings: SettingsWrapper, action: str
) -> None:
    setup = (
        reviewable(f"conflict-card-{action}")
        if action == "execute"
        else approval_graph(f"conflict-card-{action}")
    )
    proposal = setup.proposal
    tenant = setup.graph.tenant.pk
    _conflict("lone-wrong", proposal)
    before = _state(tenant, proposal)
    response = _session(setup, settings).post(
        reverse("approval-card", args=[proposal.pk]),
        {"action": action, "expected_version": proposal.version, "reason": "Não."},
    )
    assert response.status_code == 422
    assert _state(tenant, proposal) == before


def test_a_forged_execute_by_a_visitor_without_the_right_keeps_today_s_answer(
    settings: SettingsWrapper,
) -> None:
    """Control: execute()'s fence checks the right before it classifies the row."""
    settings.ALLOWED_HOSTS = [".localhost", "localhost"]
    setup = reviewable("conflict-card-visitor")
    proposal = setup.proposal
    graph = setup.graph
    _conflict("lone-wrong", proposal)
    staff = _staff(f"conflict-visitor-{uuid4().hex[:6]}@example.test")
    _grant_for(graph.tenant, graph.actor, staff, client_ids=(graph.client.pk,))
    session = _session_for(staff, f"{graph.tenant.slug}.localhost")
    session.raise_request_exception = False
    before = _state(graph.tenant.pk, proposal)
    response = session.post(
        reverse("approval-card", args=[proposal.pk]),
        {"action": "execute", "expected_version": proposal.version},
    )
    assert response.status_code == 403
    assert _state(graph.tenant.pk, proposal) == before


def test_bulk_marks_a_conflict_ineligible_and_refuses_an_older_eligible_preview() -> (
    None
):
    """The preview names a conflict (M9, R5); an older one is refused (A8)."""
    setup = approval_graph("conflict-bulk")
    graph = setup.graph
    tenant = graph.tenant
    tenant.features = [*tenant.features, "bulk_r1"]
    tenant.save(update_fields=["features"])
    proposal = setup.proposal
    marker(proposal, action_kind=wrong_kind(proposal))
    with tenant_context(tenant.pk):
        operation = preview_bulk(
            graph.actor, BulkKind.APPROVE_ITEMS, Selection((proposal.pk,))
        )
    item = operation.snapshot_json["items"][0]
    assert (item["eligible"], item["reason"]) == (False, "execution_conflict")
    assert bulk_views.REASONS.get(item["reason"])
    stale = _as_eligible_before_this_part(operation, proposal.pk)
    _queued_before_this_part(stale)
    before = _state(tenant.pk, proposal)
    run_bulk_operation(str(tenant.pk), str(stale.pk))
    with tenant_context(tenant.pk):
        refused = BulkItem.objects.get(operation=stale)
    assert refused.state == BulkItemState.FAILED
    assert refused.result_json.get("code") == "execution_refused"
    assert _state(tenant.pk, proposal)[:6] == before[:6]


def _occupied(slug: str) -> tuple[ApprovalGraph, ActionProposal]:
    """Run revision 1 for real, then revise: revision 2 is OCCUPIED (ruling 1)."""
    setup = approval_graph(slug)
    graph = setup.graph
    with tenant_context(graph.tenant.pk):
        approve(graph.actor, setup.proposal.pk, expected_version=1)
        first = execute(graph.actor, setup.proposal.pk, expected_version=2).proposal
        cycle = ServiceCycle.objects.get(pk=setup.cycle.pk)
        second = propose(
            graph.staff,
            cycle.pk,
            ProposalDraft(
                replace(
                    ProposalInput.from_data(first.input_spec),
                    body="Outra cópia autorizada.",
                ),
                first.expires_at,
                previous_id=first.pk,
                previous_version=first.version,
            ),
            expected_version=cycle.version,
        )
    assert second.state == ProposalState.AWAITING
    return setup, second


def test_the_card_keeps_an_occupied_proposal_decidable_but_not_executable(
    settings: SettingsWrapper,
) -> None:
    setup, proposal = _occupied("occupied-card")
    response = _session(setup, settings).get(
        reverse("approval-card", args=[proposal.pk])
    )
    assert response.status_code == 200
    page = response.content.decode()
    assert response.context["execution"] is None
    assert response.context["may_execute"] is False
    assert response.context["may_approve"] is True
    assert response.context["awaiting"] is True
    assert 'value="approve"' in page
    assert 'value="execute"' not in page
    assert "data-marker-occupied" in page
    assert "data-marker-conflict" not in page


@pytest.mark.parametrize("command", ["approve", "reject", "cancel", "revise"])
def test_an_occupied_proposal_keeps_its_decisions(command: str) -> None:
    """Control: an intent held by another revision blocks execution, not decisions."""
    setup, proposal = _occupied(f"occupied-{command}")
    graph = setup.graph
    with tenant_context(graph.tenant.pk):
        if command == "approve":
            result = approve(graph.actor, proposal.pk, expected_version=1).proposal
            assert result.state == ProposalState.APPROVED
        elif command == "reject":
            result = reject(
                graph.actor, proposal.pk, expected_version=1, reason="Não."
            ).proposal
            assert result.state == ProposalState.REJECTED
        elif command == "cancel":
            result = cancel(graph.staff, proposal.pk, expected_version=1).proposal
            assert result.state == ProposalState.CANCELLED
        else:
            cycle = ServiceCycle.objects.get(pk=setup.cycle.pk)
            revised = propose(
                graph.staff,
                cycle.pk,
                _revision(setup, proposal),
                expected_version=cycle.version,
            )
            assert revised.revision == proposal.revision + 1


def test_an_occupied_proposal_is_never_executed() -> None:
    setup, proposal = _occupied("occupied-execute")
    graph = setup.graph
    tenant = graph.tenant.pk
    with tenant_context(tenant):
        approved = approve(graph.actor, proposal.pk, expected_version=1).proposal
    before = _state(tenant, approved)
    outcome, statements = _attempt(
        tenant,
        lambda: execute(graph.actor, approved.pk, expected_version=approved.version),
    )
    # Another proposal's receipt holds the intent: no contradiction of this row, so
    # the exact class, never its MarkerConflict subclass.
    assert type(outcome) is IntentConflict, outcome
    _no_dml(statements)
    assert _state(tenant, approved) == before


@pytest.mark.parametrize("started", [False, True], ids=["before-smtp", "send-started"])
def test_an_exact_queued_email_is_cancelled_only_before_its_send_starts(
    started: bool,
) -> None:
    setup = reviewable(f"exact-email-cancel-{started}")
    graph = setup.graph
    with tenant_context(graph.tenant.pk):
        executed = execute(
            graph.actor, setup.proposal.pk, expected_version=setup.proposal.version
        ).proposal
        if started:
            OutboundMessage.objects.filter(proposal_id=executed.pk).update(
                send_started_at=timezone.now()
            )
        # An exact queued email is no started effect until its send starts (ruling 3).
        cycle = ServiceCycle.objects.get(pk=setup.cycle.pk)
        assert effects_started(cycle) is started
        outcome: object
        try:
            outcome = cancel(
                graph.actor, executed.pk, expected_version=executed.version
            )
        except cycle_errors.IllegalTransition as error:
            outcome = error
    if started:
        assert isinstance(outcome, cycle_errors.IllegalTransition), outcome
    else:
        assert not isinstance(outcome, cycle_errors.IllegalTransition), outcome
        assert outcome.proposal.state == ProposalState.CANCELLED


def test_an_exact_waiver_cannot_be_cancelled(world: StorageWorld) -> None:
    proposal = legacy_proposal(world)
    graph = world.graph
    with tenant_context(world.tenant_id):
        approved = approve(graph.actor, proposal.pk, expected_version=1).proposal
        executed = execute(
            graph.staff, approved.pk, expected_version=approved.version
        ).proposal
        with pytest.raises(cycle_errors.IllegalTransition):
            cancel(graph.staff, executed.pk, expected_version=executed.version)


def test_a_waiver_receipt_executed_after_its_approval_expired_proves_nothing(
    world: StorageWorld,
) -> None:
    proposal = legacy_proposal(world)
    graph = world.graph
    with tenant_context(world.tenant_id):
        approved = approve(
            graph.actor, proposal.pk, expected_version=proposal.version
        ).proposal
        request = EvidenceRequest.objects.get(pk=world.capture.setup.request.pk)
        waive_request(
            graph.staff,
            request.pk,
            reason="Synthetic reason",
            expected_version=request.version,
        )
        expiry = Approval.objects.get(proposal=approved).expires_at
    marker(approved, executed_at=expiry + timedelta(minutes=1))
    with tenant_context(world.tenant_id):
        request.refresh_from_db()
        cycle = ServiceCycle.objects.get(pk=request.cycle_id)
        blocked = {item.key for item in completion_items(cycle)}
    assert request.state == RequestState.WAIVED
    assert f"requests:{request.pk}:{request.version}" in blocked


def _withdrawn(world: PublicationGraph) -> int:
    """Withdraw the publication the approved withdrawal names; its prior version."""
    with tenant_context(world.graph.tenant.pk):
        target = ClientPublication.objects.get(pk=world.proposal.pk)
        ClientPublication.objects.filter(pk=target.pk).update(
            state=PublicationState.WITHDRAWN,
            withdrawn_at=timezone.now(),
            version=target.version + 1,
        )
    return target.version


def _notice(world: PublicationGraph, step: str) -> ActionProposal:
    """An email notice proposed in the withdrawal's cycle."""
    graph = world.graph
    with tenant_context(graph.tenant.pk):
        cycle = ServiceCycle.objects.get(pk=world.cycle.pk)
        return propose(
            graph.staff,
            cycle.pk,
            ProposalDraft(
                ProposalInput(
                    action_kind=ActionKind.EMAIL_NOTICE,
                    step_key=step,
                    recipient_ids=(world.contact.pk,),
                    subject="Aviso",
                    body="Aviso aprovado.",
                ),
                timezone.now() + timedelta(days=1),
            ),
            expected_version=cycle.version,
        )


def _rebuild(
    world: PublicationGraph, subject: ActionProposal, spec: ProposalInput
) -> object:
    """The build consumer (effects/build.py) on a withdrawal: payload or refusal."""
    graph = world.graph
    with tenant_context(graph.tenant.pk):
        tenant = Tenant.objects.get(pk=graph.tenant.pk)
        try:
            return build._publication_payload(subject, spec, tenant, ())
        except BuildError as error:
            return error


@pytest.mark.parametrize("history", ["mixed", "exact-email-proof", "exact"])
def test_the_withdrawal_rebuild_needs_this_proposal_s_exact_publication_proof(
    history: str,
) -> None:
    """[exact] is the positive control; mixed history and an email's receipt fail."""
    world = publication_graph(f"withdrawal-rebuild-{history}")
    proposal = _withdrawal(world)
    version = _withdrawn(world)
    spec = ProposalInput.from_data(proposal.input_spec)
    subject = proposal
    if history == "exact-email-proof":
        subject = _notice(world, "withdrawal-email")
    marker(subject)
    if history == "mixed":
        marker(subject, business_intent_key=OTHER_INTENT)
    outcome = _rebuild(world, subject, spec)
    if history == "exact":
        assert isinstance(outcome, dict), outcome
        assert outcome["withdrawal"]["version"] == version
    else:
        assert isinstance(outcome, BuildError), outcome
        assert outcome.code == "publication_unavailable"


def test_m3_proves_reads_the_stored_kind_not_the_instance() -> None:
    """A detached instance claiming the publication kind proves nothing (row M3).

    The withdrawal rebuild asks whether THIS stored row exactly executed a
    publication. An email notice with its own exact receipt, handed to the build
    consumer as an instance whose in-memory kind says publication, is still refused:
    the proof reads the row's stored kind, never the instance's.
    """
    world = publication_graph("m3-detached-instance")
    proposal = _withdrawal(world)
    _withdrawn(world)
    spec = ProposalInput.from_data(proposal.input_spec)
    notice = _notice(world, "m3-detached-notice")
    marker(notice)
    with tenant_context(world.graph.tenant.pk):
        detached = ActionProposal.objects.get(pk=notice.pk)
    detached.action_kind = ActionKind.CLIENT_PUBLICATION  # in memory only
    outcome = _rebuild(world, detached, spec)
    assert isinstance(outcome, BuildError), outcome
    assert outcome.code == "publication_unavailable"


@pytest.mark.parametrize("history", ["mixed", "other-exact", "exact-email"])
def test_cycle_cancellation_is_blocked_only_by_proved_history(
    world: StorageWorld, history: str
) -> None:
    """A proved non-email effect blocks; mixed history or an unsent email does not."""
    waiver = legacy_proposal(world)
    if history == "mixed":
        marker(waiver)
        marker(waiver, business_intent_key=OTHER_INTENT)
    elif history == "other-exact":
        marker(waiver)
        conflicted = fiscal_proposal(world, kind=ActionKind.EMAIL_NOTICE)
        marker(conflicted, action_kind=ActionKind.REQUEST_WAIVER)
    else:
        marker(fiscal_proposal(world, kind=ActionKind.EMAIL_NOTICE))
    graph = world.graph
    with tenant_context(world.tenant_id):
        cycle = ServiceCycle.objects.get(pk=waiver.cycle_id)
        started = effects_started(cycle)
        outcome: object
        try:
            outcome = transition_cycle(
                graph.actor,
                cycle.pk,
                CycleState.CANCELLED,
                expected_version=cycle.version,
                reason="Cancelado pelo escritório.",
            )
        except cycle_errors.IllegalTransition as error:
            outcome = error
        after = ServiceCycle.objects.get(pk=cycle.pk).state
    if history == "other-exact":
        assert started is True
        assert isinstance(outcome, cycle_errors.IllegalTransition), outcome
    else:
        assert started is False
        assert after == CycleState.CANCELLED


def test_cycle_cancellation_is_blocked_by_a_real_send_start() -> None:
    setup = reviewable("cancel-after-send")
    graph = setup.graph
    with tenant_context(graph.tenant.pk):
        execute(graph.actor, setup.proposal.pk, expected_version=setup.proposal.version)
        OutboundMessage.objects.filter(proposal_id=setup.proposal.pk).update(
            send_started_at=timezone.now()
        )
        cycle = ServiceCycle.objects.get(pk=setup.cycle.pk)
        assert effects_started(cycle) is True
        with pytest.raises(cycle_errors.IllegalTransition):
            transition_cycle(
                graph.actor,
                cycle.pk,
                CycleState.CANCELLED,
                expected_version=cycle.version,
                reason="Cancelado pelo escritório.",
            )


def _blocked(cycle: ServiceCycle) -> set[str]:
    return {item.key for item in completion_items(cycle) if item.code == "requests"}


def test_the_locked_waiver_proof_takes_the_same_queries_for_one_or_many() -> None:
    counts: dict[int, int] = {}
    for count in (1, 3):
        world = portal_setup(f"waiver-scale-{count}")
        graph = world.graph
        with tenant_context(graph.tenant.pk):
            ClientAssignment.objects.create(
                tenant=graph.tenant, client=graph.client, user=graph.staff
            )
            proven: set[str] = set()
            for index in range(count):
                world.cycle.refresh_from_db()
                request = create_request(
                    graph.actor,
                    world.cycle.pk,
                    RequestFields(f"Waived request {index}"),
                    expected_version=world.cycle.version,
                )
                proposal = propose_waiver(
                    graph.staff,
                    request.pk,
                    reason=f"Not applicable: {index}.",
                    expected_version=request.version,
                )
                proposal = approve(
                    graph.actor, proposal.pk, expected_version=proposal.version
                ).proposal
                assert execute(
                    graph.actor, proposal.pk, expected_version=proposal.version
                ).executed
                request.refresh_from_db()
                proven.add(f"requests:{request.pk}:{request.version}")
            world.cycle.refresh_from_db()
            bare = create_request(
                graph.actor,
                world.cycle.pk,
                RequestFields("Waived without an approval"),
                expected_version=world.cycle.version,
            )
            waive_request(
                graph.actor,
                bare.pk,
                reason="Sem aprovação.",
                expected_version=bare.version,
            )
            bare.refresh_from_db()
            assert bare.state == RequestState.WAIVED
            cycle = ServiceCycle.objects.get(pk=world.cycle.pk)
            blocked = _blocked(cycle)
            assert f"requests:{bare.pk}:{bare.version}" in blocked
            assert not proven & blocked
            with CaptureQueriesContext(connection) as queries:
                completion_items(cycle)
            counts[count] = len(queries.captured_queries)
            assert (
                EvidenceRequest.objects.filter(
                    cycle=cycle, state=RequestState.WAIVED
                ).count()
                == count + 1
            )
    assert counts[1] == counts[3], counts


def _waiver_blob(world: StorageWorld, change: str) -> dict[str, object]:
    data: dict[str, object] = dict(waiver_inputs(world).as_data())
    if change == "incomplete-fiscal":
        return {"action_kind": "fiscal_manifestation", "step_key": "ciencia"}
    if change == "another-legacy-kind":
        # A complete, decodable input of another known kind than the row's own.
        return dict(
            ProposalInput(
                action_kind=ActionKind.EMAIL_NOTICE,
                step_key="notice",
                recipient_ids=(uuid4(),),
                subject="Assunto",
                body="Corpo.",
            ).as_data()
        )
    if change == "unknown-discriminator":
        data["action_kind"] = "retired_effect"
    elif change == "missing-discriminator":
        del data["action_kind"]
    elif change == "non-text-discriminator":
        data["action_kind"] = 7
    elif change == "truncated-body":
        del data["body"]
    return data


STORED_INPUTS = [
    "incomplete-fiscal",
    "another-legacy-kind",
    "unknown-discriminator",
    "missing-discriminator",
    "non-text-discriminator",
    "truncated-body",
]


@pytest.mark.parametrize("change", STORED_INPUTS)
@pytest.mark.parametrize("command", ["approve", "revalidate-system"])
def test_a_stored_input_that_contradicts_its_row_is_an_integrity_refusal(
    world: StorageWorld, change: str, command: str
) -> None:
    row = fiscal_proposal(
        world, blob=_waiver_blob(world, change), kind=ActionKind.REQUEST_WAIVER
    )
    graph = world.graph
    before = _state(world.tenant_id, row)
    calls: dict[str, Callable[[], object]] = {
        "approve": lambda: approve(graph.actor, row.pk, expected_version=row.version),
        "revalidate-system": lambda: revalidate(None, row.pk),
    }
    outcome, statements = _attempt(world.tenant_id, calls[command])
    assert isinstance(outcome, cycle_errors.ProposalIntegrityError), outcome
    _no_dml(statements)
    assert _state(world.tenant_id, row) == before


REVISION_REFUSALS = {
    "invalid-id": ("apps.cycles.approval_views", "INVALID_REVISION_ID"),
    "truncated-body": ("apps.cycles.effects.stored", "INTEGRITY_MESSAGE"),
    "conflict": (SERVICE, "CONFLICT_MESSAGE"),
}


@pytest.mark.parametrize("predecessor", list(REVISION_REFUSALS))
@pytest.mark.parametrize("method", ["get", "post"])
def test_the_revision_route_refuses_a_broken_or_conflicted_predecessor(
    settings: SettingsWrapper, world: StorageWorld, predecessor: str, method: str
) -> None:
    """The shared refusal page with its way back; nothing is copied or written."""
    settings.ALLOWED_HOSTS = [".localhost", "localhost"]
    if predecessor == "truncated-body":
        row = fiscal_proposal(
            world,
            blob=_waiver_blob(world, "truncated-body"),
            kind=ActionKind.REQUEST_WAIVER,
        )
    else:
        row = legacy_proposal(world)
        if predecessor == "conflict":
            marker(row, business_intent_key=OTHER_INTENT)
    graph = world.graph
    with tenant_context(world.tenant_id):
        cycle = ServiceCycle.objects.get(pk=row.cycle_id)
    before = _state(world.tenant_id, row)
    named = "nao-e-uma-versao" if predecessor == "invalid-id" else row.pk
    url = reverse("proposal-create", args=[cycle.pk]) + f"?revisao_de={named}"
    session = _session_for(graph.staff, f"{graph.tenant.slug}.localhost")
    session.raise_request_exception = False
    response = (
        session.get(url)
        if method == "get"
        else session.post(url, {"expected_version": cycle.version})
    )
    assert_readable_refusal(
        response,
        status=422,
        reason=part_api(*REVISION_REFUSALS[predecessor]),
        back=reverse("cycle-detail", args=[cycle.pk]),
    )
    assert _state(world.tenant_id, row) == before


def _bound_notice(slug: str) -> tuple[CompletionSetup, ActionProposal]:
    """An approved, exactly executed email in a cycle that is ready to complete."""
    setup = completion_setup(slug)
    graph = setup.graph
    with tenant_context(graph.tenant.pk):
        contact = ClientContact.objects.create(
            tenant=graph.tenant,
            client=graph.client,
            name="Synthetic recipient",
            email="recipient@example.test",
        )
        cycle = ServiceCycle.objects.get(pk=setup.cycle.pk)
        notice = propose(
            graph.staff,
            cycle.pk,
            ProposalDraft(
                ProposalInput(
                    action_kind=ActionKind.EMAIL_NOTICE,
                    step_key="bound-notice",
                    recipient_ids=(contact.pk,),
                    subject="Aviso",
                    body="Aviso aprovado.",
                ),
                timezone.now() + timedelta(days=1),
            ),
            expected_version=cycle.version,
        )
        notice = approve(
            graph.actor, notice.pk, expected_version=notice.version
        ).proposal
        cycle.refresh_from_db()
        capture_index(graph.actor, cycle.pk, expected_version=cycle.version)
    marker(notice)
    return setup, notice


@pytest.mark.parametrize("operation", ["apply", "freeze"])
def test_completion_refuses_a_genuinely_exact_receipt_of_another_operation(
    operation: str,
) -> None:
    setup, notice = _bound_notice(f"bound-{operation}")
    outcome, statements = _attempt(
        notice.tenant_id, _consume(setup.graph.actor, operation, notice)
    )
    assert isinstance(outcome, cycle_errors.ProposalIntegrityError), outcome
    _no_dml(statements)


# R2, M16 (22-05b4): the outbox refuses a crossed or broken claim with its own pre-start
# code, read from the same locked state, and the next good claim is still sent.


def _second_notice(setup: ApprovalGraph) -> ActionProposal:
    """Another notice of the same cycle, approved and queued."""
    graph = setup.graph
    cycle = ServiceCycle.objects.get(pk=setup.cycle.pk)
    contact = ClientContact.objects.create(
        tenant=graph.tenant,
        client=graph.client,
        name="Second recipient",
        email="second@example.test",
    )
    second = propose(
        graph.staff,
        cycle.pk,
        ProposalDraft(
            ProposalInput(
                action_kind=ActionKind.EMAIL_NOTICE,
                step_key="notice-two",
                recipient_ids=(contact.pk,),
                subject="Segundo aviso",
                body="Segundo aviso aprovado.",
            ),
            timezone.now() + timedelta(days=1),
        ),
        expected_version=cycle.version,
    )
    second = approve(graph.actor, second.pk, expected_version=second.version).proposal
    return execute(graph.actor, second.pk, expected_version=second.version).proposal


class Dispatched(NamedTuple):
    """One outbox pass: the refused claim, the next one, and the row that stays put."""

    bad: OutboundMessage
    good: OutboundMessage
    referenced: ActionProposal | None
    before: tuple[object, ...] | None


def _dispatch_bad_then_good(
    settings: SettingsWrapper,
    slug: str,
    target: Callable[
        [ApprovalGraph, ActionProposal],
        tuple[dict[str, object], ActionProposal | None],
    ],
) -> Dispatched:
    """Queue the case's claim just ahead of a good one, then run one outbox pass.

    `target` turns the executed notice's claim into the case and names the proposal
    whose state must not move. A refused claim must never escape the batch.
    """
    settings.DELIVERY_PAUSED = False
    setup = reviewable(slug)
    graph = setup.graph
    tenant = graph.tenant.pk
    with tenant_context(tenant):
        first = execute(
            graph.actor, setup.proposal.pk, expected_version=setup.proposal.version
        ).proposal
        bad = OutboundMessage.objects.get(proposal_id=first.pk)
        good = OutboundMessage.objects.get(proposal_id=_second_notice(setup).pk)
    changes, referenced = target(setup, first)
    with tenant_context(tenant):
        OutboundMessage.objects.filter(pk=bad.pk).update(
            next_attempt_at=good.next_attempt_at - timedelta(seconds=1), **changes
        )
    before = _state(tenant, referenced)[:3] if referenced is not None else None
    mail.outbox.clear()
    crashed: object = None
    try:
        dispatch_tenant(str(tenant))
    except Exception as error:  # noqa: BLE001 - the outcome is the assertion
        crashed = error
    assert crashed is None, crashed
    with tenant_context(tenant):
        bad.refresh_from_db()
        good.refresh_from_db()
    return Dispatched(bad, good, referenced, before)


def _refused_then_identified(dispatched: Dispatched, code: str) -> None:
    """Cancelled with `code` before any start; only the next claim reached SMTP."""
    bad, good, referenced, before = dispatched
    with tenant_context(bad.tenant_id):
        started = CycleEvent.objects.filter(
            type="proposal.dispatch_started", payload__message_id=str(bad.pk)
        ).exists()
    assert (bad.state, bad.last_error_code) == (MessageState.CANCELLED, code)
    assert bad.send_started_at is None
    assert started is False
    assert good.send_started_at is not None
    assert [message.to for message in mail.outbox] == [good.recipients_json]
    if referenced is not None:
        assert _state(bad.tenant_id, referenced)[:3] == before


CROSSED = {
    "notice-as-publication": "effect_kind_mismatch",
    # Revalidating this proposal would invalidate it: the operation check comes first.
    "stale-notice-as-publication": "effect_kind_mismatch",
    # 22-06a: a recognized kind with no effect yet is its own pre-start code.
    "fiscal-proposal": "effect_unavailable",
    "malformed-proposal": "proposal_integrity",
    "mixed-history": "execution_conflict",
}


def _crossed(
    case: str, setup: ApprovalGraph, first: ActionProposal
) -> tuple[dict[str, object], ActionProposal]:
    graph = setup.graph
    if case == "fiscal-proposal":
        return {"proposal_id": stored_row(graph, setup.cycle, RowShape()).pk}, first
    if case == "malformed-proposal":
        broken = stored_row(
            graph,
            setup.cycle,
            RowShape(kind=ActionKind.EMAIL_NOTICE, blob=_email_blob(setup)),
            ProposalState.APPROVED,
        )
        return {"proposal_id": broken.pk}, first
    if case == "mixed-history":
        marker(first, business_intent_key=OTHER_INTENT)
        return {}, first
    if case.startswith("stale"):
        with tenant_context(graph.tenant.pk):
            ClientContact.objects.filter(pk=setup.contact.pk).update(
                email="changed-recipient@example.test"
            )
    return {"kind": "approved_publication_notice"}, first


@pytest.mark.parametrize("case", list(CROSSED))
def test_a_crossed_or_broken_claim_is_cancelled_before_start_and_the_next_is_sent(
    settings: SettingsWrapper, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    if case == "fiscal-proposal":
        monkeypatch.delitem(
            build.FISCAL_EFFECTS, ActionKind.FISCAL_MANIFESTATION, raising=False
        )
    dispatched = _dispatch_bad_then_good(
        settings, f"crossed-{case}", lambda setup, first: _crossed(case, setup, first)
    )
    _refused_then_identified(dispatched, CROSSED[case])


# 22-06a. A stored fiscal proposal: the reopening neither invalidates nor skips it as a
# pending sibling, and authorization still comes before its kind is disclosed.


def test_a_reopening_with_a_pending_fiscal_sibling_attempts_no_write(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delitem(
        build.FISCAL_EFFECTS, ActionKind.FISCAL_MANIFESTATION, raising=False
    )
    setup, reviewer, decided, cycle = _reopening("fiscal-sibling-no-dml")
    sibling = stored_row(setup.graph, cycle, RowShape())
    tenant = cycle.tenant_id
    before = _state(tenant, sibling)
    outcome, statements = _attempt(
        tenant,
        lambda: execute(reviewer, decided.pk, expected_version=decided.version),
    )
    assert isinstance(outcome, ValidationError), outcome
    assert outcome.code == REFUSAL
    _no_dml(statements)
    assert _state(tenant, sibling) == before
    with tenant_context(tenant):
        after = ServiceCycle.objects.get(pk=cycle.pk)
    assert (after.state, after.amendment, after.version) == (
        cycle.state,
        cycle.amendment,
        cycle.version,
    )


def test_the_reopening_keeps_its_own_sibling_check(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A direct domain call past the executor still meets _reopen's own refusal."""
    monkeypatch.delitem(
        build.FISCAL_EFFECTS, ActionKind.FISCAL_MANIFESTATION, raising=False
    )
    setup, reviewer, decided, cycle = _reopening("fiscal-sibling-defensive")
    stored_row(setup.graph, cycle, RowShape())
    marker(decided)
    outcome, _statements = _attempt(
        cycle.tenant_id, _consume(reviewer, "apply", decided)
    )
    assert isinstance(outcome, ValidationError), outcome
    assert outcome.code == REFUSAL
    with tenant_context(cycle.tenant_id):
        after = ServiceCycle.objects.get(pk=cycle.pk)
    assert (after.state, after.amendment) == (cycle.state, cycle.amendment)


# The five human commands and an assigned non-reviser, shared with
# test_execution_evidence's D1, A1-A3 and A5 witnesses (moved from there byte for byte).

D1_COMMANDS = ["approve", "reject", "cancel", "revalidate", "execute"]


def _d1_call(name: str, actor: User, row: ActionProposal) -> Callable[[], object]:
    return {
        "approve": lambda: approve(actor, row.pk, expected_version=row.version),
        "reject": lambda: reject(
            actor, row.pk, expected_version=row.version, reason="Não."
        ),
        "cancel": lambda: cancel(actor, row.pk, expected_version=row.version),
        "revalidate": lambda: revalidate(actor, row.pk),
        "execute": lambda: execute(actor, row.pk, expected_version=row.version),
    }[name]


def _assigned_staff(graph: CycleSetup, slug: str) -> User:
    """Assigned to the client; neither the row's initiator nor the policy owner."""
    with tenant_context(graph.tenant.pk):
        user = User.objects.create_user(email=f"{slug}-{uuid4().hex[:6]}@example.test")
        Membership.objects.create(
            tenant=graph.tenant, user=user, role=TenantRole.STAFF_ACCOUNTANT
        )
        ClientAssignment.objects.create(
            tenant=graph.tenant, client=graph.client, user=user
        )
    return user


@pytest.mark.parametrize("command", D1_COMMANDS)
def test_an_unassigned_actor_cannot_tell_a_stored_row_from_a_missing_one(
    world: StorageWorld, command: str
) -> None:
    state = ProposalState.APPROVED if command == "execute" else ProposalState.AWAITING
    row = fiscal_proposal(world, state)
    missing = ActionProposal(pk=uuid4(), version=1)
    graph = world.graph
    with tenant_context(world.tenant_id):
        outsider = User.objects.create_user(email=f"a1-fiscal-{command}@example.test")
        Membership.objects.create(
            tenant=graph.tenant, user=outsider, role=TenantRole.STAFF_ACCOUNTANT
        )
    tenant = world.tenant_id
    before = _state(tenant, row)
    seen, seen_sql = _attempt(tenant, _d1_call(command, outsider, row))
    absent, absent_sql = _attempt(tenant, _d1_call(command, outsider, missing))
    assert isinstance(seen, Http404), seen
    assert isinstance(absent, Http404), absent
    _no_dml(seen_sql + absent_sql)
    assert _state(tenant, row) == before


def test_the_system_path_skips_the_portfolio_check(
    world: StorageWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The trusted dispatcher reads as no one; an unassigned initiator is moot."""
    monkeypatch.delitem(
        build.FISCAL_EFFECTS, ActionKind.FISCAL_MANIFESTATION, raising=False
    )
    row = fiscal_proposal(world)
    graph = world.graph
    with tenant_context(world.tenant_id):
        ClientAssignment.objects.filter(client=graph.client, user=graph.staff).delete()
    outcome, statements = _attempt(world.tenant_id, lambda: revalidate(None, row.pk))
    assert isinstance(outcome, ValidationError), outcome
    assert outcome.code == REFUSAL
    _no_dml(statements)


def test_a_revision_by_someone_who_may_not_revise_learns_nothing(
    world: StorageWorld,
) -> None:
    spec = waiver_inputs(world)
    with tenant_context(world.tenant_id):
        cycle = ServiceCycle.objects.get(pk=world.capture.setup.cycle.pk)
    row = fiscal_proposal(world, intent=_intent(cycle, spec))
    other = _assigned_staff(world.graph, "a3-fiscal")
    before = _state(world.tenant_id, row)
    outcome, statements = _attempt(
        world.tenant_id,
        lambda: propose(
            other,
            cycle.pk,
            ProposalDraft(
                spec,
                timezone.now() + timedelta(hours=72),
                previous_id=row.pk,
                previous_version=row.version,
            ),
            expected_version=cycle.version,
        ),
    )
    assert isinstance(outcome, PermissionDenied), outcome
    _no_dml(statements)
    assert _state(world.tenant_id, row) == before
