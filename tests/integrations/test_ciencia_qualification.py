"""Exercise the normally registered fake command at its wire and receipt boundary."""

from __future__ import annotations

import json
import sys
from hashlib import sha256
from io import BytesIO, StringIO
from typing import TYPE_CHECKING
from unittest.mock import DEFAULT, Mock, patch
from urllib.parse import parse_qs, urlsplit

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError

from apps.core.tenancy import tenant_context
from apps.cycles.models import ActionExecution, ActionProposal, CycleEvent
from apps.cycles.scanning import FakeScanner
from apps.integrations.call_models import CallState, ProviderCall, ProviderEffectBarrier
from apps.integrations.ciencia_models import CienciaRecord
from apps.integrations.focus import ciencia
from apps.integrations.focus.adapter import secret_variable
from apps.integrations.focus.ciencia_work import FOLLOW_UP
from apps.integrations.focus.qualification import SYNTHETIC_CNPJ
from apps.integrations.serpro.qualification import SCENARIOS
from apps.integrations.transport import ORIGINS
from apps.tenants.models import Tenant
from tests.fakes.focus import FakeFocus
from tests.integrations.capture_fixtures import capture_world, item, key, page
from tests.integrations.ciencia_fixtures import accepted, provider_state
from tests.obligations.fiscal_fixtures import CLIENT, COUNTERPART

if TYPE_CHECKING:
    from collections.abc import Iterator
    from http.server import BaseHTTPRequestHandler
    from pathlib import Path

    from pytest_django.fixtures import SettingsWrapper

pytestmark = pytest.mark.django_db(transaction=True)
MODULE = "apps.integrations.focus.ciencia_qualification"
COLLECTION = "/v2/nfes_recebidas"
KEY = "33" + "0" * 42
TARGET = f"{COLLECTION}/{KEY}"
PANEL, SELECTED = "FOCUS_QUALIFICATION_COMPANY_STATUS", key(2)


def _command(output: StringIO, environment: str = "fake") -> tuple[str, str] | None:
    args = ("focus", "--scenario=ciencia", f"--environment={environment}")
    try:
        call_command("qualify_provider", *args, stdout=output)
    except CommandError as error:
        return type(error).__name__, str(error)
    return None


class PeerTrace:
    def __init__(
        self, monkeypatch: pytest.MonkeyPatch, *, wrong_recipient: bool = False
    ) -> None:
        self.posts: list[bytes] = []
        self.replies: list[tuple[str, str, int, object]] = []
        module = sys.modules.get(MODULE)
        if module is None:
            return  # On D, only the management command decides whether to run.
        factory = module._fake_handler

        def recording(cnpj: str) -> type[BaseHTTPRequestHandler]:
            handler: type[BaseHTTPRequestHandler] = factory(cnpj)
            post, reply = vars(handler)["do_POST"], vars(handler)["reply"]

            def observe_post(request: BaseHTTPRequestHandler) -> None:
                raw = request.rfile.read(int(request.headers["Content-Length"]))
                self.posts.append(raw)
                with patch.object(request, "rfile", BytesIO(raw)):
                    post(request)

            def observe_reply(
                request: BaseHTTPRequestHandler, body: object, status: int = 200
            ) -> None:
                if (
                    wrong_recipient
                    and isinstance(body, dict)
                    and "cnpj_destinatario" in body
                ):
                    body = {**body, "cnpj_destinatario": "11444777000161"}
                self.replies.append((request.command, request.path, status, body))
                reply(request, body, status)

            monkeypatch.setattr(handler, "do_POST", observe_post)
            monkeypatch.setattr(handler, "reply", observe_reply)
            return handler

        monkeypatch.setattr(module, "_fake_handler", recording)

    def check(self, *, read: bool = True, recipient: str = SYNTHETIC_CNPJ) -> None:
        seen = [(m, urlsplit(p).path, s) for m, p, s, _ in self.replies]
        assert seen == [
            ("GET", COLLECTION, 200),
            ("POST", f"{TARGET}/manifesto", 200),
            *([("GET", TARGET, 200)] if read else []),
        ]
        assert self.posts == [b'{"tipo":"ciencia"}']
        assert self.replies[1][3] == {
            "status": "evento_registrado",
            "status_sefaz": "135",
            "protocolo": "891170005150285",
            "tipo": "ciencia",
        }
        if read:
            _, path, _, body = self.replies[2]
            assert parse_qs(urlsplit(path).query) == {
                "cnpj": [SYNTHETIC_CNPJ],
                "completa": ["1"],
            }
            assert isinstance(body, dict)
            assert body["chave_nfe"] == KEY
            assert body["cnpj_destinatario"] == recipient
            assert body["manifestacao_destinatario"] == "ciencia"


def _receipt_paths(tmp_path: Path) -> list[Path]:
    return sorted((tmp_path / ".evidence").glob("AXRM-PQ-focus-ciencia-*.txt"))


def _post_evidence(proposal: ActionProposal, chave: str = KEY) -> CienciaRecord:
    write = ProviderCall.objects.get(proposal=proposal, operation="FC-CIE")
    assert (write.state, write.attempts) == (CallState.SUCCESS, 1)
    assert ProviderEffectBarrier.objects.get(provider="focus").call_id == write.pk
    record = CienciaRecord.objects.select_related("read_call", "cycle_exception").get(
        call=write
    )
    assert record.document_key == chave
    assert record.confirmed_at is not None
    assert record.cycle_exception is not None
    assert record.cycle_exception.owner_id == record.owner_id
    assert record.cycle_exception.reason_code == FOLLOW_UP
    assert CycleEvent.objects.get(
        type="ciencia_registrada", payload__record_id=str(record.pk)
    ).payload["call_id"] == str(write.pk)
    return record


def test_registered_fake_command_emits_only_verified_exact_receipt(
    settings: SettingsWrapper, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    capture_world(settings, tmp_path, monkeypatch)
    monkeypatch.chdir(tmp_path)
    output, peer = StringIO(), PeerTrace(monkeypatch)
    refusal = _command(output)
    if refusal:
        assert (output.getvalue(), _receipt_paths(tmp_path)) == ("", [])
        if refusal[1] == "cenario_ou_ambiente_nao_permitido":
            assert not Tenant.objects.filter(slug__startswith="pq-focus-").exists()
    assert refusal is None, f"fake command refused without receipt: {refusal!r}"
    peer.check()
    (path,) = _receipt_paths(tmp_path)
    assert (tmp_path / output.getvalue().strip()) == path
    raw = path.read_text()
    receipt = json.loads(raw)
    assert len(raw.encode()) < 1024
    assert receipt.pop("elapsed_seconds") >= 0
    tenant = Tenant.objects.get(slug__startswith="pq-focus-", is_active=False)
    with tenant_context(tenant.pk):
        proposal = ActionProposal.objects.get()
        approval = proposal.approvals.get(decision="approve")
        assert approval.digest == proposal.digest
        assert ActionExecution.objects.get(proposal=proposal).digest == approval.digest
        assert approval.approver_id != proposal.initiator_id
        record = _post_evidence(proposal)
        read = record.read_call
        assert read is not None
        assert record.verified_at == read.finalized_at is not None
        assert (read.operation, read.state) == ("FC-CIE-R", CallState.SUCCESS)
        assert read.proposal_id == proposal.pk
        frozen = json.loads(bytes(proposal.manifest_bytes))["documents"]
        assert [row["chave"] for row in frozen] == [record.document_key]
        assert read.fiscal_revision_id == record.fiscal_revision_ref
        assert record.call.fiscal_revision_id == record.fiscal_revision_ref
        assert read.link_id == record.call.link_id
        read_request = record.call.request_digest + read.request_digest
        read_response = record.call.response_digest + read.response_digest
        assert receipt == {
            "provider": "focus",
            "scenario": "ciencia",
            "environment": "fake",
            "http_status": 200,
            "billing_class": "incluido_no_plano",
            "request_digest": sha256(read_request.encode()).hexdigest(),
            "response_digest": sha256(read_response.encode()).hexdigest(),
            "parsed_fields": {
                "event_type": "ciencia",
                "environment": "fake",
                "documents": 1,
                "read_back": True,
                "separated_approval": True,
                "follow_up": True,
            },
        }
    sys.stdout.write(f"\nAXRM_022_QUALIFICATION={raw}")


@pytest.mark.parametrize("environment", ["trial", "producao"])
def test_command_refuses_non_fake_before_opening_world_or_peer(
    environment: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    module = sys.modules[MODULE]
    output = StringIO()
    with patch.multiple(
        module, _synthetic_world=DEFAULT, _fake_origin=DEFAULT
    ) as boundaries:
        code = "ambiente_nao_permitido"
        if environment == "producao":
            code = f"cenario_ou_{code}"
        assert _command(output, environment) == ("CommandError", code)
        assert not any(mock.called for mock in boundaries.values())
    assert (output.getvalue(), _receipt_paths(tmp_path)) == ("", [])


@pytest.mark.parametrize("fault", ["no-read", "no-verification", "wrong-recipient"])
def test_unverified_read_withholds_receipt_but_keeps_post(
    fault: str,
    settings: SettingsWrapper,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    capture_world(settings, tmp_path, monkeypatch)
    monkeypatch.chdir(tmp_path)
    output = StringIO()
    peer = PeerTrace(monkeypatch, wrong_recipient=fault == "wrong-recipient")
    if fault == "no-read":
        monkeypatch.setattr(ciencia, "_reconcile", lambda *_: False)
    elif fault == "no-verification":
        monkeypatch.setattr(ciencia, "keep_confirmation", lambda *_: None)
    refusal = _command(output)
    peer.check(
        read=fault != "no-read",
        recipient="11444777000161" if fault == "wrong-recipient" else SYNTHETIC_CNPJ,
    )
    tenant = Tenant.objects.get(slug__startswith="pq-focus-", is_active=False)
    with tenant_context(tenant.pk):
        proposal = ActionProposal.objects.get()
        record = _post_evidence(proposal)
        assert refusal == ("CommandError", "ciencia_de_qualificacao_nao_confirmada")
        assert (output.getvalue(), _receipt_paths(tmp_path)) == ("", [])
        assert record.verified_at is None
        reads = list(
            ProviderCall.objects.filter(proposal=proposal, operation="FC-CIE-R")
        )
        if fault == "no-read":
            assert (reads, record.read_call_id) == ([], None)
        else:
            (read,) = reads
            assert read.pk == record.read_call_id
            assert (read.attempts, read.http_status) == (1, 200)
            expected = (
                CallState.SUCCESS if fault == "no-verification" else CallState.FAILED
            )
            assert read.state == expected
            if fault == "wrong-recipient":
                assert read.provider_code == "ciencia_nao_confirmada"


@pytest.fixture
def homologacao(
    settings: SettingsWrapper, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[tuple[dict[str, str], FakeFocus, Mock]]:
    capture_world(settings, tmp_path, monkeypatch)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("FOCUS_QUALIFICATION_COMPANY_REF", "900019")
    monkeypatch.setenv("FOCUS_QUALIFICATION_CNPJ", CLIENT)
    monkeypatch.setenv("FOCUS_QUALIFICATION_CIENCIA_CHAVE", SELECTED)
    monkeypatch.setenv(
        secret_variable("focus/qualificacao/company/900019/homologacao"),
        "synthetic-peer",
    )
    panel = {
        "certificate_cnpj": CLIENT,
        "valid_from": "2026-09-18",
        "valid_to": "2026-10-21",
        "observed_at": "2026-09-20T09:00:00-03:00",
        "source_ref": "synthetic-owner-panel-observation",
    }
    monkeypatch.setenv(PANEL, json.dumps(panel))
    listing = page([item(), item(2, index=2)])
    peer = FakeFocus((listing, accepted(), provider_state(2)))
    scan = "apps.obligations.fiscal_ingest.scanner_from_settings"
    with peer, patch(scan, side_effect=FakeScanner) as scanner:
        for origin in ORIGINS:
            monkeypatch.setitem(ORIGINS, origin, peer.origin)
        yield panel, peer, scanner


@pytest.mark.parametrize("credential", ["vencendo", "ativa"])
def test_homologacao_command_emits_verified_panel_receipt(
    credential: str,
    homologacao: tuple[dict[str, str], FakeFocus, Mock],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    panel, peer, scanner = homologacao
    end = "2026-10-20" if credential == "vencendo" else panel["valid_to"]
    monkeypatch.setenv(PANEL, json.dumps({**panel, "valid_to": end}))
    output = StringIO()
    refusal = _command(output, "homologacao")
    if refusal == ("CommandError", "ambiente_nao_permitido"):
        assert not peer.requests
        assert (output.getvalue(), _receipt_paths(tmp_path)) == ("", [])
        assert not Tenant.objects.filter(slug__startswith="pq-focus-").exists()
    assert refusal is None, f"homologacao command refused without receipt: {refusal!r}"
    assert SCENARIOS["focus", "ciencia"].environments == {"fake", "homologacao"}
    target = f"{COLLECTION}/{SELECTED}"
    assert [
        (r.method, urlsplit(r.path).path, parse_qs(urlsplit(r.path).query), r.body)
        for r in peer.requests
    ] == [
        ("GET", COLLECTION, {"cnpj": [CLIENT], "versao": ["0"]}, b""),
        ("POST", f"{target}/manifesto", {}, b'{"tipo":"ciencia"}'),
        ("GET", target, {"cnpj": [CLIENT], "completa": ["1"]}, b""),
    ]
    assert scanner.call_count == 2
    (path,) = _receipt_paths(tmp_path)
    raw = path.read_text()
    receipt = json.loads(raw)
    assert len(raw.encode()) < 1024
    private = (SELECTED, CLIENT, "synthetic-peer", panel["source_ref"])
    assert not any(value in raw for value in private)
    tenant = Tenant.objects.get(slug__startswith="pq-focus-", is_active=False)
    with tenant_context(tenant.pk):
        proposal = ActionProposal.objects.get()
        record = _post_evidence(proposal, SELECTED)
        write, read = record.call, record.read_call
        assert read is not None
        assert record.verified_at == read.finalized_at is not None
        assert (read.operation, read.state) == ("FC-CIE-R", CallState.SUCCESS)
        assert read.link_id == write.link_id
        assert read.proposal_id == proposal.pk
        assert record.environment == receipt["environment"] == "homologacao"
        approval = proposal.approvals.get(decision="approve", digest=proposal.digest)
        assert approval.approver_id != proposal.initiator_id
        frozen = json.loads(bytes(proposal.manifest_bytes))["documents"]
        assert [row["chave"] for row in frozen] == [SELECTED]
        link = write.link
        assert link.provider_company_ref == "900019"
        assert link.certificate_cnpj == CLIENT
        assert link.credential_state == credential
        assert str(link.certificate_valid_from) == panel["valid_from"]
        assert str(link.certificate_valid_to) == end
        for name in ("request_digest", "response_digest"):
            pair = getattr(write, name) + getattr(read, name)
            assert receipt[name] == sha256(pair.encode()).hexdigest()
    fields = receipt["parsed_fields"]
    assert (fields["read_back"], fields["follow_up"]) == (True, True)
    assert fields["company_status_observed_at"] == panel["observed_at"]
    source_digest = sha256(panel["source_ref"].encode()).hexdigest()
    assert fields["company_status_source_ref_sha256"] == source_digest
    sys.stdout.write(f"\nAXRM_022_HOMOLOGACAO={raw}")


@pytest.mark.parametrize(
    ("field", "value"),
    [
        pytest.param("raw", None, id="missing-panel"),
        pytest.param("raw", "{", id="malformed-json"),
        pytest.param("raw", "null", id="not-an-object"),
        pytest.param("raw", "{}", id="missing-fields"),
        pytest.param("raw", "[" * 1050, id="too-deep"),
        pytest.param("raw", " " * 4096, id="oversized"),
        pytest.param("extra", "unused", id="unexpected-field"),
        pytest.param("source_ref", 12, id="nontext-field"),
        pytest.param("certificate_cnpj", COUNTERPART, id="other-certificate"),
        pytest.param("valid_to", "not-a-date", id="invalid-date"),
        pytest.param("valid_from", "2026-09-21", id="not-yet-valid"),
        pytest.param("valid_to", "2026-09-19", id="expired"),
        pytest.param("observed_at", "2026-09-20T09:00:00", id="naive-clock"),
        pytest.param("observed_at", "2026-09-20T11:59:59-01:00", id="future-clock"),
        pytest.param("source_ref", " \t", id="blank-source"),
        pytest.param("source_ref", "a" * 129, id="long-source"),
        pytest.param("COMPANY_REF", " ", id="no-company"),
        pytest.param("CNPJ", "123", id="invalid-cnpj"),
        pytest.param("CIENCIA_CHAVE", KEY[:-1], id="short-key"),
        pytest.param("CIENCIA_CHAVE", "é" + KEY[1:], id="nonascii-key"),
        pytest.param("CIENCIA_CHAVE", "-" + KEY[1:], id="punctuated-key"),
        pytest.param("COMPANY_REF", None, id="unset-company"),
        pytest.param("CIENCIA_CHAVE", None, id="unset-key"),
    ],
)
def test_homologacao_refuses_bad_input_before_world_or_wire(
    field: str,
    value: str | int | None,
    homologacao: tuple[dict[str, str], FakeFocus, Mock],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    panel, peer, _ = homologacao
    code = "evidencia_local_de_status_da_empresa_ausente_ou_invalida"
    selection_input = field.isupper()
    if selection_input:
        code = "nota_exata_de_qualificacao_ausente"
    if value is None:
        monkeypatch.delenv(f"FOCUS_QUALIFICATION_{field}" if selection_input else PANEL)
    elif selection_input:
        monkeypatch.setenv(f"FOCUS_QUALIFICATION_{field}", str(value))
    elif field == "raw":
        raw = str(value)
        monkeypatch.setenv(PANEL, raw + json.dumps(panel) if raw.isspace() else raw)
    else:
        monkeypatch.setenv(PANEL, json.dumps({**panel, field: value}))
    output = StringIO()
    tenants = Tenant.objects.count()
    refusal = _command(output, "homologacao")
    assert (peer.requests, Tenant.objects.count()) == ([], tenants)
    assert refusal == ("CommandError", code)
    assert (output.getvalue(), _receipt_paths(tmp_path)) == ("", [])


def test_ciencia_scenario_refuses_production_before_creating_a_world(
    homologacao: tuple[dict[str, str], FakeFocus, Mock],
) -> None:
    tenants = Tenant.objects.count()
    with pytest.raises(ValueError, match=r"^ambiente_de_qualificacao_nao_permitido$"):
        SCENARIOS["focus", "ciencia"].run("producao")
    assert (homologacao[1].requests, Tenant.objects.count()) == ([], tenants)
