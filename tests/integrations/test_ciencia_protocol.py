"""Reserve existing unsent work through the single provider protocol."""

from __future__ import annotations

from dataclasses import fields, replace
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import pytest
from django.utils import timezone

from apps.core.tenancy import tenant_context
from apps.cycles.models import ActionProposal
from apps.delivery.models import AutomationPause
from apps.integrations import call_contracts, call_dispatch, provider_journal
from apps.integrations.budget_models import ProviderReservation
from apps.integrations.call_contracts import (
    AdmissionDeniedError,
    CallRequest,
    IntentConflictError,
)
from apps.integrations.call_models import CallState, ProviderCall, ProviderEffectBarrier
from apps.integrations.call_protocol import begin_io, claim, reserve
from apps.integrations.focus import capture, ciencia_binding, ciencia_policy
from apps.integrations.focus.adapter import request_digest
from apps.integrations.focus.capture_wire import digest
from apps.integrations.focus.registration import register_focus_operations
from apps.integrations.models import (
    ClientProviderLink,
    IntegrationIssue,
    ProviderConnection,
)
from apps.integrations.transport_types import ProviderRequest
from apps.obligations.models import FiscalDocument, FiscalRevision
from tests.cycles.test_fiscal_manifestation_action import _supersede_authority
from tests.fakes.focus import FakeFocus
from tests.integrations.capture_fixtures import START, capture_world, key, page
from tests.integrations.ciencia_fixtures import (
    CienciaWorld,
    accepted,
    ciencia_world,
    install_ciencia,
    outcome,
    provider_state,
    register_ciencia,
    request_of,
    worker,
)
from tests.obligations.fiscal_fixtures import summary

if TYPE_CHECKING:
    from pathlib import Path
    from uuid import UUID

    from pytest_django.fixtures import SettingsWrapper

    from apps.integrations.call_contracts import Claim


@pytest.mark.django_db(transaction=True)
def test_reserve_admits_a_previously_queued_call_once(
    settings: SettingsWrapper, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = capture_world(settings, tmp_path, monkeypatch)
    request = ProviderRequest()
    intent = CallRequest(
        "FC-NFE",
        digest("axrm022-queued-request"),
        request_digest(request),
        digest("axrm022-queued-effect"),
    )
    with tenant_context(world.tenant_id):
        queued = ProviderCall.objects.create(
            tenant_id=world.tenant_id,
            client_id=world.link.client_id,
            link=world.link,
            operation=intent.operation,
            operation_revision="v1",
            operation_class="read",
            provider="focus",
            environment="fake",
            request_key=intent.request_key,
            business_effect_key=intent.business_effect_key,
            request_digest=intent.request_digest,
            state=CallState.QUEUED,
            connection_version=world.link.connection.version,
            link_version=world.link.version,
            credential_generation=world.link.credential_generation,
            billing_class="incluido_no_plano",
        )
    admitted = reserve(world.tenant_id, world.link.pk, intent)
    assert admitted.pk == queued.pk
    assert admitted.state == CallState.RESERVED
    assert admitted.attempts == 0
    replay = reserve(world.tenant_id, world.link.pk, intent)
    assert replay.pk == admitted.pk
    with tenant_context(world.tenant_id):
        assert ProviderCall.objects.filter(request_key=intent.request_key).count() == 1
        assert ProviderReservation.objects.filter(call=admitted).count() == 1


@pytest.mark.django_db(transaction=True)
def test_reserve_refuses_a_queued_call_stored_under_another_tariff(
    settings: SettingsWrapper, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Added over 8f63bbf: a queued row is promoted only under its registered terms.
    world = capture_world(settings, tmp_path, monkeypatch)
    request = ProviderRequest()
    intent = CallRequest(
        "FC-NFE",
        digest("axrm022-tariff-request"),
        request_digest(request),
        digest("axrm022-tariff-effect"),
    )
    with tenant_context(world.tenant_id):
        queued = ProviderCall.objects.create(
            tenant_id=world.tenant_id,
            client_id=world.link.client_id,
            link=world.link,
            operation=intent.operation,
            operation_revision="v1",
            operation_class="read",
            provider="focus",
            environment="fake",
            request_key=intent.request_key,
            business_effect_key=intent.business_effect_key,
            request_digest=intent.request_digest,
            state=CallState.QUEUED,
            connection_version=world.link.connection.version,
            link_version=world.link.version,
            credential_generation=world.link.credential_generation,
            billing_class="nao_faturada",
        )
    outcome: object
    try:
        outcome = reserve(world.tenant_id, world.link.pk, intent)
    except Exception as error:  # noqa: BLE001 - the outcome is the assertion
        outcome = error
    assert isinstance(outcome, IntentConflictError), outcome
    with tenant_context(world.tenant_id):
        kept = ProviderCall.objects.get(pk=queued.pk)
        assert (kept.state, kept.billing_class, kept.attempts) == (
            CallState.QUEUED,
            "nao_faturada",
            0,
        )
        assert not ProviderReservation.objects.filter(call=kept).exists()


# 22-07b: the decision lock and the exact write referents at reserve, claim and the
# dispatch start. Each test installs FC-CIE's complete policy through its fixture
# (production registers none until 22-14); the parent's protocol refuses the
# unregistered operation, so each outcome is captured and asserted.

EXPIRY = START + timedelta(hours=72)  # one key: the batch lapses before its window
WINDOW_END = datetime(2026, 9, 26, 3, tzinfo=UTC)  # issued 09-15: open until 09-25


@pytest.fixture
def world(
    settings: SettingsWrapper, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> CienciaWorld:
    register_ciencia(monkeypatch)
    install_ciencia(monkeypatch)
    monkeypatch.setattr(call_dispatch, "_ISSUED", {})
    return ciencia_world(settings, tmp_path, monkeypatch, received=1)


def _at(monkeypatch: pytest.MonkeyPatch, instant: datetime) -> None:
    monkeypatch.setattr(timezone, "now", lambda: instant)


def _untouched(world: CienciaWorld, call: ProviderCall, state: str) -> None:
    """No held reservation, attempt, barrier, journal start or wire permit."""
    with tenant_context(world.tenant_id):
        current = ProviderCall.objects.get(pk=call.pk)
        assert (current.state, current.attempts, current.dispatch_started_at) == (
            state,
            0,
            None,
        )
        assert not ProviderReservation.objects.filter(
            call=current, state="reserved"
        ).exists()
        assert not ProviderEffectBarrier.objects.filter(call=current).exists()
    assert provider_journal.read(world.tenant_id) == []
    assert call_dispatch._ISSUED == {}


def _reserved(world: CienciaWorld, call: ProviderCall) -> None:
    result = outcome(lambda: reserve(world.tenant_id, call.link_id, request_of(call)))
    assert getattr(result, "state", result) == CallState.RESERVED


def _authority(result: object) -> None:
    assert isinstance(result, AdmissionDeniedError), result
    assert str(result) == CallState.AUTHORITY


@pytest.mark.parametrize("code", ["FC-CIE", "FC-CIE-R"])
def test_startup_registers_the_pinned_ciencia_operations(
    monkeypatch: pytest.MonkeyPatch, code: str
) -> None:
    live = call_contracts._OPERATIONS.get(code)
    assert live is not None, code
    monkeypatch.setattr(call_contracts, "_OPERATIONS", {})
    install_ciencia(monkeypatch)
    pinned = call_contracts.operation_for(code)
    for field in fields(call_contracts.Operation):
        assert getattr(live, field.name) == getattr(pinned, field.name), (
            code,
            field.name,
        )


def test_register_installs_exactly_what_the_fixture_installs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """22-11a pins the shipped `register()` to `install_ciencia`, field by field.

    Build private copies of the unrelated Focus registrations (gate review :5955).
    Startup itself could have already registered Ciência under the wrong code.
    """
    assert hasattr(ciencia_policy, "register"), "AXRM-022 22-11 must ship register()."
    codes = {"FC-CIE", "FC-CIE-R"}
    live = call_contracts._OPERATIONS
    with monkeypatch.context() as isolated:
        base: dict[str, call_contracts.Operation] = {}
        isolated.setattr(call_contracts, "_OPERATIONS", base)
        register_focus_operations()
        isolated.setattr(call_contracts, "_OPERATIONS", dict(base))
        install_ciencia(isolated)
        installed = call_contracts._OPERATIONS
        shipped = dict(base)
        isolated.setattr(call_contracts, "_OPERATIONS", shipped)
        ciencia_policy.register()
        assert shipped.keys() == installed.keys() == base.keys() | codes
        assert all(
            shipped[code] is installed[code] is operation
            for code, operation in base.items()
        )
        for code in sorted(codes):
            for field in fields(call_contracts.Operation):
                pinned = getattr(installed[code], field.name)
                assert getattr(shipped[code], field.name) == pinned, (code, field.name)
    assert call_contracts._OPERATIONS is live


@pytest.mark.django_db(transaction=True)
def test_real_ciencia_admission_refuses_an_unbound_accounting_request(
    world: CienciaWorld,
) -> None:
    unbound = CallRequest(
        "FC-CIE",
        digest("unbound-ciencia-request"),
        digest("unbound-ciencia-payload"),
        digest("unbound-ciencia-effect"),
    )
    with pytest.raises(AdmissionDeniedError, match=CallState.AUTHORITY):
        reserve(world.tenant_id, world.capture.link.pk, unbound)
    assert world.calls() == []


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("site", ["reserve", "claim", "start"])
def test_a_lapsed_decision_cancels_the_unsent_call_at_each_hook(
    world: CienciaWorld, monkeypatch: pytest.MonkeyPatch, site: str
) -> None:
    proposal = world.queued()
    call = world.calls()[0]
    if site == "reserve":
        _at(monkeypatch, EXPIRY)
        result = outcome(
            lambda: reserve(world.tenant_id, call.link_id, request_of(call))
        )
        assert getattr(result, "pk", result) == call.pk
    elif site == "claim":
        _reserved(world, call)
        _at(monkeypatch, EXPIRY)
        assert claim(world.tenant_id, call.pk) is None
    else:
        _reserved(world, call)
        _at(monkeypatch, EXPIRY - timedelta(seconds=60))
        ticket = claim(world.tenant_id, call.pk)
        assert ticket is not None
        _at(monkeypatch, EXPIRY)
        _authority(outcome(lambda: begin_io(ticket)))
    _untouched(world, call, CallState.CANCELLED)
    with tenant_context(world.tenant_id):
        assert ActionProposal.objects.get(pk=proposal.pk).state == "invalidada"


@pytest.mark.django_db(transaction=True)
def test_a_key_past_its_own_window_is_cancelled_while_its_batch_lives(
    world: CienciaWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    early = world.capture.ingest(
        version=2,
        summary={**summary(), "chNFe": key(2), "dhEmi": "2026-09-11T12:30:00-03:00"},
    )
    world.documents = (early, *world.documents)
    world.queued()
    calls = {call.fiscal_revision_id: call for call in world.calls()}
    closed = calls.pop(early.current_revision_id)
    (live,) = calls.values()
    # The early key's last day is September 21; the batch expires on the 23rd.
    _at(monkeypatch, datetime(2026, 9, 22, 3, tzinfo=UTC))
    result = outcome(
        lambda: reserve(world.tenant_id, closed.link_id, request_of(closed))
    )
    assert getattr(result, "pk", result) == closed.pk
    _untouched(world, closed, CallState.CANCELLED)
    _reserved(world, live)


@pytest.mark.django_db(transaction=True)
def test_a_stored_ciencia_call_without_references_is_never_admitted(
    world: CienciaWorld,
) -> None:
    world.queued()
    with tenant_context(world.tenant_id):
        # The pair constraint admits an FC-CIE row with neither reference.
        ProviderCall.objects.filter(operation="FC-CIE").update(
            proposal=None, fiscal_revision=None
        )
    stored = world.calls()[0]
    result = outcome(
        lambda: reserve(world.tenant_id, stored.link_id, request_of(stored))
    )
    assert getattr(result, "pk", result) == stored.pk
    _untouched(world, stored, CallState.QUEUED)


@pytest.mark.django_db(transaction=True)
def test_a_started_lease_past_its_deadline_is_quarantined_never_cancelled(
    world: CienciaWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.queued()
    call = world.calls()[0]
    _reserved(world, call)
    ticket = claim(world.tenant_id, call.pk)
    assert ticket is not None
    begin_io(ticket)
    _at(monkeypatch, EXPIRY)  # the lease and the decision have both lapsed
    for _sweep in range(2):  # the second claim revalidates the quarantined call
        assert claim(world.tenant_id, call.pk) is None
        with tenant_context(world.tenant_id):
            current = ProviderCall.objects.get(pk=call.pk)
        assert (current.state, current.attempts) == (CallState.UNCERTAIN, 1)


@pytest.mark.django_db(transaction=True)
def test_a_key_whose_date_basis_becomes_unusable_is_refused_at_the_fence(
    world: CienciaWorld,
) -> None:
    proposal = world.queued()
    call = world.calls()[0]
    document = world.documents[0]
    with tenant_context(world.tenant_id):
        prior = FiscalRevision.objects.get(document=document)
        # Historical input is written once; no append-only guard is disabled.
        unusable = FiscalRevision.objects.create(
            tenant_id=world.tenant_id,
            client_id=document.client_id,
            document=document,
            source_namespace=prior.source_namespace,
            provider_version="2",
            semantic_digest=prior.semantic_digest,
            fiscal_state=prior.fiscal_state,
            provenance={**prior.provenance, "authorized_on": "2026-9-16"},
        )
        FiscalDocument.objects.filter(pk=document.pk).update(current_revision=unusable)
    result = outcome(lambda: reserve(world.tenant_id, call.link_id, request_of(call)))
    assert getattr(result, "pk", result) == call.pk
    _untouched(world, call, CallState.CANCELLED)
    with tenant_context(world.tenant_id):
        refused = ActionProposal.objects.get(pk=proposal.pk)
    assert (refused.state, refused.invalidation_reasons) == (
        "invalidada",
        ["fiscal_document_ineligible"],
    )


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("moved", ["environment", "link"])
def test_a_reserved_call_moved_off_its_frozen_referents_is_never_claimed(
    world: CienciaWorld, settings: SettingsWrapper, moved: str
) -> None:
    world.queued()
    call = world.calls()[0]
    _reserved(world, call)
    with tenant_context(world.tenant_id):
        if moved == "environment":
            settings.FOCUS_ENVIRONMENT = "homologacao"
            ProviderCall.objects.filter(pk=call.pk).update(environment="homologacao")
        else:
            # One Focus connection per environment: another link is another's.
            twin = ClientProviderLink.objects.get(pk=call.link_id)
            twin.connection = ProviderConnection.objects.create(
                tenant_id=world.tenant_id,
                provider="focus",
                environment="homologacao",
                secret_ref=twin.connection.secret_ref,
                status="ativa",
                version=twin.connection.version,
            )
            twin.pk, twin._state.adding = None, True
            twin.save()
            ProviderCall.objects.filter(pk=call.pk).update(link=twin)
    _authority(outcome(lambda: claim(world.tenant_id, call.pk)))
    with tenant_context(world.tenant_id):
        kept = ProviderCall.objects.get(pk=call.pk)
    assert (kept.state, kept.lease_owner, kept.attempts) == (
        CallState.RESERVED,
        None,
        0,
    )


@pytest.mark.django_db(transaction=True)
def test_a_call_for_an_approved_batch_never_executed_is_refused(
    world: CienciaWorld,
) -> None:
    proposal = world.approved()
    with tenant_context(world.tenant_id):
        ciencia_binding.queue_batch(proposal)  # the queue without its marker
    call = world.calls()[0]
    _authority(
        outcome(lambda: reserve(world.tenant_id, call.link_id, request_of(call)))
    )
    _untouched(world, call, CallState.QUEUED)


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("lapse", ["window", "authority"])
def test_write_authority_refuses_what_lapses_after_the_decision_lock(
    world: CienciaWorld, monkeypatch: pytest.MonkeyPatch, lapse: str
) -> None:
    """The key's last instant or a committed revocation falls between the two reads."""
    world.queued()
    call = world.calls()[0]
    installed = call_contracts._OPERATIONS.get("FC-CIE")
    lock = getattr(installed, "decision_lock", None)

    def then_lapse(locked: ProviderCall) -> bool:
        held = bool(lock and lock(locked))
        if held and lapse == "window":
            _at(monkeypatch, WINDOW_END)
        elif held:
            _supersede_authority(world, "revogada", evidence=True)
        return held

    if installed is not None and lock is not None:
        wrapped = replace(installed, decision_lock=then_lapse)
        monkeypatch.setitem(call_contracts._OPERATIONS, "FC-CIE", wrapped)
    _authority(
        outcome(lambda: reserve(world.tenant_id, call.link_id, request_of(call)))
    )
    _untouched(world, call, CallState.QUEUED)


# 22-11b: a pause that lands between the claim and the dispatch start (reserve and
# claim refuse an earlier one) keeps the exact FC-CIE or FC-CIE-R reservation unsent
# and claimable, and a later pass sends once for that call; any other refusal there
# still releases it. The firm's automation pause holds only these two operations.


def _paused(
    world: CienciaWorld, settings: SettingsWrapper, pause: str, on: bool
) -> None:
    if pause == "automation":
        with tenant_context(world.tenant_id):
            AutomationPause.objects.update_or_create(
                tenant_id=world.tenant_id, defaults={"paused": on}
            )
    else:
        settings.FOCUS_PAUSED = on


def _held(call: ProviderCall) -> tuple[str, int, list[str]]:
    with tenant_context(call.tenant_id):
        current = ProviderCall.objects.get(pk=call.pk)
        held = ProviderReservation.objects.filter(call=current).order_by("pk")
        return (
            current.state,
            current.attempts,
            list(held.values_list("state", flat=True)),
        )


# Any other refusal there still releases: an authority lapse, or the budget's (a stored
# edit: the held reservation is gone), with its own code and quota issue.
RELEASED: dict[str, tuple[str, str, str, int]] = {
    "authority": (CallState.AUTHORITY, CallState.AUTHORITY, "", 0),
    "budget": ("reserva_ausente", CallState.QUOTA, "reserva_ausente", 1),
}


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("refusal", ["focus", "automation", *RELEASED])
def test_a_paused_dispatch_start_keeps_its_reservation_for_one_later_post(
    world: CienciaWorld,
    settings: SettingsWrapper,
    monkeypatch: pytest.MonkeyPatch,
    refusal: str,
) -> None:
    proposal = world.queued()
    (call,) = world.calls()
    _reserved(world, call)
    ticket = claim(world.tenant_id, call.pk)
    assert ticket is not None
    installed = call_contracts._OPERATIONS["FC-CIE"]
    lock = installed.decision_lock
    assert lock is not None

    def then_revoke(locked: ProviderCall) -> bool:
        held = lock(locked)
        _supersede_authority(world, "revogada", evidence=True)
        return held

    if refusal == "authority":  # revoked once the decision lock holds
        revoking = replace(installed, decision_lock=then_revoke)
        monkeypatch.setitem(call_contracts._OPERATIONS, "FC-CIE", revoking)
    elif refusal == "budget":
        with tenant_context(world.tenant_id):
            ProviderReservation.objects.filter(call=call).update(state="released")
    else:
        _paused(world, settings, refusal, on=True)
    refused = outcome(lambda: begin_io(ticket))
    assert isinstance(refused, AdmissionDeniedError), refused
    if refusal in RELEASED:
        code, state, provider_code, issues = RELEASED[refusal]
        with tenant_context(world.tenant_id):
            stored = ProviderCall.objects.get(pk=call.pk).provider_code
            quota = IntegrationIssue.objects.filter(reason="cota_provedor_esgotada")
            opened = quota.count()
        released = (state, 0, ["released"])
        assert (str(refused), _held(call)) == (code, released)
        assert (stored, opened) == (provider_code, issues)
        return
    kept = (CallState.RESERVED, 0, ["reserved"])
    assert (str(refused), _held(call)) == (CallState.PAUSED, kept)
    _paused(world, settings, refusal, on=False)
    with FakeFocus((accepted(), provider_state())) as fake:
        settings.FOCUS_FAKE_ORIGIN = fake.origin
        worker().process_batch(world.tenant_id, proposal.pk)
    assert [request.method for request in fake.requests] == ["POST", "GET"]
    state, attempts, held = _held(call)
    assert (state, attempts, len(held)) == (CallState.SUCCESS, 1, 1)


@pytest.mark.django_db(transaction=True)
def test_a_paused_exact_read_keeps_its_reservation_and_reads_once_after(
    world: CienciaWorld, settings: SettingsWrapper, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.queued()
    (call,) = world.calls()
    world.uncertain(call, monkeypatch)
    protocol = worker().call_protocol
    claimed = protocol.claim

    def then_pause(tenant_id: UUID, call_id: UUID) -> Claim | None:
        ticket: Claim | None = claimed(tenant_id, call_id)
        _paused(world, settings, "automation", on=True)  # after the read's own claim
        return ticket

    with FakeFocus((provider_state(),)) as fake:
        settings.FOCUS_FAKE_ORIGIN = fake.origin
        with monkeypatch.context() as seam:
            seam.setattr(protocol, "claim", then_pause)
            refused = world.reconcile(call)
        (read,) = world.calls(operation="FC-CIE-R")
        paused = _held(read)
        _paused(world, settings, "automation", on=False)
        confirmed = world.reconcile(call)
    kept = (CallState.RESERVED, 0, ["reserved"])
    assert (refused, paused, confirmed) == (False, kept, True)
    assert [request.method for request in fake.requests] == ["GET"]
    assert [row.pk for row in world.calls(operation="FC-CIE-R")] == [read.pk]
    assert _held(read)[:2] == (CallState.SUCCESS, 1)


@pytest.mark.django_db(transaction=True)
def test_the_firms_automation_pause_still_starts_another_focus_read(
    world: CienciaWorld, settings: SettingsWrapper, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The pause lands after the capture's own check: its FC-NFE read still starts."""
    checked = capture._refusal

    def then_pause(link: ClientProviderLink, collection: str) -> str:
        found = checked(link, collection)
        _paused(world, settings, "automation", on=True)
        return found

    monkeypatch.setattr(capture, "_refusal", then_pause)
    with FakeFocus((page([]),)) as fake:
        settings.FOCUS_FAKE_ORIGIN = fake.origin
        capture.synchronize(world.tenant_id, world.capture.stream().pk)
    assert [request.method for request in fake.requests] == ["GET"]
