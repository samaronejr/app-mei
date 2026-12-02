"""Assertion reds for the owner's revised AXRM-022 contract of 2026-11-15.

These use the already implemented services and native HTTP boundaries. Missing
symbols, fixture guards, and collection errors are not evidence for this revision.
The expiry and rate-history cases also retain working behavior as regression tests.
"""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING
from unittest.mock import patch

import pytest
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.utils import timezone

from apps.core.tenancy import tenant_context
from apps.cycles.effects.build import BuildError
from apps.cycles.models import ActionProposal
from apps.cycles.scanning import FakeScanner
from apps.cycles.services.approvals import approve
from apps.obligations.models import FiscalDocument, FiscalRevision
from tests.integrations.capture_fixtures import START, key, xml
from tests.integrations.ciencia_fixtures import (
    CienciaWorld,
    ciencia_world,
    register_ciencia,
)
from tests.integrations.test_ciencia import fiscal_dates
from tests.obligations.fiscal_fixtures import COUNTERPART

if TYPE_CHECKING:
    from pathlib import Path

    from django.test.client import _MonkeyPatchedWSGIResponse
    from pytest_django.fixtures import SettingsWrapper

pytestmark = pytest.mark.django_db(transaction=True)

# The issue date is 2026-09-15. Its tenth following calendar day is September 25
# in Sao Paulo; the date becomes inadmissible at this exclusive UTC boundary.
ADMISSION_END = datetime(2026, 9, 26, 3, tzinfo=UTC)
NEAR_END = datetime(2026, 9, 24, 12, tzinfo=UTC)
POLICY_NOTE = "OG-R6: cliente com operacoes abrangidas pelo Anexo II do SINIEF 07/05."


@pytest.fixture
def world(
    settings: SettingsWrapper, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> CienciaWorld:
    register_ciencia(monkeypatch)
    return ciencia_world(settings, tmp_path, monkeypatch, received=3)


def test_expired_summary_has_a_working_private_xml_import_instead_of_late_ciencia(
    world: CienciaWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: ADMISSION_END)
    cycle = world.capture.setup.cycle
    path = f"/ciclos/{cycle.pk}/ciencia/{key(1)}/importar-xml/"
    client = world.capture.setup.firm()
    response = client.get(path)
    assert response.status_code == 200
    with patch(
        "apps.obligations.fiscal_ingest.scanner_from_settings",
        return_value=FakeScanner(),
    ):
        imported = client.post(
            path,
            {
                "xml": SimpleUploadedFile(
                    "nota.xml", xml(1), content_type="application/xml"
                )
            },
        )
    assert imported.status_code == 302
    with tenant_context(world.tenant_id):
        document = world.documents[0]
        document.refresh_from_db()
        assert document.summary_only is False
        # The identity's first acquisition stands; the head is the staff import.
        assert (document.source, document.provider) == ("captura", "focus")
        assert getattr(document, "current_origin", None) == "importacao_equipe"
    assert world.calls() == []


# 22-05 date basis: only an attributable authorization protocol replaces the
# conservative issue date (keys, authorizing status and an aware instant all agree).
PROTOCOLS = {
    "attributable": (1, "100", "2026-09-16T08:00:00-03:00"),
    "another-key": (2, "100", "2026-09-16T08:00:00-03:00"),
    "not-authorizing": (1, "110", "2026-09-16T08:00:00-03:00"),
    "naive-instant": (1, "100", "2026-09-16T08:00:00"),
}


@pytest.mark.parametrize("protocol", list(PROTOCOLS))
def test_an_imported_xml_records_authorization_only_from_an_attributable_protocol(
    world: CienciaWorld, monkeypatch: pytest.MonkeyPatch, protocol: str
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: ADMISSION_END)
    stamped, status, instant = PROTOCOLS[protocol]
    # The fixture's protocol is bound to key 1 in the invoice's environment.
    original = f"<infProt><tpAmb>2</tpAmb><chNFe>{key(1)}</chNFe><cStat>100</cStat>"
    body = xml(1)
    assert original.encode() in body
    body = body.replace(
        original.encode(),
        (
            f"<infProt><tpAmb>2</tpAmb><chNFe>{key(stamped)}</chNFe>"
            f"<dhRecbto>{instant}</dhRecbto><cStat>{status}</cStat>"
        ).encode(),
    )
    cycle = world.capture.setup.cycle
    path = f"/ciclos/{cycle.pk}/ciencia/{key(1)}/importar-xml/"
    with patch(
        "apps.obligations.fiscal_ingest.scanner_from_settings",
        return_value=FakeScanner(),
    ):
        imported = world.capture.setup.firm().post(
            path,
            {
                "xml": SimpleUploadedFile(
                    "nota.xml", body, content_type="application/xml"
                )
            },
        )
    assert imported.status_code == 302
    verified = protocol == "attributable"
    with tenant_context(world.tenant_id):
        document = world.documents[0]
        document.refresh_from_db()
        revision = document.current_revision
        assert revision is not None
        recorded = revision.provenance.get("authorized_on")
        dates = fiscal_dates().CienciaDates.from_document(document)
    assert recorded == ("2026-09-16" if verified else None)
    assert dates.deadline_basis == ("authorization" if verified else "issue_date")
    assert world.calls() == []


def _post_import(
    world: CienciaWorld,
    body: bytes,
    *,
    index: int = 1,
    environment: str | None = None,
) -> _MonkeyPatchedWSGIResponse:
    """POST one XML to a key's import route; server errors become a response."""
    cycle = world.capture.setup.cycle
    client = world.capture.setup.firm()
    client.raise_request_exception = False
    data: dict[str, object] = {
        "xml": SimpleUploadedFile("nota.xml", body, content_type="application/xml")
    }
    if environment is not None:
        data["environment"] = environment
    with patch(
        "apps.obligations.fiscal_ingest.scanner_from_settings",
        return_value=FakeScanner(),
    ):
        return client.post(
            f"/ciclos/{cycle.pk}/ciencia/{key(index)}/importar-xml/", data
        )


@pytest.mark.parametrize("variant", ["another-key", "another-recipient"])
def test_an_xml_for_another_key_or_recipient_registers_nothing(
    world: CienciaWorld, monkeypatch: pytest.MonkeyPatch, variant: str
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: ADMISSION_END)
    body = xml(2) if variant == "another-key" else xml(1, recipient=COUNTERPART)
    response = _post_import(world, body)
    assert response.status_code == 422, response.status_code
    with tenant_context(world.tenant_id):
        document = world.documents[0]
        document.refresh_from_db()
        assert document.summary_only is True
    assert world.calls() == []


def test_the_import_completes_outside_the_request_transaction(
    world: CienciaWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    """FakeScanner asserts no open transaction; the response must still redirect."""
    monkeypatch.setattr(timezone, "now", lambda: ADMISSION_END)
    response = _post_import(world, xml(1))
    assert response.status_code == 302, response.status_code
    with tenant_context(world.tenant_id):
        document = world.documents[0]
        document.refresh_from_db()
        assert document.summary_only is False


# 22-05 REJECT blocker 2, import half: a selected environment is a deliberate
# choice and never a default; the invoice's own tpAmb is proved by the writer.
def _twin(world: CienciaWorld, index: int, environment: str) -> None:
    """Setup only: the same received key also known in another environment."""
    with tenant_context(world.tenant_id):
        twin = FiscalDocument.objects.get(pk=world.documents[index - 1].pk)
        twin.pk = None
        twin._state.adding = True
        twin.environment = environment
        twin.current_revision = None
        twin.save()


def _unchanged(world: CienciaWorld, index: int, revisions: int) -> None:
    with tenant_context(world.tenant_id):
        document = world.documents[index - 1]
        document.refresh_from_db()
        assert document.summary_only is True
        assert FiscalRevision.objects.count() == revisions
    assert world.calls() == []


def _revisions(world: CienciaWorld) -> int:
    with tenant_context(world.tenant_id):
        return FiscalRevision.objects.count()


def test_several_environments_open_on_a_blank_required_choice(
    world: CienciaWorld,
) -> None:
    _twin(world, 1, "producao")
    cycle = world.capture.setup.cycle
    response = world.capture.setup.firm().get(
        f"/ciclos/{cycle.pk}/ciencia/{key(1)}/importar-xml/"
    )
    assert response.status_code == 200
    select = re.search(
        r'(<select name="environment"[^>]*>)(.*?)</select>',
        response.content.decode(),
        re.DOTALL,
    )
    assert select is not None
    assert " required" in select.group(1)
    options = re.findall(r'<option value="([^"]*)"( selected)?>', select.group(2))
    assert options == [("", " selected"), ("fake", ""), ("producao", "")]


def test_several_environments_refuse_a_blank_choice_and_register_nothing(
    world: CienciaWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: ADMISSION_END)
    _twin(world, 1, "producao")
    revisions = _revisions(world)
    response = _post_import(world, xml(1))
    assert response.status_code == 422, response.status_code
    assert "Selecione o ambiente desta chave." in response.content.decode()
    _unchanged(world, 1, revisions)


def test_one_environment_shows_a_refused_choice_in_its_hidden_branch(
    world: CienciaWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: ADMISSION_END)
    revisions = _revisions(world)
    response = _post_import(world, xml(1), environment="producao")
    assert response.status_code == 422, response.status_code
    text = response.content.decode()
    assert 'type="hidden" name="environment"' in text
    assert re.search(r'<div role="alert"><ul class="errorlist', text), text
    _unchanged(world, 1, revisions)


def test_a_real_target_refuses_an_xml_issued_in_another_environment(
    world: CienciaWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: ADMISSION_END)
    with tenant_context(world.tenant_id):
        FiscalDocument.objects.filter(pk=world.documents[1].pk).update(
            environment="producao"
        )
    revisions = _revisions(world)
    # The fixture invoice is tpAmb 2 (homologacao); the only target is producao.
    response = _post_import(world, xml(2), index=2)
    assert response.status_code == 422, response.status_code
    _unchanged(world, 2, revisions)


# 22-06b: an exact batch's legal window, on the Focus effect the fixture registered.


def test_each_frozen_key_carries_the_conservative_admission_deadline(
    world: CienciaWorld,
) -> None:
    proposal = world.proposal()
    rows = json.loads(bytes(proposal.manifest_bytes))["payload"]["document_details"]
    assert {row["admission_deadline"] for row in rows} == {"2026-09-25"}
    assert {row["deadline_basis"] for row in rows} == {"issue_date"}
    assert {row["chave"] for row in rows} == {key(1), key(2), key(3)}


@pytest.mark.parametrize(
    "now",
    [NEAR_END, ADMISSION_END - timedelta(microseconds=1)],
    ids=["near-end", "last-local-instant"],
)
def test_a_pending_batch_expires_with_its_legal_window(
    world: CienciaWorld, monkeypatch: pytest.MonkeyPatch, now: datetime
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: now)
    assert world.proposal().expires_at == ADMISSION_END
    assert world.calls() == []


def test_naive_fiscal_expiry_is_a_boundary_refusal_before_calendar_math(
    world: CienciaWorld,
) -> None:
    naive = (START + timedelta(hours=72)).replace(tzinfo=None)
    result = world.attempt(expires_at=naive)
    assert isinstance(result, ValidationError), result
    assert result.messages == [
        "Informe uma validade futura e um início anterior ao vencimento."
    ]
    with tenant_context(world.tenant_id):
        stored = ActionProposal.objects.filter(action_kind="fiscal_manifestation")
        assert not stored.exists()


def test_a_summary_past_ten_days_is_refused_at_proposal_without_any_call(
    world: CienciaWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: ADMISSION_END)
    result = world.attempt()
    assert isinstance(result, BuildError), result
    assert result.code == "ciencia_window_expired"
    assert world.calls() == []


def test_approval_rechecks_the_legal_window_before_accepting_the_batch(
    world: CienciaWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NEAR_END)
    proposal = world.proposal()
    monkeypatch.setattr(timezone, "now", lambda: ADMISSION_END)
    with tenant_context(world.tenant_id):
        decision = approve(
            world.graph.actor, proposal.pk, expected_version=proposal.version
        )
    assert decision.proposal.invalidation_reasons == ["proposal_expired"]
    assert not decision.executable
    assert world.calls() == []
