"""Assertion reds for the owner's revised AXRM-022 contract of 2026-11-15.

These use the already implemented services and native HTTP boundaries. Missing
symbols, fixture guards, and collection errors are not evidence for this revision.
The expiry and rate-history cases also retain working behavior as regression tests.
"""

from __future__ import annotations

import json
import re
import sys
from datetime import UTC, date, datetime, timedelta
from functools import partial
from html import unescape
from io import StringIO
from typing import TYPE_CHECKING, cast
from unittest.mock import patch
from uuid import uuid4

import pytest
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.db import connection, transaction
from django.http import Http404, HttpResponse
from django.test import Client, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import User
from apps.audit.models import Event as AuditEvent
from apps.clients.models import Engagement
from apps.core.tenancy import tenant_context
from apps.cycles.effects.build import BuildError
from apps.cycles.effects.executors import execute
from apps.cycles.errors import IllegalTransition, VersionConflict
from apps.cycles.models import (
    ActionExecution,
    ActionProposal,
    CycleEvent,
    ExceptionInternal,
    ExceptionState,
    InternalNote,
    ServiceCycle,
)
from apps.cycles.models import (
    Exception as CycleException,
)
from apps.cycles.scanning import FakeScanner
from apps.cycles.services.approvals import approve, revalidate
from apps.cycles.services.cycle import open_cycle
from apps.cycles.services.exceptions import open_exception, transition_exception
from apps.integrations import call_dispatch, call_protocol, provider_journal
from apps.integrations.call_models import CallState, ProviderCall, ProviderEffectBarrier
from apps.integrations.ciencia_models import CienciaRecord
from apps.integrations.focus.capture import synchronize
from apps.integrations.focus.capture_lock import SharedTokenRateLimiter
from apps.integrations.focus.capture_wire import company_token
from apps.integrations.focus.ciencia_work import entry_for, refresh_fiscal_dates
from apps.integrations.journal_schema import JournalError
from apps.integrations.models import ClientProviderLink, IntegrationIssue, IssueReason
from apps.obligations.models import FiscalDocument, FiscalRevision
from apps.tenants.models import Membership, TenantRole
from tests.authz.test_support_grant import _grant_for, _session_for, _staff
from tests.briefing.provider_fixtures import second_client
from tests.cycles.approval_fixtures import approval_graph
from tests.cycles.cycle_fixtures import PERIOD
from tests.fakes.focus import FakeFocus
from tests.fakes.provider import Reply
from tests.integrations.capture_fixtures import START, item, key, page, xml
from tests.integrations.ciencia_fixtures import (
    FOLLOW_UP,
    CienciaWorld,
    accepted,
    ciencia_world,
    install_ciencia,
    outcome,
    provider_state,
    register_ciencia,
    resolution,
    worker,
)
from tests.integrations.ciencia_restore_support import snapshot
from tests.integrations.test_ciencia import _professional_annex_ii, fiscal_dates
from tests.obligations.fiscal_fixtures import COUNTERPART

if TYPE_CHECKING:
    from pathlib import Path
    from uuid import UUID

    from django.test.client import _MonkeyPatchedWSGIResponse
    from pytest_django.fixtures import DjangoAssertNumQueries, SettingsWrapper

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
    install_ciencia(monkeypatch)
    monkeypatch.setattr(call_dispatch, "_ISSUED", {})
    return ciencia_world(settings, tmp_path, monkeypatch, received=3)


def test_expired_summary_has_a_working_private_xml_import_instead_of_late_ciencia(
    world: CienciaWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: ADMISSION_END)
    cycle = world.capture.setup.cycle
    path = f"/ciclos/{cycle.pk}/ciencia/{key(1)}/importar-xml/"
    client = world.capture.setup.firm()
    chooser = reverse("proposal-create", args=[cycle.pk]) + "?acao=fiscal_manifestation"
    linked = client.get(chooser)
    assert linked.status_code == 200
    assert f'href="{path}"'.encode() in linked.content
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
    assert decision.proposal.state == "invalidada"
    assert decision.proposal.invalidation_reasons == ["proposal_expired"]
    assert not decision.executable
    assert world.calls() == []


def test_execution_refuses_the_legal_window_before_creating_any_intent(
    world: CienciaWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: NEAR_END)
    proposal = world.approved()
    assert proposal.expires_at == ADMISSION_END
    monkeypatch.setattr(timezone, "now", lambda: ADMISSION_END)
    with tenant_context(world.tenant_id):
        result = execute(
            world.graph.staff, proposal.pk, expected_version=proposal.version
        )
        assert not ActionExecution.objects.filter(proposal=proposal).exists()
    assert result.proposal.state == "invalidada"
    assert not result.executed
    assert world.calls() == []


def test_dispatch_refuses_an_expired_legal_window_before_a_request_or_barrier(
    world: CienciaWorld, settings: SettingsWrapper, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ref :217-:233 (22-11b): the worker's decision lock meets the lapsed window."""
    monkeypatch.setattr(timezone, "now", lambda: NEAR_END)
    world.documents = world.documents[:1]
    proposal = world.queued()
    monkeypatch.setattr(timezone, "now", lambda: ADMISSION_END)
    with FakeFocus((accepted(), provider_state())) as fake:
        settings.FOCUS_FAKE_ORIGIN = fake.origin
        worker().process_batch(world.tenant_id, proposal.pk)
    assert fake.requests == []
    assert world.calls()[0].state == CallState.CANCELLED
    assert world.calls()[0].attempts == 0
    with tenant_context(world.tenant_id):
        assert not ProviderEffectBarrier.objects.exists()


# 22-08: every registration the worker proves owns its per-key duty; a later full XML
# head replaces the conservative date (P4).


def _assessment(world: CienciaWorld, *, annex_ii: bool, legacy_required: bool) -> None:
    """Submit the structured classification to the existing staff-only boundary.

    The legacy required field must never waive a duty. It is included to show the
    current product's defect; the corrected form may safely ignore that old input.
    """
    response = world.capture.setup.firm().post(
        reverse(
            "client-authority-action",
            args=[world.capture.link.client_id, "ciencia", "avaliar_conclusiva"],
        ),
        {
            "expected_version": world.authority.version,
            "conclusive_manifestation_annex_ii": str(annex_ii).lower(),
            "conclusive_manifestation_required": str(legacy_required).lower(),
            "conclusive_manifestation_note": POLICY_NOTE,
        },
    )
    assert response.status_code == 302


def _problem(world: CienciaWorld) -> tuple[CycleException, list[dict[str, object]]]:
    with tenant_context(world.tenant_id):
        problems = list(CycleException.objects.filter(reason_code=FOLLOW_UP))
        assert len(problems) == 1, problems
        internal = ExceptionInternal.objects.get(exception=problems[0])
        return problems[0], internal.manifestation_documents


def _attributable(index: int, day: int = 16) -> bytes:
    """Key `index`'s invoice with its one attributable protocol (September `day`)."""
    bound = f"<infProt><tpAmb>2</tpAmb><chNFe>{key(index)}</chNFe>"
    body = xml(index)
    assert (bound + "<cStat>100</cStat>").encode() in body
    return body.replace(
        bound.encode(),
        (bound + f"<dhRecbto>2026-09-{day}T08:00:00-03:00</dhRecbto>").encode(),
    )


def _record(world: CienciaWorld, index: int) -> CienciaRecord:
    with tenant_context(world.tenant_id):
        return CienciaRecord.objects.get(document_key=key(index))


@pytest.mark.parametrize("reset", [False, True])
def test_every_registered_or_reconciled_key_has_a_duty_despite_legacy_waiver_input(
    world: CienciaWorld, settings: SettingsWrapper, reset: bool
) -> None:
    _assessment(world, annex_ii=False, legacy_required=False)
    world.documents = world.documents[:1]
    proposal = world.queued()
    with FakeFocus(
        (Reply(reset=True) if reset else accepted(), provider_state())
    ) as fake:
        settings.FOCUS_FAKE_ORIGIN = fake.origin
        worker().process_batch(world.tenant_id, proposal.pk)
        if reset:  # 22-10b: a reset POST is reconciled by its exact GET (ref :260-:266)
            assert world.reconcile(world.calls()[0]) is True
    problem, entries = _problem(world)
    assert problem.due_on == date(2026, 12, 15)
    assert entries[0]["deadline"] == "2026-12-15"
    assert entries[0].get("general_deadline") == "2026-12-15"
    assert entries[0].get("required", True) is True
    assert "resolution" in entries[0]
    assert entries[0]["resolution"] is None
    assert problem.client_visible is False


def test_annex_ii_note_uses_the_shortest_deadline_and_displays_the_general_date(
    world: CienciaWorld,
) -> None:
    _assessment(world, annex_ii=True, legacy_required=True)
    world.documents = world.documents[:1]
    proposal = world.registered()
    problem, entries = _problem(world)
    assert problem.due_on == date(2026, 9, 25)
    assert entries[0]["deadline"] == "2026-09-25"
    assert entries[0].get("general_deadline") == "2026-12-14"
    assert entries[0].get("deadline_rule") == "annex_ii_minimum"
    html = world.card(proposal)
    assert "prazo mais curto possivel (Anexo II)" in html
    assert "Prazo geral de 90 dias: 2026-12-14." in html


@pytest.mark.parametrize("owner_form", [False, True], ids=["seeded", "owner-form"])
def test_verified_annex_ii_dates(world: CienciaWorld, owner_form: bool) -> None:
    if owner_form:
        _assessment(world, annex_ii=True, legacy_required=True)
    else:
        _professional_annex_ii(world)
    world.documents = world.documents[:1]
    proposal = world.registered({1: 16})
    problem, (entry,) = _problem(world)
    assert problem.subject_ref == proposal.pk
    assert problem.due_on == date(2026, 9, 26)
    assert entry["authorized_on"] == "2026-09-16"
    assert entry["deadline"] == "2026-09-26"
    assert entry["general_deadline"] == "2026-12-15"
    assert entry["deadline_rule"] == "annex_ii_minimum"
    html = world.card(proposal)
    assert "Autorização: 2026-09-16 · prazo: 2026-09-26." in html
    assert "prazo mais curto possivel (Anexo II)" in html
    assert "Prazo geral de 90 dias: 2026-12-15." in html


def test_absent_authorization_date_uses_the_earlier_issue_date_with_a_clear_label(
    world: CienciaWorld,
) -> None:
    world.documents = world.documents[:1]
    world.registered()
    problem, entries = _problem(world)
    assert problem.due_on == date(2026, 12, 14)
    assert entries[0]["authorized_on"] is None
    assert entries[0].get("deadline_basis") == "issue_date"
    assert entries[0].get("basis_date") == "2026-09-15"
    assert entries[0].get("general_deadline") == "2026-12-14"


def test_next_sync_replaces_the_conservative_date_with_full_xml_authorization(
    world: CienciaWorld, settings: SettingsWrapper
) -> None:
    world.documents = world.documents[:1]
    world.registered()
    before = _record(world, 1)
    stream = world.capture.stream()
    with (
        FakeFocus(
            (page([item(201, index=1, full=True)]), Reply(body=_attributable(1)))
        ) as fake,
        patch(
            "apps.obligations.fiscal_ingest.scanner_from_settings",
            return_value=FakeScanner(),
        ),
    ):
        settings.FOCUS_FAKE_ORIGIN = fake.origin
        run = synchronize(world.tenant_id, stream.pk)
    assert run is not None
    assert run.state == "concluida"
    problem, entries = _problem(world)
    assert problem.due_on == date(2026, 12, 15)
    assert problem.review_on is None
    assert entries[0]["authorized_on"] == "2026-09-16"
    assert entries[0].get("deadline_basis") == "authorization"
    assert _record(world, 1).version == before.version + 1
    assert [request.method for request in fake.requests] == ["GET", "GET"]


# 22-08's head guard (RF-1-RF-6c), re-checked at 22-11b: a stored edit moves one fact
# the capture never moves, or a second client holds the same key, before the observer.
HEADS: dict[str, dict[str, object]] = {
    "dated": {},
    "another-family": {"family": "nfse_nacional"},
    "summary": {"summary_only": True},
    "no-revision": {"current_revision": None},
    "unconfirmed-role": {"role_verification": "divergent"},
    "another-client": {},
}


@pytest.mark.parametrize("head", list(HEADS))
def test_only_a_confirmed_full_nfe_head_of_the_records_client_dates_it(
    world: CienciaWorld, head: str
) -> None:
    world.documents = world.documents[:1]
    world.registered()
    other = second_client(world.graph).client if head == "another-client" else None
    with tenant_context(world.tenant_id):
        document = FiscalDocument.objects.get(pk=world.documents[0].pk)
        prior = document.current_revision
        assert prior is not None
        if other is not None:  # the same invoice, held by another client of the firm
            document.pk, document._state.adding = None, True
            document.client, document.current_revision = other, None
            document.save()
        dated = FiscalRevision.objects.create(
            tenant_id=world.tenant_id,
            client_id=document.client_id,
            document=document,
            source_namespace=prior.source_namespace,
            provider_version="2",
            semantic_digest=prior.semantic_digest,
            fiscal_state=prior.fiscal_state,
            provenance={**prior.provenance, "authorized_on": "2026-09-16"},
        )
        stored = {"summary_only": False, "role_verification": "confirmed"}
        moved = {**stored, "current_revision": dated, **HEADS[head]}
        FiscalDocument.objects.filter(pk=document.pk).update(**moved)
        observed = FiscalDocument.objects.get(pk=document.pk)
        with transaction.atomic():  # the head observer, as the ingest calls it
            refreshed = outcome(lambda: refresh_fiscal_dates(observed))
    assert refreshed is None, refreshed
    day = date(2026, 9, 16) if head == "dated" else None
    assert _record(world, 1).authorized_on == day


@pytest.mark.parametrize(
    "note",
    [
        "Nao obrigatoria para este cliente.",
        "Manifestacao no sistema oficial, sem data nem protocolo.",
        "Confirmada por silencio, embora os 90 dias ainda nao tenham passado.",
    ],
)
def test_free_text_never_closes_unresolved_conclusive_entries(
    world: CienciaWorld, note: str
) -> None:
    world.documents = world.documents[:1]
    world.registered()
    problem, _entries = _problem(world)
    actor = world.capture.setup.graph.actor
    with tenant_context(world.tenant_id):
        handling = outcome(
            lambda: transition_exception(
                actor,
                problem.pk,
                ExceptionState.HANDLING,
                expected_version=problem.version,
            )
        )
        assert isinstance(handling, CycleException), handling
        version = handling.version
        refused = outcome(
            lambda: transition_exception(
                actor,
                problem.pk,
                ExceptionState.RESOLVED,
                expected_version=version,
                note=note,
            )
        )
        # A stored edit empties the entries: free text still never closes (VR-3).
        ExceptionInternal.objects.filter(exception=problem).update(
            manifestation_documents=[]
        )
        emptied = outcome(
            lambda: transition_exception(
                actor,
                problem.pk,
                ExceptionState.RESOLVED,
                expected_version=version,
                note=note,
            )
        )
        problem.refresh_from_db()
    assert isinstance(refused, ValidationError), refused
    assert refused.messages == [
        "Registre a resolução de cada chave com data e protocolo."
    ]
    assert isinstance(emptied, ValidationError), emptied
    assert problem.state == ExceptionState.HANDLING


@pytest.mark.parametrize("reason", ["registered", "retired"])
def test_a_reason_without_a_resolution_validator_still_closes_with_a_note(
    world: CienciaWorld, reason: str
) -> None:
    actor = world.capture.setup.graph.actor
    with tenant_context(world.tenant_id):
        cycle = ServiceCycle.objects.get(pk=world.capture.setup.cycle.pk)
        problem = open_exception(
            "delivery_unknown",
            uuid4(),
            actor=None,
            cycle_id=cycle.pk,
            expected_version=cycle.version,
            owner=actor,
            review_on=date(2026, 9, 21),
        )
        if reason == "retired":  # a stored reason no longer registered (EX-3)
            CycleException.objects.filter(pk=problem.pk).update(
                reason_code="motivo_retirado"
            )
        handling = transition_exception(
            actor, problem.pk, ExceptionState.HANDLING, expected_version=problem.version
        )
        resolved = outcome(
            lambda: transition_exception(
                actor,
                problem.pk,
                ExceptionState.RESOLVED,
                expected_version=handling.version,
                note="Servidor confirmou o envio.",
            )
        )
    assert isinstance(resolved, CycleException), resolved
    assert resolved.state == ExceptionState.RESOLVED


def test_a_started_key_without_a_proven_registration_owns_no_follow_up(
    world: CienciaWorld,
) -> None:
    world.documents = world.documents[:1]
    world.queued()
    world.start(world.calls()[0])
    assert _post_import(world, _attributable(1)).status_code == 302
    # The head observer still verifies the started key's date ...
    assert _record(world, 1).authorized_on == date(2026, 9, 16)
    with tenant_context(world.tenant_id):
        # ... but an unproven registration owns no duty and records no event.
        assert not CycleException.objects.filter(reason_code=FOLLOW_UP).exists()
        assert not CycleEvent.objects.filter(type="ciencia_registrada").exists()


def test_the_follow_up_is_due_at_its_earliest_unresolved_key(
    world: CienciaWorld,
) -> None:
    world.documents = world.documents[:2]
    world.registered()
    before, _entries = _problem(world)
    assert _post_import(world, _attributable(1)).status_code == 302
    problem, entries = _problem(world)
    by_key = {row["chave"]: row for row in entries}
    assert (by_key[key(1)]["deadline"], by_key[key(2)]["deadline"]) == (
        "2026-12-15",
        "2026-12-14",
    )
    assert by_key[key(2)]["authorized_on"] is None
    # Due at the earliest unresolved deadline; one key's date is still unverified.
    assert (problem.due_on, problem.review_on) == (
        date(2026, 12, 14),
        date(2026, 9, 20),
    )
    assert problem.version == before.version + 1


@pytest.mark.parametrize("later", ["same-day", "no-day"])
def test_a_later_head_keeps_the_verified_day(
    world: CienciaWorld, settings: SettingsWrapper, later: str
) -> None:
    world.documents = world.documents[:1]
    world.registered()
    assert _post_import(world, _attributable(1)).status_code == 302
    verified = _record(world, 1)
    _problem_before, entries_before = _problem(world)
    body = _attributable(1) if later == "same-day" else xml(1)
    with (
        FakeFocus((page([item(201, index=1, full=True)]), Reply(body=body))) as fake,
        patch(
            "apps.obligations.fiscal_ingest.scanner_from_settings",
            return_value=FakeScanner(),
        ),
    ):
        settings.FOCUS_FAKE_ORIGIN = fake.origin
        run = synchronize(world.tenant_id, world.capture.stream().pk)
    assert run is not None
    assert run.state == "concluida"
    with tenant_context(world.tenant_id):
        head = FiscalDocument.objects.get(pk=world.documents[0].pk).current_revision
        assert head is not None
        assert head.source_namespace == "focus:nfe_recebidas"
    record = _record(world, 1)
    assert (record.authorized_on, record.version) == (
        date(2026, 9, 16),
        verified.version,
    )
    assert _problem(world)[1] == entries_before


def test_a_registered_key_whose_cycle_is_gone_is_owned_by_one_client_issue(
    world: CienciaWorld,
) -> None:
    graph = world.graph
    with tenant_context(world.tenant_id):
        decoy = IntegrationIssue.objects.create(
            tenant=graph.tenant,
            client=graph.client,
            reason=IssueReason.CHAMADA_PROVEDOR_INCERTA,
            service="FC-CIE",
            owner=graph.actor,
            review_on=date(2026, 9, 21),
        )
        # The same reason on another service's issue never owns the duty (MZ-4b).
        other = IntegrationIssue.objects.create(
            tenant=graph.tenant,
            client=graph.client,
            reason=FOLLOW_UP,
            service="FC-NFE",
            owner=graph.actor,
            review_on=date(2026, 9, 21),
        )
    _restore_resolution_records(world, (None, None))
    _replay_record_duties()
    with tenant_context(world.tenant_id):
        issues = list(
            IntegrationIssue.objects.filter(reason=FOLLOW_UP, service="FC-CIE")
        )
        assert len(issues) == 1, issues
        issue = issues[0]
        records = list(CienciaRecord.objects.order_by("pk"))
        assert not CycleException.objects.filter(reason_code=FOLLOW_UP).exists()
        assert not CycleEvent.objects.filter(type="ciencia_registrada").exists()
    assert (issue.service, issue.state, issue.client_id) == (
        "FC-CIE",
        "aberta",
        graph.client.pk,
    )
    assert (issue.owner_id, issue.link_id) == (
        graph.engagement.responsible_id,
        world.capture.link.pk,
    )
    assert sorted(issue.evidence_refs) == [str(record.pk) for record in records]
    assert {record.issue_id for record in records} == {issue.pk}
    assert (issue.due_on, issue.review_on) == (date(2026, 12, 14), date(2026, 9, 20))
    # Verifying one key leaves the issue due at the other; verifying both reviews
    # it at the earliest deadline.
    assert _post_import(world, _attributable(1)).status_code == 302
    with tenant_context(world.tenant_id):
        issue.refresh_from_db()
    assert (issue.due_on, issue.review_on) == (date(2026, 12, 14), date(2026, 9, 20))
    assert _post_import(world, _attributable(2), index=2).status_code == 302
    with tenant_context(world.tenant_id):
        issue.refresh_from_db()
        decoy.refresh_from_db()
        other.refresh_from_db()
    assert (issue.due_on, issue.review_on) == (date(2026, 12, 15), date(2026, 12, 15))
    assert issue.version > 1
    assert (decoy.evidence_refs, decoy.version) == ([], 1)
    assert (other.evidence_refs, other.version) == ([], 1)


def test_a_record_in_another_environment_is_never_refreshed(
    world: CienciaWorld,
) -> None:
    world.documents = world.documents[:1]
    world.registered()
    _problem_before, entries_before = _problem(world)
    with tenant_context(world.tenant_id):
        CienciaRecord.objects.update(environment="producao")
    assert _post_import(world, _attributable(1)).status_code == 302
    assert _record(world, 1).authorized_on is None
    assert _problem(world)[1] == entries_before


# 22-09: each key resolves only on its own conclusive evidence. The reference scenarios
# post to the key's own route (22-09c, answer 4); the arms the form never sends stay at
# the service. The worker's own GET verifies each key's day (`_verified`).

OFFICIAL = {
    "outcome": "official_event",
    "event": "confirmacao",
    "registered_on": "2026-09-20",
    "protocol": "135000000000001",
}
SILENCE = {
    "outcome": "silence",
    "absence_attested": "true",
    "absence_source": "Consulta oficial de eventos desta chave",
    "absence_checked_at": "2026-12-16T08:00:00-03:00",
}
AFTER_DEADLINE = datetime(2026, 12, 16, 12, tzinfo=UTC)
OFFICIAL_REFUSED = "Informe o evento conclusivo, a data e o protocolo oficial."
ABSENCE_REFUSED = (
    "Ateste a ausência de evento conclusivo e informe a fonte "
    "oficial consultada e a data e hora da verificação."
)


def _verified(world: CienciaWorld, keys: int = 1) -> ActionProposal:
    """Register `keys` keys; key i's GET verifies its authorization on Sept. 15 + i."""
    world.documents = world.documents[:keys]
    return world.registered({index: 15 + index for index in range(1, keys + 1)})


def _written(world: CienciaWorld) -> list[object]:
    """Everything a resolution writes: exceptions, entries, records, issues, events."""
    with tenant_context(world.tenant_id):
        exceptions = CycleException.objects.order_by("pk")
        internals = ExceptionInternal.objects.order_by("pk")
        records = CienciaRecord.objects.order_by("pk")
        issues = IntegrationIssue.objects.order_by("pk")
        return [
            list(exceptions.values_list("state", "version", "due_on", "review_on")),
            list(internals.values_list("manifestation_documents", flat=True)),
            list(records.values_list("resolution", "resolved_by", "resolved_at")),
            list(records.values_list("version", flat=True)),
            list(issues.values_list("state", "version", "due_on", "evidence_refs")),
            CycleEvent.objects.count(),
            AuditEvent.objects.count(),
        ]


def _resolution_path(proposal: ActionProposal, index: int) -> str:
    # An HTTP assertion can prove the new command absent without a missing URL-name
    # exception preventing the test body from reaching its acceptance assertion.
    return f"/acoes/{proposal.pk}/manifestacao-conclusiva/{key(index)}/"


def _post(  # noqa: PLR0913 - the route's own inputs
    world: CienciaWorld,
    proposal: ActionProposal,
    index: int,
    evidence: dict[str, str],
    *,
    version: int | None,
    browser: Client | None = None,
) -> HttpResponse:
    """POST key `index`'s evidence to its own route; never a provider write (P2)."""
    session = browser or world.capture.setup.firm()
    session.raise_request_exception = False
    data = evidence if version is None else {"expected_version": version, **evidence}
    response = world.quietly(
        lambda: session.post(_resolution_path(proposal, index), data), scoped=False
    )
    assert isinstance(response, HttpResponse), response
    return response


def _says(response: HttpResponse | _MonkeyPatchedWSGIResponse) -> str:
    return unescape(response.content.decode())


def test_each_entry_resolves_separately_and_the_exception_tracks_unresolved_dates(
    world: CienciaWorld,
) -> None:
    proposal = _verified(world, 3)
    actor = world.graph.actor
    for index in range(1, 4):
        problem, _entries = _problem(world)
        evidence = {**OFFICIAL, "protocol": f"13500000000000{index}"}
        resolved = _post(world, proposal, index, evidence, version=problem.version)
        assert resolved.status_code == 302, resolved.status_code
        assert resolved["Location"] == reverse("approval-card", args=[proposal.pk])
        problem, entries = _problem(world)
        row = next(entry for entry in entries if entry["chave"] == key(index))
        assert row.get("resolution") == evidence
        if index < 3:
            assert problem.state in {ExceptionState.OPEN, ExceptionState.HANDLING}
            assert problem.due_on == date(2026, 12, 15 + index)
        else:
            assert problem.state == ExceptionState.RESOLVED
        if index == 1:
            # Key 1 resolved, keys 2 and 3 not: free text still cannot close the
            # follow-up, and key 1 refuses a second resolution.
            with tenant_context(world.tenant_id):
                handling = transition_exception(
                    actor,
                    problem.pk,
                    ExceptionState.HANDLING,
                    expected_version=problem.version,
                )
                closed = outcome(
                    partial(
                        transition_exception,
                        actor,
                        problem.pk,
                        ExceptionState.RESOLVED,
                        expected_version=handling.version,
                        note="Somente a primeira chave foi resolvida.",
                    )
                )
            assert isinstance(closed, ValidationError), closed
            twice = _post(world, proposal, 1, OFFICIAL, version=handling.version)
            assert twice.status_code == 422, twice.status_code
            assert "Esta chave já possui uma resolução registrada." in _says(twice)
    closed_again = _post(world, proposal, 2, OFFICIAL, version=problem.version)
    assert closed_again.status_code == 422, closed_again.status_code
    assert "Esta pendência já foi encerrada." in _says(closed_again)
    with tenant_context(world.tenant_id):
        events = CycleEvent.objects.filter(type="exception.entry_resolved")
        payloads = [event.payload for event in events.order_by("pk")]
    assert payloads == [
        {
            "exception_id": str(problem.pk),
            "entry_ordinal": ordinal,
            "outcome": "official_event",
        }
        for ordinal in range(1, 4)
    ]


@pytest.mark.parametrize(
    "invalid",
    [
        ("registered_on", ""),
        ("registered_on", "2026-09-21"),
        ("registered_on", "2026-09-14"),
        ("protocol", ""),
        ("protocol", "   "),
    ],
)
def test_official_resolution_requires_both_a_past_date_and_a_protocol(
    world: CienciaWorld, invalid: tuple[str, str]
) -> None:
    proposal = _verified(world)
    problem, _entries = _problem(world)
    evidence = {**OFFICIAL, invalid[0]: invalid[1]}
    before = _written(world)
    refused = _post(world, proposal, 1, evidence, version=problem.version)
    assert refused.status_code == 422, refused.status_code
    assert _written(world) == before


@pytest.mark.parametrize(
    "now",
    [START, datetime(2026, 12, 15, 12, tzinfo=UTC)],
    ids=["before-deadline", "on-last-day"],
)
def test_silence_resolution_is_refused_before_the_general_ninety_day_deadline(
    world: CienciaWorld, monkeypatch: pytest.MonkeyPatch, now: datetime
) -> None:
    proposal = _verified(world)
    monkeypatch.setattr(timezone, "now", lambda: now)
    problem, entries = _problem(world)
    assert entries[0]["authorized_on"] == "2026-09-16"
    assert entries[0]["general_deadline"] == "2026-12-15"
    before = _written(world)
    checked = (now - timedelta(hours=1)).isoformat()
    evidence = {**SILENCE, "absence_checked_at": checked}
    refused = _post(world, proposal, 1, evidence, version=problem.version)
    assert refused.status_code == 422, refused.status_code
    assert (
        "O silêncio exige a data de autorização verificada e "
        "o término do prazo geral de 90 dias."
    ) in _says(refused)
    assert _written(world) == before


def test_silence_after_ninety_days_records_confirmation_without_a_provider_write(
    world: CienciaWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    proposal = _verified(world)
    verified = _record(world, 1)
    monkeypatch.setattr(timezone, "now", lambda: AFTER_DEADLINE)
    problem, _entries = _problem(world)
    resolved = _post(world, proposal, 1, SILENCE, version=problem.version)
    assert resolved.status_code == 302, resolved.status_code
    problem, entries = _problem(world)
    assert problem.state == ExceptionState.RESOLVED
    actor = world.graph.actor
    evidence = {
        "outcome": "silence",
        "confirmed_on": "2026-12-15",
        "evidence_kind": "professional_attestation",
        "source": "Consulta oficial de eventos desta chave",
        "checked_at": "2026-12-16T08:00:00-03:00",
        "attested_by": str(actor.pk),
    }
    assert entries[0].get("resolution") == evidence
    record = _record(world, 1)
    assert (record.resolution, record.resolved_by_id, record.resolved_at) == (
        evidence,
        actor.pk,
        AFTER_DEADLINE,
    )
    assert record.version == verified.version + 1


@pytest.mark.parametrize(
    "evidence",
    [
        {},
        {"absence_attested": "true"},
        {
            "absence_attested": "false",
            "absence_source": "Consulta oficial",
            "absence_checked_at": "2026-12-16T08:00:00-03:00",
        },
        {
            "absence_source": "Fonte oficial indisponível; consulta não realizada",
            "absence_checked_at": "2026-12-16T08:00:00-03:00",
        },
        {
            "absence_attested": "true",
            "absence_source": "",
            "absence_checked_at": "2026-12-16T08:00:00-03:00",
        },
        {
            "absence_attested": "true",
            "absence_source": "Consulta anterior ao prazo",
            "absence_checked_at": "2026-10-16T08:00:00-03:00",
        },
        {
            "absence_attested": "true",
            "absence_source": "Consulta futura",
            "absence_checked_at": "2026-12-17T08:00:00-03:00",
        },
        {"absence_attested": "true", "absence_source": "Consulta sem horário"},
        {
            "absence_attested": "true",
            "absence_source": "Consulta no último dia do prazo",
            "absence_checked_at": "2026-12-15T20:00:00-03:00",
        },
    ],
    ids=[
        "bare-outcome",
        "missing-source-time",
        "not-attested",
        "source-unavailable",
        "empty-source",
        "stale",
        "future",
        "missing-checked-time",
        "on-the-deadline-day",
    ],
)
def test_elapsed_time_alone_or_incomplete_absence_evidence_never_closes_a_key(
    world: CienciaWorld, monkeypatch: pytest.MonkeyPatch, evidence: dict[str, str]
) -> None:
    proposal = _verified(world)
    monkeypatch.setattr(timezone, "now", lambda: AFTER_DEADLINE)
    problem, _entries = _problem(world)
    before = _written(world)
    evidence = {"outcome": "silence", **evidence}
    refused = _post(world, proposal, 1, evidence, version=problem.version)
    assert refused.status_code == 422, refused.status_code
    assert _written(world) == before


def test_a_conservative_issue_date_cannot_certify_confirmation_by_silence(
    world: CienciaWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.documents = world.documents[:1]
    proposal = world.registered()
    monkeypatch.setattr(timezone, "now", lambda: AFTER_DEADLINE)
    problem, entries = _problem(world)
    assert entries[0].get("authorized_on") is None
    before = _written(world)
    refused = _post(world, proposal, 1, SILENCE, version=problem.version)
    assert refused.status_code == 422, refused.status_code
    assert _written(world) == before


SERVICE_ONLY = {
    "unknown-event": ({**OFFICIAL, "event": "ciencia"}, OFFICIAL_REFUSED),
    # The form strips a blank protocol before the service sees it.
    "blank-protocol": ({**OFFICIAL, "protocol": "   "}, OFFICIAL_REFUSED),
    "unknown-outcome": ({**OFFICIAL, "outcome": "registro"}, OFFICIAL_REFUSED),
    "extra-official-key": ({**OFFICIAL, "note": "a mais"}, OFFICIAL_REFUSED),
    "long-protocol": ({**OFFICIAL, "protocol": "1" * 129}, OFFICIAL_REFUSED),
    "unparseable-date": (
        {**OFFICIAL, "registered_on": "20/09/2026"},
        "Informe uma data válida para o evento registrado.",
    ),
    "extra-silence-key": ({**SILENCE, "protocol": "1"}, ABSENCE_REFUSED),
    "long-source": ({**SILENCE, "absence_source": "x" * 501}, ABSENCE_REFUSED),
    "naive-check": (
        {**SILENCE, "absence_checked_at": "2026-12-16T08:00:00"},
        "A verificação deve ser posterior ao prazo de 90 dias e não futura.",
    ),
    "unparseable-check": (
        {**SILENCE, "absence_checked_at": "16/12/2026 08:00"},
        "Informe a data e hora da consulta oficial.",
    ),
}


@pytest.mark.parametrize("case", list(SERVICE_ONLY))
def test_the_service_refuses_evidence_its_form_never_sends(
    world: CienciaWorld, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    evidence, message = SERVICE_ONLY[case]
    proposal = _verified(world)
    monkeypatch.setattr(timezone, "now", lambda: AFTER_DEADLINE)
    problem, _entries = _problem(world)
    before = _written(world)
    refused = world.resolve(proposal, 1, evidence, version=problem.version)
    assert isinstance(refused, ValidationError), refused
    assert refused.messages == [message]
    assert _written(world) == before


def test_the_service_stores_trimmed_evidence(
    world: CienciaWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    proposal = _verified(world, 2)
    official = world.resolve(
        proposal,
        1,
        {**OFFICIAL, "registered_on": "20260920", "protocol": " 135000000000001 "},
        version=_problem(world)[0].version,
    )
    assert isinstance(official, CycleException), official
    monkeypatch.setattr(timezone, "now", lambda: datetime(2026, 12, 17, 12, tzinfo=UTC))
    silence = world.resolve(
        proposal,
        2,
        {
            **SILENCE,
            "absence_source": "  Consulta oficial  ",
            "absence_checked_at": "2026-12-17T08:00:00-03:00",
        },
        version=_problem(world)[0].version,
    )
    assert isinstance(silence, CycleException), silence
    assert [row["resolution"] for row in _problem(world)[1]] == [
        OFFICIAL,
        {
            "outcome": "silence",
            "confirmed_on": "2026-12-16",
            "evidence_kind": "professional_attestation",
            "source": "Consulta oficial",
            "checked_at": "2026-12-17T08:00:00-03:00",
            "attested_by": str(world.graph.actor.pk),
        },
    ]


def test_an_entry_resolution_is_fenced_by_portfolio_version_and_key(
    world: CienciaWorld,
) -> None:
    proposal = _verified(world, 2)
    problem, _entries = _problem(world)
    with tenant_context(world.tenant_id):
        cycle = ServiceCycle.objects.get(pk=problem.cycle_id)
        # A newer exception on the same subject, for another reason.
        decoy = open_exception(
            "delivery_unknown",
            proposal.pk,
            actor=None,
            cycle_id=cycle.pk,
            expected_version=cycle.version,
            owner=world.graph.actor,
            review_on=date(2026, 9, 21),
        )
    outsider = User.objects.create_user(email="outsider@ciencia.test")
    Membership.objects.create(
        tenant=world.graph.tenant, user=outsider, role=TenantRole.STAFF_ACCOUNTANT
    )
    before = _written(world)
    refused = [
        world.resolve(proposal, 1, OFFICIAL, version=problem.version, actor=outsider),
        world.resolve(proposal, 1, OFFICIAL, version=problem.version - 1),
        world.resolve(proposal, 9, OFFICIAL, version=problem.version),
    ]
    assert [type(refusal) for refusal in refused] == [Http404, VersionConflict, Http404]
    assert _written(world) == before
    resolved = world.resolve(proposal, 1, OFFICIAL, version=problem.version)
    assert isinstance(resolved, CycleException), resolved
    assert (resolved.pk, resolved.state) == (problem.pk, ExceptionState.OPEN)
    with tenant_context(world.tenant_id):
        decoy.refresh_from_db()
    assert (decoy.state, decoy.version) == (ExceptionState.OPEN, 1)


def test_a_capability_lapse_inside_the_lock_refuses_and_writes_nothing(
    world: CienciaWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    proposal = _verified(world, 2)
    problem, _entries = _problem(world)
    module, actor = resolution(), world.graph.actor
    checked = module.check_version

    def then_lapse(actual: int, expected: int) -> None:
        # The actor's seat lapses after the version check, inside the command's lock.
        checked(actual, expected)
        Membership.objects.filter(tenant_id=world.tenant_id, user=actor).update(
            is_active=False
        )

    monkeypatch.setattr(module, "check_version", then_lapse)
    before = _written(world)
    refused = world.resolve(proposal, 1, OFFICIAL, version=problem.version)
    assert isinstance(refused, PermissionDenied), refused
    assert _written(world) == before


def test_a_key_proven_after_its_follow_up_closed_resolves_on_the_newer_one(
    world: CienciaWorld,
) -> None:
    world.documents = world.documents[:2]
    proposal = world.queued()
    chave = {row.current_revision_id: row.document_key for row in world.documents}
    first, second = sorted(world.calls(), key=lambda row: chave[row.fiscal_revision_id])
    world.register(first)
    closed = world.resolve(proposal, 1, OFFICIAL, version=_problem(world)[0].version)
    assert isinstance(closed, CycleException), closed
    assert closed.state == ExceptionState.RESOLVED
    world.register(second)
    with tenant_context(world.tenant_id):
        followups = CycleException.objects.filter(reason_code=FOLLOW_UP)
        states = list(followups.order_by("pk").values_list("pk", "state", "version"))
    assert [state for _pk, state, _version in states] == ["resolvida", "aberta"]
    # The card shows the newer follow-up: key 1's resolution beside key 2's form (CV-6).
    rows = _keys(world.card(proposal))
    assert list(rows) == [key(1), key(2)]
    assert "Resolução registrada" in rows[key(1)]
    assert ("<form" in rows[key(1)], "<form" in rows[key(2)]) == (False, True)
    resolved = world.resolve(proposal, 2, OFFICIAL, version=states[1][2])
    assert isinstance(resolved, CycleException), resolved
    assert (resolved.pk, resolved.state) == (states[1][0], ExceptionState.RESOLVED)


def _keys(html: str) -> dict[str, str]:
    """Each key's block in the card's follow-up, in order."""
    return dict(re.findall(r'data-conclusive-key="(\d+)">(.*?)</li>', html, re.DOTALL))


def test_the_route_refuses_outsiders_visitors_stale_versions_and_unknown_keys(
    world: CienciaWorld,
) -> None:
    proposal = _verified(world, 2)
    problem, _entries = _problem(world)
    graph, host = world.graph, f"{world.graph.tenant.slug}.localhost"
    outsider = User.objects.create_user(email="outsider@ciencia.test")
    Membership.objects.create(
        tenant=graph.tenant, user=outsider, role=TenantRole.STAFF_ACCOUNTANT
    )
    staff = _staff()
    _grant_for(graph.tenant, graph.actor, staff, client_ids=(graph.client.pk,))
    unassigned, visitor = _session_for(outsider, host), _session_for(staff, host)
    other = approval_graph("ciencia-other-kind")
    owner = _session_for(other.graph.actor, "ciencia-other-kind.localhost")
    incomplete = {"outcome": "official_event"}
    before = _written(world)
    responses = [
        _post(
            world, proposal, 1, OFFICIAL, version=problem.version, browser=unassigned
        ),
        # The view's own fence answers 404 before any form page (VW-6) ...
        _post(world, proposal, 1, incomplete, version=None, browser=unassigned),
        # ... and a support visit, which holds no cycles.operate, 403 (VW-7).
        _post(world, proposal, 1, incomplete, version=None, browser=visitor),
        _post(world, proposal, 1, OFFICIAL, version=problem.version - 1),
        _post(world, proposal, 9, OFFICIAL, version=problem.version),
        # An e-mail notice's card is not a fiscal batch (VW-8).
        _post(world, other.proposal, 1, incomplete, version=None, browser=owner),
    ]
    statuses = [response.status_code for response in responses]
    assert statuses == [404, 404, 403, 409, 404, 404]
    # The support visit's own trail (support.request) is the one audit row written.
    after = _written(world)
    assert (after[:-1], after[-1]) == (before[:-1], cast("int", before[-1]) + 1)


def test_the_card_offers_each_unresolved_key_its_own_evidence_forms(
    world: CienciaWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Keys 1 and 2 verified on September 16 and 17; key 3 keeps its issue date.
    world.documents = world.documents[:3]
    proposal = world.registered({1: 16, 2: 17})
    problem, _entries = _problem(world)
    graph = world.graph
    with tenant_context(world.tenant_id):
        # Newer decoys: another reason on this subject, a follow-up of another one.
        for reason, subject in (
            ("delivery_unknown", proposal.pk),
            (FOLLOW_UP, uuid4()),
        ):
            cycle = ServiceCycle.objects.get(pk=problem.cycle_id)
            open_exception(
                reason,
                subject,
                actor=None,
                cycle_id=cycle.pk,
                expected_version=cycle.version,
                owner=graph.actor,
                review_on=date(2026, 9, 21),
            )
    # December 16: key 1's deadline has passed, key 2's is today, key 3's is unverified.
    monkeypatch.setattr(timezone, "now", lambda: AFTER_DEADLINE)
    rows = _keys(world.card(proposal))
    actions = {
        chave: re.findall(r'action="([^"]+)"', row) for chave, row in rows.items()
    }
    assert actions == {
        key(index): [_resolution_path(proposal, index)] * (2 if index == 1 else 1)
        for index in (1, 2, 3)
    }
    assert ['value="silence"' in row for row in rows.values()] == [True, False, False]
    resolved = _post(world, proposal, 1, SILENCE, version=problem.version)
    assert resolved.status_code == 302, resolved.status_code
    later = {**OFFICIAL, "event": "nao_realizada"}
    with tenant_context(world.tenant_id):
        problem.refresh_from_db()
    resolved = _post(world, proposal, 2, later, version=problem.version)
    assert resolved.status_code == 302, resolved.status_code
    rows = _keys(world.card(proposal))
    assert "confirmação por silêncio em 2026-12-15." in rows.get(key(1), "")
    assert "Identificador de quem atestou a ausência:" in rows[key(1)]
    assert "consultada em 16/12/2026 08:00" in rows[key(1)]
    assert "Evento oficial: Operação não realizada em 2026-09-20" in rows[key(2)]
    assert "evento nao_realizada" not in rows[key(2)]
    assert ["<form" in row for row in rows.values()] == [False, False, True]
    # Neither a support visit nor a superuser, who holds no controls, gets a form.
    host = f"{graph.tenant.slug}.localhost"
    staff = _staff()
    _grant_for(graph.tenant, graph.actor, staff, client_ids=(graph.client.pk,))
    assert "data-ciencia-followup" not in world.card(
        proposal, _session_for(staff, host)
    )
    root = User.objects.create_user(email="root@ciencia.test", is_superuser=True)
    Membership.objects.create(tenant=graph.tenant, user=root, role=TenantRole.OWNER)
    html = world.card(proposal, _session_for(root, host))
    assert ("data-ciencia-followup" in html, "manifestacao-conclusiva" in html) == (
        True,
        False,
    )


# 22-09b: an owned key resolves by its record, on its own conclusive evidence, whether
# its duty sits on the surviving cycle or on one FC-CIE client issue. 22-13 routes it.

RECORD_REFUSED = "Esta chave não possui uma pendência conclusiva aberta."
AUTHORIZATION_REFUSED = (
    "A data do evento não pode ser anterior à autorização verificada."
)


def _replay_record_duties() -> None:
    with override_settings(PROVIDERS_PAUSED=True):
        call_command(
            "reconcile_provider_operations", restore_ref=str(uuid4()), stdout=StringIO()
        )


def _restore_resolution_records(
    world: CienciaWorld, days: tuple[int | None, ...], *, pending: int = 0
) -> None:
    graph, setup = world.graph, world.capture.setup
    seed = setup.cycle
    world.documents = world.documents[: len(days)]
    with tenant_context(world.tenant_id):
        engagement = Engagement.objects.create(
            tenant=graph.tenant,
            client=graph.client,
            service_kind=graph.engagement.service_kind,
            starts_on=date(2026, 8, 1),
            ends_on=date(2026, 10, 1),
            responsible=graph.actor,
            provenance=graph.engagement.provenance,
        )
    with snapshot() as restore:
        with tenant_context(world.tenant_id):
            opened = open_cycle(
                graph.actor,
                engagement.pk,
                seed.period_start,
                seed.playbook_version_id,
                idempotency_key="ciencia-resolution-restore",
            )
            cycle = ServiceCycle.objects.get(pk=opened.id)
        assert opened.created
        assert cycle.pk != seed.pk
        with patch.object(setup, "cycle", cycle):
            proposal = world.queued()
        keys = {doc.current_revision_id: doc.document_key for doc in world.documents}
        calls = sorted(world.calls(), key=lambda call: keys[call.fiscal_revision_id])
        assert len(calls) == len(days)
        for index, (call, day) in enumerate(zip(calls, days, strict=True), 1):
            if index != pending:
                world.register(call, days={} if day is None else {index: day})
                continue
            with (
                FakeFocus((Reply(reset=True),)) as fake,
                override_settings(FOCUS_FAKE_ORIGIN=fake.origin),
                patch.object(call_protocol, "record_result", side_effect=JournalError),
            ):
                result = outcome(
                    partial(worker().process_registration, world.tenant_id, call.pk)
                )
            assert isinstance(result, JournalError), result
            assert [request.method for request in fake.requests] == ["POST"]
        restore()
        with tenant_context(world.tenant_id):
            assert not ServiceCycle.objects.filter(pk=cycle.pk).exists()
            assert ServiceCycle.objects.filter(pk=seed.pk).exists()
            assert not ActionProposal.objects.filter(pk=proposal.pk).exists()
            assert not CienciaRecord.objects.exists()
        _replay_record_duties()
    with tenant_context(world.tenant_id):
        records = list(CienciaRecord.objects.order_by("document_key"))
        assert [record.call_id for record in records] == [call.pk for call in calls]
        for index, record in enumerate(records, 1):
            assert (record.recovered, record.cycle_ref, record.cycle_exception_id) == (
                True,
                cycle.pk,
                None,
            )
            assert (record.confirmed_at is not None) == (index != pending)
            assert (record.issue_id is not None) == (index != pending)


def _issues(world: CienciaWorld) -> dict[UUID | None, tuple[str, int, list[str]]]:
    with tenant_context(world.tenant_id):
        rows = IntegrationIssue.objects.filter(reason=FOLLOW_UP).values_list(
            "pk", "state", "version", "evidence_refs"
        )
        return {pk: (state, version, refs) for pk, state, version, refs in rows}


def test_a_record_resolution_updates_its_cycle_entry_and_closes_it(
    world: CienciaWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    _verified(world, 2)
    monkeypatch.setattr(timezone, "now", lambda: AFTER_DEADLINE)
    actor = world.graph.actor
    official = {**OFFICIAL, "registered_on": "2026-09-17"}
    silence = {
        "outcome": "silence",
        "confirmed_on": "2026-12-15",
        "evidence_kind": "professional_attestation",
        "source": "Consulta oficial de eventos desta chave",
        "checked_at": "2026-12-16T08:00:00-03:00",
        "attested_by": str(actor.pk),
    }
    steps = [
        (1, SILENCE, silence, ExceptionState.OPEN, date(2026, 12, 16)),
        (2, official, official, ExceptionState.RESOLVED, None),
    ]
    for index, supplied, stored, state, due_on in steps:
        before = _record(world, index)
        resolved = world.resolve_record(before, supplied, version=before.version)
        assert isinstance(resolved, CienciaRecord), resolved
        record = _record(world, index)
        assert (record.resolution, record.resolved_by_id, record.resolved_at) == (
            stored,
            actor.pk,
            AFTER_DEADLINE,
        )
        assert record.version == before.version + 1
        problem, entries = _problem(world)
        assert [row for row in entries if row["chave"] == key(index)] == [
            entry_for(record)
        ]
        assert (problem.state, problem.due_on) == (state, due_on)
        with tenant_context(world.tenant_id):
            events = CycleEvent.objects.filter(
                type="exception.entry_resolved", payload__record_id=str(record.pk)
            )
            audit = AuditEvent.objects.filter(
                action="integrations.ciencia_entry_resolved", object_id=str(record.pk)
            )
            payloads = list(events.values_list("payload", flat=True))
            audited = list(audit.values_list("actor_id", "object_type", "metadata"))
        assert payloads == [
            {
                "exception_id": str(problem.pk),
                "record_id": str(record.pk),
                "outcome": stored["outcome"],
            }
        ]
        assert audited == [(actor.pk, "CienciaRecord", {"outcome": stored["outcome"]})]
    with tenant_context(world.tenant_id):
        notes = InternalNote.objects.filter(cycle_id=problem.cycle_id)
        bodies = list(notes.values_list("body", flat=True))
    assert bodies == ["Todas as chaves têm resolução conclusiva registrada."]


def test_record_event_on_issue_day_is_refused_before_verified_authorization(
    world: CienciaWorld,
) -> None:
    _verified(world, 2)
    record = _record(world, 2)
    assert (record.issued_on, record.authorized_on) == (
        date(2026, 9, 15),
        date(2026, 9, 17),
    )
    before = _written(world)
    received = world.resolve_record(
        record, {**OFFICIAL, "registered_on": "2026-09-15"}, version=record.version
    )
    assert isinstance(received, ValidationError), received
    assert received.messages == [AUTHORIZATION_REFUSED]
    assert _written(world) == before


def test_a_resolved_issue_duty_stays_closed_and_a_new_key_opens_another(
    world: CienciaWorld,
) -> None:
    _restore_resolution_records(world, (None, None), pending=2)
    record = _record(world, 1)
    resolved = world.resolve_record(record, OFFICIAL, version=record.version)
    assert isinstance(resolved, CienciaRecord), resolved
    closed = _issues(world)
    assert [(state, refs) for state, _version, refs in closed.values()] == [
        ("resolvida", [str(record.pk)])
    ]
    # Proving key 1 again leaves its resolved duty alone; key 2, proven after that
    # issue closed, opens a second one and leaves the first untouched.
    _replay_record_duties()
    with tenant_context(world.tenant_id):
        second = ProviderCall.objects.get(pk=_record(world, 2).call_id)
    with (
        FakeFocus((provider_state(2, authorized_at=None),)) as fake,
        override_settings(FOCUS_FAKE_ORIGIN=fake.origin),
    ):
        assert world.reconcile(second) is True
    path = f"/v2/nfes_recebidas/{key(2)}?cnpj={world.graph.client.cnpj}&completa=1"
    assert [(request.method, request.path) for request in fake.requests] == [
        ("GET", path)
    ]
    later = _record(world, 2)
    issues = _issues(world)
    assert _record(world, 1).issue_id == record.issue_id
    assert issues.pop(record.issue_id) == closed[record.issue_id]
    assert [(pk, state, refs) for pk, (state, _version, refs) in issues.items()] == [
        (later.issue_id, "aberta", [str(later.pk)])
    ]
    resolved = world.resolve_record(later, OFFICIAL, version=later.version)
    assert isinstance(resolved, CienciaRecord), resolved
    assert _issues(world)[later.issue_id][0] == "resolvida"


def test_a_record_resolution_refuses_unproven_resolved_stale_and_unscoped_keys(
    world: CienciaWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Only key 2 is proven. With no cycle, no later read repeats the portfolio fence.
    _restore_resolution_records(world, (None, None), pending=1)
    unproven, proven = _record(world, 1), _record(world, 2)
    outsider = User.objects.create_user(email="outsider@ciencia.test")
    Membership.objects.create(
        tenant=world.graph.tenant, user=outsider, role=TenantRole.STAFF_ACCOUNTANT
    )
    monkeypatch.setattr(timezone, "now", lambda: AFTER_DEADLINE)
    before = _written(world)
    refused = [
        world.resolve_record(unproven, OFFICIAL, version=unproven.version),
        world.resolve_record(proven, OFFICIAL, version=proven.version, actor=outsider),
        world.resolve_record(proven, OFFICIAL, version=proven.version - 1),
        # Key 2's date is still the conservative issue date.
        world.resolve_record(proven, SILENCE, version=proven.version),
    ]
    assert [type(refusal) for refusal in refused] == [
        IllegalTransition,
        Http404,
        VersionConflict,
        ValidationError,
    ]
    assert str(refused[0]) == RECORD_REFUSED
    assert _written(world) == before
    resolved = world.resolve_record(proven, OFFICIAL, version=proven.version)
    assert isinstance(resolved, CienciaRecord), resolved
    after = _written(world)
    twice = world.resolve_record(proven, OFFICIAL, version=resolved.version)
    assert isinstance(twice, IllegalTransition), twice
    assert str(twice) == RECORD_REFUSED
    assert _written(world) == after


def test_a_capability_lapse_inside_a_record_resolution_refuses_and_writes_nothing(
    world: CienciaWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    _restore_resolution_records(world, (None,))
    record = _record(world, 1)
    module = resolution()
    fence = module.load_client

    def then_lapse(user: User, tenant: UUID, client: UUID, *, lock: bool) -> object:
        # The seat lapses after the portfolio fence, inside the command's lock; with
        # no cycle, nothing after require_actor checks the actor again.
        found = fence(user, tenant, client, lock=lock)
        Membership.objects.filter(tenant_id=tenant, user=user).update(is_active=False)
        return found

    monkeypatch.setattr(module, "load_client", then_lapse)
    before = _written(world)
    refused = world.resolve_record(record, OFFICIAL, version=record.version)
    assert isinstance(refused, PermissionDenied), refused
    assert _written(world) == before


def _record_path(record: CienciaRecord) -> str:
    return f"/integracoes/ciencia/{record.pk}/"


def _record_post(
    world: CienciaWorld,
    browser: Client,
    record: CienciaRecord,
    data: dict[str, str],
) -> HttpResponse:
    browser.raise_request_exception = False
    response = world.quietly(
        lambda: browser.post(
            _record_path(record) + "resolver/",
            {"expected_version": record.version, **data},
        ),
        scoped=False,
    )
    assert isinstance(response, HttpResponse), response
    return response


@pytest.mark.parametrize("choice", ["official_event", "silence"])
def test_recovered_record_page_resolves_an_owned_issue_without_its_cycle(
    world: CienciaWorld, monkeypatch: pytest.MonkeyPatch, choice: str
) -> None:
    _restore_resolution_records(world, (16,))
    monkeypatch.setattr(timezone, "now", lambda: AFTER_DEADLINE)
    record = _record(world, 1)
    graph = world.graph
    browser, path = world.capture.setup.firm(graph.staff), _record_path(record)
    page = browser.get(path)
    assert page.status_code == 200, page.status_code
    html = _says(page)
    assert record.document_key in html
    assert graph.client.legal_name in html
    assert str(record.owner) in html
    assert "15/12/2026" in html
    assert "A aprovação original não é recriada." in html
    assert html.count(f'action="{path}resolver/"') == 2
    assert 'name="csrfmiddlewaretoken"' in html
    assert "O Axorim não envia evento conclusivo." in html
    evidence = OFFICIAL if choice == "official_event" else SILENCE
    response = _record_post(world, browser, record, evidence)
    assert (response.status_code, response.get("Location")) == (302, path)
    updated = _record(world, 1)
    assert updated.resolution is not None
    assert updated.resolution["outcome"] == choice
    assert (updated.resolved_by_id, updated.resolved_at, updated.version) == (
        graph.staff.pk,
        AFTER_DEADLINE,
        record.version + 1,
    )
    assert _issues(world)[record.issue_id][0] == "resolvida"
    with tenant_context(world.tenant_id):
        assert not ActionProposal.objects.filter(pk=record.proposal_ref).exists()
        trail = AuditEvent.objects.filter(
            action="integrations.ciencia_entry_resolved", object_id=str(record.pk)
        )
        assert list(trail.values_list("actor_id", "metadata")) == [
            (graph.staff.pk, {"outcome": choice})
        ]
    resolved = browser.get(path)
    assert resolved.status_code == 200
    html = _says(resolved)
    assert "Resolução registrada" in html
    assert f'action="{path}resolver/"' not in html
    if choice == "official_event":
        assert OFFICIAL["protocol"] in html
        assert OFFICIAL["registered_on"] in html
    else:
        assert SILENCE["absence_source"] in html
        assert "2026-12-15" in html
        assert str(graph.staff) in html


def test_record_route_refuses_early_event_and_returns_to_the_same_key(
    world: CienciaWorld,
) -> None:
    _restore_resolution_records(world, (17,))
    record = _record(world, 1)
    browser, path = world.capture.setup.firm(), _record_path(record)
    before = _written(world)
    early = _record_post(
        world, browser, record, {**OFFICIAL, "registered_on": "2026-09-15"}
    )
    assert early.status_code == 422, early.status_code
    html = _says(early)
    assert AUTHORIZATION_REFUSED in html
    assert f'href="{path}">Voltar à chave' in html
    assert _written(world) == before
    page = browser.get(path)
    assert page.status_code == 200
    assert f'action="{path}resolver/"' in _says(page)
    boundary = {**OFFICIAL, "registered_on": "2026-09-17"}
    accepted = _record_post(world, browser, record, boundary)
    assert (accepted.status_code, accepted.get("Location")) == (302, path)
    assert _record(world, 1).resolution == boundary


def test_record_route_uses_issue_day_only_for_a_provisional_date(
    world: CienciaWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    _restore_resolution_records(world, (None,))
    monkeypatch.setattr(timezone, "now", lambda: AFTER_DEADLINE)
    record = _record(world, 1)
    browser, path = world.capture.setup.firm(), _record_path(record)
    page = browser.get(path)
    assert page.status_code == 200, page.status_code
    assert "Base conservadora: emissão em 15/09/2026." in _says(page)
    assert 'value="silence"' not in _says(page)
    before = _written(world)
    for data in (
        {**OFFICIAL, "registered_on": "2026-09-14"},
        {**OFFICIAL, "registered_on": "2026-12-17"},
        {**OFFICIAL, "protocol": ""},
        SILENCE,
    ):
        assert _record_post(world, browser, record, data).status_code == 422
    assert _written(world) == before
    boundary = {**OFFICIAL, "registered_on": "2026-09-15"}
    assert _record_post(world, browser, record, boundary).status_code == 302
    assert _record(world, 1).resolution == boundary


def test_unconfirmed_record_explains_the_exact_read_without_offering_resolution(
    world: CienciaWorld,
) -> None:
    _restore_resolution_records(world, (None,), pending=1)
    record = _record(world, 1)
    browser, path = world.capture.setup.firm(), _record_path(record)
    page = browser.get(path)
    assert page.status_code == 200, page.status_code
    html = _says(page)
    assert record.document_key in html
    assert CallState.UNCERTAIN.label in html
    assert "Nenhum novo POST é permitido" in html
    assert f'action="{path}resolver/"' not in html
    before = _written(world)
    refused = _record_post(world, browser, record, OFFICIAL)
    assert refused.status_code == 422
    assert RECORD_REFUSED in _says(refused)
    assert _written(world) == before


def test_record_routes_check_methods_identity_portfolio_capability_and_version(
    world: CienciaWorld,
) -> None:
    _verified(world)
    record = _record(world, 1)
    graph = world.graph
    host = f"{graph.tenant.slug}.localhost"
    path = _record_path(record)
    owner = world.capture.setup.firm()
    outsider = User.objects.create_user(email="unassigned-record@ciencia.test")
    Membership.objects.create(
        tenant=graph.tenant, user=outsider, role=TenantRole.STAFF_ACCOUNTANT
    )
    unassigned = _session_for(outsider, host)
    visitor = _staff()
    _grant_for(graph.tenant, graph.actor, visitor, client_ids=(graph.client.pk,))
    support = _session_for(visitor, host)
    other = approval_graph("ciencia-record-foreign")
    foreign = _session_for(other.graph.actor, "ciencia-record-foreign.localhost")
    anonymous = Client(SERVER_NAME=host)
    before = _written(world)
    assert owner.post(path).status_code == 405
    assert owner.get(path + "resolver/").status_code == 405
    assert anonymous.get(path).status_code == 302
    assert anonymous.post(path + "resolver/").status_code == 302
    for denied in (unassigned, foreign):
        hidden = denied.get(path)
        assert hidden.status_code == 404
        assert record.document_key not in _says(hidden)
        # An invalid payload still cannot reveal the form or command.
        assert _record_post(world, denied, record, {}).status_code == 404
    assert _record_post(world, support, record, {}).status_code == 403
    stale = _record_post(
        world, owner, record, {"expected_version": str(record.version - 1), **OFFICIAL}
    )
    assert stale.status_code == 409
    assert f'href="{path}">Voltar à chave' in _says(stale)
    after = _written(world)
    assert (after[:-1], after[-1]) == (before[:-1], cast("int", before[-1]) + 1)


@pytest.mark.parametrize("surface", ["detail", "refusal"])
def test_recovered_record_pages_stay_within_the_read_budget(
    world: CienciaWorld,
    surface: str,
    django_assert_max_num_queries: DjangoAssertNumQueries,
) -> None:
    _restore_resolution_records(world, (17,))
    record = _record(world, 1)
    browser, path = world.capture.setup.firm(), _record_path(record)
    with django_assert_max_num_queries(25) as queries:
        page = (
            browser.get(path)
            if surface == "detail"
            else browser.post(path + "resolver/", {"expected_version": record.version})
        )
    status = 200 if surface == "detail" else 422
    assert page.status_code == status, page.status_code
    sys.stdout.write(
        f"\nAXRM_CIENCIA_RECORD_READ surface={surface} queries={len(queries)}\n"
    )


def _workspace_decoys(world: CienciaWorld) -> tuple[CienciaRecord, CienciaRecord]:
    """Other client and live-only history, both under the normal scoped role."""
    graph, setup = world.graph, world.capture.setup
    with tenant_context(world.tenant_id):
        foreign_link = ClientProviderLink.objects.create(
            tenant=graph.tenant,
            client=setup.other_client,
            connection_id=world.capture.link.connection_id,
            provider_company_ref="workspace-other-client",
        )
        candidates = []
        for index, link in ((4, foreign_link), (5, world.capture.link)):
            call = ProviderCall.objects.create(
                tenant=graph.tenant,
                client_id=link.client_id,
                link=link,
                operation="FC-CIE",
                provider="focus",
                environment="fake",
                request_key=f"workspace-decoy-{index}",
            )
            candidates.append(
                CienciaRecord.objects.create(
                    tenant=graph.tenant,
                    client_id=link.client_id,
                    call=call,
                    environment="fake",
                    document_key=key(index),
                    proposal_ref=uuid4(),
                    cycle_ref=setup.cycle.pk,
                    fiscal_revision_ref=uuid4(),
                    engagement_ref=graph.engagement.pk,
                    owner=graph.actor,
                    issued_on=date(2026, 9, 15),
                    recovered=index == 4,
                )
            )
        IntegrationIssue.objects.create(
            tenant=graph.tenant,
            client=graph.client,
            reason=FOLLOW_UP,
            service="FC-NFE",
            owner=graph.actor,
            review_on=date(2026, 9, 20),
            evidence_refs=["workspace-other-service"],
        )
    foreign, live = candidates
    return foreign, live


def test_workspace_discovers_restored_duties_within_the_read_budget(
    world: CienciaWorld,
) -> None:
    graph, setup = world.graph, world.capture.setup
    browser = setup.firm()
    path = reverse("client-detail", args=[graph.client.pk]) + "?periodo=2026-09"
    with CaptureQueriesContext(connection) as empty_queries:
        empty = browser.get(path)
    assert empty.status_code == 200
    assert len(empty_queries) <= 25
    assert 'id="recovered-ciencia-title"' not in _says(empty)
    _restore_resolution_records(world, (16, 17, None), pending=3)
    first, resolved, uncertain = (_record(world, index) for index in (1, 2, 3))
    assert isinstance(
        world.resolve_record(resolved, OFFICIAL, version=resolved.version),
        CienciaRecord,
    )
    assert first.issue_id is not None
    with tenant_context(world.tenant_id):
        issue = IntegrationIssue.objects.get(pk=first.issue_id)
        assert (issue.service, issue.owner_id, issue.state) == (
            "FC-CIE",
            graph.actor.pk,
            "aberta",
        )
        assert str(first.pk) in issue.evidence_refs
        # Another valid firm contact point guards against per-row owner queries.
        CienciaRecord.objects.filter(pk=uncertain.pk).update(owner=graph.staff)
    foreign, live = _workspace_decoys(world)
    with CaptureQueriesContext(connection) as full_queries:
        page = browser.get(path)
    assert page.status_code == 200
    html = _says(page)
    # The parent renders this workspace and its other open cycle, but no key link.
    assert f'href="{reverse("cycle-detail", args=[setup.cycle.pk])}"' in html
    assert f'href="{_record_path(first)}"' in html
    section = html.split('id="recovered-ciencia-title"', 1)[1].split("</section>", 1)[0]
    assert re.findall(r'href="([^"]+)"', section) == [
        _record_path(record) for record in (first, resolved, uncertain)
    ]
    for record, owner, status in (
        (first, graph.actor, "manifestação conclusiva pendente"),
        (resolved, graph.actor, "resolução registrada"),
        (uncertain, graph.staff, "resultado incerto; consulta pendente"),
    ):
        row = section.split(f'href="{_record_path(record)}"', 1)[1].split("</li>", 1)[0]
        assert record.document_key in row
        assert f"responsável {owner} · {status}" in row
    assert _record_path(foreign) not in html
    assert _record_path(live) not in html
    assert "workspace-other-service" not in html
    assert len(full_queries) <= 25
    assert len(full_queries) == len(empty_queries)
    sys.stdout.write(f"\nAXRM_CIENCIA_WORKSPACE_READ queries={len(full_queries)}\n")
    hidden = setup.firm(graph.staff).get(
        reverse("client-detail", args=[setup.other_client.pk])
    )
    assert hidden.status_code == 404
    action = browser.get(_record_path(first))
    assert action.status_code == 200
    assert first.document_key in _says(action)
    response = _record_post(world, browser, first, OFFICIAL)
    assert (response.status_code, response.get("Location")) == (
        302,
        _record_path(first),
    )
    assert _issues(world)[first.issue_id][0] == "resolvida"
    assert _record(world, 1).resolution == OFFICIAL


# b5 (22-11b): a full NF-e keeps its frozen member pinned only when this batch's own
# registered event names it and the capture confirmed it. Each arm breaks one fact.
PINS = ("unregistered", "another-batch", "another-type", "another-cycle", "imported")


@pytest.mark.parametrize("pin", [*PINS, "unconfirmed"])
def test_a_full_nfe_is_pinned_only_for_a_member_this_batch_registered(
    world: CienciaWorld, settings: SettingsWrapper, pin: str
) -> None:
    world.documents = world.documents[:2]
    proposal = world.queued()
    chave = {row.current_revision_id: row.document_key for row in world.documents}
    first, _second = sorted(
        world.calls(), key=lambda row: chave[row.fiscal_revision_id]
    )
    world.register(first)
    index = 1 if pin in {"imported", "unconfirmed"} else 2
    member = world.documents[index - 1]
    foreign = second_client(world.graph) if pin == "another-cycle" else None
    with tenant_context(world.tenant_id):
        (event,) = CycleEvent.objects.filter(type="ciencia_registrada")
        decoys: dict[str, dict[str, object]] = {
            "another-batch": {
                "payload": {**event.payload, "proposal_id": str(uuid4())}
            },
            "another-type": {"type": "ciencia_lembrete"},
        }
        decoy = decoys.get(pin, {})
        if foreign is not None:
            cycle = open_cycle(
                world.graph.actor,
                foreign.engagement.pk,
                PERIOD,
                foreign.definition.pk,
                idempotency_key="ciencia-another-clients-cycle",
            )
            decoy = {"cycle_id": cycle.id, "client_id": foreign.client.pk}
        if decoy:  # a stored event naming the unregistered member's revision
            row: dict[str, object] = {"type": event.type, "payload": event.payload}
            row |= {"cycle_id": event.cycle_id, "client_id": event.client_id}
            CycleEvent.objects.create(
                tenant_id=world.tenant_id,
                aggregate_type="FiscalRevision",
                aggregate_version=1,
                **row | {"aggregate_id": member.current_revision_id} | decoy,
            )
    if pin == "imported":  # the staff import's head, not the capture's
        assert _post_import(world, xml(1)).status_code == 302
    else:
        full = (page([item(201, index=index, full=True)]), Reply(body=xml(index)))
        with (
            FakeFocus(full) as fake,
            patch(
                "apps.obligations.fiscal_ingest.scanner_from_settings",
                return_value=FakeScanner(),
            ),
        ):
            settings.FOCUS_FAKE_ORIGIN = fake.origin
            run = synchronize(world.tenant_id, world.capture.stream().pk)
        assert run is not None
        assert run.state == "concluida"
    with tenant_context(world.tenant_id):
        if pin == "unconfirmed":  # a stored edit: the full NF-e's role is divergent
            FiscalDocument.objects.filter(pk=member.pk).update(
                role_verification="divergent"
            )
        decision = revalidate(world.graph.staff, proposal.pk)
    assert not decision.executable
    assert decision.proposal.invalidation_reasons == ["fiscal_document_ineligible"]


def test_first_registered_xml_in_a_hundred_key_batch_preserves_the_other_ninety_nine(
    world: CienciaWorld, settings: SettingsWrapper
) -> None:
    """Ref :649-:694, b5's witness: a registered member's full NF-e stays pinned."""
    world.documents = (
        *world.documents,
        *(world.ingest_summary(index, version=index) for index in range(4, 101)),
    )
    proposal = world.queued()
    calls = world.calls()
    assert len(calls) == 100
    api, stream = worker(), world.capture.stream()
    with (
        FakeFocus(
            (
                accepted(),
                provider_state(1),
                page([item(201, index=1, full=True)]),
                Reply(body=xml(1)),
                accepted(),
                provider_state(2),
            )
        ) as fake,
        patch(
            "apps.obligations.fiscal_ingest.scanner_from_settings",
            return_value=FakeScanner(),
        ),
    ):
        settings.FOCUS_FAKE_ORIGIN = fake.origin
        api.process_registration(world.tenant_id, calls[0].pk)
        run = synchronize(world.tenant_id, stream.pk)
        assert run is not None
        assert run.state == "concluida"
        with tenant_context(world.tenant_id):
            decision = revalidate(world.graph.staff, proposal.pk)
        assert decision.executable
        assert sum(call.state == CallState.QUEUED for call in world.calls()) == 99
        api.process_registration(world.tenant_id, calls[1].pk)
    states = [call.state for call in world.calls()]
    assert states.count(CallState.SUCCESS) == 2
    assert states.count(CallState.QUEUED) == 98
    assert sum(request.method == "POST" for request in fake.requests) == 2


def test_expiry_refuses_only_unsent_keys_and_preserves_registered_and_uncertain_history(
    world: CienciaWorld,
    settings: SettingsWrapper,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ref :697-:722 (22-11b), an existing-behaviour regression."""
    proposal = world.queued()
    calls, api = world.calls(), worker()
    with FakeFocus((accepted(), provider_state(1), Reply(reset=True))) as fake:
        settings.FOCUS_FAKE_ORIGIN = fake.origin
        api.process_registration(world.tenant_id, calls[0].pk)
        api.process_registration(world.tenant_id, calls[1].pk)
        monkeypatch.setattr(timezone, "now", lambda: START + timedelta(hours=72))
        api.process_batch(world.tenant_id, proposal.pk)
    final = world.calls()
    assert [call.state for call in final] == [
        CallState.SUCCESS,
        CallState.UNCERTAIN,
        CallState.CANCELLED,
    ]
    assert [call.attempts for call in final] == [1, 1, 0]
    assert [request.method for request in fake.requests] == ["POST", "GET", "POST"]
    with tenant_context(world.tenant_id):
        assert ProviderEffectBarrier.objects.count() == 2
        assert CycleEvent.objects.filter(type="ciencia_registrada").count() == 1


def test_rate_refusal_keeps_the_same_unsent_intent_then_sends_one_journaled_post(
    world: CienciaWorld,
    settings: SettingsWrapper,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ref :724-:759 (22-11b), an existing-behaviour regression."""
    world.documents = world.documents[:1]
    proposal = world.queued()
    before = world.calls()[0]
    token = company_token(world.capture.link)
    assert token is not None
    limiter = SharedTokenRateLimiter()
    assert all(limiter.acquire(token) for _ in range(60))
    with FakeFocus((accepted(), provider_state())) as fake:
        settings.FOCUS_FAKE_ORIGIN = fake.origin
        worker().process_batch(world.tenant_id, proposal.pk)
        refused = world.calls()[0]
        assert refused.pk == before.pk
        assert refused.state == CallState.QUEUED
        assert refused.attempts == 0
        assert fake.requests == []
        with tenant_context(world.tenant_id):
            assert not ProviderEffectBarrier.objects.exists()
        monkeypatch.setattr(timezone, "now", lambda: START + timedelta(seconds=61))
        worker().process_batch(world.tenant_id, proposal.pk)
    final = world.calls()[0]
    assert final.pk == before.pk
    assert final.business_effect_key == before.business_effect_key
    assert final.attempts == 1
    assert final.state == CallState.SUCCESS
    assert [request.method for request in fake.requests] == ["POST", "GET"]
    receipts = [
        row for row in provider_journal.read(world.tenant_id) if row.call_id == final.pk
    ]
    assert len(receipts) == 2
    assert sum(row.result is None for row in receipts) == 1


def test_crash_after_post_outlives_approval_and_still_reconciles_without_another_post(
    world: CienciaWorld, settings: SettingsWrapper, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ref :762-:795: the worker crashed after its POST, before its result."""
    world.documents = world.documents[:1]
    proposal = world.queued()
    api = worker()
    with FakeFocus((accepted(), provider_state())) as fake:
        settings.FOCUS_FAKE_ORIGIN = fake.origin
        with patch.object(
            call_protocol, "finalize", side_effect=RuntimeError("simulated_after_post")
        ):
            crashed = outcome(lambda: api.process_batch(world.tenant_id, proposal.pk))
        (call,) = world.calls()
        assert (call.state, call.attempts) == (CallState.STARTED, 1)
        assert call.dispatch_started_at is not None
        monkeypatch.setattr(
            timezone, "now", lambda: ADMISSION_END + timedelta(minutes=2)
        )
        api.process_registration(world.tenant_id, call.pk)  # quarantined, no POST
        assert world.calls()[0].state == CallState.UNCERTAIN
        assert world.reconcile(call) is True
    assert isinstance(crashed, RuntimeError), crashed
    assert [request.method for request in fake.requests] == ["POST", "GET"]
    assert [(row.state, row.attempts) for row in world.calls()] == [
        (CallState.RECONCILED, 1)
    ]
    problem, entries = _problem(world)
    assert (problem.due_on, entries[0]["chave"]) == (date(2026, 12, 15), key(1))
