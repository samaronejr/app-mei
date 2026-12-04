"""Monotonic fenced finalization and idempotent attempt settlement."""

from collections.abc import Callable
from dataclasses import replace
from datetime import timedelta

from django.utils import timezone

from apps.core.tasks import assert_no_transaction
from apps.core.tenancy import tenant_context
from apps.integrations.budget_settlement import billing_result
from apps.integrations.call_contracts import (
    MAX_ATTEMPTS,
    CallResult,
    Claim,
    operation_for,
)
from apps.integrations.call_models import CallState, ProviderCall, ProviderCallAttempt
from apps.integrations.call_observations import meter, observe
from apps.integrations.call_state import current_epoch, share_controls, uncertain
from apps.integrations.serpro.work import own_recorded_denial


def _transmitted_without_result(call: ProviderCall, ticket: Claim) -> bool:
    """Whether this attempt was transmitted and still has no settled result."""
    receipts = ProviderCallAttempt.objects.filter(call=call, attempt_id=ticket.owner)
    started = (
        call.x_request_tag == ticket.owner
        or receipts.exclude(observation="late").exists()
    )
    return started and not receipts.filter(observation="result").exists()


def _record_superseded(
    call: ProviderCall, late: ProviderCallAttempt, ticket: Claim, result: CallResult
) -> None:
    """Keep a reply under a superseded claim; confirm its usage at once.

    After a replay advanced the epoch, the original worker's reply cannot
    finalize, but a transmitted attempt's billing is known now (review 5b).
    """
    if _transmitted_without_result(call, ticket):
        _record_late(call, late, ticket, result)
    else:
        observe(call, late, result)


def _record_late(
    call: ProviderCall, late: ProviderCallAttempt, ticket: Claim, result: CallResult
) -> None:
    """Keep a transmitted reply that cannot finalize as a metered late receipt.

    No result was recorded for its attempt, so a 403 is owned here by its cause,
    under C2's rule, before it is metered and the call turns uncertain (C4).
    """
    if observe(call, late, result) and result.state == CallState.DENIED:
        own_recorded_denial(call, result, late.occurred_at)
    meter(call, ticket.owner, result, late.occurred_at)


def _keep_success(
    call: ProviderCall, keep: Callable[[ProviderCall], None] | None
) -> None:
    if keep is not None and call.state == CallState.SUCCESS:
        keep(call)


def _settle_last(
    call: ProviderCall,
    ticket: Claim,
    result: CallResult,
    attempt: ProviderCallAttempt,
    *,
    created: bool,
) -> None:
    """Settle and meter a new result after the owner and `keep`: the budget is last."""
    if created:
        operation_for(call.operation).policy.settle(call, result)
        meter(call, ticket.owner, result, attempt.occurred_at)


def finalize(
    ticket: Claim,
    result: CallResult,
    keep: Callable[[ProviderCall], None] | None = None,
) -> bool:
    """Keep stale replies as observations without rewriting a newer outcome.

    `keep` stores the caller's transient result in the same transaction that
    records this attempt's success, so a success never commits without it.
    """
    assert_no_transaction()
    with tenant_context(ticket.tenant_id):
        # The controls before the call row, FOR SHARE (review :2145).
        link_id, connection_id = ProviderCall.objects.values_list(
            "link_id", "link__connection_id"
        ).get(pk=ticket.call_id, client_id=ticket.client_id)
        share_controls(ticket.tenant_id, connection_id, link_id)
        call = ProviderCall.objects.select_for_update().get(
            pk=ticket.call_id, client_id=ticket.client_id
        )
        result = billing_result(call, result)
        now = timezone.now()
        current = (
            call.fence == ticket.fence
            and call.lease_owner == ticket.owner
            and call.execution_epoch == ticket.execution_epoch
            and current_epoch() == ticket.execution_epoch
        )
        late = ProviderCallAttempt(
            attempt_id=ticket.owner,
            attempt_number=call.attempts,
            fence=ticket.fence,
            observation="late",
            reserved_microbrl=call.reserved_microbrl,
            occurred_at=call.dispatch_started_at or now,
        )
        if not current:
            _record_superseded(call, late, ticket, result)
            return False
        # A "result" observation exists exactly when settle() ran for the attempt.
        # A transmitted reply that cannot finalize stays a metered late receipt;
        # restore replay applies and settles its journaled result once.
        if call.state != CallState.STARTED:
            if (
                call.dispatch_started_at is not None
                and not ProviderCallAttempt.objects.filter(
                    call=call, attempt_id=ticket.owner, observation="result"
                ).exists()
            ):
                _record_late(call, late, ticket, result)
            return False
        if call.lease_until is None or call.lease_until <= now:
            _record_late(call, late, ticket, result)
            uncertain(call)
            return False
        attempt = late
        attempt.observation = "result"
        if result.state == CallState.RETRY:
            if call.operation_class != "read":
                result = replace(result, state=CallState.UNCERTAIN)
            elif call.attempts >= MAX_ATTEMPTS:
                result = replace(result, state=CallState.FAILED)
            else:
                call.next_attempt_at = now + timedelta(
                    seconds=(60, 300)[call.attempts - 1]
                )
        created = observe(call, attempt, result)
        if created:
            own_recorded_denial(call, result, attempt.occurred_at)
        call.state = result.state
        call.http_status = result.http_status
        call.provider_code = result.provider_code
        call.billed = result.billed
        call.response_digest = result.response_digest
        call.settled_microbrl = result.settled_microbrl
        call.finalized_at = now
        call.version += 1
        call.updated_at = now
        call.save()
        _keep_success(call, keep)
        _settle_last(call, ticket, result, attempt, created=created)
        if call.state == CallState.UNCERTAIN:
            uncertain(call)
        return True
