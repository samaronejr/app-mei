"""Route minimized SERPRO failures to owned client or firm work."""

from datetime import date, datetime
from http import HTTPStatus
from typing import Final
from uuid import UUID

from django.conf import settings
from django.db import IntegrityError, transaction
from django.db import connection as db_connection
from django.db.models import Exists, OuterRef, QuerySet
from django.utils import timezone

from apps.audit.services import ObjectRef, record_event
from apps.core.flags import tenant_has
from apps.cycles.openers import fallback_owner
from apps.cycles.services.exceptions import ExceptionReason
from apps.integrations.authority import (
    OPERATION_REQUIREMENTS,
    Problem,
    raise_problem,
    record_authority_denial,
)
from apps.integrations.call_contracts import CallResult
from apps.integrations.call_models import (
    CallState,
    FirmProviderCall,
    FirmProviderCallAttempt,
    ProviderCall,
)
from apps.integrations.call_state import share_controls
from apps.integrations.models import (
    AUTHORITY_CATALOG,
    CODE_NOT_REQUIRED,
    ClientProviderLink,
    FirmAuthorization,
    FirmAuthorizationStatus,
    ProviderConnection,
)
from apps.integrations.operator_alerts import hold_serpro
from apps.integrations.serpro.denials import (
    CAUSES,
    FIRM_DENIAL_CODES,
    PLATFORM_CAUSES,
    DenialCause,
    denial_cause,
)
from apps.integrations.serpro.models import ACTIVE_STATES, FirmIntegrationIssue
from apps.integrations.serpro.reauthentication import COMPLETE_401
from apps.integrations.serpro.termo_state import termo_head, termo_in_force
from apps.tenants.models import Tenant

AUTH_FAILED: Final = "autenticacao_serpro_recusada"
PROC_MISSING: Final = "autorizacao_procurador_ausente"
# A firm block that refused a call and has cleared since it was recorded.
CLEARED_PREFIX: Final = "encerrado-"
# Admission refusals: the client's own absence, or one with no recorded cause.
CLIENT_ABSENT: Final = "autorizacao_ausente"
ADMISSION_REFUSED: Final = "admissao_recusada"
# Firm blocks, named when admission refuses: the termo, or the 403 behind the issue.
TERMO_NOT_IN_FORCE: Final = "termo_nao_vigente"
BLOCK_PREFIX: Final = "bloqueio-"
# Identities of a recorded firm block: the issue, or the termo at a version.
ISSUE_PREFIX: Final = "pendencia-"
# Frozen in place of a 403 number when the issue cited no 403 at refusal time.
NO_DENIAL: Final = "000"
TERMO_PREFIX: Final = f"{TERMO_NOT_IN_FORCE}-v"
UNCERTAIN: Final = "chamada_provedor_incerta"
IN_FLIGHT: Final = frozenset(
    {
        CallState.QUEUED,
        CallState.RESERVED,
        CallState.CLAIMED,
        CallState.STARTED,
        CallState.RETRY,
    }
)
REASONS: Final = {
    AUTH_FAILED: ExceptionReason(
        "Confira as credenciais do SERPRO. A segunda recusa de autenticacao "
        "encerrou a chamada; nenhuma terceira tentativa foi enviada.",
        label="autenticacao SERPRO recusada",
    ),
    PROC_MISSING: ExceptionReason(
        "Confira a validade do termo assinado do escritorio e reenvie-o pelo "
        "fluxo de autorizacao antes de retomar as consultas.",
        label="autorizacao do procurador ausente",
    ),
}


def own_recorded_denial(
    call: ProviderCall, result: CallResult, dispatched_at: datetime
) -> None:
    """Route a billed SERPRO 403 to the owner its reason code names (A6), once.

    A second definitive 401 opens `autenticacao_serpro_recusada` (C3), never a first.
    Finalization and journal restore call this in the transaction that records
    the call's result, exactly when they settle a newly observed one, so the owner
    record commits with the receipt or not at all: a worker stopped right after
    finalizing has already owned it, and no post-call hook, redelivery or later
    settlement writes it again, so none undoes a repair made since (AXRM-045).
    Finalization owns a late 403 no result was recorded for, too (C4).
    It runs before the budget settles, so the owner rows precede the budget lock
    (review :2145); claim() only reads them. Only the client-procuracao codes touch a
    client's authority (and only for a service that needs one); a firm-termo code
    opens the firm issue, which already refuses that firm's calls at admission;
    a platform code holds SERPRO for every tenant and raises one operator alert;
    a provider failure or an unknown code changes nothing here. A decision on the
    owner row recorded after `dispatched_at`, the 403's dispatch start, stands (C2).
    """
    if call.provider != "serpro":
        return
    if result.http_status == 401 and call.attempts == 2:  # noqa: PLR2004
        # It shares the client before the cycle (review :2306, :3398).
        raise_problem(
            call.client,
            Problem(
                AUTH_FAILED,
                call.pk,
                review_on=timezone.localdate(),
                service=call.operation,
            ),
        )
    if result.state != CallState.DENIED:
        return
    cause = denial_cause(result.provider_code)
    service = OPERATION_REQUIREMENTS[call.operation].service
    if (
        cause == DenialCause.PROCURACAO_CLIENTE
        and service is not None
        and AUTHORITY_CATALOG[service][1] != CODE_NOT_REQUIRED
    ):
        record_authority_denial(
            call.client,
            call.operation,
            source_call_ref=str(call.pk),
            http_status=403,
            dispatched_at=dispatched_at,
        )
    elif cause == DenialCause.TERMO_ESCRITORIO:
        if not _accepted_since(call.link.connection_id, dispatched_at):
            own_firm_condition(call.link.connection, PROC_MISSING, [str(call.pk)])
    elif cause in PLATFORM_CAUSES:
        hold_serpro(cause, result.provider_code, dispatched_at=dispatched_at)


def _accepted_since(connection_id: UUID, dispatched_at: datetime) -> bool:
    """Whether the latest termo outcome is an acceptance after `dispatched_at`."""
    head = termo_head(connection_id)
    return (
        head is not None
        and head.status == FirmAuthorizationStatus.ACEITO
        and head.created_at > dispatched_at
    )


def _cited(refs: list[str]) -> list[UUID]:
    cited = []
    for ref in refs:
        try:
            cited.append(UUID(ref))
        except ValueError:
            continue
    return cited


def firm_block(connection: ProviderConnection) -> str:
    """Name the firm's block by its identity, or '' when there is none.

    The open firm issue by its id (`pendencia-<id>`), else the termo not in force
    at this connection version (`termo_nao_vigente-v<version>`): a later block of
    the same kind is a different blocker, never this one (AXRM-045).
    """
    issue = (
        FirmIntegrationIssue.objects.filter(
            connection_id=connection.pk, reason=PROC_MISSING, state__in=ACTIVE_STATES
        )
        .order_by("created_at", "pk")
        .first()
    )
    if issue is not None:
        # Frozen now: the 403 behind the issue when this refusal happened.
        code = issue_denial_code(str(issue.pk))
        number = code.rsplit("-", 1)[-1] if code else NO_DENIAL
        return f"{ISSUE_PREFIX}{issue.pk}-{number}"
    if not termo_in_force(connection.pk, timezone.localdate()):
        return f"{TERMO_PREFIX}{connection.version}"
    return ""


def issue_denial_code(issue_id: str) -> str:
    """Return the first firm-side 403 the issue cites, in citation order, or ''.

    A cited ref may be any call that can open the issue: a client page or a firm
    SP-TERMO call. A document or termo ref carries no 403 (AXRM-045).
    """
    issue = FirmIntegrationIssue.objects.filter(pk__in=_cited([issue_id])).first()
    if issue is None:
        return ""
    refs = _cited(issue.evidence_refs)
    codes = {
        **dict(
            FirmProviderCall.objects.filter(
                pk__in=refs, provider_code__in=FIRM_DENIAL_CODES
            ).values_list("pk", "provider_code")
        ),
        **dict(
            ProviderCall.objects.filter(
                pk__in=refs, provider_code__in=FIRM_DENIAL_CODES
            ).values_list("pk", "provider_code")
        ),
    }
    return next((codes[ref] for ref in refs if ref in codes), "")


def frozen_code(reason: str) -> str:
    """Return the 403 code a refusal froze when it was recorded, or ''."""
    number = reason.removeprefix(ISSUE_PREFIX)[37:]
    if number == NO_DENIAL:
        return ""
    return (
        next((code for code in CAUSES if code.endswith(f"-{number}")), "")
        if number
        else ""
    )


def block_holds(reason: str, connection: ProviderConnection) -> bool:
    """Whether the specific blocker a refusal recorded still holds.

    That issue still open, or the termo still not in force at that same version.
    A code recorded without an identity (an older one) never holds unless proven.
    """
    if reason.startswith(ISSUE_PREFIX):
        return issue_identity(reason) in open_issues([reason])
    if reason.startswith(TERMO_PREFIX):
        version = reason.removeprefix(TERMO_PREFIX)
        return (
            version.isdigit()
            and connection.version == int(version)
            and not termo_in_force(connection.pk, timezone.localdate())
        )
    return False


def issue_identity(reason: str) -> str:
    """Return the issue id a `pendencia-<id>-<403>` reason recorded."""
    return reason.removeprefix(ISSUE_PREFIX)[:36]


def open_issues(reasons: list[str]) -> frozenset[str]:
    """Return which of these recorded issues are still open, in one read."""
    cited = _cited([issue_identity(reason) for reason in reasons])
    return frozenset(
        str(pk)
        for pk in FirmIntegrationIssue.objects.filter(
            pk__in=cited, state__in=ACTIVE_STATES
        ).values_list("pk", flat=True)
    )


def firm_reason(reason: str) -> bool:
    """Whether a recorded refusal reason names a firm block (with or without id)."""
    return reason in {PROC_MISSING, TERMO_NOT_IN_FORCE} or reason.startswith(
        (ISSUE_PREFIX, TERMO_PREFIX, BLOCK_PREFIX)
    )


def refusal_cause(reason: str, connection: ProviderConnection) -> str:
    """Classify an admission refusal by the cause recorded when it happened.

    '' only for the client's own absent authority. A firm refusal keeps the
    blocker it named while that one holds; once it has cleared it is
    `encerrado-<blocker>`. A refusal with no firm or client cause is never the
    client's (AXRM-045).
    """
    if reason == CLIENT_ABSENT:
        return ""
    if firm_reason(reason):
        return (
            reason if block_holds(reason, connection) else f"{CLEARED_PREFIX}{reason}"
        )
    return ADMISSION_REFUSED


def _active_issue(connection_id: UUID, reason: str) -> FirmIntegrationIssue | None:
    return (
        FirmIntegrationIssue.objects.select_for_update()
        .filter(connection_id=connection_id, reason=reason, state__in=ACTIVE_STATES)
        .first()
    )


def _converge(
    tenant_id: UUID,
    connection_id: UUID,
    reason: str,
    references: list[str],
    call: FirmProviderCall | None = None,
) -> None:
    """Open one active issue per connection and reason, or extend its evidence.

    A concurrent opener that commits first wins the partial unique index, and the
    loser joins that row, so the owned work converges instead of duplicating.
    """
    issue = _active_issue(connection_id, reason)
    if issue is None:
        owner = fallback_owner(tenant_id)
        if owner is None:
            return
        try:
            with transaction.atomic():
                issue = FirmIntegrationIssue.objects.create(
                    tenant_id=tenant_id,
                    connection_id=connection_id,
                    call=call,
                    reason=reason,
                    owner=owner,
                    review_on=timezone.localdate(),
                    evidence_refs=references,
                )
        except IntegrityError:
            issue = _active_issue(connection_id, reason)
            if issue is None:
                raise
        else:
            metadata: dict[str, object] = {"reason": reason}
            if call is not None:
                metadata["call"] = str(call.pk)
            record_event(
                action="integrations.firm_issue_opened",
                tenant_id=tenant_id,
                obj=ObjectRef("FirmIntegrationIssue", str(issue.pk)),
                metadata=metadata,
            )
            return
    additions = [value for value in references if value not in issue.evidence_refs]
    if additions:
        issue.evidence_refs = [*issue.evidence_refs, *additions]
        issue.version += 1
        issue.updated_at = timezone.now()
        issue.save(update_fields=["evidence_refs", "version", "updated_at"])


def own_firm_condition(
    connection: ProviderConnection, reason: str, references: list[str]
) -> None:
    """Own expiry or a missing cached authorization even before a firm call exists."""
    _converge(connection.tenant_id, connection.pk, reason, references)


def own_firm_result(call: FirmProviderCall) -> None:
    """Converge on firm-owned recovery without a client column or hidden dummy row."""
    reason = ""
    if call.state == CallState.UNCERTAIN:
        if not call.attempts:
            return
        # The controls serialize the owner with acceptance. A later submission,
        # not merely a later reply to an older one, supersedes this uncertainty.
        head = termo_head(call.connection_id)
        if (
            head is not None
            and head.status == FirmAuthorizationStatus.ACEITO
            and head.submitted_at > call.authorization.submitted_at
        ):
            return
        reason = UNCERTAIN
    elif call.http_status == 401 and call.attempts == 2:  # noqa: PLR2004
        reason = AUTH_FAILED
    else:
        own_firm_denial(call, call.provider_code)
    if not reason:
        return
    _converge(call.tenant_id, call.connection_id, reason, [str(call.pk)], call)


def own_firm_denial(call: FirmProviderCall, code: str) -> None:
    """Own a firm call's 403 by its cause, finalized or late (C4).

    A platform 403 holds SERPRO for every tenant, a termo 403 opens the firm issue;
    either keeps a decision recorded after the call's dispatch start (C2).
    """
    if code not in FIRM_DENIAL_CODES:
        return
    cause = denial_cause(code)
    dispatched_at = call.dispatch_started_at or timezone.now()
    if cause in PLATFORM_CAUSES:
        hold_serpro(cause, code, dispatched_at=dispatched_at)
    elif not _accepted_since(call.connection_id, dispatched_at):
        _converge(
            call.tenant_id, call.connection_id, PROC_MISSING, [str(call.pk)], call
        )


def _settled(submission: FirmAuthorization) -> bool:
    return (
        FirmAuthorization.objects.filter(
            signed_document_id=submission.signed_document_id,
            submitted_at=submission.submitted_at,
        )
        .exclude(status=FirmAuthorizationStatus.ENVIADO)
        .exists()
    )


def _sent_termo_calls(connection_id: UUID) -> QuerySet[FirmProviderCall]:
    """Sent calls without a complete 401 on their last started attempt.

    A later unsent submission must not hide one that was sent. A complete 401
    settles its own attempt only; a late observation does not prove the outcome.
    """
    complete_401 = FirmProviderCallAttempt.objects.filter(
        call_id=OuterRef("pk"),
        attempt_number=OuterRef("attempts"),
        observation="result",
        outcome=CallState.FAILED,
        http_status=HTTPStatus.UNAUTHORIZED,
        provider_code=COMPLETE_401,
    )
    return FirmProviderCall.objects.filter(
        connection_id=connection_id, attempts__gt=0
    ).exclude(Exists(complete_401))


def resolve_termo_issues(connection_id: UUID, accepted: FirmAuthorization) -> None:
    """Under the acceptance's connection lock, close missing and superseded work."""
    for reason in (PROC_MISSING, UNCERTAIN):
        issue = _active_issue(connection_id, reason)
        if issue is None:
            continue
        if reason == UNCERTAIN:
            supporting = (
                _sent_termo_calls(connection_id)
                .filter(
                    pk__in=_cited(issue.evidence_refs),
                    authorization__submitted_at__gte=accepted.submitted_at,
                )
                .select_related("authorization")
            )
            if any(not _settled(call.authorization) for call in supporting):
                continue
        issue.state = "resolvida"
        issue.version += 1
        issue.updated_at = timezone.now()
        issue.save(update_fields=["state", "version", "updated_at"])
        record_event(
            action="integrations.firm_issue_resolved",
            tenant_id=accepted.tenant_id,
            obj=ObjectRef("FirmIntegrationIssue", str(issue.pk)),
            metadata={"authorization": str(accepted.pk)},
        )


def _unsettled_submissions(
    connection_id: UUID, head: FirmAuthorization | None
) -> list[FirmProviderCall]:
    """Sent submissions that never settled, even with an older termo in force."""
    calls = (
        _sent_termo_calls(connection_id)
        .select_related("authorization")
        .order_by("authorization__submitted_at", "pk")
    )
    if head is not None:
        calls = calls.filter(authorization__submitted_at__gte=head.submitted_at)
    now = timezone.now()
    return [
        call
        for call in calls
        if not (
            call.state in IN_FLIGHT
            and (call.lease_until is None or call.lease_until > now)
        )
        and not _settled(call.authorization)
    ]


def evaluate_termo_conditions(tenant: Tenant, today: date) -> None:
    """Own a missing, refused or expired termo on each live SERPRO connection in use."""
    if not tenant_has(tenant.pk, "federal_checks"):
        return
    connections = ProviderConnection.objects.filter(
        tenant=tenant,
        provider="serpro",
        environment=settings.SERPRO_ENVIRONMENT,
        status="ativa",
    ).order_by("pk")
    for connection in connections:
        share_controls(tenant.pk, connection.pk, None)
        head = termo_head(connection.pk)
        unsettled = _unsettled_submissions(connection.pk, head)
        if unsettled:
            # Protect the issue's cited FK parent before either issue (4 before 8/11).
            with db_connection.cursor() as cursor:
                cursor.execute(
                    "SELECT 1 FROM integrations_firmprovidercall WHERE id = %s"
                    " FOR KEY SHARE",
                    [unsettled[0].pk],
                )
        in_use = ClientProviderLink.objects.filter(
            connection=connection, status="ativa", disablement_state="ativa"
        ).exists()
        if in_use and not termo_in_force(connection.pk, today):
            own_firm_condition(connection, PROC_MISSING, [str(head.pk)] if head else [])
        if unsettled:
            _converge(
                connection.tenant_id,
                connection.pk,
                UNCERTAIN,
                [str(call.pk) for call in unsettled],
                unsettled[0],
            )
