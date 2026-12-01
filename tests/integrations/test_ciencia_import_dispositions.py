"""22-05 ii(b): what an import may conclude, and what it reports (gaps 6-8; R4-R7).

Refusals name the exact private intake that staging returned. Acceptance re-reads the
exact retained original under the client fence, in the shared writer. A receipt names
one revision linked to this exact original, or the history conflicts. Historical
evidence is inserted with its real receipt and artifact shape (an older extractor's
reading of the same bytes, written through the shared writer) and the actual form is
submitted; the writer's HELD, CONFLICT or UNCHANGED disposition is what the page says.
"""

from __future__ import annotations

import re
from dataclasses import replace
from datetime import UTC, date, datetime
from hashlib import sha256
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import patch
from uuid import uuid4

import pytest
from django.utils import timezone

from apps.core.tenancy import tenant_context
from apps.cycles.evidence import DocumentIntake, IntakeState
from apps.cycles.retention_records import ContentPurgeClaim
from apps.cycles.scanning import EICAR, FakeScanner
from apps.obligations.fiscal_ingest import FiscalSource, prepare_fiscal_document
from apps.obligations.models import (
    Document,
    FiscalAuthorizationHold,
    FiscalDocument,
    FiscalRevision,
    Obligation,
    RevisionArtifact,
)
from tests.integrations.capture_fixtures import xml
from tests.integrations.ciencia_fixtures import CienciaWorld, ciencia_world
from tests.integrations.ciencia_import_support import (
    NOTHING_REGISTERED,
    after_scan,
    delta,
    journal,
    observed,
    post,
    quarantined,
)
from tests.obligations.fiscal_fixtures import COUNTERPART, dated

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from pytest_django.fixtures import SettingsWrapper

    from apps.obligations.fiscal_ingest import PreparedFiscalDocument

pytestmark = pytest.mark.django_db(transaction=True)

ADMITTED = datetime(2026, 9, 26, 3, tzinfo=UTC)
STAFF = "equipe:nfe_recebidas"
# A bound protocol receipt the reviewed extractor reads as 2026-09-16.
VERIFIED = "2026-09-16T08:00:00-03:00"
DAY = date(2026, 9, 16)
EARLIER = date(2026, 9, 15)  # an earlier protocol read of the same bytes
THREAT = b'<?xml version="1.0"?>' + re.compile(rb"^<\?xml[^>]*\?>").sub(
    b"", xml(1)
).replace(b"<nfeProc", b"<!-- " + EICAR + b" --><nfeProc", 1)
EXECUTABLE = b"MZ\x90\x00\x03" + b"\x00" * 60
SCAN_THREAT = (
    "A verificação antivírus detectou uma ameaça; o arquivo ficou retido de forma"
    " privada." + NOTHING_REGISTERED
)
PURGED = (
    "Este arquivo já foi removido pela política de retenção e não foi guardado"
    " novamente." + NOTHING_REGISTERED
)
UNAVAILABLE = (
    "O original retido deixou de estar disponível durante a importação."
    + NOTHING_REGISTERED
)
HISTORY_CONFLICT = (
    "O histórico de importações desta chave não identifica este arquivo de forma"
    " única." + NOTHING_REGISTERED
)
UNUSABLE_HISTORY = (
    "O histórico de versões desta chave não permite uma nova versão."
    + NOTHING_REGISTERED
)
DISPOSITIONS = {
    "held": (
        dated(VERIFIED, xml(1)),
        None,
        202,
        (
            "O arquivo ficou retido para revisão do dia de autorização; a versão"
            " registrada não mudou."
        ),
    ),
    "conflict": (
        dated(VERIFIED, xml(1)),
        EARLIER,
        409,
        (
            "O conteúdo fiscal deste arquivo diverge do já registrado nesta versão;"
            " um incidente de consistência foi aberto e nada foi vinculado."
        ),
    ),
    "unchanged": (
        xml(1),
        EARLIER,
        200,
        "O dia de autorização já registrado prevalece; nada novo foi registrado.",
    ),
}


@pytest.fixture
def world(
    settings: SettingsWrapper, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> CienciaWorld:
    monkeypatch.setattr(timezone, "now", lambda: ADMITTED)
    return ciencia_world(settings, tmp_path, monkeypatch, received=3)


@pytest.fixture(autouse=True)
def _collation_stable_keys() -> Iterator[None]:
    """Storage keys that sort alike in Python and SQL (the purge-claim descriptor).

    The existing descriptor-order defect is reported separately; lowercase hex keys
    keep the claims in these witnesses exact.
    """
    stable = SimpleNamespace(token_urlsafe=lambda _size: "k" + uuid4().hex)
    with patch("apps.obligations.models.documents.secrets", stable):
        yield


def _stage(
    world: CienciaWorld, body: bytes, version: str = "1"
) -> PreparedFiscalDocument:
    """Stage and scan `body` privately through the shared writer, as staff."""
    graph = world.capture.setup.graph
    context = FiscalSource(
        world.tenant_id,
        graph.client.pk,
        "importacao_equipe",
        "",
        version,
        "fake",
        "destinatario",
        STAFF,
        "",
        graph.staff,
        None,
    )
    with patch(
        "apps.obligations.fiscal_ingest.scanner_from_settings",
        return_value=FakeScanner(),
    ):
        prepared = prepare_fiscal_document(context, payload_bytes=body, summary=None)
    assert prepared is not None
    return prepared


def _history(
    world: CienciaWorld,
    body: bytes,
    day: date | None,
    *,
    version: str = "1",
    linked: bool = True,
) -> PreparedFiscalDocument:
    """An import an older extractor registered: same bytes, receipt and link.

    Its fields carry the older extractor's version; a compatible retry must not add
    the current extractor's (a no-op, ruling R5).
    """
    prepared = _stage(world, body, version)
    older = replace(
        prepared, extraction=replace(prepared.extraction, authorized_on=day)
    )
    with (
        tenant_context(world.tenant_id),
        patch("apps.obligations.fiscal_ingest.EXTRACTOR_VERSION", "historical"),
    ):
        older.register(f"staff-import:{prepared.intake.pk}")
        if linked:
            # A staff review accepted it: the reviewed intake is `vinculado`.
            DocumentIntake.objects.filter(pk=prepared.intake.pk).update(
                state=IntakeState.LINKED, version=7
            )
    return prepared


def _intake(world: CienciaWorld, prepared: PreparedFiscalDocument) -> tuple[str, int]:
    with tenant_context(world.tenant_id):
        row = DocumentIntake.objects.get(pk=prepared.intake.pk)
        return row.state, row.version


def _raw_revision(
    world: CienciaWorld, document: Document, *, receipt: str, version: str, role: str
) -> FiscalRevision:
    """A historical row as an old caller-supplied receipt left it; no guard is off."""
    with tenant_context(world.tenant_id):
        fiscal = FiscalDocument.objects.get(pk=world.documents[0].pk)
        revision = FiscalRevision.objects.create(
            tenant_id=world.tenant_id,
            client_id=fiscal.client_id,
            document=fiscal,
            source_namespace=STAFF,
            provider_version=version,
            semantic_digest="0" * 64,
            fiscal_state="autorizada",
            receipt_ref=receipt,
            provenance={"role_basis": "xml", "source": "importacao_equipe"},
        )
        RevisionArtifact.objects.create(
            tenant_id=world.tenant_id,
            client_id=fiscal.client_id,
            revision=revision,
            document=document,
            role=role,
        )
        return revision


def _claim(original: Document) -> ContentPurgeClaim:
    intake = DocumentIntake.objects.get(document=original)
    return ContentPurgeClaim.objects.create(
        tenant_id=original.tenant_id,
        client_id=original.client_id,
        content_kind="document",
        content_id=original.pk,
        storage_keys=sorted({original.storage_key, intake.quarantine_key} - {""}),
    )


def _twin(
    world: CienciaWorld, body: bytes, *, visible: bool, obligation: Obligation | None
) -> Document:
    """Another scope's original of the same bytes, already scanned clean."""
    graph = world.capture.setup.graph
    with tenant_context(world.tenant_id):
        document = Document.objects.create(
            tenant=graph.tenant,
            client=graph.client,
            obligation=obligation,
            sha256=sha256(body).hexdigest(),
            original_filename="twin.xml",
            content_type="application/xml",
            byte_size=len(body),
            uploaded_by=world.capture.setup.portal_user if visible else graph.actor,
            portal_visible=visible,
            client_upload=visible,
            acquisition_origin="upload_portal" if visible else "upload_equipe",
        )
        DocumentIntake.objects.create(
            tenant=graph.tenant,
            client=graph.client,
            document=document,
            state=IntakeState.VERIFIED,
            sniffed_type="application/xml",
            quarantine_key=f"quarentena/{uuid4().hex}",
        )
        return document


def _obligation(world: CienciaWorld) -> Obligation:
    graph = world.capture.setup.graph
    period = date(2026, 9, 1)
    with tenant_context(world.tenant_id):
        return Obligation.objects.create(
            tenant=graph.tenant,
            client=graph.client,
            obligation_type_id="DAS",
            competence_month=period,
            nominal_due_date=period,
            resolved_due_date=period,
            portal_visible=False,
        )


def _accepted(world: CienciaWorld) -> list[tuple[object, object, str]]:
    with tenant_context(world.tenant_id):
        return sorted(
            RevisionArtifact.objects.values_list("revision_id", "document_id", "role")
        )


# Gap 6: the refusal is the exact intake's, and never claims bytes that are gone.


def test_a_repeated_threat_reads_as_a_threat(world: CienciaWorld) -> None:
    for _ in range(2):
        with observed() as seen:
            response = post(world, THREAT)
        assert response.status_code == 422, response.status_code
        assert SCAN_THREAT in response.content.decode()
        assert seen.sends == []
    assert journal(world) == []


def test_a_purged_duplicate_is_not_reported_as_retained(world: CienciaWorld) -> None:
    assert post(world, EXECUTABLE).status_code == 422
    with tenant_context(world.tenant_id):
        Document.objects.filter(sha256=sha256(EXECUTABLE).hexdigest()).update(
            purged_at=ADMITTED
        )
    before = delta(world)
    with observed() as seen:
        response = post(world, EXECUTABLE)
    assert response.status_code == 422, response.status_code
    text = response.content.decode()
    assert PURGED in text
    assert "ficou retido de forma privada" not in text
    assert (seen.saves, seen.scans) == ([], [])
    assert delta(world) == before


def test_a_threat_is_judged_by_its_own_private_intake_beside_clean_twins(
    world: CienciaWorld,
) -> None:
    """A private twin bound to an obligation and a visible twin hold the same bytes.

    The unbound staff import is its own private original (R7), scanned on its own:
    its verdict, never a twin's, is what the page reports.
    """
    bound = _twin(world, THREAT, visible=False, obligation=_obligation(world))
    shown = _twin(world, THREAT, visible=True, obligation=None)
    before = _accepted(world)
    with observed() as seen:
        response = post(world, THREAT)
    assert response.status_code == 422, response.status_code
    assert SCAN_THREAT in response.content.decode()
    assert len(quarantined(seen)) == 1
    with tenant_context(world.tenant_id):
        own = Document.objects.get(
            sha256=sha256(THREAT).hexdigest(),
            portal_visible=False,
            obligation__isnull=True,
        )
        assert DocumentIntake.objects.get(document=own).state == (
            IntakeState.REJECTED_MALWARE
        )
        for twin in (bound, shown):
            assert DocumentIntake.objects.get(document=twin).state == (
                IntakeState.VERIFIED
            )
    assert _accepted(world) == before


# Gap 7 / R6: acceptance re-reads the exact original under the client fence.


def test_a_purge_claim_won_after_the_scan_refuses_the_acceptance(
    world: CienciaWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    def claim(prepared: PreparedFiscalDocument) -> None:
        with tenant_context(world.tenant_id):
            _claim(prepared.original)

    after_scan(monkeypatch, claim)
    before = _accepted(world)
    response = post(world, xml(1))
    assert response.status_code == 422, response.status_code
    assert UNAVAILABLE in response.content.decode()
    assert _accepted(world) == before
    with tenant_context(world.tenant_id):
        assert ContentPurgeClaim.objects.count() == 1
        assert not FiscalRevision.objects.filter(source_namespace=STAFF).exists()


def test_a_verdict_lost_after_the_scan_refuses_the_acceptance(
    world: CienciaWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    def infected(prepared: PreparedFiscalDocument) -> None:
        with tenant_context(world.tenant_id):
            DocumentIntake.objects.filter(pk=prepared.intake.pk).update(
                state=IntakeState.REJECTED_MALWARE
            )

    after_scan(monkeypatch, infected)
    before = _accepted(world)
    response = post(world, xml(1))
    assert response.status_code == 422, response.status_code
    assert UNAVAILABLE in response.content.decode()
    assert _accepted(world) == before
    with tenant_context(world.tenant_id):
        own = DocumentIntake.objects.filter(document__sha256=sha256(xml(1)).hexdigest())
        assert list(own.values_list("state", flat=True)) == [
            IntakeState.REJECTED_MALWARE
        ]


def test_a_claim_on_an_unrelated_twin_does_not_block_the_import(
    world: CienciaWorld,
) -> None:
    """Control: the visible twin's claim is not this exact private original's."""
    twin = _twin(world, xml(1), visible=True, obligation=None)
    with tenant_context(world.tenant_id):
        _claim(twin)
    assert post(world, xml(1)).status_code == 302


def test_an_accepted_import_stays_open_to_lawful_retention(world: CienciaWorld) -> None:
    """Control: no indefinite hold; the accepted original can still be claimed."""
    assert post(world, xml(1)).status_code == 302
    with tenant_context(world.tenant_id):
        (original,) = Document.objects.filter(sha256=sha256(xml(1)).hexdigest())
        _claim(original)
        assert ContentPurgeClaim.objects.filter(content_id=original.pk).exists()


def test_a_refusal_leaves_a_previously_accepted_original_untouched(
    world: CienciaWorld,
) -> None:
    """The full new artifact/extraction/review delta of a refused offer is empty."""
    assert post(world, xml(1)).status_code == 302
    before = delta(world)
    with observed() as seen:
        response = post(world, xml(1, recipient=COUNTERPART))
    assert response.status_code == 422, response.status_code
    after = delta(world)
    # Only the refused offer's own private original and its intake were added.
    assert after["documents"] == before["documents"] + 1
    assert {k: v for k, v in after.items() if k not in {"documents", "intakes"}} == {
        k: v for k, v in before.items() if k not in {"documents", "intakes"}
    }
    assert set(before["intakes"]) <= set(after["intakes"])
    assert (seen.sends, journal(world)) == ([], [])


# Gap 8 / R4: a receipt identifies one revision linked to this exact original.


def test_an_ambiguous_receipt_is_a_history_conflict(world: CienciaWorld) -> None:
    prepared = _history(world, xml(1), None, linked=False)
    receipt = f"staff-import:{prepared.intake.pk}"
    with tenant_context(world.tenant_id):
        older = replace(
            prepared, context=replace(prepared.context, provider_version="2")
        )
        older.register(receipt)
    before = delta(world)
    response = post(world, xml(1))
    assert response.status_code == 409, response.status_code
    assert HISTORY_CONFLICT in response.content.decode()
    assert delta(world) == before


@pytest.mark.parametrize("case", ["another-role", "another-original"])
def test_a_receipt_not_bound_to_this_original_is_a_history_conflict(
    world: CienciaWorld, case: str
) -> None:
    prepared = _stage(world, xml(1))
    receipt = f"staff-import:{prepared.intake.pk}"
    if case == "another-role":
        _raw_revision(
            world, prepared.original, receipt=receipt, version="1", role="resumo"
        )
    else:
        other = _stage(world, xml(1) + b"\n").original
        _raw_revision(world, other, receipt=receipt, version="1", role="xml_original")
    before = delta(world)
    response = post(world, xml(1))
    assert response.status_code == 409, response.status_code
    assert HISTORY_CONFLICT in response.content.decode()
    assert delta(world) == before


@pytest.mark.parametrize("version", ["9" * 64, "v9"], ids=["exhausted", "malformed"])
def test_an_unusable_staff_history_refuses_a_new_version(
    world: CienciaWorld, version: str
) -> None:
    other = _stage(world, xml(1) + b"\n").original
    _raw_revision(
        world, other, receipt="historical", version=version, role="xml_original"
    )
    before = _accepted(world)
    response = post(world, xml(1))
    assert response.status_code == 409, response.status_code
    assert UNUSABLE_HISTORY in response.content.decode()
    assert _accepted(world) == before


def test_a_compatible_replay_at_the_maximum_needs_no_successor(
    world: CienciaWorld,
) -> None:
    prepared = _history(world, dated(VERIFIED, xml(1)), DAY, version="9" * 64)
    before = delta(world)
    response = post(world, dated(VERIFIED, xml(1)))
    assert response.status_code == 302, response.status_code
    assert delta(world) == before
    assert _intake(world, prepared) == (IntakeState.LINKED, 7)


# R5: the same bytes can mean HELD, CONFLICT or UNCHANGED; only compatible is a no-op.


@pytest.mark.parametrize("case", list(DISPOSITIONS))
def test_a_replay_reports_the_writers_historical_disposition(
    world: CienciaWorld, case: str
) -> None:
    body, stored, status, message = DISPOSITIONS[case]
    prepared = _history(world, body, stored)
    with tenant_context(world.tenant_id):
        fiscal = FiscalDocument.objects.get(pk=world.documents[0].pk)
    links = _accepted(world)
    with observed() as seen:
        response = post(world, body)
    assert response.status_code == status, response.status_code
    assert message in response.content.decode()
    with tenant_context(world.tenant_id):
        kept = FiscalDocument.objects.get(pk=fiscal.pk)
        holds = FiscalAuthorizationHold.objects.count()
    assert kept.current_revision_id == fiscal.current_revision_id
    assert _accepted(world) == links
    assert _intake(world, prepared) == (IntakeState.LINKED, 7)
    assert holds == (1 if case == "held" else 0)
    assert (kept.fiscal_state == "incerta") == (case == "conflict")
    assert (seen.sends, journal(world)) == ([], [])


def test_a_compatible_exact_retry_is_read_only(world: CienciaWorld) -> None:
    """Same bytes, digest and verified day: nothing is reclassified or re-linked."""
    prepared = _history(world, dated(VERIFIED, xml(1)), DAY)
    before = delta(world)
    owner = world.capture.setup.graph.actor
    with observed() as seen:
        response = post(world, dated(VERIFIED, xml(1)), user=owner)
    assert response.status_code == 302, response.status_code
    assert delta(world) == before
    assert _intake(world, prepared) == (IntakeState.LINKED, 7)
    with tenant_context(world.tenant_id):
        assert Document.objects.get(pk=prepared.original.pk).uploaded_by_id == (
            world.capture.setup.graph.staff.pk
        )
    assert (seen.sends, journal(world)) == ([], [])


def test_an_exact_receipt_with_another_digest_is_a_consistency_conflict(
    world: CienciaWorld,
) -> None:
    """Same receipt, same original, compatible days, other semantics: not a replay."""
    prepared = _stage(world, xml(1))
    receipt = f"staff-import:{prepared.intake.pk}"
    _raw_revision(
        world, prepared.original, receipt=receipt, version="1", role="xml_original"
    )
    links = _accepted(world)
    response = post(world, xml(1))
    assert response.status_code == 409, response.status_code
    assert DISPOSITIONS["conflict"][3] in response.content.decode()
    assert _accepted(world) == links
    with tenant_context(world.tenant_id):
        fiscal = FiscalDocument.objects.get(pk=world.documents[0].pk)
    assert fiscal.fiscal_state == "incerta"
