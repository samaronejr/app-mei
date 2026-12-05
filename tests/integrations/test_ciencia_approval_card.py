"""Frozen fiscal disclosure without enabling fiscal work at startup."""

import json
import re
from collections.abc import Callable
from pathlib import Path
from types import FunctionType

import pytest
from django.core.exceptions import ValidationError
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from pytest_django.fixtures import SettingsWrapper

from apps.core.tenancy import tenant_context
from apps.cycles.effects.build import FISCAL_EFFECTS
from apps.cycles.models import ActionProposal
from apps.cycles.models import Exception as CycleException
from apps.integrations import call_contracts, call_dispatch
from apps.integrations.call_models import CallState
from apps.integrations.focus.ciencia import process_registration
from apps.integrations.focus.tasks import dispatch_ciencia
from config.celery import app
from tests.authz.test_support_grant import _grant_for, _session_for, _staff
from tests.fakes.focus import FakeFocus
from tests.fakes.provider import Reply
from tests.integrations.capture_fixtures import key
from tests.integrations.ciencia_fixtures import (
    FOLLOW_UP,
    CienciaWorld,
    accepted,
    ciencia_world,
    install_ciencia,
    provider_state,
    register_ciencia,
)
from tests.obligations.fiscal_fixtures import summary

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture
def world(
    settings: SettingsWrapper, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> CienciaWorld:
    register_ciencia(monkeypatch)
    install_ciencia(monkeypatch)
    monkeypatch.setattr(call_dispatch, "_ISSUED", {})
    return ciencia_world(settings, tmp_path, monkeypatch, received=3)


def _fiscal_rows(html: str) -> list[str]:
    return re.findall(r"data-frozen-fiscal-document>(.*?)</li>", html, re.DOTALL)


def test_the_card_reads_frozen_nfe_details_not_the_current_source(
    world: CienciaWorld,
) -> None:
    proposal = world.proposal()
    frozen = json.loads(bytes(proposal.manifest_bytes))
    world.ingest_summary(1, total="9123.45")
    html = world.card(proposal)
    assert "NF-e exatas · 3" in html
    assert "Documentos e revisão" not in html
    assert "Ambiente: fake. Custo máximo: 0 microBRL." in html
    assert "9123.45" not in html
    rows = _fiscal_rows(html)
    assert len(rows) == 3
    for detail in frozen["payload"]["document_details"]:
        row = next(item for item in rows if detail["chave"] in item)
        assert detail["issuer_name"] in row
        assert f"Valor: {detail['value']} BRL · emissão: {detail['date']}" in row
        assert f"Último dia para Ciência: {detail['admission_deadline']}" in row
        assert "base conservadora: emissão" in row
        assert "Aguardando execução" in row
    assert "Resumo semântico" in html
    assert frozen["documents"][0]["semantic_digest"] in html


def test_the_card_distinguishes_absent_zero_and_positive_frozen_totals(
    world: CienciaWorld,
) -> None:
    world.ingest_summary(2, version=102, total="")
    world.ingest_summary(3, version=103, total="0.00")
    proposal = world.proposal()
    world.ingest_summary(2, version=104, total="9123.45")
    html = world.card(proposal)
    assert "9123.45" not in html
    rows = _fiscal_rows(html)
    assert len(rows) == 3
    for index, amount in (
        (1, "1500.25 BRL"),
        (3, "0.00 BRL"),
        (2, "não informado no resumo congelado"),
    ):
        row = next(item for item in rows if key(index) in item)
        assert f"Valor: {amount} · emissão: 2026-09-15" in row


@pytest.mark.parametrize(
    ("missing", "expected"),
    [
        ("xNome", "Emitente: não informado · CPF/CNPJ: 11.444.777/0001-61"),
        ("CNPJ", "Emitente: Synthetic issuer · CPF/CNPJ: não informado"),
    ],
)
def test_the_card_discloses_each_missing_issuer_field(
    world: CienciaWorld, missing: str, expected: str
) -> None:
    world.capture.ingest(
        version=101,
        summary={**summary(), "chNFe": key(1), missing: ""},
    )
    rows = _fiscal_rows(world.card(world.proposal()))
    assert len(rows) == 3
    assert expected in next(item for item in rows if key(1) in item)


def test_queue_receipt_and_attributable_get_are_separate_per_key(
    world: CienciaWorld, settings: SettingsWrapper
) -> None:
    proposal = world.queued()
    revisions = {row.current_revision_id: row.document_key for row in world.documents}
    calls = {revisions[row.fiscal_revision_id]: row for row in world.calls()}
    with FakeFocus(
        (accepted(), provider_state(1), accepted(), Reply(reset=True))
    ) as fake:
        settings.FOCUS_FAKE_ORIGIN = fake.origin
        for index in (1, 2):
            process_registration(world.tenant_id, calls[key(index)].pk)
        html = world.card(proposal)
    assert [request.method for request in fake.requests] == ["POST", "GET"] * 2
    assert {row.state for row in world.calls()} == {CallState.SUCCESS, CallState.QUEUED}
    assert "Lote colocado na fila em" in html
    assert "Efeito registrado em" not in html
    rows = _fiscal_rows(html)
    expected = ("Ciência registrada", "Aguardando confirmação por consulta", "Na fila")
    assert len(rows) == len(expected)
    for index, status in enumerate(expected, start=1):
        row = next(item for item in rows if key(index) in item)
        assert f"data-fiscal-call-state>{status}</p>" in row
    confirmed = next(item for item in rows if key(1) in item)
    assert (
        "Último dia para Ciência: 2026-09-25 · base conservadora: emissão" in confirmed
    )
    current = re.search(rf'data-conclusive-key="{key(1)}">(.*?)</li>', html, re.DOTALL)
    assert current is not None
    assert "Autorização: 2026-09-16" in current[1]
    assert (
        "a data da autorização não havia sido verificada "
        "quando esta versão foi congelada" in confirmed
    )


def test_open_fiscal_follow_up_fits_the_card_read_budget(
    world: CienciaWorld, record_property: Callable[[str, object], None]
) -> None:
    proposal = world.registered({1: 17})
    browser = world.capture.setup.firm()
    with CaptureQueriesContext(connection) as queries:
        html = world.card(proposal, browser)
    assert "data-ciencia-followup" in html
    assert "Manifestação conclusiva pendente." in html
    record_property("fiscal_card_read_queries", len(queries))
    assert len(queries) <= 25, [query["sql"] for query in queries.captured_queries]


def test_support_read_omits_private_fiscal_detail_and_follow_up(
    world: CienciaWorld,
) -> None:
    proposal = world.registered({1: 17})
    actor, client, tenant = world.graph.actor, world.graph.client, world.graph.tenant
    staff = _staff()
    _grant_for(tenant, actor, staff, client_ids=(client.pk,))
    html = world.card(proposal, _session_for(staff, f"{tenant.slug}.localhost"))
    assert "data-approval-card" in html
    assert not _fiscal_rows(html)
    assert "data-ciencia-followup" not in html
    assert "manifestacao-conclusiva" not in html
    for document in world.documents:
        issuer = document.counterpart_name
        assert issuer
        assert issuer not in html


def test_cycle_entry_names_the_verified_floor_without_changing_it(
    world: CienciaWorld,
) -> None:
    proposal = world.registered({1: 17})
    with tenant_context(world.tenant_id):
        problem = CycleException.objects.get(
            reason_code=FOLLOW_UP, subject_ref=proposal.pk
        )
    browser = world.capture.setup.firm()
    path = reverse("ciencia-conclusive-resolution", args=[proposal.pk, key(1)])
    posted = {
        "expected_version": problem.version,
        "outcome": "official_event",
        "event": "confirmacao",
        "registered_on": "2026-09-15",
        "protocol": "891170005150285",
    }
    refusal = browser.post(path, posted)
    assert refusal.status_code == 422
    html = refusal.content.decode()
    assert "A data do evento não pode ser anterior à autorização verificada." in html
    assert reverse("approval-card", args=[proposal.pk]) in html
    with tenant_context(world.tenant_id):
        before = problem.version
        problem.refresh_from_db()
        assert problem.version == before
    accepted_on_floor = browser.post(path, {**posted, "registered_on": "2026-09-17"})
    assert accepted_on_floor.status_code == 302


def test_production_startup_does_not_admit_even_a_forged_valid_selection(
    settings: SettingsWrapper, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert {"FC-CIE", "FC-CIE-R"}.isdisjoint(call_contracts._OPERATIONS)
    assert not FISCAL_EFFECTS
    assert isinstance(dispatch_ciencia, FunctionType)
    name = "apps.integrations.focus.tasks.dispatch_ciencia"
    assert name not in app.tasks
    assert all(
        entry["task"] != name for entry in settings.CELERY_BEAT_SCHEDULE.values()
    )
    closed = ciencia_world(settings, tmp_path, monkeypatch, received=1)
    with tenant_context(closed.tenant_id):
        before = ActionProposal.objects.count()
    refused = closed.attempt()
    assert isinstance(refused, ValidationError), refused
    assert refused.code == "fiscal_manifestation_unavailable"
    with tenant_context(closed.tenant_id):
        assert ActionProposal.objects.count() == before
    assert closed.provider_rows() == (0, 0, 0)
