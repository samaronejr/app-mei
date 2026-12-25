"""Load selected live facts under their real writers' transaction fences."""

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Protocol
from uuid import UUID

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.mail import EmailMessage
from django.core.validators import validate_email
from django.db.models import Q

from apps.authz.approvals import Authority, active_staff_count
from apps.clients.models import ClientContact, Engagement, TaxProfile
from apps.cycles.effects.inputs import ProposalInput
from apps.cycles.effects.mail import freeze_mail, smtp_account
from apps.cycles.effects.manifest import (
    BOUND_COLLECTIONS,
    ActionKind,
    ClientAuthoritySnapshot,
    Destination,
    DocumentEffect,
    EffectManifestV1,
    EvidenceEffect,
    FiscalDocumentEffect,
    JSONValue,
    MonetaryEffect,
    ObservationEffect,
    Recipient,
    canonicalize,
    normalize_email,
)
from apps.cycles.effects.markers import proves
from apps.cycles.evidence import PORTAL_SERVABLE_STATES, ReviewDecision
from apps.cycles.models import (
    ActionProposal,
    ClientPublication,
    CycleEvent,
    DocumentIntake,
    EvidenceLink,
    EvidenceRequest,
    ExtractedField,
    PlaybookVersion,
    PublicationState,
    Review,
    ServiceCycle,
)
from apps.obligations.fiscal_dates import CienciaDates
from apps.obligations.models import FiscalDocument, Obligation, SourceObservation
from apps.tenants.models import Tenant

NFE_KEY_LENGTH = 44


class BuildError(ValueError):
    """A selected source no longer qualifies; never replace it silently."""

    def __init__(self, code: str) -> None:
        """Keep one machine code for invalidation and the UI's translated label."""
        self.code = code
        super().__init__(code)


@dataclass(frozen=True, slots=True)
class FiscalBinding:
    """A provider's exact destination and client authority, read by its `bind`."""

    environment: str
    destination: Destination
    authority: ClientAuthoritySnapshot
    payload: dict[str, JSONValue]


class FiscalEffect(Protocol):
    """The provider-owned boundary; cycle code never imports an integration."""

    def bind(
        self, cycle: ServiceCycle, spec: ProposalInput, now: datetime
    ) -> FiscalBinding:
        """Read the locked client authority and exact provider destination."""
        ...

    def queue_batch(self, proposal: ActionProposal) -> None:
        """Persist one unsent call per approved key, in the execution transaction."""
        ...

    def statuses(self, proposal: ActionProposal) -> dict[str, str]:
        """Return per-key provider certainty without issuing any request."""
        ...

    def link_choices(
        self, cycle: ServiceCycle, now: datetime
    ) -> tuple[tuple[str, str, str], ...]:
        """Return admissible (link id, label, environment) for an authorized cycle."""
        ...


# By action kind: empty in production until 22-14; tests register through a fixture.
FISCAL_EFFECTS: dict[str, FiscalEffect] = {}


@dataclass(frozen=True, slots=True)
class LiveSources:
    """The selected cut of mutable sources, held until the decision commits."""

    contacts: tuple[ClientContact, ...]
    links: tuple[EvidenceLink, ...]
    requests: tuple[EvidenceRequest, ...]
    observations: tuple[SourceObservation, ...]
    profiles: tuple[TaxProfile, ...]
    engagement: Engagement
    definition: PlaybookVersion
    fiscal_documents: tuple[FiscalDocument, ...] = ()


@dataclass(frozen=True, slots=True)
class ManifestContext:
    """A live transaction's locked facts and final authority cut-point."""

    cycle: ServiceCycle
    tenant: Tenant
    sources: LiveSources
    authorities: dict[UUID, Authority]
    now: datetime
    fiscal_binding: str | None = None


def initiation_capability(kind: str) -> str:
    """Completion has its own capability; the other proposals are cycle work.

    Compared by value: command authority reads the raw stored column, before the
    row's kind or input is diagnosed.
    """
    return (
        "cycles.complete" if kind == ActionKind.CYCLE_COMPLETION else "cycles.operate"
    )


def lock_sources(cycle: ServiceCycle, spec: ProposalInput) -> LiveSources:
    """Run after client/cycle fences and before the final decision clock.

    Scan/extraction writers take intake then cycle. Selected intake/document
    projections are therefore READ under the cycle fence, not locked in reverse.
    Source observations instead fence their mutable subjects; their INSERT trigger
    takes the same fence. Append-only rows never receive UPDATE privileges.
    """
    bound = BOUND_COLLECTIONS[spec.action_kind]
    contact_ids = set(spec.recipient_ids) if "recipients" in bound else set()
    contacts = tuple(
        ClientContact.objects.select_for_update(no_key=True)
        .filter(client_id=cycle.client_id, pk__in=contact_ids)
        .order_by("pk")
    )
    if len(contacts) != len(contact_ids):
        code = "recipient_unavailable"
        raise BuildError(code)
    publication_id = spec.withdraw_publication_id or spec.supersedes_publication_id
    if publication_id is not None:
        target = (
            ClientPublication.objects.select_for_update(no_key=True)
            .filter(
                pk=publication_id,
                client_id=cycle.client_id,
                cycle=cycle,
            )
            .first()
        )
        if target is None:
            code = "publication_unavailable"
            raise BuildError(code)
    engagement = Engagement.objects.select_for_update(no_key=True).get(
        pk=cycle.engagement_id, client_id=cycle.client_id
    )
    profiles = tuple(
        TaxProfile.objects.select_for_update(no_key=True)
        .filter(
            Q(valid_to__isnull=True) | Q(valid_to__gt=cycle.period_start),
            client_id=cycle.client_id,
            valid_from__lte=cycle.period_end,
            superseded_at__isnull=True,
        )
        .order_by("pk")
    )
    definition = PlaybookVersion.objects.select_for_update(no_key=True).get(
        pk=cycle.playbook_version_id
    )
    link_ids = set(spec.document_link_ids) if "documents" in bound else set()
    if "money" in bound:
        link_ids.update(item.link_id for item in spec.money)
    links_query = EvidenceLink.objects.filter(
        client_id=cycle.client_id, request__cycle=cycle, pk__in=link_ids
    )
    request_ids = set(spec.evidence_request_ids) if "evidence" in bound else set()
    requests_to_lock = request_ids | set(
        links_query.values_list("request_id", flat=True)
    )
    requests = tuple(
        EvidenceRequest.objects.select_for_update(no_key=True)
        .filter(cycle=cycle, pk__in=requests_to_lock)
        .order_by("pk")
    )
    if not request_ids.issubset({row.pk for row in requests}):
        code = "evidence_unavailable"
        raise BuildError(code)
    links = tuple(
        links_query.select_for_update(no_key=True, of=("self",))
        .select_related("document")
        .order_by("pk")
    )
    if len(links) != len(link_ids):
        code = "document_unavailable"
        raise BuildError(code)
    observation_ids = set(spec.observation_ids) if "observations" in bound else set()
    observations = tuple(
        SourceObservation.objects.filter(
            client_id=cycle.client_id, pk__in=observation_ids
        ).order_by("pk")
    )
    if len(observations) != len(observation_ids):
        code = "observation_unavailable"
        raise BuildError(code)
    if any(row.period != cycle.period_start for row in observations):
        code = "observation_period_mismatch"
        raise BuildError(code)
    list(
        Obligation.objects.select_for_update(no_key=True)
        .filter(
            client_id=cycle.client_id,
            pk__in={row.subject_ref_id for row in observations},
        )
        .order_by("pk")
    )
    fiscal_documents = tuple(
        FiscalDocument.objects.select_for_update(no_key=True, of=("self",))
        .select_related("current_revision")
        .filter(client_id=cycle.client_id, pk__in=spec.fiscal_document_ids)
        .order_by("document_key")
    )
    if len(fiscal_documents) != len(spec.fiscal_document_ids):
        code = "fiscal_document_unavailable"
        raise BuildError(code)
    return LiveSources(
        contacts,
        links,
        requests,
        observations,
        profiles,
        engagement,
        definition,
        fiscal_documents,
    )


def _fiscal_documents(
    sources: LiveSources,
    cycle: ServiceCycle,
    binding: FiscalBinding,
    proposal: ActionProposal,
    now: datetime,
) -> tuple[tuple[FiscalDocumentEffect, ...], list[JSONValue], datetime]:
    """Freeze each eligible received summary, its window and the batch expiry.

    A new batch must be inside every key's window and expires within 72 hours and with
    its latest window; a rebuild keeps the frozen expiry, whose passing invalidates it.
    A rebuild keeps a member this batch registered pinned once its full document
    replaces the summary, and revalidates every remaining exact selection.
    """
    result: list[FiscalDocumentEffect] = []
    details: list[JSONValue] = []
    frozen_documents: dict[str, FiscalDocumentEffect] = {}
    frozen_details: dict[str, dict[str, JSONValue]] = {}
    registered: set[str] = set()
    admission_ends: list[datetime] = []
    proposing = not proposal.manifest_bytes
    if not proposing:
        frozen = json.loads(bytes(proposal.manifest_bytes))
        frozen_documents = {row["chave"]: row for row in frozen["documents"]}
        frozen_details = {
            row["chave"]: row for row in frozen["payload"]["document_details"]
        }
        registered = {
            str(pk)
            for pk in CycleEvent.objects.filter(
                cycle=cycle,
                type="ciencia_registrada",
                payload__proposal_id=str(proposal.pk),
            ).values_list("aggregate_id", flat=True)
        }
    for document in sources.fiscal_documents:
        revision = document.current_revision
        if (
            revision is None
            or document.family != "nfe"
            or document.client_role != "destinatario"
            or document.source != "captura"
            or document.provider != "focus"
            or document.environment != binding.environment
            or document.fiscal_state != "autorizada"
            or document.issue_date is None
            or not cycle.period_start <= document.issue_date <= cycle.period_end
            or len(document.document_key) != NFE_KEY_LENGTH
            or not document.document_key.isascii()
            or not document.document_key.isalnum()
        ):
            code = "fiscal_document_ineligible"
            raise BuildError(code)
        if not document.summary_only:
            pinned = frozen_documents.get(document.document_key)
            if (
                pinned is None
                or pinned["fiscal_revision_id"] not in registered
                or revision.source_namespace != "focus:nfe_recebidas"
                or document.role_verification != "confirmed"
            ):
                code = "fiscal_document_ineligible"
                raise BuildError(code)
            result.append(pinned)
            details.append(frozen_details[document.document_key])
            continue
        dates = CienciaDates.from_document(document)
        if dates is None:
            code = "fiscal_document_ineligible"
            raise BuildError(code)
        if proposing and now >= dates.admission_end:
            code = "ciencia_window_expired"
            raise BuildError(code)
        admission_ends.append(dates.admission_end)
        result.append(
            {
                "chave": document.document_key,
                "fiscal_revision_id": str(revision.pk),
                "semantic_digest": revision.semantic_digest,
                "environment": document.environment,
            }
        )
        details.append(
            {
                "chave": document.document_key,
                "issuer": document.counterpart_id,
                "issuer_name": document.counterpart_name,
                "value": str(document.total) if document.total is not None else None,
                "date": document.issue_date.isoformat(),
                "authorized_on": (
                    dates.authorized_on.isoformat() if dates.authorized_on else None
                ),
                "admission_deadline": dates.admission_deadline.isoformat(),
                "deadline_basis": dates.deadline_basis,
            }
        )
    expires_at = proposal.expires_at
    if proposing:
        expires_at = min(expires_at, now + timedelta(hours=72), max(admission_ends))
    return tuple(result), details, expires_at


def _recipients(
    sources: LiveSources, kind: ActionKind, authorities: dict[UUID, Authority]
) -> tuple[Recipient, ...]:
    result: list[Recipient] = []
    for contact in sources.contacts:
        if not contact.active:
            code = "recipient_ineligible"
            raise BuildError(code)
        channel, address = "email", contact.email
        if kind is ActionKind.CLIENT_PUBLICATION:
            membership = contact.membership
            if (
                membership is None
                or not membership.is_active
                or membership.client_id != contact.client_id
                or membership.user_id not in authorities
                or not authorities[membership.user_id].user.is_active
            ):
                code = "recipient_ineligible"
                raise BuildError(code)
            channel, address = "portal", str(membership.user_id)
        if not contact.channel_email_allowed:
            code = "recipient_ineligible"
            raise BuildError(code)
        try:
            validate_email(contact.email)
        except ValidationError as error:
            code = "recipient_ineligible"
            raise BuildError(code) from error
        if "\r" in contact.email or "\n" in contact.email:
            code = "recipient_ineligible"
            raise BuildError(code)
        result.append(
            {
                "role": "to",
                "contact_id": str(contact.pk),
                "channel": channel,
                "address": address,
            }
        )
        if kind is ActionKind.CLIENT_PUBLICATION:
            result.append(
                {
                    "role": "notice",
                    "contact_id": str(contact.pk),
                    "channel": "email",
                    "address": contact.email,
                }
            )
    return tuple(result)


def _documents(sources: LiveSources) -> tuple[DocumentEffect, ...]:
    reviews = {
        row.link_id: row
        for row in Review.objects.filter(
            link_id__in={link.pk for link in sources.links}
        )
    }
    intakes = {
        row.document_id: row
        for row in DocumentIntake.objects.filter(
            document_id__in={link.document_id for link in sources.links}
        )
    }
    result: list[DocumentEffect] = []
    for link in sources.links:
        intake = intakes.get(link.document_id)
        review = reviews.get(link.pk)
        if (
            intake is None
            or intake.state not in PORTAL_SERVABLE_STATES
            or link.review_decision != ReviewDecision.ACCEPTED
            or review is None
            or review.decision != ReviewDecision.ACCEPTED
            or review.document_sha256 != link.document.sha256
        ):
            code = "document_not_reviewed"
            raise BuildError(code)
        document = link.document
        result.append(
            {
                "document_id": str(document.pk),
                "link_id": str(link.pk),
                "link_revision": link.version,
                "sha256": document.sha256,
                "size": document.byte_size,
                "intake_state": intake.state,
                "scan_id": f"{intake.pk}:{intake.version}",
                "review_state": link.review_decision,
            }
        )
    return tuple(result)


def _money(sources: LiveSources, spec: ProposalInput) -> tuple[MonetaryEffect, ...]:
    if "money" not in BOUND_COLLECTIONS[spec.action_kind]:
        return ()
    documents = {link.pk: link.document_id for link in sources.links}
    result: list[MonetaryEffect] = []
    for selected in spec.money:
        document_id = documents[selected.link_id]
        fields = list(
            ExtractedField.objects.filter(
                document_id=document_id, name=selected.field_name
            ).order_by("-created_at", "-pk")
        )
        field = next((row for row in fields if row.origin == "staff"), None)
        if field is None:
            field = fields[0] if fields else None
        if field is None:
            code = "amount_unavailable"
            raise BuildError(code)
        try:
            amount = Decimal(field.value)
        except InvalidOperation as error:
            code = "amount_invalid"
            raise BuildError(code) from error
        result.append(
            MonetaryEffect(
                name=f"{document_id}:{selected.field_name}",
                amount=amount,
                currency=selected.currency,
                scale=selected.scale,
                rounding_rule=selected.rounding_rule,
            )
        )
    return tuple(result)


def _evidence(sources: LiveSources, spec: ProposalInput) -> tuple[EvidenceEffect, ...]:
    selected = set(spec.evidence_request_ids)
    result: list[EvidenceEffect] = []
    for request in sources.requests:
        if request.pk not in selected:
            continue
        decision = (
            Review.objects.filter(link__request=request)
            .order_by("-reviewed_at", "-pk")
            .first()
        )
        result.append(
            {
                "request_id": str(request.pk),
                "revision": request.version,
                "decision_id": str(decision.pk) if decision is not None else None,
            }
        )
    return tuple(result)


def _observations(sources: LiveSources) -> tuple[ObservationEffect, ...]:
    result: list[ObservationEffect] = []
    for row in sources.observations:
        if SourceObservation.objects.filter(
            supersedes=row,
            subject_ref_id=row.subject_ref_id,
            kind=row.kind,
            period=row.period,
        ).exists():
            code = "observation_superseded"
            raise BuildError(code)
        result.append(
            {
                "id": str(row.pk),
                "source_kind": row.source_kind,
                "status": row.verification_status,
                "observed_at": row.observed_at,
                "valid_until": (
                    row.observed_at + timedelta(days=7)
                    if row.source_kind == "official_api"
                    else None
                ),
            }
        )
    return tuple(result)


def definition_hash(version: PlaybookVersion) -> str:
    """Bind the same pinned definition bytes in approvals and evidence indexes."""
    steps: list[JSONValue] = [
        {
            "key": step.key,
            "position": step.position,
            "kind": step.kind,
            "label_ptbr": step.label_ptbr,
            "client_label_ptbr": step.client_label_ptbr,
            "depends_on": step.depends_on,
            "owner_rule": step.owner_rule,
            "due_rule_json": step.due_rule_json,
            "evidence_required": step.evidence_required,
            "client_visible": step.client_visible,
            "is_enabled": step.is_enabled,
        }
        for step in version.steps.order_by("key")
    ]
    definition: dict[str, JSONValue] = {
        "id": str(version.pk),
        "number": version.number,
        "applies_to": version.applies_to_json,
        "steps": steps,
    }
    return hashlib.sha256(canonicalize(definition)).hexdigest()


def _publication_payload(
    proposal: ActionProposal,
    spec: ProposalInput,
    tenant: Tenant,
    recipients: tuple[Recipient, ...],
) -> dict[str, JSONValue]:
    payload: dict[str, JSONValue] = {}
    from apps.delivery.outbox import portal_home_url  # noqa: PLC0415

    target_id = spec.withdraw_publication_id or proposal.pk
    url = f"{portal_home_url(tenant.slug)}publicacoes/{target_id}/"
    notice_subject = (
        "Publicação retirada pelo escritório"
        if spec.withdraw_publication_id
        else "Nova publicação no portal do cliente"
    )
    notice_body = f"{notice_subject}.\nAcesse o portal: {url}"
    notice: dict[str, JSONValue] = {
        "subject": notice_subject,
        "body": notice_body,
        "url": url,
        "account_id": smtp_account(),
        **freeze_mail(
            proposal,
            EmailMessage(
                subject=notice_subject,
                body=notice_body,
                from_email=settings.DEFAULT_FROM_EMAIL,
                to=sorted(
                    normalize_email(row["address"])
                    for row in recipients
                    if row["channel"] == "email"
                ),
            ),
        ),
    }
    payload["notice"] = notice
    if spec.supersedes_publication_id is not None:
        target = ClientPublication.objects.get(pk=spec.supersedes_publication_id)
        if target.state != PublicationState.PUBLISHED or (
            ClientPublication.objects.filter(supersedes=target)
            .exclude(proposal=proposal)
            .exists()
        ):
            code = "publication_unavailable"
            raise BuildError(code)
        payload["supersedes"] = {
            "publication_id": str(target.pk),
            "digest": target.publication_digest,
            "version": target.version,
        }
    if spec.withdraw_publication_id is not None:
        target = ClientPublication.objects.get(pk=spec.withdraw_publication_id)
        version = target.version
        if target.state == PublicationState.WITHDRAWN and proves(
            proposal.pk, ActionKind.CLIENT_PUBLICATION
        ):
            # This exact committed effect advanced the target once. Rebuild
            # its approved precondition while still rechecking every live
            # recipient, authority and source before the notice dispatch.
            version -= 1
        elif target.state != PublicationState.PUBLISHED:
            code = "publication_unavailable"
            raise BuildError(code)
        payload["withdrawal"] = {
            "publication_id": str(target.pk),
            "digest": target.publication_digest,
            "version": version,
        }
    return payload


def build_manifest(
    proposal: ActionProposal,
    spec: ProposalInput,
    context: ManifestContext,
) -> EffectManifestV1:
    """Build from the locked cut, keeping proposal identity, copy and times fixed."""
    cycle, tenant = context.cycle, context.tenant
    sources, authorities, now = context.sources, context.authorities, context.now
    sole = (
        not spec.reopen
        and spec.action_kind is not ActionKind.FISCAL_MANIFESTATION
        and tenant.allow_self_approval
        and active_staff_count(tenant.pk) == 1
    )
    policy: dict[str, JSONValue] = {
        "allow_self_approval": tenant.allow_self_approval,
        "quorum": tenant.approval_quorum,
        "separation_of_duties": not sole,
        "engagement_version": sources.engagement.version,
    }
    if sole:
        policy["roster_version"] = tenant.approval_roster_version
    payload: dict[str, JSONValue] = {
        "subject": spec.subject,
        "body": spec.body,
        "reason": spec.reason,
    }
    if spec.action_kind is ActionKind.CYCLE_COMPLETION:
        from apps.cycles.index_projection import source_digest  # noqa: PLC0415

        payload["completion_state"] = spec.completion_state
        payload["completion_reasons"] = dict(spec.completion_reasons)
        payload["completion_source_digest"] = source_digest(cycle)
        if spec.reopen:
            payload["reopen"] = {
                "generation_id": str(spec.generation_id),
                "affected_scope": [str(value) for value in spec.affected_scope],
            }
    recipients = _recipients(sources, spec.action_kind, authorities)
    if spec.action_kind is ActionKind.EMAIL_NOTICE:
        provider = "smtp"
        account_id = smtp_account()
        payload.update(
            freeze_mail(
                proposal,
                EmailMessage(
                    subject=spec.subject,
                    body=spec.body,
                    from_email=settings.DEFAULT_FROM_EMAIL,
                    to=sorted(normalize_email(row["address"]) for row in recipients),
                ),
            )
        )
    else:
        provider, account_id = "axorim", str(tenant.pk)
    if spec.action_kind is ActionKind.CLIENT_PUBLICATION:
        payload.update(_publication_payload(proposal, spec, tenant, recipients))
    authorization = authorities[proposal.initiator_id].snapshot(
        initiation_capability(spec.action_kind), client_id=cycle.client_id, now=now
    )
    destination: Destination = {
        "provider": provider,
        "account_id": account_id,
        "operation": spec.action_kind,
    }
    documents: tuple[DocumentEffect | FiscalDocumentEffect, ...] = _documents(sources)
    expires_at = proposal.expires_at
    fiscal = spec.action_kind is ActionKind.FISCAL_MANIFESTATION
    if fiscal:
        if sources.engagement.responsible_id is None:
            code = "ciencia_owner_missing"
            raise BuildError(code)
        binding = FISCAL_EFFECTS[spec.action_kind].bind(cycle, spec, now)
        documents, details, expires_at = _fiscal_documents(
            sources, cycle, binding, proposal, now
        )
        authorization["client_authority"] = binding.authority
        destination = binding.destination
        payload = {**binding.payload, "document_details": details}
    if context.fiscal_binding is not None:
        payload["fiscal_binding"] = context.fiscal_binding
    return EffectManifestV1(
        tenant_id=str(proposal.tenant_id),
        client_id=str(proposal.client_id),
        engagement_id=str(cycle.engagement_id),
        cycle_id=str(cycle.pk),
        cycle_revision=cycle.effect_revision,
        amendment=cycle.amendment,
        period_start=cycle.period_start,
        period_end=cycle.period_end + timedelta(days=1),
        playbook_version_id=str(cycle.playbook_version_id),
        playbook_hash=definition_hash(sources.definition),
        proposal_id=str(proposal.pk),
        proposal_revision=proposal.revision,
        business_intent_key=proposal.business_intent_key,
        action_kind=spec.action_kind,
        adapter_version="focus.ciencia.v1" if fiscal else "r1.1",
        confirmation_contract_version="focus.ciencia.readback.v1" if fiscal else "r1.1",
        initiator_id=str(proposal.initiator_id),
        destination=destination,
        payload=payload,
        recipients=recipients,
        money=_money(sources, spec),
        documents=documents,
        evidence=_evidence(sources, spec),
        observations=_observations(sources),
        tax_profile_versions=tuple(str(row.pk) for row in sources.profiles),
        policy={
            "id": str(tenant.pk),
            "version": tenant.approval_policy_version,
            "hash": hashlib.sha256(canonicalize(policy)).hexdigest(),
        },
        authorization=authorization,
        approval_rule={
            "required_capability": "actions.approve",
            "quorum": tenant.approval_quorum,
            "separation_of_duties": not sole,
        },
        not_before=proposal.not_before,
        expires_at=expires_at,
    )
