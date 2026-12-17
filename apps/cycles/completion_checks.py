"""One authoritative checklist shared by presentation and locked completion."""

import json
from collections.abc import Mapping
from dataclasses import dataclass
from uuid import UUID

from django.db.models import Exists, OuterRef
from django.urls import reverse

from apps.core.flags import tenant_has
from apps.cycles.effects.manifest import ActionKind
from apps.cycles.effects.markers import MarkerState, proving, with_marker_state
from apps.cycles.effects.stored import stored_input
from apps.cycles.errors import ProposalIntegrityError
from apps.cycles.fiscal_records import FiscalDocumentReview
from apps.cycles.fiscal_scope import period_reviews
from apps.cycles.models import (
    ActionExecution,
    ActionProposal,
    Approval,
    ApprovalDecision,
    CycleState,
    CycleTask,
    EvidenceRequest,
    ExceptionState,
    ProposalState,
    RequestInternal,
    RequestState,
    ServiceCycle,
    TaskState,
)
from apps.cycles.models import Exception as CycleException
from apps.delivery.models import MessageState, OutboundMessage


@dataclass(frozen=True, slots=True)
class CompletionItem:
    """Identify one unmet condition by subject revision and its resolution link."""

    key: str
    code: str
    label: str
    href: str


def _frozen_waiver(manifest: object) -> tuple[list[tuple[UUID, int]], str] | None:
    """Return the whole frozen evidence list and reason, or None (no partial credit)."""
    if not isinstance(manifest, dict):
        return None
    evidence, payload = manifest.get("evidence"), manifest.get("payload")
    reason = payload.get("reason") if isinstance(payload, dict) else None
    if not isinstance(evidence, list) or not isinstance(reason, str):
        return None
    entries: list[tuple[UUID, int]] = []
    for entry in evidence:
        if not isinstance(entry, dict):
            return None
        request_id, revision = entry.get("request_id"), entry.get("revision")
        if not isinstance(request_id, str) or type(revision) is not int:
            return None
        try:
            entries.append((UUID(request_id), revision))
        except ValueError:
            return None
    return entries, reason


def waiver_proofs(
    cycle: ServiceCycle, waived: Mapping[UUID, tuple[int, str]]
) -> frozenset[UUID]:
    """Which waived requests the exact executed approval of their revision proves.

    `waived` maps each waived request to (current version, private waiver reason).
    One query reads every proving waiver receipt with its approval; the match is in
    memory: nonblank equal reason, the request selected (typed stored input) and
    frozen at version - 1 (the whole frozen list well-formed), and an approval of the
    same revision and digest decided by, and still valid at, its execution.
    """
    candidates = {pk: row for pk, row in waived.items() if row[1].strip()}
    if not candidates:
        return frozenset()
    approvals = Approval.objects.filter(
        proposal_id=OuterRef("proposal_id"),
        decision=ApprovalDecision.APPROVE,
        digest=OuterRef("digest"),
        proposal_revision=OuterRef("proposal_revision"),
        decided_at__lte=OuterRef("executed_at"),
        expires_at__gt=OuterRef("executed_at"),
    )
    receipts = (
        ActionExecution.objects.filter(
            client_id=cycle.client_id,
            cycle_id=cycle.pk,
            action_kind=ActionKind.REQUEST_WAIVER,
            proposal_id__in=proving(ActionKind.REQUEST_WAIVER)
            .filter(cycle_id=cycle.pk)
            .values("pk"),
        )
        .select_related("proposal")
        .annotate(proof_approved=Exists(approvals))
    )
    valid: set[UUID] = set()
    for receipt in receipts:
        if not receipt.proof_approved:
            continue
        proposal = receipt.proposal
        frozen = _frozen_waiver(json.loads(bytes(proposal.manifest_bytes)))
        try:
            selected = set(stored_input(proposal).evidence_request_ids)
        except ProposalIntegrityError:
            continue
        if frozen is None:
            continue
        entries, reason = frozen
        for key, revision in entries:
            row = candidates.get(key)
            if (
                row is not None
                and key in selected
                and revision == row[0] - 1
                and reason == row[1]
            ):
                valid.add(key)
    return frozenset(valid)


def _late_review_gaps(cycle: ServiceCycle) -> list[CompletionItem]:
    if not tenant_has(cycle.tenant_id, "document_capture"):
        return []
    # A prior decision for this document in another cycle is neither an
    # obligation to review here nor a substitute for this cycle's decision.
    history = FiscalDocumentReview.objects.filter(
        cycle=cycle, document_id=OuterRef("pk")
    )
    stale = (
        period_reviews(cycle)
        .filter(Exists(history), current_decision__isnull=True)
        .order_by("pk")
    )
    return [
        CompletionItem(
            f"fiscal_review:{row.pk}:{row.current_revision_id}",
            "fiscal_review",
            "Documento fiscal alterado após a revisão. Revise os dados atuais.",
            f"{reverse('document-review', args=[row.pk])}?ciclo={cycle.pk}",
        )
        for row in stale
    ]


def completion_items(cycle: ServiceCycle) -> list[CompletionItem]:
    """Return every current blocker without exempting unrelated completion actions."""
    from apps.cycles.services.cycle import COMPLETION_GUARDS  # noqa: PLC0415

    items: list[CompletionItem] = []
    base = f"/ciclos/{cycle.pk}/"
    items.extend(
        CompletionItem(
            f"tasks:{task.pk}:{task.version}",
            "tasks",
            "Tarefa ainda não aceita ou dispensada",
            base + "#graph-title",
        )
        for task in CycleTask.objects.filter(cycle=cycle)
        .exclude(state__in=[TaskState.ACCEPTED, TaskState.WAIVED])
        .order_by("pk")
    )
    unmet = list(
        EvidenceRequest.objects.filter(cycle=cycle, required=True)
        .exclude(state=RequestState.ACCEPTED)
        .order_by("pk")
    )
    reasons = dict(
        RequestInternal.objects.filter(
            request__cycle=cycle, request__state=RequestState.WAIVED
        ).values_list("request_id", "waiver_reason")
    )
    proofs = waiver_proofs(
        cycle,
        {
            row.pk: (row.version, reasons.get(row.pk, ""))
            for row in unmet
            if row.state == RequestState.WAIVED
        },
    )
    for request in unmet:
        if request.pk in proofs:
            continue
        items.append(
            CompletionItem(
                f"requests:{request.pk}:{request.version}",
                "requests",
                "Solicitação obrigatória sem aceite ou dispensa aprovada",
                base + f"#solicitacao-{request.pk}",
            )
        )
    items.extend(
        CompletionItem(
            f"exceptions:{exception.pk}:{exception.version}",
            "exceptions",
            "Pendência aberta bloqueia a conclusão",
            base + "#pendencias",
        )
        for exception in CycleException.objects.filter(
            cycle=cycle,
            blocks_completion=True,
            state__in=[ExceptionState.OPEN, ExceptionState.HANDLING],
        ).order_by("pk")
    )
    items.extend(
        CompletionItem(
            f"actions:{proposal.pk}:{proposal.version}",
            "actions",
            "Efeito ainda não encerrado",
            f"/acoes/{proposal.pk}/",
        )
        for proposal in with_marker_state(ActionProposal.objects.filter(cycle=cycle))
        .exclude(marker_state=MarkerState.EXACT)
        .exclude(
            state__in=[
                ProposalState.REJECTED,
                ProposalState.CANCELLED,
                ProposalState.INVALIDATED,
            ]
        )
        .order_by("pk")
    )
    items.extend(
        CompletionItem(
            f"actions:{message.pk}:{message.version}",
            "actions",
            "Comunicação sem resultado definido",
            "/comunicacao/",
        )
        for message in OutboundMessage.objects.filter(
            cycle=cycle,
            state__in=[
                MessageState.QUEUED,
                MessageState.SENDING,
                MessageState.TEMPORARY,
                MessageState.UNKNOWN,
            ],
        ).order_by("pk")
    )
    items.extend(_late_review_gaps(cycle))
    guard = COMPLETION_GUARDS.get("evidence_index")
    if guard is None or not guard(cycle):
        items.append(
            CompletionItem(
                f"evidence_index:{cycle.pk}:{cycle.effect_revision}",
                "evidence_index",
                "Gere um índice atualizado das evidências",
                base + "evidencias/",
            )
        )
    return items


def require_open_completion(cycle: ServiceCycle, target: str) -> bool:
    """Use the same terminal transition table in the direct service and executor."""
    from apps.cycles.services.cycle import TRANSITIONS  # noqa: PLC0415

    return target in {CycleState.COMPLETED, CycleState.WITH_PENDING} and (
        target in TRANSITIONS[cycle.state]
    )
