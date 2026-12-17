"""Quarantine, scan, extract and register originals without client submissions.

Vault and scanner I/O precede the register transaction. The client row lock
serializes identity creation and head movement. Stale snapshots stay immutable.
"""

import hashlib
import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation
from enum import StrEnum
from typing import Final
from uuid import UUID
from xml.etree.ElementTree import Element, SubElement, tostring

from django.core.exceptions import PermissionDenied, ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.http import Http404
from django.utils import timezone

from apps.accounts.models import User
from apps.audit.services import ObjectRef, record_event
from apps.authz.objects import load_visible_client
from apps.authz.services import can
from apps.clients.models import ClientCompany
from apps.core.flags import tenant_has
from apps.core.retention import RetentionClass
from apps.core.tasks import assert_no_transaction
from apps.core.tenancy import tenant_context
from apps.cycles.evidence import (
    CLEAN_STATES,
    DocumentIntake,
    ExtractedField,
    FieldOrigin,
    IntakeState,
)
from apps.cycles.extraction.v2 import (
    EXTRACTOR_VERSION,
    MAX_BYTES,
    NFE,
    FiscalExtraction,
    extract,
)
from apps.cycles.intake import UploadRejected, staff_upload, vault_upload
from apps.cycles.parsing import UnsafeDocument
from apps.cycles.retention_records import ContentPurgeClaim
from apps.cycles.scanning import scan_intake, scanner_from_settings
from apps.integrations.authority import Problem, raise_problem
from apps.integrations.models import ClientProviderLink, ProviderEnvironment
from apps.obligations.fiscal_changes import MaterialCut, record_change, snapshot
from apps.obligations.fiscal_dates import authorization_day
from apps.obligations.models import (
    AcquisitionOrigin,
    Document,
    FiscalAuthorizationHold,
    FiscalDocument,
    FiscalEffectiveChange,
    FiscalHoldMember,
    FiscalRevision,
    RevisionArtifact,
)
from apps.obligations.system_ingest import ingest_system_document
from apps.tenants.models import Membership, Tenant

__all__ = [
    "FiscalSource",
    "OriginalNotClean",
    "Outcome",
    "PreparedFiscalDocument",
    "Registration",
    "compatible_replay",
    "ingest_fiscal_document",
    "prepare_fiscal_document",
    "scanner_from_settings",
]

ROLE_COUNTERPART: Final = {
    "destinatario": "emitente",
    "emitente": "destinatario",
    "tomador": "prestador",
    "prestador": "tomador",
}
TERMINAL_STATES: Final = ("cancelada", "substituida")
# Indexes each exact original admitted to a review case (ruling R4).
RETAINED: Final = "fiscal.authorization_evidence_retained"
REFERENCE_MAX: Final = 64
KEY_MAX: Final = 128
MUNICIPALITY_CODE_LENGTH: Final = 7
MONEY_MAX: Final = Decimal(10**12)
CENT: Final = Decimal("0.01")
BINDING_ERROR: Final = "Resumo sem vinculo de captura valido para este cliente."
UNAVAILABLE: Final = "Original retido indisponivel."
# Domain observers run in the existing client-fenced registration transaction.
# They may update owned work from the new head, but perform no external I/O.
HEAD_OBSERVERS: dict[str, Callable[[FiscalDocument], None]] = {}


@dataclass(frozen=True, slots=True)
class FiscalSource:
    """Trusted routing and source identity, separate from untrusted XML fields."""

    tenant_id: UUID
    client_id: UUID
    source: str
    provider: str
    provider_version: str
    environment: str
    client_role: str
    source_namespace: str
    receipt_ref: str
    actor: User | None
    capture_binding_id: UUID | None
    fiscal_state: str | None = None
    replacement_key: str = ""
    source_effective_at: datetime | None = None


class OriginalNotClean(Exception):  # noqa: N818 - domain vocabulary
    """The scan did not clear the original; `intake` is the exact one staged."""

    def __init__(self, intake: DocumentIntake) -> None:
        """Keep the exact intake, so a refusal reports its own verdict."""
        super().__init__(intake.state)
        self.intake = intake


class Outcome(StrEnum):
    """What a registration did with the offered original."""

    ACCEPTED = "accepted"  # an original of its revision (new or replayed)
    HELD = "held"  # retained privately for review of its verified day
    UNCHANGED = "unchanged"  # a stored day stands, or a resolved replay; nothing new
    CONFLICT = "conflict"  # a consistency incident; nothing linked


@dataclass(frozen=True, slots=True)
class Registration:
    """The fiscal identity and what happened to the offered original."""

    document: FiscalDocument
    outcome: Outcome
    before: MaterialCut | None = None
    reporting: UUID | None = None

    def finish_entry(self) -> None:
        """Record the completed entry before leaving its transaction."""
        if self.before is None:
            message = "Registration lacks its locked material cut."
            raise RuntimeError(message)
        record_change(self.document, self.before, self.reporting)


@dataclass(frozen=True, slots=True)
class PreparedFiscalDocument:
    """Scanned original and extraction; registration is a database-only phase."""

    context: FiscalSource
    original: Document
    intake: DocumentIntake
    extraction: FiscalExtraction

    def register(self, receipt_ref: str) -> Registration:
        """Register these prepared bytes inside the caller's page transaction."""
        result = self.register_entry(receipt_ref)
        result.finish_entry()
        return result

    def register_entry(self, receipt_ref: str) -> Registration:
        """For a capture entry, finish only after its acquisitions and corrections."""
        return _register(
            replace(self.context, receipt_ref=receipt_ref),
            self.original,
            self.intake,
            self.extraction,
        )


def _money(raw: str) -> Decimal:
    value = Decimal(raw)
    if (
        not value.is_finite()
        or value < 0
        or value >= MONEY_MAX
        or value != value.quantize(CENT)
    ):
        raise ValueError(raw)
    return value


def _projection(extraction: FiscalExtraction) -> dict[str, object]:
    values = {field.name: field.value for field in extraction.fields}
    projection: dict[str, object] = {}
    try:
        for name in ("total", "iss_stated"):
            projection[name] = _money(values[name]) if name in values else None
        for name in ("issue_date", "competence"):
            projection[name] = (
                date.fromisoformat(values[name]) if name in values else None
            )
    except (InvalidOperation, ValueError) as error:
        message = "Valor ou data fiscal invalida."
        raise ValidationError(message) from error
    municipality = values.get("municipality_incidence", "")
    if municipality and (
        len(municipality) != MUNICIPALITY_CODE_LENGTH
        or not municipality.isascii()
        or not municipality.isdecimal()
    ):
        message = "Municipio de incidencia invalido."
        raise ValidationError(message)
    projection["municipality_incidence"] = municipality
    retained = values.get("iss_withheld_flag", "")
    withheld = {"1": False, "2": True, "3": True}.get(retained)
    projection["iss_withheld_flag"] = withheld
    projection["iss_withheld_amount"] = (
        projection["iss_stated"] if withheld is True else None
    )
    return projection


def _authorize(context: FiscalSource) -> tuple[Tenant, ClientCompany]:
    # PLATFORM_QUERY_OK: trusted ingestion names one exact tenant.
    tenant = Tenant.objects.get(pk=context.tenant_id)
    client = ClientCompany.objects.select_for_update().get(pk=context.client_id)
    if not tenant_has(context.tenant_id, "document_capture"):
        raise PermissionDenied
    if context.actor is not None and context.source == "importacao_equipe":
        load_visible_client(context.actor, client.pk, tenant_id=tenant.pk)
        if not can(context.actor, "cycles.operate", tenant_id=tenant.pk):
            raise PermissionDenied
    if (
        context.source == "upload_cliente"
        # PLATFORM_QUERY_OK: verify the one portal human's membership for this client.
        and not Membership.objects.filter(
            tenant_id=tenant.pk, client=client, user=context.actor, is_active=True
        ).exists()
    ):
        raise PermissionDenied
    return tenant, client


def _binding(context: FiscalSource, client: ClientCompany) -> dict[str, str]:
    if context.capture_binding_id is None:
        raise ValidationError(BINDING_ERROR)
    link = (
        ClientProviderLink.objects.select_for_update()
        .select_related("connection")
        .filter(
            pk=context.capture_binding_id,
            client=client,
            connection__provider=context.provider,
            connection__environment=context.environment,
            connection__status="ativa",
            status="ativa",
            disablement_state="ativa",
            credential_state__in=("ativa", "vencendo"),
        )
        .first()
    )
    if (
        context.source != "captura"
        or context.provider != "focus"
        or link is None
        or (link.certificate_cnpj and link.certificate_cnpj != client.cnpj)
    ):
        raise ValidationError(BINDING_ERROR)
    return {
        "role_basis": "capture_binding",
        "link_id": str(link.pk),
        "provider_company_ref": link.provider_company_ref,
        "client_cnpj": client.cnpj,
    }


def _payload(
    context: FiscalSource,
    payload: bytes | None,
    summary: Mapping[str, str] | None,
) -> bytes:
    invalid = (
        context.source not in ("captura", "importacao_equipe", "upload_cliente")
        or context.environment not in ProviderEnvironment.values
        or context.client_role not in ROLE_COUNTERPART
        or not context.provider_version.isascii()
        or not context.provider_version.isdecimal()
        or len(context.provider_version) > REFERENCE_MAX
        or not context.source_namespace
        or len(context.source_namespace) > REFERENCE_MAX
        or (
            context.source == "captura"
            and (context.actor is not None or not context.receipt_ref)
        )
        or (context.source != "captura" and context.actor is None)
        or (
            context.fiscal_state is not None
            and context.fiscal_state
            not in (
                "autorizada",
                "cancelada",
                "substituida",
                "denegada",
                "desconhecida",
            )
        )
        or len(context.replacement_key) > KEY_MAX
        or (context.replacement_key and context.fiscal_state != "substituida")
        or (
            context.source_effective_at is not None
            and timezone.is_naive(context.source_effective_at)
        )
        or (
            context.source != "captura"
            and (
                context.fiscal_state is not None
                or context.replacement_key
                or context.source_effective_at is not None
            )
        )
        or (payload is None) == (summary is None)
    )
    if invalid:
        message = "Contexto fiscal invalido."
        raise ValidationError(message)
    if summary is not None:
        if context.source != "captura" or context.capture_binding_id is None:
            raise ValidationError(BINDING_ERROR)
        root = Element(f"{NFE}resNFe")
        for name in ("chNFe", "CNPJ", "CPF", "xNome", "dhEmi", "vNF", "cSitNFe"):
            if name in summary:
                SubElement(root, f"{NFE}{name}").text = summary[name]
        payload = tostring(root, encoding="utf-8", xml_declaration=True)
    if payload is None:
        message = "Documento fiscal ausente."
        raise ValidationError(message)
    if len(payload) > MAX_BYTES:
        code = "too_large"
        raise UnsafeDocument(code)
    return payload


def _original(
    context: FiscalSource, payload: bytes, admit: Callable[[], object] | None
) -> Document:
    with tenant_context(context.tenant_id):
        if admit is None:
            tenant, client = _authorize(context)
        else:
            # The caller's admission decides inside the stager's saving transaction
            # (ruling R2); these reads only name the scope it will lock.
            # PLATFORM_QUERY_OK: trusted ingestion names one exact tenant.
            tenant = Tenant.objects.get(pk=context.tenant_id)
            named = ClientCompany.objects.filter(pk=context.client_id).first()
            if named is None:
                raise Http404
            client = named
    if context.source == "captura":
        return ingest_system_document(
            tenant_id=tenant.pk,
            client_id=client.pk,
            origin=AcquisitionOrigin.PROVIDER_CAPTURE,
            receipt_ref=context.receipt_ref,
            payload=payload,
            filename="documento-fiscal.xml",
            content_type="application/xml",
            retention_class=RetentionClass.FISCAL_EVIDENCE,
        )
    if context.actor is None:
        raise PermissionDenied
    with tenant_context(tenant.pk):
        upload = SimpleUploadedFile("documento-fiscal.xml", payload)
        try:
            document, _ = (
                staff_upload(
                    context.actor, upload, tenant=tenant, client=client, admit=admit
                )
                if context.source == "importacao_equipe"
                else vault_upload(context.actor, upload, tenant=tenant, client=client)
            )
        except UploadRejected as error:
            # Commit the refused original/intake before reporting the refusal, as
            # system_ingest does. Never orphan its held quarantine bytes.
            refusal = error
        else:
            return document
    raise refusal


def _classify(
    original: Document, intake: DocumentIntake, extraction: FiscalExtraction, role: str
) -> None:
    if not ExtractedField.objects.filter(
        document=original, extractor_version=EXTRACTOR_VERSION
    ).exists():
        ExtractedField.objects.bulk_create(
            [
                ExtractedField(
                    tenant_id=original.tenant_id,
                    client_id=original.client_id,
                    document=original,
                    name=field.name,
                    value=field.value,
                    origin=field.origin,
                    source_span=field.source_span,
                    extractor_version=EXTRACTOR_VERSION,
                )
                for field in extraction.fields
            ]
        )
        if extraction.note:
            ExtractedField.objects.create(
                tenant_id=original.tenant_id,
                client_id=original.client_id,
                document=original,
                name="layout_note",
                value=extraction.note,
                origin=FieldOrigin.XML,
                extractor_version=EXTRACTOR_VERSION,
            )
    state = IntakeState.DIVERGENT if role == "divergent" else IntakeState.CLASSIFIED
    reason = "documento_fiscal_divergente" if role == "divergent" else extraction.note
    intake = DocumentIntake.objects.select_for_update().get(pk=intake.pk)
    if intake.state == IntakeState.LINKED and state == IntakeState.CLASSIFIED:
        # A clean original a reviewer accepted stays `vinculado` (ruling R6).
        return
    if intake.state != state or intake.reason != reason:
        intake.state, intake.reason = state, reason
        intake.version += 1
        intake.save(update_fields=["state", "reason", "version"])


def _incident(
    fiscal: FiscalDocument, client: ClientCompany, original: Document
) -> None:
    fiscal.fiscal_state = "incerta"
    fiscal.version += 1
    fiscal.save(update_fields=["fiscal_state", "version"])
    raise_problem(
        client,
        Problem("incidente_consistencia_fiscal", fiscal.pk, timezone.localdate()),
    )
    record_event(
        action="fiscal.consistency_incident",
        tenant_id=client.tenant_id,
        obj=ObjectRef("FiscalDocument", str(fiscal.pk)),
        metadata={"original_document_id": str(original.pk)},
    )


def _provenance(
    context: FiscalSource, client: ClientCompany, extraction: FiscalExtraction
) -> dict[str, str]:
    """Bind trusted source evidence separately from canonical semantic bytes."""
    provenance = (
        _binding(context, client) if extraction.summary_only else {"role_basis": "xml"}
    )
    # Gap 2: the validated server-side producer; a provider only for provider capture.
    provenance["source"] = context.source
    if context.source == "captura":
        provenance["provider"] = context.provider
    if context.fiscal_state is not None:
        provenance["status_basis"] = "provider_snapshot"
    if extraction.authorized_on is not None and environment_matches(
        context.environment, extraction.environment
    ):
        provenance["authorized_on"] = extraction.authorized_on.isoformat()
    return provenance


def environment_matches(routing: str, issued: str) -> bool:
    """Whether an invoice's own tpAmb fits the routing context it arrives through.

    `fake` carries no SEFAZ environment and skips the check; a real target needs
    the same environment; `trial` and anything unknown fail closed.
    """
    if routing == "fake":
        return True
    return routing in {"producao", "homologacao"} and issued == routing


def _require_environment(context: FiscalSource, extraction: FiscalExtraction) -> None:
    """Refuse a full invoice that does not prove a real target's environment."""
    if (
        extraction.family == "nfe"
        and not extraction.summary_only
        and context.environment != "fake"
        and not environment_matches(context.environment, extraction.environment)
    ):
        code = "environment_mismatch"
        raise UnsafeDocument(code)


def _purge_bound(original: Document) -> bool:
    """Tell whether the bytes are purged or claimed for purge, even unfinished."""
    return (
        Document.objects.filter(pk=original.pk, purged_at__isnull=False).exists()
        or ContentPurgeClaim.objects.filter(
            client_id=original.client_id,
            content_kind="document",
            content_id=original.pk,
        ).exists()
    )


def _require_available(
    context: FiscalSource, original: Document, intake: DocumentIntake
) -> None:
    """Accept only the exact original still retained clean (ruling R6).

    Called under the client fence before classification or any fiscal write: the
    scoped row with the staged bytes and the source's visibility, its own bound
    intake with a clean verdict (a missing intake is unavailable), and no purge.
    """
    current = (
        DocumentIntake.objects.select_for_update()
        .filter(pk=intake.pk, document_id=original.pk)
        .first()
    )
    retained = Document.objects.filter(
        pk=original.pk,
        sha256=original.sha256,
        portal_visible=context.source == "upload_cliente",
    ).exists()
    if (
        current is None
        or current.state not in CLEAN_STATES
        or not retained
        or _purge_bound(original)
    ):
        raise ValidationError(UNAVAILABLE, code="retained_original_unavailable")


def _hold(
    context: FiscalSource,
    fiscal: FiscalDocument,
    revision: FiscalRevision,
    original: Document,
    offered_on: date,
) -> Registration:
    """Retain an exact original for review of a day its version never recorded.

    Under the client lock (ruling R4): an exact revision/original already disposed
    of is a replay that adds no member or event, live only while its case is open;
    bytes already purged or claimed for purge, even by an unfinished claim, are
    unavailable; one open case per revision holds every original offered for its
    day, and a different pending day is an incident.
    """
    disposed = (
        FiscalHoldMember.objects.filter(hold__revision=revision, document=original)
        .values_list("hold__resolution", flat=True)
        .first()
    )
    if disposed is not None:
        return Registration(fiscal, Outcome.UNCHANGED if disposed else Outcome.HELD)
    if _purge_bound(original):
        raise ValidationError(UNAVAILABLE, code="retained_original_unavailable")
    hold = FiscalAuthorizationHold.objects.filter(
        revision=revision, resolution=""
    ).first()
    if hold is not None and hold.offered_on != offered_on:
        _incident(fiscal, revision.client, original)
        return Registration(fiscal, Outcome.CONFLICT)
    if hold is None:
        hold = FiscalAuthorizationHold.objects.create(
            tenant_id=context.tenant_id,
            client_id=revision.client_id,
            revision=revision,
            offered_on=offered_on,
            held_by=context.actor,
        )
    FiscalHoldMember.objects.create(
        tenant_id=context.tenant_id,
        client_id=revision.client_id,
        hold=hold,
        document=original,
    )
    record_event(
        action=RETAINED,
        tenant_id=context.tenant_id,
        actor=context.actor,
        obj=ObjectRef("FiscalAuthorizationHold", str(hold.pk)),
        metadata={
            "revision_id": str(revision.pk),
            "original_document_id": str(original.pk),
            "offered_on": offered_on.isoformat(),
        },
    )
    return Registration(fiscal, Outcome.HELD)


def _settle(
    context: FiscalSource,
    fiscal: FiscalDocument,
    revision: FiscalRevision | None,
    original: Document,
    provenance: dict[str, str],
) -> Registration | None:
    """Decide the offered authorization day against its source version (ruling R3).

    One decoder reads both sides once the semantic digests agree. Unusable evidence
    never creates a fresh verified revision or hold; at an established version it
    is a CONFLICT, as are two different days. A day offered where none was recorded
    is held for review; a stored day stands UNCHANGED against an offer without one.
    None continues normally: no revision yet, or compatible evidence (no day on
    either side, or the same day).
    """
    offered = authorization_day(provenance)
    if revision is None:
        if offered.usable:
            return None
        message = "Dia de autorizacao inutilizavel."
        raise ValidationError(message, code="unusable_authorization_day")
    stored = authorization_day(revision.provenance)
    if stored.usable and offered.usable:
        if offered.day == stored.day:
            return None
        if offered.day is None:
            return Registration(fiscal, Outcome.UNCHANGED)
        if stored.day is None:
            return _hold(context, fiscal, revision, original, offered.day)
    _incident(fiscal, revision.client, original)
    return Registration(fiscal, Outcome.CONFLICT)


def _digest(context: FiscalSource, extraction: FiscalExtraction) -> str:
    """Hash these facts into the immutable semantic digest (never the day)."""
    values = {field.name: field.value for field in extraction.fields}
    state = (
        context.fiscal_state
        if context.fiscal_state is not None
        else extraction.fiscal_state
    )
    semantics: dict[str, object] = {
        "family": extraction.family,
        "key": extraction.document_key,
        "state": state,
        "fields": values,
        "summary_only": extraction.summary_only,
        "note": extraction.note,
    }
    if context.replacement_key or context.source_effective_at is not None:
        semantics.update(
            replacement_key=context.replacement_key,
            source_effective_at=(
                context.source_effective_at.astimezone(UTC).isoformat()
                if context.source_effective_at is not None
                else None
            ),
        )
    return hashlib.sha256(
        json.dumps(
            semantics,
            sort_keys=True,
            separators=(",", ":"),
        ).encode()
    ).hexdigest()


def compatible_replay(
    prepared: PreparedFiscalDocument,
    revision: FiscalRevision,
    client: ClientCompany,
) -> bool:
    """Whether registering `prepared` again at `revision` would change nothing (R5).

    Decided under the caller's client fence with registration's own predicate: the
    exact original is still available, the semantic digest is the stored one, and
    the offered and stored authorization-day evidence name the same usable day.
    """
    _require_available(prepared.context, prepared.original, prepared.intake)
    if revision.semantic_digest != _digest(prepared.context, prepared.extraction):
        return False
    offered = authorization_day(
        _provenance(prepared.context, client, prepared.extraction)
    )
    stored = authorization_day(revision.provenance)
    return offered.usable and stored.usable and offered.day == stored.day


def _reports_on_staff_head(fiscal: FiscalDocument, revision: FiscalRevision) -> bool:
    """Match a separate provider snapshot to the retained confirmed staff XML."""
    head = fiscal.current_revision
    return (
        head is not None
        and head.source_namespace != revision.source_namespace
        and fiscal.current_origin == "importacao_equipe"
        and not fiscal.summary_only
        and fiscal.role_verification == "confirmed"
        and head.fiscal_state == "autorizada"
        and revision.provenance.get("source") == "captura"
        and revision.provenance.get("status_basis") == "provider_snapshot"
    )


def _terminal_fence(fiscal: FiscalDocument) -> str | None:
    """Resolve the governing state independently of the incoming report."""
    head = fiscal.current_revision
    if head is None:
        return None
    if head.fiscal_state in TERMINAL_STATES:
        return head.fiscal_state
    effective = fiscal.fiscal_state
    if effective != head.fiscal_state and effective in (*TERMINAL_STATES, "denegada"):
        return effective
    if effective != "incerta":
        return None

    # Incidents and artifacts do not release a terminal report. A head move does.
    change = (
        FiscalEffectiveChange.objects.filter(
            tenant_id=fiscal.tenant_id,
            client_id=fiscal.client_id,
            document=fiscal,
            cause__in=("head", "terminal"),
        )
        .select_related("revision")
        .order_by("-sequence")
        .first()
    )
    if (
        change is not None
        and change.cause == "terminal"
        and change.revision is not None
        and change.revision.fiscal_state in TERMINAL_STATES
        and _reports_on_staff_head(fiscal, change.revision)
    ):
        return change.revision.fiscal_state
    return None


def _apply_terminal_report(fiscal: FiscalDocument, revision: FiscalRevision) -> bool:
    """Apply a separate provider report without replacing confirmed staff XML."""
    state = revision.fiscal_state
    if not (
        _reports_on_staff_head(fiscal, revision)
        and state in (*TERMINAL_STATES, "denegada")
        and fiscal.fiscal_state in ("autorizada", state)
    ):
        return False
    if fiscal.fiscal_state != state:
        fiscal.fiscal_state = state
        fiscal.version += 1
        fiscal.save(update_fields=["fiscal_state", "version"])
    return True


def _register(
    context: FiscalSource,
    original: Document,
    intake: DocumentIntake,
    extraction: FiscalExtraction,
) -> Registration:
    projection = _projection(extraction)
    values = {field.name: field.value for field in extraction.fields}
    state = (
        context.fiscal_state
        if context.fiscal_state is not None
        else extraction.fiscal_state
    )
    digest = _digest(context, extraction)
    _, client = _authorize(context)
    _require_available(context, original, intake)
    _require_environment(context, extraction)
    provenance = _provenance(context, client, extraction)
    fiscal, _ = FiscalDocument.objects.get_or_create(
        client=client,
        environment=context.environment,
        family=extraction.family,
        key_namespace=extraction.key_namespace,
        document_key=extraction.document_key,
        defaults={
            "tenant_id": context.tenant_id,
            "client_role": context.client_role,
            "source": context.source,
            "provider": context.provider,
        },
    )
    fiscal = (
        FiscalDocument.objects.select_for_update(of=("self",))
        .select_related("current_revision")
        .get(pk=fiscal.pk)
    )
    before = snapshot(fiscal)
    role = (
        "unconfirmed"
        if extraction.summary_only or extraction.note
        else (
            "confirmed"
            if values.get(f"{context.client_role}_id") == client.cnpj
            else "divergent"
        )
    )
    _classify(original, intake, extraction, role)
    divergent = False
    if role == "divergent":
        divergent = True
        raise_problem(
            client,
            Problem("documento_fiscal_divergente", fiscal.pk, timezone.localdate()),
        )
    revision = FiscalRevision.objects.filter(
        document=fiscal,
        source_namespace=context.source_namespace,
        provider_version=context.provider_version,
    ).first()
    if revision is not None and revision.semantic_digest != digest:
        _incident(fiscal, client, original)
        return Registration(fiscal, Outcome.CONFLICT, before)
    settled = _settle(context, fiscal, revision, original, provenance)
    replayed = revision is not None
    if settled is not None:
        return replace(settled, before=before)
    if revision is None:
        revision = FiscalRevision.objects.create(
            tenant_id=context.tenant_id,
            client=client,
            document=fiscal,
            source_namespace=context.source_namespace,
            provider_version=context.provider_version,
            semantic_digest=digest,
            fiscal_state=state,
            source_effective_at=context.source_effective_at,
            replacement_key=context.replacement_key,
            receipt_ref=context.receipt_ref,
            provenance=provenance,
        )
        record_event(
            action="fiscal.revision_registered",
            tenant_id=context.tenant_id,
            actor=context.actor,
            obj=ObjectRef("FiscalRevision", str(revision.pk)),
            metadata={"document_id": str(fiscal.pk), "role_verification": role},
        )
    RevisionArtifact.objects.get_or_create(
        client=client,
        revision=revision,
        document=original,
        role="resumo" if extraction.summary_only else "xml_original",
        defaults={"tenant_id": context.tenant_id},
    )
    newest_source_version = max(
        int(value)
        for value in FiscalRevision.objects.filter(
            document=fiscal, source_namespace=context.source_namespace
        ).values_list("provider_version", flat=True)
    )
    accepted = Registration(fiscal, Outcome.ACCEPTED, before, revision.pk)
    # Replays can add retained bytes but never move the head or reapply a state.
    if replayed or int(context.provider_version) < newest_source_version:
        return accepted
    fence = _terminal_fence(fiscal)
    if fence is not None and state != fence:
        _incident(fiscal, client, original)
        # Linked to its own revision above; only the head move is refused.
        return accepted
    if not divergent and _apply_terminal_report(fiscal, revision):
        return accepted
    counterpart = ROLE_COUNTERPART[context.client_role]
    for name, value in projection.items():
        setattr(fiscal, name, value)
    fiscal.counterpart_id = values.get(f"{counterpart}_id", "")
    fiscal.counterpart_name = values.get(f"{counterpart}_name", "")
    fiscal.current_revision = revision
    fiscal.fiscal_state = state
    fiscal.role_verification = role
    fiscal.summary_only = extraction.summary_only
    fiscal.version += 1
    fiscal.save()
    record_event(
        action="fiscal.head_changed",
        tenant_id=context.tenant_id,
        actor=context.actor,
        obj=ObjectRef("FiscalRevision", str(revision.pk)),
        metadata={"document_id": str(fiscal.pk), "role_verification": role},
    )
    for observer in HEAD_OBSERVERS.values():
        observer(fiscal)
    return accepted


def prepare_fiscal_document(
    context: FiscalSource,
    *,
    payload_bytes: bytes | None,
    summary: Mapping[str, str] | None,
    admit: Callable[[], object] | None = None,
) -> PreparedFiscalDocument:
    """Quarantine, scan and extract outside transactions, without registering.

    A staff caller may pass `admit`, its own trusted admission, which then decides
    inside the transaction that saves or reuses the private original (ruling R2).
    Raises `OriginalNotClean` with the exact staged intake when the scan does not
    clear it.
    """
    assert_no_transaction()
    payload = _payload(context, payload_bytes, summary)
    if admit is None:
        with tenant_context(context.tenant_id):
            _, client = _authorize(context)
            if summary is not None:
                _binding(context, client)
    original = _original(context, payload, admit)
    with tenant_context(context.tenant_id):
        intake = DocumentIntake.objects.get(document=original)
    if intake.state not in CLEAN_STATES:
        scan_intake(
            context.tenant_id,
            intake.pk,
            scanner=scanner_from_settings(),
            now=timezone.now(),
        )
        with tenant_context(context.tenant_id):
            intake = DocumentIntake.objects.get(pk=intake.pk)
    if intake.state not in CLEAN_STATES:
        raise OriginalNotClean(intake)
    extraction = extract(intake, payload)
    if not extraction.document_key or len(extraction.document_key) > KEY_MAX:
        code = "missing_fiscal_key"
        raise UnsafeDocument(code)
    return PreparedFiscalDocument(context, original, intake, extraction)


def ingest_fiscal_document(  # noqa: PLR0913 - the plan's keyword-only server contract
    *,
    tenant_id: UUID,
    client_id: UUID,
    source: str,
    provider: str,
    provider_version: str,
    payload_bytes: bytes | None,
    summary: Mapping[str, str] | None,
    actor: User | None,
    environment: str,
    client_role: str,
    source_namespace: str,
    receipt_ref: str,
    capture_binding_id: UUID | None = None,
    fiscal_state: str | None = None,
    replacement_key: str = "",
    source_effective_at: datetime | None = None,
) -> Registration | None:
    """Return the registration, or None while the scan cannot clear the original."""
    assert_no_transaction()
    context = FiscalSource(
        tenant_id,
        client_id,
        source,
        provider,
        provider_version,
        environment,
        client_role,
        source_namespace,
        receipt_ref,
        actor,
        capture_binding_id,
        fiscal_state,
        replacement_key,
        source_effective_at,
    )
    try:
        prepared = prepare_fiscal_document(
            context, payload_bytes=payload_bytes, summary=summary
        )
    except OriginalNotClean:
        return None
    with tenant_context(tenant_id):
        return prepared.register(receipt_ref)
