"""Workspace actions on client authority (AXRM-008 and AXRM-022).

Each form carries the chain version it was rendered with; the service re-checks it,
and `fiscal.authority.manage`, under the client lock. Evidence goes through the staff
intake path (quarantine, scan, `upload_equipe`, portal-private). Its bytes are sniffed
before anything is stored, and only a PDF or an image is accepted -- never a
certificate file.
"""

from http import HTTPStatus
from typing import Final
from uuid import UUID

from django import forms
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.http import Http404, HttpResponse
from django.shortcuts import redirect
from django.urls import reverse
from django.views.decorators.http import require_http_methods

from apps.accounts.views import AuthenticatedRequest
from apps.authz.objects import load_visible_client
from apps.authz.services import PORTAL_CAPABILITY_GATES, record_refusal
from apps.clients.models import ClientCompany
from apps.clients.views import require_tenant
from apps.core.flags import tenant_has
from apps.core.refusal import WayBack, refusal_page
from apps.cycles.intake import (
    UploadMissing,
    UploadRejected,
    UploadScannerOff,
    UploadTooLarge,
    read_capped,
    staff_upload,
)
from apps.cycles.services.cycle import tenant_id
from apps.cycles.sniffing import JPEG, PDF, PNG, sniff
from apps.integrations.authority import (
    CAPTURE_FLAG,
    FEDERAL_FLAG,
    MANAGE_CAPABILITY,
    PROFESSIONAL_NOTE_LIMIT,
    assess_conclusive_manifestation,
    declare_authority,
    locked_authority_client,
    revoke_authority,
    verify_authority,
)
from apps.integrations.models import AUTHORITY_CATALOG, AuthorityService
from apps.integrations.services import IntegrationConflictError, InvalidTransitionError
from apps.integrations.workspace import CAPTURE_ROWS, FEDERAL_ROWS
from apps.obligations.models import Document
from apps.tenants.models import Tenant

EVIDENCE_TYPES: Final = frozenset({PDF, PNG, JPEG})
CERTIFICATE_SUFFIXES: Final = (".pfx", ".p12", ".pem", ".key", ".cer", ".crt", ".der")
HEADING: Final = "Não foi possível registrar a autorização"


class VersionForm(forms.Form):
    """The chain version the page was rendered with."""

    expected_version = forms.IntegerField(min_value=0)


class DeclareForm(VersionForm):
    """A declaration: the catalog code, the validity and optional evidence."""

    code = forms.CharField(max_length=24)
    valid_from = forms.DateField()
    valid_to = forms.DateField(required=False)


class CienciaAssessmentForm(VersionForm):
    """An explicit Annex II classification, never a waiver of conclusive duty."""

    conclusive_manifestation_annex_ii = forms.ChoiceField(
        choices=(("false", "Regra geral"), ("true", "Operações do Anexo II"))
    )
    conclusive_manifestation_note = forms.CharField(
        max_length=PROFESSIONAL_NOTE_LIMIT, required=False
    )


def _workspace(client_id: UUID) -> str:
    return reverse("client-detail", args=[client_id]) + "#autorizacoes"


def _refuse(
    request: AuthenticatedRequest, client_id: UUID, status: int, reason: str
) -> HttpResponse:
    return refusal_page(
        request,
        status,
        heading=HEADING,
        reason=reason,
        back=WayBack(_workspace(client_id), "Voltar ao espaço do cliente"),
    )


def _require_service_enabled(tenant_id: UUID, service: str) -> None:
    if service not in AUTHORITY_CATALOG:
        raise Http404
    flag = FEDERAL_FLAG if service in FEDERAL_ROWS else CAPTURE_FLAG
    if service not in FEDERAL_ROWS + CAPTURE_ROWS or not tenant_has(tenant_id, flag):
        raise Http404


def _evidence_refusal(request: AuthenticatedRequest) -> str:
    """Return why the uploaded evidence is refused, or "" when it may be stored."""
    upload = request.FILES.get("evidence")
    if upload is None:
        return ""
    if (upload.name or "").lower().endswith(CERTIFICATE_SUFFIXES):
        return "Arquivos de certificado não são aceitos. Anexe a procuração em PDF."
    try:
        payload, _digest = read_capped(upload)
    except UploadTooLarge:
        return "O arquivo excede o tamanho máximo."
    except UploadMissing:
        return "O arquivo enviado está vazio."
    if sniff(payload) not in EVIDENCE_TYPES:
        return "Anexe a evidência em PDF (ou imagem PNG/JPEG)."
    return ""


def _act(
    request: AuthenticatedRequest, pk: UUID, service: str, action: str
) -> HttpResponse:
    # PLATFORM_QUERY_OK: the tenant this request already resolved, by its own id.
    tenant = Tenant.objects.get(pk=tenant_id())
    _require_service_enabled(tenant.pk, service)
    load_visible_client(request.user, pk)
    form_class: type[forms.Form] = {
        "declarar": DeclareForm,
        "avaliar_conclusiva": CienciaAssessmentForm,
    }.get(action, VersionForm)
    form = form_class(request.POST)
    if not form.is_valid():
        with locked_authority_client(request.user, pk):
            return _refuse(
                request, pk, HTTPStatus.UNPROCESSABLE_CONTENT, "Dados inválidos."
            )
    data = form.cleaned_data
    try:
        if action == "declarar":
            _declare(request, tenant, pk, service, form)
        elif action == "verificar":
            verify_authority(
                request.user,
                pk,
                service=service,
                expected_version=data["expected_version"],
            )
        elif action == "avaliar_conclusiva":
            assess_conclusive_manifestation(
                request.user,
                pk,
                annex_ii=data["conclusive_manifestation_annex_ii"] == "true",
                note=data["conclusive_manifestation_note"],
                expected_version=data["expected_version"],
            )
        else:
            revoke_authority(
                request.user,
                pk,
                service=service,
                expected_version=data["expected_version"],
            )
    except (ValidationError, UploadRejected, UploadScannerOff) as exc:
        reason = (
            " ".join(exc.messages)
            if isinstance(exc, ValidationError)
            else "O arquivo não pôde ser recebido para verificação."
        )
        return _refuse(request, pk, HTTPStatus.UNPROCESSABLE_CONTENT, reason)
    except InvalidTransitionError as exc:
        return _refuse(request, pk, HTTPStatus.CONFLICT, str(exc))
    return redirect(_workspace(pk))


def _declare(
    request: AuthenticatedRequest,
    tenant: Tenant,
    client_id: UUID,
    service: str,
    form: forms.Form,
) -> None:
    def receive_evidence(client: ClientCompany) -> Document | None:
        refusal = _evidence_refusal(request)
        if refusal:
            raise ValidationError(refusal)
        upload = request.FILES.get("evidence")
        if upload is None:
            return None
        document, _relinked = staff_upload(
            request.user, upload, tenant=tenant, client=client
        )
        return document

    data = form.cleaned_data
    declare_authority(
        request.user,
        client_id,
        service=service,
        code=data["code"],
        valid_from=data["valid_from"],
        valid_to=data["valid_to"],
        expected_version=data["expected_version"],
        receive_evidence=receive_evidence,
    )


@require_http_methods(["POST"])
@login_required
@require_tenant
def authority_action(
    request: AuthenticatedRequest, pk: UUID, service: str, action: str
) -> HttpResponse:
    """Apply one human authority command from the workspace."""
    if action not in {"declarar", "verificar", "revogar", "avaliar_conclusiva"}:
        raise Http404
    if action == "avaliar_conclusiva" and service != AuthorityService.CIENCIA:
        raise Http404
    try:
        return _act(request, pk, AuthorityService(service).value, action)
    except PermissionDenied:
        record_refusal(request, MANAGE_CAPABILITY)
        raise
    except ValueError as exc:
        raise Http404 from exc
    except IntegrationConflictError:
        return _refuse(
            request,
            pk,
            HTTPStatus.CONFLICT,
            "A autorização mudou depois que você abriu a página. Nada foi salvo. "
            "Recarregue antes de tentar novamente.",
        )


# Preserve the middleware's no-firm-seat refusal audit. The executable gate is
# object-scoped in the service instead of an objectless decorator on the view.
PORTAL_CAPABILITY_GATES[authority_action] = MANAGE_CAPABILITY
