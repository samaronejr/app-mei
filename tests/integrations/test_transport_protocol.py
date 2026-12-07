"""Wire outcomes finalize the claimed call; only an issued dispatch opens the wire."""

import json
import threading
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import timedelta
from uuid import uuid4

import pytest
from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.db import connection, connections
from django.db.models import F
from django.test import override_settings
from django.utils import timezone
from psycopg.pq import TransactionStatus

from apps.core.tenancy import tenant_context
from apps.integrations import (
    call_dispatch,
    provider_journal,
    provider_replay,
    transport,
)
from apps.integrations.budget_models import ProviderBudget, ProviderReservation
from apps.integrations.budget_settlement import release_unsent
from apps.integrations.call_contracts import CallResult, StaleClaimError
from apps.integrations.call_dispatch import (
    Dispatch,
    open_wire,
    record_result,
    transmit,
)
from apps.integrations.call_models import (
    CallState,
    ProviderCall,
    ProviderCallAttempt,
    ProviderEffectBarrier,
)
from apps.integrations.call_protocol import begin_io, claim, finalize, reserve
from apps.integrations.call_unopened import _issue_unopened_write
from apps.integrations.journal_schema import JournalError
from apps.integrations.models import ClientProviderLink, IntegrationIssue
from apps.integrations.transport import ProviderTransport
from apps.integrations.transport_types import OperacaoNaoPermitida, TransportFailure
from tests.fakes.provider import Reply
from tests.fakes.serpro import FakeSerpro
from tests.integrations.lifecycle_support import (
    Recorder,
    Row,
    _i3,
    assert_call_invariants,
)
from tests.integrations.serpro_retry_support import spend_link
from tests.integrations.sitfis_scope_orderings import thread_order
from tests.integrations.test_call_protocol import reload_call, request
from tests.integrations.test_provider_restore import restore_before_call
from tests.integrations.test_transport import serpro_request

pytestmark = pytest.mark.django_db(transaction=True)
pytest_plugins = ("tests.integrations.test_call_protocol",)
__all__ = ["spend_link"]


@dataclass(frozen=True, slots=True)
class _Probe:
    origin: str

    def send(self, dispatch: Dispatch) -> CallResult:
        try:
            response = ProviderTransport("serpro", "fake", self.origin).send(
                "SP-DAS", serpro_request("GERARDASPDF21", "PGMEI")
            )
        except TransportFailure as error:
            return error.result()
        return CallResult("sucesso", response.status, "ok", "nao")


def test_oversize_is_finalized_as_failed_without_parsing_or_retry(
    provider_link: ClientProviderLink,
) -> None:
    row = reserve(provider_link.tenant_id, provider_link.pk, request())
    ticket = claim(provider_link.tenant_id, row.pk)
    assert ticket is not None
    dispatch = begin_io(ticket)
    with FakeSerpro((Reply(body=b"x" * (6 * 1024 * 1024)),)) as peer:
        result = transmit(dispatch, _Probe(peer.origin))
        record_result(dispatch, result)
        assert finalize(ticket, result)
        assert len(peer.requests) == 1
    saved = reload_call(provider_link, row.pk)
    assert saved.state == "falhou"
    assert saved.provider_code == "resposta_excede_limite"


@dataclass(frozen=True, slots=True)
class _OtherOperation:
    origin: str

    def send(self, dispatch: Dispatch) -> CallResult:
        try:
            ProviderTransport("serpro", "fake", self.origin).send(
                "SP-PAG", serpro_request()
            )
        except OperacaoNaoPermitida:
            return CallResult("falhou", None, "envio_nao_autorizado", "nao")
        return CallResult("sucesso", 200, "ok", "nao")


def test_one_dispatch_opens_the_wire_exactly_once(
    provider_link: ClientProviderLink, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a claimed, fenced and journaled SP-DAS dispatch.
    row = reserve(provider_link.tenant_id, provider_link.pk, request())
    ticket = claim(provider_link.tenant_id, row.pk)
    assert ticket is not None
    dispatch = begin_io(ticket)
    recorder = Recorder(
        monkeypatch, ticket.tenant_id, lambda: dispatch.receipt.request_key, set
    )
    with FakeSerpro((Reply(), Reply())) as peer:
        # When the same dispatch is transmitted a second time.
        transmit(dispatch, _Probe(peer.origin))
        replay_refused = False
        try:
            transmit(dispatch, _Probe(peer.origin))
        except StaleClaimError:
            replay_refused = True
        # Then only the first transmission reached the provider.
        assert len(peer.requests) == 1
        assert replay_refused
    assert [snap.ticket for snap in recorder.trace if snap.kind == "send"] == [ticket]


def test_dispatch_cannot_carry_a_different_operation(
    provider_link: ClientProviderLink,
) -> None:
    # Given an authorized SP-DAS dispatch.
    row = reserve(provider_link.tenant_id, provider_link.pk, request())
    ticket = claim(provider_link.tenant_id, row.pk)
    assert ticket is not None
    dispatch = begin_io(ticket)
    with FakeSerpro((Reply(),)) as peer:
        # When its adapter tries to send another catalog operation.
        result = transmit(dispatch, _OtherOperation(peer.origin))
        # Then nothing reaches the provider.
        assert peer.requests == []
        assert result.provider_code == "envio_nao_autorizado"


def test_issued_key_with_a_forged_receipt_cannot_open_the_wire(
    provider_link: ClientProviderLink,
) -> None:
    # Given an authorized fake-environment dispatch.
    row = reserve(provider_link.tenant_id, provider_link.pk, request())
    ticket = claim(provider_link.tenant_id, row.pk)
    assert ticket is not None
    dispatch = begin_io(ticket)
    forged = replace(
        dispatch, receipt=replace(dispatch.receipt, environment="producao")
    )
    with FakeSerpro((Reply(),)) as peer:
        # When a copy claiming the production environment is transmitted.
        refused = False
        try:
            transmit(forged, _Probe(peer.origin))
        except StaleClaimError:
            refused = True
        # Then it is refused and the genuine dispatch still transmits once.
        assert refused
        assert peer.requests == []
        transmit(dispatch, _Probe(peer.origin))
        assert len(peer.requests) == 1


def test_transport_refuses_io_inside_transaction(
    provider_link: ClientProviderLink,
) -> None:
    with FakeSerpro(()) as peer:
        with tenant_context(provider_link.tenant_id), pytest.raises(RuntimeError):
            ProviderTransport("serpro", "fake", peer.origin).send(
                "SP-DAS", serpro_request("GERARDASPDF21", "PGMEI")
            )
        assert not peer.requests


def test_expired_lease_after_begin_io_sends_nothing(
    provider_link: ClientProviderLink,
) -> None:
    # Given an issued dispatch whose lease then expires, and another worker
    # that finds it and marks the in-flight call uncertain (review 2, B1).
    row = reserve(provider_link.tenant_id, provider_link.pk, request())
    ticket = claim(provider_link.tenant_id, row.pk)
    assert ticket is not None
    dispatch = begin_io(ticket)
    with tenant_context(provider_link.tenant_id):
        ProviderCall.objects.filter(pk=row.pk).update(
            lease_until=timezone.now() - timedelta(seconds=1)
        )
    assert claim(provider_link.tenant_id, row.pk) is None
    assert reload_call(provider_link, row.pk).state == "incerta"
    with FakeSerpro((Reply(), Reply())) as peer:
        # When the original process transmits the dispatch.
        with pytest.raises(StaleClaimError):
            transmit(dispatch, _Probe(peer.origin))
        # Then no byte reached the provider, and the dispatch stays consumed.
        with pytest.raises(StaleClaimError):
            transmit(dispatch, _Probe(peer.origin))
        assert peer.requests == []


@pytest.mark.parametrize(
    "change",
    [
        "lease_until",
        "state",
        "fence",
        "lease_owner",
        "execution_epoch",
        "platform_epoch",
    ],
)
def test_dispatch_whose_claim_no_longer_holds_sends_nothing(
    provider_link: ClientProviderLink, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    # Given an issued dispatch, after which one condition of its claim stops
    # holding (expired lease, another state, fence, owner or epoch).
    row = reserve(provider_link.tenant_id, provider_link.pk, request())
    ticket = claim(provider_link.tenant_id, row.pk)
    assert ticket is not None
    dispatch = begin_io(ticket)
    if change == "platform_epoch":
        later = ticket.execution_epoch + 1
        monkeypatch.setattr(call_dispatch, "current_epoch", lambda: later)
    else:
        value = {
            "lease_until": timezone.now() - timedelta(seconds=1),
            "state": CallState.UNCERTAIN,
            "fence": ticket.fence + 1,
            "lease_owner": uuid4(),
            "execution_epoch": ticket.execution_epoch + 1,
        }[change]
        with tenant_context(provider_link.tenant_id):
            ProviderCall.objects.filter(pk=row.pk).update(**{change: value})
    with FakeSerpro((Reply(),)) as peer:
        # When it is transmitted.
        with pytest.raises(StaleClaimError):
            transmit(dispatch, _Probe(peer.origin))
        # Then nothing was sent.
        assert peer.requests == []


@dataclass(frozen=True, slots=True)
class _Hooked:
    origin: str
    before_wire: Callable[[], None]

    def send(self, dispatch: Dispatch) -> CallResult:
        self.before_wire()
        return _Probe(self.origin).send(dispatch)


def test_lease_expiring_between_recheck_and_first_byte_sends_nothing(
    provider_link: ClientProviderLink, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given an issued dispatch whose lease holds at the transmit recheck.
    row = reserve(provider_link.tenant_id, provider_link.pk, request())
    ticket = claim(provider_link.tenant_id, row.pk)
    assert ticket is not None
    dispatch = begin_io(ticket)
    now = timezone.now()
    with tenant_context(provider_link.tenant_id):
        ProviderCall.objects.filter(pk=row.pk).update(
            lease_until=now + timedelta(seconds=1)
        )
    clock = [now]
    monkeypatch.setattr(timezone, "now", lambda: clock[0])

    def expire() -> None:
        clock[0] = now + timedelta(seconds=1)

    with FakeSerpro((Reply(), Reply())) as peer:
        # When the lease expires after the recheck, before the first byte.
        with pytest.raises(StaleClaimError):
            transmit(dispatch, _Hooked(peer.origin, expire))
        # Then no request left, and the consumed dispatch cannot retry.
        with pytest.raises(StaleClaimError):
            transmit(dispatch, _Probe(peer.origin))
        assert peer.requests == []


def _exact_exposure(dispatch: Dispatch) -> tuple[Row, Row]:
    with tenant_context(dispatch.claim.tenant_id):
        call = ProviderCall.objects.values().get(pk=dispatch.claim.call_id)
        slot = ProviderReservation.objects.values().get(
            call_id=dispatch.claim.call_id,
            attempt_number=dispatch.receipt.attempt_number,
        )
    return call, slot


def _issued_budgeted(link: ClientProviderLink) -> Dispatch:
    row = reserve(link.tenant_id, link.pk, request(key="never-sent"))
    ticket = claim(link.tenant_id, row.pk)
    assert ticket is not None
    return begin_io(ticket)


def _expire(dispatch: Dispatch) -> None:
    with tenant_context(dispatch.claim.tenant_id):
        ProviderCall.objects.filter(pk=dispatch.claim.call_id).update(
            lease_until=timezone.now() - timedelta(seconds=1)
        )


@pytest.mark.parametrize("first_byte", [False, True], ids=["lease", "first-byte"])
def test_never_sent_proof_survives_death_before_slot_release(
    spend_link: ClientProviderLink, monkeypatch: pytest.MonkeyPatch, first_byte: bool
) -> None:
    dispatch = _issued_budgeted(spend_link)
    now = timezone.now()
    deadline = now + timedelta(seconds=1 if first_byte else -1)
    with tenant_context(spend_link.tenant_id):
        ProviderCall.objects.filter(pk=dispatch.claim.call_id).update(
            lease_until=deadline
        )
    before, slot = _exact_exposure(dispatch)
    assert (before["state"], slot["state"]) == (CallState.STARTED, "reserved")
    clock = [now]
    refused: list[tuple[bool, bool]] = []

    def no_time_left() -> None:
        clock[0] = deadline

    def watch_first_byte(provider: str, environment: str, operation: str) -> None:
        permit = call_dispatch._WIRE.get()
        assert permit is not None
        try:
            open_wire(provider, environment, operation)
        finally:
            refused.append((permit.expired, permit.issued is dispatch))

    def die_before_release(_receipt: object) -> None:
        raise SystemExit

    with FakeSerpro((Reply(),)) as peer, monkeypatch.context() as crash:
        crash.setattr(call_dispatch, "release_unsent", die_before_release)
        crash.setattr(transport, "open_wire", watch_first_byte)
        crash.setattr(timezone, "now", lambda: clock[0])
        with pytest.raises(SystemExit):
            transmit(dispatch, _Hooked(peer.origin, no_time_left))
        assert _exact_exposure(dispatch) == (before, slot)
        assert (peer.requests, refused) == ([], [(True, True)] if first_byte else [])
        assert claim(dispatch.claim.tenant_id, dispatch.claim.call_id) is None

    quarantined, retained = _exact_exposure(dispatch)
    assert quarantined["state"] == CallState.UNCERTAIN
    assert (
        retained["state"],
        retained["id"],
        retained["microbrl"],
        retained["tariff_revision"],
    ) == (
        "uncertain",
        slot["id"],
        slot["microbrl"],
        slot["tariff_revision"],
    )
    with tenant_context(dispatch.claim.tenant_id):
        issue = IntegrationIssue.objects.get(
            evidence_refs__contains=[str(dispatch.claim.call_id)]
        )
        assert issue.owner_id is not None

    with override_settings(PROVIDERS_PAUSED=True):
        provider_replay.reconcile(uuid4())
        repaired, released = _exact_exposure(dispatch)
        assert released["state"] == "released"
        version = retained["version"]
        assert isinstance(version, int)
        assert released == {**retained, "state": "released", "version": version + 1}
        assert (repaired["state"], repaired["attempts"]) == (
            CallState.FAILED,
            before["attempts"],
        )
        provider_replay.reconcile(uuid4())
        assert _exact_exposure(dispatch) == (repaired, released)
    with tenant_context(dispatch.claim.tenant_id):
        issue.refresh_from_db()
        assert issue.state == "resolvida"


def test_failed_never_sent_write_keeps_the_issued_exposure(
    spend_link: ClientProviderLink, monkeypatch: pytest.MonkeyPatch
) -> None:
    dispatch = _issued_budgeted(spend_link)
    with tenant_context(spend_link.tenant_id):
        ProviderCall.objects.filter(pk=dispatch.claim.call_id).update(
            lease_until=timezone.now() - timedelta(seconds=1)
        )
    before = _exact_exposure(dispatch)
    assert before[1]["state"] == "reserved"

    def unavailable(_path: str, _raw: bytes) -> None:
        raise OSError

    monkeypatch.setattr(provider_journal, "_save", unavailable)
    with FakeSerpro((Reply(),)) as peer:
        with pytest.raises((JournalError, StaleClaimError)) as refusal:
            transmit(dispatch, _Probe(peer.origin))
        assert peer.requests == []
        after = _exact_exposure(dispatch)
        assert after[1]["state"] == "reserved"
        assert after == before
        assert isinstance(refusal.value, JournalError)


def test_live_u5_releases_only_the_issued_slot_without_a_send_or_call_write(
    spend_link: ClientProviderLink, monkeypatch: pytest.MonkeyPatch
) -> None:
    dispatch = _issued_budgeted(spend_link)
    ticket = dispatch.claim
    now = timezone.now()
    deadline = now + timedelta(seconds=1)
    with tenant_context(ticket.tenant_id):
        ProviderCall.objects.filter(pk=ticket.call_id).update(lease_until=deadline)
    clock = [now]
    monkeypatch.setattr(timezone, "now", lambda: clock[0])
    recorder = Recorder(
        monkeypatch, ticket.tenant_id, lambda: dispatch.receipt.request_key, set
    )

    def expire_at_wire() -> None:
        clock[0] = deadline
        assert claim(ticket.tenant_id, ticket.call_id) is None
        recorder.capture("u5", "issued before first byte", ticket=ticket)

    with FakeSerpro((Reply(),)) as peer:
        with pytest.raises(StaleClaimError):
            transmit(dispatch, _Hooked(peer.origin, expire_at_wire))
        assert peer.requests == []
    before = recorder.trace[-1]
    recorder.settle()
    after = recorder.trace[-1]
    assert [s for s in recorder.trace if s.kind == "send"] == []
    assert before.calls[ticket.call_id] == after.calls[ticket.call_id]
    assert [s["state"] for s in before.slots] == ["uncertain"]
    assert [s["state"] for s in after.slots] == ["released"]
    # Keep the real before/after pair; a same-ticket send from its start
    # snapshot is the counterfactual that invalidates just I3's exception.
    end = replace(after, kind="after-u5")
    assert_call_invariants([before, end], passes=[], sends=0)
    observed = replace(recorder.trace[0], kind="send", ticket=ticket)
    with pytest.raises(AssertionError, match=r"I3 .*changed its slots"):
        assert_call_invariants([observed, before, end], passes=[], sends=1)

    row = after.calls[ticket.call_id]
    older = {**before.slots[0], "id": uuid4(), "attempt_number": 0}
    twin = {**before.slots[0], "id": uuid4()}
    variants = (
        (replace(before, kind="seed"), after),
        (replace(before, ticket=replace(ticket, owner=uuid4())), after),
        (replace(before, wire_observed=True), after),
        (before, replace(after, slots=[{**after.slots[0], "microbrl": 0}])),
        (before, replace(after, slots=[*after.slots, before.slots[0]])),
        (before, replace(after, calls={ticket.call_id: {**row, "version": 0}})),
        (
            replace(before, slots=[*before.slots, twin]),
            replace(after, slots=[*after.slots, twin]),
        ),
    )
    faults: list[str] = []
    _i3(before, after, "live U5", faults, resolving=False)
    _i3(
        replace(before, slots=[older, *before.slots]),
        replace(after, slots=[older, *after.slots]),
        "older slot",
        faults,
        resolving=False,
    )
    assert not faults
    for initial, final in variants:
        _i3(initial, final, "counterfactual", faults, resolving=False)
        assert faults
        assert all(fault.startswith("I3") for fault in faults)
        faults.clear()


def test_a_copy_of_the_started_receipt_cannot_publish_never_sent_proof(
    spend_link: ClientProviderLink,
) -> None:
    dispatch = _issued_budgeted(spend_link)
    proof = replace(dispatch.receipt, never_sent=True)
    with pytest.raises(JournalError):
        provider_journal.append(proof)
    with _issue_unopened_write(proof), pytest.raises(JournalError):
        provider_journal.append(replace(proof))
    assert provider_journal.read(spend_link.tenant_id) == [dispatch.receipt]


@pytest.mark.parametrize("mode", ["thread", "copy_context"])
def test_an_issuer_exit_waits_for_its_proof_to_persist(
    spend_link: ClientProviderLink, mode: str
) -> None:
    dispatch = _issued_budgeted(spend_link)
    proof = replace(dispatch.receipt, never_sent=True)
    order = thread_order(proof, ("consume", "exit", "append"), mode, fails=False)
    assert order["observed"] == ["consume", "append", "exit"]
    assert proof in provider_journal.read(spend_link.tenant_id)


@pytest.mark.parametrize(
    "field", ["fence", "slot_id", "result", "never_sent", "unbound"]
)
def test_restore_rejects_conflicting_never_sent_evidence(
    spend_link: ClientProviderLink, field: str
) -> None:
    dispatch = _issued_budgeted(spend_link)
    before = _exact_exposure(dispatch)
    proof = replace(dispatch.receipt, never_sent=True)
    reply = replace(
        dispatch.receipt, result=CallResult(CallState.SUCCESS, 200, "ok", "sim")
    )
    mutation = {
        "fence": proof.fence + 1,
        "slot_id": str(uuid4()),
        "result": json.loads(reply.encode())["result"],
        "never_sent": False,
    }
    stored = json.loads(proof.encode())
    if field == "unbound":
        start = json.loads(dispatch.receipt.encode())
        del start["slot_id"], stored["slot_id"]
        default_storage.delete(dispatch.receipt.path)
        default_storage.save(
            dispatch.receipt.path, ContentFile(json.dumps(start).encode())
        )
    else:
        stored[field] = mutation[field]
    raw = ContentFile(json.dumps(stored).encode())
    assert default_storage.save(proof.path, raw) == proof.path
    with override_settings(PROVIDERS_PAUSED=True), pytest.raises(JournalError):
        provider_replay.reconcile(uuid4())
    assert _exact_exposure(dispatch) == before


def test_a_legacy_start_without_proof_keeps_exposure(
    spend_link: ClientProviderLink,
) -> None:
    dispatch = _issued_budgeted(spend_link)
    _, before = _exact_exposure(dispatch)
    start = dispatch.receipt
    legacy = json.loads(start.encode())
    legacy.pop("slot_id", None)
    default_storage.delete(start.path)
    raw = ContentFile(json.dumps(legacy).encode())
    assert default_storage.save(start.path, raw) == start.path
    with override_settings(PROVIDERS_PAUSED=True):
        provider_replay.reconcile(uuid4())
    call, slot = _exact_exposure(dispatch)
    assert (call["state"], slot["state"]) == (CallState.UNCERTAIN, "uncertain")
    assert (slot["id"], slot["microbrl"], slot["tariff_revision"]) == (
        before["id"],
        before["microbrl"],
        before["tariff_revision"],
    )


@pytest.mark.parametrize("field", ["id", "microbrl", "tariff_revision", "state"])
def test_never_sent_proof_does_not_release_a_mismatched_reservation(
    spend_link: ClientProviderLink, field: str
) -> None:
    dispatch = _issued_budgeted(spend_link)
    current, hold = _exact_exposure(dispatch)
    wrong = {
        "id": uuid4(),
        "microbrl": dispatch.receipt.reserved_microbrl + 1,
        "tariff_revision": "other-revision",
        "state": "known",
    }
    with tenant_context(spend_link.tenant_id):
        ProviderReservation.objects.filter(pk=hold["id"]).update(
            **{field: wrong[field]}
        )
        if field == "microbrl":
            ProviderBudget.objects.filter(pk=hold["budget_id"]).update(
                reserved=wrong[field]
            )
        if field == "state":
            ProviderBudget.objects.filter(pk=hold["budget_id"]).update(
                reserved=F("reserved") - hold["microbrl"],
                known_liability=F("known_liability") + hold["microbrl"],
            )
        ProviderCall.objects.filter(pk=current["id"]).update(
            lease_until=timezone.now() - timedelta(seconds=1)
        )
    expected = _exact_exposure(dispatch)
    with FakeSerpro(()) as peer, pytest.raises((JournalError, StaleClaimError)):
        transmit(dispatch, _Probe(peer.origin))
    assert peer.requests == []
    assert _exact_exposure(dispatch) == expected
    proof = replace(dispatch.receipt, never_sent=True)
    assert proof in provider_journal.read(spend_link.tenant_id)
    with override_settings(PROVIDERS_PAUSED=True), pytest.raises(JournalError):
        provider_replay.reconcile(uuid4())
    assert _exact_exposure(dispatch) == expected


def test_a_legacy_receipt_without_a_slot_still_releases_its_attempt(
    spend_link: ClientProviderLink,
) -> None:
    dispatch = _issued_budgeted(spend_link)
    with tenant_context(spend_link.tenant_id):
        release_unsent(replace(dispatch.receipt, slot_id=None))
    assert _exact_exposure(dispatch)[1]["state"] == "released"


def test_a_proof_without_its_stored_start_keeps_the_issued_exposure(
    spend_link: ClientProviderLink,
) -> None:
    dispatch = _issued_budgeted(spend_link)
    _expire(dispatch)
    before = _exact_exposure(dispatch)
    default_storage.delete(dispatch.receipt.path)
    with FakeSerpro(()) as peer, pytest.raises((JournalError, StaleClaimError)) as no:
        transmit(dispatch, _Probe(peer.origin))
    assert peer.requests == []
    assert _exact_exposure(dispatch) == before
    assert provider_journal.read(spend_link.tenant_id) == []
    assert isinstance(no.value, JournalError)


def test_a_proof_never_rewrites_a_call_claimed_again(
    spend_link: ClientProviderLink,
) -> None:
    dispatch = _issued_budgeted(spend_link)
    _expire(dispatch)
    with FakeSerpro(()) as peer, pytest.raises(StaleClaimError):
        transmit(dispatch, _Probe(peer.origin))
    assert peer.requests == []
    with tenant_context(spend_link.tenant_id):
        ProviderCall.objects.filter(pk=dispatch.claim.call_id).update(
            fence=F("fence") + 1, lease_owner=uuid4()
        )
    moved = _exact_exposure(dispatch)
    assert moved[1]["state"] == "released"
    with override_settings(PROVIDERS_PAUSED=True):
        provider_replay.reconcile(uuid4())
    assert _exact_exposure(dispatch) == moved


def test_replay_restores_a_proof_the_database_lost(
    spend_link: ClientProviderLink,
) -> None:
    dispatch = _issued_budgeted(spend_link)
    _expire(dispatch)
    with FakeSerpro(()) as peer, pytest.raises(StaleClaimError):
        transmit(dispatch, _Probe(peer.origin))
    assert peer.requests == []
    restore_before_call()
    with override_settings(PROVIDERS_PAUSED=True):
        provider_replay.reconcile(uuid4())
    call_id = dispatch.claim.call_id
    with tenant_context(spend_link.tenant_id):
        barrier = ProviderEffectBarrier.objects.get(call_id=call_id)
        assert barrier.first_start_receipt == dispatch.receipt.path
        assert not ProviderReservation.objects.filter(call_id=call_id).exists()
        call = ProviderCall.objects.get(pk=call_id)
        assert (call.state, call.finalized_at) == (
            CallState.FAILED,
            dispatch.receipt.occurred_at,
        )
        assert list(
            ProviderCallAttempt.objects.filter(
                call_id=call_id, observation="result"
            ).values_list("outcome", "provider_code")
        ) == [(CallState.FAILED, "dispatch_never_sent")]


@dataclass(frozen=True, slots=True)
class _HeldState:
    origin: str
    seen: list[object] = field(default_factory=list)

    def send(self, dispatch: Dispatch) -> CallResult:
        raw = connection.connection
        self.seen.append(
            TransactionStatus.IDLE if raw is None else raw.info.transaction_status
        )
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT locktype, mode FROM pg_locks WHERE pid = pg_backend_pid()"
                " AND (locktype IN ('advisory', 'tuple', 'transactionid')"
                " OR relation = 'integrations_providercall'::regclass)"
            )
            self.seen.append(cursor.fetchall())
        return _Probe(self.origin).send(dispatch)


def test_no_transaction_or_lock_is_held_while_the_adapter_sends(
    provider_link: ClientProviderLink,
) -> None:
    # Given an issued dispatch whose recheck reads under the tenant scope.
    row = reserve(provider_link.tenant_id, provider_link.pk, request())
    ticket = claim(provider_link.tenant_id, row.pk)
    assert ticket is not None
    dispatch = begin_io(ticket)
    with FakeSerpro((Reply(),)) as peer:
        adapter = _HeldState(peer.origin)
        # When transmit rechecks the claim and hands over to the adapter.
        transmit(dispatch, adapter)
        assert len(peer.requests) == 1
    # Then the recheck transaction committed first: the connection is idle and
    # holds no advisory, row or call-table lock during the send.
    assert adapter.seen == [TransactionStatus.IDLE, []]


def test_concurrent_transmit_same_dispatch(
    provider_link: ClientProviderLink,
) -> None:
    # Given one issued dispatch and two callers in their own threads.
    row = reserve(provider_link.tenant_id, provider_link.pk, request())
    ticket = claim(provider_link.tenant_id, row.pk)
    assert ticket is not None
    dispatch = begin_io(ticket)
    barrier = threading.Barrier(2, timeout=5)
    results: list[str] = []
    with FakeSerpro((Reply(), Reply())) as peer:

        def invoke() -> None:
            try:
                barrier.wait()
                try:
                    transmit(dispatch, _Probe(peer.origin))
                    results.append("sent")
                except StaleClaimError:
                    results.append("stale")
            finally:
                # Each thread owns its Django connection.
                connections.close_all()

        threads = [threading.Thread(target=invoke) for _ in range(2)]
        # When both transmit at once.
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(10)
        # Then exactly one request leaves.
        assert not any(thread.is_alive() for thread in threads)
        assert sorted(results) == ["sent", "stale"]
        assert len(peer.requests) == 1


@dataclass(frozen=True, slots=True)
class _Recorded:
    origin: str
    calls: list[str] = field(default_factory=list)

    def send(self, dispatch: Dispatch) -> CallResult:
        self.calls.append("send")
        return _Probe(self.origin).send(dispatch)


def test_stale_claim_never_reaches_the_adapter(
    provider_link: ClientProviderLink,
) -> None:
    # Given an issued dispatch whose lease expired before transmit.
    row = reserve(provider_link.tenant_id, provider_link.pk, request())
    ticket = claim(provider_link.tenant_id, row.pk)
    assert ticket is not None
    dispatch = begin_io(ticket)
    with tenant_context(provider_link.tenant_id):
        ProviderCall.objects.filter(pk=row.pk).update(
            lease_until=timezone.now() - timedelta(seconds=1)
        )
    with FakeSerpro((Reply(),)) as peer:
        adapter = _Recorded(peer.origin)
        # When it is transmitted.
        with pytest.raises(StaleClaimError):
            transmit(dispatch, adapter)
        # Then the recheck refuses before the adapter runs at all.
        assert adapter.calls == []
        assert peer.requests == []
