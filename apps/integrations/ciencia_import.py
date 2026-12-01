"""Import an obtained full XML for one received key without requesting Ciencia."""

from __future__ import annotations

from dataclasses import replace
from hashlib import sha256
from http import HTTPStatus
from typing import TYPE_CHECKING, Final, cast

from django import forms
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.http import Http404, HttpResponse
from django.shortcuts import redirect, render
from django.views.decorators.http import require_http_methods

from apps.authz.services import require_can
from apps.clients.maintenance import load_client
from apps.clients.views import require_tenant
from apps.core.flags import tenant_has, tenant_row_has
from apps.core.phased_response import PostCommitResponse
from apps.core.refusal import sentences
from apps.core.tenancy import tenant_context
from apps.cycles.errors import VersionConflict
from apps.cycles.evidence import DocumentIntake, IntakeState
from apps.cycles.extraction.v2 import MAX_BYTES
from apps.cycles.intake import UploadRejected, UploadScannerOff, UploadTooLarge
from apps.cycles.parsing import (
    DTD_FORBIDDEN,
    ENTITIES_FORBIDDEN,
    EXTERNAL_FORBIDDEN,
    MALFORMED,
    UNSUPPORTED_ENCODING,
    UnsafeDocument,
)
from apps.cycles.services.cycle import load_cycle, require_actor, tenant_id
from apps.obligations.fiscal_ingest import FiscalSource, prepare_fiscal_document
from apps.obligations.models import FiscalDocument, FiscalRevision
from apps.tenants.entitlements import lock_entitlement

if TYPE_CHECKING:
    from uuid import UUID

    from django.core.files.uploadedfile import UploadedFile
    from django.db.models import QuerySet

    from apps.accounts.models import User
    from apps.accounts.views import AuthenticatedRequest
    from apps.clients.models import ClientCompany
    from apps.cycles.models import ServiceCycle


class ReceivedXmlForm(forms.Form):
    """The client, received key, role, source and source version remain server-owned."""

    environment = forms.ChoiceField(label="Ambiente", required=False)
    xml = forms.FileField(
        label="XML original da NF-e",
        widget=forms.ClearableFileInput(
            attrs={"accept": ".xml,application/xml,text/xml"}
        ),
    )


FLAG = "document_capture"
NAMESPACE = "equipe:nfe_recebidas"
NOTHING_REGISTERED = " Nenhum registro fiscal foi criado."
NOTHING_STORED = " Nenhum arquivo foi guardado."
TOO_LARGE = "O arquivo excede o tamanho m\u00e1ximo aceito." + NOTHING_STORED
# Known intake outcomes, each a legible non-successful page; anything else stays a
# visible fault. (A missing upload never reaches here: the form refuses it.)
REFUSALS: Final[dict[type[Exception], str]] = {
    UploadScannerOff: (
        "A verifica\u00e7\u00e3o antiv\u00edrus exigida pela empresa est\u00e1 "
        "desligada." + NOTHING_STORED
    ),
    UploadTooLarge: TOO_LARGE,
    UploadRejected: (
        "O arquivo n\u00e3o \u00e9 um XML aceito e ficou retido de forma privada."
        + NOTHING_REGISTERED
    ),
}
FORBIDDEN_XML = (
    "O XML cont\u00e9m DTD, entidades ou refer\u00eancias externas, que n\u00e3o "
    "s\u00e3o aceitas." + NOTHING_REGISTERED
)
# Parser and writer codes: never shown bare.
UNSAFE: Final[dict[str, str]] = {
    "too_large": TOO_LARGE,
    DTD_FORBIDDEN: FORBIDDEN_XML,
    ENTITIES_FORBIDDEN: FORBIDDEN_XML,
    EXTERNAL_FORBIDDEN: FORBIDDEN_XML,
    MALFORMED: "O XML est\u00e1 malformado." + NOTHING_REGISTERED,
    UNSUPPORTED_ENCODING: (
        "O XML declara uma codifica\u00e7\u00e3o de caracteres n\u00e3o suportada."
        + NOTHING_REGISTERED
    ),
    "environment_mismatch": (
        "O XML foi emitido em outro ambiente (tpAmb) que o desta chave."
        + NOTHING_REGISTERED
    ),
    "missing_fiscal_key": (
        "O XML n\u00e3o traz a chave de acesso da NF-e." + NOTHING_REGISTERED
    ),
}
UNSAFE_OTHER = (
    "O XML n\u00e3o p\u00f4de ser lido como a NF-e desta chave." + NOTHING_REGISTERED
)
# A scan that did not end clean: a threat, or still pending/unavailable.
SCAN_THREAT = (
    "A verifica\u00e7\u00e3o antiv\u00edrus detectou uma amea\u00e7a; o arquivo "
    "ficou retido de forma privada." + NOTHING_REGISTERED
)
SCAN_PENDING = (
    "A verifica\u00e7\u00e3o antiv\u00edrus ainda n\u00e3o terminou ou est\u00e1 "
    "indispon\u00edvel; o arquivo ficou retido de forma privada. "
    "Tente novamente mais tarde." + NOTHING_REGISTERED
)
REFUSED: Final[tuple[type[Exception], ...]] = (
    ValidationError,
    UnsafeDocument,
    *REFUSALS,
)


def _refusal(error: Exception) -> str:
    if isinstance(error, UnsafeDocument):
        return UNSAFE.get(error.code, UNSAFE_OTHER)
    if isinstance(error, ValidationError):
        return sentences(error)
    return REFUSALS[type(error)]


STALE_TARGET = (
    "Esta chave mudou enquanto o arquivo era verificado. "
    "Recarregue a p\u00e1gina antes de importar; nada foi registrado."
)


def _candidates(
    cycle: ServiceCycle,
    chave: str,
    *,
    selected: FiscalDocument | None = None,
) -> QuerySet[FiscalDocument]:
    """One predicate for discovery and for the locked recheck of the selection."""
    rows = FiscalDocument.objects.filter(
        client_id=cycle.client_id,
        family="nfe",
        key_namespace="sefaz",
        document_key=chave,
        client_role="destinatario",
        issue_date__range=(cycle.period_start, cycle.period_end),
    )
    if selected is not None:
        rows = rows.filter(environment=selected.environment, pk=selected.pk)
    return rows


def _admit(actor: User, cycle: ServiceCycle) -> ClientCompany:
    """Fresh tenant write fence and flag, then the visible client (caller's lock)."""
    tenant = lock_entitlement(cycle.tenant_id)
    if not tenant_row_has(tenant, FLAG):
        raise Http404
    return load_client(actor, tenant.pk, cycle.client_id, lock=True)


def _import_xml(
    actor: User,
    cycle: ServiceCycle,
    chave: str,
    target: FiscalDocument,
    payload: bytes,
) -> None:
    context = FiscalSource(
        tenant_id=tenant_id(),
        client_id=cycle.client_id,
        source="importacao_equipe",
        provider="",
        # Allocated under the fiscal identity lock, below.
        provider_version="0",
        environment=target.environment,
        client_role="destinatario",
        source_namespace=NAMESPACE,
        receipt_ref="",
        actor=actor,
        capture_binding_id=None,
    )
    prepared = prepare_fiscal_document(context, payload_bytes=payload, summary=None)
    if prepared is None:
        with tenant_context(cycle.tenant_id):
            state = (
                DocumentIntake.objects.filter(
                    document__client_id=cycle.client_id,
                    document__sha256=sha256(payload).hexdigest(),
                )
                .values_list("state", flat=True)
                .first()
            )
        threat = state == IntakeState.REJECTED_MALWARE
        raise ValidationError(SCAN_THREAT if threat else SCAN_PENDING)
    extraction = prepared.extraction
    fields = {field.name: field.value for field in extraction.fields}
    mismatch = "O XML deve corresponder a esta chave, cliente destinatario e periodo."
    if (
        extraction.family != "nfe"
        or extraction.summary_only
        or extraction.document_key != target.document_key
    ):
        raise ValidationError(mismatch)
    # tenant -> visible client -> selected fiscal identity -> cycle, then decide.
    with tenant_context(cycle.tenant_id):
        client = _admit(actor, cycle)
        selected = (
            FiscalDocument.objects.select_for_update()
            .filter(pk=target.pk, client_id=client.pk)
            .first()
        )
        fresh = load_cycle(actor, cycle.pk, lock=True)
        require_actor(actor, "cycles.operate")
        still = _candidates(fresh, chave, selected=target)
        if selected is None or not still.exists():
            raise VersionConflict(STALE_TARGET)
        if fields.get("destinatario_id") != client.cnpj or not (
            fresh.period_start.isoformat()
            <= fields.get("issue_date", "")
            <= fresh.period_end.isoformat()
        ):
            raise ValidationError(mismatch)
        receipt = f"staff-import:{prepared.intake.pk}"
        imports = FiscalRevision.objects.filter(
            document=selected, source_namespace=NAMESPACE
        )
        # A retry is this receipt AND this retained original; anything else is new.
        replay = imports.filter(
            receipt_ref=receipt, artifacts__document=prepared.original
        ).first()
        version = (
            replay.provider_version
            if replay is not None
            else str(
                1
                + max(
                    (
                        int(v)
                        for v in imports.values_list("provider_version", flat=True)
                    ),
                    default=0,
                )
            )
        )
        offer = replace(prepared.context, provider_version=version)
        replace(prepared, context=offer).register(receipt)


def _page(  # noqa: PLR0913 - the refusal's status and its re-admission
    request: AuthenticatedRequest,
    cycle: ServiceCycle,
    chave: str,
    form: ReceivedXmlForm,
    choose_environment: bool,
    *,
    status: HTTPStatus | None = None,
    after_scan: bool = False,
) -> HttpResponse:
    with tenant_context(cycle.tenant_id):
        if after_scan:
            # A caller who lost access sees no key, choice or client detail.
            _admit(request.user, cycle)
            load_cycle(request.user, cycle.pk)
            require_actor(request.user, "cycles.operate")
        else:
            load_client(request.user, tenant_id(), cycle.client_id)
        return render(
            request,
            "integrations/ciencia_xml_import.html",
            {
                "cycle": cycle,
                "chave": chave,
                "form": form,
                "choose_environment": choose_environment,
            },
            status=status
            or (HTTPStatus.UNPROCESSABLE_CONTENT if form.errors else HTTPStatus.OK),
        )


@require_http_methods(["GET", "POST"])
@login_required
@require_tenant
@require_can("cycles.operate")
def import_received_xml(
    request: AuthenticatedRequest, pk: UUID, chave: str
) -> HttpResponse:
    """Scan outside transactions and repeat live scope before registering the head."""
    cycle = load_cycle(request.user, pk)
    if not tenant_has(tenant_id(), FLAG):
        raise Http404
    candidates = {
        row.environment: row
        for row in _candidates(cycle, chave).order_by("environment")
    }
    if not candidates:
        raise Http404
    single = len(candidates) == 1
    form = ReceivedXmlForm(
        request.POST if request.method == "POST" else None,
        request.FILES if request.method == "POST" else None,
        initial={"environment": next(iter(candidates)) if single else ""},
    )
    choice = cast("forms.ChoiceField", form.fields["environment"])
    # Several environments share this key: a deliberate choice, never the first.
    choice.required = not single
    choice.error_messages["required"] = "Selecione o ambiente desta chave."
    choice.choices = ([] if single else [("", "Selecione o ambiente")]) + [
        (environment, environment) for environment in candidates
    ]
    if request.method == "POST" and form.is_valid():
        # A valid choice names a candidate; the tpAmb proof is the writer's guard.
        selected = form.cleaned_data["environment"]
        target = candidates[selected] if selected else next(iter(candidates.values()))
        upload = cast("UploadedFile", form.cleaned_data["xml"])
        payload = upload.read(MAX_BYTES + 1)

        def complete() -> HttpResponse:
            choose = len(candidates) > 1
            try:
                _import_xml(request.user, cycle, chave, target, payload)
            except VersionConflict as conflict:
                # Raised only after every admission check under the locks.
                form.add_error(None, str(conflict))
                return _page(
                    request,
                    cycle,
                    chave,
                    form,
                    choose,
                    status=HTTPStatus.CONFLICT,
                    after_scan=True,
                )
            except REFUSED as error:
                form.add_error(None, _refusal(error))
                return _page(request, cycle, chave, form, choose, after_scan=True)
            return redirect("cycle-detail", pk=cycle.pk)

        return PostCommitResponse(complete)
    return _page(request, cycle, chave, form, len(candidates) > 1)
