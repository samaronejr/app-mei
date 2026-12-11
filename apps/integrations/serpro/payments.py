"""Consult federal payments page by page and request one receipt per payment.

AXRM-015 (plan todo 15; A6 SP-PAG/SP-COMP, A7.4, INV-R4/R5/R7). A `PaymentQuery`
is the consultation the firm sees; every page is one ordinary protocol call
(reserve -> claim -> perform, I/O outside any transaction) whose finalized result
becomes todo 14's per-call `FederalConsultation` receipt. Rules:

* Paging stops at the first page with fewer than 100 documents and never sends an
  eleventh page; ten full pages end as `falha` (`limite_de_paginas`), never as a
  complete answer.
* A budget refusal on the first page is `cota_esgotada`; on a later page the
  consultation is `falha` with the pages already fetched kept (their payments stay).
* A complete 403 is billed and never retried; its reason code names its owner
  (AXRM-045). Only a client-procuracao code records `ausente_detectada` (todo 8)
  and ends `sem_procuracao`, so admission refuses the client's next call until the
  authority is declared and verified again; a firm-termo, platform or provider
  failure code ends `falha` and an unknown code `incerto`, demoting nothing.
* Nothing here infers non-payment: an empty answer is a `nada_localizado` receipt.
* The runner about to pay for a page takes the consultation's settlement lease
  first and renews it on every later page; while it is live (database time) any
  other runner yields without writing, and `integrations.0008` refuses such a
  write outright. Every runner also holds a session lock on its own database
  connection while it runs; only once the lease has run out AND that connection
  is gone (the owner died, `integrations.0009`) may a redelivered runner take over
  and resume, never re-fetching a page another runner paid for. A runner merely
  stalled past its lease keeps its consultation and the page it paid for.
* A paid page is kept (`PaymentPage`) in the very transaction that finalizes its
  call as paid, before any lock is released. Whichever runner settles the
  consultation next, the payer or one that took over (its owner's session looked
  gone, or it really died), adopts the kept page: it is never lost to `incerto`
  and never paid for again. A kept page is deleted once applied or once its
  consultation ends; the daily sweep removes anything left after PAGE_RETENTION.
  Session liveness is not what prevents a second payment (the page call's own
  fenced claim and the page predicate do); it only spares a live owner from
  being displaced, and a wrong verdict now costs a handoff, never a page.
* A page reserved but never claimed is cancelled and its reservation released as
  soon as the consultation is final, so no abandoned page holds the firm's cap.
"""

from __future__ import annotations

import hashlib
from contextlib import contextmanager
from datetime import timedelta
from logging import getLogger
from typing import TYPE_CHECKING, Final, cast
from uuid import uuid4

from django.conf import settings
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import (
    IntegrityError,
    InterfaceError,
    OperationalError,
    connection,
    transaction,
)
from django.db.models import BooleanField, Func, Q
from django.db.models.functions import Now
from django.utils import timezone

from apps.accounts.models import User
from apps.audit.services import ObjectRef, record_event
from apps.authz.objects import load_visible_client
from apps.authz.services import can
from apps.core.flags import tenant_has
from apps.core.tasks import assert_no_transaction
from apps.core.tenancy import tenant_context
from apps.cycles.intake import UploadRejected, UploadScannerOff
from apps.cycles.services.exceptions import ExceptionReason
from apps.integrations.authority import (
    AuthorityDecision,
    Problem,
    authority_for,
    authority_subject,
    lock_client,
    raise_problem,
)
from apps.integrations.budget_models import ProviderReservation
from apps.integrations.budget_pricing import BudgetDeniedError
from apps.integrations.budget_settlement import release
from apps.integrations.call_contracts import (
    CLAIM_SITE,
    DISPATCH_SITE,
    PRE_DISPATCH_LIMIT,
    RESERVE_SITE,
    AdmissionDeniedError,
    CallRequest,
    StaleClaimError,
    VersionMovedError,
)
from apps.integrations.call_models import CallState, ProviderCall, ProviderCallAttempt
from apps.integrations.call_protocol import claim, perform, reserve
from apps.integrations.call_state import Disposition, dispose
from apps.integrations.models import (
    AuthorityService,
    ClientProviderLink,
    IssueReason,
    LinkStatus,
)
from apps.integrations.serpro.adapter import Parties, SerproAdapter, build_request
from apps.integrations.serpro.denials import (
    FIRM_CAUSES,
    DenialCause,
    denial_cause,
    is_denial_code,
)
from apps.integrations.serpro.models import (
    ACTIVE_QUERY_STATES,
    PaymentPage,
    PaymentQuery,
    PaymentQueryState,
    RefusedStage,
)
from apps.integrations.serpro.pagtoweb import (
    MAX_PAGES,
    PAGE_OPERATION,
    PAGE_SIZE,
    RECEIPT_OPERATION,
    PageAdapter,
    PaymentRange,
    ReceiptAdapter,
    page_data,
    page_records,
    page_rows,
)
from apps.integrations.serpro.parties import termo_parties
from apps.integrations.serpro.reauthentication import COMPLETE_401, FIRST_ATTEMPT
from apps.integrations.serpro.work import (
    ADMISSION_REFUSED,
    CLEARED_PREFIX,
    CLIENT_ABSENT,
    TERMO_NOT_IN_FORCE,
    firm_reason,
    refusal_cause,
)
from apps.integrations.services import IntegrationConflictError
from apps.integrations.transport import ProviderTransport
from apps.obligations.federal import (
    ConsultationCall,
    FederalRecordConflictError,
    record_payment_consultation,
)
from apps.obligations.models import (
    AcquisitionOrigin,
    FederalConsultationOutcome,
    FederalPayment,
)
from apps.obligations.payment_matching import match_das_payments
from apps.obligations.system_ingest import ingest_system_document

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator
    from datetime import date
    from uuid import UUID

    from django.db.models import QuerySet

    from apps.clients.models import ClientCompany
    from apps.integrations.call_contracts import CallResult
    from apps.integrations.transport_types import Environment, JSONValue
    from apps.obligations.federal import PaymentRecord

logger = getLogger(__name__)

CHECKS: Final = "fiscal.checks.run"
FLAG: Final = "federal_checks"
# Covers one claim, a send under its 120 s call lease, the one fresh claim after a
# SERPRO 401 and the page's settlement, with margin. Past it, an owner whose
# database session is gone too is dead.
SETTLEMENT_LEASE: Final = timedelta(minutes=10)
# A kept page lives until its consultation applies it or ends; one still here after
# this long belongs to a consultation stuck far beyond any continuation and goes.
PAGE_RETENTION: Final = timedelta(days=7)
_RECOVERY_BATCH: Final = 20
OWNER_SETTING: Final = "app.payment_settlement_owner"
# Session-level advisory lock keyed by the runner's token; `integrations.0009`'s
# `integrations_payment_runner_alive` derives the same key from the stored owner.
RUNNER_LOCK: Final = "SELECT pg_advisory_lock(hashtextextended(%s, 0))"
RUNNER_UNLOCK: Final = "SELECT pg_advisory_unlock(hashtextextended(%s, 0))"
UNUSED_PAGE: Final = "consulta_encerrada"
FAILED_REASON: Final = IssueReason.CONSULTA_PAGAMENTOS_FALHOU
UNISSUED_REASON: Final = IssueReason.COMPROVANTE_NAO_EMITIDO
REASONS: Final = {
    FAILED_REASON: ExceptionReason(
        "Confira a consulta de pagamentos na Receita: ela terminou incompleta, com "
        "falha ou com resultado incerto. As páginas já obtidas foram mantidas; uma "
        "nova consulta é uma decisão da equipe.",
        label="consulta de pagamentos na Receita com falha",
    ),
    UNISSUED_REASON: ExceptionReason(
        "Confira o comprovante deste pagamento: a Receita não o emitiu. A última "
        "autorização de envio expirou sem ser usada; tentativas anteriores ficam "
        "no histórico da chamada. Este pedido não será repetido automaticamente.",
        label="comprovante de pagamento não emitido",
    ),
}
_RECEIPT_OUTCOME: Final[dict[str, str]] = {
    PaymentQueryState.SEM_PROCURACAO: FederalConsultationOutcome.SEM_PROCURACAO,
    PaymentQueryState.FALHA: FederalConsultationOutcome.FALHA,
    PaymentQueryState.COTA_ESGOTADA: FederalConsultationOutcome.COTA_ESGOTADA,
    PaymentQueryState.INCERTO: FederalConsultationOutcome.INCERTO,
}
# A 403 ends `sem_procuracao` only for the client's own procuracao (A6), `incerto`
# for an unknown code, and `falha` for every other cause.
DENIAL_ENDINGS: Final[dict[str, str]] = {
    DenialCause.PROCURACAO_CLIENTE: PaymentQueryState.SEM_PROCURACAO,
    DenialCause.DESCONHECIDA: PaymentQueryState.INCERTO,
}


class PaymentQueryConflictError(IntegrationConflictError):
    """The panel was rendered against an older consultation, or one is running."""


def _digest(*parts: str) -> str:
    return hashlib.sha256("\x1f".join(parts).encode()).hexdigest()


def receipt_request_key(payment_id: UUID) -> str:
    """Return the single SP-COMP identity of a payment: one receipt request, ever."""
    return _digest("pagtoweb-comprovante", str(payment_id))


def _page_key(query: PaymentQuery, index: int) -> str:
    return _digest("pagtoweb-pagina", query.request_key, str(index))


def page_numbers(query: PaymentQuery) -> dict[str, int]:
    """Each page call's request key, mapped to its 1-based page number."""
    return {_page_key(query, index): index + 1 for index in range(MAX_PAGES)}


def _transport(environment: Environment) -> ProviderTransport:
    if environment == "fake":
        return ProviderTransport(
            "serpro", "fake", getattr(settings, "SERPRO_FAKE_ORIGIN", "")
        )
    return ProviderTransport("serpro", environment)


def serpro_link(client: ClientCompany) -> ClientProviderLink | None:
    """Return the client's active link on this deployment's SERPRO environment."""
    return (
        ClientProviderLink.objects.filter(
            client_id=client.pk,
            connection__provider="serpro",
            connection__environment=settings.SERPRO_ENVIRONMENT,
            status=LinkStatus.ATIVA,
        )
        .select_related("connection")
        .order_by("pk")
        .first()
    )


def open_payment_query(
    client: ClientCompany,
    window: PaymentRange,
    *,
    actor: User | None,
    nonce: str = "",
    cadence: date | None = None,
) -> PaymentQuery:
    """Create (or return) the query for this intent under the client's lock.

    A deliberate consultation is identified by its window and the form's nonce. A
    scheduled one (`cadence` = the competence month it covers) is identified by the
    client and that month alone: the window's end is the day the schedule fired,
    so it must not take part, or every later day would open another paid query.
    """
    key = (
        _digest("pagtoweb-agendada", str(client.pk), cadence.isoformat())
        if cadence is not None
        else _digest(
            "pagtoweb-consulta",
            str(client.pk),
            window.start.isoformat(),
            window.end.isoformat(),
            ",".join(window.revenue_codes),
            nonce,
        )
    )
    existing = PaymentQuery.objects.filter(client_id=client.pk, request_key=key).first()
    if existing is not None:
        return existing
    link = serpro_link(client)
    if link is None:
        msg = "Cliente sem vínculo ativo com a Receita (SERPRO)."
        raise PermissionDenied(msg)
    try:
        with transaction.atomic():
            query = PaymentQuery.objects.create(
                tenant_id=client.tenant_id,
                client=client,
                link=link,
                requested_by=actor,
                trigger="equipe" if actor is not None else "agendada",
                request_key=key,
                range_start=window.start,
                range_end=window.end,
                revenue_codes=list(window.revenue_codes),
                environment=link.connection.environment,
            )
    except IntegrityError:
        # The partial unique index admits one active consultation per client.
        msg = "Já existe uma consulta de pagamentos em andamento para este cliente."
        raise PaymentQueryConflictError(msg) from None
    record_event(
        action="integrations.payment_consultation_requested",
        tenant_id=client.tenant_id,
        actor=actor,
        obj=ObjectRef("PaymentQuery", str(query.pk)),
        metadata={
            "trigger": query.trigger,
            "range_start": window.start.isoformat(),
            "range_end": window.end.isoformat(),
        },
    )
    return query


def _require(actor: User, client: ClientCompany) -> None:
    if not tenant_has(client.tenant_id, FLAG) or not can(actor, CHECKS):
        raise PermissionDenied


def queue_payment_consultation(
    actor: User,
    client_id: UUID,
    window: PaymentRange,
    *,
    expected_latest: UUID | None,
    nonce: str,
) -> PaymentQuery:
    """Staff click: record the intent and enqueue the run once the request commits.

    The form carries the newest consultation it rendered; a caller acting on an
    older view, or while one is running, gets a typed conflict and writes nothing.
    """
    visible = load_visible_client(actor, client_id)
    _require(actor, visible)
    with transaction.atomic():
        client = lock_client(visible.pk)
        _require(actor, client)
        latest = (
            PaymentQuery.objects.filter(client_id=client.pk)
            .order_by("-created_at", "-pk")
            .first()
        )
        if (latest.pk if latest else None) != expected_latest or (
            latest is not None and latest.state in ACTIVE_QUERY_STATES
        ):
            msg = "A consulta foi atualizada por outra pessoa; recarregue a página."
            raise PaymentQueryConflictError(msg)
        query = open_payment_query(client, window, actor=actor, nonce=nonce)
    from apps.integrations.serpro.tasks import (  # noqa: PLC0415 - tasks import us
        run_payment_query_task,
    )

    tenant_id, query_id = str(query.tenant_id), str(query.pk)
    transaction.on_commit(lambda: run_payment_query_task.delay(tenant_id, query_id))
    return query


def consult_payments(
    client: ClientCompany,
    window: PaymentRange,
    *,
    actor: User | None,
    nonce: str,
) -> PaymentQuery:
    """Open and run one consultation now: the scheduled (system) path and its tests.

    Must run outside any transaction. With an actor the capability is checked
    first; without one the call is the firm's scheduled system consultation.
    """
    assert_no_transaction()
    with tenant_context(client.tenant_id):
        if actor is not None:
            client = load_visible_client(actor, client.pk)
            _require(actor, client)
        elif not tenant_has(client.tenant_id, FLAG):
            raise PermissionDenied
        locked = lock_client(client.pk)
        query = open_payment_query(locked, window, actor=actor, nonce=nonce)
    return run_payment_query(query.tenant_id, query.pk)


def _initiator_allowed(query: PaymentQuery) -> bool:
    actor = query.requested_by
    if actor is None:
        return True
    try:
        load_visible_client(actor, query.client_id)
    except Exception:  # noqa: BLE001 - any refusal means the initiator lost access
        return False
    return can(actor, CHECKS)


def _finish(
    query: PaymentQuery,
    state: str,
    code: str = "",
    *,
    receipt: ConsultationCall | None = None,
) -> PaymentQuery:
    """Record the consultation's end, its failure receipt and the owned work.

    Runs inside the client's tenant context.
    """
    if receipt is not None:
        record_payment_consultation(
            query.client, receipt, failure=_RECEIPT_OUTCOME[state]
        )
    query.state = state
    query.failure_code = code
    query.finished_at = timezone.now()
    query.version += 1
    # Settled: no runner holds the consultation any longer.
    query.settlement_owner = None
    query.settlement_until = None
    query.save()
    # Nothing settles a finished consultation any more: its kept pages go.
    PaymentPage.objects.filter(query_id=query.pk).delete()
    record_event(
        action="integrations.payment_consultation_finished",
        tenant_id=query.tenant_id,
        obj=ObjectRef("PaymentQuery", str(query.pk)),
        metadata={
            "state": state,
            "code": code,
            "pages": query.pages_fetched,
            "found": query.payments_found,
            "matched": query.matched_count,
        },
    )
    today = timezone.localdate()
    # The firm owns a firm or platform refusal: no client work is opened for it.
    if state in {PaymentQueryState.FALHA, PaymentQueryState.INCERTO} and not firm_owned(
        code
    ):
        raise_problem(
            query.client,
            Problem(FAILED_REASON, query.pk, review_on=today, service=PAGE_OPERATION),
        )
    # The client's absence is opened by its own identity (`raise_problem` keeps
    # one per subject), whether or not a call row exists for this refusal.
    elif state == PaymentQueryState.SEM_PROCURACAO:
        with transaction.atomic():
            if _still_absent(query):
                raise_problem(
                    query.client,
                    Problem(
                        IssueReason.AUTORIZACAO_AUSENTE,
                        authority_subject(query.client_id, AuthorityService.PAGTOWEB),
                        review_on=today,
                        service=AuthorityService.PAGTOWEB,
                    ),
                )
    _release_unused(query)  # the budget last (K10, review :2145)
    logger.info(
        "PAGTOWEB consultation finished",
        extra={"state": state, "code": code, "pages": query.pages_fetched},
    )
    return query


def _release_unused(query: PaymentQuery) -> None:
    """Cancel the finished consultation's pages that were reserved but never claimed.

    Such a page (its runner yielded, or died before the claim) will never be sent
    once the consultation is final; its reservation goes back to the firm's cap in
    this same transaction. A claimed or held page is left alone: the protocol's (R4).
    """
    keys = list(page_numbers(query))
    unused = ProviderCall.objects.select_for_update(skip_locked=True).filter(
        client_id=query.client_id, request_key__in=keys, state=CallState.RESERVED
    )
    for call in unused.order_by("pk"):
        release(call)
        call.state = CallState.CANCELLED
        call.provider_code = UNUSED_PAGE
        call.version += 1
        call.save()


def _locked(query_id: UUID) -> PaymentQuery:
    return (
        PaymentQuery.objects.select_for_update(of=("self",), no_key=True)
        .select_related("client", "link__connection", "requested_by")
        .get(pk=query_id)
    )


@contextmanager
def _as_runner(tenant_id: UUID, runner: UUID) -> Iterator[None]:
    """Tenant context whose writes the database attributes to `runner`."""
    with tenant_context(tenant_id):
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT set_config(%s, %s, true)", [OWNER_SETTING, str(runner)]
            )
        yield


@contextmanager
def _alive(runner: UUID) -> Iterator[None]:
    """Hold the runner's session lock for as long as this run lasts.

    Postgres drops it with the connection, so it outlives a stall but not the
    death of the process: the proof that a lapsed lease's owner is really gone.
    """
    with connection.cursor() as cursor:
        cursor.execute(RUNNER_LOCK, [str(runner)])
    try:
        yield
    finally:
        try:
            with connection.cursor() as cursor:
                cursor.execute(RUNNER_UNLOCK, [str(runner)])
        except (InterfaceError, OperationalError):
            # The connection is gone, and its session lock went with it.
            logger.warning("PAGTOWEB runner connection lost before unlocking")


class _OwnerAlive(Func):
    """The settlement owner's runner still holds its session lock (`_alive`)."""

    function = "integrations_payment_runner_alive"
    output_field = BooleanField()


def _free(runner: UUID) -> Q:
    """No other runner holds the settlement (Postgres evaluates it).

    Another runner's lease is free only once it has run out and that runner's
    connection is gone: a live owner stalled past its deadline keeps it.
    """
    return (
        Q(settlement_owner__isnull=True)
        | Q(settlement_owner=runner)
        | (Q(settlement_until__lte=Now()) & ~Q(_OwnerAlive("settlement_owner")))
    )


def _unowned(query_id: UUID, runner: UUID) -> PaymentQuery | None:
    """Lock an active consultation no live runner owns; None means yield."""
    return (
        PaymentQuery.objects.select_for_update(of=("self",), no_key=True)
        .select_related("client", "link__connection", "requested_by")
        .filter(pk=query_id, state__in=ACTIVE_QUERY_STATES)
        .filter(_free(runner))
        .first()
    )


def _open_page(query_id: UUID, index: int, runner: UUID) -> QuerySet[PaymentQuery]:
    """Page `index` of an active consultation that no other live runner settles.

    The lease (`_own`) and the settlement lock (`_settling`) share this condition;
    it belongs to the locking statement, so Postgres evaluates it on the row's
    newest version once the lock is granted.
    """
    return (
        PaymentQuery.objects.select_related("client", "link__connection")
        .filter(pk=query_id, state__in=ACTIVE_QUERY_STATES, pages_fetched=index)
        .filter(_free(runner))
    )


def _settling(query_id: UUID, index: int, runner: UUID) -> PaymentQuery | None:
    """Lock the consultation to settle page `index`; None when that is not ours.

    A runner that read the consultation before another one finished it, applied
    this page or took its settlement lease finds nothing to settle: a terminal
    outcome is final.
    """
    return (
        _open_page(query_id, index, runner)
        .select_related("requested_by")
        .select_for_update(of=("self",), no_key=True)
        .first()
    )


def _own(query: PaymentQuery, index: int, runner: UUID) -> bool:
    """Take or renew the settlement lease before paying for page `index`.

    One conditional UPDATE: under READ COMMITTED Postgres re-checks it on the
    newest row version, so of two runners racing for the same page exactly one
    becomes the owner and the other pays for nothing.
    """
    with _as_runner(query.tenant_id, runner):
        return bool(
            _open_page(query.pk, index, runner).update(
                settlement_owner=runner, settlement_until=Now() + SETTLEMENT_LEASE
            )
        )


def _yield_query(query_id: UUID) -> PaymentQuery:
    """Leave an active owner alone; retry release of a terminal query's unused slots."""
    query = PaymentQuery.objects.select_related("client").get(pk=query_id)
    if query.state not in ACTIVE_QUERY_STATES:
        _release_unused(query)
    return query


def _locked_page_call(
    query: PaymentQuery, index: int
) -> tuple[ProviderCall | None, bool]:
    """Read locked page evidence under the query without waiting (R4).

    An identity probe distinguishes BUSY from absence. Its row values never
    drive a decision; only the row actually locked by this transaction does.
    """
    rows = ProviderCall.objects.filter(
        client_id=query.client_id, request_key=_page_key(query, index)
    )
    call = rows.select_for_update(no_key=True, skip_locked=True).first()
    return call, call is None and rows.exists()


def _receipt(
    query: PaymentQuery, digest: str, provider_ref: str = ""
) -> ConsultationCall:
    return ConsultationCall(
        range_start=query.range_start,
        range_end=query.range_end,
        consulted_at=timezone.now(),
        environment=query.environment,
        provider_ref=provider_ref,
        scope_digest=digest,
    )


SITE_STAGES: Final = {
    RESERVE_SITE: RefusedStage.RESERVA,
    CLAIM_SITE: RefusedStage.CLAIM,
    DISPATCH_SITE: RefusedStage.ENVIO,
}
# The states a refused admission leaves recorded on its call (`record_refusal`).
RECORDED_REFUSALS: Final = (CallState.AUTHORITY, CallState.PAUSED, CallState.QUOTA)
RECOVERY_RESULTS: Final = (CallState.SUCCESS, CallState.DENIED, CallState.FAILED)
UNRESOLVED: Final = (CallState.QUEUED, CallState.WAITING, CallState.UNCERTAIN)
LIVE_PAGE: Final = (CallState.CLAIMED, CallState.STARTED)


def _committed_own(error: AdmissionDeniedError) -> bool:
    """Whether the refusing check committed this refusal on its own call.

    Dispatch records its refusal before raising it, a reservation's budget refusal
    commits its own row, and a moved claim records then raises. Every other veto
    rolled back, even one naming an existing call (AXRM-045).
    """
    if error.call_id is None:
        return False
    return (
        error.site == DISPATCH_SITE
        or (error.site == RESERVE_SITE and isinstance(error, BudgetDeniedError))
        or (error.site == CLAIM_SITE and isinstance(error, VersionMovedError))
    )


def _refused(
    query: PaymentQuery,
    index: int,
    digest: str,
    error: AdmissionDeniedError,
    *,
    runner: UUID,
) -> PaymentQuery:
    """Admission refused this page before any byte was sent, at its refusing check.

    That check named its site, whether it refused a retry and the call it left
    (none when it created none); the winning settlement freezes them. An error no
    such check raised (a send's own accounting, say) is no refusal: it reaches the
    caller unchanged, with no receipt and no ending (AXRM-045).
    """
    stage = SITE_STAGES.get(error.site)
    if stage is None:
        raise error
    with _as_runner(query.tenant_id, runner):
        settling = _settling(query.pk, index, runner)
        if settling is None:
            return _yield_query(query.pk)
        query = settling
        if _committed_own(error):
            _, busy = _locked_page_call(query, index)
            ended = query if busy else None
        else:
            # No refusal of its own is on the page's call. One another delivery
            # saved there since is the recorded fact: it settles whole, by its own
            # cause, digest and call, never grafted onto this veto (AXRM-045).
            _unless_kept(query, index)
            ended = _saved_ending(query, index, refusing=True)
        if ended is not None:
            return ended
        query.refused_stage = stage
        query.refused_retry = error.retry
        ref = str(error.call_id) if error.call_id is not None else ""
        if isinstance(error, BudgetDeniedError):
            if index == 0:
                return _finish(
                    query,
                    PaymentQueryState.COTA_ESGOTADA,
                    error.reason,
                    receipt=_receipt(query, digest, ref),
                )
            # The pages already fetched stay; the consultation is incomplete.
            record_payment_consultation(
                query.client,
                _receipt(query, digest, ref),
                failure=FederalConsultationOutcome.COTA_ESGOTADA,
            )
            # The budget's own reason stays recorded, never a generic one.
            return _finish(query, PaymentQueryState.FALHA, error.reason)
        if (
            isinstance(error, AdmissionDeniedError)
            and str(error) == CallState.AUTHORITY
        ):
            return _authority_refusal(query, error.reason, _receipt(query, digest, ref))
        # Dispatch records every refusal on its call: the ending keeps that code,
        # as its settlement from the record does; an unrecorded one stays generic.
        code = error.reason if error.site == DISPATCH_SITE else "integracao_bloqueada"
        return _finish(
            query, PaymentQueryState.FALHA, code, receipt=_receipt(query, digest, ref)
        )


FIRM_REFUSALS: Final = frozenset(
    {
        "termo_ausente",
        "autorizacao_procurador_ausente",
        TERMO_NOT_IN_FORCE,
        ADMISSION_REFUSED,
    }
)


def _still_absent(query: PaymentQuery) -> bool:
    """Whether the client's authority that refused is still absent, under its lock.

    The refusal stays history either way; its work is opened only while that
    same cause holds, so a re-verification since the refusal opens nothing.
    """
    lock_client(query.client_id)
    return not client_authority(query).usable


def client_authority(query: PaymentQuery) -> AuthorityDecision:
    """Return the client's PAGTOWEB authority for this consultation, right now."""
    return authority_for(query.client, PAGE_OPERATION, link=query.link)


def _authority_refusal(
    query: PaymentQuery, reason: str, receipt: ConsultationCall
) -> PaymentQuery:
    """End a refused page by the cause recorded with the refusal (AXRM-045).

    Only the client's own absent authority is "sem procuracao"; a firm or an
    unrecorded cause ends falha without client work.
    """
    cause = refusal_cause(reason, query.link.connection)
    return _finish(
        query,
        PaymentQueryState.FALHA if cause else PaymentQueryState.SEM_PROCURACAO,
        cause or CLIENT_ABSENT,
        receipt=receipt,
    )


def firm_owned(code: str) -> bool:
    """Whether a stored failure code names the firm's termo or the platform."""
    return (
        code in FIRM_REFUSALS
        or firm_reason(code)
        or code.startswith(CLEARED_PREFIX)
        or (is_denial_code(code) and denial_cause(code) in FIRM_CAUSES)
    )


def _own_wire_uncertainty(call: ProviderCall, result: CallResult | None) -> bool:
    """Recognize only this delivery's finalized ambiguous wire result.

    A stale finalize or a later inspection of an UNCERTAIN row proves no
    such wire ending; both must leave the consultation open.
    """
    return (
        result is not None
        and result.state == CallState.UNCERTAIN
        and result.provider_code != "stale_finalize"
        and call.finalized_at is not None
        and (call.state, call.provider_code, call.http_status, call.response_digest)
        == (
            result.state,
            result.provider_code,
            result.http_status,
            result.response_digest,
        )
    )


def _end_without_page(
    query: PaymentQuery, index: int, call: ProviderCall, receipt: ConsultationCall
) -> PaymentQuery:
    if call.state == CallState.SUCCESS:
        # A billed success without retained bytes is never fetched a second time.
        return _finish(query, PaymentQueryState.INCERTO, "pagina_nao_registrada")
    if call.state == CallState.DENIED:
        return _refused_call(query, call, receipt)
    if call.state in RECORDED_REFUSALS:
        return _settle_saved(query, index, call, receipt)
    return _finish(query, PaymentQueryState.FALHA, call.provider_code, receipt=receipt)


def _settle_page(  # noqa: PLR0911, PLR0913 - one outcome per finalized call state
    query: PaymentQuery,
    index: int,
    digest: str,
    call_id: UUID,
    adapter: PageAdapter | None,
    *,
    runner: UUID,
    result: CallResult | None = None,
) -> PaymentQuery | None:
    """Turn one finalized page call into receipts and payments; None = next page."""
    with _as_runner(query.tenant_id, runner):
        settling = _settling(query.pk, index, runner)
        if settling is None:
            return _yield_query(query.pk)
        query = settling
        call, _ = _locked_page_call(query, index)
        if call is None or call.pk != call_id:
            return query
        receipt = _receipt(query, digest, str(call.pk))
        if _own_wire_uncertainty(call, result):
            return _finish(
                query, PaymentQueryState.INCERTO, call.provider_code, receipt=receipt
            )
        if call.state in (*UNRESOLVED, *LIVE_PAGE, CallState.RESERVED, CallState.RETRY):
            return query
        page = _paid_page(query, index, call, adapter)
        if call.state == CallState.SUCCESS and page is not None:
            try:
                with transaction.atomic():
                    # Matching may bind a document already on file; it shares the
                    # page's transaction, so a refused page binds nothing.
                    records = match_das_payments(query.client, page)
                    record_payment_consultation(query.client, receipt, records)
                    # Applied: the page is no longer kept.
                    PaymentPage.objects.filter(query_id=query.pk, index=index).delete()
            except (FederalRecordConflictError, ValidationError):
                return _finish(query, PaymentQueryState.FALHA, "documento_divergente")
            query.pages_fetched = index + 1
            query.payments_found += len(records)
            query.matched_count += sum(
                1 for record in records if record.matched_obligation_id
            )
            if len(records) < PAGE_SIZE:
                state = (
                    PaymentQueryState.ENCONTRADO
                    if query.payments_found
                    else PaymentQueryState.NADA_LOCALIZADO
                )
                return _finish(query, state)
            if query.pages_fetched == MAX_PAGES:
                return _finish(query, PaymentQueryState.FALHA, "limite_de_paginas")
            query.version += 1
            query.save()
            return None
        return _end_without_page(query, index, call, receipt)


SAVED_AT_CLAIM: Final = (CallState.QUOTA, CallState.AUTHORITY)
# What an intact protocol writer leaves on a refused page call (AXRM-045), by
# whether the call was priced, whether a complete first 401 precedes the refusal,
# and how many claims the refused attempt was granted: its stage, and the states
# the protocol saves there.
PROVEN_STAGES: Final = {
    (False, False, 0): (RefusedStage.RESERVA, (CallState.QUOTA,)),
    (True, False, 0): (RefusedStage.CLAIM, SAVED_AT_CLAIM),
    (True, False, 1): (RefusedStage.ENVIO, RECORDED_REFUSALS),
    (True, True, 0): (RefusedStage.CLAIM, SAVED_AT_CLAIM),
    (True, True, 1): (RefusedStage.ENVIO, RECORDED_REFUSALS),
}
# Reasons only the recheck of a held reservation gives; a booking has none.
HELD_REASONS: Final = ("reserva_ausente", "reserva_vencida")
# The first send as its one result records it: its fence, owner and result.
FIRST_SEND: Final = (
    "fence",
    "attempt_id",
    "http_status",
    "billed",
    "settled_microbrl",
    "response_digest",
)
# The result columns of a call no send was finalized on.
NO_RESULT: Final = (None, None, "desconhecido", None, "")


def _saved_refusal(call: ProviderCall) -> tuple[str, bool]:
    """Read where a saved refusal happened and whether a retry's, when proven.

    Evidence for a refusal the protocol committed on the call only, never proof
    of a live veto (AXRM-045). A stage and retry are read only from one coherent
    writer history: the call's state, quote, fence and attempt count; for a
    retry, the complete unbilled first 401 with the fence it was sent under, and
    no observation of any other send; and the rest of the record as that writer
    leaves it (`_as_written`). Anything else proves neither: the stage stays
    blank and the retry unset, the saved cause and receipt untouched.
    """
    seen = ProviderCallAttempt.objects.filter(call_id=call.pk, client_id=call.client_id)
    first = (
        seen.filter(
            attempt_number=FIRST_ATTEMPT,
            observation="result",
            outcome=CallState.FAILED,
            http_status=401,
            provider_code=COMPLETE_401,
            billed="nao",
        )
        .values_list(*FIRST_SEND)
        .first()
    )
    retry = first is not None
    claims = call.fence - (first[0] if first else 0)
    # Rows of the first send itself (a provisional twin) are that one send.
    others = seen.exclude(attempt_id=first[1]) if first else seen
    stage, states = PROVEN_STAGES.get(
        (bool(call.tariff_revision), retry, claims), ("", ())
    )
    if (
        call.state not in states
        or call.attempts != int(retry)
        or others.exists()
        or not _as_written(call, claims, first[1:] if first else None)
    ):
        return "", False
    return stage, retry


def _as_written(
    call: ProviderCall, claims: int, sent: tuple[object, ...] | None
) -> bool:
    """Whether the rest of a refused call's row is what its writer leaves there.

    `sent` is the first send's owner and result, None before any send. Only the
    first booking leaves the call as inserted: never saved again, no amount, no
    reservation at all; and a booking, the first or a retry's at its claim, has
    no held reservation to give a reason. A lease is on the call once a claim was
    granted. The first send's owner, start and end stay until the retry's claim
    replaces them; its result stays, and a call never sent has none. A hold
    itself is never required: a refusal may be its absence (AXRM-045).
    """
    priced = bool(call.tariff_revision)
    waiting = sent is not None and claims == 0
    lease = (call.lease_owner is not None, call.lease_until is not None)
    times = (call.dispatch_started_at is not None, call.finalized_at is not None)
    result = (
        call.x_request_tag,
        call.http_status,
        call.billed,
        call.settled_microbrl,
        call.response_digest,
    )
    return all(
        (
            (call.version > 1) == priced,
            priced or not call.reserved_microbrl,
            priced or not ProviderReservation.objects.filter(call=call).exists(),
            (priced and not waiting) or call.provider_code not in HELD_REASONS,
            lease == (call.fence > 0,) * 2,
            times == (waiting,) * 2,
            (sent is not None and call.lease_owner == sent[0]) == waiting,
            result == (sent or NO_RESULT),
        )
    )


def _settle_saved(
    query: PaymentQuery, index: int, call: ProviderCall, receipt: ConsultationCall
) -> PaymentQuery:
    """End by the refusal saved on the page call, at the stage its records show.

    The one reader for a saved authority, quota or pause refusal, live or
    redelivered, run before any fresh check could replace its cause (AXRM-045).
    """
    query.refused_stage, query.refused_retry = _saved_refusal(call)
    if call.state == CallState.QUOTA:
        return _refused_quota(query, index, receipt, call.provider_code)
    if call.state == CallState.AUTHORITY:
        return _authority_refusal(query, call.provider_code, receipt)
    return _finish(query, PaymentQueryState.FALHA, call.provider_code, receipt=receipt)


def _refused_call(
    query: PaymentQuery, call: ProviderCall, receipt: ConsultationCall
) -> PaymentQuery:
    """End by a billed 403's cause."""
    return _finish(
        query,
        DENIAL_ENDINGS.get(denial_cause(call.provider_code), PaymentQueryState.FALHA),
        call.provider_code,
        receipt=receipt,
    )


def _refused_quota(
    query: PaymentQuery, index: int, receipt: ConsultationCall, reason: str
) -> PaymentQuery:
    """End by the budget's own recorded reason, the call's (AXRM-045)."""
    if index == 0:
        return _finish(query, PaymentQueryState.COTA_ESGOTADA, reason, receipt=receipt)
    record_payment_consultation(
        query.client, receipt, failure=FederalConsultationOutcome.COTA_ESGOTADA
    )
    return _finish(query, PaymentQueryState.FALHA, reason)


def _defer_unfinished_page(
    query: PaymentQuery, call_id: UUID, result: CallResult | None
) -> PaymentQuery | None:
    if result is not None:
        return None
    # Expiry may settle a slot under the budget lock. Finish that transaction
    # before taking the query's settlement lock.
    with tenant_context(query.tenant_id):
        decision = dispose(query.tenant_id, call_id)
    if decision.kind != Disposition.SETTLED:
        with tenant_context(query.tenant_id):
            return _yield_query(query.pk)
    return None


def _page(  # noqa: PLR0911 - each step may end the consultation or yield it
    query: PaymentQuery, parties: Parties, index: int, runner: UUID
) -> PaymentQuery | None:
    """Fetch page `index` through the full protocol; None means fetch the next one."""
    data = page_data(query.window, index)
    digest = hashlib.sha256(
        build_request(PAGE_OPERATION, parties, data).body
    ).hexdigest()
    key = _page_key(query, index)
    request = CallRequest(PAGE_OPERATION, key, digest, key)
    with _as_runner(query.tenant_id, runner):
        current = _settling(query.pk, index, runner)
        if current is None:
            return _yield_query(query.pk)
        ended = _saved_ending(current, index)
        if ended is not None:
            return ended
        # A kept page costs nothing more: it is adopted below whoever asked.
        if _kept_page(current, index) is None and not _initiator_allowed(current):
            return _denied_ending(current, index, "solicitante_sem_permissao")
    try:
        row = reserve(query.tenant_id, query.link_id, request)
    except AdmissionDeniedError as error:
        return _refused(query, index, digest, error, runner=runner)
    if not _own(query, index, runner):
        # A live runner owns this consultation's settlement; it is left alone. If
        # it was finished meanwhile, this page is never sent: release it now.
        with tenant_context(query.tenant_id):
            return _yield_query(query.pk)
    adapter = result = None
    try:
        # Admission is checked again at claim and at dispatch: a firm issue opened
        # after the reservation refuses here, settled with the cause it names.
        ticket = claim(query.tenant_id, row.pk)
        if ticket is not None:
            adapter = PageAdapter(
                SerproAdapter(
                    _transport(cast("Environment", query.environment)), parties, data
                )
            )
            result = perform(ticket, adapter, keep=_keeper(query, index, adapter))
    except AdmissionDeniedError as refusal:
        return _refused(query, index, digest, refusal, runner=runner)
    except StaleClaimError:
        pass  # The shared dispatch decision may have recovered or ended this grant.
    return _defer_unfinished_page(query, row.pk, result) or _settle_page(
        query, index, digest, row.pk, adapter, runner=runner, result=result
    )


def _paid_page(
    query: PaymentQuery, index: int, call: ProviderCall, adapter: PageAdapter | None
) -> tuple[PaymentRecord, ...] | None:
    """Return the page to settle: the one kept with its call's success.

    This runner's own parse stands in only when none was kept.
    """
    kept = _kept_page(query, index)
    if kept is not None and kept.call_id == call.pk:
        return page_records(kept.records)
    return adapter.records if adapter is not None else None


def _kept_page(query: PaymentQuery, index: int) -> PaymentPage | None:
    return (
        PaymentPage.objects.select_related("call")
        .filter(query_id=query.pk, index=index)
        .first()
    )


def _keeper(
    query: PaymentQuery, index: int, adapter: PageAdapter
) -> Callable[[ProviderCall], None]:
    """Keep the parsed page in the transaction that finalizes its call as paid.

    The page then belongs to the consultation, not to this runner: whoever
    settles the consultation next adopts it, even if this runner never returns.
    """

    def keep(call: ProviderCall) -> None:
        if adapter.records is not None:
            PaymentPage.objects.create(
                tenant_id=query.tenant_id,
                client_id=query.client_id,
                query_id=query.pk,
                call=call,
                index=index,
                records=page_rows(adapter.records),
            )

    return keep


def _adopt(tenant_id: UUID, query_id: UUID, runner: UUID) -> PaymentQuery | None:
    """Settle a page another runner paid for and kept; None means carry on.

    Nothing is sent, so neither the initiator's access nor the termo is asked
    again: the page was paid for while both held. A live successor's lease
    makes the former owner yield even before the successor settles the page.
    """
    with _as_runner(tenant_id, runner):
        query = _unowned(query_id, runner)
        kept = None if query is None else _kept_page(query, query.pages_fetched)
        if query is not None and kept is not None:
            _, busy = _locked_page_call(query, kept.index)
            if busy:
                return query
    if query is None or kept is None or not _own(query, kept.index, runner):
        return None
    return _settle_page(
        query, kept.index, kept.call.request_digest, kept.call_id, None, runner=runner
    )


def recorded_payment_queries(tenant_id: UUID) -> Iterator[UUID]:
    """Discover owner-free queries with a kept page or a recorded next result.

    Walk one bounded batch per transaction, always advancing past unusable
    rows. Do not hold a scan transaction across settlement (review :5252).
    """
    cutoff = timezone.now()
    probe = uuid4()
    after = None
    while True:
        with tenant_context(tenant_id):
            eligible = PaymentQuery.objects.filter(
                _free(probe),
                state=PaymentQueryState.EM_ANDAMENTO,
                created_at__lte=cutoff,
            )
            if after is not None:
                eligible = eligible.filter(pk__gt=after)
            queries = list(eligible.order_by("pk")[:_RECOVERY_BATCH])
            if not queries:
                return
            keys = {q.pk: _page_key(q, q.pages_fetched) for q in queries}
            kept = set(
                PaymentPage.objects.filter(query_id__in=keys).values_list(
                    "query_id", "index"
                )
            )
            results = set(
                ProviderCall.objects.filter(
                    client_id__in=[q.client_id for q in queries],
                    request_key__in=keys.values(),
                    operation=PAGE_OPERATION,
                    state__in=(*RECORDED_REFUSALS, *RECOVERY_RESULTS),
                ).values_list("client_id", "request_key")
            )
        for query in queries:
            if (query.pk, query.pages_fetched) in kept or (
                query.client_id,
                keys[query.pk],
            ) in results:
                yield query.pk
        after = queries[-1].pk


def purge_kept_pages() -> int:
    """Delete the current firm's kept pages that nothing will settle any more.

    A page outlives its settlement only when its consultation ended without it
    (a late finalize) or is stuck past PAGE_RETENTION; either way it goes.
    """
    cutoff = timezone.now() - PAGE_RETENTION
    deleted, _ = PaymentPage.objects.filter(
        Q(created_at__lt=cutoff) | ~Q(query__state__in=ACTIVE_QUERY_STATES)
    ).delete()
    return deleted


def run_payment_query(
    tenant_id: UUID, query_id: UUID, *, recorded_only: bool = False
) -> PaymentQuery:
    """Run (or resume) one consultation; each phase owns its own short transaction.

    A consultation whose settlement lease another runner holds is returned as
    stored, with nothing written: its owner finishes it, or a later delivery
    resumes it once that lease has run out and its owner's connection is gone.
    Scheduled recovery uses only committed page facts, never fresh admission.
    """
    assert_no_transaction()
    runner = uuid4()
    disposed_pages: set[int] = set()
    with _alive(runner):
        while True:
            try:
                return _run(tenant_id, query_id, runner, recorded_only=recorded_only)
            except _AdoptKeptPage:
                # The decision that would have failed it rolled back: adopt it.
                continue
            except _DecidePageGrant as grant:
                if grant.index not in disposed_pages:
                    disposed_pages.add(grant.index)
                    # The denial's transaction has unwound; take controls here.
                    with tenant_context(tenant_id):
                        decision = dispose(tenant_id, grant.call_id)
                    if decision.kind not in (Disposition.LIVE, Disposition.BUSY):
                        continue  # Re-lock the consultation and check access anew.
                with tenant_context(tenant_id):
                    return _yield_query(query_id)


def _saved_ending(
    query: PaymentQuery,
    index: int,
    *,
    refusing: bool = False,
    recorded_only: bool = False,
) -> PaymentQuery | None:
    """Defer a held page or end by a locked recorded refusal, else continue.

    Read before every fresh permission or termo check, at both preflights, and
    again as the last read when such a check denies (`_denied_ending`): a refusal
    the protocol recorded for the open page is the one it settles with. One
    committed after the last read never amends the ending (AXRM-045).
    A denial that meets an outstanding grant hands it back to the runner to
    decide outside this transaction.
    """
    saved, busy = _locked_page_call(query, index)
    if busy or (saved is not None and saved.state in UNRESOLVED):
        return query
    if saved is None:
        return None
    if saved.state in RECORDED_REFUSALS:
        receipt = _receipt(query, saved.request_digest, str(saved.pk))
        return _settle_saved(query, index, saved, receipt)
    if saved.state == CallState.FAILED and saved.provider_code == PRE_DISPATCH_LIMIT:
        return _finish(
            query,
            PaymentQueryState.FALHA,
            saved.provider_code,
            receipt=_receipt(query, saved.request_digest, str(saved.pk)),
        )
    if recorded_only and saved.state in RECOVERY_RESULTS:
        # A finalizer may have kept the page since the first adoption check.
        # Look again with the call locked before deciding from its outcome.
        _unless_kept(query, index)
        if saved.state != CallState.FAILED or saved.provider_code:
            receipt = _receipt(query, saved.request_digest, str(saved.pk))
            return _end_without_page(query, index, saved, receipt)
    if refusing and saved.state in LIVE_PAGE:
        raise _DecidePageGrant(index, saved.pk)
    return None


class _DecidePageGrant(Exception):  # noqa: N818 - a restart signal, not an error
    """Leave the consultation lock before inspecting this page's grant."""

    def __init__(self, index: int, call_id: UUID) -> None:
        super().__init__(index, call_id)
        self.index = index
        self.call_id = call_id


class _AdoptKeptPage(Exception):  # noqa: N818 - a restart signal, not an error
    """A page another runner paid for and kept became adoptable mid-decision.

    Raised before any failure is written, so the decision's transaction rolls
    back; `run_payment_query` re-enters through `_adopt` (AXRM-045).
    """


def _unless_kept(query: PaymentQuery, index: int) -> None:
    """Restart through adoption when page `index` was paid for and kept since."""
    if _kept_page(query, index) is not None:
        raise _AdoptKeptPage


def _denied_ending(query: PaymentQuery, index: int, code: str) -> PaymentQuery:
    """End by a fresh check's denial, unless page `index` has a saved refusal now.

    The check ran under the consultation's lock, after the first read. A refusal
    committed while it ran is read here, the last read before the ending is
    chosen, and wins. One committed after this read never amends it. A page paid
    for and kept since is adopted instead, never dropped (AXRM-045).
    """
    _unless_kept(query, index)
    return _saved_ending(query, index, refusing=True) or _finish(
        query, PaymentQueryState.FALHA, code
    )


def _ends_before_pages(query: PaymentQuery) -> PaymentQuery | None:
    """End a consultation that must not reach its next page, else None.

    A refusal already recorded on the next page's call (quota, authority or
    pause) is authoritative: it is settled from that record first, before any
    re-check of the firm's or the client's state (AXRM-045).
    """
    ended = _saved_ending(query, query.pages_fetched)
    if ended is not None:
        return ended
    if not _initiator_allowed(query):
        return _denied_ending(query, query.pages_fetched, "solicitante_sem_permissao")
    return None


def _run(
    tenant_id: UUID, query_id: UUID, runner: UUID, *, recorded_only: bool
) -> PaymentQuery:
    adopted = _adopt(tenant_id, query_id, runner)
    if adopted is not None:
        return adopted
    with _as_runner(tenant_id, runner):
        query = _unowned(query_id, runner)
        if query is None:
            return _yield_query(query_id)
        ended = (
            _saved_ending(query, query.pages_fetched, recorded_only=True) or query
            if recorded_only
            else _ends_before_pages(query)
        )
        if ended is not None:
            return ended
        parties = termo_parties(query.link.connection_id, query.client.cnpj)
        if parties is None:
            # The firm's termo, never the client's procuracao (AXRM-045).
            return _denied_ending(query, query.pages_fetched, "termo_ausente")
        if query.state == PaymentQueryState.NA_FILA:
            query.state = PaymentQueryState.EM_ANDAMENTO
            query.started_at = timezone.now()
            query.version += 1
            query.save()
    for index in range(query.pages_fetched, MAX_PAGES):
        finished = _page(query, parties, index, runner)
        if finished is not None:
            return finished
        with tenant_context(tenant_id):
            query = _locked(query_id)
    return query


def queue_payment_receipt(actor: User, client_id: UUID, payment_id: UUID) -> None:
    """Staff click: request this payment's receipt once the request commits."""
    client = load_visible_client(actor, client_id)
    _require(actor, client)
    payment = FederalPayment.objects.filter(pk=payment_id, client_id=client.pk).first()
    if payment is None:
        raise PermissionDenied
    record_event(
        action="integrations.payment_receipt_requested",
        tenant_id=client.tenant_id,
        actor=actor,
        obj=ObjectRef("FederalPayment", str(payment.pk)),
        metadata={},
    )
    from apps.integrations.serpro.tasks import (  # noqa: PLC0415 - tasks import us
        emit_payment_receipt_task,
    )

    args = (str(client.tenant_id), str(payment.pk), str(actor.pk))
    transaction.on_commit(lambda: emit_payment_receipt_task.delay(*args))


def _decided_receipt(tenant_id: UUID, payment: FederalPayment) -> ProviderCall | None:
    """Decide and return the payment's existing receipt call; nothing is sent.

    Access was lost, so `dispose` only recovers or owns a lapsed grant, from its
    locked facts and before any consumer lock, and leaves a live or held one
    alone. A request key is unique per client, not per tenant or operation, so
    only this client's SP-COMP call is the payment's. Without one the refusal
    writes nothing (AXRM-045).
    """
    calls = ProviderCall.objects.filter(
        client_id=payment.client_id,
        operation=RECEIPT_OPERATION,
        request_key=receipt_request_key(payment.pk),
    )
    call_id = calls.values_list("pk", flat=True).first()
    if call_id is None:
        return None
    dispose(tenant_id, call_id)
    return ProviderCall.objects.get(pk=call_id)


def own_unissued_receipt(call: ProviderCall) -> None:
    """Assign the receipt the pre-dispatch bound ended to its payment and call.

    Runs in that ending's transaction, before the budget (review :4464). Only the
    call's own client's payment owns it; an intent with none ends unowned here.
    """
    paid = FederalPayment.objects.filter(client_id=call.client_id)
    keys = {receipt_request_key(pk): pk for pk in paid.values_list("pk", flat=True)}
    payment = keys.get(call.request_key)
    if payment is None:
        return
    raise_problem(
        call.client,
        Problem(
            UNISSUED_REASON,
            call.pk,
            review_on=timezone.localdate(),
            service=RECEIPT_OPERATION,
            bound=(payment,),
        ),
    )


def emit_payment_receipt(
    tenant_id: UUID, payment_id: UUID, actor_id: UUID
) -> ProviderCall | None:
    """Issue COMPARRECADACAO72 once per payment and store its PDF privately.

    The request identity is the payment itself, so a repeated click or a
    redelivered task returns the existing call and never issues (or bills) again.
    """
    assert_no_transaction()
    with tenant_context(tenant_id):
        payment = FederalPayment.objects.select_related("client").get(pk=payment_id)
        actor = User.objects.get(pk=actor_id)
        try:
            client = load_visible_client(actor, payment.client_id)
            _require(actor, client)
        except Exception:  # noqa: BLE001 - a lost permission sends nothing
            return _decided_receipt(tenant_id, payment)
        link = serpro_link(client)
        parties = termo_parties(link.connection_id, client.cnpj) if link else None
        if link is None or parties is None:
            return _decided_receipt(tenant_id, payment)
        environment = link.connection.environment
    data: JSONValue = {"numeroDocumento": payment.numero_documento}
    digest = hashlib.sha256(
        build_request(RECEIPT_OPERATION, parties, data).body
    ).hexdigest()
    key = receipt_request_key(payment.pk)
    try:
        row = reserve(
            tenant_id, link.pk, CallRequest(RECEIPT_OPERATION, key, digest, key)
        )
    except AdmissionDeniedError:
        return None
    try:
        ticket = claim(tenant_id, row.pk)
    except VersionMovedError:
        ticket = None  # The claim recorded the refusal and released the reservation.
    if ticket is None:
        # Report the call as stored now, never the row as it was reserved.
        with tenant_context(tenant_id):
            return ProviderCall.objects.get(pk=row.pk)
    adapter = ReceiptAdapter(
        SerproAdapter(_transport(cast("Environment", environment)), parties, data)
    )
    # A 403 is owned when its result is recorded (`work.own_recorded_denial`).
    try:
        perform(ticket, adapter)
    except AdmissionDeniedError:
        # Only a refusal the protocol recorded and committed on the call (a
        # dispatch refusal, first or after a 401 retry) is reported as stored;
        # anything else, such as a settlement's budget error, propagates.
        with tenant_context(tenant_id):
            recorded = ProviderCall.objects.filter(
                pk=row.pk, state__in=RECORDED_REFUSALS
            ).exists()
        if not recorded:
            raise
    with tenant_context(tenant_id):
        call = ProviderCall.objects.get(pk=row.pk)
    if call.state == CallState.SUCCESS and adapter.pdf is not None:
        try:
            ingest_system_document(
                tenant_id=tenant_id,
                client_id=client.pk,
                origin=AcquisitionOrigin.FEDERAL_PROVIDER,
                receipt_ref=str(call.pk),
                payload=adapter.pdf,
                filename=f"comprovante-pagamento-{payment.pk}.pdf",
                content_type="application/pdf",
                retention_class="fiscal_evidence",
            )
        except (UploadScannerOff, UploadRejected) as error:
            # The receipt was issued and billed; it is never requested again
            # automatically. The section shows "emitido, mas nao armazenado".
            logger.warning(
                "PAGTOWEB receipt not stored",
                extra={"code": type(error).__name__, "call": str(call.pk)},
            )
    return call
