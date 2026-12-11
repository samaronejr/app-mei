"""The exact fiscal draft and its admission boundary."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta
from typing import TYPE_CHECKING
from urllib.parse import urlencode

import pytest
from django.urls import reverse
from django.utils import timezone

from apps.core.tenancy import tenant_context
from apps.cycles.effects.build import FISCAL_EFFECTS
from apps.cycles.effects.manifest import ActionKind
from apps.cycles.models import ActionProposal
from apps.integrations.models import ClientProviderLink, ProviderConnection
from apps.obligations.models import Document, FiscalDocument, FiscalRevision
from tests.integrations.capture_fixtures import START, key
from tests.integrations.ciencia_fixtures import (
    CienciaWorld,
    ciencia_world,
    install_ciencia,
    register_ciencia,
)
from tests.obligations.fiscal_fixtures import summary

if TYPE_CHECKING:
    from pathlib import Path

    from django import forms
    from pytest_django.fixtures import SettingsWrapper

pytestmark = pytest.mark.django_db(transaction=True)

EARLY_END = datetime(2026, 9, 22, 3, tzinfo=UTC)


@pytest.fixture
def world(
    settings: SettingsWrapper, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> CienciaWorld:
    register_ciencia(monkeypatch)
    install_ciencia(monkeypatch)
    return ciencia_world(settings, tmp_path, monkeypatch, received=3)


def _url(world: CienciaWorld, **extra: str) -> str:
    query = urlencode({"acao": "fiscal_manifestation", **extra})
    return reverse("proposal-create", args=[world.capture.setup.cycle.pk]) + "?" + query


def _choices(form: forms.Form, name: str) -> dict[str, str]:
    return dict(getattr(form.fields.get(name), "choices", ()))


def _posted(world: CienciaWorld, *documents: FiscalDocument) -> dict[str, object]:
    return {
        "expected_version": world.capture.setup.cycle.version,
        "action_kind": "fiscal_manifestation",
        "step_key": "ciencia",
        "occurrence": 1,
        "provider_link_id": str(world.capture.link.pk),
        "fiscal_documents": [str(document.pk) for document in documents],
        "expires_at": "2026-10-10T09:00",
    }


def _early_summary(world: CienciaWorld) -> FiscalDocument:
    return world.capture.ingest(
        version=55,
        summary={**summary(), "chNFe": key(55), "dhEmi": "2026-09-11T12:00:00-03:00"},
    )


def _link(
    world: CienciaWorld, connection: ProviderConnection, *, foreign: bool = False
) -> ClientProviderLink:
    original = world.capture.link
    client = world.capture.setup.other_client if foreign else world.graph.client
    return ClientProviderLink.objects.create(
        tenant=world.graph.tenant,
        client=client,
        connection=connection,
        provider_company_ref="11999999000111",
        streams=original.streams,
        certificate_cnpj=original.certificate_cnpj,
        certificate_valid_to=original.certificate_valid_to,
        credential_state=original.credential_state,
        status="ativa",
    )


def _summary_in(
    world: CienciaWorld, index: int, *, environment: str = "fake", foreign: bool = False
) -> FiscalDocument:
    client = world.capture.setup.other_client if foreign else world.graph.client
    row = FiscalDocument.objects.create(
        tenant=world.graph.tenant,
        client=client,
        environment=environment,
        family="nfe",
        key_namespace="sefaz",
        document_key=key(index),
        client_role="destinatario",
        source="captura",
        provider="focus",
        fiscal_state="autorizada",
        issue_date=date(2026, 9, 15),
    )
    row.current_revision = FiscalRevision.objects.create(
        tenant=world.graph.tenant,
        client=client,
        document=row,
        source_namespace="focus:nfe_recebidas",
        provider_version="1",
        fiscal_state="autorizada",
        provenance={"source": "captura", "provider": "focus"},
    )
    row.save(update_fields=["current_revision"])
    return row


def test_proposal_form_defaults_to_72_hours_and_lists_exact_summary_details(
    world: CienciaWorld,
) -> None:
    response = world.capture.setup.firm().get(_url(world))
    assert response.status_code == 200
    assert response.context is not None
    form = response.context["form"]
    assert form.initial["action_kind"] == "fiscal_manifestation"
    assert form.initial["expires_at"] == "2026-09-23T09:00"
    html = response.content.decode()
    for document in world.documents:
        assert document.document_key in html
    assert "Synthetic issuer" in html
    assert "1500.25" in html or "1.500,25" in html
    assert "15/09/2026" in html
    assert "ciencia" in html.lower()
    assert "Registrar ciencia (lote)" in html


def test_chooser_offers_only_current_exact_received_summaries(
    world: CienciaWorld,
) -> None:
    setup = world.capture.setup
    no_amount = world.ingest_summary(1, total="")
    updated = world.ingest_summary(2, total="9912.34")
    zero = world.ingest_summary(3, total="0.00")
    exclusions: tuple[dict[str, object], ...] = (
        {"family": "nfse_nacional"},
        {"client_role": "emitente"},
        {"summary_only": False},
        {"source": "upload_cliente"},
        {"provider": "serpro"},
        {"fiscal_state": "cancelada"},
        {"issue_date": date(2026, 10, 1)},
        {"current_revision": None},
        {"document_key": "9" * 43},
        {"document_key": "9" * 43 + "é"},
        {"document_key": "9" * 43 + "!"},
        {"key_namespace": "manual"},
    )
    for index, fields in enumerate(exclusions, start=10):
        row = world.ingest_summary(index, version=index)
        with tenant_context(world.tenant_id):
            FiscalDocument.objects.filter(pk=row.pk).update(**fields)
    with tenant_context(world.tenant_id):
        _summary_in(world, 30, foreign=True)
        _summary_in(world, 31, environment="homologacao")
        for index, namespace, provenance in (
            (32, "focus:nfe_recebidas", {"source": "importacao_equipe"}),
            (
                33,
                "focus:nfe_recebidas",
                {"source": "captura", "provider": "focus", "authorized_on": "bad"},
            ),
            (34, "different-stream", {"source": "captura", "provider": "focus"}),
        ):
            row = _summary_in(world, index)
            assert row.current_revision is not None
            revision = row.current_revision
            revision.pk = None
            revision.source_namespace = namespace
            revision.provider_version = "2"
            revision.provenance = provenance
            revision.save(force_insert=True)
            row.current_revision = revision
            row.save(update_fields=["current_revision"])
    response = setup.firm(world.graph.staff).get(_url(world))
    assert response.status_code == 200
    assert response.context is not None
    form = response.context["form"]
    choices = _choices(form, "fiscal_documents")
    assert set(choices) == {str(row.pk) for row in world.documents}
    assert form.initial["action_kind"] == "fiscal_manifestation"
    assert form.initial["expires_at"] == "2026-09-23T09:00"
    assert form.initial["provider_link_id"] == str(world.capture.link.pk)
    label = choices[str(updated.pk)]
    for detail in (updated.document_key, "Synthetic issuer", "9912.34", "15/09/2026"):
        assert detail in label
    assert "25/09/2026" in label
    assert "Valor não informado" in choices[str(no_amount.pk)]
    assert "None BRL" not in choices[str(no_amount.pk)]
    assert "0.00 BRL" in choices[str(zero.pk)]


def test_link_and_environment_are_selected_without_cross_client_disclosure(
    world: CienciaWorld,
) -> None:
    with tenant_context(world.tenant_id):
        other = _link(world, world.capture.link.connection, foreign=True)
        connection = ProviderConnection.objects.create(
            tenant=world.graph.tenant,
            environment="homologacao",
            provider="focus",
            status="ativa",
        )
        homolog = _link(world, connection)
        invoice = _summary_in(world, 44, environment="homologacao")
    browser = world.capture.setup.firm(world.graph.staff)
    selected = browser.get(_url(world, vinculo=str(homolog.pk)))
    assert selected.context is not None
    form = selected.context["form"]
    links = _choices(form, "provider_link_id")
    assert set(links) - {""} == {str(world.capture.link.pk), str(homolog.pk)}
    html = selected.content.decode()
    assert f'?acao=fiscal_manifestation&amp;vinculo={world.capture.link.pk}"' in html
    assert str(other.pk) not in html
    assert set(_choices(form, "fiscal_documents")) == {str(invoice.pk)}
    assert form.initial["provider_link_id"] == str(homolog.pk)
    forged = browser.post(_url(world, vinculo=str(homolog.pk)), _posted(world, invoice))
    assert forged.status_code == 422
    assert forged.context is not None
    assert "fiscal_documents" in forged.context["form"].errors
    with tenant_context(world.tenant_id):
        assert not ActionProposal.objects.exists()


@pytest.mark.parametrize(
    "restriction",
    [
        "provider",
        "connection",
        "link",
        "streams",
        "disablement",
        "certificate",
        "evidence",
        "flag",
    ],
)
def test_disallowed_links_and_their_keys_are_not_offered(
    world: CienciaWorld, restriction: str
) -> None:
    with tenant_context(world.tenant_id):
        link = ClientProviderLink.objects.filter(pk=world.capture.link.pk)
        connection = ProviderConnection.objects.filter(
            pk=world.capture.link.connection_id
        )
        if restriction == "provider":
            connection.update(provider="serpro")
        elif restriction == "connection":
            connection.update(status="pausada")
        elif restriction == "link":
            link.update(status="revogada")
        elif restriction == "streams":
            link.update(streams=["nfsen_recebidas"])
        elif restriction == "disablement":
            link.update(disablement_state="pausa_solicitada")
        elif restriction == "certificate":
            link.update(credential_state="vencida")
        elif restriction == "evidence":
            evidence_id = world.authority.evidence_document_id
            assert evidence_id is not None
            Document.objects.filter(pk=evidence_id).update(portal_visible=True)
        else:
            world.graph.tenant.features = ["cycles_r1"]
            world.graph.tenant.save(update_fields=["features"])
    browser = world.capture.setup.firm(world.graph.staff)
    response = browser.get(_url(world))
    assert response.context is not None
    assert not _choices(response.context["form"], "provider_link_id")
    assert world.documents[0].document_key not in response.content.decode()
    assert (
        browser.post(_url(world), _posted(world, world.documents[0])).status_code == 422
    )


@pytest.mark.parametrize("include_early", [True, False])
def test_chooser_freezes_only_selected_keys_and_caps_approval_at_their_deadline(
    world: CienciaWorld, *, include_early: bool
) -> None:
    early = _early_summary(world)
    late = world.documents[1]
    selected = (early, late) if include_early else (late,)
    response = world.capture.setup.firm(world.graph.staff).post(
        _url(world), _posted(world, *selected)
    )
    assert response.status_code == 302
    with tenant_context(world.tenant_id):
        proposal = ActionProposal.objects.get()
    assert proposal.expires_at == (
        EARLY_END if include_early else START + timedelta(hours=72)
    )
    frozen = json.loads(bytes(proposal.manifest_bytes))
    assert {item["chave"] for item in frozen["documents"]} == {
        row.document_key for row in selected
    }
    assert {item["fiscal_revision_id"] for item in frozen["documents"]} == {
        str(row.current_revision_id) for row in selected
    }
    assert frozen["payload"]["binding"]["link_id"] == str(world.capture.link.pk)
    assert world.provider_rows() == (0, 0, 0)


def test_expired_key_moves_to_its_private_official_xml_route(
    world: CienciaWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    early = _early_summary(world)
    monkeypatch.setattr(timezone, "now", lambda: EARLY_END)
    setup = world.capture.setup
    browser = setup.firm(world.graph.staff)
    response = browser.get(_url(world))
    html = response.content.decode()
    assert "Prazo de Ciência encerrado" in html
    assert "21/09/2026" in html
    assert response.context is not None
    choices = _choices(response.context["form"], "fiscal_documents")
    assert str(early.pk) not in choices
    assert str(world.documents[0].pk) in choices
    route = reverse("ciencia-xml-import", args=[setup.cycle.pk, early.document_key])
    assert f'href="{route}"' in html
    assert browser.get(route).status_code == 200
    assert setup.portal().get(route).status_code in {403, 404}
    forged = browser.post(_url(world), _posted(world, early, world.documents[0]))
    assert forged.status_code == 422
    assert forged.context is not None
    assert "fiscal_documents" in forged.context["form"].errors


def test_chooser_preserves_portfolio_and_predecessor_authorization(
    world: CienciaWorld,
) -> None:
    setup = world.capture.setup
    browser = setup.firm(world.graph.staff)
    foreign = reverse("proposal-create", args=[setup.other_request.cycle_id])
    assert browser.get(foreign + "?acao=fiscal_manifestation").status_code in {403, 404}
    proposal = world.proposal(actor=world.graph.actor)
    revision = _url(world, revisao_de=str(proposal.pk))
    assert browser.get(revision).status_code == 403
    posted = {
        **_posted(world, world.documents[0]),
        "previous_id": str(proposal.pk),
        "previous_version": proposal.version,
    }
    assert browser.post(_url(world), posted).status_code == 403
    allowed = setup.firm().get(revision)
    assert allowed.context is not None
    assert str(allowed.context["form"].initial["previous_id"]) == str(proposal.pk)
    card = reverse("approval-card", args=[proposal.pk])
    assert setup.portal().get(card).status_code in {403, 404}


def test_registered_batch_link_opens_the_exact_chooser(world: CienciaWorld) -> None:
    setup = world.capture.setup
    browser = setup.firm(world.graph.staff)
    cycle = browser.get(reverse("cycle-detail", args=[setup.cycle.pk]))
    assert cycle.status_code == 200
    assert f'href="{_url(world)}"' in cycle.content.decode()
    draft = browser.get(_url(world))
    assert draft.context is not None
    assert set(_choices(draft.context["form"], "fiscal_documents")) == {
        str(row.pk) for row in world.documents
    }


def test_unregistered_effect_hides_and_refuses_the_forged_fiscal_draft(
    settings: SettingsWrapper, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delitem(FISCAL_EFFECTS, ActionKind.FISCAL_MANIFESTATION, raising=False)
    closed = ciencia_world(settings, tmp_path, monkeypatch, received=1)
    browser = closed.capture.setup.firm(closed.graph.staff)
    detail = browser.get(reverse("cycle-detail", args=[closed.capture.setup.cycle.pk]))
    assert detail.status_code == 200
    assert f'href="{_url(closed)}"' not in detail.content.decode()
    draft = browser.get(_url(closed))
    assert draft.status_code == 200
    assert draft.context is not None
    assert "fiscal_manifestation" not in _choices(draft.context["form"], "action_kind")
    assert closed.documents[0].document_key not in draft.content.decode()
    assert 'name="provider_link_id"' not in draft.content.decode()
    assert (
        browser.post(_url(closed), _posted(closed, *closed.documents)).status_code
        == 422
    )
    with tenant_context(closed.tenant_id):
        assert not ActionProposal.objects.exists()
    assert closed.provider_rows() == (0, 0, 0)
