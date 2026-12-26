"""The "Receita Federal" payments section of the workspace and the cycle (plan A9).

Firm-side only and drawn only while `federal_checks` is on. Honest vocabulary
(A7.7): a payment reads as confirmed only when it came from a `producao` call with
the owner's real-data approval and was associated with a DAS obligation; simulated,
trial and homologation answers say so. An empty answer is "nada localizado", never
"not paid". Constant query count: consultations, payments, their receipt calls
and the receipt documents, whatever the number of rows.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum, auto
from typing import TYPE_CHECKING, Final
from uuid import uuid4

from django.conf import settings
from django.utils import timezone

from apps.authz.services import can
from apps.core.flags import tenant_has
from apps.core.tenancy import tenant_context
from apps.integrations.authority import Admission, authority_for
from apps.integrations.call_models import CallState, ProviderCall, ProviderCallAttempt
from apps.integrations.call_unopened import UNOPENED_RESULT
from apps.integrations.models import AuthorityStatus
from apps.integrations.serpro.denials import (
    DenialCause,
    denial_cause,
    denial_text,
    is_denial_code,
)
from apps.integrations.serpro.models import (
    ACTIVE_QUERY_STATES,
    PaymentQuery,
    PaymentQueryState,
    RefusedStage,
)
from apps.integrations.serpro.pagtoweb import PAGE_OPERATION
from apps.integrations.serpro.payments import (
    CHECKS,
    FIRM_REFUSALS,
    FLAG,
    client_authority,
    page_numbers,
    receipt_request_key,
)
from apps.integrations.serpro.termo_state import termo_in_force, termo_sent_unsettled
from apps.integrations.serpro.work import (
    ADMISSION_REFUSED,
    BLOCK_PREFIX,
    CLEARED_PREFIX,
    CLIENT_ABSENT,
    ISSUE_PREFIX,
    TERMO_NOT_IN_FORCE,
    TERMO_PREFIX,
    firm_reason,
    frozen_code,
    issue_identity,
    open_issues,
)
from apps.obligations.models import (
    Document,
    FederalEnvironment,
    FederalPayment,
    FederalPaymentType,
)

if TYPE_CHECKING:
    from datetime import date
    from uuid import UUID

    from apps.accounts.models import User
    from apps.clients.models import ClientCompany
    from apps.integrations.authority import AuthorityDecision

HISTORY: Final = 5
# A firm-side admission refusal: never the client's procuracao (AXRM-045).


class PaymentBadge(StrEnum):
    """The partials/ui/status_badge.html states this section draws."""

    CONFIRMED = auto()
    PENDING = auto()
    UNKNOWN = auto()
    BLOCKED = auto()
    DANGER = auto()


QUERY_BADGES: Final[dict[str, str]] = {
    PaymentQueryState.NA_FILA: PaymentBadge.PENDING,
    PaymentQueryState.EM_ANDAMENTO: PaymentBadge.PENDING,
    PaymentQueryState.SEM_PROCURACAO: PaymentBadge.BLOCKED,
    PaymentQueryState.COTA_ESGOTADA: PaymentBadge.BLOCKED,
    PaymentQueryState.FALHA: PaymentBadge.DANGER,
    PaymentQueryState.INCERTO: PaymentBadge.UNKNOWN,
}
RECEIPT_LABELS: Final[dict[str, str]] = {
    CallState.RESERVED: "Emissão do comprovante na fila",
    CallState.CLAIMED: "Emissão do comprovante em andamento",
    CallState.STARTED: "Emissão do comprovante em andamento",
    CallState.DENIED: "Sem procuração (código 00004): comprovante não emitido",
    CallState.QUOTA: "Limite de consultas atingido: comprovante não emitido",
    CallState.AUTHORITY: "Emissão bloqueada pela autorização",
    CallState.PAUSED: "Integração pausada: comprovante não emitido",
    CallState.UNCERTAIN: "Resultado da emissão incerto: confira antes de repetir",
    CallState.FAILED: "Falha na emissão do comprovante",
}
COLUMNS: Final[tuple[dict[str, object], ...]] = (
    {"label": "Documento"},
    {"label": "Tipo"},
    {"label": "Pago em"},
    {"label": "Valor total", "numeric": True},
    {"label": "Situação"},
    {"label": "Comprovante"},
)


def _plural(count: int, singular: str, plural: str) -> str:
    return f"{count} {singular if count == 1 else plural}"


def firm_refusal(code: str) -> bool:
    """Whether a failure code names a firm-side admission refusal."""
    return code in FIRM_REFUSALS or firm_reason(code) or code.startswith(CLEARED_PREFIX)


DISPATCH_TEXT: Final = "no envio, depois de reservada e assumida, antes do 1º byte"
# How far the refused page had gone, by the stage and the attempt frozen with the
# refusal. A retry's claim checks admission before it books the retry, so it was
# never reserved; a sent page is never refused at its reservation (AXRM-045).
STAGE_TEXT: Final[dict[tuple[str, bool], str]] = {
    (RefusedStage.RESERVA, False): "ao ser reservada",
    (RefusedStage.CLAIM, False): "ao ser assumida para envio, depois de reservada",
    (RefusedStage.CLAIM, True): "ao ser assumida para envio",
    (RefusedStage.ENVIO, False): DISPATCH_TEXT,
    (RefusedStage.ENVIO, True): DISPATCH_TEXT,
}


def stage_text(query: PaymentQuery) -> str:
    """Return the recorded stage's words, or '' when none applies."""
    return STAGE_TEXT.get((query.refused_stage, query.refused_retry), "")


def refused_page(query: PaymentQuery) -> int:
    """Return the refused page: the one the winning settlement had locked."""
    return query.pages_fetched + 1


def refused_at(query: PaymentQuery) -> str:
    """State 'A página N foi recusada <stage>', naming a retry's new attempt."""
    number = refused_page(query)
    which = (
        f"A nova tentativa da página {number}"
        if query.refused_retry
        else f"A página {number}"
    )
    return f"{which} foi recusada {stage_text(query)}"


def firm_refusal_text(query: PaymentQuery) -> str:
    """Name a firm-side refusal by its recorded code, and its stage when recorded."""
    code = query.failure_code
    staged = bool(stage_text(query))
    if code == "termo_ausente":
        opening = refused_at(query) if staged else "A consulta parou"
        return (
            f"{opening}: não havia termo de autorização do escritório em vigor; "
            f"{UNCHANGED}."
        )
    if code == ADMISSION_REFUSED:
        if staged:
            return f"{refused_at(query)}, sem registro da causa; {UNCHANGED}."
        return f"A admissão recusou a consulta sem registrar a causa; {UNCHANGED}."
    cause = code.removeprefix(CLEARED_PREFIX)
    denial = frozen_code(cause) or (
        cause.removeprefix(BLOCK_PREFIX) if cause.startswith(BLOCK_PREFIX) else ""
    )
    if denial:
        kind = f"código {denial}"
    elif cause.startswith(ISSUE_PREFIX):
        kind = "pendência sem código 403 registrado"
    else:
        kind = f"registro {cause}"
    if staged:
        return (
            f"{refused_at(query)}, por um bloqueio do escritório ({kind}); {UNCHANGED}."
        )
    return (
        f"A admissão recusou a consulta por um bloqueio do escritório ({kind}); "
        f"{UNCHANGED}."
    )


UNCHANGED: Final = "a procuração do cliente não foi alterada"


def _client_refusal_text(query: PaymentQuery) -> str:
    """Name the client's refusal by its recorded code, and its stage when recorded."""
    code = query.failure_code
    if code != CLIENT_ABSENT:
        return (
            "A Receita respondeu por falta da procuração eletrônica do cliente "
            f"(código {code})."
        )
    absent = "a procuração eletrônica do cliente (00004)"
    if not stage_text(query):
        return f"A admissão recusou a consulta: {absent} não estava em vigor."
    if query.refused_stage == RefusedStage.RESERVA:
        return f"{refused_at(query)}: {absent} não estava em vigor."
    if query.refused_retry:
        # Only the refused retry is proven: the page's first send is stated apart.
        return (
            f"{refused_at(query)}: {absent} não estava em vigor para essa nova "
            "tentativa."
        )
    # The reservation admitted this same authority before it was refused.
    number = refused_page(query)
    return (
        f"{refused_at(query)}: {absent} estava em vigor quando a página "
        f"{number} foi reservada e deixou de estar antes do envio."
    )


@dataclass(frozen=True, slots=True)
class PageFact:
    """What one page's call and its attempts record: sent, billed, refused."""

    number: int
    sent: bool
    billed: str
    refused: bool
    code: str = ""
    unsure: bool = False


# The budget's own refusal reasons, each stated exactly. A cap reason does not
# record whether the firm's or the platform's ceiling refused (AXRM-045).
QUOTA_REASONS: Final = {
    "cota_esgotada": "o limite mensal de consultas acabou",
    "cota_ausente": "não há limite mensal de consultas configurado",
    "tarifa_ausente": "não há tarifa cadastrada para esta consulta",
    "tarifa_invalida": "a tarifa cadastrada para esta consulta é inválida",
    "reserva_ausente": "a reserva de custo da página não foi encontrada",
    "reserva_vencida": "a reserva de custo da página venceu antes do envio",
}
# A retry's own reason where the page-wide one would narrate its first send.
RETRY_REASONS: Final = {
    "reserva_vencida": (
        "a reserva de custo dessa nova tentativa venceu antes de ela ser enviada"
    ),
    "reserva_ausente": "a reserva de custo dessa nova tentativa não foi encontrada",
}
# Recorded by older releases without the budget's reason.
LEGACY_QUOTA: Final = "cota_esgotada_parcial"
QUOTA_LABEL: Final = "Recusada pelo controle de custos"
# An attempt's definitive observation; replay may also leave a provisional one.
DEFINITIVE: Final = "result"
# An attempt recorded with one of these codes ended before its first byte.
UNSENT: Final = frozenset({"dispatch_never_sent", UNOPENED_RESULT.provider_code})


def _attempt_charge(rows: list[ProviderCallAttempt]) -> str:
    """Decide one attempt's charge by meaning, never by the order rows are read.

    Its definitive result decides; without one, a recorded charge is never lost
    to a provisional unknown (AXRM-045).
    """
    definitive = [row.billed for row in rows if row.observation == DEFINITIVE]
    if definitive:
        return definitive[0]
    charges = {row.billed for row in rows}
    if "sim" in charges:
        return "sim"
    return "desconhecido" if "desconhecido" in charges else "nao"


def _fact(
    number: int, call: ProviderCall, attempts: list[ProviderCallAttempt]
) -> PageFact:
    """Read one page: sent if an attempt not proven unsent has a recorded answer.

    A retry's claim clears the call's dispatch start, so an earlier attempt
    (a 401, say) is still a send when the retry is then refused (AXRM-045).
    """
    unsent = {row.attempt_id for row in attempts if row.provider_code in UNSENT}
    kept = [row for row in attempts if row.attempt_id not in unsent]
    by_attempt: dict[object, list[ProviderCallAttempt]] = {}
    for attempt in kept:
        by_attempt.setdefault(attempt.attempt_id, []).append(attempt)
    charges = [_attempt_charge(rows) for rows in by_attempt.values()]
    if call.dispatch_started_at is not None and call.x_request_tag not in unsent:
        answered = call.x_request_tag in by_attempt
        charges.append(call.billed if answered else "desconhecido")
    if "sim" in charges:
        billed = "sim"
    elif "desconhecido" in charges:
        billed = "desconhecido"
    else:
        billed = "nao"
    refused = call.state == CallState.QUOTA
    sent = any(row.http_status for row in kept)
    unsure = bool(charges) and not sent
    return PageFact(number, sent, billed, refused, call.provider_code, unsure)


def page_calls(queries: list[PaymentQuery]) -> dict[object, list[PageFact]]:
    """Each consultation's recorded page facts by page number, in two lookups."""
    owners = {
        key: (query.pk, number)
        for query in queries
        for key, number in page_numbers(query).items()
    }
    calls = list(
        ProviderCall.objects.filter(
            client_id__in={query.client_id for query in queries},
            request_key__in=list(owners),
        )
    )
    attempts: dict[object, list[ProviderCallAttempt]] = {call.pk: [] for call in calls}
    for attempt in ProviderCallAttempt.objects.filter(call_id__in=list(attempts)):
        attempts[attempt.call_id].append(attempt)
    found: dict[object, list[PageFact]] = {query.pk: [] for query in queries}
    for call in calls:
        owner, number = owners[call.request_key]
        found[owner].append(_fact(number, call, attempts[call.pk]))
    for pages in found.values():
        pages.sort(key=lambda page: page.number)
    return found


def _pages(numbers: list[int]) -> str:
    if len(numbers) == 1:
        return f"a página {numbers[0]}"
    if numbers == list(range(numbers[0], numbers[-1] + 1)):
        joined = f"{numbers[0]} a {numbers[-1]}"
        if len(numbers) == 2:  # noqa: PLR2004 - a pair reads "1 e 2"
            joined = f"{numbers[0]} e {numbers[1]}"
    else:
        joined = ", ".join(map(str, numbers[:-1])) + f" e {numbers[-1]}"
    return f"as páginas {joined}"


def page_facts(pages: list[PageFact]) -> str:
    """State which pages were sent and billed, and of which neither is known.

    A page is billed only when a call or attempt records a charge: a 204 or a
    401 is sent without one (AXRM-045).
    """
    sent = [page.number for page in pages if page.sent]
    if unsure := [page.number for page in pages if page.unsure]:
        was, s = ("foi", "") if len(unsure) == 1 else ("foram", "s")
        known = f"{page_facts([p for p in pages if p.sent])} " if sent else ""
        text = f"Não se sabe se {_pages(unsure)} {was} enviada{s} "
        return f"{known}{text}nem se {was} cobrada{s}."
    if not sent:
        return "Nenhuma página foi enviada."
    billing = {page.number: page.billed for page in pages if page.sent}
    billed = [number for number in sent if billing[number] == "sim"]
    unknown = [number for number in sent if billing[number] == "desconhecido"]
    free = [number for number in sent if number not in billed + unknown]
    one = len(sent) == 1
    text = f"{_pages(sent)} {'foi enviada' if one else 'foram enviadas'}"
    text = f"{text[0].upper()}{text[1:]}"
    if billed == sent:
        return f"{text} e {'cobrada' if one else 'cobradas'}."
    if not billed and not unknown:
        return f"{text}, sem cobrança."
    parts = []
    if billed:
        verb = "foi cobrada" if len(billed) == 1 else "foram cobradas"
        parts.append(f"{_pages(billed)} {verb}")
    if unknown:
        parts.append(f"a cobrança não é conhecida para {_pages(unknown)}")
    if free:
        parts.append(f"{_pages(free)} sem cobrança")
    return f"{text}: {'; '.join(parts)}."


def quota_refusal(query: PaymentQuery, pages: list[PageFact]) -> bool:
    """Whether the budget's refusal is what closed the consultation.

    Only the cause it was closed with counts: a budget code, or the code a
    refused page call records. A stale runner's later refusal never does.
    """
    code = query.failure_code
    return query.state == PaymentQueryState.COTA_ESGOTADA or (
        query.state == PaymentQueryState.FALHA
        and (
            code in QUOTA_REASONS
            or code == LEGACY_QUOTA
            or any(page.refused and page.code == code for page in pages)
        )
    )


def _quota_text(query: PaymentQuery, pages: list[PageFact]) -> str:
    """Name the budget's own recorded reason, and the page or retry it refused.

    With a recorded stage it names that page, attempt and stage; an older or
    unstaged refusal keeps its wording (AXRM-045).
    """
    code = query.failure_code
    if stage_text(query):
        reason = RETRY_REASONS.get(code) if query.refused_retry else None
        reason = reason or QUOTA_REASONS.get(code)
        cause = f": {reason}." if reason else f" (registro {code})."
        return f"{refused_at(query)}, pelo controle de custos{cause}"
    cited = [page for page in pages if page.refused and page.code == code]
    refused = cited or [page for page in pages if page.refused]
    if not refused:
        which = "a consulta"
    elif refused[-1].sent:
        which = f"a nova tentativa da página {refused[-1].number}"
    else:
        which = _pages([refused[-1].number])
    refusal = f"O controle de custos recusou {which} antes do envio"
    if code in QUOTA_REASONS:
        return f"{refusal}: {QUOTA_REASONS[code]}."
    return f"{refusal} (registro {code})."


def query_label(query: PaymentQuery) -> str:
    """Name the row's badge: only a spent cap reads as the limit reached."""
    if query.state == PaymentQueryState.COTA_ESGOTADA and (
        query.failure_code != "cota_esgotada"
    ):
        return QUOTA_LABEL
    return PaymentQueryState(query.state).label


# A refusal's recorded condition as it is now (AXRM-045 panel part). Only that
# same condition is read: the termo actually in force today (a sent renewal or a
# version move proves nothing), that same issue's state, the client's authority
# decision. A refusal recorded with no identity for its blocker claims nothing.
TERMO_NOW: Final = {
    "vigente": "Há agora um termo do escritório em vigor; consulte novamente.",
    "sem_resultado": (
        "O envio de um termo novo foi iniciado, mas não há resultado registrado; o "
        "termo do escritório segue fora de vigor."
    ),
    "fora": "O termo do escritório segue fora de vigor; envie um termo novo.",
}
ISSUE_NOW: Final = {
    True: "Essa pendência do escritório continua aberta.",
    False: "Essa pendência do escritório já foi encerrada; consulte novamente.",
}
# `evaluate_record`'s reason for a verified authority whose validity starts later.
NOT_YET_IN_FORCE: Final = "ainda_nao_vigente"


@dataclass(frozen=True, slots=True)
class Present:
    """What holds now for the refusals one panel lists, read once for the panel.

    The client's PAGTOWEB authority per link, the firm termo per connection and
    which recorded firm issues are still open.
    """

    authority: dict[UUID, AuthorityDecision]
    termo: dict[UUID, str]
    open_issues: frozenset[str]


def _condition(query: PaymentQuery) -> str:
    """Name the recorded condition a refusal's present sentence reads, or ''."""
    if query.state == PaymentQueryState.SEM_PROCURACAO:
        return "cliente"
    code = query.failure_code
    if query.state != PaymentQueryState.FALHA or not firm_refusal(code):
        return ""
    cause = code.removeprefix(CLEARED_PREFIX)
    if cause in {"termo_ausente", TERMO_NOT_IN_FORCE} or cause.startswith(TERMO_PREFIX):
        return "termo"
    return "pendencia" if cause.startswith(ISSUE_PREFIX) else ""


def _termo_now(connection_id: UUID) -> str:
    if termo_in_force(connection_id, timezone.localdate()):
        return "vigente"
    return "sem_resultado" if termo_sent_unsettled(connection_id) else "fora"


def read_present(queries: list[PaymentQuery]) -> Present:
    """Read the present state the listed refusals are worded by, once per panel."""
    by_kind: dict[str, list[PaymentQuery]] = {}
    for query in queries:
        by_kind.setdefault(_condition(query), []).append(query)
    if not set(by_kind) - {""}:
        return Present({}, {}, frozenset())
    one_per_link = {query.link_id: query for query in by_kind.get("cliente", [])}
    with tenant_context(queries[0].tenant_id):
        authority = {
            link: client_authority(query) for link, query in one_per_link.items()
        }
        termo = {
            connection: _termo_now(connection)
            for connection in {q.link.connection_id for q in by_kind.get("termo", [])}
        }
        issues = [
            q.failure_code.removeprefix(CLEARED_PREFIX)
            for q in by_kind.get("pendencia", [])
        ]
        return Present(authority, termo, open_issues(issues) if issues else frozenset())


def _client_now(decision: AuthorityDecision) -> str:
    """State the client's PAGTOWEB authority now, worded from its decision."""
    if decision.usable:
        return "A procuração do cliente está em vigor agora; consulte novamente."
    record = decision.record
    if decision.reason == NOT_YET_IN_FORCE and record and record.valid_from:
        action = "já foi verificada" if record.verified_by_id else "foi registrada"
        return (
            f"A procuração do cliente {action} e vale a partir de "
            f"{record.valid_from:%d/%m/%Y}; consulte a partir dessa data."
        )
    if decision.reason == AuthorityStatus.VERIFICACAO_PENDENTE:
        return "A procuração do cliente foi registrada e aguarda verificação."
    if decision.state is Admission.EXPIRED:
        return "A procuração do cliente está vencida; registre e verifique uma nova."
    if decision.state is Admission.MISSING:
        return (
            "Não há procuração do cliente em vigor; registre e verifique a procuração."
        )
    return ""


def present_text(query: PaymentQuery, present: Present) -> str:
    """State a refusal's recorded condition as it is now, or '' when none is known."""
    match _condition(query):
        case "cliente":
            return _client_now(present.authority[query.link_id])
        case "termo":
            return TERMO_NOW[present.termo[query.link.connection_id]]
        case "pendencia":
            cause = query.failure_code.removeprefix(CLEARED_PREFIX)
            return ISSUE_NOW[issue_identity(cause) in present.open_issues]
    return ""


def query_detail(
    query: PaymentQuery, pages: list[PageFact], present: Present | None = None
) -> str:
    """Explain the consultation's state and which of its pages were sent and billed.

    The page facts come from the consultation's recorded page calls and their
    attempts, never from its page counter (AXRM-045). With `present`, a refusal
    then states its recorded condition as it is now.
    """
    if query.state in ACTIVE_QUERY_STATES:
        active = "Consulta em andamento. A página é atualizada ao recarregar."
        known = any(page.sent or page.unsure for page in pages)
        return f"{active} {page_facts(pages)}" if known else active
    if quota_refusal(query, pages):
        return f"{_quota_text(query, pages)} {page_facts(pages)}"
    detail = f"{_outcome(query)} {page_facts(pages)}"
    now = present_text(query, present) if present else ""
    return f"{detail} {now}" if now else detail


def _outcome(query: PaymentQuery) -> str:  # noqa: PLR0911 - one per state
    """Explain one consultation without inferring anything about non-payment."""
    code = query.failure_code
    match query.state:
        case PaymentQueryState.ENCONTRADO:
            found = _plural(
                query.payments_found, "pagamento encontrado", "pagamentos encontrados"
            )
            matched = _plural(
                query.matched_count, "associado a DAS", "associados a DAS"
            )
            return f"{found}; {matched}."
        case PaymentQueryState.NADA_LOCALIZADO:
            return (
                "Nenhum pagamento localizado no intervalo consultado. "
                "Isso não indica falta de pagamento."
            )
        case PaymentQueryState.SEM_PROCURACAO:
            return _client_refusal_text(query)
        case PaymentQueryState.FALHA if firm_refusal(code):
            return firm_refusal_text(query)
        case PaymentQueryState.FALHA | PaymentQueryState.INCERTO if is_denial_code(
            code
        ):
            return f"{denial_text(code)} Consulta não repetida."
        case PaymentQueryState.INCERTO:
            return (
                f"O resultado é incerto (registro {code}). Confira com a equipe "
                "antes de repetir."
            )
        case _ if code == "limite_de_paginas":
            return (
                "A consulta atingiu o limite de 10 páginas; o resultado pode estar "
                "incompleto."
            )
        case _ if stage_text(query):
            return f"{refused_at(query)} (registro {code})."
        case _:
            return f"A consulta não foi concluída (registro {code})."


@dataclass(frozen=True, slots=True)
class QueryRow:
    """One consultation in the history."""

    query: PaymentQuery
    label: str
    badge: str
    detail: str
    environment_label: str


@dataclass(frozen=True, slots=True)
class PaymentRow:
    """One payment, its association and its receipt state."""

    payment: FederalPayment
    tipo_label: str
    status_label: str
    badge: str
    receipt_label: str
    may_request_receipt: bool


@dataclass(frozen=True, slots=True)
class FederalPaymentsPanel:
    """Everything the section draws for one client and competence."""

    period: date
    queries: list[QueryRow]
    matched: list[PaymentRow]
    unmatched: list[PaymentRow]
    may_run: bool
    needs_authority: bool
    running: bool
    latest_id: str
    nonce: str
    columns: tuple[dict[str, object], ...] = COLUMNS


def _environment_label(environment: str) -> str:
    try:
        return FederalEnvironment(environment).label
    except ValueError:
        return "Ambiente desconhecido"


def _official(payment: FederalPayment, environment: str) -> bool:
    return (
        payment.matched_obligation_id is not None
        and environment == FederalEnvironment.PRODUCAO
        and settings.PROVIDER_REAL_DATA_APPROVED is True
    )


def _status(payment: FederalPayment, environment: str) -> tuple[str, str]:
    if _official(payment, environment):
        return PaymentBadge.CONFIRMED, "Pagamento encontrado na Receita"
    if payment.matched_obligation_id is not None:
        return (
            PaymentBadge.UNKNOWN,
            (
                f"Associado ao DAS ({_environment_label(environment)}: "
                "não confirma pagamento)"
            ),
        )
    return PaymentBadge.UNKNOWN, "Não associado a obrigação"


def _receipt(call: ProviderCall | None, document: Document | None) -> str:
    if call is None:
        return "Não solicitado"
    if call.state == CallState.SUCCESS:
        if document is None:
            return "Comprovante emitido, mas não armazenado"
        return "Comprovante armazenado (somente equipe; verificação antivírus)"
    if call.state == CallState.DENIED and (
        denial_cause(call.provider_code) != DenialCause.PROCURACAO_CLIENTE
    ):
        return f"{denial_text(call.provider_code)} Comprovante não emitido."
    return RECEIPT_LABELS.get(call.state, "Situação do comprovante desconhecida")


def federal_payments_panel(
    user: User, client: ClientCompany, period: date
) -> FederalPaymentsPanel | None:
    """Build the section for a client the caller already loaded through its portfolio.

    None while `federal_checks` is off: the section is not drawn at all.
    """
    if not tenant_has(client.tenant_id, FLAG):
        return None
    queries = list(
        PaymentQuery.objects.filter(client_id=client.pk)
        .select_related("link")
        .order_by("-created_at", "-pk")[:HISTORY]
    )
    payments = list(
        FederalPayment.objects.filter(client_id=client.pk, periodo_apuracao=period)
        .select_related("consultation")
        .order_by("data_arrecadacao", "numero_documento")
    )
    keys = {receipt_request_key(payment.pk): payment.pk for payment in payments}
    calls = {
        keys[call.request_key]: call
        for call in ProviderCall.objects.filter(
            client_id=client.pk, request_key__in=list(keys)
        )
    }
    documents = {
        document.acquisition_receipt_ref: document
        for document in Document.objects.filter(
            client_id=client.pk,
            acquisition_receipt_ref__in=[str(call.pk) for call in calls.values()],
        )
    }
    may_run = can(user, CHECKS)
    rows: list[PaymentRow] = []
    for payment in payments:
        environment = payment.consultation.environment
        badge, status = _status(payment, environment)
        call = calls.get(payment.pk)
        rows.append(
            PaymentRow(
                payment=payment,
                tipo_label=FederalPaymentType(payment.tipo).label,
                status_label=status,
                badge=badge,
                receipt_label=_receipt(
                    call, documents.get(str(call.pk)) if call else None
                ),
                may_request_receipt=may_run and call is None,
            )
        )
    running = bool(queries) and queries[0].state in ACTIVE_QUERY_STATES
    calls_by_query = page_calls(queries)
    present = read_present(queries)
    can_consult = may_run and not running
    needs_authority = can_consult and not authority_for(client, PAGE_OPERATION).usable
    return FederalPaymentsPanel(
        period=period,
        queries=[
            QueryRow(
                query=query,
                label=query_label(query),
                badge=QUERY_BADGES.get(query.state, ""),
                detail=query_detail(query, calls_by_query[query.pk], present),
                environment_label=_environment_label(query.environment),
            )
            for query in queries
        ],
        matched=[row for row in rows if row.payment.matched_obligation_id],
        unmatched=[row for row in rows if not row.payment.matched_obligation_id],
        may_run=can_consult and not needs_authority,
        needs_authority=needs_authority,
        running=running,
        latest_id=str(queries[0].pk) if queries else "",
        nonce=uuid4().hex,
    )
