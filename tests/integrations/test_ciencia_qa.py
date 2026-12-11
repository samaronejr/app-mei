"""Synthetic operator walkthroughs with minimized receipts after the assertions."""

from __future__ import annotations

import json
import sys
from hashlib import sha256
from typing import TYPE_CHECKING
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import pytest

from apps.core.tenancy import tenant_context
from apps.cycles.effects.executors import execute
from apps.cycles.models import ActionExecution, ExceptionInternal
from apps.cycles.models import Exception as CycleException
from apps.cycles.scanning import FakeScanner
from apps.integrations.call_models import CallState, ProviderEffectBarrier
from apps.integrations.ciencia_models import CienciaRecord
from apps.obligations.models import FiscalDocument, RevisionArtifact
from tests.fakes.focus import FakeFocus
from tests.fakes.provider import Reply
from tests.integrations.capture_fixtures import capture_api, item, key, page, xml
from tests.integrations.ciencia_fixtures import (
    FOLLOW_UP,
    accepted,
    ciencia_api,
    ciencia_world,
    provider_state,
)
from tests.obligations.fiscal_fixtures import CLIENT

if TYPE_CHECKING:
    from pathlib import Path

    from pytest_django.fixtures import SettingsWrapper

    from apps.cycles.models import ActionProposal

pytestmark = pytest.mark.django_db(transaction=True)
COLLECTION = "/v2/nfes_recebidas"


def _receipt(scenario: str, **facts: object) -> None:
    facts.update(scenario=scenario, provider="synthetic-loopback-only")
    raw = json.dumps(facts, sort_keys=True)
    sys.stdout.write(f"\nAXRM_022_{scenario.upper()}={raw}\n")


def _verified_duties(
    proposal: ActionProposal, expected: set[str], *, state: str
) -> int:
    with tenant_context(proposal.tenant_id):
        approval = proposal.approvals.get(decision="approve")
        marker = ActionExecution.objects.get(proposal=proposal)
        assert approval.approver_id != proposal.initiator_id
        assert approval.digest == marker.digest == proposal.digest
        rows = list(
            CienciaRecord.objects.select_related("call", "read_call", "cycle_exception")
        )
        assert {row.document_key for row in rows} == expected
        approved = json.loads(bytes(proposal.manifest_bytes))["documents"]
        assert {entry["chave"] for entry in approved} == expected
        assert set(ProviderEffectBarrier.objects.values_list("call_id", flat=True)) == {
            row.call_id for row in rows
        }
        for row in rows:
            write = row.call
            assert write.proposal_id == proposal.pk
            assert (write.state, write.attempts) == (state, 1)
            revision = write.fiscal_revision
            assert revision is not None
            assert revision.document.document_key == row.document_key
            read = row.read_call
            assert read is not None
            assert row.verified_at == read.finalized_at is not None
            assert (read.operation, read.state) == ("FC-CIE-R", CallState.SUCCESS)
            assert read.fiscal_revision_id == write.fiscal_revision_id
            duty = row.cycle_exception
            assert duty is not None
            assert duty.owner_id == row.owner_id == approval.approver_id
            assert (duty.reason_code, duty.subject_ref) == (FOLLOW_UP, proposal.pk)
            internal = ExceptionInternal.objects.get(exception=duty)
            assert [
                entry["record_id"]
                for entry in internal.manifestation_documents
                if entry["chave"] == row.document_key and entry["resolution"] is None
            ] == [str(row.pk)]
    return len(rows)


def _wire(fake: FakeFocus, indexes: list[int]) -> None:
    expected = [
        (verb, f"{COLLECTION}/{key(i)}{suffix}")
        for i in indexes
        for verb, suffix in (("POST", "/manifesto"), ("GET", ""))
    ]
    assert [(r.method, urlsplit(r.path).path) for r in fake.requests] == expected
    assert all(
        r.body == b'{"tipo":"ciencia"}'
        if r.method == "POST"
        else parse_qs(urlsplit(r.path).query) == {"cnpj": [CLIENT], "completa": ["1"]}
        for r in fake.requests
    )


def test_happy_three_exact_approved_summaries_register_then_next_sync_keeps_xml(
    settings: SettingsWrapper, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = ciencia_world(settings, tmp_path, monkeypatch, received=3)
    proposal = world.queued()
    stream = world.capture.stream()
    with tenant_context(world.tenant_id):
        indexes = [
            int(revision.document.document_key[2:])
            for call in world.calls()
            if (revision := call.fiscal_revision) is not None
        ]
    assert sorted(indexes) == [1, 2, 3]
    replies = tuple(r for i in indexes for r in (accepted(), provider_state(i)))
    received = [item(i + 10, index=i, full=True) for i in range(1, 4)]
    later = (page(received), *(Reply(body=xml(i)) for i in range(1, 4)))
    expected = {key(i) for i in indexes}
    with FakeFocus(replies) as fake:
        settings.FOCUS_FAKE_ORIGIN = fake.origin
        ciencia_api().process_batch(world.tenant_id, proposal.pk)
        _wire(fake, indexes)
    with tenant_context(world.tenant_id):
        summaries = FiscalDocument.objects.filter(summary_only=True)
        assert set(summaries.values_list("document_key", flat=True)) == expected
        assert not RevisionArtifact.objects.filter(role="xml_original").exists()
    assert _verified_duties(proposal, expected, state=CallState.SUCCESS) == 3

    with (
        FakeFocus(later) as fake,
        patch(
            "apps.obligations.fiscal_ingest.scanner_from_settings",
            return_value=FakeScanner(),
        ),
    ):
        settings.FOCUS_FAKE_ORIGIN = fake.origin
        run = capture_api().synchronize(world.tenant_id, stream.pk)
    assert run is not None
    assert (run.state, run.documents_accounted) == ("concluida", 3)
    downloads = [urlsplit(r.path).path for r in fake.requests if r.method == "GET"]
    assert len(downloads) == len(fake.requests) == 4
    assert downloads[0] == COLLECTION
    assert sorted(downloads[1:]) == sorted(f"{COLLECTION}/{k}.xml" for k in expected)
    with tenant_context(world.tenant_id):
        documents = list(FiscalDocument.objects.all())
        assert {row.document_key for row in documents} == expected
        assert all(
            not row.summary_only and row.role_verification == "confirmed"
            for row in documents
        )
        originals = RevisionArtifact.objects.filter(
            role="xml_original",
            revision_id__in=[row.current_revision_id for row in documents],
        )
        retained = originals.values_list(
            "revision__document__document_key", "document__sha256"
        )
        expected_originals = [(key(i), sha256(xml(i)).hexdigest()) for i in indexes]
        assert sorted(retained) == sorted(expected_originals)
        retained_count = len(retained)
        followups = CycleException.objects.filter(
            reason_code=FOLLOW_UP, subject_ref=proposal.pk
        )
        assert followups.count() == 1
    duties = _verified_duties(proposal, expected, state=CallState.SUCCESS)
    _receipt(
        "happy",
        registration_posts=3,
        verified_reads=3,
        barriers=3,
        manifestation_xml_downloads=0,
        next_sync_full_xml=retained_count,
        owned_key_duties=duties,
    )


def test_failure_changed_revision_posts_nothing_and_reset_reconciles_without_retry(
    settings: SettingsWrapper, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = ciencia_world(settings, tmp_path, monkeypatch, received=3)
    api = ciencia_api()
    invalidated = world.approved()
    frozen = json.loads(bytes(invalidated.manifest_bytes))["documents"]
    assert [row["chave"] for row in frozen] == [key(1), key(2), key(3)]
    changed = world.ingest_summary(total="1750.25")
    assert changed.current_revision_id != world.documents[0].current_revision_id
    with FakeFocus(()) as untouched, tenant_context(world.tenant_id):
        settings.FOCUS_FAKE_ORIGIN = untouched.origin
        result = execute(
            world.graph.staff, invalidated.pk, expected_version=invalidated.version
        )
        assert (result.executed, result.proposal.state) == (False, "invalidada")
        assert not ActionExecution.objects.filter(proposal=invalidated).exists()
        assert (untouched.requests, world.provider_rows()) == ([], (0, 0, 0))

    world.documents = (changed,)
    proposal = world.queued(occurrence=2)
    (call,) = world.calls()
    with FakeFocus((Reply(reset=True), provider_state())) as fake:
        settings.FOCUS_FAKE_ORIGIN = fake.origin
        api.process_registration(world.tenant_id, call.pk)
        assert world.calls()[0].state == CallState.UNCERTAIN
        api.process_registration(world.tenant_id, call.pk)
        assert len(fake.requests) == 1
        assert api.reconcile_ciencia(world.tenant_id, call.pk) is True
        assert api.reconcile_ciencia(world.tenant_id, call.pk) is True
        _wire(fake, [1])
    duties = _verified_duties(proposal, {key(1)}, state=CallState.RECONCILED)
    with tenant_context(world.tenant_id):
        followups = CycleException.objects.filter(
            reason_code=FOLLOW_UP, subject_ref=proposal.pk
        )
        assert followups.count() == 1
    _receipt(
        "failure",
        changed_revision_execution="invalidada",
        changed_revision_posts=0,
        reset_state="incerta",
        reset_posts=1,
        automatic_post_retries=0,
        reconciliation_method="GET",
        final_state="reconciliada",
        owned_key_duties=duties,
    )
