"""A page is accounted only once its originals and corrections are accounted.

Ruling R2: a repeated issue timestamp within one raw row refuses the page before
JSON collapses it. Ruling R5: every CONFLICT keeps an independently valid CC-e on
its exact source revision, bound to one supported event; a correction that cannot
be bound or retained leaves the page retryable at the old cursor.
"""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import timedelta
from hashlib import sha256
from typing import TYPE_CHECKING

import pytest
from django.core.files.storage import default_storage
from django.utils import timezone

from apps.audit.models import Event
from apps.core.tenancy import tenant_context
from apps.integrations.call_models import CallState
from apps.integrations.focus.adapter import request_digest
from apps.integrations.sync_models import CaptureAcquisition
from apps.integrations.transport_types import ProviderRequest
from apps.obligations.fiscal_ingest import ingest_fiscal_document
from apps.obligations.models import Document, FiscalRevision, RevisionArtifact
from tests.fakes.focus import FakeFocus
from tests.fakes.provider import Reply
from tests.integrations.capture_fixtures import (
    START,
    capture_api,
    fiscal_rows,
    item,
    key,
    page,
    xml,
)
from tests.integrations.test_capture_sync import world
from tests.obligations.fiscal_fixtures import dated

if TYPE_CHECKING:
    from pytest_django.fixtures import SettingsWrapper

    from apps.integrations.sync_models import SyncRun
    from tests.integrations.capture_fixtures import CaptureWorld

__all__ = ["world"]

pytestmark = pytest.mark.django_db(transaction=True)
EARLY = "2026-08-31T23:59:59-03:00"
START_DAY = "2026-09-01T00:00:00-03:00"
VERIFIED = "2026-09-16T08:00:00-03:00"
OTHER_DAY = "2026-09-17T08:00:00-03:00"
NAMESPACE = '<procEventoNFe xmlns="http://www.portalfiscal.inf.br/nfe">'


def _run(
    world: CaptureWorld, settings: SettingsWrapper, *replies: Reply
) -> tuple[SyncRun, int]:
    """Synchronize once; return the run and how many corrections were read."""
    with FakeFocus(replies) as fake:
        settings.FOCUS_FAKE_ORIGIN = fake.origin
        run = capture_api().synchronize(world.tenant_id, world.stream().pk)
    assert run is not None
    return run, sum("carta_correcao" in request.path for request in fake.requests)


@pytest.mark.parametrize(
    ("first", "second"),
    [(EARLY, START_DAY), (START_DAY, EARLY), (EARLY, EARLY)],
    ids=["before-after", "after-before", "equal"],
)
@pytest.mark.parametrize("full", [False, True], ids=["summary", "full"])
def test_a_repeated_raw_issue_timestamp_refuses_the_page_before_any_read(
    world: CaptureWorld, settings: SettingsWrapper, first: str, second: str, full: bool
) -> None:
    row = item(1, full=full)
    del row["data_emissao"]
    tail = f', "data_emissao": {json.dumps(first)}'
    tail += f', "data_emissao": {json.dumps(second)}'
    raw = f"[{json.dumps(row)[:-1]}{tail}}}]".encode()
    stream = world.stream()
    with FakeFocus((replace(page([row]), body=raw), Reply(body=xml()))) as fake:
        settings.FOCUS_FAKE_ORIGIN = fake.origin
        run = capture_api().synchronize(world.tenant_id, stream.pk)
    assert run is not None
    assert (run.state, run.last_error_code) == ("falhou", "pagina_invalida")
    accounted = (run.pages_committed, run.documents_accounted)
    assert (*accounted, run.skipped_before_start) == (0, 0, 0)
    assert world.reload(stream).committed_cursor == "0"
    assert len(fake.requests) == 1
    assert fiscal_rows(world) == []


def _event(
    subject: str, sequence: str = "<nSeqEvento>2</nSeqEvento>", kind: str = "110110"
) -> str:
    return (
        f"<evento><infEvento><chNFe>{subject}</chNFe><tpEvento>{kind}</tpEvento>"
        f"{sequence}<detEvento><xCorrecao>Synthetic correction</xCorrecao>"
        "</detEvento></infEvento></evento>"
    )


def _correction(*events: str) -> bytes:
    return (NAMESPACE + "".join(events) + "</procEventoNFe>").encode()


def _ingest(world: CaptureWorld, version: str, payload: bytes) -> None:
    """Register an original at a capture source version, outside any page."""
    ingest_fiscal_document(
        tenant_id=world.tenant_id,
        client_id=world.link.client_id,
        source="captura",
        provider="focus",
        provider_version=version,
        payload_bytes=payload,
        summary=None,
        actor=None,
        environment="fake",
        client_role="destinatario",
        source_namespace="focus:nfe_recebidas",
        receipt_ref=f"synthetic-{version}",
        capture_binding_id=world.link.pk,
        fiscal_state="autorizada",
    )


def _later(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(timezone, "now", lambda: START + timedelta(hours=1))


@pytest.mark.parametrize("conflict", ["verified-day", "semantic-digest"])
def test_a_conflicting_original_keeps_its_correction_on_the_pinned_revision(
    world: CaptureWorld,
    settings: SettingsWrapper,
    monkeypatch: pytest.MonkeyPatch,
    conflict: str,
) -> None:
    original = dated(VERIFIED, xml())
    for version in ("1", "2"):
        _ingest(world, version, original)
    [before] = fiscal_rows(world)
    tid = world.tenant_id
    with tenant_context(tid):
        pinned = FiscalRevision.objects.get(document=before, provider_version="1")
        prior = set(pinned.artifacts.values_list("role", "document_id"))
    losing = (
        dated(OTHER_DAY, xml())
        if conflict == "verified-day"
        else original.replace(b"1500.25", b"1501.25")
    )
    correction = _correction(_event(key(1)))
    row = item(1, full=True, cce=2)
    run, reads = _run(
        world, settings, page([row]), Reply(body=losing), Reply(body=correction)
    )
    assert (run.documents_accounted, reads) == (1, 1)
    assert world.reload(world.stream()).committed_cursor == "1"
    with tenant_context(tid):
        retained = list(
            CaptureAcquisition.objects.filter(role="xml_cce").select_related(
                "call", "document"
            )
        )
        assert len(retained) == 1, retained
        [acquisition] = retained
        assert acquisition.revision_id == pinned.pk
        assert (acquisition.sequence, acquisition.state) == (2, "retida")
        assert acquisition.call is not None
        assert acquisition.document is not None
        assert acquisition.call.state == CallState.SUCCESS
        assert acquisition.call.link_id == world.link.pk
        expected = request_digest(ProviderRequest(variant="cce", subject=key(1)))
        assert acquisition.call.request_digest == expected
        assert acquisition.document.sha256 == sha256(correction).hexdigest()
        assert acquisition.call.response_digest == acquisition.document.sha256
        roles = set(pinned.artifacts.values_list("role", "document_id"))
        assert roles == prior | {("xml_cce", acquisition.document_id)}
        assert not CaptureAcquisition.objects.filter(role="xml_original").exists()
        [incident] = Event.objects.filter(action="fiscal.consistency_incident")
        kept = {str(document) for _, document in prior}
        assert incident.metadata["original_document_id"] not in kept
    with default_storage.open(acquisition.document.storage_key, "rb") as stored:
        assert stored.read() == correction
    _later(monkeypatch)
    replay, again = _run(world, settings, page([row]))
    assert (replay.documents_accounted, again) == (1, 0)
    [after] = fiscal_rows(world)
    assert after.current_revision_id == before.current_revision_id != pinned.pk
    assert after.fiscal_state == "incerta"
    with tenant_context(tid):
        cce = CaptureAcquisition.objects.filter(role="xml_cce")
        assert list(cce.values_list("pk", flat=True)) == [acquisition.pk]
        assert RevisionArtifact.objects.filter(role="xml_cce").count() == 1
        assert FiscalRevision.objects.get(pk=pinned.pk).provenance == pinned.provenance


@pytest.mark.parametrize(
    "events",
    [
        pytest.param((_event(key(1), ""), _event(key(2))), id="mixed-event-fields"),
        pytest.param((_event(key(1)), _event(key(1))), id="duplicate-events"),
        pytest.param(
            (_event(key(1), "<nSeqEvento>2</nSeqEvento><nSeqEvento>3</nSeqEvento>"),),
            id="duplicate-sequence",
        ),
        pytest.param((_event(key(1), ""),), id="missing-sequence"),
        pytest.param((_event(key(2)),), id="another-key"),
        pytest.param((_event(key(1), kind="110111"),), id="another-type"),
        pytest.param(
            (_event(key(1), "<nSeqEvento>1</nSeqEvento>"),), id="older-sequence"
        ),
    ],
)
def test_an_unbound_correction_leaves_the_page_retryable(
    world: CaptureWorld, settings: SettingsWrapper, events: tuple[str, ...]
) -> None:
    row = item(1, full=True, cce=2)
    correction = Reply(body=_correction(*events))
    run, _ = _run(world, settings, page([row]), Reply(body=xml()), correction)
    assert (run.pages_committed, run.documents_accounted) == (0, 0)
    assert world.reload(world.stream()).committed_cursor == "0"
    assert fiscal_rows(world) == []
    with tenant_context(world.tenant_id):
        assert not CaptureAcquisition.objects.exists()


@pytest.mark.parametrize(
    ("offered", "cce", "state"),
    [
        pytest.param("", 2, "autorizada", id="unchanged-with-correction"),
        pytest.param(OTHER_DAY, 0, "incerta", id="conflict-without-correction"),
    ],
)
def test_an_unaccepted_original_is_accounted_but_never_acquired(
    world: CaptureWorld, settings: SettingsWrapper, offered: str, cce: int, state: str
) -> None:
    _ingest(world, "1", dated(VERIFIED, xml()))
    offer = dated(offered, xml()) if offered else xml()
    replies: tuple[Reply, ...] = (
        page([item(1, full=True, cce=cce)]),
        Reply(body=offer),
    )
    if cce:
        replies += (Reply(body=_correction(_event(key(1)))),)
    run, reads = _run(world, settings, *replies)
    assert (run.documents_accounted, reads) == (1, int(bool(cce)))
    assert world.reload(world.stream()).committed_cursor == "1"
    [fiscal] = fiscal_rows(world)
    assert fiscal.fiscal_state == state
    with tenant_context(world.tenant_id):
        roles = CaptureAcquisition.objects.values_list("role", "sequence", "state")
        assert sorted(roles) == ([("xml_cce", cce, "retida")] if cce else [])


def test_a_purged_correction_receipt_cannot_satisfy_the_replay(
    world: CaptureWorld, settings: SettingsWrapper, monkeypatch: pytest.MonkeyPatch
) -> None:
    row = item(1, full=True, cce=2)
    correction = Reply(body=_correction(_event(key(1))))
    first, _ = _run(world, settings, page([row]), Reply(body=xml()), correction)
    assert first.documents_accounted == 1
    with tenant_context(world.tenant_id):
        [receipt] = CaptureAcquisition.objects.filter(role="xml_cce")
        assert receipt.document_id is not None
        Document.objects.filter(pk=receipt.document_id).update(purged_at=START)
    _later(monkeypatch)
    replay, _ = _run(world, settings, page([row]))
    assert (replay.state, replay.last_error_code) == ("falhou", "pagina_invalida")
    assert replay.documents_accounted == 0


def test_a_pending_correction_receipt_cannot_satisfy_the_replay(
    world: CaptureWorld, settings: SettingsWrapper, monkeypatch: pytest.MonkeyPatch
) -> None:
    first, _ = _run(world, settings, page([item(1, full=True)]), Reply(body=xml()))
    assert first.documents_accounted == 1
    with tenant_context(world.tenant_id):
        [original] = CaptureAcquisition.objects.filter(role="xml_original")
        CaptureAcquisition.objects.create(
            tenant_id=original.tenant_id,
            client_id=original.client_id,
            stream_id=original.stream_id,
            run_id=original.run_id,
            revision_id=original.revision_id,
            role="xml_cce",
            sequence=2,
            state="pendente",
        )
    _later(monkeypatch)
    correction = _correction(_event(key(1)))
    replies = (page([item(1, full=True, cce=2)]), Reply(body=correction))
    replay, reads = _run(world, settings, *replies)
    assert (replay.documents_accounted, reads) == (1, 1)
    with tenant_context(world.tenant_id):
        artifact = RevisionArtifact.objects.get(role="xml_cce")
        assert artifact.revision_id == original.revision_id
        assert artifact.document.sha256 == sha256(correction).hexdigest()


# The W1 additions share the independent material reader without changing J's imports.
late = __import__("tests.cycles.test_fiscal_late_changes", fromlist=["cut"])


@pytest.mark.parametrize("case", ["original", "correction", "both"])
def test_a_current_revision_artifact_is_one_change(
    world: CaptureWorld, settings: SettingsWrapper, case: str
) -> None:
    original = dated(VERIFIED, xml())
    _ingest(world, "1", original)
    [fiscal] = fiscal_rows(world)
    offered = (
        dated("2026-09-16T11:00:00+00:00", xml()) if case == "original" else original
    )
    correction = _correction(_event(key(1)))
    version = 2 if case == "both" else 1
    row = item(version, full=True, cce=0 if case == "original" else 2)
    replies = [page([row]), Reply(body=offered)]
    expected = {("xml_original", sha256(original).hexdigest())}
    if case == "original":
        expected.add(("xml_original", sha256(offered).hexdigest()))
    else:
        replies.append(Reply(body=correction))
        expected.add(("xml_cce", sha256(correction).hexdigest()))
    with tenant_context(world.tenant_id):
        before = late.cut(fiscal)
        prior = late.revision_of(fiscal)
        assert late.artifacts(prior) == {("xml_original", sha256(original).hexdigest())}
    run, reads = _run(world, settings, *replies)
    assert (run.documents_accounted, reads) == (1, int(case != "original"))
    with tenant_context(world.tenant_id):
        after = late.cut(fiscal)
        head = late.revision_of(after.fiscal)
        assert (head != prior) == (case == "both")
        assert head.provider_version == str(version)
        assert head.semantic_digest == prior.semantic_digest
        assert head.provenance["authorized_on"] == "2026-09-16"
        assert late.artifacts(head) == expected
        cause = late.HEAD if case == "both" else late.ARTIFACT
        late.one_change(before, after, cause, head.pk)


@pytest.mark.parametrize("case", ["poll", "stale-correction"])
def test_capture_noise_records_no_effective_change(
    world: CaptureWorld,
    settings: SettingsWrapper,
    monkeypatch: pytest.MonkeyPatch,
    case: str,
) -> None:
    _ingest(world, "1", xml())
    _ingest(world, "2", xml())
    [fiscal] = fiscal_rows(world)
    correction = _correction(_event(key(1)))
    if case == "poll":
        first, _ = _run(world, settings, page([]))
        assert first.pages_committed == 1
        _later(monkeypatch)
        replies = [page([])]
    else:
        replies = [
            page([item(1, full=True, cce=2)]),
            Reply(body=xml()),
            Reply(body=correction),
        ]
    with tenant_context(world.tenant_id):
        before = late.cut(fiscal)
    run, reads = _run(world, settings, *replies)
    assert run.pages_committed == 1
    assert run.documents_accounted == reads == int(case == "stale-correction")
    with tenant_context(world.tenant_id):
        assert late.cut(fiscal) == before
        fiscal.refresh_from_db()
        assert late.revision_of(fiscal).provider_version == "2"
        if case == "stale-correction":
            stale = fiscal.revisions.get(provider_version="1")
            assert ("xml_cce", sha256(correction).hexdigest()) in late.artifacts(stale)


def test_a_refused_page_rolls_back_its_change_with_the_cursor(
    world: CaptureWorld, settings: SettingsWrapper, monkeypatch: pytest.MonkeyPatch
) -> None:
    _ingest(world, "1", xml())
    [fiscal] = fiscal_rows(world)
    stream = world.stream()
    original, correction = dated(VERIFIED, xml()), _correction(_event(key(1)))
    listing = page([item(2, full=True, cce=2)])
    expected = {
        ("xml_original", sha256(original).hexdigest()),
        ("xml_cce", sha256(correction).hexdigest()),
    }
    with tenant_context(world.tenant_id):
        before = late.cut(fiscal)
        links = set(RevisionArtifact.objects.values_list("pk", flat=True))

    def observe() -> None:
        after = late.cut(fiscal)
        revision = fiscal.revisions.get(provider_version="2")
        assert after.fiscal.current_revision_id == revision.pk
        assert late.artifacts(revision) == expected
        acquired = CaptureAcquisition.objects.filter(revision=revision, state="retida")
        assert set(acquired.values_list("role", "document__sha256")) == expected
        late.one_change(before, after, late.HEAD, revision.pk)

    with late.refuse_cursor(stream, observe):
        refused, _ = _run(
            world, settings, listing, Reply(body=original), Reply(body=correction)
        )
    assert (refused.state, refused.last_error_code) == (
        "bloqueada",
        "execucao_substituida",
    )
    with tenant_context(world.tenant_id):
        refused.refresh_from_db()
        assert refused.requests_made == 3
        assert late.cut(fiscal) == before
        assert list(fiscal.revisions.all()) == [late.revision_of(fiscal)]
        assert set(RevisionArtifact.objects.values_list("pk", flat=True)) == links
        assert not CaptureAcquisition.objects.exists()
        late.assert_custody(world, listing.body, original, correction)
    _later(monkeypatch)
    committed, _ = _run(world, settings, listing)
    assert (committed.pages_committed, committed.documents_accounted) == (1, 1)
    with tenant_context(world.tenant_id):
        observe()
