"""Record external conclusive evidence for each registered Ciencia, without I/O."""

from __future__ import annotations

from datetime import date, datetime
from typing import TYPE_CHECKING, Any

from django.core.exceptions import ValidationError
from django.db import transaction
from django.http import Http404
from django.utils import timezone

from apps.audit.services import ObjectRef, record_event
from apps.clients.maintenance import load_client
from apps.cycles.capabilities import CYCLES_OPERATE
from apps.cycles.errors import IllegalTransition
from apps.cycles.models import (
    ActionProposal,
    ExceptionInternal,
    ExceptionState,
)
from apps.cycles.models import (
    Exception as CycleException,
)
from apps.cycles.services.cycle import (
    check_version,
    emit,
    load_cycle,
    require_actor,
    tenant_id,
)
from apps.cycles.services.exceptions import transition_exception
from apps.integrations.ciencia_models import CienciaRecord
from apps.integrations.focus.ciencia_work import (
    entry_for,
    update_due,
    update_issue,
)
from apps.integrations.models import IntegrationIssue
from apps.obligations.fiscal_dates import CienciaDates

if TYPE_CHECKING:
    from uuid import UUID

    from apps.accounts.models import User

FOLLOW_UP = "manifestacao_conclusiva_pendente"
PROTOCOL_LIMIT = 128
ABSENCE_SOURCE_LIMIT = 500
EXTERNAL_EVENTS = frozenset({"confirmacao", "desconhecimento", "nao_realizada"})


def _evidence(
    entry: dict[str, Any], supplied: dict[str, str], actor_id: UUID
) -> dict[str, str]:
    today = timezone.localdate()
    if supplied.get("outcome") == "silence":
        required = {
            "outcome",
            "absence_attested",
            "absence_source",
            "absence_checked_at",
        }
        if (
            set(supplied) != required
            or supplied["absence_attested"] != "true"
            or not supplied["absence_source"].strip()
            or len(supplied["absence_source"]) > ABSENCE_SOURCE_LIMIT
        ):
            message = (
                "Ateste a ausência de evento conclusivo e informe a fonte "
                "oficial consultada e a data e hora da verificação."
            )
            raise ValidationError(message)
        if entry["authorized_on"] is None or today <= date.fromisoformat(
            entry["general_deadline"]
        ):
            message = (
                "O sil\u00eancio exige a data de autoriza\u00e7\u00e3o verificada e "
                "o t\u00e9rmino do prazo geral de 90 dias."
            )
            raise ValidationError(message)
        try:
            checked = datetime.fromisoformat(supplied["absence_checked_at"])
        except ValueError as error:
            message = "Informe a data e hora da consulta oficial."
            raise ValidationError(message) from error
        if (
            timezone.is_naive(checked)
            or checked > timezone.now()
            or timezone.localdate(checked)
            <= date.fromisoformat(entry["general_deadline"])
        ):
            message = (
                "A verificação deve ser posterior ao prazo de 90 dias e não futura."
            )
            raise ValidationError(message)
        return {
            "outcome": "silence",
            "confirmed_on": entry["general_deadline"],
            "evidence_kind": "professional_attestation",
            "source": supplied["absence_source"].strip(),
            "checked_at": checked.isoformat(),
            "attested_by": str(actor_id),
        }
    if set(supplied) != {"outcome", "event", "registered_on", "protocol"} or (
        supplied["outcome"] != "official_event"
        or supplied["event"] not in EXTERNAL_EVENTS
        or not supplied["protocol"].strip()
        or len(supplied["protocol"]) > PROTOCOL_LIMIT
    ):
        message = "Informe o evento conclusivo, a data e o protocolo oficial."
        raise ValidationError(message)
    try:
        registered_on = date.fromisoformat(supplied["registered_on"])
    except ValueError as error:
        message = "Informe uma data v\u00e1lida para o evento registrado."
        raise ValidationError(message) from error
    if registered_on > today or registered_on < date.fromisoformat(entry["basis_date"]):
        message = "A data do evento deve estar entre a emiss\u00e3o e hoje."
        if registered_on <= today and entry.get("verified_record_floor"):
            message = "A data do evento não pode ser anterior à autorização verificada."
        raise ValidationError(message)
    return {
        "outcome": "official_event",
        "event": supplied["event"],
        "registered_on": registered_on.isoformat(),
        "protocol": supplied["protocol"].strip(),
    }


def resolve_entry(
    actor: User,
    proposal_id: UUID,
    chave: str,
    *,
    expected_version: int,
    resolution: dict[str, str],
) -> CycleException:
    """Resolve one private entry under the client, cycle and exception fences."""
    with transaction.atomic():
        proposal = ActionProposal.objects.filter(
            pk=proposal_id, action_kind="fiscal_manifestation"
        ).first()
        if proposal is None:
            raise Http404
        load_client(actor, tenant_id(), proposal.client_id, lock=True)
        cycle = load_cycle(actor, proposal.cycle_id, lock=True)
        problem = (
            CycleException.objects.select_for_update()
            .filter(cycle=cycle, subject_ref=proposal.pk, reason_code=FOLLOW_UP)
            .order_by("-pk")
            .first()
        )
        if problem is None:
            raise Http404
        check_version(problem.version, expected_version)
        require_actor(actor, CYCLES_OPERATE)
        if problem.state not in {ExceptionState.OPEN, ExceptionState.HANDLING}:
            message = "Esta pend\u00eancia j\u00e1 foi encerrada."
            raise IllegalTransition(message)
        internal = ExceptionInternal.objects.select_for_update().get(exception=problem)
        rows = [dict(row) for row in internal.manifestation_documents]
        ordinal = next(
            (index for index, row in enumerate(rows) if row["chave"] == chave), None
        )
        if ordinal is None:
            raise Http404
        entry = rows[ordinal]
        if entry["resolution"] is not None:
            message = "Esta chave j\u00e1 possui uma resolu\u00e7\u00e3o registrada."
            raise IllegalTransition(message)
        evidence = _evidence(entry, resolution, actor.pk)
        entry["resolution"] = evidence
        entry["resolved_by"] = str(actor.pk)
        entry["resolved_at"] = timezone.now().isoformat()
        record = CienciaRecord.objects.select_for_update().get(
            call__proposal_id=proposal.pk, document_key=chave
        )
        record.resolution = evidence
        record.resolved_by = actor
        record.resolved_at = timezone.now()
        record.version += 1
        record.save(
            update_fields=["resolution", "resolved_by", "resolved_at", "version"]
        )
        internal.manifestation_documents = rows
        internal.save(update_fields=["manifestation_documents"])
        update_due(problem, rows)
        emit(
            cycle,
            actor,
            "exception.entry_resolved",
            aggregate=problem,
            payload={
                "exception_id": str(problem.pk),
                "entry_ordinal": ordinal + 1,
                "outcome": evidence["outcome"],
            },
        )
        if problem.due_on is None:
            if problem.state == ExceptionState.OPEN:
                problem = transition_exception(
                    actor,
                    problem.pk,
                    ExceptionState.HANDLING,
                    expected_version=problem.version,
                )
            problem = transition_exception(
                actor,
                problem.pk,
                ExceptionState.RESOLVED,
                expected_version=problem.version,
                note=(
                    "Todas as chaves t\u00eam resolu\u00e7\u00e3o conclusiva "
                    "registrada individualmente."
                ),
            )
        return problem


def resolve_record(
    actor: User,
    record_id: UUID,
    *,
    expected_version: int,
    resolution: dict[str, str],
) -> CienciaRecord:
    """Resolve owned recovered work even when its original approval no longer exists."""
    with transaction.atomic():
        candidate = CienciaRecord.objects.get(pk=record_id)
        load_client(actor, tenant_id(), candidate.client_id, lock=True)
        require_actor(actor, CYCLES_OPERATE)
        record = CienciaRecord.objects.select_for_update().get(pk=record_id)
        check_version(record.version, expected_version)
        if record.confirmed_at is None or record.resolution is not None:
            message = "Esta chave não possui uma pendência conclusiva aberta."
            raise IllegalTransition(message)
        dates = CienciaDates(record.issued_on, record.authorized_on, record.annex_ii)
        evidence = _evidence(
            {
                "authorized_on": record.authorized_on,
                "general_deadline": dates.general_deadline.isoformat(),
                "basis_date": dates.basis_date.isoformat(),
                "verified_record_floor": record.authorized_on is not None,
            },
            resolution,
            actor.pk,
        )
        record.resolution = evidence
        record.resolved_by = actor
        record.resolved_at = timezone.now()
        record.version += 1
        record.save(
            update_fields=["resolution", "resolved_by", "resolved_at", "version"]
        )
        if record.cycle_exception_id is not None:
            problem = CycleException.objects.select_for_update().get(
                pk=record.cycle_exception_id, client_id=record.client_id
            )
            internal = ExceptionInternal.objects.select_for_update().get(
                exception=problem
            )
            internal.manifestation_documents = [
                entry_for(record) if row["chave"] == record.document_key else row
                for row in internal.manifestation_documents
            ]
            internal.save(update_fields=["manifestation_documents"])
            update_due(problem, internal.manifestation_documents)
            if problem.due_on is None:
                if problem.state == ExceptionState.OPEN:
                    problem = transition_exception(
                        actor,
                        problem.pk,
                        ExceptionState.HANDLING,
                        expected_version=problem.version,
                    )
                problem = transition_exception(
                    actor,
                    problem.pk,
                    ExceptionState.RESOLVED,
                    expected_version=problem.version,
                    note="Todas as chaves têm resolução conclusiva registrada.",
                )
            cycle = load_cycle(actor, problem.cycle_id)
            emit(
                cycle,
                actor,
                "exception.entry_resolved",
                aggregate=problem,
                payload={
                    "exception_id": str(problem.pk),
                    "record_id": str(record.pk),
                    "outcome": evidence["outcome"],
                },
            )
        if record.issue_id is not None:
            issue = IntegrationIssue.objects.select_for_update().get(
                pk=record.issue_id, client_id=record.client_id
            )
            update_issue(issue)
        record_event(
            action="integrations.ciencia_entry_resolved",
            tenant_id=record.tenant_id,
            actor=actor,
            obj=ObjectRef("CienciaRecord", str(record.pk)),
            metadata={"outcome": evidence["outcome"]},
        )
        return record
