"""An execution marker is exact, absent or conflicting; only an exact one is proof.

AXRM-022 22-05b1 (classification and evidence readers). The exact foreign key binds a
marker to its proposal, revision and digest but not to its kind, cycle or business
intent, so every reader compares all eight fields: tenant, client, cycle, proposal,
revision, digest, intent and kind. A conflicting marker is neither proof of execution
nor permission to run the effect again.
"""

from __future__ import annotations

import hashlib
from datetime import timedelta
from typing import TYPE_CHECKING

import pytest
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from apps.core.tenancy import tenant_context
from apps.cycles.completion_checks import completion_items
from apps.cycles.display_completion import display_completion_items
from apps.cycles.display_reads import load_cycle_detail
from apps.cycles.effects.executors import execute
from apps.cycles.effects.guards import actions_terminal, effects_started
from apps.cycles.effects.inputs import ProposalDraft, ProposalInput
from apps.cycles.effects.manifest import ActionKind
from apps.cycles.models import (
    ActionExecution,
    ActionProposal,
    ClientPublication,
    EvidenceRequest,
    ProposalState,
    PublicationState,
    RequestState,
    ServiceCycle,
)
from apps.cycles.services.approvals import approve, propose, revalidate
from apps.cycles.services.requests import waive_request
from tests.browser.harness import mfa_session_cookie
from tests.cycles.publication_fixtures import publication_graph
from tests.cycles.test_approval_revocation import reviewable
from tests.integrations.ciencia_storage_rows import legacy_proposal, storage_world
from tests.support import enrol_totp

if TYPE_CHECKING:
    from pathlib import Path

    from pytest_django.fixtures import SettingsWrapper

    from tests.cycles.approval_fixtures import ApprovalGraph
    from tests.cycles.publication_fixtures import PublicationGraph
    from tests.integrations.ciencia_storage_rows import StorageWorld

pytestmark = pytest.mark.django_db(transaction=True)

OTHER_INTENT = hashlib.sha256(b"axrm022-another-intent").hexdigest()


def marker(proposal: ActionProposal, **changes: object) -> ActionExecution:
    """A marker copying the proposal's eight fields, except the ones changed."""
    fields: dict[str, object] = {
        "tenant_id": proposal.tenant_id,
        "client_id": proposal.client_id,
        "cycle_id": proposal.cycle_id,
        "proposal": proposal,
        "proposal_revision": proposal.revision,
        "digest": proposal.digest,
        "business_intent_key": proposal.business_intent_key,
        "action_kind": proposal.action_kind,
        "executed_by_id": proposal.initiator_id,
    }
    fields.update(changes)
    with tenant_context(proposal.tenant_id):
        return ActionExecution.objects.create(**fields)


def wrong_kind(proposal: ActionProposal) -> str:
    return (
        ActionKind.EMAIL_NOTICE
        if proposal.action_kind == ActionKind.REQUEST_WAIVER
        else ActionKind.REQUEST_WAIVER
    )


@pytest.fixture
def world(
    settings: SettingsWrapper, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> StorageWorld:
    return storage_world(settings, tmp_path, monkeypatch)


def _session(setup: ApprovalGraph, settings: SettingsWrapper) -> Client:
    settings.ALLOWED_HOSTS = [".localhost", "localhost"]
    enrol_totp(setup.graph.actor)
    host = f"{setup.graph.tenant.slug}.localhost"
    client = Client(SERVER_NAME=host)
    cookie = mfa_session_cookie(setup.graph.actor, f"http://{host}/")
    client.cookies[cookie["name"]] = cookie["value"]
    return client


@pytest.mark.parametrize("state", ["awaiting", "approved"])
def test_the_card_shows_no_effect_for_a_conflicting_marker(
    settings: SettingsWrapper, state: str
) -> None:
    setup = reviewable(f"marker-card-{state}")
    proposal = setup.proposal
    if state == "awaiting":
        with tenant_context(setup.graph.tenant.pk):
            proposal = propose(
                setup.graph.actor,
                setup.cycle.pk,
                ProposalDraft(
                    ProposalInput.from_data(proposal.input_spec),
                    proposal.expires_at,
                    previous_id=proposal.pk,
                    previous_version=proposal.version,
                ),
                expected_version=ServiceCycle.objects.get(pk=setup.cycle.pk).version,
            )
        assert proposal.state == ProposalState.AWAITING
    marker(proposal, action_kind=wrong_kind(proposal))
    response = _session(setup, settings).get(
        reverse("approval-card", args=[proposal.pk])
    )
    assert response.status_code == 200
    assert response.context["execution"] is None
    assert response.context["may_execute"] is False
    assert 'value="execute"' not in response.content.decode()


def test_the_card_shows_an_exact_marker_as_the_effect(
    settings: SettingsWrapper,
) -> None:
    setup = reviewable("marker-card-exact")
    proposal = setup.proposal
    receipt = marker(proposal)
    response = _session(setup, settings).get(
        reverse("approval-card", args=[proposal.pk])
    )
    assert response.status_code == 200
    shown = response.context["execution"]
    assert (shown.pk, shown.executed_at) == (receipt.pk, receipt.executed_at)
    assert response.context["may_execute"] is False


def _blockers(setup: ApprovalGraph, view: str) -> set[str]:
    with tenant_context(setup.graph.tenant.pk):
        cycle = ServiceCycle.objects.get(pk=setup.cycle.pk)
        if view == "locked":
            return {item.key for item in completion_items(cycle)}
        reads = load_cycle_detail(setup.graph.actor, cycle.pk)
        return {item.key for item in display_completion_items(reads)}


@pytest.mark.parametrize("view", ["locked", "displayed"])
def test_a_wrong_kind_marker_leaves_the_action_blocker_visible(view: str) -> None:
    setup = reviewable(f"marker-blocker-{view}")
    proposal = setup.proposal
    marker(proposal, action_kind=wrong_kind(proposal))
    assert f"actions:{proposal.pk}:{proposal.version}" in _blockers(setup, view)


@pytest.mark.parametrize("view", ["locked", "displayed"])
def test_an_exact_marker_clears_the_action_blocker(view: str) -> None:
    """Control: an exact marker settles the action on both readers."""
    setup = reviewable(f"marker-cleared-{view}")
    proposal = setup.proposal
    marker(proposal)
    assert not any(
        key.startswith(f"actions:{proposal.pk}:") for key in _blockers(setup, view)
    )


@pytest.mark.parametrize("exact", [False, True], ids=["wrong-kind", "exact"])
def test_only_an_exact_marker_decides_an_action(exact: bool) -> None:
    setup = reviewable(f"marker-terminal-{exact}")
    proposal = setup.proposal
    marker(proposal, **({} if exact else {"action_kind": wrong_kind(proposal)}))
    with tenant_context(setup.graph.tenant.pk):
        decided = actions_terminal(ServiceCycle.objects.get(pk=setup.cycle.pk))
    assert decided is exact


@pytest.mark.parametrize("exact", [False, True], ids=["other-intent", "exact"])
def test_only_an_exact_marker_starts_an_effect(
    world: StorageWorld, exact: bool
) -> None:
    proposal = legacy_proposal(world)
    marker(proposal, **({} if exact else {"business_intent_key": OTHER_INTENT}))
    with tenant_context(world.tenant_id):
        started = effects_started(ServiceCycle.objects.get(pk=proposal.cycle_id))
    assert started is exact


def _waived(world: StorageWorld, *, exact: bool) -> EvidenceRequest:
    """Approve the legacy waiver; run it for real, or waive beside a wrong marker."""
    proposal = legacy_proposal(world)
    graph = world.graph
    with tenant_context(world.tenant_id):
        approved = approve(
            graph.actor, proposal.pk, expected_version=proposal.version
        ).proposal
        if exact:
            assert execute(
                graph.staff, approved.pk, expected_version=approved.version
            ).executed
        else:
            request = EvidenceRequest.objects.get(pk=world.capture.setup.request.pk)
            waive_request(
                graph.staff,
                request.pk,
                reason="Synthetic reason",
                expected_version=request.version,
            )
    if not exact:
        marker(approved, business_intent_key=OTHER_INTENT)
    with tenant_context(world.tenant_id):
        request = EvidenceRequest.objects.get(pk=world.capture.setup.request.pk)
    assert request.state == RequestState.WAIVED
    return request


@pytest.mark.parametrize("view", ["locked", "displayed"])
@pytest.mark.parametrize("exact", [False, True], ids=["other-intent", "exact"])
def test_only_an_exact_receipt_validates_a_waiver(
    world: StorageWorld, view: str, exact: bool
) -> None:
    request = _waived(world, exact=exact)
    with tenant_context(world.tenant_id):
        if view == "locked":
            cycle = ServiceCycle.objects.get(pk=request.cycle_id)
            valid = f"requests:{request.pk}:{request.version}" not in {
                item.key for item in completion_items(cycle)
            }
        else:
            reads = load_cycle_detail(world.graph.actor, request.cycle_id)
            valid = request.pk in reads.valid_waivers
    assert valid is exact


def _withdrawal(world: PublicationGraph) -> ActionProposal:
    """Publish for real, then approve a withdrawal of that publication."""
    graph = world.graph
    with tenant_context(graph.tenant.pk):
        assert execute(
            graph.actor, world.proposal.pk, expected_version=world.proposal.version
        ).executed
        cycle = ServiceCycle.objects.get(pk=world.cycle.pk)
        proposal = propose(
            graph.staff,
            cycle.pk,
            ProposalDraft(
                ProposalInput(
                    action_kind=ActionKind.CLIENT_PUBLICATION,
                    step_key="publication-withdrawal",
                    recipient_ids=(world.contact.pk,),
                    subject="Retirada dos documentos",
                    body="Os documentos foram retirados.",
                    withdraw_publication_id=world.proposal.pk,
                    reason="Documento substituído.",
                ),
                timezone.now() + timedelta(days=1),
            ),
            expected_version=cycle.version,
        )
        return approve(
            graph.actor, proposal.pk, expected_version=proposal.version
        ).proposal


@pytest.mark.parametrize("exact", [False, True], ids=["wrong-kind", "exact"])
def test_a_withdrawal_is_rebuilt_as_applied_only_from_its_exact_marker(
    exact: bool,
) -> None:
    """Only this proposal's exact marker re-proves the already withdrawn target.

    A wrong-kind receipt is not proof, so the withdrawal is not executable. (Refusing
    that conflict before any write is the commands' fence, a later part.)
    """
    world = publication_graph(f"marker-withdrawal-{exact}")
    proposal = _withdrawal(world)
    with tenant_context(world.graph.tenant.pk):
        target = ClientPublication.objects.get(pk=world.proposal.pk)
        ClientPublication.objects.filter(pk=target.pk).update(
            state=PublicationState.WITHDRAWN,
            withdrawn_at=timezone.now(),
            version=target.version + 1,
        )
    marker(proposal, **({} if exact else {"action_kind": ActionKind.EMAIL_NOTICE}))
    with tenant_context(world.graph.tenant.pk):
        assert revalidate(None, proposal.pk).executable is exact
