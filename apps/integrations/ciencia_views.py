"""Firm-only commands recording external conclusive events, never sending them."""

from http import HTTPStatus
from typing import Any
from uuid import UUID

from django import forms
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_http_methods

from apps.accounts.views import AuthenticatedRequest
from apps.authz.services import can, require_can
from apps.clients.maintenance import load_client
from apps.clients.views import require_tenant
from apps.core.refusal import WayBack, refusal_page, sentences
from apps.cycles.errors import IllegalTransition, VersionConflict
from apps.cycles.models import ActionProposal
from apps.cycles.services.cycle import tenant_id
from apps.integrations.call_models import CallState
from apps.integrations.ciencia_models import CienciaRecord
from apps.integrations.focus.ciencia_resolution import (
    ABSENCE_SOURCE_LIMIT,
    PROTOCOL_LIMIT,
    resolve_entry,
    resolve_record,
)
from apps.integrations.models import ProviderEnvironment
from apps.obligations.fiscal_dates import CienciaDates
from apps.tenants.models import TenantRole


class ConclusiveEvidenceForm(forms.Form):
    """An official event or an attributed check establishing actual legal silence."""

    expected_version = forms.IntegerField(min_value=1)
    outcome = forms.ChoiceField(
        choices=(
            ("official_event", "Evento no sistema oficial"),
            ("silence", "Sil\u00eancio"),
        )
    )
    event = forms.ChoiceField(
        required=False,
        choices=(
            ("confirmacao", "Confirma\u00e7\u00e3o da opera\u00e7\u00e3o"),
            ("desconhecimento", "Desconhecimento da operação"),
            ("nao_realizada", "Opera\u00e7\u00e3o n\u00e3o realizada"),
        ),
    )
    registered_on = forms.DateField(required=False)
    protocol = forms.CharField(max_length=PROTOCOL_LIMIT, required=False)
    absence_attested = forms.BooleanField(required=False)
    absence_source = forms.CharField(max_length=ABSENCE_SOURCE_LIMIT, required=False)
    absence_checked_at = forms.DateTimeField(required=False)


def _resolution(data: dict[str, Any]) -> dict[str, str]:
    if data["outcome"] == "silence":
        return {
            "outcome": "silence",
            "absence_attested": "true" if data["absence_attested"] else "false",
            "absence_source": data["absence_source"],
            "absence_checked_at": (
                data["absence_checked_at"].isoformat()
                if data["absence_checked_at"]
                else ""
            ),
        }
    return {
        "outcome": data["outcome"],
        "event": data["event"],
        "registered_on": (
            data["registered_on"].isoformat() if data["registered_on"] else ""
        ),
        "protocol": data["protocol"],
    }


@require_http_methods(["POST"])
@login_required
@require_tenant
@require_can("cycles.operate")
def resolve_conclusive_entry(
    request: AuthenticatedRequest, pk: UUID, chave: str
) -> HttpResponse:
    """Persist private evidence under the service's scoped, versioned locks."""
    proposal = get_object_or_404(
        ActionProposal.objects, pk=pk, action_kind="fiscal_manifestation"
    )
    load_client(request.user, tenant_id(), proposal.client_id)
    form = ConclusiveEvidenceForm(request.POST)
    error = "Revise os dados da manifesta\u00e7\u00e3o conclusiva."
    status = HTTPStatus.UNPROCESSABLE_CONTENT
    if form.is_valid():
        data = form.cleaned_data
        try:
            resolve_entry(
                request.user,
                pk,
                chave,
                expected_version=data["expected_version"],
                resolution=_resolution(data),
            )
        except VersionConflict as exc:
            error, status = str(exc), HTTPStatus.CONFLICT
        except (ValidationError, IllegalTransition) as exc:
            error = sentences(exc)
        else:
            return redirect("approval-card", pk=pk)
    return refusal_page(
        request,
        status,
        heading="N\u00e3o foi poss\u00edvel registrar a resolu\u00e7\u00e3o",
        reason=error,
        back=WayBack(reverse("approval-card", args=[pk]), "Voltar ao lote"),
    )


@require_http_methods(["GET"])
@login_required
@require_tenant
def ciencia_record_detail(request: AuthenticatedRequest, pk: UUID) -> HttpResponse:
    """Show the private action for a restored key without a surviving proposal."""
    record = get_object_or_404(
        CienciaRecord.objects.select_related(
            TenantRole.OWNER.value, "resolved_by", "client", "call"
        ),
        pk=pk,
    )
    load_client(request.user, tenant_id(), record.client_id)
    dates = CienciaDates(record.issued_on, record.authorized_on, record.annex_ii)
    return render(
        request,
        "integrations/ciencia_record.html",
        {
            "record": record,
            "dates": dates,
            "environment_label": dict(ProviderEnvironment.choices).get(
                record.environment, "Ambiente não identificado"
            ),
            "call_state_label": CallState(record.call.state).label,
            "silence_allowed": (
                record.authorized_on is not None
                and timezone.localdate() > dates.general_deadline
            ),
            "may_resolve": can(request.user, "cycles.operate", record.client),
        },
    )


@require_http_methods(["POST"])
@login_required
@require_tenant
@require_can("cycles.operate")
def resolve_ciencia_record(request: AuthenticatedRequest, pk: UUID) -> HttpResponse:
    """Record attributed evidence on a client-scoped, proposal-independent duty."""
    record = get_object_or_404(CienciaRecord.objects, pk=pk)
    load_client(request.user, tenant_id(), record.client_id)
    form = ConclusiveEvidenceForm(request.POST)
    error = "Revise a evidência de resolução desta chave."
    status = HTTPStatus.UNPROCESSABLE_CONTENT
    if form.is_valid():
        try:
            resolve_record(
                request.user,
                record.pk,
                expected_version=form.cleaned_data["expected_version"],
                resolution=_resolution(form.cleaned_data),
            )
        except VersionConflict as exc:
            error, status = str(exc), HTTPStatus.CONFLICT
        except (ValidationError, IllegalTransition) as exc:
            error = sentences(exc)
        else:
            return redirect("ciencia-record-detail", pk=pk)
    return refusal_page(
        request,
        status,
        heading="Não foi possível resolver esta chave",
        reason=error,
        back=WayBack(reverse("ciencia-record-detail", args=[pk]), "Voltar à chave"),
    )
