"""Qualify one exact-approved received NF-e on fake or homologation."""

from __future__ import annotations

import json
import os
import threading
from contextlib import contextmanager, nullcontext
from datetime import date, datetime, timedelta
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, HTTPServer
from time import monotonic
from typing import TYPE_CHECKING
from unittest.mock import patch
from urllib.parse import urlsplit
from uuid import uuid4

from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.core.management.base import CommandError
from django.db.models import F
from django.test import override_settings
from django.utils import timezone

from apps.accounts.models import User
from apps.clients.models import (
    ClientAssignment,
    ClientCompany,
    ClientStatus,
    Engagement,
    TaxProfile,
)
from apps.core.tenancy import tenant_context
from apps.cycles.effects.build import NFE_KEY_LENGTH
from apps.cycles.effects.executors import execute
from apps.cycles.effects.inputs import ProposalDraft, ProposalInput
from apps.cycles.effects.manifest import ActionKind
from apps.cycles.models import ActionProposal, PlaybookVersion
from apps.cycles.packs import install_system_packs
from apps.cycles.scanning import FakeScanner
from apps.cycles.services.approvals import approve, propose
from apps.cycles.services.cycle import open_cycle
from apps.integrations.authority import EXPIRY_WINDOW_DAYS
from apps.integrations.call_models import CallState
from apps.integrations.ciencia_models import CienciaRecord
from apps.integrations.focus.adapter import _normalized_cnpj
from apps.integrations.focus.capture import ensure_stream, synchronize
from apps.integrations.focus.ciencia import process_batch
from apps.integrations.focus.ciencia_work import FOLLOW_UP
from apps.integrations.focus.qualification import SYNTHETIC_CNPJ, _synthetic_world
from apps.integrations.models import AuthorityRecord, ClientProviderLink
from apps.integrations.serpro.qualification import (
    QualificationEvidence,
    Scenario,
    register_scenario,
)
from apps.obligations.models import Document, FiscalDocument
from apps.tenants.models import Membership, Tenant, TenantRole

if TYPE_CHECKING:
    from collections.abc import Iterator

    from apps.integrations.transport_types import Environment

SYNTHETIC_KEY = "33" + "0" * 42
COLLECTION = "/v2/nfes_recebidas"
PANEL_INPUT_LIMIT, PANEL_REFERENCE_LIMIT, PANEL_FIELD_COUNT = 4096, 128, 5


def _fake_handler(cnpj: str) -> type[BaseHTTPRequestHandler]:
    instant = timezone.now().isoformat()
    target = f"{COLLECTION}/{SYNTHETIC_KEY}"
    registered = False
    summary = {
        "chave_nfe": SYNTHETIC_KEY,
        "versao": 1,
        "situacao": "autorizada",
        "data_emissao": instant,
        "nfe_completa": False,
        "documento_emitente": "11444777000161",
        "nome_emitente": "Emitente sintetico",
        "valor_total": "100.00",
    }

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: str) -> None:  # noqa: A002
            """Keep even synthetic peer payloads out of logs."""

        def reply(self, body: object, status: int = 200) -> None:
            payload = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def do_GET(self) -> None:
            path = urlsplit(self.path).path
            if path == COLLECTION:
                self.reply([summary])
            elif path == target:
                self.reply(
                    {
                        **summary,
                        "cnpj_destinatario": cnpj,
                        "manifestacao_destinatario": "ciencia" if registered else None,
                        "protocolo_nota_fiscal": {
                            "chave_nfe": SYNTHETIC_KEY,
                            "status": "100",
                            "data_recebimento": instant,
                        },
                    }
                )
            else:
                self.reply({}, 404)

        def do_POST(self) -> None:
            nonlocal registered
            body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
            if self.path != f"{target}/manifesto" or body != b'{"tipo":"ciencia"}':
                self.reply({}, 400)
                return
            registered = True
            self.reply(
                {
                    "status": "evento_registrado",
                    "status_sefaz": "135",
                    "protocolo": "891170005150285",
                    "tipo": "ciencia",
                }
            )

    return Handler


@contextmanager
def _fake_origin(cnpj: str) -> Iterator[str]:
    with HTTPServer(("127.0.0.1", 0), _fake_handler(cnpj)) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}"
        finally:
            server.shutdown()
            thread.join()


def _panel_status(cnpj: str) -> tuple[tuple[date, date], str, str]:
    message = "evidencia_local_de_status_da_empresa_ausente_ou_invalida"
    raw = os.environ.get("FOCUS_QUALIFICATION_COMPANY_STATUS", "")
    if len(raw) > PANEL_INPUT_LIMIT:
        raise CommandError(message)
    try:
        status = json.loads(raw)
        start = date.fromisoformat(status["valid_from"])
        end = date.fromisoformat(status["valid_to"])
        observed = datetime.fromisoformat(status["observed_at"])
        reported, reference = status["certificate_cnpj"], status["source_ref"]
        source = reference.encode()
    except (AttributeError, KeyError, RecursionError, TypeError, ValueError):
        raise CommandError(message) from None
    if (
        len(status) != PANEL_FIELD_COUNT
        or reported != cnpj
        or not start <= timezone.localdate() <= end
        or timezone.is_naive(observed)
        or observed > timezone.now()
        or not reference.strip()
        or len(reference) > PANEL_REFERENCE_LIMIT
    ):
        raise CommandError(message)
    return (start, end), observed.isoformat(), sha256(source).hexdigest()


def _setup(
    tenant: Tenant, link: ClientProviderLink, dates: tuple[date, date] | None
) -> tuple[User, User]:
    owner = (
        # PLATFORM_QUERY_OK: the one fresh synthetic firm's qualification owner.
        Membership.objects.select_related("user")
        .get(tenant=tenant, role=TenantRole.OWNER, client__isnull=True)
        .user
    )
    initiator = User.objects.create_user(email=f"pq-ciencia-{uuid4().hex}@example.test")
    # PLATFORM_QUERY_OK: a second named human authority in this synthetic firm.
    Membership.objects.create(
        tenant=tenant, user=initiator, role=TenantRole.STAFF_ACCOUNTANT, client=None
    )
    today = timezone.localdate()
    with tenant_context(tenant.pk):
        client = link.client
        ClientCompany.objects.filter(pk=client.pk).update(status=ClientStatus.ACTIVE)
        ClientAssignment.objects.create(tenant=tenant, client=client, user=initiator)
        start, end = dates or (today, today + timedelta(days=365))
        link.status = "ativa"
        expiring = (end - today).days <= EXPIRY_WINDOW_DAYS
        link.credential_state = "vencendo" if expiring else "ativa"
        link.streams = ["nfe_recebidas"]
        link.capture_start_month = today.replace(day=1)
        link.certificate_cnpj = client.cnpj
        link.certificate_valid_from, link.certificate_valid_to = start, end
        link.save()
        raw = b"%PDF-1.4\n% Synthetic qualification only; no legal effect\n%%EOF\n"
        key = default_storage.save(
            f"qualification/{tenant.pk}/{uuid4()}.pdf", ContentFile(raw)
        )
        evidence = Document.objects.create(
            tenant=tenant,
            client=client,
            uploaded_by=owner,
            client_upload=False,
            portal_visible=False,
            acquisition_origin="upload_equipe",
            storage_key=key,
            sha256=sha256(raw).hexdigest(),
            original_filename="qualificacao-ciencia.pdf",
            content_type="application/pdf",
            byte_size=len(raw),
        )
        for kind, service in (
            ("autorizacao_captura", "captura_nfe"),
            ("autorizacao_ciencia", "ciencia"),
        ):
            AuthorityRecord.objects.create(
                tenant=tenant,
                client=client,
                kind=kind,
                service=service,
                code="autorizacao_cliente",
                status="ativa",
                valid_from=today,
                declared_by=owner,
                verified_by=owner,
                evidence_document=evidence,
            )
    return owner, initiator


def _approved_batch(
    tenant: Tenant,
    document: FiscalDocument,
    owner: User,
    initiator: User,
    link: ClientProviderLink,
) -> ActionProposal:
    if document.issue_date is None:
        message = "nota_de_qualificacao_sem_emissao"
        raise CommandError(message)
    period = document.issue_date.replace(day=1)
    with tenant_context(tenant.pk):
        install_system_packs(tenant)
        engagement = Engagement.objects.create(
            tenant=tenant,
            client_id=document.client_id,
            service_kind="mei_mensal",
            starts_on=period,
            responsible=owner,
            provenance="staff_entry",
        )
        TaxProfile.objects.create(
            tenant=tenant,
            client_id=document.client_id,
            regime="mei",
            valid_from=period,
            provenance="staff_entry",
        )
        definition = PlaybookVersion.objects.get(
            playbook__key="mei-mensal", state="published"
        )
        cycle = open_cycle(
            owner,
            engagement.pk,
            period,
            definition.pk,
            idempotency_key=f"pq-ciencia:{document.pk}",
        )
        proposal = propose(
            initiator,
            cycle.id,
            ProposalDraft(
                ProposalInput(
                    action_kind=ActionKind.FISCAL_MANIFESTATION,
                    step_key="ciencia",
                    fiscal_document_ids=(document.pk,),
                    provider_link_id=link.pk,
                ),
                expires_at=timezone.now() + timedelta(hours=72),
            ),
            expected_version=cycle.version,
        )
        approval = approve(owner, proposal.pk, expected_version=proposal.version)
        result = execute(
            initiator, proposal.pk, expected_version=approval.proposal.version
        )
        if not result.executed:
            message = "lote_de_qualificacao_nao_aprovado"
            raise CommandError(message)
        return result.proposal


def _receipt(
    proposal: ActionProposal, document: FiscalDocument, owner: User, started: float
) -> QualificationEvidence:
    # The POST owns the event and duty before any GET. Only the linked, verified
    # read qualifies; this reporter never rolls back, retries or settles a call.
    verified = CienciaRecord.objects.filter(
        document_key=document.document_key,
        environment=document.environment,
        call__proposal=proposal,
        call__fiscal_revision_id=document.current_revision_id,
        call__operation="FC-CIE",
        call__state=CallState.SUCCESS,
        read_call__proposal=proposal,
        read_call__fiscal_revision_id=F("call__fiscal_revision_id"),
        read_call__link_id=F("call__link_id"),
        read_call__operation="FC-CIE-R",
        read_call__state=CallState.SUCCESS,
        verified_at__isnull=False,
        cycle_exception__owner=owner,
        cycle_exception__reason_code=FOLLOW_UP,
    )
    record = verified.select_related("call", "read_call").first()
    if record is None or record.read_call is None:
        message = "ciencia_de_qualificacao_nao_confirmada"
        raise CommandError(message)
    read = record.read_call
    write = record.call
    return QualificationEvidence(
        sha256((write.request_digest + read.request_digest).encode()).hexdigest(),
        sha256((write.response_digest + read.response_digest).encode()).hexdigest(),
        read.http_status,
        read.billing_class,
        {
            "event_type": "ciencia",
            "environment": document.environment,
            "documents": 1,
            "read_back": True,
            "separated_approval": True,
            "follow_up": True,
        },
        monotonic() - started,
    )


def _case(
    origin: str,
    company: str,
    cnpj: str,
    chave: str,
    dates: tuple[date, date] | None = None,
) -> QualificationEvidence:
    environment: Environment = "fake" if origin else "homologacao"
    world = _synthetic_world(environment, company, cnpj)
    started = monotonic()
    try:
        with override_settings(
            PROVIDERS_PAUSED=False,
            FOCUS_PAUSED=False,
            FOCUS_ENVIRONMENT=environment,
            FOCUS_FAKE_ORIGIN=origin,
            **({"CLAMAV_ENABLED": True} if origin else {}),
        ):
            owner, initiator = _setup(world.tenant, world.link, dates)
            fake_scan = patch(
                "apps.obligations.fiscal_ingest.scanner_from_settings",
                return_value=FakeScanner(),
            )
            with fake_scan if origin else nullcontext():
                stream = ensure_stream(world.link, "nfe_recebidas")
                synchronize(world.tenant.pk, stream.pk)
            with tenant_context(world.tenant.pk):
                document = FiscalDocument.objects.get(
                    client_id=world.link.client_id,
                    environment=environment,
                    family="nfe",
                    document_key=chave,
                    summary_only=True,
                )
            proposal = _approved_batch(
                world.tenant, document, owner, initiator, world.link
            )
            process_batch(world.tenant.pk, proposal.pk)
            with tenant_context(world.tenant.pk):
                return _receipt(proposal, document, owner, started)
    finally:
        world.tenant.is_active = False
        world.tenant.save(update_fields=["is_active"])


def qualify_ciencia(environment: Environment) -> QualificationEvidence:
    """Register and verify the exact received NF-e; never use production."""
    if environment == "fake":
        with _fake_origin(SYNTHETIC_CNPJ) as origin:
            company = str(uuid4().int % 10**14)
            return _case(origin, company, SYNTHETIC_CNPJ, SYNTHETIC_KEY)
    if environment != "homologacao":
        message = "ambiente_de_qualificacao_nao_permitido"
        raise ValueError(message)
    company = os.environ.get("FOCUS_QUALIFICATION_COMPANY_REF", "").strip()
    cnpj = _normalized_cnpj(os.environ.get("FOCUS_QUALIFICATION_CNPJ", ""))
    chave = os.environ.get("FOCUS_QUALIFICATION_CIENCIA_CHAVE", "")
    exact_key = len(chave) == NFE_KEY_LENGTH and chave.isascii() and chave.isalnum()
    if not (company and cnpj and exact_key):
        message = "nota_exata_de_qualificacao_ausente"
        raise CommandError(message)
    dates, observed, source_digest = _panel_status(cnpj)
    receipt = _case("", company, cnpj, chave, dates)
    receipt.parsed_fields["company_status_observed_at"] = observed
    receipt.parsed_fields["company_status_source_ref_sha256"] = source_digest
    return receipt


register_scenario(
    Scenario("focus", "ciencia", frozenset({"fake", "homologacao"}), qualify_ciencia)
)
