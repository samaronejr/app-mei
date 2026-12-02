"""Consequential effects: exact live revalidation and one durable business intent."""

import json
from dataclasses import dataclass
from typing import Literal, assert_never
from uuid import UUID

from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from apps.accounts.models import User
from apps.cycles.effects.build import initiation_capability
from apps.cycles.effects.delivery import message_intent
from apps.cycles.effects.inputs import ProposalInput
from apps.cycles.effects.manifest import ActionKind
from apps.cycles.effects.markers import MarkerState
from apps.cycles.models import (
    ActionExecution,
    ActionProposal,
    ClientPublication,
    CycleEvent,
    EvidenceRequest,
    PublicationState,
)
from apps.cycles.services.approvals import LockedScope, _fenced_proposal, _live_result
from apps.cycles.services.completion import (
    apply_completion,
    bind_operation,
    freeze_completion,
    refuse_unavailable_siblings,
    reopen_preflight,
)
from apps.cycles.services.cycle import check_version, require_actor
from apps.cycles.services.requests import waive_request
from apps.delivery.errors import IntentConflict
from apps.delivery.models import DeliveryEffect, OutboundMessage
from apps.delivery.policy import content_digest
from apps.delivery.services import record
from apps.obligations.models import Document


@dataclass(frozen=True, slots=True)
class ExecutionResult:
    """Queueing an email is a durable internal effect, never a delivery assertion."""

    proposal: ActionProposal
    executed: bool
    replayed: bool = False


def _release_documents(
    proposal: ActionProposal, documents: list[dict[str, object]]
) -> None:
    """Make the exact approved private originals readable by the client (INV-R10).

    AXRM-012 keeps provider and firm-only originals invisible to the portal role;
    the approved publication is the one path that brings them to the client. Only
    the documents the frozen manifest names, with the approved hash, are released.
    """
    approved = {str(row["document_id"]): str(row["sha256"]) for row in documents}
    for document in (
        Document.objects.select_for_update()
        .filter(client_id=proposal.client_id, pk__in=approved, portal_visible=False)
        .order_by("pk")
    ):
        if approved[str(document.pk)] != document.sha256:
            msg = "O documento não corresponde à versão aprovada."
            raise IntentConflict(msg)
        twins = Document.objects.filter(
            client_id=proposal.client_id, sha256=document.sha256, portal_visible=True
        )
        twins = (
            twins.filter(obligation__isnull=True)
            if document.obligation_id is None
            else twins.filter(obligation_id=document.obligation_id)
        )
        if twins.exists():
            msg = "O cliente já tem um arquivo idêntico; publique o arquivo dele."
            raise IntentConflict(msg)
        document.portal_visible = True
        document.save(update_fields=["portal_visible"])


def _publish(proposal: ActionProposal) -> None:
    data = json.loads(bytes(proposal.manifest_bytes))
    payload = data["payload"]
    if "withdrawal" in payload:
        target = payload["withdrawal"]
        publication = ClientPublication.objects.select_for_update(no_key=True).get(
            pk=target["publication_id"], client_id=proposal.client_id
        )
        check_version(publication.version, target["version"])
        if publication.publication_digest != target["digest"]:
            msg = "A publicação não corresponde à versão aprovada."
            raise IntentConflict(msg)
        publication.state = PublicationState.WITHDRAWN
        publication.withdrawn_at = timezone.now()
        publication.version += 1
        publication.save(update_fields=["state", "withdrawn_at", "version"])
        event_type = "publication.withdrawn"
    else:
        publication = ClientPublication.objects.create(
            id=proposal.pk,
            tenant_id=proposal.tenant_id,
            client_id=proposal.client_id,
            cycle_id=proposal.cycle_id,
            proposal=proposal,
            proposal_revision=proposal.revision,
            title=payload["subject"],
            body_ptbr=payload["body"],
            documents=data["documents"],
            publication_digest=proposal.digest,
            business_intent_key=proposal.business_intent_key,
            supersedes_id=payload.get("supersedes", {}).get("publication_id"),
        )
        _release_documents(proposal, data["documents"])
        event_type = "publication.published"
    CycleEvent.objects.create(
        tenant_id=proposal.tenant_id,
        client_id=proposal.client_id,
        cycle_id=proposal.cycle_id,
        type=event_type,
        aggregate_type="ClientPublication",
        aggregate_id=publication.pk,
        aggregate_version=publication.version,
        payload={"proposal_id": str(proposal.pk), "digest": proposal.digest},
    )


def _queue(proposal: ActionProposal, actor: User, spec: ProposalInput) -> None:
    """Create new message rows only; never lock an existing message under a cycle.

    `spec` is the fence's already decoded input: no second raw decode here.
    """
    data = json.loads(bytes(proposal.manifest_bytes))
    cycle = proposal.cycle
    publication = spec.action_kind is ActionKind.CLIENT_PUBLICATION
    payload = data["payload"]["notice"] if publication else data["payload"]
    for recipient in data["recipients"]:
        if recipient["channel"] != "email":
            continue
        key = message_intent(proposal, UUID(recipient["contact_id"]), spec)
        message = OutboundMessage(
            tenant_id=proposal.tenant_id,
            client_id=proposal.client_id,
            cycle=cycle,
            contact_id=UUID(recipient["contact_id"]),
            proposal_id=proposal.pk,
            created_by=actor,
            kind="approved_publication_notice" if publication else "approved_email",
            idempotency_key=key,
            business_intent_key=key,
            recipients_json=[recipient["address"]],
            subject=payload["subject"],
            body_ref=proposal.digest,
            portal_url=payload.get("url", ""),
        )
        message.content_digest = content_digest(message)
        previous = OutboundMessage.objects.filter(
            client_id=proposal.client_id, business_intent_key=key
        ).first()
        if previous is not None:
            if previous.content_digest != message.content_digest:
                msg = "A mesma intenção não pode enviar conteúdo diferente."
                raise IntentConflict(msg)
            continue
        effect = DeliveryEffect.objects.filter(
            client_id=proposal.client_id, business_intent_key=key
        ).first()
        if effect is not None:
            if effect.content_digest != message.content_digest:
                msg = "O registro de envio tem outro resumo de conteúdo."
                raise IntentConflict(msg)
            message.state = effect.outcome
        message.save(force_insert=True)
        record(message, message.state, actor=actor, code="enqueued")


ExecutableKind = Literal[
    ActionKind.CLIENT_PUBLICATION,
    ActionKind.EMAIL_NOTICE,
    ActionKind.REQUEST_WAIVER,
    ActionKind.CYCLE_COMPLETION,
]


def _executable_kind(kind: ActionKind) -> ExecutableKind:
    """AXRM-022-SCAFFOLD: refuse the fiscal kind before any execution marker.

    Replaced in 22-07 by the registered Ciencia executor.
    """
    if kind == ActionKind.FISCAL_MANIFESTATION:
        msg = "A ciência da operação ainda não pode ser executada."
        raise ValidationError(msg, code="fiscal_manifestation_unavailable")
    return kind


def _may_execute(scope: LockedScope, proposal: ActionProposal) -> None:
    scope.require(initiation_capability(proposal.action_kind))


def _before_marker(
    scope: LockedScope, proposal: ActionProposal, spec: ProposalInput
) -> None:
    """Write-free checks before any write-capable revalidation or marker INSERT.

    A completion's stored input must name the operation its frozen bytes bind; a
    reopening needs the executor's own reopen right, its generation and independent
    decision, and no pending sibling of unknown kind. The fence locked the cycle.
    """
    if spec.action_kind is not ActionKind.CYCLE_COMPLETION:
        return
    bind_operation(proposal, spec)
    if spec.reopen:
        scope.require("cycles.reopen")
        reopen_preflight(proposal, scope.cycle, spec)
        refuse_unavailable_siblings(scope.cycle, exclude=proposal.pk)


@transaction.atomic
def execute(
    actor: User, proposal_id: UUID, *, expected_version: int
) -> ExecutionResult:
    """Revalidate all four effects under locks held until their durable writes.

    One fence decides on the LOCKED row before any write-capable work: it refuses a
    CONFLICT itself, an intent another proposal's receipt holds is refused here, and an
    exact receipt is replayed without running anything again.
    """
    locked = _fenced_proposal(actor, proposal_id, expected_version, _may_execute)
    scope, proposal, spec, _decisions, state, _receipt = locked
    if state is MarkerState.OCCUPIED:
        msg = "A mesma intenção já tem efeitos diferentes registrados."
        raise IntentConflict(msg)
    if state is MarkerState.EXACT:
        return ExecutionResult(proposal, executed=True, replayed=True)
    _before_marker(scope, proposal, spec)
    decision = _live_result(locked)
    fresh_actor = scope.actor
    # Source fences can block after the entry check: the right is read again here.
    require_actor(fresh_actor, initiation_capability(spec.action_kind))
    if not decision.executable:
        return ExecutionResult(proposal, executed=False)
    kind = _executable_kind(spec.action_kind)
    ActionExecution.objects.create(
        tenant_id=proposal.tenant_id,
        client_id=proposal.client_id,
        cycle_id=proposal.cycle_id,
        proposal=proposal,
        proposal_revision=proposal.revision,
        digest=proposal.digest,
        business_intent_key=proposal.business_intent_key,
        action_kind=kind,
        executed_by=fresh_actor,
    )
    match kind:
        case ActionKind.CLIENT_PUBLICATION:
            _publish(proposal)
            _queue(proposal, fresh_actor, spec)
        case ActionKind.EMAIL_NOTICE:
            _queue(proposal, fresh_actor, spec)
        case ActionKind.REQUEST_WAIVER:
            request = EvidenceRequest.objects.get(pk=spec.evidence_request_ids[0])
            waive_request(
                fresh_actor,
                request.pk,
                reason=spec.reason,
                expected_version=request.version,
            )
        case ActionKind.CYCLE_COMPLETION:
            apply_completion(fresh_actor, proposal, spec)
        case unknown:
            assert_never(unknown)
    proposal.version += 1
    proposal.save(update_fields=["version"])
    CycleEvent.objects.create(
        tenant_id=proposal.tenant_id,
        client_id=proposal.client_id,
        cycle_id=proposal.cycle_id,
        actor=fresh_actor,
        type="proposal.queued"
        if spec.action_kind is ActionKind.EMAIL_NOTICE
        else "proposal.executed",
        aggregate_type="ActionProposal",
        aggregate_id=proposal.pk,
        aggregate_version=proposal.version,
        payload={"digest": proposal.digest, "intent": proposal.business_intent_key},
    )
    if spec.action_kind is ActionKind.CYCLE_COMPLETION:
        freeze_completion(fresh_actor, proposal, spec)
    return ExecutionResult(proposal, executed=True)
