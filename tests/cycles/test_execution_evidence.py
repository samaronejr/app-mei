"""Execution-evidence integrity at the readers (22-05b1), the commands (22-05b2a), the
predecessors, routes and send history of propose (22-05b2b), the executor (22-05b3a),
completion's receipt with the reopening's predecessor and siblings (22-05b3b), and the
outbox's ordered pre-start refusals on the same fence (22-05b4).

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
import threading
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
from django.utils import timezone

from apps.accounts.models import User
from apps.authz.support import SupportContext, current_support
from apps.clients.models import ClientAssignment, ClientContact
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
from apps.cycles.effects import delivery as approved_delivery
from apps.cycles.effects.build import initiation_capability
from apps.cycles.effects.executors import execute
from apps.cycles.effects.guards import effects_started
from apps.cycles.effects.inputs import MoneyBinding, ProposalDraft, ProposalInput
from apps.cycles.effects.manifest import ActionKind, canonicalize
from apps.cycles.effects.markers import MarkerState, marker_state
from apps.cycles.evidence_index import capture_index
from apps.cycles.models import (
    ActionProposal,
    Approval,
    ClientPublication,
    CycleEvent,
    CycleState,
    EvidenceRequest,
    ProposalState,
    ServiceCycle,
)
from apps.cycles.services import approvals as approval_service
from apps.cycles.services.approvals import (
    _intent,
    approve,
    cancel,
    propose,
    reject,
    revalidate,
)
from apps.cycles.services.bulk import preview_bulk
from apps.cycles.services.completion import propose_reopen
from apps.cycles.services.cycle import open_cycle, transition_cycle
from apps.cycles.services.publications import propose_withdrawal
from apps.cycles.services.requests import waive_request
from apps.cycles.tasks import run_bulk_operation
from apps.delivery.contracts import Reply
from apps.delivery.errors import IntentConflict
from apps.delivery.models import MessageState, OutboundMessage
from apps.delivery.policy import KINDS
from apps.delivery.services import authorize_and_prepare, claim_batch, finalize
from apps.tenants.models import Membership, TenantRole
from tests.authz.test_support_grant import _grant_for, _session_for, _staff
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
from tests.cycles.publication_fixtures import publication_graph
from tests.cycles.test_approval_revocation import reviewable
from tests.cycles.test_execution_marker_kind import (
    OTHER_INTENT,
    _attempt,
    _consume,
    _markers,
    _no_dml,
    _reopening,
    _session,
    _sibling,
    marker,
)
from tests.cycles.test_marker_states import (
    _bound_notice,
    _dispatch_bad_then_good,
    _email_blob,
    _occupied,
    _refused_then_identified,
    _second_notice,
    _state,
    _waiver_blob,
    part_api,
)
from tests.integrations.ciencia_storage_rows import (
    RowShape,
    fiscal_proposal,
    legacy_proposal,
    storage_world,
    stored_row,
    waiver_inputs,
)
from tests.isolation.axorim_seed import make_seed_context, seed_model
from tests.ui.refusal_contract import assert_readable_refusal

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from pytest_django.fixtures import SettingsWrapper

    from apps.cycles.services.approvals import LockedScope
    from apps.delivery.contracts import Claim
    from tests.cycles.approval_fixtures import ApprovalGraph
    from tests.cycles.completion_fixtures import CompletionSetup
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


def copy_row(  # noqa: PLR0913 - one override per stored field
    source: ActionProposal,
    *,
    blob: dict[str, object] | None = None,
    evidence: list[object] | None = None,
    kind: str | None = None,
    intent: str | None = None,
    state: str | None = None,
    payload: dict[str, object] | None = None,
    drop: tuple[str, ...] = (),
) -> ActionProposal:
    """A new frozen row with the source's exact manifest (re-keyed), any input blob.

    `input_spec` is immutable once stored (cycles 0012), so a damaged stored input is
    always a separate row; its bytes name its own identity (cycles_frozen_proposal).
    """
    with tenant_context(source.tenant_id):
        pk = uuid7()
        key = intent or hashlib.sha256(f"copy:{pk}".encode()).hexdigest()
        data = json.loads(bytes(source.manifest_bytes))
        data["proposal_id"] = str(pk)
        data["business_intent_key"] = key
        if evidence is not None:
            data["evidence"] = evidence
        if kind is not None:
            data["action_kind"] = kind
        if payload is not None:
            data["payload"] = {**data["payload"], **payload}
        for name in drop:
            del data["payload"][name]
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
            state=state or source.state,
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


@pytest.mark.parametrize("other", ["exact-non-email", "started-send"])
def test_m12_mixed_history_with_independent_evidence_blocks_cancellation(
    other: str,
) -> None:
    """Control: mixed history never hides a real receipt or a started send."""
    setup = reviewable(f"m12-{other}")
    graph = setup.graph
    if other == "started-send":
        with tenant_context(graph.tenant.pk):
            execute(
                graph.actor, setup.proposal.pk, expected_version=setup.proposal.version
            )
            OutboundMessage.objects.filter(proposal_id=setup.proposal.pk).update(
                send_started_at=timezone.now()
            )
    names = ("m12-mixed", "m12-exact") if other == "exact-non-email" else ("m12-mixed",)
    for name in names:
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
    with tenant_context(graph.tenant.pk):
        approved = approve(graph.actor, proposal.pk, expected_version=1).proposal
        result = revalidate(graph.actor, approved.pk)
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


@pytest.mark.parametrize("command", ["cancel", "revalidate", "execute"])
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
@pytest.mark.parametrize("command", ["revalidate", "execute"])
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


# 22-05b2b. A predecessor is authorized first, then classified and decoded on its locked
# row before anything replaces it; a send start outlives its latch through the durable
# event; every route that reaches propose answers its refusals.

D2_PREDECESSORS = ["unknown-kind", "malformed", "contradictory"]


def _waiver_predecessor(world: StorageWorld, shape: str) -> ActionProposal:
    """A stored row under the world's waiver intent whose kind or input is broken."""
    spec = waiver_inputs(world)
    with tenant_context(world.tenant_id):
        cycle = ServiceCycle.objects.get(pk=world.capture.setup.cycle.pk)
    key = _intent(cycle, spec)
    if shape == "unknown-kind":
        waiver = fiscal_proposal(world, blob=spec.as_data(), kind=spec.action_kind)
        return copy_row(waiver, kind="retired_effect", intent=key)
    blob = (
        _waiver_blob(world, "truncated-body")
        if shape == "malformed"
        else {**_waiver_blob(world, "genuine"), "action_kind": "email_notice"}
    )
    return fiscal_proposal(world, blob=blob, kind=spec.action_kind, intent=key)


def _revise(
    actor: User, row: ActionProposal, spec: ProposalInput
) -> Callable[[], object]:
    def call() -> object:
        cycle = ServiceCycle.objects.get(pk=row.cycle_id)
        return propose(
            actor,
            cycle.pk,
            ProposalDraft(
                spec,
                timezone.now() + timedelta(hours=72),
                previous_id=row.pk,
                previous_version=row.version,
            ),
            expected_version=cycle.version,
        )

    return call


@pytest.mark.parametrize("predecessor", D2_PREDECESSORS)
def test_d2_propose_refuses_a_broken_predecessor_on_its_own(
    world: StorageWorld, predecessor: str
) -> None:
    row = _waiver_predecessor(world, predecessor)
    before = _state(world.tenant_id, row)
    outcome, statements = _attempt(
        world.tenant_id, _revise(world.graph.staff, row, waiver_inputs(world))
    )
    assert isinstance(outcome, cycle_errors.ProposalIntegrityError), outcome
    _no_dml(statements)
    assert _state(world.tenant_id, row) == before


def test_a3_a_non_reviser_learns_nothing_about_an_unknown_kind_predecessor(
    world: StorageWorld,
) -> None:
    """Control: the owner check precedes every diagnostic of the predecessor."""
    row = _waiver_predecessor(world, "unknown-kind")
    other = _assigned_staff(world.graph, "a3")
    outcome, statements = _attempt(
        world.tenant_id, _revise(other, row, waiver_inputs(world))
    )
    assert isinstance(outcome, PermissionDenied), outcome
    _no_dml(statements)


def _claim(tenant: UUID, message: OutboundMessage) -> Claim:
    claims = [row for row in claim_batch(tenant) if row.message_id == message.pk]
    assert len(claims) == 1, claims
    return claims[0]


def _started_then_reclaimed(
    settings: SettingsWrapper, slug: str, *, refused: bool
) -> tuple[ApprovalGraph, ActionProposal]:
    """Real first start -> temporary reply -> real later claim (latch null again)."""
    settings.DELIVERY_PAUSED = False
    setup = reviewable(slug)
    graph = setup.graph
    tenant = graph.tenant.pk
    with tenant_context(tenant):
        executed = execute(
            graph.actor, setup.proposal.pk, expected_version=setup.proposal.version
        ).proposal
        message = OutboundMessage.objects.get(proposal_id=executed.pk)
    first = _claim(tenant, message)
    authorize_and_prepare(first)
    finalize(first, Reply(MessageState.TEMPORARY, "smtp_451"))
    with tenant_context(tenant):
        OutboundMessage.objects.filter(pk=message.pk).update(
            next_attempt_at=timezone.now()
        )
    later = _claim(tenant, message)
    if refused:
        with tenant_context(tenant):
            ClientContact.objects.filter(pk=setup.contact.pk).update(
                email="changed-recipient@example.test"
            )
        authorize_and_prepare(later)
    with tenant_context(tenant):
        message.refresh_from_db()
        executed.refresh_from_db()
        events = CycleEvent.objects.filter(
            type="proposal.dispatch_started", aggregate_id=executed.pk
        ).count()
    assert message.send_started_at is None
    assert events == 1
    return setup, executed


@pytest.mark.parametrize("phase", ["between-claims", "after-refusal"])
@pytest.mark.parametrize("command", ["cancel", "supersede", "cycle-cancel"])
def test_s1_a_prior_start_survives_the_retry_reclaim(
    settings: SettingsWrapper, command: str, phase: str
) -> None:
    setup, executed = _started_then_reclaimed(
        settings, f"s1-{command}-{phase}", refused=phase == "after-refusal"
    )
    graph = setup.graph
    with tenant_context(graph.tenant.pk):
        cycle = ServiceCycle.objects.get(pk=setup.cycle.pk)
    calls: dict[str, Callable[[], object]] = {
        "cancel": lambda: cancel(
            graph.actor, executed.pk, expected_version=executed.version
        ),
        "supersede": lambda: propose(
            graph.actor,
            cycle.pk,
            ProposalDraft(
                ProposalInput.from_data(executed.input_spec),
                executed.expires_at,
                previous_id=executed.pk,
                previous_version=executed.version,
            ),
            expected_version=cycle.version,
        ),
        "cycle-cancel": lambda: transition_cycle(
            graph.actor,
            cycle.pk,
            CycleState.CANCELLED,
            expected_version=cycle.version,
            reason="Cancelado pelo escritório.",
        ),
    }
    outcome, statements = _attempt(graph.tenant.pk, calls[command])
    assert isinstance(outcome, cycle_errors.IllegalTransition), outcome
    _no_dml(statements)


def test_s1_a_claimed_but_never_started_email_stays_cancellable(
    settings: SettingsWrapper,
) -> None:
    """Control."""
    settings.DELIVERY_PAUSED = False
    setup = reviewable("s1-claimed-only")
    graph = setup.graph
    with tenant_context(graph.tenant.pk):
        executed = execute(
            graph.actor, setup.proposal.pk, expected_version=setup.proposal.version
        ).proposal
        message = OutboundMessage.objects.get(proposal_id=executed.pk)
    _claim(graph.tenant.pk, message)
    with tenant_context(graph.tenant.pk):
        result = cancel(graph.actor, executed.pk, expected_version=executed.version)
    assert result.proposal.state == ProposalState.CANCELLED


def test_s1_another_proposal_s_start_does_not_block_this_one(
    settings: SettingsWrapper,
) -> None:
    """Control: the event is scoped to its own proposal."""
    settings.DELIVERY_PAUSED = False
    setup = reviewable("s1-other-proposal")
    graph = setup.graph
    tenant = graph.tenant.pk
    with tenant_context(tenant):
        executed = execute(
            graph.actor, setup.proposal.pk, expected_version=setup.proposal.version
        ).proposal
        message = OutboundMessage.objects.get(proposal_id=executed.pk)
        other = _second_notice(setup)
    authorize_and_prepare(_claim(tenant, message))
    with tenant_context(tenant):
        other = ActionProposal.objects.get(pk=other.pk)
    outcome, _statements = _attempt(
        tenant, lambda: cancel(graph.actor, other.pk, expected_version=other.version)
    )
    assert not isinstance(outcome, Exception), outcome
    assert outcome.proposal.state == ProposalState.CANCELLED  # type: ignore[attr-defined]


A5_KINDS = ["email", "publication", "completion", "waiver", "unknown"]


def _predecessor(
    kind: str, request: pytest.FixtureRequest
) -> tuple[CycleSetup, ActionProposal, tuple[str, ...]]:
    """A legacy (or unknown-kind) predecessor and the private tokens it carries."""
    if kind == "email":
        setup = approval_graph("a5-email")
        tokens = ("Documentos de setembro", "Confira os documentos selecionados.")
        return setup.graph, setup.proposal, (*tokens, "recipient@example.test")
    if kind == "publication":
        pub = publication_graph("a5-publication")
        return pub.graph, pub.proposal, (pub.portal_user.email, "Pessoa do cliente")
    if kind == "completion":
        completion = completion_setup("a5-completion")
        with tenant_context(completion.graph.tenant.pk):
            return completion.graph, approved_completion(completion), ()
    world: StorageWorld = request.getfixturevalue("world")
    row = legacy_proposal(world)
    if kind == "unknown":
        row = copy_row(row, kind="retired_effect")
    return world.graph, row, ("Synthetic reason",)


@pytest.mark.parametrize("route", ["get-query", "post-query", "post-only-id"])
@pytest.mark.parametrize("visitor", ["non-owner", "support"])
@pytest.mark.parametrize("kind", A5_KINDS)
def test_a5_the_revision_route_discloses_nothing_to_a_non_reviser(
    settings: SettingsWrapper,
    request: pytest.FixtureRequest,
    kind: str,
    visitor: str,
    route: str,
) -> None:
    settings.ALLOWED_HOSTS = [".localhost", "localhost"]
    graph, row, tokens = _predecessor(kind, request)
    tenant = graph.tenant
    host = f"{tenant.slug}.localhost"
    if visitor == "non-owner":
        session = _session_for(_assigned_staff(graph, "a5"), host)
    else:
        staff = _staff(f"support-{uuid4().hex[:6]}@example.test")
        _grant_for(tenant, graph.actor, staff, client_ids=(row.client_id,))
        session = _session_for(staff, host)
    session.raise_request_exception = False
    with tenant_context(tenant.pk):
        cycle = ServiceCycle.objects.get(pk=row.cycle_id)
    url = reverse("proposal-create", args=[cycle.pk])
    before = _state(tenant.pk, row)
    if route == "get-query":
        response = session.get(f"{url}?revisao_de={row.pk}")
    elif route == "post-query":
        response = session.post(
            f"{url}?revisao_de={row.pk}", {"expected_version": cycle.version}
        )
    else:
        response = session.post(
            url,
            {
                "expected_version": cycle.version,
                "previous_id": row.pk,
                "previous_version": row.version,
            },
        )
    page = response.content.decode()
    assert response.status_code == 403, response.status_code
    for token in tokens:
        assert token not in page, token
    assert _state(tenant.pk, row) == before


@pytest.mark.parametrize("method", ["get", "post"])
def test_a5_a_view_only_visitor_gets_no_blank_create_form(
    settings: SettingsWrapper, method: str
) -> None:
    """No predecessor at all: visibility alone never yields a contact-listing form."""
    settings.ALLOWED_HOSTS = [".localhost", "localhost"]
    setup = approval_graph(f"a5-blank-{method}")
    tenant = setup.graph.tenant
    staff = _staff(f"a5-blank-{uuid4().hex[:6]}@example.test")
    _grant_for(tenant, setup.graph.actor, staff, client_ids=(setup.graph.client.pk,))
    session = _session_for(staff, f"{tenant.slug}.localhost")
    session.raise_request_exception = False
    url = reverse("proposal-create", args=[setup.cycle.pk])
    response = (
        session.get(url)
        if method == "get"
        else session.post(url, {"expected_version": setup.cycle.version})
    )
    assert response.status_code == 403, response.status_code
    assert setup.contact.email not in response.content.decode()


def _published(original: ActionProposal) -> ClientPublication:
    """Bind a publication row to `original`, as its execution would have."""
    frozen = json.loads(bytes(original.manifest_bytes))
    with tenant_context(original.tenant_id):
        return ClientPublication.objects.create(
            id=original.pk,
            tenant_id=original.tenant_id,
            client_id=original.client_id,
            cycle_id=original.cycle_id,
            proposal=original,
            proposal_revision=original.revision,
            title=frozen["payload"]["subject"],
            body_ptbr=frozen["payload"]["body"],
            documents=frozen["documents"],
            publication_digest=original.digest,
            business_intent_key=original.business_intent_key,
        )


def test_a6_a_withdrawal_by_a_visitor_without_initiation_learns_nothing() -> None:
    pub = publication_graph("a6-withdrawal")
    graph = pub.graph
    blob = dict(pub.proposal.input_spec)
    del blob["body"]
    publication = _published(copy_row(pub.proposal, blob=blob))
    staff = _staff(f"a6-support-{uuid4().hex[:6]}@example.test")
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
        outcome, statements = _attempt(
            graph.tenant.pk,
            lambda: propose_withdrawal(
                staff,
                publication.pk,
                expected_version=publication.version,
                reason="Retirar.",
            ),
        )
    finally:
        current_support.reset(token)
    assert isinstance(outcome, PermissionDenied), outcome
    _no_dml(statements)


@pytest.mark.parametrize("case", ["conflicted-predecessor", "stale-version"])
def test_a7_the_reopen_route_handles_a_conflicted_predecessor(
    settings: SettingsWrapper, case: str
) -> None:
    setup, cycle = _closed(f"a7-{case}")
    graph = setup.graph  # type: ignore[attr-defined]
    with tenant_context(graph.tenant.pk):
        first = _propose_reopen(graph.actor, cycle)()
        cycle.refresh_from_db()
    if case == "conflicted-predecessor":
        # An email receipt attached to the reopening contradicts it.
        marker(first, action_kind=ActionKind.EMAIL_NOTICE)  # type: ignore[arg-type]
    session = _session(setup, settings)  # type: ignore[arg-type]
    session.raise_request_exception = False
    with tenant_context(graph.tenant.pk):
        count = ActionProposal.objects.count()
    version = cycle.version if case == "conflicted-predecessor" else cycle.version - 1
    response = session.post(
        reverse("cycle-reopen", args=[cycle.pk]),
        {"expected_version": version, "reason": "Outra emenda."},
    )
    expected = 422 if case == "conflicted-predecessor" else 409
    assert response.status_code == expected, response.status_code
    with tenant_context(graph.tenant.pk):
        assert ActionProposal.objects.count() == count


@pytest.mark.parametrize("case", ["contradictory-original", "stale-version"])
def test_a7_the_withdrawal_route_handles_a_broken_original(
    settings: SettingsWrapper, case: str
) -> None:
    """The route names no previous_id, so propose's predecessor veto never reaches it;
    it does receive D5's refusal of the original. A stale version stays 409."""
    settings.ALLOWED_HOSTS = [".localhost", "localhost"]
    pub = publication_graph(f"a7-withdrawal-{case}")
    stale = case == "stale-version"
    blob = dict(pub.proposal.input_spec)
    if not stale:
        blob["action_kind"] = ActionKind.EMAIL_NOTICE
    publication = _published(copy_row(pub.proposal, blob=blob))
    graph = pub.graph
    with tenant_context(graph.tenant.pk):
        count = ActionProposal.objects.count()
    session = pub.session(portal=False)
    session.raise_request_exception = False
    response = session.post(
        reverse("publication-withdraw", args=[publication.pk]),
        {"expected_version": publication.version + stale, "reason": "Retirar."},
    )
    assert response.status_code == (409 if stale else 422), response.status_code
    with tenant_context(graph.tenant.pk):
        assert ActionProposal.objects.count() == count


# 22-05b3a. The executor decides on its own locked row before any write-capable step:
# the fence refuses a CONFLICT, an intent another receipt holds is refused, and a
# completion's operation and a reopening's right, generation and siblings come first.


def _occupy_at_the_fence(
    monkeypatch: pytest.MonkeyPatch, holder: ActionProposal
) -> None:
    """Between discovery and the locks, commit from another connection a receipt that
    holds the target's intent: once, and only when the holder's cycle is locked.

    The real `_lock_scope` then runs unchanged; the target's version is untouched.
    """
    real = approval_service._lock_scope
    pending = [holder]

    def occupy() -> None:
        try:
            marker(holder)
        finally:
            connection.close()

    def lock_scope(
        actor: User,
        candidate: ServiceCycle,
        participants: set[UUID],
        *,
        system: bool = False,
    ) -> LockedScope:
        if pending and candidate.pk == holder.cycle_id:
            pending.clear()
            thread = threading.Thread(target=occupy)
            thread.start()
            thread.join(timeout=30)
            assert not thread.is_alive()
        return real(actor, candidate, participants, system=system)

    monkeypatch.setattr(approval_service, "_lock_scope", lock_scope)


@pytest.mark.parametrize("target", ["live", "invalidatable"])
def test_m6_an_intent_occupied_at_the_fence_is_refused_without_writing(
    monkeypatch: pytest.MonkeyPatch, target: str
) -> None:
    """Discovery reads ABSENT; the LOCKED row is OCCUPIED, refused before any write."""
    setup = reviewable(f"m6-race-{target}")
    graph = setup.graph
    proposal = setup.proposal
    assert proposal.previous_id is not None
    with tenant_context(graph.tenant.pk):
        holder = ActionProposal.objects.get(pk=proposal.previous_id)
        if target == "invalidatable":
            ClientContact.objects.filter(pk=setup.contact.pk).update(
                email="changed@example.test"
            )
        assert marker_state(proposal)[0] is MarkerState.ABSENT
    before = _state(graph.tenant.pk, proposal)
    _occupy_at_the_fence(monkeypatch, holder)
    outcome, statements = _attempt(
        graph.tenant.pk,
        lambda: execute(graph.actor, proposal.pk, expected_version=proposal.version),
    )
    assert type(outcome) is IntentConflict, outcome
    _no_dml(statements)
    assert _state(graph.tenant.pk, proposal)[:3] == before[:3]


def _valid_contradiction(source: ActionProposal) -> dict[str, object]:
    """A stored input the strict decoder accepts, naming another close operation."""
    blob = dict(source.input_spec)
    blob["completion_state"] = "encerrado_com_pendencias"
    blob["reason"] = "Pendências justificadas pelo escritório."
    assert ProposalInput.from_data(blob).completion_state == blob["completion_state"]
    return blob


def test_m6_a_contradictory_stored_completion_is_refused_before_revalidation() -> None:
    """The frozen operation binds the receipt: integrity refusal, never live drift."""
    setup = completion_setup("m6-binding")
    graph = setup.graph
    with tenant_context(graph.tenant.pk):
        source = approved_completion(setup)
        decision = Approval.objects.get(proposal=source)
    row = copy_row(source, blob=_valid_contradiction(source))
    copy_approval(row, decision)
    before = _state(graph.tenant.pk, row)
    outcome, statements = _attempt(
        graph.tenant.pk,
        lambda: execute(graph.actor, row.pk, expected_version=row.version),
    )
    assert isinstance(outcome, cycle_errors.ProposalIntegrityError), outcome
    _no_dml(statements)
    assert _state(graph.tenant.pk, row) == before


def test_m14_a_mixed_reopening_target_is_refused_without_writing() -> None:
    _setup, reviewer, decided, cycle = _reopening("m14-mixed-target")
    marker(decided)
    marker(decided, business_intent_key=OTHER_INTENT)
    before = _state(cycle.tenant_id, decided)
    outcome, statements = _attempt(
        cycle.tenant_id,
        lambda: execute(reviewer, decided.pk, expected_version=decided.version),
    )
    assert isinstance(outcome, cycle_errors.MarkerConflict), outcome
    _no_dml(statements)
    assert _state(cycle.tenant_id, decided) == before


def _unknown_sibling(setup: CompletionSetup, cycle: ServiceCycle) -> ActionProposal:
    """A pending sibling in the reopened cycle whose stored kind has no effect."""
    source = stored_row(
        setup.graph,
        cycle,
        RowShape(kind=ActionKind.REQUEST_WAIVER),
        ProposalState.CANCELLED,
    )
    return copy_row(source, kind="retired_effect", state=ProposalState.AWAITING)


def _apply_directly(reviewer: User, row: ActionProposal) -> object:
    """The domain operation called past the executor: its outcome."""
    return _attempt(row.tenant_id, _consume(reviewer, "apply", row))[0]


def test_m14_an_unknown_kind_sibling_stops_the_reopening_without_writing() -> None:
    setup, reviewer, decided, cycle = _reopening("m14-unknown-sibling")
    sibling = _unknown_sibling(setup, cycle)
    before = _state(cycle.tenant_id, sibling)
    outcome, statements = _attempt(
        cycle.tenant_id,
        lambda: execute(reviewer, decided.pk, expected_version=decided.version),
    )
    assert isinstance(outcome, cycle_errors.ProposalIntegrityError), outcome
    _no_dml(statements)
    assert _state(cycle.tenant_id, sibling) == before


def test_m14_the_reopening_keeps_its_own_unknown_sibling_check() -> None:
    setup, reviewer, decided, cycle = _reopening("m14-unknown-defensive")
    _unknown_sibling(setup, cycle)
    marker(decided)
    outcome = _apply_directly(reviewer, decided)
    assert isinstance(outcome, cycle_errors.ProposalIntegrityError), outcome
    with tenant_context(cycle.tenant_id):
        after = ServiceCycle.objects.get(pk=cycle.pk)
    assert (after.state, after.amendment) == (cycle.state, cycle.amendment)


def test_a4_an_actor_who_may_complete_but_not_reopen_attempts_no_insert() -> None:
    setup, _reviewer, decided, cycle = _reopening("a4-complete-only")
    staff = setup.graph.staff  # cycles.complete FULL, cycles.reopen NONE
    before = _state(cycle.tenant_id, decided)
    outcome, statements = _attempt(
        cycle.tenant_id,
        lambda: execute(staff, decided.pk, expected_version=decided.version),
    )
    assert isinstance(outcome, PermissionDenied), outcome
    _no_dml(statements)
    assert _state(cycle.tenant_id, decided) == before


def test_a4_a_stale_and_forbidden_reopening_attempts_no_write() -> None:
    """Control: whichever refusal wins, nothing is written."""
    setup, _reviewer, decided, cycle = _reopening("a4-stale-forbidden")
    outcome, statements = _attempt(
        cycle.tenant_id,
        lambda: execute(
            setup.graph.staff, decided.pk, expected_version=decided.version + 1
        ),
    )
    assert isinstance(outcome, (PermissionDenied, cycle_errors.VersionConflict)), (
        outcome
    )
    _no_dml(statements)


def test_r7_a_reopening_naming_a_missing_generation_is_a_handled_refusal() -> None:
    _setup, reviewer, decided, _cycle = _reopening("r7-missing-generation")
    missing = str(uuid4())
    blob = dict(decided.input_spec)
    blob["reopen"] = {**blob["reopen"], "generation_id": missing}
    frozen = json.loads(bytes(decided.manifest_bytes))["payload"]["reopen"]
    row = copy_row(
        decided, blob=blob, payload={"reopen": {**frozen, "generation_id": missing}}
    )
    marker(row)
    outcome = _apply_directly(reviewer, row)
    # The generation lookup itself refuses: not the decoder's integrity subclass.
    assert isinstance(outcome, cycle_errors.IllegalTransition), outcome
    assert not isinstance(outcome, cycle_errors.ProposalIntegrityError), outcome


def test_an_unknown_stored_column_is_refused_inside_execute() -> None:
    """No card in front: execute()'s own fence decodes the row; nothing is written."""
    setup = approval_graph("unknown-column-execute")
    row = copy_row(setup.proposal, kind="retired_effect")
    tenant = setup.graph.tenant.pk
    before = _state(tenant, row)
    outcome, statements = _attempt(
        tenant, lambda: execute(setup.graph.actor, row.pk, expected_version=row.version)
    )
    assert isinstance(outcome, cycle_errors.ProposalIntegrityError), outcome
    _no_dml(statements)
    assert _state(tenant, row) == before


def test_r1_a_forged_execute_on_an_occupied_card_is_a_handled_refusal(
    settings: SettingsWrapper,
) -> None:
    """Control: execute() refuses the held intent itself, and the card answers 422."""
    setup, proposal = _occupied("r1-card-occupied")
    tenant = setup.graph.tenant.pk
    before = _state(tenant, proposal)
    session = _session(setup, settings)
    with CaptureQueriesContext(connection) as queries:
        response = session.post(
            reverse("approval-card", args=[proposal.pk]),
            {"action": "execute", "expected_version": proposal.version},
        )
    assert response.status_code == 422
    _no_domain_dml([query["sql"] for query in queries.captured_queries])
    assert _state(tenant, proposal) == before


# 22-05b3b. Completion consumes only its stored row's own exact receipt, and a reopening
# names its predecessor by business intent and invalidates every sibling without one.


def _reopen_spec(cycle: ServiceCycle) -> ProposalInput:
    """The reopening input propose_reopen derives for the cycle's current amendment."""
    return ProposalInput(
        action_kind=ActionKind.CYCLE_COMPLETION,
        step_key=f"reopen:{cycle.amendment}",
        reason="Conferir uma evidência nova.",
        reopen=True,
        generation_id=uuid4(),
        affected_scope=(cycle.pk,),
    )


def test_d10_a_damaged_same_intent_predecessor_is_refused() -> None:
    setup, cycle = _closed("d10-same-intent")
    graph = setup.graph  # type: ignore[attr-defined]
    row = stored_row(
        graph,
        cycle,
        RowShape(
            kind=ActionKind.CYCLE_COMPLETION,
            blob={"step_key": "damaged"},
            intent=_intent(cycle, _reopen_spec(cycle)),
        ),
    )
    before = _state(graph.tenant.pk, row)
    outcome, statements = _attempt(graph.tenant.pk, _propose_reopen(graph.actor, cycle))
    assert isinstance(outcome, cycle_errors.ProposalIntegrityError), outcome
    _no_dml(statements)
    assert _state(graph.tenant.pk, row) == before


def test_d10_a_different_intent_with_the_same_json_step_is_not_the_predecessor() -> (
    None
):
    setup, cycle = _closed("d10-other-intent")
    graph = setup.graph  # type: ignore[attr-defined]
    spec = _reopen_spec(cycle)
    shape = RowShape(
        kind=ActionKind.CYCLE_COMPLETION, blob=spec.as_data(), intent=OTHER_INTENT
    )
    stored_row(graph, cycle, shape)
    proposal, _statements = _attempt(
        graph.tenant.pk, _propose_reopen(graph.actor, cycle)
    )
    assert isinstance(proposal, ActionProposal), proposal
    assert proposal.previous_id is None
    assert proposal.business_intent_key == _intent(cycle, spec)


def test_d10_a_genuine_reopening_revision_supersedes_its_predecessor() -> None:
    """Control: the genuine predecessor is still found and superseded."""
    setup, cycle = _closed("d10-genuine")
    graph = setup.graph  # type: ignore[attr-defined]
    with tenant_context(graph.tenant.pk):
        first = _propose_reopen(graph.actor, cycle)()
        cycle.refresh_from_db()
        second = _propose_reopen(graph.actor, cycle)()
        assert isinstance(first, ActionProposal), first
        assert isinstance(second, ActionProposal), second
        first.refresh_from_db()
    assert (second.previous_id, first.state) == (first.pk, ProposalState.CANCELLED)


def test_d10_reopen_authority_comes_before_generation_diagnostics() -> None:
    setup = completion_setup("d10-authority")
    graph = setup.graph
    with tenant_context(graph.tenant.pk):
        cycle = ServiceCycle.objects.get(pk=setup.cycle.pk)
    # graph.staff may complete but not reopen; the open cycle has no generation yet.
    outcome, statements = _attempt(graph.tenant.pk, _propose_reopen(graph.staff, cycle))
    assert isinstance(outcome, PermissionDenied), outcome
    _no_dml(statements)


@pytest.mark.parametrize("operation", ["apply", "freeze"])
def test_m13_a_detached_instance_cannot_borrow_another_operation_s_receipt(
    operation: str,
) -> None:
    """M3's completion witness: the receipt proves its own stored row, not a claim."""
    setup, notice = _bound_notice(f"m13-detached-{operation}")
    with tenant_context(notice.tenant_id):
        claim = ActionProposal.objects.get(pk=notice.pk)
    claim.action_kind = ActionKind.CYCLE_COMPLETION
    claim.input_spec = ProposalInput(
        action_kind=ActionKind.CYCLE_COMPLETION, step_key="completion"
    ).as_data()
    outcome, statements = _attempt(
        notice.tenant_id, _consume(setup.graph.actor, operation, claim)
    )
    assert isinstance(outcome, cycle_errors.ProposalIntegrityError), outcome
    _no_dml(statements)


@pytest.mark.parametrize("operation", ["apply", "freeze"])
def test_m13_a_stale_instance_cannot_redirect_to_another_cycle(operation: str) -> None:
    setup = completion_setup(f"m13-stale-{operation}")
    graph = setup.graph
    with tenant_context(graph.tenant.pk):
        proposal = approved_completion(setup)
        other = open_cycle(
            graph.actor,
            graph.engagement.pk,
            PERIOD.replace(month=PERIOD.month + 1),
            graph.definition.pk,
            idempotency_key=f"m13-stale-{operation}-next",
        )
    marker(proposal)
    proposal.cycle_id = other.id
    outcome, statements = _attempt(
        graph.tenant.pk, _consume(graph.actor, operation, proposal)
    )
    assert isinstance(outcome, cycle_errors.ProposalIntegrityError), outcome
    _no_dml(statements)


@pytest.mark.parametrize("operation", ["apply", "freeze"])
def test_m13_a_stored_input_contradicting_its_frozen_operation_is_refused(
    operation: str,
) -> None:
    setup = completion_setup(f"m13-contradicting-{operation}")
    with tenant_context(setup.graph.tenant.pk):
        source = approved_completion(setup)
    row = copy_row(source, blob=_valid_contradiction(source))
    marker(row)
    outcome, statements = _attempt(
        row.tenant_id, _consume(setup.graph.actor, operation, row)
    )
    assert isinstance(outcome, cycle_errors.ProposalIntegrityError), outcome
    _no_dml(statements)


@pytest.mark.parametrize("history", ["missing", "conflicting"])
def test_m13_freeze_needs_the_genuine_completion_s_exact_receipt(history: str) -> None:
    setup = completion_setup(f"m13-freeze-{history}")
    with tenant_context(setup.graph.tenant.pk):
        proposal = approved_completion(setup)
    if history == "conflicting":
        marker(proposal, business_intent_key=OTHER_INTENT)
    outcome, statements = _attempt(
        proposal.tenant_id, _consume(setup.graph.actor, "freeze", proposal)
    )
    assert isinstance(outcome, cycle_errors.ProposalIntegrityError), outcome
    _no_dml(statements)


@pytest.mark.parametrize("operation", ["apply", "freeze"])
def test_m13_an_unauthorized_caller_is_refused_before_the_identity_is_compared(
    operation: str,
) -> None:
    setup = completion_setup(f"m13-order-{operation}")
    graph = setup.graph
    with tenant_context(graph.tenant.pk):
        proposal = approved_completion(setup)
        outsider = User.objects.create_user(email=f"m13-out-{operation}@example.test")
        Membership.objects.create(
            tenant=graph.tenant, user=outsider, role=TenantRole.STAFF_ACCOUNTANT
        )
    marker(proposal)
    proposal.digest = "0" * 64
    outcome, statements = _attempt(
        graph.tenant.pk, _consume(outsider, operation, proposal)
    )
    assert isinstance(outcome, Http404), outcome
    _no_dml(statements)


def test_m14_a_valid_reopening_invalidates_a_mixed_supported_sibling() -> None:
    setup, reviewer, decided, cycle = _reopening("m14-mixed-sibling")
    sibling = _sibling(setup, cycle)
    marker(sibling)
    marker(sibling, business_intent_key=OTHER_INTENT)
    markers = _markers(sibling)
    with tenant_context(cycle.tenant_id):
        assert execute(reviewer, decided.pk, expected_version=decided.version).executed
        sibling.refresh_from_db()
    assert sibling.state == ProposalState.INVALIDATED
    assert _markers(sibling) == markers
    outcome, statements = _attempt(
        cycle.tenant_id,
        lambda: execute(reviewer, sibling.pk, expected_version=sibling.version),
    )
    assert isinstance(outcome, cycle_errors.MarkerConflict), outcome
    _no_dml(statements)


# 22-05b4. The outbox reads its claim's target through the same fence, as the trusted
# system path, and refuses each known defect with its own pre-start code before any
# write-capable revalidation; the next good claim is still sent.


def test_a1_the_system_path_skips_the_portfolio_check() -> None:
    """Control: the system path reads as no one, so an unassigned initiator is moot."""
    setup = approval_graph("a1-system-path")
    graph = setup.graph
    with tenant_context(graph.tenant.pk):
        ClientAssignment.objects.filter(client=graph.client, user=graph.staff).delete()
    outcome, _statements = _attempt(
        graph.tenant.pk, lambda: revalidate(None, setup.proposal.pk)
    )
    assert not isinstance(outcome, Exception), outcome


# R2: one ordered pre-start taxonomy on the locked claim target.

TAXONOMY = {
    "missing-proposal": "proposal_missing",
    "missing-receipt": "execution_missing",
    "unknown-kind": "proposal_integrity",
    "contradictory": "proposal_integrity",
    "corrupt": "proposal_integrity",
    "negative-scale": "proposal_integrity",
    # The commands' eager marker conflict must not change the outbox's code.
    "conflict-plus-corrupt": "proposal_integrity",
    "crossed-plus-conflict": "effect_kind_mismatch",
    "occupied": "execution_conflict",
    "publication-as-email": "effect_kind_mismatch",
    "email-as-publication": "effect_kind_mismatch",
}
R2_MARKERS: dict[str, tuple[dict[str, object], ...]] = {
    "conflict-plus-corrupt": ({"business_intent_key": OTHER_INTENT},),
    "crossed-plus-conflict": ({}, {"business_intent_key": OTHER_INTENT}),
    "negative-scale": ({},),
    "publication-as-email": ({},),
}


def _r2_row(case: str, setup: ApprovalGraph) -> ActionProposal:
    email = ProposalInput(
        action_kind=ActionKind.EMAIL_NOTICE,
        step_key=f"r2-{case}",
        recipient_ids=(setup.contact.pk,),
        subject="Aviso",
        body="Corpo.",
    )
    money = (MoneyBinding(LINK, "valor_total", "BRL", -1, "ROUND_HALF_EVEN"),)
    corrupt = RowShape(kind=ActionKind.EMAIL_NOTICE, blob=_email_blob(setup))
    publication = RowShape(
        kind=ActionKind.CLIENT_PUBLICATION,
        spec=replace(email, action_kind=ActionKind.CLIENT_PUBLICATION),
    )
    shapes = {
        "missing-receipt": RowShape(kind=ActionKind.EMAIL_NOTICE, spec=email),
        "unknown-kind": RowShape(kind=ActionKind.EMAIL_NOTICE, spec=email),
        "contradictory": RowShape(
            kind=ActionKind.EMAIL_NOTICE,
            blob={**email.as_data(), "action_kind": ActionKind.REQUEST_WAIVER},
        ),
        "corrupt": corrupt,
        "conflict-plus-corrupt": corrupt,
        "negative-scale": RowShape(
            kind=ActionKind.EMAIL_NOTICE,
            blob=dict(replace(email, money=money).as_data()),
        ),
        "publication-as-email": publication,
        "crossed-plus-conflict": publication,
    }
    unknown = case == "unknown-kind"
    row = stored_row(
        setup.graph,
        setup.cycle,
        shapes[case],
        ProposalState.CANCELLED if unknown else ProposalState.APPROVED,
    )
    if unknown:
        row = copy_row(row, kind="retired_effect", state=ProposalState.APPROVED)
    for changes in R2_MARKERS.get(case, ()):
        marker(row, **changes)
    return row


def _target(
    case: str, setup: ApprovalGraph, first: ActionProposal
) -> tuple[dict[str, object], ActionProposal | None]:
    if case == "missing-proposal":
        return {"proposal_id": None}, None
    if case == "email-as-publication":
        return {"kind": "approved_publication_notice"}, first
    if case == "occupied":
        # The superseded revision: no marker of its own; the executed one holds its key.
        assert first.previous_id is not None
        with tenant_context(first.tenant_id):
            superseded = ActionProposal.objects.get(pk=first.previous_id)
        return {"proposal_id": superseded.pk}, superseded
    row = _r2_row(case, setup)
    return {"proposal_id": row.pk}, row


@pytest.mark.parametrize("case", list(TAXONOMY))
def test_r2_each_known_refusal_has_its_own_pre_start_code(
    settings: SettingsWrapper, case: str
) -> None:
    dispatched = _dispatch_bad_then_good(
        settings, f"r2-{case}", lambda setup, first: _target(case, setup, first)
    )
    _refused_then_identified(dispatched, TAXONOMY[case])


# R3: damaged frozen wire is `frozen_mime_changed`, at the hooks and through the worker.

WIRE: dict[str, tuple[dict[str, object], tuple[str, ...]]] = {
    "bad-base64": ({"mime_base64": "!!not base64!!"}, ()),
    "missing-from": ({}, ("from",)),
    "non-text-from": ({"from": 7}, ()),
}


def _damaged(first: ActionProposal, case: str) -> ActionProposal:
    payload, drop = WIRE[case]
    return copy_row(first, state=ProposalState.APPROVED, payload=payload, drop=drop)


@pytest.mark.parametrize("case", list(WIRE))
def test_r3_the_prepare_hook_refuses_damaged_wire_with_one_code(case: str) -> None:
    setup = reviewable(f"r3-direct-{case}")
    graph = setup.graph
    with tenant_context(graph.tenant.pk):
        first = execute(
            graph.actor, setup.proposal.pk, expected_version=setup.proposal.version
        ).proposal
        message = OutboundMessage.objects.get(proposal_id=first.pk)
    message.proposal_id = _damaged(first, case).pk
    outcome: object = None
    with tenant_context(graph.tenant.pk):
        try:
            approved_delivery._prepare(message)
        except Exception as error:  # noqa: BLE001 - the type and code are the assertion
            outcome = error
    assert isinstance(outcome, ValueError), outcome
    assert str(outcome) == "frozen_mime_changed"


def test_r3_damaged_wire_reaching_prepare_cancels_only_that_claim(
    settings: SettingsWrapper, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The validity hook is passed through so the claim really reaches prepare."""

    def target(
        _setup: ApprovalGraph, first: ActionProposal
    ) -> tuple[dict[str, object], ActionProposal]:
        with tenant_context(first.tenant_id):
            bad = OutboundMessage.objects.get(proposal_id=first.pk)
        definition = KINDS["approved_email"]
        real = definition.still_valid

        def passes_bad(message: OutboundMessage) -> tuple[bool, str]:
            return (True, "") if message.pk == bad.pk else real(message)

        monkeypatch.setitem(
            KINDS, "approved_email", replace(definition, still_valid=passes_bad)
        )
        row = _damaged(first, "bad-base64")
        return {"proposal_id": row.pk}, row

    dispatched = _dispatch_bad_then_good(settings, "r3-worker", target)
    _refused_then_identified(dispatched, "frozen_mime_changed")


def test_r3_damaged_wire_is_refused_by_the_validity_hook_before_revalidation(
    settings: SettingsWrapper,
) -> None:
    """An exactly executed row meets the hook's own wire check: nothing invalidates it.

    The hook refuses before the write-capable revalidation, which would record the
    damaged frozen bytes as drift.
    """

    def target(
        _setup: ApprovalGraph, first: ActionProposal
    ) -> tuple[dict[str, object], ActionProposal]:
        row = _damaged(first, "bad-base64")
        marker(row)
        return {"proposal_id": row.pk}, row

    dispatched = _dispatch_bad_then_good(settings, "r3-hook", target)
    _refused_then_identified(dispatched, "frozen_mime_changed")
