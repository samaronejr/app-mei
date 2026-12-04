"""Synthetic authority graph for the Ciência assessment and exact-batch tests."""

from __future__ import annotations

import json
from contextlib import nullcontext
from dataclasses import dataclass, replace
from datetime import timedelta
from functools import partial
from hashlib import sha256
from html import unescape
from importlib import import_module
from importlib.util import find_spec
from typing import TYPE_CHECKING

from django.test import override_settings
from django.urls import reverse
from django.utils import timezone

from apps.clients.models import ClientAssignment
from apps.core.tenancy import tenant_context
from apps.cycles.effects.executors import ExecutionResult, execute
from apps.cycles.effects.inputs import ProposalDraft, ProposalInput
from apps.cycles.effects.manifest import ActionKind
from apps.cycles.models import ActionProposal, ServiceCycle
from apps.cycles.services.approvals import DecisionResult, approve, propose
from apps.integrations import call_contracts
from apps.integrations.call_contracts import CallRequest
from apps.integrations.call_models import (
    ProviderCall,
    ProviderCallAttempt,
    ProviderEffectBarrier,
)
from apps.integrations.call_protocol import begin_io, claim, reserve
from apps.integrations.models import AuthorityRecord
from apps.obligations.models import Document, FiscalDocument
from tests.fakes.focus import FakeFocus
from tests.fakes.provider import Reply
from tests.integrations.capture_fixtures import (
    START,
    CaptureWorld,
    capture_world,
    key,
)
from tests.obligations.fiscal_fixtures import CLIENT, summary

if TYPE_CHECKING:
    from collections.abc import Callable
    from datetime import datetime
    from pathlib import Path
    from types import ModuleType
    from uuid import UUID

    import pytest
    from django.test import Client
    from pytest_django.fixtures import SettingsWrapper

    from apps.accounts.models import User
    from apps.integrations.ciencia_models import CienciaRecord
    from tests.cycles.cycle_fixtures import CycleSetup

AUTHORIZATION_AT = "2026-09-16T08:00:00-03:00"
FOLLOW_UP = "manifestacao_conclusiva_pendente"
RESOLUTION = "apps.integrations.focus.ciencia_resolution"


def accepted() -> Reply:
    return Reply(
        body=json.dumps(
            {
                "status": "evento_registrado",
                "status_sefaz": "135",
                "tipo": "ciencia",
                "protocolo": "891170005150285",
            }
        ).encode()
    )


def provider_state(
    index: int = 1,
    *,
    manifestation: str | None = "ciencia",
    recipient: str = CLIENT,
    authorized_at: str | None = AUTHORIZATION_AT,
) -> Reply:
    body: dict[str, object] = {
        "chave_nfe": key(index),
        "cnpj_destinatario": recipient,
        "manifestacao_destinatario": manifestation,
        "situacao": "autorizada",
        "data_emissao": "2026-09-15T12:30:00-03:00",
        "nfe_completa": False,
    }
    if authorized_at is not None:
        body["protocolo_nota_fiscal"] = {
            "chave_nfe": key(index),
            "status": "100",
            "data_recebimento": authorized_at,
        }
    return Reply(body=json.dumps(body).encode())


def ciencia_api() -> ModuleType:
    """Resolve the real worker only after an assertion explains a missing feature."""
    name = "apps.integrations.focus.ciencia"
    assert find_spec(name) is not None, (
        "AXRM-022 needs the journaled Ciencia registration and GET reconciliation."
    )
    return import_module(name)


def worker() -> ModuleType:
    """The worker, resolved at call time: a parent fails on this assertion."""
    api = ciencia_api()
    assert hasattr(api, "process_batch"), (
        "AXRM-022 22-11 must deliver the single-POST Ciencia worker."
    )
    return api


def resolution() -> ModuleType:
    """The 22-09a commands, resolved at call time: a parent fails on an assertion."""
    assert find_spec(RESOLUTION) is not None, (
        "AXRM-022 22-09a must deliver the per-key conclusive resolution."
    )
    return import_module(RESOLUTION)


def manifestation_kind() -> ActionKind:
    """Make a missing action fail on its contract, rather than during collection."""
    assert "fiscal_manifestation" in {kind.value for kind in ActionKind}, (
        "AXRM-022 must register fiscal_manifestation inside manifest V1."
    )
    return ActionKind("fiscal_manifestation")


def register_ciencia(monkeypatch: pytest.MonkeyPatch) -> None:
    """Register the Focus effect for this one test; monkeypatch restores the registry.

    Production registers it only at 22-14. Resolved at call time, so a parent without
    the registry registers nothing and its propose refuses on its own contract.
    """
    if hasattr(import_module("apps.cycles.effects.build"), "FISCAL_EFFECTS"):
        from apps.cycles.effects.build import FISCAL_EFFECTS  # noqa: PLC0415
        from apps.integrations.focus import ciencia_binding  # noqa: PLC0415

        monkeypatch.setitem(FISCAL_EFFECTS, manifestation_kind(), ciencia_binding)


def install_ciencia(monkeypatch: pytest.MonkeyPatch) -> None:
    """Install FC-CIE's complete policy and its exact read, for this one test.

    Production registers nothing until 22-14; 22-11a pins the shipped `register()`
    equal to this, on a copied registry. Resolved at call time: a parent without a
    policy installs nothing, and its protocol refuses the unregistered operation on
    its own; one without `recover` (22-10c) installs both operations without it, and
    replays nothing.
    """
    if find_spec("apps.integrations.focus.ciencia_policy") is None:
        return
    from apps.integrations.budget import BudgetPolicy  # noqa: PLC0415
    from apps.integrations.focus import (  # noqa: PLC0415
        ciencia_policy,
        ciencia_recovery,
    )

    recover = vars(ciencia_recovery).get("recover")
    operation = call_contracts.Operation(
        "FC-CIE",
        "focus",
        "v1",
        "registration",
        "document_capture",
        "incluido_no_plano",
        BudgetPolicy(ciencia_policy.write_authority),
        decision_lock=ciencia_policy.decision_lock,
        before_io=ciencia_recovery.before_io,
    )
    if recover is not None:
        operation = replace(operation, recover=recover)
    monkeypatch.setitem(call_contracts._OPERATIONS, "FC-CIE", operation)
    if hasattr(ciencia_policy, "read_authority"):
        read = call_contracts.Operation(
            "FC-CIE-R",
            "focus",
            "v1",
            "read",
            "document_capture",
            "incluido_no_plano",
            BudgetPolicy(ciencia_policy.read_authority),
            before_io=ciencia_recovery.before_io,
        )
        if recover is not None:
            read = replace(read, recover=recover)
        monkeypatch.setitem(call_contracts._OPERATIONS, "FC-CIE-R", read)


def request_of(call: ProviderCall) -> CallRequest:
    """The stored call's own request, as the protocol receives it."""
    return CallRequest(
        call.operation, call.request_key, call.request_digest, call.business_effect_key
    )


def outcome(call: Callable[[], object]) -> object:
    """Run a real command; its result, or the exception it raised, is the assertion."""
    try:
        return call()
    except Exception as error:  # noqa: BLE001 - the outcome is the assertion
        return error


@dataclass
class CienciaWorld:
    """A real capture graph with private client authority evidence.

    `documents` are the received keys captured as summaries: for the XML import, and
    for an exact batch once the test registered the Focus effect.
    """

    capture: CaptureWorld
    authority: AuthorityRecord
    documents: tuple[FiscalDocument, ...] = ()

    @property
    def tenant_id(self) -> UUID:
        return self.capture.tenant_id

    @property
    def graph(self) -> CycleSetup:
        return self.capture.setup.graph

    def ingest_summary(
        self, index: int = 1, *, version: int = 101, total: str = "1500.25"
    ) -> FiscalDocument:
        """Advance one source head through the unchanged fiscal ingest contract."""
        return self.capture.ingest(
            version=version, summary={**summary(total=total), "chNFe": key(index)}
        )

    def attempt(
        self,
        *,
        actor: User | None = None,
        documents: tuple[FiscalDocument, ...] | None = None,
        expires_at: datetime | None = None,
        not_before: datetime | None = None,
        occurrence: int = 1,
    ) -> object:
        """Propose exactly the selected keys and the Focus link: a row or a refusal."""
        selected = self.documents if documents is None else documents
        with tenant_context(self.tenant_id):
            cycle = ServiceCycle.objects.get(pk=self.capture.setup.cycle.pk)
            draft = ProposalDraft(
                ProposalInput(
                    action_kind=manifestation_kind(),
                    step_key="ciencia",
                    occurrence=occurrence,
                    fiscal_document_ids=tuple(row.pk for row in selected),
                    provider_link_id=self.capture.link.pk,
                ),
                expires_at=expires_at or timezone.now() + timedelta(hours=72),
                not_before=not_before,
            )
            return outcome(
                lambda: propose(
                    actor or self.graph.staff,
                    cycle.pk,
                    draft,
                    expected_version=cycle.version,
                )
            )

    def proposal(
        self,
        *,
        actor: User | None = None,
        documents: tuple[FiscalDocument, ...] | None = None,
        expires_at: datetime | None = None,
        occurrence: int = 1,
    ) -> ActionProposal:
        """The frozen batch; a refusal fails here, on this assertion."""
        result = self.attempt(
            actor=actor,
            documents=documents,
            expires_at=expires_at,
            occurrence=occurrence,
        )
        assert isinstance(result, ActionProposal), result
        return result

    def approved(self, *, occurrence: int = 1) -> ActionProposal:
        """The owner approves the assigned accountant's exact finite batch."""
        proposal = self.proposal(occurrence=occurrence)
        with tenant_context(self.tenant_id):
            result = outcome(
                lambda: approve(
                    self.graph.actor, proposal.pk, expected_version=proposal.version
                )
            )
        assert isinstance(result, DecisionResult), result
        assert result.executable, result.reasons
        return result.proposal

    def queued(self, *, occurrence: int = 1) -> ActionProposal:
        """Queue the approved batch through the real executor; a refusal fails here."""
        proposal = self.approved(occurrence=occurrence)
        with tenant_context(self.tenant_id):
            result = outcome(
                lambda: execute(
                    self.graph.staff, proposal.pk, expected_version=proposal.version
                )
            )
        assert isinstance(result, ExecutionResult), result
        assert (result.executed, result.replayed) == (True, False)
        return result.proposal

    def start(self, call: ProviderCall) -> None:
        """Reserve, claim and start one queued key through the real protocol (KD-6).

        The start writes and reads back the key's private record before its permit;
        no byte is sent: the protocol's own crash path, and the cycle-gone edit (D-1).
        """
        reserved = outcome(
            lambda: reserve(self.tenant_id, call.link_id, request_of(call))
        )
        assert isinstance(reserved, ProviderCall), reserved
        ticket = claim(self.tenant_id, call.pk)
        assert ticket is not None
        begin_io(ticket)

    def prove(self, call: ProviderCall) -> None:
        """Record a started key's registered POST, as the worker does, for the
        cycle-gone edit (D-1) until 22-13's restores.

        Resolved at call time: a parent without owned duties records nothing, so
        each witness fails on its own duty assertion.
        """
        if find_spec("apps.integrations.focus.ciencia_work") is not None:
            from apps.integrations.focus.ciencia_work import (  # noqa: PLC0415
                keep_registered,
            )

            result = outcome(lambda: keep_registered(self.tenant_id, call.pk))
            assert result is None, result

    def uncertain(self, call: ProviderCall, monkeypatch: pytest.MonkeyPatch) -> None:
        """Start the key, let its lease lapse, and the next claim quarantines it.

        The protocol's own crash path (PROT): no byte is sent.
        """
        self.start(call)
        monkeypatch.setattr(timezone, "now", lambda: START + timedelta(hours=1))
        assert claim(self.tenant_id, call.pk) is None

    def register(
        self,
        *calls: ProviderCall,
        days: dict[int, int] | None = None,
        batch: ActionProposal | None = None,
    ) -> None:
        """The worker POSTs each key once and reads it back: the batch, or each call.

        Key `i`'s GET verifies its authorization on September `days[i]`; without a day
        the conservative issue date stands. A refusal or another request fails here.
        """
        api, days = worker(), days or {}
        replies: list[Reply] = []
        for call in calls:
            with tenant_context(self.tenant_id):
                chave = ProviderCall.objects.values_list(
                    "fiscal_revision__document__document_key", flat=True
                ).get(pk=call.pk)
            index = int(chave[2:])  # capture_fixtures.key
            day = days.get(index)
            at = None if day is None else f"2026-09-{day}T08:00:00-03:00"
            replies += [accepted(), provider_state(index, authorized_at=at)]
        runs = (
            [partial(api.process_batch, self.tenant_id, batch.pk)]
            if batch is not None
            else [
                partial(api.process_registration, self.tenant_id, c.pk) for c in calls
            ]
        )
        with (
            FakeFocus(tuple(replies)) as fake,
            override_settings(FOCUS_FAKE_ORIGIN=fake.origin),
        ):
            results = [outcome(run) for run in runs]
        assert results == [None] * len(runs), results
        assert [row.method for row in fake.requests] == ["POST", "GET"] * len(calls)

    def reconcile(self, call: ProviderCall) -> object:
        """Read the key back by its exact GET and confirm it: the result or refusal."""
        return outcome(lambda: ciencia_api().reconcile_ciencia(self.tenant_id, call.pk))

    def registered(self, days: dict[int, int] | None = None) -> ActionProposal:
        """Queue the batch, then run it through the worker (`register`)."""
        proposal = self.queued()
        self.register(*self.calls(), days=days, batch=proposal)
        return proposal

    def provider_rows(self) -> tuple[int, int, int]:
        """Every provider call, attempt and barrier this tenant holds."""
        with tenant_context(self.tenant_id):
            return (
                ProviderCall.objects.count(),
                ProviderCallAttempt.objects.count(),
                ProviderEffectBarrier.objects.count(),
            )

    def resolve(
        self,
        proposal: ActionProposal,
        index: int,
        evidence: dict[str, str],
        *,
        version: int,
        actor: User | None = None,
    ) -> object:
        """Resolve key `index` through the service: its result or its refusal."""
        return self.quietly(
            lambda: resolution().resolve_entry(
                actor or self.graph.actor,
                proposal.pk,
                key(index),
                expected_version=version,
                resolution=evidence,
            )
        )

    def resolve_record(
        self,
        record: CienciaRecord,
        evidence: dict[str, str],
        *,
        version: int,
        actor: User | None = None,
    ) -> object:
        """Resolve one owned key by its record, cycle or no cycle (22-09b)."""
        return self.quietly(
            lambda: resolution().resolve_record(
                actor or self.graph.actor,
                record.pk,
                expected_version=version,
                resolution=evidence,
            )
        )

    def quietly(self, command: Callable[[], object], *, scoped: bool = True) -> object:
        """Run one resolution command: its result or its refusal.

        Never a provider write (P2): the command adds no call, attempt or barrier,
        and no request reaches a fake Focus opened around it. An HTTP request
        (`scoped=False`) sets its own tenant context, as in production.
        """
        before = self.provider_rows()
        with (
            FakeFocus(()) as fake,
            override_settings(FOCUS_FAKE_ORIGIN=fake.origin),
            tenant_context(self.tenant_id) if scoped else nullcontext(),
        ):
            result = outcome(command)
        assert (fake.requests, self.provider_rows()) == ([], before)
        return result

    def card(self, proposal: ActionProposal, browser: Client | None = None) -> str:
        """The approval card as its reader sees it, character references decoded."""
        response = (browser or self.capture.setup.firm()).get(
            reverse("approval-card", args=[proposal.pk])
        )
        assert response.status_code == 200, response.status_code
        return unescape(response.content.decode())

    def calls(self, *, operation: str = "FC-CIE") -> list[ProviderCall]:
        """Read only this client's scoped registration or reconciliation calls."""
        with tenant_context(self.tenant_id):
            return list(
                ProviderCall.objects.filter(
                    client_id=self.capture.link.client_id, operation=operation
                ).order_by("created_at", "pk")
            )


def ciencia_world(
    settings: SettingsWrapper,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    received: int = 0,
) -> CienciaWorld:
    """Reuse capture, clocks, RLS, budget and company-token fixtures unchanged."""
    captured = capture_world(settings, tmp_path, monkeypatch)
    graph = captured.setup.graph
    evidence = b"synthetic-client-ciencia-authorization"
    with tenant_context(captured.tenant_id):
        ClientAssignment.objects.create(
            tenant=graph.tenant, client=graph.client, user=graph.staff
        )
        document = Document.objects.create(
            tenant=graph.tenant,
            client=graph.client,
            uploaded_by=graph.actor,
            client_upload=False,
            portal_visible=False,
            acquisition_origin="upload_equipe",
            sha256=sha256(evidence).hexdigest(),
            original_filename="autorizacao-ciencia.pdf",
            content_type="application/pdf",
            byte_size=len(evidence),
        )
        authority = AuthorityRecord.objects.create(
            tenant=graph.tenant,
            client=graph.client,
            kind="autorizacao_ciencia",
            service="ciencia",
            code="autorizacao_cliente",
            status="ativa",
            valid_from=captured.link.capture_start_month,
            evidence_document=document,
            declared_by=graph.actor,
            verified_by=graph.actor,
        )
    documents = tuple(
        captured.ingest(version=index, summary={**summary(), "chNFe": key(index)})
        for index in range(1, received + 1)
    )
    return CienciaWorld(captured, authority, documents)
