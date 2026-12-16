"""Database-only admission locks and uncertainty work for provider calls."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum, auto
from typing import TYPE_CHECKING
from uuid import UUID

from django.conf import settings
from django.db import IntegrityError, connection, transaction
from django.utils import timezone

from apps.audit.services import ObjectRef, record_event
from apps.core.flags import tenant_row_has
from apps.integrations.authority import client_owner, lock_client
from apps.integrations.budget_alerts import refused
from apps.integrations.budget_models import ProviderReservation
from apps.integrations.budget_pricing import BudgetDeniedError
from apps.integrations.budget_settlement import quarantine, release
from apps.integrations.call_contracts import (
    CLAIM_SITE,
    MAX_ATTEMPTS,
    PRE_DISPATCH_LIMIT,
    AdmissionDeniedError,
    AdmissionPolicy,
    Claim,
    Operation,
    VersionMovedError,
    operation_for,
)
from apps.integrations.call_models import CallState, ProviderCall
from apps.integrations.models import (
    ACTIVE_ISSUE_STATES,
    ClientProviderLink,
    IntegrationIssue,
    IssueReason,
    IssueState,
    ProviderConnection,
)
from apps.integrations.operator_alerts import serpro_held
from apps.tenants.models import Tenant

if TYPE_CHECKING:
    from django.db.models import QuerySet


class Disposition(StrEnum):
    """What the locked call permits, independent of its consumer."""

    ABSENT = "absent"
    BUSY = "busy"
    LIVE = "live"
    PENDING = auto()
    SETTLED = "settled"
    ABANDONED_UNSENT = "abandoned_unsent"
    AMBIGUOUS_SENT = "ambiguous_sent"
    HELD = "held"
    READY = "ready"
    STALE = "stale"
    DEFERRED = "deferred"


@dataclass(frozen=True)
class Disposed:
    """The decision, locked row if found, and any recorded refusal."""

    kind: Disposition
    call: ProviderCall | None = None
    refusal: AdmissionDeniedError | None = None


def current_epoch() -> int:
    """Read the platform epoch through the runtime-only initialization function."""
    with connection.cursor() as cursor:
        cursor.execute("SELECT integrations_current_provider_epoch()")
        return int(cursor.fetchone()[0])


def lock_controls(tenant_id: UUID, link_id: UUID) -> tuple[Tenant, ClientProviderLink]:
    """Take the controls for reservation, claims and dispatch-start commits.

    One order for every caller (AXRM-045, review :2145): tenant, connection, link,
    call rows, the consumer's report or query, client, work rows, firm issue,
    platform hold, the budget last, then uncertainty issues. Budget alerts and daily
    guide settlements run after commit (K5, K11). The controls are foreign-key parents
    that act as mutexes, so they are locked FOR NO KEY UPDATE: a child insert's
    KEY SHARE never waits on them. The finalizers take them FOR SHARE.
    """
    # PLATFORM_QUERY_OK: lock exactly the explicit tenant's feature entitlement.
    # Existing link writers append audit rows whose tenant FK needs KEY SHARE.
    tenant = Tenant.objects.select_for_update(no_key=True).get(pk=tenant_id)
    connection_id = ClientProviderLink.objects.values_list(
        "connection_id", flat=True
    ).get(pk=link_id)
    provider = ProviderConnection.objects.select_for_update(no_key=True).get(
        pk=connection_id
    )
    link = ClientProviderLink.objects.select_for_update(no_key=True).get(pk=link_id)
    link.connection = provider
    return tenant, link


def share_controls(tenant_id: UUID, connection_id: UUID, link_id: UUID | None) -> None:
    """Take the controls FOR SHARE, in `lock_controls`' order (review :2145).

    SHARE waits for the firm's admissions but never for another finalization.
    A firm call has no link.
    """
    with connection.cursor() as cursor:
        # PLATFORM_QUERY_OK: share exactly the explicit tenant's entitlement row.
        cursor.execute(
            "SELECT 1 FROM tenants_tenant WHERE id = %s FOR SHARE", [tenant_id]
        )
        cursor.execute(
            "SELECT 1 FROM integrations_providerconnection WHERE id = %s FOR SHARE",
            [connection_id],
        )
        if link_id is not None:
            cursor.execute(
                "SELECT 1 FROM integrations_clientproviderlink WHERE id = %s FOR SHARE",
                [link_id],
            )


def dispose(
    tenant_id: UUID, call_id: UUID, *, site: str = "", ticket: Claim | None = None
) -> Disposed:
    """Take controls, then classify the locked call; admit only at a writer.

    PENDING permits neither a send nor an ending on its own.
    """
    rows = ProviderCall.objects.filter(tenant_id=tenant_id, pk=call_id)
    if ticket is not None:
        rows = rows.filter(client_id=ticket.client_id)
    link_id = rows.values_list("link_id", flat=True).first()
    if link_id is None:
        return Disposed(Disposition.ABSENT)
    tenant, link = lock_controls(tenant_id, link_id)
    call = rows.select_for_update(skip_locked=True).first()
    if call is None:
        return Disposed(Disposition.BUSY)
    call.link = link
    kind = _lease_disposition(call, ticket)
    if kind != Disposition.READY or not site:
        return Disposed(kind, call)
    if site == CLAIM_SITE and (
        call.next_attempt_at > timezone.now() or call.attempts >= MAX_ATTEMPTS
    ):
        return Disposed(Disposition.DEFERRED, call)
    return _admit_disposition(call, tenant, site)


def _lease_disposition(call: ProviderCall, ticket: Claim | None) -> Disposition:
    if ticket is not None and (
        (call.fence, call.lease_owner, call.execution_epoch)
        != (ticket.fence, ticket.owner, ticket.execution_epoch)
        or current_epoch() != ticket.execution_epoch
        or call.state != CallState.CLAIMED
        or call.dispatch_started_at is not None
    ):
        return Disposition.STALE
    if call.state in {CallState.CLAIMED, CallState.STARTED}:
        lease = call.lease_until
        if (lease is None and ticket is not None) or (
            lease is not None and lease <= timezone.now()
        ):
            if call.state == CallState.CLAIMED and call.dispatch_started_at is None:
                return _recover_unsent(call)
            uncertain(call)
            return Disposition.AMBIGUOUS_SENT
        return Disposition.READY if ticket is not None else Disposition.LIVE
    if call.state in {CallState.RESERVED, CallState.RETRY}:
        return Disposition.READY
    kind = Disposition.SETTLED
    if call.state in {CallState.WAITING, CallState.QUEUED}:
        kind = Disposition.PENDING
    elif call.state == CallState.UNCERTAIN:
        kind = Disposition.AMBIGUOUS_SENT
    return kind


def _recover_unsent(call: ProviderCall) -> Disposition:
    """Count and revoke the locked grant without consuming a transmission."""
    call.abandoned_leases += 1
    settled = call.abandoned_leases >= MAX_ATTEMPTS
    owner = operation_for(call.operation).unsent_owner
    if settled and owner is not None:
        owner(call)  # its work rows before the budget (review :2145, :5830)
    release(call)
    now = timezone.now()
    if settled:
        call.state = CallState.FAILED
        call.provider_code = PRE_DISPATCH_LIMIT
        call.finalized_at = now
    else:
        call.state = CallState.RETRY if call.attempts else CallState.RESERVED
    call.fence += 1
    call.lease_owner = call.lease_until = None
    call.version += 1
    call.updated_at = now
    call.save()
    return Disposition.SETTLED if settled else Disposition.ABANDONED_UNSENT


def _admit_disposition(call: ProviderCall, tenant: Tenant, site: str) -> Disposed:
    operation = operation_for(call.operation)
    claim = site == CLAIM_SITE
    admission = None if claim else transaction.savepoint()
    try:
        admit(call, tenant, operation)
        if (
            claim
            and operation.journaled
            and (
                call.state == CallState.RETRY
                or (
                    call.abandoned_leases
                    and ProviderReservation.objects.filter(
                        call=call, attempt_number=call.attempts + 1, state="released"
                    ).exists()
                )
            )
        ):
            reservation = operation.policy.reserve(call)
            call.reserved_microbrl = reservation.microbrl
            call.tariff_revision = reservation.tariff_revision
    except AdmissionDeniedError as error:
        retry = call.state == CallState.RETRY if claim else call.attempts > 0
        error.at(site, retry=retry, call_id=call.pk)
        permanent = isinstance(error, VersionMovedError)
        if claim and not permanent and not isinstance(error, BudgetDeniedError):
            raise  # A reversible claim veto still rolls back.
        record_refusal(call, error)
        return Disposed(
            Disposition.HELD if permanent else Disposition.DEFERRED, call, error
        )
    # Policy/authority locks may have blocked past the dispatch lease deadline.
    # Undo them, the budget's too, before the bound's owner (review :5830).
    if admission is not None and (
        call.lease_until is None or call.lease_until <= timezone.now()
    ):
        transaction.savepoint_rollback(admission)
        return Disposed(_recover_unsent(call), call)
    return Disposed(Disposition.READY, call)


def admit(call: ProviderCall, tenant: Tenant, operation: Operation) -> None:
    """Recheck closed defaults and mandatory live policy under the control locks."""
    link = call.link
    provider = link.connection
    if (
        settings.PROVIDERS_PAUSED
        or getattr(settings, f"{call.provider.upper()}_PAUSED")
        or (call.provider == "serpro" and serpro_held())
        or not tenant.is_active
        or not tenant_row_has(tenant, operation.feature)
        or provider.status != "ativa"
        or link.status != "ativa"
        or link.disablement_state != "ativa"
        or call.environment != getattr(settings, f"{call.provider.upper()}_ENVIRONMENT")
        or (call.environment == "producao" and not settings.PROVIDER_REAL_DATA_APPROVED)
    ):
        raise AdmissionDeniedError(CallState.PAUSED)
    if (
        provider.provider != operation.provider
        or call.operation_revision != operation.revision
        or call.connection_version != provider.version
        or call.link_version != link.version
        or call.credential_generation != link.credential_generation
        or (
            operation.feature == "document_capture"
            and link.credential_state not in {"ativa", "vencendo"}
        )
    ):
        reason = _moved_cause(operation.policy, call)
        raise VersionMovedError(CallState.AUTHORITY, reason=reason)
    if not operation.policy.authorize(call):
        raise AdmissionDeniedError(CallState.AUTHORITY)


def record_refusal(call: ProviderCall, error: AdmissionDeniedError) -> None:
    """Record an admission refusal on the call and release its reservation.

    One handling for claim and dispatch: a refused call is never left reserved,
    and the cause the refusal names stays with it (AXRM-045).
    """
    release(call)
    if isinstance(error, BudgetDeniedError):
        call.state = CallState.QUOTA
        call.provider_code = error.reason
        refused(call)
    else:
        call.state = (
            CallState.PAUSED if str(error) == CallState.PAUSED else CallState.AUTHORITY
        )
        # The cause as it stood when refused, durable with the refusal.
        call.provider_code = error.reason
    call.version += 1
    call.save()


def _moved_cause(policy: AdmissionPolicy, call: ProviderCall) -> str:
    """Name the blocker a call meets now, once its versions moved after reservation.

    A moved version is no cause in itself, and the call is refused with its
    reservation released whatever the re-read does: it may only choose the cause.
    The re-read's savepoint is always rolled back, so it keeps no write and no
    lock; a wait, a deferral or an error names none.
    """
    try:
        with transaction.atomic():
            cause = _probe(policy, call)
            # Whatever the re-read wrote or locked, its savepoint never survives.
            transaction.set_rollback(True)
    except Exception:  # noqa: BLE001 - the refusal stands whatever the re-read does
        return ""
    return cause


def _probe(policy: AdmissionPolicy, call: ProviderCall) -> str:
    """Name the authority cause the policy reports now, or none."""
    try:
        policy.authority(call)
    except AdmissionDeniedError as refused:
        return refused.reason if str(refused) == CallState.AUTHORITY else ""
    return ""


def uncertain(call: ProviderCall) -> None:
    """Quarantine an ambiguous attempt; never release its maximum exposure."""
    lock_client(call.client_id, share=True)
    quarantine(call)
    call.state = CallState.UNCERTAIN
    call.version += 1
    call.updated_at = timezone.now()
    call.save()
    _own_uncertainty(call)


def _active_uncertainty(call: ProviderCall) -> QuerySet[IntegrationIssue]:
    return IntegrationIssue.objects.select_for_update().filter(
        client_id=call.client_id,
        reason=IssueReason.CHAMADA_PROVEDOR_INCERTA,
        service=call.operation,
        state__in=ACTIVE_ISSUE_STATES,
    )


def resolve_uncertainty(call: ProviderCall) -> None:
    """Close proven, bound work after settlement, retaining its evidence history."""
    ref = str(call.pk)
    issue = _active_uncertainty(call).filter(evidence_refs__contains=[ref]).first()
    if issue is None:
        return
    refs = set(issue.evidence_refs) - {ref}
    try:
        ids = [UUID(other) for other in refs]
    except ValueError:
        return
    resolved = ProviderCall.objects.filter(
        pk__in=ids, client_id=call.client_id, operation=call.operation
    ).exclude(state=CallState.UNCERTAIN)
    if refs and resolved.count() != len(refs):
        return
    issue.state = IssueState.RESOLVIDA
    issue.version += 1
    issue.updated_at = timezone.now()
    issue.save(update_fields=["state", "version", "updated_at"])
    record_event(
        action="integrations.issue_resolved",
        tenant_id=call.tenant_id,
        obj=ObjectRef("IntegrationIssue", str(issue.pk)),
        metadata={"reason": issue.reason, "service": issue.service, "call_ref": ref},
    )


def _own_uncertainty(call: ProviderCall) -> None:
    """Converge on AXRM-008's one active issue per client, reason and operation.

    An issue already being handled (`em_tratamento`) absorbs the call, and every
    uncertain call stays discoverable in `evidence_refs`. Without any owner the call
    stays quarantined but no unowned issue is opened (AXRM-008's rule).
    """
    active = _active_uncertainty(call)
    issue = active.first()
    if issue is None:
        owner = client_owner(call.client)
        if owner is None:
            return
        try:
            with transaction.atomic():
                issue = IntegrationIssue.objects.create(
                    tenant_id=call.tenant_id,
                    client_id=call.client_id,
                    reason=IssueReason.CHAMADA_PROVEDOR_INCERTA,
                    service=call.operation,
                    link_id=call.link_id,
                    owner=owner,
                    review_on=timezone.localdate(),
                    evidence_refs=[str(call.pk)],
                )
        except IntegrityError:
            # A concurrent opener committed the active row first: join it.
            issue = active.get()
        else:
            record_event(
                action="integrations.issue_opened",
                tenant_id=call.tenant_id,
                obj=ObjectRef("IntegrationIssue", str(issue.pk)),
                metadata={"reason": issue.reason, "service": issue.service},
            )
            return
    if str(call.pk) not in issue.evidence_refs:
        issue.evidence_refs = [*issue.evidence_refs, str(call.pk)]
        issue.version += 1
        issue.updated_at = timezone.now()
        issue.save(update_fields=["evidence_refs", "version", "updated_at"])
