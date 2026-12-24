"""Physical changes observed independently through the review reader."""

from __future__ import annotations

import json
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, timedelta
from hashlib import sha256
from importlib.util import find_spec
from typing import TYPE_CHECKING, Any

import pytest
from django.apps import apps
from django.core.exceptions import ValidationError
from django.core.files.storage import default_storage
from django.db import connection
from django.utils import timezone

from apps.core.tenancy import tenant_context
from apps.cycles.completion_checks import completion_items
from apps.cycles.effects.executors import ExecutionResult, execute
from apps.cycles.effects.inputs import ProposalDraft, ProposalInput
from apps.cycles.effects.manifest import ActionKind
from apps.cycles.evidence import PORTAL_SERVABLE_STATES, DocumentIntake, RequestState
from apps.cycles.evidence_index import capture_index, index_current
from apps.cycles.fiscal_material import snapshot_rows
from apps.cycles.models import ActionProposal, Approval, CycleEvent, EvidenceIndex
from apps.cycles.records import Exception as CycleException
from apps.cycles.services import approvals
from apps.cycles.services.approvals import DecisionResult, approve, propose, revalidate
from apps.cycles.services.completion import propose_reopen
from apps.cycles.services.proposed_transitions import propose_waiver
from apps.cycles.services.publications import propose_withdrawal
from apps.cycles.services.review import record_review
from apps.integrations.call_models import CallState, ProviderCall
from apps.integrations.focus.capture_wire import response_key
from apps.integrations.serpro.pgmei import obtain_das_guide
from apps.integrations.sync_models import SyncRun
from apps.obligations.models import Document, FiscalDocument, FiscalRevision
from tests.cycles.completion_fixtures import CompletionSetup, approved_completion
from tests.cycles.document_fixtures import reviewed
from tests.cycles.fiscal_review_fixtures import other_cycle
from tests.cycles.join_guide_fixtures import review_input
from tests.cycles.manifest_fixtures import FIRST, manifest_example
from tests.cycles.test_approval_views import assert_pin, post_action, publication_author
from tests.cycles.test_fiscal_reader_projections import record_in
from tests.fakes.serpro import FakeSerpro
from tests.integrations import pgmei_support as guide
from tests.integrations.capture_fixtures import key
from tests.integrations.test_capture_sync import world
from tests.obligations.fiscal_fixtures import KEY, nfe, nfse, summary
from tests.obligations.test_fiscal_documents import _staff, ingest, revision_of

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from pathlib import Path
    from uuid import UUID

    from apps.accounts.models import User
    from apps.cycles.fiscal_records import FiscalDocumentReview
    from apps.integrations.sync_models import SyncStream
    from tests.integrations.capture_fixtures import CaptureWorld

__all__ = ["world"]
pytestmark = pytest.mark.django_db(transaction=True)
HEAD, INCIDENT, TERMINAL, ARTIFACT = "head", "incident", "terminal", "artifact"


@dataclass
class Cut:
    fiscal: FiscalDocument
    material: str
    history: list[Any]

    @property
    def day(self) -> date | None:
        row = self.fiscal
        return row.issue_date if row.family == "nfe" else row.competence


def cut(fiscal: FiscalDocument) -> Cut:
    row = snapshot_rows(FiscalDocument.objects.filter(pk=fiscal.pk)).get()
    changes = apps.get_model("obligations", "FiscalEffectiveChange")
    history = list(changes.objects.filter(document=row).order_by("sequence"))
    return Cut(row, row.review_material, history)


def one_change(
    before: Cut, after: Cut, cause: str, revision: UUID | None
) -> tuple[UUID, int]:
    assert before.fiscal.pk == after.fiscal.pk
    assert before.material != after.material
    assert len(after.history) == len(before.history) + 1
    assert after.history[:-1] == before.history
    change = after.history[-1]
    assert change.sequence == len(after.history)
    assert (change.document_id, change.client_id, change.tenant_id) == (
        before.fiscal.pk,
        before.fiscal.client_id,
        before.fiscal.tenant_id,
    )
    assert (change.cause, change.revision_id) == (cause, revision)
    assert (change.old_material, change.new_material) == (
        before.material,
        after.material,
    )
    assert (change.old_working_date, change.new_working_date) == (before.day, after.day)
    return change.pk, change.sequence


def artifacts(revision: FiscalRevision) -> set[tuple[str, str]]:
    return set(revision.artifacts.values_list("role", "document__sha256"))


def accounting(stream: SyncStream) -> tuple[str, int, int, str, int, int]:
    stream.refresh_from_db()
    run = SyncRun.objects.get(stream=stream)
    return (
        stream.committed_cursor,
        stream.cursor_version,
        stream.version,
        run.end_cursor,
        run.pages_committed,
        run.documents_accounted,
    )


@contextmanager
def refuse_cursor(stream: SyncStream, observe: Callable[[], None]) -> Iterator[None]:
    checkpoints: list[tuple[str, int, int, str, int, int]] = []

    def refuse(
        execute: Callable[..., object],
        sql: str,
        params: object,
        many: bool,
        context: dict[str, Any],
    ) -> object:
        if sql.startswith('UPDATE "integrations_syncstream"'):
            if '"cursor_version"' in sql.partition(" WHERE ")[2]:
                assert connection.in_atomic_block
                observe()
                checkpoints.append(accounting(stream))
                stream.cursor_version += 1
                stream.save(update_fields=["cursor_version"])
                result = execute(sql, params, many, context)
                assert context["cursor"].rowcount == 0
                return result
            if checkpoints and '"status"' in sql:
                # PageRefusedError rolled back the page. _finish bumps version next.
                checkpoints.append(accounting(stream))
        return execute(sql, params, many, context)

    with connection.execute_wrapper(refuse):
        yield
    assert checkpoints == [("0", 1, stream.version, "0", 0, 0)] * 2
    with tenant_context(stream.tenant_id):
        assert accounting(stream) == ("0", 1, checkpoints[0][2] + 1, "0", 0, 0)


def assert_custody(world: CaptureWorld, page: bytes, *payloads: bytes) -> None:
    for raw in (page, *payloads):
        digest = sha256(raw).hexdigest()
        call = ProviderCall.objects.get(link=world.link, response_digest=digest)
        assert call.state == CallState.SUCCESS
        with default_storage.open(response_key(call, page=raw == page), "rb") as stored:
            assert stored.read() == raw
        if raw != page:
            staged = Document.objects.get(sha256=digest, portal_visible=False)
            assert DocumentIntake.objects.filter(document=staged).exists()
            with default_storage.open(staged.storage_key, "rb") as stored:
                assert stored.read() == raw


@pytest.mark.parametrize("terminal", ["cancelada", "substituida"])
def test_a_cross_source_terminal_report_keeps_the_head_and_its_lineage(
    world: CaptureWorld, terminal: str
) -> None:
    _staff(world.setup, nfe())
    replacement = key(2) if terminal == "substituida" else ""
    report = nfe() + b"\n"
    with tenant_context(world.tenant_id):
        fiscal = snapshot_rows(FiscalDocument.objects.all()).get()
        staff_revision = revision_of(fiscal)
        assert fiscal.current_origin == "importacao_equipe"
        assert staff_revision.source_namespace == "equipe:nfe_recebidas"
        assert staff_revision.receipt_ref == "fake-call-1"
        assert fiscal.role_verification == "confirmed"
        assert fiscal.fiscal_state == staff_revision.fiscal_state == "autorizada"
        assert fiscal.revisions.count() == 1
        # J has no occurrence storage. Never require it to reach the head predicate.
        before = (
            cut(fiscal)
            if "fiscaleffectivechange" in apps.all_models["obligations"]
            else Cut(fiscal, fiscal.review_material, [])
        )
    ingest(
        world.setup,
        version=2,
        binding=world.link,
        payload=report,
        fiscal_state=terminal,
        replacement_key=replacement,
    )
    with tenant_context(world.tenant_id):
        current = FiscalDocument.objects.get(pk=fiscal.pk)
        assert current.current_revision_id == staff_revision.pk
        assert current.fiscal_state == terminal
        incidents = CycleException.objects.filter(
            reason_code="incidente_consistencia_fiscal"
        )
        assert not incidents.exists()
        [reporting] = current.revisions.exclude(pk=staff_revision.pk)
        assert reporting.source_namespace == "focus:nfe_recebidas"
        assert reporting.provenance["status_basis"] == "provider_snapshot"
        assert reporting.provenance["source"] == "captura"
        assert reporting.fiscal_state == terminal
        assert reporting.replacement_key == replacement
        assert reporting.receipt_ref == "fake-call-2"
        after = cut(current)
    ingest(
        world.setup,
        version=3,
        binding=world.link,
        payload=report,
        fiscal_state="autorizada",
    )
    with tenant_context(world.tenant_id):
        current.refresh_from_db()
        assert current.current_revision_id == staff_revision.pk
        assert current.fiscal_state == "incerta"
        assert incidents.exists()
        for revision, raw in ((staff_revision, nfe()), (reporting, report)):
            stored = current.revisions.get(pk=revision.pk)
            assert stored.receipt_ref == revision.receipt_ref
            assert stored.fiscal_state == revision.fiscal_state
            assert artifacts(stored) == {("xml_original", sha256(raw).hexdigest())}
        one_change(before, after, TERMINAL, reporting.pk)


def test_a_same_version_summary_then_full_xml_stays_a_contradiction(
    world: CaptureWorld,
) -> None:
    ingest(world.setup, head_summary=summary(), binding=world.link)
    with tenant_context(world.tenant_id):
        fiscal = FiscalDocument.objects.get()
        original = revision_of(fiscal)
        retained = artifacts(original)
    ingest(world.setup, payload=nfe(), binding=world.link)
    with tenant_context(world.tenant_id):
        fiscal.refresh_from_db()
        assert fiscal.current_revision_id == original.pk
        assert fiscal.fiscal_state == "incerta"
        assert fiscal.summary_only
        assert fiscal.role_verification == "unconfirmed"
        assert list(fiscal.revisions.all()) == [original]
        assert artifacts(original) == retained
        assert CycleException.objects.filter(
            reason_code="incidente_consistencia_fiscal"
        ).exists()


@pytest.mark.parametrize(
    "case", ["head", "contradiction", "attribution", "competence", "substitution"]
)
def test_each_effective_change_records_one_occurrence(
    world: CaptureWorld, case: str
) -> None:
    service = case in {"competence", "substitution"}
    role = "tomador" if service else "destinatario"
    namespace = "focus:nfsen_recebidas" if service else "focus:nfe_recebidas"

    def register(version: int, payload: bytes | None, **options: object) -> None:
        ingest(
            world.setup,
            version=version,
            payload=payload,
            binding=world.link,
            client_role=role,
            source_namespace=namespace,
            **options,
        )

    if case == "attribution":
        register(1, None, head_summary=summary())
    else:
        register(1, nfse() if service else nfe())
    if case == "substitution":
        register(1, nfse().replace(KEY.encode(), key(2).encode()))
    with tenant_context(world.tenant_id):
        fiscal = FiscalDocument.objects.get(
            document_key="NFS" + KEY if service else KEY
        )
        before = cut(fiscal)
        prior = revision_of(before.fiscal)
        saved = artifacts(prior)
    if case == "substitution":
        register(2, nfse(), fiscal_state="substituida", replacement_key="NFS" + key(2))
    elif case == "competence":
        register(2, nfse().replace(b"2026-09-01", b"2026-10-01"))
    else:
        register(1 if case == "contradiction" else 2, nfe(total="1600.00"))
    with tenant_context(world.tenant_id):
        after = cut(fiscal)
        current = after.fiscal
        head = revision_of(current)
        if case == "contradiction":
            assert head == prior
            assert current.fiscal_state == "incerta"
            assert current.revisions.count() == 1
            one_change(before, after, INCIDENT, None)
            return
        assert head != prior
        assert head.provider_version == "2"
        if case == "competence":
            assert (before.day, after.day) == (date(2026, 9, 1), date(2026, 10, 1))
        if case == "attribution":
            assert before.fiscal.summary_only
            assert not current.summary_only
            assert before.fiscal.role_verification == "unconfirmed"
            assert current.role_verification == "confirmed"
        if case == "substitution":
            other = FiscalDocument.objects.get(document_key="NFS" + key(2))
            assert other.pk != current.pk
            assert head.replacement_key == other.document_key
            assert current.fiscal_state == head.fiscal_state == "substituida"
            assert head.provenance["source"] == "captura"
            assert head.provenance["status_basis"] == "provider_snapshot"
            assert artifacts(current.revisions.get(pk=prior.pk)) == saved
        one_change(before, after, HEAD, head.pk)


@pytest.mark.parametrize("case", ["duplicate", "stale"])
def test_noise_records_no_effective_change(world: CaptureWorld, case: str) -> None:
    fiscal = world.ingest(version=2)
    with tenant_context(world.tenant_id):
        before = cut(fiscal)
    world.ingest(version=2 if case == "duplicate" else 1)
    with tenant_context(world.tenant_id):
        assert cut(fiscal) == before
        assert (
            FiscalDocument.objects.get().current_revision_id
            == fiscal.current_revision_id
        )
        assert fiscal.revisions.count() == (1 if case == "duplicate" else 2)


def ready(world: CaptureWorld, settings: SettingsWrapper) -> CompletionSetup:
    writer = __import__("tests.cycles.test_fiscal_review_writer", fromlist=["FakeSMTP"])
    cycle, graph = world.setup.cycle, world.setup.graph
    settings.DELIVERY_PAUSED = False
    with writer.FakeSMTP(mode="accept") as peer, writer.smtp_at(peer.port):
        writer.dispatch_tenant(str(world.tenant_id))
    with tenant_context(world.tenant_id):
        writer.ClientAssignment.objects.get_or_create(
            tenant_id=cycle.tenant_id, client_id=cycle.client_id, user=graph.staff
        )
        writer.CycleTask.objects.filter(cycle=cycle).update(
            state=writer.TaskState.ACCEPTED
        )
        client = writer.EvidenceRequest.objects.filter(
            cycle=cycle, pk=world.setup.request.pk, purpose__isnull=True
        ).exclude(state=writer.RequestState.INTERNAL)
        assert client.update(state=writer.RequestState.ACCEPTED) == 1
        cycle.refresh_from_db()
        cycle.state = writer.CycleState.EXECUTION
        cycle.save(update_fields=["state"])
    result: CompletionSetup = writer.CompletionSetup(graph, cycle)
    return result


def _refuse_completion(
    world: CaptureWorld, settings: SettingsWrapper, key: str
) -> None:
    checks = __import__("apps.cycles.completion_checks", fromlist=["completion_items"])
    completion = __import__(
        "tests.cycles.completion_fixtures", fromlist=["approved_completion"]
    )
    errors = __import__("apps.cycles.errors", fromlist=["IllegalTransition"])
    db = __import__("django.db", fromlist=["transaction"])
    setup = ready(world, settings)
    cycle = setup.cycle
    with tenant_context(world.tenant_id):
        completion.capture_index(
            setup.graph.actor, cycle.pk, expected_version=cycle.version
        )
        cycle.refresh_from_db()
        assert [item.key for item in checks.completion_items(cycle)] == [key]
        proposal = completion.approved_completion(setup, capture=False)
        with (
            pytest.raises(
                errors.IllegalTransition, match="Há condições de conclusão pendentes"
            ),
            db.transaction.atomic(),
        ):
            completion.execute(
                setup.graph.actor, proposal.pk, expected_version=proposal.version
            )
        assert not checks.ActionExecution.objects.filter(proposal=proposal).exists()
        cycle.refresh_from_db()
        assert cycle.state == checks.CycleState.EXECUTION


def _sync_correction(world: CaptureWorld, settings: SettingsWrapper) -> bytes:
    capture = __import__(
        "tests.integrations.test_capture_authorization_conflicts", fromlist=["_run"]
    )
    correction = capture._correction(capture._event(key(1)))
    run, reads = capture._run(
        world,
        settings,
        capture.page([capture.item(1, full=True, cce=2)]),
        capture.Reply(body=capture.xml()),
        capture.Reply(body=correction),
    )
    assert (run.documents_accounted, reads) == (1, 1)
    return bytes(correction)


def _gap_document(world: CaptureWorld, case: str) -> FiscalDocument:
    if case == "cancelada":
        _staff(world.setup, nfe())
    elif case == "xml-cce":
        capture = __import__(
            "tests.integrations.test_capture_authorization_conflicts",
            fromlist=["_ingest"],
        )
        capture._ingest(world, "1", capture.xml())
    else:
        world.ingest()
    with tenant_context(world.tenant_id):
        return FiscalDocument.objects.get()


def _assert_gap(cycle: ServiceCycle, fiscal: FiscalDocument) -> str:
    checks = __import__("apps.cycles.completion_checks", fromlist=["completion_items"])
    urls = __import__("django.urls", fromlist=["reverse"])
    subject = f"fiscal_review:{fiscal.pk}:{fiscal.current_revision_id}"
    gaps = [item for item in checks.completion_items(cycle) if item.key == subject]
    assert len(gaps) == 1
    assert gaps[0].label.strip()
    path = urls.reverse("document-review", args=[fiscal.pk])
    assert gaps[0].href == f"{path}?ciclo={cycle.pk}"
    return subject


@pytest.mark.parametrize("case", ["cancelada", "xml-cce", "new-revision"])
def test_current_review_gap(
    world: CaptureWorld, settings: SettingsWrapper, case: str
) -> None:
    readers = __import__(
        "tests.cycles.test_fiscal_reader_projections", fromlist=["record_in"]
    )
    fixtures = __import__("tests.cycles.fiscal_review_fixtures", fromlist=["row_image"])
    checks = __import__("apps.cycles.completion_checks", fromlist=["completion_items"])
    cycle = world.setup.cycle
    fiscal = _gap_document(world, case)
    request = period(cycle)
    with tenant_context(world.tenant_id):
        prior = cut(fiscal)
        root = readers.record_in(world, fiscal, cycle, "aceito")
        original = fixtures.row_image(root.pk)
        retained = artifacts(revision_of(prior.fiscal))
        request.refresh_from_db()
        start = request.version
    if case == "cancelada":
        _report(world, 2)
    elif case == "xml-cce":
        correction = _sync_correction(world, settings)
    else:
        world.ingest(version=2)
    with tenant_context(world.tenant_id):
        cycle.refresh_from_db()
        fiscal.refresh_from_db()
        after = cut(fiscal)
        assert prior.material == root.input_digest != after.material
        moved = root.revision_id != fiscal.current_revision_id
        assert moved == (case == "new-revision")
        if case == "cancelada":
            assert fiscal.fiscal_state == "cancelada"
        elif case == "xml-cce":
            assert ("xml_cce", sha256(correction).hexdigest()) in artifacts(
                revision_of(fiscal)
            )
        subject = _assert_gap(cycle, fiscal)
        request.refresh_from_db()
        assert request.version == start + 1
    _refuse_completion(world, settings, subject)
    head = None if case == "new-revision" else root
    fresh = readers.record_in(world, fiscal, cycle, "rejeitado", head)
    with tenant_context(world.tenant_id):
        assert fresh.supersedes_id == (head.pk if head else None)
        assert fresh.revision_id == fiscal.current_revision_id
        assert fresh.input_digest == after.material == cut(fiscal).material
        assert fixtures.row_image(root.pk) == original
        assert retained <= artifacts(fiscal.revisions.get(pk=root.revision_id))
        assert subject not in {item.key for item in checks.completion_items(cycle)}
        request.refresh_from_db()
        assert request.version == start + 2


if TYPE_CHECKING:
    from pytest_django.fixtures import SettingsWrapper

    from apps.cycles.evidence import EvidenceRequest
    from apps.cycles.records import ServiceCycle


def period(cycle: ServiceCycle) -> EvidenceRequest:
    requests = __import__(
        "apps.cycles.services.requests", fromlist=["ensure_internal_request"]
    )
    with tenant_context(cycle.tenant_id):
        request: EvidenceRequest = requests.ensure_internal_request(
            cycle, "documentos_fiscais_do_periodo"
        )
        return request


def _service(world: CaptureWorld, version: int = 1) -> FiscalDocument:
    payload = nfse()
    if version == 2:
        payload = payload.replace(b"2026-09-01", b"2026-10-01")
    if version == 3:
        ours, other = world.setup.graph.client.cnpj, world.setup.other_client.cnpj
        payload = payload.replace(ours.encode(), other.encode())
    ingest(
        world.setup,
        version=version,
        binding=world.link,
        client_role="tomador",
        source_namespace="focus:nfsen_recebidas",
        payload=payload,
    )
    with tenant_context(world.tenant_id):
        return FiscalDocument.objects.get(document_key="NFS" + KEY)


def _report(world: CaptureWorld, version: int) -> None:
    ingest(
        world.setup,
        binding=world.link,
        version=version,
        payload=nfe() + b"\n",
        fiscal_state="cancelada" if version == 2 else "autorizada",
    )


@pytest.mark.parametrize("case", ["contrary-authorization"])
def test_reviewed_staff_revision_remains_the_chain_root(
    world: CaptureWorld, case: str
) -> None:
    readers = __import__(
        "tests.cycles.test_fiscal_reader_projections", fromlist=["record_in"]
    )
    scope = __import__("apps.cycles.fiscal_scope", fromlist=["review_head"])
    _staff(world.setup, nfe())
    with tenant_context(world.tenant_id):
        fiscal = FiscalDocument.objects.get()
    cycle = world.setup.cycle
    root = readers.record_in(world, fiscal, cycle, "aceito")
    _report(world, 2)
    _report(world, 3)
    with tenant_context(world.tenant_id):
        fiscal.refresh_from_db()
        head = scope.review_head(
            cycle_id=cycle.pk, revision_id=fiscal.current_revision_id
        ).first()
        assert (head.pk if head else None) == root.pk
        assert fiscal.fiscal_state == "incerta"
        assert CycleException.objects.filter(
            reason_code="incidente_consistencia_fiscal"
        ).exists()
        assert cut(fiscal).material != root.input_digest


@pytest.mark.parametrize("case", ["old-and-new"])
def test_competence_move_advances_both_consumers(
    world: CaptureWorld, case: str
) -> None:
    fixtures = __import__(
        "tests.cycles.fiscal_review_fixtures", fromlist=["other_cycle"]
    )
    october = date(2026, 10, 1)
    peer = fixtures.other_cycle(world, start=october)
    original = _service(world)
    old, new = period(world.setup.cycle), period(peer)
    versions = old.version, new.version
    keys = old.pk, new.pk
    moved = _service(world, 2)
    with tenant_context(world.tenant_id):
        old.refresh_from_db()
        new.refresh_from_db()
        assert (old.version, new.version) == (versions[0] + 1, versions[1] + 1)
        assert (old.pk, new.pk) == keys
        assert original.pk == moved.pk
        assert (original.competence, moved.competence) == (date(2026, 9, 1), october)


@contextmanager
def _refused(*constraints: str) -> Iterator[None]:
    db = __import__("django.db", fromlist=["transaction"])
    with pytest.raises(db.DatabaseError) as error, db.transaction.atomic():
        yield
    cause = error.value.__cause__
    assert cause.sqlstate == ("23503" if constraints else "42501")
    if constraints:
        assert cause.diag.constraint_name in constraints


def assert_private(world: CaptureWorld, request: EvidenceRequest) -> None:
    portal = __import__(
        "tests.portal.request_fixtures", fromlist=["scoped_portal_cursor"]
    )
    with portal.scoped_portal_cursor(world.tenant_id, request.client_id) as cursor:
        cursor.execute(
            "SELECT id FROM cycles_evidencerequest WHERE id IN (%s, %s)",
            [request.pk, world.setup.request.pk],
        )
        assert cursor.fetchall() == [(world.setup.request.pk,)]
        with _refused():
            cursor.execute(
                "SELECT * FROM cycles_requestinternal WHERE request_id=%s", [request.pk]
            )


def _custody_catalog() -> tuple[str, str]:
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT current_user, rolsuper, rolbypassrls, relrowsecurity, "
            "relforcerowsecurity FROM pg_roles, pg_class WHERE rolname=current_user "
            "AND pg_class.oid = 'obligations_fiscaleffectivechange'::regclass"
        )
        assert cursor.fetchone() == ("app_runtime", False, False, True, True)
        cursor.execute(
            "SELECT policyname, qual, with_check FROM pg_policies "
            "WHERE tablename='obligations_fiscaleffectivechange' "
            "AND permissive='RESTRICTIVE' AND cmd='ALL' "
            "AND roles=ARRAY['app_portal']::name[] ORDER BY policyname"
        )
        client, deny = cursor.fetchall()
        assert client[0].endswith("_portal_client_isolation")
        assert all("client_id" in term for term in client[1:])
        assert deny[0].endswith("_portal_denied")
        assert deny[1:] == ("false", "false")
        cursor.execute(
            "SELECT conname, confrelid::regclass::text, "
            "ARRAY(SELECT attname FROM pg_attribute WHERE attrelid=conrelid "
            "AND attnum=ANY(conkey)) FROM pg_constraint WHERE contype='f' "
            "AND conrelid='obligations_fiscaleffectivechange'::regclass"
        )
        paired = {
            (parent, frozenset(cols)): name for name, parent, cols in cursor.fetchall()
        }
        fields = frozenset({"tenant_id", "client_id", "document_id"})
        return (
            paired["obligations_fiscaldocument", fields],
            paired["obligations_fiscalrevision", fields | {"revision_id"}],
        )


@pytest.mark.parametrize("case", ["runtime-and-portal"])
def test_effective_change_custody(world: CaptureWorld, case: str) -> None:
    portal = __import__(
        "tests.portal.request_fixtures", fromlist=["scoped_portal_cursor"]
    )
    foreign = __import__("uuid").uuid4()
    fiscal = world.ingest()
    world.ingest(version=2)
    ingest(
        world.setup,
        binding=world.link,
        payload=nfe().replace(KEY.encode(), key(2).encode()),
    )
    with tenant_context(world.tenant_id):
        document_fk, revision_fk = _custody_catalog()
        before = cut(fiscal)
        row = before.history[-1]
        assert row.revision_id == before.fiscal.current_revision_id
        other = FiscalDocument.objects.get(document_key=key(2))
        clone = type(row).objects.values().get(pk=row.pk)
        del clone["id"]
        clone["sequence"] += 1
        with _refused(document_fk, revision_fk):
            type(row).objects.create(
                **(clone | {"client_id": world.setup.other_client.pk})
            )
        with _refused(revision_fk):
            type(row).objects.create(
                **(clone | {"revision_id": other.current_revision_id})
            )
        with _refused():
            type(row).objects.create(**(clone | {"tenant_id": foreign}))
        with connection.cursor() as cursor:
            with _refused():
                cursor.execute(
                    "UPDATE obligations_fiscaleffectivechange "
                    "SET sequence=sequence WHERE id=%s",
                    [row.pk],
                )
            with _refused():
                cursor.execute(
                    "DELETE FROM obligations_fiscaleffectivechange WHERE id=%s",
                    [row.pk],
                )
    lookup = "SELECT id FROM obligations_fiscaleffectivechange WHERE id=%s"
    with tenant_context(foreign), connection.cursor() as cursor:
        cursor.execute(lookup, [row.pk])
        assert cursor.fetchall() == []
    with portal.scoped_portal_cursor(world.tenant_id, fiscal.client_id) as cursor:
        with _refused():
            cursor.execute(lookup, [row.pk])
        with _refused():
            type(row).objects.create(**clone)
    with tenant_context(world.tenant_id):
        assert cut(fiscal) == before


@pytest.mark.parametrize("case", ["three-replays"])
def test_period_replay_is_inert(world: CaptureWorld, case: str) -> None:
    readers = __import__(
        "tests.cycles.test_fiscal_reader_projections", fromlist=["record_in"]
    )
    cycle = world.setup.cycle
    fiscal = world.ingest()
    request = period(cycle)
    start = request.version
    with tenant_context(world.tenant_id):
        before = cut(fiscal)
    fiscal = world.ingest(version=3)
    with tenant_context(world.tenant_id):
        changed = cut(fiscal)
        one_change(before, changed, HEAD, fiscal.current_revision_id)
        request.refresh_from_db()
        assert request.version == start + 1
    for _ in range(3):
        world.ingest(version=3)
        with tenant_context(world.tenant_id):
            assert cut(fiscal) == changed
            request.refresh_from_db()
            assert request.version == start + 1
    review = readers.record_in(world, fiscal, cycle, "aceito")
    with tenant_context(world.tenant_id):
        reviewed = cut(fiscal)
        request.refresh_from_db()
        assert request.version == start + 2
    world.ingest(version=2)
    with tenant_context(world.tenant_id):
        assert fiscal.revisions.filter(provider_version="2").exists()
        assert cut(fiscal) == reviewed
        assert period(cycle).pk == request.pk
        fiscal.refresh_from_db()
        assert fiscal.current_revision_id == review.revision_id
        fiscal.version += 1
        fiscal.save(update_fields=["version"])
        assert cut(fiscal) == reviewed
        assert reviewed.material == review.input_digest == changed.material
        request.refresh_from_db()
        assert request.version == start + 2


def _checkpoint(request: EvidenceRequest) -> dict[str, Any]:
    request.refresh_from_db()
    row: dict[str, Any] = dict(request.internals.values().get())
    data: dict[str, Any] = row["period_checkpoint"] or {}
    return data


@pytest.mark.parametrize("case", ["undesignated", "designated"])
def test_review_consumers(world: CaptureWorld, case: str) -> None:
    fixtures = __import__(
        "tests.cycles.fiscal_review_fixtures", fromlist=["other_cycle"]
    )
    readers = __import__(
        "tests.cycles.test_fiscal_reader_projections", fromlist=["record_in"]
    )
    scope = __import__("apps.cycles.fiscal_scope", fromlist=["review_head"])
    source, peer = world.setup.cycle, fixtures.other_cycle(world)
    fiscal = _service(world)
    assert fiscal.iss_withheld_flag is True
    own, other = period(source), period(peer)
    versions = own.version, other.version
    with tenant_context(world.tenant_id):
        prior = _checkpoint(other)
        if case == "designated":
            clients = apps.get_model("clients", "ClientCompany")
            clients.objects.select_for_update().get(pk=peer.client_id)
            type(source).objects.select_for_update().get(pk=peer.pk)
            count = other.internals.update(
                period_checkpoint=prior | {"source_cycle": str(source.pk)}
            )
            assert count == 1
    root = readers.record_in(world, fiscal, source, "aceito")
    with tenant_context(world.tenant_id):
        current = _checkpoint(other)
        subject = str(fiscal.pk)
        own_cut = cut(fiscal)
        if case == "designated":
            assert current.get("shared") == {
                subject: {
                    "cycle": str(source.pk),
                    "revision": str(own_cut.fiscal.current_revision_id),
                    "material": own_cut.material,
                    "decision": root.decision,
                }
            }
        else:
            assert not current.get("shared")
            assert not current.get("source_cycle")
        assert other.version == versions[1] + int(case == "designated")
        assert current["local"] == prior["local"]
        assert current["local"][subject]["decision"] is None
        assert not scope.review_head(
            cycle_id=peer.pk, revision_id=root.revision_id
        ).exists()
        assert _checkpoint(own)["local"][subject]["decision"] == "aceito"
        assert own.version == versions[0] + 1
    if case == "designated":
        readers.record_in(world, fiscal, source, "rejeitado", root)
        with tenant_context(world.tenant_id):
            removed = _checkpoint(other)
            assert not removed["shared"]
            assert removed["local"] == prior["local"]
            assert other.version == versions[1] + 2


@pytest.mark.parametrize("case", ["retained-artifacts"])
def test_period_material_checkpoint(
    world: CaptureWorld,
    settings: SettingsWrapper,
    monkeypatch: pytest.MonkeyPatch,
    case: str,
) -> None:
    capture = __import__(
        "tests.integrations.test_capture_authorization_conflicts", fromlist=["_run"]
    )
    original = capture.dated(capture.VERIFIED, capture.xml())
    offered = capture.dated("2026-09-16T11:00:00+00:00", capture.xml())
    capture._ingest(world, "1", original)
    [fiscal] = capture.fiscal_rows(world)
    request = period(world.setup.cycle)
    with tenant_context(world.tenant_id):
        checkpoint = _checkpoint(request)
        before = cut(fiscal)
    expected = {
        ("xml_original", sha256(raw).hexdigest()) for raw in (original, offered)
    }
    for hour, (version, sequence) in enumerate(((1, 0), (1, 2), (2, 3))):
        now = capture.START + capture.timedelta(hours=hour)
        monkeypatch.setattr(capture.timezone, "now", lambda instant=now: instant)
        replies = [capture.page([capture.item(version, full=True, cce=sequence)])]
        if version == 2:
            expected = {("xml_original", sha256(original).hexdigest())}
        if sequence != 2:
            replies.append(capture.Reply(body=original if version == 2 else offered))
        if sequence:
            event = capture._event(key(1), f"<nSeqEvento>{sequence}</nSeqEvento>")
            correction = capture._correction(event)
            expected.add(("xml_cce", sha256(correction).hexdigest()))
            replies.append(capture.Reply(body=correction))
        start = request.version
        run, reads = capture._run(world, settings, *replies)
        assert (run.documents_accounted, reads) == (1, int(bool(sequence)))
        with tenant_context(world.tenant_id):
            current = _checkpoint(request)
            assert current != checkpoint
            after = cut(fiscal)
            head = revision_of(after.fiscal)
            assert (head != revision_of(before.fiscal)) == (version == 2)
            assert artifacts(head) == expected
            entry = current["local"][str(fiscal.pk)]
            assert entry["revision"] == str(head.pk)
            assert entry["material"] == after.material
            assert entry["artifacts"] == [list(pair) for pair in sorted(expected)]
            one_change(before, after, HEAD if version == 2 else ARTIFACT, head.pk)
            assert request.version == start + 1
            checkpoint, before = current, after


_WIRED = find_spec("apps.cycles.fiscal_period_inputs") is not None


def _check_review_prefix(
    acquired: Cut, first: Cut, root: FiscalDocumentReview, cycle_id: UUID
) -> None:
    staff = acquired.fiscal
    revision = staff.current_revision_id
    assert revision is not None
    assert first.fiscal.pk == staff.pk == root.document_id
    assert first.fiscal.current_revision_id == revision == root.revision_id
    assert first.day == acquired.day
    assert first.material == acquired.material == root.input_digest
    assert root.cycle_id == cycle_id
    assert root.tenant_id == staff.tenant_id
    assert root.client_id == staff.client_id
    assert root.decision == "aceito"
    assert root.supersedes_id is None
    if not _WIRED:
        assert not first.history
        return
    assert len(first.history) == 1
    change = first.history[0]
    assert change.sequence == 1
    assert change.cause == "review"
    assert change.tenant_id == staff.tenant_id
    assert change.client_id == staff.client_id
    assert change.document_id == staff.pk
    assert change.revision_id == revision
    assert change.review_id == root.pk
    assert change.old_working_date == change.new_working_date == acquired.day
    prefix = f"{cycle_id}:{revision}:{acquired.material}:"
    assert change.old_material == sha256(prefix.encode()).hexdigest()
    assert change.new_material == sha256((prefix + "aceito").encode()).hexdigest()


def _prepare_t1(
    world: CaptureWorld, terminal: str
) -> tuple[FiscalDocument, FiscalRevision, Cut, FiscalDocumentReview, str]:
    readers = __import__(
        "tests.cycles.test_fiscal_reader_projections", fromlist=["record_in"]
    )
    _staff(world.setup, nfe())
    with tenant_context(world.tenant_id):
        fiscal = FiscalDocument.objects.get(
            role_verification="confirmed", summary_only=False
        )
        staff_revision = fiscal.revisions.get(
            pk=revision_of(fiscal).pk,
            source_namespace="equipe:nfe_recebidas",
            provider_version="1",
            fiscal_state="autorizada",
        )
        acquired = cut(fiscal)
        assert not acquired.history
        assert acquired.fiscal.current_revision_id == staff_revision.pk
    root = readers.record_in(world, fiscal, world.setup.cycle, "aceito")
    replacement = key(2) if terminal == "substituida" else ""
    return fiscal, staff_revision, acquired, root, replacement


@pytest.mark.parametrize("terminal", ["cancelada", "substituida"])
def test_successive_authorizations_cannot_erase_staff_terminal_report(
    world: CaptureWorld, terminal: str
) -> None:
    fixtures = __import__("tests.cycles.fiscal_review_fixtures", fromlist=["row_image"])
    scope = __import__("apps.cycles.fiscal_scope", fromlist=["review_head"])
    fiscal, staff_revision, acquired, root, replacement = _prepare_t1(world, terminal)
    payload = nfe() + b"\n"

    def authorization(version: int) -> FiscalRevision:
        return fiscal.revisions.get(
            source_namespace="focus:nfe_recebidas",
            provider_version=str(version),
            fiscal_state="autorizada",
        )

    def terminal_report() -> UUID:
        report = fiscal.revisions.get(
            source_namespace="focus:nfe_recebidas",
            provider_version="2",
            fiscal_state=terminal,
            replacement_key=replacement,
            receipt_ref="fake-call-2",
            provenance__status_basis="provider_snapshot",
            provenance__source="captura",
        )
        assert artifacts(report) == {("xml_original", sha256(payload).hexdigest())}
        return report.pk

    def history(snapshot: Cut) -> list[tuple[Any, ...]]:
        return [
            tuple(getattr(row, field.attname) for field in row._meta.concrete_fields)
            for row in snapshot.history
        ]

    with tenant_context(world.tenant_id):
        saved = fixtures.row_image(root.pk)
        initial = cut(fiscal)
        assert initial.material == root.input_digest
        _check_review_prefix(acquired, initial, root, world.setup.cycle.pk)
        prefix_image = history(initial)
    ingest(
        world.setup,
        binding=world.link,
        version=2,
        payload=payload,
        fiscal_state=terminal,
        replacement_key=replacement,
    )
    with tenant_context(world.tenant_id):
        reported = cut(fiscal)
        assert reported.fiscal.current_revision_id == staff_revision.pk
        assert reported.fiscal.fiscal_state == terminal
        report_id = terminal_report()
        one_change(initial, reported, TERMINAL, report_id)
        assert history(reported)[:-1] == prefix_image
        assert reported.history[-1].review_id is None
        terminal_image = history(reported)
    _report(world, 3)
    with tenant_context(world.tenant_id):
        before = cut(fiscal)
        assert before.fiscal.current_revision_id == staff_revision.pk
        assert before.fiscal.fiscal_state == "incerta"
        incidents = CycleException.objects.filter(
            reason_code="incidente_consistencia_fiscal"
        )
        assert incidents.exists()
        contrary = authorization(3)
        one_change(reported, before, INCIDENT, contrary.pk)
        assert history(before)[:-1] == terminal_image
        assert before.history[-1].review_id is None
        prior_history = history(before)
    _report(world, 4)
    with tenant_context(world.tenant_id):
        after = cut(fiscal)
        assert after.fiscal.current_revision_id == staff_revision.pk
        assert after.fiscal.fiscal_state == "incerta"
        assert incidents.exists()
        assert authorization(3).pk == contrary.pk != authorization(4).pk
        assert terminal_report() == report_id
        head = scope.review_head(
            cycle_id=world.setup.cycle.pk, revision_id=staff_revision.pk
        ).get()
        assert head.pk == root.pk
        assert fixtures.row_image(root.pk) == saved
        assert after.material == before.material != root.input_digest
        assert history(after) == prior_history


_STATES = {
    "A": "autorizada",
    "C": "cancelada",
    "S": "substituida",
    "D": "denegada",
    "U": "desconhecida",
}
_CONSISTENCY = "incidente_consistencia_fiscal"
_DIVERGENCE = "documento_fiscal_divergente"


@dataclass(frozen=True)
class _Offer:
    code: str
    raw: bytes
    staff: bool = False

    @property
    def identity(self) -> tuple[str, str]:
        namespace = "equipe:nfe_recebidas" if self.staff else "focus:nfe_recebidas"
        return namespace, self.code[1:]

    def submit(self, world: CaptureWorld) -> object:
        namespace, version = self.identity
        if self.staff:
            return ingest(
                world.setup,
                source="importacao_equipe",
                source_namespace=namespace,
                provider="",
                version=int(version),
                payload=self.raw,
            )
        return ingest(
            world.setup,
            binding=world.link,
            version=int(version),
            payload=self.raw,
            fiscal_state=_STATES[self.code[0]],
            replacement_key=key(2) if self.code.startswith("S") else "",
        )


def _focus(code: str) -> _Offer:
    return _Offer(code, nfe() + b"\n")


@dataclass
class _Stage(Cut):
    """Eager values only: a later offer must not change an earlier observation."""

    offer: _Offer
    outcome: str
    original: UUID
    revisions: dict[tuple[str, str], dict[str, Any]]
    links: set[tuple[UUID, UUID, UUID, str, str]]
    heads: dict[UUID, str]
    audits: dict[UUID, dict[str, str]]
    problems: set[str]
    reviews: list[bytes]
    review_id: UUID | None

    @property
    def images(self) -> list[tuple[Any, ...]]:
        return [
            tuple(getattr(row, field.attname) for field in row._meta.concrete_fields)
            for row in self.history
        ]

    def accepted_revision(self) -> UUID:
        namespace, version = self.offer.identity
        row = self.revisions[namespace, version]
        assert row["tenant_id"] == self.fiscal.tenant_id
        assert row["client_id"] == self.fiscal.client_id
        assert row["document_id"] == self.fiscal.pk
        assert row["receipt_ref"] == f"fake-call-{version}"
        assert row["fiscal_state"] == _STATES[self.offer.code[0]]
        replacement = key(2) if row["fiscal_state"] == "substituida" else ""
        assert row["replacement_key"] == replacement
        provenance = row["provenance"]
        if self.offer.staff:
            assert provenance["source"] == "importacao_equipe"
            assert "status_basis" not in provenance
        else:
            assert provenance["source"] == "captura"
            assert provenance["status_basis"] == "provider_snapshot"
        revision_id: UUID = row["id"]
        assert revision_id in {link[1] for link in self.links}
        return revision_id


def _observe(
    world: CaptureWorld, fiscal: FiscalDocument, offer: _Offer, outcome: str
) -> _Stage:
    scope = __import__("apps.cycles.fiscal_scope", fromlist=["review_head"])
    snapshot = cut(fiscal)
    revisions = {
        (r["source_namespace"], r["provider_version"]): dict(r)
        for r in fiscal.revisions.values()
    }
    links = apps.get_model("obligations", "RevisionArtifact").objects.filter(
        revision__document=fiscal
    )
    original = Document.objects.get(
        client_id=fiscal.client_id,
        portal_visible=False,
        obligation__isnull=True,
        sha256=sha256(offer.raw).hexdigest(),
    )
    audit = apps.get_model("audit", "Event")
    events = audit.objects.filter(tenant_id=world.tenant_id)
    heads = events.filter(
        action="fiscal.head_changed",
        object_type="FiscalRevision",
        object_id__in=[str(r["id"]) for r in revisions.values()],
    )
    audits = events.filter(
        action="fiscal.consistency_incident",
        object_type="FiscalDocument",
        object_id=str(fiscal.pk),
    )
    problems = CycleException.objects.filter(
        client_id=fiscal.client_id,
        cycle=world.setup.cycle,
        subject_ref=fiscal.pk,
        state="aberta",
    )
    current = scope.review_head(
        cycle_id=world.setup.cycle.pk, revision_id=snapshot.fiscal.current_revision_id
    )
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT pg_catalog.record_send(r) FROM cycles_fiscaldocumentreview AS r "
            "WHERE tenant_id = %s AND client_id = %s AND document_id = %s",
            [world.tenant_id, fiscal.client_id, fiscal.pk],
        )
        reviews = [bytes(row[0]) for row in cursor.fetchall()]
    return _Stage(
        snapshot.fiscal,
        snapshot.material,
        snapshot.history,
        offer,
        outcome,
        original.pk,
        revisions,
        set(
            links.values_list(
                "pk", "revision_id", "document_id", "role", "document__sha256"
            )
        ),
        dict(heads.values_list("pk", "object_id")),
        dict(audits.values_list("pk", "metadata")),
        set(problems.values_list("reason_code", flat=True)),
        reviews,
        current.values_list("pk", flat=True).first(),
    )


@dataclass(frozen=True)
class _Expected:
    state: str
    change: str | None = None
    outcome: str = "accepted"
    audit: bool = False
    role: str = "confirmed"


_FIRST_INCIDENT = _Expected("incerta", INCIDENT, audit=True)
_CONFLICT = _Expected("incerta", INCIDENT, "conflict", audit=True)
_REPEATED_INCIDENT = _Expected("incerta", audit=True)
_AUTHORIZED_HEAD = _Expected("autorizada", HEAD)


def _check_evidence(before: _Stage, after: _Stage, want: _Expected) -> UUID | None:
    assert after.outcome == want.outcome
    for identity, row in before.revisions.items():
        assert after.revisions[identity] == row
    assert before.links <= after.links
    if want.outcome != "accepted":
        assert after.revisions == before.revisions
        assert after.links == before.links
        return None
    identity = after.offer.identity
    assert after.revisions.keys() == before.revisions.keys() | {identity}
    revision = after.accepted_revision()
    digest = sha256(after.offer.raw).hexdigest()
    expected = (revision, after.original, "xml_original", digest)
    if identity not in before.revisions or want.change == ARTIFACT:
        [added] = after.links - before.links
        assert added[1:] == expected
    else:
        assert after.links == before.links
        assert expected in {link[1:] for link in after.links}
    return revision


def _check_audits(before: _Stage, after: _Stage, want: _Expected) -> None:
    assert before.heads.items() <= after.heads.items()
    if want.change == HEAD:
        [move] = after.heads.keys() - before.heads.keys()
        assert after.heads[move] == str(after.fiscal.current_revision_id)
    else:
        assert after.heads == before.heads
    if want.audit:
        [event] = after.audits.keys() - before.audits.keys()
        assert after.audits == {
            **before.audits,
            event: {"original_document_id": str(after.original)},
        }
    else:
        assert after.audits == before.audits
    assert (_CONSISTENCY in after.problems) == bool(after.audits)


class _Journey:
    def __init__(
        self, world: CaptureWorld, *, review: bool = True, document_key: str = KEY
    ) -> None:
        self.world = world
        raw = nfe().replace(KEY.encode(), document_key.encode())
        result = _staff(world.setup, raw)
        with tenant_context(world.tenant_id):
            self.fiscal = FiscalDocument.objects.get(
                client_id=world.link.client_id, document_key=document_key
            )
            acquired = cut(self.fiscal)
            assert not acquired.history
        if review:
            readers = __import__(
                "tests.cycles.test_fiscal_reader_projections", fromlist=["record_in"]
            )
            root = readers.record_in(world, self.fiscal, world.setup.cycle, "aceito")
        with tenant_context(world.tenant_id):
            initial = _Offer("A1", raw, staff=True)
            outcome = str(getattr(result, "outcome", None))
            first = _observe(world, self.fiscal, initial, outcome)
            assert first.outcome == "accepted"
            if review:
                fixtures = __import__(
                    "tests.cycles.fiscal_review_fixtures", fromlist=["row_image"]
                )
                assert root.decision == "aceito"
                assert first.reviews == [fixtures.row_image(root.pk)]
                assert first.review_id == root.pk
                assert first.material == root.input_digest
            else:
                assert not first.reviews
        assert first.fiscal.role_verification == "confirmed"
        assert not first.fiscal.summary_only
        assert first.fiscal.fiscal_state == "autorizada"
        assert len(first.revisions) == 1
        assert first.accepted_revision() == first.fiscal.current_revision_id
        [link] = first.links
        assert link[1:] == (
            first.fiscal.current_revision_id,
            first.original,
            "xml_original",
            sha256(raw).hexdigest(),
        )
        assert list(first.heads.values()) == [str(first.fiscal.current_revision_id)]
        assert not first.audits
        if review:
            _check_review_prefix(acquired, first, root, world.setup.cycle.pk)
        else:
            assert not first.history
        self.first = first
        self.last = first

    def send(self, offer: _Offer) -> _Stage:
        result = offer.submit(self.world)
        outcome = str(getattr(result, "outcome", None))
        with tenant_context(self.world.tenant_id):
            return _observe(self.world, self.fiscal, offer, outcome)

    def check(self, after: _Stage, want: _Expected) -> None:
        before = self.last
        revision = _check_evidence(before, after, want)
        head = revision if want.change == HEAD else before.fiscal.current_revision_id
        assert after.fiscal.current_revision_id == head
        assert after.fiscal.fiscal_state == want.state
        assert after.fiscal.role_verification == want.role
        assert after.reviews == self.first.reviews
        if head == self.first.fiscal.current_revision_id:
            assert after.review_id == self.first.review_id
        else:
            assert after.review_id is None
        assert after.images[: len(before.history)] == before.images
        if want.change is None:
            assert after.material == before.material
            assert after.images == before.images
        else:
            one_change(before, after, want.change, revision)
            assert after.history[-1].review_id is None
        _check_audits(before, after, want)
        self.last = after

    def step(self, offer: _Offer, want: _Expected) -> None:
        self.check(self.send(offer), want)


@pytest.mark.parametrize(
    ("terminal", "trigger", "bridge"),
    [
        pytest.param("C2", "A3", "D4", id="C2-A3-D4-A5"),
        pytest.param("C2", "A3", "U4", id="C2-A3-U4-A5"),
        pytest.param("C2", "A3", "S4", id="C2-A3-S4-A5"),
        pytest.param("C2", "D3", "D4", id="C2-D3-D4-A5"),
        pytest.param("C2", "D3", "U4", id="C2-D3-U4-A5"),
        pytest.param("C2", "D3", "S4", id="C2-D3-S4-A5"),
        pytest.param("C2", "U3", "D4", id="C2-U3-D4-A5"),
        pytest.param("C2", "U3", "U4", id="C2-U3-U4-A5"),
        pytest.param("C2", "U3", "S4", id="C2-U3-S4-A5"),
        pytest.param("C2", "S3", "D4", id="C2-S3-D4-A5"),
        pytest.param("C2", "S3", "U4", id="C2-S3-U4-A5"),
        pytest.param("C2", "S3", "S4", id="C2-S3-S4-A5"),
        pytest.param("C2", "X2", "D4", id="C2-X2-D4-A5"),
        pytest.param("C2", "X2", "U4", id="C2-X2-U4-A5"),
        pytest.param("C2", "X2", "S4", id="C2-X2-S4-A5"),
        pytest.param("S2", "A3", "D4", id="S2-A3-D4-A5"),
        pytest.param("S2", "A3", "U4", id="S2-A3-U4-A5"),
        pytest.param("S2", "A3", "C4", id="S2-A3-C4-A5"),
        pytest.param("S2", "D3", "D4", id="S2-D3-D4-A5"),
        pytest.param("S2", "D3", "U4", id="S2-D3-U4-A5"),
        pytest.param("S2", "D3", "C4", id="S2-D3-C4-A5"),
        pytest.param("S2", "U3", "D4", id="S2-U3-D4-A5"),
        pytest.param("S2", "U3", "U4", id="S2-U3-U4-A5"),
        pytest.param("S2", "U3", "C4", id="S2-U3-C4-A5"),
        pytest.param("S2", "C3", "D4", id="S2-C3-D4-A5"),
        pytest.param("S2", "C3", "U4", id="S2-C3-U4-A5"),
        pytest.param("S2", "C3", "C4", id="S2-C3-C4-A5"),
        pytest.param("S2", "X2", "D4", id="S2-X2-D4-A5"),
        pytest.param("S2", "X2", "U4", id="S2-X2-U4-A5"),
        pytest.param("S2", "X2", "C4", id="S2-X2-C4-A5"),
    ],
)
def test_governing_terminal_survives_contrary_bridge(
    world: CaptureWorld, terminal: str, trigger: str, bridge: str
) -> None:
    journey = _Journey(world)
    staff_revision = revision_of(journey.first.fiscal)
    journey.step(_focus(terminal), _Expected(_STATES[terminal[0]], TERMINAL))
    if trigger == "X2":
        journey.step(_focus("A2"), _CONFLICT)
    else:
        journey.step(_focus(trigger), _FIRST_INCIDENT)
    uncertain = journey.last
    assert uncertain.material != journey.first.material
    assert len(uncertain.audits) == 1

    # Exercise the final authorization even when the bridge already lost the head.
    v4 = journey.send(_focus(bridge))
    v5 = journey.send(_focus("A5"))
    bridge_pk = v4.revisions.get(v4.offer.identity, {}).get("id")
    assert v4.fiscal.current_revision_id == staff_revision.pk, (
        f"v4={v4.fiscal.current_revision_id} staff={staff_revision.pk} "
        f"bridge={bridge_pk} "
        f"v5={v5.fiscal.current_revision_id} state={v5.fiscal.fiscal_state}"
    )
    journey.check(v4, _REPEATED_INCIDENT)
    journey.check(v5, _REPEATED_INCIDENT)
    assert len(v5.revisions) == (4 if trigger == "X2" else 5)
    assert len(v4.audits) == 2
    assert len(v5.audits) == 3
    assert len(v5.history) == len(journey.first.history) + 2


def _matching(world: CaptureWorld, status: str) -> None:
    journey = _Journey(world)
    state = _STATES[status]
    journey.step(_focus(status + "2"), _Expected(state, TERMINAL))
    journey.step(_focus(status + "3"), _Expected(state))
    journey.step(_focus("A4"), _FIRST_INCIDENT)
    journey.step(_focus(status + "5"), _Expected(state, HEAD))
    journey.step(_focus("A6"), _FIRST_INCIDENT)
    assert len(journey.last.audits) == 2


def _replay_and_stale(world: CaptureWorld) -> None:
    journey = _Journey(world)
    journey.step(_focus("C2"), _Expected("cancelada", TERMINAL))
    journey.step(_focus("C2"), _Expected("cancelada"))
    journey.step(_focus("A3"), _FIRST_INCIDENT)
    for code in ("C2", "A3", "D1"):
        journey.step(_focus(code), _Expected("incerta"))
    journey.step(_focus("A4"), _REPEATED_INCIDENT)


def _noneligible_history(world: CaptureWorld) -> None:
    journey = _Journey(world)
    journey.step(_focus("A4"), _AUTHORIZED_HEAD)
    journey.step(_focus("C2"), _Expected("autorizada"))
    journey.step(_Offer("A4", nfe(total="1200.00") + b"\n"), _CONFLICT)
    journey.step(_focus("A5"), _AUTHORIZED_HEAD)


def _obsolete_head(world: CaptureWorld) -> None:
    journey = _Journey(world)
    journey.step(_focus("D2"), _Expected("denegada", TERMINAL))
    journey.step(_focus("A3"), _FIRST_INCIDENT)
    journey.step(_focus("A4"), _AUTHORIZED_HEAD)
    journey.step(_Offer("A2", nfe(), staff=True), _AUTHORIZED_HEAD)
    journey.step(_Offer("A2", nfe(total="1200.00"), staff=True), _CONFLICT)
    journey.step(_focus("A5"), _AUTHORIZED_HEAD)


def _denial_first(world: CaptureWorld) -> None:
    journey = _Journey(world, review=False)
    journey.step(_focus("D2"), _Expected("denegada", TERMINAL))
    journey.step(_focus("C3"), _FIRST_INCIDENT)
    journey.step(_focus("A4"), _AUTHORIZED_HEAD)


def _divergent(world: CaptureWorld, *, contrary: bool) -> None:
    xml = __import__("tests.obligations.fiscal_fixtures", fromlist=["COUNTERPART"])
    raw = nfe(recipient=xml.COUNTERPART) + b"\n"
    journey = _Journey(world, review=False)
    if contrary:
        journey.step(_focus("C2"), _Expected("cancelada", TERMINAL))
        journey.step(_focus("A3"), _FIRST_INCIDENT)
        journey.step(_Offer("A4", raw), _REPEATED_INCIDENT)
    else:
        divergent = _Expected("cancelada", HEAD, role="divergent")
        journey.step(_Offer("C2", raw), divergent)
    assert _DIVERGENCE in journey.last.problems
    with tenant_context(world.tenant_id):
        intake = DocumentIntake.objects.get(document_id=journey.last.original)
        assert intake.state == "divergente"
        assert intake.reason == _DIVERGENCE


def _staff_replay(world: CaptureWorld) -> None:
    journey = _Journey(world)
    journey.step(_focus("S2"), _Expected("substituida", TERMINAL))
    journey.step(_focus("A3"), _FIRST_INCIDENT)
    journey.step(journey.first.offer, _Expected("incerta"))
    journey.step(_Offer("A2", nfe(), staff=True), _REPEATED_INCIDENT)
    journey.step(_focus("A4"), _REPEATED_INCIDENT)
    assert len(journey.last.audits) == 3


def _staff_protocol(world: CaptureWorld, terminal: str, code: str, status: str) -> None:
    journey = _Journey(world)
    journey.step(_focus(terminal), _Expected(_STATES[terminal[0]], TERMINAL))
    journey.step(_Offer(code, nfe(state=status), staff=True), _FIRST_INCIDENT)
    journey.step(_focus("A3"), _REPEATED_INCIDENT)


def _artifact(world: CaptureWorld) -> None:
    journey = _Journey(world)
    journey.step(_focus("S2"), _Expected("substituida", TERMINAL))
    journey.step(_focus("A3"), _FIRST_INCIDENT)
    extra = _Offer("A1", nfe() + b" ", staff=True)
    journey.step(extra, _Expected("incerta", ARTIFACT))
    journey.step(_focus("A4"), _REPEATED_INCIDENT)


def _held_day(world: CaptureWorld) -> None:
    fixtures = __import__("tests.obligations.fiscal_fixtures", fromlist=["dated"])
    journey = _Journey(world)
    journey.step(_focus("C2"), _Expected("cancelada", TERMINAL))
    journey.step(_focus("A3"), _FIRST_INCIDENT)
    dated = _Offer("A1", fixtures.dated("2026-09-16T11:00:00-03:00"), staff=True)
    journey.step(dated, _Expected("incerta", outcome="held"))
    held = journey.last.original
    journey.step(_focus("A4"), _REPEATED_INCIDENT)
    with tenant_context(world.tenant_id):
        revision = revision_of(journey.first.fiscal)
        hold = revision.authorization_holds.get(resolution="")
        assert hold.offered_on == date(2026, 9, 16)
        assert list(hold.members.values_list("document_id", flat=True)) == [held]
        assert not Document.objects.get(pk=held).fiscal_artifacts.exists()


def _unrelated(world: CaptureWorld, *, decoy: bool) -> None:
    if decoy:
        other = _Journey(world, review=False)
        other.step(_focus("C2"), _Expected("cancelada", TERMINAL))
    number = key(1) if decoy else KEY
    journey = _Journey(world, review=not decoy, document_key=number)
    changed = nfe(total="1200.00").replace(KEY.encode(), number.encode())
    journey.step(_Offer("A1", changed, staff=True), _CONFLICT)
    raw = nfe().replace(KEY.encode(), number.encode()) + b"\n"
    journey.step(_Offer("A3", raw), _AUTHORIZED_HEAD)
    if decoy:
        assert journey.fiscal.pk != other.fiscal.pk
        prior = other.last
        with tenant_context(world.tenant_id):
            again = _observe(world, other.fiscal, prior.offer, prior.outcome)
        assert again == prior
        assert again.images == prior.images
        assert again.fiscal.current_revision_id == prior.fiscal.current_revision_id
        assert again.fiscal.fiscal_state == "cancelada"


@pytest.mark.parametrize(
    "control",
    [
        pytest.param(lambda w: _matching(w, "C"), id="matching-C"),
        pytest.param(lambda w: _matching(w, "S"), id="matching-S"),
        pytest.param(lambda w: _unrelated(w, decoy=False), id="unrelated-I"),
        pytest.param(_replay_and_stale, id="replay-stale"),
        pytest.param(_artifact, id="artifact"),
        pytest.param(_noneligible_history, id="noneligible-history"),
        pytest.param(_obsolete_head, id="obsolete-head"),
        pytest.param(_denial_first, id="denial-first"),
        pytest.param(lambda w: _divergent(w, contrary=False), id="divergent"),
        pytest.param(_staff_replay, id="staff-replay"),
        pytest.param(lambda w: _staff_protocol(w, "C2", "D2", "110"), id="staff-D"),
        pytest.param(lambda w: _staff_protocol(w, "S2", "U2", "999"), id="staff-U"),
        pytest.param(_held_day, id="held-day"),
        pytest.param(lambda w: _unrelated(w, decoy=True), id="other-document"),
        pytest.param(lambda w: _divergent(w, contrary=True), id="divergent-contrary"),
    ],
)
def test_governing_terminal_controls(
    world: CaptureWorld, control: Callable[[CaptureWorld], None]
) -> None:
    control(world)


FISCAL = "documento_fiscal_alterado"


def sealed(proposal: ActionProposal) -> tuple[object, ...]:
    proposal.refresh_from_db()
    effects = (
        "cycles.ActionExecution cycles.ClientPublication cycles.CompletionGeneration "
        "cycles.EvidenceLink cycles.Review delivery.OutboundMessage "
        "delivery.DeliveryEffect integrations.ProviderCall "
        "integrations.ProviderReservation"
    )
    return (
        (bytes(proposal.manifest_bytes), proposal.input_spec, proposal.digest),
        (proposal.revision, proposal.initiator_id),
        list(Approval.objects.filter(proposal=proposal).order_by("pk").values()),
        *(
            list(apps.get_model(model)._default_manager.order_by("pk").values())
            for model in effects.split()
        ),
    )


def assert_refusal(
    actor: User, result: DecisionResult | ExecutionResult, before: tuple[object, ...]
) -> None:
    proposal = result.proposal
    proposal.refresh_from_db()
    assert FISCAL in proposal.invalidation_reasons
    assert proposal.invalidation_reasons.count(FISCAL) == 1
    assert proposal.state == "invalidada"
    assert not (result.executed if isinstance(result, ExecutionResult) else result.live)
    assert sealed(proposal) == before
    version = proposal.version
    assert not revalidate(actor, proposal.pk, expected_version=version).live
    assert sealed(proposal) == before
    assert proposal.version == version
    events = CycleEvent.objects.filter(aggregate_id=proposal.pk)
    assert events.filter(type="proposal.invalidated").count() == 1


@pytest.mark.parametrize(
    "case",
    [
        "summary-pending",
        "summary-approved",
        "summary-first-review",
        "completion-approved",
    ],
)
def test_bound_period_refuses_changed_input(
    world: CaptureWorld, settings: SettingsWrapper, case: str
) -> None:
    cycle, owner = world.setup.cycle, world.setup.graph.actor
    pending = case == "summary-pending"
    if pending:
        _staff(world.setup, nfe())
    else:
        world.ingest()
    with tenant_context(world.tenant_id):
        fiscal = FiscalDocument.objects.get()
        prior = cut(fiscal)
        request = cycle.requests.get(purpose="documentos_fiscais_do_periodo")
    if case == "completion-approved":
        setup = ready(world, settings)
        with tenant_context(world.tenant_id):
            proposal = approved_completion(setup)
            index = EvidenceIndex.objects.get(cycle=cycle)
            payload = json.loads(bytes(proposal.manifest_bytes))["payload"]
            assert payload["completion_source_digest"] == index.source_digest
    else:
        ids = [str(request.pk)]
        proposal = post_action(world, period_summary="on", evidence_requests=ids)
    with tenant_context(world.tenant_id):
        if case in {"summary-approved", "summary-first-review"}:
            decision = approve(owner, proposal.pk, expected_version=proposal.version)
            proposal = decision.proposal
        before = sealed(proposal)
        assert_pin(proposal, request)
        assert proposal.state == ("aguardando_aprovacao" if pending else "aprovada")
        assert Approval.objects.filter(proposal=proposal).count() == int(not pending)
    if pending:
        _report(world, 2)
    elif case == "summary-first-review":
        root = record_in(world, fiscal, cycle, "aceito")
    else:
        world.ingest(version=2)
    with tenant_context(world.tenant_id):
        after = cut(fiscal)
        assert world.setup.reload(request).version == request.version + 1
        head = after.fiscal.current_revision_id
        if pending:
            assert head == fiscal.current_revision_id
            assert after.fiscal.fiscal_state == "cancelada"
        elif case == "summary-first-review":
            assert head == fiscal.current_revision_id == root.revision_id
            assert after.material == prior.material == root.input_digest
            assert root.supersedes_id is None
        else:
            assert head != fiscal.current_revision_id
        fence = approve if pending else execute
        result = fence(owner, proposal.pk, expected_version=proposal.version)
        assert_refusal(owner, result, before)


def _closing(world: CaptureWorld, state: str, *, indexed: bool) -> ActionProposal:
    cycle, graph = world.setup.cycle, world.setup.graph
    publication_author(world)
    with tenant_context(world.tenant_id):
        cycle.refresh_from_db()
        cycle.state = "em_execucao"
        cycle.save(update_fields=["state"])
        if indexed:
            capture_index(graph.actor, cycle.pk, expected_version=cycle.version)
        # Every item the page would list now, justified one by one.
        reasons = {item.key: "OK" for item in completion_items(cycle)}
        setup = CompletionSetup(graph, cycle)
        return approved_completion(setup, state=state, reasons=reasons, capture=False)


@pytest.mark.parametrize("version", [2, 3], ids=["moved", "divergent"])
@pytest.mark.parametrize("kind", ["summary", "concluido", "encerrado_com_pendencias"])
def test_on_demand_request_binds_held_document(
    world: CaptureWorld, kind: str, version: int
) -> None:
    owner, peer = world.setup.graph.actor, world.setup.cycle
    _service(world)
    # Captured before this cycle opened, so no refresh has created its request.
    world.setup.cycle = cycle = other_cycle(world)
    with tenant_context(world.tenant_id):
        rows = cycle.requests.filter(purpose=PERIOD)
        assert not rows.exists()
    if kind != "encerrado_com_pendencias":
        with tenant_context(world.tenant_id):
            capture_index(owner, cycle.pk, expected_version=cycle.version)
        p = post_action(world, period_summary="on")
        with tenant_context(world.tenant_id):
            if kind == "summary":
                p = approve(owner, p.pk, expected_version=p.version).proposal
            else:
                approvals.cancel(owner, p.pk, expected_version=p.version)
    if kind != "summary":
        # One closing reuses the cancelled summary's request, the other creates it.
        p = _closing(world, kind, indexed=kind == "concluido")
    with tenant_context(world.tenant_id):
        assert revalidate(owner, p.pk).executable
        # Only the captures above: no publication, and no reuse, writes an index.
        generations = {"summary": 1, "concluido": 2}.get(kind, 0)
        assert cycle.evidence_indexes.count() == generations
        cuts = [_checkpoint(row) for row in (period(peer), *rows)]
        before = sealed(p)
    _service(world, version)
    with tenant_context(world.tenant_id):
        result = execute(owner, p.pk, expected_version=p.version)
        assert_refusal(owner, result, before)
        # The capture writer cut the peer's period: an independent oracle.
        assert cuts[0]["local"]
        assert cuts == cuts[:1] * 2
        assert rows.get().version == 2


@pytest.mark.parametrize("state", ["concluido", "encerrado_com_pendencias"])
def test_own_request_keeps_index_current(world: CaptureWorld, state: str) -> None:
    _service(world)
    world.setup.cycle = cycle = other_cycle(world)
    if state != "concluido":
        post_action(world)  # an open effect, so the page lists one item
    p = _closing(world, state, indexed=True)
    with tenant_context(world.tenant_id):
        assert index_current(cycle)
        events = CycleEvent.objects.filter(cycle=cycle, type="evidence.indexed")
        log = [(e.payload["index_id"], e.payload["digest"], e.actor_id) for e in events]
        indexes = cycle.evidence_indexes.values_list("pk", "digest", "created_by")
        own = [(str(pk), digest, author) for pk, digest, author in indexes]
        assert sorted(own) == sorted(log)
        owner = world.setup.graph.actor
        assert execute(owner, p.pk, expected_version=p.version).executed


def direct(
    world: CaptureWorld, kind: str, *, money: bool = False
) -> tuple[ActionProposal, FiscalDocument]:
    setup = world.setup
    intake, link = reviewed(setup, "nota.xml", nfe())
    ingest(setup, source="upload_cliente", payload=nfe(), version=1)
    with tenant_context(world.tenant_id):
        setup.request.refresh_from_db()
        record_review(
            setup.graph.actor,
            link.pk,
            decision="aceito",
            client_reason="",
            corrections=[],
            expected_version=setup.request.version,
        )
        link.refresh_from_db()
        intake.refresh_from_db()
        fiscal = FiscalDocument.objects.get(client=setup.graph.client, document_key=KEY)
        artifact = revision_of(fiscal).artifacts.get(role="xml_original")
        assert intake.document.portal_visible
        assert intake.state in PORTAL_SERVABLE_STATES
        assert intake.document_id == artifact.document_id == link.document_id
        assert link.review_decision == "aceito"
    field = "money" if money else "document_links"
    choice = f"{link.pk}:valor_total" if money else str(link.pk)
    proposal = post_action(world, action_kind=kind, **{field: [choice]})
    frozen = json.loads(bytes(proposal.manifest_bytes))
    assert not frozen["evidence"]
    assert [d["document_id"] for d in frozen["documents"]] == [str(link.document_id)]
    assert bool(proposal.input_spec["document_links"]) != money
    assert bool(frozen["money"]) == bool(proposal.input_spec["money"]) == money
    with tenant_context(world.tenant_id):
        owner = setup.graph.actor
        result = approve(owner, proposal.pk, expected_version=proposal.version)
        assert result.executable
        return result.proposal, fiscal


def _refuse_recurrence(
    world: CaptureWorld, first: ActionProposal, fiscal: FiscalDocument
) -> None:
    owner, cycle = world.setup.graph.actor, world.setup.cycle
    root = record_in(world, fiscal, cycle, "aceito")
    with tenant_context(world.tenant_id):
        frozen = sealed(first)[0]
        initial = revalidate(owner, first.pk)
    # Occurrence 2 is a distinct business intent, not a revision of the first.
    links = first.input_spec["document_links"]
    again = post_action(world, occurrence=2, document_links=links)
    with tenant_context(world.tenant_id):
        again = approve(owner, again.pk, expected_version=again.version).proposal
        before, material = sealed(again), cut(fiscal).material
    successor = record_in(world, fiscal, cycle, "rejeitado", root)
    with tenant_context(world.tenant_id):
        assert successor.supersedes_id == root.pk
        assert cut(fiscal).material == material
        assert sealed(first)[0] == frozen
        result = revalidate(owner, again.pk, expected_version=again.version)
        assert_refusal(owner, result, before)
        assert initial.proposal.invalidation_reasons == [FISCAL]


@pytest.mark.parametrize(
    "case",
    ["email-selected", "publication-selected", "money-selected", "decision-recurrence"],
)
def test_direct_fiscal_link_refuses_drift(world: CaptureWorld, case: str) -> None:
    kind = "email_notice" if case == "email-selected" else "client_publication"
    proposal, fiscal = direct(world, kind, money=case == "money-selected")
    owner = world.setup.graph.actor
    if case == "decision-recurrence":
        _refuse_recurrence(world, proposal, fiscal)
        return
    with tenant_context(world.tenant_id):
        before = sealed(proposal)
        head = fiscal.current_revision_id
    ingest(world.setup, binding=world.link, version=2, payload=nfe(total="1720.00"))
    with tenant_context(world.tenant_id):
        fiscal.refresh_from_db()
        assert fiscal.current_revision_id != head
        result = revalidate(owner, proposal.pk, expected_version=proposal.version)
        assert_refusal(owner, result, before)


def _guide_only(settings: SettingsWrapper, tmp_path: Path) -> None:
    firm = guide.build_world(settings, tmp_path)
    cycle, owner = firm.cycle, firm.owner
    root, correct = review_input(firm)
    portal = guide.portal_member(firm)
    with FakeSerpro((guide.das_reply(),)) as peer:
        receipt = obtain_das_guide(owner, firm.tenant_id, cycle.pk, origin=peer.origin)
    assert receipt.link_id is not None
    assert receipt.document_id is not None
    guide.scan_and_review(firm, receipt.link_id)
    with tenant_context(firm.tenant_id):
        cycle.refresh_from_db()
        spec = ProposalInput(
            action_kind=ActionKind.CLIENT_PUBLICATION,
            step_key="publicar-guia-das",
            recipient_ids=(portal.contact.pk,),
            document_link_ids=(receipt.link_id,),
            subject="Guia DAS de outubro",
            body="A guia DAS do mês está disponível.",
        )
        draft = ProposalDraft(spec, timezone.now() + timedelta(days=1))
        p = propose(firm.staff, cycle.pk, draft, expected_version=cycle.version)
        p = approve(owner, p.pk, expected_version=p.version).proposal
        original = sealed(p)
        frozen = json.loads(bytes(p.manifest_bytes))
        assert not frozen["evidence"]
        [doc] = frozen["documents"]
        assert doc["link_id"] == str(receipt.link_id)
        assert doc["sha256"] == Document.objects.get(pk=receipt.document_id).sha256
        cycle.refresh_from_db()
        assert correct(cycle.version) != root.pk
        assert revalidate(owner, p.pk).executable
        assert sealed(p) == original


def _legacy() -> None:
    golden = "5e6e44b07660c9cda6980a1a56d497b8e7926fafa0ea8f196e5840a29ddc6cc0"
    assert manifest_example().digest == golden
    old = json.loads(
        '{"action_kind":"client_publication","step_key":"notice","occurrence":1,'
        f'"recipients":["{FIRST}"],"document_links":[],"evidence_requests":[],'
        '"observations":[],"money":[],"subject":"Guia","body":"Confira","reason":""}'
    )
    assert ProposalInput.from_data(old).as_data() == old
    with pytest.raises(ValidationError):
        ProposalInput.from_data({**old, "period_summary": "damaged"})
    email = {**old, "action_kind": "email_notice"}
    withdrawal = {**old, "reason": "Retirada", "withdraw_publication_id": FIRST}
    for stored in (email, withdrawal):
        assert ProposalInput.from_data(stored).as_data() == stored
        with pytest.raises(ValidationError):
            ProposalInput.from_data({**stored, "period_summary": True})
    with pytest.raises(ValidationError):
        ProposalInput.from_data({**old, "fiscal_version": "v2"})


PERIOD = "documentos_fiscais_do_periodo"


def _drift(world: CaptureWorld, fiscal: FiscalDocument) -> None:
    head = fiscal.current_revision_id
    ingest(world.setup, binding=world.link, version=2, payload=nfe(total="1720.00"))
    with tenant_context(world.tenant_id):
        fiscal.refresh_from_db()
        assert fiscal.current_revision_id != head


def _stays_executable(
    world: CaptureWorld, p: ActionProposal, before: tuple[object, ...]
) -> None:
    with tenant_context(world.tenant_id):
        assert revalidate(world.setup.graph.actor, p.pk).executable
        assert sealed(p) == before
        assert not p.invalidation_reasons


def _on_demand(world: CaptureWorld, request: pytest.FixtureRequest) -> None:
    # No ingest: the completion proposal itself must create the private request.
    setup = ready(world, request.getfixturevalue("settings"))
    with tenant_context(world.tenant_id):
        rows = world.setup.cycle.requests.filter(purpose=PERIOD)
        assert not rows.exists()
        proposal = approved_completion(setup)
        assert rows.filter(state=RequestState.INTERNAL).count() == 1
        assert_pin(proposal, rows.get())


def _legacy_unbound(world: CaptureWorld, request: pytest.FixtureRequest) -> None:
    patch: pytest.MonkeyPatch = request.getfixturevalue("monkeypatch")
    with patch.context() as legacy:
        # Stored as before the pin existed. The parent has no such name to replace.
        target = "apps.cycles.services.approvals.fiscal_digest"
        legacy.setattr(target, lambda *_: None, raising=False)
        p, fiscal = direct(world, "client_publication")
    assert "fiscal_version" not in p.input_spec
    assert "fiscal_binding" not in json.loads(bytes(p.manifest_bytes))["payload"]
    with tenant_context(world.tenant_id):
        before = sealed(p)
    _stays_executable(world, p, before)
    _drift(world, fiscal)
    _stays_executable(world, p, before)


def _direct_historical(world: CaptureWorld, request: pytest.FixtureRequest) -> None:
    first, fiscal = direct(world, "client_publication")
    with tenant_context(world.tenant_id):
        frozen = sealed(first)[0]
    _drift(world, fiscal)
    with tenant_context(world.tenant_id):
        revalidate(world.setup.graph.actor, first.pk, expected_version=first.version)
    # Occurrence 2 is a distinct business intent, not a revision of the first. Its
    # link's document now belongs to a superseded revision, so nothing is bound.
    links = first.input_spec["document_links"]
    second = post_action(world, occurrence=2, document_links=links)
    assert second.previous_id is None
    assert "fiscal_version" not in second.input_spec
    with tenant_context(world.tenant_id):
        assert sealed(first)[0] == frozen


def _reopen_unbound(world: CaptureWorld, request: pytest.FixtureRequest) -> None:
    tenant, cycle = world.setup.graph.tenant, world.setup.cycle
    # Closed before the capture flag, so no period request exists to be reused.
    flags = list(tenant.features)
    tenant.features = ["cycles_r1", "scan_required"]
    tenant.save(update_fields=["features"])
    setup = ready(world, request.getfixturevalue("settings"))
    actor = setup.graph.actor
    with tenant_context(world.tenant_id):
        closing = approved_completion(setup)
        assert execute(actor, closing.pk, expected_version=closing.version).executed
    tenant.features = flags
    tenant.save(update_fields=["features"])
    with tenant_context(world.tenant_id):
        cycle.refresh_from_db()
        scope, version = (cycle.pk,), cycle.version
        p = propose_reopen(
            actor, cycle.pk, reason="OK", affected_scope=scope, expected_version=version
        )
        assert not cycle.requests.filter(purpose=PERIOD).exists()
        assert "fiscal_version" not in p.input_spec


def _other_cycle_decision(world: CaptureWorld, request: pytest.FixtureRequest) -> None:
    p, fiscal = direct(world, "client_publication")
    peer = other_cycle(world)
    with tenant_context(world.tenant_id):
        before = sealed(p)
    assert record_in(world, fiscal, peer, "aceito").cycle_id == peer.pk
    _stays_executable(world, p, before)


def _unselected_linked(world: CaptureWorld, request: pytest.FixtureRequest) -> None:
    setup, raw = world.setup, nfe().replace(KEY.encode(), key(2).encode())
    _, spare = reviewed(setup, "outra.xml", raw)
    ingest(setup, source="upload_cliente", payload=raw, version=1)
    p, fiscal = direct(world, "client_publication")
    with tenant_context(world.tenant_id):
        other = FiscalDocument.objects.exclude(pk=fiscal.pk).get()
        held = revision_of(other).artifacts.values_list("document_id", flat=True)
        assert spare.document_id in held
        assert p.input_spec["document_links"] != [str(spare.pk)]
        assert len(p.input_spec["document_links"]) == 1
        before = sealed(p)
    assert record_in(world, other, setup.cycle).cycle_id == setup.cycle.pk
    _stays_executable(world, p, before)


# Each of these states its own setup and never reaches the generic ingest tail.
OWN_SETUP: dict[str, Callable[[CaptureWorld, pytest.FixtureRequest], None]] = {
    "completion-on-demand": _on_demand,
    "legacy-unbound": _legacy_unbound,
    "direct-historical": _direct_historical,
    "reopen-unbound": _reopen_unbound,
    "other-cycle-decision": _other_cycle_decision,
    "unselected-linked": _unselected_linked,
}


def _approved_boundary(world: CaptureWorld, case: str) -> ActionProposal:
    setup = world.setup
    actor, staff = setup.graph.actor, setup.graph.staff
    if case == "direct-unselected":
        return direct(world, "email_notice")[0]
    if case == "waiver-unrelated":
        publication_author(world)
        with tenant_context(world.tenant_id):
            req = setup.reload(setup.request)
            p = propose_waiver(staff, req.pk, reason="OK", expected_version=req.version)
    elif case == "email-unselected":
        p = post_action(world, action_kind="email_notice")
    else:
        ids = [str(period(setup.cycle).pk)]
        p = post_action(world, period_summary="on", evidence_requests=ids)
    with tenant_context(world.tenant_id):
        p = approve(actor, p.pk, expected_version=p.version).proposal
        if case in {"withdrawal", "already-executed"}:
            result = execute(actor, p.pk, expected_version=p.version)
            assert (result.executed, result.replayed) == (True, False)
            pub = p.publications.get()
            if case == "already-executed":
                return result.proposal
            p = propose_withdrawal(
                staff, pub.pk, reason="Retirada", expected_version=pub.version
            )
            p = approve(actor, p.pk, expected_version=p.version).proposal
        return p


@pytest.mark.parametrize(
    "case",
    [
        "guide-unrelated",
        "email-unselected",
        "direct-unselected",
        "duplicate-stale",
        "already-executed",
        "legacy-v1",
        "waiver-unrelated",
        "withdrawal",
        *OWN_SETUP,
    ],
)
def test_fiscal_approval_boundaries(
    request: pytest.FixtureRequest, settings: SettingsWrapper, tmp_path: Path, case: str
) -> None:
    if case == "guide-unrelated":
        _guide_only(settings, tmp_path)
        return
    if case == "legacy-v1":
        _legacy()
        return
    world: CaptureWorld = request.getfixturevalue("world")
    if case in OWN_SETUP:
        OWN_SETUP[case](world, request)
        return
    if case != "direct-unselected":
        world.ingest(version=3)
    p = _approved_boundary(world, case)
    actor, req = world.setup.graph.actor, period(world.setup.cycle)
    with tenant_context(world.tenant_id):
        before = sealed(p)
        if case in {"duplicate-stale", "already-executed"}:
            assert_pin(p, req)
        else:
            assert str(req.pk) not in str(p.input_spec)
        prior = cut(FiscalDocument.objects.get())
    stale = case == "duplicate-stale"
    if stale:
        world.ingest(version=3)
    world.ingest(version=2 if stale else 4)
    with tenant_context(world.tenant_id):
        assert world.setup.reload(req).version == req.version + int(not stale)
        if stale or case == "direct-unselected":
            after = cut(prior.fiscal)
            assert after == prior
            assert after.fiscal.current_revision_id == prior.fiscal.current_revision_id
        if case == "already-executed":
            assert execute(actor, p.pk, expected_version=p.version).replayed
        else:
            assert revalidate(actor, p.pk).executable
        assert sealed(p) == before
        assert not p.invalidation_reasons


@pytest.mark.parametrize("case", ["integer"])
def test_opt_in_must_be_boolean(case: str) -> None:
    # Untyped on purpose: the parent input has no opt-in field to name.
    fields: dict[str, Any] = {
        "action_kind": ActionKind.CLIENT_PUBLICATION,
        "step_key": "notice",
        "recipient_ids": (FIRST,),
        "subject": "Guia",
        "body": "Confira",
    }
    ProposalInput(**fields | {"period_summary": True}).validate()
    with pytest.raises(ValidationError):
        ProposalInput(**fields | {"period_summary": 1}).validate()


PIN = "ab" * 32
V1 = {"fiscal_version": "v1"}
REFUSED = object()
# Stored input, frozen payload, opt-in of the decoded input, expected result.
PINS: dict[str, tuple[dict[str, str], object, bool, object]] = {
    "unversioned-opt-in": ({}, {}, True, REFUSED),
    "unversioned-stray-pin": ({}, {"fiscal_binding": PIN}, False, REFUSED),
    "unversioned-non-object": ({}, [], False, REFUSED),
    "versioned-no-pin": (V1, {}, False, REFUSED),
    "versioned-non-hex": (V1, {"fiscal_binding": "zz" * 32}, False, REFUSED),
    "versioned-short-hex": (V1, {"fiscal_binding": PIN[:-2]}, False, REFUSED),
    "unversioned-clean": ({}, {}, False, None),
    "versioned-valid": (V1, {"fiscal_binding": PIN}, False, PIN),
}


@pytest.mark.parametrize("case", list(PINS))
def test_frozen_pin_integrity(case: str) -> None:
    stored, payload, opt_in, expected = PINS[case]
    # Resolved here, never at collection: the parent has no such module.
    bindings = __import__(
        "apps.cycles.effects.fiscal_bindings", fromlist=["frozen_digest"]
    )
    errors = __import__("apps.cycles.errors", fromlist=["ProposalIntegrityError"])
    fields: dict[str, Any] = {"step_key": "notice", "period_summary": opt_in}
    spec = ProposalInput(action_kind=ActionKind.CLIENT_PUBLICATION, **fields)
    frozen = json.dumps({"payload": payload}).encode()
    proposal = ActionProposal(input_spec=stored, manifest_bytes=frozen)
    if expected is REFUSED:
        with pytest.raises(errors.ProposalIntegrityError):
            bindings.frozen_digest(proposal, spec)
    else:
        assert bindings.frozen_digest(proposal, spec) == expected
