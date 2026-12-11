"""Pre-send identity is written and read back before the FC-CIE wire permit."""

from __future__ import annotations

import io
import json
from contextlib import nullcontext
from dataclasses import replace
from datetime import date, timedelta
from itertools import count
from typing import TYPE_CHECKING
from unittest.mock import patch
from uuid import UUID, uuid4

import pytest
from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import DatabaseError, IntegrityError, connection, transaction
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from apps.clients.models import ClientCompany, Engagement
from apps.core.tenancy import tenant_context
from apps.cycles.effects.executors import execute
from apps.cycles.effects.inputs import ProposalDraft, ProposalInput
from apps.cycles.models import ActionProposal, ServiceCycle
from apps.cycles.models import Exception as CycleException
from apps.cycles.services.approvals import approve, propose
from apps.cycles.services.cycle import open_cycle
from apps.integrations import (
    call_contracts,
    call_dispatch,
    call_protocol,
    call_reservation,
    provider_journal,
)
from apps.integrations.budget_models import ProviderBudget, ProviderReservation
from apps.integrations.call_models import (
    CallState,
    ProviderCall,
    ProviderCallAttempt,
    ProviderEffectBarrier,
)
from apps.integrations.call_protocol import begin_io, claim, reserve
from apps.integrations.ciencia_models import CienciaRecord
from apps.integrations.focus import ciencia_recovery, tasks
from apps.integrations.focus.adapter import request_digest
from apps.integrations.focus.capture_wire import digest, response_key
from apps.integrations.focus.ciencia_binding import registration_request
from apps.integrations.journal_schema import JournalError
from apps.integrations.models import IntegrationIssue, IssueReason
from apps.tenants.models import Membership, Tenant, TenantRole
from tests.fakes.focus import FakeFocus
from tests.fakes.provider import Reply
from tests.integrations.capture_fixtures import START, capture_api, key, page
from tests.integrations.ciencia_fixtures import (
    FOLLOW_UP,
    CienciaWorld,
    accepted,
    ciencia_world,
    install_ciencia,
    manifestation_kind,
    outcome,
    provider_state,
    register_ciencia,
    request_of,
    worker,
)
from tests.integrations.ciencia_restore_support import snapshot

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from django.core.files.base import File
    from pytest_django.fixtures import SettingsWrapper

    from apps.integrations.call_contracts import CallResult, Claim
    from apps.integrations.call_dispatch import Dispatch
    from apps.integrations.focus.ciencia_wire import CienciaAdapter
    from apps.integrations.journal_schema import JournalRecord

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture
def world(
    settings: SettingsWrapper, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> CienciaWorld:
    register_ciencia(monkeypatch)
    install_ciencia(monkeypatch)
    monkeypatch.setattr(call_dispatch, "_ISSUED", {})
    return ciencia_world(settings, tmp_path, monkeypatch, received=1)


def _claimed(world: CienciaWorld, **stored: str) -> tuple[ProviderCall, Claim]:
    """Queue the key, write any stored change, then reserve and claim it (KD-6)."""
    world.queued()
    if stored:
        with tenant_context(world.tenant_id):
            ProviderCall.objects.filter(operation="FC-CIE").update(**stored)
    call = world.calls()[0]
    reserved = outcome(lambda: reserve(world.tenant_id, call.link_id, request_of(call)))
    assert isinstance(reserved, ProviderCall), reserved
    ticket = claim(world.tenant_id, call.pk)
    assert ticket is not None
    return call, ticket


def _no_permit(
    world: CienciaWorld, ticket: Claim, refusal: type[Exception] = JournalError
) -> None:
    started = outcome(lambda: begin_io(ticket))
    assert isinstance(started, refusal), started
    assert provider_journal.read(world.tenant_id) == []
    assert call_dispatch._ISSUED == {}


def test_recovery_is_verified_before_the_post_permit_is_issued(
    world: CienciaWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    call, ticket = _claimed(world)
    issue = call_dispatch.issue_dispatch
    witnessed: list[object] = []

    def require_recovery(dispatch: Dispatch) -> None:
        path = (
            f"provider-recovery/ciencia/{world.tenant_id}/{call.pk}-{ticket.owner}.json"
        )
        assert default_storage.exists(path), "no verified identity before the permit"
        with default_storage.open(path, "rb") as stored:
            witnessed.append(json.loads(stored.read()))
        issue(dispatch)

    monkeypatch.setattr(call_dispatch, "issue_dispatch", require_recovery)
    begin_io(ticket)
    cycle = world.capture.setup.cycle
    with tenant_context(world.tenant_id):
        record = CienciaRecord.objects.get(call_id=call.pk)
        owner = Engagement.objects.get(pk=cycle.engagement_id).responsible_id
    assert witnessed == [
        {
            "schema_version": 1,
            "tenant_id": str(world.tenant_id),
            "client_id": str(call.client_id),
            "environment": "fake",
            "chave": key(1),
            "issued_on": "2026-09-15",
            "authorized_on": None,
            "date_basis": "issue_date",
            "annex_ii": False,
            "owner_ref": str(owner),
            "engagement_ref": str(cycle.engagement_id),
            "proposal_ref": str(call.proposal_id),
            "cycle_ref": str(cycle.pk),
            "fiscal_revision_ref": str(call.fiscal_revision_id),
            "registration_call_id": str(call.pk),
            "record_id": str(record.pk),
            "read_sequence": 0,
            "call_id": str(call.pk),
            "attempt_id": str(ticket.owner),
            "link_id": str(call.link_id),
            "operation": "FC-CIE",
            "request_key": call.request_key,
            "request_digest": call.request_digest,
            "business_effect_key": call.business_effect_key,
        }
    ]


@pytest.mark.parametrize("failure", ["write", "readback", "record"])
def test_unverified_recovery_never_authorizes_a_post(
    world: CienciaWorld,
    settings: SettingsWrapper,
    monkeypatch: pytest.MonkeyPatch,
    failure: str,
) -> None:
    call, ticket = _claimed(world)
    save = default_storage.save
    read = default_storage.open

    def broken_save(
        name: str, content: File[bytes], max_length: int | None = None
    ) -> str:
        if name.startswith("provider-recovery/ciencia/") and failure == "write":
            message = "synthetic recovery write failure"
            raise OSError(message)
        return save(name, content, max_length=max_length)

    def broken_read(name: str, mode: str = "rb") -> File[bytes] | io.BytesIO:
        if name.startswith("provider-recovery/ciencia/") and failure == "readback":
            return io.BytesIO(b"{}")
        return read(name, mode)

    def unrecorded(**_: object) -> object:
        message = "synthetic record write failure"  # storage, before the record
        raise DatabaseError(message)

    with monkeypatch.context() as broken:
        broken.setattr(default_storage, "save", broken_save)
        broken.setattr(default_storage, "open", broken_read)
        if failure == "record":
            broken.setattr(CienciaRecord.objects, "get_or_create", unrecorded)
            _no_permit(world, ticket, DatabaseError)
        else:
            _no_permit(world, ticket)
    # Gate review :4163: the failed check left the call started; the next claim
    # quarantines it. Its exact GET reconciles it, or, with no record, nothing is
    # read and it stays uncertain; never a POST (22-10b).
    monkeypatch.setattr(timezone, "now", lambda: START + timedelta(hours=1))
    assert claim(world.tenant_id, call.pk) is None
    recorded = failure != "record"
    with FakeFocus((provider_state(),)) as fake:
        settings.FOCUS_FAKE_ORIGIN = fake.origin
        assert world.reconcile(call) is recorded
    assert [request.method for request in fake.requests] == ["GET"] * recorded
    state = CallState.RECONCILED if recorded else CallState.UNCERTAIN
    assert [(row.state, row.attempts) for row in world.calls()] == [(state, 1)]
    assert len(world.calls(operation="FC-CIE-R")) == recorded


@pytest.mark.parametrize("failure", ["write", "readback", "record"])
def test_the_worker_quarantines_a_failed_start_and_never_posts(
    world: CienciaWorld,
    settings: SettingsWrapper,
    monkeypatch: pytest.MonkeyPatch,
    failure: str,
) -> None:
    """The worker's half of :4163 and :5644 (22-11a; ref REC :389-:422).

    The worker's start fails its own check and nothing is sent. Its next pass
    quarantines the lapsed start with an uncertainty issue; only the record's exact
    GET reconciles it, and with no record nothing is ever read.
    """
    api = worker()
    proposal = world.queued()
    save = default_storage.save
    read = default_storage.open

    def broken_save(
        name: str, content: File[bytes], max_length: int | None = None
    ) -> str:
        if name.startswith("provider-recovery/ciencia/") and failure == "write":
            message = "synthetic recovery write failure"
            raise OSError(message)
        return save(name, content, max_length=max_length)

    def broken_read(name: str, mode: str = "rb") -> File[bytes] | io.BytesIO:
        if name.startswith("provider-recovery/ciencia/") and failure == "readback":
            return io.BytesIO(b"{}")
        return read(name, mode)

    def unrecorded(**_: object) -> object:
        message = "synthetic record write failure"
        raise DatabaseError(message)

    recorded = failure != "record"
    with FakeFocus((provider_state(),)) as fake:
        settings.FOCUS_FAKE_ORIGIN = fake.origin
        with monkeypatch.context() as broken:
            broken.setattr(default_storage, "save", broken_save)
            broken.setattr(default_storage, "open", broken_read)
            if not recorded:
                broken.setattr(CienciaRecord.objects, "get_or_create", unrecorded)
            refused = outcome(lambda: api.process_batch(world.tenant_id, proposal.pk))
        monkeypatch.setattr(timezone, "now", lambda: START + timedelta(hours=1))
        for _ in range(2):  # the lapsed start is quarantined once, never sent
            assert (
                outcome(lambda: api.process_batch(world.tenant_id, proposal.pk)) is None
            )
        (call,) = world.calls()
        with tenant_context(world.tenant_id):
            issues = list(
                IntegrationIssue.objects.filter(
                    reason=IssueReason.CHAMADA_PROVEDOR_INCERTA, service="FC-CIE"
                ).values_list("evidence_refs", flat=True)
            )
        assert (call.state, issues) == (CallState.UNCERTAIN, [[str(call.pk)]])
        assert world.reconcile(call) is recorded
    assert isinstance(refused, JournalError if recorded else DatabaseError), refused
    assert [request.method for request in fake.requests] == ["GET"] * recorded
    state = CallState.RECONCILED if recorded else CallState.UNCERTAIN
    assert [(row.state, row.attempts) for row in world.calls()] == [(state, 1)]
    assert len(world.calls(operation="FC-CIE-R")) == recorded


def test_recovery_call_remains_unique_within_its_client(
    world: CienciaWorld, settings: SettingsWrapper
) -> None:
    """One record per registration call (ref REC :317-:335), reached by the worker."""
    api = worker()
    proposal = world.queued()
    with FakeFocus((accepted(), provider_state())) as fake:
        settings.FOCUS_FAKE_ORIGIN = fake.origin
        assert outcome(lambda: api.process_batch(world.tenant_id, proposal.pk)) is None
    with tenant_context(world.tenant_id):
        record = CienciaRecord.objects.get(call_id=world.calls()[0].pk)
        record.pk = uuid4()
        record.document_key = key(2)
        with (
            pytest.raises(IntegrityError, match="cienciarecord_call_uniq"),
            transaction.atomic(),
        ):
            record.save(force_insert=True)
        assert CienciaRecord.objects.count() == 1


@pytest.mark.parametrize("unbound", ["request_digest", "business_effect_key"])
def test_a_call_that_does_not_bind_its_key_gets_no_permit(
    world: CienciaWorld, unbound: str
) -> None:
    other = (
        request_digest(registration_request(key(2)))
        if unbound == "request_digest"
        else digest("ciencia-effect-of-another-key")
    )
    _call, ticket = _claimed(world, **{unbound: other})
    _no_permit(world, ticket)


def test_a_write_start_is_still_checked_as_a_write(world: CienciaWorld) -> None:
    _call, ticket = _claimed(world)
    started = outcome(lambda: begin_io(ticket))
    assert not isinstance(started, Exception), started


def test_the_read_recovery_is_verified_before_its_permit_is_issued(
    world: CienciaWorld, settings: SettingsWrapper, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.queued()
    (call,) = world.calls()
    world.uncertain(call, monkeypatch)
    issue = call_dispatch.issue_dispatch
    witnessed: list[tuple[JournalRecord, object]] = []

    def require_recovery(dispatch: Dispatch) -> None:
        receipt = dispatch.receipt
        path = (
            f"provider-recovery/ciencia/{world.tenant_id}/"
            f"{receipt.call_id}-{receipt.attempt_id}.json"
        )
        with default_storage.open(path, "rb") as stored:
            witnessed.append((receipt, json.loads(stored.read())))
        issue(dispatch)

    monkeypatch.setattr(call_dispatch, "issue_dispatch", require_recovery)
    with FakeFocus((provider_state(),)) as fake:
        settings.FOCUS_FAKE_ORIGIN = fake.origin
        assert world.reconcile(call) is True
    (read,) = world.calls(operation="FC-CIE-R")
    cycle = world.capture.setup.cycle
    with tenant_context(world.tenant_id):
        record = CienciaRecord.objects.get(call_id=call.pk)
        owner = Engagement.objects.get(pk=cycle.engagement_id).responsible_id
    ((receipt, stored),) = witnessed
    assert stored == {
        "schema_version": 1,
        "tenant_id": str(world.tenant_id),
        "client_id": str(call.client_id),
        "environment": "fake",
        "chave": key(1),
        "issued_on": "2026-09-15",
        "authorized_on": None,
        "date_basis": "issue_date",
        "annex_ii": False,
        "owner_ref": str(owner),
        "engagement_ref": str(cycle.engagement_id),
        "proposal_ref": str(call.proposal_id),
        "cycle_ref": str(cycle.pk),
        "fiscal_revision_ref": str(call.fiscal_revision_id),
        "registration_call_id": str(call.pk),
        "record_id": str(record.pk),
        "read_sequence": 1,
        "call_id": str(read.pk),
        "attempt_id": str(receipt.attempt_id),
        "link_id": str(call.link_id),
        "operation": "FC-CIE-R",
        "request_key": digest(str(call.pk), "readback", "1"),
        "request_digest": read.request_digest,
        "business_effect_key": digest(call.business_effect_key, "readback", "1"),
    }


def test_a_start_whose_call_left_focus_gets_no_permit(world: CienciaWorld) -> None:
    """KD-4 closes: `before_io` decodes what it stores again (gate review :3746)."""
    call, ticket = _claimed(world)
    with tenant_context(world.tenant_id):
        ProviderCall.objects.filter(pk=call.pk).update(provider="serpro")
    _no_permit(world, ticket)


# 22-10c: a paused replay rebuilds each key from stored evidence only, through the real
# command and never by calling `recover` (answer 3, gate review :5132).

INCOMPLETE = "Provider reconciliation incomplete; keep PROVIDERS_PAUSED."
OTHER = "00000000-0000-4000-8000-000000000001"


def _replay() -> object:
    """One paused replay: None once complete, or what it raised."""
    with override_settings(PROVIDERS_PAUSED=True):
        return outcome(
            lambda: call_command(
                "reconcile_provider_operations",
                restore_ref=str(uuid4()),
                stdout=io.StringIO(),
            )
        )


def _record(world: CienciaWorld) -> CienciaRecord:
    with tenant_context(world.tenant_id):
        record = CienciaRecord.objects.filter(document_key=key(1)).first()
    assert record is not None, "no record for the key"
    return record


def _reserve_at_recovery(
    world: CienciaWorld, call: ProviderCall, monkeypatch: pytest.MonkeyPatch
) -> list[CallState]:
    """Observe protocol settlement when the command enters the domain callback."""
    seen: list[CallState] = []
    recover = ciencia_recovery.recover

    def observe(records: list[JournalRecord]) -> None:
        with tenant_context(world.tenant_id):
            row = ProviderCall.objects.get(pk=call.pk)
            reservation = ProviderReservation.objects.get(
                call=row, attempt_number=row.attempts
            )
            assert (reservation.state, reservation.microbrl) == ("released", 0)
            seen.append(CallState(row.state))
        recover(records)

    for name in ("FC-CIE", "FC-CIE-R"):
        operation = call_contracts.operation_for(name)
        monkeypatch.setitem(
            call_contracts._OPERATIONS, name, replace(operation, recover=observe)
        )
    return seen


def _completed_replay() -> None:
    stdout = io.StringIO()
    with override_settings(PROVIDERS_PAUSED=True):
        result = outcome(
            lambda: call_command(
                "reconcile_provider_operations", restore_ref=str(uuid4()), stdout=stdout
            )
        )
    assert result is None, result
    assert stdout.getvalue().strip().endswith("; providers remain paused")


def _confirmed_state(world: CienciaWorld) -> tuple[object, ...]:
    record = _record(world)
    with tenant_context(world.tenant_id):
        duties = tuple(
            CycleException.objects.filter(reason_code=FOLLOW_UP).values_list(
                "owner_id", "due_on"
            )
        )
    return (
        world.calls()[0].state,
        record.read_call_id,
        record.read_sequence,
        record.confirmed_at,
        record.verified_at,
        record.authorized_on,
        duties,
    )


@pytest.mark.parametrize("restored", [False, True], ids=["current", "restored"])
@pytest.mark.parametrize("newest", ["confirmed", "reset"])
def test_replay_uses_only_the_latest_read_of_each_record(
    world: CienciaWorld,
    settings: SettingsWrapper,
    monkeypatch: pytest.MonkeyPatch,
    restored: bool,
    newest: str,
) -> None:
    """The superseded GET journaled success, but crashed before finalization."""
    latest = (
        provider_state(authorized_at="2026-09-17T08:00:00-03:00")
        if newest == "confirmed"
        else Reply(reset=True)
    )

    def crash(*_: object) -> bool:
        message = "crashed after storing the successful GET"
        raise RuntimeError(message)

    first = provider_state(authorized_at="2026-09-16T08:00:00-03:00")
    with (
        snapshot() if restored else nullcontext() as restore,
        FakeFocus((Reply(reset=True), first, latest)) as fake,
    ):
        settings.FOCUS_FAKE_ORIGIN = fake.origin
        proposal = world.queued()
        worker().process_batch(world.tenant_id, proposal.pk)
        (call,) = world.calls()
        assert call.state == CallState.UNCERTAIN
        with monkeypatch.context() as seam:
            seam.setattr(call_protocol, "finalize", crash)
            assert isinstance(world.reconcile(call), RuntimeError)
        monkeypatch.setattr(timezone, "now", lambda: START + timedelta(hours=2))
        assert world.reconcile(call) is False  # quarantine the expired read
        assert world.reconcile(call) is (newest == "confirmed")
        older, newer = world.calls(operation="FC-CIE-R")
        assert older.state == CallState.UNCERTAIN
        assert any(
            row.call_id == older.pk
            and row.result is not None
            and row.result.state == CallState.SUCCESS
            for row in provider_journal.read(world.tenant_id)
        )
        live = _confirmed_state(world)
        assert live[:3] == (world.calls()[0].state, newer.pk, 2)
        if newest == "reset":
            assert live == (CallState.UNCERTAIN, newer.pk, 2, None, None, None, ())
        else:
            assert live[0] == CallState.RECONCILED
            assert live[3:6] == (
                newer.finalized_at,
                newer.finalized_at,
                date(2026, 9, 17),
            )
            assert live[-1] == ((world.graph.actor.pk, date(2026, 12, 16)),)
        if restore is not None:
            restore()
        seen = _reserve_at_recovery(world, call, monkeypatch)
        for _ in range(2):
            _completed_replay()
            assert _confirmed_state(world) == live
        assert seen == [
            CallState.RECONCILED
            if newest == "confirmed" and not restored
            else CallState.UNCERTAIN,
            CallState.RECONCILED if newest == "confirmed" else CallState.UNCERTAIN,
        ]
        if restore is not None and newest == "reset":
            # Moving receipt times does not make an older ordinal the current read.
            _rejournal(older, days=1)
            restore()
            _completed_replay()
            assert _confirmed_state(world) == live
        assert [request.method for request in fake.requests] == ["POST", "GET", "GET"]


def test_different_records_keep_their_own_read_ordinals_after_restore(
    world: CienciaWorld, settings: SettingsWrapper
) -> None:
    world.documents += (world.ingest_summary(2),)
    reset = Reply(reset=True)
    replies = (reset, reset, reset, provider_state(1), provider_state(2))
    with snapshot() as restore, FakeFocus(replies) as fake:
        settings.FOCUS_FAKE_ORIGIN = fake.origin
        proposal = world.queued()
        worker().process_batch(world.tenant_id, proposal.pk)
        with tenant_context(world.tenant_id):
            writes = {
                record.document_key: record.call
                for record in CienciaRecord.objects.select_related("call")
            }
        assert world.reconcile(writes[key(1)]) is False
        assert world.reconcile(writes[key(1)]) is True
        assert world.reconcile(writes[key(2)]) is True
        restore()
        _completed_replay()
        with tenant_context(world.tenant_id):
            records = dict(
                CienciaRecord.objects.filter(
                    call__state=CallState.RECONCILED, verified_at__isnull=False
                ).values_list("document_key", "read_sequence")
            )
            assert records == {key(1): 2, key(2): 1}
        assert [request.method for request in fake.requests] == [
            "POST",
            "POST",
            "GET",
            "GET",
            "GET",
        ]


def _objects(call: ProviderCall) -> list[str]:
    """Each attempt's recovery object, oldest first."""
    starts = [
        row
        for row in provider_journal.read(call.tenant_id)
        if row.call_id == call.pk and row.result is None
    ]
    return [
        f"provider-recovery/ciencia/{row.tenant_id}/{row.call_id}-{row.attempt_id}.json"
        for row in sorted(starts, key=lambda row: row.attempt_number)
    ]


def _rejournal(call: ProviderCall, *, days: int = 0, revision: str = "v1") -> None:
    """Rewrite a call's receipts: a stored edit whose paths stay valid."""
    for row in provider_journal.read(call.tenant_id):
        if row.call_id == call.pk:
            moved = replace(
                row,
                occurred_at=row.occurred_at + timedelta(days=days),
                operation_revision=revision,
            )
            default_storage.delete(row.path)
            default_storage.save(moved.path, ContentFile(moved.encode()))


def _read_unconfirmed(
    world: CienciaWorld, settings: SettingsWrapper, monkeypatch: pytest.MonkeyPatch
) -> tuple[ProviderCall, ProviderCall]:
    """An uncertain write whose attributable GET was never confirmed (22-10b's c13).

    Before it, one read crashed before its result (start only), one was reset, and
    a 503 was retried by the same read: two attempts, their ids in claim order.
    """
    owners = count(1)
    monkeypatch.setattr(call_reservation, "uuid4", lambda: UUID(int=next(owners)))
    world.queued()
    (call,) = world.calls()
    world.uncertain(call, monkeypatch)
    perform = call_protocol.perform

    def crash(*_: object) -> None:
        raise JournalError

    def perform_then_lose(ticket: Claim, adapter: CienciaAdapter) -> CallResult:
        result = perform(ticket, adapter)
        adapter.guard.connection.close()
        return result

    replies = (provider_state(), Reply(reset=True), Reply(status=503), provider_state())
    with FakeFocus(replies) as fake:
        settings.FOCUS_FAKE_ORIGIN = fake.origin
        with monkeypatch.context() as crashed:
            crashed.setattr(call_protocol, "record_result", crash)
            world.reconcile(call)
        monkeypatch.setattr(timezone, "now", lambda: START + timedelta(hours=2))
        for _ in range(3):  # the lapsed read quarantined, then a reset, then a 503
            world.reconcile(call)
        monkeypatch.setattr(timezone, "now", lambda: START + timedelta(hours=3))
        with monkeypatch.context() as lost:
            lost.setattr(call_protocol, "perform", perform_then_lose)
            world.reconcile(call)
    reads = world.calls(operation="FC-CIE-R")
    assert [(read.state, read.attempts) for read in reads] == [
        (CallState.UNCERTAIN, 1),
        (CallState.UNCERTAIN, 1),
        (CallState.SUCCESS, 2),
    ]
    assert (world.calls()[0].state, _record(world).verified_at) == (
        CallState.UNCERTAIN,
        None,
    )
    return call, reads[-1]


@pytest.mark.parametrize("pointer", ["kept", "lost"])
def test_a_paused_replay_confirms_a_read_from_its_stored_evidence_only(
    world: CienciaWorld,
    settings: SettingsWrapper,
    monkeypatch: pytest.MonkeyPatch,
    pointer: str,
) -> None:
    """Twice, with no request: the stored page alone dates and confirms the key."""
    call, read = _read_unconfirmed(world, settings, monkeypatch)
    if pointer == "lost":  # a stored edit: the record kept its ordinal, not its read
        with tenant_context(world.tenant_id):
            CienciaRecord.objects.update(read_call=None)
    with FakeFocus(()) as fake:
        settings.FOCUS_FAKE_ORIGIN = fake.origin
        assert (_replay(), _replay()) == (None, None)
    assert fake.requests == []
    record, at = _record(world), START + timedelta(hours=3)  # the read's own receipt
    with tenant_context(world.tenant_id):
        settled = ProviderCallAttempt.objects.filter(
            call=call, observation="reconciliation"
        ).count()
        duties = CycleException.objects.filter(reason_code=FOLLOW_UP).count()
    assert (world.calls()[0].state, settled, duties) == (CallState.RECONCILED, 1, 1)
    assert (record.recovered, record.read_call_id, record.read_sequence) == (
        True,
        read.pk,
        3,
    )
    assert (record.confirmed_at, record.verified_at, record.authorized_on) == (
        at,
        at,
        date(2026, 9, 16),
    )


PAGE = provider_state(authorized_at="2026-09-17T08:00:00-03:00").body
CORRUPTIONS: dict[str, tuple[str, object]] = {
    "object-gone": ("write", None),
    "not-json": ("write", b"{"),
    "extra-field": ("write", {"extra": 1}),
    "schema-type": ("write", {"schema_version": True}),
    **{
        name: ("write", {name: value})
        for name, value in (
            ("schema_version", 2),
            ("tenant_id", OTHER),
            ("client_id", OTHER),
            ("environment", "homologacao"),
            ("call_id", OTHER),
            ("attempt_id", OTHER),
            ("link_id", OTHER),
            ("operation", "FC-CIE-R"),
            ("request_key", "0" * 64),
            ("request_digest", "0" * 64),
            ("business_effect_key", "0" * 64),
        )
    },
    **{
        name: ("write", {name: str.upper})
        for name in (
            "owner_ref",
            "engagement_ref",
            "proposal_ref",
            "cycle_ref",
            "fiscal_revision_ref",
            "record_id",
        )
    },
    "ref-type": ("write", {"owner_ref": 7}),
    "annex-type": ("write", {"annex_ii": 0}),
    "ordinal-type": ("write", {"read_sequence": False}),
    "ordinal-negative": ("write", {"read_sequence": -1}),
    "issued-on": ("write", {"issued_on": "2026-02-30"}),
    "issued-on-type": ("write", {"issued_on": 7}),
    "authorized-on": (
        "write",
        {"authorized_on": "16/09/2026", "date_basis": "authorization_date"},
    ),
    "date-basis": ("write", {"date_basis": "authorization_date"}),
    "read-ordinal": ("read", {"read_sequence": 2}),
    "retried-attempt": ("retried", {"extra": 1}),
    "revision": ("revision", "v2"),
    "page-gone": ("page", None),
    "page-altered": ("page", PAGE),
    "page-over-limit": ("limit", None),
    "recipient-moved": ("client", "99888777000166"),
    **{
        f"record-{name}": ("record", {name: value})
        for name, value in (
            ("id", OTHER),
            ("proposal_ref", OTHER),
            ("cycle_ref", OTHER),
            ("fiscal_revision_ref", OTHER),
            ("engagement_ref", OTHER),
            ("issued_on", date(2026, 9, 14)),
            ("annex_ii", True),
        )
    },
    "record-call": ("record-call", None),
}


def _corrupt(
    world: CienciaWorld,
    call: ProviderCall,
    read: ProviderCall,
    corruption: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target, change = CORRUPTIONS[corruption]
    page_path = response_key(read, page=True)
    with tenant_context(world.tenant_id):
        if target == "record":
            assert isinstance(change, dict)
            CienciaRecord.objects.update(**change)
        elif target == "record-call":  # the record names another of its calls
            CienciaRecord.objects.update(call=read)
        elif target == "client":
            ClientCompany.objects.filter(pk=call.client_id).update(cnpj=change)
        elif target == "revision":
            ProviderCall.objects.filter(pk=read.pk).update(operation_revision=change)
    if target == "revision":
        _rejournal(read, revision="v2")
    if target == "limit":
        with default_storage.open(page_path, "rb") as stored:
            size = len(stored.read())
        monkeypatch.setattr(ciencia_recovery, "XML_LIMIT", size - 1, raising=False)
    paths = {"write": (call, 0), "read": (read, -1), "retried": (read, 0)}
    if target not in {*paths, "page"}:
        return
    path = (
        page_path if target == "page" else _objects(paths[target][0])[paths[target][1]]
    )
    with default_storage.open(path, "rb") as stored:
        raw = stored.read()
    default_storage.delete(path)
    if isinstance(change, dict):
        data = json.loads(raw)
        edits = {k: v(data[k]) if callable(v) else v for k, v in change.items()}
        change = json.dumps({**data, **edits}).encode()
    if isinstance(change, bytes):
        default_storage.save(path, ContentFile(change))


def test_missing_recovery_refuses_replay_without_sending(
    world: CienciaWorld, settings: SettingsWrapper
) -> None:
    world.registered({1: 16})
    (call,) = world.calls()
    (read,) = world.calls(operation="FC-CIE-R")
    record = _record(world)
    assert (call.state, read.state) == (CallState.SUCCESS, CallState.SUCCESS)
    assert record.read_call_id == read.pk
    assert record.verified_at == read.finalized_at is not None
    (path,) = _objects(call)
    assert default_storage.exists(path)
    with tenant_context(world.tenant_id):
        barrier = ProviderEffectBarrier.objects.get(call=call)
    default_storage.delete(path)
    with FakeFocus(()) as fake, override_settings(PROVIDERS_PAUSED=True):
        settings.FOCUS_FAKE_ORIGIN = fake.origin
        refused = _replay()
        assert (type(refused), str(refused)) == (CommandError, INCOMPLETE)
        assert tasks.dispatch_ciencia() == 0
    assert fake.requests == []
    with tenant_context(world.tenant_id):
        assert ProviderEffectBarrier.objects.get(call=call).pk == barrier.pk


@pytest.mark.parametrize("corruption", list(CORRUPTIONS))
def test_a_replay_refuses_evidence_no_longer_exact_and_confirms_nothing(
    world: CienciaWorld,
    settings: SettingsWrapper,
    monkeypatch: pytest.MonkeyPatch,
    corruption: str,
) -> None:
    """Each stored corruption keeps providers paused and the write unconfirmed."""
    call, read = _read_unconfirmed(world, settings, monkeypatch)
    _corrupt(world, call, read, corruption, monkeypatch)
    with FakeFocus(()) as fake:
        settings.FOCUS_FAKE_ORIGIN = fake.origin
        refused = _replay()
    assert (type(refused), str(refused)) == (CommandError, INCOMPLETE)
    assert fake.requests == []
    record = _record(world)
    assert (world.calls()[0].state, record.verified_at, record.authorized_on) == (
        CallState.UNCERTAIN,
        None,
        None,
    )


OWNERS = (
    "named-seated",
    "inactive-seat",
    "inactive-user",
    "absent-seat",
    "seat-elsewhere",
    "no-owner",
)


def _revoke(world: CienciaWorld, owner: str) -> None:
    """The client's owner moves to the actor; the named one may lose its seat."""
    graph = world.graph
    with tenant_context(world.tenant_id):
        current = None if owner == "no-owner" else graph.actor
        Engagement.objects.update(responsible=current)
        seats = Membership.objects.filter(
            tenant_id=world.tenant_id, client__isnull=True
        )
        named = seats.filter(user=graph.staff)
        if owner in {"inactive-seat", "seat-elsewhere"}:
            assert named.update(is_active=False) == 1
        elif owner == "absent-seat":
            assert named.delete()[0] == 1
        elif owner == "no-owner":  # and no firm fallback either
            seats.update(is_active=False)
    if owner == "inactive-user":
        graph.staff.is_active = False
        graph.staff.save(update_fields=["is_active"])
    elif owner == "seat-elsewhere":  # an active seat, but in another firm
        other = Tenant.objects.create(name="Escritorio Beta", slug="beta")
        Membership.objects.create(
            user=graph.staff, tenant=other, role=TenantRole.STAFF_ACCOUNTANT
        )


def _barrier_identity(world: CienciaWorld, call: ProviderCall) -> str:
    with tenant_context(world.tenant_id):
        return ProviderEffectBarrier.objects.get(call=call).first_start_receipt


SUCCESSOR_OWNERS = ("inactive-seat", "inactive-user", "absent-seat")


@pytest.mark.parametrize(
    "owner",
    [*OWNERS, *(f"verified-{owner}" for owner in SUCCESSOR_OWNERS)],
)
def test_a_restored_record_is_recreated_from_its_objects_for_its_current_owner(
    world: CienciaWorld,
    settings: SettingsWrapper,
    monkeypatch: pytest.MonkeyPatch,
    owner: str,
) -> None:
    """A clone before the proposal keeps enrollment, but none of the key's rows."""
    with tenant_context(world.tenant_id):  # the write names the staff as its owner
        Engagement.objects.update(responsible=world.graph.staff)
    verified = owner.startswith("verified-")
    owner = owner.removeprefix("verified-")
    with snapshot() as restore:
        if verified:
            world.registered({1: 16})
            (call,) = world.calls()
            (read,) = world.calls(operation="FC-CIE-R")
            assert call.state == read.state == CallState.SUCCESS
        else:
            call, read = _read_unconfirmed(world, settings, monkeypatch)
        before = _record(world)
        barrier = _barrier_identity(world, call)
        if verified:
            assert before.owner_id == world.graph.staff.pk
            assert before.read_call_id == read.pk
        restore()
    with tenant_context(world.tenant_id):
        assert not CienciaRecord.objects.exists()
        assert not ActionProposal.objects.exists()
    _revoke(world, owner)
    with FakeFocus(()) as fake:
        settings.FOCUS_FAKE_ORIGIN = fake.origin
        result = _replay()
        if verified:
            with override_settings(PROVIDERS_PAUSED=True):
                assert tasks.dispatch_ciencia() == 0
    assert fake.requests == []
    if owner == "no-owner":
        assert (type(result), str(result)) == (CommandError, INCOMPLETE)
        with tenant_context(world.tenant_id):
            assert not CienciaRecord.objects.exists()
        return
    assert result is None, result
    record = _record(world)
    assert _barrier_identity(world, call) == barrier
    if verified:
        assert record.verified_at == read.finalized_at is not None
    expected = world.graph.staff if owner == "named-seated" else world.graph.actor
    kept = (
        *("pk", "call_id", "proposal_ref", "cycle_ref", "fiscal_revision_ref"),
        *("engagement_ref", "issued_on", "annex_ii"),
    )
    assert [getattr(record, name) for name in kept] == [
        getattr(before, name) for name in kept
    ]
    assert (record.owner_id, record.recovered, record.read_call_id) == (
        expected.pk,
        True,
        read.pk,
    )
    assert (record.read_sequence, record.confirmed_at, record.authorized_on) == (
        1 if verified else 3,
        before.confirmed_at if verified else START + timedelta(hours=3),
        date(2026, 9, 16),
    )
    with tenant_context(world.tenant_id):
        duty = CycleException.objects.get(reason_code=FOLLOW_UP)
    assert (duty.owner_id, world.calls()[0].state) == (
        expected.pk,
        CallState.SUCCESS if verified else CallState.RECONCILED,
    )
    assert duty.pk == record.cycle_exception_id


@pytest.mark.parametrize(
    "read", [False, True], ids=["registered", "registered-then-read"]
)
def test_a_registered_write_is_recreated_from_its_own_receipt_first(
    world: CienciaWorld,
    settings: SettingsWrapper,
    monkeypatch: pytest.MonkeyPatch,
    read: bool,
) -> None:
    """Its receipt confirms the key; a later read keeps that, even journaled first."""
    if read:
        with tenant_context(world.tenant_id):
            current = ProviderBudget.objects.get(provider="focus")
            ProviderBudget.objects.create(
                tenant_id=world.tenant_id,
                provider=current.provider,
                window_start=date(2026, 10, 1),
                cap_microbrl=current.cap_microbrl,
                tariff_revision=current.tariff_revision,
            )
    ticks = count(1)  # each reading of the clock a later instant (22-10b's D-5)
    monkeypatch.setattr(
        timezone, "now", lambda: START + timedelta(microseconds=next(ticks))
    )
    prepare = ciencia_recovery._prepare

    def known(receipt: JournalRecord) -> CienciaRecord:
        """The key's verified day and Annex II note, known before its start (P4)."""
        record = prepare(receipt)
        record.authorized_on, record.annex_ii = date(2026, 9, 17), True
        with tenant_context(receipt.tenant_id):
            record.save(update_fields=["authorized_on", "annex_ii"])
        return record

    def stopped(*_: object) -> bool:
        message = "simulated_before_read"
        raise RuntimeError(message)

    api = worker()
    replies = (accepted(), provider_state()) if read else (accepted(),)
    with (
        snapshot() as restore,
        FakeFocus(replies) as fake,
        monkeypatch.context() as seam,
    ):
        world.queued()
        (call,) = world.calls()
        settings.FOCUS_FAKE_ORIGIN = fake.origin
        seam.setattr(ciencia_recovery, "_prepare", known)
        if not read:  # the worker stops after its proof, before its own read-back
            seam.setattr(api, "_reconcile", stopped)
        result = outcome(lambda: api.process_registration(world.tenant_id, call.pk))
        assert (result is None, world.calls()[0].state) == (read, CallState.SUCCESS)
        before = _record(world)
        (receipt,) = [
            row
            for row in provider_journal.read(world.tenant_id)
            if row.call_id == call.pk and row.result is not None
        ]
        if read:  # the later month reverses receipt path order as well as time order
            _rejournal(call, days=31)
            operations = [
                row.operation for row in provider_journal.read(world.tenant_id)
            ]
            assert operations == ["FC-CIE-R", "FC-CIE-R", "FC-CIE", "FC-CIE"]
        restore()
    with tenant_context(world.tenant_id):
        assert not CienciaRecord.objects.exists()
        assert not ActionProposal.objects.exists()
    with FakeFocus(()) as fake:
        settings.FOCUS_FAKE_ORIGIN = fake.origin
        assert _replay() is None
    assert fake.requests == []
    record, reads = _record(world), world.calls(operation="FC-CIE-R")
    assert (record.confirmed_at, record.annex_ii, record.recovered) == (
        receipt.occurred_at + timedelta(days=31 * read),
        True,
        True,
    )
    assert (record.read_call_id, record.read_sequence, record.authorized_on) == (
        reads[0].pk if read else None,
        len(reads),
        date(2026, 9, 16) if read else date(2026, 9, 17),
    )
    with tenant_context(world.tenant_id):
        duties = list(CycleException.objects.filter(reason_code=FOLLOW_UP))
    assert len(duties) == 1
    (duty,) = duties
    assert (record.cycle_exception_id, duty.owner_id) == (duty.pk, before.owner_id)


def _queue_on(world: CienciaWorld, cycle: ServiceCycle) -> ActionProposal:
    graph = world.graph
    with tenant_context(world.tenant_id):
        pending = propose(
            graph.staff,
            cycle.pk,
            ProposalDraft(
                ProposalInput(
                    action_kind=manifestation_kind(),
                    step_key="ciencia",
                    fiscal_document_ids=(world.documents[0].pk,),
                    provider_link_id=world.capture.link.pk,
                ),
                expires_at=timezone.now() + timedelta(hours=72),
            ),
            expected_version=cycle.version,
        )
        approved = approve(graph.actor, pending.pk, expected_version=pending.version)
        execution = execute(
            graph.staff, pending.pk, expected_version=approved.proposal.version
        )
    assert execution.executed
    return execution.proposal


def _check_owned_resolution(
    world: CienciaWorld, cycle: ServiceCycle, proposal: ActionProposal, pre_cycle: bool
) -> dict[str, str]:
    record, owner = _record(world), world.graph.actor.pk
    with tenant_context(world.tenant_id):
        barrier = ProviderEffectBarrier.objects.get(call=record.call)
        problems = CycleException.objects.filter(reason_code=FOLLOW_UP)
        issues = IntegrationIssue.objects.filter(reason=FOLLOW_UP, service="FC-CIE")
        if pre_cycle:
            issue = issues.get()
            assert (record.issue_id, issue.owner_id, issue.evidence_refs) == (
                issue.pk,
                owner,
                [str(record.pk)],
            )
            assert issue.due_on == date(2026, 12, 15)
            assert record.cycle_exception_id is None
            assert not problems.exists()
        else:
            problem = problems.get()
            assert (record.cycle_exception_id, problem.cycle_id, problem.owner_id) == (
                problem.pk,
                cycle.pk,
                owner,
            )
            assert problem.due_on == date(2026, 12, 15)
            assert record.issue_id is None
            assert not issues.exists()
        assert ProviderEffectBarrier.objects.count() == 1
        assert barrier.business_effect_key == record.call.business_effect_key
    evidence = {
        "outcome": "official_event",
        "event": "desconhecimento",
        "registered_on": "2026-09-20",
        "protocol": "synthetic official proof",
    }
    resolved = world.resolve_record(record, evidence, version=record.version)
    assert isinstance(resolved, CienciaRecord), resolved
    assert (resolved.resolution, resolved.resolved_by_id) == (evidence, owner)
    with tenant_context(world.tenant_id):
        if pre_cycle:
            assert issues.get().state == "resolvida"
        else:
            assert problems.get().due_on is None
        assert not ActionProposal.objects.filter(pk=proposal.pk).exists()
    return evidence


def _check_owner_http(world: CienciaWorld, evidence: dict[str, str]) -> None:
    record = _record(world)
    browser = world.capture.setup.firm()
    owner, client_id = world.graph.actor, world.graph.client.pk
    detail = reverse("ciencia-record-detail", args=[record.pk])
    with CaptureQueriesContext(connection) as queries:
        page = browser.get(reverse("client-detail", args=[client_id]))
    assert page.status_code == 200
    assert len(queries) <= 25, queries.captured_queries
    assert f'href="{detail}"'.encode() in page.content
    assert record.document_key.encode() in page.content
    assert str(owner).encode() in page.content
    (shown,) = page.context["recovered_ciencias"]
    assert (shown.pk, shown.owner_id) == (record.pk, owner.pk)
    assert (shown.tenant_id, shown.client_id) == (world.tenant_id, client_id)
    page = browser.get(detail)
    assert page.status_code == 200
    assert key(1).encode() in page.content
    assert b"Registrar" in page.content
    resolve = reverse("ciencia-record-resolution", args=[record.pk])
    form = dict(evidence, expected_version=record.version)
    saved = browser.post(resolve, form)
    assert saved.status_code == 302
    kept = _record(world)
    assert (kept.pk, kept.version) == (record.pk, record.version + 1)
    assert (kept.resolution, kept.resolved_by_id) == (evidence, owner.pk)


def _check_paused_rounds(
    world: CienciaWorld,
    baseline: tuple[CienciaRecord, str],
    known: bool,
    fake: FakeFocus,
    restore: Callable[[], None],
) -> None:
    original, barrier = baseline
    sent = len(fake.requests)
    with override_settings(PROVIDERS_PAUSED=True):
        for replay in range(2):
            if replay:
                restore()
            with tenant_context(world.tenant_id):
                assert not CienciaRecord.objects.exists()
            _completed_replay()
            record = _record(world)
            assert (record.pk, record.owner_id, record.recovered) == (
                original.pk,
                world.graph.actor.pk,
                True,
            )
            (restored,) = world.calls()
            assert (record.call_id, restored.pk) == (original.call_id, original.call_id)
            assert restored.proposal_id is None
            assert restored.fiscal_revision_id is None
            if not known:
                assert restored.state == CallState.UNCERTAIN
                assert (
                    record.confirmed_at,
                    record.verified_at,
                    record.issue_id,
                    record.cycle_exception_id,
                ) == (None, None, None, None)
            with patch.object(tasks, "reconcile_ciencia", side_effect=AssertionError):
                assert tasks.dispatch_ciencia() == 0
            assert _barrier_identity(world, restored) == barrier
            assert len(fake.requests) == sent


@pytest.mark.parametrize("horizon", ["before-proposal", "before-cycle"])
@pytest.mark.parametrize("known", [True, False], ids=["known", "unknown"])
def test_snapshot_recovers_owned_work_without_approval(
    world: CienciaWorld,
    settings: SettingsWrapper,
    monkeypatch: pytest.MonkeyPatch,
    horizon: str,
    known: bool,
) -> None:
    graph = world.graph
    seed = world.capture.setup.cycle
    pre_cycle = horizon == "before-cycle"
    with tenant_context(world.tenant_id):
        # A second historical engagement lets the same client keep an open cycle.
        target = (
            Engagement.objects.create(
                tenant=graph.tenant,
                client=graph.client,
                service_kind=graph.engagement.service_kind,
                starts_on=date(2026, 8, 1),
                ends_on=date(2026, 10, 1),
                responsible=graph.actor,
                provenance=graph.engagement.provenance,
            )
            if pre_cycle
            else graph.engagement
        )

    def before_result(*_: object) -> None:
        raise JournalError

    first = accepted() if known else Reply(reset=True)
    with snapshot() as restore, FakeFocus((first, provider_state())) as fake:
        settings.FOCUS_FAKE_ORIGIN = fake.origin
        with tenant_context(world.tenant_id):
            ref = open_cycle(
                graph.actor,
                target.pk,
                seed.period_start,
                seed.playbook_version_id,
                idempotency_key="ciencia-restore-target",
            )
            cycle = ServiceCycle.objects.get(pk=ref.id)
            assert ref.created is pre_cycle
        proposal = _queue_on(world, cycle)
        with monkeypatch.context() as seam:
            if not known:
                seam.setattr(call_protocol, "record_result", before_result)
            ran = outcome(lambda: worker().process_batch(world.tenant_id, proposal.pk))
        assert ran is None if known else isinstance(ran, JournalError)
        (call,) = world.calls()
        old_record = _record(world)
        barrier = _barrier_identity(world, call)
        restore()
        with tenant_context(world.tenant_id):
            assert not ActionProposal.objects.filter(pk=proposal.pk).exists()
            assert not CienciaRecord.objects.exists()
            assert not ProviderReservation.objects.exists()
            assert ServiceCycle.objects.filter(pk=cycle.pk).exists() is not pre_cycle
            assert ServiceCycle.objects.filter(pk=seed.pk).exists()
        seen = _reserve_at_recovery(world, call, monkeypatch)
        _check_paused_rounds(world, (old_record, barrier), known, fake, restore)
        assert seen == [CallState.SUCCESS if known else CallState.UNCERTAIN] * 2
        if not known:
            assert tasks.dispatch_ciencia() == 1, "A restored key needs its exact GET."
            assert world.calls()[0].state == CallState.RECONCILED
        assert tasks.dispatch_ciencia() == 0
        request = fake.requests[-1]
        assert [row.method for row in fake.requests] == ["POST", "GET"]
        assert request.path == (
            f"/v2/nfes_recebidas/{key(1)}?cnpj={graph.client.cnpj}&completa=1"
        )
        (read,) = world.calls(operation="FC-CIE-R")
        record = _record(world)
        assert (read.link_id, read.client_id, read.environment) == (
            call.link_id,
            call.client_id,
            call.environment,
        )
        assert (
            read.state,
            read.attempts,
            read.proposal_id,
            read.fiscal_revision_id,
        ) == (CallState.SUCCESS, 1, None, None)
        assert (
            record.read_call_id,
            record.authorized_on,
            record.verified_at,
        ) == (read.pk, date(2026, 9, 16), read.finalized_at)
        # Keep the direct service witness without consuming the HTTP version.
        with transaction.atomic():
            evidence = _check_owned_resolution(world, cycle, proposal, pre_cycle)
            transaction.set_rollback(True)
        _check_owner_http(world, evidence)
        assert [row.method for row in fake.requests] == ["POST", "GET"]


def test_a_replay_runs_each_recover_once_after_every_call_is_restored(
    world: CienciaWorld, settings: SettingsWrapper, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One callback per distinct `recover`, with every receipt, once `_restore` ran."""
    _call, _read = _read_unconfirmed(world, settings, monkeypatch)
    with FakeFocus((page([]),)) as fake:  # a capture read journaled without `recover`
        settings.FOCUS_FAKE_ORIGIN = fake.origin
        capture_api().synchronize(world.tenant_id, world.capture.stream().pk)
    recover, version = vars(ciencia_recovery).get("recover"), world.calls()[0].version
    seen: list[tuple[list[str], bool]] = []

    def spy(records: list[JournalRecord]) -> None:
        operations = sorted({row.operation for row in records})
        seen.append((operations, world.calls()[0].version > version))
        assert recover is not None
        recover(records)

    for name, operation in list(call_contracts._OPERATIONS.items()):
        if getattr(operation, "recover", None) is not None:
            spied = replace(operation, recover=spy)
            monkeypatch.setitem(call_contracts._OPERATIONS, name, spied)
    assert _replay() is None
    assert seen == [(["FC-CIE", "FC-CIE-R", "FC-NFE"], True)]
    assert world.calls()[0].state == CallState.RECONCILED
