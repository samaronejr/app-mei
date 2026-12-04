"""Own each confirmed key's duty independently of its approval and cycle."""

from __future__ import annotations

from datetime import date
from typing import TYPE_CHECKING, Any

from django.core.exceptions import ValidationError
from django.utils import timezone

from apps.clients.models import ClientCompany
from apps.core.tenancy import tenant_context
from apps.cycles.models import CycleEvent, ExceptionInternal, ServiceCycle
from apps.cycles.models import Exception as CycleException
from apps.cycles.services.exceptions import ExceptionReason, open_exception
from apps.integrations.budget_settlement import settle
from apps.integrations.call_contracts import CallResult
from apps.integrations.call_models import CallState, ProviderCall, ProviderCallAttempt
from apps.integrations.ciencia_models import CienciaRecord
from apps.integrations.models import ACTIVE_ISSUE_STATES, IntegrationIssue, IssueState
from apps.obligations.fiscal_dates import CienciaDates, authorization_day

if TYPE_CHECKING:
    from uuid import UUID

    from apps.integrations.focus.ciencia_wire import Readback
    from apps.obligations.models import FiscalDocument

FOLLOW_UP = "manifestacao_conclusiva_pendente"


def update_due(problem: CycleException, rows: list[dict[str, Any]]) -> None:
    """Keep the aggregate date on unresolved keys and retain unknown-date review."""
    pending = [row for row in rows if row["resolution"] is None]
    deadlines = [date.fromisoformat(row["deadline"]) for row in pending]
    problem.due_on = min(deadlines) if deadlines else None
    problem.review_on = (
        timezone.localdate()
        if not pending or any(row["authorized_on"] is None for row in pending)
        else None
    )
    problem.version += 1
    problem.save(update_fields=["due_on", "review_on", "version"])


def validate_resolution(problem: CycleException) -> None:
    """Require per-key evidence before allowing generic exception closure."""
    entries = ExceptionInternal.objects.get(exception=problem).manifestation_documents
    if not entries or any(entry.get("resolution") is None for entry in entries):
        message = "Registre a resolução de cada chave com data e protocolo."
        raise ValidationError(message)


REASON = ExceptionReason(
    "Registre a manifestação conclusiva no sistema oficial até o prazo e "
    "guarde a data e o protocolo para cada chave. Após 90 dias sem evento "
    "conclusivo, a operação tem os efeitos de confirmação por silêncio.",
    label="manifestação conclusiva pendente",
    validate_resolution=validate_resolution,
)


def entry_for(record: CienciaRecord) -> dict[str, Any]:
    """Project one canonical key into the existing cycle follow-up presentation."""
    dates = CienciaDates(record.issued_on, record.authorized_on, record.annex_ii)
    return {
        "record_id": str(record.pk),
        "chave": record.document_key,
        "authorized_on": (
            record.authorized_on.isoformat() if record.authorized_on else None
        ),
        "basis_date": dates.basis_date.isoformat(),
        "deadline_basis": dates.deadline_basis,
        "deadline": dates.deadline.isoformat(),
        "general_deadline": dates.general_deadline.isoformat(),
        "deadline_rule": dates.deadline_rule,
        "resolution": record.resolution,
        "resolved_by": str(record.resolved_by_id) if record.resolved_by_id else None,
        "resolved_at": record.resolved_at.isoformat() if record.resolved_at else None,
    }


def update_issue(issue: IntegrationIssue) -> None:
    """Keep one owned issue due at its earliest unresolved per-key duty."""
    records = list(
        CienciaRecord.objects.filter(issue=issue, confirmed_at__isnull=False).order_by(
            "pk"
        )
    )
    pending = [record for record in records if record.resolution is None]
    deadlines = [
        CienciaDates(row.issued_on, row.authorized_on, row.annex_ii).deadline
        for row in pending
    ]
    issue.due_on = min(deadlines) if deadlines else None
    issue.review_on = (
        timezone.localdate()
        if not deadlines or any(row.authorized_on is None for row in pending)
        else min(deadlines)
    )
    if records and not pending:
        issue.state = IssueState.RESOLVIDA
    issue.version += 1
    issue.updated_at = timezone.now()
    issue.save(update_fields=["due_on", "review_on", "state", "version", "updated_at"])


def materialize(record: CienciaRecord) -> None:
    """Project a confirmed duty onto its surviving cycle or owned client issue."""
    if record.confirmed_at is None or record.resolution is not None:
        return
    dates = CienciaDates(record.issued_on, record.authorized_on, record.annex_ii)
    cycle = (
        ServiceCycle.objects.select_for_update(no_key=True)
        .filter(pk=record.cycle_ref, client_id=record.client_id)
        .first()
    )
    if cycle is None:
        issue = (
            IntegrationIssue.objects.select_for_update()
            .filter(
                client_id=record.client_id,
                reason=FOLLOW_UP,
                service="FC-CIE",
                state__in=ACTIVE_ISSUE_STATES,
            )
            .first()
        )
        if issue is None:
            issue = IntegrationIssue.objects.create(
                tenant_id=record.tenant_id,
                client_id=record.client_id,
                reason=FOLLOW_UP,
                service="FC-CIE",
                link_id=record.call.link_id,
                owner_id=record.owner_id,
                review_on=timezone.localdate(),
                due_on=dates.deadline,
                evidence_refs=[str(record.pk)],
            )
        elif str(record.pk) not in issue.evidence_refs:
            issue.evidence_refs = [*issue.evidence_refs, str(record.pk)]
            issue.save(update_fields=["evidence_refs"])
        if record.issue_id != issue.pk:
            record.issue = issue
            record.save(update_fields=["issue"])
        update_issue(issue)
        return
    CycleEvent.objects.get_or_create(
        cycle=cycle,
        type="ciencia_registrada",
        aggregate_type="FiscalRevision",
        aggregate_id=record.fiscal_revision_ref,
        defaults={
            "tenant_id": record.tenant_id,
            "client_id": record.client_id,
            "aggregate_version": 1,
            "payload": {
                "proposal_id": str(record.proposal_ref),
                "call_id": str(record.call_id),
                "record_id": str(record.pk),
                "recovered": record.recovered,
            },
        },
    )
    problem = open_exception(
        FOLLOW_UP,
        record.proposal_ref,
        actor=None,
        cycle_id=cycle.pk,
        expected_version=cycle.version,
        owner=record.owner,
        due_on=dates.deadline,
        review_on=timezone.localdate() if record.authorized_on is None else None,
        evidence_refs=(record.call_id,),
    )
    internal = ExceptionInternal.objects.select_for_update().get(exception=problem)
    entries = {
        row["chave"]: row
        for companion in ExceptionInternal.objects.filter(
            exception__subject_ref=record.proposal_ref,
            exception__reason_code=FOLLOW_UP,
        ).order_by("pk")
        for row in companion.manifestation_documents
    }
    entries[record.document_key] = entry_for(record)
    rows = [entries[key] for key in sorted(entries)]
    refs = sorted({*internal.evidence_refs, str(record.call_id)})
    if internal.manifestation_documents != rows or internal.evidence_refs != refs:
        internal.manifestation_documents = rows
        internal.evidence_refs = refs
        internal.save(update_fields=["manifestation_documents", "evidence_refs"])
        update_due(problem, rows)
    if record.cycle_exception_id != problem.pk:
        record.cycle_exception = problem
        record.save(update_fields=["cycle_exception"])


def keep_registered(tenant_id: UUID, call_id: UUID) -> None:
    """Own the duty after a definitive POST even while read-back is delayed."""
    with tenant_context(tenant_id):
        candidate = ProviderCall.objects.get(pk=call_id)
        ClientCompany.objects.select_for_update(no_key=True).get(pk=candidate.client_id)
        record = CienciaRecord.objects.select_for_update().get(call=candidate)
        record.confirmed_at = (
            record.confirmed_at or candidate.finalized_at or timezone.now()
        )
        record.save(update_fields=["confirmed_at"])
        materialize(record)


def refresh_fiscal_dates(document: FiscalDocument) -> None:
    """Replace conservative dates on both cycle and cycle-independent duties."""
    revision = document.current_revision
    if document.family != "nfe" or document.summary_only or revision is None:
        return
    # One decoder for every reader (ruling R3): unusable evidence verifies nothing.
    authorized_on = authorization_day(revision.provenance).day
    if authorized_on is None or document.role_verification != "confirmed":
        return
    records = (
        CienciaRecord.objects.select_for_update()
        .filter(
            client_id=document.client_id,
            environment=document.environment,
            document_key=document.document_key,
        )
        .order_by("pk")
    )
    for record in records:
        if record.authorized_on != authorized_on:
            record.authorized_on = authorized_on
            record.version += 1
            record.save(update_fields=["authorized_on", "version"])
            materialize(record)


def keep_confirmation(
    tenant_id: UUID, original_id: UUID, read_id: UUID, proof: Readback
) -> None:
    """Finalize attributable GET evidence without requiring the old approval."""
    with tenant_context(tenant_id):
        candidate = ProviderCall.objects.get(pk=original_id)
        ClientCompany.objects.select_for_update(no_key=True).get(pk=candidate.client_id)
        record = CienciaRecord.objects.select_for_update().get(call=candidate)
        call = ProviderCall.objects.select_for_update().get(pk=original_id)
        read = ProviderCall.objects.get(
            pk=read_id,
            client_id=call.client_id,
            operation="FC-CIE-R",
            state=CallState.SUCCESS,
        )
        if record.read_call_id != read.pk:
            message = "ciencia_read_target_changed"
            raise ValueError(message)
        record.confirmed_at = record.confirmed_at or read.finalized_at or timezone.now()
        record.verified_at = read.finalized_at or timezone.now()
        record.authorized_on = proof.authorized_on or record.authorized_on
        record.version += 1
        record.save(
            update_fields=["confirmed_at", "verified_at", "authorized_on", "version"]
        )
        if call.state == CallState.UNCERTAIN:
            settle(
                call,
                CallResult(
                    CallState.SUCCESS, read.http_status, "ciencia_por_get", "nao"
                ),
            )
            ProviderCallAttempt.objects.get_or_create(
                tenant_id=tenant_id,
                client_id=call.client_id,
                call=call,
                attempt_id=read.pk,
                observation="reconciliation",
                defaults={
                    "attempt_number": call.attempts,
                    "fence": call.fence,
                    "outcome": CallState.RECONCILED,
                    "http_status": read.http_status,
                    "provider_code": "ciencia_por_get",
                    "billed": "nao",
                    "response_digest": read.response_digest,
                    "settled_microbrl": 0,
                },
            )
            call.state = CallState.RECONCILED
            call.provider_code = "ciencia_por_get"
            call.version += 1
            call.save(update_fields=["state", "provider_code", "version"])
        materialize(record)
