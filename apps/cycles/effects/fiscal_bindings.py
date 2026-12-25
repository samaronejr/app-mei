"""Private approval inputs, read under the existing client and cycle fences."""

import hashlib
import json
from uuid import UUID

from django.db.models import F, OuterRef, Q, Subquery

from apps.cycles.effects.inputs import ProposalInput
from apps.cycles.effects.manifest import ActionKind, JSONValue, canonicalize
from apps.cycles.effects.stored import INTEGRITY_MESSAGE
from apps.cycles.errors import ProposalIntegrityError
from apps.cycles.evidence import EvidenceLink, RequestPurpose
from apps.cycles.fiscal_material import snapshot_rows
from apps.cycles.models import ActionProposal, ServiceCycle
from apps.obligations.models import (
    FiscalDocument,
    FiscalEffectiveChange,
    RevisionArtifact,
)


def _selected(cycle: ServiceCycle, spec: ProposalInput) -> set[UUID]:
    """Follow the selected vault identities, never a hash or a historical sibling."""
    if spec.action_kind is ActionKind.FISCAL_MANIFESTATION:
        return set(spec.fiscal_document_ids)
    if spec.action_kind not in {ActionKind.CLIENT_PUBLICATION, ActionKind.EMAIL_NOTICE}:
        return set()
    links = {*spec.document_link_ids, *(item.link_id for item in spec.money)}
    if not links:
        return set()
    documents = EvidenceLink.objects.filter(
        pk__in=links, client_id=cycle.client_id, request__cycle=cycle
    ).values("document_id")
    artifacts = RevisionArtifact.objects.filter(
        tenant_id=cycle.tenant_id,
        client_id=cycle.client_id,
        document_id__in=documents,
        document__purged_at__isnull=True,
        revision_id=F("revision__document__current_revision_id"),
    )
    return set(artifacts.values_list("revision__document_id", flat=True))


def fiscal_digest(cycle: ServiceCycle, spec: ProposalInput) -> str | None:
    """Bind physical changes and this cycle's decisions, including recurrences."""
    if spec.reopen or spec.withdraw_publication_id is not None:
        return None
    facts: dict[str, JSONValue] = {}
    if spec.period_summary or spec.action_kind is ActionKind.CYCLE_COMPLETION:
        period = cycle.requests.filter(
            pk__in=spec.evidence_request_ids,
            client_id=cycle.client_id,
            purpose=RequestPurpose.PERIOD_FISCAL_DOCUMENTS,
        ).first()
        if period is not None:
            facts["period"] = [str(period.pk), period.version]
    selected = _selected(cycle, spec)
    if selected:
        rows = FiscalDocument.objects.filter(
            tenant_id=cycle.tenant_id, client_id=cycle.client_id, pk__in=selected
        )
        changes = FiscalEffectiveChange.objects.filter(
            Q(review__isnull=True) | Q(review__cycle=cycle),
            tenant_id=cycle.tenant_id,
            client_id=cycle.client_id,
            document_id=OuterRef("pk"),
        ).order_by("-sequence")
        for row in snapshot_rows(rows).annotate(
            occurrence=Subquery(changes.values("sequence")[:1]),
        ):
            facts[str(row.pk)] = [row.review_material, row.occurrence]
    if not facts:
        return None
    return hashlib.sha256(canonicalize(["fiscal:v1", str(cycle.pk), facts])).hexdigest()


def frozen_digest(proposal: ActionProposal, spec: ProposalInput) -> str | None:
    """Keep old V1 unbound without treating a damaged new pin as legacy."""
    try:
        payload = json.loads(bytes(proposal.manifest_bytes))["payload"]
    except (ValueError, KeyError, TypeError) as exc:
        raise ProposalIntegrityError(INTEGRITY_MESSAGE) from exc
    if not isinstance(payload, dict):
        raise ProposalIntegrityError(INTEGRITY_MESSAGE)
    if "fiscal_version" not in proposal.input_spec:
        if spec.period_summary or "fiscal_binding" in payload:
            raise ProposalIntegrityError(INTEGRITY_MESSAGE)
        return None
    pin = payload.get("fiscal_binding")
    if not isinstance(pin, str) or not valid_digest(pin):
        raise ProposalIntegrityError(INTEGRITY_MESSAGE)
    return pin


def valid_digest(value: str) -> bool:
    """Accept only the canonical lowercase SHA-256 representation."""
    return len(value) == hashlib.sha256().digest_size * 2 and all(
        char in "0123456789abcdef" for char in value
    )
