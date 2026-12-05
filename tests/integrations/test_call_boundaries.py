"""Independent witnesses for the protocol's scope, fence and storage boundaries."""

from contextlib import suppress
from dataclasses import replace
from datetime import timedelta
from uuid import uuid4

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from apps.core.tenancy import tenant_context
from apps.integrations import call_state
from apps.integrations.call_contracts import (
    MAX_ATTEMPTS,
    StaleClaimError,
    operation_for,
)
from apps.integrations.call_models import CallState, ProviderCall
from apps.integrations.call_protocol import begin_io, claim, perform, reserve
from apps.integrations.journal_schema import JournalError, decode
from apps.integrations.models import ClientProviderLink
from tests.integrations.provider_peer import ProviderPeer
from tests.integrations.test_call_protocol import provider_link, reload_call, request

pytestmark = pytest.mark.django_db(transaction=True)
__all__ = ["provider_link"]


def test_claim_of_a_missing_call_yields_no_ticket(
    provider_link: ClientProviderLink,
) -> None:
    try:
        outcome: object = claim(provider_link.tenant_id, uuid4())
    except ProviderCall.DoesNotExist as error:
        outcome = type(error)
    assert outcome is None


def test_dispatch_rejects_a_ticket_scoped_to_the_wrong_client(
    provider_link: ClientProviderLink,
) -> None:
    row = reserve(provider_link.tenant_id, provider_link.pk, request())
    ticket = claim(provider_link.tenant_id, row.pk)
    assert ticket is not None
    with pytest.raises(ProviderCall.DoesNotExist):
        begin_io(replace(ticket, client_id=uuid4()))
    assert reload_call(provider_link, row.pk).state == CallState.CLAIMED


@pytest.mark.parametrize("limit", ["not-due", "attempt-cap"])
def test_claim_defers_an_ineligible_row_without_writing(
    provider_link: ClientProviderLink, limit: str
) -> None:
    tenant = provider_link.tenant_id
    row = reserve(tenant, provider_link.pk, request())
    with tenant_context(tenant):
        rows = ProviderCall.objects.filter(pk=row.pk)
        if limit == "not-due":
            rows.update(next_attempt_at=timezone.now() + timedelta(minutes=5))
        else:
            rows.update(attempts=MAX_ATTEMPTS)
        before = rows.values().get()
    assert claim(tenant, row.pk) is None
    with tenant_context(tenant):
        assert rows.values().get() == before


@pytest.mark.parametrize(
    ("state", "kind"),
    [
        (CallState.CLAIMED, "live"),
        (CallState.UNCERTAIN, "ambiguous_sent"),
        (CallState.SUCCESS, "settled"),
    ],
)
def test_dispose_inspects_the_stored_state_without_writing(
    provider_link: ClientProviderLink, state: CallState, kind: str
) -> None:
    tenant = provider_link.tenant_id
    row = reserve(tenant, provider_link.pk, request())
    ticket = claim(tenant, row.pk)
    assert ticket is not None
    if state == CallState.UNCERTAIN:
        begin_io(ticket)
        with tenant_context(tenant):
            ProviderCall.objects.filter(pk=row.pk).update(
                lease_until=timezone.now() - timedelta(seconds=1)
            )
        assert claim(tenant, row.pk) is None
    elif state == CallState.SUCCESS:
        with ProviderPeer() as peer:
            perform(ticket, peer)
        assert len(peer.requests) == 1
    with tenant_context(tenant):
        rows = ProviderCall.objects.filter(pk=row.pk)
        before = rows.values().get()
        assert before["state"] == state
        with CaptureQueriesContext(connection) as queries:
            decision = call_state.dispose(tenant, row.pk)
        assert decision.kind.value == kind
        assert decision.call == row
        assert decision.refusal is None
        assert not any(
            query["sql"].lstrip().startswith(("UPDATE ", "INSERT ", "DELETE "))
            for query in queries
        )
        assert rows.values().get() == before


def test_current_owner_with_old_fence_cannot_start(
    provider_link: ClientProviderLink,
) -> None:
    # Given the correct owner and epoch but an obsolete fence.
    row = reserve(provider_link.tenant_id, provider_link.pk, request())
    with tenant_context(provider_link.tenant_id):
        ProviderCall.objects.filter(pk=row.pk).update(fence=1)
    ticket = claim(provider_link.tenant_id, row.pk)
    assert ticket is not None
    # When only the fence is stale.
    with ProviderPeer() as peer, pytest.raises(StaleClaimError):
        perform(replace(ticket, fence=ticket.fence - 1), peer)
    # Then the real claim remains unconsumed and the wire untouched.
    assert reload_call(provider_link, row.pk).state == CallState.CLAIMED
    assert peer.requests == []


def test_dispatch_itself_recovers_an_expired_unsent_lease(
    provider_link: ClientProviderLink,
) -> None:
    # Given an expired lease not yet visited by another claim sweep.
    row = reserve(provider_link.tenant_id, provider_link.pk, request())
    ticket = claim(provider_link.tenant_id, row.pk)
    assert ticket is not None
    with tenant_context(provider_link.tenant_id):
        ProviderCall.objects.filter(pk=row.pk).update(
            lease_until=timezone.now() - timedelta(seconds=1)
        )
    # When its original worker resumes directly at dispatch.
    with ProviderPeer() as peer, pytest.raises(StaleClaimError):
        perform(ticket, peer)
    # The old ticket cannot start; a new ticket can take the same call.
    assert reload_call(provider_link, row.pk).state == CallState.RESERVED
    again = claim(provider_link.tenant_id, row.pk)
    assert again is not None
    assert again.fence > ticket.fence
    assert peer.requests == []


def test_dispatch_rechecks_the_lease_after_admission(
    provider_link: ClientProviderLink, monkeypatch: pytest.MonkeyPatch
) -> None:
    tenant = provider_link.tenant_id
    row = reserve(tenant, provider_link.pk, request())
    ticket = claim(tenant, row.pk)
    assert ticket is not None
    policy = operation_for(row.operation).policy
    authorize = policy.authorize

    def authorize_after_deadline(call: ProviderCall) -> bool:
        answer = authorize(call)
        after = timezone.now() + timedelta(minutes=3)
        monkeypatch.setattr(timezone, "now", lambda: after)
        return answer

    monkeypatch.setattr(policy, "authorize", authorize_after_deadline)
    with suppress(StaleClaimError):
        begin_io(ticket)
    stored = reload_call(provider_link, row.pk)
    assert (stored.state, stored.attempts) == (CallState.RESERVED, 0)


def test_journal_schema_refuses_another_tenant_even_with_valid_fields(
    provider_link: ClientProviderLink,
) -> None:
    # Given an otherwise valid committed receipt.
    row = reserve(provider_link.tenant_id, provider_link.pk, request())
    ticket = claim(provider_link.tenant_id, row.pk)
    assert ticket is not None
    receipt = begin_io(ticket).receipt
    # When its bytes appear under another tenant's scope.
    with pytest.raises(JournalError):
        decode(receipt.encode(), uuid4())
    # Then the owning scope remains a valid positive control.
    assert decode(receipt.encode(), provider_link.tenant_id) == receipt
