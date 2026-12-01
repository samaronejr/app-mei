"""22-05 ii(a): every reader shows the producer recorded on the CURRENT revision.

`FiscalDocument.source`/`provider` keep the identity's first acquisition. Gap 2 has
each new revision record its validated producer, and a provider only for provider
capture; ruling R1 has one rule, in Python and SQL alike, read it back. A revision
written before this part is neutral unless it carries a mark only capture writes
(`capture_binding` proves Focus; `provider_snapshot` proves capture, not the provider).
Malformed or contradictory producer data is neutral and never falls through to them.
"""

from __future__ import annotations

import importlib
import importlib.util
import re
from typing import TYPE_CHECKING
from unittest.mock import patch

import pytest
from django.db import connection, models
from django.db.models import Value
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from apps.briefing.providers import source_items
from apps.briefing.source_rows import SourceContext
from apps.clients.models import ClientCompany
from apps.core.tenancy import tenant_context
from apps.cycles.scanning import FakeScanner
from apps.obligations.fiscal_ingest import ingest_fiscal_document
from apps.obligations.models import FiscalDocument, FiscalRevision, RevisionArtifact
from tests.integrations.capture_fixtures import START, capture_world, key, xml
from tests.obligations.fiscal_fixtures import summary

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path
    from types import ModuleType

    from pytest_django.fixtures import SettingsWrapper

    from tests.integrations.capture_fixtures import CaptureWorld

pytestmark = pytest.mark.django_db(transaction=True)

ORIGIN_MODULE = "apps.obligations.fiscal_origin"
CAPTURED, STAFF, PORTAL, NEUTRAL = (
    "captura",
    "importacao_equipe",
    "upload_cliente",
    "desconhecida",
)
LABELS = {
    CAPTURED: "Capturado do provedor",
    STAFF: "Importado pela equipe",
    PORTAL: "Enviado pelo cliente",
    NEUTRAL: "Origem atual não identificada",
}
UNPROVED = (NEUTRAL, "")
XML = {"role_basis": "xml"}
SNAPSHOT = {"status_basis": "provider_snapshot"}
BINDING = {
    "role_basis": "capture_binding",
    "link_id": "00000000-0000-0000-0000-000000000001",
    "provider_company_ref": "700020",
    "client_cnpj": "11222333000181",
}
RULE = [
    pytest.param(
        {**XML, "source": CAPTURED, "provider": "focus"},
        (CAPTURED, "focus"),
        id="capture",
    ),
    pytest.param(
        {**BINDING, **SNAPSHOT, "source": CAPTURED, "provider": "focus"},
        (CAPTURED, "focus"),
        id="bound-capture",
    ),
    pytest.param({**XML, "source": STAFF}, (STAFF, ""), id="staff"),
    pytest.param({**XML, "source": PORTAL}, (PORTAL, ""), id="portal"),
    pytest.param(
        {**XML, "source": STAFF, "provider": "focus"},
        UNPROVED,
        id="staff-with-a-provider",
    ),
    pytest.param(
        {**XML, "source": PORTAL, "provider": ""},
        UNPROVED,
        id="portal-with-a-provider-key",
    ),
    pytest.param(
        {**XML, "source": CAPTURED}, UNPROVED, id="capture-without-a-provider"
    ),
    pytest.param(
        {**XML, "source": CAPTURED, "provider": "serpro"},
        UNPROVED,
        id="capture-by-another-provider",
    ),
    pytest.param(
        {**XML, "source": "Captura", "provider": "focus"}, UNPROVED, id="unknown-source"
    ),
    pytest.param({**XML, "source": None}, UNPROVED, id="null-source"),
    pytest.param({**XML, "source": 1}, UNPROVED, id="numeric-source"),
    pytest.param(
        {**BINDING, "source": None}, UNPROVED, id="malformed-producer-beside-a-binding"
    ),
    pytest.param({**BINDING, "source": STAFF}, UNPROVED, id="staff-beside-a-binding"),
    pytest.param(
        {**XML, **SNAPSHOT, "source": PORTAL}, UNPROVED, id="portal-beside-a-snapshot"
    ),
    pytest.param(
        {**BINDING, "provider": "focus"}, UNPROVED, id="provider-without-a-source"
    ),
    pytest.param(XML, UNPROVED, id="legacy-xml"),
    pytest.param(BINDING, (CAPTURED, "focus"), id="legacy-binding"),
    pytest.param({**XML, **SNAPSHOT}, (CAPTURED, ""), id="legacy-snapshot"),
    pytest.param({**BINDING, **SNAPSHOT}, (CAPTURED, "focus"), id="legacy-both-marks"),
    pytest.param({}, UNPROVED, id="legacy-empty"),
    pytest.param(None, UNPROVED, id="json-null"),
    pytest.param(["source", "captura"], UNPROVED, id="json-array"),
    pytest.param("captura", UNPROVED, id="json-string"),
]


@pytest.fixture
def world(
    settings: SettingsWrapper, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[CaptureWorld]:
    graph = capture_world(settings, tmp_path, monkeypatch)
    with patch(
        "apps.obligations.fiscal_ingest.scanner_from_settings",
        return_value=FakeScanner(),
    ):
        yield graph


def origin_rule() -> ModuleType:
    assert importlib.util.find_spec(ORIGIN_MODULE) is not None, (
        "the current origin needs one rule shared by Python and SQL"
    )
    return importlib.import_module(ORIGIN_MODULE)


def read(rule: ModuleType, provenance: object) -> object:
    """The rule's reading, or how a reader keyed on something else fails to read it."""
    try:
        return tuple(rule.current_origin(provenance))
    except (AttributeError, TypeError) as error:
        return f"unreadable: {type(error).__name__}"


def head(world: CaptureWorld, index: int = 1) -> FiscalDocument:
    with tenant_context(world.tenant_id):
        return FiscalDocument.objects.select_related("current_revision").get(
            document_key=key(index)
        )


def upload(  # noqa: PLR0913 - the human routing values each witness varies
    world: CaptureWorld,
    source: str,
    *,
    version: str = "1",
    namespace: str = "focus:nfe_recebidas",
    provider: str = "focus",
    index: int = 1,
) -> FiscalDocument:
    """A supported human full-XML upload, by default under Focus-looking routing."""
    actor = world.setup.portal_user if source == PORTAL else world.setup.graph.actor
    result = ingest_fiscal_document(
        tenant_id=world.tenant_id,
        client_id=world.link.client_id,
        source=source,
        provider=provider,
        provider_version=version,
        environment="fake",
        client_role="destinatario",
        source_namespace=namespace,
        receipt_ref="",
        payload_bytes=xml(index),
        summary=None,
        actor=actor,
    )
    assert result is not None
    return head(world, index)


def surfaces(world: CaptureWorld, fiscal: FiscalDocument) -> dict[str, str]:
    browser = world.setup.firm()
    pages = {
        "cycle": reverse("cycle-detail", args=[world.setup.cycle.pk]),
        "queue": reverse("document-queue") + "?fila=fiscais",
        "review": reverse("document-review", args=[fiscal.pk]),
    }
    rendered = {}
    for name, url in pages.items():
        response = browser.get(url)
        assert response.status_code == 200, (name, response.status_code)
        rendered[name] = response.content.decode()
    return rendered


def origin_text(page: str, name: str) -> str:
    """The origin, provider and environment one surface prints, tags as spaces."""
    marker = "<span data-current-origin="
    assert marker in page, f"{name}: the current origin is not marked"
    start = page.index(marker)
    end = page.index("</td>" if name == "queue" else "</p>", start)
    return " ".join(re.sub(r"<[^>]+>", " ", page[start:end]).split())


def assert_surfaces(
    world: CaptureWorld,
    fiscal: FiscalDocument,
    origin: str,
    provider: str,
    version: str,
) -> None:
    """Queue row, cycle item and review header print the same current producer."""
    shown = f" · {provider}" if provider else ""
    expected = {
        "queue": f"{LABELS[origin]} {provider + ' · ' if provider else ''}fake",
        "review": f"{LABELS[origin]}{shown} · fake · versão {version}",
        "cycle": f"{LABELS[origin]}{shown} · fake · ",
    }
    for name, page in surfaces(world, fiscal).items():
        text = origin_text(page, name)
        assert f'data-current-origin="{origin}"' in page, name
        assert ("data-current-provider=" in page) == bool(provider), name
        assert not provider or f'data-current-provider="{provider}"' in page, name
        matches = (
            text.startswith(expected[name])
            if name == "cycle"
            else text == expected[name]
        )
        assert matches, (name, text)


def hoje(world: CaptureWorld) -> list[object]:
    with tenant_context(world.tenant_id):
        context = SourceContext(
            clients=ClientCompany.objects.filter(pk=world.link.client_id), now=START
        )
        return [
            row.subject_ref
            for row in source_items(context)
            if row.kind == "fiscal_document"
        ]


@pytest.mark.parametrize(("provenance", "expected"), RULE)
def test_python_and_sql_read_one_producer_rule(
    world: CaptureWorld, provenance: object, expected: tuple[str, str]
) -> None:
    rule = origin_rule()
    assert read(rule, provenance) == expected
    assert hasattr(rule, "current_provider_sql"), (
        "the shown provider needs the SQL rule"
    )
    world.ingest()
    with tenant_context(world.tenant_id):
        sql = (
            FiscalRevision.objects.annotate(
                probe=Value(provenance, output_field=models.JSONField())
            )
            .annotate(
                origin=rule.current_origin_sql("probe"),
                label=rule.current_origin_sql("probe", label=True),
                provider=rule.current_provider_sql("probe"),
            )
            .values_list("origin", "label", "provider")
            .first()
        )
    assert sql == (expected[0], LABELS[expected[0]], expected[1])


@pytest.mark.parametrize("source", [CAPTURED, STAFF, PORTAL])
def test_each_new_revision_records_its_validated_producer(
    world: CaptureWorld, source: str
) -> None:
    """A human's borrowed `provider="focus"` is never recorded as attribution."""
    if source == CAPTURED:
        world.ingest()
    fiscal = head(world) if source == CAPTURED else upload(world, source)
    revision = fiscal.current_revision
    assert revision is not None
    provenance = revision.provenance
    recorded = {
        name: provenance[name] for name in ("source", "provider") if name in provenance
    }
    expected = (
        {"source": source, "provider": "focus"}
        if source == CAPTURED
        else {"source": source}
    )
    assert recorded == expected
    assert provenance["role_basis"] == "xml"


def test_a_staff_first_identity_shows_the_focus_current_provider(
    world: CaptureWorld,
) -> None:
    first = upload(world, STAFF, namespace="equipe:nfe_recebidas", provider="")
    assert (first.source, first.provider) == (STAFF, "")
    assert hoje(world) == []
    world.ingest(version=2)
    fiscal = head(world)
    assert (fiscal.pk, fiscal.source, fiscal.provider) == (first.pk, STAFF, "")
    assert_surfaces(world, fiscal, CAPTURED, "focus", "2")
    assert hoje(world) == [fiscal.pk]


def test_a_focus_first_identity_shows_a_staff_current_head_without_a_provider(
    world: CaptureWorld,
) -> None:
    world.ingest()
    captured = head(world)
    assert hoje(world) == [captured.pk]
    fiscal = upload(world, STAFF, version="2")
    assert (fiscal.pk, fiscal.source, fiscal.provider) == (
        captured.pk,
        CAPTURED,
        "focus",
    )
    assert_surfaces(world, fiscal, STAFF, "", "2")
    assert hoje(world) == []


def test_a_portal_head_reads_as_a_client_upload_and_stays_out_of_hoje(
    world: CaptureWorld,
) -> None:
    fiscal = upload(world, PORTAL, namespace="focus:unmapped-ledger")
    assert fiscal.source == PORTAL
    assert_surfaces(world, fiscal, PORTAL, "", "1")
    assert hoje(world) == []


@pytest.mark.parametrize(
    ("provenance", "origin", "provider"),
    [
        pytest.param(XML, NEUTRAL, "", id="xml-only"),
        pytest.param(BINDING, CAPTURED, "focus", id="capture-binding"),
        pytest.param({**XML, **SNAPSHOT}, CAPTURED, "", id="provider-snapshot"),
    ],
)
def test_a_legacy_head_is_read_by_its_capture_marks_alone(
    world: CaptureWorld, provenance: dict[str, str], origin: str, provider: str
) -> None:
    """A revision written before this part is read as it is; nothing is backfilled."""
    first = upload(world, STAFF, provider="")
    prior = first.current_revision
    assert prior is not None
    with tenant_context(world.tenant_id):
        # Historical input is written once, as the writer left it: the revision and
        # the link to its retained original. No append-only guard is disabled.
        legacy = FiscalRevision.objects.create(
            tenant_id=world.tenant_id,
            client_id=first.client_id,
            document=first,
            source_namespace=prior.source_namespace,
            provider_version="2",
            semantic_digest=prior.semantic_digest,
            fiscal_state=prior.fiscal_state,
            provenance=provenance,
        )
        original = RevisionArtifact.objects.get(revision=prior, role="xml_original")
        RevisionArtifact.objects.create(
            tenant_id=world.tenant_id,
            client_id=first.client_id,
            revision=legacy,
            role="xml_original",
            document_id=original.document_id,
        )
        first.current_revision = legacy
        first.save(update_fields=["current_revision"])
    fiscal = head(world)
    assert_surfaces(world, fiscal, origin, provider, "2")
    assert hoje(world) == ([fiscal.pk] if origin == CAPTURED else [])
    with tenant_context(world.tenant_id):
        assert FiscalRevision.objects.get(pk=legacy.pk).provenance == provenance


def test_the_queue_heads_its_column_observado_em_on_desktop_and_mobile(
    world: CaptureWorld,
) -> None:
    text = surfaces(world, world.ingest())["queue"]
    assert "Observado em" in text
    assert 'data-label="Observado em"' in text
    assert "Capturado em" not in text


def test_the_readers_resolve_every_row_without_per_row_queries(
    world: CaptureWorld,
) -> None:
    world.ingest()
    browser = world.setup.firm()
    url = reverse("document-queue") + "?fila=fiscais"
    browser.get(url)
    with CaptureQueriesContext(connection) as one:
        assert browser.get(url).status_code == 200
    world.ingest(version=1, summary={**summary(), "chNFe": key(2)})
    upload(world, STAFF, index=3)
    with CaptureQueriesContext(connection) as three:
        text = browser.get(url).content.decode()
    assert text.count("data-current-origin=") == 3
    assert text.count('data-current-provider="focus"') == 2
    assert len(three.captured_queries) == len(one.captured_queries)
