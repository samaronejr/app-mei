"""AXRM-020 acceptance through the real vault, scanner and PostgreSQL policies."""

from collections.abc import Callable
from datetime import UTC, datetime
from importlib import import_module
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import patch
from uuid import uuid4

import pytest
from django.apps import apps
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.files.storage import default_storage
from django.db import DatabaseError, connection, transaction
from django.db.migrations.exceptions import IrreversibleError
from pytest_django.fixtures import SettingsWrapper

from apps.audit.models import Event
from apps.core.tenancy import tenant_context
from apps.cycles.evidence import (
    DocumentIntake,
    EvidenceLink,
    ExtractedField,
    IntakeState,
)
from apps.cycles.records import Exception as CycleException
from apps.cycles.scanning import FakeScanner
from apps.integrations.models import ClientProviderLink, ProviderConnection
from apps.obligations.fiscal_ingest import ingest_fiscal_document
from apps.obligations.models import (
    Document,
    FiscalDocument,
    FiscalRevision,
    RevisionArtifact,
)
from apps.tenants.models import Tenant
from tests.obligations.fiscal_fixtures import (
    CLIENT,
    COUNTERPART,
    KEY,
    dated,
    nfe,
    nfse,
    summary,
)
from tests.obligations.ingest_fixtures import ingest_setup, portal_cursor
from tests.portal.request_fixtures import PortalSetup

if TYPE_CHECKING:
    from apps.accounts.models import User
    from apps.obligations.fiscal_ingest import PreparedFiscalDocument
    from apps.obligations.models import FiscalAuthorizationHold

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture
def setup(settings: SettingsWrapper, tmp_path: Path) -> PortalSetup:
    result = ingest_setup(settings, tmp_path)
    result.graph.tenant.features = ["cycles_r1", "scan_required", "document_capture"]
    result.graph.tenant.save(update_fields=["features"])
    settings.CLAMAV_ENABLED = True
    return result


@pytest.fixture
def binding(setup: PortalSetup) -> ClientProviderLink:
    with tenant_context(setup.graph.tenant.pk):
        deployment_ref = "axrm020/fake"
        connection = ProviderConnection.objects.create(
            tenant=setup.graph.tenant,
            provider="focus",
            environment="fake",
            secret_ref=deployment_ref,
            status="ativa",
        )
        return ClientProviderLink.objects.create(
            tenant=setup.graph.tenant,
            client=setup.graph.client,
            connection=connection,
            provider_company_ref="700020",
            certificate_cnpj=CLIENT,
            status="ativa",
            credential_state="ativa",
        )


def ingest(setup: PortalSetup, **options: object) -> object:
    version = cast("int", options.get("version", 12))
    source = cast("str", options.get("source", "captura"))
    binding = cast("ClientProviderLink | None", options.get("binding"))
    scanner = cast("FakeScanner", options.get("scanner", FakeScanner()))
    with patch(
        "apps.obligations.fiscal_ingest.scanner_from_settings",
        return_value=scanner,
    ):
        return ingest_fiscal_document(
            tenant_id=setup.graph.tenant.pk,
            client_id=setup.graph.client.pk,
            source=source,
            provider=cast("str", options.get("provider", "focus")),
            provider_version=str(version),
            source_namespace=cast(
                "str", options.get("source_namespace", "focus:nfe_recebidas")
            ),
            environment=cast("str", options.get("environment", "fake")),
            client_role=cast("str", options.get("client_role", "destinatario")),
            receipt_ref=f"fake-call-{version}",
            payload_bytes=cast("bytes | None", options.get("payload")),
            summary=cast("dict[str, str] | None", options.get("head_summary")),
            actor=cast(
                "User | None",
                options.get(
                    "actor",
                    setup.portal_user
                    if source == "upload_cliente"
                    else setup.graph.actor
                    if source == "importacao_equipe"
                    else None,
                ),
            ),
            capture_binding_id=binding.pk if binding else None,
            fiscal_state=cast("str | None", options.get("fiscal_state")),
            replacement_key=cast("str", options.get("replacement_key", "")),
            source_effective_at=cast(
                "datetime | None", options.get("source_effective_at")
            ),
        )


def _identity(result: object) -> FiscalDocument:
    """The registered identity, whether returned bare or inside a registration."""
    return cast("FiscalDocument", getattr(result, "document", result))


def document(setup: PortalSetup) -> FiscalDocument:
    with tenant_context(setup.graph.tenant.pk):
        return FiscalDocument.objects.select_related("current_revision").get()


def revision_of(fiscal: FiscalDocument) -> FiscalRevision:
    revision = fiscal.current_revision
    assert revision is not None
    return revision


def test_bound_summary_v10_then_full_v12_has_one_identity_and_confirmed_role(
    setup: PortalSetup, binding: ClientProviderLink
) -> None:
    ingest(setup, version=10, head_summary=summary(), binding=binding)
    provisional = document(setup)
    assert provisional.summary_only
    assert provisional.role_verification == "unconfirmed"
    assert revision_of(provisional).provenance == {
        "role_basis": "capture_binding",
        "link_id": str(binding.pk),
        "provider_company_ref": "700020",
        "client_cnpj": CLIENT,
        "source": "captura",
        "provider": "focus",
    }
    with tenant_context(setup.graph.tenant.pk):
        assert not CycleException.objects.filter(
            reason_code="documento_fiscal_divergente"
        ).exists()
    ingest(setup, payload=nfe(), binding=binding)
    current = document(setup)
    assert current.pk == provisional.pk
    assert (current.document_key, current.summary_only, current.role_verification) == (
        KEY,
        False,
        "confirmed",
    )
    assert revision_of(current).provider_version == "12"
    assert current.fiscal_state == "autorizada"
    assert current.version == provisional.version + 1
    assert current.environment == "fake"
    assert current.family == "nfe"
    assert current.key_namespace == "sefaz"
    assert current.client_role == "destinatario"
    assert current.counterpart_id == COUNTERPART
    assert current.counterpart_name == "Synthetic issuer"
    assert current.source == "captura"
    assert current.provider == "focus"
    assert str(current.issue_date) == "2026-09-15"
    assert str(current.total) == "1500.25"
    assert revision_of(current).source_namespace == "focus:nfe_recebidas"
    assert revision_of(current).receipt_ref == "fake-call-12"
    assert revision_of(current).provenance == {
        "role_basis": "xml",
        "source": "captura",
        "provider": "focus",
    }
    assert revision_of(current).semantic_digest == (
        "6c0101851118b3dad359b45678a54c5c2a06b3a49c92768d7a5cdb0cabd4940a"
    )
    with tenant_context(setup.graph.tenant.pk):
        assert FiscalRevision.objects.count() == 2
        assert set(RevisionArtifact.objects.values_list("role", flat=True)) == {
            "resumo",
            "xml_original",
        }
        assert set(
            ExtractedField.objects.values_list("extractor_version", flat=True)
        ) == {"2"}
        assert not EvidenceLink.objects.exists()
        for artifact in RevisionArtifact.objects.select_related("document", "revision"):
            raw = artifact.document
            intake = DocumentIntake.objects.get(document=raw)
            assert intake.state == IntakeState.CLASSIFIED
            assert intake.version == 3
            assert raw.uploaded_by_id is None
            assert raw.acquisition_origin == "captura_provedor"
            assert raw.acquisition_receipt_ref == (
                f"fake-call-{artifact.revision.provider_version}"
            )
            assert artifact.role == (
                "resumo"
                if artifact.revision.provider_version == "10"
                else "xml_original"
            )
            assert raw.original_filename == "documento-fiscal.xml"
            assert raw.content_type == "application/xml"
            assert raw.retention_class == "fiscal_evidence"
            assert (raw.portal_visible, raw.client_upload) == (False, False)
            assert default_storage.exists(raw.storage_key)
        assert Event.objects.filter(action="fiscal.head_changed").count() == 2
        assert Event.objects.filter(action="fiscal.revision_registered").count() == 2
        assert not CycleException.objects.filter(
            reason_code="documento_fiscal_divergente"
        ).exists()


def test_v12_then_v11_records_stale_revision_without_regressing_head(
    setup: PortalSetup,
) -> None:
    ingest(setup, payload=nfe(state="101"))
    original = document(setup)
    ingest(setup, version=11, payload=nfe(total="900.00"))
    current = document(setup)
    assert current.current_revision_id == original.current_revision_id
    assert current.fiscal_state == "cancelada"
    with tenant_context(setup.graph.tenant.pk):
        stale = FiscalRevision.objects.get(provider_version="11")
        assert stale.pk != current.current_revision_id
        assert FiscalRevision.objects.count() == 2


def test_same_version_same_semantics_reuses_revision_and_bytes(
    setup: PortalSetup,
) -> None:
    ingest(setup, payload=nfe())
    first = document(setup)
    with tenant_context(setup.graph.tenant.pk):
        intake_version = DocumentIntake.objects.get().version
    ingest(setup, payload=nfe())
    current = document(setup)
    assert current.current_revision_id == first.current_revision_id
    assert current.version == first.version
    with tenant_context(setup.graph.tenant.pk):
        assert FiscalRevision.objects.count() == 1
        assert RevisionArtifact.objects.count() == 1
        assert DocumentIntake.objects.get().version == intake_version
        assert Event.objects.filter(action="fiscal.head_changed").count() == 1
        assert Event.objects.filter(action="fiscal.revision_registered").count() == 1


def test_same_version_different_semantics_opens_consistency_incident(
    setup: PortalSetup,
) -> None:
    ingest(setup, payload=nfe())
    original = document(setup)
    ingest(setup, payload=nfe(total="1200.00"))
    current = document(setup)
    assert current.current_revision_id == original.current_revision_id
    assert current.fiscal_state == "incerta"
    assert current.version == original.version + 1
    with tenant_context(setup.graph.tenant.pk):
        assert CycleException.objects.filter(
            reason_code="incidente_consistencia_fiscal"
        ).exists()
        assert FiscalRevision.objects.count() == 1
        assert Event.objects.filter(action="fiscal.consistency_incident").count() == 1
        event = Event.objects.get(action="fiscal.consistency_incident")
        conflicting = Document.objects.exclude(
            pk__in=RevisionArtifact.objects.values("document_id")
        ).get()
        assert (event.object_type, event.object_id) == (
            "FiscalDocument",
            str(current.pk),
        )
        assert event.metadata == {"original_document_id": str(conflicting.pk)}


def test_newer_snapshot_cannot_erase_established_cancellation(
    setup: PortalSetup,
) -> None:
    ingest(setup, version=10, payload=nfe(state="101"))
    cancelled = document(setup)
    ingest(setup, payload=nfe())
    current = document(setup)
    assert current.current_revision_id == cancelled.current_revision_id
    assert current.fiscal_state == "incerta"
    with tenant_context(setup.graph.tenant.pk):
        assert FiscalRevision.objects.count() == 2


def test_summary_then_wrong_recipient_full_xml_becomes_divergent_with_exception(
    setup: PortalSetup, binding: ClientProviderLink
) -> None:
    ingest(setup, version=10, head_summary=summary(), binding=binding)
    ingest(setup, payload=nfe(recipient=COUNTERPART))
    current = document(setup)
    assert current.role_verification == "divergent"
    with tenant_context(setup.graph.tenant.pk):
        assert CycleException.objects.filter(
            reason_code="documento_fiscal_divergente"
        ).exists()
        assert DocumentIntake.objects.filter(state=IntakeState.DIVERGENT).exists()
        assert (
            DocumentIntake.objects.get(
                document=RevisionArtifact.objects.get(
                    revision_id=current.current_revision_id
                ).document
            ).reason
            == "documento_fiscal_divergente"
        )
        assert not EvidenceLink.objects.exists()


@pytest.mark.parametrize("source", ["captura", "importacao_equipe", "upload_cliente"])
def test_recipientless_summary_without_binding_is_refused(
    setup: PortalSetup, source: str
) -> None:
    with pytest.raises(ValidationError, match="vinculo de captura"):
        ingest(setup, head_summary=summary(), source=source)
    with tenant_context(setup.graph.tenant.pk):
        assert not FiscalDocument.objects.exists()


def test_capture_link_company_cnpj_mismatch_is_refused(
    setup: PortalSetup, binding: ClientProviderLink
) -> None:
    with tenant_context(setup.graph.tenant.pk):
        binding.certificate_cnpj = COUNTERPART
        binding.save(update_fields=["certificate_cnpj"])
    with pytest.raises(ValidationError, match="vinculo de captura"):
        ingest(setup, head_summary=summary(), binding=binding)
    with tenant_context(setup.graph.tenant.pk):
        assert not FiscalDocument.objects.exists()


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("status", "configuracao_pendente"),
        ("status", "revogada"),
        ("credential_state", "divergente"),
        ("credential_state", "vencida"),
        ("disablement_state", "pausada_localmente"),
    ],
)
def test_inactive_disabled_or_divergent_binding_is_refused(
    setup: PortalSetup, binding: ClientProviderLink, field: str, value: str
) -> None:
    with tenant_context(setup.graph.tenant.pk):
        setattr(binding, field, value)
        binding.save(update_fields=[field])
    with pytest.raises(ValidationError, match="vinculo de captura"):
        ingest(setup, head_summary=summary(), binding=binding)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("provider", "serpro"),
        ("environment", "homologacao"),
        ("status", "pausada"),
    ],
)
def test_binding_provider_and_environment_must_match_ingest(
    setup: PortalSetup, binding: ClientProviderLink, field: str, value: str
) -> None:
    with tenant_context(setup.graph.tenant.pk):
        setattr(binding.connection, field, value)
        binding.connection.save(update_fields=[field])
    with pytest.raises(ValidationError, match="vinculo de captura"):
        ingest(setup, head_summary=summary(), binding=binding)


def test_explicit_missing_binding_does_not_fall_back_to_another_active_link(
    setup: PortalSetup, binding: ClientProviderLink
) -> None:
    binding.pk = uuid4()
    with pytest.raises(ValidationError, match="vinculo de captura"):
        ingest(setup, head_summary=summary(), binding=binding)
    with tenant_context(setup.graph.tenant.pk):
        assert not Document.objects.exists()
        assert not FiscalDocument.objects.exists()


def test_expiring_valid_binding_keeps_opaque_company_reference(
    setup: PortalSetup, binding: ClientProviderLink
) -> None:
    with tenant_context(setup.graph.tenant.pk):
        binding.credential_state = "vencendo"
        binding.save(update_fields=["credential_state"])
    ingest(setup, head_summary=summary(), binding=binding)
    assert revision_of(document(setup)).provenance["provider_company_ref"] == "700020"


def test_binding_client_must_match_ingest(
    setup: PortalSetup, binding: ClientProviderLink
) -> None:
    with tenant_context(setup.graph.tenant.pk):
        binding.client = setup.other_client
        binding.save(update_fields=["client"])
    with pytest.raises(ValidationError, match="vinculo de captura"):
        ingest(setup, head_summary=summary(), binding=binding)


def test_unset_certificate_cnpj_does_not_change_opaque_company_reference(
    setup: PortalSetup, binding: ClientProviderLink
) -> None:
    with tenant_context(setup.graph.tenant.pk):
        binding.certificate_cnpj = ""
        binding.save(update_fields=["certificate_cnpj"])
    ingest(setup, head_summary=summary(), binding=binding)
    assert revision_of(document(setup)).provenance["provider_company_ref"] == "700020"


def test_staff_import_is_invisible_to_actual_portal_role(setup: PortalSetup) -> None:
    ingest(setup, payload=nfe(), source="importacao_equipe")
    current = document(setup)
    with tenant_context(setup.graph.tenant.pk):
        raw = RevisionArtifact.objects.select_related("document").get().document
        assert raw.uploaded_by_id == setup.graph.actor.pk
        assert raw.acquisition_origin == "upload_equipe"
        assert not raw.portal_visible
    with portal_cursor(setup) as cursor:
        cursor.execute("SELECT id FROM obligations_document WHERE id = %s", [raw.pk])
        assert cursor.fetchall() == []
        for table in (
            "obligations_fiscaldocument",
            "obligations_fiscalrevision",
            "obligations_revisionartifact",
        ):
            with pytest.raises(DatabaseError), transaction.atomic():
                cursor.execute(f"SELECT id FROM {table}")  # noqa: S608 - fixed allowlist
    assert current.client_id == setup.graph.client.pk


def test_reverse_migration_refuses_while_fiscal_rows_exist(setup: PortalSetup) -> None:
    ingest(setup, payload=nfe())
    module = import_module("apps.obligations.migrations.0029_fiscal_register")
    with transaction.atomic(), connection.cursor() as cursor:
        cursor.execute("SET LOCAL ROLE app_test")
        cursor.execute("SELECT rolbypassrls FROM pg_roles WHERE rolname = current_user")
        assert cursor.fetchone() == (True,)
        with pytest.raises(IrreversibleError, match="forward repair"):
            module.refuse_reverse_with_rows(apps, None)


def test_revisions_and_artifacts_cannot_be_updated_or_deleted(
    setup: PortalSetup,
) -> None:
    ingest(setup, payload=nfe())
    with tenant_context(setup.graph.tenant.pk), connection.cursor() as cursor:
        for table in ("obligations_fiscalrevision", "obligations_revisionartifact"):
            for query in (
                f"UPDATE {table} SET version = version + 1",  # noqa: S608
                f"DELETE FROM {table}",  # noqa: S608
            ):
                with pytest.raises(DatabaseError), transaction.atomic():
                    cursor.execute(query)


@pytest.mark.parametrize(
    "payload",
    [
        b" " * (5 * 1024 * 1024 + 1),
        (
            b'<?xml version="1.0"?><!DOCTYPE a ['
            b'<!ENTITY x SYSTEM "file:///etc/passwd">]><a>&x;</a>'
        ),
        (
            b'<?xml version="1.0"?><!DOCTYPE a ['
            b'<!ENTITY x "ha"><!ENTITY y "&x;&x;&x;">]><a>&y;</a>'
        ),
    ],
)
def test_unsafe_bytes_never_create_fiscal_identity(
    setup: PortalSetup, payload: bytes
) -> None:
    from apps.cycles.parsing import UnsafeDocument  # noqa: PLC0415

    with pytest.raises(UnsafeDocument):
        ingest(setup, payload=payload)
    with tenant_context(setup.graph.tenant.pk):
        assert not FiscalDocument.objects.exists()


@pytest.mark.parametrize(
    "payload",
    [
        b'<!DOCTYPE a [<!ENTITY x SYSTEM "file:///etc/passwd">]><a>&x;</a>',
        b'<!DOCTYPE a [<!ENTITY x "ha"><!ENTITY y "&x;&x;&x;">]><a>&y;</a>',
    ],
)
def test_doctype_without_xml_header_is_refused_by_the_intake_type_guard(
    setup: PortalSetup, payload: bytes
) -> None:
    from apps.cycles.intake import UploadRejected  # noqa: PLC0415

    with pytest.raises(UploadRejected):
        ingest(setup, payload=payload)
    with tenant_context(setup.graph.tenant.pk):
        assert DocumentIntake.objects.get().state == IntakeState.REJECTED_TYPE
        assert not FiscalDocument.objects.exists()


@pytest.mark.parametrize("total", ["NaN", "Infinity", "-1.00", "12.345", "bad"])
def test_invalid_fiscal_amount_never_updates_the_head(
    setup: PortalSetup, total: str
) -> None:
    with pytest.raises(ValidationError):
        ingest(setup, payload=nfe(total=total))
    with tenant_context(setup.graph.tenant.pk):
        assert not FiscalDocument.objects.exists()


def test_unassigned_staff_cannot_import_for_another_client(setup: PortalSetup) -> None:
    from django.http import Http404  # noqa: PLC0415

    with pytest.raises(Http404):
        ingest_fiscal_document(
            tenant_id=setup.graph.tenant.pk,
            client_id=setup.graph.client.pk,
            source="importacao_equipe",
            provider="focus",
            provider_version="1",
            source_namespace="manual",
            environment="fake",
            client_role="destinatario",
            receipt_ref="",
            payload_bytes=nfe(),
            summary=None,
            actor=setup.graph.staff,
        )
    with tenant_context(setup.graph.tenant.pk):
        assert not Document.objects.exists()
        assert not FiscalDocument.objects.exists()


def test_head_cannot_reference_another_identity_of_the_same_client(
    setup: PortalSetup,
) -> None:
    ingest(setup, payload=nfe())
    first = document(setup)
    other_key = "35" + "0" * 42
    ingest(setup, payload=nfe().replace(KEY.encode(), other_key.encode()))
    with tenant_context(setup.graph.tenant.pk):
        other = FiscalDocument.objects.exclude(pk=first.pk).get()
        with pytest.raises(DatabaseError), transaction.atomic():
            FiscalDocument.objects.filter(pk=first.pk).update(
                current_revision_id=other.current_revision_id
            )


def test_capture_binding_from_another_tenant_is_refused(setup: PortalSetup) -> None:
    foreign = Tenant.objects.create(
        name="Synthetic foreign firm", slug="fiscal-foreign"
    )
    with tenant_context(foreign.pk):
        client = setup.graph.client.__class__.objects.create(
            tenant=foreign, legal_name="Synthetic foreign client", cnpj=CLIENT
        )
        connection = ProviderConnection.objects.create(
            tenant=foreign, provider="focus", environment="fake", status="ativa"
        )
        link = ClientProviderLink.objects.create(
            tenant=foreign,
            client=client,
            connection=connection,
            provider_company_ref="700020",
            status="ativa",
            credential_state="ativa",
        )
    with pytest.raises(ValidationError, match="vinculo de captura"):
        ingest(setup, head_summary=summary(), binding=link)
    with tenant_context(setup.graph.tenant.pk):
        assert not Document.objects.exists()


def test_disabled_capture_refuses_before_vault_or_register_write(
    setup: PortalSetup,
) -> None:
    setup.graph.tenant.features = ["cycles_r1"]
    setup.graph.tenant.save(update_fields=["features"])
    with pytest.raises(PermissionDenied):
        ingest(setup, payload=nfe())
    with tenant_context(setup.graph.tenant.pk):
        assert not Document.objects.exists()
        assert not FiscalDocument.objects.exists()


def test_scanner_outage_keeps_original_quarantined_and_resume_reuses_it(
    setup: PortalSetup,
) -> None:
    assert ingest(setup, payload=nfe(), scanner=FakeScanner(down=True)) is None
    with tenant_context(setup.graph.tenant.pk):
        intake = DocumentIntake.objects.get()
        assert intake.state == IntakeState.QUARANTINED
        assert intake.scan_attempts == 1
        assert not FiscalDocument.objects.exists()
        original_id = intake.document_id
    ingest(setup, payload=nfe())
    with tenant_context(setup.graph.tenant.pk):
        assert Document.objects.get().pk == original_id
        assert DocumentIntake.objects.get().state == IntakeState.CLASSIFIED
        assert FiscalRevision.objects.count() == 1


def test_unknown_layout_keeps_note_and_unconfirmed_role_for_review(
    setup: PortalSetup,
) -> None:
    with patch(
        "apps.obligations.fiscal_ingest.scanner_from_settings",
        return_value=FakeScanner(),
    ):
        result = ingest_fiscal_document(
            tenant_id=setup.graph.tenant.pk,
            client_id=setup.graph.client.pk,
            source="captura",
            provider="focus",
            provider_version="12",
            source_namespace="focus:nfse_recebidas",
            environment="fake",
            client_role="tomador",
            receipt_ref="fake-call-12",
            payload_bytes=nfse(version="99.99"),
            summary=None,
            actor=None,
        )
    assert result is not None
    assert _identity(result).role_verification == "unconfirmed"
    with tenant_context(setup.graph.tenant.pk):
        note = ExtractedField.objects.get(name="layout_note")
        assert (note.value, note.extractor_version) == ("layout nao reconhecido", "2")
        assert DocumentIntake.objects.get().reason == "layout nao reconhecido"


def test_national_ingest_projects_only_stated_iss_values(setup: PortalSetup) -> None:
    from decimal import Decimal  # noqa: PLC0415

    with patch(
        "apps.obligations.fiscal_ingest.scanner_from_settings",
        return_value=FakeScanner(),
    ):
        result = ingest_fiscal_document(
            tenant_id=setup.graph.tenant.pk,
            client_id=setup.graph.client.pk,
            source="captura",
            provider="focus",
            provider_version="1",
            source_namespace="focus:nfse_recebidas",
            environment="fake",
            client_role="tomador",
            receipt_ref="fake-call-nfse",
            payload_bytes=nfse(),
            summary=None,
            actor=None,
        )
    assert result is not None
    assert _identity(result).role_verification == "confirmed"
    assert _identity(result).total == Decimal("800.00")
    assert _identity(result).iss_stated == Decimal("12.34")
    assert _identity(result).iss_withheld_flag is True
    assert _identity(result).iss_withheld_amount == Decimal("12.34")
    assert _identity(result).municipality_incidence == "3303302"


def test_client_upload_keeps_visible_portal_row_separate_from_capture(
    setup: PortalSetup,
) -> None:
    ingest(setup, payload=nfe())
    ingest(setup, payload=nfe(), source="upload_cliente", version=13)
    with tenant_context(setup.graph.tenant.pk):
        visible = Document.objects.get(portal_visible=True)
        assert visible.uploaded_by_id == setup.portal_user.pk
        assert visible.acquisition_origin == "upload_portal"
        assert visible.client_upload
        assert Document.objects.count() == 2
        assert not EvidenceLink.objects.exists()
    with portal_cursor(setup) as cursor:
        cursor.execute("SELECT id FROM obligations_document")
        assert cursor.fetchall() == [(visible.pk,)]


def test_stale_snapshot_keeps_extraction_and_revision_audit(setup: PortalSetup) -> None:
    ingest(setup, payload=nfe())
    ingest(setup, version=11, payload=nfe(total="1000.00"))
    with tenant_context(setup.graph.tenant.pk):
        stale = FiscalRevision.objects.get(provider_version="11")
        original = RevisionArtifact.objects.get(revision=stale).document
        assert ExtractedField.objects.filter(
            document=original, name="total", value="1000.00", extractor_version="2"
        ).exists()
        assert (
            DocumentIntake.objects.get(document=original).state
            == IntakeState.CLASSIFIED
        )
        assert (
            Event.objects.filter(
                action="fiscal.revision_registered", object_id=str(stale.pk)
            ).count()
            == 1
        )


def test_versions_are_ordered_within_their_source_namespace(
    setup: PortalSetup, binding: ClientProviderLink
) -> None:
    ingest(setup, version=10, head_summary=summary(), binding=binding)
    with patch(
        "apps.obligations.fiscal_ingest.scanner_from_settings",
        return_value=FakeScanner(),
    ):
        imported = ingest_fiscal_document(
            tenant_id=setup.graph.tenant.pk,
            client_id=setup.graph.client.pk,
            source="importacao_equipe",
            provider="",
            provider_version="1",
            source_namespace="staff:manual",
            environment="fake",
            client_role="destinatario",
            receipt_ref="",
            payload_bytes=nfe(),
            summary=None,
            actor=setup.graph.actor,
        )
    assert imported is not None
    assert _identity(imported).role_verification == "confirmed"
    assert revision_of(_identity(imported)).source_namespace == "staff:manual"
    head = _identity(imported).current_revision_id
    ingest(setup, version=9, head_summary=summary(total="100.00"), binding=binding)
    current = document(setup)
    assert current.current_revision_id == head
    assert current.summary_only is False


def test_alphanumeric_client_binding_and_full_xml_attribution(
    setup: PortalSetup, binding: ClientProviderLink
) -> None:
    from tests.obligations.fiscal_fixtures import ALPHANUMERIC  # noqa: PLC0415

    with tenant_context(setup.graph.tenant.pk):
        setup.graph.client.cnpj = ALPHANUMERIC
        setup.graph.client.save(update_fields=["cnpj"])
        binding.certificate_cnpj = ALPHANUMERIC
        binding.save(update_fields=["certificate_cnpj"])
    ingest(setup, version=10, head_summary=summary(), binding=binding)
    provisional = document(setup)
    assert revision_of(provisional).provenance["client_cnpj"] == ALPHANUMERIC
    ingest(setup, payload=nfe(recipient=ALPHANUMERIC))
    assert document(setup).role_verification == "confirmed"


def test_equal_versions_in_different_namespaces_are_distinct_revisions(
    setup: PortalSetup,
) -> None:
    ingest(setup, payload=nfe(), version=12)
    first = document(setup)
    ingest(
        setup,
        payload=nfe(total="1600.00"),
        version=12,
        source="importacao_equipe",
        source_namespace="staff:manual",
    )
    current = document(setup)
    assert current.pk == first.pk
    assert current.current_revision_id != first.current_revision_id
    assert current.fiscal_state == "autorizada"
    assert revision_of(current).source_namespace == "staff:manual"
    with tenant_context(setup.graph.tenant.pk):
        assert FiscalRevision.objects.count() == 2
        assert not CycleException.objects.filter(
            reason_code="incidente_consistencia_fiscal"
        ).exists()


def test_ingest_refuses_outer_transaction_before_any_original_is_stored(
    setup: PortalSetup,
) -> None:
    with tenant_context(setup.graph.tenant.pk):
        with pytest.raises(RuntimeError, match="External I/O"):
            ingest(setup, payload=nfe())
        assert not Document.objects.exists()
        assert not FiscalDocument.objects.exists()


def test_five_mib_ingest_cap_refuses_before_storage(setup: PortalSetup) -> None:
    from apps.cycles.parsing import UnsafeDocument  # noqa: PLC0415

    raw = nfe()
    oversized = raw + b" " * (5 * 1024 * 1024 + 1 - len(raw))
    with pytest.raises(UnsafeDocument, match="too_large"):
        ingest(setup, payload=oversized)
    with tenant_context(setup.graph.tenant.pk):
        assert not Document.objects.exists()
        assert not FiscalDocument.objects.exists()


@pytest.mark.parametrize("length", [128, 129])
def test_fiscal_identity_key_length_boundary(setup: PortalSetup, length: int) -> None:
    from apps.cycles.parsing import UnsafeDocument  # noqa: PLC0415

    key = "3" * length
    raw = nfe().replace(KEY.encode(), key.encode())
    if length == 129:
        with pytest.raises(UnsafeDocument, match="missing_fiscal_key"):
            ingest(setup, payload=raw)
        with tenant_context(setup.graph.tenant.pk):
            assert not FiscalDocument.objects.exists()
    else:
        ingest(setup, payload=raw)
        assert document(setup).document_key == key


@pytest.mark.parametrize("terminal", ["cancelada", "substituida"])
def test_capture_lifecycle_metadata_retains_original_and_never_resurrects(
    setup: PortalSetup, terminal: str
) -> None:
    effective = datetime(2026, 9, 16, 14, 30, tzinfo=UTC)
    replacement = "NFS" + "9" * 50 if terminal == "substituida" else ""
    ingest(setup, version=10, payload=nfse(), client_role="tomador")
    initial = document(setup)
    with tenant_context(setup.graph.tenant.pk):
        original = Document.objects.get()
    ingest(
        setup,
        payload=nfse(),
        client_role="tomador",
        fiscal_state=terminal,
        replacement_key=replacement,
        source_effective_at=effective,
    )
    current = document(setup)
    assert current.pk == initial.pk
    assert current.fiscal_state == terminal
    assert revision_of(current).fiscal_state == terminal
    assert revision_of(current).replacement_key == replacement
    assert revision_of(current).source_effective_at == effective
    assert revision_of(current).provenance["status_basis"] == "provider_snapshot"
    with tenant_context(setup.graph.tenant.pk):
        assert Document.objects.get().pk == original.pk
        assert Document.objects.get().sha256 == original.sha256
        assert FiscalRevision.objects.count() == 2
        assert RevisionArtifact.objects.filter(document=original).count() == 2
    ingest(
        setup,
        version=13,
        payload=nfse(),
        client_role="tomador",
        fiscal_state="autorizada",
    )
    contradicted = document(setup)
    assert contradicted.current_revision_id == current.current_revision_id
    assert contradicted.fiscal_state == "incerta"


def test_manual_import_cannot_assert_a_provider_lifecycle_state(
    setup: PortalSetup,
) -> None:
    with pytest.raises(ValidationError, match="Contexto fiscal invalido"):
        ingest(
            setup, payload=nfe(), source="importacao_equipe", fiscal_state="cancelada"
        )
    with tenant_context(setup.graph.tenant.pk):
        assert not Document.objects.exists()
        assert not FiscalDocument.objects.exists()


@pytest.mark.parametrize("changed", ["replacement_key", "source_effective_at"])
def test_same_provider_version_cannot_change_lifecycle_semantics(
    setup: PortalSetup, changed: str
) -> None:
    effective = datetime(2026, 9, 16, 14, 30, tzinfo=UTC)
    replacement = "NFS" + "9" * 50
    ingest(
        setup,
        payload=nfse(),
        client_role="tomador",
        fiscal_state="substituida",
        replacement_key=replacement,
        source_effective_at=effective,
    )
    first = document(setup)
    ingest(
        setup,
        payload=nfse(),
        client_role="tomador",
        fiscal_state="substituida",
        replacement_key="NFS" + "8" * 50
        if changed == "replacement_key"
        else replacement,
        source_effective_at=(
            datetime(2026, 9, 16, 15, 30, tzinfo=UTC)
            if changed == "source_effective_at"
            else effective
        ),
    )
    current = document(setup)
    assert current.current_revision_id == first.current_revision_id
    assert current.fiscal_state == "incerta"
    with tenant_context(setup.graph.tenant.pk):
        assert FiscalRevision.objects.count() == 1
        assert CycleException.objects.filter(
            reason_code="incidente_consistencia_fiscal"
        ).exists()


# 22-05 i (ruling R1): proved semantics keep the golden digest; a weak protocol is a
# separate control; a real routing target needs the invoice's own environment.

WEAK_PROTOCOL = b"<infProt><cStat>100</cStat></infProt>"


def test_a_weak_protocol_is_a_separate_unproved_digest(
    setup: PortalSetup, binding: ClientProviderLink
) -> None:
    raw = nfe()
    start = raw.index(b"<infProt>")
    end = raw.index(b"</infProt>") + len(b"</infProt>")
    ingest(setup, payload=raw[:start] + WEAK_PROTOCOL + raw[end:], binding=binding)
    current = document(setup)
    assert current.fiscal_state == "desconhecida"
    digest = revision_of(current).semantic_digest
    assert (digest[:8], digest[-5:]) == ("aa5f7f6f", "c22c4"), digest


@pytest.mark.parametrize(
    ("routing", "accepted"), [("producao", False), ("homologacao", True)]
)
def test_the_shared_writer_requires_the_invoice_environment_of_a_real_target(
    setup: PortalSetup, routing: str, accepted: bool
) -> None:
    from apps.cycles.parsing import UnsafeDocument  # noqa: PLC0415

    outcome: object
    try:
        outcome = ingest(
            setup,
            payload=dated(DAY_16),
            source="importacao_equipe",
            provider="",
            source_namespace="equipe:nfe_recebidas",
            environment=routing,
        )
    except UnsafeDocument as error:
        outcome = error
    with tenant_context(setup.graph.tenant.pk):
        stored = list(FiscalDocument.objects.all())
    if accepted:
        assert len(stored) == 1, outcome
        assert revision_of(document(setup)).provenance.get("authorized_on") == (
            "2026-09-16"
        )
    else:
        assert isinstance(outcome, UnsafeDocument), outcome
        assert str(outcome) == "environment_mismatch"
        assert stored == []


# 22-05 i, blocker 3 (ruling R2): offers at the same immutable source version.

DAY_16 = "2026-09-16T08:00:00-03:00"
DAY_20 = "2026-09-20T08:00:00-03:00"


def _originals(setup: PortalSetup) -> list[tuple[str, object]]:
    with tenant_context(setup.graph.tenant.pk):
        return sorted(
            RevisionArtifact.objects.values_list("role", "document_id"), key=str
        )


@pytest.mark.parametrize(
    ("first", "second"), [(DAY_16, DAY_20), (DAY_20, DAY_16)], ids=["16-20", "20-16"]
)
def test_two_verified_days_at_one_version_take_the_incident_path(
    setup: PortalSetup, binding: ClientProviderLink, first: str, second: str
) -> None:
    ingest(setup, payload=dated(first), binding=binding)
    stored = document(setup)
    kept_revision = stored.current_revision_id
    kept_day = revision_of(stored).provenance.get("authorized_on")
    assert kept_day is not None
    originals = _originals(setup)
    ingest(setup, payload=dated(second), binding=binding)
    after = document(setup)
    assert after.current_revision_id == kept_revision
    assert revision_of(after).provenance.get("authorized_on") == kept_day
    assert _originals(setup) == originals
    assert after.fiscal_state == "incerta"
    with tenant_context(setup.graph.tenant.pk):
        assert CycleException.objects.filter(
            reason_code="incidente_consistencia_fiscal"
        ).exists()


def test_a_missing_day_never_erases_or_replaces_a_verified_one(
    setup: PortalSetup, binding: ClientProviderLink
) -> None:
    ingest(setup, payload=dated(DAY_16), binding=binding)
    originals = _originals(setup)
    ingest(setup, payload=nfe(), binding=binding)
    after = document(setup)
    assert revision_of(after).provenance.get("authorized_on") == "2026-09-16"
    assert _originals(setup) == originals
    assert after.fiscal_state == "autorizada"


def test_the_same_local_day_at_another_offset_is_compatible_evidence(
    setup: PortalSetup, binding: ClientProviderLink
) -> None:
    ingest(setup, payload=dated(DAY_16), binding=binding)
    ingest(setup, payload=dated("2026-09-16T11:00:00+00:00"), binding=binding)
    after = document(setup)
    assert revision_of(after).provenance.get("authorized_on") == "2026-09-16"
    assert after.fiscal_state == "autorizada"
    with tenant_context(setup.graph.tenant.pk):
        assert not CycleException.objects.filter(
            reason_code="incidente_consistencia_fiscal"
        ).exists()


# 22-05 i(b), rulings R3/R4: a day offered where none was recorded is held.

STAFF = {
    "source": "importacao_equipe",
    "provider": "",
    "source_namespace": "equipe:nfe_recebidas",
    "version": 1,
}


def _staff(setup: PortalSetup, payload: bytes) -> object:
    return ingest(setup, payload=payload, **STAFF)


def _outcome(registration: object) -> str:
    """The registration's outcome; an identity without one never reports held."""
    assert hasattr(registration, "outcome"), registration
    return str(registration.outcome)


def _holds(setup: PortalSetup) -> list[Any]:
    from apps.obligations import models as obligation_models  # noqa: PLC0415

    assert hasattr(obligation_models, "FiscalAuthorizationHold")
    with tenant_context(setup.graph.tenant.pk):
        return list(
            obligation_models.FiscalAuthorizationHold.objects.order_by("created_at")
        )


def _retained_events(setup: PortalSetup) -> int:
    from apps.audit.models import Event  # noqa: PLC0415

    with tenant_context(setup.graph.tenant.pk):
        return Event.objects.filter(
            action="fiscal.authorization_evidence_retained"
        ).count()


def test_a_verified_day_where_none_was_recorded_is_held_never_linked(
    setup: PortalSetup,
) -> None:
    _staff(setup, nfe())
    before = document(setup)
    originals = _originals(setup)
    registration = _staff(setup, dated(DAY_16))
    assert _originals(setup) == originals
    assert _outcome(registration) == "held"
    after = document(setup)
    assert after.current_revision_id == before.current_revision_id
    assert "authorized_on" not in revision_of(after).provenance
    assert after.fiscal_state == before.fiscal_state
    assert _originals(setup) == originals
    [hold] = _holds(setup)
    assert (hold.revision_id, str(hold.offered_on), hold.resolution) == (
        before.current_revision_id,
        "2026-09-16",
        "",
    )
    assert hold.held_by_id == setup.graph.actor.pk
    with tenant_context(setup.graph.tenant.pk):
        [original] = hold.members.values_list("document_id", flat=True)
        assert not RevisionArtifact.objects.filter(document_id=original).exists()
    assert _retained_events(setup) == 1


def _prepared(setup: PortalSetup, payload: bytes) -> "PreparedFiscalDocument":
    """Scan one staff original once; registering it again is an exact retry."""
    from apps.obligations import fiscal_ingest  # noqa: PLC0415

    context = fiscal_ingest.FiscalSource(
        tenant_id=setup.graph.tenant.pk,
        client_id=setup.graph.client.pk,
        source="importacao_equipe",
        provider="",
        provider_version="1",
        environment="fake",
        client_role="destinatario",
        source_namespace="equipe:nfe_recebidas",
        receipt_ref="",
        actor=setup.graph.actor,
        capture_binding_id=None,
    )
    with patch(
        "apps.obligations.fiscal_ingest.scanner_from_settings",
        return_value=FakeScanner(),
    ):
        prepared = fiscal_ingest.prepare_fiscal_document(
            context, payload_bytes=payload, summary=None
        )
    assert prepared is not None
    return prepared


def _register(setup: PortalSetup, prepared: "PreparedFiscalDocument") -> object:
    with tenant_context(setup.graph.tenant.pk):
        return prepared.register("")


def test_each_held_original_is_indexed_once_against_one_open_hold(
    setup: PortalSetup,
) -> None:
    """R4: A opens the case; B (same day) and its exact retry join it once."""
    _staff(setup, nfe())
    before = document(setup)
    originals = _originals(setup)
    _staff(setup, dated(DAY_16))
    other = _prepared(setup, dated("2026-09-16T09:00:00-03:00"))
    assert _outcome(_register(setup, other)) == "held"
    assert _outcome(_register(setup, other)) == "held"
    [hold] = _holds(setup)
    with tenant_context(setup.graph.tenant.pk):
        members = list(hold.members.values_list("document_id", flat=True))
    assert len(members) == len(set(members)) == 2
    assert other.original.pk in members
    assert _retained_events(setup) == 2
    assert _originals(setup) == originals
    assert document(setup).current_revision_id == before.current_revision_id
    with tenant_context(setup.graph.tenant.pk):
        assert not RevisionArtifact.objects.filter(document=other.original).exists()


def test_a_pending_day_then_another_day_is_an_incident_not_a_second_claim(
    setup: PortalSetup,
) -> None:
    _staff(setup, nfe())
    originals = _originals(setup)
    _staff(setup, dated(DAY_16))
    conflicting = _staff(setup, dated(DAY_20))
    assert _outcome(conflicting) == "conflict"
    assert [str(hold.offered_on) for hold in _holds(setup)] == ["2026-09-16"]
    assert _originals(setup) == originals
    assert document(setup).fiscal_state == "incerta"
    assert _retained_events(setup) == 1


def test_a_staff_head_move_keeps_the_identity_s_first_acquisition(
    setup: PortalSetup,
) -> None:
    """22-05 REJECT finding 1: source/provider record the FIRST acquisition only."""
    ingest(setup, payload=nfe(), version=12)
    first = document(setup)
    assert (first.source, first.provider) == ("captura", "focus")
    ingest(
        setup,
        payload=nfe(total="1600.00"),
        version=12,
        source="importacao_equipe",
        provider="",
        source_namespace="staff:manual",
    )
    current = document(setup)
    assert current.current_revision_id != first.current_revision_id
    assert revision_of(current).source_namespace == "staff:manual"
    assert (current.source, current.provider) == ("captura", "focus")


# 22-05 i review :709 finding 1: a hold is retained evidence for the real roles.

HOLD_TABLE = "obligations_fiscalauthorizationhold"
MEMBER_TABLE = "obligations_fiscalholdmember"


def _held(setup: PortalSetup) -> "FiscalAuthorizationHold":
    _staff(setup, nfe())
    _staff(setup, dated(DAY_16))
    holds = _holds(setup)
    assert len(holds) == 1, holds
    return cast("FiscalAuthorizationHold", holds[0])


def _refused(statement: Callable[[], object]) -> BaseException | None:
    from django.db import DatabaseError, transaction  # noqa: PLC0415

    try:
        with transaction.atomic():
            statement()
    except DatabaseError as error:
        return error
    return None


def test_the_runtime_role_can_resolve_a_hold_but_never_delete_or_rebind_it(
    setup: PortalSetup,
) -> None:
    from django.db import connection  # noqa: PLC0415

    hold = _held(setup)
    model = type(hold)
    with tenant_context(setup.graph.tenant.pk):
        rows = model.objects.filter(pk=hold.pk)
        assert _refused(rows.delete) is not None
        assert _refused(lambda: rows.update(offered_on=hold.offered_on)) is not None
        assert _refused(lambda: rows.update(resolution="revisada")) is None
        assert rows.exists()
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT has_table_privilege('app_runtime', %s, 'DELETE'),"
            " has_table_privilege('app_runtime', %s, 'TRUNCATE'),"
            " has_column_privilege('app_runtime', %s, 'offered_on', 'UPDATE'),"
            " has_column_privilege('app_runtime', %s, 'revision_id', 'UPDATE'),"
            " has_column_privilege('app_runtime', %s, 'resolution', 'UPDATE')",
            [HOLD_TABLE] * 5,
        )
        assert cursor.fetchone() == (False, False, False, False, True)
        cursor.execute(
            "SELECT has_table_privilege('app_runtime', %s, 'UPDATE'),"
            " has_table_privilege('app_runtime', %s, 'DELETE'),"
            " has_table_privilege('app_runtime', %s, 'TRUNCATE')",
            [MEMBER_TABLE] * 3,
        )
        assert cursor.fetchone() == (False, False, False)
        cursor.execute(
            "SELECT conname, confdeltype FROM pg_constraint"
            " WHERE conrelid IN (%s::regclass, %s::regclass) AND contype = 'f'"
            " AND (conname LIKE 'fiscalauthorizationhold%%'"
            " OR conname LIKE 'fiscalholdmember%%')",
            [HOLD_TABLE, MEMBER_TABLE],
        )
        assert dict(cursor.fetchall()) == {
            "fiscalauthorizationhold_client_pair_fk": "r",
            "fiscalauthorizationhold_revision_id_scope_fk": "r",
            "fiscalholdmember_client_pair_fk": "r",
            "fiscalholdmember_hold_id_scope_fk": "r",
            "fiscalholdmember_document_id_scope_fk": "r",
        }


def test_a_held_original_survives_a_parent_cleanup_and_a_reverse_of_0030(
    setup: PortalSetup,
) -> None:
    from django.db import connection  # noqa: PLC0415
    from django.db.migrations.exceptions import IrreversibleError  # noqa: PLC0415
    from django.db.migrations.executor import MigrationExecutor  # noqa: PLC0415
    from django.db.migrations.recorder import MigrationRecorder  # noqa: PLC0415

    from tests.integrations.test_migration_rollback import _as_migrator  # noqa: PLC0415

    hold = _held(setup)
    with tenant_context(setup.graph.tenant.pk):
        held = hold.members.get().document_id
    current = ("obligations", "0030_fiscal_authorization_hold")
    with _as_migrator():
        refused = _refused(
            lambda: connection.cursor().execute(
                "DELETE FROM obligations_document WHERE id = %s", [held]
            )
        )
        assert refused is not None, "deleting a held original must be refused"
        outcome: object
        try:
            outcome = MigrationExecutor(connection).migrate(
                [("obligations", "0029_fiscal_register")]
            )
        except IrreversibleError as error:
            outcome = error
        assert isinstance(outcome, IrreversibleError), outcome
        assert current in MigrationRecorder(connection).applied_migrations()
    assert [row.pk for row in _holds(setup)] == [hold.pk]


def test_a_recurring_pair_of_material_states_is_a_new_occurrence(
    setup: PortalSetup,
) -> None:
    late = import_module("tests.cycles.test_fiscal_late_changes")
    heads, semantics, occurrences = [], [], []
    before = None
    for version, total in enumerate(("1200.00", "1500.25") * 2, start=1):
        ingest(setup, version=version, payload=nfe(total=total))
        with tenant_context(setup.graph.tenant.pk):
            current = document(setup)
            after = late.cut(current)
            head = revision_of(current)
            assert current.document_key == KEY
            assert str(current.total) == total
            assert head.provider_version == str(version)
            heads.append(head.pk)
            semantics.append(head.semantic_digest)
            if before is not None:
                occurrences.append(late.one_change(before, after, late.HEAD, head.pk))
            before = after
    assert len(set(heads)) == 4
    assert semantics[:2] == semantics[2:]
    assert len(set(semantics)) == 2
    assert len({pk for pk, _ in occurrences}) == 3
    first = occurrences[0][1]
    assert [seq for _, seq in occurrences] == [first, first + 1, first + 2]


def test_a_failed_registration_leaves_no_partial_change(setup: PortalSetup) -> None:
    late = import_module("tests.cycles.test_fiscal_late_changes")
    ingest(setup, version=1, payload=nfe())
    fiscal = document(setup)
    prepared = _prepared(setup, nfe(total="1600.00"))

    class AbortError(Exception):
        pass

    def observe() -> None:
        after = late.cut(fiscal)
        revision = fiscal.revisions.get(source_namespace="equipe:nfe_recebidas")
        assert after.fiscal.current_revision_id == revision.pk
        assert revision.artifacts.get().document_id == prepared.original.pk
        late.one_change(before, after, late.HEAD, revision.pk)

    def abort() -> None:
        with transaction.atomic():
            prepared.register("staff-receipt")
            observe()
            raise AbortError

    with tenant_context(fiscal.tenant_id):
        before = late.cut(fiscal)
        with pytest.raises(AbortError):
            abort()
        assert late.cut(fiscal) == before
        assert list(fiscal.revisions.all()) == [revision_of(fiscal)]
        assert not RevisionArtifact.objects.filter(document=prepared.original).exists()
    with tenant_context(fiscal.tenant_id), transaction.atomic():
        prepared.register("staff-receipt")
    with tenant_context(fiscal.tenant_id):
        observe()
