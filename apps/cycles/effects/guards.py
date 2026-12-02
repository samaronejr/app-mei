"""Cycle guards for the consequential effects and their unresolved outbound work."""

from uuid import UUID

from apps.cycles.effects.manifest import ActionKind
from apps.cycles.effects.markers import MarkerState, with_marker_state
from apps.cycles.models import (
    ActionProposal,
    CycleEvent,
    ProposalState,
    ServiceCycle,
)
from apps.delivery.models import MessageState, OutboundMessage


def actions_terminal(cycle: ServiceCycle) -> bool:
    """Require every proposal to be decided/executed and every send resolved."""
    undecided = (
        with_marker_state(ActionProposal.objects.filter(cycle=cycle))
        .exclude(
            state__in=[
                ProposalState.REJECTED,
                ProposalState.CANCELLED,
                ProposalState.INVALIDATED,
            ]
        )
        .exclude(marker_state=MarkerState.EXACT)
        .exists()
    )
    unresolved = OutboundMessage.objects.filter(
        cycle=cycle,
        state__in=[
            MessageState.QUEUED,
            MessageState.SENDING,
            MessageState.TEMPORARY,
            MessageState.UNKNOWN,
        ],
    ).exists()
    return not undecided and not unresolved


def dispatch_started(*, cycle_id: UUID, proposal_id: UUID | None = None) -> bool:
    """Whether a send ever entered the gateway, for one proposal or a whole cycle.

    `send_started_at` latches only the current fence (a reclaimed temporary failure
    clears it); the scoped `proposal.dispatch_started` event, written with it in one
    transaction, is the history. Any fence counts. Markers never stand in for it.
    """
    latched = OutboundMessage.objects.filter(
        cycle_id=cycle_id, proposal_id__isnull=False, send_started_at__isnull=False
    )
    events = CycleEvent.objects.filter(
        cycle_id=cycle_id,
        type="proposal.dispatch_started",
        aggregate_type="ActionProposal",
    )
    if proposal_id is not None:
        latched = latched.filter(proposal_id=proposal_id)
        events = events.filter(aggregate_id=proposal_id)
    return latched.exists() or events.exists()


def effects_started(cycle: ServiceCycle) -> bool:
    """Return whether a proved non-email effect or an SMTP start exists (ruling 3).

    Mixed or conflicting history alone proves nothing: it does not block cancellation.
    """
    return with_marker_state(ActionProposal.objects.filter(cycle=cycle)).filter(
        marker_state=MarkerState.EXACT
    ).exclude(action_kind=ActionKind.EMAIL_NOTICE).exists() or dispatch_started(
        cycle_id=cycle.pk
    )
