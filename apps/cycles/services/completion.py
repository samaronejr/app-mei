"""Justified closure and exact-effect amendment commands."""

import hashlib
import json
from datetime import timedelta
from typing import TYPE_CHECKING
from uuid import UUID

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.utils import timezone

from apps.accounts.models import User
from apps.cycles.completion_checks import completion_items, require_open_completion
from apps.cycles.completion_records import CompletionGeneration, CompletionJustification
from apps.cycles.effects.inputs import ProposalDraft, ProposalInput
from apps.cycles.effects.manifest import ActionKind, kind_unavailable
from apps.cycles.effects.markers import MarkerState, proves, with_marker_state
from apps.cycles.effects.stored import INTEGRITY_MESSAGE, KNOWN_KINDS, stored_input
from apps.cycles.errors import IllegalTransition, ProposalIntegrityError
from apps.cycles.evidence_index import freeze_index
from apps.cycles.index_projection import digest_data
from apps.cycles.models import (
    ActionProposal,
    Approval,
    ApprovalDecision,
    CycleAmendment,
    CycleState,
    InternalNote,
    ProposalState,
    ServiceCycle,
)
from apps.cycles.services.cycle import check_version, emit, load_cycle, require_actor

if TYPE_CHECKING:
    from django.db.models import QuerySet


def bind_operation(proposal: ActionProposal, spec: ProposalInput) -> None:
    """Require the stored input to name exactly the operation its frozen bytes bind.

    The receipt digest binds the manifest, not the input blob: close or reopen, the
    state, the reasons, the generation and the scope are read from the frozen payload,
    and an input that contradicts it is an integrity refusal, never live drift.
    """
    frozen = json.loads(bytes(proposal.manifest_bytes))["payload"]
    declared = {
        "reason": spec.reason,
        "completion_state": spec.completion_state,
        "completion_reasons": dict(spec.completion_reasons),
        "reopen": (
            {
                "generation_id": str(spec.generation_id),
                "affected_scope": [str(value) for value in spec.affected_scope],
            }
            if spec.reopen
            else None
        ),
    }
    if {key: frozen.get(key) for key in declared} != declared:
        raise ProposalIntegrityError(INTEGRITY_MESSAGE)


def _bound(
    actor: User, proposal: ActionProposal, spec: ProposalInput | None
) -> tuple[ServiceCycle, ProposalInput, ActionProposal]:
    """Bind to the STORED completion row, its own cycle and its frozen operation.

    The caller's instance only names a key: the stored row's cycle is authorized and
    locked before the row, a detached or stale identity is refused, and only the
    row's own exact receipt proves the effect. Every refusal precedes any write.
    """
    stored = ActionProposal.objects.filter(pk=proposal.pk).first()
    if stored is None:
        raise ProposalIntegrityError(INTEGRITY_MESSAGE)
    cycle = load_cycle(actor, stored.cycle_id, lock=True)
    stored = ActionProposal.objects.select_for_update(no_key=True).get(pk=stored.pk)
    claimed = (proposal.cycle_id, proposal.action_kind, proposal.digest)
    if claimed != (stored.cycle_id, stored.action_kind, stored.digest):
        raise ProposalIntegrityError(INTEGRITY_MESSAGE)
    if stored.action_kind != ActionKind.CYCLE_COMPLETION:
        raise ProposalIntegrityError(INTEGRITY_MESSAGE)
    spec = stored_input(stored) if spec is None else spec
    bind_operation(stored, spec)
    require_actor(actor, "cycles.reopen" if spec.reopen else "cycles.complete")
    if not proves(stored.pk, ActionKind.CYCLE_COMPLETION):
        raise ProposalIntegrityError(INTEGRITY_MESSAGE)
    return cycle, spec, stored


def apply_completion(
    actor: User, proposal: ActionProposal, spec: ProposalInput | None = None
) -> None:
    """Executor-only domain operation; its exact durable receipt is mandatory.

    `spec` is the executor fence's decoded input; otherwise the stored row's own.
    """
    cycle, spec, proposal = _bound(actor, proposal, spec)
    if spec.reopen:
        _reopen(actor, proposal, cycle, spec)
        return
    if not require_open_completion(cycle, spec.completion_state):
        msg = "Esta transição não é permitida."
        if spec.completion_state == CycleState.COMPLETED:
            msg = (
                'Para concluir, o ciclo precisa estar em "Em execução". '
                'Volte ao ciclo e use "Próximo estado" para avançar por '
                '"Em revisão", "Aguardando aprovação" e "Em execução"; '
                "depois, execute a conclusão aprovada."
            )
        raise IllegalTransition(msg)
    items = completion_items(cycle)
    reasons = dict(spec.completion_reasons)
    if spec.completion_state == CycleState.COMPLETED and items:
        msg = "Há condições de conclusão pendentes."
        raise IllegalTransition(msg)
    if spec.completion_state == CycleState.WITH_PENDING and (
        set(reasons) != {item.key for item in items}
        or any(not reason.strip() for reason in reasons.values())
    ):
        msg = "Justifique cada pendência da revisão atual antes de encerrar."
        raise IllegalTransition(msg)
    previous = cycle.state
    cycle.state = spec.completion_state
    cycle.version += 1
    cycle.save(update_fields=["state", "version"])
    if spec.reason.strip():
        InternalNote.objects.create(
            tenant_id=cycle.tenant_id,
            client_id=cycle.client_id,
            cycle=cycle,
            author=actor,
            body=spec.reason.strip(),
        )
    emit(
        cycle,
        actor,
        "cycle.transitioned",
        payload={"from": previous, "to": cycle.state},
    )


def freeze_completion(
    actor: User, proposal: ActionProposal, spec: ProposalInput | None = None
) -> None:
    """Run after the execution event so the immutable cut includes its own proof."""
    cycle, spec, proposal = _bound(actor, proposal, spec)
    if spec.reopen:
        return
    index = freeze_index(actor, cycle)
    generation = CompletionGeneration.objects.create(
        tenant_id=cycle.tenant_id,
        client_id=cycle.client_id,
        cycle=cycle,
        proposal=proposal,
        index=index,
        amendment=cycle.amendment,
        cycle_revision=cycle.version,
        snapshot=index.data,
        digest=index.digest,
    )
    CompletionJustification.objects.create(
        tenant_id=cycle.tenant_id,
        client_id=cycle.client_id,
        generation=generation,
        reasons=dict(spec.completion_reasons),
    )


@transaction.atomic
def propose_reopen(
    actor: User,
    cycle_id: UUID,
    *,
    reason: str,
    affected_scope: tuple[UUID, ...],
    expected_version: int,
) -> ActionProposal:
    """Bind a reopening proposal to the preserved generation and affected scope."""
    from apps.cycles.services.approvals import _intent, propose  # noqa: PLC0415

    cycle = load_cycle(actor, cycle_id)
    # Reopen authority before any generation or scope diagnostic is disclosed.
    require_actor(actor, "cycles.reopen")
    check_version(cycle.version, expected_version)
    generation = CompletionGeneration.objects.filter(
        cycle=cycle, amendment=cycle.amendment
    ).first()
    if generation is None or not reason.strip() or not affected_scope:
        msg = "Informe a conclusão, o motivo e o escopo da emenda."
        raise ValidationError(msg)
    valid_ids = {cycle.pk}
    valid_ids.update(cycle.requests.values_list("pk", flat=True))
    valid_ids.update(cycle.tasks.values_list("pk", flat=True))
    if not set(affected_scope).issubset(valid_ids):
        msg = "O escopo da emenda deve pertencer a este ciclo."
        raise ValidationError(msg)
    spec = ProposalInput(
        action_kind=ActionKind.CYCLE_COMPLETION,
        step_key=f"reopen:{cycle.amendment}",
        reason=reason,
        reopen=True,
        generation_id=generation.pk,
        affected_scope=tuple(sorted(affected_scope)),
    )
    # The predecessor is this amendment's natural business intent, never a JSON step
    # match; `propose` rechecks it, its owner, version and evidence under its lock.
    previous = (
        ActionProposal.objects.filter(
            cycle=cycle, business_intent_key=_intent(cycle, spec)
        )
        .order_by("-revision")
        .first()
    )
    return propose(
        actor,
        cycle.pk,
        ProposalDraft(
            spec,
            timezone.now() + timedelta(hours=72),
            previous_id=previous.pk if previous else None,
            previous_version=previous.version if previous else None,
        ),
        expected_version=expected_version,
    )


def _pending(cycle: ServiceCycle) -> "QuerySet[ActionProposal]":
    """Undecided siblings without an exact receipt (conflicted ones included)."""
    return with_marker_state(
        ActionProposal.objects.filter(
            cycle=cycle, state__in=[ProposalState.AWAITING, ProposalState.APPROVED]
        )
    ).exclude(marker_state=MarkerState.EXACT)


def refuse_unavailable_siblings(cycle: ServiceCycle, *, exclude: UUID) -> None:
    """Read-only: a pending sibling with no registered effect stops the reopening.

    An unknown kind has no registered effect, so the reopening may neither invalidate
    it as a legacy sibling nor skip it: an integrity refusal, before any write. Nor a
    kind with no effect yet (AXRM-022-SCAFFOLD: fiscal), refused as unavailable first.
    """
    kinds = set(
        _pending(cycle).exclude(pk=exclude).values_list("action_kind", flat=True)
    )
    if any(kind_unavailable(kind) for kind in kinds):
        msg = "Há uma ciência da operação pendente; a emenda não pode alterá-la ainda."
        raise ValidationError(msg, code="fiscal_manifestation_unavailable")
    if not kinds <= KNOWN_KINDS:
        raise ProposalIntegrityError(INTEGRITY_MESSAGE)


def reopen_preflight(
    proposal: ActionProposal, cycle: ServiceCycle, spec: ProposalInput
) -> tuple[CompletionGeneration, Approval]:
    """Check a reopening's cycle, generation and independent decision; write nothing.

    The executor runs it, with the sibling refusal, before the execution marker
    exists; `_reopen` repeats both.
    """
    if cycle.state not in {CycleState.COMPLETED, CycleState.WITH_PENDING}:
        msg = "Somente uma conclusão pode receber uma emenda."
        raise IllegalTransition(msg)
    generation_id = spec.generation_id
    if generation_id is None:
        msg = "A emenda precisa identificar a conclusão anterior."
        raise IllegalTransition(msg)
    generation = CompletionGeneration.objects.filter(
        pk=generation_id, cycle=cycle, amendment=cycle.amendment
    ).first()
    if generation is None:
        msg = "A emenda não corresponde à conclusão atual deste ciclo."
        raise IllegalTransition(msg)
    decision = (
        Approval.objects.filter(
            proposal=proposal, digest=proposal.digest, decision=ApprovalDecision.APPROVE
        )
        .exclude(approver_id=proposal.initiator_id)
        .first()
    )
    if decision is None:
        raise PermissionDenied
    return generation, decision


def _reopen(
    actor: User, proposal: ActionProposal, cycle: ServiceCycle, spec: ProposalInput
) -> None:
    generation, decision = reopen_preflight(proposal, cycle, spec)
    refuse_unavailable_siblings(cycle, exclude=proposal.pk)
    cycle.amendment += 1
    CycleAmendment.objects.create(
        tenant_id=cycle.tenant_id,
        client_id=cycle.client_id,
        cycle=cycle,
        number=cycle.amendment,
        reason=spec.reason,
        pinned_playbook_version_id=cycle.playbook_version_id,
        affected_scope=[str(value) for value in spec.affected_scope],
        completed_snapshot=generation.snapshot,
        approved_by_id=decision.approver_id,
    )
    for pending in _pending(cycle).order_by("pk"):
        pending.state = ProposalState.INVALIDATED
        pending.version += 1
        pending.invalidation_reasons = ["cycle_amended"]
        pending.save(update_fields=["state", "version", "invalidation_reasons"])
    cycle.state = CycleState.ACTIVE
    cycle.version += 1
    cycle.save(update_fields=["state", "version", "amendment"])
    emit(
        cycle,
        actor,
        "cycle.amended",
        payload={
            "generation_id": str(generation.pk),
            "number": cycle.amendment,
            "reason_digest": hashlib.sha256(spec.reason.encode()).hexdigest(),
            "scope_digest": digest_data([str(value) for value in spec.affected_scope]),
        },
    )
