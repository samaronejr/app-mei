"""Exact finite Ciencia batches extend V1 without changing the R1 vectors."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import date, timedelta
from hashlib import sha256
from typing import TYPE_CHECKING, cast
from uuid import uuid4

import pytest
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models.signals import pre_save
from django.urls import reverse
from django.utils import timezone

from apps.authz.approvals import APPROVE, lock_authorities
from apps.clients.models import Engagement
from apps.core.tenancy import tenant_context
from apps.cycles.effects.build import BuildError
from apps.cycles.effects.executors import ExecutionResult, execute
from apps.cycles.effects.inputs import ProposalInput
from apps.cycles.effects.invalidation import (
    Change,
    Impact,
    RevalidationContext,
    assess_changes,
    compare_manifests,
)
from apps.cycles.effects.manifest import (
    BOUND_COLLECTIONS,
    MESSAGE_ACTIONS,
    ActionKind,
    EffectManifestV1,
    FiscalDocumentEffect,
    canonicalize,
)
from apps.cycles.models import ActionExecution, ActionProposal, Approval, CycleEvent
from apps.cycles.services.approvals import (
    approve,
    configure_approval_policy,
    revalidate,
)
from apps.delivery.models import OutboundMessage
from apps.integrations.call_models import ProviderCall
from apps.integrations.focus.adapter import request_digest
from apps.integrations.models import AuthorityRecord, ClientProviderLink
from apps.integrations.models import ProviderConnection as Connection
from apps.integrations.transport_types import ProviderRequest
from apps.obligations.models import Document, FiscalDocument, FiscalRevision
from apps.tenants.models import Tenant
from tests.cycles.manifest_fixtures import (
    FIRST,
    HASH,
    NOW,
    SECOND,
    THIRD,
    manifest_example,
)
from tests.cycles.test_fiscal_late_changes import FISCAL, assert_refusal, sealed
from tests.integrations.capture_fixtures import START, key
from tests.integrations.ciencia_fixtures import (
    CienciaWorld,
    ciencia_world,
    manifestation_kind,
    outcome,
    register_ciencia,
)
from tests.obligations.fiscal_fixtures import summary
from tests.obligations.test_fiscal_documents import ingest

if TYPE_CHECKING:
    from pathlib import Path

    from pytest_django.fixtures import SettingsWrapper

    from apps.cycles.effects.manifest import JSONValue


def _manifest() -> EffectManifestV1:
    kind = manifestation_kind()
    sample = manifest_example()
    return replace(
        sample,
        action_kind=kind,
        adapter_version="focus.ciencia.v1",
        confirmation_contract_version="focus.ciencia.readback.v1",
        destination={
            "provider": "focus",
            "account_id": FIRST.upper(),
            "operation": "FC-CIE",
        },
        payload={
            "event_type": "ciencia",
            "environment": "fake",
            "maximum_cost_microbrl": 0,
        },
        documents=(
            FiscalDocumentEffect(
                chave=key(2),
                fiscal_revision_id=SECOND.upper(),
                semantic_digest="EF" * 32,
                environment="fake",
            ),
            FiscalDocumentEffect(
                chave=key(1),
                fiscal_revision_id=FIRST.upper(),
                semantic_digest=HASH.upper(),
                environment="fake",
            ),
        ),
        authorization={
            **sample.authorization,
            "client_authority": {
                "id": FIRST.upper(),
                "version": 2,
                "evidence_document_id": THIRD.upper(),
            },
        },
    )


def test_new_kind_has_a_fixed_golden_digest_and_only_its_effective_bindings() -> None:
    manifest = _manifest()
    data = json.loads(manifest.canonical_bytes())

    assert manifest.digest == (
        "cabdadf3798d5e2ee4c7479c4d34a4e70b611bb0406bddc0dd87a7002537d12e"
    )
    # Set members sort by their complete canonical bytes. The dated expiry sorts
    # before null, even though its grant id sorts after the perpetual grant's id.
    assert [row["id"] for row in data["authorization"]["grants"]] == [THIRD, FIRST]
    assert data["schema"] == "axorim.effect.v1"
    assert BOUND_COLLECTIONS[manifest.action_kind] == frozenset(
        {"documents", "authorization"}
    )
    assert manifest.action_kind not in MESSAGE_ACTIONS
    assert data["documents"] == [
        {
            "chave": key(1),
            "fiscal_revision_id": FIRST,
            "semantic_digest": HASH,
            "environment": "fake",
        },
        {
            "chave": key(2),
            "fiscal_revision_id": SECOND,
            "semantic_digest": "ef" * 32,
            "environment": "fake",
        },
    ]
    assert data["authorization"]["client_authority"] == {
        "id": FIRST,
        "version": 2,
        "evidence_document_id": THIRD,
    }
    assert all(
        data[name] == [] for name in ("recipients", "money", "evidence", "observations")
    )
    assert (
        replace(
            manifest, documents=tuple(reversed(manifest.documents))
        ).canonical_bytes()
        == manifest.canonical_bytes()
    )


@pytest.mark.parametrize(
    ("change", "impact"),
    [
        (Change.RECIPIENTS, None),
        (Change.DOCUMENTS, Impact.INVALIDATE),
        (Change.EVIDENCE, None),
        (Change.AMOUNT, None),
        (Change.POLICY, Impact.INVALIDATE),
        (Change.APPROVER, Impact.INVALIDATE),
        (Change.ACCESS_EXPIRED, Impact.INVALIDATE),
        (Change.SOURCE_STALE, None),
        (Change.EXPIRY, Impact.INVALIDATE),
        (Change.BODY, None),
    ],
)
def test_new_kind_defines_every_invalidation_matrix_cell(
    change: Change, impact: Impact | None
) -> None:
    reasons = assess_changes(manifestation_kind(), (change,))
    assert [reason.impact for reason in reasons] == ([] if impact is None else [impact])


@pytest.mark.parametrize("changed", ["revision", "semantic_digest", "environment"])
def test_every_bound_fiscal_fact_changes_the_frozen_digest(changed: str) -> None:
    before = _manifest()
    row = cast("FiscalDocumentEffect", before.documents[0]).copy()
    if changed == "revision":
        row["fiscal_revision_id"] = THIRD
    elif changed == "semantic_digest":
        row["semantic_digest"] = "12" * 32
    else:
        row["environment"] = "homologacao"
    after = replace(before, documents=(row, before.documents[1]))

    assert before.digest != after.digest
    reasons = compare_manifests(
        before.canonical_bytes(),
        after.canonical_bytes(),
        context=RevalidationContext(
            now=NOW, approver_authorized=True, grant_access_valid=True
        ),
    )
    assert "documents_changed" in {reason.code for reason in reasons}
    assert any(reason.invalidates for reason in reasons)


def test_authority_revision_participates_in_the_v1_authorization_binding() -> None:
    before = _manifest()
    after = replace(
        before,
        authorization={
            **before.authorization,
            "client_authority": {
                "id": SECOND,
                "version": 3,
                "evidence_document_id": THIRD,
            },
        },
    )
    reasons = compare_manifests(
        before.canonical_bytes(),
        after.canonical_bytes(),
        context=RevalidationContext(
            now=NOW, approver_authorized=True, grant_access_valid=True
        ),
    )
    assert before.digest != after.digest
    assert "authorization_changed" in {reason.code for reason in reasons}


@pytest.mark.parametrize("count", [0, 101])
def test_batch_size_is_finite_and_bounded_at_the_input_boundary(count: int) -> None:
    kind = manifestation_kind()
    inputs = ProposalInput(
        action_kind=kind,
        step_key="ciencia",
        provider_link_id=uuid4(),
        fiscal_document_ids=tuple(uuid4() for _ in range(count)),
    )
    with pytest.raises(ValidationError):
        inputs.validate()


def test_a_fiscal_selection_cannot_be_hidden_inside_another_action_kind() -> None:
    manifestation_kind()
    inputs = ProposalInput(
        action_kind=ActionKind.REQUEST_WAIVER,
        step_key="waive",
        evidence_request_ids=(uuid4(),),
        reason="Synthetic reason",
        provider_link_id=uuid4(),
        fiscal_document_ids=(uuid4(),),
    )
    with pytest.raises(ValidationError):
        inputs.validate()


# 22-06b: the builder, `bind`, the stored input's round trip and the second approver.
# Each test registers the Focus effect through its fixture (production only at 22-14);
# the parent's propose refuses the kind, so each outcome is captured and asserted.


@pytest.fixture
def world(
    settings: SettingsWrapper, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> CienciaWorld:
    register_ciencia(monkeypatch)
    return ciencia_world(settings, tmp_path, monkeypatch, received=3)


@pytest.mark.django_db(transaction=True)
def test_batch_approval_freezes_exact_keys_revision_digests_authority_and_cost(
    world: CienciaWorld,
) -> None:
    proposal = world.approved()
    frozen = json.loads(bytes(proposal.manifest_bytes))
    assert proposal.input_spec["provider_link_id"] == str(world.capture.link.pk)
    assert frozen["approval_rule"]["separation_of_duties"] is True
    assert frozen["destination"]["account_id"] == str(world.capture.link.connection_id)
    assert frozen["payload"]["event_type"] == "ciencia"
    assert frozen["payload"]["environment"] == "fake"
    assert frozen["payload"]["maximum_cost_microbrl"] == 0
    assert frozen["authorization"]["client_authority"]["id"] == str(world.authority.pk)
    assert frozen["documents"] == [
        {
            "chave": row.document_key,
            "fiscal_revision_id": str(row.current_revision_id),
            "semantic_digest": cast(
                "FiscalRevision", row.current_revision
            ).semantic_digest,
            "environment": row.environment,
        }
        for row in world.documents
    ]
    with tenant_context(world.tenant_id):
        assert Approval.objects.get(proposal=proposal).digest == proposal.digest
    assert world.calls() == []


def _sole_owner(world: CienciaWorld) -> ActionProposal:
    """The owner, sole active staff under an acknowledged policy, proposes the batch."""
    graph = world.graph
    graph.staff.is_active = False
    graph.staff.save(update_fields=["is_active"])
    with tenant_context(world.tenant_id):
        configure_approval_policy(
            graph.actor,
            expected_version=graph.tenant.approval_policy_version,
            allow_self_approval=True,
            acknowledged=True,
        )
    return world.proposal(actor=graph.actor)


@pytest.mark.django_db(transaction=True)
def test_initiator_cannot_approve_even_with_acknowledged_sole_staff_policy(
    world: CienciaWorld,
) -> None:
    proposal = _sole_owner(world)
    rule = json.loads(bytes(proposal.manifest_bytes))["approval_rule"]
    assert rule["separation_of_duties"] is True
    with tenant_context(world.tenant_id):
        result = outcome(
            lambda: approve(
                world.graph.actor,
                proposal.pk,
                expected_version=proposal.version,
                self_approval_acknowledged=True,
            )
        )
        assert isinstance(result, PermissionDenied), result
        assert not Approval.objects.filter(proposal=proposal).exists()


@pytest.mark.django_db(transaction=True)
def test_a_stored_self_approval_never_meets_a_fiscal_quorum(
    world: CienciaWorld,
) -> None:
    """No live path writes the initiator's own approval (approve refuses it)."""
    proposal = _sole_owner(world)
    owner = world.graph.actor
    with tenant_context(world.tenant_id):
        with transaction.atomic():
            approver = lock_authorities({owner.pk}, tenant_id=world.tenant_id)[owner.pk]
            member = approver.snapshot(APPROVE, client_id=proposal.client_id, now=START)
            snapshot = approver.snapshot_data(
                APPROVE, client_id=proposal.client_id, now=START
            )
            Approval.objects.create(
                tenant_id=world.tenant_id,
                client_id=proposal.client_id,
                proposal=proposal,
                proposal_revision=proposal.revision,
                digest=proposal.digest,
                approver=owner,
                membership_id=member["membership_id"],
                membership_version=member["membership_version"],
                authorization_snapshot={"authority": snapshot},
                decision="approve",
                expires_at=proposal.expires_at,
            )
            ActionProposal.objects.filter(pk=proposal.pk).update(
                state="aprovada", version=proposal.version + 1
            )
        result = revalidate(owner, proposal.pk)
        assert not ActionExecution.objects.filter(proposal=proposal).exists()
    assert result.proposal.state == "invalidada"
    assert [reason.code for reason in result.reasons] == ["approval_quorum_missing"]


def _supersede_authority(world: CienciaWorld, status: str, *, evidence: bool) -> None:
    head = world.authority
    with tenant_context(world.tenant_id):
        AuthorityRecord.objects.create(
            tenant_id=world.tenant_id,
            client_id=head.client_id,
            kind=head.kind,
            service=head.service,
            code=head.code,
            status=status,
            valid_from=head.valid_from,
            declared_by=world.graph.actor,
            evidence_document=head.evidence_document if evidence else None,
            supersedes=head,
            version=2,
        )


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("case", ["pending-ineligible", "last-ineligible"])
def test_changed_ciencia_refuses_before_effect(world: CienciaWorld, case: str) -> None:
    proposal = world.proposal()
    selected = world.documents[0 if case == "pending-ineligible" else -1]
    revision = selected.current_revision_id
    assert str(selected.pk) in proposal.input_spec["fiscal_documents"]
    ingest(
        world.capture.setup,
        binding=world.capture.link,
        version=101,
        head_summary={**summary(), "chNFe": selected.document_key},
        fiscal_state="cancelada",
    )
    with tenant_context(world.tenant_id):
        selected.refresh_from_db()
        assert selected.current_revision_id != revision
        assert selected.fiscal_state == "cancelada"
        before = sealed(proposal)
        assert not Approval.objects.filter(proposal=proposal).exists()
        result = approve(
            world.graph.actor, proposal.pk, expected_version=proposal.version
        )
        proposal.refresh_from_db()
        assert proposal.invalidation_reasons == ["fiscal_document_ineligible", FISCAL]
        assert_refusal(world.graph.actor, result, before)
    assert world.calls() == []


INVALIDATED = {
    "revision": ["documents_changed", "payload_changed", "documento_fiscal_alterado"],
    "authority": ["ciencia_authority_missing"],
    "environment": ["fiscal_document_ineligible"],
    "binding": ["payload_changed"],
    "expiry": ["proposal_expired", "approval_expired"],
}


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("change", list(INVALIDATED))
def test_execution_invalidates_changed_approved_inputs_before_queuing(
    world: CienciaWorld, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    """The live rebuild's own reason, before any marker, message or queued call."""
    proposal = world.approved()
    link = world.capture.link
    if change == "revision":
        world.ingest_summary(total="1700.25")
    elif change == "authority":
        _supersede_authority(world, "revogada", evidence=True)
    elif change == "expiry":
        monkeypatch.setattr(timezone, "now", lambda: START + timedelta(hours=72))
    with tenant_context(world.tenant_id):
        if change == "environment":
            Connection.objects.filter(pk=link.connection_id).update(
                environment="homologacao"
            )
        elif change == "binding":
            ClientProviderLink.objects.filter(pk=link.pk).update(
                provider_company_ref="1"
            )
        before = sealed(proposal)
        result = outcome(
            lambda: execute(
                world.graph.staff, proposal.pk, expected_version=proposal.version
            )
        )
        assert isinstance(result, ExecutionResult), result
        assert (result.proposal.state, result.executed) == ("invalidada", False)
        proposal.refresh_from_db()
        assert proposal.invalidation_reasons == INVALIDATED[change]
        assert result.proposal.invalidation_reasons == INVALIDATED[change]
        if change == "revision":
            assert_refusal(world.graph.actor, result, before)
        assert not ActionExecution.objects.filter(proposal=proposal).exists()
        assert not OutboundMessage.objects.filter(proposal_id=proposal.pk).exists()
        events = CycleEvent.objects.filter(aggregate_id=proposal.pk)
        assert sorted(events.values_list("type", flat=True)) == [
            "proposal.approved",
            "proposal.created",
            "proposal.invalidated",
        ]
    assert world.calls() == []


@pytest.mark.django_db(transaction=True)
def test_owner_revalidates_the_changed_focus_company_ref(world: CienciaWorld) -> None:
    proposal = world.approved()
    link = world.capture.link
    with tenant_context(world.tenant_id):
        links = ClientProviderLink.objects.filter(pk=link.pk)
        links.update(provider_company_ref=str(int(link.provider_company_ref) + 1))
        result = revalidate(
            world.graph.actor, proposal.pk, expected_version=proposal.version
        )
        assert not ActionExecution.objects.filter(proposal=proposal).exists()
    assert result.proposal.state == "invalidada"
    assert not result.executable
    assert [reason.code for reason in result.reasons] == ["payload_changed"]
    assert world.calls() == []


# 22-07a: an approved batch is only queued, inside the execution transaction.

REGISTRATION = b'{"tipo":"ciencia"}'


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("case", ["exact"])
def test_executed_batch_preserves_receipt_on_drift(
    world: CienciaWorld, case: str
) -> None:
    proposal = world.queued()
    calls = world.calls()
    assert len(calls) == len(world.documents) == 3
    assert all(c.state == "na_fila" and not c.attempts for c in calls)
    assert all(c.dispatch_started_at is None for c in calls)
    assert {c.fiscal_revision_id for c in calls} == {
        doc.current_revision_id for doc in world.documents
    }
    with tenant_context(world.tenant_id):
        before = sealed(proposal)
    world.ingest_summary(total="1700.25")
    with tenant_context(world.tenant_id):
        result = execute(
            world.graph.staff, proposal.pk, expected_version=proposal.version
        )
        assert (result.executed, result.replayed) == (True, True)
        assert sealed(proposal) == before
        assert not proposal.invalidation_reasons
        # A queued batch keeps its frozen pin: drift is never re-cut as fiscal here.
        replay = revalidate(world.graph.actor, proposal.pk)
        assert [reason.code for reason in replay.reasons] == [
            "documents_changed",
            "payload_changed",
        ]


def _key(*parts: JSONValue) -> str:
    return sha256(canonicalize(list(parts))).hexdigest()


@pytest.mark.django_db(transaction=True)
def test_executor_queues_one_unsent_registration_per_key(world: CienciaWorld) -> None:
    link = world.capture.link
    with tenant_context(world.tenant_id):
        # Distinct versions: a call that copies the wrong one cannot pass.
        Connection.objects.filter(pk=link.connection_id).update(version=3)
        ClientProviderLink.objects.filter(pk=link.pk).update(
            version=5, credential_generation=7
        )
    setup = world.capture.setup
    owner = setup.firm()
    cycle_page = owner.get(reverse("cycle-detail", args=[setup.cycle.pk]))
    action = reverse("proposal-create", args=[setup.cycle.pk])
    assert cycle_page.status_code == 200
    html = cycle_page.content.decode()
    label = "Registrar ciencia (lote)"
    assert f'href="{action}?acao=fiscal_manifestation">{label}</a>' in html
    proposal = world.queued()
    calls = world.calls()
    assert len(calls) == 3
    with tenant_context(world.tenant_id):
        marker = ActionExecution.objects.get(proposal=proposal)
        events = CycleEvent.objects.filter(aggregate_id=proposal.pk)
        assert sorted(events.values_list("type", flat=True)) == [
            "proposal.approved",
            "proposal.created",
            "proposal.queued",
        ]
    assert marker.action_kind == manifestation_kind()
    unsent = {
        "link_id": link.pk,
        "proposal_id": proposal.pk,
        "connection_version": 3,
        "link_version": 5,
        "credential_generation": 7,
        "operation": "FC-CIE",
        "operation_revision": "v1",
        "operation_class": "registration",
        "provider": "focus",
        "environment": "fake",
        "state": "na_fila",
        "billing_class": "incluido_no_plano",
        "attempts": 0,
        "dispatch_started_at": None,
    }
    assert [{name: getattr(call, name) for name in unsent} for call in calls] == [
        unsent
    ] * len(world.documents)
    assert {
        str(call.fiscal_revision_id): (
            call.request_key,
            call.business_effect_key,
            call.request_digest,
        )
        for call in calls
    } == {
        str(row.current_revision_id): (
            _key(
                str(proposal.pk), proposal.revision, proposal.digest, row.document_key
            ),
            _key(
                str(world.tenant_id),
                str(proposal.client_id),
                row.environment,
                "ciencia",
                row.document_key,
            ),
            request_digest(
                ProviderRequest(subject=row.document_key, body=REGISTRATION)
            ),
        )
        for row in world.documents
    }
    card = owner.get(reverse("approval-card", args=[proposal.pk]))
    assert card.status_code == 200
    html = card.content.decode()
    assert "Na fila" in html
    assert "ciencia_registrada" not in html
    with tenant_context(world.tenant_id):
        replay = execute(
            world.graph.staff, proposal.pk, expected_version=proposal.version
        )
    assert (replay.executed, replay.replayed) == (True, True)
    assert [call.pk for call in world.calls()] == [call.pk for call in calls]


class EventRefusedError(Exception):
    """Injected at the queue event, after the marker and every call were written."""


@pytest.mark.django_db(transaction=True)
def test_a_failure_after_the_queue_rolls_back_the_marker_and_every_call(
    world: CienciaWorld,
) -> None:
    """The calls exist when the event is written, and its failure takes them back."""
    proposal = world.approved()
    seen: list[tuple[int, int]] = []

    def refuse(instance: CycleEvent, **_: object) -> None:
        if instance.type == "proposal.queued":
            seen.append(
                (
                    ActionExecution.objects.filter(proposal=proposal).count(),
                    ProviderCall.objects.filter(proposal=proposal).count(),
                )
            )
            raise EventRefusedError

    pre_save.connect(refuse, sender=CycleEvent, weak=False)
    try:
        with tenant_context(world.tenant_id):
            result = outcome(
                lambda: execute(
                    world.graph.staff, proposal.pk, expected_version=proposal.version
                )
            )
    finally:
        pre_save.disconnect(refuse, sender=CycleEvent)
    assert isinstance(result, EventRefusedError), result
    assert seen == [(1, len(world.documents))]
    with tenant_context(world.tenant_id):
        kept = ActionProposal.objects.get(pk=proposal.pk)
        assert not ActionExecution.objects.filter(proposal=proposal).exists()
    assert (kept.state, kept.version) == (proposal.state, proposal.version)
    assert world.calls() == []


REFUSED = {
    "flag_off": "ciencia_binding_unavailable",
    "link_paused": "ciencia_binding_unavailable",
    "revoked": "ciencia_authority_missing",
    "no_evidence": "ciencia_authority_missing",
    "public_evidence": "ciencia_authority_evidence_invalid",
    "no_owner": "ciencia_owner_missing",
    "other_client": "fiscal_document_unavailable",
    "period": "fiscal_document_ineligible",
    "full_xml": "fiscal_document_ineligible",
    "family": "fiscal_document_ineligible",
    "non_ascii_key": "fiscal_document_ineligible",
}


# One defect on the first selected document; a fullwidth letter is still alphanumeric.
DOCUMENT_DEFECTS: dict[str, dict[str, object]] = {
    "period": {"issue_date": date(2026, 8, 31)},
    "full_xml": {"summary_only": False},
    "family": {"family": "nfse_nacional"},
    "non_ascii_key": {"document_key": key(1)[:-1] + "\uff21"},
}


def _break(world: CienciaWorld, change: str) -> tuple[FiscalDocument, ...]:
    """Write one defect directly, so only the builder's own check can refuse it."""
    link, first = world.capture.link, world.documents[0]
    if change in {"revoked", "no_evidence"}:
        status = "revogada" if change == "revoked" else "ativa"
        _supersede_authority(world, status, evidence=change == "revoked")
    with tenant_context(world.tenant_id):
        if change in DOCUMENT_DEFECTS:
            FiscalDocument.objects.filter(pk=first.pk).update(
                **DOCUMENT_DEFECTS[change]
            )
        elif change == "flag_off":
            Tenant.objects.filter(pk=world.tenant_id).update(features=["cycles_r1"])
        elif change == "link_paused":
            link.disablement_state = "pausada_localmente"
            link.save(update_fields=["disablement_state"])
        elif change == "public_evidence":
            evidence = cast("Document", world.authority.evidence_document)
            Document.objects.filter(pk=evidence.id).update(portal_visible=True)
        elif change == "no_owner":
            Engagement.objects.filter(
                pk=world.capture.setup.cycle.engagement_id
            ).update(responsible=None)
        elif change == "other_client":
            twin = FiscalDocument.objects.get(pk=first.pk)
            twin.pk, twin.current_revision, twin.document_key = None, None, key(99)
            twin.client_id = world.capture.setup.other_client.pk
            twin._state.adding = True
            twin.save()
            return (twin,)
    return world.documents


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("change", list(REFUSED))
def test_a_batch_is_refused_unless_every_bound_fact_qualifies(
    world: CienciaWorld, change: str
) -> None:
    result = world.attempt(documents=_break(world, change))
    assert isinstance(result, BuildError), result
    assert result.code == REFUSED[change]
    assert world.calls() == []


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("defect", ["revoked-without-evidence", "period"])
def test_original_masked_fiscal_inputs_remain_refused(
    world: CienciaWorld,
    defect: str,
) -> None:
    documents = world.documents
    expected: tuple[type[Exception], ...] = (BuildError, PermissionDenied)
    if defect == "revoked-without-evidence":
        _supersede_authority(world, "revogada", evidence=False)
    else:
        documents, expected = _break(world, "period")[:1], (BuildError,)
    result = world.attempt(documents=documents)
    assert isinstance(result, expected), result
    assert world.calls() == []


@pytest.mark.django_db(transaction=True)
def test_a_valid_alphanumeric_nfe_key_can_be_frozen_in_the_approval(
    world: CienciaWorld,
) -> None:
    stem = "33260912ABC34501DE3555001000000001100000001"
    weighted = sum(
        (ord(char) - ord("0")) * (2 + index % 8)
        for index, char in enumerate(reversed(stem))
    )
    check = 11 - weighted % 11
    chave = stem + str(0 if check >= 10 else check)
    document = world.capture.ingest(version=10, summary={**summary(), "chNFe": chave})
    proposal = world.proposal(documents=(document,))
    frozen = json.loads(bytes(proposal.manifest_bytes))
    assert [row["chave"] for row in frozen["documents"]] == [chave]
    assert document.current_revision_id is not None
    (entry,) = frozen["documents"]
    assert entry["fiscal_revision_id"] == str(document.current_revision_id)


@pytest.mark.django_db(transaction=True)
def test_an_unselected_revision_does_not_expand_or_invalidate_the_batch(
    world: CienciaWorld,
) -> None:
    proposal = world.proposal(documents=world.documents[:1])
    world.ingest_summary(index=2, total="1950.25")
    with tenant_context(world.tenant_id):
        result = revalidate(world.graph.actor, proposal.pk)
    assert result.proposal.state == "aguardando_aprovacao"
    assert not result.reasons
    assert len(json.loads(bytes(result.proposal.manifest_bytes))["documents"]) == 1


def test_a_received_key_is_selected_once_and_its_input_round_trips() -> None:
    selection = ProposalInput(
        action_kind=manifestation_kind(),
        step_key="ciencia",
        provider_link_id=uuid4(),
        fiscal_document_ids=(uuid4(), uuid4()),
    )
    twice = replace(
        selection, fiscal_document_ids=selection.fiscal_document_ids[:1] * 2
    )
    refused = outcome(twice.validate)
    assert isinstance(refused, ValidationError), refused
    assert refused.messages == ["Selecione cada registro apenas uma vez."]
    assert outcome(lambda: ProposalInput.from_data(selection.as_data())) == selection


@pytest.mark.django_db(transaction=True)
def test_a_new_batch_expires_within_72_hours_of_its_proposal(
    world: CienciaWorld,
) -> None:
    proposal = world.proposal(expires_at=START + timedelta(days=5))
    assert proposal.expires_at == START + timedelta(hours=72)


@pytest.mark.django_db(transaction=True)
def test_a_start_after_the_shortened_expiry_is_refused(world: CienciaWorld) -> None:
    result = world.attempt(
        expires_at=START + timedelta(days=9), not_before=START + timedelta(days=4)
    )
    assert isinstance(result, ValidationError), result
    assert result.messages == [
        "Informe uma validade futura e um início anterior ao vencimento."
    ]
