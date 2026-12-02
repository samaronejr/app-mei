"""The outbox's consequential-kind hooks, inside its dispatch-start transaction."""

import base64
import hashlib
import json
from datetime import timedelta
from uuid import UUID

from django.core.exceptions import ValidationError
from django.http import Http404

from apps.cycles.effects.inputs import ProposalInput
from apps.cycles.effects.manifest import ActionKind
from apps.cycles.effects.markers import MarkerState
from apps.cycles.errors import ProposalIntegrityError
from apps.cycles.models import (
    ActionProposal,
    ClientPublication,
    PublicationState,
)
from apps.cycles.services.approvals import (
    _fenced_proposal,
    _live_result,
    _may_revalidate,
)
from apps.delivery.models import OutboundMessage
from apps.delivery.policy import BusinessIntent, MessageKind, register_kind
from apps.delivery.retries import root_intent

# Each approved envelope carries exactly one operation's effect.
OPERATIONS: dict[str, ActionKind] = {
    "approved_email": ActionKind.EMAIL_NOTICE,
    "approved_publication_notice": ActionKind.CLIENT_PUBLICATION,
}
APPROVED_KINDS = frozenset(OPERATIONS)
# Only an exact receipt authorizes a send: never a contradicted or an occupied intent.
STATE_REFUSALS: dict[MarkerState, str] = {
    MarkerState.CONFLICT: "execution_conflict",
    MarkerState.OCCUPIED: "execution_conflict",
}
WIRE_FIELDS = ("mime_base64", "mime_sha256", "from", "body")


class FrozenWireError(ValueError):
    """The approved frozen wire is unusable: shape, types, base64 or digest.

    A ValueError on purpose: the outbox cancels a claim on a prepare ValueError, with
    this text as the stable code. No parser text is ever exposed.
    """

    def __init__(self) -> None:
        """Carry only the stable code."""
        super().__init__("frozen_mime_changed")


def _frozen_wire(proposal: ActionProposal, kind: str) -> dict[str, str]:
    """Read the expected approved wire of one envelope, validated before any use."""
    try:
        payload = json.loads(bytes(proposal.manifest_bytes))["payload"]
        if kind == "approved_publication_notice":
            payload = payload["notice"]
        fields = {name: payload[name] for name in WIRE_FIELDS}
    except (KeyError, TypeError, ValueError) as error:
        raise FrozenWireError from error
    if not all(isinstance(value, str) for value in fields.values()):
        raise FrozenWireError
    try:
        wire = base64.b64decode(fields["mime_base64"], validate=True)
    except ValueError as error:
        raise FrozenWireError from error
    if hashlib.sha256(wire).hexdigest() != fields["mime_sha256"]:
        raise FrozenWireError
    return fields


def message_intent(
    proposal: ActionProposal, contact_id: UUID, spec: ProposalInput
) -> str:
    """One envelope per selected contact, without a regenerated proposal UUID.

    `spec` is the caller's already validated input of the locked row (no re-decode).
    """
    cycle = proposal.cycle
    return BusinessIntent(
        cycle.engagement_id,
        cycle.playbook_id,
        cycle.period_start,
        cycle.period_end + timedelta(days=1),
        cycle.amendment,
        f"{spec.step_key}:recipient:{contact_id}",
        str(spec.action_kind),
        spec.occurrence,
    ).key(proposal.tenant_id)


def _valid(message: OutboundMessage) -> tuple[bool, str]:
    """Known refusals become stable pre-start codes, so the outbox cancels the claim.

    A VersionConflict is transient and still escapes; nothing else is caught. The
    marker codes come only from the locked state (`STATE_REFUSALS`).
    """
    if message.proposal_id is None:
        return False, "proposal_missing"
    try:
        return _checked(message, message.proposal_id)
    except Http404:
        code = "proposal_missing"
    except ProposalIntegrityError:
        code = "proposal_integrity"
    except FrozenWireError as error:
        code = str(error)
    except ValidationError as error:
        # AXRM-022-SCAFFOLD: the decode's refusal of a stored kind with no effect yet.
        if error.code != "fiscal_manifestation_unavailable":
            raise
        code = "effect_unavailable"
    return False, code


def _checked(message: OutboundMessage, proposal_id: UUID) -> tuple[bool, str]:
    """Refuse one locked claim target in a fixed order, before any write.

    The order: missing row; disabled kind; unknown kind or corrupt input (all raised by
    the fence's strict decode); crossed operations; marker state; no receipt; damaged
    frozen wire. Only then the write-capable live revalidation and the content checks,
    on the same locked context.
    """
    # The system path (no actor): the fence returns the locked state for this hook to
    # map, instead of refusing a conflict the way it does for the commands.
    locked = _fenced_proposal(
        None, proposal_id, None, _may_revalidate, refuse_conflict=False
    )
    if OPERATIONS.get(message.kind) != locked.proposal.action_kind:
        return False, "effect_kind_mismatch"
    refusal = STATE_REFUSALS.get(locked.state)
    if refusal is not None:
        return False, refusal
    # The receipt itself, from the same locked read, proves the effect: not the state.
    if locked.receipt is None:
        return False, "execution_missing"
    _frozen_wire(locked.proposal, message.kind)
    result = _live_result(locked)
    proposal = result.proposal
    if not result.executable:
        reason = next(
            (item.code for item in result.reasons if item.blocks_execution),
            "approval_required",
        )
        return False, reason
    data = json.loads(bytes(proposal.manifest_bytes))
    payload = data["payload"]
    if message.kind == "approved_publication_notice":
        target_id = payload.get("withdrawal", {}).get(
            "publication_id", str(proposal.pk)
        )
        state = (
            PublicationState.WITHDRAWN
            if "withdrawal" in payload
            else PublicationState.PUBLISHED
        )
        if not ClientPublication.objects.filter(pk=target_id, state=state).exists():
            return False, "publication_state_changed"
        payload = payload["notice"]
    recipients = [
        row["address"]
        for row in data["recipients"]
        if row["channel"] == "email" and row["contact_id"] == str(message.contact_id)
    ]
    valid = (
        recipients == message.recipients_json
        and len(recipients) == 1
        and message.subject == payload["subject"]
        and message.body_ref == proposal.digest
        and message.cycle_id == proposal.cycle_id
        and root_intent(message)
        == message_intent(proposal, message.contact_id, locked.spec)
    )
    return valid, "" if valid else "effect_content_changed"


def _prepare(message: OutboundMessage) -> dict[str, str]:
    """Return immutable transport bytes; gateway consumes them after commit."""
    if message.proposal_id is None:
        code = "proposal_missing"
        raise ValueError(code)
    proposal = ActionProposal.objects.get(pk=message.proposal_id)
    wire = _frozen_wire(proposal, message.kind)
    return {
        "frozen_mime": wire["mime_base64"],
        "from": wire["from"],
        "body": wire["body"],
    }


def register() -> None:
    """Register only the two approved-content adapters, never caller templates."""
    for kind in sorted(APPROVED_KINDS):
        register_kind(kind, MessageKind("", "", _valid, _prepare))
