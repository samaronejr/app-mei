"""While no fiscal effect is registered, no Ciencia proposal is created, decided or run.

AXRM-022-SCAFFOLD: the propose-time refusal of 22-04 and 22-06a's stored fiscal rows,
refused at every door. 22-06b keys it on the registry, which production leaves empty
until 22-14 registers the effect; deleted in 22-14.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
from typing import TYPE_CHECKING, cast

import pytest
from django.core.exceptions import ValidationError
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from apps.core.refusal import sentences
from apps.core.tenancy import tenant_context
from apps.cycles import errors as cycle_errors
from apps.cycles.bulk import BulkItem, BulkItemState, BulkKind
from apps.cycles.bulk_contracts import Selection
from apps.cycles.effects import build
from apps.cycles.effects.build import BuildError
from apps.cycles.effects.executors import execute
from apps.cycles.effects.inputs import ProposalDraft, ProposalInput
from apps.cycles.effects.manifest import ActionKind
from apps.cycles.models import (
    ActionExecution,
    ActionProposal,
    Approval,
    CycleEvent,
    EvidenceRequest,
    ProposalState,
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
from apps.cycles.services.cycle import open_cycle
from apps.cycles.services.proposed_transitions import propose_waiver
from apps.cycles.tasks import run_bulk_operation
from tests.browser.harness import mfa_session_cookie
from tests.cycles.bulk_fixtures import confirm
from tests.cycles.bulk_history import (
    _as_eligible_before_this_part,
    _queued_before_this_part,
)
from tests.integrations.ciencia_fixtures import manifestation_kind, register_ciencia
from tests.integrations.ciencia_storage_rows import (
    StorageWorld,
    fiscal_proposal,
    legacy_proposal,
    storage_world,
    waiver_inputs,
)

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path
    from uuid import UUID

    from pytest_django.fixtures import SettingsWrapper

    from apps.cycles.bulk import BulkOperation
    from apps.obligations.models import FiscalDocument
    from tests.integrations.capture_fixtures import CaptureWorld

pytestmark = pytest.mark.django_db(transaction=True)
REFUSAL = "fiscal_manifestation_unavailable"
WRITES = ("INSERT", "UPDATE", "DELETE")


@dataclass
class Closed:
    """A proposal-ready graph: open cycle, assigned initiator, one received NF-e."""

    storage: StorageWorld

    @property
    def world(self) -> CaptureWorld:
        return self.storage.capture

    @property
    def document(self) -> FiscalDocument:
        return self.storage.document

    @property
    def cycle(self) -> ServiceCycle:
        with tenant_context(self.world.tenant_id):
            return ServiceCycle.objects.get(pk=self.world.setup.cycle.pk)

    def inputs(self, kind: object, *, documents: int = 1) -> ProposalInput:
        return ProposalInput(
            action_kind=cast("ActionKind", kind),
            step_key="ciencia",
            fiscal_document_ids=(self.document.pk,) * documents,
            provider_link_id=self.world.link.pk if documents else None,
        )

    def storage_inputs(self) -> ProposalInput:
        return self.inputs(manifestation_kind())

    def counts(self) -> tuple[list[UUID], int, int, int, int]:
        with tenant_context(self.world.tenant_id):
            return (
                sorted(ActionProposal.objects.values_list("pk", flat=True)),
                CycleEvent.objects.count(),
                Approval.objects.count(),
                ActionExecution.objects.count(),
                self.cycle.version,
            )


@pytest.fixture
def closed(
    settings: SettingsWrapper, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Closed:
    monkeypatch.delitem(
        build.FISCAL_EFFECTS, ActionKind.FISCAL_MANIFESTATION, raising=False
    )
    return Closed(storage_world(settings, tmp_path, monkeypatch))


def _attempt(closed: Closed, call: Callable[[], object]) -> tuple[object, list[str]]:
    """Run the real command; capture its outcome and every statement it issued."""
    outcome: object
    with (
        tenant_context(closed.world.tenant_id),
        CaptureQueriesContext(connection) as queries,
    ):
        try:
            outcome = call()
        except Exception as error:  # noqa: BLE001 - the outcome is the assertion
            outcome = error
    return outcome, [query["sql"] for query in queries.captured_queries]


def _refused_without_writes(outcome: object, statements: list[str]) -> None:
    assert isinstance(outcome, ValidationError), outcome
    assert outcome.code == REFUSAL, outcome
    written = [sql for sql in statements if sql.lstrip().upper().startswith(WRITES)]
    assert written == [], written


@pytest.mark.parametrize(
    ("form", "documents"),
    [("enum", 1), ("enum", 2), ("string", 0)],
    ids=["one-document", "same-document-twice", "bare-string-no-selection"],
)
def test_propose_refuses_every_fiscal_selection_without_writing(
    closed: Closed, form: str, documents: int
) -> None:
    # Resolved here, not at collection, so a parent without the kind fails on its
    # contract (manifestation_kind's assertion) rather than at import.
    kind: object = manifestation_kind() if form == "enum" else "fiscal_manifestation"
    before = closed.counts()
    cycle = closed.cycle
    outcome, statements = _attempt(
        closed,
        lambda: propose(
            closed.world.setup.graph.staff,
            cycle.pk,
            ProposalDraft(
                closed.inputs(kind, documents=documents),
                expires_at=timezone.now() + timedelta(hours=72),
            ),
            expected_version=cycle.version,
        ),
    )
    _refused_without_writes(outcome, statements)
    assert closed.counts() == before


@pytest.mark.parametrize("registered", [False, True], ids=["production", "registered"])
def test_the_refusal_is_keyed_on_the_registered_fiscal_effect(
    closed: Closed, monkeypatch: pytest.MonkeyPatch, registered: bool
) -> None:
    """Production registers no fiscal effect before 22-14; a test fixture may."""
    assert getattr(build, "FISCAL_EFFECTS", None) == {}
    if registered:
        register_ciencia(monkeypatch)
    before = closed.counts()
    cycle = closed.cycle
    outcome, statements = _attempt(
        closed,
        lambda: propose(
            closed.world.setup.graph.staff,
            cycle.pk,
            ProposalDraft(closed.storage_inputs(), timezone.now() + timedelta(days=1)),
            expected_version=cycle.version,
        ),
    )
    if registered:
        # The builder runs and refuses on its own: this graph has no client authority.
        assert isinstance(outcome, BuildError), outcome
        assert outcome.code == "ciencia_authority_missing"
        assert not [
            sql for sql in statements if sql.lstrip().upper().startswith(WRITES)
        ]
    else:
        _refused_without_writes(outcome, statements)
    assert closed.counts() == before


def test_a_legacy_proposal_on_the_same_graph_still_succeeds(closed: Closed) -> None:
    request = closed.world.setup.request
    with tenant_context(closed.world.tenant_id):
        proposal = propose_waiver(
            closed.world.setup.graph.staff,
            request.pk,
            reason="Synthetic reason",
            expected_version=request.version,
        )
    assert proposal.action_kind == ActionKind.REQUEST_WAIVER
    assert proposal.state == ProposalState.AWAITING


# 22-06a: a stored row is refused from its STORED kind, whatever its blob decodes to.

BLOBS = ["fiscal-blob", "decodable-waiver-blob", "undecodable-blob"]
COMMANDS = [
    "approve",
    "reject",
    "cancel",
    "revalidate-actor",
    "revalidate-system",
    "execute",
]


def _row(closed: Closed, blob: str, state: str) -> ActionProposal:
    """A stored fiscal row whose blob decodes as itself, as a waiver, or not at all."""
    data = {
        "fiscal-blob": None,
        "decodable-waiver-blob": waiver_inputs(closed.storage).as_data(),
        "undecodable-blob": {"action_kind": ActionKind.FISCAL_MANIFESTATION},
    }[blob]
    return fiscal_proposal(closed.storage, state, blob=data)


def _unavailable(closed: Closed) -> str:
    """The kind's own refusal, as propose words it: not the corrupt-input one."""
    cycle = closed.cycle
    outcome, _statements = _attempt(
        closed,
        lambda: propose(
            closed.world.setup.graph.staff,
            cycle.pk,
            ProposalDraft(closed.storage_inputs(), timezone.now() + timedelta(days=1)),
            expected_version=cycle.version,
        ),
    )
    assert isinstance(outcome, ValidationError), outcome
    return sentences(outcome)


def _snapshot(closed: Closed, row: ActionProposal) -> tuple[object, ...]:
    with tenant_context(closed.world.tenant_id):
        kept = ActionProposal.objects.get(pk=row.pk)
        request = EvidenceRequest.objects.get(pk=closed.world.setup.request.pk)
        return (
            kept.state,
            kept.version,
            bytes(kept.manifest_bytes),
            kept.input_spec,
            kept.invalidation_reasons,
            CycleException.objects.count(),
            (request.state, request.version),
            closed.counts(),
        )


@pytest.mark.parametrize("blob", BLOBS)
@pytest.mark.parametrize("command", COMMANDS)
def test_a_stored_fiscal_row_is_refused_from_its_stored_kind(
    closed: Closed, command: str, blob: str
) -> None:
    """Before any blob is read, so never as an integrity refusal (STK-01..03)."""
    state = ProposalState.APPROVED if command == "execute" else ProposalState.AWAITING
    row = _row(closed, blob, state)
    graph = closed.world.setup.graph
    before = _snapshot(closed, row)
    calls: dict[str, Callable[[], object]] = {
        "approve": lambda: approve(graph.actor, row.pk, expected_version=row.version),
        "reject": lambda: reject(
            graph.actor, row.pk, expected_version=row.version, reason="Motivo."
        ),
        "cancel": lambda: cancel(graph.staff, row.pk, expected_version=row.version),
        "revalidate-actor": lambda: revalidate(graph.actor, row.pk),
        "revalidate-system": lambda: revalidate(None, row.pk),
        "execute": lambda: execute(graph.staff, row.pk, expected_version=row.version),
    }
    outcome, statements = _attempt(closed, calls[command])
    _refused_without_writes(outcome, statements)
    assert _snapshot(closed, row) == before


@pytest.mark.parametrize("named", ["revision", "new-draft"])
def test_a_legacy_draft_cannot_supersede_a_fiscal_row_under_its_intent(
    closed: Closed, named: str
) -> None:
    """D2's fiscal predecessor: refused by its kind, before any version diagnostic."""
    spec = waiver_inputs(closed.storage)
    cycle = closed.cycle
    row = fiscal_proposal(closed.storage, intent=_intent(cycle, spec))
    before = _snapshot(closed, row)
    revision = named == "revision"
    outcome, statements = _attempt(
        closed,
        lambda: propose(
            closed.world.setup.graph.staff,
            cycle.pk,
            ProposalDraft(
                spec,
                timezone.now() + timedelta(hours=72),
                previous_id=row.pk if revision else None,
                previous_version=row.version if revision else None,
            ),
            expected_version=cycle.version,
        ),
    )
    _refused_without_writes(outcome, statements)
    assert _snapshot(closed, row) == before


def _session(closed: Closed) -> Client:
    # capture_world's ingest setup already enrolled the actor's authenticator.
    graph = closed.world.setup.graph
    host = f"{graph.tenant.slug}.localhost"
    client = Client(SERVER_NAME=host, raise_request_exception=False)
    cookie = mfa_session_cookie(graph.actor, f"http://{host}/")
    client.cookies[cookie["name"]] = cookie["value"]
    return client


@pytest.mark.parametrize("state", [ProposalState.AWAITING, ProposalState.APPROVED])
def test_a_stored_fiscal_card_is_read_only_history(closed: Closed, state: str) -> None:
    row = _row(closed, "decodable-waiver-blob", state)
    response = _session(closed).get(reverse("approval-card", args=[row.pk]))
    assert response.status_code == 200
    page = response.content.decode()
    assert 'name="action"' not in page
    assert "revisao_de=" not in page
    for flag in ("may_execute", "may_approve", "may_cancel", "may_propose"):
        assert response.context[flag] is False, flag
    assert response.context["awaiting"] is False
    assert response.context["open"] is False
    assert response.context.get("effect_unavailable") is True


@pytest.mark.parametrize("blob", BLOBS)
@pytest.mark.parametrize(
    "action", ["approve", "reject", "cancel", "revalidate", "execute"]
)
def test_a_forged_decision_on_a_stored_fiscal_card_is_refused(
    closed: Closed, action: str, blob: str
) -> None:
    """The card answers with itself, read-only: not an integrity page, never a write."""
    state = ProposalState.APPROVED if action == "execute" else ProposalState.AWAITING
    row = _row(closed, blob, state)
    before = _snapshot(closed, row)
    response = _session(closed).post(
        reverse("approval-card", args=[row.pk]),
        {"action": action, "expected_version": row.version, "reason": "Motivo."},
    )
    assert response.status_code == 422
    assert response.context.get("effect_unavailable") is True
    assert _snapshot(closed, row) == before


@pytest.mark.parametrize("method", ["get", "post"])
def test_the_revision_route_refuses_a_stored_fiscal_predecessor(
    closed: Closed, method: str
) -> None:
    row = _row(closed, "fiscal-blob", ProposalState.AWAITING)
    cycle = closed.cycle
    before = _snapshot(closed, row)
    url = reverse("proposal-create", args=[cycle.pk]) + f"?revisao_de={row.pk}"
    client = _session(closed)
    response = (
        client.get(url)
        if method == "get"
        else client.post(url, {"expected_version": cycle.version})
    )
    assert response.status_code == 422
    assert response.context["reason"] == _unavailable(closed)
    assert reverse("cycle-detail", args=[cycle.pk]) in response.content.decode()
    assert _snapshot(closed, row) == before


def test_the_revision_route_keeps_404_for_another_cycle(closed: Closed) -> None:
    """Control: a predecessor of another cycle is not disclosed at all."""
    row = _row(closed, "fiscal-blob", ProposalState.AWAITING)
    graph = closed.world.setup.graph
    with tenant_context(closed.world.tenant_id):
        other = open_cycle(
            graph.actor,
            graph.engagement.pk,
            closed.cycle.period_start.replace(
                month=closed.cycle.period_start.month + 1
            ),
            graph.definition.pk,
            idempotency_key="fiscal-revision-other-cycle",
        )
    url = reverse("proposal-create", args=[other.id]) + f"?revisao_de={row.pk}"
    assert _session(closed).get(url).status_code == 404


def _bulk(closed: Closed) -> tuple[ActionProposal, ActionProposal]:
    tenant = closed.world.setup.graph.tenant
    tenant.features = [*tenant.features, "bulk_r1"]
    tenant.save(update_fields=["features"])
    legacy = legacy_proposal(closed.storage)
    return legacy, _row(closed, "fiscal-blob", ProposalState.AWAITING)


def _preview(closed: Closed, *subjects: ActionProposal) -> BulkOperation:
    with tenant_context(closed.world.tenant_id):
        return preview_bulk(
            closed.world.setup.graph.actor,
            BulkKind.APPROVE_ITEMS,
            Selection(tuple(row.pk for row in subjects)),
        )


def test_a_bulk_preview_marks_a_stored_fiscal_row_ineligible(closed: Closed) -> None:
    legacy, fiscal = _bulk(closed)
    operation = _preview(closed, legacy, fiscal)
    items = {row["subject_ref"]: row for row in operation.snapshot_json["items"]}
    assert (items[str(legacy.pk)]["eligible"], items[str(legacy.pk)]["reason"]) == (
        True,
        "",
    )
    assert (items[str(fiscal.pk)]["eligible"], items[str(fiscal.pk)]["reason"]) == (
        False,
        "effect_unavailable",
    )


def test_confirming_an_older_preview_that_marked_it_eligible_is_refused(
    closed: Closed,
) -> None:
    legacy, fiscal = _bulk(closed)
    stale = _as_eligible_before_this_part(_preview(closed, legacy, fiscal), fiscal.pk)
    outcome: object
    try:
        outcome = confirm(closed.world.setup.graph.actor, stale)
    except (cycle_errors.VersionConflict, ValidationError) as error:
        outcome = error
    assert isinstance(outcome, cycle_errors.VersionConflict), outcome
    with tenant_context(closed.world.tenant_id):
        assert not BulkItem.objects.filter(operation_id=stale.pk).exists()


def test_an_already_queued_fiscal_item_is_refused_with_only_its_receipt(
    closed: Closed,
) -> None:
    legacy, fiscal = _bulk(closed)
    operation = _as_eligible_before_this_part(
        _preview(closed, legacy, fiscal), fiscal.pk
    )
    _queued_before_this_part(operation)
    before = _snapshot(closed, fiscal)
    run_bulk_operation(str(closed.world.tenant_id), str(operation.pk))
    with tenant_context(closed.world.tenant_id):
        items = {
            row.subject_ref: row for row in BulkItem.objects.filter(operation=operation)
        }
        approvals = set(Approval.objects.values_list("proposal_id", flat=True))
    refused = items[str(fiscal.pk)]
    assert refused.state == BulkItemState.FAILED
    assert refused.result_json.get("code") == "execution_refused"
    assert refused.result_json.get("detail") == _unavailable(closed)
    assert fiscal.pk not in approvals
    assert items[str(legacy.pk)].state == BulkItemState.DONE
    assert _snapshot(closed, fiscal)[:5] == before[:5]


def test_the_cycle_detail_labels_a_stored_fiscal_row_by_its_kind(
    closed: Closed,
) -> None:
    """Control: the frozen operation labels the row, never its blob's reopen flag."""
    data = {**closed.storage_inputs().as_data(), "reopen": True}
    row = fiscal_proposal(closed.storage, blob=data)
    page = _session(closed).get(reverse("cycle-detail", args=[closed.cycle.pk]))
    assert page.status_code == 200
    text = page.content.decode()
    assert reverse("approval-card", args=[row.pk]) in text
    assert "Reabrir ciclo" not in text
