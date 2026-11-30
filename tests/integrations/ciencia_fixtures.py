"""Synthetic authority graph for the Ciência assessment acceptance tests."""

from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256
from typing import TYPE_CHECKING

from apps.clients.models import ClientAssignment
from apps.core.tenancy import tenant_context
from apps.cycles.effects.manifest import ActionKind
from apps.integrations.call_models import ProviderCall
from apps.integrations.models import AuthorityRecord
from apps.obligations.models import Document
from tests.integrations.capture_fixtures import CaptureWorld, capture_world

if TYPE_CHECKING:
    from pathlib import Path
    from uuid import UUID

    import pytest
    from pytest_django.fixtures import SettingsWrapper


def manifestation_kind() -> ActionKind:
    """Make a missing action fail on its contract, rather than during collection."""
    assert "fiscal_manifestation" in {kind.value for kind in ActionKind}, (
        "AXRM-022 must register fiscal_manifestation inside manifest V1."
    )
    return ActionKind("fiscal_manifestation")


@dataclass
class CienciaWorld:
    """A real capture graph with private client authority evidence."""

    capture: CaptureWorld
    authority: AuthorityRecord

    @property
    def tenant_id(self) -> UUID:
        return self.capture.tenant_id

    def calls(self, *, operation: str = "FC-CIE") -> list[ProviderCall]:
        """Read only this client's scoped registration or reconciliation calls."""
        with tenant_context(self.tenant_id):
            return list(
                ProviderCall.objects.filter(
                    client_id=self.capture.link.client_id, operation=operation
                ).order_by("created_at", "pk")
            )


def ciencia_world(
    settings: SettingsWrapper, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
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
    return CienciaWorld(captured, authority)
