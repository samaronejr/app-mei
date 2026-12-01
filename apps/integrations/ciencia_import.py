"""Import an obtained full XML for one received key without requesting Ciencia."""

from __future__ import annotations

from dataclasses import replace
from functools import partial
from http import HTTPStatus
from typing import TYPE_CHECKING, Final, cast

from django import forms
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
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
from apps.cycles.evidence import IntakeState
from apps.cycles.extraction.v2 import MAX_BYTES
from apps.cycles.intake import (
    PURGED_REFUSED,
    THREAT_REFUSED,
    UploadRejected,
    UploadScannerOff,
    UploadTooLarge,
)
from apps.cycles.parsing import (
    DTD_FORBIDDEN,
    ENTITIES_FORBIDDEN,
    EXTERNAL_FORBIDDEN,
    MALFORMED,
    UNSUPPORTED_ENCODING,
    UnsafeDocument,
)
from apps.cycles.services.cycle import load_cycle, require_actor, tenant_id
from apps.integrations.credential_files import credential_file
from apps.obligations.fiscal_ingest import (
    REFERENCE_MAX,
    FiscalSource,
    OriginalNotClean,
    Outcome,
    compatible_replay,
    prepare_fiscal_document,
)
from apps.obligations.models import FiscalDocument, FiscalRevision, RevisionArtifact
from apps.tenants.authority import lock_users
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
PURGED = (
    "Este arquivo j\u00e1 foi removido pela pol\u00edtica de reten\u00e7\u00e3o e "
    "n\u00e3o foi guardado novamente." + NOTHING_REGISTERED
)
UNAVAILABLE = (
    "O original retido deixou de estar dispon\u00edvel durante a "
    "importa\u00e7\u00e3o." + NOTHING_REGISTERED
)
# Refused before staging: never a retained-refusal record (ADR 0008 custody).
CREDENTIAL = (
    "Arquivos de certificado digital ou de chave privada n\u00e3o s\u00e3o aceitos "
    "nesta importa\u00e7\u00e3o." + NOTHING_STORED
)
REPEATED = (
    "Envie um \u00fanico arquivo XML e escolha um \u00fanico ambiente." + NOTHING_STORED
)
HISTORY_CONFLICT = (
    "O hist\u00f3rico de importa\u00e7\u00f5es desta chave n\u00e3o identifica "
    "este arquivo de forma \u00fanica." + NOTHING_REGISTERED
)
UNUSABLE_HISTORY = (
    "O hist\u00f3rico de vers\u00f5es desta chave n\u00e3o permite uma nova "
    "vers\u00e3o." + NOTHING_REGISTERED
)
# What the shared writer concluded for a replayed receipt (ruling R5), said as it is.
DISPOSED: Final[dict[Outcome, tuple[HTTPStatus, str]]] = {
    Outcome.HELD: (
        HTTPStatus.ACCEPTED,
        (
            "O arquivo ficou retido para revis\u00e3o do dia de autoriza\u00e7\u00e3o; "
            "a vers\u00e3o registrada n\u00e3o mudou."
        ),
    ),
    Outcome.UNCHANGED: (
        HTTPStatus.OK,
        (
            "O dia de autoriza\u00e7\u00e3o j\u00e1 registrado prevalece; nada novo "
            "foi registrado."
        ),
    ),
    Outcome.CONFLICT: (
        HTTPStatus.CONFLICT,
        (
            "O conte\u00fado fiscal deste arquivo diverge do j\u00e1 registrado "
            "nesta vers\u00e3o; um incidente de consist\u00eancia foi aberto e nada "
            "foi vinculado."
        ),
    ),
}
REFUSED: Final[tuple[type[Exception], ...]] = (
    ValidationError,
    UnsafeDocument,
    OriginalNotClean,
    *REFUSALS,
)


def _refusal(error: Exception) -> str:
    if isinstance(error, UnsafeDocument):
        return UNSAFE.get(error.code, UNSAFE_OTHER)
    if isinstance(error, ValidationError):
        unavailable = getattr(error, "code", None) == "retained_original_unavailable"
        return UNAVAILABLE if unavailable else sentences(error)
    if isinstance(error, OriginalNotClean):
        threat = error.intake.state == IntakeState.REJECTED_MALWARE
        return SCAN_THREAT if threat else SCAN_PENDING
    if isinstance(error, UploadRejected):
        reasons = {THREAT_REFUSED: SCAN_THREAT, PURGED_REFUSED: PURGED}
        return reasons.get(error.reason, REFUSALS[UploadRejected])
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


def _admit(actor: User, cycle: ServiceCycle) -> tuple[User, ClientCompany]:
    """Re-read the caller at a decision, in the shared user-first lock order.

    The live human (a disabled account is refused even with an active seat), then
    the tenant write fence and fresh flag, the visible client under its lock, and
    the capability, decided by the fresh row. Each decision calls this anew.
    """
    fresh = lock_users((actor.pk,)).get(actor.pk)
    if fresh is None or not fresh.is_active:
        raise PermissionDenied
    tenant = lock_entitlement(cycle.tenant_id)
    if not tenant_row_has(tenant, FLAG):
        raise Http404
    client = load_client(fresh, tenant.pk, cycle.client_id, lock=True)
    require_actor(fresh, "cycles.operate")
    return fresh, client


def _successor(imports: QuerySet[FiscalRevision]) -> str:
    """Return the next staff version, from a numeric history with room left (R4)."""
    versions = list(imports.values_list("provider_version", flat=True))
    if not all(version.isascii() and version.isdecimal() for version in versions):
        raise VersionConflict(UNUSABLE_HISTORY)
    successor = str(1 + max((int(version) for version in versions), default=0))
    if len(successor) > REFERENCE_MAX:
        raise VersionConflict(UNUSABLE_HISTORY)
    return successor


def _import_xml(
    actor: User,
    cycle: ServiceCycle,
    chave: str,
    target: FiscalDocument,
    payload: bytes,
) -> Outcome:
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
    # Intake: decided inside the transaction that saves or reuses the original.
    prepared = prepare_fiscal_document(
        context,
        payload_bytes=payload,
        summary=None,
        admit=lambda: _admit(actor, cycle),
    )
    extraction = prepared.extraction
    fields = {field.name: field.value for field in extraction.fields}
    mismatch = "O XML deve corresponder a esta chave, cliente destinatario e periodo."
    # Structural mismatch is read from the bytes alone, before any lock (P05-10).
    if (
        extraction.family != "nfe"
        or extraction.summary_only
        or extraction.document_key != target.document_key
    ):
        raise ValidationError(mismatch)
    # Disposition: human -> tenant -> visible client -> capability, then the
    # selected fiscal identity and the cycle; only then the target is judged.
    with tenant_context(cycle.tenant_id):
        fresh, client = _admit(actor, cycle)
        selected = (
            FiscalDocument.objects.select_for_update()
            .filter(pk=target.pk, client_id=client.pk)
            .first()
        )
        locked = load_cycle(fresh, cycle.pk, lock=True)
        still = _candidates(locked, chave, selected=target)
        if selected is None or not still.exists():
            raise VersionConflict(STALE_TARGET)
        # Recipient and period are read under the locks, after staleness (P05-18).
        if fields.get("destinatario_id") != client.cnpj or not (
            locked.period_start.isoformat()
            <= fields.get("issue_date", "")
            <= locked.period_end.isoformat()
        ):
            raise ValidationError(mismatch)
        receipt = f"staff-import:{prepared.intake.pk}"
        imports = FiscalRevision.objects.filter(
            document=selected, source_namespace=NAMESPACE
        )
        # A receipt names one revision linked to this exact original (R4).
        matches = list(imports.filter(receipt_ref=receipt)[:2])
        if matches:
            if (
                len(matches) > 1
                or not RevisionArtifact.objects.filter(
                    revision=matches[0], document=prepared.original, role="xml_original"
                ).exists()
            ):
                raise VersionConflict(HISTORY_CONFLICT)
            (replay,) = matches
            if compatible_replay(prepared, replay, client):
                # A compatible exact retry is read-only: never reclassified (R5).
                return Outcome.ACCEPTED
            version = replay.provider_version
        else:
            version = _successor(imports)
        offer = replace(prepared.context, provider_version=version)
        return replace(prepared, context=offer).register(receipt).outcome


def _page(  # noqa: PLR0913 - the refusal's status and its re-admission
    request: AuthenticatedRequest,
    cycle: ServiceCycle,
    chave: str,
    form: ReceivedXmlForm,
    choose_environment: bool,
    *,
    status: HTTPStatus | None = None,
    after_scan: bool = False,
    notice: str = "",
) -> HttpResponse:
    with tenant_context(cycle.tenant_id):
        if after_scan:
            # Disclosure is a third decision: a caller who lost access sees no key,
            # choice or client detail.
            fresh, _ = _admit(request.user, cycle)
            load_cycle(fresh, cycle.pk)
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
                "notice": notice,
            },
            status=status
            or (HTTPStatus.UNPROCESSABLE_CONTENT if form.errors else HTTPStatus.OK),
        )


def _complete(  # noqa: PLR0913 - the admitted request and its staged choice
    request: AuthenticatedRequest,
    *,
    cycle: ServiceCycle,
    chave: str,
    form: ReceivedXmlForm,
    choose: bool,
    target: FiscalDocument,
    payload: bytes,
) -> HttpResponse:
    """Run the import after the request transaction and say what it concluded."""
    try:
        outcome = _import_xml(request.user, cycle, chave, target, payload)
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
    if outcome is Outcome.ACCEPTED:
        return redirect("cycle-detail", pk=cycle.pk)
    # HELD, UNCHANGED or CONFLICT: committed as the writer decided, reported so.
    status, message = DISPOSED[outcome]
    return _page(
        request,
        cycle,
        chave,
        form,
        choose,
        status=status,
        after_scan=True,
        notice=message,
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
    choose = not single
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
    if request.method != "POST":
        return _page(request, cycle, chave, form, choose)
    if (
        len(request.POST.getlist("environment")) > 1
        or len(request.FILES.getlist("xml")) > 1
    ):
        # A repeated choice or a second file is refused before anything is staged.
        form.add_error(None, REPEATED)
        return _page(request, cycle, chave, form, choose)
    if not form.is_valid():
        return _page(request, cycle, chave, form, choose)
    # A valid choice names a candidate; the tpAmb proof is the writer's guard.
    selected = form.cleaned_data["environment"]
    target = candidates[selected] if selected else next(iter(candidates.values()))
    upload = cast("UploadedFile", form.cleaned_data["xml"])
    payload = upload.read(MAX_BYTES + 1)
    if credential_file(upload.name or "", payload):
        # Certificate and key files never reach storage (ruling R3).
        form.add_error(None, CREDENTIAL)
        return _page(request, cycle, chave, form, choose)

    return PostCommitResponse(
        partial(
            _complete,
            request,
            cycle=cycle,
            chave=chave,
            form=form,
            choose=choose,
            target=target,
            payload=payload,
        )
    )
