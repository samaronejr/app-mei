"""Execution-evidence integrity at the readers (22-05b1) and commands (22-05b2a).

Each witness names its inventory row (`.evidence/AXRM-022-p05b-inventory-v2.md`, sha256
8dbd6145...): typed stored selections and money, the whole-evidence waiver proof, the
observation-selection reader, the frozen operation label, the one-statement exact
receipt and the operator copy. Controls are marked; every other case asserts behaviour
the parent lacks.
"""

from __future__ import annotations

import ast
import hashlib
import json
from dataclasses import replace
from datetime import timedelta
from pathlib import Path as FilePath
from typing import TYPE_CHECKING
from uuid import UUID, uuid4

import pytest
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import connection
from django.http import Http404
from django.template.loader import render_to_string
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from apps.accounts.models import User
from apps.authz.support import SupportContext, current_support
from apps.clients.models import ClientAssignment
from apps.core.identifiers import uuid7
from apps.core.tenancy import tenant_context
from apps.cycles import bulk_views
from apps.cycles import errors as cycle_errors
from apps.cycles.bulk import BulkItem, BulkKind
from apps.cycles.bulk_contracts import Selection
from apps.cycles.completion_checks import completion_items
from apps.cycles.completion_sources import source_subjects
from apps.cycles.display_completion import display_completion_items
from apps.cycles.display_reads import load_cycle_detail
from apps.cycles.effects.build import initiation_capability
from apps.cycles.effects.guards import effects_started
from apps.cycles.effects.inputs import MoneyBinding, ProposalInput
from apps.cycles.effects.manifest import ActionKind, canonicalize
from apps.cycles.evidence_index import capture_index
from apps.cycles.models import (
    ActionProposal,
    Approval,
    CycleState,
    EvidenceRequest,
    ProposalState,
    ServiceCycle,
)
from apps.cycles.services.approvals import approve, cancel, reject
from apps.cycles.services.bulk import preview_bulk
from apps.cycles.services.completion import propose_reopen
from apps.cycles.services.cycle import open_cycle, transition_cycle
from apps.cycles.services.requests import waive_request
from apps.cycles.tasks import run_bulk_operation
from apps.delivery.errors import IntentConflict
from apps.tenants.models import Membership, TenantRole
from tests.authz.test_support_grant import _grant_for, _staff
from tests.briefing.provider_fixtures import second_client
from tests.cycles.approval_fixtures import approval_graph
from tests.cycles.bulk_history import (
    _as_eligible_before_this_part,
    _queued_before_this_part,
)
from tests.cycles.completion_fixtures import (
    approved_completion,
    close_cycle,
    completion_setup,
)
from tests.cycles.cycle_fixtures import PERIOD
from tests.cycles.test_approval_revocation import reviewable
from tests.cycles.test_execution_marker_kind import OTHER_INTENT, _session, marker
from tests.cycles.test_marker_states import (
    _attempt,
    _email_blob,
    _no_dml,
    _occupied,
    _state,
    part_api,
)
from tests.integrations.ciencia_storage_rows import (
    RowShape,
    legacy_proposal,
    storage_world,
    stored_row,
)
from tests.isolation.axorim_seed import make_seed_context, seed_model
from tests.ui.refusal_contract import assert_readable_refusal

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from pytest_django.fixtures import SettingsWrapper

    from tests.cycles.approval_fixtures import ApprovalGraph
    from tests.cycles.cycle_fixtures import CycleSetup
    from tests.integrations.ciencia_storage_rows import StorageWorld

pytestmark = pytest.mark.django_db(transaction=True)

MARKERS = "apps.cycles.effects.markers"
INTEGRITY = ("apps.cycles.errors", "ProposalIntegrityError")


@pytest.fixture
def world(
    settings: SettingsWrapper, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> StorageWorld:
    return storage_world(settings, tmp_path, monkeypatch)


def copy_row(
    source: ActionProposal,
    *,
    blob: dict[str, object] | None = None,
    evidence: list[object] | None = None,
    kind: str | None = None,
) -> ActionProposal:
    """A new frozen row with the source's exact manifest (re-keyed), any input blob.

    `input_spec` is immutable once stored (cycles 0012), so a damaged stored input is
    always a separate row; its bytes name its own identity (cycles_frozen_proposal).
    """
    with tenant_context(source.tenant_id):
        pk = uuid7()
        key = hashlib.sha256(f"copy:{pk}".encode()).hexdigest()
        data = json.loads(bytes(source.manifest_bytes))
        data["proposal_id"] = str(pk)
        data["business_intent_key"] = key
        if evidence is not None:
            data["evidence"] = evidence
        if kind is not None:
            data["action_kind"] = kind
        body = canonicalize(data)
        return ActionProposal.objects.create(
            pk=pk,
            tenant_id=source.tenant_id,
            client_id=source.client_id,
            cycle_id=source.cycle_id,
            initiator_id=source.initiator_id,
            revision=source.revision,
            business_intent_key=key,
            action_kind=kind or source.action_kind,
            input_spec=blob if blob is not None else source.input_spec,
            manifest_bytes=body,
            digest=hashlib.sha256(body).hexdigest(),
            state=source.state,
            expires_at=source.expires_at,
            approved_at=source.approved_at,
        )


def copy_approval(row: ActionProposal, source: Approval) -> Approval:
    """The source decision, bound to the copied row."""
    values = {
        field.attname: getattr(source, field.attname)
        for field in Approval._meta.concrete_fields
        if not field.primary_key
    }
    values.update(proposal_id=row.pk, digest=row.digest, proposal_revision=row.revision)
    with tenant_context(row.tenant_id):
        return Approval.objects.create(**values)


# D7: genuine and decided-at-execution are the positive controls.
WAIVERS = {
    "genuine": True,
    "json-string": False,
    "json-object": False,
    "null": False,
    "wrong-discriminator": False,
    "malformed-frozen": False,
    "good-then-bad": False,
    "decided-at-execution": True,
    "decided-after-execution": False,
    "expiry-at-execution": False,
    "exact-plus-contradictory": False,
}


def _selections(request: EvidenceRequest) -> dict[str, dict[str, object]]:
    return {
        "json-string": {"evidence_requests": str(request.pk)},
        "json-object": {"evidence_requests": {str(request.pk): 1}},
        "null": {"evidence_requests": None},
        "wrong-discriminator": {"action_kind": ActionKind.EMAIL_NOTICE},
    }


def _frozen(frozen: list[dict[str, object]]) -> dict[str, list[object]]:
    return {
        "malformed-frozen": [
            {key: value for key, value in frozen[0].items() if key != "revision"}
        ],
        "good-then-bad": [frozen[0], {**frozen[0], "request_id": "not-a-uuid"}],
    }


def _waiver_case(world: StorageWorld, case: str) -> EvidenceRequest:
    """One approved waiver; the case decides the row, decision and receipt read."""
    graph = world.graph
    proposal = legacy_proposal(world)
    with tenant_context(world.tenant_id):
        approved = approve(
            graph.actor, proposal.pk, expected_version=proposal.version
        ).proposal
        decision = Approval.objects.get(proposal=approved)
        request = EvidenceRequest.objects.get(pk=world.capture.setup.request.pk)
        waive_request(
            graph.staff,
            request.pk,
            reason="Synthetic reason",
            expected_version=request.version,
        )
        request.refresh_from_db()
    frozen = json.loads(bytes(approved.manifest_bytes))["evidence"]
    blob = {**approved.input_spec, **_selections(request).get(case, {})}
    evidence = _frozen(frozen).get(case)
    decided = decision.decided_at
    executed = {
        "decided-at-execution": decided,
        "decided-after-execution": decided - timedelta(minutes=1),
        "expiry-at-execution": decision.expires_at,
    }.get(case, decided + timedelta(minutes=1))
    row = copy_row(approved, blob=blob, evidence=evidence)
    copy_approval(row, decision)
    marker(row, executed_at=executed)
    if case == "exact-plus-contradictory":
        marker(row, business_intent_key=OTHER_INTENT, executed_at=executed)
    return request


@pytest.mark.parametrize("reader", ["locked", "displayed"])
@pytest.mark.parametrize("case", list(WAIVERS))
def test_d7_a_waiver_is_proved_only_by_whole_typed_evidence(
    world: StorageWorld, case: str, reader: str
) -> None:
    request = _waiver_case(world, case)
    key = f"requests:{request.pk}:{request.version}"
    crashed: object = None
    with tenant_context(world.tenant_id):
        cycle = ServiceCycle.objects.get(pk=request.cycle_id)
        try:
            if reader == "locked":
                blocked = {item.key for item in completion_items(cycle)}
            else:
                reads = load_cycle_detail(world.graph.actor, cycle.pk)
                blocked = {item.key for item in display_completion_items(reads)}
        except Exception as error:  # noqa: BLE001 - a bad receipt must not crash
            crashed, blocked = error, set()
    assert crashed is None, crashed
    assert (key not in blocked) is WAIVERS[case]


def test_d8_damaged_observations_refuse_a_command_without_writing() -> None:
    setup = completion_setup("d8-command")
    graph = setup.graph
    with tenant_context(graph.tenant.pk):
        cycle = ServiceCycle.objects.get(pk=setup.cycle.pk)
    stored_row(graph, cycle, RowShape(kind=ActionKind.EMAIL_NOTICE, blob={}))
    with tenant_context(graph.tenant.pk):
        cycle.refresh_from_db()
    outcome, statements = _attempt(
        graph.tenant.pk,
        lambda: capture_index(graph.actor, cycle.pk, expected_version=cycle.version),
    )
    assert isinstance(outcome, cycle_errors.IllegalTransition), outcome
    assert isinstance(outcome, part_api(*INTEGRITY)), outcome
    _no_dml(statements)


def test_d8_damaged_observations_show_the_index_as_not_current() -> None:
    setup = completion_setup("d8-display")
    graph = setup.graph
    with tenant_context(graph.tenant.pk):
        cycle = ServiceCycle.objects.get(pk=setup.cycle.pk)
        capture_index(graph.actor, cycle.pk, expected_version=cycle.version)
        assert load_cycle_detail(graph.actor, cycle.pk).index_current is True
    stored_row(graph, cycle, RowShape(kind=ActionKind.EMAIL_NOTICE, blob={}))
    crashed: object = None
    with tenant_context(graph.tenant.pk):
        try:
            current = load_cycle_detail(graph.actor, cycle.pk).index_current
        except Exception as error:  # noqa: BLE001 - the page must still render
            crashed, current = error, None
    assert crashed is None, crashed
    assert current is False


def test_d8_an_empty_input_spec_seed_reads_without_keyerror() -> None:
    """The isolation seed stores `input_spec={}` (tests/isolation/axorim_seed.py).

    That is damaged history, not an empty selection: reading the cycle's sources
    refuses it as an integrity error, never with a KeyError.
    """
    context = make_seed_context("d8-seed", "d8a")
    with tenant_context(context.tenant.id):
        proposal = seed_model(ActionProposal, context)
    assert isinstance(proposal, ActionProposal)
    assert proposal.input_spec == {}
    outcome, _statements = _attempt(
        context.tenant.id,
        lambda: source_subjects(ServiceCycle.objects.get(pk=proposal.cycle_id)),
    )
    assert isinstance(outcome, cycle_errors.IllegalTransition), outcome
    assert isinstance(outcome, part_api(*INTEGRITY)), outcome


LINK = UUID("01960000-0000-7000-8000-000000000001")
# D9: scale 10 stays valid (control); no new maximum.
MONEY = {
    "negative-scale": (-1, "ROUND_HALF_EVEN", False),
    "unknown-rounding": (2, "ROUND_SIDEWAYS", False),
    "scale-ten": (10, "ROUND_HALF_EVEN", True),
}


def _money_spec(scale: int, rounding: str) -> ProposalInput:
    return ProposalInput(
        action_kind=ActionKind.EMAIL_NOTICE,
        step_key="d9",
        recipient_ids=(uuid4(),),
        subject="Valor",
        body="Valor apurado.",
        money=(MoneyBinding(LINK, "valor_total", "BRL", scale, rounding),),
    )


@pytest.mark.parametrize("case", list(MONEY))
def test_d9_a_new_draft_refuses_an_invalid_money_binding(case: str) -> None:
    scale, rounding, valid = MONEY[case]
    outcome: object = None
    try:
        _money_spec(scale, rounding).validate()
    except ValidationError as error:
        outcome = error
    if valid:
        assert outcome is None, outcome
    else:
        assert isinstance(outcome, ValidationError), outcome


def test_d9_a_new_draft_refuses_a_numeric_non_integer_scale() -> None:
    binding = MoneyBinding(LINK, "valor_total", "BRL", 2.5, "ROUND_HALF_EVEN")  # type: ignore[arg-type]
    spec = replace(_money_spec(2, "ROUND_HALF_EVEN"), money=(binding,))
    outcome: object = None
    try:
        spec.validate()
    except ValidationError as error:
        outcome = error
    assert isinstance(outcome, ValidationError), outcome


def test_d9_a_non_integer_scale_is_refused_when_read() -> None:
    """Control: the persisted reader already refuses it."""
    data = MoneyBinding(LINK, "valor_total", "BRL", 2, "ROUND_HALF_EVEN").as_data()
    with pytest.raises(ValidationError):
        MoneyBinding.from_data({**data, "scale": 1.5})


@pytest.mark.parametrize("case", list(MONEY))
def test_d9_a_stored_invalid_money_binding_is_an_integrity_refusal(
    case: str,
) -> None:
    """The persisted reader refuses it, and the stored reader maps that to integrity."""
    scale, rounding, valid = MONEY[case]
    setup = approval_graph(f"d9-stored-{case}")
    blob = dict(
        replace(
            _money_spec(scale, rounding), recipient_ids=(setup.contact.pk,)
        ).as_data()
    )
    row = stored_row(
        setup.graph, setup.cycle, RowShape(kind=ActionKind.EMAIL_NOTICE, blob=blob)
    )
    tenant = setup.graph.tenant.pk
    persisted, _statements = _attempt(tenant, lambda: ProposalInput.from_data(blob))
    if valid:
        assert isinstance(persisted, ProposalInput), persisted
        assert persisted.money[0].scale == 10
        return
    assert isinstance(persisted, ValidationError), persisted
    read = part_api("apps.cycles.effects.stored", "stored_input")
    stored, _statements = _attempt(tenant, lambda: read(row))
    assert isinstance(stored, part_api(*INTEGRITY)), stored


def _closed(slug: str) -> tuple[object, ServiceCycle]:
    setup = completion_setup(slug)
    with tenant_context(setup.graph.tenant.pk):
        close_cycle(setup)
        return setup, ServiceCycle.objects.get(pk=setup.cycle.pk)


def _propose_reopen(actor: User, cycle: ServiceCycle) -> Callable[[], object]:
    return lambda: propose_reopen(
        actor,
        cycle.pk,
        reason="Conferir uma evidência nova.",
        affected_scope=(cycle.pk,),
        expected_version=cycle.version,
    )


def _flipped_completion(slug: str, reopen: bool) -> tuple[object, ActionProposal]:
    """A stored completion whose input blob claims the OTHER operation."""
    if reopen:
        setup, cycle = _closed(slug)
        graph = setup.graph  # type: ignore[attr-defined]
        with tenant_context(graph.tenant.pk):
            source = _propose_reopen(graph.actor, cycle)()
    else:
        setup = completion_setup(slug)
        with tenant_context(setup.graph.tenant.pk):
            source = approved_completion(setup)
    blob = dict(source.input_spec)  # type: ignore[attr-defined]
    blob["reopen"] = not reopen
    return setup, copy_row(source, blob=blob)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "frozen_reopen", [True, False], ids=["frozen-reopen", "frozen-close"]
)
def test_d11_the_cycle_detail_labels_the_frozen_operation(
    settings: SettingsWrapper, frozen_reopen: bool
) -> None:
    setup, row = _flipped_completion(f"d11-{frozen_reopen}", frozen_reopen)
    response = _session(setup, settings).get(  # type: ignore[arg-type]
        reverse("cycle-detail", args=[row.cycle_id])
    )
    assert response.status_code == 200
    page = response.content.decode()
    href = reverse("approval-card", args=[row.pk])
    item = page[page.index(href) :].split("</li>", 1)[0]
    wrong = "Concluir ciclo" if frozen_reopen else "Reabrir ciclo"
    right = "Reabrir ciclo" if frozen_reopen else "Concluir ciclo"
    assert wrong not in item, item
    assert right in item or "data-proposal-integrity" in item, item


@pytest.mark.parametrize(
    "frozen_reopen", [True, False], ids=["frozen-reopen", "frozen-close"]
)
def test_d11_the_individual_card_labels_the_frozen_operation(
    settings: SettingsWrapper, frozen_reopen: bool
) -> None:
    """Control: the card already labels the frozen payload; it now shares the reader."""
    setup, row = _flipped_completion(f"d11-card-{frozen_reopen}", frozen_reopen)
    response = _session(setup, settings).get(  # type: ignore[arg-type]
        reverse("approval-card", args=[row.pk])
    )
    assert response.status_code == 200
    right = "Reabrir ciclo" if frozen_reopen else "Concluir ciclo"
    assert response.context["action_label"] == right


@pytest.mark.parametrize(
    "frozen_reopen", [True, False], ids=["frozen-reopen", "frozen-close"]
)
def test_d11_the_bulk_card_labels_the_frozen_operation(frozen_reopen: bool) -> None:
    """Control: the bulk card already reads the frozen payload."""
    _setup, row = _flipped_completion(f"d11-bulk-{frozen_reopen}", frozen_reopen)
    frozen = json.loads(bytes(row.manifest_bytes))
    html = render_to_string("cycles/_bulk_approval_action.html", {"frozen": frozen})
    right = "reopen" if frozen_reopen else "cycle_completion"
    assert f'data-bulk-action="{right}"' in html, html


def test_m1_another_client_in_the_same_tenant_does_not_occupy_this_intent() -> None:
    setup = approval_graph("m1-second-client")
    graph = setup.graph
    other = second_client(graph)
    with tenant_context(graph.tenant.pk):
        ref = open_cycle(
            graph.actor,
            other.engagement.pk,
            PERIOD,
            other.definition.pk,
            idempotency_key="m1-second-client-other",
        )
        cycle = ServiceCycle.objects.get(pk=ref.id)
    foreign = stored_row(other, cycle, RowShape(kind=ActionKind.EMAIL_NOTICE))
    marker(foreign, business_intent_key=setup.proposal.business_intent_key)
    classify = part_api(MARKERS, "marker_state")
    states = part_api(MARKERS, "MarkerState")
    with tenant_context(graph.tenant.pk):
        assert classify(setup.proposal)[0] is states.ABSENT


def test_m2_an_exact_singleton_returns_its_receipt_in_one_select() -> None:
    setup = reviewable("m2-exact")
    receipt = marker(setup.proposal)
    classify = part_api(MARKERS, "marker_state")
    states = part_api(MARKERS, "MarkerState")
    with (
        tenant_context(setup.graph.tenant.pk),
        CaptureQueriesContext(connection) as queries,
    ):
        state, read = classify(setup.proposal)
    assert len(queries.captured_queries) == 1, queries.captured_queries
    assert state is states.EXACT
    assert read is not None
    assert (read.pk, read.executed_at) == (receipt.pk, receipt.executed_at)


def test_m2_a_mixed_singleton_returns_no_receipt() -> None:
    setup = reviewable("m2-mixed")
    marker(setup.proposal)
    marker(setup.proposal, business_intent_key=OTHER_INTENT)
    classify = part_api(MARKERS, "marker_state")
    states = part_api(MARKERS, "MarkerState")
    with tenant_context(setup.graph.tenant.pk):
        assert classify(setup.proposal) == (states.CONFLICT, None)


def test_m2_the_card_shows_no_receipt_beside_a_contradictory_attachment(
    settings: SettingsWrapper,
) -> None:
    setup = approval_graph("m2-card-mixed")
    proposal = setup.proposal
    marker(proposal)
    marker(proposal, business_intent_key=OTHER_INTENT)
    response = _session(setup, settings).get(
        reverse("approval-card", args=[proposal.pk])
    )
    assert response.status_code == 200
    assert response.context["execution"] is None
    assert response.context["marker_conflict"] is True
    assert "Efeito registrado em" not in response.content.decode()


@pytest.mark.parametrize("other", ["exact-non-email"])
def test_m12_mixed_history_with_independent_evidence_blocks_cancellation(
    other: str,
) -> None:
    """Control: mixed history never hides real evidence ([exact-non-email])."""
    setup = reviewable(f"m12-{other}")
    graph = setup.graph
    for name in ("m12-mixed", "m12-exact"):
        waiver = stored_row(
            graph,
            setup.cycle,
            RowShape(
                kind=ActionKind.REQUEST_WAIVER,
                intent=hashlib.sha256(name.encode()).hexdigest(),
            ),
            ProposalState.APPROVED,
        )
        marker(waiver)
        if name == "m12-mixed":
            marker(waiver, business_intent_key=OTHER_INTENT)
    with tenant_context(graph.tenant.pk):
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


def test_r5_every_emittable_preview_reason_has_a_label() -> None:
    source = FilePath(bulk_views.__file__).with_name("bulk_effects.py").read_text()
    emitted: set[str] = set()
    for node in ast.walk(ast.parse(source)):
        if (
            isinstance(node, ast.Assign)
            and any(
                isinstance(target, ast.Name) and target.id == "reason"
                for target in node.targets
            )
            and isinstance(node.value, ast.Constant)
            and isinstance(node.value.value, str)
        ):
            emitted.add(node.value.value)
    assert "execution_conflict" in emitted
    unlabeled = sorted(
        code for code in emitted if code and not bulk_views.REASONS.get(code)
    )
    assert unlabeled == []


def test_r6_the_occupied_notice_does_not_claim_a_prior_execution(
    settings: SettingsWrapper,
) -> None:
    setup, proposal = _occupied("r6-occupied-copy")
    response = _session(setup, settings).get(
        reverse("approval-card", args=[proposal.pk])
    )
    page = response.content.decode()
    assert "data-marker-occupied" in page
    start = page.index("data-marker-occupied")
    notice = page[start : page.index("</p>", start)].lower()
    assert "ocupad" in notice, notice
    assert "não pode ser executada" in notice, notice
    assert "foi executada" not in notice, notice


# D1 (22-05b2a): the LOCKED row is classified before its strict decode.

D1_COMMANDS = ["approve", "reject", "cancel", "revalidate"]
SERVICE = "apps.cycles.services.approvals"


def _d1_call(name: str, actor: User, row: ActionProposal) -> Callable[[], object]:
    return {
        "approve": lambda: approve(actor, row.pk, expected_version=row.version),
        "reject": lambda: reject(
            actor, row.pk, expected_version=row.version, reason="Não."
        ),
        "cancel": lambda: cancel(actor, row.pk, expected_version=row.version),
        "revalidate": lambda: part_api(SERVICE, "revalidate_command")(actor, row.pk),
    }[name]


def _malformed(setup: ApprovalGraph) -> ActionProposal:
    return stored_row(
        setup.graph,
        setup.cycle,
        RowShape(kind=ActionKind.EMAIL_NOTICE, blob=_email_blob(setup)),
    )


@pytest.mark.parametrize("conflict", [True, False], ids=["conflict", "malformed-only"])
@pytest.mark.parametrize("command", D1_COMMANDS)
def test_d1_the_locked_classification_wins_over_a_malformed_input(
    command: str, conflict: bool
) -> None:
    """Conflict + malformed: the marker conflict; malformed alone: integrity."""
    setup = approval_graph(f"d1-{command}-{conflict}")
    tenant = setup.graph.tenant.pk
    row = _malformed(setup)
    if conflict:
        marker(row, business_intent_key=OTHER_INTENT)
    before = _state(tenant, row)
    outcome, statements = _attempt(tenant, _d1_call(command, setup.graph.actor, row))
    expected = IntentConflict if conflict else cycle_errors.ProposalIntegrityError
    assert isinstance(outcome, expected), outcome
    _no_dml(statements)
    assert _state(tenant, row) == before


# M7: a live approval is not permission to execute.


def test_m7_an_occupied_approved_row_is_live_but_not_executable() -> None:
    setup, proposal = _occupied("m7-occupied")
    graph = setup.graph
    revalidate_command = part_api(SERVICE, "revalidate_command")
    with tenant_context(graph.tenant.pk):
        approved = approve(graph.actor, proposal.pk, expected_version=1).proposal
        result = revalidate_command(graph.actor, approved.pk)
    assert result.proposal.state == ProposalState.APPROVED
    assert (result.live, result.executable) == (True, False)


# A1, A2: portfolio visibility first, then each command's own authority, under the lock.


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
def test_a1_an_outsider_gets_404_on_a_malformed_legacy_row(command: str) -> None:
    """Missing, foreign and unassigned stay one 404, before the input is read."""
    setup = approval_graph(f"a1-{command}")
    graph = setup.graph
    row = _malformed(setup)
    with tenant_context(graph.tenant.pk):
        outsider = User.objects.create_user(email=f"a1-out-{command}@example.test")
        Membership.objects.create(
            tenant=graph.tenant, user=outsider, role=TenantRole.STAFF_ACCOUNTANT
        )
    outcome, statements = _attempt(graph.tenant.pk, _d1_call(command, outsider, row))
    assert isinstance(outcome, Http404), outcome
    _no_dml(statements)


@pytest.mark.parametrize("row_kind", ["conflict", "malformed"])
@pytest.mark.parametrize("command", ["approve", "reject", "cancel"])
def test_a2_a_visible_but_unauthorized_caller_learns_nothing(
    command: str, row_kind: str
) -> None:
    setup = approval_graph(f"a2-{command}-{row_kind}")
    graph = setup.graph
    row = setup.proposal if row_kind == "conflict" else _malformed(setup)
    if row_kind == "conflict":
        marker(row, business_intent_key=OTHER_INTENT)
    # graph.staff holds no review grant; the other staff member may not cancel it.
    caller = graph.staff if command != "cancel" else _assigned_staff(graph, "a2")
    before = _state(graph.tenant.pk, row)
    outcome, statements = _attempt(graph.tenant.pk, _d1_call(command, caller, row))
    assert isinstance(outcome, PermissionDenied), outcome
    _no_dml(statements)
    assert _state(graph.tenant.pk, row) == before


def _as_visitor(
    setup: ApprovalGraph, command: str, row: ActionProposal
) -> tuple[object, list[str]]:
    """A support visitor who sees the client but holds no command right."""
    graph = setup.graph
    staff = _staff(f"visitor-{uuid4().hex[:6]}@example.test")
    grant = _grant_for(graph.tenant, graph.actor, staff, client_ids=(graph.client.pk,))
    token = current_support.set(
        SupportContext(
            grant.pk,
            graph.tenant.pk,
            grant.scope,
            frozenset({str(graph.client.pk)}),
            grant.expires_at,
        )
    )
    try:
        return _attempt(graph.tenant.pk, _d1_call(command, staff, row))
    finally:
        current_support.reset(token)


@pytest.mark.parametrize("command", ["cancel", "revalidate"])
def test_a2_an_unknown_kind_row_tells_a_visitor_without_the_right_nothing(
    command: str,
) -> None:
    """Command authority reads the raw column, before the kind is diagnosed."""
    setup = approval_graph(f"a2-unknown-{command}")
    row = copy_row(setup.proposal, kind="retired_effect")
    before = _state(setup.graph.tenant.pk, row)
    outcome, statements = _as_visitor(setup, command, row)
    assert isinstance(outcome, PermissionDenied), outcome
    _no_dml(statements)
    assert _state(setup.graph.tenant.pk, row) == before


@pytest.mark.parametrize("row_kind", ["conflict", "malformed"])
@pytest.mark.parametrize("command", ["revalidate"])
def test_a2_a_visitor_without_the_right_learns_nothing_from_revalidate_or_execute(
    command: str, row_kind: str
) -> None:
    setup = approval_graph(f"a2-visitor-{command}-{row_kind}")
    row = setup.proposal if row_kind == "conflict" else _malformed(setup)
    if row_kind == "conflict":
        marker(row, business_intent_key=OTHER_INTENT)
    before = _state(setup.graph.tenant.pk, row)
    outcome, statements = _as_visitor(setup, command, row)
    assert isinstance(outcome, PermissionDenied), outcome
    _no_dml(statements)
    assert _state(setup.graph.tenant.pk, row) == before


def test_a2_a_stored_completion_needs_the_complete_right() -> None:
    """The raw stored column names the right, as the command fence reads it."""
    setup = completion_setup("a2-complete-right")
    with tenant_context(setup.graph.tenant.pk):
        stored = ActionProposal.objects.get(pk=approved_completion(setup).pk)
    assert initiation_capability(stored.action_kind) == "cycles.complete"
    assert initiation_capability(ActionKind.EMAIL_NOTICE.value) == "cycles.operate"


@pytest.mark.parametrize("arm", ["get", "approve", "execute"])
def test_an_unknown_stored_column_is_an_integrity_refusal(
    settings: SettingsWrapper, arm: str
) -> None:
    setup = approval_graph(f"unknown-column-{arm}")
    row = copy_row(setup.proposal, kind="retired_effect")
    tenant = setup.graph.tenant.pk
    before = _state(tenant, row)
    outcome, statements = _attempt(
        tenant, lambda: approve(setup.graph.actor, row.pk, expected_version=row.version)
    )
    assert isinstance(outcome, cycle_errors.ProposalIntegrityError), outcome
    _no_dml(statements)
    session = _session(setup, settings)
    session.raise_request_exception = False
    card = reverse("approval-card", args=[row.pk])
    data = {"action": arm, "expected_version": row.version}
    response = session.get(card) if arm == "get" else session.post(card, data)
    assert_readable_refusal(
        response,
        status=422,
        reason=str(outcome),
        back=reverse("cycle-detail", args=[row.cycle_id]),
    )
    assert _state(tenant, row) == before


# A8, R1: refusals at the bulk worker and the card attempt no domain DML.

DOMAIN_TABLES = (
    "cycles_actionproposal",
    "cycles_approval",
    "cycles_actionexecution",
    "cycles_servicecycle",
    "delivery_outboundmessage",
)


def _no_domain_dml(statements: list[str]) -> None:
    written = [
        sql
        for sql in statements
        if sql.lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE"))
        and any(f'"{table}"' in sql for table in DOMAIN_TABLES)
    ]
    assert written == [], written


def test_a8_a_stale_bulk_worker_on_mixed_history_attempts_no_domain_write() -> None:
    """A preview frozen before the conflict is refused with its own sentence."""
    setup = approval_graph("a8-bulk-mixed")
    graph = setup.graph
    tenant = graph.tenant
    tenant.features = [*tenant.features, "bulk_r1"]
    tenant.save(update_fields=["features"])
    proposal = setup.proposal
    with tenant_context(tenant.pk):
        operation = preview_bulk(
            graph.actor, BulkKind.APPROVE_ITEMS, Selection((proposal.pk,))
        )
    marker(proposal)
    marker(proposal, business_intent_key=OTHER_INTENT)
    stale = _as_eligible_before_this_part(operation, proposal.pk)
    _queued_before_this_part(stale)
    with CaptureQueriesContext(connection) as queries:
        run_bulk_operation(str(tenant.pk), str(stale.pk))
    _no_domain_dml([query["sql"] for query in queries.captured_queries])
    with tenant_context(tenant.pk):
        result = BulkItem.objects.get(operation=stale).result_json
    assert result.get("code") == "execution_refused"
    assert isinstance(result.get("detail"), str)
    assert result["detail"].strip()


@pytest.mark.parametrize("action", ["approve", "reject", "cancel", "revalidate"])
def test_r1_a_forged_card_post_on_mixed_history_is_a_handled_refusal(
    settings: SettingsWrapper, action: str
) -> None:
    setup = approval_graph(f"r1-card-{action}")
    proposal = setup.proposal
    marker(proposal)
    marker(proposal, business_intent_key=OTHER_INTENT)
    session = _session(setup, settings)
    with CaptureQueriesContext(connection) as queries:
        response = session.post(
            reverse("approval-card", args=[proposal.pk]),
            {"action": action, "expected_version": proposal.version, "reason": "Não."},
        )
    assert response.status_code == 422
    _no_domain_dml([query["sql"] for query in queries.captured_queries])
