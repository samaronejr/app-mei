"""Fresh sweep regressions at the persisted selector and the last unsent fence."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import pytest
from django.db import DEFAULT_DB_ALIAS, DatabaseError, connection, connections
from django.utils import timezone

from apps.core.tenancy import tenant_context
from apps.cycles.models import CycleEvent, ExceptionInternal, ProposalState
from apps.delivery.models import AutomationPause
from apps.integrations import call_contracts, call_dispatch, call_protocol, call_state
from apps.integrations.budget_models import ProviderReservation
from apps.integrations.call_contracts import AdmissionDeniedError
from apps.integrations.call_models import CallState, ProviderCall, ProviderEffectBarrier
from apps.integrations.ciencia_models import CienciaRecord
from apps.integrations.focus import ciencia, tasks
from apps.integrations.focus.capture_lock import SharedTokenRateLimiter
from apps.integrations.focus.capture_wire import company_token
from apps.integrations.models import IntegrationIssue, IssueReason
from apps.tenants.models import Tenant
from tests.cycles.test_fiscal_manifestation_action import _supersede_authority
from tests.fakes.focus import FakeFocus
from tests.fakes.provider import Reply
from tests.integrations import test_ciencia_tasks
from tests.integrations.capture_fixtures import key
from tests.integrations.ciencia_fixtures import (
    FOLLOW_UP,
    accepted,
    provider_state,
    request_of,
)
from tests.obligations.fiscal_fixtures import summary

if TYPE_CHECKING:
    from uuid import UUID

    from pytest_django.fixtures import SettingsWrapper

    from apps.integrations.call_contracts import Claim, Operation
    from apps.integrations.call_dispatch import Dispatch
    from apps.integrations.transport_types import ProviderRequest
    from tests.integrations.ciencia_fixtures import CienciaWorld

pytestmark = pytest.mark.django_db(transaction=True)
world = test_ciencia_tasks.world
dispatcher = test_ciencia_tasks.dispatcher


def _pause(tenant_id: UUID, *, active: bool) -> None:
    with tenant_context(tenant_id):
        AutomationPause.objects.update_or_create(
            tenant_id=tenant_id, defaults={"paused": active}
        )


def test_duplicate_barrier_call_does_not_abort_sweep_before_later_work(
    world: CienciaWorld, settings: SettingsWrapper
) -> None:
    run = dispatcher()
    first_document, later_document = world.documents
    world.documents = (first_document,)
    first = world.queued()
    with FakeFocus(
        (accepted(), provider_state(), accepted(), provider_state(2))
    ) as fake:
        settings.FOCUS_FAKE_ORIGIN = fake.origin
        ciencia.process_batch(world.tenant_id, first.pk)
        duplicate = world.queued(occurrence=2)
        ciencia.process_batch(world.tenant_id, duplicate.pk)
        duplicate_call = world.calls()[1]
        assert duplicate_call.state == CallState.UNCERTAIN
        with tenant_context(world.tenant_id):
            assert not CienciaRecord.objects.filter(call=duplicate_call).exists()
        world.documents = (later_document,)
        later = world.queued(occurrence=3)
        with patch.object(
            tasks, "reconcile_ciencia", wraps=ciencia.reconcile_ciencia, create=True
        ) as recover:
            visited = run()
        assert (visited, recover.call_args_list) == (1, [])
        assert [row.state for row in world.calls()] == [
            CallState.SUCCESS,
            CallState.UNCERTAIN,
            CallState.SUCCESS,
        ]
        assert world.calls()[-1].proposal_id == later.pk
    assert [request.method for request in fake.requests] == ["POST", "GET"] * 2
    assert all(key(1) in request.path for request in fake.requests[:2])
    assert all(key(2) in request.path for request in fake.requests[2:])
    with tenant_context(world.tenant_id):
        assert CienciaRecord.objects.count() == 2
        assert ProviderEffectBarrier.objects.count() == 2


def test_tenant_pause_after_selection_refuses_then_resumes_the_same_intent(
    world: CienciaWorld, settings: SettingsWrapper, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = dispatcher()
    world.documents = world.documents[:1]
    world.queued()
    (original,) = world.calls()

    def pause_before_worker(tenant_id: UUID, call_id: UUID) -> None:
        _pause(tenant_id, active=True)
        ciencia.process_registration(tenant_id, call_id)

    with FakeFocus((accepted(), provider_state())) as fake:
        settings.FOCUS_FAKE_ORIGIN = fake.origin
        with monkeypatch.context() as selection:
            selection.setattr(tasks, "process_registration", pause_before_worker)
            assert run() == 1  # visits, even if no request is admitted
        assert fake.requests == []
        assert [(row.pk, row.state, row.attempts) for row in world.calls()] == [
            (original.pk, CallState.QUEUED, 0)
        ]
        assert world.provider_rows() == (1, 0, 0)
        _pause(world.tenant_id, active=False)
        assert run() == 1
    (final,) = world.calls()
    assert (final.pk, final.state, final.attempts) == (
        original.pk,
        CallState.SUCCESS,
        1,
    )
    assert [request.method for request in fake.requests] == ["POST", "GET"]


def _unsent(
    world: CienciaWorld, original: ProviderCall
) -> tuple[ProviderCall, ProviderReservation]:
    (call,) = world.calls()
    assert (call.pk, call.attempts, call.dispatch_started_at) == (original.pk, 0, None)
    with tenant_context(world.tenant_id):
        assert not ProviderEffectBarrier.objects.exists()
        return call, ProviderReservation.objects.get(call=call)


@pytest.mark.parametrize("pause", ["automation", "PROVIDERS_PAUSED", "FOCUS_PAUSED"])
def test_pause_at_dispatch_start_preserves_the_unsent_reservation_for_sweep_retry(
    world: CienciaWorld,
    settings: SettingsWrapper,
    monkeypatch: pytest.MonkeyPatch,
    pause: str,
) -> None:
    run = dispatcher()
    world.documents = world.documents[:1]
    world.queued()
    (original,) = world.calls()
    begin = call_protocol.begin_io
    reservation_ids: list[UUID] = []
    reasons: list[str] = []

    def paused(active: bool) -> None:
        if pause == "automation":
            _pause(world.tenant_id, active=active)
        else:
            setattr(settings, pause, active)

    def pause_before_start(ticket: Claim) -> Dispatch:
        with tenant_context(world.tenant_id):
            reservation_ids.append(ProviderReservation.objects.get(call=original).pk)
        paused(active=True)
        try:
            return begin(ticket)
        except AdmissionDeniedError as error:
            reasons.append(str(error))
            raise

    with FakeFocus((accepted(), provider_state())) as fake:
        settings.FOCUS_FAKE_ORIGIN = fake.origin
        with monkeypatch.context() as dispatch:
            dispatch.setattr(call_protocol, "begin_io", pause_before_start)
            assert run() == 1
        assert fake.requests == []
        unsent, reservation = _unsent(world, original)
        assert (reasons, unsent.state, reservation.state) == (
            [CallState.PAUSED],
            CallState.RESERVED,
            "reserved",
        )
        assert reservation_ids == [reservation.pk]
        paused(active=False)
        assert run() == 1
    (final,) = world.calls()
    assert (final.pk, final.state, final.attempts) == (
        original.pk,
        CallState.SUCCESS,
        1,
    )
    with tenant_context(world.tenant_id):
        assert ProviderReservation.objects.get(call=final).pk == reservation.pk
        barrier = ProviderEffectBarrier.objects.get(call=final)
        assert barrier.business_effect_key == original.business_effect_key
    assert [request.method for request in fake.requests] == ["POST", "GET"]


@pytest.mark.parametrize("refusal", ["authority", "budget"])
def test_non_pause_refusals_at_start_still_release_the_swept_reservation(
    world: CienciaWorld,
    settings: SettingsWrapper,
    monkeypatch: pytest.MonkeyPatch,
    refusal: str,
) -> None:
    run = dispatcher()
    world.documents = world.documents[:1]
    world.queued()
    (original,) = world.calls()
    begin = call_protocol.begin_io
    installed = call_contracts.operation_for("FC-CIE")
    locked = installed.decision_lock
    assert locked is not None

    def revoke(call: ProviderCall) -> bool:
        executable = locked(call)
        _supersede_authority(world, "revogada", evidence=True)
        return executable

    def refuse_after_claim(ticket: Claim) -> Dispatch:
        with monkeypatch.context() as decision:
            if refusal == "authority":  # revoke after this start's R1 lock
                decision.setitem(
                    call_contracts._OPERATIONS,
                    "FC-CIE",
                    replace(installed, decision_lock=revoke),
                )
            else:  # the actual held reservation disappeared after the claim
                with tenant_context(world.tenant_id):
                    ProviderReservation.objects.filter(call=original).update(
                        state="released"
                    )
            return begin(ticket)

    with FakeFocus(()) as fake:
        settings.FOCUS_FAKE_ORIGIN = fake.origin
        monkeypatch.setattr(call_protocol, "begin_io", refuse_after_claim)
        assert run() == 1
    assert fake.requests == []
    unsent, reservation = _unsent(world, original)
    assert reservation.state == "released"
    with tenant_context(world.tenant_id):
        quota = list(
            IntegrationIssue.objects.filter(
                service="FC-CIE", reason="cota_provedor_esgotada"
            ).values_list("evidence_refs", flat=True)
        )
    assert (unsent.state, unsent.provider_code, quota) == (
        (CallState.AUTHORITY, "", [])
        if refusal == "authority"
        else (CallState.QUOTA, "reserva_ausente", [[str(original.pk)]])
    )


def test_foreign_pause_committed_in_another_session_cannot_hold_the_swept_write(
    world: CienciaWorld, settings: SettingsWrapper, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = dispatcher()
    world.documents = world.documents[:1]
    world.queued()
    foreign = Tenant.objects.create(name="Foreign pause", slug="foreign-sweep-pause")
    _pause(foreign.pk, active=False)
    begin = call_protocol.begin_io
    (write,) = world.calls()
    checked: list[bool] = []

    def pause_foreign(ticket: Claim) -> Dispatch:
        if ticket.call_id == write.pk:
            peer = connections.create_connection(DEFAULT_DB_ALIAS)
            try:
                peer.set_autocommit(False)
                with peer.cursor() as cursor:
                    cursor.execute("SET LOCAL ROLE app_runtime")
                    cursor.execute(
                        "SELECT set_config('app.tenant_id', %s, true)",
                        [str(foreign.pk)],
                    )
                    cursor.execute("SELECT pg_backend_pid(), current_user")
                    actor = cursor.fetchone()
                    assert actor is not None
                    assert actor[1] == "app_runtime"
                    cursor.execute("UPDATE delivery_automationpause SET paused = TRUE")
                    assert cursor.rowcount == 1
                peer.commit()
            finally:
                peer.close()
            with tenant_context(foreign.pk):
                assert AutomationPause.objects.get().paused
            # Raw SQL bypasses the ORM's tenant filter, not the forced database policy.
            with tenant_context(world.tenant_id), connection.cursor() as cursor:
                cursor.execute("SELECT pg_backend_pid()")
                assert cursor.fetchone() != (actor[0],)
                cursor.execute(
                    "SELECT count(*) FROM delivery_automationpause WHERE paused"
                )
                assert cursor.fetchone() == (0,)
                cursor.execute(
                    "SELECT relrowsecurity, relforcerowsecurity FROM pg_class "
                    "WHERE oid = 'delivery_automationpause'::regclass"
                )
                assert cursor.fetchone() == (True, True)
            checked.append(True)
        return begin(ticket)

    monkeypatch.setattr(call_protocol, "begin_io", pause_foreign)
    with FakeFocus((accepted(), provider_state())) as fake:
        settings.FOCUS_FAKE_ORIGIN = fake.origin
        assert run() == 1
    assert checked == [True]
    assert [request.method for request in fake.requests] == ["POST", "GET"]
    assert [(row.pk, row.state) for row in world.calls()] == [
        (write.pk, CallState.SUCCESS)
    ]


@pytest.mark.parametrize("at_later_cutoff", [False, True])
def test_each_swept_key_uses_its_own_approved_legal_cutoff(
    world: CienciaWorld,
    settings: SettingsWrapper,
    monkeypatch: pytest.MonkeyPatch,
    at_later_cutoff: bool,
) -> None:
    run = dispatcher()
    later_document = world.capture.ingest(
        version=102,
        summary={**summary(), "chNFe": key(2), "dhEmi": "2026-09-16T12:30:00-03:00"},
    )
    world.documents = (world.documents[0], later_document)
    monkeypatch.setattr(timezone, "now", lambda: datetime(2026, 9, 24, 12, tzinfo=UTC))
    proposal = world.queued()
    first_cutoff = datetime(2026, 9, 26, 3, tzinfo=UTC)
    later_cutoff = first_cutoff + timedelta(days=1)
    now = later_cutoff if at_later_cutoff else first_cutoff
    monkeypatch.setattr(timezone, "now", lambda: now)
    replies = (
        () if at_later_cutoff else (accepted(), provider_state(2, authorized_at=None))
    )
    with FakeFocus(replies) as fake:
        settings.FOCUS_FAKE_ORIGIN = fake.origin
        assert run() == 2
    first, later = world.calls()
    assert (first.state, first.attempts) == (CallState.CANCELLED, 0)
    assert (later.state, later.attempts) == (
        (CallState.CANCELLED, 0) if at_later_cutoff else (CallState.SUCCESS, 1)
    )
    assert [request.method for request in fake.requests] == (
        [] if at_later_cutoff else ["POST", "GET"]
    )
    assert all(key(2) in request.path for request in fake.requests)
    with tenant_context(world.tenant_id):
        proposal.refresh_from_db()
        assert ProviderEffectBarrier.objects.count() == int(not at_later_cutoff)
    assert proposal.expires_at == later_cutoff
    if not at_later_cutoff:
        assert proposal.state == ProposalState.APPROVED


def test_legal_cutoff_after_decision_is_rechecked_before_the_dispatch_barrier(
    world: CienciaWorld, settings: SettingsWrapper, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = dispatcher()
    world.documents = world.documents[:1]
    cutoff = datetime(2026, 9, 26, 3, tzinfo=UTC)
    monkeypatch.setattr(timezone, "now", lambda: cutoff - timedelta(seconds=30))
    world.queued()
    reached: list[UUID] = []

    def expire_after_decision(
        call: ProviderCall, tenant: Tenant, operation: Operation
    ) -> None:
        reached.append(call.pk)
        monkeypatch.setattr(timezone, "now", lambda: cutoff)
        call_state.admit(call, tenant, operation)

    with FakeFocus((accepted(), provider_state())) as fake:
        settings.FOCUS_FAKE_ORIGIN = fake.origin
        monkeypatch.setattr(call_dispatch, "admit", expire_after_decision)
        assert run() == 1
    (call,) = world.calls()
    assert reached == [call.pk]
    assert fake.requests == []
    assert (call.state, call.attempts) == (CallState.AUTHORITY, 0)
    assert world.provider_rows() == (1, 0, 0)


def test_sweep_quarantines_only_the_lapsed_claim(
    world: CienciaWorld, settings: SettingsWrapper, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = dispatcher()
    world.documents = world.documents[:1]
    world.queued()
    (call,) = world.calls()
    call_protocol.reserve(world.tenant_id, call.link_id, request_of(call))
    ticket = call_protocol.claim(world.tenant_id, call.pk)
    assert ticket is not None
    (claimed,) = world.calls()
    expiry = claimed.lease_until
    assert expiry is not None

    with FakeFocus(()) as fake:
        settings.FOCUS_FAKE_ORIGIN = fake.origin
        assert (run(), world.calls()[0].state) == (1, CallState.CLAIMED)
        assert fake.requests == []
        monkeypatch.setattr(timezone, "now", lambda: expiry)
        visited = run()
    (lapsed,) = world.calls()
    with tenant_context(world.tenant_id):
        hold = ProviderReservation.objects.get(call=call)
        issues = list(
            IntegrationIssue.objects.filter(
                reason=IssueReason.CHAMADA_PROVEDOR_INCERTA, service="FC-CIE"
            ).values_list("evidence_refs", flat=True)
        )
    assert (visited, lapsed.state, lapsed.attempts, hold.state, issues) == (
        1,
        CallState.UNCERTAIN,
        0,
        "released",
        [[str(call.pk)]],
    )
    assert fake.requests == []
    assert world.provider_rows() == (1, 0, 0)


def test_sweep_quarantines_recordless_failed_start_before_later_work(
    world: CienciaWorld, settings: SettingsWrapper, monkeypatch: pytest.MonkeyPatch
) -> None:
    """c7: the protected record cannot be written; the first byte never leaves."""
    run = dispatcher()
    first, later = world.documents
    world.documents = (first,)
    world.queued()

    def fail_record_write(**_: object) -> object:
        message = "synthetic Ciencia record write failure"
        raise DatabaseError(message)

    with FakeFocus((accepted(), provider_state(2))) as fake:
        settings.FOCUS_FAKE_ORIGIN = fake.origin
        with monkeypatch.context() as storage:
            storage.setattr(CienciaRecord.objects, "get_or_create", fail_record_write)
            with pytest.raises(DatabaseError, match="synthetic Ciencia record write"):
                run()
        (started,) = world.calls()
        assert (started.state, started.attempts) == (CallState.STARTED, 1)
        expiry = started.lease_until
        assert started.dispatch_started_at is not None
        assert expiry is not None
        with tenant_context(world.tenant_id):
            assert not CienciaRecord.objects.exists()
        assert (world.calls(operation="FC-CIE-R"), fake.requests) == ([], [])

        monkeypatch.setattr(timezone, "now", lambda: expiry)
        visited = run()
        (quarantined,) = world.calls()
        with tenant_context(world.tenant_id):
            issues = list(
                IntegrationIssue.objects.filter(
                    reason=IssueReason.CHAMADA_PROVEDOR_INCERTA, service="FC-CIE"
                ).values_list("evidence_refs", flat=True)
            )
            assert not CienciaRecord.objects.filter(call=started).exists()
        assert (
            visited,
            quarantined.pk,
            quarantined.state,
            quarantined.attempts,
            issues,
        ) == (1, started.pk, CallState.UNCERTAIN, 1, [[str(started.pk)]])
        assert (world.calls(operation="FC-CIE-R"), fake.requests) == ([], [])

        world.documents = (later,)
        later_proposal = world.queued(occurrence=2)
        with patch.object(
            tasks, "reconcile_ciencia", wraps=ciencia.reconcile_ciencia, create=True
        ) as recover:
            visits = [run(), run()]
        assert (visits, recover.call_args_list) == ([1, 0], [])
    calls = {call.pk: call for call in world.calls()}
    still_quarantined = calls.pop(started.pk)
    (completed,) = calls.values()
    assert (still_quarantined.state, still_quarantined.attempts) == (
        CallState.UNCERTAIN,
        1,
    )
    assert (completed.proposal_id, completed.state, completed.attempts) == (
        later_proposal.pk,
        CallState.SUCCESS,
        1,
    )
    assert [request.method for request in fake.requests] == ["POST", "GET"]
    assert all(key(2) in request.path for request in fake.requests)
    with tenant_context(world.tenant_id):
        (record,) = CienciaRecord.objects.all()
        (read,) = world.calls(operation="FC-CIE-R")
    assert (record.call_id, record.read_call_id, read.proposal_id) == (
        completed.pk,
        read.pk,
        later_proposal.pk,
    )


def test_sweep_materializes_recorded_post_success_before_read_rate_admission(
    world: CienciaWorld, settings: SettingsWrapper, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = dispatcher()
    world.documents = world.documents[:1]
    proposal = world.queued()
    token = company_token(world.capture.link)
    assert token is not None
    now = timezone.now()
    with FakeFocus((accepted(), provider_state())) as fake:
        settings.FOCUS_FAKE_ORIGIN = fake.origin
        with (
            patch.object(
                ciencia, "keep_registered", side_effect=RuntimeError("proof delayed")
            ),
            pytest.raises(RuntimeError, match="proof delayed"),
        ):
            ciencia.process_registration(world.tenant_id, world.calls()[0].pk)
        (write,) = world.calls()
        assert (write.state, write.attempts) == (CallState.SUCCESS, 1)
        with tenant_context(world.tenant_id):
            record = CienciaRecord.objects.get(call=write)
            assert record.confirmed_at is None
            assert record.cycle_exception_id is None
            # Restored history owns its key independently of the original approval.
            ProviderCall.objects.filter(pk=write.pk).update(
                proposal=None, fiscal_revision=None
            )
        limiter = SharedTokenRateLimiter()
        assert all(limiter.acquire(token) for _ in range(59))
        assert run() == 1
        assert [request.method for request in fake.requests] == ["POST"]
        (read,) = world.calls(operation="FC-CIE-R")
        assert (read.state, read.attempts) == (CallState.QUEUED, 0)
        assert (read.proposal_id, read.fiscal_revision_id) == (None, None)
        with tenant_context(world.tenant_id):
            record.refresh_from_db()
            assert record.confirmed_at == write.finalized_at
            assert record.verified_at is None
            problem = record.cycle_exception
            assert problem is not None
            assert (problem.reason_code, problem.owner_id, problem.subject_ref) == (
                FOLLOW_UP,
                world.graph.engagement.responsible_id,
                proposal.pk,
            )
            entries = ExceptionInternal.objects.get(
                exception=problem
            ).manifestation_documents
            assert [(row["record_id"], row["chave"]) for row in entries] == [
                (str(record.pk), key(1))
            ]
        assert run() == 1  # the quota is still full; the same duty and read wait
        monkeypatch.setattr(timezone, "now", lambda: now + timedelta(seconds=61))
        assert run() == 1
        assert run() == 0  # verified history has retired

    assert [request.method for request in fake.requests] == ["POST", "GET"]
    _assert_exact_read(fake.requests[-1].path, world.graph.client.cnpj)
    (final_read,) = world.calls(operation="FC-CIE-R")
    (final_write,) = world.calls()
    assert (final_read.pk, final_read.state, final_read.attempts) == (
        read.pk,
        CallState.SUCCESS,
        1,
    )
    assert (final_write.pk, final_write.state, final_write.attempts) == (
        write.pk,
        CallState.SUCCESS,
        1,
    )
    with tenant_context(world.tenant_id):
        record.refresh_from_db()
        assert (record.read_call_id, record.verified_at) == (
            read.pk,
            final_read.finalized_at,
        )
        assert record.cycle_exception_id == problem.pk
        assert CycleEvent.objects.filter(type="ciencia_registrada").count() == 1
        assert ProviderEffectBarrier.objects.filter(call=write).count() == 1


def _assert_exact_read(path: str, cnpj: str) -> None:
    target = urlsplit(path)
    assert target.path.endswith(key(1))
    assert parse_qs(target.query) == {"cnpj": [cnpj], "completa": ["1"]}


def test_sweep_retires_resolved_success_without_read_verification(
    world: CienciaWorld, settings: SettingsWrapper
) -> None:
    run = dispatcher()
    world.documents = world.documents[:1]
    world.queued()
    with FakeFocus((accepted(), Reply(reset=True), provider_state())) as fake:
        settings.FOCUS_FAKE_ORIGIN = fake.origin
        assert run() == 1
        (write,) = world.calls()
        assert write.state == CallState.SUCCESS
        with tenant_context(world.tenant_id):
            record = CienciaRecord.objects.get(call=write)
        evidence = {
            "outcome": "official_event",
            "event": "confirmacao",
            "registered_on": timezone.localdate().isoformat(),
            "protocol": "synthetic-resolution",
        }
        resolved = world.resolve_record(record, evidence, version=record.version)
        assert isinstance(resolved, CienciaRecord), resolved
        assert resolved.resolution is not None
        assert resolved.verified_at is None
        assert run() == 0
    assert [request.method for request in fake.requests] == ["POST", "GET"]
    assert [read.pk for read in world.calls(operation="FC-CIE-R")] == [
        record.read_call_id
    ]


def test_another_writes_record_does_not_admit_a_recordless_accounting_row(
    world: CienciaWorld, settings: SettingsWrapper
) -> None:
    first, other = world.documents
    world.documents = (first,)
    world.queued()
    with FakeFocus((accepted(), provider_state())) as fake:
        settings.FOCUS_FAKE_ORIGIN = fake.origin
        assert dispatcher()() == 1
        world.documents = (other,)
        later = world.queued(occurrence=2)
        with tenant_context(world.tenant_id):
            ProviderCall.objects.filter(proposal=later).update(
                proposal=None, fiscal_revision=None
            )
            assert CienciaRecord.objects.count() == 1
        assert dispatcher()() == 0
    assert [request.method for request in fake.requests] == ["POST", "GET"]
    assert all(key(1) in request.path for request in fake.requests)


def test_pause_before_historical_reservation_defers_without_aborting_the_sweep(
    world: CienciaWorld, settings: SettingsWrapper, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = dispatcher()
    world.documents = world.documents[:1]
    world.queued()
    read_call = ciencia._read_call

    def pause_before_reserve(
        call: ProviderCall, request: ProviderRequest
    ) -> ProviderCall:
        read = read_call(call, request)
        settings.PROVIDERS_PAUSED = True
        return read

    with FakeFocus((accepted(), Reply(reset=True), provider_state())) as fake:
        settings.FOCUS_FAKE_ORIGIN = fake.origin
        assert run() == 1
        (write,) = world.calls()
        (failed_read,) = world.calls(operation="FC-CIE-R")
        assert (write.state, failed_read.state) == (
            CallState.SUCCESS,
            CallState.UNCERTAIN,
        )
        with monkeypatch.context() as late:
            late.setattr(ciencia, "_read_call", pause_before_reserve)
            assert run() == 1
        assert [request.method for request in fake.requests] == ["POST", "GET"]
        (paused_read,) = [
            read
            for read in world.calls(operation="FC-CIE-R")
            if read.pk != failed_read.pk
        ]
        assert (paused_read.state, paused_read.attempts) == (CallState.QUEUED, 0)
        settings.PROVIDERS_PAUSED = False
        assert run() == 1
    assert [request.method for request in fake.requests] == ["POST", "GET", "GET"]
    assert all(key(1) in request.path for request in fake.requests)
    _assert_exact_read(fake.requests[-1].path, world.graph.client.cnpj)
    assert world.calls()[0].attempts == 1
    with tenant_context(world.tenant_id):
        record = CienciaRecord.objects.get(call=write)
        assert (record.read_call_id, record.read_sequence) == (paused_read.pk, 2)
        assert record.verified_at is not None


@pytest.mark.parametrize("pause", ["automation", "PROVIDERS_PAUSED", "FOCUS_PAUSED"])
def test_pause_after_exact_read_claim_preserves_the_swept_read_reservation(
    world: CienciaWorld,
    settings: SettingsWrapper,
    monkeypatch: pytest.MonkeyPatch,
    pause: str,
) -> None:
    run = dispatcher()
    world.documents = world.documents[:1]
    world.queued()
    begin = call_protocol.begin_io
    reservations: dict[UUID, UUID] = {}

    def paused(*, active: bool) -> None:
        if pause == "automation":
            _pause(world.tenant_id, active=active)
        else:
            setattr(settings, pause, active)

    def pause_at_start(ticket: Claim) -> Dispatch:
        with tenant_context(world.tenant_id):
            reservations[ticket.call_id] = ProviderReservation.objects.get(
                call_id=ticket.call_id
            ).pk
        paused(active=True)
        return begin(ticket)

    with FakeFocus((accepted(), provider_state())) as fake:
        settings.FOCUS_FAKE_ORIGIN = fake.origin
        with patch.object(ciencia, "_reconcile", return_value=False):
            assert run() == 1
        (write,) = world.calls()
        assert (write.state, write.attempts) == (CallState.SUCCESS, 1)
        with monkeypatch.context() as late:
            late.setattr(call_protocol, "begin_io", pause_at_start)
            assert run() == 1
        assert [request.method for request in fake.requests] == ["POST"]
        (read,) = world.calls(operation="FC-CIE-R")
        with tenant_context(world.tenant_id):
            hold = ProviderReservation.objects.get(call=read)
        assert reservations == {read.pk: hold.pk}
        assert (read.state, read.attempts, read.dispatch_started_at, hold.state) == (
            CallState.RESERVED,
            0,
            None,
            "reserved",
        )
        paused(active=False)
        assert run() == 1
        assert run() == 0
    assert [request.method for request in fake.requests] == ["POST", "GET"]
    assert all(key(1) in request.path for request in fake.requests)
    (after,) = world.calls(operation="FC-CIE-R")
    with tenant_context(world.tenant_id):
        record = CienciaRecord.objects.get(call=write)
        assert ProviderReservation.objects.get(call=after).pk == hold.pk
        assert not ProviderEffectBarrier.objects.filter(call=after).exists()
    assert (after.pk, after.state, after.attempts) == (read.pk, CallState.SUCCESS, 1)
    assert (record.read_call_id, record.verified_at) == (after.pk, after.finalized_at)
