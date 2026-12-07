"""Live fiscal approvals and legacy confirmation after retiring the closure checks."""

from __future__ import annotations

from datetime import timedelta
from typing import TYPE_CHECKING

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from apps.core.tenancy import tenant_context
from apps.cycles.bulk import BulkItem, BulkItemState, BulkKind, BulkOperationState
from apps.cycles.bulk_contracts import Selection
from apps.cycles.effects.delivery import _valid
from apps.cycles.effects.stored import INTEGRITY_MESSAGE
from apps.cycles.errors import ProposalIntegrityError
from apps.cycles.models import ActionProposal, Approval, ApprovalDecision, ProposalState
from apps.cycles.services.approvals import approve, reject
from apps.cycles.services.bulk import preview_bulk
from apps.cycles.services.cycle import open_cycle
from apps.cycles.services.proposed_transitions import propose_waiver
from apps.cycles.tasks import run_bulk_operation
from apps.delivery.models import OutboundMessage
from tests.cycles.bulk_fixtures import confirm
from tests.integrations.ciencia_fixtures import CienciaWorld, ciencia_world, outcome
from tests.ui.refusal_contract import assert_readable_refusal

if TYPE_CHECKING:
    from pathlib import Path

    from pytest_django.fixtures import SettingsWrapper

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture
def world(
    settings: SettingsWrapper, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> CienciaWorld:
    return ciencia_world(settings, tmp_path, monkeypatch, received=1)


def _legacy(world: CienciaWorld) -> ActionProposal:
    request = world.capture.setup.request
    with tenant_context(world.tenant_id):
        return propose_waiver(
            world.graph.staff,
            request.pk,
            reason="Documento dispensado.",
            expected_version=request.version,
        )


def _enable_bulk(world: CienciaWorld) -> None:
    tenant = world.graph.tenant
    tenant.features = [*tenant.features, "bulk_r1"]
    tenant.save(update_fields=["features"])


def test_legacy_bulk_confirmation_queues_without_reading_proposals(
    world: CienciaWorld,
) -> None:
    _enable_bulk(world)
    legacy = _legacy(world)
    actor = world.graph.actor
    with tenant_context(world.tenant_id):
        preview = preview_bulk(actor, BulkKind.APPROVE_ITEMS, Selection((legacy.pk,)))
        with CaptureQueriesContext(connection) as queries:
            operation = confirm(actor, preview)
        assert operation.state == BulkOperationState.QUEUED
        assert operation.items.get(subject_ref=str(legacy.pk)).state == (
            BulkItemState.PENDING
        )
    reads = [
        entry["sql"]
        for entry in queries.captured_queries
        if ActionProposal._meta.db_table in entry["sql"]
    ]
    assert reads == []


@pytest.mark.parametrize("changed", [False, True], ids=["current", "decided"])
def test_confirmed_bulk_uses_the_live_fiscal_item_fence(
    world: CienciaWorld, changed: bool
) -> None:
    _enable_bulk(world)
    legacy, fiscal = _legacy(world), world.proposal()
    actor = world.graph.actor
    with tenant_context(world.tenant_id):
        preview = preview_bulk(
            actor, BulkKind.APPROVE_ITEMS, Selection((legacy.pk, fiscal.pk))
        )
        operation = confirm(actor, preview)
        assert set(operation.items.values_list("state", flat=True)) == {
            BulkItemState.PENDING
        }
        if changed:
            reject(actor, fiscal.pk, expected_version=fiscal.version, reason="Rever.")
    run_bulk_operation(str(world.tenant_id), str(operation.pk))
    with tenant_context(world.tenant_id):
        items = {
            item.subject_ref: item
            for item in BulkItem.objects.filter(operation=operation)
        }
        expected = {legacy.pk: legacy.digest}
        fiscal_item = items[str(fiscal.pk)]
        assert items[str(legacy.pk)].state == BulkItemState.DONE
        if changed:
            assert (fiscal_item.state, fiscal_item.result_json) == (
                BulkItemState.SKIPPED_CHANGED,
                {"code": "subject_changed"},
            )
        else:
            assert fiscal_item.state == BulkItemState.DONE
            expected[fiscal.pk] = fiscal.digest
        approved = dict(
            Approval.objects.filter(
                approver=actor, decision=ApprovalDecision.APPROVE
            ).values_list("proposal_id", "digest")
        )
        assert approved == expected
    assert world.provider_rows() == (0, 0, 0)


@pytest.mark.parametrize("wrong_kind", [True, False], ids=["wrong-kind", "truncated"])
def test_fiscal_approval_and_revision_refuse_damaged_stored_input(
    world: CienciaWorld, monkeypatch: pytest.MonkeyPatch, wrong_kind: bool
) -> None:
    row = world.proposal()
    damaged = (
        _legacy(world).input_spec
        if wrong_kind
        else {**row.input_spec, "fiscal_documents": ["not-a-uuid"]}
    )
    load = ActionProposal.from_db

    def read_damaged(
        _cls: type[ActionProposal], db: str, fields: list[str], values: list[object]
    ) -> ActionProposal:
        stored = load(db, fields, values)
        if stored.pk == row.pk and "input_spec" in fields:
            stored.input_spec = damaged
        return stored

    # Simulate a damaged read of a writer-built row, not an alternate insert path.
    monkeypatch.setattr(ActionProposal, "from_db", classmethod(read_damaged))
    with tenant_context(world.tenant_id):
        refused = outcome(
            lambda: approve(world.graph.actor, row.pk, expected_version=row.version)
        )
        assert isinstance(refused, ProposalIntegrityError), refused
        envelope = OutboundMessage(kind="approved_email", proposal_id=row.pk)
        ordered = outcome(lambda: _valid(envelope))
        assert ordered == (False, "proposal_integrity"), ordered
    setup = world.capture.setup
    url = reverse("proposal-create", args=[row.cycle_id]) + f"?revisao_de={row.pk}"
    browser = setup.firm(world.graph.staff)
    for response in (browser.get(url), browser.post(url, {})):
        assert_readable_refusal(
            response,
            status=422,
            reason=INTEGRITY_MESSAGE,
            back=reverse("cycle-detail", args=[row.cycle_id]),
        )
    with tenant_context(world.tenant_id):
        saved = ActionProposal.objects.values_list("state", "version").get(pk=row.pk)
        assert saved == (ProposalState.AWAITING, row.version)
        assert not Approval.objects.filter(proposal=row).exists()


def test_the_revision_route_keeps_404_for_another_cycle(world: CienciaWorld) -> None:
    row = world.proposal()
    setup = world.capture.setup
    graph = world.graph
    with tenant_context(world.tenant_id):
        other = open_cycle(
            graph.actor,
            graph.engagement.pk,
            setup.cycle.period_start + timedelta(days=30),
            graph.definition.pk,
            idempotency_key="fiscal-revision-other-cycle",
        )
    url = reverse("proposal-create", args=[other.id]) + f"?revisao_de={row.pk}"
    assert setup.firm(world.graph.staff).get(url).status_code == 404


def test_fiscal_approval_cannot_authorize_an_email_envelope(
    world: CienciaWorld,
) -> None:
    row = world.approved()
    with tenant_context(world.tenant_id):
        allowed = _valid(OutboundMessage(kind="approved_email", proposal_id=row.pk))
    assert allowed == (False, "effect_kind_mismatch")
    assert world.provider_rows() == (0, 0, 0)
