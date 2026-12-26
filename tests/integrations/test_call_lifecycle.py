"""45-call-lifecycle witnesses for Parts A to C-2 (AXRM-045).

Witnesses drive real callers past a complete first 401 and its refused or answered
retry, replay the journal (review :882) and end with `assert_call_invariants`; its
self-test and the caller x cut table follow (:666, :667, :720; :1988, F-2). B-1
(:3506): a 403's owner, live or on restore, keeps a human decision made after the
403's dispatch (C2), and a SITFIS retry vetoed before its first byte survives the
replay of its first 401 (the unopened replay edge, :2420). B-2 (:3506, :3643): a
worker dying at a second 401, or at the termo's result, leaves it owned where it was
finalized or restored (C3, :2270), and a late 403 is owned by its cause (C4). C-1
(:3801): a definitive 401 is neither a termo outcome nor unknown work (C5), and
the live 019 has no second issue opener after finalization (O1). C-2 owns only
sent uncertainty, resolves it on a newer acceptance, and records the daily
task opening the termo's firm work (C6, :3438, :3801). The owner-approved
addition keeps an encoding-refused 401 from replacing the accepted termo (:3923).
E-3a1 (:5960): a refused receipt decides its payment's own existing SP-COMP call.
E-3a2a (:6076): with no open cycle, the bound's failed receipt is assigned to its
payment and call in the ending's transaction, before the budget.
"""

from __future__ import annotations

import base64
import hashlib
import inspect
import json
import re
from contextlib import contextmanager, nullcontext, suppress
from dataclasses import astuple, dataclass, replace
from datetime import datetime, timedelta
from multiprocessing import get_context
from typing import TYPE_CHECKING, Any, Final, Never
from unittest.mock import Mock
from uuid import UUID, uuid4

import pytest
from celery.app.task import Task
from django.contrib import admin
from django.db import DatabaseError, connection
from django.db.models import F
from django.test import RequestFactory, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from apps.audit.models import Event
from apps.clients.models import Engagement
from apps.core.tenancy import tenant_context
from apps.cycles import models as cycle_models
from apps.cycles.evidence import EvidenceLink
from apps.cycles.models import CycleState, ExceptionInternal, ServiceCycle
from apps.cycles.models import Exception as CycleException
from apps.cycles.openers import fallback_owner
from apps.cycles.services.cycle import transition_cycle
from apps.cycles.tasks import open_exceptions_for_tenant
from apps.integrations import (
    call_dispatch,
    call_protocol,
    call_state,
    firm_calls,
    provider_journal,
    provider_replay,
    token_broker,
    transport,
    transport_wire,
)
from apps.integrations import tasks as guide_tasks
from apps.integrations.authority import head_record, revoke_authority
from apps.integrations.budget import BUDGET_LOCK
from apps.integrations.budget_models import ProviderBudget, ProviderReservation
from apps.integrations.call_contracts import CallRequest, StaleClaimError
from apps.integrations.call_models import CallState, FirmProviderCall, ProviderCall
from apps.integrations.call_models import FirmProviderCallAttempt as FirmAttempt
from apps.integrations.call_models import ProviderCallAttempt as ClientAttempt
from apps.integrations.models import (
    AuthorityRecord,
    AuthorityStatus,
    ClientProviderLink,
    FirmAuthorization,
    FirmAuthorizationStatus,
    IntegrationIssue,
    LinkStatus,
    ProviderConnection,
)
from apps.integrations.operator_alerts import (
    SERPRO_ALERT_PREFIX,
    clear_serpro_hold,
    raise_operator_alert,
    serpro_held,
)
from apps.integrations.platform_models import OperatorAlert, SerproPlatformHold
from apps.integrations.serpro import authorization as termo_writer
from apps.integrations.serpro import payments, pgmei, reauthentication, sitfis_tasks
from apps.integrations.serpro.adapter import Parties, SerproAdapter, build_request
from apps.integrations.serpro.authorization import TermoSubmission, submit_termo
from apps.integrations.serpro.denials import DenialCause
from apps.integrations.serpro.models import (
    ACTIVE_STATES,
    FirmIntegrationIssue,
    PaymentQuery,
)
from apps.integrations.serpro.models import FirmProviderReservation as FirmSlot
from apps.integrations.serpro.termo_state import termo_head, termo_in_force
from apps.integrations.serpro.work import PROC_MISSING, UNCERTAIN, firm_block
from apps.integrations.transport import ProviderTransport
from apps.integrations.transport_types import TransportFailure
from apps.obligations.models import (
    Document,
    FederalConsultation,
    FederalPayment,
    FiscalSituationReport,
)
from apps.tenants.admin import MembershipAdmin
from apps.tenants.billing_models import UsageRecord
from apps.tenants.models import Membership, Tenant, TenantRole
from tests.fakes.provider import Reply, ScriptedProvider, permitted_send, wire_window
from tests.fakes.serpro import FakeSerpro
from tests.integrations import pagtoweb_support, pgmei_support, sitfis_support
from tests.integrations import test_call_lock_modes as modes
from tests.integrations import test_call_lock_order as order
from tests.integrations import test_lock_order_parents as catalog
from tests.integrations import test_pagtoweb_locked_pages as page_cells
from tests.integrations.abandoned_lease_worker import (
    CRASH_AFTER_WRITE,
    after_recovery_write,
    crash_worker,
    terminal_facts,
)
from tests.integrations.lifecycle_support import (
    LIVE_REWIND,
    Recorder,
    Snapshot,
    _i3,
    assert_call_invariants,
)
from tests.integrations.lock_order_support import (
    RETURNED,
    Gate,
    Lock,
    LockRecorder,
    Session,
    conform,
    edge,
    judge,
    lock_on,
    race,
)
from tests.integrations.pagtoweb_support import World, world
from tests.integrations.pgmei_support import GuideWorld, _member, guide_world
from tests.integrations.serpro_support import CONTRATANTE, FIRM
from tests.integrations.sitfis_support import World as ReportWorld
from tests.integrations.sitfis_support import _open_cycle, clock
from tests.integrations.sitfis_support import world as report_world
from tests.integrations.test_pagtoweb_ownership import access
from tests.integrations.test_serpro_denials import _second_client

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Sequence
    from datetime import date
    from pathlib import Path

    from pytest_django.fixtures import SettingsWrapper

    from apps.accounts.models import User
    from apps.integrations.call_contracts import CallResult, Claim
    from apps.integrations.call_dispatch import Adapter, Dispatch
    from apps.integrations.firm_calls import FirmClaim, FirmDispatch
    from apps.integrations.transport_types import JSONValue

pytestmark = pytest.mark.django_db(transaction=True)
__all__ = ["clock", "guide_world", "report_world", "world"]

# Where the live controls refuse the retry a complete first 401 opened (:882).
REFUSED: Final = {
    "moved": CallState.AUTHORITY,  # the connection moved before the retry's claim
    "quota": CallState.QUOTA,  # no cap left for the retry's slot at its claim
    "paused": CallState.PAUSED,  # SERPRO paused after the claim, at dispatch
}
FIRST_401: Final = (1, "result", CallState.FAILED, 401, "serpro_401")
OBSERVED: Final = ("attempt_number", "observation", "outcome", "http_status")
QUOTA_ISSUE: Final = "issue:cota_provedor_esgotada:aberta"
NOT_OBTAINED: Final = "exception:guia_das_nao_obtida:aberta"
AUTH_FAILED: Final = "exception:autenticacao_serpro_recusada:aberta"
CLIENT_UNCERTAIN: Final = "issue:chamada_provedor_incerta:aberta"
CLIENT_RESOLVED: Final = "issue:chamada_provedor_incerta:resolvida"
DENIED: Final = pagtoweb_support.denied(code="AcessoNegado-ICGERENCIADOR-033")
FIRM_ISSUE: Final = "firm-issue:autorizacao_procurador_ausente:aberta"
FIRM_AUTH_FAILED: Final = "autenticacao_serpro_recusada"
# One 403 per owner (A6): the client's procuracao, the firm's termo, the platform.
CLIENT_403: Final = "AcessoNegado-ICGERENCIADOR-022"
TERMO_403: Final = "AcessoNegado-ICGERENCIADOR-019"
PLATFORM_403: Final = "AcessoNegado-ICGERENCIADOR-003"


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _refuse_the_retry(
    monkeypatch: pytest.MonkeyPatch,
    settings: SettingsWrapper,
    refusal: str,
    site: tuple[object, str] = (call_protocol, "claim"),
) -> None:
    """Refuse the retry: perform's own claim is only ever the retry's here."""
    real = getattr(*site)

    def claim(tenant_id: UUID, call_id: UUID) -> object:
        with tenant_context(tenant_id):
            if refusal == "moved":
                ProviderConnection.objects.update(version=F("version") + 1)
            if refusal == "quota":
                ProviderBudget.objects.update(cap_microbrl=0)
        ticket = real(tenant_id, call_id)
        settings.SERPRO_PAUSED = refusal == "paused"
        return ticket

    monkeypatch.setattr(*site, claim)


def _replay() -> int:
    """The restore procedure's replay of the whole journal, under the pause."""
    with override_settings(PROVIDERS_PAUSED=True):
        return provider_replay.reconcile(uuid4())


def _observed(snap: Snapshot) -> list[tuple[object, ...]]:
    """The bound target's observations, in attempt order."""
    rows = [row for key, row in snap.observations.items() if key[0] == snap.target]
    return sorted((*(r[k] for k in OBSERVED), r["provider_code"]) for r in rows)


def _keyed(*keys: str) -> set[UUID]:
    """The calls an aggregate's request keys name (read in the tenant's context)."""
    calls = ProviderCall.objects.filter(request_key__in=keys)
    return set(calls.values_list("pk", flat=True))


def _page(
    world: World, monkeypatch: pytest.MonkeyPatch, reply: Reply
) -> tuple[Recorder, Any]:
    """A consultation's first page, recorded from before its first claim."""

    def keys() -> list[str]:
        return [payments._page_key(query, 0) for query in PaymentQuery.objects.all()]

    recorder = Recorder(
        monkeypatch,
        world.termo.tenant.pk,
        lambda: next(iter(keys()), ""),
        lambda: _keyed(*keys()),
    )
    world.script(reply)
    return recorder, world.consult


def _receipt(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    reply: Reply | None = None,
    number: str = "DAS000000000045",
) -> tuple[Recorder, Any]:
    """One found payment's receipt, recorded from before its first claim."""
    world.script(pagtoweb_support.page([pagtoweb_support.item(number)]))
    world.consult(nonce=number)
    with tenant_context(world.termo.tenant.pk):
        das = FederalPayment.objects.get(numero_documento=number)
    key = _sha(f"pagtoweb-comprovante\x1f{das.pk}")
    tenant, actor = world.termo.tenant.pk, world.termo.actor.pk
    recorder = Recorder(
        monkeypatch,
        tenant,
        lambda: key,
        lambda: _keyed(payments.receipt_request_key(das.pk)),
    )
    world.script(Reply(status=401) if reply is None else reply)
    return recorder, lambda: payments.emit_payment_receipt(tenant, das.pk, actor)


def _guide(
    world: GuideWorld, monkeypatch: pytest.MonkeyPatch, *replies: Reply
) -> tuple[Recorder, Any]:
    """A guide click against these replies, recorded from before its first claim."""
    competence = f"{pgmei_support.COMPETENCE}:{pgmei.consolidation_day().isoformat()}"
    key = _sha(f"pgmei-guide:{world.termo.client.pk}:{competence}:0")
    recorder = Recorder(
        monkeypatch,
        world.tenant_id,
        lambda: key,
        lambda: _keyed(
            *Event.objects.filter(
                action=pgmei.REQUESTED_EVENT, object_id=str(world.cycle.pk)
            ).values_list("metadata__request_key", flat=True)
        ),
    )

    def click() -> object:
        with FakeSerpro(replies) as peer:
            return pgmei.obtain_das_guide(
                world.owner, world.tenant_id, world.cycle.pk, origin=peer.origin
            )

    return recorder, click


def _report(
    world: ReportWorld,
    monkeypatch: pytest.MonkeyPatch,
    reply: Reply | None,
    attempt: int = 1,
    planning: list[bool] | None = None,
) -> tuple[Recorder, Any]:
    """A report emission after its wait, run as its task runs."""
    world.script(sitfis_support.protocol_reply(30_000))
    report = world.advance(world.request())
    if planning is not None:
        planning.append(report.state == "aguardando" and _idle_plan(world, report))
    world.clock.advance(seconds=30)
    for _ in range(attempt - 1):
        world.script(sitfis_support.processing_204())
        report = world.advance(report)
        world.clock.advance(seconds=5)
    keys = sitfis_support.sitfis()._call_keys(report)
    recorder = Recorder(
        monkeypatch, world.tenant_id, lambda: keys[attempt], lambda: _keyed(*keys)
    )
    if reply is not None:
        world.script(reply)
    tenant, pk = str(world.tenant_id), str(report.pk)
    return recorder, lambda: sitfis_tasks._advance(tenant, pk)


def _termo(
    world: World, monkeypatch: pytest.MonkeyPatch, reply: Reply
) -> tuple[Recorder, Any]:
    """The firm's termo sent again, bound to its first new submission's call."""
    termo, connection = world.termo, world.termo.connection.pk
    with tenant_context(termo.tenant.pk):
        version = ProviderConnection.objects.get().version
        old = list(FirmAuthorization.objects.values_list("pk", flat=True))
    calls = FirmProviderCall.objects

    def key() -> str:
        sent = FirmAuthorization.objects.exclude(pk__in=old).filter(
            status=FirmAuthorizationStatus.ENVIADO
        )
        first = sent.order_by("submitted_at").values_list("pk")
        return next((_sha(f"{pk}:{connection}") for (pk,) in first), "")

    recorder = Recorder(
        monkeypatch,
        termo.tenant.pk,
        key,
        lambda: set(calls.exclude(authorization__in=old).values_list("pk", flat=True)),
    )
    world.script(reply)
    origin = world.gateway.origin
    submission = TermoSubmission(
        connection, termo.document.pk, version, termo.parties, origin
    )
    return (
        recorder,
        lambda: submit_termo(termo.actor, termo.tenant.pk, submission).state,
    )


def _see_the_reopen(monkeypatch: pytest.MonkeyPatch, recorder: Recorder) -> None:
    """Capture just before the real reopen, so it is judged at its own boundary."""

    def reopened(ticket: Claim, result: CallResult) -> bool:
        recorder.capture("reopen", "schedule_client_retry")
        return reauthentication.schedule_client_retry(ticket, result)

    monkeypatch.setattr(call_protocol, "schedule_client_retry", reopened)


def _moved_at_a_replay(retry: Snapshot, target: UUID) -> dict[str, list[Snapshot]]:
    """Finished rows a declared replay moves to attempt 2 (review :2365).

    `in held`: a first 401 whose observations hold no attempt 2. `first and`: a
    refusal, which is no first 401, whose observations do.
    """
    one = next(r for k, r in retry.observations.items() if k[0] == target)
    two = {(target, uuid4(), "result"): {**one, "attempt_number": 2}}
    tails: dict[str, list[Snapshot]] = {}
    for clause, state, observations in (
        ("in held", CallState.FAILED, retry.observations),
        ("first and", CallState.AUTHORITY, {**retry.observations, **two}),
    ):
        row = {**retry.calls[target], "state": state}
        base = replace(
            retry, calls={**retry.calls, target: row}, observations=observations
        )
        moved = replace(base, calls={**base.calls, target: {**row, "attempts": 2}})
        tails[clause] = [base, moved, replace(moved, kind="pass", label="replay")]
    return tails


def _rewound_at_a_replay(retry: Snapshot, target: UUID) -> dict[str, list[Snapshot]]:
    """Replay rewinding a first 401 to its vetoed SITFIS retry (:3506): `proven`,
    then each proof missing in turn."""
    tag, (key, one) = (
        uuid4(),
        next(i for i in retry.observations.items() if i[0][0] == target),
    )
    vetoed = {**one, "attempt_id": tag, "attempt_number": 2, "outcome": "falhou"}
    vetoed |= {"http_status": None, "provider_code": "wire_veto"}
    seen = {**retry.observations, (target, tag, "result"): vetoed}
    slot = {
        **next(s for s in retry.slots if s["call_id"] == target),
        "attempt_number": 2,
    }
    row = {**retry.calls[target], "operation": "SP-SIT-R", "state": CallState.FAILED}
    rewound = {
        **row,
        "state": CallState.RETRY,
        "x_request_tag": tag,
        "http_status": None,
    }
    rewound |= {"lease_owner": None, "lease_until": None, "provider_code": "wire_veto"}
    tails: dict[str, list[Snapshot]] = {}
    for clause, old, new, observations, slots in (
        ("proven", row, rewound, seen, retry.slots),
        ("first", {**row, "state": CallState.SUCCESS}, rewound, seen, retry.slots),
        ("its lease", row, {**rewound, "lease_owner": key[1]}, seen, retry.slots),
        ("its fields", row, {**rewound, "billed": "sim"}, seen, retry.slots),
        ("the veto", row, rewound, retry.observations, retry.slots),
        ("its slot", row, rewound, seen, [*retry.slots, slot]),
    ):
        calls, base = (
            retry.calls,
            replace(retry, observations=observations, slots=slots),
        )
        before = replace(base, calls={**calls, target: old})
        after = replace(base, calls={**calls, target: new})
        tails[clause] = [before, after, replace(after, kind="pass", label="replay")]
    return tails


@pytest.mark.parametrize("refusal", sorted(REFUSED))
@pytest.mark.parametrize("caller", ["page", "receipt"])
def test_a_refusal_after_a_first_401_survives_the_replay(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    settings: SettingsWrapper,
    caller: str,
    refusal: str,
) -> None:
    # Given a page or a receipt whose complete first 401 opened a retry the live
    # controls refused, that refusal committed on the call.
    _refuse_the_retry(monkeypatch, settings, refusal)
    drive = _page if caller == "page" else _receipt
    recorder, emit = drive(world, monkeypatch, Reply(status=401))
    emitted = recorder.run("emit", emit)
    # When the journal is replayed after a restore.
    recorder.run("replay", _replay)
    recorder.settle()
    # Then the refusal stands field for field over the older 401 (I3).
    final = recorder.trace[-1]
    assert _observed(final) == [FIRST_401]
    assert final.target is not None
    assert final.calls[final.target]["state"] == REFUSED[refusal]
    first: tuple[object, ...] = ("returned", emitted)
    if isinstance(emitted, ProviderCall):
        first = ("returned", final.target, REFUSED[refusal])
    assert_call_invariants(
        recorder.trace,
        passes=[first, ("returned", 0)],
        sends=1,
        owned=frozenset({QUOTA_ISSUE} if refusal == "quota" else ()),
    )


GUIDE: Final = {
    # case: (replies after the first 401, the click's code, owned work)
    "moved": ((), "sem_autorizacao", {NOT_OBTAINED}),
    "quota": ((), "cota_esgotada", {QUOTA_ISSUE}),
    "paused": ((), "provedor_pausado", set()),
    "401-twice": ((Reply(status=401),), "guia_nao_obtida", {AUTH_FAILED, NOT_OBTAINED}),
    "denied": ((DENIED,), "guia_falha_procuracoes", {NOT_OBTAINED}),
    "succeeded": ((pgmei_support.das_reply(),), "guia_obtida", set()),
}


@pytest.mark.parametrize("case", sorted(GUIDE))
def test_a_guide_finished_after_its_401_survives_the_replay(
    guide_world: GuideWorld,
    monkeypatch: pytest.MonkeyPatch,
    settings: SettingsWrapper,
    case: str,
) -> None:
    # Given a guide click whose complete first 401 opened a retry the live
    # controls refused, or SERPRO answered.
    world, (later, code, work) = guide_world, GUIDE[case]
    if case in REFUSED:
        _refuse_the_retry(monkeypatch, settings, case)
    recorder, obtain = _guide(world, monkeypatch, Reply(status=401), *later)
    clicked = recorder.run("click", obtain)
    # When the journal is replayed after a restore.
    recorder.run("replay", _replay)
    recorder.settle()
    # Then the guide's finished call stands field for field (I3).
    click: tuple[object, ...] = ("raised", "GuideRefused", code)
    if case not in REFUSED:
        assert isinstance(clicked, pgmei.GuideOutcome)
        assert (clicked.code, clicked.call_id) == (code, recorder.trace[-1].target)
        click = ("returned", clicked)
    assert_call_invariants(
        recorder.trace,
        passes=[click, ("returned", 0)],
        sends=1 + len(later),
        owned=frozenset(work),
    )


def test_a_termo_refused_after_its_401_survives_the_replay(
    world: World, monkeypatch: pytest.MonkeyPatch, settings: SettingsWrapper
) -> None:
    # Given the firm's termo sent again: its complete first 401 opened a retry
    # that SERPRO's pause refused at dispatch, after the retry's claim.
    _refuse_the_retry(monkeypatch, settings, "paused", (firm_calls, "firm_claim"))
    recorder, submit = _termo(world, monkeypatch, Reply(status=401))
    recorder.run("submit", submit)
    # When the journal is replayed after a restore.
    recorder.run("replay", _replay)
    recorder.settle()
    # Then the firm call's refusal stands field for field over the 401 (I3).
    assert _observed(recorder.trace[-1]) == [FIRST_401]
    refused = ("raised", "AdmissionDeniedError", CallState.PAUSED)
    assert_call_invariants(recorder.trace, passes=[refused, ("returned", 0)], sends=1)


def _die(*_args: object) -> bool:
    raise SystemExit


def _receipt_grant(
    recorder: Recorder,
    emit: Callable[[], object],
    monkeypatch: pytest.MonkeyPatch,
    *,
    send_first: bool = False,
) -> Claim:
    """Let the real receipt claim a grant, then die before its dispatch start."""
    seen: list[Claim] = []
    begin = call_protocol.begin_io

    def stop(ticket: Claim) -> Dispatch:
        seen.append(ticket)
        if send_first and len(seen) == 1:
            return begin(ticket)
        raise SystemExit

    with monkeypatch.context() as cut:
        cut.setattr(call_protocol, "begin_io", stop)
        assert isinstance(recorder.run("receipt worker died", emit), SystemExit)
    return seen[-1]


def _expire_grant(ticket: Claim) -> None:
    with tenant_context(ticket.tenant_id):
        assert (
            ProviderCall.objects.filter(pk=ticket.call_id).update(
                lease_until=timezone.now() - timedelta(seconds=1)
            )
            == 1
        )


def _receipt_call(ticket: Claim) -> ProviderCall:
    with tenant_context(ticket.tenant_id):
        return ProviderCall.objects.get(pk=ticket.call_id)


def _slot(ticket: Claim, attempt: int = 1) -> ProviderReservation:
    with tenant_context(ticket.tenant_id):
        return ProviderReservation.objects.get(
            call_id=ticket.call_id, attempt_number=attempt
        )


def _stored(row: ProviderCall | ProviderReservation) -> dict[str, object]:
    """Every stored column of one row."""
    return {f.attname: getattr(row, f.attname) for f in row._meta.concrete_fields}


def _present_lapse(ticket: Claim, site: str) -> None:
    if site == "claim":
        assert call_protocol.claim(ticket.tenant_id, ticket.call_id) is None
    else:
        with suppress(StaleClaimError):
            call_protocol.begin_io(ticket)


def _assert_receipt_recovery(
    recorder: Recorder, *, passes: list[tuple[object, ...]], sends: int
) -> None:
    recorder.settle()
    # A must not invent uncertainty. The receipt's assigned work is E-3's,
    # so don't specify the absence of other work as a desired outcome here.
    assert all(
        not reason.startswith(f"issue:{UNCERTAIN}:")
        for snap in recorder.trace
        for reason in snap.owned
    )
    assert_call_invariants(
        recorder.trace, passes=passes, sends=sends, owned=recorder.trace[-1].owned
    )


@pytest.mark.parametrize("site", ["claim", "dispatch"])
def test_three_unsent_receipt_leases_end_the_same_call(
    world: World, monkeypatch: pytest.MonkeyPatch, site: str
) -> None:
    recorder, emit = _receipt(world, monkeypatch)
    tickets: list[Claim] = []
    slot_id: UUID | None = None
    for lapse, expected in enumerate(
        (CallState.RESERVED, CallState.RESERVED, CallState.FAILED), start=1
    ):
        ticket = _receipt_grant(recorder, emit, monkeypatch)
        assert not tickets or ticket.call_id == tickets[0].call_id
        assert not tickets or ticket.fence > tickets[-1].fence
        tickets.append(ticket)
        held = _slot(ticket)
        assert slot_id is None or held.pk == slot_id
        slot_id = held.pk
        assert held.state == "reserved"
        assert call_protocol.claim(ticket.tenant_id, ticket.call_id) is None
        assert _slot(ticket).version == held.version
        _expire_grant(ticket)
        with CaptureQueriesContext(connection) as queries:
            _present_lapse(ticket, site)
        call = _receipt_call(ticket)
        assert (call.state, call.attempts) == (expected, 0)
        assert call.abandoned_leases == lapse
        [update] = [
            query["sql"]
            for query in queries
            if query["sql"].startswith('UPDATE "integrations_providercall" SET ')
        ]
        assert '"abandoned_leases" =' in update
        assert (call.lease_owner, call.lease_until, call.dispatch_started_at) == (
            None,
            None,
            None,
        )
        released = _slot(ticket)
        assert (released.pk, released.microbrl, released.state) == (
            held.pk,
            held.microbrl,
            "released",
        )
        assert world.budget().reserved == 0
        with pytest.raises(StaleClaimError):
            call_protocol.begin_io(ticket)
    assert len({ticket.owner for ticket in tickets}) == 3
    assert call.provider_code == "limite_pre_despacho"
    assert call.finalized_at is not None
    already_ended = recorder.run("redelivered receipt", emit)
    assert isinstance(already_ended, ProviderCall)
    assert (already_ended.pk, already_ended.state, already_ended.version) == (
        call.pk,
        CallState.FAILED,
        call.version,
    )
    _assert_receipt_recovery(
        recorder,
        passes=[
            *[("raised", "SystemExit", "")] * 3,
            ("returned", call.pk, CallState.FAILED),
        ],
        sends=0,
    )
    assert _observed(recorder.trace[-1]) == []


def test_a_first_401_does_not_reset_the_receipts_abandonment_bound(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    recorder, emit = _receipt(world, monkeypatch)
    first = _receipt_grant(recorder, emit, monkeypatch)
    _expire_grant(first)
    _present_lapse(first, "claim")
    assert _receipt_call(first).state == CallState.RESERVED
    retry = _receipt_grant(recorder, emit, monkeypatch, send_first=True)
    assert retry.call_id == first.call_id
    paid_history = _slot(retry)
    before = _receipt_call(retry)
    assert before.abandoned_leases == 1
    assert _observed(recorder.trace[-1]) == [FIRST_401]
    _expire_grant(retry)
    _present_lapse(retry, "dispatch")
    assert _receipt_call(retry).state == CallState.RETRY
    last = _receipt_grant(recorder, emit, monkeypatch)
    assert last.call_id == first.call_id
    assert last.fence > retry.fence
    held = _slot(last, 2)
    _expire_grant(last)
    _present_lapse(last, "claim")
    ended = _receipt_call(last)
    assert (ended.state, ended.attempts) == (CallState.FAILED, 1)
    assert (ended.abandoned_leases, ended.provider_code) == (3, "limite_pre_despacho")
    assert (ended.billed, ended.settled_microbrl, ended.http_status) == (
        before.billed,
        before.settled_microbrl,
        before.http_status,
    )
    assert _slot(last).version == paid_history.version
    assert (_slot(last, 2).pk, _slot(last, 2).state) == (held.pk, "released")
    _assert_receipt_recovery(
        recorder, passes=[("raised", "SystemExit", "")] * 3, sends=1
    )
    assert _observed(recorder.trace[-1]) == [FIRST_401]


def _third_receipt_grant(
    world: World, monkeypatch: pytest.MonkeyPatch, *, expire: bool = True
) -> tuple[Recorder, Claim]:
    recorder, emit = _receipt(world, monkeypatch)
    for _ in range(2):
        ticket = _receipt_grant(recorder, emit, monkeypatch)
        _expire_grant(ticket)
        _present_lapse(ticket, "claim")
        assert _receipt_call(ticket).state == CallState.RESERVED
    third = _receipt_grant(recorder, emit, monkeypatch)
    if expire:
        _expire_grant(third)
    return recorder, third


def test_a_real_start_on_the_third_grant_remains_ambiguous(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    recorder, ticket = _third_receipt_grant(world, monkeypatch, expire=False)
    quoted = _slot(ticket)
    call_protocol.begin_io(ticket)
    _expire_grant(ticket)
    _present_lapse(ticket, "claim")
    call = _receipt_call(ticket)
    assert (call.state, call.attempts, call.abandoned_leases) == (
        CallState.UNCERTAIN,
        1,
        2,
    )
    assert (_slot(ticket).state, world.budget().uncertain_exposure) == (
        "uncertain",
        quoted.microbrl,
    )
    recorder.settle()
    assert_call_invariants(
        recorder.trace,
        passes=[("raised", "SystemExit", "")] * 3,
        sends=0,
        owned=frozenset({f"issue:{UNCERTAIN}:aberta"}),
    )


def test_two_disposers_can_only_count_one_expired_grant(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    recorder, ticket = _third_receipt_grant(world, monkeypatch)
    held = _slot(ticket)
    before = _receipt_call(ticket)
    write = Gate(
        "dispatch",
        {"write": ("after", r'^UPDATE "integrations_providercall" ')},
        pause=True,
    )
    ready = Gate("claim", {"controls": ("before", lock_on(Tenant))})
    ends = race(
        (Session("dispatch", lambda: _present_lapse(ticket, "dispatch"), write), write),
        (Session("claim", lambda: _present_lapse(ticket, "claim"), ready), ready),
    )
    assert (write.fired, ready.fired) == ("write", "controls")
    assert ends == {"dispatch": RETURNED, "claim": RETURNED}
    ended = _receipt_call(ticket)
    assert (ended.state, ended.abandoned_leases, ended.version, ended.fence) == (
        CallState.FAILED,
        3,
        before.version + 1,
        before.fence + 1,
    )
    released = _slot(ticket)
    assert (released.pk, released.state, released.version) == (
        held.pk,
        "released",
        held.version + 1,
    )
    _assert_receipt_recovery(
        recorder, passes=[("raised", "SystemExit", "")] * 3, sends=0
    )


class _RollbackError(RuntimeError):
    pass


@pytest.mark.parametrize(
    "stop",
    ["rollback", "abrupt-worker-exit", "cycle-rollback", "cycle-abrupt-worker-exit"],
)
def test_an_uncommitted_third_lapse_can_be_delivered_again(
    world: World, monkeypatch: pytest.MonkeyPatch, stop: str, tmp_path: Path
) -> None:
    cycle = stop.startswith("cycle-")  # its work is the cycle's (review :6076)
    if cycle:
        _assigned_cycle(world)
    recorder, ticket = _third_receipt_grant(world, monkeypatch)
    before, held, budget = _receipt_call(ticket), _slot(ticket), world.budget()
    report = tmp_path / "terminal.json"
    if stop.endswith("rollback"):

        def _rollback() -> Never:
            report.write_text(json.dumps(terminal_facts(ticket.call_id)))
            raise _RollbackError

        with pytest.raises(_RollbackError), after_recovery_write(_rollback):
            _present_lapse(ticket, "claim")
    else:
        child = get_context("spawn").Process(
            target=crash_worker,
            args=(
                connection.settings_dict["NAME"],
                ticket.tenant_id,
                ticket.call_id,
                str(report),
            ),
        )
        child.start()
        child.join(30)
        if child.is_alive():
            child.kill()
            child.join(5)
        assert child.exitcode == CRASH_AFTER_WRITE
        child.close()
    observed, still_held = _receipt_call(ticket), _slot(ticket)
    assert (
        observed.state,
        observed.fence,
        observed.lease_owner,
        observed.abandoned_leases,
    ) == (
        CallState.CLAIMED,
        before.fence,
        ticket.owner,
        2,
    )
    assert (still_held.state, still_held.version, world.budget().reserved) == (
        "reserved",
        held.version,
        budget.reserved,
    )
    # At its terminal UPDATE the writer held ending, slot release and work; all undone.
    seen = json.loads(report.read_text())
    assert (seen["state"], seen["slots"]) == (CallState.FAILED, ["released"])
    pair = [str(ticket.call_id), str(_payment(world, "DAS000000000045"))]
    none: list[list[str]] = []
    routed = (none, [pair]) if cycle else ([pair], none)
    assert (seen["work"], seen["cycle_work"]) == routed
    assert (_receipt_work(world), _receipt_exceptions(world)) == ([], [])
    _present_lapse(ticket, "claim")
    work = (_receipt_work(world), _receipt_exceptions(world))
    assert ([row[3] for row in work[0]], [row[8] for row in work[1]]) == routed
    ended, released = _receipt_call(ticket), _slot(ticket)
    assert (ended.state, ended.abandoned_leases, released.state) == (
        CallState.FAILED,
        3,
        "released",
    )
    assert released.version == held.version + 1
    _present_lapse(ticket, "claim")
    assert (_receipt_call(ticket).version, _slot(ticket).version) == (
        ended.version,
        released.version,
    )
    assert (_receipt_work(world), _receipt_exceptions(world)) == work
    _assert_receipt_recovery(
        recorder, passes=[("raised", "SystemExit", "")] * 3, sends=0
    )


def _lapse(real: Callable[..., None]) -> Callable[..., None]:
    def record(dispatch: call_protocol.Dispatch, result: object) -> None:
        real(dispatch, result)
        with tenant_context(dispatch.claim.tenant_id):
            ProviderCall.objects.filter(pk=dispatch.claim.call_id).update(
                lease_until=timezone.now() - timedelta(seconds=1)
            )

    return record


LACKED: Final = {
    # cut: (the emit's own end, as raised or as the call's state; the owned work)
    "died-before-finalizing": ("SystemExit", ""),
    "lease-lapsed": (CallState.UNCERTAIN, CLIENT_RESOLVED),
    "sibling-uncertain": (CallState.UNCERTAIN, CLIENT_UNCERTAIN),
    "unbound-issue": (CallState.UNCERTAIN, ""),
    "other-owner": (CallState.UNCERTAIN, CLIENT_UNCERTAIN),
    "backup": (CallState.FAILED, "issue:autenticacao_serpro_recusada:aberta"),
}


def _q_guard(world: World, cut: str, target: UUID) -> UUID | None:
    tenant = world.termo.tenant.pk
    if cut == "unbound-issue":
        with tenant_context(tenant):
            assert (
                IntegrationIssue.objects.filter(reason=UNCERTAIN).update(
                    evidence_refs=[]
                )
                == 1
            )
    if cut == "other-owner":
        with tenant_context(tenant):
            assert (
                ProviderCall.objects.filter(pk=target).update(lease_owner=uuid4()) == 1
            )
    if cut != "sibling-uncertain":
        return None
    key = _sha("sibling receipt")
    sibling = call_protocol.reserve(
        tenant, world.link.pk, CallRequest("SP-COMP", key, key, key)
    )
    ticket = call_protocol.claim(tenant, sibling.pk)
    assert ticket is not None
    call_protocol.begin_io(ticket)
    _expire_grant(ticket)
    assert call_protocol.claim(tenant, sibling.pk) is None
    return sibling.pk


def _assert_replay_issue(
    world: World, cut: str, target: UUID, sibling: UUID | None
) -> None:
    with tenant_context(world.termo.tenant.pk):
        issues = IntegrationIssue.objects.filter(reason=UNCERTAIN)
        closes = cut == "lease-lapsed"
        expected = "resolvida" if closes else "aberta"
        assert list(issues.values_list("state", flat=True)) == [expected]
        issue = issues.get()
        refs = set() if cut == "unbound-issue" else {str(target)}
        if sibling is not None:
            refs.add(str(sibling))
        assert set(issue.evidence_refs) == refs
        events = Event.objects.filter(
            action="integrations.issue_resolved", object_id=str(issue.pk)
        )
        assert events.count() == int(closes)


@pytest.mark.parametrize("cut", sorted(LACKED))
def test_replay_still_applies_what_the_database_lacks(
    world: World, monkeypatch: pytest.MonkeyPatch, cut: str
) -> None:
    # Given a receipt whose complete 401 was journaled but whose worker died
    # before finalizing it, or whose lease lapsed first (finalized as uncertain),
    # or whose call came back from a backup taken before a second 401 ended it.
    (ending, work), sends = LACKED[cut], 1 + (cut == "backup")
    recorder, emit = _receipt(world, monkeypatch)
    world.script(*[Reply(status=401)] * (sends - 1))
    if cut == "died-before-finalizing":
        monkeypatch.setattr(call_protocol, "finalize", _die)
    if ending == CallState.UNCERTAIN:
        record = _lapse(call_protocol.record_result)
        monkeypatch.setattr(call_protocol, "record_result", record)
    recorder.run("emit", emit)
    sibling = None
    if ending == CallState.UNCERTAIN:
        target = recorder.trace[-1].target
        assert target is not None
        sibling = _q_guard(world, cut, target)
    if cut == "backup":
        retry = next(s for s in recorder.trace if s.label == "call_protocol.claim")
        assert retry.target is not None
        pk, backed = retry.target, {**retry.calls[retry.target], "state": "falhou"}
        recorder.backup(
            "backup", lambda: ProviderCall.objects.filter(pk=pk).update(**backed)
        )
    # When the journal is replayed after a restore.
    recorder.run("replay", _replay)
    if cut == "lease-lapsed":
        recorder.run("replay", _replay)
    recorder.settle()
    # Then replay applies the journaled 401 the database lacked.
    final = recorder.trace[-1]
    assert final.target is not None
    row = final.calls[final.target]
    assert (row["state"], row["attempts"]) == (CallState.FAILED, sends)
    assert FIRST_401 in _observed(final)
    if ending == CallState.UNCERTAIN:
        _assert_replay_issue(world, cut, final.target, sibling)
    first: tuple[object, ...] = ("raised", ending, "")
    if ending != "SystemExit":
        first = ("returned", final.target, ending)
    assert_call_invariants(
        recorder.trace,
        passes=[
            first,
            ("returned", 2 - sends + int(sibling is not None)),
            *([("returned", 0)] if cut == "lease-lapsed" else []),
        ],
        sends=sends,
        owned=frozenset({work} - {""}),
        owned_at={0: frozenset({CLIENT_UNCERTAIN})}
        if ending == CallState.UNCERTAIN
        else None,
        resolvers={"replay"},
    )


def _attempt_ids(snap: Snapshot) -> dict[tuple[int, str], UUID]:
    """The bound target's attempt IDs by attempt number and observation."""
    seen = snap.observations.items()
    return {(r["attempt_number"], k[2]): k[1] for k, r in seen if k[0] == snap.target}


def _durable(world: World, snap: Snapshot) -> tuple[object, ...]:
    """All that L compares at a boundary but the restore epoch (:6272, :6307)."""
    with tenant_context(world.termo.tenant.pk):
        usage = list(UsageRecord.objects.order_by("pk").values())
    stored = (snap.calls, snap.observations, snap.slots, snap.budgets, usage)
    return (*stored, _issues(world), len(world.sent("/Emitir")))


def test_a_late_second_401_is_owned_once_by_replay(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a receipt's two complete 401s on the fake wire, its lease lapsing only
    # after the retry's 401 is journaled (L, review :6307).
    recorder, emit = _receipt(world, monkeypatch)
    world.script(Reply(status=401))
    real: Callable[..., None] = call_protocol.record_result
    records: list[object] = []

    def record(dispatch: call_protocol.Dispatch, result: object) -> None:
        records.append(result)
        (_lapse(real) if len(records) == 2 else real)(dispatch, result)

    monkeypatch.setattr(call_protocol, "record_result", record)
    recorder.run("emit", emit)
    # Then, live, the retry's 401 is late: one bound uncertainty and no auth work.
    live = recorder.trace[-1]
    ids, target, uncertain = _attempt_ids(live), live.target, _issues(world)
    late, refs = (2, "late", CallState.FAILED, 401, "serpro_401"), [str(target)]
    assert (_observed(live), sorted(ids), live.owned, len(world.sent("/Emitir"))) == (
        [FIRST_401, late],
        [(1, "result"), (2, "late")],
        frozenset({CLIENT_UNCERTAIN}),
        2,
    )
    assert [(i[1], i[2], i[4]) for i in uncertain] == [(UNCERTAIN, "aberta", refs)]
    # When the journal is replayed, it adds the retry's result under the same
    # attempt ID, resolves that same uncertainty and opens one SP-COMP auth issue.
    assert recorder.run("replay", _replay) == 1
    resolved, issues = recorder.trace[-1], _issues(world)
    assert (_observed(resolved), _attempt_ids(resolved)) == (
        [FIRST_401, late, (2, "result", *late[2:])],
        {**ids, (2, "result"): ids[2, "late"]},
    )
    assert ([i[1:5] for i in issues], issues[0][0]) == (
        [
            (UNCERTAIN, "resolvida", *uncertain[0][3:5]),
            ("autenticacao_serpro_recusada", "aberta", "SP-COMP", refs),
        ],
        uncertain[0][0],
    )
    # Then neither a second replay nor a real redelivery changes what it stored.
    durable = _durable(world, resolved)
    for label, action, ended in (
        ("replay again", _replay, ("returned", 0)),
        ("redelivered", emit, ("returned", target, CallState.FAILED)),
    ):
        recorder.run(label, action)
        after = recorder.trace[-1]
        assert (after.outcome, _durable(world, after)) == (ended, durable), label
    recorder.settle()
    assert_call_invariants(
        recorder.trace,
        passes=[
            ("returned", target, CallState.UNCERTAIN),
            ("returned", 1),
            ("returned", 0),
            ("returned", target, CallState.FAILED),
        ],
        sends=2,
        owned=frozenset({CLIENT_RESOLVED, "issue:autenticacao_serpro_recusada:aberta"}),
        owned_at={0: frozenset({CLIENT_UNCERTAIN})},
        resolvers={"replay"},
    )


def test_the_check_rejects_each_counterfactual_of_a_real_trace(
    world: World, monkeypatch: pytest.MonkeyPatch, settings: SettingsWrapper
) -> None:
    # Given the SITFIS task as an undone patch of its `apply_async` leaves it, and
    # a real receipt trace: a 401, a retry refused as moved, a redelivery, and a
    # real SITFIS continuation queued with its kwargs and ETA (:698).
    task = sitfis_tasks.advance_situation_report_task
    with pytest.MonkeyPatch.context() as earlier:
        earlier.setattr(task, "apply_async", None)
    monkeypatch.setitem(vars(task), "apply_async", vars(task).pop("apply_async"))
    _refuse_the_retry(monkeypatch, settings, "moved")
    recorder, emit = _receipt(world, monkeypatch)
    # The real reopen, seen at a boundary of its own, pins REOPEN's names (:2365).
    _see_the_reopen(monkeypatch, recorder)
    recorder.run("emit", emit)
    recorder.run("redeliver", emit)
    tenant, report, before = str(world.termo.tenant.pk), str(uuid4()), timezone.now()
    recorder.run("continue", lambda: sitfis_tasks._after_failure(tenant, report, 0))
    recorder.settle()
    trace, target = recorder.trace, recorder.trace[-1].target
    assert target is not None
    first, second, third = [i for i, snap in enumerate(trace) if snap.kind == "pass"]
    send = next(i for i, snap in enumerate(trace) if snap.kind == "send")
    entry = next(i for i, s in enumerate(trace) if s.label == "call_protocol.claim")
    [(name, args, kwargs, eta, countdown)] = queued = trace[third].queued
    assert name == task.name
    assert (args, kwargs, countdown) == ((tenant, report), {"failures": 1}, None)
    assert isinstance(eta, datetime)
    assert before + timedelta(minutes=1) <= eta <= timezone.now() + timedelta(minutes=1)
    refused = ("returned", target, CallState.AUTHORITY)
    passes = [refused, refused, ("returned", None)]

    def at(index: int, **changes: Any) -> list[Snapshot]:  # noqa: ANN401
        return [replace(s, **changes) if i == index else s for i, s in enumerate(trace)]

    def faults(changed: list[Snapshot], **declared: Any) -> set[str]:  # noqa: ANN401
        declared = {"queued": {2: queued}, **declared}
        try:
            assert_call_invariants(changed, passes=passes, sends=1, **declared)
        except AssertionError as error:
            return {line.split()[0] for line in str(error).splitlines()}
        return set()

    snap, sent, retry = trace[second], trace[send].calls, trace[entry]
    [held] = [slot for slot in snap.slots if slot["call_id"] == target]
    row, money = snap.calls[target], held["microbrl"]

    def call(base: Snapshot = snap, **changes: object) -> dict[UUID, object]:
        return {**base.calls, target: {**base.calls[target], **changes}}

    timeout, failed = ("raised", "OperationalError", "55P03"), ("raised", "Error", "")
    was = {"calls": call(retry, state=CallState.FAILED), "slots": retry.slots}
    unsure: dict[str, Any] = {"calls": call(retry, state=CallState.UNCERTAIN)}
    cases: list[tuple[str, int, dict[str, Any], dict[str, Any]]] = [
        # The four counterfactuals the withdrawn oracle accepted (review :666).
        ("passes", first, {"outcome": timeout}, {}),
        ("I2", second, {"slots": [*snap.slots, {**held, "state": "released"}]}, {}),
        ("I3", second, {"calls": call(billed="sim", lease_owner=uuid4())}, {}),
        ("passes", second, {"outcome": failed}, {}),
        # Each other rule on its own: none passes vacuously.
        ("I1", send, {"calls": {**sent, target: {**sent[target], "fence": 9}}}, {}),
        ("I2", second, {"budgets": [{**b, "reserved": 1} for b in snap.budgets]}, {}),
        ("I3", second, {"observations": {}}, {}),
        ("I4", second, {"calls": {**snap.calls, uuid4(): row}}, {}),
        ("I4", second, {"calls": call(request_key="")}, {}),
        ("lifecycle", second, {"calls": call(state="reservada", lease_owner=None)}, {}),
        ("lifecycle", second, {"referenced": False}, {}),
        ("lifecycle", second, {}, {"owned": frozenset({"exception:x"})}),
        # A continuation that lost its kwargs or moved its ETA (review :720).
        ("lifecycle", third, {}, {"queued": {2: [(name, args, {}, eta, None)]}}),
        ("lifecycle", third, {}, {"queued": {2: [(*queued[0][:3], before, None)]}}),
        # D5 as narrowed (:2233): an uncertain call changed at a pass that resolves
        # nothing, and what no first 401 does, even at a declared resolver.
        ("I3", entry, unsure, {}),
        ("I3", send, {**was, "calls": call(retry, state="falhou", billed="sim")}, {}),
        ("I3", entry, was, {"resolvers": {"emit"}}),
    ]
    held_too = [{**s, "state": "reserved"} if s is held else s for s in snap.slots]
    budgets = [{**b, "reserved": b["reserved"] + money} for b in snap.budgets]
    cases.append(("I2", second, {"slots": held_too, "budgets": budgets}, {}))
    # Then the check accepts the real trace, its continuation declared exactly, and
    # rejects each counterfactual for the invariant it breaks.
    assert faults(trace) == set()
    for fault, index, changes, declared in cases:
        found = faults(at(index, **changes), **declared)
        assert fault in found, (*changes, *declared)
    # A first 401 rewritten in place at attempt 1, its state alone, is an I3 fault.
    assert "I3" in faults([*at(send, **was)[: send + 1], replace(retry, **unsure)])
    # At a declared resolver a first 401 moves only to an attempt its observations
    # hold, and a finished row that is no first 401 never moves (:2365).
    for clause, tail in _moved_at_a_replay(retry, target).items():
        assert "I3" in faults(tail, resolvers={"replay"}), clause
    # Replay rewinds a first 401 to a SITFIS retry only on the journal's proof that
    # the retry was unopened: its result under the new tag, and no slot (:3506).
    rewinds = _rewound_at_a_replay(retry, target)
    assert "I3" not in faults(rewinds.pop("proven"))
    for clause, tail in rewinds.items():
        assert "I3" in faults(tail), clause


def _service(world: World | ReportWorld) -> str:
    return "sitfis" if isinstance(world, ReportWorld) else "pagtoweb"


def _reverify(world: World | ReportWorld) -> None:
    """Staff revoke the client's authority, then declare and verify it (A7.3)."""
    termo, service = world.termo, _service(world)
    with tenant_context(termo.tenant.pk):
        head = head_record(termo.client.pk, service)
        assert head is not None
        revoke_authority(
            termo.actor, termo.client.pk, service=service, expected_version=head.version
        )
    if isinstance(world, ReportWorld):
        sitfis_support._declare_sitfis(termo)
    else:
        pagtoweb_support.declare_and_verify(termo)


def _verified(world: World | ReportWorld) -> bool:
    with tenant_context(world.termo.tenant.pk):
        head = head_record(world.termo.client.pk, _service(world))
    return head is not None and head.status == AuthorityStatus.ATIVA


def _accept(world: World | ReportWorld) -> None:
    """The firm sends a newer termo, and SERPRO accepts it."""
    termo = world.termo
    with tenant_context(termo.tenant.pk):
        version = ProviderConnection.objects.get().version
    world.script(pagtoweb_support.termo_reply())
    origin = world.gateway.origin
    submission = TermoSubmission(
        termo.connection.pk, termo.document.pk, version, termo.parties, origin
    )
    assert submit_termo(termo.actor, termo.tenant.pk, submission).state == "sucesso"


def _termo_unowned(world: World | ReportWorld) -> bool:
    with tenant_context(world.termo.tenant.pk):
        issues = FirmIntegrationIssue.objects.filter(
            reason=PROC_MISSING, state__in=ACTIVE_STATES
        )
        return not issues.exists()


def _lift(_: object) -> None:
    """Another call's platform 403 held SERPRO; the operator lifts the hold."""
    cause = DenialCause.CREDENCIAL_PLATAFORMA
    held = {"held_since": timezone.now(), "cause": cause}
    SerproPlatformHold.objects.update_or_create(pk=1, defaults=held)
    raise_operator_alert(f"{SERPRO_ALERT_PREFIX}{cause}", PLATFORM_403)
    clear_serpro_hold()


def _lifted(_: object) -> bool:
    alerted = OperatorAlert.objects.filter(cleared_at__isnull=True).exists()
    return not serpro_held() and not alerted


# By the 403's cause: the later human decision on its owner row, and whether that
# decision still stands (scope C2; review :3506).
DECISIONS: Final[dict[str, tuple[Callable[[Any], None], Callable[[Any], bool]]]] = {
    CLIENT_403: (_reverify, _verified),
    TERMO_403: (_accept, _termo_unowned),
    PLATFORM_403: (_lift, _lifted),
}
# Each caller's world fixture, and its run recorded from before its first claim.
DRIVERS: Final[dict[str, tuple[str, Callable[..., tuple[Recorder, Any]]]]] = {
    "page": ("world", _page),
    "receipt": ("world", _receipt),
    "guide": ("guide_world", _guide),
    "sitfis": ("report_world", _report),
    "termo": ("world", _termo),
}


def _at_the_403(
    monkeypatch: pytest.MonkeyPatch,
    *,
    firm: bool,
    decide: Callable[[], None] | None,
    restored: bool,
    late: str = "",
) -> None:
    """Decide between the 403's dispatch start and its journaled result (:3506);
    a restored 403's worker dies before finalizing it. A `late` reply finds its
    claim superseded by a restore, its lease lapsed, or its call moved on (C4)."""
    module, prefix = (firm_calls, "firm_") if firm else (call_protocol, "")
    names = (f"{prefix}record_result", f"{prefix}finalize", f"{prefix}claim")
    record, final, claim = (getattr(module, name) for name in names)
    rows = FirmProviderCall.objects if firm else ProviderCall.objects

    def recorded(dispatch: Dispatch | FirmDispatch, result: CallResult) -> None:
        if decide is not None and result.http_status == 403:
            decide()
        if late == "superseded":
            _replay()  # its restore advances the epoch before the reply is journaled
        record(dispatch, result)
        ticket = dispatch.claim
        if late in {"lapsed", "moved on"}:
            with tenant_context(ticket.tenant_id):
                lapsed = timezone.now() - timedelta(seconds=1)
                rows.filter(pk=ticket.call_id).update(lease_until=lapsed)
        if late == "moved on":
            claim(ticket.tenant_id, ticket.call_id)  # it quarantines the call

    def finalized(ticket: object, result: CallResult, *rest: object) -> bool:
        if restored and result.http_status == 403:
            raise SystemExit
        return bool(final(ticket, result, *rest))

    monkeypatch.setattr(module, names[0], recorded)
    monkeypatch.setattr(module, names[1], finalized)


CASES: Final = {
    # case: (caller, the 403's code, when its owner's decision is made, restored)
    "page re-verified": ("page", CLIENT_403, "after", True),
    "page undecided": ("page", CLIENT_403, None, True),
    "receipt re-verified": ("receipt", CLIENT_403, "after", True),
    "receipt undecided": ("receipt", CLIENT_403, None, True),
    "receipt re-verified, finalized": ("receipt", CLIENT_403, "after", False),
    "guide lifted": ("guide", PLATFORM_403, "after", True),
    "guide undecided": ("guide", PLATFORM_403, None, True),
    # The report's clock stands still: `at` decides at the dispatch's own instant.
    **{
        f"sitfis {code[-3:]} {when or 'undecided'}": ("sitfis", code, when, True)
        for code in DECISIONS
        for when in ("after", "at", None)
    },
    "termo accepted": ("termo", TERMO_403, "after", True),
    "termo undecided": ("termo", TERMO_403, None, True),
    "termo lifted, finalized": ("termo", PLATFORM_403, "after", False),
}


@pytest.mark.parametrize("case", sorted(CASES))
def test_a_403_owner_keeps_a_later_decision(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    # Given a caller's 403 and a human decision on its owner row, made after the
    # 403's dispatch and before its result, at that dispatch's instant, or never;
    # the 403 is finalized, or its worker dies and the journal restores it (C2).
    caller, code, when, restored = CASES[case]
    fixture, drive = DRIVERS[caller]
    world = request.getfixturevalue(fixture)
    recorder, emit = drive(world, monkeypatch, pagtoweb_support.denied(code=code))
    decide, stands = DECISIONS[code]
    if isinstance(world, ReportWorld):
        # The report's clock replaces `timezone.now`, which these defaults bound
        # before it did: the decisions' rows are stamped on that clock, too.
        for model in (AuthorityRecord, FirmAuthorization):
            field = model._meta.get_field("created_at")
            monkeypatch.setattr(field, "_get_default", world.clock.now)

    def decision() -> None:
        if when == "after" and isinstance(world, ReportWorld):
            world.clock.advance(seconds=1)
        decide(world)

    firm, chosen = caller == "termo", decision if when else None
    _at_the_403(monkeypatch, firm=firm, decide=chosen, restored=restored)
    recorder.run("emit", emit)
    # When the journal is replayed after a restore.
    recorder.run("replay", _replay)
    recorder.settle()
    # Then the decision stands exactly when it came after the 403's dispatch, and
    # otherwise the 403's owner applies, as before.
    assert stands(world) is (when == "after")
    target = recorder.trace[-1].target
    first: tuple[object, ...] = ("raised", "SystemExit", "")
    if not restored:
        first = ("returned", *([target] * (not firm)), CallState.DENIED)
    owned = {FIRM_ISSUE} if code == TERMO_403 and when != "after" else set()
    assert_call_invariants(
        recorder.trace,
        passes=[first, ("returned", int(restored))],
        sends=1,
        owned=frozenset(owned),
    )


def test_a_vetoed_retry_after_its_401_survives_the_replay(
    report_world: ReportWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a report whose emission's complete first 401 opened a retry its wire
    # guard vetoed before the first byte (a reply received meanwhile set a wait),
    # the call back from a backup taken before that retry (:2420, :3506).
    world = report_world
    recorder, emit = _report(world, monkeypatch, Reply(status=401))
    with tenant_context(world.tenant_id):
        report = FiscalSituationReport.objects.get()
    mod, real, vetoed = sitfis_support.sitfis(), call_dispatch.transmit, list[UUID]()
    claim = call_protocol.claim

    def retry_later(tenant_id: UUID, call_id: UUID) -> object:
        world.clock.advance(seconds=1)  # the retry starts after its reopen
        return claim(tenant_id, call_id)

    def transmit(dispatch: Dispatch, adapter: Adapter) -> CallResult:
        if dispatch.receipt.attempt_number == 2 and not vetoed:
            vetoed.append(dispatch.claim.call_id)
            wait = mod.SitfisReply(
                received_at=world.clock.now(), wait=timedelta(seconds=300)
            )
            mod._receive(world.tenant_id, report.pk, dispatch.claim.call_id, wait)
        return real(dispatch, adapter)

    monkeypatch.setattr(call_protocol, "claim", retry_later)
    monkeypatch.setattr(call_protocol, "transmit", transmit)
    recorder.run("emit", emit)
    retry = next(s for s in recorder.trace if s.label == "call_protocol.claim")
    assert retry.target is not None
    pk, backed = retry.target, {**retry.calls[retry.target], "state": "falhou"}
    recorder.backup(
        "backup", lambda: ProviderCall.objects.filter(pk=pk).update(**backed)
    )
    # When the journal is replayed after a restore, and the report's continuation
    # the veto queued then runs: the rewound call's only continuation (C9 is F's).
    world.clock.advance(seconds=300)
    world.script(sitfis_support.report_reply())

    def restore() -> object:
        replayed = _replay()
        recorder.capture("replayed", "reconcile")
        assert replayed == 0
        return emit()

    recorder.run("restore", restore)
    recorder.settle()
    # Then replay rewound the first 401 to its retry, proven unopened by the
    # journal (U4's replay analogue), and that retry was sent once.
    rewound = next(s for s in recorder.trace if s.kind == "replayed").calls[pk]
    assert (rewound["state"], rewound["attempts"]) == (CallState.RETRY, 1)
    [(name, args, *_)] = queued = next(
        s for s in recorder.trace if s.kind == "pass"
    ).queued
    task, ids = sitfis_tasks.advance_situation_report_task, (world.tenant_id, report.pk)
    assert (name, args, vetoed) == (task.name, tuple(map(str, ids)), [pk])
    assert_call_invariants(
        recorder.trace,
        passes=[("returned", "aguardando"), ("returned", "emitido")],
        sends=2,
        queued={0: queued},
    )


def _reject_veto_counterfactuals(
    before: Snapshot, after: Snapshot, target: UUID, owner: UUID
) -> None:
    key = (target, owner, "result")
    new = after.calls[target]
    negative = {
        "wrong fence": replace(
            after,
            observations={
                **after.observations,
                key: {**after.observations[key], "fence": -1},
            },
        ),
        "missing former owner's proof": replace(
            after,
            observations={k: v for k, v in after.observations.items() if k != key},
        ),
        "an unchanged slot rewritten": replace(
            after,
            slots=[
                {**s, "version": s["version"] + 1} if s["call_id"] == target else s
                for s in after.slots
            ],
        ),
        "unauthorized field": replace(
            after, calls={**after.calls, target: {**new, "fence": new["fence"] + 1}}
        ),
    }
    for name, snapshot in negative.items():
        faults: list[str] = []
        _i3(before, snapshot, name, faults, resolving=False)
        assert any(fault.startswith("I3") for fault in faults), name


def test_a_live_uncertain_wire_veto_rewinds_and_closes_only_its_work(
    report_world: ReportWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = report_world
    recorder, emit = _report(world, monkeypatch, Reply(status=401))
    mod = sitfis_support.sitfis()
    wire, claim = mod._wire_report_id, call_protocol.claim
    vetoed: list[tuple[UUID, UUID, UUID]] = []

    def retry_at_next_instant(tenant: UUID, call: UUID) -> Claim | None:
        world.clock.advance(seconds=1)
        return claim(tenant, call)

    def wire_report(dispatch: Dispatch) -> UUID | None:
        report: object = wire(dispatch)
        assert report is None or isinstance(report, UUID)
        if dispatch.receipt.attempt_number == 2 and not vetoed:
            ticket = dispatch.claim
            assert report is not None
            _expire_grant(ticket)
            assert call_protocol.claim(ticket.tenant_id, ticket.call_id) is None
            mod._receive(
                world.tenant_id,
                report,
                ticket.call_id,
                mod.SitfisReply(
                    received_at=world.clock.now(), wait=timedelta(minutes=5)
                ),
            )
            vetoed.append((ticket.call_id, ticket.owner, report))
            recorder.capture("veto", "before rewind")
        return report

    monkeypatch.setattr(call_protocol, "claim", retry_at_next_instant)
    monkeypatch.setattr(mod, "_wire_report_id", wire_report)
    locks = LockRecorder()
    locks.watch(monkeypatch, mod, "abort_unopened")
    assert recorder.run("emit", emit) == "aguardando"
    [(target, owner, report)] = vetoed
    before = next(s for s in recorder.trace if s.kind == "veto")
    after = recorder.trace[-1]
    old, new = before.calls[target], after.calls[target]
    assert (old["state"], new["state"]) == (CallState.UNCERTAIN, CallState.RETRY)
    assert (old["attempts"], new["attempts"]) == (2, 1)
    assert old["lease_owner"] == owner
    assert (new["lease_owner"], new["lease_until"]) == (None, None)
    assert before.owned == {CLIENT_UNCERTAIN}
    assert after.owned == {CLIENT_RESOLVED}
    [aborted] = locks.calls["abort_unopened"]
    assert conform(aborted) == []
    assert {k for k in old if old[k] != new[k]} == LIVE_REWIND
    [(task, args, kwargs, eta, countdown)] = after.queued
    assert task == sitfis_tasks.advance_situation_report_task.name
    assert args == (str(world.tenant_id), str(report))
    assert (kwargs, eta, countdown) == (
        {},
        world.clock.now() + timedelta(minutes=5),
        None,
    )
    assert_call_invariants(
        recorder.trace,
        passes=[("returned", "aguardando")],
        sends=1,
        queued={0: after.queued},
    )
    _reject_veto_counterfactuals(before, after, target, owner)


def _die_finalizing(
    monkeypatch: pytest.MonkeyPatch, *, firm: bool, restored: bool
) -> None:
    """The worker dies right after finalizing the call's last result, any reply but
    a first 401; or right before (`restored`), so the journal restores it."""
    module, name = (
        (firm_calls, "firm_finalize") if firm else (call_protocol, "finalize")
    )
    real, seen = getattr(module, name), list[object]()

    def finalized(ticket: object, result: CallResult, *rest: object) -> bool:
        last = result.http_status != 401 or bool(seen)
        seen.append(result)
        if last and restored:
            raise SystemExit
        done = bool(real(ticket, result, *rest))
        if last:
            raise SystemExit
        return done

    monkeypatch.setattr(module, name, finalized)


TWICE: Final = (Reply(status=401), Reply(status=401))
# The second 401's work: an issue where the client has no open cycle, else an
# exception on it (`raise_problem`); the firm's for the termo (scope C3).
AUTH_WORK: Final = {
    "page": "issue:autenticacao_serpro_recusada:aberta",
    "receipt": "issue:autenticacao_serpro_recusada:aberta",
    "guide": AUTH_FAILED,
    "sitfis": AUTH_FAILED,
}
DIED: Final = {
    # case: (caller, its replies, whether the journal restores the last, the work)
    **{
        f"{caller} {how}": (caller, TWICE, how == "restored", work)
        for caller, work in AUTH_WORK.items()
        for how in ("finalized", "restored")
    },
    "termo 401 twice": (
        "termo",
        TWICE,
        False,
        "firm-issue:autenticacao_serpro_recusada:aberta",
    ),
    "termo 403": (
        "termo",
        (pagtoweb_support.denied(code=TERMO_403),),
        False,
        FIRM_ISSUE,
    ),
}


@pytest.mark.parametrize("case", sorted(DIED))
def test_a_worker_dying_at_its_last_result_leaves_it_owned(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    # Given a call answered 401 twice, or the termo's answered 403, whose worker
    # dies right after finalizing that last result, or right before, so that the
    # journal restores it (C3; the firm hook's window, :2270).
    caller, replies, restored, work = DIED[case]
    fixture, drive = DRIVERS[caller]
    world = request.getfixturevalue(fixture)
    if caller == "guide":
        recorder, emit = drive(world, monkeypatch, *replies)
    else:
        recorder, emit = drive(world, monkeypatch, replies[0])
        world.script(*replies[1:])
    _die_finalizing(monkeypatch, firm=caller == "termo", restored=restored)
    recorder.run("emit", emit)
    # When the journal is replayed after a restore.
    recorder.run("replay", _replay)
    recorder.settle()
    # Then that result was owned once, in the transaction that recorded it.
    assert_call_invariants(
        recorder.trace,
        passes=[("raised", "SystemExit", ""), ("returned", int(restored))],
        sends=len(replies),
        owned=frozenset({work}),
    )


LATE: Final = {
    # case: (caller, the 403's code, or "" for a 401, whether its owner was decided
    # after its dispatch, and how the reply comes late)
    "page lapsed": ("page", CLIENT_403, False, "lapsed"),
    "page lapsed, re-verified": ("page", CLIENT_403, True, "lapsed"),
    "receipt superseded": ("receipt", CLIENT_403, False, "superseded"),
    "receipt moved on": ("receipt", CLIENT_403, False, "moved on"),
    "receipt lapsed, a 401": ("receipt", "", False, "lapsed"),
    "guide lapsed": ("guide", PLATFORM_403, False, "lapsed"),
    "sitfis lapsed": ("sitfis", TERMO_403, False, "lapsed"),
    "termo lapsed": ("termo", TERMO_403, False, "lapsed"),
    "termo superseded": ("termo", PLATFORM_403, False, "superseded"),
    "termo moved on": ("termo", TERMO_403, False, "moved on"),
}


@pytest.mark.parametrize("case", sorted(LATE))
def test_a_late_403_is_owned_by_its_cause(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    # Given a caller's 403, or a 401, whose claim a restore superseded, whose lease
    # lapsed, or whose call a claim quarantined before it finalized (C4); in one
    # row its owner was decided after its dispatch (C2).
    caller, code, decided, late = LATE[case]
    fixture, drive = DRIVERS[caller]
    world = request.getfixturevalue(fixture)
    reply = pagtoweb_support.denied(code=code) if code else Reply(status=401)
    recorder, emit = drive(world, monkeypatch, reply)
    # A 401 has no owner: the client's authority stands, as after a decision.
    decide, stands = DECISIONS[code or CLIENT_403]
    firm, chosen = caller == "termo", (lambda: decide(world)) if decided else None
    _at_the_403(monkeypatch, firm=firm, decide=chosen, restored=False, late=late)
    ended = recorder.run("emit", emit)
    recorder.settle()
    # Then a 403 was owned by its cause unless decided after its dispatch, and the
    # call stays uncertain, owned as such.
    assert stands(world) is (decided or not code)
    work = {f"{'firm-' * firm}issue:chamada_provedor_incerta:aberta"}
    if code == TERMO_403:
        work.add(FIRM_ISSUE)
    # Each caller's own end: a consultation or a guide outcome reads uncertain.
    end = {
        "receipt": (recorder.trace[-1].target, CallState.UNCERTAIN),
        "sitfis": ("aguardando",),
        "termo": (CallState.UNCERTAIN,),
    }.get(caller, (ended,))
    # A report queues its own continuation after an uncertain emission.
    queued = next(snap for snap in recorder.trace if snap.kind == "pass").queued
    task = sitfis_tasks.advance_situation_report_task.name
    assert [entry[0] for entry in queued] == [task] * (caller == "sitfis")
    assert_call_invariants(
        recorder.trace,
        passes=[("returned", *end)],
        sends=1,
        owned=frozenset(work),
        queued={0: queued},
    )


def _termo_outcomes(call: FirmProviderCall) -> list[str]:
    sent = call.authorization
    return list(
        FirmAuthorization.objects.filter(
            signed_document_id=sent.signed_document_id, submitted_at=sent.submitted_at
        )
        .order_by("created_at", "pk")
        .values_list("status", flat=True)
    )


def _firm_slots(snap: Snapshot, call_id: UUID) -> list[tuple[int, str, int]]:
    return sorted(
        (s["attempt_number"], s["state"], s["microbrl"])
        for s in snap.slots
        if s["call_id"] == call_id
    )


def _one_firm_issue(
    world: World, call_id: UUID, reason: str, state: str = "aberta"
) -> UUID:
    issues = list(FirmIntegrationIssue.objects.all())
    assert [
        (i.connection_id, i.reason, i.state, i.owner_id, i.call_id, i.evidence_refs)
        for i in issues
    ] == [
        (
            world.termo.connection.pk,
            reason,
            state,
            world.termo.actor.pk,
            call_id,
            [str(call_id)],
        )
    ]
    [issue] = issues
    assert (
        Event.objects.filter(
            action="integrations.firm_issue_opened", object_id=str(issue.pk)
        ).count()
        == 1
    )
    return issue.pk


@pytest.mark.parametrize("accepted", [False, True], ids=["twice", "then-accepted"])
def test_a_renewal_401_does_not_refuse_the_termo(
    world: World, monkeypatch: pytest.MonkeyPatch, accepted: bool
) -> None:
    tenant, connection = world.termo.tenant.pk, world.termo.connection.pk
    with tenant_context(tenant):
        prior = termo_head(connection)
        assert prior is not None
        assert termo_in_force(connection, timezone.localdate())
    recorder, submit = _termo(world, monkeypatch, TWICE[0])
    world.script(pagtoweb_support.termo_reply() if accepted else TWICE[1])

    end = CallState.SUCCESS if accepted else CallState.FAILED
    assert recorder.run("submit", submit) == end
    final = recorder.trace[-1]
    target = final.target
    assert target is not None
    http, code = (200, "serpro_http_200") if accepted else (401, "serpro_401")
    assert _observed(final) == [FIRST_401, (2, "result", end, http, code)]
    assert _firm_slots(final, target) == [(1, "released", 0), (2, "released", 0)]
    assert len(world.sent("/Apoiar")) == 2
    with tenant_context(tenant):
        call = FirmProviderCall.objects.get(pk=target)
        head = termo_head(connection)
        assert head is not None
        if accepted:
            assert head.submitted_at == call.authorization.submitted_at
            assert _termo_outcomes(call) == ["enviado", "aceito"]
        else:
            assert head == prior
            assert _termo_outcomes(call) == ["enviado"]
        assert termo_in_force(connection, timezone.localdate())
        owned = None if accepted else _one_firm_issue(world, call.pk, FIRM_AUTH_FAILED)
    for _ in range(2):
        open_exceptions_for_tenant(tenant)
        with tenant_context(tenant):
            if owned is None:
                assert not FirmIntegrationIssue.objects.exists()
            else:
                assert _one_firm_issue(world, target, FIRM_AUTH_FAILED) == owned
            assert termo_head(connection) == head
    recorder.settle()
    work = (
        frozenset()
        if accepted
        else frozenset({f"firm-issue:{FIRM_AUTH_FAILED}:aberta"})
    )
    assert_call_invariants(
        recorder.trace, passes=[("returned", end)], sends=2, owned=work
    )


def test_an_encoding_refused_401_does_not_refuse_the_termo(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant, connection = world.termo.tenant.pk, world.termo.connection.pk
    with tenant_context(tenant):
        prior = termo_head(connection)
        assert prior is not None
        assert termo_in_force(connection, timezone.localdate())
    # The transport refuses the encoding, not a verified complete 401.
    invalid = Reply(status=401, headers=(("Content-Encoding", "gzip"),))
    recorder, submit = _termo(world, monkeypatch, invalid)
    assert recorder.run("submit", submit) == CallState.FAILED
    recorder.settle()
    assert _observed(recorder.trace[-1]) == [
        (1, "result", CallState.FAILED, 401, "codificacao_nao_permitida"),
    ]
    target = recorder.trace[-1].target
    assert target is not None
    assert _firm_slots(recorder.trace[-1], target) == [(1, "released", 0)]
    with tenant_context(tenant):
        call = FirmProviderCall.objects.get(pk=target)
        assert _termo_outcomes(call) == ["enviado"]
        assert termo_head(connection) == prior
        assert termo_in_force(connection, timezone.localdate())
        assert not FirmIntegrationIssue.objects.exists()
    assert_call_invariants(
        recorder.trace, passes=[("returned", CallState.FAILED)], sends=1
    )
    # The unverified reply did not decide the termo. The real daily owns the
    # sent submission as uncertain while the accepted termo stays in force.
    issue = None
    for _ in range(2):
        open_exceptions_for_tenant(tenant)
        with tenant_context(tenant):
            opened = _one_firm_issue(world, target, UNCERTAIN)
            assert issue is None or opened == issue
            issue = opened
            assert termo_head(connection) == prior
            assert termo_in_force(connection, timezone.localdate())
    assert len(world.sent("/Apoiar")) == 1


def test_a_refused_renewal_retry_leaves_no_uncertain_termo_work(
    world: World, monkeypatch: pytest.MonkeyPatch, settings: SettingsWrapper
) -> None:
    tenant, connection = world.termo.tenant.pk, world.termo.connection.pk
    # Move the version before the real retry claim; the first send is unaffected.
    _refuse_the_retry(monkeypatch, settings, "moved", (firm_calls, "firm_claim"))
    with tenant_context(tenant):
        prior = termo_head(connection)
        assert prior is not None
        assert termo_in_force(connection, timezone.localdate())
    recorder, submit = _termo(world, monkeypatch, TWICE[0])
    recorder.run("submit", submit)
    recorder.settle()
    before_lapse = recorder.trace[-1]
    target = before_lapse.target
    assert target is not None
    refused = ("raised", "AdmissionDeniedError", CallState.AUTHORITY)
    assert recorder.trace[-2].outcome == refused
    assert _observed(before_lapse) == [FIRST_401]
    assert len(world.sent("/Apoiar")) == 1
    assert _firm_slots(before_lapse, target) == [(1, "released", 0)]
    [sent] = [s.calls[target] for s in recorder.trace if s.kind == "send"]
    with tenant_context(tenant):
        call = FirmProviderCall.objects.get(pk=target)
        assert (call.state, call.attempts, call.fence) == (CallState.RETRY, 1, 1)
        current = ProviderConnection.objects.get(pk=connection)
        assert current.version == call.connection_version + 1
        assert call.lease_until == sent["lease_until"]
        assert _termo_outcomes(call) == ["enviado"]
        assert not FirmIntegrationIssue.objects.exists()
        FirmProviderCall.objects.filter(pk=target).update(
            lease_until=timezone.now() - timedelta(seconds=1)
        )
    for _ in range(2):
        open_exceptions_for_tenant(tenant)
        with tenant_context(tenant):
            assert not FirmIntegrationIssue.objects.exists()
            assert termo_head(connection) == prior
            assert termo_in_force(connection, timezone.localdate())
    # Judge the live pass, not a fabricated continuation after the cut's lease lapse.
    assert_call_invariants(recorder.trace, passes=[refused], sends=1)


@pytest.mark.parametrize("worker_dies", [False, True], ids=["finalized", "late-first"])
def test_a_started_renewal_retry_with_a_lost_reply_is_still_owned(
    world: World, monkeypatch: pytest.MonkeyPatch, worker_dies: bool
) -> None:
    tenant = world.termo.tenant.pk
    recorder, submit = _termo(world, monkeypatch, TWICE[0])
    world.script(Reply(status=401, body=b"longer-than-chunk", chunks=(b"x",)))
    finalize = firm_calls.firm_finalize
    seen: list[tuple[FirmClaim, CallResult]] = []

    def through_wire(ticket: FirmClaim, result: CallResult) -> bool:
        seen.append((ticket, result))
        if worker_dies and result.state == CallState.UNCERTAIN:
            raise SystemExit
        return finalize(ticket, result)

    monkeypatch.setattr(firm_calls, "firm_finalize", through_wire)
    recorder.run("submit", submit)
    recorder.settle()
    [(first, proof), (second, lost)] = seen
    assert (lost.state, lost.http_status) == (CallState.UNCERTAIN, None)
    assert len(world.sent("/Apoiar")) == 2
    target = second.call_id
    owned = None
    if worker_dies:
        # The old worker's real receipt is appended as late when the retry owns
        # the fence; even as attempt 2 it is not the retry's result.
        assert not finalize(first, proof)
        with tenant_context(tenant):
            call = FirmProviderCall.objects.get(pk=target)
            assert (call.state, call.attempts, call.http_status) == (
                CallState.STARTED,
                2,
                401,
            )
            assert not FirmIntegrationIssue.objects.exists()
            FirmProviderCall.objects.filter(pk=target).update(
                lease_until=timezone.now() - timedelta(seconds=1)
            )
        recorder.capture("after-lease", "late observation")
        assert _observed(recorder.trace[-1]) == [
            FIRST_401,
            (2, "late", CallState.FAILED, 401, "serpro_401"),
        ]
    else:
        with tenant_context(tenant):
            owned = _one_firm_issue(world, target, UNCERTAIN)
    for _ in range(2):
        open_exceptions_for_tenant(tenant)
        with tenant_context(tenant):
            issue_id = _one_firm_issue(world, target, UNCERTAIN)
        assert owned is None or issue_id == owned
        owned = issue_id
    ended = (
        ("raised", "SystemExit", "")
        if worker_dies
        else ("returned", CallState.UNCERTAIN)
    )
    assert_call_invariants(
        recorder.trace,
        passes=[ended],
        sends=2,
        owned=frozenset({f"firm-issue:{UNCERTAIN}:aberta"}),
    )


@pytest.mark.parametrize(
    "decision", ["before-finalize", "before-consumer", "undecided"]
)
def test_a_live_019_does_not_reopen_work_after_a_newer_termo(
    world: World, monkeypatch: pytest.MonkeyPatch, decision: str
) -> None:
    tenant, connection = world.termo.tenant.pk, world.termo.connection.pk
    recorder, submit = _termo(
        world, monkeypatch, pagtoweb_support.denied(code=TERMO_403)
    )
    if decision == "before-finalize":
        _at_the_403(
            monkeypatch, firm=True, decide=lambda: _accept(world), restored=False
        )
    if decision == "before-consumer":
        perform = firm_calls.firm_perform

        def after_finalize(
            ticket: FirmClaim, adapter: firm_calls.FirmAdapter
        ) -> CallResult:
            result = perform(ticket, adapter)
            if result.provider_code == TERMO_403:
                with tenant_context(tenant):
                    _one_firm_issue(world, ticket.call_id, PROC_MISSING)
                _accept(world)
            return result

        monkeypatch.setattr(termo_writer, "firm_perform", after_finalize)

    assert recorder.run("submit", submit) == CallState.DENIED
    recorder.settle()
    target = recorder.trace[-1].target
    assert target is not None
    assert _observed(recorder.trace[-1]) == [
        (1, "result", CallState.DENIED, 403, TERMO_403)
    ]
    decided = decision != "undecided"
    assert len(world.sent("/Apoiar")) == 1 + decided
    owned: frozenset[str] = frozenset()
    with tenant_context(tenant):
        old = FirmProviderCall.objects.get(pk=target)
        assert _termo_outcomes(old) == ["enviado", "recusado"]
        head = termo_head(connection)
        assert head is not None
        if decided:
            assert old.dispatch_started_at is not None
            assert head.status == "aceito"
            assert head.created_at > old.dispatch_started_at
            assert not FirmIntegrationIssue.objects.filter(
                state__in=ACTIVE_STATES
            ).exists()
            assert firm_block(ProviderConnection.objects.get(pk=connection)) == ""
            if decision == "before-consumer":
                issue = _one_firm_issue(world, target, PROC_MISSING, "resolvida")
                assert (
                    Event.objects.filter(
                        action="integrations.firm_issue_resolved", object_id=str(issue)
                    ).count()
                    == 1
                )
                owned = frozenset({f"firm-issue:{PROC_MISSING}:resolvida"})
        else:
            assert head.submitted_at == old.authorization.submitted_at
            assert head.status == "recusado"
            _one_firm_issue(world, target, PROC_MISSING)
            owned = frozenset({FIRM_ISSUE})
    assert_call_invariants(
        recorder.trace, passes=[("returned", CallState.DENIED)], sends=1, owned=owned
    )


FIRM_UNCERTAIN: Final = f"firm-issue:{UNCERTAIN}:aberta"
OPENED: Final = "integrations.firm_issue_opened"
RESOLVED: Final = "integrations.firm_issue_resolved"
TERMO_WORKER_DIED: Final = ("raised", "SystemExit", "")


def _lose_termo_reply(world: World, monkeypatch: pytest.MonkeyPatch) -> UUID:
    with monkeypatch.context() as setup:
        recorder, submit = _termo(world, setup, Reply(reset=True))
        assert recorder.run("send", submit) == CallState.UNCERTAIN
        recorder.settle()
    target = recorder.trace[-1].target
    assert target is not None
    assert_call_invariants(
        recorder.trace,
        passes=[("returned", CallState.UNCERTAIN)],
        sends=1,
        owned=frozenset({FIRM_UNCERTAIN}),
    )
    return target


def _expire_firm_lease(tenant: UUID, call: UUID) -> None:
    with tenant_context(tenant):
        FirmProviderCall.objects.filter(pk=call).update(
            lease_until=timezone.now() - timedelta(seconds=1)
        )


@pytest.mark.parametrize("gate", ["claim", "dispatch", "live", "convergence"])
def test_an_unopened_termo_lease_cannot_own_uncertainty(
    world: World, monkeypatch: pytest.MonkeyPatch, gate: str
) -> None:
    tenant = world.termo.tenant.pk
    cited = _lose_termo_reply(world, monkeypatch) if gate == "convergence" else None
    with tenant_context(tenant):
        before = list(FirmIntegrationIssue.objects.values())
    sends = len(world.sent("/Apoiar"))
    recorder, submit = _termo(world, monkeypatch, Reply(reset=True))

    def cut(ticket: FirmClaim, _: firm_calls.FirmAdapter) -> CallResult:
        if gate != "live":
            _expire_firm_lease(tenant, ticket.call_id)
        if gate == "dispatch":
            firm_calls.firm_begin_io(ticket)
            pytest.fail("the expired claim was allowed to dispatch")
        assert firm_calls.firm_claim(tenant, ticket.call_id) is None
        raise SystemExit

    monkeypatch.setattr(termo_writer, "firm_perform", cut)
    recorder.run("lease", submit)
    recorder.settle()
    settled = recorder.trace[-1]
    target = settled.target
    assert target is not None
    assert _observed(settled) == []
    assert len(world.sent("/Apoiar")) == sends
    kept = gate == "live"
    assert (
        settled.calls[target]["state"],
        settled.calls[target]["attempts"],
        settled.calls[target]["dispatch_started_at"],
    ) == (CallState.CLAIMED if kept else CallState.UNCERTAIN, 0, None)
    assert _firm_slots(settled, target) == [(1, "reserved" if kept else "released", 0)]
    # Check the live owner before daily, and convergence again after daily.
    for repeat in range(3):
        if repeat:
            open_exceptions_for_tenant(tenant)
        with tenant_context(tenant):
            assert list(FirmIntegrationIssue.objects.values()) == before
            assert Event.objects.filter(action=OPENED).count() == (cited is not None)
    expected = (
        ("raised", "StaleClaimError", "") if gate == "dispatch" else TERMO_WORKER_DIED
    )
    assert_call_invariants(recorder.trace, passes=[expected], sends=0)


@pytest.mark.parametrize("decision", ["newer-acceptance", "no-decision"])
def test_lapsed_started_termo_respects_a_newer_acceptance(
    world: World, monkeypatch: pytest.MonkeyPatch, decision: str
) -> None:
    tenant, connection = world.termo.tenant.pk, world.termo.connection.pk
    recorder, submit = _termo(world, monkeypatch, Reply(reset=True))
    finalize = firm_calls.firm_finalize

    def after_send(ticket: FirmClaim, result: CallResult) -> bool:
        if result.state == CallState.UNCERTAIN:
            if decision == "newer-acceptance":
                _accept(world)
                with tenant_context(tenant):
                    assert not FirmIntegrationIssue.objects.exists()
            _expire_firm_lease(tenant, ticket.call_id)
        return finalize(ticket, result)

    monkeypatch.setattr(firm_calls, "firm_finalize", after_send)
    assert recorder.run("send", submit) == CallState.UNCERTAIN
    recorder.settle()
    ended = recorder.trace[-1]
    target = ended.target
    assert target is not None
    [(attempt_no, observation, state, status, _)] = _observed(ended)
    assert (attempt_no, observation, state, status) == (
        1,
        "late",
        CallState.UNCERTAIN,
        None,
    )
    assert _firm_slots(ended, target) == [(1, "released", 0)]
    decided = decision == "newer-acceptance"
    assert len(world.sent("/Apoiar")) == 1 + decided
    with tenant_context(tenant):
        call = FirmProviderCall.objects.get(pk=target)
        head = termo_head(connection)
        assert head is not None
        assert head.status == "aceito"
        assert (head.submitted_at > call.authorization.submitted_at) is decided
        assert (call.state, call.attempts) == (CallState.UNCERTAIN, 1)
        assert _termo_outcomes(call) == ["enviado"]
    for repeat in range(3):
        if repeat:
            open_exceptions_for_tenant(tenant)
        with tenant_context(tenant):
            if decided:
                assert not FirmIntegrationIssue.objects.exists()
            else:
                _one_firm_issue(world, target, UNCERTAIN)
    assert_call_invariants(
        recorder.trace,
        passes=[("returned", CallState.UNCERTAIN)],
        sends=1,
        owned=frozenset() if decided else frozenset({FIRM_UNCERTAIN}),
    )


@pytest.mark.parametrize("later_evidence", [False, True], ids=["resolve", "keep-newer"])
def test_acceptance_resolves_only_superseded_uncertain_work(
    world: World, monkeypatch: pytest.MonkeyPatch, later_evidence: bool
) -> None:
    tenant, connection = world.termo.tenant.pk, world.termo.connection.pk
    target = _lose_termo_reply(world, monkeypatch)
    with tenant_context(tenant):
        issue = _one_firm_issue(world, target, UNCERTAIN)
        call = FirmProviderCall.objects.get(pk=target)
        version = FirmIntegrationIssue.objects.get(pk=issue).version
    with monkeypatch.context() as unrelated:
        auth_recorder, twice = _termo(world, unrelated, TWICE[0])
        world.script(TWICE[1])
        assert auth_recorder.run("refused", twice) == CallState.FAILED
        assert_call_invariants(
            auth_recorder.trace,
            passes=[("returned", CallState.FAILED)],
            sends=2,
            owned=frozenset({f"firm-issue:{FIRM_AUTH_FAILED}:aberta"}),
        )
    with tenant_context(tenant):
        auth_issue = FirmIntegrationIssue.objects.filter(reason=FIRM_AUTH_FAILED)
        untouched = auth_issue.values().get()

    later: list[UUID] = []
    if later_evidence:
        perform = firm_calls.firm_perform

        def accept_after_newer_unknown(
            ticket: FirmClaim, adapter: firm_calls.FirmAdapter
        ) -> CallResult:
            result = perform(ticket, adapter)
            if result.state == CallState.SUCCESS:
                later.append(_lose_termo_reply(world, monkeypatch))
            return result

        monkeypatch.setattr(termo_writer, "firm_perform", accept_after_newer_unknown)

    # Judge the repair as a separate pass over the same immutable old call.
    recorder = Recorder(monkeypatch, tenant, lambda: call.request_key, lambda: {target})
    recorder.run("accept", lambda: _accept(world))
    recorder.settle()
    assert recorder.trace[-2].outcome == ("returned", None)
    want = "aberta" if later_evidence else "resolvida"
    for repeat in range(3):
        if repeat:
            open_exceptions_for_tenant(tenant)
        with tenant_context(tenant):
            head = termo_head(connection)
            assert head is not None
            assert head.status == "aceito"
            assert call.authorization.submitted_at < head.submitted_at
            if later_evidence:
                [newer] = later
                sent = FirmProviderCall.objects.get(pk=newer).authorization
                assert head.submitted_at < sent.submitted_at < head.created_at
            current = FirmIntegrationIssue.objects.get(pk=issue)
            assert current.state == want
            assert current.call_id == target
            assert current.evidence_refs == [str(pk) for pk in (target, *later)]
            assert current.version == version + 1
            assert FirmIntegrationIssue.objects.count() == 2
            assert auth_issue.values().get() == untouched
            assert list(
                Event.objects.filter(action=RESOLVED, object_id=str(issue)).values_list(
                    "metadata", flat=True
                )
            ) == ([] if later_evidence else [{"authorization": str(head.pk)}])
            assert (
                Event.objects.filter(action=OPENED, object_id=str(issue)).count() == 1
            )
    assert_call_invariants(
        recorder.trace,
        passes=[("returned", None)],
        sends=0,
        owned=frozenset({f"firm-issue:{UNCERTAIN}:{want}"}),
    )


def _record_worker_lost_before_acceptance(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> Recorder:
    # The call finished, but its worker died before committing the termo outcome.
    recorder, submit = _termo(world, monkeypatch, pagtoweb_support.termo_reply())
    perform = firm_calls.firm_perform

    def die(ticket: FirmClaim, adapter: firm_calls.FirmAdapter) -> CallResult:
        assert perform(ticket, adapter).state == CallState.SUCCESS
        raise SystemExit

    monkeypatch.setattr(termo_writer, "firm_perform", die)
    recorder.run("worker dies", submit)
    target = recorder.trace[-1].target
    assert target is not None
    assert recorder.trace[-1].calls[target]["state"] == CallState.SUCCESS
    assert_call_invariants(recorder.trace, passes=[TERMO_WORKER_DIED], sends=1)
    return recorder


@pytest.mark.parametrize(
    "sent", [False, True], ids=["missing-only", "with-uncertainty"]
)
def test_the_real_daily_opens_termo_work_in_lock_order(
    world: World, monkeypatch: pytest.MonkeyPatch, sent: bool
) -> None:
    tenant, connection = world.termo.tenant.pk, world.termo.connection.pk
    with tenant_context(tenant):
        head = termo_head(connection)
        assert head is not None
        assert head.valid_until is not None
        tomorrow = head.valid_until + timedelta(days=1)

    target = None
    recorder = None
    start = 0
    if sent:
        recorder = _record_worker_lost_before_acceptance(world, monkeypatch)
        target = recorder.trace[-1].target
        assert target is not None
        start = len(recorder.trace)
        recorder.capture("seed", "before daily")
    with tenant_context(tenant):
        assert not FirmIntegrationIssue.objects.exists()

    monkeypatch.setattr(timezone, "localdate", lambda: tomorrow)
    issue_relation = FirmIntegrationIssue._meta.db_table
    prior = None
    for repeat in range(2):
        with LockRecorder().transactions() as found:
            if recorder is not None and not repeat:
                counts = recorder.run(
                    "daily", lambda: open_exceptions_for_tenant(tenant)
                )
            else:
                counts = open_exceptions_for_tenant(tenant)
        assert counts == {"evaluated": 0, "skipped_no_owner": 0}
        [phase] = [
            tx for tx in found if any(lock.table == issue_relation for lock in tx)
        ]
        with tenant_context(tenant):
            issues = FirmIntegrationIssue.objects.order_by("reason")
            want: list[tuple[str, UUID | None, list[str]]] = [
                (PROC_MISSING, None, [str(head.pk)])
            ]
            if sent:
                want.append((UNCERTAIN, target, [str(target)]))
            assert (
                list(issues.values_list("reason", "call_id", "evidence_refs")) == want
            )
            snapshot = list(issues.values())
            assert prior is None or snapshot == prior
            prior = snapshot
            opened = list(
                Event.objects.filter(action=OPENED).values_list("object_id", flat=True)
            )
            assert sorted(opened) == sorted(str(i.pk) for i in issues)
        assert sum(
            lock.mode == "INSERT" for lock in phase if lock.table == issue_relation
        ) == (0 if repeat else 1 + sent)
        daily_faults = [fault for tx in found for fault in conform(tx)]
        assert not daily_faults, "\n".join(daily_faults)
        assert [lock.position for lock in phase if lock.table == issue_relation] == (
            ([8, 11] if repeat else [8, 8, 11, 11])
            if sent
            else ([8] if repeat else [8, 8])
        )
        parents = [
            (lock.position, lock.mode, lock.row) for lock in phase if not lock.via
        ]
        expected = [(1, "SHARE", str(tenant)), (2, "SHARE", str(connection))]
        if sent:
            expected.append((4, "KEY SHARE", str(target)))
        assert parents[: len(expected)] == expected
    if recorder is not None:
        recorder.settle()
        assert_call_invariants(
            recorder.trace[start:],
            passes=[("returned", counts)],
            sends=0,
            owned=frozenset({FIRM_UNCERTAIN}),
        )


# The published reason string: these witnesses collect before its registry entry.
UNISSUED: Final = "comprovante_nao_emitido"
RECEIPT_WORK: Final = f"issue:{UNISSUED}:aberta"
WORK: Final = ("pk", "state", "service", "evidence_refs", "owner_id", "review_on")
RECEIPT_EXCEPTION: Final = f"exception:{UNISSUED}:aberta"
EXCEPTION: Final = ("pk", "cycle_id", "subject_ref", "owner_id", "review_on", "state")


def _payment(world: World, number: str) -> UUID:
    with tenant_context(world.termo.tenant.pk):
        payments_of = FederalPayment.objects.filter(client=world.termo.client)
        return payments_of.get(numero_documento=number).pk


def _receipt_work(world: World) -> list[tuple[Any, ...]]:
    with tenant_context(world.termo.tenant.pk):
        rows = IntegrationIssue.objects.filter(
            client=world.termo.client, reason=UNISSUED
        )
        fields = (*WORK, "version", "updated_at")
        return list(rows.order_by("created_at", "pk").values_list(*fields))


def _lapses(
    world: World, monkeypatch: pytest.MonkeyPatch, number: str, count: int
) -> tuple[Recorder, Callable[[], object]]:
    recorder, emit = _receipt(world, monkeypatch, number=number)
    for _ in range(count):
        lapsed = _receipt_grant(recorder, emit, monkeypatch)
        _expire_grant(lapsed)
        _present_lapse(lapsed, "claim")
    return recorder, emit


def _budget_modes() -> list[str]:
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT mode FROM pg_locks WHERE pid = pg_backend_pid() AND granted"
            " AND locktype = 'advisory' AND classid = 0 AND objid = %s",
            [BUDGET_LOCK],
        )
        return [mode for (mode,) in cursor.fetchall()]


@contextmanager
def _budget_at_work() -> Iterator[list[tuple[str, list[str]]]]:
    """Budget modes on the writer immediately before locking or writing work."""
    held: list[tuple[str, list[str]]] = []
    tables = (IntegrationIssue, ServiceCycle, CycleException, ExceptionInternal)
    table = "|".join(re.escape(model._meta.db_table) for model in tables)
    work = rf'^((INSERT INTO|UPDATE) "({table})"|SELECT .* FROM "({table})" .*FOR UP)'  # noqa: S608

    def spy(execute: Callable[..., object], sql: str, *rest: Any) -> object:  # noqa: ANN401
        if matched := re.match(work, sql):
            held.append((matched[3] or matched[4], _budget_modes()))
        return execute(sql, *rest)

    with connection.execute_wrapper(spy):
        yield held


def _lapse_in_admission(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    held: list[list[str]] = []
    admit, now = call_state.admit, timezone.now

    def admitted(*args: Any) -> None:  # noqa: ANN401
        admit(*args)
        held.append(_budget_modes())
        monkeypatch.setattr(timezone, "now", lambda: now() + timedelta(minutes=3))

    monkeypatch.setattr(call_state, "admit", admitted)
    return held


def _first_item(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> tuple[tuple[Any, ...], UUID]:
    _lapses(world, monkeypatch, "DAS000000000046", 3)
    payment = _payment(world, "DAS000000000046")
    key = payments.receipt_request_key(payment)
    other = _member(world.termo, "revisora@example.test", "staff_accountant")
    with tenant_context(world.termo.tenant.pk):
        call = ProviderCall.objects.get(client=world.termo.client, request_key=key)
        pair = [str(call.pk), str(payment)]
        # P1's real item, or on a parent without the owner its exact stored pair.
        item, _ = IntegrationIssue.objects.get_or_create(
            client=world.termo.client,
            reason=UNISSUED,
            service="SP-COMP",
            state__in=("aberta", "em_tratamento"),
            defaults={
                "tenant": world.termo.tenant,
                "owner": world.termo.actor,
                "review_on": timezone.localdate(),
                "evidence_refs": pair,
            },
        )
        review = timezone.localdate() + timedelta(days=9)
        IntegrationIssue.objects.filter(pk=item.pk).update(
            owner=other, state="em_tratamento", review_on=review
        )
    first = _receipt_work(world)
    assert (call.state, [row[3] for row in first]) == (CallState.FAILED, [pair])
    return first[0], call.pk


def _remove_seats(**where: Any) -> None:  # noqa: ANN401
    # PLATFORM_QUERY_OK: the platform admin deletes these synthetic firm seats.
    seats = MembershipAdmin(Membership, admin.site)
    for seat in Membership.objects.filter(client__isnull=True, **where):
        seats.delete_model(RequestFactory().post("/"), seat)


def _responsible(world: World, *, seated: bool) -> Any:  # noqa: ANN401
    t, c = world.termo.tenant, world.termo.client
    who = _member(world.termo, f"r{int(seated)}@example.test", "staff_accountant")
    with tenant_context(t.pk):
        Engagement.objects.create(
            tenant=t,
            client=c,
            service_kind="mei_mensal",
            starts_on=timezone.localdate().replace(day=1),
            responsible=who,
            provenance="staff_entry",
        )
    # PLATFORM_QUERY_OK: a portal seat in this firm is not a firm seat.
    Membership.objects.create(tenant=t, user=who, role="client_collaborator", client=c)
    if not seated:
        _remove_seats(user=who)
    return who


def _receipt_exceptions(world: World) -> list[tuple[Any, ...]]:
    """The client's receipt exceptions: version, internal row, refs and action."""
    with tenant_context(world.termo.tenant.pk):
        rows = ExceptionInternal.objects.filter(
            exception__client=world.termo.client, exception__reason_code=UNISSUED
        ).order_by("exception__created_at", "pk")
        fields = [f"exception__{f}" for f in (*EXCEPTION, "version")]
        return list(rows.values_list(*fields, "pk", "evidence_refs", "next_action"))


def _issues(world: World) -> list[tuple[Any, ...]]:
    """The client's issues: scope, refs and revision."""
    with tenant_context(world.termo.tenant.pk):
        rows = IntegrationIssue.objects.filter(client=world.termo.client)
        fields = ("pk", "reason", "state", "service", "evidence_refs", "version")
        return list(
            rows.order_by("created_at", "pk").values_list(*fields, "updated_at")
        )


def _assigned_cycle(
    world: World, responsible: User | None = None
) -> tuple[ServiceCycle, User]:
    """An open cycle assigned to its own accountant, not to its responsible."""
    cycle = _open_cycle(world.termo, responsible or world.termo.actor)
    assignee = _member(world.termo, "ciclo@example.test", "staff_accountant")
    with tenant_context(world.termo.tenant.pk):
        ServiceCycle.objects.filter(pk=cycle.pk).update(owner=assignee)
    return cycle, assignee


SEATS: Final = ("kept", "deactivated", "assignee-removed", "both-removed")


def _seat_history(world: World, seat: str) -> tuple[ServiceCycle, User, User]:
    """An assigned cycle, its distinct responsible and fallback, and `seat`'s owner.

    The assignee also holds a portal seat here and another firm's seat; the platform
    admin removes firm seats before any grant (review :6053, :6076).
    """
    tenant, client = world.termo.tenant, world.termo.client
    responsible = _member(world.termo, "responsavel@example.test", "staff_accountant")
    cycle, assignee = _assigned_cycle(world, responsible)
    with tenant_context(tenant.pk):
        fallback = fallback_owner(tenant.pk)
    assert fallback is not None
    assert fallback.pk not in {assignee.pk, responsible.pk}
    other = Tenant.objects.create(name="Outra firma", slug="outra-firma")
    # PLATFORM_QUERY_OK: neither a portal seat here nor another firm's seat counts.
    Membership.objects.create(
        tenant=tenant, user=assignee, role="client_collaborator", client=client
    )
    Membership.objects.create(tenant=other, user=assignee, role="staff_accountant")
    if seat == "deactivated":
        # PLATFORM_QUERY_OK: a deactivated firm seat is kept; the system opener's.
        firm = Membership.objects.filter(tenant=tenant, user=assignee, client=None)
        firm.update(is_active=False)
    if seat.endswith("removed"):
        _remove_seats(tenant=tenant, user=assignee)
    if seat == "both-removed":
        _remove_seats(tenant=tenant, user=responsible)
    owners = {"assignee-removed": responsible, "both-removed": fallback}
    return cycle, assignee, owners.get(seat, assignee)


def _first_exception(
    world: World, monkeypatch: pytest.MonkeyPatch, cycle: ServiceCycle, owner: User
) -> list[tuple[Any, ...]]:
    """P1's real cycle work, or on a parent without that route its exact pair."""
    recorder, emit = _lapses(world, monkeypatch, "DAS000000000046", 2)
    third = _receipt_grant(recorder, emit, monkeypatch)
    _expire_grant(third)
    outcome = _outcome(lambda: _present_lapse(third, "claim"))
    payment = _payment(world, "DAS000000000046")
    key = payments.receipt_request_key(payment)
    tenant, client = world.termo.tenant, world.termo.client
    with tenant_context(tenant.pk):
        call = ProviderCall.objects.get(client=client, request_key=key)
        assert (outcome, call.state) == ("returned", CallState.FAILED)  # P1 ended first
        pair = [str(call.pk), str(payment)]
        if not CycleException.objects.filter(subject_ref=call.pk).exists():
            seeded = CycleException.objects.create(
                tenant=tenant,
                client=client,
                cycle=cycle,
                reason_code=UNISSUED,
                subject_ref=call.pk,
                owner=owner,
                review_on=timezone.localdate(),
            )
            ExceptionInternal.objects.create(
                tenant=tenant,
                client=client,
                exception=seeded,
                next_action="P1",
                evidence_refs=pair,
            )
    first = _receipt_exceptions(world)
    assert [(row[2], row[3], row[8]) for row in first] == [(call.pk, owner.pk, pair)]
    return first


def _outcome(action: Callable[[], object]) -> str:
    try:
        action()
    except Exception as error:  # noqa: BLE001 - asserted after the stored state
        return type(error).__name__
    return "returned"


GRANT_DIED: Final = ("raised", "SystemExit", "")
# What a refused delivery leaves of the payment's receipt call (review :5960, C2):
# its state, attempts, lapses, its slot and the owned work.
DENIED_RECEIPT: Final = {
    "claimed": (CallState.RESERVED, 0, 1, "released", frozenset[str]()),
    "started": (CallState.UNCERTAIN, 1, 0, "uncertain", frozenset({CLIENT_UNCERTAIN})),
    "live": (CallState.CLAIMED, 0, 0, "reserved", frozenset[str]()),
    "held": (CallState.CLAIMED, 0, 0, "reserved", frozenset[str]()),
    "third": (CallState.FAILED, 0, 3, "released", frozenset({RECEIPT_WORK})),
}


def _issued() -> Reply:
    pdf = base64.b64encode(pagtoweb_support.PDF).decode()
    return Reply(body=pagtoweb_support.receipt_body(json.dumps({"pdf": pdf})))


def _returned(value: object) -> tuple[object, ...]:
    if isinstance(value, ProviderCall):
        return ("returned", value.pk, value.state)
    return ("returned", value)


def _lose_receipt_access(
    world: World, monkeypatch: pytest.MonkeyPatch, cut: str
) -> Callable[[], object]:
    """Lose the actor's permission, the termo or the link; return the restore."""
    if cut == "actor":
        role = access(world, TenantRole.STAFF_ACCOUNTANT)
        return lambda: access(world, role)
    if cut == "termo":
        localdate = timezone.localdate
        page_cells._expire_termo(world, monkeypatch)
        return lambda: monkeypatch.setattr(timezone, "localdate", localdate)
    with tenant_context(world.termo.tenant.pk):
        ClientProviderLink.objects.filter(pk=world.link.pk).update(
            status=LinkStatus.REVOGADA, version=F("version") + 1
        )
    return lambda: None


@pytest.mark.parametrize(
    ("cut", "grant"),
    [
        ("actor", "claimed"),
        ("termo", "claimed"),
        ("actor", "started"),
        ("link", "started"),
        ("termo", "started"),
        ("actor", "live"),
        ("link", "held"),
        ("termo", "third"),
    ],
)
def test_a_refused_receipt_decides_its_payments_existing_call(
    world: World, monkeypatch: pytest.MonkeyPatch, cut: str, grant: str
) -> None:
    # Given the payment's receipt call with a dead, live or held grant (with no
    # call a refusal writes nothing: test_a_receipt_for_an_unassigned_accountant_...).
    recorder, emit = _receipt(world, monkeypatch, _issued())
    died = 3 if grant == "third" else 1
    for _ in range(died - 1):
        lapsed = _receipt_grant(recorder, emit, monkeypatch)
        _expire_grant(lapsed)
        _present_lapse(lapsed, "claim")
    ticket = _receipt_grant(recorder, emit, monkeypatch)
    if grant == "started":
        call_protocol.begin_io(ticket)  # the dispatch start commits; no reply comes
    if grant not in {"live", "held"}:
        _expire_grant(ticket)
    restore = _lose_receipt_access(world, monkeypatch, cut)
    before, held = _receipt_call(ticket), _slot(ticket)
    # When a delivery is refused: alone, or while another session holds the row.
    delivered: list[object] = []
    skipped, ends = page_cells._skip_gate(), dict[str, tuple[object, ...]]()
    with LockRecorder().transactions() as transactions:
        if grant == "held":
            holder = page_cells._hold(_receipt_call(ticket))
            ends = edge(holder, lambda: delivered.append(emit()), skipped)
        else:
            delivered.append(emit())
    recorder.capture("denial", "refused delivery")
    # Then that call is decided from its locked facts and returned, never sent.
    state, attempts, lapses, slot_state, owned = DENIED_RECEIPT[grant]
    call, slot = _receipt_call(ticket), _slot(ticket)
    assert (call.state, call.attempts, call.abandoned_leases) == (
        state,
        attempts,
        lapses,
    )
    assert (slot.pk, slot.state, slot.microbrl) == (held.pk, slot_state, held.microbrl)
    assert [_returned(value) for value in delivered] == [("returned", call.pk, state)]
    # The first decision: a live or held grant is read-only; a dead unsent one is
    # revoked once; a started one keeps its sent attempt's grant.
    if grant in {"live", "held"}:
        assert (_stored(call), _stored(slot)) == (_stored(before), _stored(held))
    revoked = (ticket.fence + 1, None, None, None)
    kept = (ticket.fence, ticket.owner, before.lease_until, before.dispatch_started_at)
    lease = (call.fence, call.lease_owner, call.lease_until, call.dispatch_started_at)
    assert lease == (revoked if grant in {"claimed", "third"} else kept)
    if grant == "third":
        # The bound's ending is assigned work bound to this payment and call (B).
        pair = [str(call.pk), str(_payment(world, "DAS000000000045"))]
        new = ("aberta", "SP-COMP", pair, world.termo.actor.pk, timezone.localdate(), 1)
        assert [row[1:7] for row in _receipt_work(world)] == [new]
    assert [fault for phase in transactions for fault in conform(phase)] == []
    if grant == "held":
        assert (skipped.fired, ends) == (
            "skip",
            {"actor": RETURNED, "page-holder": RETURNED},
        )
    # And a repeat at the same cut writes nothing.
    assert _returned(emit()) == ("returned", call.pk, state)
    assert (_stored(_receipt_call(ticket)), _stored(_slot(ticket))) == (
        _stored(call),
        _stored(slot),
    )
    assert world.sent("/Emitir") == []
    restored: list[tuple[object, ...]] = []
    if grant == "claimed":
        # The same identity is claimed and issued once access returns.
        restore()
        restored.append(("returned", call.pk, CallState.SUCCESS))
        recorder.run("restored", emit)
    recorder.settle()
    assert_call_invariants(
        recorder.trace,
        passes=[*[GRANT_DIED] * died, *restored],
        sends=len(restored),
        owned=owned,
    )


@pytest.mark.parametrize("other", ["client", "operation"])
def test_a_refused_receipt_never_decides_another_clients_or_operations_call(
    world: World, other: str
) -> None:
    # Given client A's payment with no receipt call, and its key K held by an
    # expired grant of client B's receipt or of A's own page operation (a key is
    # unique per client, not per tenant or operation; real reserve admits both).
    tenant, client = world.termo.tenant.pk, world.termo.client
    world.script(pagtoweb_support.page([pagtoweb_support.item("DAS000000000045")]))
    world.consult()
    link, operation = world.link, "SP-PAG"
    with tenant_context(tenant):
        das = FederalPayment.objects.get(client=client)
        if other == "client":
            other_client = _second_client(world)
            link = ClientProviderLink.objects.get(client=other_client)
            operation = "SP-COMP"
    key = payments.receipt_request_key(das.pk)
    row = call_protocol.reserve(tenant, link.pk, CallRequest(operation, key, key, key))
    ticket = call_protocol.claim(tenant, row.pk)
    assert ticket is not None
    _expire_grant(ticket)
    before, held = _receipt_call(ticket), _slot(ticket)
    access(world, TenantRole.STAFF_ACCOUNTANT)
    # When A's receipt delivery is refused.
    refused = payments.emit_payment_receipt(tenant, das.pk, world.termo.actor.pk)
    # Then nothing of A's is found, written or sent, and that call is untouched.
    after, slot = _receipt_call(ticket), _slot(ticket)
    fields = ("client_id", "operation", "state", "fence", "lease_owner", "version")
    assert refused is None
    assert [getattr(after, f) for f in fields] == [getattr(before, f) for f in fields]
    assert after.abandoned_leases == before.abandoned_leases == 0
    assert (slot.pk, slot.state, slot.version) == (held.pk, "reserved", held.version)
    with tenant_context(tenant):
        receipts = ProviderCall.objects.filter(client=client, operation="SP-COMP")
        assert (receipts.exists(), IntegrationIssue.objects.exists()) == (False, False)
    assert world.sent("/Emitir") == []


def test_a_receipt_the_scanner_refused_is_neither_resent_nor_charged_again(
    world: World, monkeypatch: pytest.MonkeyPatch, settings: SettingsWrapper
) -> None:
    # Given a receipt issued and billed while the scanner is off.
    settings.CLAMAV_ENABLED = False
    recorder, emit = _receipt(world, monkeypatch, _issued())
    issued = recorder.run("issued", emit)
    # When the payment's receipt is delivered again.
    recorder.run("redelivered", emit)
    recorder.settle()
    # Then it is kept billed and unstored, with no second request or charge.
    assert isinstance(issued, ProviderCall)
    with tenant_context(world.termo.tenant.pk):
        kept = Document.objects.filter(acquisition_receipt_ref=str(issued.pk)).exists()
        slots = ProviderReservation.objects.filter(call_id=issued.pk)
        charged = list(slots.values_list("state", "microbrl"))
    assert (kept, issued.billed, charged) == (False, "sim", [("known", 320_000)])
    assert_call_invariants(
        recorder.trace,
        passes=[("returned", issued.pk, CallState.SUCCESS)] * 2,
        sends=1,
    )


@pytest.mark.parametrize(
    "site",
    ["claim", "dispatch", "admission", "joined", "joined-lone", "seatless-responsible"],
)
def test_the_bound_assigns_its_failed_receipt_before_the_budget(
    world: World, monkeypatch: pytest.MonkeyPatch, site: str
) -> None:
    # Given a receipt whose first two grants lapsed unsent, owning nothing, and no
    # cycle; when `joined`, P1's real item is already in another's review; the
    # engagement's responsible owns it unless only its portal seat is left.
    joined, first = _first_item(world, monkeypatch) if "joined" in site else ((), None)
    p1 = _kept(world.termo.tenant.pk, first)
    owner = world.termo.actor
    if site in {"claim", "seatless-responsible"}:
        responsible = _responsible(world, seated=site == "claim")
        owner = responsible if site == "claim" else owner
    recorder, emit = _lapses(world, monkeypatch, "DAS000000000045", 2)
    assert _receipt_work(world) == ([joined] if joined else [])
    third = _receipt_grant(recorder, emit, monkeypatch)
    if site == "joined-lone":  # no firm seat is left to own new work
        _remove_seats(tenant=world.termo.tenant)
    held = _slot(third)
    admitted = _lapse_in_admission(monkeypatch) if site == "admission" else []
    if site != "admission":
        _expire_grant(third)
    # When its third lease lapses before the claim, the dispatch start or in admission.
    with _budget_at_work() as at_work, LockRecorder().transactions() as transactions:
        _present_lapse(
            third, "dispatch" if site in {"dispatch", "admission"} else "claim"
        )
    # Then it ends and releases its exact slot, and is bound before the budget.
    ended, payment = _receipt_call(third), _payment(world, "DAS000000000045")
    assert (ended.state, ended.provider_code, ended.abandoned_leases) == (
        CallState.FAILED,
        "limite_pre_despacho",
        3,
    )
    assert (_slot(third).pk, _slot(third).state, world.budget().reserved) == (
        held.pk,
        "released",
        0,
    )
    assert _kept(world.termo.tenant.pk, first) == p1
    work = _receipt_work(world)
    if joined:
        # The same item keeps its owner, state and review date; each ref once.
        pair = [str(ended.pk), str(payment)]
        bound = (*joined[:3], [*joined[3], *pair], *joined[4:6], joined[6] + 1)
        assert ([row[:7] for row in work], work[0][7] > joined[7]) == ([bound], True)
    else:
        pair, today = [str(ended.pk), str(payment)], timezone.localdate()
        new = ("aberta", "SP-COMP", pair, owner.pk, today, 1)
        assert [row[1:7] for row in work] == [new]
    locked = [["ExclusiveLock"]] * (site == "admission")
    assert ([modes for _, modes in at_work], admitted) == (
        [[]] * (1 + bool(joined)),
        locked,
    )
    assert [fault for phase in transactions for fault in conform(phase)] == []
    taken = {(lock.table, lock.mode) for phase in transactions for lock in phase}
    assert ((IntegrationIssue._meta.db_table, "UPDATE") in taken) == bool(joined)
    # And a later delivery neither sends nor assigns it again.
    recorder.run("redelivered", emit)
    assert _receipt_work(world) == work
    recorder.settle()
    assert _observed(recorder.trace[-1]) == []
    assert_call_invariants(
        recorder.trace,
        passes=[*[GRANT_DIED] * 3, ("returned", ended.pk, CallState.FAILED)],
        sends=0,
        owned=frozenset({f"issue:{UNISSUED}:{work[0][1]}"}),
    )


@pytest.mark.parametrize("seat", SEATS)
def test_a_first_401_on_an_assigned_cycle_is_owned_by_its_seated_link(
    world: World, monkeypatch: pytest.MonkeyPatch, seat: str
) -> None:
    # Given an open cycle whose assignee, responsible and fallback are three people,
    # the `seat` history, and P1's receipt that already failed at the bound with
    # its cycle work (review :6053 findings 1 and 3, :6076).
    cycle, assignee, owner = _seat_history(world, seat)
    first, issues = _first_exception(world, monkeypatch, cycle, owner), _issues(world)
    recorder, emit = _receipt(world, monkeypatch)
    lapsed = _receipt_grant(recorder, emit, monkeypatch)
    _expire_grant(lapsed)
    _present_lapse(lapsed, "claim")
    retry = _receipt_grant(recorder, emit, monkeypatch, send_first=True)
    paid_history, before = _slot(retry), _receipt_call(retry)
    assert (before.abandoned_leases, _observed(recorder.trace[-1])) == (1, [FIRST_401])
    _expire_grant(retry)
    _present_lapse(retry, "dispatch")
    last = _receipt_grant(recorder, emit, monkeypatch)
    held = _slot(last, 2)
    _expire_grant(last)
    # When its last grant lapses unsent.
    with _budget_at_work() as at_work:
        outcome = _outcome(lambda: _present_lapse(last, "claim"))
    # Then the same call ends, its paid first 401 kept, and only the last slot goes.
    ended = _receipt_call(last)
    assert (outcome, ended.pk, ended.state, ended.attempts) == (
        "returned",
        before.pk,
        CallState.FAILED,
        1,
    )
    assert (ended.abandoned_leases, ended.provider_code) == (3, "limite_pre_despacho")
    assert (ended.billed, ended.settled_microbrl, ended.http_status) == (
        before.billed,
        before.settled_microbrl,
        before.http_status,
    )
    assert (_slot(last).version, _slot(last, 2).pk, _slot(last, 2).state) == (
        paid_history.version,
        held.pk,
        "released",
    )
    # And its seated link owns P2's pair on the cycle before the budget, told only
    # that the last grant expired unsent; P1's work, the issues and the cycle stay.
    payment = str(_payment(world, "DAS000000000045"))
    opened = _receipt_exceptions(world)
    new = (cycle.pk, ended.pk, owner.pk, timezone.localdate(), "aberta", 1)
    assert (opened[:1], [(row[1:7], row[8]) for row in opened[1:]]) == (
        first,
        [(new, [str(ended.pk), payment])],
    )
    told = ("expirou sem ser usada", "nada foi cobrado", "chegou a ser enviado")
    assert [phrase in opened[-1][9] for phrase in told] == [True, False, False]
    with tenant_context(world.termo.tenant.pk):
        assigned = ServiceCycle.objects.get(pk=cycle.pk).owner_id
    assert all(not modes for _, modes in at_work)
    sampled = (ServiceCycle, CycleException, ExceptionInternal)
    assert {table for table, _ in at_work} == {m._meta.db_table for m in sampled}
    assert (_issues(world), assigned) == (issues, assignee.pk)
    # And a later delivery neither sends nor assigns it again.
    recorder.run("redelivered", emit)
    assert _receipt_exceptions(world) == opened
    recorder.settle()
    assert_call_invariants(
        recorder.trace,
        passes=[*[GRANT_DIED] * 3, ("returned", ended.pk, CallState.FAILED)],
        sends=1,
        owned=frozenset({RECEIPT_EXCEPTION}),
    )
    assert _observed(recorder.trace[-1]) == [FIRST_401]


@pytest.mark.parametrize("site", ["claim", "admission"])
def test_the_bound_opens_its_cycle_work_before_the_budget(
    world: World, monkeypatch: pytest.MonkeyPatch, site: str
) -> None:
    # Given an open cycle assigned to its own accountant and a receipt whose first
    # two grants lapsed unsent (review :6076: the cycle route).
    cycle, assignee = _assigned_cycle(world)
    recorder, emit = _lapses(world, monkeypatch, "DAS000000000045", 2)
    third = _receipt_grant(recorder, emit, monkeypatch)
    held = _slot(third)
    admitted = _lapse_in_admission(monkeypatch) if site == "admission" else []
    if site == "claim":
        _expire_grant(third)
    # When its third lease lapses before the claim, or once admission holds the budget.
    with _budget_at_work() as at_work, LockRecorder().transactions() as transactions:
        site_ = "dispatch" if site == "admission" else "claim"
        outcome = _outcome(lambda: _present_lapse(third, site_))
    # Then it ends and releases its exact slot.
    ended, payment = _receipt_call(third), _payment(world, "DAS000000000045")
    assert (ended.state, ended.provider_code, ended.abandoned_leases) == (
        CallState.FAILED,
        "limite_pre_despacho",
        3,
    )
    assert (_slot(third).pk, _slot(third).state, world.budget().reserved) == (
        held.pk,
        "released",
        0,
    )
    # And the assignee's exception binds call and payment in the ending's own
    # transaction, written before it takes the budget lock.
    pair = [str(ended.pk), str(payment)]
    new = (cycle.pk, ended.pk, assignee.pk, timezone.localdate(), "aberta", 1)
    opened = _receipt_exceptions(world)
    assert [(row[1:7], row[8]) for row in opened] == [(new, pair)]
    locked = [["ExclusiveLock"]] * (site == "admission")
    assert (outcome, admitted) == ("returned", locked)
    assert at_work[:1] == [(ServiceCycle._meta.db_table, [])]
    work = (CycleException._meta.db_table, ExceptionInternal._meta.db_table)
    assert [(table, modes) for table, modes in at_work if table in work] == [
        (table, []) for table in work
    ]
    order = [
        [
            lock.table
            for lock in phase
            if (lock.table in work and lock.mode == "INSERT") or lock.table == "240110"
        ]
        for phase in transactions
        if any(lock.table in work for lock in phase)
    ]
    assert [(tables[:2], "240110" in tables[2:]) for tables in order] == [
        (list(work), True)
    ]
    assert [fault for phase in transactions for fault in conform(phase)] == []
    assert _receipt_work(world) == []
    # And a later delivery neither sends nor opens it again.
    recorder.run("redelivered", emit)
    assert _receipt_exceptions(world) == opened
    recorder.settle()
    assert_call_invariants(
        recorder.trace,
        passes=[*[GRANT_DIED] * 3, ("returned", ended.pk, CallState.FAILED)],
        sends=0,
        owned=frozenset({RECEIPT_EXCEPTION}),
    )
    if site == "claim":
        with tenant_context(third.tenant_id):
            payments.own_unissued_receipt(ended)
        assert (_receipt_exceptions(world), _receipt_work(world)) == (opened, [])


@pytest.mark.parametrize("fallback", ["new", "joined"])
def test_cancellation_winning_the_cycle_lock_routes_receipt_to_an_issue(
    world: World, monkeypatch: pytest.MonkeyPatch, fallback: str
) -> None:
    prior = _first_item(world, monkeypatch)[0] if fallback == "joined" else None
    cycle, assignee = _assigned_cycle(world)
    recorder, ticket = _third_receipt_grant(world, monkeypatch)
    before, held = _receipt_call(ticket), _slot(ticket)
    tenant, actor = world.termo.tenant.pk, world.termo.actor
    version = cycle.version

    def cancel() -> None:
        with tenant_context(tenant):
            transition_cycle(
                actor, cycle.pk, CycleState.CANCELLED, expected_version=version
            )

    locked = Gate("cancel", {"locked": ("after", lock_on(ServiceCycle))}, pause=True)
    select = r'FROM "cycles_servicecycle" .*"cycles_servicecycle"\."client_id" = %s'
    listed = Gate("receipt", {"listed": ("after", select)})
    acquired = Gate("receipt", {"acquired": ("after", lock_on(ServiceCycle))})
    # Let discovery read the open row while cancellation holds the lock. The
    # receipt cannot acquire that lock until the cancellation transaction commits.
    receipt = Session(
        "receipt", lambda: _present_lapse(ticket, "claim"), listed, acquired
    )
    ends = race((Session("cancel", cancel, locked), locked), (receipt, listed))
    assert (locked.fired, listed.fired, ends) == (
        "locked",
        "listed",
        {"cancel": RETURNED, "receipt": RETURNED},
    )
    ended, released = _receipt_call(ticket), _slot(ticket)
    assert (ended.pk, ended.state, ended.abandoned_leases, ended.provider_code) == (
        before.pk,
        CallState.FAILED,
        3,
        "limite_pre_despacho",
    )
    assert (ended.fence, ended.lease_owner, ended.lease_until) == (
        ticket.fence + 1,
        None,
        None,
    )
    assert (released.pk, released.state, released.version, world.budget().reserved) == (
        held.pk,
        "released",
        held.version + 1,
        0,
    )
    with tenant_context(tenant):
        cycle.refresh_from_db()
        assert (cycle.state, cycle.version, cycle.owner_id) == (
            CycleState.CANCELLED,
            version + 1,
            assignee.pk,
        )
        assert not CycleException.objects.filter(cycle=cycle).exists()
    assert _receipt_exceptions(world) == []
    payment = _payment(world, "DAS000000000045")
    pair, work = [str(ended.pk), str(payment)], _receipt_work(world)
    if prior is None:
        assert [row[1:7] for row in work] == [
            ("aberta", "SP-COMP", pair, actor.pk, timezone.localdate(), 1)
        ]
    else:
        assert [row[:7] for row in work] == [
            (*prior[:3], [*prior[3], *pair], *prior[4:6], prior[6] + 1)
        ]
        assert work[0][7] > prior[7]
    assert acquired.fired == "acquired"
    stored = _kept(tenant, ended.pk)
    recorder.run(
        "redelivered",
        lambda: payments.emit_payment_receipt(tenant, payment, actor.pk),
    )
    assert _kept(tenant, ended.pk) == stored
    assert (_receipt_work(world), _receipt_exceptions(world)) == (work, [])
    assert world.sent("/Emitir") == []
    _assert_receipt_recovery(
        recorder,
        passes=[*[GRANT_DIED] * 3, ("returned", ended.pk, CallState.FAILED)],
        sends=0,
    )


@pytest.mark.parametrize("other", ["client", "operation", "cycle", "cycle-seatless"])
def test_the_bound_owns_only_its_own_clients_receipt(world: World, other: str) -> None:
    # Given A's payment key K held by client B's SP-COMP intent with no payment of
    # B's (client), A's own page operation (operation), or A's receipt while A has
    # an open cycle whose assignee may have lost the seat (cycle: the cycle's work).
    tenant, client = world.termo.tenant.pk, world.termo.client
    world.script(pagtoweb_support.page([pagtoweb_support.item("DAS000000000045")]))
    world.consult()
    key = payments.receipt_request_key(_payment(world, "DAS000000000045"))
    link, own = world.link, None
    if other == "client":
        own = call_protocol.reserve(
            tenant, link.pk, CallRequest("SP-COMP", key, key, key)
        ).pk
        with tenant_context(tenant):
            link = ClientProviderLink.objects.get(client=_second_client(world))
    if other.startswith("cycle"):
        cycle = _open_cycle(world.termo, world.termo.actor)
        assignee = _member(world.termo, "ciclo@example.test", "staff_accountant")
        with tenant_context(tenant):
            ServiceCycle.objects.filter(pk=cycle.pk).update(owner=assignee)
        if other == "cycle-seatless":
            _remove_seats(user=assignee)
    operation = "SP-PAG" if other == "operation" else "SP-COMP"
    kept = _kept(tenant, own)
    row = call_protocol.reserve(tenant, link.pk, CallRequest(operation, key, key, key))
    # When that intent's third grant lapses unsent.
    for _ in range(2):
        lapsed = call_protocol.claim(tenant, row.pk)
        assert lapsed is not None
        _expire_grant(lapsed)
        _present_lapse(lapsed, "claim")
    ticket = call_protocol.claim(tenant, row.pk)
    assert ticket is not None
    _expire_grant(ticket)
    outcome = _outcome(lambda: _present_lapse(ticket, "claim"))
    # Then it still ends and releases its slot; only A's open cycle gets receipt work
    # (its seated link's, :6076), and A's call is kept.
    ended, slot = _receipt_call(ticket), _slot(ticket)
    assert (ended.client_id, ended.state, ended.abandoned_leases, slot.state) == (
        link.client_id,
        CallState.FAILED,
        3,
        "released",
    )
    assert _kept(tenant, own) == kept
    with tenant_context(tenant):
        issues = IntegrationIssue.objects.filter(reason=UNISSUED)
        exceptions = CycleException.objects.filter(reason_code=UNISSUED)
        opened = (issues.exists(), exceptions.count())
        assert opened == (False, other.startswith("cycle"))
    assert (outcome, world.sent("/Emitir"), client.pk != link.client_id) == (
        "returned",
        [],
        other == "client",
    )


def _kept(tenant: UUID, call_id: UUID | None) -> list[dict[str, object]]:
    if call_id is None:
        return []
    with tenant_context(tenant):
        rows: list[ProviderCall | ProviderReservation] = [
            *ProviderCall.objects.filter(pk=call_id),
            *ProviderReservation.objects.filter(call_id=call_id).order_by("pk"),
        ]
        return [_stored(row) for row in rows]


def _report_rows(world: ReportWorld) -> tuple[Any, ...]:
    with tenant_context(world.tenant_id):
        tables: tuple[Any, ...] = (FiscalSituationReport, FederalConsultation)
        tables += (ProviderCall, ProviderReservation, ProviderBudget, UsageRecord)
        tables += (CycleException, ExceptionInternal, IntegrationIssue, Document)
        return tuple(list(m.objects.order_by("pk").values()) for m in tables)


def _bound_report(
    world: ReportWorld, recorder: Recorder, attempt: int = 1
) -> tuple[FiscalSituationReport, ProviderCall]:
    with tenant_context(world.tenant_id):
        target = recorder.trace[-1].target
        assert target is not None
        call = ProviderCall.objects.get(pk=target)
        report = FiscalSituationReport.objects.latest("requested_at")
    key = (
        _sha(f"sitfis-emissao\x1f{report.pk}\x1f{attempt}")
        if attempt
        else _sha(f"sitfis-protocolo\x1f{report.pk}")
    )
    assert call.client_id == report.client_id == world.termo.client.pk
    assert call.tenant_id == report.tenant_id == world.tenant_id
    assert call.request_key == call.business_effect_key == key
    assert call.operation == ("SP-SIT-R" if attempt else "SP-SIT-P")
    return report, call


def _receipt_of(report: FiscalSituationReport) -> tuple[str, str, str]:
    with tenant_context(report.tenant_id):
        receipt = FederalConsultation.objects.get(
            pk=report.consultation_id, client_id=report.client_id
        )
        return receipt.kind, receipt.provider_ref, receipt.outcome


def _continuation(
    report: FiscalSituationReport, eta: datetime, index: int = 1
) -> dict[int, list[tuple[object, ...]]]:
    args = (str(report.tenant_id), str(report.pk))
    task = sitfis_tasks.advance_situation_report_task.name
    return {index: [(task, args, {}, eta, None)]}


def test_e3b1_sitfis_held_call_is_not_waited_on_and_nothing_is_written(
    report_world: ReportWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = report_world
    recorder, emit = _report(world, monkeypatch, DENIED)
    with monkeypatch.context() as cut:
        _die_finalizing(cut, firm=False, restored=False)
        assert isinstance(recorder.run("before projection", emit), SystemExit)
    report, call = _bound_report(world, recorder)
    assert (report.state, call.state, call.http_status) == ("emitindo", "negada", 403)
    assert _receipt_of(report) == ("situacao_fiscal", "", "incerto")
    before = _report_rows(world)
    holder, held = page_cells._hold(call)
    seen: list[bool] = []
    sql: list[str] = []

    def settle() -> None:
        with CaptureQueriesContext(connection) as queries:
            recorder.run("held", emit)
        for query in queries:
            text = query["sql"]
            if call.request_key in text or str(call.pk) in text:
                sql.append(text)
        seen.append(_report_rows(world) == before)
        assert held.fired == "page"
        assert not held.go.is_set()

    skip = page_cells._skip_gate()
    ends = edge((holder, held), settle, skip)
    assert ends == {"actor": RETURNED, "page-holder": RETURNED}
    assert recorder.trace[-1].outcome[0] == "returned", (
        f"{recorder.trace[-1].outcome} {call.client_id} {call.operation} "
        f"{call.request_key}\n"
        + "\n".join(q[q.index("FROM ") :] for q in sql if " FOR UPDATE" in q)
    )
    locked = 'FOR UPDATE OF "integrations_providercall" SKIP LOCKED'
    assert (skip.fired, locked in " ".join(sql), seen) == ("skip", True, [True]), sql
    assert _report_rows(world) == before
    recorder.settle()
    assert call.lease_until is not None
    assert_call_invariants(
        recorder.trace,
        passes=[GRANT_DIED, ("returned", "emitindo")],
        sends=1,
        queued=_continuation(report, call.lease_until + timedelta(seconds=30)),
    )


def test_e3b1_sitfis_live_call_blocks_settlement_without_any_write(
    report_world: ReportWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = report_world
    original, _, recorder = order._protocol(world, monkeypatch)
    world.script(sitfis_support.protocol_reply())

    args = (str(world.tenant_id), str(original.pk))
    with monkeypatch.context() as cut:
        _die_finalizing(cut, firm=False, restored=True)
        recorder.run("received", lambda: sitfis_tasks._advance(*args))
    report, call = _bound_report(world, recorder, 0)
    assert (report.state, report.reply_call) == ("solicitado", str(call.pk))
    assert report.protocol == sitfis_support.PROTOCOL
    assert call.state == CallState.STARTED
    assert call.lease_until is not None
    assert call.lease_until > world.clock.now()
    before = _report_rows(world)
    result = recorder.run("live", lambda: sitfis_tasks._advance(*args))
    recorder.settle()
    after = world.reload(report)
    observed = (result, after.version, _report_rows(world) == before)
    assert observed == ("solicitado", report.version, True)
    assert _receipt_of(after) == ("situacao_fiscal", "", "incerto")
    assert_call_invariants(
        recorder.trace,
        passes=[GRANT_DIED, ("returned", "solicitado")],
        sends=1,
        queued=_continuation(report, call.lease_until + timedelta(seconds=30)),
    )


def test_e3b1_sitfis_decides_from_the_fresh_locked_call_not_the_stale_read(
    report_world: ReportWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = report_world
    recorder, emit = _report(world, monkeypatch, DENIED)
    received: list[tuple[Claim, CallResult]] = []

    def pause(ticket: Claim, result: CallResult, keep: object) -> Never:
        received.append((ticket, result))
        raise SystemExit

    with monkeypatch.context() as cut:
        cut.setattr(call_protocol, "finalize", pause)
        assert isinstance(recorder.run("journaled", emit), SystemExit)
    report, stale = _bound_report(world, recorder)
    [(ticket, reply)] = received
    assert (stale.pk, stale.state) == (ticket.call_id, CallState.STARTED)
    lookup = r'FROM "integrations_providercall" WHERE .*"request_key" = %s'
    read = Gate("delivery", {"discovered": ("after", lookup)}, pause=True)
    scoped = r'FROM "integrations_providercall" WHERE '
    for field in ("tenant_id", "client_id", "operation", "request_key"):
        scoped += rf'(?=.*"{field}" = %s)'
    locked = Gate("delivery", {"locked": ("after", scoped + ".*FOR UPDATE")})
    worker = Session("delivery", lambda: recorder.run("race", emit), read, locked)
    worker.start()
    try:
        assert read.reached.wait(10)
        assert not locked.fired
        assert call_protocol.finalize(ticket, reply)
        fresh = _receipt_call(ticket)
    finally:
        read.go.set()
        worker.join(30)
    assert worker.outcome == RETURNED
    assert fresh.state == CallState.DENIED
    assert fresh.provider_code == "AcessoNegado-ICGERENCIADOR-033"
    recorder.settle()
    assert (world.reload(report).state, _receipt_of(report), locked.fired) == (
        "falha",
        ("situacao_fiscal", str(stale.pk), "falha"),
        "locked",
    ), (read.fired, _stored(stale), _stored(fresh))
    assert _stored(_receipt_call(ticket)) == _stored(fresh)
    assert_call_invariants(
        recorder.trace, passes=[GRANT_DIED, ("returned", "falha")], sends=1
    )


def _idle_plan(
    world: ReportWorld, report: FiscalSituationReport, expected: object = None
) -> bool:
    before, sends = _pdf_rows(world), len(world.gateway.requests)
    with CaptureQueriesContext(connection) as queries:
        step = sitfis_support.sitfis()._decide(world.tenant_id, report.pk)
    return (
        step == expected
        and before == _pdf_rows(world)
        and sends == len(world.gateway.requests)
        and not _writes([q["sql"] for q in queries])
    )


def test_e3b1_dispose_keeps_waiting_and_queued_non_final(
    report_world: ReportWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = report_world
    planning: list[bool] = []
    recorder, emit = _report(
        world, monkeypatch, sitfis_support.processing_202(), planning=planning
    )
    assert recorder.run("202", emit) == "aguardando"
    report, waiting = _bound_report(world, recorder)
    assert (waiting.state, waiting.billed) == (CallState.WAITING, "sim")
    eta = world.clock.now() + timedelta(seconds=4)
    assert_call_invariants(
        recorder.trace,
        passes=[("returned", "aguardando")],
        sends=1,
        queued=_continuation(report, eta, 0),
    )
    planning.append(_idle_plan(world, report))
    world.clock.advance(seconds=4)
    step = sitfis_support.sitfis()._decide(world.tenant_id, report.pk)
    queued = call_protocol.reserve(world.tenant_id, world.link.pk, order._request(step))
    with tenant_context(world.tenant_id):
        ProviderCall.objects.filter(pk=queued.pk).update(state=CallState.QUEUED)
    before = _report_rows(world)
    kinds = []
    for row, state in ((waiting, CallState.WAITING), (queued, CallState.QUEUED)):
        with tenant_context(world.tenant_id):
            decision = call_state.dispose(world.tenant_id, row.pk)
            assert decision.call is not None
            assert (decision.call.pk, decision.call.state) == (row.pk, state)
            kinds.append(decision.kind.value)
    assert _report_rows(world) == before
    assert len(world.sent("/Emitir")) == 1
    assert kinds == ["pending", "pending"]
    assert planning == [True, True]
    assert _idle_plan(world, report)
    with _held_paid(queued):
        assert _idle_plan(world, report)


def _lapsed_report(
    world: ReportWorld, patch: pytest.MonkeyPatch, started: bool
) -> tuple[Any, ...]:
    # Reach the last emission or the last unsent grant: both have a definite
    # report ending, without spending another identity after the cut.
    attempt = 3 if started else 1
    recorder, emit = _report(world, patch, None, attempt)
    for _ in range(0 if started else 2):
        prior = _receipt_grant(recorder, emit, patch)
        _expire_grant(prior)
        _present_lapse(prior, "claim")
    ticket = _receipt_grant(recorder, emit, patch)
    if started:
        call_protocol.begin_io(ticket)
    _expire_grant(ticket)
    report, call = _bound_report(world, recorder, attempt)
    slot = _slot(ticket)
    assert (call.pk, slot.state) == (ticket.call_id, "reserved")
    assert call.state == (CallState.STARTED if started else CallState.CLAIMED)
    assert call.lease_until is not None
    assert call.lease_until < world.clock.now()
    sent, calls = len(world.gateway.requests), recorder.trace[-1].calls.keys()
    with override_settings(CLAMAV_ENABLED=False):
        assert sitfis_support.sitfis()._scanner_off(world.tenant_id)
        with LockRecorder().transactions() as phases:
            result = recorder.run("veto", emit)
        first = _report_rows(world)
        receipt = _receipt_of(report)
        assert recorder.run("repeat", emit) == result
        recorder.settle()
        assert _report_rows(world) == first
    assert len(world.gateway.requests) == sent
    assert recorder.trace[-1].calls.keys() == calls
    assert [fault for phase in phases for fault in conform(phase)] == []
    table = FiscalSituationReport._meta.db_table
    visits = [
        (any(item.table == table for item in phase), lock.wait)
        for phase in phases
        for lock in phase
        if lock.table == ProviderCall._meta.db_table and lock.mode == "UPDATE"
    ]
    ended, kept = _receipt_call(ticket), _slot(ticket)
    budget = world.budget()
    assert (kept.pk, kept.microbrl, budget.known_liability) == (slot.pk, 320_000, 0)
    expected = ("situacao_fiscal", str(call.pk), "falha")
    actual = (ended.state, kept.state, receipt, result, visits)
    want = (
        CallState.UNCERTAIN if started else CallState.FAILED,
        "uncertain" if started else "released",
        expected,
        "limite_de_tentativas",
    )
    if actual[:4] == want:
        assert (False, False) in visits
        assert (True, False) in visits[visits.index((False, False)) + 1 :]
        counts = (1, 0) if started else (0, 3)
        assert (ended.attempts, ended.abandoned_leases) == counts
        assert (budget.reserved, budget.uncertain_exposure) == (0, 320_000 * started)
        assert _receipt_of(report) == expected
        _report_owners(world, report.pk, call.pk if started else None)
        died = [GRANT_DIED] * (1 if started else 3)
        assert_call_invariants(
            recorder.trace,
            passes=died + [("returned", "limite_de_tentativas")] * 2,
            sends=0,
            owned=frozenset({CLIENT_UNCERTAIN} if started else ()),
        )
    return actual, want


def _report_owners(world: ReportWorld, report: UUID, uncertain: UUID | None) -> None:
    owner = (world.responsible.pk, "aberta", timezone.localdate())
    with tenant_context(world.tenant_id):
        problem = CycleException.objects.get(subject_ref=report)
        assert problem.reason_code == "situacao_fiscal_nao_obtida"
        assert (problem.owner_id, problem.state, problem.review_on) == owner
        if uncertain:
            issue = IntegrationIssue.objects.get(reason=UNCERTAIN)
            assert (issue.owner_id, issue.state, issue.review_on) == owner
            assert issue.evidence_refs == [str(uncertain)]


def test_e3b1_sitfis_disposes_lapsed_grants_outside_the_report_lock(
    report_world: ReportWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    outcomes = []
    for started in (False, True):
        with monkeypatch.context() as patch:
            outcomes.append(_lapsed_report(report_world, patch, started))
    observed = [actual[:4] for actual, _ in outcomes]
    assert observed == [want for _, want in outcomes], outcomes


def _paid_pdf(world: ReportWorld, patch: pytest.MonkeyPatch, loss: str) -> Recorder:
    recorder, emit = _report(world, patch, sitfis_support.report_reply())
    with patch.context() as cut:
        _die_finalizing(cut, firm=False, restored=True)
        assert isinstance(recorder.run("private commit", emit), SystemExit)
    report, call = _bound_report(world, recorder)
    assert (report.state, report.reply_call) == ("emitindo", str(call.pk))
    assert _receipt_of(report) == ("situacao_fiscal", "", "incerto")
    assert recorder.run("replay", _replay) == 1
    with tenant_context(world.tenant_id):
        assert report.document_id is not None
        doc = Document.objects.values().get(pk=report.document_id)
        assert not doc["portal_visible"]
        assert doc["acquisition_receipt_ref"] == str(call.pk)
        assert doc["acquisition_origin"] == "provedor_federal"
        mod = sitfis_support.sitfis()
        if loss == "link":
            ClientProviderLink.objects.filter(pk=world.link.pk).update(
                status=LinkStatus.REVOGADA, version=F("version") + 1
            )
            assert mod.serpro_link(world.termo.client) is None
        elif loss == "termo":
            head = termo_head(world.link.connection_id)
            assert head is not None
            assert head.valid_until is not None
            expired = head.valid_until + timedelta(days=1)
            patch.setattr(timezone, "localdate", lambda: expired)
            parties = mod.termo_parties(world.link.connection_id, report.client.cnpj)
            assert parties is None
        else:
            patch.setattr(mod.settings, "CLAMAV_ENABLED", False)
            assert mod._scanner_off(world.tenant_id)
    before = _report_rows(world)
    assert _firm_slots(recorder.trace[-1], call.pk) == [(1, "known", 320_000)]
    assert recorder.run(loss, emit) == "emitido"
    after = world.reload(report)
    assert (after.document_id, after.reply_call) == (doc["id"], str(call.pk))
    assert (after.call_replies, after.emission_attempts) == (report.call_replies, 1)
    expected = ("situacao_fiscal", str(call.pk), "encontrado")
    assert _receipt_of(after) == expected
    adopted = _report_rows(world)
    assert adopted[2:] == before[2:]
    assert recorder.run("repeat", emit) == "emitido"
    recorder.settle()
    assert _report_rows(world) == adopted
    assert _receipt_of(report) == expected
    assert len(world.sent("/Emitir")) == 1
    return recorder


PAID: Final = [GRANT_DIED, ("returned", 1)] + [("returned", "emitido")] * 2


def test_e3b1_sitfis_paid_pdf_wins_over_a_lost_link(
    report_world: ReportWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    recorder = _paid_pdf(report_world, monkeypatch, "link")
    assert_call_invariants(recorder.trace, passes=PAID, sends=1)


def test_e3b1_sitfis_paid_pdf_wins_over_a_lost_termo(
    report_world: ReportWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    recorder = _paid_pdf(report_world, monkeypatch, "termo")
    assert_call_invariants(recorder.trace, passes=PAID, sends=1)


def test_e3b1_sitfis_paid_pdf_wins_over_a_scanner_veto(
    report_world: ReportWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    recorder = _paid_pdf(report_world, monkeypatch, "scanner")
    assert_call_invariants(recorder.trace, passes=PAID, sends=1)


def _pdf_rows(world: ReportWorld) -> tuple[Any, ...]:
    with tenant_context(world.tenant_id):
        tables: tuple[Any, ...] = (
            ServiceCycle,
            cycle_models.CycleEvent,
            Event,
            ClientAttempt,
        )
        return _report_rows(world) + tuple(
            list(model.objects.order_by("pk").values()) for model in tables
        )


@contextmanager
def _held_paid(call: ProviderCall) -> Iterator[None]:
    holder, held = page_cells._hold(call)
    holder.start()
    try:
        assert held.reached.wait(10)
        with connection.cursor() as cursor:
            cursor.execute("SET lock_timeout = '2s'")
            try:
                yield
            finally:
                cursor.execute("RESET lock_timeout")
    finally:
        held.go.set()
        holder.join(30)
        assert (holder.is_alive(), holder.outcome) == (False, RETURNED)


def _paid_sql(
    sql: list[str], report: FiscalSituationReport, paid: ProviderCall
) -> None:
    # Neither an unrelated sibling SKIP nor a key from a different read suffices.
    keys = [_sha(f"sitfis-emissao\x1f{report.pk}\x1f{n}") for n in (1, 2, 3)]

    def uuid_eq(q: str, column: str, value: UUID) -> bool:
        literal = rf"'(?:{value}|{value.hex})'(?:::uuid)?(?=\s|\)|$)"
        return re.search(f'"{column}" = {literal}', q) is not None

    scope = [
        "\"operation\" = 'SP-SIT-R'",
        '"request_key" IN (',
        *keys,
    ]
    calls = [
        text
        for text in sql
        if 'FROM "integrations_providercall"' in text
        and uuid_eq(text, "tenant_id", report.tenant_id)
        and uuid_eq(text, "client_id", report.client_id)
        and all(part in text for part in scope)
        and _sha(f"sitfis-protocolo\x1f{report.pk}") not in text
    ]
    lock = 'FOR UPDATE OF "integrations_providercall" SKIP LOCKED'
    [locked] = [q for q in calls if lock in q and uuid_eq(q, "id", paid.pk)]
    if report.document_id is not None:
        assert '"attempts" > 0' not in locked
    else:
        assert '"attempts" > 0' in locked
        reads = sql[: sql.index(locked)]
        assert any(
            q in calls and '"attempts" > 0' in q and " FOR " not in q for q in reads
        )
        original = [
            f'FROM "{Document._meta.db_table}"',
            "\"acquisition_origin\" = 'provedor_federal'",
            '"acquisition_receipt_ref" IN (',
            str(paid.pk),
            '"purged_at" IS NULL',
            f'NOT "{Document._meta.db_table}"."portal_visible"',
            f'"created_at" ASC, "{Document._meta.db_table}"."id" ASC',
            "LIMIT 1",
        ]
        assert any(
            all(part in q for part in original)
            and " FOR " not in q
            and uuid_eq(q, "tenant_id", report.tenant_id)
            and uuid_eq(q, "client_id", report.client_id)
            for q in reads
        )


def _detach(report: FiscalSituationReport) -> None:
    with tenant_context(report.tenant_id):
        FiscalSituationReport.objects.filter(pk=report.pk).update(
            document=None, reply_call="", emitted_at=None, call_replies={}
        )
        report.refresh_from_db()


def _failed_pdf(
    world: ReportWorld, report: FiscalSituationReport, state: str
) -> CycleException | IntegrationIssue:
    mod = sitfis_support.sitfis()
    with tenant_context(world.tenant_id):
        if state == "falha":
            ServiceCycle.objects.filter(pk=world.cycle.pk).update(
                state=CycleState.CANCELLED
            )
        mod._finish(report, state, "SP-SIT-R", None)
        assert _receipt_of(report) == ("situacao_fiscal", "", "falha")
        item: CycleException | IntegrationIssue
        if state == "falha":
            item = IntegrationIssue.objects.get(reason=mod.REPORT_FAILED)
            assert (item.service, item.evidence_refs) == ("SP-SIT-R", [str(report.pk)])
        else:
            _report_owners(world, report.pk, None)
            item = CycleException.objects.get(subject_ref=report.pk)
            assert item.cycle_id == world.cycle.pk
        assert (item.state, item.owner_id, item.review_on) == (
            "aberta",
            world.responsible.pk,
            timezone.localdate(),
        )
        return item


def _resolved_pdf(
    report: FiscalSituationReport, item: CycleException | IntegrationIssue
) -> None:
    with tenant_context(report.tenant_id):
        original = (item.owner_id, item.review_on, item.version + 1)
        item.refresh_from_db()
        assert (item.owner_id, item.review_on, item.version) == original
        assert item.state == "resolvida"
        if isinstance(item, IntegrationIssue):
            assert item.evidence_refs == [str(report.pk)]
            [event] = Event.objects.filter(
                action="integrations.issue_resolved", object_id=str(item.pk)
            )
            assert event.metadata["resolution"] == "relatorio_pago_adotado"
        else:
            assert item.subject_ref == report.pk
            [change] = cycle_models.CycleEvent.objects.filter(
                type="exception.transitioned", aggregate_id=item.pk
            )
            assert change.payload == {
                "from": "aberta",
                "to": "resolvida",
                "reason": "relatorio_pago_adotado",
                "report_id": str(report.pk),
            }


def _invalid_replies(
    world: ReportWorld, report: FiscalSituationReport, recorder: Recorder
) -> None:
    # An attachment alone is not a reason to keep polling a final report.
    args = (str(world.tenant_id), str(report.pk))
    for ref in ("", str(uuid4())):
        with tenant_context(world.tenant_id):
            FiscalSituationReport.objects.filter(pk=report.pk).update(reply_call=ref)
        before = _pdf_rows(world)
        assert sitfis_support.sitfis().next_run_at(world.reload(report)) is None
        assert recorder.run("invalid", lambda: sitfis_tasks._advance(*args)) == "falha"
        assert recorder.trace[-1].queued == ()
        assert _pdf_rows(world) == before
    with tenant_context(world.tenant_id):
        FiscalSituationReport.objects.filter(pk=report.pk).update(
            reply_call=report.reply_call
        )


def _queue_options(patch: pytest.MonkeyPatch) -> list[object]:
    # Recorder captures the delivery tuple, not the broker's result option.
    options: list[object] = []
    record = sitfis_tasks.advance_situation_report_task.apply_async

    def enqueue(*args: object, **kwargs: object) -> None:
        options.append(kwargs.get("ignore_result"))
        record(*args, **kwargs)

    patch.setattr(Task, "apply_async", property(lambda _: enqueue))
    return options


def _journaled_pdf(
    world: ReportWorld, patch: pytest.MonkeyPatch, state: str
) -> tuple[
    Recorder, Callable[[], object], FiscalSituationReport, ProviderCall, Document
]:
    reused, original = state == "falha", str(uuid4())
    if reused:
        mod = sitfis_support.sitfis()
        mod._ingest_document(
            tenant_id=world.tenant_id,
            client_id=world.termo.client.pk,
            origin="provedor_federal",
            receipt_ref=original,
            payload=sitfis_support.PDF,
            filename="original.pdf",
            content_type="application/pdf",
            retention_class=mod.RetentionClass.FISCAL_EVIDENCE,
        )
    recorder, emit = _report(world, patch, sitfis_support.report_reply())
    with patch.context() as cut:
        _die_finalizing(cut, firm=False, restored=True)
        assert isinstance(recorder.run("private commit", emit), SystemExit)
    assert recorder.run("replay", _replay) == 1
    report, paid = _bound_report(world, recorder)
    assert (report.state, report.reply_call) == ("emitindo", str(paid.pk))
    assert _firm_slots(recorder.trace[-1], paid.pk) == [(1, "known", 320_000)]
    assert report.document_id is not None
    with tenant_context(world.tenant_id):
        doc = Document.objects.get(pk=report.document_id, client_id=report.client_id)
    assert doc.acquisition_receipt_ref == (original if reused else str(paid.pk))
    assert (doc.portal_visible, doc.purged_at, doc.acquisition_origin) == (
        False,
        None,
        "provedor_federal",
    )
    assert doc.sha256 == hashlib.sha256(sitfis_support.PDF).hexdigest()
    if state == "emitido":
        assert recorder.run("settle", emit) == state
    if not reused:
        _detach(report)
        assert report.state == ("emitido" if state == "emitido" else "emitindo")
    return recorder, emit, report, paid, doc


def _deliver_pdf(
    world: ReportWorld, recorder: Recorder, queued: list[tuple[object, ...]]
) -> None:
    [(_, args, kwargs, delivery, _)] = queued
    assert isinstance(delivery, datetime)
    assert isinstance(args, tuple)
    assert isinstance(kwargs, dict)
    world.clock.current = delivery
    task = sitfis_tasks.advance_situation_report_task
    assert recorder.run("captured", lambda: task(*args, **kwargs)) == "emitido"


def _recover_held_pdf(
    world: ReportWorld, patch: pytest.MonkeyPatch, state: str
) -> None:
    reused = state == "falha"
    recorder, emit, report, paid, doc = _journaled_pdf(world, patch, state)
    when = report.emitted_at if reused else doc.created_at
    failed = reused or state == "limite_de_tentativas"
    item = _failed_pdf(world, report, state) if failed else None
    now = world.clock.now()
    due = max(paid.lease_until or now, now) if state == "emitindo" else now
    expected = _continuation(report, due + timedelta(seconds=30), 2)
    options, before = _queue_options(patch), _pdf_rows(world)
    sends = len(world.gateway.requests)
    with _held_paid(paid):
        with (
            CaptureQueriesContext(connection) as queries,
            LockRecorder().transactions() as phases,
        ):
            result = recorder.run("held", emit)
        after, queued = _pdf_rows(world), list(recorder.trace[-1].queued)
        assert recorder.trace[-1].outcome[0] == "returned", (
            f"{recorder.trace[-1].outcome} {paid.pk} {result!r}\n"
            + "\n".join(
                q["sql"][q["sql"].index("FROM ") :]
                for q in queries
                if 'FROM "integrations_providercall"' in q["sql"]
                and " FOR UPDATE" in q["sql"]
            )
        )
        if reused:
            assert queued == expected[2], (result, queued, after == before)
        observed = (result, after == before, queued)
        changes = _changed_columns(before[0][0], after[0][0])
        assert observed == (state, True, expected[2]), (observed, changes)
        assert options == [True]
        assert not [fault for phase in phases for fault in conform(phase)]
        sql = [q["sql"] for q in queries]
        _paid_sql(sql, report, paid)
        assert not _writes(sql)
    if reused:
        _invalid_replies(world, report, recorder)
    _deliver_pdf(world, recorder, queued)
    final = world.reload(report)
    assert (final.document_id, final.reply_call, final.emitted_at) == (
        doc.pk,
        str(paid.pk),
        when,
    )
    assert (final.consultation_id, final.emission_attempts) == (
        report.consultation_id,
        1,
    )
    assert _receipt_of(final) == ("situacao_fiscal", str(paid.pk), "encontrado")
    if item is not None:
        _resolved_pdf(report, item)
    adopted = _pdf_rows(world)
    assert adopted[2:6] == before[2:6]
    assert (adopted[9], adopted[-1]) == (before[9], before[-1])
    assert recorder.run("repeat", emit) == "emitido"
    recorder.settle()
    assert _pdf_rows(world) == adopted
    assert (len(world.gateway.requests), len(world.sent("/Emitir"))) == (sends, 1)
    assert options == [True]
    passes = [*PAID[:2], ("returned", state)]
    if state == "emitido":
        assert adopted[1:] == before[1:]
        passes, expected = PAID, {3: expected[2]}
    if reused:
        passes.extend([("returned", "falha")] * 2)
    assert_call_invariants(
        recorder.trace,
        passes=passes + PAID[2:],
        sends=1,
        owned=frozenset(),
        queued=expected,
    )


def test_e3b1_sitfis_held_legacy_pdf_writes_nothing(
    report_world: ReportWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    _recover_held_pdf(report_world, monkeypatch, "emitindo")


def test_e3b1_sitfis_held_limit_pdf_requeues_and_resolves_cycle(
    report_world: ReportWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    _recover_held_pdf(report_world, monkeypatch, "limite_de_tentativas")


def test_e3b1_sitfis_held_attached_final_pdf_resumes_issue(
    report_world: ReportWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    _recover_held_pdf(report_world, monkeypatch, "falha")


def _changed_columns(
    before: dict[str, object], after: dict[str, object]
) -> dict[str, tuple[object, object]]:
    return {k: (v, after[k]) for k, v in before.items() if v != after[k]}


def _writes(sql: list[str]) -> list[str]:
    return [q for q in sql if q.startswith(("UPDATE ", "INSERT ", "DELETE "))]


def _veto_probes(patch: pytest.MonkeyPatch, wire: bool) -> list[str]:
    mod = sitfis_support.sitfis()
    mutex, abort, admit = mod.report_mutex, mod.abort_unopened, mod.admit_emission
    observed: list[str] = []

    def eligibility(queries: CaptureQueriesContext) -> None:
        sql = [q["sql"] for q in queries]
        observed.extend(_writes(sql))
        observed.extend(q for q in sql if re.search(lock_on(ProviderCall), q))
        if not any('FROM "obligations_document"' in q for q in sql):
            observed.append("no discovery")
        observed.append("read")

    @contextmanager
    def watched(tenant: UUID, report: UUID) -> Iterator[None]:
        with mutex(tenant, report), CaptureQueriesContext(connection) as queries:
            yield
        eligibility(queries)
        observed.append("released")

    def unopened(dispatch: Dispatch) -> None:
        assert not connection.in_atomic_block
        abort(dispatch)
        observed.append("aborted")

    def admission(call: ProviderCall) -> None:
        try:
            with CaptureQueriesContext(connection) as queries:
                admit(call)
        except mod.EmissionDeferredError:
            # The surrounding dispatch transaction has not rolled back yet.
            eligibility(queries)
            raise

    if wire:
        patch.setattr(mod, "report_mutex", watched)
        patch.setattr(mod, "abort_unopened", unopened)
    else:
        patch.setattr(mod, "admit_emission", admission)
    return observed


class _LatePdf:
    """The first runner has joined; pause runner two at perform or transmit."""

    def __init__(self, world: ReportWorld, recorder: Recorder, *, wire: bool) -> None:
        self.world, self.recorder, self.wire = world, recorder, wire
        self.locks: list[str] = []
        self.phases: list[list[str]] = []
        self.sends = len(world.sent("/Emitir"))

    def watch_deferred(self, patch: pytest.MonkeyPatch) -> None:
        mod = sitfis_support.sitfis()
        deferred = mod._deferred

        def settle(*args: object) -> None:
            with CaptureQueriesContext(connection) as queries:
                deferred(*args)
            # Materialize the SQL on the runner's own connection before it exits.
            self.phases.append([q["sql"] for q in queries])

        patch.setattr(mod, "_deferred", settle)

    def detach(self, payload: bytes) -> None:
        world = self.world
        report, paid = _bound_report(world, self.recorder)
        assert report.reply_call == str(paid.pk)
        assert report.document_id is not None
        key = _sha(f"sitfis-emissao\x1f{report.pk}\x1f2")
        with tenant_context(world.tenant_id):
            doc = Document.objects.get(pk=report.document_id)
            unused = ProviderCall.objects.get(request_key=key)
            slot = ProviderReservation.objects.get(call=unused)
        assert doc.acquisition_receipt_ref == str(paid.pk)
        assert doc.sha256 == hashlib.sha256(payload).hexdigest()
        assert not doc.portal_visible
        assert (unused.client_id, unused.operation, unused.business_effect_key) == (
            report.client_id,
            "SP-SIT-R",
            key,
        )
        assert unused.lease_until is not None
        assert unused.lease_until > world.clock.now()
        assert unused.lease_owner is not None
        assert unused.state == (CallState.STARTED if self.wire else CallState.CLAIMED)
        assert (slot.state, slot.microbrl) == ("reserved", 320_000)
        _detach(report)
        assert report.state == "emitindo"
        with tenant_context(world.tenant_id):
            mod = sitfis_support.sitfis()
            assert mod._emission_due(report)
            assert unused.execution_epoch == mod.current_epoch()
        self.report, self.paid, self.doc = report, paid, doc
        self.unused, self.slot = unused, slot
        self.before = _pdf_rows(world)

    def observe(self, runner: Session, cut: Gate, patch: pytest.MonkeyPatch) -> None:
        veto = _veto_probes(patch, self.wire)
        with _held_paid(self.paid):
            cut.go.set()
            runner.join(30)
            assert runner.outcome == RETURNED
            assert self.recorder.trace[-1].outcome == ("returned", None)
            [decision] = self.phases
            before, after = self.before, _pdf_rows(self.world)
            with tenant_context(self.world.tenant_id):
                current = ProviderCall.objects.get(pk=self.unused.pk)
            if not self.wire:
                queued = self.recorder.trace[-1].queued
                observed = (current.state, after == before, queued)
                assert observed == (CallState.CLAIMED, True, ()), (
                    observed,
                    _changed_columns(_stored(self.unused), _stored(current)),
                    _changed_columns(before[0][-1], after[0][-1]),
                    _stored(self.slot),
                )
            else:
                assert (current.state, current.attempts) == (CallState.RETRY, 0)
                assert before[:2] == after[:2]
            assert veto == (["read", "released", "aborted"] if self.wire else ["read"])
            assert not _writes(decision)
            assert not self.locks
            _paid_sql(decision, self.report, self.paid)

    def resume(self, emit: Callable[[], object]) -> None:
        recorder, world, report = self.recorder, self.world, self.report
        assert recorder.run("adopt", emit) == "emitido"
        final = world.reload(report)
        assert (final.document_id, final.reply_call, final.emitted_at) == (
            self.doc.pk,
            str(self.paid.pk),
            self.doc.created_at,
        )
        assert final.consultation_id == report.consultation_id
        assert final.emission_attempts == 1
        assert _receipt_of(final) == (
            "situacao_fiscal",
            str(self.paid.pk),
            "encontrado",
        )
        with tenant_context(world.tenant_id):
            unused = self.unused
            unused.refresh_from_db()
            assert (unused.state, unused.attempts) == (CallState.CANCELLED, 0)
            if not self.wire:
                released = ProviderReservation.objects.get(call=unused)
                assert (released.pk, released.state, released.version) == (
                    self.slot.pk,
                    "released",
                    self.slot.version + 1,
                )
        adopted = _pdf_rows(world)
        assert adopted[5] == self.before[5]
        assert adopted[9] == self.before[9]
        assert world.budget().reserved == 0
        assert recorder.run("repeat", emit) == "emitido"
        recorder.settle()
        assert _pdf_rows(world) == adopted
        assert len(world.sent("/Emitir")) == self.sends + 1
        assert_call_invariants(
            recorder.trace,
            passes=[
                ("returned", "aguardando"),
                ("returned", None),
                ("returned", None),
                *PAID[2:],
            ],
            sends=1,
            owned=frozenset({CLIENT_UNCERTAIN}),
            queued={},
        )


def _late_pdf(
    world: ReportWorld, patch: pytest.MonkeyPatch, *, wire: bool, sibling: str = ""
) -> None:
    mod, tenant = sitfis_support.sitfis(), world.tenant_id
    payload = sitfis_support.PDF.replace(b"016", b"045") if wire else sitfis_support.PDF
    recorder, emit = _report(world, patch, sitfis_support.report_reply(payload))
    case = _LatePdf(world, recorder, wire=wire)
    with tenant_context(tenant):
        report = FiscalSituationReport.objects.latest("requested_at")
    first = mod._decide(tenant, report.pk)
    receipt = Gate("paid", pause=True)
    receipt.at(patch, mod, "ingest_system_document", "received")
    old = Session(
        "paid", lambda: recorder.run("late", lambda: mod._run(tenant, report.pk, first))
    )
    cut = Gate("next", pause=True)
    if sibling:
        world.script(sitfis_support.processing_204())
    case.watch_deferred(patch)

    def second() -> None:
        with LockRecorder().transactions() as visits:
            recorder.run("veto", lambda: mod._run(tenant, report.pk, step))
        case.locks.extend(fault for phase in visits for fault in conform(phase))

    runner = Session("next", second)
    old.start()
    try:
        assert receipt.reached.wait(10)
        world.clock.advance(seconds=121)
        assert (
            recorder.run("lapse", lambda: world.advance(report).state) == "aguardando"
        )
        world.clock.advance(seconds=60)
        step = mod._decide(tenant, report.pk)
        assert step is not None
        site = "finalize" if sibling else "transmit" if wire else "perform"
        cut.at(patch, mod if site == "perform" else call_protocol, site, site)
        runner.start()
        assert cut.reached.wait(10)
        receipt.go.set()
        old.join(30)
        assert old.outcome == RETURNED
        assert recorder.trace[-1].outcome == ("returned", None)
        if sibling:
            _sibling(case, runner, cut, sibling, emit)
            return
        case.detach(payload)
        case.observe(runner, cut, patch)
    finally:
        receipt.go.set()
        cut.go.set()
        old.join(30)
        if runner.ident is not None:
            runner.join(30)
        assert not old.is_alive()
        assert not runner.is_alive()
    case.resume(emit)


def _sibling(
    case: _LatePdf, runner: Session, cut: Gate, arm: str, emit: Callable[[], object]
) -> None:
    world, rec = case.world, case.recorder
    report, paid = _bound_report(world, rec)
    assert report.reply_call == str(paid.pk)
    assert report.document_id is not None
    before = _pdf_rows(world)
    with _held_paid(paid) if arm == "held" else nullcontext():
        cut.go.set()
        runner.join(30)
        assert runner.outcome == RETURNED
        row = world.calls("SP-SIT-R")[-1]
        assert row.request_key == _sha(f"sitfis-emissao\x1f{report.pk}\x1f2")
        assert row.state == CallState.SUCCESS
        assert (row.http_status, row.billed) == (204, "nao")
        assert _firm_slots(rec.trace[-1], row.pk) == [(1, "released", 320_000)]
        observed = world.reload(report).state, _receipt_of(report), _pdf_rows(world)[:2]
        expected = "emitindo", ("situacao_fiscal", "", "incerto"), before[:2]
        assert observed == expected, (row.pk, observed[:2])
        assert not case.locks
        if arm == "held":
            assert _idle_plan(world, report)
    settled = _pdf_rows(world)
    with CaptureQueriesContext(connection) as queries:
        assert rec.run("adopt", emit) == "emitido"
    _paid_sql([q["sql"] for q in queries], report, paid)
    final = world.reload(report)
    assert (final.document_id, final.reply_call) == (report.document_id, str(paid.pk))
    assert _receipt_of(final) == ("situacao_fiscal", str(paid.pk), "encontrado")
    adopted = _pdf_rows(world)
    assert adopted[2:10] == settled[2:10]
    assert len(adopted[11]) == len(before[11]) + 1
    assert rec.run("repeat", emit) == "emitido"
    rec.settle()
    assert _pdf_rows(world) == adopted
    assert len(world.sent("/Emitir")) == case.sends + 2
    passes = [("returned", "aguardando"), *[("returned", None)] * 2, *PAID[2:]]
    owned = frozenset({CLIENT_UNCERTAIN})
    assert_call_invariants(rec.trace, passes=passes, sends=1, owned=owned)


def test_e3b1_sitfis_sibling_success_cannot_adopt_another_receipt(
    report_world: ReportWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = report_world
    for arm in ("held", "free"):
        with monkeypatch.context() as patch:
            _late_pdf(world, patch, wire=False, sibling=arm)
    rec, report, step, row = _reserved(world, monkeypatch)
    world.script(sitfis_support.report_reply())
    sitfis_support.sitfis()._run(world.tenant_id, report.pk, step)
    assert world.reload(report).state == "emitido"
    assert _receipt_of(report) == ("situacao_fiscal", str(row.pk), "encontrado")
    rec.settle()
    assert_call_invariants(rec.trace, passes=[], sends=1)


def test_e3b1_sitfis_deferred_claim_waits_for_paid_pdf_lock(
    report_world: ReportWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    for wire in (False, True):
        with monkeypatch.context() as patch:
            _late_pdf(report_world, patch, wire=wire)


def test_e3b1_sitfis_detached_success_retries_exact_original(
    report_world: ReportWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    _recover_held_pdf(report_world, monkeypatch, "emitido")


def _reserved(world: ReportWorld, patch: pytest.MonkeyPatch) -> tuple[Any, ...]:
    rec, _ = _report(world, patch, None)
    with tenant_context(world.tenant_id):
        report = FiscalSituationReport.objects.latest("requested_at")
    step = sitfis_support.sitfis()._decide(world.tenant_id, report.pk)
    row = call_protocol.reserve(world.tenant_id, world.link.pk, order._request(step))
    rec.capture("reserved", "due")
    report, call = _bound_report(world, rec)
    assert row.pk == call.pk
    assert (call.state, report.state) == (CallState.RESERVED, "emitindo")
    return rec, report, step, call


def _keeper_result(
    rec: Recorder, pk: UUID, paid: bool, usage: list[dict[str, object]]
) -> None:
    rec.settle()
    snap = rec.trace[-1]
    status, billed, slot = (200, "sim", "known") if paid else (204, "nao", "released")
    result = snap.calls[pk]
    assert snap.target == pk
    assert (result["state"], result["attempts"]) == (CallState.SUCCESS, 1)
    assert (result["http_status"], result["billed"]) == (status, billed)
    assert result["settled_microbrl"] == (320_000 if paid else 0)
    [attempt] = _observed(snap)
    assert attempt[:4] == (1, "result", CallState.SUCCESS, status)
    assert _firm_slots(snap, pk) == [(1, slot, 320_000)]
    units = [u for u in usage if u["metric"] == "serpro_emissao"]
    actual = [(u["source_event"], u["kind"], u["quantity"]) for u in units]
    assert actual == ([(pk, "confirmed", 1)] if paid else [])
    assert not rec.queued
    assert_call_invariants(rec.trace, passes=[("returned", None)], sends=1)


@pytest.mark.parametrize("cut", ["204", "reply", "detach"])
def test_e3b1_sitfis_keeper_rechecks_its_pdf(
    report_world: ReportWorld, monkeypatch: pytest.MonkeyPatch, cut: str
) -> None:
    world, mod = report_world, sitfis_support.sitfis()
    rec, report, step, call = _reserved(world, monkeypatch)
    [protocol] = world.calls("SP-SIT-P")
    assert protocol.pk != call.pk
    paid, tenant = cut != "204", world.tenant_id
    reply = sitfis_support.report_reply if paid else sitfis_support.processing_204
    world.script(reply())
    table = f'"{FiscalSituationReport._meta.db_table}"'
    reads: list[tuple[str, object]] = []
    seen: list[tuple[UUID, str, UUID | None]] = []
    load: Callable[..., FiscalSituationReport] = FiscalSituationReport.from_db

    def loaded(*args: object) -> FiscalSituationReport:
        row = load(*args)
        seen.append((row.pk, row.reply_call, row.document_id))
        return row

    class Probe(Gate):
        def __call__(
            self, execute: Callable[..., object], sql: str, *args: object, **kw: object
        ) -> object:
            result = execute(sql, *args, **kw)
            if sql.startswith("SELECT ") and f"FROM {table}" in sql:
                reads.append((sql, args[0]))
                self.hit("probe")
            return result

        def check(self) -> None:
            (probe, args), *locks = reads
            assert probe.endswith(" LIMIT 1")
            assert " FOR " not in probe
            expected = [(tenant, report.pk)] if paid else []
            assert [p for _, p in locks] == expected, reads
            for sql, _ in reads:
                where = sql.split(" WHERE ")[1].split(" LIMIT ")[0].strip("()")
                columns = where.split(" AND ")
                equalities = [f'{table}."tenant_id" = %s', f'{table}."id" = %s']
                if sql == probe:
                    document = f'{table}."document_id" IS NOT NULL'
                    assert columns.count(document) == 1, reads
                    columns.remove(document)
                    equalities.append(f'{table}."reply_call" = %s')
                else:
                    assert sql.endswith(" FOR NO KEY UPDATE")
                assert columns == equalities, reads
            assert args == (1, tenant, report.pk, str(call.pk))

    gate = Probe("keep", pause=True)
    gate.at(monkeypatch, call_protocol, "finalize", armed=True)
    run = Session(
        "keep", lambda: rec.run(cut, lambda: mod._run(tenant, report.pk, step))
    )
    with monkeypatch.context() as resume:
        run.start()
        try:
            assert gate.reached.wait(10)
            row = world.reload(report)
            assert (row.state, row.reply_call) == ("emitindo", str(call.pk))
            assert (row.document_id is not None) == paid
            # Defensive stored states: change one field after the unlocked probe.
            if paid:
                with tenant_context(tenant):
                    rows = FiscalSituationReport.objects.filter(pk=row.pk)
                    if cut == "reply":
                        assert rows.update(reply_call=str(protocol.pk)) == 1
                    else:
                        assert rows.update(document_id=None) == 1
            before = _pdf_rows(world)
            resume.setattr(FiscalSituationReport, "from_db", staticmethod(loaded))
        finally:
            gate.go.set()
            run.join(30)
    assert (run.is_alive(), run.outcome) == (False, RETURNED)
    assert rec.trace[-1].outcome == ("returned", None)
    gate.check()
    binding = (
        (str(protocol.pk), row.document_id) if cut == "reply" else (str(call.pk), None)
    )
    assert seen == ([(row.pk, *binding)] if paid else [])
    after = _pdf_rows(world)
    assert after[:2] == before[:2]
    assert after[6:13] == before[6:13]
    assert world.reload(report).state == "emitindo"
    assert _receipt_of(report) == ("situacao_fiscal", "", "incerto")
    assert len(world.sent("/Emitir")) == 1
    _keeper_result(rec, call.pk, paid, after[5])


def _paused(world: ReportWorld, call: ProviderCall) -> Exception:
    denial = sitfis_support.sitfis().AdmissionDeniedError
    with override_settings(SERPRO_PAUSED=True), pytest.raises(denial) as exc:
        call_protocol.claim(world.tenant_id, call.pk)
    assert str(exc.value) == CallState.PAUSED
    error: Exception = exc.value
    return error


def test_e3b1_sitfis_refusal_rechecks_identity_and_current_state(
    report_world: ReportWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world, mod = report_world, sitfis_support.sitfis()
    tenant = world.tenant_id
    for retry in (True, False):
        with monkeypatch.context() as patch:
            rec, report, step, call = _reserved(world, patch)
            sends = len(world.gateway.requests)
            if retry:
                stale = _paused(world, call)
                ticket = call_protocol.claim(tenant, call.pk)
                assert ticket is not None
                before = _pdf_rows(world)
                with CaptureQueriesContext(connection) as queries:
                    mod._refused(tenant, report.pk, step, stale, call.pk)
                assert _pdf_rows(world) == before
                sql = [q["sql"] for q in queries]
                assert not _writes(sql)
                _refusal_sql(sql, call)
                dispatch = call_protocol.begin_io(ticket)
                wait = mod.SitfisReply(wait=timedelta(seconds=5))
                mod._receive(tenant, report.pk, call.pk, wait)
                window = call_dispatch.dispatch_window(dispatch)
                with pytest.raises(mod.EmissionDeferredError), window:
                    call_dispatch.open_wire(call.provider, call.environment, "SP-SIT-R")
                call = _receipt_call(ticket)
                assert call.state == CallState.RETRY
            denial = _paused(world, call)
            mod._refused(tenant, report.pk, step, denial, call.pk)
            with tenant_context(tenant):
                call.refresh_from_db()
            assert world.reload(report).state == "protocolo_expirado"
            assert call.state == CallState.CANCELLED
            assert _receipt_of(report) == ("situacao_fiscal", str(call.pk), "falha")
            _report_owners(world, report.pk, None)
            assert (world.budget().reserved, len(world.gateway.requests)) == (0, sends)
            rec.settle()
            assert_call_invariants(rec.trace, passes=[], sends=0)


def _refusal_sql(sql: list[str], call: ProviderCall) -> None:
    table = '"integrations_providercall"'
    [locked] = [q for q in sql if f"FOR UPDATE OF {table} SKIP LOCKED" in q]
    for field in ("tenant_id", "client_id", "id"):
        value = getattr(call, field)
        prefix = f'{table}."{field}" = '
        assert any(f"{prefix}'{v}'" in locked for v in (value, value.hex))
    assert f"""{table}."operation" = 'SP-SIT-R'""" in locked
    assert f"""{table}."request_key" = '{call.request_key}'""" in locked


def test_e3b1_sitfis_deferred_restores_only_exact_unstarted_claim(
    report_world: ReportWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world, mod = report_world, sitfis_support.sitfis()
    rec, report, _, row = _reserved(world, monkeypatch)
    tenant = world.tenant_id
    wait = mod.SitfisReply(received_at=world.clock.now(), wait=timedelta(seconds=5))
    mod._receive(tenant, report.pk, world.calls("SP-SIT-P")[0].pk, wait)
    before = _kept(tenant, row.pk)
    with pytest.raises(mod.EmissionDeferredError) as veto:
        call_protocol.claim(tenant, row.pk)
    mod._deferred(tenant, report.pk, veto.value)
    assert _kept(tenant, row.pk) == before
    world.clock.advance(seconds=5)
    ticket = call_protocol.claim(tenant, row.pk)
    assert ticket is not None
    wait.received_at = world.clock.now()
    mod._receive(tenant, report.pk, world.calls("SP-SIT-P")[0].pk, wait)
    # Isolate each defensive mismatch, not a natural regrant changing both fields.
    for arm in ("fence", "owner", "started", "exact"):
        error = mod.EmissionDeferredError(ticket)
        if arm == "fence":
            error.fence += 1
        if arm == "owner":
            error.owner = uuid4()
        with tenant_context(tenant):
            ProviderCall.objects.filter(pk=row.pk).update(
                dispatch_started_at=world.clock.now() if arm == "started" else None
            )
        expected = _kept(tenant, row.pk)
        if arm == "exact":
            expected[0].update(
                state=CallState.RESERVED, lease_owner=None, lease_until=None
            )
            expected[0]["version"] = _receipt_call(ticket).version + 1
        mod._deferred(tenant, report.pk, error)
        assert _kept(tenant, row.pk) == expected, arm
    args = str(tenant), str(report.pk)
    assert rec.run("wait", lambda: sitfis_tasks._advance(*args)) == "aguardando"
    assert not world.sent("/Emitir")
    eta = _continuation(report, world.clock.now() + timedelta(seconds=5), 0)
    assert_call_invariants(
        rec.trace, passes=[("returned", "aguardando")], sends=0, queued=eta
    )


def test_e3b1_sitfis_busy_disposal_rereads_lapsed_call(
    report_world: ReportWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world, mod = report_world, sitfis_support.sitfis()
    rec, emit = _report(world, monkeypatch, sitfis_support.report_reply())
    ticket = _receipt_grant(rec, emit, monkeypatch)
    _expire_grant(ticket)
    report, row = _bound_report(world, rec)
    reads: list[object] = []
    decide = getattr(mod, "_locked_decision", None)

    def observe(tenant: UUID, pk: UUID) -> object:
        assert decide is not None
        found = decide(tenant, pk)
        reads.append(_stored(found) if isinstance(found, ProviderCall) else found)
        return found

    def busy(tenant: UUID, pk: UUID) -> object:
        with _held_paid(row):
            result = call_state.dispose(tenant, pk)
            reads.append(result.kind)
            return result

    before = _pdf_rows(world)
    with monkeypatch.context() as cut, CaptureQueriesContext(connection) as queries:
        if decide is not None:
            cut.setattr(mod, "_locked_decision", observe)
            cut.setattr(mod, "dispose", busy)
        step = mod._decide(world.tenant_id, report.pk)
    assert step is None, step
    assert reads == [_stored(row), call_state.Disposition.BUSY, _stored(row)]
    assert _pdf_rows(world) == before
    assert not _writes([q["sql"] for q in queries])
    assert rec.run("retry", emit) == "emitido"
    rec.settle()
    assert _receipt_of(report) == ("situacao_fiscal", str(row.pk), "encontrado")
    assert_call_invariants(rec.trace, passes=[GRANT_DIED, PAID[-1]], sends=1)


def test_e3b1_sitfis_reserved_emission_scanner_loss(
    report_world: ReportWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world, mod = report_world, sitfis_support.sitfis()
    rec, report, step, row = _reserved(world, monkeypatch)
    budget = world.budget()
    with tenant_context(world.tenant_id):
        slot = ProviderReservation.objects.get(call=row)
    same = _idle_plan(world, report, step)
    with override_settings(CLAMAV_ENABLED=False):
        stopped = mod._decide(world.tenant_id, report.pk)
    with tenant_context(world.tenant_id):
        ended = ProviderCall.objects.get(pk=row.pk)
        released = ProviderReservation.objects.get(pk=slot.pk)
    observed = same, stopped, world.reload(report).state, _receipt_of(report)
    assert observed == (True, None, "falha", ("situacao_fiscal", str(row.pk), "falha"))
    assert (ended.state, ended.version) == (CallState.CANCELLED, row.version + 1)
    assert (released.state, released.version) == ("released", slot.version + 1)
    assert (slot.state, slot.microbrl) == ("reserved", 320_000)
    assert budget.reserved - world.budget().reserved == slot.microbrl
    assert not world.sent("/Emitir")
    assert not world.budget().known_liability
    _report_owners(world, report.pk, None)
    rec.settle()
    assert_call_invariants(rec.trace, passes=[], sends=0)


def _live_default(world: ReportWorld, patch: pytest.MonkeyPatch) -> tuple[Any, ...]:
    original, _, rec = order._protocol(world, patch)
    world.script(sitfis_support.protocol_reply(None))
    args = str(world.tenant_id), str(original.pk)
    with patch.context() as cut:
        _die_finalizing(cut, firm=False, restored=True)
        result = rec.run("receipt", lambda: sitfis_tasks._advance(*args))
        assert isinstance(result, SystemExit)
    report, call = _bound_report(world, rec, 0)
    assert report.protocol == sitfis_support.PROTOCOL
    assert (report.wait_until, report.reply_wait_ms) == (None, None)
    assert (report.protocol_date, call.state) == (world.clock.now(), CallState.STARTED)
    assert call.lease_until is not None
    assert call.lease_until > world.clock.now() + timedelta(seconds=60)
    return report, call, rec, args


def test_e3b1_sitfis_live_protocol_default_deadline(
    report_world: ReportWorld,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    world = report_world
    caplog.set_level("INFO", logger="apps.integrations.serpro.sitfis")

    def defaults() -> int:
        events = (getattr(r, "sitfis_event", "") for r in caplog.records)
        return sum(event == "espera_padrao" for event in events)

    report, call, rec, args = _live_default(world, monkeypatch)
    world.script(sitfis_support.report_reply())
    world.clock.advance(seconds=59)
    before = _pdf_rows(world)
    result = rec.run("early", lambda: sitfis_tasks._advance(*args))
    assert (result, _pdf_rows(world) == before, defaults()) == ("solicitado", True, 0)
    assert not world.sent("/Emitir")
    eta = _continuation(report, call.lease_until + timedelta(seconds=30))
    assert list(rec.trace[-1].queued) == eta[1]
    world.clock.advance(seconds=1)
    result = rec.run("due", lambda: world.advance(report).state)
    assert (result, len(world.sent("/Emitir"))) == ("emitido", 1)
    assert defaults() == 1
    adopted = _pdf_rows(world)
    assert rec.run("repeat", lambda: world.advance(report).state) == "emitido"
    rec.settle()
    assert _pdf_rows(world) == adopted
    assert len(world.sent("/Apoiar")) == 1
    passes = [GRANT_DIED, ("returned", "solicitado"), *PAID[2:]]
    assert_call_invariants(rec.trace, passes=passes, sends=1, queued=eta)
    # Defensive stored states on a second live protocol, after the real due cut.
    report, call, _, _ = _live_default(world, monkeypatch)
    world.clock.advance(seconds=60)
    date = report.protocol_date
    later = {str(call.pk): [{"received_at": date.isoformat(), "wait_ms": 90000}]}
    for fields in (
        {"protocol": "", "wait_until": date},
        {"protocol_date": None},
        {"reply_wait_ms": 1},
        {"call_replies": later},
    ):
        with tenant_context(world.tenant_id):
            report = FiscalSituationReport.objects.get(pk=report.pk)
            rows = FiscalSituationReport.objects.filter(pk=report.pk)
            rows.update(**fields)
        assert _idle_plan(world, report)
        with tenant_context(world.tenant_id):
            rows.update(**{key: getattr(report, key) for key in fields})


# E-3b2 (:405-428, :1508-1600): the guide's lapsed grant is recovered, not owned as
# uncertain; its third lapse is the bound's one ending; a held call is never waited
# on; a recorded paid guide outlives lost access; two firm-termo cells.
GUIDE_TASK: Final = guide_tasks.obtain_das_guide_task.name


def _delivered(world: GuideWorld, call_id: UUID | None = None) -> Callable[[], object]:
    """One worker delivery of the guide task, as the broker hands it over.

    The task's own `__call__` runs, and its request is the worker's: not a direct
    call, so `retry` queues the continuation it raises (tasks.py:20-72, :422).
    """
    task = guide_tasks.obtain_das_guide_task
    args = (str(world.tenant_id), str(world.owner.pk), str(world.cycle.pk))
    kwargs = {} if call_id is None else {"call_id": str(call_id)}
    push = task.push_request

    def worker(*given: object, **request: object) -> None:
        push(*given, **{"called_directly": False, "id": str(uuid4()), **request})

    def deliver() -> object:
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(task, "push_request", worker)
            return task(*args, **kwargs)

    return deliver


def _again(world: GuideWorld, call_id: UUID, countdown: int = 5) -> list[Any]:
    """The continuation an unfinished delivery queues: the same call, never a key."""
    args = (str(world.tenant_id), str(world.owner.pk), str(world.cycle.pk))
    return [(GUIDE_TASK, args, {"call_id": str(call_id)}, None, countdown)]


def _guide_state(ticket: Claim) -> tuple[object, ...]:
    """What a disposition leaves of the grant: the call, its slot and the budget."""
    call, slot = _receipt_call(ticket), _slot(ticket)
    with tenant_context(ticket.tenant_id):
        budget = ProviderBudget.objects.get()
    return (
        *(call.state, call.abandoned_leases, call.attempts),
        *(call.lease_owner, call.lease_until, call.dispatch_started_at),
        slot.state,
        (budget.reserved, budget.known_liability, budget.uncertain_exposure),
    )


def _idle_in_grace(
    recorder: Recorder,
    settle: Callable[[], object],
    ticket: Claim,
    now: sitfis_support.Clock,
) -> None:
    """A revocation restarts the idle grace: with no new grant nothing lapses again,
    at once or 119 seconds on, and the dead worker's ticket is fenced."""
    idle = _stored(_receipt_call(ticket))
    assert idle["fence"] == ticket.fence + 1
    recorder.run("idle", settle)
    now.advance(seconds=119)
    recorder.run("idle at 119 s", settle)
    assert _stored(_receipt_call(ticket)) == idle
    with pytest.raises(StaleClaimError):
        call_protocol.begin_io(ticket)


def _untouched_handoff(
    world: GuideWorld,
    click: Callable[[], object],
    patch: pytest.MonkeyPatch,
    now: sitfis_support.Clock,
) -> None:
    """Another day's handoff nobody claimed keeps its own grace: unchanged at 119
    seconds, due at 120, cancelled and released without ever holding a lease."""
    tomorrow = timezone.localdate() + timedelta(days=1)
    with tenant_context(world.tenant_id):
        earlier = set(ProviderCall.objects.values_list("pk", flat=True))
    with patch.context() as cut:
        cut.setattr(pgmei, "consolidation_day", lambda: tomorrow)
        cut.setattr(pgmei, "claim", _die)
        with pytest.raises(SystemExit):
            click()
    with tenant_context(world.tenant_id):
        handoff = ProviderCall.objects.exclude(pk__in=earlier).get(operation="SP-DAS")
    untouched = _stored(handoff)
    assert (handoff.state, handoff.fence, handoff.lease_until) == (
        CallState.RESERVED,
        0,
        None,
    )
    now.current = handoff.updated_at + timedelta(seconds=119)
    assert pgmei.settle_guide(world.tenant_id, handoff.pk) == "em_andamento"
    with tenant_context(world.tenant_id):
        assert _stored(ProviderCall.objects.get(pk=handoff.pk)) == untouched
    now.advance(seconds=1)
    assert pgmei.settle_guide(world.tenant_id, handoff.pk) == "cancelada"
    with tenant_context(world.tenant_id):
        ended = ProviderCall.objects.get(pk=handoff.pk)
        kept = ProviderReservation.objects.get(call=ended)
    assert (ended.state, ended.abandoned_leases, kept.state) == (
        CallState.CANCELLED,
        0,
        "released",
    )


def test_e3b2_guide_lapsed_claim_reuses_its_identity(
    guide_world: GuideWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a real SP-DAS grant whose worker died before its dispatch start.
    world = guide_world
    recorder, click = _guide(world, monkeypatch, pgmei_support.das_reply())
    first = _receipt_grant(recorder, click, monkeypatch)
    now = sitfis_support.Clock(timezone.now())
    monkeypatch.setattr(timezone, "now", now.now)
    settle = _delivered(world, first.call_id)
    granted, held = _receipt_call(first), _slot(first)
    assert (granted.state, held.state) == (CallState.CLAIMED, "reserved")
    # A lease still running decides, whatever the row's age says.
    aged = {"updated_at": now.now() - timedelta(days=1)}
    with tenant_context(world.tenant_id):
        ProviderCall.objects.filter(pk=first.call_id).update(
            **aged, lease_until=now.now() + timedelta(seconds=60)
        )
    live = _stored(_receipt_call(first))
    recorder.run("live", settle)
    assert _stored(_receipt_call(first)) == live
    # When the lease runs out and the bound delivery settles that exact call.
    _expire_grant(first)
    recorder.run("first lapse", settle)
    lapsed = _guide_state(first)
    # Then the grant is revoked and counted once, its slot released, and the same
    # call stays reusable: nothing was sent, so nothing is uncertain (G1's red).
    free = (None, None, None, "released", (0, 0, 0))
    assert lapsed == (CallState.RESERVED, 1, 0, *free)
    # Head only from here. The version advanced on the same key and slot.
    revoked, slot = _receipt_call(first), _slot(first)
    assert (revoked.request_key, revoked.version > granted.version) == (
        granted.request_key,
        True,
    )
    assert (slot.pk, slot.microbrl) == (held.pk, held.microbrl)
    _idle_in_grace(recorder, settle, first, now)
    # A second real grant reserves the same slot again; its lapse is counted twice.
    second = _receipt_grant(recorder, click, monkeypatch)
    assert (second.call_id, second.fence, second.owner != first.owner) == (
        first.call_id,
        first.fence + 2,
        True,
    )
    assert (_slot(second).pk, _slot(second).state) == (held.pk, "reserved")
    with tenant_context(world.tenant_id):
        ProviderCall.objects.filter(pk=first.call_id).update(**aged)
    _expire_grant(second)
    recorder.run("second lapse", settle)
    assert _guide_state(second) == (CallState.RESERVED, 2, 0, *free)
    _idle_in_grace(recorder, settle, second, now)
    with pytest.raises(StaleClaimError):
        call_protocol.begin_io(first)
    # No settlement claimed or sent. A later authorized click of the same day
    # sends once and settles that same call.
    assert [snap.label for snap in recorder.trace if snap.kind == "send"] == []
    assert recorder.trace[-1].owned == frozenset()
    clicked = recorder.run("click", click)
    assert isinstance(clicked, pgmei.GuideOutcome)
    assert (clicked.code, clicked.call_id) == ("guia_existente", first.call_id)
    paid = _guide_state(second)
    assert (*paid[:3], *paid[6:]) == (
        *(CallState.SUCCESS, 2, 1),
        *("known", (0, held.microbrl, 0)),
    )
    _untouched_handoff(world, click, monkeypatch, now)
    recorder.settle()
    waits = {1: 65, 2: 5, 3: 5, 4: 5, 6: 5, 7: 5, 8: 5}
    retried = ("raised", "Retry", "Retry in 5s")
    assert_call_invariants(
        recorder.trace,
        passes=[
            GRANT_DIED,
            ("raised", "Retry", "Retry in 65s"),
            *[retried] * 3,
            GRANT_DIED,
            *[retried] * 3,
            ("returned", clicked),
        ],
        sends=1,
        queued={n: _again(world, first.call_id, wait) for n, wait in waits.items()},
    )


def _guide_owner(world: GuideWorld, call_id: UUID) -> tuple[object, ...]:
    """The one piece of work a refused guide leaves, and no fallback beside it."""
    with tenant_context(world.tenant_id):
        work = CycleException.objects.get(subject_ref=call_id)
        return (
            *(work.cycle_id, work.reason_code, work.state, work.owner_id),
            work.review_on,
            IntegrationIssue.objects.count(),
        )


def test_e3b2_guide_third_lapse_has_one_cycle_owner(
    guide_world: GuideWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given two real grants of one guide call, each dead before its dispatch start
    # and each recovered by the shared disposition, as a claim presents it.
    world = guide_world
    recorder, click = _guide(world, monkeypatch, pgmei_support.das_reply())
    for lapse in (1, 2):
        prior = _receipt_grant(recorder, click, monkeypatch)
        _expire_grant(prior)
        _present_lapse(prior, "claim")
        assert _guide_state(prior)[:2] == (CallState.RESERVED, lapse)
    # And a third real grant of that call, dead the same way, its lease run out.
    third = _receipt_grant(recorder, click, monkeypatch)
    granted, held = _receipt_call(third), _slot(third)
    assert (granted.state, granted.abandoned_leases, held.state) == (
        CallState.CLAIMED,
        2,
        "reserved",
    )
    _expire_grant(third)
    settle = _delivered(world, third.call_id)
    # When the public settlement alone meets the third lapse.
    with LockRecorder().transactions() as phases:
        result = recorder.run("third lapse", settle)
    ended = _receipt_call(third)
    # Then the bound ends that call: failed at the limit, counted three times,
    # never uncertain (G2's red).
    assert (ended.state, ended.provider_code, ended.abandoned_leases) == (
        CallState.FAILED,
        "limite_pre_despacho",
        3,
    )
    # Head only from here. The same call and key, no lease, its slot released once
    # and nothing debited.
    assert result == "guia_nao_obtida"
    assert (ended.pk, ended.request_key, ended.lease_owner, ended.lease_until) == (
        granted.pk,
        granted.request_key,
        None,
        None,
    )
    assert (ended.attempts, *_guide_state(third)[6:]) == (0, "released", (0, 0, 0))
    assert (_slot(third).pk, _slot(third).version) == (held.pk, held.version + 1)
    # One open problem on the original cycle, its subject the call, for the cycle's
    # owner to review today; no fallback issue.
    owned = (world.cycle.pk, pgmei.GUIDE_NOT_OBTAINED, "aberta", world.owner.pk)
    assert _guide_owner(world, third.call_id) == (*owned, timezone.localdate(), 0)
    # The budget was released and committed before fresh controls, the call, the
    # client and that work were taken; nothing is locked after the budget.
    assert [fault for phase in phases for fault in conform(phase)] == []
    released = [i for i, phase in enumerate(phases) if _budget_locked(phase)]
    worked = [
        i
        for i, phase in enumerate(phases)
        if any(lock.table == CycleException._meta.db_table for lock in phase)
    ]
    assert len(released) == len(worked) == 1
    assert released[0] < worked[0]
    assert [lock.position for lock in phases[worked[0]] if lock.position][:5] == [
        *(1, 2, 3, 4),
        6,
    ]
    # A repeated settlement and a click of the same day change nothing and send
    # nothing: no second request, no document.
    rows = _kept(world.tenant_id, third.call_id), _guide_owner(world, third.call_id)
    assert recorder.run("repeat", settle) == "guia_nao_obtida"
    clicked = recorder.run("click", click)
    assert isinstance(clicked, pgmei.GuideOutcome)
    assert (clicked.code, clicked.call_id) == ("guia_nao_obtida", third.call_id)
    assert rows == (
        _kept(world.tenant_id, third.call_id),
        _guide_owner(world, third.call_id),
    )
    with tenant_context(world.tenant_id):
        assert ProviderCall.objects.count() == 1
        assert not Document.objects.filter(
            acquisition_receipt_ref=str(third.call_id)
        ).exists()
    recorder.settle()
    assert_call_invariants(
        recorder.trace,
        passes=[
            *[GRANT_DIED] * 3,
            *[("returned", "guia_nao_obtida")] * 2,
            ("returned", clicked),
        ],
        sends=0,
        owned=frozenset({NOT_OBTAINED}),
    )


def _budget_locked(phase: list[Any]) -> bool:
    return any(lock.mode == "ADVISORY" for lock in phase)


FIRST_ATTEMPT: Final = (
    *("attempts", "http_status", "provider_code", "response_digest"),
    *("x_request_tag", "billed", "settled_microbrl", "request_key"),
)


def test_e3b2_guide_lapsed_retry_keeps_the_first_401(
    guide_world: GuideWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a guide whose first send met a complete 401, and whose worker died
    # after the real second grant, before its second dispatch start.
    world = guide_world
    recorder, click = _guide(world, monkeypatch, Reply(status=401))
    second = _receipt_grant(recorder, click, monkeypatch, send_first=True)
    granted, first_slot, held = _receipt_call(second), _slot(second), _slot(second, 2)
    assert (granted.state, granted.attempts) == (CallState.CLAIMED, 1)
    assert (first_slot.state, held.state) == ("released", "reserved")
    assert _observed(recorder.trace[-1]) == [FIRST_401]
    journal = recorder.trace[-1].observations
    settle = _delivered(world, second.call_id)
    # When that second grant's lease runs out and the public settlement meets it.
    _expire_grant(second)
    recorder.run("lapsed retry", settle)
    lapsed = _receipt_call(second)
    # Then the same call is a retry again, counted once: not uncertain, not
    # cancelled, its one permitted retry still to use (G5's red).
    assert (lapsed.state, lapsed.abandoned_leases, lapsed.attempts) == (
        CallState.RETRY,
        1,
        1,
    )
    # Head only from here. The first attempt stands field for field, unbilled, its
    # slot untouched; only the current grant was revoked, its slot released once.
    assert [getattr(lapsed, name) for name in FIRST_ATTEMPT] == [
        getattr(granted, name) for name in FIRST_ATTEMPT
    ]
    assert (lapsed.fence, lapsed.lease_owner, lapsed.lease_until) == (
        second.fence + 1,
        None,
        None,
    )
    assert _stored(_slot(second)) == _stored(first_slot)
    assert _stored(_slot(second, 2)) == {
        **_stored(held),
        "state": "released",
        "version": held.version + 1,
    }
    assert _guide_state(second)[7] == (0, 0, 0)
    # Nothing resends it: a repeated settlement leaves the row, journal and wire.
    idle = _stored(lapsed)
    recorder.run("idle", settle)
    assert _stored(_receipt_call(second)) == idle
    assert recorder.trace[-1].observations == journal
    assert recorder.trace[-1].owned == frozenset()

    # A later authorized click uses that one retry: the second slot is booked
    # again once, sent once, and the same call is settled.
    def retry() -> object:
        with FakeSerpro((pgmei_support.das_reply(),)) as peer:
            return pgmei.obtain_das_guide(
                world.owner, world.tenant_id, world.cycle.pk, origin=peer.origin
            )

    clicked = recorder.run("click", retry)
    assert isinstance(clicked, pgmei.GuideOutcome)
    assert (clicked.code, clicked.call_id) == ("guia_existente", second.call_id)
    paid = _receipt_call(second)
    assert (paid.state, paid.attempts, paid.abandoned_leases) == (
        CallState.SUCCESS,
        2,
        1,
    )
    assert _stored(_slot(second)) == _stored(first_slot)
    assert (_slot(second, 2).pk, _slot(second, 2).state) == (held.pk, "known")
    assert _guide_state(second)[7] == (0, held.microbrl, 0)
    recorder.settle()
    assert {key: recorder.trace[-1].observations[key] for key in journal} == journal
    retried = ("raised", "Retry", "Retry in 5s")
    assert_call_invariants(
        recorder.trace,
        passes=[GRANT_DIED, retried, retried, ("returned", clicked)],
        sends=2,
        queued={n: _again(world, second.call_id) for n in (1, 2)},
    )

    # A separate day's first 401, with death before the retry claim. At 120 s
    # it must be owned as uncertain, never cancelled like a revoked grant.
    fresh, before, target = _unclaimed_retry(world, monkeypatch)
    assert target != second.call_id
    fresh.run("120 s", _delivered(world, target))
    fresh.settle()
    final = fresh.trace[-1]
    assert final.calls[target]["state"] == CallState.UNCERTAIN
    assert final.owned == frozenset({CLIENT_UNCERTAIN})
    assert final.observations == before.observations
    assert (final.slots, final.budgets) == (before.slots, before.budgets)
    assert_call_invariants(
        fresh.trace,
        passes=[("raised", "Retry", "Retry in 6s"), ("returned", "resultado_incerto")],
        sends=1,
        queued={0: _again(world, target, 6)},
        owned=frozenset({CLIENT_UNCERTAIN}),
    )


def _unclaimed_retry(
    world: GuideWorld, monkeypatch: pytest.MonkeyPatch
) -> tuple[Recorder, Snapshot, UUID]:
    """Death after the first 401, before any second grant or reservation."""
    tomorrow = timezone.localdate() + timedelta(days=1)
    monkeypatch.setattr(pgmei, "consolidation_day", lambda: tomorrow)
    fresh, obtain = _guide(world, monkeypatch, Reply(status=401))
    with monkeypatch.context() as cut:
        cut.setattr(call_protocol, "claim", _die)
        with pytest.raises(SystemExit):
            obtain()
    fresh.capture("death", "before retry claim")
    before = fresh.trace[-1]
    target = before.target
    assert target is not None
    row = before.calls[target]
    assert (row["state"], row["attempts"]) == (CallState.RETRY, 1)
    assert _observed(before) == [FIRST_401]
    [attempt] = [v for k, v in before.observations.items() if k[0] == target]
    assert attempt["billed"] == "nao"
    assert _firm_slots(before, target) == [(1, "released", 320_000)]
    now = sitfis_support.Clock(row["lease_until"] - timedelta(seconds=1))
    monkeypatch.setattr(timezone, "now", now.now)
    fresh.run("119 s", _delivered(world, target))
    assert fresh.trace[-1].calls[target] == row
    now.advance(seconds=1)
    return fresh, before, target


SCOPE: Final = ("tenant_id", "client_id", "operation", "request_key", "id")


class _CallLocks(Gate):
    """Each locking SELECT of the call table a thread runs: whether it can wait,
    the columns that scope it, its binds, and the SQLSTATE it ended in, if any."""

    def __init__(self) -> None:
        super().__init__("call-locks")
        self.found: list[tuple[str, tuple[str, ...], tuple[str, ...], str]] = []
        self.of_self: list[bool] = []

    def __call__(
        self,
        execute: Callable[..., object],
        sql: str,
        params: object,
        many: bool,
        context: object,
    ) -> object:
        if not re.search(lock_on(ProviderCall), sql, re.DOTALL):
            return execute(sql, params, many, context)
        table = ProviderCall._meta.db_table
        kind = "skip" if sql.rstrip().endswith("SKIP LOCKED") else "wait"
        columns = tuple(name for name in SCOPE if f'"{table}"."{name}" = %s' in sql)
        given = params if isinstance(params, list | tuple) else ()
        binds = tuple(str(value) for value in given)
        self.of_self.append(f'FOR UPDATE OF "{table}" SKIP LOCKED' in sql)
        try:
            value = execute(sql, params, many, context)
        except DatabaseError as error:
            state = str(getattr(error.__cause__, "sqlstate", ""))
            self.found.append((kind, columns, binds, state))
            raise
        self.found.append((kind, columns, binds, ""))
        return value

    def waited(self) -> list[tuple[str, tuple[str, ...], tuple[str, ...], str]]:
        """The locks that waited for the row, or could have."""
        return [lock for lock in self.found if lock[0] == "wait" or lock[3]]

    def scoped(self, call: ProviderCall) -> bool:
        """Whether a lock named the consumer's whole identity, OF its own table."""
        want = {call.tenant_id, call.client_id, call.operation, call.request_key}
        binds = {str(value) for value in (*want, call.pk)}
        return any(
            columns == SCOPE and own and binds <= set(bound)
            for (_, columns, bound, _), own in zip(
                self.found, self.of_self, strict=True
            )
        )


def _guide_rows(world: GuideWorld) -> tuple[Any, ...]:
    """Every row a guide settlement could write: call, money, work, guide, client."""
    with tenant_context(world.tenant_id):
        tables: tuple[Any, ...] = (ProviderCall, ProviderReservation, ProviderBudget)
        tables += (UsageRecord, CycleException, ExceptionInternal, IntegrationIssue)
        tables += (Document, type(world.termo.client))
        return tuple(list(m.objects.order_by("pk").values()) for m in tables)


def test_e3b2_guide_busy_yields_without_writing(
    guide_world: GuideWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a guide call whose grant is still live, and another session holding
    # exactly that call row.
    world = guide_world
    recorder, click = _guide(world, monkeypatch, pgmei_support.das_reply())
    ticket = _receipt_grant(recorder, click, monkeypatch)
    now = sitfis_support.Clock(timezone.now())
    monkeypatch.setattr(timezone, "now", now.now)
    with tenant_context(world.tenant_id):
        ProviderCall.objects.filter(pk=ticket.call_id).update(
            lease_until=now.now() + timedelta(seconds=60)
        )
    call, before = _receipt_call(ticket), _guide_rows(world)
    holder, held = page_cells._hold(call)
    locks, unchanged = _CallLocks(), list[bool]()

    def settle() -> None:
        with connection.execute_wrapper(locks):
            recorder.run("held", _delivered(world, call.pk))
        unchanged.append(_guide_rows(world) == before)
        assert held.fired == "page"
        assert not held.go.is_set()

    # When the public settlement meets the held row.
    skip = page_cells._skip_gate()
    ends = edge((holder, held), settle, skip)
    assert ends == {"actor": RETURNED, "page-holder": RETURNED}
    assert all(str(call.pk) in binds for _, _, binds, _ in locks.found), locks.found
    # Then no lock of the call waited for it: the blocked statement, its binds
    # and its lock-not-available are what the base records here (G3's red).
    assert locks.waited() == []
    # Head only from here. It yielded while the row was held, at a nonwaiting
    # lock of that tenant's call, and where it named the consumer's identity it
    # named all of it, OF its own table.
    assert (skip.fired, unchanged) == ("skip", [True])
    assert all({"tenant_id", "id"} <= set(columns) for _, columns, _, _ in locks.found)
    assert all(
        columns == SCOPE and own
        for (_, columns, _, _), own in zip(locks.found, locks.of_self, strict=True)
        if "request_key" in columns
    ), locks.found
    assert _guide_rows(world) == before
    recorder.settle()
    assert_call_invariants(
        recorder.trace,
        passes=[GRANT_DIED, ("raised", "Retry", "Retry in 65s")],
        sends=0,
        queued={1: _again(world, call.pk, 65)},
    )


def test_e3b2_guide_disposes_only_after_fresh_recheck(
    guide_world: GuideWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a settlement that has read a lapsed unsent grant and not yet taken
    # any control: paused at that first unlocked read.
    world = guide_world
    recorder, click = _guide(world, monkeypatch, pgmei_support.das_reply())
    lost = _receipt_grant(recorder, click, monkeypatch)
    _expire_grant(lost)
    call, held = _receipt_call(lost), _slot(lost)
    now = sitfis_support.Clock(timezone.now())
    monkeypatch.setattr(timezone, "now", now.now)
    table = ProviderCall._meta.db_table
    unlocked = rf'FROM "{table}" WHERE (?:(?! FOR (?:UPDATE|NO KEY|SHARE|KEY)).)*$'
    read = Gate("loser", {"discovered": ("after", unlocked)}, pause=True)
    locks = _CallLocks()
    settle = _delivered(world, call.pk)
    loser = Session("loser", lambda: recorder.run("loser", settle), read, locks)
    loser.start()
    try:
        assert read.reached.wait(10)
        assert locks.found == []
        # When a real claim recovers that grant and commits, and a separate claim
        # then commits a new grant of the same call.
        assert call_protocol.claim(world.tenant_id, call.pk) is None
        assert _guide_state(lost)[:2] == (CallState.RESERVED, 1)
        assert (_slot(lost).pk, _slot(lost).state) == (held.pk, "released")
        winner = call_protocol.claim(world.tenant_id, call.pk)
        assert winner is not None
        assert (winner.call_id, winner.fence, winner.owner != lost.owner) == (
            call.pk,
            lost.fence + 2,
            True,
        )
        assert (_slot(winner).pk, _slot(winner).state) == (held.pk, "reserved")
        fresh = _guide_rows(world)
    finally:
        # Only now does the paused settlement go on.
        read.go.set()
        loser.join(30)
    assert loser.outcome == RETURNED
    assert all(str(call.pk) in binds for _, _, binds, _ in locks.found), locks.found
    # Then the loser took no waiting lock of the call on its way: the base's two
    # blocking statements and their binds are what is recorded here (G4's red).
    assert locks.waited() == []
    # Head only from here. It locked the consumer's whole identity without
    # waiting, read the live winner, and wrote, released and sent nothing.
    assert locks.scoped(call), locks.found
    assert _guide_rows(world) == fresh
    assert _guide_state(winner)[:2] == (CallState.CLAIMED, 1)
    # The winner's own ticket still starts its dispatch.
    assert call_protocol.begin_io(winner).claim == winner
    recorder.settle()
    assert_call_invariants(
        recorder.trace,
        passes=[GRANT_DIED, ("raised", "Retry", "Retry in 125s")],
        sends=0,
        queued={1: _again(world, call.pk, 125)},
    )


LOST: Final = {
    # loss: what a fresh request of the same actor meets once only that is gone
    "link": "sem_vinculo_serpro",
    "termo": "termo_ausente",
    "actor": "acesso_negado",
}


def _lose_guide_access(
    world: GuideWorld, patch: pytest.MonkeyPatch, settings: SettingsWrapper, loss: str
) -> None:
    """Remove one thing a new guide needs, and show a fresh request now meets it.

    The scanner is no admission gate: its loss is shown at an ingestion
    (`_unstored_guide`), never as a refused request.
    """
    with tenant_context(world.tenant_id):
        if loss == "link":
            ClientProviderLink.objects.filter(pk=world.link.pk).update(
                status=LinkStatus.REVOGADA, version=F("version") + 1
            )
        elif loss == "termo":
            head = termo_head(world.link.connection_id)
            assert head is not None
            assert head.valid_until is not None
            expired = head.valid_until + timedelta(days=1)
            patch.setattr(timezone, "localdate", lambda: expired)
        elif loss == "actor":
            seat = Membership.objects.filter(user=world.owner)
            assert seat.update(role=TenantRole.STAFF_ACCOUNTANT) == 1
        else:
            settings.CLAMAV_ENABLED = False
    if loss in LOST:
        assert _delivered(world)() == LOST[loss]


def _unstored_guide(world: GuideWorld, patch: pytest.MonkeyPatch) -> None:
    """Another day's emission sent with the scanner off: billed, not stored, owned
    as uncertain and never sent again. It is no stored success to adopt."""
    tomorrow = timezone.localdate() + timedelta(days=1)
    patch.setattr(pgmei, "consolidation_day", lambda: tomorrow)
    with tenant_context(world.tenant_id):
        earlier = set(ProviderCall.objects.values_list("pk", flat=True))
        links = EvidenceLink.objects.count()
    with FakeSerpro((pgmei_support.das_reply(),)) as peer:
        clicks = [
            pgmei.obtain_das_guide(
                world.owner, world.tenant_id, world.cycle.pk, origin=peer.origin
            )
            for _ in range(2)
        ]
        assert len(peer.requests) == 1
    with tenant_context(world.tenant_id):
        call = ProviderCall.objects.exclude(pk__in=earlier).get()
        assert {click.call_id for click in clicks} == {call.pk}
        assert (call.state, call.http_status, call.provider_code, call.billed) == (
            CallState.UNCERTAIN,
            200,
            "guia_nao_armazenada",
            "sim",
        )
        refs = str(call.pk)
        assert not Document.objects.filter(acquisition_receipt_ref=refs).exists()
        assert IntegrationIssue.objects.filter(evidence_refs=[refs]).count() == 1
        assert EvidenceLink.objects.count() == links


@pytest.mark.parametrize("loss", ["link", "termo", "actor", "scanner"])
def test_e3b2_guide_recorded_original_precedes_lost_access(
    guide_world: GuideWorld,
    monkeypatch: pytest.MonkeyPatch,
    settings: SettingsWrapper,
    loss: str,
) -> None:
    # Given a real paid 200: the private guide stored and the call finalized a
    # success, both committed, and the worker dead before any projection.
    world = guide_world
    recorder, click = _guide(world, monkeypatch, pgmei_support.das_reply())
    with monkeypatch.context() as cut:
        _die_finalizing(cut, firm=False, restored=False)
        assert isinstance(recorder.run("paid", click), SystemExit)
    target = recorder.trace[-1].target
    assert target is not None
    paid = _kept(world.tenant_id, target)
    with tenant_context(world.tenant_id):
        call = ProviderCall.objects.get(pk=target)
        guide = Document.objects.values().get(acquisition_receipt_ref=str(target))
        assert not EvidenceLink.objects.exists()
    assert (call.state, call.http_status, call.billed) == (
        CallState.SUCCESS,
        200,
        "sim",
    )
    assert (guide["sha256"], guide["portal_visible"]) == (
        hashlib.sha256(pgmei_support.GUIDE_PDF).hexdigest(),
        False,
    )
    assert _firm_slots(recorder.trace[-1], target) == [(1, "known", 320_000)]
    # And only this access gone before the next pass.
    _lose_guide_access(world, monkeypatch, settings, loss)
    projected: list[tuple[object, ...]] = []
    project = pgmei._settle_success

    def seen(row: ProviderCall, cycle_id: UUID | None, actor: User | None) -> str:
        projected.append((row.pk, cycle_id, actor))
        return project(row, cycle_id, actor)

    monkeypatch.setattr(pgmei, "_settle_success", seen)

    def settle() -> str:
        return pgmei.settle_guide(world.tenant_id, target)

    # When the settlement that sends nothing, the daily sweep's, meets that call.
    assert recorder.run(loss, settle) == "guia_obtida"
    # Then the recorded guide is linked once, firm-only, in the open cycle, for
    # the person who asked for it; the call, its one billed slot and the stored
    # document stand, and nothing was sent, bought or scanned again.
    with tenant_context(world.tenant_id):
        [link] = EvidenceLink.objects.select_related("request")
        assert (link.document_id, link.submitted_by_id, link.request.cycle_id) == (
            guide["id"],
            world.owner.pk,
            world.cycle.pk,
        )
        assert link.request.state == pgmei.FIRM_ONLY_STATE
        stored = Document.objects.filter(acquisition_origin="provedor_federal")
        assert list(stored.values()) == [guide]
    assert (_kept(world.tenant_id, target), projected) == (
        paid,
        [(target, None, None)],
    )
    adopted = _guide_rows(world)
    assert recorder.run("repeat", settle) == "guia_obtida"
    with tenant_context(world.tenant_id):
        assert [row.pk for row in EvidenceLink.objects.all()] == [link.pk]
    assert _guide_rows(world) == adopted
    if loss == "scanner":
        _unstored_guide(world, monkeypatch)
    recorder.settle()
    assert_call_invariants(
        recorder.trace,
        passes=[GRANT_DIED, *[("returned", "guia_obtida")] * 2],
        sends=1,
    )


def _firm_rows(world: World) -> tuple[Any, ...]:
    """Every firm-side row a termo submission could write."""
    with tenant_context(world.termo.tenant.pk):
        tables: tuple[Any, ...] = (FirmProviderCall, FirmAttempt, FirmSlot)
        tables += (FirmAuthorization, ProviderConnection, FirmIntegrationIssue)
        tables += (ProviderReservation, ProviderBudget)
        return tuple(list(m.objects.order_by("pk").values()) for m in tables)


def _held_firm(tenant: UUID, call_id: UUID) -> tuple[Session, Gate]:
    gate = Gate("firm-holder", pause=True)

    def hold() -> None:
        with tenant_context(tenant):
            FirmProviderCall.objects.select_for_update().get(pk=call_id)
            gate.hit("held")

    return Session("firm-holder", hold), gate


def _held_claim(world: World, call_id: UUID, locked: str) -> tuple[object, ...]:
    """A real firm claim of a call another session holds: what it returned, the
    nonwaiting lock it met and whether every firm row stayed as it was."""
    tenant, before = world.termo.tenant.pk, _firm_rows(world)
    holder, held = _held_firm(tenant, call_id)
    claims: list[object] = []
    stable: list[bool] = []

    def claim() -> None:
        claims.append(firm_calls.firm_claim(tenant, call_id))
        stable.append(_firm_rows(world) == before)
        assert held.fired == "held"
        assert not held.go.is_set()

    skipped = Gate("MainThread", {"skip": ("after", locked)})
    ends = edge((holder, held), claim, skipped)
    assert ends == {"actor": RETURNED, "firm-holder": RETURNED}
    return claims, skipped.fired, stable


def test_e3b2_termo_busy_claim_yields_without_writing(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given the public termo submission paused after its committed reservation,
    # before its own claim.
    tenant = world.termo.tenant.pk
    sends = len(world.sent("/Apoiar"))
    recorder, submit = _termo(world, monkeypatch, Reply(reset=True))
    results: list[CallResult] = []
    public = submit_termo

    def submitted(actor: User, firm: UUID, sent: TermoSubmission) -> CallResult:
        results.append(public(actor, firm, sent))
        return results[-1]

    monkeypatch.setitem(globals(), "submit_termo", submitted)
    entry = Gate("wrapper", pause=True)
    entry.at(monkeypatch, termo_writer, "firm_claim", "claim")
    locked = lock_on(FirmProviderCall) + r".*SKIP LOCKED"
    yielded = Gate("wrapper", {"skip": ("after", locked)})
    wrapper = Session("wrapper", lambda: recorder.run("submit", submit), yielded)
    wrapper.start()
    holder, held = None, None
    try:
        assert entry.reached.wait(30)
        with tenant_context(tenant):
            reserved = FirmProviderCall.objects.get(state=CallState.RESERVED)
        before = _firm_rows(world)
        # When that reserved row is held at a real claim's entry and exit, then
        # the claim yields at its nonwaiting lock and writes nothing.
        assert _held_claim(world, reserved.pk, locked) == ([None], "skip", [True])
        # And once a real competitor has claimed that call and committed its
        # grant, the same holds for the wrapper's own claim and return.
        ticket = firm_calls.firm_claim(tenant, reserved.pk)
        assert ticket is not None
        granted = _firm_rows(world)
        holder, held = _held_firm(tenant, reserved.pk)
        holder.start()
        assert held.reached.wait(30)
        entry.go.set()
        wrapper.join(30)
        kept = (_firm_rows(world) == granted, held.fired, held.go.is_set())
    finally:
        entry.go.set()
        if held is not None and holder is not None:
            held.go.set()
            holder.join(30)
        wrapper.join(30)
    assert (wrapper.outcome, yielded.fired) == (RETURNED, "skip")
    assert kept == (True, "held", False)
    # The wrapper's result is transient: nothing uncertain is stored, no work is
    # opened, and the firm slot is the one zero-price reservation.
    assert [
        (result.state, result.http_status, result.provider_code, result.billed)
        for result in results
    ] == [(CallState.UNCERTAIN, None, "claim_indisponivel", "nao")]
    assert _firm_rows(world) == granted
    live = recorder.trace[-1]
    assert (live.calls[reserved.pk]["state"], _firm_slots(live, reserved.pk)) == (
        CallState.CLAIMED,
        [(1, "reserved", 0)],
    )
    # After the release the competitor's ticket goes on: one submission, no send.
    assert firm_calls.firm_begin_io(ticket).claim == ticket
    recorder.settle()
    with tenant_context(tenant):
        assert FirmProviderCall.objects.filter(pk=reserved.pk).count() == 1
        assert list(FirmIntegrationIssue.objects.order_by("pk").values()) == before[5]
    assert len(world.sent("/Apoiar")) == sends
    assert_call_invariants(
        recorder.trace, passes=[("returned", CallState.UNCERTAIN)], sends=0
    )


def test_e3b2_termo_lost_actor_preserves_recorded_submission(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a genuine manual termo submission SERPRO accepted, and its submitter
    # since without the permission to manage integrations; nothing else changed.
    tenant, connection = world.termo.tenant.pk, world.termo.connection.pk
    recorder, submit = _termo(world, monkeypatch, pagtoweb_support.termo_reply())
    assert recorder.run("submit", submit) == CallState.SUCCESS
    sends = len(world.sent("/Apoiar"))
    assert access(world, TenantRole.STAFF_ACCOUNTANT) == TenantRole.OWNER
    with tenant_context(tenant):
        version = ProviderConnection.objects.get(pk=connection).version
        accepted = FirmAuthorization.objects.order_by("-created_at", "-pk").first()
        events = list(Event.objects.order_by("pk").values())
    assert accepted is not None
    before = _firm_rows(world)
    opened: list[tuple[object, ...]] = []
    document = termo_writer._locked_document

    def locked(actor: User, submission: TermoSubmission) -> object:
        opened.append(
            (
                *(actor.pk, submission.connection_id, submission.document_id),
                *(submission.expected_version, submission.automatic),
            )
        )
        return document(actor, submission)

    def reserved(*args: object) -> Never:
        pytest.fail(f"the recovery reserved a call: {args}")

    monkeypatch.setattr(termo_writer, "_locked_document", locked)
    monkeypatch.setattr(termo_writer, "firm_reserve", reserved)

    def recover() -> None:
        termo_writer.recover_procurador(tenant, connection, world.termo.parties)

    # When the broker's recovery resubmits for the recorded submitter.
    recorder.run("recover", recover)
    recorder.settle()
    # Then it is refused at the permission, as an automatic submission of that
    # same person, document and fresh version, before any reservation; the
    # accepted termo and every recorded row stand, and nothing is sent or opened.
    assert opened == [
        (
            *(world.termo.actor.pk, connection, accepted.signed_document_id),
            *(version, True),
        )
    ]
    assert _firm_rows(world) == before
    with tenant_context(tenant):
        assert list(Event.objects.order_by("pk").values()) == events
        head = termo_head(connection)
    assert head is not None
    assert (head.pk, len(world.sent("/Apoiar"))) == (accepted.pk, sends)
    assert_call_invariants(
        recorder.trace,
        passes=[
            ("returned", CallState.SUCCESS),
            ("raised", "PermissionDenied", ""),
        ],
        sends=1,
    )


# E-3c: the peer's declaration and the adapter's decision are separate contracts.
_PARTIES: Final = Parties(CONTRATANTE, FIRM, FIRM)
_ENCODING: Final = "codificacao_nao_permitida"
_SIZE: Final = "resposta_excede_limite"
_DECLARED: Final = pytest.mark.parametrize(
    ("status", "length", "code"),
    [(200, "5242881", _SIZE), (299, "invalid", "resposta_invalida")],
    ids=["oversize-200", "invalid-299"],
)


@_DECLARED
def test_e3c_declared_boundary(status: int, length: str, code: str) -> None:
    request = build_request("SP-TERMO", _PARTIES, {"xml": "PHRlcm1vLz4="})
    reply = Reply(status, b"", (("Content-Length", length),), declared_length=False)
    with FakeSerpro((reply,)) as peer, pytest.raises(TransportFailure) as caught:
        permitted_send(
            ProviderTransport("serpro", "fake", peer.origin), "SP-TERMO", request
        )

    assert [(r.method, r.path) for r in peer.requests] == [("POST", "/Apoiar")]
    assert not peer.replies
    # A reset or a later body read is not delivery to the declaration check.
    frame = caught.traceback[-1].frame
    assert frame.code.raw is transport_wire._check_declared.__code__
    response = frame.f_locals["response"]
    assert response.raw.headers.getlist("Content-Length") == [length]
    assert (response.status_code, response.raw.tell()) == (status, 0)
    assert astuple(caught.value.result()) == (
        "falhou",
        status,
        code,
        "desconhecido",
        "",
        None,
        "",
    )


def _adapter_refusal(
    operation: str, status: int | None, code: str
) -> tuple[CallResult, bool, bool]:
    """Synthetic dispatch only: inject the wire exception, never its result."""
    transport = Mock(spec=ProviderTransport, environment="fake")
    transport.send.side_effect = TransportFailure(code, status)
    adapter = SerproAdapter(transport, _PARTIES, {"xml": "PHRlcm1vLz4="})
    request = build_request(operation, _PARTIES, adapter.data, environment="fake")
    dispatch = Mock()
    dispatch.receipt.operation = operation
    dispatch.receipt.attempt_id = uuid4()
    dispatch.receipt.request_digest = hashlib.sha256(request.body).hexdigest()
    result = adapter.send(dispatch)
    transport.send.assert_called_once()
    return result, adapter.response is None, adapter.termo is None


@_DECLARED
def test_e3c_declared_adapter(status: int, length: str, code: str) -> None:
    result, empty, token_free = _adapter_refusal("SP-TERMO", status, code)
    assert astuple(result) == ("incerta", status, code, "desconhecido", "", None, "")
    assert empty
    assert token_free


@pytest.mark.parametrize(
    ("operation", "status", "code", "state"),
    [
        ("SP-TERMO", 199, _ENCODING, "falhou"),
        ("SP-TERMO", 300, _ENCODING, "falhou"),
        ("SP-TERMO", 401, _ENCODING, "falhou"),
        ("SP-TERMO", None, _ENCODING, "incerta"),
        ("SP-TERMO", 200, "conexao_interrompida", "falhou"),
        ("SP-SIT-P", 200, _ENCODING, "falhou"),
    ],
    ids=[
        "below-199",
        "above-300",
        "outside-401",
        "no-status",
        "other-code-200",
        "sit-p-200",
    ],
)
def test_e3c_adapter_confinement(
    operation: str, status: int | None, code: str, state: str
) -> None:
    result, empty, token_free = _adapter_refusal(operation, status, code)
    assert astuple(result) == (state, status, code, "desconhecido", "", None, "")
    assert empty
    assert token_free


# E-3c (review v2 :2256): the peer that failed decides the result, not its status
# and code. Each row is the failing peer's reply and the adapter's result; F and U
# are a wire failure's result, falhou or incerta, with no reply kept.
_TOKENS: Final = Reply(
    body=b'{"access_token":"synthetic","jwt_token":"synthetic","expires_in":60}'
)
_GZIP: Final = (("Content-Encoding", "gzip"),)
_INVALID: Final = "resposta_invalida"
# Named here, not in the test: a failing row's traceback echoes the test's source,
# and no evidence may hold the request payload.
_DADOS: Final[JSONValue] = {"xml": "PHRlcm1vLz4="}
_Row = tuple[Reply, tuple[str | int | None, ...]]


def _declaring(status: int, length: str) -> Reply:
    return Reply(status, b"", (("Content-Length", length),), declared_length=False)


def _streamed(size: int) -> Reply:
    return Reply(body=b"x" * size, declared_length=False)


def _f(status: int, code: str) -> tuple[str | int | None, ...]:
    return ("falhou", status, code, "desconhecido", "", None, "")


def _u(status: int | None, code: str) -> tuple[str | int | None, ...]:
    return ("incerta", status, code, "desconhecido", "", None, "")


# The broker client reads at most 65,536 bytes, the SERPRO send XML_LIMIT.
_BROKER_ROWS: Final[dict[str, _Row]] = {
    "broker-json-200": (Reply(body=b"{"), _f(200, _INVALID)),
    "broker-gzip-200": (Reply(headers=_GZIP), _f(200, _ENCODING)),
    "broker-length-200": (_declaring(200, "invalid"), _f(200, _INVALID)),
    "broker-declared-299": (_declaring(299, "65537"), _f(299, _SIZE)),
    "broker-stream-200": (_streamed(65537), _f(200, _SIZE)),
    "broker-refused-500": (Reply(500), _u(None, "broker_recusado")),
    "broker-shape-200": (Reply(body=b"[]"), _u(None, "broker_resposta_invalida")),
    "broker-gzip-401": (Reply(401, headers=_GZIP), _f(401, _ENCODING)),
}
_PROVIDER_ROWS: Final[dict[str, _Row]] = {
    "provider-gzip-401": (Reply(401, headers=_GZIP), _f(401, _ENCODING)),
    # A complete reply is no wire failure: it is kept, and the termo parser refuses it.
    "provider-json-200": (
        Reply(body=b"{"),
        ("incerta", 200, "resposta_termo_invalida", "nao", _sha("{"), None, ""),
    ),
    "provider-gzip-200": (Reply(headers=_GZIP), _u(200, _ENCODING)),
    "provider-length-200": (_declaring(200, "invalid"), _u(200, _INVALID)),
    "provider-declared-299": (_declaring(299, "5242881"), _u(299, _SIZE)),
    "provider-stream-200": (_streamed(transport_wire.XML_LIMIT + 1), _u(200, _SIZE)),
}


@pytest.mark.parametrize("row", [*_BROKER_ROWS, *_PROVIDER_ROWS])
def test_e3c_response_origin(monkeypatch: pytest.MonkeyPatch, row: str) -> None:
    # Given production mode with the token broker and SERPRO as loopback peers, only
    # the row's peer failing, and a firm-shaped SP-TERMO dispatch of the real envelope.
    asked = row in _PROVIDER_ROWS
    reply, expected = (_PROVIDER_ROWS if asked else _BROKER_ROWS)[row]
    adapter = SerproAdapter(ProviderTransport("serpro", "producao"), _PARTIES, _DADOS)
    envelope = build_request(
        "SP-TERMO", _PARTIES, adapter.data, environment=adapter.transport.environment
    )
    ticket = firm_calls.FirmClaim(uuid4(), uuid4(), 1, uuid4(), 1)
    receipt = provider_journal.FirmJournalRecord(
        tenant_id=ticket.tenant_id,
        authorization_id=uuid4(),
        connection_id=uuid4(),
        submission_id=ticket.call_id,
        attempt_id=ticket.owner,
        attempt_number=1,
        fence=ticket.fence,
        execution_epoch=ticket.execution_epoch,
        operation="SP-TERMO",
        operation_revision="v1",
        operation_class="registration",
        provider="serpro",
        environment="producao",
        request_key=_sha(row),
        request_digest=hashlib.sha256(envelope.body).hexdigest(),
        occurred_at=timezone.now(),
    )
    # A fresh synthetic secret per row, so that no evidence can hold it either.
    monkeypatch.setenv("SERPRO_BROKER_SECRET", uuid4().hex)
    with (
        ScriptedProvider((_TOKENS,) if asked else (reply,)) as broker,
        ScriptedProvider((reply,) if asked else ()) as serpro,
    ):
        monkeypatch.setattr(token_broker, "BROKER_URL", f"{broker.origin}/token")
        monkeypatch.setitem(transport.ORIGINS, ("serpro", "producao"), serpro.origin)
        # When the real adapter sends it once, inside one wire window.
        with wire_window("serpro", "producao", "SP-TERMO"):
            result = adapter.send(firm_calls.FirmDispatch(ticket, receipt))
    # Then the broker was asked once, and SERPRO once only after the broker answered;
    # only a complete reply is kept, never a token; and the result is the row's.
    sent = [("POST", "/Apoiar")] if asked else []
    assert [(r.method, r.path) for r in broker.requests] == [("POST", "/token")]
    assert [(r.method, r.path) for r in serpro.requests] == sent
    assert (adapter.response is not None, adapter.termo is not None) == (
        bool(expected[4]),
        False,
    )
    assert astuple(result) == expected


_CALL: Final = FirmProviderCall._meta.db_table
_ATTEMPT: Final = FirmAttempt._meta.db_table
_ZERO: Final = FirmSlot._meta.db_table
_ISSUE: Final = FirmIntegrationIssue._meta.db_table
_BUDGET: Final = ProviderBudget._meta.db_table
_CONNECTION: Final = ProviderConnection._meta.db_table
_TENANT: Final = Tenant._meta.db_table


@dataclass(frozen=True, slots=True)
class _FirmSQL:
    """SQL beside the lock trace, including ordinary saves that take no new lock."""

    tx: int
    pid: int
    sql: str
    binds: tuple[str | UUID | int | None, ...]

    def bound(self, name: str) -> str | UUID | int | None:
        [match] = re.finditer(rf'"{name}" = %s', self.sql)
        return self.binds[self.sql[: match.start()].count("%s")]


@contextmanager
def _firm_trace() -> Iterator[tuple[list[list[Lock]], list[_FirmSQL]]]:
    rows: list[_FirmSQL] = []
    with LockRecorder().transactions() as transactions:

        def record[T, C](
            execute: Callable[..., T],
            sql: str,
            params: Sequence[str | UUID | int | None] | None,
            many: bool,
            context: C,
        ) -> T:
            if " FOR " in sql or sql.startswith(
                (
                    "SAVEPOINT",
                    "RELEASE SAVEPOINT",
                    "ROLLBACK",
                    "UPDATE ",
                    "INSERT INTO ",
                    "DELETE ",
                )
            ):
                pid = connection.connection.info.backend_pid
                rows.append(
                    _FirmSQL(len(transactions) - 1, pid, sql, tuple(params or ()))
                )
            return execute(sql, params, many, context)

        with connection.execute_wrapper(record):
            yield transactions, rows


def _issue_lookup(row: _FirmSQL, call: FirmProviderCall) -> None:
    assert (
        row.bound("tenant_id"),
        row.bound("connection_id"),
        row.bound("reason"),
    ) == (call.tenant_id, call.connection_id, UNCERTAIN)
    assert '"state" IN (%s, %s)' in row.sql
    assert row.binds[-2:] == ACTIVE_STATES
    assert row.sql.endswith("FOR UPDATE")


def _firm_parents(
    phases: list[list[Lock]], call: FirmProviderCall, slot: FirmSlot
) -> None:
    """Compare ordered immediate FK identities with the independent trigger read."""
    truth = catalog.live()
    ids = {
        "call_id": call.pk,
        "connection_id": call.connection_id,
        "authorization_id": call.authorization_id,
        "budget_id": slot.budget_id,
    }
    for child in (_CALL, _ZERO, _ATTEMPT, _ISSUE):
        events = [catalog.INSERTS]
        if child == _CALL:
            events.append(catalog.UPDATES)  # reserve saves the inserted row again
        expected = []
        for event in events:
            for parent, columns, key in truth[event][child]:
                assert key is not None
                assert set(columns) == {"tenant_id", key}
                expected.append((parent, "KEY SHARE", str(ids[key])))
        assert [
            (lock.table, lock.mode, lock.row)
            for phase in phases
            for lock in phase
            if lock.via == child
        ] == expected


def _submission_order(
    trace: tuple[list[list[Lock]], list[_FirmSQL]],
    call: FirmProviderCall,
    slot: FirmSlot,
) -> None:
    transactions, rows = trace
    phases = [
        tx for tx in transactions if any(k.table == _CALL and not k.via for k in tx)
    ]
    reserve, claim, begin, finalize = phases
    assert [fault for tx in phases for fault in conform(tx)] == []
    assert judge(finalize, controls=2) == []
    _firm_parents(phases, call, slot)
    tenant, conn, target = str(call.tenant_id), str(call.connection_id), str(call.pk)
    controls = [
        Lock(1, _TENANT, "NO KEY UPDATE", row=tenant),
        Lock(2, _CONNECTION, "NO KEY UPDATE", row=conn),
    ]
    budget = Lock(10, "240110", "ADVISORY", row="")
    assert [k for k in reserve if not k.via] == [
        *controls,
        Lock(4, _CALL, "UPDATE"),
        Lock(4, _CALL, "INSERT", row=target),
        budget,
        Lock(10, _BUDGET, "UPDATE"),
        Lock(10, _ZERO, "INSERT", row=str(slot.pk)),
    ]
    for phase in (claim, begin):
        assert [k for k in phase if not k.via] == [
            *controls,
            Lock(4, _CALL, "UPDATE", wait=phase is begin, row=target),
            budget,
            Lock(10, _BUDGET, "UPDATE", row=str(slot.budget_id)),
        ]
    attempt = FirmAttempt.objects.get(call=call)
    issue = FirmIntegrationIssue.objects.get(call=call)
    assert [k for k in finalize if not k.via and k.position] == [
        Lock(1, _TENANT, "SHARE", row=tenant),
        Lock(2, _CONNECTION, "SHARE", row=conn),
        Lock(4, _CALL, "UPDATE", row=target),
        Lock(4, _ATTEMPT, "INSERT", row=str(attempt.pk)),
        Lock(10, _ZERO, "UPDATE"),
        Lock(11, _ISSUE, "UPDATE"),
        Lock(11, _ISSUE, "INSERT", row=str(issue.pk)),
    ]
    [skip] = [r for r in rows if r.sql.endswith("SKIP LOCKED")]
    assert transactions[skip.tx] is claim
    assert skip.bound("id") == call.pk
    _release_before_issue(
        [r for r in rows if transactions[r.tx] is finalize], call, slot
    )


def _release_before_issue(
    rows: list[_FirmSQL], call: FirmProviderCall, slot: FirmSlot
) -> None:
    assert len({row.pid for row in rows}) == 1
    assert not any(row.sql.startswith("ROLLBACK") for row in rows)
    inserted, saved, locked, released, lookup, opened = [
        row
        for row in rows
        if any(f'"{table}"' in row.sql for table in (_CALL, _ATTEMPT, _ZERO, _ISSUE))
        and not row.sql.startswith("SELECT 1 ")
        and not re.search(lock_on(FirmProviderCall), row.sql)
    ]
    assert inserted.sql.startswith(f'INSERT INTO "{_ATTEMPT}"')
    assert saved.sql.startswith(f'UPDATE "{_CALL}"')
    assert saved.bound("id") == call.pk
    assert (
        saved.bound("lease_owner"),
        saved.bound("fence"),
        saved.bound("execution_epoch"),
    ) == (call.x_request_tag, call.fence, call.execution_epoch)
    assert locked.sql.endswith("FOR UPDATE")
    assert (
        locked.bound("tenant_id"),
        locked.bound("call_id"),
        locked.bound("attempt_number"),
        locked.bound("state"),
    ) == (call.tenant_id, call.pk, 1, "reserved")
    assert released.sql.startswith(f'UPDATE "{_ZERO}"')
    assert (
        released.bound("id"),
        released.bound("state"),
        released.bound("microbrl"),
    ) == (slot.pk, "released", 0)
    _issue_lookup(lookup, call)
    assert opened.sql.startswith(f'INSERT INTO "{_ISSUE}"')


def _daily_order(
    trace: tuple[list[list[Lock]], list[_FirmSQL]], call: FirmProviderCall
) -> None:
    transactions, rows = trace
    assert [fault for tx in transactions for fault in conform(tx)] == []
    [phase] = [tx for tx in transactions if any(k.table == _ISSUE for k in tx)]
    assert phase == [
        Lock(1, _TENANT, "SHARE", row=str(call.tenant_id)),
        Lock(2, _CONNECTION, "SHARE", row=str(call.connection_id)),
        Lock(4, _CALL, "KEY SHARE", row=str(call.pk)),
        Lock(11, _ISSUE, "UPDATE"),
    ]
    [lookup] = [row for row in rows if f'"{_ISSUE}"' in row.sql]
    assert transactions[lookup.tx] is phase
    _issue_lookup(lookup, call)
    assert not any(_ZERO in row.sql or _ATTEMPT in row.sql for row in rows)


def _observe_submission(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[list[tuple[str, CallResult, bool]], list[FirmDispatch]]:
    """Keep the adapter return before RETRY coercion and the public return before
    _termo projects its state. No provider body or token leaves the adapter.
    """
    seen: list[tuple[str, CallResult, bool]] = []
    attempts: list[FirmDispatch] = []
    send, record, public = (
        SerproAdapter.send,
        firm_calls.firm_record_result,
        submit_termo,
    )

    def sent(adapter: SerproAdapter, dispatch: FirmDispatch) -> CallResult:
        attempts.append(dispatch)
        result = send(adapter, dispatch)
        seen.append(("adapter", result, connection.in_atomic_block))
        seen.append(("response", result, adapter.response is not None))
        seen.append(("token", result, adapter.termo is not None))
        return result

    def recorded(dispatch: FirmDispatch, result: CallResult) -> None:
        attempts.append(dispatch)
        seen.append(("journal", result, connection.in_atomic_block))
        record(dispatch, result)

    def submitted(actor: User, firm: UUID, submission: TermoSubmission) -> CallResult:
        result = public(actor, firm, submission)
        seen.append(("public", result, connection.in_atomic_block))
        return result

    monkeypatch.setattr(SerproAdapter, "send", sent)
    monkeypatch.setattr(firm_calls, "firm_record_result", recorded)
    monkeypatch.setitem(globals(), "submit_termo", submitted)
    return seen, attempts


def _firm_identity(call: FirmProviderCall, recorder: Recorder, world: World) -> None:
    seed, entry, grant, send, returned, settled = recorder.trace
    assert [s.kind for s in recorder.trace] == [
        "seed",
        "claim-entry",
        "claim-exit",
        "send",
        "pass",
        "settle",
    ]
    assert seed.target is None
    target = call.pk
    assert [s.target for s in recorder.trace[1:]] == [target] * 5
    assert entry.calls[target]["state"] == CallState.RESERVED
    assert grant.calls[target]["state"] == CallState.CLAIMED
    assert _firm_slots(send, target) == [(1, "reserved", 0)]
    assert _firm_slots(settled, target) == [(1, "released", 0)]
    [before], [after] = seed.budgets, settled.budgets
    money = ("id", "reserved", "known_liability", "uncertain_exposure")
    assert [before[k] for k in money] == [after[k] for k in money]
    assert returned.calls[target] == settled.calls[target]
    ticket = send.ticket
    assert ticket is not None
    tenant = world.termo.tenant.pk
    assert (ticket.tenant_id, ticket.call_id, send.label) == (
        tenant,
        target,
        "SP-TERMO",
    )
    assert (call.fence, call.execution_epoch, call.lease_owner, call.x_request_tag) == (
        ticket.fence,
        ticket.execution_epoch,
        ticket.owner,
        ticket.owner,
    )
    assert (grant.calls[target]["lease_owner"], grant.calls[target]["fence"]) == (
        ticket.owner,
        ticket.fence,
    )
    assert call.attempts == 1
    assert call.dispatch_started_at == send.calls[target]["dispatch_started_at"]
    assert call.finalized_at is not None
    assert call.lease_until is not None
    assert call.finalized_at < call.lease_until
    [request] = world.sent("/Apoiar")
    headers = {key.lower(): value for key, value in request.headers}
    assert (request.method, headers["accept-encoding"], headers["x-request-tag"]) == (
        "POST",
        "identity",
        ticket.owner.hex,
    )
    assert call.request_digest == hashlib.sha256(request.body).hexdigest()
    assert call.request_key == _sha(
        f"{call.authorization_id}:{world.termo.connection.pk}"
    )
    assert (
        call.tenant_id,
        call.connection_id,
        call.authorization.signed_document_id,
    ) == (tenant, world.termo.connection.pk, world.termo.document.pk)
    assert (call.operation, call.operation_revision, call.operation_class) == (
        "SP-TERMO",
        "v1",
        "registration",
    )
    assert (call.provider, call.environment) == ("serpro", "fake")
    attempt = FirmAttempt.objects.get(call=call)
    assert (
        attempt.tenant_id,
        attempt.attempt_id,
        attempt.fence,
        attempt.occurred_at,
    ) == (tenant, ticket.owner, ticket.fence, call.dispatch_started_at)
    assert (attempt.attempt_number, attempt.observation) == (1, "result")
    assert_call_invariants(
        recorder.trace,
        passes=[("returned", CallState.UNCERTAIN)],
        sends=1,
        owned=frozenset({FIRM_UNCERTAIN}),
    )


def _accepted_head(world: World) -> tuple[UUID, UUID, datetime, date | None]:
    conn = world.termo.connection.pk
    head = termo_head(conn)
    assert head is not None
    assert head.status == "aceito"
    assert termo_in_force(conn, timezone.localdate())
    return head.pk, head.signed_document_id, head.submitted_at, head.valid_until


def _owned_submission(
    world: World, call: FirmProviderCall
) -> tuple[UUID, tuple[UUID, UUID, datetime, date | None]]:
    with tenant_context(call.tenant_id):
        assert _termo_outcomes(call) == ["enviado"]
        issue = _one_firm_issue(world, call.pk, UNCERTAIN)
        assert FirmIntegrationIssue.objects.get(pk=issue).tenant_id == call.tenant_id
        assert list(
            Event.objects.filter(action=OPENED).values_list("object_id", flat=True)
        ) == [str(issue)]
        return issue, _accepted_head(world)


@pytest.mark.parametrize(
    "code",
    [_ENCODING, _SIZE],
    ids=["gzip", "body-limit"],
)
def test_e3c_termo_wire_refusal_is_uncertain(
    world: World, monkeypatch: pytest.MonkeyPatch, code: str
) -> None:
    reply = (
        Reply(headers=(("Content-Encoding", "gzip"),))
        if code == _ENCODING
        else Reply(body=b"x" * (transport_wire.XML_LIMIT + 1), declared_length=False)
    )
    tenant = world.termo.tenant.pk
    with tenant_context(tenant):
        prior = _accepted_head(world)
        existing = set(FirmAuthorization.objects.values_list("pk", flat=True))
    journal = provider_journal.read_firm(tenant)
    recorder, submit = _termo(world, monkeypatch, reply)
    seen, attempts = _observe_submission(monkeypatch)

    with _firm_trace() as trace:
        recorder.run("submit", submit)
    recorder.settle()

    records = provider_journal.read_firm(tenant)
    new = [r for r in records if r not in journal]
    [receipt] = [r for r in new if r.result is not None]
    with tenant_context(tenant):
        call = FirmProviderCall.objects.get(pk=receipt.submission_id)
        attempt = FirmAttempt.objects.get(call=call)
    expected = ("incerta", 200, code, "desconhecido", "", None, "")
    projection = ("incerta", 200, code, "")
    persisted = (
        astuple(receipt.result) if receipt.result is not None else None,
        (
            attempt.outcome,
            attempt.http_status,
            attempt.provider_code,
            attempt.response_digest,
        ),
        (call.state, call.http_status, call.provider_code, call.response_digest),
    )
    assert persisted == (expected, projection, projection)
    assert [(name, flag) for name, _, flag in seen] == [
        (name, False) for name in ("adapter", "response", "token", "journal", "public")
    ]
    assert astuple(seen[0][1]) == expected
    assert astuple(seen[-1][1]) == expected
    assert seen[0][1] == seen[-2][1] == seen[-1][1] == receipt.result
    [start] = [r for r in new if r.result is None]
    sent, recorded = attempts
    assert sent is recorded
    assert sent.claim == recorder.trace[3].ticket
    assert replace(receipt, result=None) == start == sent.receipt
    assert start == provider_journal.FirmJournalRecord.started(call)
    assert [r for r in records if r not in new] == journal
    with tenant_context(tenant):
        _firm_identity(call, recorder, world)
        assert set(
            FirmAuthorization.objects.values_list("pk", flat=True)
        ) == existing | {call.authorization_id}
        slot = FirmSlot.objects.get(call=call)
        assert (slot.tenant_id, slot.budget_id, slot.attempt_number, slot.version) == (
            tenant,
            ProviderBudget.objects.get().pk,
            1,
            2,
        )
        _submission_order(trace, call, slot)
    issue, head = _owned_submission(world, call)
    assert head == prior
    frozen = _firm_rows(world)
    for _ in range(2):
        with _firm_trace() as daily:
            open_exceptions_for_tenant(tenant)
        _daily_order(daily, call)
        assert _owned_submission(world, call) == (issue, prior)
        assert _firm_rows(world) == frozen
        assert provider_journal.read_firm(tenant) == records
        assert not recorder.queued
        assert len(world.sent("/Apoiar")) == 1


CALLERS: Final = ("page", "receipt", "guide", "sitfis", "termo")
CLIENTS: Final = CALLERS[:4]
# Each cut and the part that answers it unless a cell below says otherwise, in the
# owner's order A, D-i-1a, D-i-1b, D-i-2, D-ii-1, D-ii-2, B-1, B-2, C-1, C-2,
# E-1a through E-3c, F, G (plan :1341; review :1988, :2145, :4431, :5960).
CUTS: Final = {
    "restore": "B-1",  # the page and SITFIS restore controls (scope section 4)
    "second-401-death": "B-2",  # C3
    "late-403": "B-2",  # C4
    "restored-403-after-a-decision": "B-1",  # C2
    "renewal-401": "C-1",  # C5a
    "renewal-401-retry-refused": "C-1",  # C5b
    "live-termo-019-after-a-decision": "C-1",  # O1
    "termo-uncertain-item": "C-2",  # C6
    "claim-contention": "D-ii-1",  # every caller's cell below (K1, K6, K7)
    "settlement-contention": "D-ii-2",  # consumer settlement (K5, K8-K10)
    "lease-expiry": "E-3b2",  # core A and the bound: E-1b; consumer cuts below
    "busy": "E-3b2",
    "link-lost": "E-3b2",
    "termo-lost": "E-3b2",
    "actor-lost": "E-3b2",
    "scanner-off": "E-3b2",
    "pause-at-first-claim": "F-b",  # C9 and D2, a pause or a hold
    "pause-at-first-dispatch": "F-c",
    "pause-at-retry-claim": "F-b",
    "pause-at-retry-dispatch": "F-c",
}
LATER: Final = frozenset({"F-a2", "F-b", "F-c", "G"})
# E-3b2's eight cells: the witness, and the parameter that answers the cell.
E3B2: Final[dict[tuple[str, str], tuple[Callable[..., None], str]]] = {
    ("lease-expiry", "guide"): (test_e3b2_guide_lapsed_claim_reuses_its_identity, ""),
    ("busy", "guide"): (test_e3b2_guide_busy_yields_without_writing, ""),
    **{
        (f"{loss}-lost", "guide"): (
            test_e3b2_guide_recorded_original_precedes_lost_access,
            loss,
        )
        for loss in ("link", "termo", "actor")
    },
    ("scanner-off", "guide"): (
        test_e3b2_guide_recorded_original_precedes_lost_access,
        "scanner",
    ),
    ("busy", "termo"): (test_e3b2_termo_busy_claim_yields_without_writing, ""),
    ("actor-lost", "termo"): (
        test_e3b2_termo_lost_actor_preserves_recorded_submission,
        "",
    ),
}
CELLS: Final[dict[tuple[str, str], Callable[..., None] | str]] = {
    (
        "busy",
        "sitfis",
    ): test_e3b1_sitfis_held_call_is_not_waited_on_and_nothing_is_written,
    ("link-lost", "sitfis"): test_e3b1_sitfis_paid_pdf_wins_over_a_lost_link,
    ("termo-lost", "sitfis"): test_e3b1_sitfis_paid_pdf_wins_over_a_lost_termo,
    ("scanner-off", "sitfis"): test_e3b1_sitfis_paid_pdf_wins_over_a_scanner_veto,
    ("actor-lost", "sitfis"): "N/A: automatic tenant/report task; no stored requester",
    ("restore", "page"): test_a_refusal_after_a_first_401_survives_the_replay,
    ("restore", "receipt"): test_a_refusal_after_a_first_401_survives_the_replay,
    ("restore", "guide"): test_a_guide_finished_after_its_401_survives_the_replay,
    ("restore", "sitfis"): test_a_vetoed_retry_after_its_401_survives_the_replay,
    ("restore", "termo"): test_a_termo_refused_after_its_401_survives_the_replay,
    **{
        ("restored-403-after-a-decision", c): test_a_403_owner_keeps_a_later_decision
        for c in CALLERS
    },
    **{
        ("second-401-death", c): test_a_worker_dying_at_its_last_result_leaves_it_owned
        for c in CALLERS
    },
    **{("late-403", c): test_a_late_403_is_owned_by_its_cause for c in CALLERS},
    **modes.CELLS,  # D-i: the modes (K1), the finalizers (K2, K3), the page's claim
    **order.CELLS,  # D-ii: the guide's client (K6), SITFIS's reports (K7), K8, K9
    ("lease-expiry", "termo"): test_an_unopened_termo_lease_cannot_own_uncertainty,
    ("lease-expiry", "receipt"): test_the_bound_opens_its_cycle_work_before_the_budget,
    **{
        (cut, "receipt"): test_a_refused_receipt_decides_its_payments_existing_call
        for cut in ("busy", "link-lost", "termo-lost", "actor-lost")
    },
    (
        "scanner-off",
        "receipt",
    ): test_a_receipt_the_scanner_refused_is_neither_resent_nor_charged_again,
    (
        "lease-expiry",
        "sitfis",
    ): test_a_live_uncertain_wire_veto_rewinds_and_closes_only_its_work,
    (
        "lease-expiry",
        "page",
    ): page_cells.test_a_pre_dispatch_page_lapse_defers_until_the_bound_ends_it,
    (
        "busy",
        "page",
    ): page_cells.test_a_held_page_yields_at_the_call_sql_without_writing,
    **{
        (cut, "page"): page_cells.test_access_loss_ends_and_releases_an_unsent_page
        for cut in ("link-lost", "termo-lost", "actor-lost")
    },
    (
        "termo-uncertain-item",
        "termo",
    ): test_acceptance_resolves_only_superseded_uncertain_work,
    ("renewal-401", "termo"): test_a_renewal_401_does_not_refuse_the_termo,
    (
        "renewal-401-retry-refused",
        "termo",
    ): test_a_refused_renewal_retry_leaves_no_uncertain_termo_work,
    (
        "live-termo-019-after-a-decision",
        "termo",
    ): test_a_live_019_does_not_reopen_work_after_a_newer_termo,
    **{
        (cut, c): "N/A: only SP-TERMO renews a termo"
        for cut in (
            "renewal-401",
            "renewal-401-retry-refused",
            "live-termo-019-after-a-decision",
        )
        for c in CLIENTS
    },
    **{("termo-uncertain-item", c): "N/A: a firm submission's item" for c in CLIENTS},
    ("link-lost", "termo"): "N/A: a firm call has no client link",
    ("termo-lost", "termo"): "N/A: the call is the termo's own submission",
    ("scanner-off", "page"): "N/A: a page stores no document",
    ("scanner-off", "termo"): "N/A: a termo reply stores no document",
    **{cell: witness for cell, (witness, _) in E3B2.items()},
}


def test_every_caller_and_cut_has_one_answer() -> None:
    assert frozenset({"F-a2", "F-b", "F-c", "G"}) == LATER
    # Given the caller x cut grid (review :667; :1988, F-2 condition 2).
    grid = {(cut, caller) for cut in CUTS for caller in CALLERS}
    assert len(grid) == 100
    deferred = {"lease-expiry", "busy", "link-lost", "termo-lost"}
    deferred.update({"actor-lost", "scanner-off"})
    assert {cut for cut, part in CUTS.items() if part == "E-3b2"} == deferred
    assert set(E3B2) == {
        *((cut, "guide") for cut in deferred),
        ("busy", "termo"),
        ("actor-lost", "termo"),
    }
    # E-3b2 answers each of its eight cells with its own witness and, where the
    # witness has arms, the collected arm that is the cell; none stays deferred.
    assert {cell for cell in grid if CELLS.get(cell, CUTS[cell[0]]) == "E-3b2"} == set()
    for cell, (witness, arm) in E3B2.items():
        marks = getattr(witness, "pytestmark", [])
        arms = [value for mark in marks for value in mark.args[1]]
        assert (CELLS[cell] is witness, arm in arms if arm else not arms) == (
            True,
            True,
        ), cell
    assert set(CELLS) <= grid
    # Then each cell is a witness that ends with the shared check, N/A with its
    # reason, or a later part.
    for cell in sorted(grid):
        answer = CELLS.get(cell, CUTS[cell[0]])
        if callable(answer):
            assert "assert_call_invariants(" in inspect.getsource(answer), cell
        elif answer.startswith("N/A: "):
            assert answer.removeprefix("N/A: "), cell
        else:
            assert answer in LATER, cell


# E-3b1R (D-018; review v2 :405-487, :570-636). A reserve the live controls refuse
# before its insert proves absence only at its own rollback, and a conflicting
# occupant is neither absence nor this report's evidence: the handler decides afresh.
E3B1R_WAIT: Final = 10
INTENT_BOUND: Final = "integrations.sitfis_intent_bound"
INTENT_REQUIRED: Final = "integrations.sitfis_intent_required"
COMPARATORS: Final = (
    "request_digest",
    "business_effect_key",
    "link",
    "operation",
    "operation_revision",
)


class _Trace(Gate):
    """Every statement of one session with its binds and its backend, in order."""

    def __init__(self, session: str) -> None:
        super().__init__(session)
        self.seen: list[tuple[int, str, tuple[object, ...]]] = []

    def __call__(
        self, execute: Callable[..., object], sql: str, *args: object, **kw: object
    ) -> object:
        binds = tuple(args[0]) if isinstance(args[0], list | tuple) else ()
        self.seen.append((connection.connection.info.backend_pid, sql, binds))
        return execute(sql, *args, **kw)


class _Race:
    """The losing delivery on its own session, stopped around the real handler.

    `planned` holds it after its planning committed and before its reserve, `entry`
    once that reserve's transaction has ended and before the handler, and `left`
    when the handler's own transaction has ended, before any other pass or loop.
    """

    def __init__(
        self,
        patch: pytest.MonkeyPatch,
        rec: Recorder,
        handler: str,
        action: Callable[[], object],
    ) -> None:
        mod = sitfis_support.sitfis()
        self.rec, self.sql = rec, _Trace("loser")
        self.planned, self.entry, self.left = (
            Gate("loser", pause=True) for _ in range(3)
        )
        self.step: Any = None
        self.args: tuple[Any, ...] = ()
        self.ended: list[str] = []
        self.window: list[int] = []
        self.phases: list[list[Any]] = []
        run, handle = mod._run, getattr(mod, handler)

        def planned(tenant: UUID, report_id: UUID, step: Any) -> None:  # noqa: ANN401
            if not self.planned.fired:
                self.step = step
            self.planned.hit("planned")
            run(tenant, report_id, step)

        def handled(*args: Any) -> None:  # noqa: ANN401
            first, ended = not self.entry.fired, "raised"
            if first:
                self.args = args
                self.window.append(len(self.sql.seen))
            self.entry.hit("entry")
            try:
                handle(*args)
                ended = "returned"
            finally:
                self.ended.append(ended)
                if first:
                    self.window.append(len(self.sql.seen))
                self.left.hit("exit")

        patch.setattr(mod, "_run", planned)
        patch.setattr(mod, handler, handled)

        def deliver() -> None:
            with LockRecorder().transactions() as phases:
                self.phases = phases
                rec.run("loser", action)

        self.session = Session("loser", deliver, self.sql)

    def plan(self) -> Any:  # noqa: ANN401 - sitfis' private step
        self.session.start()
        assert self.planned.reached.wait(E3B1R_WAIT), self.session.outcome
        return self.step

    def reserve(self) -> None:
        """Let the real reserve run; stop once its transaction has ended."""
        self.planned.go.set()
        assert self.entry.reached.wait(E3B1R_WAIT), self.session.outcome

    def decide(self) -> None:
        """Let the handler run; stop when its transaction has ended."""
        self.entry.go.set()
        assert self.left.reached.wait(E3B1R_WAIT), self.session.outcome

    def release(self) -> None:
        for gate in (self.planned, self.entry, self.left):
            gate.go.set()
        if self.session.ident is not None:
            self.session.join(30)

    def join(self) -> Snapshot:
        self.release()
        assert (self.session.is_alive(), self.session.outcome) == (False, RETURNED)
        [done] = [s for s in self.rec.trace if (s.kind, s.label) == ("pass", "loser")]
        return done

    def refusal(self) -> Any:  # noqa: ANN401 - the handler's own refusal argument
        [error] = [arg for arg in self.args if isinstance(arg, Exception)]
        return error

    def handler_sql(self) -> list[tuple[int, str, tuple[object, ...]]]:
        return self.sql.seen[self.window[0] : self.window[1]]


@contextmanager
def _racing(
    patch: pytest.MonkeyPatch,
    rec: Recorder,
    handler: str,
    action: Callable[[], object],
) -> Iterator[_Race]:
    race = _Race(patch, rec, handler, action)
    try:
        yield race
    finally:
        race.release()


def _ending(world: ReportWorld, report: FiscalSituationReport) -> dict[str, object]:
    """The report ending's whole tuple: both versions, the receipt and its work."""
    row = world.reload(report)
    with tenant_context(world.tenant_id):
        receipt = FederalConsultation.objects.get(pk=row.consultation_id)
        work = CycleException.objects.filter(subject_ref=report.pk)
        issues = IntegrationIssue.objects.filter(
            evidence_refs__contains=[str(report.pk)]
        )
        return {
            "state": row.state,
            "version": row.version,
            "document": row.document_id,
            "reply_call": row.reply_call,
            "outcome": receipt.outcome,
            "receipt_version": receipt.version,
            "consulted_at": receipt.consulted_at,
            "provider_ref": receipt.provider_ref,
            "work": sorted(work.values_list("pk", "state", "version")),
            "issues": sorted(issues.values_list("pk", "state", "version")),
        }


def _current(world: ReportWorld, report: FiscalSituationReport) -> tuple[str, str]:
    row = world.reload(report)
    return row.state, sitfis_support.sitfis()._next(row)[1]


def _refused_reserve(world: ReportWorld, race: _Race) -> tuple[Any, Any]:
    """Plan a due emission, then let the paused controls refuse its real reserve.

    The refusal is the real pre-insert one: raised at the reserve site with no
    call, its transaction rolled back, and neither a row nor a slot left behind.
    """
    step = race.plan()
    with tenant_context(world.tenant_id):
        report = FiscalSituationReport.objects.latest("requested_at")
    key = _sha(f"sitfis-emissao\x1f{report.pk}\x1f1")
    assert (step.operation, step.key, *_current(world, report)) == (
        "SP-SIT-R",
        key,
        "emitindo",
        key,
    )
    with override_settings(SERPRO_PAUSED=True):
        race.reserve()
    error = race.refusal()
    refusal = (type(error).__name__, str(error), error.site, error.call_id)
    assert refusal == ("AdmissionDeniedError", CallState.PAUSED, "reserve", None)
    own = [call for call in world.calls("SP-SIT-R") if call.request_key == key]
    assert (own, world.budget().reserved) == ([], 0)
    return report, step


def _matching_paid(
    world: ReportWorld,
    patch: pytest.MonkeyPatch,
    rec: Recorder,
    emit: Any,  # noqa: ANN401
) -> ProviderCall:
    """A matching independent runner's paid PDF: private commit, death, replay."""
    world.script(sitfis_support.report_reply())
    with patch.context() as cut:
        _die_finalizing(cut, firm=False, restored=True)
        assert isinstance(rec.run("private commit", emit), SystemExit)
    report, paid = _bound_report(world, rec)
    assert (report.state, report.reply_call) == ("emitindo", str(paid.pk))
    assert _receipt_of(report) == ("situacao_fiscal", "", "incerto")
    assert rec.run("replay", _replay) == 1
    assert report.document_id is not None
    with tenant_context(world.tenant_id):
        doc = Document.objects.values().get(pk=report.document_id)
        paid.refresh_from_db()
    assert (doc["portal_visible"], doc["acquisition_receipt_ref"]) == (
        False,
        str(paid.pk),
    )
    assert (paid.state, paid.http_status, paid.billed) == (
        CallState.SUCCESS,
        200,
        "sim",
    )
    assert _firm_slots(rec.trace[-1], paid.pk) == [(1, "known", 320_000)]
    return paid


def _owner_performs(
    world: ReportWorld,
    report: FiscalSituationReport,
    step: Any,  # noqa: ANN401 - sitfis' private step
    ticket: Claim,
) -> str:
    """The legitimate owner sends once on its own ticket, as the runner does."""
    mod = sitfis_support.sitfis()
    inner = mod.SerproAdapter(mod._transport(step.environment), step.parties, step.data)
    adapter = mod.SitfisAdapter(inner, world.tenant_id, report.pk)
    result = call_protocol.perform(ticket, adapter, keep=mod._keeper(report.pk, step))
    return str(result.state)


def _scoped_skip(race: _Race, call: ProviderCall) -> None:
    """One fresh statement conjoins tenant, client, operation, key and PK, and
    locks only the call row without waiting; each equality has its own bind."""
    table = '"integrations_providercall"'
    want = {
        "tenant_id": call.tenant_id,
        "client_id": call.client_id,
        "operation": call.operation,
        "request_key": call.request_key,
        "id": call.pk,
    }
    found = []
    for _, sql, binds in race.handler_sql():
        if f"FOR UPDATE OF {table} SKIP LOCKED" not in sql:
            continue
        paired = {
            match[1]: str(binds[sql[: match.end()].count("%s") - 1]).replace("-", "")
            for match in re.finditer(rf'{table}\."(\w+)" = %s', sql)
        }
        found.append({name: paired.get(name) for name in want})
    assert found == [{k: str(v).replace("-", "") for k, v in want.items()}], found


@pytest.mark.parametrize("competitor", ["reserved", "live", "held", "paid"])
def test_e3b1r_reserve_rollback_rechecks_competitor(
    report_world: ReportWorld, monkeypatch: pytest.MonkeyPatch, competitor: str
) -> None:
    world, tenant = report_world, report_world.tenant_id
    rec, emit = _report(world, monkeypatch, None)
    ticket = None
    with _racing(monkeypatch, rec, "_refused", emit) as race:
        report, step = _refused_reserve(world, race)
        # After the rollback a matching competitor commits on a second connection.
        if competitor == "paid":
            row = _matching_paid(world, monkeypatch, rec, emit)
            with tenant_context(tenant):
                # Effective access loss: the paid original must still be adopted.
                ClientProviderLink.objects.filter(pk=world.link.pk).update(
                    status=LinkStatus.REVOGADA, version=F("version") + 1
                )
                assert sitfis_support.sitfis().serpro_link(world.termo.client) is None
        else:
            row = call_protocol.reserve(tenant, world.link.pk, order._request(step))
            if competitor == "live":
                ticket = call_protocol.claim(tenant, row.pk)
                assert ticket is not None
            [row] = world.calls("SP-SIT-R")
        assert connection.connection.info.backend_pid != race.sql.seen[0][0]
        assert _current(world, report) == ("emitindo", step.key)
        before, rows = _ending(world, report), _pdf_rows(world)
        with _held_paid(row) if competitor == "held" else nullcontext():
            race.decide()
            # The first losing commit, before any release, other pass or loop.
            first = _ending(world, report)
            assert first == before, (_changed_columns(before, first), race.ended)
            assert _pdf_rows(world) == rows
            if competitor == "held":
                _scoped_skip(race, row)
        outcome = race.join().outcome
    assert [fault for phase in race.phases for fault in conform(phase)] == []
    _gap_progress(world, rec, emit, (competitor, report, step, row, ticket, outcome))
    if competitor == "reserved":
        _r1_subcuts(world, monkeypatch)


def _gap_progress(
    world: ReportWorld,
    rec: Recorder,
    emit: Any,  # noqa: ANN401 - the report's task delivery
    cut: tuple[Any, ...],
) -> None:
    """After the loser yielded: the same identity and slot, then one legitimate
    progress on it (the paid original adopted once; else the owner's one send)."""
    competitor, report, step, row, ticket, outcome = cut
    sent = len(world.sent("/Emitir"))
    if competitor == "paid":
        final = world.reload(report)
        assert (outcome, final.reply_call) == (PAID[-1], str(row.pk))
        assert _receipt_of(final) == ("situacao_fiscal", str(row.pk), "encontrado")
        adopted = _pdf_rows(world)
        assert rec.run("repeat", emit) == "emitido"
        rec.settle()
        assert (_pdf_rows(world), len(world.sent("/Emitir"))) == (adopted, 1)
        assert_call_invariants(rec.trace, passes=PAID, sends=1)
        return
    lease = row.lease_until or world.clock.now()
    queued = _continuation(report, lease + timedelta(seconds=30), 0)
    assert (outcome, sent, world.budget().reserved) == (
        ("returned", "emitindo"),
        0,
        320_000,
    )
    assert _stored(world.calls("SP-SIT-R")[0]) == _stored(row)
    # The planning pair was committed before the refused reserve, and only it.
    pair = [event[:3] for event in _events(world, report)]
    assert pair == _expected_intent(world, report, step)
    world.script(sitfis_support.report_reply())
    if ticket is None:
        resumed: object = rec.run("resume", emit)
        passes = [outcome, PAID[-1]]
    else:
        owner = ticket
        resumed = rec.run("owner", lambda: _owner_performs(world, report, step, owner))
        passes = [outcome, ("returned", CallState.SUCCESS)]
    rec.settle()
    assert resumed == passes[1][1]
    assert world.reload(report).state == "emitido"
    assert _receipt_of(report) == ("situacao_fiscal", str(row.pk), "encontrado")
    assert (len(world.sent("/Emitir")), world.budget().reserved) == (1, 0)
    assert_call_invariants(rec.trace, passes=passes, sends=1, queued=queued)


def _differs(row: ProviderCall, request: CallRequest, link_id: UUID) -> list[str]:
    """The names of the five intent fields in which the occupant diverges."""
    planned = (
        request.request_digest,
        request.business_effect_key,
        link_id,
        request.operation,
        "v2",
    )
    stored = (
        row.request_digest,
        row.business_effect_key,
        row.link_id,
        row.operation,
        row.operation_revision,
    )
    pairs = zip(COMPARATORS, planned, stored, strict=True)
    return [name for name, mine, theirs in pairs if mine != theirs]


def _produced(
    world: ReportWorld,
    patch: pytest.MonkeyPatch,
    rec: Recorder,
    report: FiscalSituationReport,
    step: Any,  # noqa: ANN401 - sitfis' private step
) -> ProviderCall:
    """A disclosed independent producer's paid call, outside S's own runner.

    Same key, effect, link, operation and revision; other valid bytes. It goes
    through the real reserve, claim and perform over the loopback, commits its
    private PDF, dies before finalize and is finalized by the journal's replay.
    """
    mod, tenant = sitfis_support.sitfis(), world.tenant_id
    data = {"protocoloRelatorio": sitfis_support.PROTOCOL.replace("synthetic", "outro")}
    body = mod.build_request(
        step.operation, step.parties, data, environment=step.environment
    ).body
    digest = hashlib.sha256(body).hexdigest()
    pdf = sitfis_support.PDF.replace(b"016", b"045")
    world.script(sitfis_support.report_reply(pdf))
    request = CallRequest(step.operation, step.key, digest, step.key)
    row = call_protocol.reserve(tenant, step.link_id, request)
    ticket = call_protocol.claim(tenant, row.pk)
    assert ticket is not None
    inner = mod.SerproAdapter(mod._transport(step.environment), step.parties, data)
    adapter = mod.SitfisAdapter(inner, tenant, report.pk)
    with patch.context() as cut:
        _die_finalizing(cut, firm=False, restored=True)
        died = rec.run("producer", lambda: call_protocol.perform(ticket, adapter))
    assert isinstance(died, SystemExit)
    assert rec.run("replay", _replay) == 1
    [wire] = world.sent("/Emitir")
    assert hashlib.sha256(wire.body).hexdigest() == digest
    with tenant_context(tenant):
        row.refresh_from_db()
        [doc] = Document.objects.filter(acquisition_receipt_ref=str(row.pk)).values()
    assert (row.state, row.http_status, row.billed) == (CallState.SUCCESS, 200, "sim")
    assert (doc["portal_visible"], doc["acquisition_origin"]) == (
        False,
        "provedor_federal",
    )
    assert _firm_slots(rec.trace[-1], row.pk) == [(1, "known", 320_000)]
    return row


def _second_link(world: ReportWorld) -> ClientProviderLink:
    """The same client really linked to a second valid SERPRO connection."""
    with tenant_context(world.tenant_id):
        second = ProviderConnection.objects.create(
            tenant_id=world.tenant_id,
            provider="serpro",
            environment="homologacao",
            status="ativa",
        )
        return ClientProviderLink.objects.create(
            tenant_id=world.tenant_id,
            client_id=world.link.client_id,
            connection=second,
            provider_company_ref="synthetic-sitfis-b",
            status="ativa",
        )


def _occupant(  # noqa: PLR0913, PLR0917 - the world, the producer's recorder, the cut
    world: ReportWorld,
    patch: pytest.MonkeyPatch,
    rec: Recorder,
    report: FiscalSituationReport,
    step: Any,  # noqa: ANN401 - sitfis' private step
    comparator: str,
) -> tuple[ProviderCall, Claim | None]:
    """Commit, after planning, the key's occupant that differs in one named field.

    The digest comes from the independent producer, the effect key and the other
    SIT operation from the real reserve. A historical revision and a second link
    cannot be reserved today: those two are disclosed rewrites of one real,
    booked reservation (the link's with its derived environment and versions).
    """
    tenant, request, ticket = world.tenant_id, order._request(step), None
    if comparator == "request_digest":
        return _produced(world, patch, rec, report, step), None
    if comparator == "business_effect_key":
        effect = _sha(f"sitfis-emissao\x1f{report.pk}\x1fefeito")
        request = replace(request, business_effect_key=effect)
    if comparator == "operation":
        request = replace(request, operation="SP-SIT-P")
    row = call_protocol.reserve(tenant, world.link.pk, request)
    if comparator == "business_effect_key":
        ticket = call_protocol.claim(tenant, row.pk)
        assert ticket is not None
    fields: dict[str, object] = {}
    if comparator == "operation_revision":
        fields = {"operation_revision": "v1"}
    if comparator == "link":
        other = _second_link(world)
        fields = {
            "link_id": other.pk,
            "environment": other.connection.environment,
            "connection_version": other.connection.version,
            "link_version": other.version,
            "credential_generation": other.credential_generation,
        }
    with tenant_context(tenant):
        if fields:
            assert ProviderCall.objects.filter(pk=row.pk).update(**fields) == 1
        return ProviderCall.objects.get(pk=row.pk), ticket


@pytest.mark.parametrize("comparator", COMPARATORS)
def test_e3b1r_conflict_cannot_close_or_adopt_foreign_intent(
    report_world: ReportWorld, monkeypatch: pytest.MonkeyPatch, comparator: str
) -> None:
    world = report_world
    rec, emit = _report(world, monkeypatch, None)
    options = _queue_options(monkeypatch)
    digest = comparator == "request_digest"
    with _racing(monkeypatch, rec, "_conflicted", emit) as race:
        step = race.plan()
        with tenant_context(world.tenant_id):
            report = FiscalSituationReport.objects.latest("requested_at")
        assert _current(world, report) == ("emitindo", step.key)
        # An independent reader's view of the planning pair, before any reserve.
        pair, planned = _events(world, report), world.reload(report)
        # After real planning the occupant commits, unlocked, on a second connection.
        row, ticket = _occupant(world, monkeypatch, rec, report, step, comparator)
        assert _differs(row, order._request(step), world.link.pk) == [comparator]
        assert _current(world, report) == ("emitindo", step.key)
        before, rows = _ending(world, report), _pdf_rows(world)
        # The real blocking comparison raises, and its transaction rolls back.
        race.reserve()
        assert _pdf_rows(world) == rows
        # Only now is the occupant held, through the losing decision.
        with _held_paid(row) if digest else nullcontext():
            race.decide()
            # The first losing commit, before any loop, redelivery or release.
            first = _ending(world, report)
            assert first == before, (_changed_columns(before, first), race.ended)
            assert _pdf_rows(world) == rows
            if digest:
                _scoped_skip(race, row)
        done = race.join()
    assert (options, race.ended[0]) == ([True] * len(options), "raised")
    cut = (comparator, report, step, row, ticket, pair, planned)
    _conflict_continues(world, rec, done, cut)


def _conflict_continues(
    world: ReportWorld,
    rec: Recorder,
    done: Snapshot,
    cut: tuple[Any, ...],
) -> None:
    """After the loser's decision: nothing foreign is attributed, cancelled or
    released; contention yields to the lease, a persistent conflict reaches the
    task's real retries and, for the paid and wrong-operation occupants, its owner."""
    comparator, report, step, row, ticket, pair, planned = cut
    _foreign_intent_stays(world, rec, report, step, (row, ticket, pair, planned))
    task = sitfis_tasks.advance_situation_report_task
    args = (str(world.tenant_id), str(report.pk))
    if ticket is not None:
        # A live foreign grant is transient contention: yield to its own lease.
        assert row.lease_until is not None
        eta = row.lease_until + timedelta(seconds=30)
        assert (done.outcome, list(done.queued)) == (
            ("returned", "emitindo"),
            _continuation(report, eta)[1],
        )
        world.script(sitfis_support.report_reply())
        assert _owner_performs(world, report, step, ticket) == CallState.SUCCESS
        assert _firm_slots(rec.trace[-1], row.pk) == [(1, "reserved", 320_000)]
        world.clock.current = eta
        again = rec.run("redelivery", lambda: task(*args))
        assert type(again).__name__ == "IntentConflictError", again
        assert len(world.sent("/Emitir")) == 1
        with tenant_context(world.tenant_id):
            [slot] = ProviderReservation.objects.filter(call_id=row.pk)
        assert (slot.state, slot.microbrl) == ("known", 320_000)
    else:
        # An incompatible occupant persists: the real conflict reaches the task.
        retry = (task.name, args, {"failures": 1})
        assert done.outcome == ("raised", "IntentConflictError", "")
        assert [queued[:3] for queued in done.queued] == [retry]
        if comparator in {"request_digest", "operation"}:
            _exhaust(world, rec, report, done.queued)
        else:
            _redelivered(world, rec, done.queued)
    _foreign_intent_stays(world, rec, report, step, (row, ticket, pair, planned))
    if comparator == "request_digest":
        _evidence_cuts(world, rec, report, step, row)


def _authority_lost(world: ReportWorld, patch: pytest.MonkeyPatch, cause: str) -> str:
    """Remove one real authority and name the reason its refusal must record:
    the firm's own block (its termo lapsed), or only the client's authority."""
    mod, tenant, client = sitfis_support.sitfis(), world.tenant_id, world.termo.client
    with tenant_context(tenant):
        head = termo_head(world.link.connection_id)
        record = head_record(client.pk, "sitfis")
        version = ProviderConnection.objects.get(pk=world.link.connection_id).version
    assert head is not None
    assert head.valid_until is not None
    assert record is not None
    if cause == "firm":
        lapsed = head.valid_until + timedelta(days=1)
        patch.setattr(timezone, "localdate", lambda: lapsed)
    with tenant_context(tenant):
        if cause == "client":
            revoke_authority(
                world.termo.actor,
                client.pk,
                service="sitfis",
                expected_version=record.version,
            )
        assert mod.serpro_link(client) == world.link
    return f"termo_nao_vigente-v{version}" if cause == "firm" else "autorizacao_ausente"


def _absent(
    world: ReportWorld,
    patch: pytest.MonkeyPatch,
    cause: str,
    decoys: list[ProviderCall],
) -> tuple[object, ...]:
    """One genuine pre-insert authority refusal with nothing occupying the key."""
    mod, tenant = sitfis_support.sitfis(), world.tenant_id
    report = world.request()
    keys = mod._call_keys(report)
    rec = Recorder(patch, tenant, lambda: keys[0], lambda: _keyed(*keys))
    args = (str(tenant), str(report.pk))

    def deliver() -> str:
        return sitfis_tasks._advance(*args)

    with _racing(patch, rec, "_refused", deliver) as race:
        step = race.plan()
        assert (step.operation, step.link_id) == ("SP-SIT-P", world.link.pk)
        before = _pdf_rows(world)
        # After planning, one real authority cause; the link stays usable.
        reason = _authority_lost(world, patch, cause)
        race.reserve()
        error = race.refusal()
        refusal = (str(error), error.site, error.call_id, error.reason)
        assert refusal == (CallState.AUTHORITY, "reserve", None, reason)
        assert _pdf_rows(world)[2:6] == before[2:6]
        race.decide()
        ending = _ending(world, report)
        assert race.join().outcome == ("returned", ending["state"])
    _report_owners(world, report.pk, None)
    with tenant_context(tenant):
        [work] = CycleException.objects.filter(subject_ref=report.pk)
    assert (work.cycle_id, work.version) == (world.cycle.pk, 1)
    assert ending["receipt_version"] == 2
    owned = _pdf_rows(world)
    assert owned[2:6] == before[2:6]
    assert rec.run("repeat", deliver) == ending["state"]
    assert _pdf_rows(world) == owned
    with tenant_context(tenant):
        own = ProviderCall.objects.filter(request_key__in=keys)
        assert (own.count(), world.sent("/Apoiar")) == (0, [])
        # Only unrelated rows exist, and none of them was touched.
        kept = [ProviderCall.objects.get(pk=row.pk) for row in decoys]
    assert [_stored(row) for row in kept] == [_stored(row) for row in decoys]
    return ending["state"], ending["outcome"], ending["provider_ref"]


def test_e3b1r_genuine_absence_still_owns_the_refusal(
    report_world: ReportWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    decoys, endings = _decoys(report_world), []
    for cause in ("firm", "client"):
        with monkeypatch.context() as patch:
            endings.append(_absent(report_world, patch, cause, decoys))
    assert endings == [("falha", "falha", ""), ("negado", "sem_procuracao", "")]


def test_e3b1r_stale_step_cannot_overwrite_a_finished_report(
    report_world: ReportWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = report_world
    rec, emit = _report(world, monkeypatch, None)
    with _racing(monkeypatch, rec, "_refused", emit) as race:
        report, _step = _refused_reserve(world, race)
        planned = world.reload(report)
        # An ordinary paid 200 with the real keeper finalizes and adopts together.
        world.script(sitfis_support.report_reply())
        assert rec.run("keeper", emit) == "emitido"
        final, call = _bound_report(world, rec)
        with tenant_context(world.tenant_id):
            documents = Document.objects.filter(
                client_id=report.client_id, acquisition_origin="provedor_federal"
            ).count()
        # M154: the matching keeper adopted exactly once, read before the stale step.
        assert (final.document_id is not None, final.reply_call) == (True, str(call.pk))
        assert _receipt_of(final) == ("situacao_fiscal", str(call.pk), "encontrado")
        assert (final.version - planned.version, documents) == (1, 1)
        assert _firm_slots(rec.trace[-1], call.pk) == [(1, "known", 320_000)]
        assert len(world.sent("/Emitir")) == 1
        before, rows = _ending(world, report), _pdf_rows(world)
        race.decide()
        # M045: the stale step rewrites neither the report nor its receipt.
        assert _ending(world, report) == before
        assert _pdf_rows(world) == rows
        assert race.join().outcome == PAID[-1]
    rec.settle()
    assert (_pdf_rows(world), len(world.sent("/Emitir"))) == (rows, 1)
    assert_call_invariants(rec.trace, passes=[PAID[-1]] * 2, sends=1)


def _decoys(world: ReportWorld) -> list[ProviderCall]:
    """Unrelated occupants: this client under another key, and another client of
    the same connection under a key of its own. Neither is this report's."""
    termo, tenant = world.termo, world.tenant_id
    second: Any = _second_client
    other = second(world)
    sitfis_support._declare_sitfis(replace(termo, client=other))
    with tenant_context(tenant):
        link = ClientProviderLink.objects.get(client_id=other.pk)
    key, other_key = _sha("e3b1r-decoy-key"), _sha("e3b1r-decoy-client")
    return [
        call_protocol.reserve(
            tenant, world.link.pk, CallRequest("SP-SIT-P", key, key, key)
        ),
        call_protocol.reserve(
            tenant, link.pk, CallRequest("SP-SIT-P", other_key, key, other_key)
        ),
    ]


def _letters(domain: str, *parts: object) -> str:
    """The admitted reference encoding, recomputed here and never read from S:
    SHA-256 over the domain, NUL and a compact JSON array, as 64 letters a-p."""
    payload = json.dumps([str(part) for part in parts], separators=(",", ":"))
    digest = hashlib.sha256(domain.encode() + b"\x00" + payload.encode()).digest()
    return "".join(chr(97 + (byte >> 4)) + chr(97 + (byte & 15)) for byte in digest)


def _events(world: ReportWorld, report: FiscalSituationReport) -> list[Any]:
    """This report's planning events as an independent reader sees them."""
    with tenant_context(world.tenant_id):
        events = Event.objects.filter(
            action__in=(INTENT_BOUND, INTENT_REQUIRED),
            object_type="FiscalSituationReport",
            object_id=str(report.pk),
        )
        return sorted(
            (e.action, json.dumps(e.metadata, sort_keys=True), e.actor_id, e.pk)
            for e in events
        )


def _expected_intent(
    world: ReportWorld,
    report: FiscalSituationReport,
    step: Any,  # noqa: ANN401
) -> list[tuple[str, str, None]]:
    """The exact pair per planned slot, derived from the real wire bytes and ids."""
    mod, tenant = sitfis_support.sitfis(), world.tenant_id
    vectors = (
        _letters("sitfis-key-v1", VECTOR_IDS[0], VECTOR_IDS[2], "ab" * 32),
        _letters(
            "sitfis-intent-v1",
            *(VECTOR_IDS[0], VECTOR_IDS[1], VECTOR_IDS[2], "ab" * 32, "SP-SIT-R"),
            *("v2", VECTOR_IDS[3], "cd" * 32, "ab" * 32),
        ),
    )
    assert vectors == VECTORS
    keys = mod._call_keys(report)
    slots = [("SP-SIT-P", keys[0], None, "protocol")]
    if step.operation == "SP-SIT-R":
        slots += [
            ("SP-SIT-R", keys[n], step.data, f"emission_{'abc'[n - 1]}")
            for n in range(1, step.attempt + 1)
        ]
    expected: list[tuple[str, str, None]] = []
    for operation, key, data, slot in slots:
        body = mod.build_request(
            operation, step.parties, data, environment=step.environment
        ).body
        digest = hashlib.sha256(body).hexdigest()
        bound = {
            "v": "one",
            "key_ref": _letters("sitfis-key-v1", tenant, report.pk, key),
            "intent_ref": _letters(
                "sitfis-intent-v1",
                *(tenant, report.client_id, report.pk, key, operation, "v2"),
                *(step.link_id, digest, key),
            ),
        }
        required = {"v": "one", "slot": slot}
        expected += [
            (INTENT_BOUND, json.dumps(bound, sort_keys=True), None),
            (INTENT_REQUIRED, json.dumps(required, sort_keys=True), None),
        ]
    return sorted(expected)


VECTOR_IDS: Final = tuple(f"00000000-0000-4000-8000-00000000000{n}" for n in "abcd")
VECTORS: Final = (
    "hmfhbkfjhmojlnhkgifimdnlnhnghldcemehipljalakohcchghbalmaghcpfbdm",
    "afdpoebefppkjheheeiopngofnieafijhhpeaokjbgljdehhhmiabagopppdmigf",
)


def _exhaust(
    world: ReportWorld,
    rec: Recorder,
    report: FiscalSituationReport,
    first: Any,  # noqa: ANN401
) -> None:
    """Deliver the real captured retries: +1, +5 and +30 minutes, each relative to
    its own delivery; the fourth failure owns the report once and queues nothing."""
    task = sitfis_tasks.advance_situation_report_task
    args, queued = (str(world.tenant_id), str(report.pk)), list(first)

    def deliver(failures: int) -> Callable[[], object]:
        return lambda: task(*args, failures=failures)

    for failures, minutes in ((1, 1), (2, 5), (3, 30)):
        eta = world.clock.now() + timedelta(minutes=minutes)
        assert queued == [(task.name, args, {"failures": failures}, eta, None)]
        world.clock.current = eta
        raised = rec.run(f"retry {failures}", deliver(failures))
        assert type(raised).__name__ == "IntentConflictError", raised
        queued = list(rec.trace[-1].queued)
    assert queued == []
    _report_owners(world, report.pk, None)
    owned = _pdf_rows(world)
    again = rec.run("exhausted", deliver(3))
    assert type(again).__name__ == "IntentConflictError", again
    assert (_pdf_rows(world), rec.trace[-1].queued) == (owned, ())


def _fences(
    seen: list[tuple[int, str, tuple[object, ...]]], report: FiscalSituationReport
) -> list[int]:
    """Where the guard's own statement ran: exactly this tenant, client and report,
    FOR NO KEY UPDATE of the report alone, and never waiting."""
    table = f'"{FiscalSituationReport._meta.db_table}"'
    want = [report.tenant_id, report.client_id, report.pk]
    found = []
    for index, (_, sql, binds) in enumerate(seen):
        if not sql.endswith(f"FOR NO KEY UPDATE OF {table} NOWAIT"):
            continue
        paired = {
            match[1]: binds[sql[: match.end()].count("%s") - 1]
            for match in re.finditer(rf'{table}\."(\w+)" = %s', sql)
        }
        assert [paired.get(n) for n in ("tenant_id", "client_id", "id")] == want, sql
        found.append(index)
    return found


def _valid_inserts(world: ReportWorld, patch: pytest.MonkeyPatch) -> None:
    """A lawful protocol and a lawful emission each insert once, behind one fence.

    M109: once the real insert has consumed the invocation, a second save of the
    same planned identity inside it meets no guard and books nothing. Uniqueness
    may also refuse that twin on a clean head: it is recorded, never the predicate.
    """
    mod, tenant = sitfis_support.sitfis(), world.tenant_id
    trace, limits, twins = _Trace("MainThread"), list[str](), list[str]()
    reserve = mod.reserve

    def limit() -> str:
        with connection.cursor() as cursor:
            cursor.execute("SHOW lock_timeout")
            return str(cursor.fetchone()[0])

    def reserved(*args: Any) -> ProviderCall:  # noqa: ANN401
        limits.append(limit())
        row: ProviderCall = reserve(*args)
        with tenant_context(tenant):
            twin = ProviderCall.objects.get(pk=row.pk)
        twin.pk, twin._state.adding = uuid4(), True  # a genuine insert, not a reload
        with suppress(Exception), tenant_context(tenant):
            twin.save(force_insert=True)
            twins.append("inserted")
        return row

    patch.setattr(mod, "reserve", reserved)
    original = limit()
    report = world.request()
    replies = (sitfis_support.protocol_reply(30_000), sitfis_support.report_reply())
    for expected, reply in zip(("aguardando", "emitido"), replies, strict=True):
        world.script(reply)
        start = len(trace.seen)
        with connection.execute_wrapper(trace):
            assert world.advance(report).state == expected
        seen = trace.seen[start:]
        inserts = [
            index
            for index, (_, sql, _) in enumerate(seen)
            if sql.startswith(f'INSERT INTO "{ProviderCall._meta.db_table}"')
        ]
        fences = _fences(seen, report)
        with tenant_context(tenant):
            key = mod._call_keys(report)[expected == "emitido"]
            calls = ProviderCall.objects.filter(request_key=key)
            slots = ProviderReservation.objects.filter(call__request_key=key)
            booked = (calls.count(), slots.count())
        # The guard's own statement and the booking: exactly one of each.
        assert (len(fences), booked) == (1, (1, 1)), (fences, inserts, twins)
        assert fences[0] < inserts[0]
        assert seen[fences[0]][0] == seen[inserts[0]][0]
        world.clock.advance(seconds=30)
    assert (limits, limit()) == (["2s", "2s"], original)
    assert len(world.sent("/Apoiar")) == len(world.sent("/Emitir"))


def _committed_refusal(
    world: ReportWorld, patch: pytest.MonkeyPatch, kind: str
) -> None:
    """M152(a): a refusal the dispatch start committed is settled from its call.

    The real claim, then a dispatch start the live controls really refuse:
    `record_refusal` releases the slot once and commits the refusal. The handler
    keeps that cause and ref and releases nothing: one release on the whole path.
    """
    mod, tenant = sitfis_support.sitfis(), world.tenant_id
    rec, report, step, call = _reserved(world, patch)
    ticket = call_protocol.claim(tenant, call.pk)
    assert ticket is not None
    booked = _slot(ticket)
    if kind == CallState.AUTHORITY:
        with tenant_context(tenant):
            head = termo_head(world.link.connection_id)
        assert head is not None
        assert head.valid_until is not None
        lapsed = head.valid_until + timedelta(days=1)
        patch.setattr(timezone, "localdate", lambda: lapsed)
    paused = kind == CallState.PAUSED
    with (
        override_settings(SERPRO_PAUSED=paused),
        pytest.raises(mod.AdmissionDeniedError) as refused,
    ):
        call_protocol.begin_io(ticket)
    error = refused.value
    committed, released = _receipt_call(ticket), _slot(ticket)
    assert (str(error), error.site, error.call_id) == (kind, "dispatch", call.pk)
    assert (committed.state, committed.provider_code) == (kind, error.reason)
    assert (released.pk, released.state, released.version) == (
        booked.pk,
        "released",
        booked.version + 1,
    )
    kept, sends = _kept(tenant, call.pk), len(world.gateway.requests)
    with CaptureQueriesContext(connection) as queries:
        mod._refused(tenant, report.pk, step, error, call.pk)
    sql = [q["sql"] for q in queries]
    budget = (ProviderReservation._meta.db_table, ProviderBudget._meta.db_table)
    # No second release: the call, its slot and the budget are exactly as committed.
    assert _kept(tenant, call.pk) == kept
    assert [q for q in _writes(sql) if any(table in q for table in budget)] == []
    _refusal_sql(sql, call)
    assert world.reload(report).state == ("protocolo_expirado" if paused else "falha")
    assert _receipt_of(report) == ("situacao_fiscal", str(call.pk), "falha")
    _report_owners(world, report.pk, None)
    assert (world.budget().reserved, len(world.gateway.requests)) == (0, sends)
    rec.settle()
    assert_call_invariants(rec.trace, passes=[], sends=0)


def _reserved_refusal(world: ReportWorld, patch: pytest.MonkeyPatch) -> None:
    """M152(b): a still-reserved call is cancelled once and released once, last."""
    mod, tenant = sitfis_support.sitfis(), world.tenant_id
    rec, report, step, call = _reserved(world, patch)
    denial = _paused(world, call)
    # M151: a row of another identity can be neither cancelled nor released.
    foreign = _pdf_rows(world)
    mod._refused(tenant, report.pk, step, denial, world.calls("SP-SIT-P")[-1].pk)
    assert _pdf_rows(world) == foreign
    with CaptureQueriesContext(connection) as queries:
        mod._refused(tenant, report.pk, step, denial, call.pk)
    writes = _writes([q["sql"] for q in queries])
    budget = (ProviderReservation._meta.db_table, ProviderBudget._meta.db_table)
    released = [i for i, q in enumerate(writes) if any(t in q for t in budget)]
    cancels = [q for q in writes if f'UPDATE "{ProviderCall._meta.db_table}"' in q]
    slots = [q for q in writes if f'UPDATE "{budget[0]}"' in q]
    with tenant_context(tenant):
        call.refresh_from_db()
        slot = ProviderReservation.objects.get(call=call)
    assert (call.state, len(cancels), len(slots)) == (CallState.CANCELLED, 1, 1)
    assert (slot.state, world.budget().reserved) == ("released", 0)
    # The release is the path's last write, after the ending and its work.
    assert released == list(range(released[0], len(writes)))
    assert any(CycleException._meta.db_table in q for q in writes[: released[0]])
    assert world.reload(report).state == "protocolo_expirado"
    assert _receipt_of(report) == ("situacao_fiscal", str(call.pk), "falha")
    _report_owners(world, report.pk, None)
    rec.settle()
    assert_call_invariants(rec.trace, passes=[], sends=0)


def _superseded(world: ReportWorld, patch: pytest.MonkeyPatch) -> None:
    """The report moves on to its next key between the exception and the handler:
    no stale ending, release or work, and then the correct next step."""
    rec, emit = _report(world, patch, None)
    with _racing(patch, rec, "_refused", emit) as race:
        report, step = _refused_reserve(world, race)
        world.script(sitfis_support.processing_204())
        assert rec.run("204", emit) == "aguardando"
        next_key = _sha(f"sitfis-emissao\x1f{report.pk}\x1f2")
        assert _current(world, report) == ("aguardando", next_key)
        [old] = [c for c in world.calls("SP-SIT-R") if c.request_key == step.key]
        assert (old.request_key, old.http_status) == (step.key, 204)
        before, rows = _ending(world, report), _pdf_rows(world)
        race.decide()
        assert (_ending(world, report), _pdf_rows(world)) == (before, rows)
        assert race.join().outcome == ("returned", "aguardando")
    eta = world.clock.now() + timedelta(seconds=5)
    wait = _continuation(report, eta)[1]
    world.clock.advance(seconds=5)
    world.script(sitfis_support.report_reply())
    assert rec.run("next", emit) == "emitido"
    rec.settle()
    paid = world.calls("SP-SIT-R")[-1]
    assert (paid.request_key, len(world.sent("/Emitir"))) == (next_key, 2)
    assert _receipt_of(report) == ("situacao_fiscal", str(paid.pk), "encontrado")
    assert_call_invariants(
        rec.trace,
        passes=[("returned", "aguardando")] * 2 + [PAID[-1]],
        sends=1,
        # The loser's pass began before the 204's: its recorded slice holds both.
        queued={0: wait, 1: wait * 2},
    )


def _absence_excludes(world: ReportWorld, patch: pytest.MonkeyPatch) -> None:
    """Genuine absence: from its last negative probe through the ending's commit
    the loser's own transaction excludes a second reserve at the tenant control."""
    mod, tenant = sitfis_support.sitfis(), world.tenant_id
    rec, emit = _report(world, patch, None)
    ending = Gate("loser", pause=True)
    ending.at(patch, mod, "_finish", "ending")

    def probe() -> None:
        with tenant_context(tenant), connection.cursor() as cursor:
            # PLATFORM_QUERY_OK: one bounded probe of this tenant's own control row.
            cursor.execute(
                "SELECT 1 FROM tenants_tenant WHERE id = %s FOR NO KEY UPDATE NOWAIT",
                [tenant],
            )

    with _racing(patch, rec, "_refused", emit) as race:
        report, _step = _refused_reserve(world, race)
        race.entry.go.set()
        try:
            assert ending.reached.wait(E3B1R_WAIT), race.session.outcome
            excluded = Session("probe", probe)
            excluded.start()
            excluded.join(30)
            assert excluded.outcome == ("raised", "OperationalError", "55P03")
        finally:
            ending.go.set()
        assert race.join().outcome == ("returned", "protocolo_expirado")
    assert _receipt_of(report) == ("situacao_fiscal", "", "falha")
    _report_owners(world, report.pk, None)
    with tenant_context(tenant):
        keys = mod._call_keys(report)
        calls = ProviderCall.objects.filter(request_key__in=keys[1:]).count()
    assert (calls, world.budget().reserved, world.sent("/Emitir")) == (0, 0, [])
    after = Session("probe", probe)
    after.start()
    after.join(30)
    assert after.outcome == RETURNED


def _stale_protocol(world: ReportWorld, patch: pytest.MonkeyPatch) -> None:
    """A preplanned protocol whose report ended meanwhile reaches the real insert
    and is refused there: no call, slot, claim or wire, with access restored."""
    mod, tenant = sitfis_support.sitfis(), world.tenant_id
    report = world.request()
    keys = mod._call_keys(report)
    rec = Recorder(patch, tenant, lambda: keys[0], lambda: _keyed(*keys))
    args = (str(tenant), str(report.pk))
    with _racing(patch, rec, "_refused", lambda: sitfis_tasks._advance(*args)) as race:
        step = race.plan()
        assert (step.operation, step.key) == ("SP-SIT-P", keys[0])
        with tenant_context(tenant):
            links = ClientProviderLink.objects.filter(pk=world.link.pk)
            assert links.update(status=LinkStatus.REVOGADA) == 1
        # A competing access-loss ending commits before the stale write.
        assert mod._decide(tenant, report.pk) is None
        with tenant_context(tenant):
            links = ClientProviderLink.objects.filter(pk=world.link.pk)
            assert links.update(status=LinkStatus.ATIVA) == 1
            assert mod.serpro_link(world.termo.client) == world.link
        ended = _pdf_rows(world)
        assert world.reload(report).state == "falha"
        world.script(sitfis_support.protocol_reply())
        race.join()
    with tenant_context(tenant):
        stale = ProviderCall.objects.filter(request_key=keys[0]).count()
    assert (stale, world.sent("/Apoiar")) == (0, [])
    assert _pdf_rows(world) == ended
    world.gateway.replies.clear()


def _r1_subcuts(world: ReportWorld, monkeypatch: pytest.MonkeyPatch) -> None:
    """R1's independent subcuts, each on a fresh report of the same firm."""
    cuts: list[Callable[[pytest.MonkeyPatch], None]] = [
        lambda patch: _committed_refusal(world, patch, CallState.PAUSED),
        lambda patch: _committed_refusal(world, patch, CallState.AUTHORITY),
        lambda patch: _reserved_refusal(world, patch),
        lambda patch: _superseded(world, patch),
        lambda patch: _absence_excludes(world, patch),
        lambda patch: _stale_protocol(world, patch),
        lambda patch: _valid_inserts(world, patch),
        lambda patch: _legacy_report(world, patch),
        lambda patch: _preclaim(world, patch, "final"),
        lambda patch: _preclaim(world, patch, "step"),
        lambda patch: _preclaim(world, patch, "paid"),
        lambda patch: _preclaim(world, patch, "identity"),
        lambda patch: _preclaim(world, patch, "held"),
        lambda patch: _reserve_exits(world, patch),
        lambda patch: _restored_before(world, patch),
        lambda _patch: _mixed_slots(world),
    ]
    with tenant_context(world.tenant_id):
        # The subcuts share one world: its cap must cover all their paid emissions.
        ProviderBudget.objects.update(cap_microbrl=20_000_000)
    for cut in cuts:
        with monkeypatch.context() as patch:
            world.gateway.requests.clear()
            cut(patch)


def _foreign_intent_stays(
    world: ReportWorld,
    rec: Recorder,
    report: FiscalSituationReport,
    step: Any,  # noqa: ANN401 - sitfis' private step
    seen: tuple[ProviderCall, Claim | None, list[Any], FiscalSituationReport],
) -> None:
    """The planning pair is the one committed before the reserve and never grows;
    the foreign identity, liability and receipt stay, and none is this report's."""
    mod = sitfis_support.sitfis()
    row, ticket, pair, planned = seen
    assert [event[:3] for event in pair] == _expected_intent(world, report, step)
    assert _events(world, report) == pair
    current = world.reload(report)
    for name in ("document_id", "reply_call", "emitted_at", "protocol", "wait_until"):
        assert getattr(current, name) == getattr(planned, name), name
    assert (current.call_replies, current.state) == (planned.call_replies, "emitindo")
    assert _receipt_of(current) == ("situacao_fiscal", "", "incerto")
    if ticket is not None:
        return
    with tenant_context(world.tenant_id):
        kept = ProviderCall.objects.get(pk=row.pk)
        slots = ProviderReservation.objects.filter(call_id=row.pk)
        assert [slot.state for slot in slots] != ["released"]
    assert _stored(kept) == _stored(row)
    # A foreign wait-bearing receipt changes no timing of this report.
    late = mod.SitfisReply(received_at=world.clock.now(), wait=timedelta(seconds=90))
    mod._receive(world.tenant_id, report.pk, row.pk, late)
    again = world.reload(report)
    assert (again.call_replies, again.wait_until, again.reply_wait_ms) == (
        planned.call_replies,
        planned.wait_until,
        planned.reply_wait_ms,
    )
    assert rec.trace[-1].target == row.pk


# E-3b1R W2 (review v2 :638-661), additive to W1: the reserve invocation's cleanup
# and isolation, the existing-key preclaim, the planning evidence and one redelivery.
EXITS: Final = (
    *("success", "existing", "denial", "error", "interruption"),
    *("held", "busy"),  # the report held: under the default limit, then a stricter one
)
SEEDS: Final = (
    "exact",
    "no-bound",
    "two-bound",
    "no-required",
    "bad-key",
    "bad-intent",
    "two-slots",
    "wrong-slot",
)


def _limit(value: str | None = None) -> str:
    """This backend's lock_timeout, set first when a session value is given."""
    with connection.cursor() as cursor:
        if value is not None:
            cursor.execute("SELECT set_config('lock_timeout', %s, false)", [value])
        cursor.execute("SHOW lock_timeout")
        return str(cursor.fetchone()[0])


def _guards(
    seen: list[tuple[int, str, tuple[object, ...]]], report: UUID | None = None
) -> int:
    """How many guard statements ran: the report's NOWAIT fence, of one or any."""
    table = f'"{FiscalSituationReport._meta.db_table}"'
    return sum(
        sql.endswith(f"OF {table} NOWAIT")
        and (report is None or report.hex in {str(b).replace("-", "") for b in binds})
        for _, sql, binds in seen
    )


def _twin(row: ProviderCall, request: CallRequest, *, raw: bool) -> str:
    """Insert, and always undo, one more row of exactly the planned identity."""
    with tenant_context(row.tenant_id):
        twin = ProviderCall.objects.get(pk=row.pk)
    twin.pk, twin.request_key = uuid4(), request.request_key
    twin._state.adding = True  # a genuine insert: a reloaded row is not one
    twin.request_digest = request.request_digest
    twin.business_effect_key = request.business_effect_key
    result = "refused"
    with suppress(Exception), tenant_context(row.tenant_id):
        twin.save_base(raw=raw, force_insert=True)
        result = "inserted"
        raise LookupError  # undone: the twin was never a reservation
    return result


@contextmanager
def _held_report(report: FiscalSituationReport) -> Iterator[None]:
    gate = Gate("report-holder", pause=True)

    def hold() -> None:
        with tenant_context(report.tenant_id):
            rows = FiscalSituationReport.objects.select_for_update(no_key=True)
            rows.get(pk=report.pk)
            gate.hit("held")

    holder = Session("report-holder", hold)
    holder.start()
    try:
        assert gate.reached.wait(E3B1R_WAIT), holder.outcome
        yield
    finally:
        gate.go.set()
        holder.join(30)
        assert (holder.is_alive(), holder.outcome) == (False, RETURNED)


def _in_scope(
    world: ReportWorld,
    trace: _Trace,
    planned: CallRequest,
    nested: tuple[UUID, Any],
) -> tuple[int, int]:
    """Inside the active invocation, before its insert: an unrelated save, a raw
    fixture and a copied context meet no guard, and a nested invocation spends
    its own capability, leaving the outer one for the outer insert."""
    from contextvars import copy_context  # noqa: PLC0415 - additive below W1

    mod, tenant = sitfis_support.sitfis(), world.tenant_id
    key, mark = _sha("e3b1r-in-scope"), len(trace.seen)
    decoy = call_protocol.reserve(
        tenant, world.link.pk, CallRequest("SP-SIT-P", key, key, key)
    )
    raw = _twin(decoy, planned, raw=True)
    copy_context().run(_twin, decoy, planned, raw=False)
    quiet = (_guards(trace.seen[mark:]), decoy.state, raw)
    assert quiet == (0, CallState.RESERVED, "inserted")
    mark = len(trace.seen)
    mod._run(tenant, *nested)
    return _guards(trace.seen[mark:], nested[0]), _guards(trace.seen[mark:])


class _Reserving:
    """S's own reserve, watched on this backend: its ceiling at every entry and,
    when armed, one in-scope probe first or one fault raised in its place."""

    def __init__(self, world: ReportWorld, patch: pytest.MonkeyPatch) -> None:
        mod = sitfis_support.sitfis()
        self.world, self.trace = world, _Trace("MainThread")
        self.entered: list[str] = []
        self.faults: list[BaseException] = []
        self.scoped: list[CallRequest] = []
        self.seen: list[tuple[object, ...]] = []
        self.nested: tuple[UUID, Any] = (uuid4(), None)
        reserve = mod.reserve

        def reserved(*args: Any) -> ProviderCall:  # noqa: ANN401
            self.entered.append(_limit())
            if self.scoped:
                planned = self.scoped.pop()
                self.seen.append(_in_scope(world, self.trace, planned, self.nested))
            if self.faults:
                raise self.faults.pop()
            row: ProviderCall = reserve(*args)
            return row

        patch.setattr(mod, "reserve", reserved)

    def arm(self, exit_: str, request: CallRequest) -> None:
        """Script what this exit needs before its invocation runs."""
        world = self.world
        if exit_ == "existing":
            call_protocol.reserve(world.tenant_id, world.link.pk, request)
        if exit_ == "success":
            self.scoped.append(request)
            world.script(sitfis_support.protocol_reply())
        if exit_ in {"success", "existing"}:
            world.script(sitfis_support.protocol_reply())
        if exit_ == "error":
            self.faults.append(RuntimeError(exit_))
        if exit_ == "interruption":
            self.faults.append(SystemExit())

    def run(
        self,
        exit_: str,
        report: FiscalSituationReport,
        step: Any,  # noqa: ANN401 - sitfis' private step
    ) -> tuple[str, str, list[tuple[int, str, tuple[object, ...]]]]:
        """Run the invocation to its exit: this backend's limit before and after."""
        mod, strict = sitfis_support.sitfis(), exit_ == "busy"
        original, start = _limit(), len(self.trace.seen)
        try:
            prior = _limit("1500ms") if strict else original
            with (
                override_settings(SERPRO_PAUSED=exit_ == "denial"),
                _held_report(report) if exit_ in {"held", "busy"} else nullcontext(),
                connection.execute_wrapper(self.trace),
                suppress(Exception, SystemExit),
            ):
                mod._run(self.world.tenant_id, report.pk, step)
            return prior, _limit(), self.trace.seen[start:]
        finally:
            _limit(original)


def _exit_completes(
    world: ReportWorld,
    report: FiscalSituationReport,
    exit_: str,
    before: dict[str, object],
) -> None:
    """A fault, an interruption or a busy report is never an absence ending, and
    the later lawful delivery starts clean on the same worker."""
    if exit_ in {"error", "interruption", "held", "busy"}:
        assert _ending(world, report) == before, exit_
        world.script(sitfis_support.protocol_reply())
    if exit_ != "denial":
        assert world.advance(report).state == "aguardando", exit_
        world.clock.advance(seconds=30)
        world.script(sitfis_support.report_reply())
    ended = "falha" if exit_ == "denial" else "emitido"
    assert world.advance(report).state == ended, exit_


def _reserve_exits(world: ReportWorld, patch: pytest.MonkeyPatch) -> None:
    """M025, M104, M106-M108, M110, M112-M125 (the conflict exit is D1's).

    However the reserve invocation ends, this backend's own lock_timeout is back
    and a stricter one was never raised; the next unrelated save, a raw fixture
    and a plain twin of the planned identity then meet no guard.
    """
    mod, tenant = sitfis_support.sitfis(), world.tenant_id
    watch = _Reserving(world, patch)
    second: Any = _second_client
    other = second(world)
    sitfis_support._declare_sitfis(replace(world.termo, client=other))
    with tenant_context(tenant):
        inner = mod.request_situation_report(other)
    watch.nested = (inner.pk, mod._decide(tenant, inner.pk))
    for exit_ in EXITS:
        report = world.request()
        step = mod._decide(tenant, report.pk)
        request, key = order._request(step), _sha(f"e3b1r-exit-{exit_}")
        before, sent = _ending(world, report), len(world.gateway.requests)
        watch.arm(exit_, request)
        prior, restored, ran = watch.run(exit_, report, step)
        mark = len(watch.trace.seen)
        with connection.execute_wrapper(watch.trace):
            decoy = call_protocol.reserve(
                tenant, world.link.pk, CallRequest("SP-SIT-P", key, key, key)
            )
            twins = (_twin(decoy, request, raw=True), _twin(decoy, request, raw=False))
        with tenant_context(tenant):
            booked = ProviderCall.objects.filter(request_key=step.key).count()
        # Restored on this backend; nothing after the exit meets the guard.
        after = (restored, _guards(watch.trace.seen[mark:]), decoy.state)
        assert after == (prior, 0, CallState.RESERVED), exit_
        assert twins == (("refused" if booked else "inserted"),) * 2, exit_
        if exit_ == "success":
            watch.seen.append((_guards(ran, report.pk), _guards(ran)))
        sends = len(world.gateway.requests) - sent
        watch.seen.append((exit_, watch.entered[-1], booked, sends))
        _exit_completes(world, report, exit_, before)
    # The ceiling at each entry, one fence per lawful insert, and each booking.
    assert watch.seen == [
        (1, 1),
        (1, 2),
        ("success", "2s", 1, 2),
        ("existing", "2s", 1, 1),
        *((exit_, "2s", 0, 0) for exit_ in EXITS[2:6]),
        ("busy", "1500ms", 0, 0),
    ]


def _set_digest(call: ProviderCall, value: str) -> None:
    with tenant_context(call.tenant_id):
        rows = ProviderCall.objects.filter(pk=call.pk)
        assert rows.update(request_digest=value) == 1


def _preclaim_cut(
    world: ReportWorld,
    cut: str,
    report: FiscalSituationReport,
    step: Any,  # noqa: ANN401 - sitfis' private step
    call: ProviderCall,
) -> None:
    """What another worker commits between the existing return and the claim.

    `final` is its access-loss ending, `step` its 204 applied, `paid` its paid
    PDF finalized without the keeper. `identity` is a disclosed rewrite of the
    row's digest: no real flow produces that row. `held` commits nothing: the
    caller has another session hold the row from here until the invocation ends.
    """
    if cut == "held":
        return
    mod, tenant = sitfis_support.sitfis(), world.tenant_id
    if cut == "identity":
        _set_digest(call, _sha("e3b1r-outra-identidade"))
        return
    if cut == "final":
        with tenant_context(tenant):
            links = ClientProviderLink.objects.filter(pk=world.link.pk)
            assert links.update(status=LinkStatus.REVOGADA) == 1
        assert mod._decide(tenant, report.pk) is None
        with tenant_context(tenant):
            assert links.update(status=LinkStatus.ATIVA) == 1
        return
    ticket = call_protocol.claim(tenant, call.pk)
    assert ticket is not None
    if cut == "step":
        world.script(sitfis_support.processing_204())
        assert _owner_performs(world, report, step, ticket) == CallState.SUCCESS
        assert mod._decide(tenant, report.pk) is None
        return
    world.script(sitfis_support.report_reply())
    inner = mod.SerproAdapter(mod._transport(step.environment), step.parties, step.data)
    adapter = mod.SitfisAdapter(inner, tenant, report.pk)
    assert call_protocol.perform(ticket, adapter).state == CallState.SUCCESS


def _preclaim(world: ReportWorld, patch: pytest.MonkeyPatch, cut: str) -> None:
    """M126-M130: an existing return is decided afresh before any claim."""
    from contextlib import ExitStack  # noqa: PLC0415 - additive below W1

    mod, tenant = sitfis_support.sitfis(), world.tenant_id
    rec, report, step, call = _reserved(world, patch)
    reserve, after, holding = mod.reserve, list[Any](), ExitStack()

    def existing(*args: Any) -> ProviderCall:  # noqa: ANN401
        row: ProviderCall = reserve(*args)
        if not after:
            after.append(None)
            if cut == "held":
                holding.enter_context(_held_paid(call))
            _preclaim_cut(world, cut, report, step, call)
            after[:] = [len(rec.trace), _kept(tenant, call.pk)]
            after.append(len(world.gateway.requests))
        return row

    patch.setattr(mod, "reserve", existing)
    with holding, suppress(Exception):
        mod._run(tenant, report.pk, step)
    mark, kept, sends = after
    claims = [snap.label for snap in rec.trace[mark:] if snap.kind == "claim-entry"]
    # The slot and the owner are as the cut left them, and nothing was sent.
    assert (_kept(tenant, call.pk), len(world.gateway.requests)) == (kept, sends), cut
    if cut == "identity":
        _set_digest(call, call.request_digest)
    if cut == "step":
        world.clock.advance(seconds=5)
    if cut in {"step", "identity", "held"}:
        world.script(sitfis_support.report_reply())
    ended = "falha" if cut == "final" else "emitido"
    assert world.advance(report).state == ended, cut
    # No claim was even entered on the stale, paid, foreign or held return.
    assert claims == [], cut


def _legacy_report(world: ReportWorld, patch: pytest.MonkeyPatch) -> None:
    """M133, M134: an untouched pre-upgrade report has no planning event.

    Its own reserved rows still progress, and its paid private original, already
    there when the delivery runs, is adopted once; nothing is backfilled.
    """
    mod, tenant, client = sitfis_support.sitfis(), world.tenant_id, world.termo.client
    report = world.request()
    keys = mod._call_keys(report)
    rec = Recorder(patch, tenant, lambda: keys[1], lambda: _keyed(*keys))
    args = (str(tenant), str(report.pk))

    def deliver() -> str:
        return sitfis_tasks._advance(*args)

    with tenant_context(tenant):
        parties = mod.termo_parties(world.link.connection_id, client.cnpj)
    rows = []
    for operation, key in (("SP-SIT-P", keys[0]), ("SP-SIT-R", keys[1])):
        protocol = world.reload(report).protocol
        data = {"protocoloRelatorio": protocol} if protocol else None
        body = mod.build_request(operation, parties, data, environment="fake").body
        request = CallRequest(operation, key, hashlib.sha256(body).hexdigest(), key)
        # Reserved as the pre-upgrade worker did: S planned nothing, so no event.
        rows.append(call_protocol.reserve(tenant, world.link.pk, request))
        if operation == "SP-SIT-P":
            world.script(sitfis_support.protocol_reply())
            assert rec.run("protocol", deliver) == "aguardando"
            world.clock.advance(seconds=30)
    world.script(sitfis_support.report_reply())
    with patch.context() as cut:
        _die_finalizing(cut, firm=False, restored=True)
        assert isinstance(rec.run("private commit", deliver), SystemExit)
    assert rec.run("replay", _replay) == 1
    original = world.reload(report)
    assert (original.state, original.reply_call) == ("emitindo", str(rows[1].pk))
    assert rec.run("adopt", deliver) == "emitido"
    adopted = _pdf_rows(world)
    assert rec.run("repeat", deliver) == "emitido"
    with tenant_context(tenant):
        calls = ProviderCall.objects.filter(request_key__in=keys).order_by("created_at")
        made = list(calls.values_list("pk", "state", "attempts"))
    assert made == [(row.pk, CallState.SUCCESS, 1) for row in rows]
    paid = ("situacao_fiscal", str(rows[1].pk), "encontrado")
    assert (_receipt_of(report), _pdf_rows(world)) == (paid, adopted)
    assert (len(world.sent("/Apoiar")), len(world.sent("/Emitir"))) == (1, 1)
    assert _events(world, report) == []


def _redelivered(world: ReportWorld, rec: Recorder, queued: Any) -> None:  # noqa: ANN401
    """M066, M070: the one captured retry is really delivered; it meets the same
    conflict again and sends nothing."""
    [(name, args, kwargs, eta, _)] = queued
    task = sitfis_tasks.advance_situation_report_task
    world.clock.current = eta
    again = rec.run("redelivery", lambda: task(*args, **kwargs))
    assert (name, type(again).__name__) == (task.name, "IntentConflictError"), again
    assert world.sent("/Emitir") == []


def _client_report(
    world: ReportWorld, index: int
) -> tuple[Any, ClientProviderLink, FiscalSituationReport]:
    """One more admitted client of the same firm, with its own requested report."""
    from apps.clients.models import ClientCompany  # noqa: PLC0415 - additive below W1
    from apps.fiscal.validators import cnpj_check_digits  # noqa: PLC0415

    termo, base = world.termo, f"{45_000_000 + index:08d}0001"
    with tenant_context(world.tenant_id):
        client = ClientCompany.objects.create(
            tenant=termo.tenant,
            legal_name=f"E3B1R {index}",
            cnpj=base + cnpj_check_digits(base),
            is_mei=True,
        )
        link = ClientProviderLink.objects.create(
            tenant=termo.tenant,
            client=client,
            connection_id=termo.connection.pk,
            provider_company_ref=f"synthetic-e3b1r-{index}",
            status="ativa",
        )
    sitfis_support._declare_sitfis(replace(termo, client=client))
    with tenant_context(world.tenant_id):
        report = sitfis_support.sitfis().request_situation_report(client)
    return client, link, report


def _protocol_request(
    world: ReportWorld, cnpj: str, link: ClientProviderLink, key: str
) -> tuple[Any, CallRequest]:
    """The real protocol request of one report: its parties and its wire digest."""
    mod = sitfis_support.sitfis()
    with tenant_context(world.tenant_id):
        parties = mod.termo_parties(link.connection_id, cnpj)
    body = mod.build_request("SP-SIT-P", parties, None, environment="fake").body
    digest = hashlib.sha256(body).hexdigest()
    return parties, CallRequest("SP-SIT-P", key, digest, key)


def _seeded(world: ReportWorld, index: int, seed: str) -> None:
    """M135-M140: planning evidence is used only when it is exactly one pair.

    The events are seeded before any plan, by insert alone (the table is
    append-only and nothing is rewritten). Only the exact pair lets the plan
    through, on those rows; each other state fails closed before the reserve.
    """
    mod, tenant = sitfis_support.sitfis(), world.tenant_id
    client, link, report = _client_report(world, index)
    key = mod._call_keys(report)[0]
    _, request = _protocol_request(world, client.cnpj, link, key)
    bound = {
        "v": "one",
        "key_ref": _letters("sitfis-key-v1", tenant, report.pk, key),
        "intent_ref": _letters(
            "sitfis-intent-v1",
            *(tenant, client.pk, report.pk, key, "SP-SIT-P", "v2"),
            *(link.pk, request.request_digest, key),
        ),
    }
    for name in ("key", "intent"):
        if seed == f"bad-{name}":
            bound[f"{name}_ref"] = bound[f"{name}_ref"][:-1] + "z"
    slot = {"v": "one", "slot": "emission_a" if seed == "wrong-slot" else "protocol"}
    rows = [(INTENT_BOUND, bound)] * ((seed != "no-bound") + (seed == "two-bound"))
    rows += [(INTENT_REQUIRED, slot)] * (
        (seed != "no-required") + (seed == "two-slots")
    )
    with tenant_context(tenant):
        for action, metadata in rows:
            Event.objects.create(
                tenant_id=tenant,
                actor=None,
                action=action,
                object_type="FiscalSituationReport",
                object_id=str(report.pk),
                metadata=metadata,
            )
    seeded, sent = _events(world, report), len(world.sent("/Apoiar"))
    if seed == "exact":
        world.script(sitfis_support.protocol_reply())
    with suppress(Exception):
        mod.advance_situation_report(tenant, report.pk)
    with tenant_context(tenant):
        calls = ProviderCall.objects.filter(client_id=client.pk).count()
        slots = ProviderReservation.objects.filter(client_id=client.pk).count()
    made = (calls, slots, len(world.sent("/Apoiar")) - sent)
    assert made == ((1, 1, 1) if seed == "exact" else (0, 0, 0)), seed
    assert _events(world, report) == seeded, seed


def _conflict_exit(
    world: ReportWorld,
    report: FiscalSituationReport,
    step: Any,  # noqa: ANN401 - sitfis' private step
    row: ProviderCall,
) -> None:
    """M118, M119: the conflict exit gives the default limit and a stricter one
    back, and leaves no capability behind for a twin of the planned identity."""
    mod, trace = sitfis_support.sitfis(), _Trace("MainThread")
    original, request = _limit(), order._request(step)
    assert original != "2s"  # so a ceiling left behind would show
    restored = []
    try:
        for prior in (original, "1500ms"):
            _limit(prior)
            with suppress(Exception):
                mod._run(world.tenant_id, report.pk, step)
            restored.append(_limit())
    finally:
        _limit(original)
    with connection.execute_wrapper(trace):
        twins = (_twin(row, request, raw=True), _twin(row, request, raw=False))
    assert restored == [original, "1500ms"]
    assert (_guards(trace.seen), twins) == (0, ("refused",) * 2)


def _preassociated(
    world: ReportWorld, rec: Recorder, report: FiscalSituationReport, row: ProviderCall
) -> None:
    """M155: a disclosed historical association of this report to the foreign
    paid PDF (a direct rewrite; S no longer writes it) is never adopted."""
    tenant, task = world.tenant_id, sitfis_tasks.advance_situation_report_task
    with tenant_context(tenant):
        [doc] = Document.objects.filter(acquisition_receipt_ref=str(row.pk))
        reports = FiscalSituationReport.objects.filter(pk=report.pk)
        assert reports.update(document=doc, reply_call=str(row.pk)) == 1
    sends = len(world.gateway.requests)
    rec.run("historical", lambda: task(str(tenant), str(report.pk)))
    current = world.reload(report)
    blank = ("situacao_fiscal", "", "incerto")
    assert (current.state, _receipt_of(current)) == ("emitindo", blank)
    assert len(world.gateway.requests) == sends


def _journal_only(world: ReportWorld, index: int) -> None:
    """M141: a call the restore rebuilt from the journal alone seeds nothing.

    The call was sent with the bare SERPRO adapter, so its reply never reached
    the report. The inherited restore fixture then drops every call row and the
    real replay rebuilds this one below the advanced epoch: no event, no
    association. It is neither legacy evidence nor a reason to end the report.
    """
    from tests.integrations.test_provider_restore import (  # noqa: PLC0415
        restore_before_call,
    )

    mod, tenant = sitfis_support.sitfis(), world.tenant_id
    client, link, report = _client_report(world, index)
    key = mod._call_keys(report)[0]
    parties, request = _protocol_request(world, client.cnpj, link, key)
    row = call_protocol.reserve(tenant, link.pk, request)
    ticket = call_protocol.claim(tenant, row.pk)
    assert ticket is not None
    world.script(sitfis_support.protocol_reply())
    bare = mod.SerproAdapter(mod._transport("fake"), parties, None)
    assert call_protocol.perform(ticket, bare).state == CallState.SUCCESS
    restore_before_call()
    assert _replay() >= 1
    with tenant_context(tenant):
        rebuilt = ProviderCall.objects.get(pk=row.pk)
        assert rebuilt.execution_epoch < mod.current_epoch()
    sends = len(world.gateway.requests)
    with suppress(Exception):
        mod.advance_situation_report(tenant, report.pk)
    current = world.reload(report)
    with tenant_context(tenant):
        kept = ProviderCall.objects.get(pk=row.pk)
    untouched = (current.state, current.protocol, current.reply_call)
    assert untouched == ("solicitado", "", "")
    assert _receipt_of(current) == ("situacao_fiscal", "", "incerto")
    assert (_stored(kept), _events(world, report)) == (_stored(rebuilt), [])
    assert len(world.gateway.requests) == sends


def _evidence_cuts(
    world: ReportWorld,
    rec: Recorder,
    report: FiscalSituationReport,
    step: Any,  # noqa: ANN401 - sitfis' private step
    row: ProviderCall,
) -> None:
    """D1's fresh worlds for the planning evidence, after its own conflict exit.

    The journal-only cut is last: its restore fixture drops every call row.
    """
    _conflict_exit(world, report, step, row)
    for index, seed in enumerate(SEEDS):
        _seeded(world, index, seed)
    for index, paid in enumerate((False, True), len(SEEDS) + 1):
        with rec.monkeypatch.context() as patch:
            _unreadable_evidence(world, patch, index, paid=paid)
    with rec.monkeypatch.context() as patch:
        _ended_meanwhile(world, patch, len(SEEDS) + 3)
    _preassociated(world, rec, report, row)
    _journal_only(world, len(SEEDS))


# E-3b1R W3 (review v2 :663-695), additive to W2: the limit is back before the
# claim and the handler run, and a report may mix a legacy slot with a planned one.
def _restored_before(world: ReportWorld, patch: pytest.MonkeyPatch) -> None:
    """M114-M117: the reserve invocation's own exit restores this backend's limit.

    The ceiling is in force at S's reserve; at the entry of S's claim (existing
    key) and of the refusal handler (denial) the limit is the one from before.
    """
    mod, tenant = sitfis_support.sitfis(), world.tenant_id
    seen: list[tuple[str, str, int]] = []

    def watch(name: str) -> None:
        real = getattr(mod, name)

        def entered(*args: Any) -> Any:  # noqa: ANN401
            seen.append((name, _limit(), connection.connection.info.backend_pid))
            return real(*args)

        patch.setattr(mod, name, entered)

    for name in ("reserve", "claim", "_refused"):
        watch(name)
    prior, pid = _limit(), connection.connection.info.backend_pid
    for exit_ in ("existing", "denial"):
        report = world.request()
        step = mod._decide(tenant, report.pk)
        if exit_ == "existing":
            call_protocol.reserve(tenant, world.link.pk, order._request(step))
            world.script(sitfis_support.protocol_reply())
        mark = len(seen)
        with override_settings(SERPRO_PAUSED=exit_ == "denial"):
            mod._run(tenant, report.pk, step)
        after = "claim" if exit_ == "existing" else "_refused"
        # Same backend: the ceiling inside the reserve, the prior limit after it.
        assert prior != "2s"
        assert seen[mark:] == [("reserve", "2s", pid), (after, prior, pid)], exit_
        if exit_ == "existing":
            assert world.advance(report).state == "aguardando"
            world.clock.advance(seconds=30)
            world.script(sitfis_support.report_reply())
        ended = "falha" if exit_ == "denial" else "emitido"
        assert world.advance(report).state == ended, exit_


def _mixed_slots(world: ReportWorld) -> None:
    """M133: a report in flight at the upgrade mixes a legacy and a planned slot.

    Its protocol was reserved outside S and completes with no pair; S then plans
    the emission. The events are exactly the emission's pair, the protocol slot is
    never backfilled, and the report is emitted with one send per operation.
    """
    mod, tenant, client = sitfis_support.sitfis(), world.tenant_id, world.termo.client
    report = world.request()
    keys = mod._call_keys(report)
    _, request = _protocol_request(world, client.cnpj, world.link, keys[0])
    legacy = call_protocol.reserve(tenant, world.link.pk, request)
    world.script(sitfis_support.protocol_reply())
    assert world.advance(report).state == "aguardando"
    unplanned = _events(world, report)
    world.clock.advance(seconds=30)
    step = mod._decide(tenant, report.pk)
    assert (step.operation, step.key) == ("SP-SIT-R", keys[1])
    planned = [event[:3] for event in _events(world, report)]
    world.script(sitfis_support.report_reply())
    assert world.advance(report).state == "emitido"
    with tenant_context(tenant):
        calls = ProviderCall.objects.filter(request_key__in=keys).order_by("created_at")
        made = list(calls.values_list("request_key", "state", "attempts"))
    assert made == [(key, CallState.SUCCESS, 1) for key in keys[:2]]
    assert world.calls("SP-SIT-P")[-1].pk == legacy.pk
    assert (len(world.sent("/Apoiar")), len(world.sent("/Emitir"))) == (1, 1)
    protocol = _letters("sitfis-key-v1", tenant, report.pk, keys[0])
    emission = [
        event
        for event in _expected_intent(world, report, step)
        if protocol not in event[1] and '"slot": "protocol"' not in event[1]
    ]
    final = [event[:3] for event in _events(world, report)]
    # Exactly the emission's pair, from its planning on; no protocol backfill.
    assert (len(emission), unplanned) == (2, [])
    assert (planned, final) == (emission, emission)


# E-3b1R W5 (review v2 :758-810), additive to W4: evidence that turns unreadable
# owns nothing and raises nothing, and a conflict handler that finds its report
# ended returns.
def _emission_planned(world: ReportWorld, index: int) -> tuple[Any, Any]:
    """One more client's report, its protocol answered and its emission due."""
    _client, link, report = _client_report(world, index)
    world.script(sitfis_support.protocol_reply())
    assert world.advance(report).state == "aguardando"
    world.clock.advance(seconds=30)
    return link, report


def _unreadable_evidence(
    world: ReportWorld, patch: pytest.MonkeyPatch, index: int, *, paid: bool
) -> None:
    """M156: evidence corrupted after S planned and reserved owns nothing.

    The corruption is one more required event for the slot, by insert alone. The
    legitimate owner then performs with the real keeper. For the protocol the
    keeper meets the evidence inside the finalize; for the paid emission the
    receipt meets it first. Either way no exception escapes, the call finalizes
    with its own slot and accounting, and the report gets no receipt, no timing,
    no protocol and no adoption. The next delivery fails closed.
    """
    mod, tenant = sitfis_support.sitfis(), world.tenant_id
    report = (
        _emission_planned(world, index)[1] if paid else _client_report(world, index)[2]
    )
    step = mod._decide(tenant, report.pk)
    with patch.context() as reserve_only:
        reserve_only.setattr(mod, "claim", lambda *_args: None)
        mod._run(tenant, report.pk, step)
    with tenant_context(tenant):
        call = ProviderCall.objects.get(request_key=step.key)
        Event.objects.create(
            tenant_id=tenant,
            actor=None,
            action=INTENT_REQUIRED,
            object_type="FiscalSituationReport",
            object_id=str(report.pk),
            metadata={"v": "one", "slot": "emission_a" if paid else "protocol"},
        )
    reserved = (call.operation, call.state, step.attempt)
    assert reserved == ("SP-SIT-R" if paid else "SP-SIT-P", CallState.RESERVED, paid)
    events, before = _events(world, report), _ending(world, report)
    planned, known = world.reload(report), world.budget().known_liability
    sent, cost = len(world.gateway.requests), 320_000 * paid
    ticket = call_protocol.claim(tenant, call.pk)
    assert ticket is not None
    reply = sitfis_support.report_reply if paid else sitfis_support.protocol_reply
    world.script(reply())
    assert _owner_performs(world, report, step, ticket) == CallState.SUCCESS
    done = _receipt_call(ticket)
    settled = (done.state, done.http_status, world.budget().known_liability - known)
    assert settled == (CallState.SUCCESS, 200, cost)
    if paid:
        with tenant_context(tenant):
            [private] = Document.objects.filter(acquisition_receipt_ref=str(done.pk))
        slot = _slot(ticket)
        assert (slot.state, slot.microbrl, done.billed) == ("known", cost, "sim")
        assert not private.portal_visible
    # The report got no receipt entry, no timing, no protocol and no adoption.
    current = world.reload(report)
    for name in ("call_replies", "reply_call", "reply_wait_ms", "wait_until"):
        assert getattr(current, name) == getattr(planned, name), name
    kept = (current.protocol, current.document_id, current.emitted_at)
    assert kept == (planned.protocol, None, None)
    assert _ending(world, report) == before
    # The next delivery fails closed: nothing is decided on unreadable evidence.
    with pytest.raises(mod.IntentConflictError):
        mod.advance_situation_report(tenant, report.pk)
    after = (_ending(world, report), _events(world, report))
    assert (after, len(world.gateway.requests) - sent) == ((before, events), 1)


def _ended_meanwhile(world: ReportWorld, patch: pytest.MonkeyPatch, index: int) -> None:
    """M157: the report ends between the conflicting reserve and its handler.

    The ending is written directly with S's own ending writer, a disclosed
    fixture: with a foreign occupant on the key no delivery can end the report.
    The handler then returns: nothing is written, no conflict is raised and no
    retry is queued; the occupant is left as it was.
    """
    mod, tenant = sitfis_support.sitfis(), world.tenant_id
    link, report = _emission_planned(world, index)
    keys = mod._call_keys(report)
    rec = Recorder(patch, tenant, lambda: keys[1], lambda: _keyed(*keys))
    args = (str(tenant), str(report.pk))

    def deliver() -> str:
        return sitfis_tasks._advance(*args)

    with _racing(patch, rec, "_conflicted", deliver) as race:
        step = race.plan()
        effect = _sha(f"sitfis-emissao\x1f{report.pk}\x1fefeito")
        foreign = replace(order._request(step), business_effect_key=effect)
        occupant = call_protocol.reserve(tenant, link.pk, foreign)
        # The real comparison raises and its transaction rolls back.
        race.reserve()
        with tenant_context(tenant):
            mod._finish(mod._locked(report.pk), "falha", step.operation, None)
        before, rows = _ending(world, report), _pdf_rows(world)
        race.decide()
        left = (race.ended, _ending(world, report), _pdf_rows(world) == rows)
        assert left == (["returned"], before, True)
        done = race.join()
    # No conflict reaches the task and no retry is queued for the ended report.
    assert (done.outcome, done.queued) == (("returned", "falha"), ())
    with tenant_context(tenant):
        kept = ProviderCall.objects.get(pk=occupant.pk)
    assert (_stored(kept), _ending(world, report)) == (_stored(occupant), before)
