"""22-05 REJECT blocker 5: every known import refusal is a legible pt-BR page.

Scanner-off and size refusals store nothing. A refused type, a threat or an
unavailable scan keeps its original private, with its intake and quarantine
object committed together, and never as accepted evidence. Decoder failures at
the parser are typed refusals. No case changes fiscal history or calls a provider.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime
from hashlib import sha256
from typing import TYPE_CHECKING
from unittest.mock import patch

import pytest
from django.core.files.storage import default_storage
from django.core.files.uploadedfile import SimpleUploadedFile
from django.utils import timezone

from apps.core.tenancy import tenant_context
from apps.cycles.evidence import DocumentIntake, IntakeState
from apps.cycles.scanning import EICAR, FakeScanner
from apps.obligations.models import (
    Document,
    FiscalDocument,
    FiscalRevision,
    RevisionArtifact,
)
from tests.integrations.capture_fixtures import key, xml
from tests.integrations.ciencia_fixtures import CienciaWorld, ciencia_world
from tests.obligations.fiscal_fixtures import COUNTERPART

if TYPE_CHECKING:
    from pathlib import Path

    from django.test.client import _MonkeyPatchedWSGIResponse
    from pytest_django.fixtures import SettingsWrapper

pytestmark = pytest.mark.django_db(transaction=True)

ADMITTED = datetime(2026, 9, 26, 3, tzinfo=UTC)
NOTHING_REGISTERED = " Nenhum registro fiscal foi criado."
NOTHING_STORED = " Nenhum arquivo foi guardado."
DECLARATION = re.compile(rb"^<\?xml[^>]*\?>")


@pytest.fixture
def world(
    settings: SettingsWrapper, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> CienciaWorld:
    monkeypatch.setattr(timezone, "now", lambda: ADMITTED)
    return ciencia_world(settings, tmp_path, monkeypatch, received=3)


def _declared(encoding: str) -> bytes:
    body = DECLARATION.sub(b"", xml(1)).lstrip()
    return f'<?xml version="1.0" encoding="{encoding}"?>'.encode() + body


def _post(
    world: CienciaWorld, body: bytes, *, scanner: FakeScanner | None = None
) -> _MonkeyPatchedWSGIResponse:
    browser = world.capture.setup.firm()
    browser.raise_request_exception = False
    with patch(
        "apps.obligations.fiscal_ingest.scanner_from_settings",
        return_value=scanner or FakeScanner(),
    ):
        return browser.post(
            f"/ciclos/{world.capture.setup.cycle.pk}/ciencia/{key(1)}/importar-xml/",
            {
                "xml": SimpleUploadedFile(
                    "nota.xml", body, content_type="application/xml"
                )
            },
        )


def _fiscal(world: CienciaWorld) -> tuple[int, object, object]:
    with tenant_context(world.tenant_id):
        document = FiscalDocument.objects.get(pk=world.documents[0].pk)
        return (
            FiscalRevision.objects.count(),
            document.current_revision_id,
            document.summary_only,
        )


def _originals(world: CienciaWorld, body: bytes) -> list[tuple[Document, list[str]]]:
    with tenant_context(world.tenant_id):
        return [
            (
                document,
                list(
                    DocumentIntake.objects.filter(document=document).values_list(
                        "quarantine_key", flat=True
                    )
                ),
            )
            for document in Document.objects.filter(
                client_id=world.capture.link.client_id,
                sha256=sha256(body).hexdigest(),
            )
        ]


def _one(world: CienciaWorld, body: bytes) -> tuple[Document, list[str]]:
    originals = _originals(world, body)
    assert len(originals) == 1, originals
    return originals[0]


def _states(world: CienciaWorld, body: bytes) -> list[str]:
    with tenant_context(world.tenant_id):
        return list(
            DocumentIntake.objects.filter(
                document__sha256=sha256(body).hexdigest()
            ).values_list("state", flat=True)
        )


def _private_and_unaccepted(world: CienciaWorld, document: Document) -> None:
    assert (document.portal_visible, document.client_upload) == (False, False)
    with tenant_context(world.tenant_id):
        assert not RevisionArtifact.objects.filter(document=document).exists()


FORBIDDEN = (
    "O XML contém DTD, entidades ou referências externas, que não são aceitas."
    + NOTHING_REGISTERED
)
ENCODING = (
    "O XML declara uma codificação de caracteres não suportada." + NOTHING_REGISTERED
)
PARSER = {
    "dtd": (
        b'<?xml version="1.0"?><!DOCTYPE nfeProc>'
        + DECLARATION.sub(b"", xml(1)).lstrip(),
        FORBIDDEN,
    ),
    "unknown-codec": (_declared("x-desconhecida"), ENCODING),
    "multibyte-codec": (_declared("Shift_JIS"), ENCODING),
    "malformed": (xml(1)[:-24], "O XML está malformado." + NOTHING_REGISTERED),
}


@pytest.mark.parametrize("case", list(PARSER))
def test_a_parser_refusal_is_a_typed_pt_br_page(world: CienciaWorld, case: str) -> None:
    body, message = PARSER[case]
    before = _fiscal(world)
    response = _post(world, body)
    assert response.status_code == 422, response.status_code
    text = response.content.decode()
    assert message in text
    assert "unsupported_encoding" not in text
    assert "dtd_forbidden" not in text
    assert _fiscal(world) == before
    assert world.calls() == []


def test_the_writer_environment_refusal_has_its_own_wording(
    world: CienciaWorld,
) -> None:
    with tenant_context(world.tenant_id):
        FiscalDocument.objects.filter(pk=world.documents[0].pk).update(
            environment="producao"
        )
    before = _fiscal(world)
    response = _post(world, xml(1))
    assert response.status_code == 422, response.status_code
    text = response.content.decode()
    assert (
        "O XML foi emitido em outro ambiente (tpAmb) que o desta chave."
        + NOTHING_REGISTERED
    ) in text
    assert "environment_mismatch" not in text
    assert _fiscal(world) == before


@pytest.mark.parametrize("case", ["scanner-off", "too-large"])
def test_a_no_storage_refusal_keeps_nothing(
    world: CienciaWorld, settings: SettingsWrapper, case: str
) -> None:
    if case == "scanner-off":
        settings.CLAMAV_ENABLED = False
        message = (
            "A verificação antivírus exigida pela empresa está desligada."
            + NOTHING_STORED
        )
    else:
        settings.PORTAL_UPLOAD_MAX_BYTES = 64
        message = "O arquivo excede o tamanho máximo aceito." + NOTHING_STORED
    before = _fiscal(world)
    response = _post(world, xml(1))
    assert response.status_code == 422, response.status_code
    assert message in response.content.decode()
    assert _originals(world, xml(1)) == []
    assert _fiscal(world) == before
    assert world.calls() == []


THREAT = DECLARATION.sub(b"", xml(1)).replace(
    b"<nfeProc", b"<!-- " + EICAR + b" --><nfeProc", 1
)
PENDING_OR_UNAVAILABLE = frozenset(
    {IntakeState.RECEIVED, IntakeState.QUARANTINED, IntakeState.SCAN_UNAVAILABLE}
)
RETAINED = {
    "threat": (
        b'<?xml version="1.0"?>' + THREAT,
        FakeScanner(),
        frozenset({IntakeState.REJECTED_MALWARE}),
        "A verificação antivírus detectou uma ameaça; o arquivo ficou retido de "
        "forma privada." + NOTHING_REGISTERED,
    ),
    "scan-unavailable": (
        xml(1),
        FakeScanner(down=True),
        PENDING_OR_UNAVAILABLE,
        "A verificação antivírus ainda não terminou ou está indisponível; o "
        "arquivo ficou retido de forma privada. Tente novamente mais tarde."
        + NOTHING_REGISTERED,
    ),
}


@pytest.mark.parametrize("case", list(RETAINED))
def test_a_scan_that_is_not_clean_keeps_the_original_private_and_says_why(
    world: CienciaWorld, case: str
) -> None:
    body, scanner, states, message = RETAINED[case]
    assert EICAR not in xml(1)
    before = _fiscal(world)
    response = _post(world, body, scanner=scanner)
    assert response.status_code == 422, response.status_code
    assert message in response.content.decode()
    (state,) = _states(world, body)
    assert state in states, state
    document, _ = _one(world, body)
    _private_and_unaccepted(world, document)
    assert _fiscal(world) == before
    assert world.calls() == []


EXECUTABLE = b"MZ\x90\x00\x03" + b"\x00" * 60
REFUSED_TYPE = (
    "O arquivo não é um XML aceito e ficou retido de forma privada."
    + NOTHING_REGISTERED
)


def test_a_refused_type_commits_its_one_retained_original_with_its_object(
    world: CienciaWorld,
) -> None:
    before = _fiscal(world)
    for _ in range(2):
        response = _post(world, EXECUTABLE)
        assert response.status_code == 422, response.status_code
        assert REFUSED_TYPE in response.content.decode()
        document, keys = _one(world, EXECUTABLE)
        assert _states(world, EXECUTABLE) == [IntakeState.REJECTED_TYPE]
        assert len(keys) == 1
        assert default_storage.exists(keys[0])
        _private_and_unaccepted(world, document)
    assert _fiscal(world) == before
    assert world.calls() == []


def test_a_clean_wrong_recipient_original_stays_private_and_unaccepted(
    world: CienciaWorld,
) -> None:
    body = xml(1, recipient=COUNTERPART)
    before = _fiscal(world)
    response = _post(world, body)
    assert response.status_code == 422, response.status_code
    assert (
        "O XML deve corresponder a esta chave, cliente destinatario e periodo."
        in response.content.decode()
    )
    document, _ = _one(world, body)
    _private_and_unaccepted(world, document)
    assert _fiscal(world) == before
    assert world.calls() == []
