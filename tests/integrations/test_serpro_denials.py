"""AXRM-045: a SERPRO 403 is classified by its documented reason code (A6, RS-2).

Table-driven over every HTTP 403 code of the official message table (fixture read
2026-11-22): cause, owner, effect on the client's authority, billing and copy.
Only the client-procuracao group demotes an authority; a firm-termo code opens
the firm issue, which refuses that firm's next calls; a platform code holds SERPRO
for every tenant and raises one operator alert; a provider failure demotes
nothing; an unknown code is `incerto`. No 403 is ever re-sent.
"""

import hashlib
import json
import threading
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta
from importlib import import_module
from importlib.util import find_spec
from io import StringIO
from pathlib import Path
from types import ModuleType
from typing import Any, Final
from uuid import UUID, uuid4

import pytest
import sentry_sdk
from django.apps import apps as django_apps
from django.core.management import call_command, get_commands
from django.db import IntegrityError, connection, transaction
from django.db.models import F
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from pytest_django.fixtures import SettingsWrapper

from apps.clients.models import ClientCompany
from apps.core.tenancy import tenant_context
from apps.integrations.authority import (
    declare_authority,
    head_record,
    revoke_authority,
    verify_authority,
)
from apps.integrations.budget_models import ProviderBudget, ProviderReservation
from apps.integrations.budget_pricing import BudgetDeniedError
from apps.integrations.call_contracts import AdmissionDeniedError
from apps.integrations.call_models import (
    CallState,
    FirmProviderCall,
    ProviderCall,
    ProviderCallAttempt,
)
from apps.integrations.models import (
    ClientProviderLink,
    IntegrationIssue,
    ProviderConnection,
)
from apps.integrations.serpro import payments
from apps.integrations.serpro.authorization import TermoSubmission, submit_termo
from apps.integrations.serpro.codec import build_request
from apps.integrations.serpro.models import (
    ACTIVE_STATES,
    FirmIntegrationIssue,
    PaymentQuery,
)
from apps.integrations.serpro.parties import termo_parties
from apps.integrations.serpro.payments_panel import federal_payments_panel as panel
from apps.integrations.serpro.payments_panel import page_calls, query_detail
from apps.integrations.serpro.qualification import synthetic_termo
from apps.integrations.serpro.reauthentication import COMPLETE_401
from apps.integrations.serpro.work import ADMISSION_REFUSED, CLIENT_ABSENT, TERMO_PREFIX
from apps.integrations.transport_types import ProviderResponse
from apps.obligations.models import FederalConsultation, FederalPayment
from apps.obligations.models.federal import FederalConsultationKind
from apps.tenants.models import Membership, TenantRole
from tests.fakes.provider import Reply
from tests.integrations import pagtoweb_support as support
from tests.integrations import test_pagtoweb_ownership as ownership
from tests.integrations.pagtoweb_support import World, denied, page, world
from tests.integrations.serpro_support import serpro_module
from tests.integrations.test_pagtoweb import receipts, runner, settled
from tests.integrations.test_pagtoweb_ownership import lease_runs_out
from tests.integrations.test_transport_privacy import captured_events

__all__ = ["world"]
# Only the flows touch the database; the table and code checks are pure.
DB: Final = pytest.mark.django_db(transaction=True)


def history_row(world: World, query: PaymentQuery) -> Any:  # noqa: ANN401
    """The client page's row for one consultation, as staff read it."""
    with tenant_context(query.tenant_id):
        client = ClientCompany.objects.get(pk=query.client_id)
        section = panel(world.termo.actor, client, support.COMPETENCE)
    assert section is not None
    [row] = [row for row in section.queries if row.query.pk == query.pk]
    return row


def _row_parts(world: World, query: PaymentQuery) -> tuple[str, str]:
    """The client page's row for one consultation, split in two parts.

    Its recorded history (the history-only sentence, which the row must start
    with), then what the panel adds about the recorded condition now.
    """
    with tenant_context(query.tenant_id):
        stored = PaymentQuery.objects.get(pk=query.pk)
        past = query_detail(stored, page_calls([stored])[stored.pk])
    detail = str(history_row(world, stored).detail)
    assert detail.startswith(past)
    now = detail.removeprefix(past).strip()
    # Only a client refusal, a termo refusal or a firm-issue refusal states its
    # recorded condition now; every other row stays exactly as recorded.
    cause = stored.failure_code.removeprefix("encerrado-")
    assert (
        not now
        or stored.state == "sem_procuracao"
        or (
            stored.state == "falha"
            and (
                cause in {"termo_ausente", "termo_nao_vigente"}
                or cause.startswith(("termo_nao_vigente-v", "pendencia-"))
            )
        )
    ), now
    return past, now


def history(world: World, query: PaymentQuery) -> str:
    """The client page's recorded history sentence for one consultation."""
    return _row_parts(world, query)[0]


FIXTURE: Final = Path(__file__).parents[1] / "fixtures" / "providers" / "serpro"
TABLE: Final = json.loads((FIXTURE / "mensagens_gerenciador.json").read_text())
PAGE: Final = (
    "https://apicenter.estaleiro.serpro.gov.br/documentacao/api-integra-contador/pt/"
    "mensagens/"
)
CLIENT: Final = "procuracao_cliente"
TERMO: Final = "termo_escritorio"
UNKNOWN: Final = "desconhecida"
# The A6 table (read 2026-11-15), restated as this test's independent oracle.
EXPECTED: Final[dict[str, tuple[str, ...]]] = {
    CLIENT: ("022", "032"),
    TERMO: ("019", "020", "053", "054"),
    "credencial_plataforma": tuple(
        f"{n:03d}"
        for n in (3, 4, 5, 13, 14, 15, 16, 18, 25, 26, 27, 37, 38, 41, 42, 45)
    ),
    "servico_nao_elegivel": ("021",),
    "falha_do_provedor": ("031", "033"),
}
CAUSE_OF: Final = {
    number: cause for cause, numbers in EXPECTED.items() for number in numbers
}
DENIALS: Final = [row for row in TABLE["messages"] if row["http_status"] == 403]
# Every other cause ends `falha`.
ENDING: Final = {CLIENT: "sem_procuracao", UNKNOWN: "incerto"}
PLATFORM: Final = frozenset({"credencial_plataforma", "servico_nao_elegivel"})
PLATFORM_016: Final = "AcessoNegado-ICGERENCIADOR-016"
C22: Final = "AcessoNegado-ICGERENCIADOR-022"
TERMO_020: Final = "AcessoNegado-ICGERENCIADOR-020"
A07: Final = "Aviso-ICGERENCIADOR-007"
U98: Final = "Erro-ICGERENCIADOR-098"
U99: Final = "AcessoNegado-ICGERENCIADOR-099"
UNPARSED: Final = "serpro_http_403"


def _code(row: dict[str, Any]) -> str:
    return str(row["code"])


def _number(code: str) -> str:
    return code.rsplit("-", 1)[-1]


def denials_api() -> ModuleType:
    """Assert the classification exists before importing, so the red is an assert."""
    assert find_spec("apps.integrations.serpro.denials") is not None
    return import_module("apps.integrations.serpro.denials")


def alerts_api() -> ModuleType:
    """Assert the operator-alert function exists before importing it."""
    assert find_spec("apps.integrations.operator_alerts") is not None
    return import_module("apps.integrations.operator_alerts")


def platform_rows(name: str, **filters: object) -> list[dict[str, Any]]:
    """Rows of a platform table, read through the registry (none before 45-hold)."""
    return [
        row
        for model in django_apps.get_app_config("integrations").get_models()
        if model.__name__ == name
        for row in model._default_manager.filter(**filters).values()
    ]


def held() -> bool:
    return bool(platform_rows("SerproPlatformHold", held_since__isnull=False))


def active_alerts() -> list[tuple[str, str]]:
    rows = platform_rows("OperatorAlert", cleared_at__isnull=True)
    return sorted((row["code"], row["detail_code"]) for row in rows)


@pytest.fixture
def sentry_events(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, dict[str, Any]]]:
    """Every Sentry message the code under test captures, in order."""
    events: list[tuple[str, dict[str, Any]]] = []

    def capture(message: str, **kwargs: Any) -> None:  # noqa: ANN401
        events.append((message, kwargs))

    monkeypatch.setattr(sentry_sdk, "capture_message", capture)
    return events


def body_403(*codes: str, text: str = "synthetic") -> bytes:
    return json.dumps(
        {
            "status": 403,
            "mensagens": [{"codigo": code, "texto": text} for code in codes],
            "dados": "",
        }
    ).encode()


def effects(
    world: World, client: ClientCompany | None = None
) -> tuple[list[str], str, list[str], list[list[str]]]:
    """Receipt outcomes, the PAGTOWEB head, absence issues and firm-issue refs."""
    with tenant_context(world.termo.tenant.pk):
        head = head_record((client or world.termo.client).pk, "pagtoweb")
        assert head is not None
        absent = IntegrationIssue.objects.filter(reason="autorizacao_ausente")
        return (
            list(FederalConsultation.objects.values_list("outcome", flat=True)),
            str(head.status),
            list(absent.values_list("service", flat=True)),
            list(
                FirmIntegrationIssue.objects.filter(
                    reason="autorizacao_procurador_ausente"
                ).values_list("evidence_refs", flat=True)
            ),
        )


def test_the_fixture_is_the_official_table_and_each_403_code_has_one_cause() -> None:
    # Given the official message table as read on its date.
    assert (TABLE["page"], TABLE["read_on"]) == (PAGE, "2026-11-22")
    assert all(
        row["code"] and row["text"] and type(row["http_status"]) is int
        for row in TABLE["messages"]
    )
    # Then its 403 codes are exactly the A6 groups: none left out, none invented.
    assert sorted(_number(_code(row)) for row in DENIALS) == sorted(CAUSE_OF)
    mapped = denials_api().CAUSES
    assert {code: str(cause) for code, cause in mapped.items()} == {
        _code(row): CAUSE_OF[_number(_code(row))] for row in DENIALS
    }


@pytest.mark.parametrize("bracketed", [False, True], ids=["bare", "bracketed"])
@pytest.mark.parametrize("row", DENIALS, ids=_code)
def test_each_documented_403_keeps_only_its_bounded_code(
    row: dict[str, Any], *, bracketed: bool
) -> None:
    # Given a complete 403 carrying one documented code and its official text.
    code = _code(row)
    wire = f"[{code}]" if bracketed else code
    result = serpro_module("adapter").classify(
        "SP-PAG", ProviderResponse(403, body_403(wire, text=row["text"]))
    )
    # Then a billed denial keeps the code alone, and the code names one cause.
    assert (result.state, result.billed, result.provider_code) == (
        "negada",
        "sim",
        code,
    )
    assert row["text"] not in repr(result)
    assert denials_api().denial_cause(code) == CAUSE_OF[_number(code)]
    assert getattr(result, "denial_cause", "") == CAUSE_OF[_number(code)]


@pytest.mark.parametrize(
    "operation", ["SP-TERMO", "SP-SIT-P", "SP-SIT-R", "SP-PAG", "SP-COMP", "SP-DAS"]
)
def test_the_adapter_returns_the_cause_with_the_code_for_every_operation(
    operation: str,
) -> None:
    adapter = serpro_module("adapter")
    denial = adapter.classify(operation, ProviderResponse(403, body_403(TERMO_020)))
    other = adapter.classify(operation, ProviderResponse(500, body_403(TERMO_020)))
    assert (denial.provider_code, getattr(denial, "denial_cause", "")) == (
        TERMO_020,
        TERMO,
    )
    assert getattr(other, "denial_cause", None) == ""


@pytest.mark.parametrize(
    ("raw", "stored"),
    [
        pytest.param(body_403(U99), U99, id="unlisted"),
        pytest.param(body_403(f"[{A07}]"), A07, id="unlisted-bracketed"),
        pytest.param(body_403(U98, U99), U98, id="first-unlisted"),
        pytest.param(body_403(U99, f"[{TERMO_020}]"), TERMO_020, id="catalogued"),
        pytest.param(body_403("Erro-Procuracao-00004"), UNPARSED, id="service-code"),
        pytest.param(body_403("Bearer synthetic-token"), UNPARSED, id="text"),
        pytest.param(body_403(f"[{C22}"), UNPARSED, id="open-bracket"),
        pytest.param(body_403(f"x{C22}]"), UNPARSED, id="close-bracket"),
        pytest.param(body_403(f"{C22}2"), UNPARSED, id="long-number"),
        pytest.param(body_403(), UNPARSED, id="no-code"),
        pytest.param(
            b'{"mensagens":["x",{"codigo":7},{"texto":"y"},{"codigo":"%s"}]}'
            % TERMO_020.encode(),
            TERMO_020,
            id="mixed-messages",
        ),
        pytest.param(b'{"mensagens":"%s"}' % C22.encode(), UNPARSED, id="text-list"),
        pytest.param(b'{"mensagens":7}', UNPARSED, id="number-list"),
        pytest.param(b'[{"codigo":"%s"}]' % C22.encode(), UNPARSED, id="array"),
        pytest.param(b"<html>%s</html>" % C22.encode(), UNPARSED, id="html"),
        pytest.param(b"", UNPARSED, id="empty"),
    ],
)
def test_a_403_keeps_a_catalogued_code_first_and_never_text(
    raw: bytes, stored: str
) -> None:
    result = serpro_module("adapter").classify("SP-PAG", ProviderResponse(403, raw))
    assert (result.state, result.billed, result.provider_code) == (
        "negada",
        "sim",
        stored,
    )
    expected = TERMO if stored == TERMO_020 else UNKNOWN
    assert denials_api().denial_cause(stored) == expected


@DB
@pytest.mark.parametrize("row", DENIALS, ids=_code)
def test_every_documented_403_reaches_only_its_own_owner(
    world: World, row: dict[str, Any], sentry_events: list[Any]
) -> None:
    code = _code(row)
    cause = CAUSE_OF[_number(code)]
    # Given an admitted client whose consultation SERPRO refuses with this code.
    world.script(denied(code=code))
    query = world.consult()
    # Then one billed call, kept with its bounded code whatever the cause ...
    [call] = world.calls()
    assert (call.state, call.billed, call.http_status, call.provider_code) == (
        "negada",
        "sim",
        403,
        code,
    )
    assert world.budget().known_liability == support.CONSULTA_MICROBRL
    ending = ENDING.get(cause, "falha")
    assert (query.state, query.failure_code) == (ending, code)
    # ... and only the owner the code names is touched.
    assert effects(world) == (
        [ending],
        "ausente_detectada" if cause == CLIENT else "ativa",
        ["pagtoweb"] if cause == CLIENT else [],
        [[str(call.pk)]] if cause == TERMO else [],
    )
    # A platform cause holds SERPRO for every tenant, with one alert and event.
    platform = cause in PLATFORM
    assert (held(), active_alerts(), len(sentry_events)) == (
        platform,
        [(f"serpro_{cause}", code)] if platform else [],
        int(platform),
    )
    # And the copy says "Sem procuracao" for the client's own procuracao only.
    detail = history(world, query)
    assert ("falta da procuração" in detail) is (cause == CLIENT)
    if cause != CLIENT:
        expected = denials_api().DENIAL_TEXT[cause]
        assert detail == (
            f"{expected} (código {code}). Consulta não repetida. "
            "A página 1 foi enviada e cobrada."
        )
    # When a person asks again: nothing is re-sent automatically, and a cause
    # whose owner has not acted refuses before any byte.
    world.script(page([]))
    rerun = world.consult(nonce="consulta-2")
    if cause in {"falha_do_provedor", UNKNOWN}:
        assert (rerun.state, len(world.sent())) == ("nada_localizado", 2)
    else:
        assert len(world.sent()) == 1


@DB
def test_a_firm_termo_403_leaves_every_client_authority_and_opens_the_firm_issue(
    world: World,
) -> None:
    # Given a second client of the same firm, with its own verified 00004.
    termo = world.termo
    with tenant_context(termo.tenant.pk):
        other = ClientCompany.objects.create(
            tenant=termo.tenant, legal_name="Outro", cnpj="11444777000161", is_mei=True
        )
        ClientProviderLink.objects.create(
            tenant=termo.tenant,
            client=other,
            connection_id=termo.connection.pk,
            provider_company_ref="synthetic-pagtoweb-b",
            status="ativa",
        )
    support.declare_and_verify(replace(termo, client=other))
    world.script(denied(code=TERMO_020), page([]))
    # When SERPRO refuses the firm's procurador token for the first client.
    query = world.consult()
    [call] = world.calls()
    # Then the firm owns the fix and neither client's authority changed.
    assert (query.state, query.failure_code) == ("falha", TERMO_020)
    assert effects(world)[1:] == ("ativa", [], [[str(call.pk)]])
    assert effects(world, other)[1] == "ativa"
    # And the firm's next call, for the other client, sends nothing and blames
    # the firm, never the other client's procuracao (no absence issue for it).
    refused = payments.consult_payments(
        other, support.WINDOW, actor=None, nonce="consulta-b"
    )
    assert len(world.sent()) == 1
    # The refusal names the block: the firm issue's 020, with its own code.
    assert (refused.state, refused.failure_code) == (
        "falha",
        first_issue(world, TERMO_020),
    )
    detail = history(world, refused)
    assert "procuração do cliente não foi alterada" in detail
    assert TERMO_020 in detail
    assert effects(world, other)[1:3] == ("ativa", [])
    # Neither client gets client work for the firm's denial or the firm's block.
    with tenant_context(termo.tenant.pk):
        assert not IntegrationIssue.objects.exists()


@DB
def test_an_unknown_code_is_incerto_shown_and_never_resent(world: World) -> None:
    world.script(denied(code=U99), page([]))
    query = world.consult()
    assert (query.state, query.failure_code) == ("incerto", U99)
    assert effects(world) == (["incerto"], "ativa", [], [])
    assert U99 in history(world, query)
    assert payments.run_payment_query(query.tenant_id, query.pk).state == "incerto"
    assert len(world.sent()) == 1


@DB
def test_a_firm_termo_403_on_a_receipt_is_firm_work_with_its_own_label(
    world: World,
) -> None:
    # Given one DAS payment found by a successful consultation.
    world.script(page([support.item("DAS000000000045")]))
    world.consult()
    with tenant_context(world.termo.tenant.pk):
        das = FederalPayment.objects.get()
    # When its receipt is refused for the firm's termo, and the click is repeated.
    world.script(denied(code=TERMO_020), page([]))
    tenant, actor = world.termo.tenant.pk, world.termo.actor
    call = payments.emit_payment_receipt(tenant, das.pk, actor.pk)
    assert call is not None
    assert (call.state, call.billed, call.provider_code) == ("negada", "sim", TERMO_020)
    assert payments.emit_payment_receipt(tenant, das.pk, actor.pk) == call
    # Then the firm owns it, the client's authority holds, and the label says so.
    assert effects(world)[1:] == ("ativa", [], [[str(call.pk)]])
    with tenant_context(tenant):
        section = panel(actor, world.termo.client, support.COMPETENCE)
    assert section is not None
    label = (
        "A Receita recusou o termo de autorização do escritório; a procuração do "
        f"cliente não foi alterada (código {TERMO_020}). Comprovante não emitido."
    )
    assert [row.receipt_label for row in section.matched] == [label]
    assert len(world.sent("/Emitir")) == 1


@pytest.mark.parametrize(
    ("state", "code", "detail"),
    [
        (
            "falha",
            "limite_de_paginas",
            "A consulta atingiu o limite de 10 páginas",
        ),
        (
            "falha",
            "resposta_pagtoweb_invalida",
            "A consulta não foi concluída (registro resposta_pagtoweb_invalida).",
        ),
        (
            "incerto",
            "pagina_nao_registrada",
            "O resultado é incerto (registro pagina_nao_registrada).",
        ),
        (
            "falha",
            "termo_ausente",
            "A consulta parou: não havia termo de autorização do escritório",
        ),
    ],
    ids=["page-limit", "failure", "uncertain", "firm-termo"],
)
def test_a_failure_that_is_not_a_403_keeps_its_own_copy(
    state: str, code: str, detail: str
) -> None:
    query = PaymentQuery(state=state, failure_code=code, pages_fetched=10)
    assert query_detail(query, []).startswith(detail)


def test_a_call_result_refuses_a_cause_that_is_not_a_closed_code() -> None:
    contracts = import_module("apps.integrations.call_contracts")
    fields = contracts.CallResult.__dataclass_fields__
    assert "denial_cause" in fields
    # A denial code requires its own closed cause; None is never a cause.
    for missing in (None, "", "falha_do_provedor"):
        with pytest.raises(ValueError, match="Invalid minimized provider result"):
            contracts.CallResult("negada", 403, TERMO_020, "sim", denial_cause=missing)
    with pytest.raises(ValueError, match="Invalid minimized provider result"):
        contracts.CallResult(
            "falhou", 500, "serpro_http_500", "nao", denial_cause=TERMO
        )
    valid = contracts.CallResult("negada", 403, TERMO_020, "sim", denial_cause=TERMO)
    assert valid.denial_cause == TERMO
    for invented in ("Bearer x", "inventada"):
        with pytest.raises(ValueError, match="Invalid minimized provider result"):
            contracts.CallResult("negada", 403, TERMO_020, "sim", denial_cause=invented)


@DB
def test_a_missing_firm_termo_is_the_firms_failure_never_the_clients(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(payments, "termo_parties", lambda *_args: None)
    query = world.consult()
    assert (query.state, query.failure_code) == ("falha", "termo_ausente")
    assert effects(world)[1:3] == ("ativa", [])
    # A firm-side failure opens no client work at all.
    with tenant_context(world.termo.tenant.pk):
        assert not IntegrationIssue.objects.exists()
    assert world.sent() == []


def test_a_journal_result_omits_the_cause_and_reads_a_pre_core_receipt() -> None:
    journal = import_module("apps.integrations.journal_schema")
    old = {
        "state": "sucesso",
        "http_status": 200,
        "provider_code": "serpro_http_200",
        "billed": "sim",
        "response_digest": "a" * 64,
        "settled_microbrl": None,
    }
    result = journal._result(old)
    assert result is not None
    assert (result.provider_code, getattr(result, "denial_cause", "")) == (
        "serpro_http_200",
        "",
    )
    # A new 403 receipt is written with the same version-1 keys.
    assert hasattr(journal, "_encode")
    denial = serpro_module("adapter").classify(
        "SP-PAG", ProviderResponse(403, body_403(TERMO_020))
    )

    @dataclass(frozen=True)
    class Holder:
        result: Any

    data = json.loads(journal._encode(Holder(denial)))["result"]
    assert set(data) == set(old)
    # A pre-core 403 receipt reads back with the cause its code names.
    old_403 = {**old, "state": "negada", "http_status": 403, "provider_code": TERMO_020}
    assert journal._result(old_403).denial_cause == TERMO
    assert journal._result(data).provider_code == TERMO_020


@DB
def test_a_firm_block_raised_after_the_reservation_is_named_at_claim(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given the firm issue opens between this page's reservation and its claim.
    work = import_module("apps.integrations.serpro.work")
    real = import_module("apps.integrations.call_protocol").claim

    def claim_after_block(tenant_id: Any, call_id: Any) -> Any:  # noqa: ANN401
        with tenant_context(tenant_id):
            work.own_firm_condition(world.termo.connection, work.PROC_MISSING, ["x"])
        return real(tenant_id, call_id)

    monkeypatch.setattr(payments, "claim", claim_after_block)
    try:
        query = world.consult()
    except Exception as escaped:  # noqa: BLE001 - the defect is an escaping refusal
        pytest.fail(
            f"the claim-time refusal escaped unsettled: {type(escaped).__name__}"
        )
    # Then the refusal names the firm, sends nothing and opens no client work.
    assert (query.state, query.failure_code) == (
        "falha",
        first_issue(world),
    )
    with tenant_context(world.termo.tenant.pk):
        assert not IntegrationIssue.objects.exists()
    assert world.sent() == []


@DB
def test_a_firm_block_cleared_before_the_refusal_settles_is_never_the_clients(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given the firm's block refuses this page's reservation, and is resolved
    # right after, before the refusal settles (the client's 00004 is verified).
    work = import_module("apps.integrations.serpro.work")
    tenant = world.termo.tenant.pk
    with tenant_context(tenant):
        work.own_firm_condition(world.termo.connection, work.PROC_MISSING, ["x"])
    real = import_module("apps.integrations.call_protocol").reserve

    def reserve_then_resolve(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        try:
            return real(*args, **kwargs)
        finally:
            with tenant_context(tenant):
                FirmIntegrationIssue.objects.update(state="resolvida")

    monkeypatch.setattr(payments, "reserve", reserve_then_resolve)
    query = world.consult()
    # Then the refusal is retryable firm-side work, never "sem procuracao".
    # Cleared since: the recorded block (the firm issue) reads as cleared.
    assert (query.state, query.failure_code) == (
        "falha",
        f"encerrado-{first_issue(world)}",
    )
    assert effects(world)[1:3] == ("ativa", [])
    with tenant_context(tenant):
        assert not IntegrationIssue.objects.exists()
    assert "Consulte" not in history(world, query)
    assert world.sent() == []


@DB
def test_a_firm_refusal_recorded_at_dispatch_settles_by_that_cause_on_redelivery(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given the firm's block opens after this page was claimed, so dispatch
    # refuses it, and the worker dies before settling that refusal.
    work = import_module("apps.integrations.serpro.work")
    tenant = world.termo.tenant.pk
    real = import_module("apps.integrations.call_protocol").claim

    def claim_then_block(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        ticket = real(*args, **kwargs)
        with tenant_context(tenant):
            work.own_firm_condition(world.termo.connection, work.PROC_MISSING, ["a"])
        return ticket

    def die(*_args: object, **_kwargs: object) -> None:
        raise SystemExit

    with monkeypatch.context() as patch:
        patch.setattr(payments, "claim", claim_then_block)
        patch.setattr(payments, "_refused", die)
        # The worker dies at settlement; a refusal escaping before it is the defect.
        with pytest.raises((SystemExit, AdmissionDeniedError)) as stopped:
            world.consult()
    assert stopped.type is SystemExit
    # Then the refusal's cause was recorded with it, in its own transaction.
    [call] = world.calls()
    assert (call.state, call.provider_code) == (
        "bloqueada_autoridade",
        first_issue(world),
    )
    # When it is redelivered once the dead runner's lease ends.
    with tenant_context(tenant):
        query = PaymentQuery.objects.get()
    lease_runs_out(world, query.pk)
    settled = payments.run_payment_query(query.tenant_id, query.pk)
    # Then it settles as the firm's, from that record, with no client work.
    assert (settled.state, settled.failure_code) == (
        "falha",
        first_issue(world),
    )
    with tenant_context(tenant):
        assert not IntegrationIssue.objects.exists()
    assert world.sent() == []


@pytest.mark.parametrize(
    "refusal",
    [
        lambda: import_module("apps.integrations.budget_pricing").BudgetDeniedError(
            "tarifa_ausente"
        ),
        lambda: AdmissionDeniedError("bloqueada_autoridade", reason="tarifa_ausente"),
    ],
    ids=["budget", "admission"],
)
def test_every_refusal_keeps_its_reason_through_the_base(refusal: Any) -> None:  # noqa: ANN401
    assert refusal().reason == "tarifa_ausente"
    # And a refusal without one keeps its state code, never a blank.
    assert AdmissionDeniedError("pausado").reason == "pausado"


@DB
def test_a_missing_tariff_refuses_with_its_own_code(
    world: World,
    settings: Any,  # noqa: ANN401
) -> None:
    settings.USAGE_UNIT_PRICES_BRL = {"serpro_emissao": "0.32"}
    query = world.consult()
    assert (query.state, query.failure_code) == ("cota_esgotada", "tarifa_ausente")
    assert world.sent() == []


@DB
def test_a_platform_403_holds_every_tenant_with_one_alert_until_cleared(
    world: World, sentry_events: list[tuple[str, dict[str, Any]]]
) -> None:
    # Given a second firm admitted on the same SERPRO deployment, and a third
    # whose termo is not sent yet.
    second = support.admit(world.gateway)
    third = synthetic_termo("fake")
    world.script(denied(code=PLATFORM_016))
    # When SERPRO refuses the first firm's consultation for the platform's
    # contratante certificate (016).
    first = world.consult()
    assert (first.state, first.failure_code) == ("falha", PLATFORM_016)
    # Then no firm sends another call: not this one, not the second one, which
    # admission refuses at reservation as it refuses a pause ...
    world.consult(nonce="consulta-2")
    refused_b = second.consult(nonce="consulta-b")
    assert (len(world.sent()), second.calls()) == (1, [])
    assert (refused_b.state, refused_b.failure_code) == (
        "falha",
        "integracao_bloqueada",
    )
    # ... and not even a third firm's free termo submission.
    with tenant_context(third.tenant.pk):
        version = ProviderConnection.objects.get(pk=third.connection.pk).version
    submission = TermoSubmission(
        third.connection.pk,
        third.document.pk,
        version,
        third.parties,
        world.gateway.origin,
    )
    with pytest.raises(AdmissionDeniedError) as refused:
        submit_termo(third.actor, third.tenant.pk, submission)
    assert (str(refused.value), world.sent("/Apoiar")) == ("pausada", [])
    # And the platform raised one alert and one Sentry event; no firm or client
    # work opened and no authority changed.
    assert active_alerts() == [("serpro_credencial_plataforma", PLATFORM_016)]
    assert [message for message, _ in sentry_events] == [
        "operator_alert:serpro_credencial_plataforma"
    ]
    assert (effects(world)[1:], effects(second)[1:]) == (
        ("ativa", [], []),
        ("ativa", [], []),
    )
    # When the operator lifts the hold after fixing the credential.
    out = StringIO()
    call_command("serpro_platform_hold", stdout=out)
    status = out.getvalue().splitlines()[0]
    assert status.startswith("serpro_hold=held since=")
    assert status.endswith(f"cause=credencial_plataforma code={PLATFORM_016}")
    out = StringIO()
    call_command("serpro_platform_hold", "--clear", stdout=out)
    assert out.getvalue().strip() == "serpro_hold=lifted; alerts_cleared=1"
    # Then calls go again and the alert is gone.
    world.script(page([]))
    assert second.consult(nonce="consulta-c").state == "nada_localizado"
    assert (held(), active_alerts(), len(world.sent())) == (False, [], 2)


def _revoke(world: World) -> None:
    authority = import_module("apps.integrations.authority")
    with tenant_context(world.termo.tenant.pk):
        head = head_record(world.termo.client.pk, "pagtoweb")
        assert head is not None
        authority.revoke_authority(
            world.termo.actor,
            world.termo.client.pk,
            service="pagtoweb",
            expected_version=head.version,
        )


@DB
def test_a_saved_client_refusal_settles_first_even_once_the_termo_expired(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given the client's 00004 is revoked after claim, so dispatch saves the
    # client's refusal, and the worker dies before settling it.
    real = import_module("apps.integrations.call_protocol").claim

    def claim_then_revoke(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        ticket = real(*args, **kwargs)
        _revoke(world)
        return ticket

    def die(*_args: object, **_kwargs: object) -> None:
        raise SystemExit

    with monkeypatch.context() as patch:
        patch.setattr(payments, "claim", claim_then_revoke)
        patch.setattr(payments, "_refused", die)
        with pytest.raises((SystemExit, AdmissionDeniedError)) as stopped:
            world.consult()
    assert stopped.type is SystemExit
    # When it is redelivered after the firm's termo has expired.
    monkeypatch.setattr(payments, "termo_parties", lambda *_args: None)
    with tenant_context(world.termo.tenant.pk):
        query = PaymentQuery.objects.get()
    lease_runs_out(world, query.pk)
    settled = payments.run_payment_query(query.tenant_id, query.pk)
    # Then the saved refusal decides it, and its receipt and the client's work
    # are written from that record.
    assert (settled.state, settled.failure_code) == (
        "sem_procuracao",
        "autorizacao_ausente",
    )
    assert effects(world)[:3] == (["sem_procuracao"], "revogada", ["pagtoweb"])
    assert world.sent() == []


@DB
def test_a_client_refusal_at_claim_opens_the_clients_absence_issue(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given verified 00004 with no authority issue, revoked after reservation.
    real = import_module("apps.integrations.call_protocol").claim

    def revoke_then_claim(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        _revoke(world)
        return real(*args, **kwargs)

    monkeypatch.setattr(payments, "claim", revoke_then_claim)
    query = world.consult()
    # Then nothing is sent, and the client's absence is owned as its own work.
    assert (query.state, query.failure_code) == (
        "sem_procuracao",
        "autorizacao_ausente",
    )
    assert effects(world)[2] == ["pagtoweb"]
    assert world.sent() == []


def _stopped_at_settlement(
    world: World, monkeypatch: pytest.MonkeyPatch, after_claim: Callable[[], None]
) -> PaymentQuery:
    """Dispatch saves a refusal caused right after the claim; the worker then dies."""
    real = import_module("apps.integrations.call_protocol").claim

    def die(*_args: object, **_kwargs: object) -> None:
        raise SystemExit

    with monkeypatch.context() as patch:

        def claim_then_cause(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
            ticket = real(*args, **kwargs)
            after_claim()
            return ticket

        patch.setattr(payments, "claim", claim_then_cause)
        patch.setattr(payments, "_refused", die)
        with pytest.raises((SystemExit, AdmissionDeniedError)) as stopped:
            world.consult()
    assert stopped.type is SystemExit
    with tenant_context(world.termo.tenant.pk):
        return PaymentQuery.objects.get(client=world.termo.client)


@DB
def test_a_client_refusal_verified_again_before_settling_opens_no_work(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given the client's 00004 revoked after claim, the refusal saved, and the
    # worker dead before settling; then staff verify the procuracao again.
    query = _stopped_at_settlement(world, monkeypatch, lambda: _revoke(world))
    support.declare_and_verify(world.termo)
    lease_runs_out(world, query.pk)
    settled = payments.run_payment_query(query.tenant_id, query.pk)
    # Then the refusal stays history, and no absence work is opened for it.
    assert (settled.state, settled.failure_code) == (
        "sem_procuracao",
        "autorizacao_ausente",
    )
    assert effects(world)[1:3] == ("ativa", [])


@DB
def test_a_cleared_termo_refusal_reads_cleared_though_another_block_opened(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given the firm's termo lapses after this client's claim, so dispatch saves
    # `termo_nao_vigente`, and the worker dies before settling it.
    work = import_module("apps.integrations.serpro.work")
    lapsed = {"now": False}

    def termo_in_force(*args: Any) -> bool:  # noqa: ANN401
        return not lapsed["now"] and real_termo(*args)

    real_termo = work.termo_in_force
    monkeypatch.setattr(work, "termo_in_force", termo_in_force)
    query = _stopped_at_settlement(world, monkeypatch, lambda: lapsed.update(now=True))
    [call] = world.calls()
    assert call.provider_code.startswith("termo_nao_vigente-v")
    # When the termo is in force again, and another client's 020 then opens a
    # different block (the firm issue) on the same connection.
    lapsed["now"] = False
    other = _second_client(world)
    world.script(denied(code=TERMO_020))
    payments.consult_payments(other, support.WINDOW, actor=None, nonce="consulta-b")
    assert effects(world)[3] != []
    # Then this client's redelivered refusal reads as its own cleared block.
    lease_runs_out(world, query.pk)
    settled = payments.run_payment_query(query.tenant_id, query.pk)
    assert (settled.state, settled.failure_code) == (
        "falha",
        f"encerrado-{call.provider_code}",
    )
    detail = history(world, settled)
    assert f"registro {call.provider_code}" in detail
    assert TERMO_020 not in detail


def first_issue(world: World, code: str = "") -> str:
    """The identity a refusal records for the firm's first issue, and its 403."""
    with tenant_context(world.termo.tenant.pk):
        issue = FirmIntegrationIssue.objects.order_by("created_at", "pk").first()
    assert issue is not None
    return f"pendencia-{issue.pk}-" + (code[-3:] if code else "000")


def _second_client(world: World) -> ClientCompany:
    """Another client of the same firm connection, with a verified 00004."""
    termo = world.termo
    with tenant_context(termo.tenant.pk):
        other = ClientCompany.objects.create(
            tenant=termo.tenant, legal_name="Outro", cnpj="11444777000161", is_mei=True
        )
        ClientProviderLink.objects.create(
            tenant=termo.tenant,
            client=other,
            connection_id=termo.connection.pk,
            provider_company_ref="synthetic-pagtoweb-b",
            status="ativa",
        )
    support.declare_and_verify(replace(termo, client=other))
    return other


def _block_without_a_403(world: World) -> None:
    work = import_module("apps.integrations.serpro.work")
    with tenant_context(world.termo.tenant.pk):
        work.own_firm_condition(world.termo.connection, work.PROC_MISSING, ["sem-403"])


@DB
def test_a_resolved_issue_stays_cleared_though_a_replacement_opened(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given an issue citing no 403 refuses this page at dispatch, the worker
    # dies, and that issue is then resolved.
    query = _stopped_at_settlement(
        world, monkeypatch, lambda: _block_without_a_403(world)
    )
    first = first_issue(world)
    [call] = world.calls()
    assert call.provider_code == first
    with tenant_context(world.termo.tenant.pk):
        FirmIntegrationIssue.objects.update(state="resolvida")
    # When another client's 020 opens a replacement issue before this settles.
    other = _second_client(world)
    world.script(denied(code=TERMO_020))
    payments.consult_payments(other, support.WINDOW, actor=None, nonce="consulta-b")
    with tenant_context(world.termo.tenant.pk):
        assert FirmIntegrationIssue.objects.filter(
            state__in=("aberta", "em_tratamento")
        ).exists()
    lease_runs_out(world, query.pk)
    settled = payments.run_payment_query(query.tenant_id, query.pk)
    # Then this refusal's own issue reads as resolved, not revived by the other.
    assert settled.failure_code == f"encerrado-{first}"
    detail = history(world, settled)
    assert "pendência sem código 403 registrado" in detail
    assert "aberta" not in detail


@DB
def test_a_refusals_history_keeps_the_403_frozen_when_it_was_refused(
    world: World,
) -> None:
    # Given A's 020 opens the firm issue, and the firm's next consultation is
    # refused for it: the refusal freezes that 020.
    world.script(denied(code=TERMO_020))
    world.consult()
    refused = world.consult(nonce="consulta-2")
    assert refused.failure_code == first_issue(world, TERMO_020)
    # When the issue's cited call later reads as another firm 403 (016).
    with tenant_context(world.termo.tenant.pk):
        ProviderCall.objects.filter(provider_code=TERMO_020).update(
            provider_code="AcessoNegado-ICGERENCIADOR-016"
        )
    # Then the history still names the 020 that caused it.
    detail = history(world, refused)
    assert TERMO_020 in detail
    assert "016" not in detail


@DB
def test_a_firm_termo_call_403_before_the_run_ends_it_as_the_missing_termo(
    world: World,
) -> None:
    # Given the firm's SP-TERMO call answers 403/020, the termo's own refusal:
    # that firm call (never a client page) opens the issue, and it cites only it.
    termo = world.termo
    world.script(denied(code=TERMO_020))
    with tenant_context(termo.tenant.pk):
        version = ProviderConnection.objects.get(pk=termo.connection.pk).version
    submit_termo(
        termo.actor,
        termo.tenant.pk,
        TermoSubmission(
            termo.connection.pk,
            termo.document.pk,
            version,
            termo.parties,
            world.gateway.origin,
        ),
    )
    # When this client's consultation runs: the refused termo is the head, so
    # the firm has no termo in force and no page is ever reserved.
    refused = world.consult()
    assert world.sent() == []
    # Then it ends as the firm's missing termo, stated as such, never the client's.
    assert (refused.state, refused.failure_code) == ("falha", "termo_ausente")
    detail = history(world, refused)
    assert "não havia termo de autorização do escritório em vigor" in detail
    assert "procuração do cliente não foi alterada" in detail


@DB
def test_a_page_2_block_after_a_billed_page_1_states_both_pages(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given page 1 is full (so page 2 follows), sent and billed; then a firm
    # issue opens before page 2 is reserved.
    real = import_module("apps.integrations.call_protocol").reserve
    reserved = []

    def reserve_then_block(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        reserved.append(1)
        if len(reserved) == 2:
            _block_without_a_403(world)
        return real(*args, **kwargs)

    monkeypatch.setattr(payments, "reserve", reserve_then_block)
    world.script(page(support.darfs(100)))
    refused = world.consult()
    # Then history states page 1 as sent and billed, and page 2 as refused.
    assert (refused.state, refused.pages_fetched, len(world.sent())) == (
        "falha",
        1,
        1,
    )
    detail = history(world, refused)
    # The issue opened before page 2 was reserved: refused at its reservation.
    assert getattr(refused, "refused_stage", None) == "reserva"
    assert (
        "A página 2 foi recusada ao ser reservada, por um bloqueio do escritório"
        in (detail)
    )
    assert "antes do envio" not in detail


@DB
def test_a_termo_gone_on_redelivery_after_a_billed_page_states_that_page(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given page 1 full, sent, billed and committed; the worker stops before it
    # reserves page 2, and the firm's termo is gone before the redelivery.
    real = import_module("apps.integrations.call_protocol").reserve
    reserved = []

    def stop_before_page_2(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        reserved.append(1)
        if len(reserved) == 2:
            raise SystemExit
        return real(*args, **kwargs)

    world.script(page(support.darfs(100)))
    with monkeypatch.context() as patch:
        patch.setattr(payments, "reserve", stop_before_page_2)
        with pytest.raises(SystemExit):
            world.consult()
    with tenant_context(world.termo.tenant.pk):
        query = PaymentQuery.objects.get(client=world.termo.client)
    monkeypatch.setattr(payments, "termo_parties", lambda *_args: None)
    lease_runs_out(world, query.pk)
    settled = payments.run_payment_query(query.tenant_id, query.pk)
    # Then it ends as the missing termo, and history states the billed page 1.
    assert (settled.state, settled.failure_code, settled.pages_fetched) == (
        "falha",
        "termo_ausente",
        1,
    )
    detail = history(world, settled)
    assert "A consulta parou: não havia termo" in detail


@DB
def test_the_block_an_sp_termo_403_opens_freezes_that_firm_calls_code(
    world: World,
) -> None:
    # Given the firm's SP-TERMO call answers 403/020: the issue it opens cites
    # only that firm call, never a client page.
    termo = world.termo
    world.script(denied(code=TERMO_020))
    with tenant_context(termo.tenant.pk):
        version = ProviderConnection.objects.get(pk=termo.connection.pk).version
    submit_termo(
        termo.actor,
        termo.tenant.pk,
        TermoSubmission(
            termo.connection.pk,
            termo.document.pk,
            version,
            termo.parties,
            world.gateway.origin,
        ),
    )
    # Then the block a refusal would record now freezes that call's 020.
    work = import_module("apps.integrations.serpro.work")
    with tenant_context(termo.tenant.pk):
        connection = ProviderConnection.objects.get(pk=termo.connection.pk)
        assert work.firm_block(connection) == first_issue(world, TERMO_020)


@DB
def test_a_partial_quota_after_a_billed_page_ends_by_the_budget_refusal(
    world: World,
) -> None:
    # Given the budget covers one page, and page 1 is full (so page 2 follows).
    with tenant_context(world.termo.tenant.pk):
        ProviderBudget.objects.update(cap_microbrl=300_000)
    world.script(page(support.darfs(100)))
    stopped = world.consult()
    # Then the quota stops page 2 before sending, after page 1 was billed.
    assert (stopped.state, stopped.failure_code, stopped.pages_fetched) == (
        "falha",
        "cota_esgotada",
        1,
    )
    assert len(world.sent()) == 1
    # Its recorded stage is named: page 2's reservation (AXRM-045).
    assert history(world, stopped) == (
        "A página 2 foi recusada ao ser reservada, pelo controle de custos: o "
        "limite mensal de consultas acabou. A página 1 foi enviada e cobrada."
    )


@DB
def test_a_partial_quota_records_the_budgets_own_reason(
    world: World, monkeypatch: pytest.MonkeyPatch, settings: SettingsWrapper
) -> None:
    # Given page 1 full and billed; then the consulta tariff is gone before
    # page 2 is reserved, while quota is still available.
    real = import_module("apps.integrations.call_protocol").reserve
    reserved = []

    def reserve_without_tariff(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        reserved.append(1)
        if len(reserved) == 2:
            settings.USAGE_UNIT_PRICES_BRL = {"serpro_emissao": "0.32"}
        return real(*args, **kwargs)

    monkeypatch.setattr(payments, "reserve", reserve_without_tariff)
    world.script(page(support.darfs(100)))
    stopped = world.consult()
    # Then the refusal keeps the budget's own reason, never a generic quota one.
    assert (stopped.state, stopped.failure_code, stopped.pages_fetched) == (
        "falha",
        "tarifa_ausente",
        1,
    )
    assert len(world.sent()) == 1


@DB
def test_a_quota_refusal_at_claim_records_the_budgets_own_reason(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given page 1 full and billed; page 2 is reserved, then the budget window
    # turns over before its claim, so the claim refuses the held reservation.
    real = import_module("apps.integrations.call_protocol").reserve
    reserved = []

    def reserve_then_turn_the_window(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        row = real(*args, **kwargs)
        reserved.append(row)
        if len(reserved) == 2:
            with tenant_context(world.termo.tenant.pk):
                budget = ProviderBudget.objects.get()
                earlier = (budget.window_start - timedelta(days=1)).replace(day=1)
                ProviderBudget.objects.update(window_start=earlier)
        return row

    monkeypatch.setattr(payments, "reserve", reserve_then_turn_the_window)
    world.script(page(support.darfs(100)))
    stopped = world.consult()
    # Then page 2's call records the claim's quota refusal, and the consultation
    # keeps that same reason (AXRM-045).
    assert [c.state for c in world.calls()] == ["sucesso", "bloqueada_cota"]
    assert (stopped.state, stopped.failure_code, stopped.pages_fetched) == (
        "falha",
        "reserva_vencida",
        1,
    )
    assert len(world.sent()) == 1


@DB
def test_a_saved_quota_refusal_wins_over_a_gone_termo_on_redelivery(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given page 1 full, sent and billed; page 2 is reserved, then the budget
    # window turns over, so its claim commits a quota refusal on the call...
    real = import_module("apps.integrations.call_protocol").reserve
    reserved = []

    def reserve_then_turn_the_window(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        row = real(*args, **kwargs)
        reserved.append(row)
        if len(reserved) == 2:
            with tenant_context(world.termo.tenant.pk):
                budget = ProviderBudget.objects.get()
                earlier = (budget.window_start - timedelta(days=1)).replace(day=1)
                ProviderBudget.objects.update(window_start=earlier)
        return row

    def die(*_args: object, **_kwargs: object) -> None:
        raise SystemExit

    world.script(page(support.darfs(100)))
    with monkeypatch.context() as patch:
        patch.setattr(payments, "reserve", reserve_then_turn_the_window)
        # ...and the worker stops before settling it.
        patch.setattr(payments, "_refused_quota", die)
        with pytest.raises(SystemExit):
            world.consult()
    assert [c.state for c in world.calls()] == ["sucesso", "bloqueada_cota"]
    with tenant_context(world.termo.tenant.pk):
        query = PaymentQuery.objects.get(client=world.termo.client)
    # When the firm's termo is gone and the task is redelivered.
    monkeypatch.setattr(payments, "termo_parties", lambda *_args: None)
    lease_runs_out(world, query.pk)
    settled = payments.run_payment_query(query.tenant_id, query.pk)
    # Then the refusal already recorded on the call wins over the live preflight,
    # and its quota receipt is written after page 1's (AXRM-045).
    assert (settled.state, settled.failure_code, settled.pages_fetched) == (
        "falha",
        "reserva_vencida",
        1,
    )
    assert receipts(world) == [("encontrado", 100), ("cota_esgotada", 0)]
    assert len(world.sent()) == 1


@DB
def test_a_firm_termo_call_403_after_the_claim_is_frozen_in_the_refusal(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given this page claimed, then the firm's SP-TERMO call answers 403/020
    # before the page dispatches (the connection version moves): that firm call
    # opens the issue, and admission names it at dispatch, never a bare refusal.
    termo = world.termo
    real = import_module("apps.integrations.call_protocol").claim

    def claim_then_termo_403(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        ticket = real(*args, **kwargs)
        world.script(denied(code=TERMO_020))
        with tenant_context(termo.tenant.pk):
            version = ProviderConnection.objects.get(pk=termo.connection.pk).version
        submit_termo(
            termo.actor,
            termo.tenant.pk,
            TermoSubmission(
                termo.connection.pk,
                termo.document.pk,
                version,
                termo.parties,
                world.gateway.origin,
            ),
        )
        return ticket

    monkeypatch.setattr(payments, "claim", claim_then_termo_403)
    refused = world.consult()
    assert world.sent() == []
    # Then the refusal froze the 020 that firm call recorded, and history names it.
    assert (refused.state, refused.failure_code) == (
        "falha",
        first_issue(world, TERMO_020),
    )
    assert TERMO_020 in history(world, refused)


# The definitive 401 a retry claim follows (`serpro/reauthentication.py:27-50`).
DEFINITIVE_401: Final = {
    "attempt_number": 1,
    "observation": "result",
    "outcome": CallState.FAILED,
    "http_status": 401,
    "provider_code": COMPLETE_401,
    "billed": "nao",
    "settled_microbrl": 0,
}
# The receipt's priced emission and the page's priced consultation.
RECEIPT_MICROBRL: Final = 320_000
# One PAGTOWEB page's booking.
PAGE_MICROBRL: Final = 240_000
# A budget row's identity: compared at every checkpoint, never its version.
BUDGET_KEY: Final = ("id", "tenant_id", "provider", "window_start")
# The call's lease and fencing fields, which only a successful claim advances.
LEASE: Final = ("fence", "lease_owner", "lease_until", "execution_epoch", "version")


def _sha(*parts: str) -> str:
    return hashlib.sha256("\x1f".join(parts).encode()).hexdigest()


def _pin_budget(world: World) -> tuple[object, ...]:
    """The one monthly budget's identity, captured right after the seed."""
    with tenant_context(world.termo.tenant.pk):
        [row] = ProviderBudget.objects.values(*BUDGET_KEY)
    return tuple(row[key] for key in BUDGET_KEY)


def _target(world: World, call_id: UUID) -> dict[str, Any]:
    """The bound call, its observations and slots, and every budget: full rows."""
    with tenant_context(world.termo.tenant.pk):
        return {
            "call": ProviderCall.objects.filter(pk=call_id).values().get(),
            "observations": list(
                ProviderCallAttempt.objects.filter(call_id=call_id)
                .order_by("attempt_number", "observation")
                .values()
            ),
            "slots": list(
                ProviderReservation.objects.filter(call_id=call_id)
                .order_by("attempt_number")
                .values()
            ),
            "budgets": list(ProviderBudget.objects.order_by("pk").values()),
        }


def _budgets(world: World) -> dict[str, Any]:
    """Every budget row, with no call yet: the post-seed baseline."""
    with tenant_context(world.termo.tenant.pk):
        return {
            "slots": [],
            "budgets": list(ProviderBudget.objects.order_by("pk").values()),
        }


def _on_budget(snapshot: dict[str, Any], pinned: tuple[object, ...]) -> tuple[int, ...]:
    """Require the pinned budget alone, every slot drawn on it; its balances."""
    [budget] = snapshot["budgets"]
    assert tuple(budget[key] for key in BUDGET_KEY) == pinned, "another budget row"
    assert [slot["budget_id"] for slot in snapshot["slots"]] == [pinned[0]] * len(
        snapshot["slots"]
    ), "a slot is not drawn on the pinned budget"
    return budget["reserved"], budget["known_liability"], budget["uncertain_exposure"]


def _slots(snapshot: dict[str, Any]) -> list[tuple[int, str, int]]:
    return [
        (slot["attempt_number"], slot["state"], slot["microbrl"])
        for slot in snapshot["slots"]
    ]


def _delta(before: dict[str, Any], after: dict[str, Any]) -> dict[str, tuple[Any, Any]]:
    """Every field of one row that differs between two snapshots of it."""
    return {
        name: (before[name], after[name])
        for name in sorted(set(before) | set(after))
        if before.get(name) != after.get(name)
    }


def _recording_claim(
    world: World,
    module: ModuleType,
    refusals: list[tuple[UUID, str, str, str, dict[str, Any]]],
    entry: Callable[[UUID], None],
) -> Callable[[UUID, UUID], Any]:
    """The real claim at this site, after `entry`; each refusal kept at its exit."""
    real = module.claim

    def claim(tenant_id: UUID, call_id: UUID) -> Any:  # noqa: ANN401
        entry(call_id)
        try:
            return real(tenant_id, call_id)
        except AdmissionDeniedError as error:
            # Named by string: the typed class is absent on the red trees.
            refusals.append(
                (
                    call_id,
                    type(error).__name__,
                    str(error),
                    error.reason,
                    _target(world, call_id),
                )
            )
            raise

    return claim


def _tag(request: Any) -> UUID | None:  # noqa: ANN401 - the fake's received request
    value = next((v for k, v in request.headers if k.lower() == "x-request-tag"), None)
    return UUID(value) if value else None


def _observe_perform(monkeypatch: pytest.MonkeyPatch) -> list[tuple[Any, ...]]:
    """Record what the caller's own perform does: return its result, or raise."""
    real = import_module("apps.integrations.call_protocol").perform
    seen: list[tuple[Any, ...]] = []

    def observed(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        try:
            result = real(*args, **kwargs)
        except AdmissionDeniedError as error:
            seen.append(("raised", type(error).__name__, error.reason))
            raise
        seen.append(("returned", result))
        return result

    monkeypatch.setattr(payments, "perform", observed)
    return seen


def _the_401(result: Any) -> tuple[object, ...]:  # noqa: ANN401 - a CallResult
    return (
        result.state,
        result.http_status,
        result.provider_code,
        result.billed,
        result.settled_microbrl,
        result.response_digest,
        result.denial_cause,
    )


def _found_payment(world: World) -> FederalPayment:
    """One DAS payment found by a successful consultation (the seed page)."""
    world.script(page([support.item("DAS000000000045")]))
    world.consult()
    with tenant_context(world.termo.tenant.pk):
        return FederalPayment.objects.get()


def _payment_key(das: FederalPayment) -> str:
    """The receipt's one intent, derived from the input payment alone."""
    key = _sha("pagtoweb-comprovante", str(das.pk))
    assert payments.receipt_request_key(das.pk) == key
    return key


def _intent(snapshot: dict[str, Any]) -> tuple[str, str]:
    return snapshot["call"]["request_key"], snapshot["call"]["business_effect_key"]


@DB
def test_a_receipt_whose_connection_moved_before_claim_is_refused_and_released(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given one DAS payment found by a successful consultation; the seed page's
    # money is its own, so the receipt is measured from its pinned budget here.
    das = _found_payment(world)
    key = _payment_key(das)
    budget = _pin_budget(world)
    baseline = _on_budget(_budgets(world), budget)
    # When its SP-COMP is reserved at v1, then a termo renewal moves the
    # connection to v2 before the claim.
    real = import_module("apps.integrations.call_protocol").reserve
    reserved: list[tuple[UUID, str, dict[str, Any]]] = []

    def reserve_then_renew(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        row = real(*args, **kwargs)
        reserved.append((row.pk, row.request_key, _target(world, row.pk)))
        _renew(world)
        return row

    monkeypatch.setattr(payments, "reserve", reserve_then_renew)
    refusals: list[tuple[UUID, str, str, str, dict[str, Any]]] = []
    monkeypatch.setattr(
        payments, "claim", _recording_claim(world, payments, refusals, lambda _id: None)
    )
    tenant, actor = world.termo.tenant.pk, world.termo.actor
    try:
        call = payments.emit_payment_receipt(tenant, das.pk, actor.pk)
    except AdmissionDeniedError:
        pytest.fail("the claim's refusal escaped the receipt worker")
    assert call is not None
    # Then the reservation is the payment's one intent, holding one priced slot
    # on the pinned budget...
    [(row_id, row_key, entry)] = reserved
    assert (row_key, _intent(entry)) == (key, (key, key)), (
        "the receipt call is not the payment's intent"
    )
    assert entry["call"]["state"] == CallState.RESERVED
    assert entry["observations"] == []
    assert _slots(entry) == [(1, "reserved", RECEIPT_MICROBRL)]
    assert _on_budget(entry, budget) == (
        baseline[0] + RECEIPT_MICROBRL,
        *baseline[1:],
    )
    # ...and the claim refused that same call, typed as moved, changing exactly
    # its state, code and version, releasing that slot, returning the money.
    [(refused_id, name, state, reason, refused)] = refusals
    assert (refused_id, name, state, reason) == (
        row_id,
        "VersionMovedError",
        CallState.AUTHORITY,
        CallState.AUTHORITY,
    )
    version = entry["call"]["version"]
    assert _delta(entry["call"], refused["call"]) == {
        "provider_code": (entry["call"]["provider_code"], CallState.AUTHORITY),
        "state": (CallState.RESERVED, CallState.AUTHORITY),
        "version": (version, version + 1),
    }
    assert refused["observations"] == []
    [before], [after] = entry["slots"], refused["slots"]
    assert _delta(before, after) == {
        "state": ("reserved", "released"),
        "version": (before["version"], before["version"] + 1),
    }
    assert _on_budget(refused, budget) == baseline
    assert set(_delta(entry["budgets"][0], refused["budgets"][0])) <= {
        "reserved",
        "version",
    }
    # The worker returns that bound call as stored, unchanged since the refusal,
    # never the row as it was reserved.
    assert _target(world, call.pk) == refused
    assert (call.pk, call.request_key, call.business_effect_key) == (row_id, key, key)
    assert world.sent("/Emitir") == []
    assert (call.state, call.provider_code) == (
        "bloqueada_autoridade",
        "bloqueada_autoridade",
    )


@DB
def test_a_receipt_retry_after_a_401_refused_at_claim_is_reported_as_stored(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given one DAS payment found by a successful consultation.
    das = _found_payment(world)
    key = _payment_key(das)
    budget = _pin_budget(world)
    baseline = _on_budget(_budgets(world), budget)
    # When its first SP-COMP attempt gets a complete 401, and the connection
    # version moves at the retry's claim.
    protocol = import_module("apps.integrations.call_protocol")
    entries: list[dict[str, Any]] = []

    def renew_at_entry(call_id: UUID) -> None:
        entries.append(_target(world, call_id))
        _renew(world)

    refusals: list[tuple[UUID, str, str, str, dict[str, Any]]] = []
    monkeypatch.setattr(
        protocol, "claim", _recording_claim(world, protocol, refusals, renew_at_entry)
    )
    performs = _observe_perform(monkeypatch)
    world.script(Reply(status=401))
    tenant, actor = world.termo.tenant.pk, world.termo.actor
    try:
        call = payments.emit_payment_receipt(tenant, das.pk, actor.pk)
    except AdmissionDeniedError:
        pytest.fail("the retry claim's refusal escaped the receipt worker")
    # perform itself returns the 401's result once the retry claim's refusal is
    # recorded, before the receipt returns: it never hands that refusal on, so
    # the receipt's own handler cannot mask it (AXRM-045, gate review :730).
    assert [row[0] for row in performs] == ["returned"], (
        "perform raised the retry claim's refusal"
    )
    assert call is not None
    # Then the retry claim met the payment's intent with the definitive,
    # unbilled 401 and its slot released on the pinned budget...
    [entry] = entries
    assert _intent(entry) == (key, key), "the receipt call is not the payment's intent"
    [observation] = entry["observations"]
    assert {k: observation[k] for k in DEFINITIVE_401} == DEFINITIVE_401
    held = entry["call"]
    assert (
        held["state"],
        held["provider_code"],
        held["attempts"],
        held["http_status"],
        held["billed"],
    ) == (CallState.RETRY, COMPLETE_401, 1, 401, "nao")
    assert _slots(entry) == [(1, "released", RECEIPT_MICROBRL)]
    assert _on_budget(entry, budget) == baseline
    # ...perform returned exactly that 401's own result (gate review :739)...
    [(_returned, result)] = performs
    assert _the_401(result) == (
        CallState.FAILED,
        401,
        COMPLETE_401,
        "nao",
        0,
        observation["response_digest"],
        "",
    ), "perform did not return the 401's own result"
    # ...and the claim refused that call, typed as moved, changing exactly its
    # state, code and version: the 401 (attempt, fence, digest), the released
    # slot and the budget all identical, no second slot.
    [(refused_id, name, state, reason, refused)] = refusals
    assert (refused_id, name, state, reason) == (
        call.pk,
        "VersionMovedError",
        CallState.AUTHORITY,
        CallState.AUTHORITY,
    )
    assert _delta(held, refused["call"]) == {
        "provider_code": (COMPLETE_401, CallState.AUTHORITY),
        "state": (CallState.RETRY, CallState.AUTHORITY),
        "version": (held["version"], held["version"] + 1),
    }
    assert refused["observations"] == entry["observations"]
    assert refused["slots"] == entry["slots"]
    assert refused["budgets"] == entry["budgets"]
    # The worker returns that bound call as stored, unchanged since the refusal,
    # and the one exchange is the original attempt's.
    assert _target(world, call.pk) == refused
    assert (call.request_key, call.business_effect_key) == (key, key)
    [sent] = world.sent("/Emitir")
    assert _tag(sent) == observation["attempt_id"]
    assert (call.state, call.provider_code) == (
        "bloqueada_autoridade",
        "bloqueada_autoridade",
    )


def _pin_reserved_slot(
    world: World, monkeypatch: pytest.MonkeyPatch, budget: tuple[object, ...]
) -> list[tuple[UUID, UUID] | None]:
    """Record (call, slot) of each reservation before the call reaches the worker."""
    real = import_module("apps.integrations.call_protocol").reserve
    pinned: list[tuple[UUID, UUID] | None] = []

    def reserve_and_pin(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        row = real(*args, **kwargs)
        snapshot = _target(world, row.pk)
        assert _slots(snapshot) == [(1, "reserved", RECEIPT_MICROBRL)]
        _on_budget(snapshot, budget)
        pinned.append((row.pk, snapshot["slots"][0]["id"]))
        return row

    monkeypatch.setattr(payments, "reserve", reserve_and_pin)
    return pinned


def _receipt_entry(  # noqa: PLR0913 - the entry, its site, intent, budget, money and slot
    entry: dict[str, Any],
    site: str,
    key: str,
    budget: tuple[object, ...],
    baseline: tuple[int, ...],
    *,
    reserved: tuple[UUID, UUID] | None = None,
) -> None:
    """The receipt claim's entry: reserved with one priced slot, or after the
    definitive 401 with that same slot released, on the pinned budget."""
    assert _intent(entry) == (key, key), "the receipt call is not the payment's intent"
    held = entry["call"]
    if site == "claim":
        assert held["state"] == CallState.RESERVED
        assert entry["observations"] == []
        assert _slots(entry) == [(1, "reserved", RECEIPT_MICROBRL)]
        assert _on_budget(entry, budget) == (
            baseline[0] + RECEIPT_MICROBRL,
            *baseline[1:],
        )
        return
    assert (
        held["state"],
        held["provider_code"],
        held["attempts"],
        held["http_status"],
        held["billed"],
    ) == (CallState.RETRY, COMPLETE_401, 1, 401, "nao")
    [observation] = entry["observations"]
    assert {k: observation[k] for k in DEFINITIVE_401} == DEFINITIVE_401
    assert _slots(entry) == [(1, "released", RECEIPT_MICROBRL)]
    assert _on_budget(entry, budget) == baseline
    # The released slot is the very row reserved before the first send, on the
    # same call (gate review :758); compared within this run only.
    assert (held["id"], entry["slots"][0]["id"]) == reserved, (
        "the retry's slot is not the one reserved for the first attempt"
    )


@DB
@pytest.mark.parametrize("site", ["claim", "retry-claim"])
@pytest.mark.parametrize("cause", ["authority-revoked", "termo-expired"])
def test_an_ordinary_authority_veto_at_a_receipt_claim_is_never_a_moved_refusal(
    world: World, monkeypatch: pytest.MonkeyPatch, cause: str, site: str
) -> None:
    # Given one DAS payment found by a successful consultation, and for the
    # retry site a complete first 401.
    das = _found_payment(world)
    key = _payment_key(das)
    budget = _pin_budget(world)
    baseline = _on_budget(_budgets(world), budget)
    protocol = import_module("apps.integrations.call_protocol")
    reserved_at: list[tuple[UUID, UUID] | None] = []
    if site == "retry-claim":
        world.script(Reply(status=401))
        reserved_at = _pin_reserved_slot(world, monkeypatch, budget)
    module = payments if site == "claim" else protocol
    tenant, actor = world.termo.tenant.pk, world.termo.actor
    entries: list[dict[str, Any]] = []
    reasons: list[str] = []

    def veto_at_entry(call_id: UUID) -> None:
        # When that claim meets an ordinary authority veto, no version moving:
        # the client's authority revoked, or the firm's termo no longer in force.
        entries.append(_target(world, call_id))
        with tenant_context(tenant):
            if cause == "authority-revoked":
                client = world.termo.client.pk
                head = head_record(client, "pagtoweb")
                assert head is not None
                revoke_authority(
                    actor, client, service="pagtoweb", expected_version=head.version
                )
                reasons.append(CLIENT_ABSENT)
            else:
                for name in ("work", "parties"):
                    found = import_module(f"apps.integrations.serpro.{name}")
                    monkeypatch.setattr(found, "termo_in_force", lambda *_args: False)
                connection = ProviderConnection.objects.get(
                    pk=world.termo.connection.pk
                )
                reasons.append(f"{TERMO_PREFIX}{connection.version}")

    refusals: list[tuple[UUID, str, str, str, dict[str, Any]]] = []
    monkeypatch.setattr(
        module, "claim", _recording_claim(world, module, refusals, veto_at_entry)
    )
    performs = _observe_perform(monkeypatch)
    public: tuple[str, ...]
    try:
        payments.emit_payment_receipt(tenant, das.pk, actor.pk)
        public = ("returned",)
    except AdmissionDeniedError as error:
        public = ("raised", type(error).__name__, error.reason)
    # Then that claim met the payment's intent in its expected state.
    [entry] = entries
    # Exactly one reservation at the retry site; none is pinned at the claim.
    (pinned_slot,) = reserved_at or [None]
    _receipt_entry(entry, site, key, budget, baseline, reserved=pinned_slot)
    held = entry["call"]
    # At that claim's exit the refusal is the plain one with its own cause, and
    # the claim rolled back: every row as at its entry, fence, lease, epoch and
    # version included.
    [(call_id, name, state, reason, at_exit)] = refusals
    assert (name, state, reason) == (
        "AdmissionDeniedError",
        CallState.AUTHORITY,
        *reasons,
    )
    assert [at_exit["call"][field] for field in LEASE] == [
        held[field] for field in LEASE
    ]
    assert at_exit == entry
    # At the retry site perform itself hands that same plain refusal on (E5,
    # gate review :730); the first claim has no perform.
    assert performs == ([] if site == "claim" else [("raised", name, reason)])
    # It reaches the receipt's caller, which leaves the call as it was and
    # sends nothing more.
    assert public == ("raised", name, reason)
    after = _target(world, call_id)
    assert [after["call"][field] for field in LEASE] == [held[field] for field in LEASE]
    assert after == entry
    assert len(world.sent("/Emitir")) == (0 if site == "claim" else 1)


def _page_scope(world: World, query: PaymentQuery) -> tuple[str, str]:
    """Page 0's key and body digest, derived from the query and termo alone."""
    assert query.window == support.WINDOW
    key = _sha("pagtoweb-pagina", query.request_key, "0")
    data: dict[str, Any] = {
        "intervaloDataArrecadacao": {
            "dataInicial": support.WINDOW.start.isoformat(),
            "dataFinal": support.WINDOW.end.isoformat(),
        },
        "primeiroDaPagina": 0,
        "tamanhoDaPagina": 100,
    }
    if support.WINDOW.revenue_codes:
        data["codigoReceitaLista"] = list(support.WINDOW.revenue_codes)
    with tenant_context(world.termo.tenant.pk):
        parties = termo_parties(world.termo.connection.pk, world.termo.client.cnpj)
    assert parties is not None
    body = build_request("SP-PAG", parties, data).body
    return key, hashlib.sha256(body).hexdigest()


def _record_routes(
    monkeypatch: pytest.MonkeyPatch, performs: list[tuple[Any, ...]]
) -> dict[str, list[Any]]:
    """Call-through recorders on the page's two settlement routes; each settle
    entry also notes how many perform results had returned by then."""
    routes: dict[str, list[Any]] = {"refused": [], "settle": [], "counts": []}
    real_refused, real_settle = payments._refused, payments._settle_page

    def refused_route(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        query_arg, index, scope, error = args[:4]
        routes["refused"].append(
            (query_arg.pk, index, scope, f"{type(error).__name__}: {error}")
        )
        return real_refused(*args, **kwargs)

    def settle_route(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        query_arg, index, scope, call_id = args[:4]
        routes["settle"].append((query_arg.pk, index, scope, call_id))
        routes["counts"].append(len(performs))
        return real_settle(*args, **kwargs)

    monkeypatch.setattr(payments, "_refused", refused_route)
    monkeypatch.setattr(payments, "_settle_page", settle_route)
    return routes


def _page_routes(
    site: str, query_id: UUID, digest: str, target: dict[str, Any]
) -> tuple[list[object], dict[str, list[Any]]]:
    """What perform returns and which settlement route the page takes, per site:
    at the retry, the one 401 result has returned before settlement starts."""
    call_id = target["call"]["id"]
    if site == "claim":
        moved = f"VersionMovedError: {CallState.AUTHORITY}"
        refused = [(query_id, 0, digest, moved)]
        return [], {"refused": refused, "settle": [], "counts": []}
    [observation] = target["observations"]
    result = (
        CallState.FAILED,
        401,
        COMPLETE_401,
        "nao",
        0,
        observation["response_digest"],
        "",
    )
    settle = [(query_id, 0, digest, call_id)]
    return [result], {"refused": [], "settle": settle, "counts": [1]}


def _page_trace(  # noqa: PLR0913 - the expected and both observed snapshots
    *,
    expected_performs: list[object],
    expected: dict[str, list[Any]],
    first_performs: tuple[tuple[Any, ...], ...],
    first_routes: dict[str, list[Any]],
    performs: tuple[tuple[Any, ...], ...],
    routes: dict[str, list[Any]],
) -> None:
    """The page's first run took its one route in order; the duplicate added nothing."""
    assert [
        _the_401(row[1]) if row[0] == "returned" else row for row in first_performs
    ] == expected_performs, "the page took the wrong settlement route"
    assert first_routes == expected, "the page took the wrong settlement route"
    assert performs == first_performs, "the duplicate run performed the page again"
    assert routes == first_routes, "the duplicate run settled the page again"


@DB
@pytest.mark.parametrize("site", ["claim", "retry-claim"])
def test_a_page_moved_at_its_claim_settles_its_own_query_from_the_refusal(
    world: World, monkeypatch: pytest.MonkeyPatch, site: str
) -> None:
    # Given one consultation opened, its id and key held, its page 0 scope
    # derived before the run, and for the retry site a complete first 401.
    tenant, client = world.termo.tenant.pk, world.termo.client
    with tenant_context(tenant):
        locked = ClientCompany.objects.select_for_update().get(pk=client.pk)
        query = payments.open_payment_query(
            locked, support.WINDOW, actor=None, nonce="consulta-1"
        )
    pinned = (query.pk, query.request_key)
    key, digest = _page_scope(world, query)
    if site == "retry-claim":
        world.script(Reply(status=401))
    budget = _pin_budget(world)
    baseline = _on_budget(_budgets(world), budget)
    # When the connection version moves at that page's claim.
    protocol = import_module("apps.integrations.call_protocol")
    module = payments if site == "claim" else protocol
    refusals: list[tuple[UUID, str, str, str, dict[str, Any]]] = []
    monkeypatch.setattr(
        module,
        "claim",
        _recording_claim(world, module, refusals, lambda _id: _renew(world)),
    )
    performs = _observe_perform(monkeypatch)
    routes = _record_routes(monkeypatch, performs)
    settled = payments.run_payment_query(tenant, query.pk)
    [call] = world.calls()
    sent = 0 if site == "claim" else 1
    stored = (
        CallState.AUTHORITY,
        CallState.AUTHORITY,
        sent,
        None if site == "claim" else 401,
        "desconhecido" if site == "claim" else "nao",
    )

    def receipts_of_the_client() -> list[tuple[str, UUID, str, str]]:
        with tenant_context(tenant):
            return list(
                FederalConsultation.objects.filter(client_id=client.pk).values_list(
                    "kind", "client_id", "scope_digest", "provider_ref"
                )
            )

    # Then that same query ends falha by the moved refusal's cause, with one
    # payments receipt for that scope citing that call, the call being page 0's
    # own intent; a duplicate run of it changes nothing.
    first_routes: dict[str, list[Any]] = {}
    first_performs: tuple[tuple[Any, ...], ...] = ()
    for run in ("first", "duplicate"):
        if run == "duplicate":
            first_routes = {name: list(rows) for name, rows in routes.items()}
            first_performs = tuple(performs)
            settled = payments.run_payment_query(tenant, query.pk)
        assert (settled.pk, settled.request_key) == pinned, run
        assert (settled.state, settled.failure_code) == (
            "falha",
            ADMISSION_REFUSED,
        ), run
        target = _target(world, call.pk)
        row = target["call"]
        assert (
            row["state"],
            row["provider_code"],
            row["attempts"],
            row["http_status"],
            row["billed"],
        ) == stored, run
        assert (
            row["request_key"],
            row["business_effect_key"],
            row["request_digest"],
        ) == (
            key,
            key,
            digest,
        ), run
        assert receipts_of_the_client() == [
            (FederalConsultationKind.PAGAMENTOS, client.pk, digest, str(call.pk))
        ], run
        assert [slot[:2] for slot in _slots(target)] == [(1, "released")], run
        assert _on_budget(target, budget) == baseline, run
        assert [other.pk for other in world.calls()] == [call.pk], run
        assert len(world.sent()) == sent, run
    if site == "retry-claim":
        [request] = world.sent()
        assert hashlib.sha256(request.body).hexdigest() == digest
        assert world.offsets() == [0]
    # And the claim raised the typed moved refusal for that call (named by string:
    # the class is absent on the red trees), settled through its own route on
    # the first run: `_refused` at the first claim, `_settle_page` only after
    # perform returned the 401's own result at the retry; the duplicate run
    # performed and settled nothing (gate review :758).
    assert [(row[0], row[1]) for row in refusals] == [(call.pk, "VersionMovedError")]
    expected_performs, expected = _page_routes(site, query.pk, digest, target)
    _page_trace(
        expected_performs=expected_performs,
        expected=expected,
        first_performs=first_performs,
        first_routes=first_routes,
        performs=tuple(performs),
        routes=routes,
    )


def _renew(world: World) -> None:
    with tenant_context(world.termo.tenant.pk):
        ProviderConnection.objects.filter(pk=world.termo.connection.pk).update(
            version=F("version") + 1
        )


@DB
def test_a_receipt_refused_at_its_first_dispatch_is_reported_as_stored(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given one DAS payment found by a successful consultation.
    world.script(page([support.item("DAS000000000045")]))
    world.consult()
    with tenant_context(world.termo.tenant.pk):
        das = FederalPayment.objects.get()
    # When its SP-COMP is claimed at v1, then a termo renewal moves the
    # connection to v2 before the dispatch.
    real_claim = import_module("apps.integrations.call_protocol").claim

    def claim_then_renew(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        ticket = real_claim(*args, **kwargs)
        _renew(world)
        return ticket

    monkeypatch.setattr(payments, "claim", claim_then_renew)
    tenant, actor = world.termo.tenant.pk, world.termo.actor
    try:
        call = payments.emit_payment_receipt(tenant, das.pk, actor.pk)
    except AdmissionDeniedError:
        call = None
    # Then the dispatch refusal is recorded, released and reported as stored.
    assert call is not None, "the dispatch refusal escaped the receipt worker"
    assert call.state == "bloqueada_autoridade"
    with tenant_context(tenant):
        held = ProviderReservation.objects.filter(call=call, state="reserved")
        assert not held.exists()
    assert world.sent("/Emitir") == []


@DB
def test_a_receipt_refused_at_dispatch_after_a_401_retry_claim_is_stored(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given one DAS payment found by a successful consultation.
    world.script(page([support.item("DAS000000000045")]))
    world.consult()
    with tenant_context(world.termo.tenant.pk):
        das = FederalPayment.objects.get()
    # When its first SP-COMP attempt gets a complete 401, the retry's claim
    # succeeds, and the connection version moves before the retry's dispatch.
    protocol = import_module("apps.integrations.call_protocol")
    real_claim = protocol.claim

    def claim_then_renew(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        ticket = real_claim(*args, **kwargs)
        _renew(world)
        return ticket

    monkeypatch.setattr(protocol, "claim", claim_then_renew)
    world.script(Reply(status=401))
    tenant, actor = world.termo.tenant.pk, world.termo.actor
    try:
        call = payments.emit_payment_receipt(tenant, das.pk, actor.pk)
    except AdmissionDeniedError:
        call = None
    # Then the retry's dispatch refusal is recorded, released, reported as stored.
    assert call is not None, "the retry dispatch refusal escaped the receipt worker"
    assert call.state == "bloqueada_autoridade"
    with tenant_context(tenant):
        held = ProviderReservation.objects.filter(call=call, state="reserved")
        assert not held.exists()
    assert len(world.sent("/Emitir")) == 1


@DB
def test_a_first_page_204_is_stated_as_sent_without_a_charge(world: World) -> None:
    # Given SERPRO answers the first page with a 204: an empty, unbilled page.
    world.script(Reply(status=204, body=b""))
    query = world.consult()
    assert query.state == "nada_localizado"
    # Then its history never claims a charge the call does not record (AXRM-045).
    assert history(world, query) == (
        "Nenhum pagamento localizado no intervalo consultado. Isso não indica "
        "falta de pagamento. A página 1 foi enviada, sem cobrança."
    )


@DB
def test_a_missing_tariff_is_stated_by_its_own_reason_not_as_a_spent_quota(
    world: World,
    settings: Any,  # noqa: ANN401
) -> None:
    # Given quota is available but no tariff is configured for this consultation.
    settings.USAGE_UNIT_PRICES_BRL = {"serpro_emissao": "0.32"}
    query = world.consult()
    assert (query.state, query.failure_code) == ("cota_esgotada", "tarifa_ausente")
    # Then the history names the missing tariff, never an exhausted cap.
    text = history(world, query)
    assert "não há tarifa cadastrada para esta consulta" in text
    assert "limite mensal" not in text
    assert text.endswith("Nenhuma página foi enviada.")


@DB
def test_a_billed_unsettled_page_stays_sent_and_billed_after_the_termo_goes(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given page 1 gets a malformed paid 200, finalized as billed, and the worker
    # stops before settling it...
    world.script(Reply(body=b'{"status":200,"mensagens":[],"dados":"{}"}'))

    def die(*_args: object, **_kwargs: object) -> None:
        raise SystemExit

    with monkeypatch.context() as patch:
        patch.setattr(payments, "_settle_page", die)
        with pytest.raises(SystemExit):
            world.consult()
    [call] = world.calls()
    assert (call.state, call.billed) == ("falhou", "sim")
    with tenant_context(world.termo.tenant.pk):
        query = PaymentQuery.objects.get(client=world.termo.client)
    # ...when the termo is gone and the task is redelivered.
    monkeypatch.setattr(payments, "termo_parties", lambda *_args: None)
    lease_runs_out(world, query.pk)
    settled = payments.run_payment_query(query.tenant_id, query.pk)
    assert (settled.state, settled.failure_code, settled.pages_fetched) == (
        "falha",
        "termo_ausente",
        0,
    )
    # Then the history keeps the recorded send and charge (AXRM-045).
    assert history(world, settled).endswith("A página 1 foi enviada e cobrada.")


@pytest.mark.parametrize(
    ("state", "code", "why"),
    [
        (
            "cota_esgotada",
            "cota_esgotada",
            ": o limite mensal de consultas acabou.",
        ),
        (
            "cota_esgotada",
            "cota_ausente",
            ": não há limite mensal de consultas configurado.",
        ),
        (
            "cota_esgotada",
            "tarifa_ausente",
            ": não há tarifa cadastrada para esta consulta.",
        ),
        (
            "cota_esgotada",
            "tarifa_invalida",
            ": a tarifa cadastrada para esta consulta é inválida.",
        ),
        (
            "falha",
            "reserva_ausente",
            ": a reserva de custo da página não foi encontrada.",
        ),
        (
            "falha",
            "reserva_vencida",
            ": a reserva de custo da página venceu antes do envio.",
        ),
        ("falha", "cota_esgotada_parcial", " (registro cota_esgotada_parcial)."),
        ("cota_esgotada", "orcamento_novo", " (registro orcamento_novo)."),
    ],
    ids=lambda value: value if isinstance(value, str) and " " not in value else None,
)
def test_every_budget_reason_has_its_own_sentence(
    state: str, code: str, why: str
) -> None:
    query = PaymentQuery(state=state, failure_code=code, pages_fetched=0)
    assert query_detail(query, []) == (
        f"O controle de custos recusou a consulta antes do envio{why} "
        "Nenhuma página foi enviada."
    )


@pytest.mark.parametrize(
    ("pages", "facts"),
    [
        ([], "Nenhuma página foi enviada."),
        ([(1, False, "desconhecido")], "Nenhuma página foi enviada."),
        ([(1, True, "sim")], "A página 1 foi enviada e cobrada."),
        ([(1, True, "nao")], "A página 1 foi enviada, sem cobrança."),
        (
            [(1, True, "sim"), (2, True, "sim")],
            "As páginas 1 e 2 foram enviadas e cobradas.",
        ),
        (
            [(1, True, "sim"), (2, True, "sim"), (3, True, "sim")],
            "As páginas 1 a 3 foram enviadas e cobradas.",
        ),
        (
            [(1, True, "sim"), (2, True, "nao")],
            (
                "As páginas 1 e 2 foram enviadas: a página 1 foi cobrada; "
                "a página 2 sem cobrança."
            ),
        ),
        (
            [(1, True, "sim"), (2, True, "desconhecido"), (3, False, "desconhecido")],
            (
                "As páginas 1 e 2 foram enviadas: a página 1 foi cobrada; "
                "a cobrança não é conhecida para a página 2."
            ),
        ),
    ],
    ids=["none", "reserved", "billed", "unbilled", "pair", "range", "mixed", "unknown"],
)
def test_page_facts_come_from_each_recorded_page_call(
    pages: list[tuple[int, bool, str]], facts: str
) -> None:
    panel_module = import_module("apps.integrations.serpro.payments_panel")
    recorded = [
        panel_module.PageFact(number, sent, billed, refused=False)
        for number, sent, billed in pages
    ]
    assert panel_module.page_facts(recorded) == facts


@DB
def test_a_budget_error_while_settling_a_sent_receipt_is_not_reported_as_stored(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given one DAS payment found by a successful consultation.
    world.script(page([support.item("DAS000000000045")]))
    world.consult()
    with tenant_context(world.termo.tenant.pk):
        das = FederalPayment.objects.get()
    # When the SP-COMP is sent, and while it is on the wire its reservation and
    # budget month stop matching, so settling it raises a budget refusal.
    protocol = import_module("apps.integrations.call_protocol")
    real_transmit = protocol.transmit

    def transmit_then_lose_the_budget(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        reply = real_transmit(*args, **kwargs)
        with tenant_context(world.termo.tenant.pk):
            ProviderReservation.objects.filter(call__operation="SP-COMP").update(
                attempt_number=F("attempt_number") + 50
            )
            budget = ProviderBudget.objects.get()
            earlier = (budget.window_start - timedelta(days=1)).replace(day=1)
            ProviderBudget.objects.update(window_start=earlier)
        return reply

    monkeypatch.setattr(protocol, "transmit", transmit_then_lose_the_budget)
    tenant, actor = world.termo.tenant.pk, world.termo.actor
    escaped: list[AdmissionDeniedError] = []
    try:
        payments.emit_payment_receipt(tenant, das.pk, actor.pk)
    except AdmissionDeniedError as error:
        escaped.append(error)
    # Then that unrecorded refusal reaches the task, never a "stored" call.
    assert [error.reason for error in escaped] == ["cota_ausente"], (
        "the receipt worker swallowed a refusal it never recorded"
    )
    with tenant_context(tenant):
        call = ProviderCall.objects.get(operation="SP-COMP")
    assert call.state not in ("bloqueada_autoridade", "pausada", "bloqueada_cota")


@DB
def test_a_missing_tariff_never_wears_the_limit_reached_badge(
    world: World,
    settings: Any,  # noqa: ANN401
) -> None:
    settings.USAGE_UNIT_PRICES_BRL = {"serpro_emissao": "0.32"}
    query = world.consult()
    assert (query.state, query.failure_code) == ("cota_esgotada", "tarifa_ausente")
    # Then the badge names the cost control, never an exhausted limit (AXRM-045).
    assert history_row(world, query).label == "Recusada pelo controle de custos"


@DB
@pytest.mark.parametrize(
    ("platform_cap", "code"),
    [({"serpro": "0"}, "cota_esgotada"), ({}, "cota_ausente")],
    ids=["platform-spent", "platform-absent"],
)
def test_a_platform_cap_refusal_never_blames_the_firms_limit(
    world: World,
    settings: Any,  # noqa: ANN401
    platform_cap: dict[str, str],
    code: str,
) -> None:
    # Given the firm's own budget has room, and only the platform's cap refuses.
    settings.PROVIDER_GLOBAL_MONTHLY_CAP_BRL = platform_cap
    query = world.consult()
    assert (query.state, query.failure_code) == ("cota_esgotada", code)
    # Then the history names the cap without claiming it was the firm's.
    text = history(world, query)
    assert "escritório" not in text
    assert "limite mensal de consultas" in text


@DB
def test_a_401_first_send_stays_sent_when_its_retry_is_refused_at_dispatch(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given page 1 gets a complete 401, its retry is claimed, and the budget
    # month turns over before that retry is dispatched.
    protocol = import_module("apps.integrations.call_protocol")
    real_claim = protocol.claim

    def claim_then_turn_the_window(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        ticket = real_claim(*args, **kwargs)
        with tenant_context(world.termo.tenant.pk):
            budget = ProviderBudget.objects.get()
            earlier = (budget.window_start - timedelta(days=1)).replace(day=1)
            ProviderBudget.objects.update(window_start=earlier)
        return ticket

    monkeypatch.setattr(protocol, "claim", claim_then_turn_the_window)
    world.script(Reply(status=401))
    query = world.consult()
    assert (query.state, query.failure_code) == ("cota_esgotada", "reserva_vencida")
    assert len(world.sent()) == 1
    # Then the 401 send stays in the history, and the refusal is its retry's.
    assert history(world, query) == (
        "A nova tentativa da página 1 foi recusada no envio, depois de reservada e "
        "assumida, antes do 1º byte, pelo controle de custos: a reserva de custo "
        "dessa nova tentativa venceu antes de ela ser enviada. A página 1 foi "
        "enviada, sem cobrança."
    )


@DB
def test_an_unknown_budget_code_on_a_later_page_names_that_page(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given page 1 is full and billed, and the budget refuses page 2's
    # reservation with a code this release does not know.
    budget_module = import_module("apps.integrations.budget")
    real_check = budget_module.check_cap
    priced: list[int] = []

    def refuse_the_second_page(*args: Any, **kwargs: Any) -> None:  # noqa: ANN401
        if args[1] > 0:
            priced.append(args[1])
            if len(priced) == 2:
                unknown = "orcamento_novo"
                pricing = import_module("apps.integrations.budget_pricing")
                raise pricing.BudgetDeniedError(unknown)
        real_check(*args, **kwargs)

    monkeypatch.setattr(budget_module, "check_cap", refuse_the_second_page)
    world.script(page(support.darfs(100)))
    query = world.consult()
    assert (query.state, query.failure_code) == ("falha", "orcamento_novo")
    # Then the budget sentence still names page 2, its stage and the code.
    assert history(world, query) == (
        "A página 2 foi recusada ao ser reservada, pelo controle de custos "
        "(registro orcamento_novo). A página 1 foi enviada e cobrada."
    )


@DB
def test_a_replayed_unbilled_204_reads_sent_without_a_charge(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given page 1 is dispatched and journaled, then the runner dies on the wire.
    protocol = import_module("apps.integrations.call_protocol")
    journal = import_module("apps.integrations.provider_journal")
    replay = import_module("apps.integrations.provider_replay")
    contracts = import_module("apps.integrations.call_contracts")
    started: list[Any] = []

    def die_on_the_wire(dispatch: Any, *_args: Any) -> Any:  # noqa: ANN401
        started.append(dispatch)
        raise SystemExit

    with monkeypatch.context() as patch:
        patch.setattr(protocol, "transmit", die_on_the_wire)
        with pytest.raises(SystemExit):
            world.consult()
    [dispatch] = started
    # When recovery first sees only the start (a provisional observation), then
    # the recovered complete, unbilled 204 for the same attempt.
    with override_settings(PROVIDERS_PAUSED=True):
        replay.reconcile(uuid4())
    result = contracts.CallResult("sucesso", 204, "", "nao")
    journal.append(replace(dispatch.receipt, result=result))
    with override_settings(PROVIDERS_PAUSED=True):
        replay.reconcile(uuid4())
    with tenant_context(world.termo.tenant.pk):
        query = PaymentQuery.objects.get(client=world.termo.client)
        observations = sorted(
            ProviderCallAttempt.objects.values_list("observation", "billed")
        )
    assert len(observations) == 2
    lease_runs_out(world, query.pk)
    settled = payments.run_payment_query(query.tenant_id, query.pk)
    # Then the definitive observation wins: sent, without a charge (AXRM-045).
    assert history(world, settled).endswith("A página 1 foi enviada, sem cobrança.")


@DB
@pytest.mark.parametrize("late_first", [True, False], ids=["late-first", "late-last"])
def test_a_metered_late_reply_reads_billed_whatever_the_row_order(
    world: World, monkeypatch: pytest.MonkeyPatch, late_first: bool
) -> None:
    # Given page 1 is dispatched and journaled, then its runner dies on the wire.
    protocol = import_module("apps.integrations.call_protocol")
    replay = import_module("apps.integrations.provider_replay")
    started: list[Any] = []

    def die_on_the_wire(dispatch: Any, *_args: Any) -> Any:  # noqa: ANN401
        started.append(dispatch)
        raise SystemExit

    with monkeypatch.context() as patch:
        patch.setattr(protocol, "transmit", die_on_the_wire)
        with pytest.raises(SystemExit):
            world.consult()
    [dispatch] = started
    receipt = dispatch.receipt

    def metered_late_reply() -> None:
        # The original billed 200, arriving after the epoch changed (`late`).
        with tenant_context(world.termo.tenant.pk):
            call = ProviderCall.objects.get(pk=receipt.call_id)
            ProviderCallAttempt.objects.create(
                tenant_id=call.tenant_id,
                client_id=call.client_id,
                call=call,
                attempt_id=receipt.attempt_id,
                attempt_number=receipt.attempt_number,
                fence=receipt.fence,
                outcome="sucesso",
                observation="late",
                http_status=200,
                billed="sim",
            )

    # When the same attempt has a provisional unknown (from the replayed start)
    # and a metered late reply, recorded in either order, before any result.
    if late_first:
        metered_late_reply()
    with override_settings(PROVIDERS_PAUSED=True):
        replay.reconcile(uuid4())
    if not late_first:
        metered_late_reply()
    with tenant_context(world.termo.tenant.pk):
        query = PaymentQuery.objects.get(client=world.termo.client)
        observations = sorted(
            ProviderCallAttempt.objects.values_list("observation", "billed")
        )
    assert observations == [("late", "sim"), ("uncertain", "desconhecido")]
    lease_runs_out(world, query.pk)
    settled = payments.run_payment_query(query.tenant_id, query.pk)
    # Then the recorded charge is never lost to the unknown (AXRM-045).
    assert history(world, settled).endswith("A página 1 foi enviada e cobrada.")


@DB
def test_a_pause_at_the_receipt_first_claim_reaches_the_task(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    settings: Any,  # noqa: ANN401
) -> None:
    # Given one DAS payment found by a successful consultation.
    world.script(page([support.item("DAS000000000045")]))
    world.consult()
    with tenant_context(world.termo.tenant.pk):
        das = FederalPayment.objects.get()
    # When its SP-COMP is reserved, then a pause meets its first claim.
    real_claim = import_module("apps.integrations.call_protocol").claim

    def pause_then_claim(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        settings.SERPRO_PAUSED = True
        return real_claim(*args, **kwargs)

    monkeypatch.setattr(payments, "claim", pause_then_claim)
    tasks = import_module("apps.integrations.serpro.tasks")
    args = (str(world.termo.tenant.pk), str(das.pk), str(world.termo.actor.pk))
    try:
        outcome = tasks.emit_payment_receipt_task(*args)
    except AdmissionDeniedError as error:
        outcome = f"raised {error}"
    # Then the pause reaches the task, and the call stays reserved with its slot.
    with tenant_context(world.termo.tenant.pk):
        call = ProviderCall.objects.get(operation="SP-COMP")
        slots = list(
            ProviderReservation.objects.filter(call=call).values_list(
                "state", flat=True
            )
        )
    assert (outcome, call.state, slots) == (
        "raised pausada",
        "reservada",
        ["reserved"],
    )
    assert world.sent("/Emitir") == []


def _after_real(name: str, then: Callable[[], None]) -> Callable[..., Any]:
    """Run the protocol's own `name` step, then cause the refusal (AXRM-045)."""
    real = getattr(import_module("apps.integrations.call_protocol"), name)

    def step(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        done = real(*args, **kwargs)
        then()
        return done

    return step


@DB
def test_a_client_revoked_after_reservation_reads_in_force_then_revoked(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given 00004 in force when page 1 is reserved, then revoked before its claim.
    monkeypatch.setattr(
        payments, "reserve", _after_real("reserve", lambda: _revoke(world))
    )
    refused = world.consult()
    # Then the claim refused it, and history states it was in force at the
    # reservation and refused when the page was taken up for sending.
    assert getattr(refused, "refused_stage", None) == "claim"
    assert history(world, refused) == (
        "A página 1 foi recusada ao ser assumida para envio, depois de reservada: a "
        "procuração eletrônica do cliente (00004) estava em vigor quando a página 1 "
        "foi reservada e deixou de estar antes do envio. Nenhuma página foi enviada."
    )


@DB
def test_each_recorded_stage_has_its_own_page_sentence(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a firm issue open before the reservation: refused at reservation.
    _block_without_a_403(world)
    at_reservation = world.consult()
    assert getattr(at_reservation, "refused_stage", None) == "reserva"
    assert "A página 1 foi recusada ao ser reservada, por um bloqueio" in history(
        world, at_reservation
    )
    with tenant_context(world.termo.tenant.pk):
        FirmIntegrationIssue.objects.update(state="resolvida")
    # When an issue opens after the claim: refused live, at dispatch.
    monkeypatch.setattr(
        payments, "claim", _after_real("claim", lambda: _block_without_a_403(world))
    )
    at_dispatch = world.consult(nonce="consulta-2")
    assert getattr(at_dispatch, "refused_stage", None) == "envio"
    assert (
        "A página 1 foi recusada no envio, depois de reservada e assumida, antes do "
        "1º byte, por um bloqueio"
    ) in history(world, at_dispatch)


@DB
def test_a_dispatch_refusal_settled_on_redelivery_keeps_its_stage(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a refusal saved at dispatch, and the worker dead before settling it.
    query = _stopped_at_settlement(world, monkeypatch, lambda: _revoke(world))
    lease_runs_out(world, query.pk)
    settled = payments.run_payment_query(query.tenant_id, query.pk)
    # Then its redelivered settlement reads the dispatch stage from the stored
    # call: claimed past its last attempt's fence, then refused.
    assert getattr(settled, "refused_stage", None) == "envio"
    assert "A página 1 foi recusada no envio, depois de reservada e assumida" in (
        history(world, settled)
    )


@DB
@pytest.mark.parametrize("site", ["claim", "retry-claim"])
def test_a_moved_page_states_the_claim_that_refused_it(
    world: World, monkeypatch: pytest.MonkeyPatch, site: str
) -> None:
    # Given the connection version moves at page 1's claim, or at its retry's
    # claim after a complete 401 (the retry's refusal is settled from the call).
    protocol = import_module("apps.integrations.call_protocol")
    module = payments if site == "claim" else protocol
    real = module.claim

    def renew_then_claim(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        _renew(world)
        return real(*args, **kwargs)

    monkeypatch.setattr(module, "claim", renew_then_claim)
    if site == "retry-claim":
        world.script(Reply(status=401))
    refused = world.consult()
    # Then both read the claim stage; the retry names the new attempt of a page
    # already sent once without a charge.
    assert getattr(refused, "refused_stage", None) == "claim"
    # The retry's claim checks admission before it books the retry, so the
    # retry was never reserved: no "depois de reservada" for it.
    opening = (
        "A página 1 foi recusada ao ser assumida para envio, depois de reservada"
        if site == "claim"
        else "A nova tentativa da página 1 foi recusada ao ser assumida para envio"
    )
    sent = (
        "Nenhuma página foi enviada."
        if site == "claim"
        else "A página 1 foi enviada, sem cobrança."
    )
    assert history(world, refused) == (
        f"{opening}, sem registro da causa; a procuração do cliente não foi "
        f"alterada. {sent}"
    )


def test_a_refusal_recorded_without_a_stage_keeps_its_history_wording() -> None:
    # Given a refusal recorded before stages were (no stage, no page calls).
    older = PaymentQuery(state="sem_procuracao", failure_code="autorizacao_ausente")
    # Then it reads as before: no stage is guessed.
    assert query_detail(older, []) == (
        "A admissão recusou a consulta: a procuração eletrônica do cliente (00004) "
        "não estava em vigor. Nenhuma página foi enviada."
    )


# Repair witnesses for core-a-stage (AXRM-045-stage-repair-plan.md). The stage is
# read with getattr so the trees without the column fail on an assertion.
NO_403: Final = "por um bloqueio do escritório (pendência sem código 403 registrado)"
KEPT: Final = "a procuração do cliente não foi alterada"


def _stage(query: PaymentQuery) -> object:
    return getattr(query, "refused_stage", None)


def _stored_query(world: World) -> PaymentQuery:
    with tenant_context(world.termo.tenant.pk):
        return PaymentQuery.objects.get(client=world.termo.client)


def _redeliver(world: World, query_id: UUID) -> PaymentQuery:
    """Redeliver after the worker died: its lease (if it held one) runs out."""
    with tenant_context(world.termo.tenant.pk):
        owner = (
            PaymentQuery.objects.filter(pk=query_id)
            .values_list("settlement_owner", flat=True)
            .get()
        )
    if owner is not None:
        lease_runs_out(world, query_id)
    return payments.run_payment_query(world.termo.tenant.pk, query_id)


def _turn_the_window(world: World) -> None:
    with tenant_context(world.termo.tenant.pk):
        budget = ProviderBudget.objects.get()
        earlier = (budget.window_start - timedelta(days=1)).replace(day=1)
        ProviderBudget.objects.update(window_start=earlier)


def _no_cap(world: World) -> None:
    with tenant_context(world.termo.tenant.pk):
        ProviderBudget.objects.update(cap_microbrl=0)


def _escaped(run: Callable[[], object]) -> list[str]:
    """The reasons of the admission errors `run` lets reach its caller."""
    try:
        run()
    except AdmissionDeniedError as error:
        return [error.reason]
    return []


def _raised(run: Callable[[], object]) -> list[str]:
    """Every error `run` lets reach its caller, by class and reason: an escape of
    any kind then fails on the assertion, never before it."""
    try:
        run()
    except Exception as error:  # noqa: BLE001 - the witness asserts on any escape
        return [f"{type(error).__name__}: {getattr(error, 'reason', '') or error}"]
    return []


def _not_settled(world: World) -> None:
    """One send, the consultation still active, unstaged, and no receipt."""
    query = _stored_query(world)
    assert (query.state, _stage(query)) == ("em_andamento", "")
    assert len(world.sent()) == 1
    with tenant_context(world.termo.tenant.pk):
        assert not FederalConsultation.objects.filter(
            client=world.termo.client
        ).exists()


def _lose_the_hold(world: World) -> None:
    """The page's held slot and its budget month stop matching (SP-COMP fault)."""
    with tenant_context(world.termo.tenant.pk):
        ProviderReservation.objects.filter(call__operation="SP-PAG").update(
            attempt_number=F("attempt_number") + 50
        )
    _turn_the_window(world)


@DB
def test_an_ordinary_veto_at_the_retry_claim_reads_the_claim_stage(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given page 1's complete 401; a firm issue opens right before the real retry
    # claim (no version moves), so the retry is neither booked nor claimed.
    protocol = import_module("apps.integrations.call_protocol")
    refusals: list[tuple[UUID, str, str, str, dict[str, Any]]] = []
    monkeypatch.setattr(
        protocol,
        "claim",
        _recording_claim(
            world, protocol, refusals, lambda _id: _block_without_a_403(world)
        ),
    )
    world.script(Reply(status=401))
    refused = world.consult()
    # Then the refusal reads the retry's claim, never its dispatch.
    assert _stage(refused) == "claim"
    assert history(world, refused) == (
        f"A nova tentativa da página 1 foi recusada ao ser assumida para envio, "
        f"{NO_403}; {KEPT}. A página 1 foi enviada, sem cobrança."
    )
    [call] = world.calls()
    assert len(world.sent()) == 1
    assert (call.state, call.fence, call.attempts) == (CallState.RETRY, 1, 1)
    assert [slot[:2] for slot in _slots(_target(world, call.pk))] == [(1, "released")]


@DB
def test_a_budget_error_after_the_page_was_sent_is_never_staged(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given page 1 answered on the wire; while it was out, its held slot and its
    # budget month stopped matching, so settling the sent page raises.
    protocol = import_module("apps.integrations.call_protocol")
    real_transmit = protocol.transmit

    def transmit_then_lose_the_hold(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        reply = real_transmit(*args, **kwargs)
        _lose_the_hold(world)
        return reply

    monkeypatch.setattr(protocol, "transmit", transmit_then_lose_the_hold)
    world.script(page([]))
    escaped = _escaped(world.consult)
    # Then the original error reaches the task: no refusal receipt, no quota
    # ending, and no pre-wire stage for a page that was already sent.
    assert escaped == ["cota_ausente"]
    _not_settled(world)


@DB
def test_a_live_quota_at_the_first_claim_reads_the_claim_stage(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given page 1 full and billed; page 2 reserved, then the budget window turns
    # over before its claim, which records the quota refusal and returns None.
    real = import_module("apps.integrations.call_protocol").reserve
    reserved = []

    def reserve_then_turn_the_window(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        row = real(*args, **kwargs)
        reserved.append(row)
        if len(reserved) == 2:
            _turn_the_window(world)
        return row

    monkeypatch.setattr(payments, "reserve", reserve_then_turn_the_window)
    world.script(page(support.darfs(100)))
    stopped = world.consult()
    # Then the live settlement states page 2's claim, by the budget's reason.
    assert _stage(stopped) == "claim"
    assert history(world, stopped) == (
        "A página 2 foi recusada ao ser assumida para envio, depois de reservada, "
        "pelo controle de custos: a reserva de custo da página venceu antes do "
        "envio. A página 1 foi enviada e cobrada."
    )


def _die_at_reserve(world: World, patch: pytest.MonkeyPatch) -> None:
    real = import_module("apps.integrations.call_protocol").reserve
    _no_cap(world)

    def reserve(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        try:
            return real(*args, **kwargs)
        except BudgetDeniedError:
            raise SystemExit from None

    patch.setattr(payments, "reserve", reserve)


def _die_after_the_claim_returned_none(
    world: World,
    patch: pytest.MonkeyPatch,
    cause: Callable[[World], None] = _turn_the_window,
) -> None:
    protocol = import_module("apps.integrations.call_protocol")
    real_reserve, real_claim = protocol.reserve, protocol.claim

    def reserve(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        row = real_reserve(*args, **kwargs)
        cause(world)
        return row

    def claim(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        ticket = real_claim(*args, **kwargs)
        if ticket is None:
            raise SystemExit
        return ticket

    patch.setattr(payments, "reserve", reserve)
    patch.setattr(payments, "claim", claim)


@DB
@pytest.mark.parametrize("site", ["reserve", "claim", "dispatch"])
def test_a_saved_quota_keeps_its_boundary_on_redelivery(
    world: World, monkeypatch: pytest.MonkeyPatch, site: str
) -> None:
    # Given page 1's quota refusal saved on its call at reserve, at claim or at
    # dispatch, and the worker dead before it settled the consultation.
    if site == "dispatch":
        stopped = _stopped_at_settlement(
            world, monkeypatch, lambda: _turn_the_window(world)
        )
    else:
        with monkeypatch.context() as patch:
            (
                _die_at_reserve
                if site == "reserve"
                else _die_after_the_claim_returned_none
            )(world, patch)
            with pytest.raises(SystemExit):
                world.consult()
        stopped = _stored_query(world)
    [call] = world.calls()
    assert call.state == CallState.QUOTA
    settled = _redeliver(world, stopped.pk)
    # Then the redelivered settlement keeps the saved cause and its boundary.
    assert (
        _stage(settled)
        == {"reserve": "reserva", "claim": "claim", "dispatch": "envio"}[site]
    )
    assert settled.failure_code == call.provider_code
    assert world.sent() == []
    if site != "dispatch":
        # Reserve and claim share fence 0 and no attempt; only the reservation
        # (its tariff and its slot) tells them apart.
        target = _target(world, call.pk)
        assert (call.fence, target["observations"]) == (0, [])
        assert (bool(call.tariff_revision), bool(target["slots"])) == (
            (False, False) if site == "reserve" else (True, True)
        )


# A real first claim refused by the budget, then its quote erased: the cause run
# after the booking, the saved code, the columns erased and the stage-less reason.
ERASED_QUOTE: Final[
    dict[str, tuple[Callable[[World], None], str, dict[str, object], str]]
] = {
    "tariff": (
        _turn_the_window,
        "reserva_vencida",
        {"tariff_revision": ""},
        "a reserva de custo da página venceu antes do envio",
    ),
    "quote-and-count": (
        _no_cap,
        "cota_esgotada",
        {"tariff_revision": "", "reserved_microbrl": 0, "version": 1},
        "o limite mensal de consultas acabou",
    ),
}


@DB
@pytest.mark.parametrize("cut", list(ERASED_QUOTE))
def test_a_first_claim_quota_whose_quote_was_erased_claims_no_stage(
    world: World, monkeypatch: pytest.MonkeyPatch, cut: str
) -> None:
    # Given a real first claim refused by the budget and saved on page 1's call,
    # its worker dead before settling, then its quote erased (with its count).
    cause, code, damage, reason = ERASED_QUOTE[cut]
    with monkeypatch.context() as patch:
        _die_after_the_claim_returned_none(world, patch, cause)
        with pytest.raises(SystemExit):
            world.consult()
    [call] = world.calls()
    before = _target(world, call.pk)
    assert (
        call.state,
        call.provider_code,
        call.version,
        call.fence,
        call.attempts,
        call.reserved_microbrl,
    ) == (CallState.QUOTA, code, 2, 0, 0, PAGE_MICROBRL)
    assert call.tariff_revision
    assert before["observations"] == []
    assert _slots(before) == [(1, "released", PAGE_MICROBRL)]
    with tenant_context(world.termo.tenant.pk):
        ProviderCall.objects.filter(pk=call.pk).update(**damage)
    after = _target(world, call.pk)
    assert set(_delta(before["call"], after["call"])) == set(damage)
    stopped = _stored_query(world)
    ended: list[PaymentQuery] = []
    raised = _raised(lambda: ended.append(_redeliver(world, stopped.pk)))
    # Then no stage is claimed; the saved cause, call and digest stay.
    assert raised == []
    assert _ending(ended[0]) == ("cota_esgotada", code, "", False)
    assert _receipts(world) == [(str(call.pk), call.request_digest)]
    assert world.sent() == []
    assert _slots(_target(world, call.pk)) == _slots(before)
    assert history(world, ended[0]) == (
        f"O controle de custos recusou a página 1 antes do envio: {reason}. {NONE_SENT}"
    )


def _fresh_checks(patch: pytest.MonkeyPatch) -> list[str]:
    """Each fresh permission or termo check a run asks from now on, in order."""
    asked: list[str] = []
    # The module's current lookup, a termo already patched away included.
    allowed, parties = payments._initiator_allowed, vars(payments)["termo_parties"]

    def permission(query: PaymentQuery) -> bool:
        asked.append("permission")
        return allowed(query)

    def termo(*args: Any) -> Any:  # noqa: ANN401 - the termo lookup's own result
        asked.append("termo")
        return parties(*args)

    patch.setattr(payments, "_initiator_allowed", permission)
    patch.setattr(payments, "termo_parties", termo)
    return asked


@DB
def test_a_saved_pause_at_dispatch_keeps_its_stage_on_redelivery(
    world: World, monkeypatch: pytest.MonkeyPatch, settings: SettingsWrapper
) -> None:
    # Given a pause saved by page 1's dispatch, and the worker dead before settling.
    stopped = _stopped_at_settlement(
        world, monkeypatch, lambda: setattr(settings, "SERPRO_PAUSED", True)
    )
    # When it is redelivered unpaused, after the firm's termo has gone.
    settings.SERPRO_PAUSED = False
    monkeypatch.setattr(payments, "termo_parties", lambda *_args: None)
    asked = _fresh_checks(monkeypatch)
    settled = _redeliver(world, stopped.pk)
    # Then the saved pause decides it, before any fresh termo check, and the
    # generic ending states the dispatch stage it was saved at.
    assert _stage(settled) == "envio"
    assert history(world, settled) == (
        "A página 1 foi recusada no envio, depois de reservada e assumida, antes do "
        "1º byte (registro pausada). Nenhuma página foi enviada."
    )
    # And it decided at the first read: neither the requester's permission nor
    # the termo was asked again.
    assert asked == []


@DB
def test_a_quota_at_the_retry_claim_reads_the_claim_stage(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given page 1's complete 401; the cap is gone right before the retry claim.
    protocol = import_module("apps.integrations.call_protocol")
    refusals: list[tuple[UUID, str, str, str, dict[str, Any]]] = []
    monkeypatch.setattr(
        protocol,
        "claim",
        _recording_claim(world, protocol, refusals, lambda _id: _no_cap(world)),
    )
    world.script(Reply(status=401))
    refused = world.consult()
    # Then the retry's claim refused it, by the budget's own reason.
    assert _stage(refused) == "claim"
    assert history(world, refused) == (
        "A nova tentativa da página 1 foi recusada ao ser assumida para envio, pelo "
        "controle de custos: o limite mensal de consultas acabou. A página 1 foi "
        "enviada, sem cobrança."
    )
    [call] = world.calls()
    assert [slot[0] for slot in _slots(_target(world, call.pk))] == [1]


def test_the_quota_sentence_states_the_recorded_stage() -> None:
    # Given two quota refusals alike in state, code and page facts.
    claim_q = PaymentQuery(state="cota_esgotada", failure_code="cota_esgotada")
    envio_q = PaymentQuery(state="cota_esgotada", failure_code="cota_esgotada")
    setattr(claim_q, "refused_stage", "claim")  # noqa: B010 - absent on the red tree
    setattr(envio_q, "refused_stage", "envio")  # noqa: B010 - absent on the red tree
    reason = "pelo controle de custos: o limite mensal de consultas acabou."
    # Then each states its own stage.
    assert query_detail(claim_q, []) == (
        "A página 1 foi recusada ao ser assumida para envio, depois de reservada, "
        f"{reason} Nenhuma página foi enviada."
    )
    assert query_detail(envio_q, []) == (
        "A página 1 foi recusada no envio, depois de reservada e assumida, antes do "
        f"1º byte, {reason} Nenhuma página foi enviada."
    )


def _a_competitor_reserves_after_my_refusal(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> list[ProviderCall]:
    """My page-1 reserve is refused; the issue clears; another delivery reserves it."""
    real = import_module("apps.integrations.call_protocol").reserve
    competitors: list[ProviderCall] = []

    def reserve(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        try:
            return real(*args, **kwargs)
        except AdmissionDeniedError:
            if competitors:
                raise
            with tenant_context(world.termo.tenant.pk):
                FirmIntegrationIssue.objects.update(state="resolvida")
            competitors.append(real(*args, **kwargs))
            raise

    _block_without_a_403(world)
    monkeypatch.setattr(payments, "reserve", reserve)
    return competitors


@DB
def test_a_refusal_at_reservation_names_its_own_page_after_a_competitor(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given page 1 refused at reservation, then reserved by another delivery,
    # whose unsent call this consultation's ending cancels.
    competitors = _a_competitor_reserves_after_my_refusal(world, monkeypatch)
    refused = world.consult()
    # Then the history names page 1, the page that was refused.
    assert _stage(refused) == "reserva"
    detail = history(world, refused)
    assert detail.startswith("A página 1 foi recusada ao ser reservada"), detail
    assert detail.endswith("Nenhuma página foi enviada."), detail
    assert len(competitors) == 1
    assert [call.state for call in world.calls()] == [CallState.CANCELLED]
    assert world.sent() == []


@DB
def test_a_refusal_before_any_call_never_cites_a_competitors_call(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given page 1 refused at reservation (no call of mine), then reserved by
    # another delivery under the same page key.
    competitors = _a_competitor_reserves_after_my_refusal(world, monkeypatch)
    world.consult()
    [competitor] = competitors
    # Then my refusal's receipt cites no call: never the competitor's.
    with tenant_context(world.termo.tenant.pk):
        refs = list(
            FederalConsultation.objects.filter(client=world.termo.client).values_list(
                "provider_ref", flat=True
            )
        )
    assert refs == [""], f"competitor {competitor.pk}"


@DB
def test_a_claim_that_returned_none_on_an_unrefused_call_is_not_staged(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given page 1 reserved, and its claim skipped (None) with nothing refused.
    monkeypatch.setattr(payments, "claim", lambda *_args, **_kwargs: None)
    query = world.consult()
    # Then no stage is guessed for a call that no admission refused.
    assert _stage(query) == ""


@DB
def test_an_expired_started_page_is_never_staged_at_claim(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given page 1 started and sent, and the worker dead before finalizing it.
    protocol = import_module("apps.integrations.call_protocol")

    def die(*_args: object, **_kwargs: object) -> None:
        raise SystemExit

    with monkeypatch.context() as patch:
        patch.setattr(protocol, "finalize", die)
        world.script(page([]))
        with pytest.raises(SystemExit):
            world.consult()
    [call] = world.calls()
    assert call.state == CallState.STARTED
    # When its hold and budget month are gone and both leases have run out,
    # the redelivery's claim settles the expired send before any admission.
    _lose_the_hold(world)
    with tenant_context(world.termo.tenant.pk):
        ProviderCall.objects.filter(pk=call.pk).update(
            lease_until=timezone.now() - timedelta(seconds=1)
        )
    stopped = _stored_query(world)
    escaped = _escaped(lambda: _redeliver(world, stopped.pk))
    # Then the claim's own error reaches the task: nothing is sent again, and no
    # refusal receipt, quota ending or claim stage is recorded for it.
    assert escaped == ["cota_ausente"]
    _not_settled(world)


def test_the_retry_fact_is_frozen_with_the_refusal_never_read_from_the_pages() -> None:
    # Given a first claim refused after another delivery's unbilled send of the
    # page, and a retry claim refused with no send on record.
    first = PaymentQuery(state="falha", failure_code=ADMISSION_REFUSED)
    retry = PaymentQuery(state="falha", failure_code=ADMISSION_REFUSED)
    for query, retried in ((first, False), (retry, True)):
        setattr(query, "refused_stage", "claim")  # noqa: B010 - absent on the red tree
        setattr(query, "refused_retry", retried)  # noqa: B010 - absent on the red tree
    sent = import_module("apps.integrations.serpro.payments_panel").PageFact(
        1, sent=True, billed="nao", refused=False
    )
    # Then each states the attempt frozen with it; the page facts only say sent.
    assert query_detail(first, [sent]) == (
        "A página 1 foi recusada ao ser assumida para envio, depois de reservada, "
        f"sem registro da causa; {KEPT}. A página 1 foi enviada, sem cobrança."
    )
    assert query_detail(retry, []) == (
        "A nova tentativa da página 1 foi recusada ao ser assumida para envio, sem "
        f"registro da causa; {KEPT}. Nenhuma página foi enviada."
    )


@DB
def test_a_quota_refusal_committed_at_reservation_cites_its_own_call(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given no cap: page 1's reservation records its quota refusal on a call.
    _no_cap(world)
    real = import_module("apps.integrations.call_protocol").reserve
    raised: list[BudgetDeniedError] = []

    def reserve(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        try:
            return real(*args, **kwargs)
        except BudgetDeniedError as error:
            raised.append(error)
            raise

    monkeypatch.setattr(payments, "reserve", reserve)
    refused = world.consult()
    [call] = world.calls()
    assert call.state == CallState.QUOTA
    # Then the refusal's receipt cites exactly that call.
    with tenant_context(world.termo.tenant.pk):
        refs = list(
            FederalConsultation.objects.filter(client=world.termo.client).values_list(
                "provider_ref", flat=True
            )
        )
    assert (refs, _stage(refused)) == ([str(call.pk)], "reserva")
    # And the refusal the reservation raised names that call as its own.
    assert [(error.site, error.retry, error.call_id) for error in raised] == [
        ("reserve", False, call.pk)
    ]


# Round-3 repair witnesses (AXRM-045-stage-repair2-plan.md, the REJECT at :871).


def _receipts(world: World) -> list[tuple[str, str]]:
    with tenant_context(world.termo.tenant.pk):
        return list(
            FederalConsultation.objects.filter(client=world.termo.client)
            .order_by("created_at")
            .values_list("provider_ref", "scope_digest")
        )


def _bad_quote(world: World) -> None:
    """A valid budget row whose tariff revision the pricing contract rejects."""
    with tenant_context(world.termo.tenant.pk):
        ProviderBudget.objects.update(tariff_revision="bad/revision")


def _ending(query: PaymentQuery) -> tuple[object, ...]:
    return (
        query.state,
        query.failure_code,
        _stage(query),
        getattr(query, "refused_retry", None),
    )


@DB
def test_a_refusal_saved_between_the_two_preflights_decides_the_ending(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    django_capture_on_commit_callbacks: Any,  # noqa: ANN401 - pytest-django fixture
) -> None:
    # Given a staff consultation past its first preflight; before it enters page 1,
    # another delivery's real reservation commits a quota refusal on page 1 and
    # stops before settling, and then the requester loses access.
    actor, tenant = world.termo.actor, world.termo.tenant.pk
    with tenant_context(tenant), django_capture_on_commit_callbacks():
        query = payments.queue_payment_consultation(
            actor,
            world.termo.client.pk,
            support.WINDOW,
            expected_latest=None,
            nonce="p",
        )
    real_page = payments._page
    entered: list[int] = []
    asked = _fresh_checks(monkeypatch)

    def die(*_args: object, **_kwargs: object) -> None:
        raise SystemExit

    def page_after_another_delivery(*args: Any) -> Any:  # noqa: ANN401
        if not entered:
            entered.append(1)
            _no_cap(world)
            other = (*args[:3], uuid4())
            with monkeypatch.context() as patch:
                patch.setattr(payments, "_refused", die)
                with pytest.raises(SystemExit):
                    real_page(*other)
            with tenant_context(tenant):
                Membership.objects.filter(user=actor).update(
                    role=TenantRole.STAFF_ACCOUNTANT
                )
        asked.append("page 1")
        return real_page(*args)

    monkeypatch.setattr(payments, "_page", page_after_another_delivery)
    settled = payments.run_payment_query(tenant, query.pk)
    # Then the saved refusal decides it, never the fresh permission check.
    assert _ending(settled) == ("cota_esgotada", "cota_esgotada", "reserva", False)
    [call] = world.calls()
    assert (call.state, call.tariff_revision) == (CallState.QUOTA, "")
    assert [ref for ref, _digest in _receipts(world)] == [str(call.pk)]
    assert world.sent() == []
    assert history(world, settled) == (
        "A página 1 foi recusada ao ser reservada, pelo controle de custos: o limite "
        "mensal de consultas acabou. Nenhuma página foi enviada."
    )
    # And page 1 asked no permission again: the only checks are the first
    # preflight's and the other delivery's own.
    assert asked == ["permission", "termo", "permission", "page 1"]


@DB
def test_a_malformed_quote_at_reservation_is_a_booking_refusal_at_its_site(
    world: World,
) -> None:
    # Given a budget row whose tariff revision the pricing contract rejects.
    _bad_quote(world)
    raised = _raised(world.consult)
    # Then the booking refusal ends the consultation at its reservation, citing
    # no call (the insert rolled back) and the page's own digest: nothing of any
    # kind escapes its settlement.
    assert raised == []
    query = _stored_query(world)
    assert _ending(query) == ("falha", "integracao_bloqueada", "reserva", False)
    assert world.calls() == []
    assert _receipts(world) == [("", _page_scope(world, query)[1])]
    assert world.sent() == []
    assert history(world, query) == (
        "A página 1 foi recusada ao ser reservada (registro integracao_bloqueada). "
        "Nenhuma página foi enviada."
    )


@DB
def test_a_malformed_quote_at_the_retry_claim_is_refused_at_that_claim(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given page 1's complete 401, and the tariff revision turned malformed right
    # before the retry claim books the retry (a control: tagged already).
    protocol = import_module("apps.integrations.call_protocol")
    refusals: list[tuple[UUID, str, str, str, dict[str, Any]]] = []
    monkeypatch.setattr(
        protocol,
        "claim",
        _recording_claim(world, protocol, refusals, lambda _id: _bad_quote(world)),
    )
    world.script(Reply(status=401))
    refused = world.consult()
    # Then the retry's claim refused it, citing the page's call.
    assert _ending(refused) == ("falha", "integracao_bloqueada", "claim", True)
    [call] = world.calls()
    assert [ref for ref, _digest in _receipts(world)] == [str(call.pk)]
    assert (call.state, call.fence, call.attempts) == (CallState.RETRY, 1, 1)
    assert len(world.sent()) == 1
    assert [slot[:2] for slot in _slots(_target(world, call.pk))] == [(1, "released")]
    assert history(world, refused) == (
        "A nova tentativa da página 1 foi recusada ao ser assumida para envio "
        "(registro integracao_bloqueada). A página 1 foi enviada, sem cobrança."
    )


def _cause_after_claim(
    patch: pytest.MonkeyPatch, module: ModuleType, cause: Callable[[], None]
) -> None:
    real = module.claim

    def claim(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        ticket = real(*args, **kwargs)
        cause()
        return ticket

    patch.setattr(module, "claim", claim)


def _install(
    kind: str, world: World, patch: pytest.MonkeyPatch, settings: SettingsWrapper
) -> None:
    """Cause one recorded refusal of `kind` on page 1."""
    protocol = import_module("apps.integrations.call_protocol")
    if kind == "reserve-quota":
        _no_cap(world)
    elif kind == "claim-moved":
        real = protocol.claim

        def renew_then_claim(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
            _renew(world)
            return real(*args, **kwargs)

        patch.setattr(payments, "claim", renew_then_claim)
    elif kind == "retry-claim-quota":
        # Only the retry's claim goes through the protocol's own name.
        world.script(Reply(status=401))
        real_claim = protocol.claim

        def refuse_the_retry_claim(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
            _no_cap(world)
            ticket = real_claim(*args, **kwargs)
            if ticket is None:
                raise SystemExit
            return ticket

        patch.setattr(protocol, "claim", refuse_the_retry_claim)
    elif kind == "retry-dispatch-pause":
        world.script(Reply(status=401))
        _cause_after_claim(
            patch, protocol, lambda: setattr(settings, "SERPRO_PAUSED", True)
        )
    else:
        cause = {
            "dispatch-authority": lambda: _revoke(world),
            "dispatch-quota": lambda: _turn_the_window(world),
            "dispatch-pause": lambda: setattr(settings, "SERPRO_PAUSED", True),
            "dispatch-moved": lambda: _renew(world),
        }[kind]
        _cause_after_claim(patch, payments, cause)


DISPATCH: Final = (
    "A página 1 foi recusada no envio, depois de reservada e assumida, antes do 1º byte"
)
NONE_SENT: Final = "Nenhuma página foi enviada."
# One recorded refusal, one ending: (state, code, stage, retry, history).
RECORDED: Final[dict[str, tuple[object, ...]]] = {
    "reserve-quota": (
        "cota_esgotada",
        "cota_esgotada",
        "reserva",
        False,
        (
            "A página 1 foi recusada ao ser reservada, pelo controle de custos: o "
            f"limite mensal de consultas acabou. {NONE_SENT}"
        ),
    ),
    "claim-moved": (
        "falha",
        ADMISSION_REFUSED,
        "claim",
        False,
        (
            "A página 1 foi recusada ao ser assumida para envio, depois de "
            f"reservada, sem registro da causa; {KEPT}. {NONE_SENT}"
        ),
    ),
    "dispatch-authority": (
        "sem_procuracao",
        CLIENT_ABSENT,
        "envio",
        False,
        (
            f"{DISPATCH}: a procuração eletrônica do cliente (00004) estava em "
            "vigor quando a página 1 foi reservada e deixou de estar antes do "
            f"envio. {NONE_SENT}"
        ),
    ),
    "dispatch-quota": (
        "cota_esgotada",
        "reserva_vencida",
        "envio",
        False,
        (
            f"{DISPATCH}, pelo controle de custos: a reserva de custo da página "
            f"venceu antes do envio. {NONE_SENT}"
        ),
    ),
    "dispatch-pause": (
        "falha",
        "pausada",
        "envio",
        False,
        f"{DISPATCH} (registro pausada). {NONE_SENT}",
    ),
    # The connection version moves after the claim: dispatch refuses the moved
    # call, at its own site.
    "dispatch-moved": (
        "falha",
        ADMISSION_REFUSED,
        "envio",
        False,
        f"{DISPATCH}, sem registro da causa; {KEPT}. {NONE_SENT}",
    ),
    "retry-dispatch-pause": (
        "falha",
        "pausada",
        "envio",
        True,
        (
            "A nova tentativa da página 1 foi recusada no envio, depois de "
            "reservada e assumida, antes do 1º byte (registro pausada). A página 1 "
            "foi enviada, sem cobrança."
        ),
    ),
}


@DB
@pytest.mark.parametrize("twin", ["live", "retaken"])
@pytest.mark.parametrize("kind", list(RECORDED))
def test_a_recorded_refusal_ends_the_same_live_or_retaken(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    settings: SettingsWrapper,
    kind: str,
    twin: str,
) -> None:
    # Given one refusal the protocol records on page 1's call, settled by its own
    # runner, or retaken after that runner died before settling it.
    if twin == "live":
        _install(kind, world, monkeypatch, settings)
        query = world.consult()
    else:
        with monkeypatch.context() as patch:
            _install(kind, world, patch, settings)
            patch.setattr(payments, "_refused", lambda *_a, **_k: _exit())
            with pytest.raises(SystemExit):
                world.consult()
        query = _redeliver(world, _stored_query(world).pk)
    # Then both twins end alike, citing the page's call.
    state, code, stage, retry, detail = RECORDED[kind]
    assert _ending(query) == (state, code, stage, retry)
    [call] = world.calls()
    assert [ref for ref, _digest in _receipts(world)] == [str(call.pk)]
    assert history(world, query) == detail


# A refusal only a saved record shows (its runner dies before it settles).
SAVED_ONLY: Final[dict[str, tuple[str, str]]] = {
    "retry-claim-quota": ("cota_esgotada", "cota_esgotada"),
}


def _exit() -> None:
    raise SystemExit


@DB
@pytest.mark.parametrize("site", ["retry-claim", "retry-dispatch"])
def test_a_client_revoked_before_the_retry_names_the_refused_retry(
    world: World, monkeypatch: pytest.MonkeyPatch, site: str
) -> None:
    # Given page 1's complete 401 (sent), then the client's 00004 revoked right
    # before the retry's claim, or right after it, before its dispatch.
    protocol = import_module("apps.integrations.call_protocol")
    if site == "retry-claim":
        refusals: list[tuple[UUID, str, str, str, dict[str, Any]]] = []
        monkeypatch.setattr(
            protocol,
            "claim",
            _recording_claim(world, protocol, refusals, lambda _id: _revoke(world)),
        )
    else:
        _cause_after_claim(monkeypatch, protocol, lambda: _revoke(world))
    world.script(Reply(status=401))
    refused = world.consult()
    # Then the clause names the refused retry, never the page's first send.
    opening = {
        "retry-claim": "ao ser assumida para envio",
        "retry-dispatch": "no envio, depois de reservada e assumida, antes do 1º byte",
    }[site]
    assert history(world, refused) == (
        f"A nova tentativa da página 1 foi recusada {opening}: a procuração "
        "eletrônica do cliente (00004) não estava em vigor para essa nova "
        "tentativa. A página 1 foi enviada, sem cobrança."
    )
    assert (_stage(refused), getattr(refused, "refused_retry", None)) == (
        "claim" if site == "retry-claim" else "envio",
        True,
    )
    [call] = world.calls()
    assert len(world.sent()) == 1
    assert [slot[:2] for slot in _slots(_target(world, call.pk))] == (
        [(1, "released")]
        if site == "retry-claim"
        else [(1, "released"), (2, "released")]
    )


def test_the_expired_reservation_sentence_names_the_refused_retry() -> None:
    # Given a retry's reservation that expired between its claim and dispatch,
    # after page 1's first send without a charge.
    query = PaymentQuery(state="cota_esgotada", failure_code="reserva_vencida")
    setattr(query, "refused_stage", "envio")  # noqa: B010 - absent on the red tree
    setattr(query, "refused_retry", True)  # noqa: B010 - absent on the red tree
    sent = import_module("apps.integrations.serpro.payments_panel").PageFact(
        1, sent=True, billed="nao", refused=False
    )
    # Then the reason names the retry's reservation, never the page's first send.
    assert query_detail(query, [sent]) == (
        "A nova tentativa da página 1 foi recusada no envio, depois de reservada e "
        "assumida, antes do 1º byte, pelo controle de custos: a reserva de custo "
        "dessa nova tentativa venceu antes de ela ser enviada. A página 1 foi "
        "enviada, sem cobrança."
    )


# Round-4 repair witnesses (AXRM-045-stage-repair3-plan.md, the REJECT at :893).
# A refusal committed while a fresh check runs is forced in-lock by a second real
# session, through the ownership file's Event gates: bounded waits, no sleeps.
SAVED_QUOTA: Final = (
    "A página 1 foi recusada ao ser reservada, pelo controle de custos: o limite "
    "mensal de consultas acabou. Nenhuma página foi enviada."
)


def _on_main(
    monkeypatch: pytest.MonkeyPatch, step: str, at: int, action: Callable[[], None]
) -> None:
    """Run `action`, then the real `payments.<step>`, at its `at`-th main call."""
    real = getattr(payments, step)
    calls: list[int] = []

    def gated(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401 - any step
        if threading.current_thread() is threading.main_thread():
            calls.append(1)
            if len(calls) == at:
                action()
        return real(*args, **kwargs)

    monkeypatch.setattr(payments, step, gated)


class _Reserver:
    """Another delivery parked at its real reservation of the same page 1."""

    def __init__(
        self,
        world: World,
        monkeypatch: pytest.MonkeyPatch,
        capture: Any,  # noqa: ANN401
    ) -> None:
        self.query = ownership.staff_query(world, capture, "in-lock")
        self.waiting, self.refused = ownership.Stop(), ownership.Stop()
        ownership.stop_at(monkeypatch, "reserve", late=self.waiting)
        ownership.stop_at(monkeypatch, "_refused", late=self.refused)
        self.pool, self.late = runner("late", lambda: ownership.run(self.query))
        assert self.waiting.entered.wait(timeout=10)
        # Committed before this delivery locks anything: the other one must see it.
        _no_cap(world)

    def commit(self) -> None:
        """Let it commit its quota refusal on page 1; it stops before settling."""
        self.waiting.release.set()
        assert self.refused.entered.wait(timeout=10)

    def finish(self) -> str:
        self.waiting.release.set()
        self.refused.release.set()
        try:
            return self.late.result(timeout=25)
        finally:
            self.pool.shutdown(wait=True)


def _demote(world: World) -> None:
    ownership.access(world, TenantRole.STAFF_ACCOUNTANT)


@DB
@pytest.mark.parametrize("check", ["first-permission", "page-permission", "termo"])
def test_a_refusal_committed_during_a_fresh_check_decides_the_ending(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    django_capture_on_commit_callbacks: Any,  # noqa: ANN401 - pytest-django fixture
    check: str,
) -> None:
    # Given another delivery parked at page 1's real reservation; this delivery
    # finds nothing saved, and while its fresh check runs the other commits a
    # quota refusal on page 1, then the check denies.
    other = _Reserver(world, monkeypatch, django_capture_on_commit_callbacks)
    try:
        if check == "first-permission":
            _demote(world)
            _on_main(monkeypatch, "_initiator_allowed", 1, other.commit)
        elif check == "page-permission":
            _on_main(monkeypatch, "_page", 1, lambda: _demote(world))
            _on_main(monkeypatch, "_initiator_allowed", 2, other.commit)
        else:

            def termo_gone(*_args: object) -> None:
                other.commit()

            monkeypatch.setattr(payments, "termo_parties", termo_gone)
        tenant = world.termo.tenant.pk
        ended: list[PaymentQuery] = []
        raised = _raised(
            lambda: ended.append(payments.run_payment_query(tenant, other.query.pk))
        )
        before = _receipts(world)
    finally:
        late = other.finish()
    # Then the refusal saved before the ending was chosen decides it, whole.
    assert raised == []
    assert _ending(ended[0]) == ("cota_esgotada", "cota_esgotada", "reserva", False)
    [call] = world.calls()
    assert (call.state, call.tariff_revision) == (CallState.QUOTA, "")
    assert before == [(str(call.pk), call.request_digest)]
    assert world.sent() == []
    assert history(world, ended[0]) == SAVED_QUOTA
    # And the other delivery, finding it settled, writes nothing more.
    assert (late, _receipts(world)) == ("cota_esgotada", before)


@DB
def test_a_refusal_committed_after_the_last_read_never_amends_the_ending(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    django_capture_on_commit_callbacks: Any,  # noqa: ANN401 - pytest-django fixture
) -> None:
    # Given the same race, but the other delivery commits only once the ending
    # was chosen from the last read (a control: the decision point).
    other = _Reserver(world, monkeypatch, django_capture_on_commit_callbacks)
    try:
        _demote(world)
        _on_main(monkeypatch, "_finish", 1, other.commit)
        tenant = world.termo.tenant.pk
        ended: list[PaymentQuery] = []
        raised = _raised(
            lambda: ended.append(payments.run_payment_query(tenant, other.query.pk))
        )
    finally:
        late = other.finish()
    # Then the permission ending stands; the later refusal is never grafted on.
    assert raised == []
    assert _ending(ended[0]) == ("falha", "solicitante_sem_permissao", "", False)
    [call] = world.calls()
    assert call.state == CallState.QUOTA
    assert (late, _receipts(world)) == ("falha", [])


@DB
def test_a_vetoed_reservation_yields_to_a_refusal_saved_on_its_page(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given page 1's reservation vetoed by a firm block (no call); the block
    # clears and another delivery commits a quota refusal on page 1 before this
    # one settles its veto.
    real = import_module("apps.integrations.call_protocol").reserve
    vetoed: list[int] = []

    def reserve_vetoed_then_saved(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        try:
            return real(*args, **kwargs)
        except AdmissionDeniedError:
            if vetoed:
                raise
            vetoed.append(1)
            with tenant_context(world.termo.tenant.pk):
                FirmIntegrationIssue.objects.update(state="resolvida")
            _no_cap(world)
            with pytest.raises(BudgetDeniedError):
                real(*args, **kwargs)
            raise

    _block_without_a_403(world)
    monkeypatch.setattr(payments, "reserve", reserve_vetoed_then_saved)
    ended: list[PaymentQuery] = []
    raised = _raised(lambda: ended.append(world.consult()))
    # Then the saved refusal settles whole: its cause, digest and call.
    assert raised == []
    assert _ending(ended[0]) == ("cota_esgotada", "cota_esgotada", "reserva", False)
    [call] = world.calls()
    assert (call.state, call.tariff_revision) == (CallState.QUOTA, "")
    assert _receipts(world) == [(str(call.pk), call.request_digest)]
    assert history(world, ended[0]) == SAVED_QUOTA


@DB
def test_a_rolled_back_claim_yields_to_a_refusal_saved_on_the_same_call(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given page 1's claim vetoed by the client's lost authority: rolled back, so
    # the call stays claimable though the veto carries its id. Another delivery
    # then claims that same call and its dispatch records the same cause.
    protocol = import_module("apps.integrations.call_protocol")
    dispatch = import_module("apps.integrations.call_dispatch")
    real_claim = protocol.claim
    vetoed: list[int] = []

    def claim_vetoed_then_taken_over(tenant_id: UUID, call_id: UUID) -> Any:  # noqa: ANN401
        if vetoed:
            return real_claim(tenant_id, call_id)
        vetoed.append(1)
        _revoke(world)
        try:
            real_claim(tenant_id, call_id)
        except AdmissionDeniedError:
            support.declare_and_verify(world.termo)
            ticket = real_claim(tenant_id, call_id)
            assert ticket is not None
            _revoke(world)
            with pytest.raises(AdmissionDeniedError):
                dispatch.begin_io(ticket)
            raise
        msg = "the claim was not vetoed"
        raise AssertionError(msg)

    monkeypatch.setattr(payments, "claim", claim_vetoed_then_taken_over)
    ended: list[PaymentQuery] = []
    raised = _raised(lambda: ended.append(world.consult()))
    # Then the saved dispatch refusal decides it, at its own stage.
    assert raised == []
    [call] = world.calls()
    assert _ending(ended[0]) == ("sem_procuracao", CLIENT_ABSENT, "envio", False)
    assert [ref for ref, _digest in _receipts(world)] == [str(call.pk)]
    assert (call.state, call.fence) == (CallState.AUTHORITY, 1)
    assert world.sent() == []


@DB
def test_my_own_committed_reservation_quota_keeps_its_live_tags(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given page 1's own reservation commits its quota refusal, and that call's
    # records are then obscured before it settles (a control: never re-derived).
    real = import_module("apps.integrations.call_protocol").reserve

    def reserve_then_obscure(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        try:
            return real(*args, **kwargs)
        except BudgetDeniedError as error:
            with tenant_context(world.termo.tenant.pk):
                ProviderCall.objects.filter(pk=str(error.call_id)).update(attempts=1)
            raise

    _no_cap(world)
    monkeypatch.setattr(payments, "reserve", reserve_then_obscure)
    ended: list[PaymentQuery] = []
    raised = _raised(lambda: ended.append(world.consult()))
    # Then it keeps the boundary its own check recorded.
    assert raised == []
    [call] = world.calls()
    assert _ending(ended[0]) == ("cota_esgotada", "cota_esgotada", "reserva", False)
    assert [ref for ref, _digest in _receipts(world)] == [str(call.pk)]


def test_only_a_refusal_its_own_check_committed_skips_arbitration() -> None:
    # Given each refusal shape a check can raise, with its site and call.
    committed = getattr(payments, "_committed_own", None)
    assert callable(committed)
    contracts = import_module("apps.integrations.call_contracts")
    pk = uuid4()
    cases = [
        (contracts.AdmissionDeniedError("bloqueada_autoridade"), "dispatch", pk, True),
        (
            contracts.AdmissionDeniedError("bloqueada_autoridade"),
            "dispatch",
            None,
            False,
        ),
        (BudgetDeniedError("cota_esgotada"), "reserve", pk, True),
        (contracts.AdmissionDeniedError("bloqueada_cota"), "reserve", pk, False),
        (contracts.VersionMovedError("bloqueada_autoridade"), "claim", pk, True),
        (contracts.AdmissionDeniedError("bloqueada_autoridade"), "claim", pk, False),
        (BudgetDeniedError("cota_esgotada"), "claim", pk, False),
    ]
    # Then only a dispatch refusal, a reservation's budget refusal and a moved
    # claim, each on its own call, committed their own refusal.
    got = [
        committed(error.at(site, retry=False, call_id=call_id))
        for error, site, call_id, _want in cases
    ]
    assert got == [want for *_rest, want in cases]


SENT_ONCE: Final = "A página 1 foi enviada, sem cobrança."
PAUSE_UNSTAGED: Final = "A consulta não foi concluída (registro pausada)."
CLIENT_UNSTAGED: Final = (
    "A admissão recusou a consulta: a procuração eletrônica do cliente (00004) não "
    "estava em vigor."
)
MOVED_UNSTAGED: Final = (
    f"A admissão recusou a consulta sem registrar a causa; {KEPT}. {NONE_SENT}"
)
QUOTA_1: Final = "O controle de custos recusou a página 1 antes do envio"
QUOTA_RETRY: Final = (
    "O controle de custos recusou a nova tentativa da página 1 antes do envio"
)
CAP: Final = "o limite mensal de consultas acabou"
T0: Final = datetime(2026, 1, 1, tzinfo=UTC)
OTHER: Final = UUID(int=1)
# One saved refusal, one damaged piece of evidence: (kind, call update, an
# attempt row inserted over a complete first 401, the stage-less history).
DAMAGED: Final[
    dict[str, tuple[str, dict[str, object], dict[str, object] | None, str]]
] = {
    "pause-unpriced": (
        "retry-dispatch-pause",
        {"tariff_revision": ""},
        None,
        f"{PAUSE_UNSTAGED} {SENT_ONCE}",
    ),
    "attempt-unobserved": (
        "dispatch-authority",
        {"attempts": 1},
        None,
        f"{CLIENT_UNSTAGED} {NONE_SENT}",
    ),
    "observation-ahead": (
        "dispatch-authority",
        {"fence": 2, "attempts": 1},
        {"fence": 3},
        f"{CLIENT_UNSTAGED} {SENT_ONCE}",
    ),
    "not-401-late": (
        "dispatch-pause",
        {"fence": 2, "attempts": 1},
        {"fence": 1, "observation": "late"},
        f"{PAUSE_UNSTAGED} {SENT_ONCE}",
    ),
    "not-401-status": (
        "dispatch-pause",
        {"fence": 2, "attempts": 1},
        {"fence": 1, "http_status": 403},
        f"{PAUSE_UNSTAGED} {SENT_ONCE}",
    ),
    "not-401-code": (
        "dispatch-pause",
        {"fence": 2, "attempts": 1},
        {"fence": 1, "provider_code": "serpro_403"},
        f"{PAUSE_UNSTAGED} {SENT_ONCE}",
    ),
    "not-401-outcome": (
        "dispatch-pause",
        {"fence": 2, "attempts": 1},
        {"fence": 1, "outcome": CallState.SUCCESS},
        f"{PAUSE_UNSTAGED} {SENT_ONCE}",
    ),
    "not-401-attempt": (
        "dispatch-pause",
        {"fence": 2, "attempts": 1},
        {"fence": 1, "attempt_number": 2},
        f"{PAUSE_UNSTAGED} {SENT_ONCE}",
    ),
    "stray-observation": (
        "dispatch-pause",
        {},
        {"fence": 1, "http_status": 500, "provider_code": "serpro_500"},
        f"{PAUSE_UNSTAGED} {SENT_ONCE}",
    ),
    "pause-at-claim": (
        "dispatch-pause",
        {"fence": 0, "lease_owner": None, "lease_until": None},
        None,
        f"{PAUSE_UNSTAGED} {NONE_SENT}",
    ),
    "pause-at-retry-claim": (
        "retry-dispatch-pause",
        {"fence": 1},
        None,
        f"{PAUSE_UNSTAGED} {SENT_ONCE}",
    ),
    "unpriced-authority": (
        "claim-moved",
        {"tariff_revision": ""},
        None,
        MOVED_UNSTAGED,
    ),
    "not-401-billed": (
        "dispatch-pause",
        {"fence": 2, "attempts": 1},
        {"fence": 1, "billed": "sim"},
        f"{PAUSE_UNSTAGED} A página 1 foi enviada e cobrada.",
    ),
    "second-result": (
        "retry-dispatch-pause",
        {},
        {"attempt_number": 2, "fence": 2},
        f"{PAUSE_UNSTAGED} {SENT_ONCE}",
    ),
    "booking-saved-again": (
        "reserve-quota",
        {"version": 2},
        None,
        f"{QUOTA_1}: {CAP}. {NONE_SENT}",
    ),
    "claim-never-saved": ("claim-moved", {"version": 1}, None, MOVED_UNSTAGED),
    "booking-with-amount": (
        "reserve-quota",
        {"reserved_microbrl": RECEIPT_MICROBRL},
        None,
        f"{QUOTA_1}: {CAP}. {NONE_SENT}",
    ),
    "booking-held-reason": (
        "reserve-quota",
        {"provider_code": "reserva_vencida"},
        None,
        f"{QUOTA_1}: a reserva de custo da página venceu antes do envio. {NONE_SENT}",
    ),
    "retry-claim-held-reason": (
        "retry-claim-quota",
        {"provider_code": "reserva_ausente"},
        None,
        f"{QUOTA_RETRY}: a reserva de custo da página não foi encontrada. {SENT_ONCE}",
    ),
    "dispatch-fence-erased": (
        "dispatch-authority",
        {"fence": 0},
        None,
        f"{CLIENT_UNSTAGED} {NONE_SENT}",
    ),
    "claim-fence-ahead": ("claim-moved", {"fence": 1}, None, MOVED_UNSTAGED),
    "retry-claim-fence-ahead": (
        "retry-claim-quota",
        {"fence": 2},
        None,
        f"{QUOTA_RETRY}: {CAP}. {SENT_ONCE}",
    ),
    "retry-claim-other-lease": (
        "retry-claim-quota",
        {"lease_owner": OTHER},
        None,
        f"{QUOTA_RETRY}: {CAP}. {SENT_ONCE}",
    ),
    "retry-dispatch-started": (
        "retry-dispatch-pause",
        {"dispatch_started_at": T0},
        None,
        f"{PAUSE_UNSTAGED} {SENT_ONCE}",
    ),
    "retry-call-billed": (
        "retry-dispatch-pause",
        {"billed": "sim"},
        None,
        f"{PAUSE_UNSTAGED} {SENT_ONCE}",
    ),
    "retry-other-owner": (
        "retry-dispatch-pause",
        {"x_request_tag": OTHER},
        None,
        f"{PAUSE_UNSTAGED} {SENT_ONCE}",
    ),
    # Control: a booking refusal saved as a pause no writer leaves; blank on
    # both trees.
    "booking-as-pause": (
        "reserve-quota",
        {"state": CallState.PAUSED},
        None,
        f"O controle de custos recusou a consulta antes do envio: {CAP}. {NONE_SENT}",
    ),
}
# Rows whose damage is the saved state or code itself: (state, code).
ENDS: Final[dict[str, tuple[str, str]]] = {
    "booking-held-reason": ("cota_esgotada", "reserva_vencida"),
    "retry-claim-held-reason": ("cota_esgotada", "reserva_ausente"),
    "booking-as-pause": ("falha", "cota_esgotada"),
}


@DB
@pytest.mark.parametrize("shape", list(DAMAGED))
def test_a_saved_refusal_on_unproven_records_keeps_its_cause_unstaged(
    world: World, monkeypatch: pytest.MonkeyPatch, settings: SettingsWrapper, shape: str
) -> None:
    # Given a refusal saved on page 1's call, its worker dead before settling,
    # and one piece of its evidence then damaged (rows inserted, never edited).
    kind, update, row, detail = DAMAGED[shape]
    with monkeypatch.context() as patch:
        _install(kind, world, patch, settings)
        patch.setattr(payments, "_refused", lambda *_a, **_k: _exit())
        with pytest.raises(SystemExit):
            world.consult()
    [call] = world.calls()
    with tenant_context(world.termo.tenant.pk):
        if update:
            ProviderCall.objects.filter(pk=call.pk).update(**update)
        if row is not None:
            attempt = {
                "attempt_number": 1,
                "observation": "result",
                "outcome": CallState.FAILED,
                "http_status": 401,
                "provider_code": "serpro_401",
                "billed": "nao",
                **row,
            }
            sent = ProviderCallAttempt.objects.create(
                tenant_id=call.tenant_id,
                client_id=call.client_id,
                call=call,
                attempt_id=uuid4(),
                **attempt,
            )
            if "attempts" in update:
                # A counted send's result is on its call too, as finalization
                # writes both from one result.
                ProviderCall.objects.filter(pk=call.pk).update(
                    x_request_tag=sent.attempt_id,
                    http_status=sent.http_status,
                    billed=sent.billed,
                    settled_microbrl=sent.settled_microbrl,
                    response_digest=sent.response_digest,
                )
    stopped = _stored_query(world)
    ended: list[PaymentQuery] = []
    raised = _raised(lambda: ended.append(_redeliver(world, stopped.pk)))
    # Then it keeps its saved cause and receipt, with no stage it cannot prove.
    assert raised == []
    state, code = ENDS.get(shape) or {**RECORDED, **SAVED_ONLY}[kind][:2]
    assert _ending(ended[0]) == (state, code, "", False)
    assert [ref for ref, _digest in _receipts(world)] == [str(call.pk)]
    assert history(world, ended[0]) == detail


@DB
def test_a_retry_pause_keeps_its_stage_beside_its_first_sends_provisional_twin(
    world: World, monkeypatch: pytest.MonkeyPatch, settings: SettingsWrapper
) -> None:
    # Given a retry's pause saved on page 1's call, its worker dead before
    # settling, and a provisional observation of the same first send beside its
    # complete 401: one physical send, two rows.
    with monkeypatch.context() as patch:
        _install("retry-dispatch-pause", world, patch, settings)
        patch.setattr(payments, "_refused", lambda *_a, **_k: _exit())
        with pytest.raises(SystemExit):
            world.consult()
    [call] = world.calls()
    with tenant_context(world.termo.tenant.pk):
        first = ProviderCallAttempt.objects.get(call=call, observation="result")
        ProviderCallAttempt.objects.create(
            tenant_id=call.tenant_id,
            client_id=call.client_id,
            call=call,
            attempt_id=first.attempt_id,
            attempt_number=1,
            fence=first.fence,
            observation="uncertain",
            outcome=CallState.UNCERTAIN,
        )
    stopped = _stored_query(world)
    ended: list[PaymentQuery] = []
    raised = _raised(lambda: ended.append(_redeliver(world, stopped.pk)))
    # Then the retry's stage stands: the same send observed twice is one send.
    assert raised == []
    state, code, stage, retry, detail = RECORDED["retry-dispatch-pause"]
    assert _ending(ended[0]) == (state, code, stage, retry)
    assert [ref for ref, _digest in _receipts(world)] == [str(call.pk)]
    assert history(world, ended[0]) == detail


@DB
def test_a_saved_refusal_without_its_digest_is_never_settled_with_one(
    world: World, monkeypatch: pytest.MonkeyPatch, settings: SettingsWrapper
) -> None:
    # Given a booking refusal saved on page 1's call, its worker dead before
    # settling, then the call's request digest erased.
    with monkeypatch.context() as patch:
        _install("reserve-quota", world, patch, settings)
        patch.setattr(payments, "_refused", lambda *_a, **_k: _exit())
        with pytest.raises(SystemExit):
            world.consult()
    [call] = world.calls()
    with tenant_context(world.termo.tenant.pk):
        ProviderCall.objects.filter(pk=call.pk).update(request_digest="")
    stopped = _stored_query(world)
    raised = _raised(lambda: _redeliver(world, stopped.pk))
    # Then no receipt is written without its digest, and nothing ends staged.
    assert raised != []
    assert _receipts(world) == []
    query = _stored_query(world)
    assert (query.state, _stage(query)) == (stopped.state, _stage(stopped))


def _misfile_the_retry_hold(
    world: World, found: list[list[tuple[int, str, int]]]
) -> None:
    """After the retry's claim, its own hold (attempt 2) is filed under attempt 1,
    whose released slot is parked at 52, and that budget month turns over: only a
    lookup for attempt 1 finds a hold, an expired one."""
    with tenant_context(world.termo.tenant.pk):
        slots = ProviderReservation.objects.filter(call__operation="SP-PAG")
        if not slots.filter(attempt_number=2).exists():
            return
        found.append(
            list(
                slots.order_by("attempt_number").values_list(
                    "attempt_number", "state", "microbrl"
                )
            )
        )
        slots.filter(attempt_number=1).update(attempt_number=52)
        slots.filter(attempt_number=2).update(attempt_number=1)
    _turn_the_window(world)


class _HoldLookups:
    """Each held-slot lookup `authorize` makes, recorded, then made as asked."""

    def __init__(self) -> None:
        self.seen: list[tuple[object, ...]] = []

    @property
    def objects(self) -> "_HoldLookups":
        return self

    def filter(self, **kwargs: Any) -> Any:  # noqa: ANN401
        rows = ProviderReservation.objects.filter(**kwargs)
        self.seen.append(
            (
                kwargs["call"].pk,
                kwargs["attempt_number"],
                kwargs["state"],
                rows.exists(),
            )
        )
        return rows


def _record_hold_lookups(patch: pytest.MonkeyPatch) -> _HoldLookups:
    """Record the lookups inside `BudgetPolicy.authorize` only."""
    budget = import_module("apps.integrations.budget")
    real = budget.BudgetPolicy.authorize
    lookups = _HoldLookups()

    def authorize(policy: Any, call: ProviderCall) -> bool:  # noqa: ANN401
        patch.setattr(budget, "ProviderReservation", lookups)
        try:
            return bool(real(policy, call))
        finally:
            patch.setattr(budget, "ProviderReservation", ProviderReservation)

    patch.setattr(budget.BudgetPolicy, "authorize", authorize)
    return lookups


RETRY_HOLD_MISSING: Final = (
    "A nova tentativa da página 1 foi recusada no envio, depois de reservada e "
    "assumida, antes do 1º byte, pelo controle de custos: a reserva de custo dessa "
    "nova tentativa não foi encontrada. A página 1 foi enviada, sem cobrança."
)


@DB
@pytest.mark.parametrize("twin", ["live", "retaken"])
def test_a_retry_whose_own_hold_is_missing_names_that_retry(
    world: World, monkeypatch: pytest.MonkeyPatch, twin: str
) -> None:
    # Given page 1's complete 401, and the retry's own hold (attempt 2) gone
    # after its claim, so its dispatch refuses by the missing reservation.
    protocol = import_module("apps.integrations.call_protocol")
    world.script(Reply(status=401))
    ended: list[PaymentQuery] = []
    found: list[list[tuple[int, str, int]]] = []
    if twin == "live":
        lookups = _record_hold_lookups(monkeypatch)
        _cause_after_claim(
            monkeypatch, protocol, lambda: _misfile_the_retry_hold(world, found)
        )
        raised = _raised(lambda: ended.append(world.consult()))
    else:
        with monkeypatch.context() as patch:
            lookups = _record_hold_lookups(patch)
            _cause_after_claim(
                patch, protocol, lambda: _misfile_the_retry_hold(world, found)
            )
            patch.setattr(payments, "_refused", lambda *_a, **_k: _exit())
            with pytest.raises(SystemExit):
                world.consult()
        stopped = _stored_query(world)
        raised = _raised(lambda: ended.append(_redeliver(world, stopped.pk)))
    # Then the refused retry's own hold is named, never the page's: attempt 2's
    # lookup finds none, where attempt 1's would find an expired hold.
    assert raised == []
    assert _ending(ended[0]) == ("cota_esgotada", "reserva_ausente", "envio", True)
    [call] = world.calls()
    assert found == [[(1, "released", PAGE_MICROBRL), (2, "reserved", PAGE_MICROBRL)]]
    assert lookups.seen[-1] == (call.pk, 2, "reserved", False)
    assert [seen[1:] for seen in lookups.seen[:-1]] == [(1, "reserved", True)] * (
        len(lookups.seen) - 1
    )
    assert (call.state, call.provider_code, call.fence, call.attempts) == (
        CallState.QUOTA,
        "reserva_ausente",
        2,
        1,
    )
    assert len(world.sent()) == 1
    assert _slots(_target(world, call.pk)) == [
        (1, "reserved", PAGE_MICROBRL),
        (52, "released", PAGE_MICROBRL),
    ]
    assert history(world, ended[0]) == RETRY_HOLD_MISSING


MISSING_HOLD: Final = {
    "retry": RETRY_HOLD_MISSING,
    "first-attempt": (
        "A página 1 foi recusada no envio, depois de reservada e assumida, antes do "
        "1º byte, pelo controle de custos: a reserva de custo da página não foi "
        f"encontrada. {NONE_SENT}"
    ),
    "unstaged": (
        "O controle de custos recusou a consulta antes do envio: a reserva de custo "
        f"da página não foi encontrada. {NONE_SENT}"
    ),
}


@pytest.mark.parametrize("case", list(MISSING_HOLD))
def test_the_missing_reservation_sentence_names_only_a_refused_retry(case: str) -> None:
    # Given a missing-reservation refusal at dispatch: a retry's, a first
    # attempt's, or one with no recorded stage.
    query = PaymentQuery(state="cota_esgotada", failure_code="reserva_ausente")
    if case != "unstaged":
        setattr(query, "refused_stage", "envio")  # noqa: B010 - absent on the red tree
        setattr(query, "refused_retry", case == "retry")  # noqa: B010 - same
    panel_module = import_module("apps.integrations.serpro.payments_panel")
    pages = [panel_module.PageFact(1, sent=True, billed="nao", refused=False)]
    detail = query_detail(query, pages if case == "retry" else [])
    # Then only the retry's sentence names that retry's reservation.
    assert detail == MISSING_HOLD[case]


def _another_pays_and_dies(
    world: World, query: PaymentQuery, patch: pytest.MonkeyPatch
) -> None:
    """Another delivery pays for page 1, keeps it and dies before settling it."""
    dead = ownership.Stop(dies=True)
    ownership.stop_at(patch, "_settle_page", owner=dead)
    pool, first = runner("owner", lambda: ownership.run(query))
    try:
        assert dead.entered.wait(timeout=10)
        with pytest.raises(ownership.WorkerDiedError):
            first.result(timeout=25)
    finally:
        pool.shutdown(wait=True)
    lease_runs_out(world, query.pk)


@DB
@pytest.mark.parametrize("decision", ["denial", "live-veto"])
def test_a_page_paid_and_kept_after_the_adoption_read_is_adopted_not_dropped(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
    django_capture_on_commit_callbacks: Any,  # noqa: ANN401 - pytest-django fixture
    decision: str,
) -> None:
    # Given a staff consultation whose delivery found nothing kept to adopt; then
    # another delivery pays for page 1, keeps it and dies, before this delivery's
    # failing decision: its requester's lost access, or its own vetoed reservation.
    query = ownership.staff_query(world, django_capture_on_commit_callbacks, "kept-gap")
    world.script(page([support.item("DAS-ADOPTED-09")]))
    gaps: list[int] = []
    if decision == "denial":
        real_adopt = payments._adopt

        def adopt_then_another_pays(*args: Any) -> Any:  # noqa: ANN401
            found = real_adopt(*args)
            if threading.current_thread() is threading.main_thread() and not gaps:
                gaps.append(1)
                with monkeypatch.context() as patch:
                    _another_pays_and_dies(world, query, patch)
                _demote(world)
            return found

        monkeypatch.setattr(payments, "_adopt", adopt_then_another_pays)
    else:
        real_reserve = import_module("apps.integrations.call_protocol").reserve

        def reserve_vetoed_while_another_pays(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
            if threading.current_thread() is not threading.main_thread() or gaps:
                return real_reserve(*args, **kwargs)
            gaps.append(1)
            _block_without_a_403(world)
            try:
                return real_reserve(*args, **kwargs)
            except AdmissionDeniedError:
                with tenant_context(world.termo.tenant.pk):
                    FirmIntegrationIssue.objects.update(state="resolvida")
                with monkeypatch.context() as patch:
                    _another_pays_and_dies(world, query, patch)
                raise

        monkeypatch.setattr(payments, "reserve", reserve_vetoed_while_another_pays)
    tenant = world.termo.tenant.pk
    ended: list[PaymentQuery] = []
    raised = _raised(lambda: ended.append(payments.run_payment_query(tenant, query.pk)))
    # Then the kept page is adopted, not dropped by the failing decision.
    assert raised == []
    assert gaps == [1]
    assert ended[0].state == "encontrado"
    view = settled(world, query.pk)
    assert view["query"][:4] == ("encontrado", "", 1, 1)  # type: ignore[index]
    assert (view["payments"], view["requests"]) == (1, 1)


# 45-panel: after a refusal's recorded history, the panel states that same recorded
# condition as it is now, read once per panel (AXRM-045 panel split; review :220,
# :261-263). Each witness reads the history-only sentence through `query_detail`
# and compares it with the row staff see, so only the added present-tense part is
# asserted.
TERMO_NOW: Final = "Há agora um termo do escritório em vigor; consulte novamente."
TERMO_UNSETTLED: Final = (
    "O envio de um termo novo foi iniciado, mas não há resultado registrado; o termo "
    "do escritório segue fora de vigor."
)
TERMO_OUT: Final = "O termo do escritório segue fora de vigor; envie um termo novo."
ISSUE_OPEN: Final = "Essa pendência do escritório continua aberta."
ISSUE_CLOSED: Final = (
    "Essa pendência do escritório já foi encerrada; consulte novamente."
)
CLIENT_IN_FORCE: Final = (
    "A procuração do cliente está em vigor agora; consulte novamente."
)
CLIENT_PENDING: Final = "A procuração do cliente foi registrada e aguarda verificação."
CLIENT_NONE: Final = (
    "Não há procuração do cliente em vigor; registre e verifique a procuração."
)
CLIENT_EXPIRED: Final = (
    "A procuração do cliente está vencida; registre e verifique uma nova."
)


def _now(world: World, query: PaymentQuery) -> str:
    """What the panel adds after a refusal's recorded history: its condition now."""
    return _row_parts(world, query)[1]


def _termo(world: World, reply: Reply) -> None:
    """Staff send the firm's termo through its connection; SERPRO answers `reply`."""
    termo = world.termo
    world.script(reply)
    with tenant_context(termo.tenant.pk):
        version = ProviderConnection.objects.get(pk=termo.connection.pk).version
    submit_termo(
        termo.actor,
        termo.tenant.pk,
        TermoSubmission(
            termo.connection.pk,
            termo.document.pk,
            version,
            termo.parties,
            world.gateway.origin,
        ),
    )


def _unanswered() -> Reply:
    """A 503: the termo's outcome is uncertain, so its submission stays `enviado`."""
    return Reply(status=503)


def _termo_call(world: World) -> tuple[str, int, bool]:
    """The newest termo submission's call: its state, its sends, and whether owned.

    Owned: the firm's open uncertain-outcome issue cites that call.
    """
    with tenant_context(world.termo.tenant.pk):
        call = FirmProviderCall.objects.order_by("-authorization__submitted_at")[0]
        owned = any(
            str(call.pk) in issue.evidence_refs
            for issue in FirmIntegrationIssue.objects.filter(
                reason="chamada_provedor_incerta", state__in=ACTIVE_STATES
            )
        )
    return call.state, call.attempts, owned


def _declare(
    world: World,
    *,
    valid_from: date = date(2026, 1, 1),
    valid_to: date | None = None,
    today: date | None = None,
) -> None:
    """Staff declare the client's 00004 for PAGTOWEB; it awaits verification."""
    termo = world.termo
    with tenant_context(termo.tenant.pk):
        head = head_record(termo.client.pk, "pagtoweb")
        declare_authority(
            termo.actor,
            termo.client.pk,
            service="pagtoweb",
            code="00004",
            valid_from=valid_from,
            valid_to=valid_to,
            expected_version=head.version if head else 0,
            today=today,
        )


def _verify(world: World, today: date | None = None) -> None:
    """Staff verify the client's declared 00004 for PAGTOWEB."""
    termo = world.termo
    with tenant_context(termo.tenant.pk):
        head = head_record(termo.client.pk, "pagtoweb")
        assert head is not None
        verify_authority(
            termo.actor,
            termo.client.pk,
            service="pagtoweb",
            expected_version=head.version,
            today=today,
        )


def _client_refused(world: World, monkeypatch: pytest.MonkeyPatch) -> PaymentQuery:
    """The client's 00004 is revoked after the claim; the refusal is settled."""
    query = _stopped_at_settlement(world, monkeypatch, lambda: _revoke(world))
    lease_runs_out(world, query.pk)
    refused = payments.run_payment_query(query.tenant_id, query.pk)
    assert (refused.state, refused.failure_code) == ("sem_procuracao", CLIENT_ABSENT)
    return refused


def _refusal(world: World, state: str, code: str) -> PaymentQuery:
    """A consultation ended by a refusal, as settlement leaves it."""
    termo = world.termo
    with tenant_context(termo.tenant.pk):
        return PaymentQuery.objects.create(
            tenant=termo.tenant,
            client=termo.client,
            link=world.link,
            trigger="agendada",
            request_key=uuid4().hex * 2,
            range_start=support.COMPETENCE,
            range_end=date(2026, 10, 27),
            environment="fake",
            state=state,
            failure_code=code,
            finished_at=timezone.now(),
        )


@DB
def test_a_missing_termo_reads_the_firms_termo_as_it_is_now(world: World) -> None:
    # Given SERPRO refused the firm's termo, so the consultation stopped on the
    # missing termo before any page.
    _termo(world, denied(code=TERMO_020))
    refused = world.consult()
    assert (refused.state, refused.failure_code) == ("falha", "termo_ausente")
    # Then the panel adds the termo as it is now: still out of force.
    assert _now(world, refused) == TERMO_OUT
    # When a renewal is dispatched and SERPRO's 503 leaves its outcome uncertain,
    # then the firm owns that outcome, and the panel states only that the
    # dispatch has no recorded result: no awaited reply, no termo in force.
    _termo(world, _unanswered())
    assert _termo_call(world) == ("incerta", 1, True)
    assert _now(world, refused) == TERMO_UNSETTLED
    # When a renewal is accepted, then the termo is in force now.
    _termo(world, support.termo_reply())
    assert _now(world, refused) == TERMO_NOW


@DB
def test_a_termo_refused_before_its_first_byte_never_reads_as_sent(
    world: World, monkeypatch: pytest.MonkeyPatch, settings: SettingsWrapper
) -> None:
    # Given the consultation stopped on the missing termo, and a renewal that
    # SERPRO's pause refuses at dispatch, after its claim, before its first byte.
    _termo(world, denied(code=TERMO_020))
    refused = world.consult()
    firm_calls = import_module("apps.integrations.firm_calls")
    begin_io = firm_calls.firm_begin_io

    def begin_after_pause(ticket: Any) -> Any:  # noqa: ANN401
        settings.SERPRO_PAUSED = True
        return begin_io(ticket)

    with monkeypatch.context() as patch:
        patch.setattr(firm_calls, "firm_begin_io", begin_after_pause)
        with pytest.raises(AdmissionDeniedError):
            _termo(world, support.termo_reply())
    settings.SERPRO_PAUSED = False
    assert _termo_call(world) == ("pausada", 0, False)
    assert len(world.sent("/Apoiar")) == 1
    # Then nothing reads as sent: the termo is out of force, to be sent anew.
    assert _now(world, refused) == TERMO_OUT


@DB
def test_a_termo_dispatched_through_another_connection_says_nothing_of_this_one(
    world: World,
) -> None:
    # Given the consultation stopped on the missing termo, and a renewal with no
    # recorded result whose call is recorded on another environment's connection.
    _termo(world, denied(code=TERMO_020))
    refused = world.consult()
    _termo(world, _unanswered())
    termo = world.termo
    with tenant_context(termo.tenant.pk):
        other = ProviderConnection.objects.create(
            tenant=termo.tenant, provider="serpro", environment="homologacao"
        )
        moved = FirmProviderCall.objects.filter(state="incerta").update(
            connection=other, environment="homologacao"
        )
    assert moved == 1
    # Then this connection's termo reads only its own records: out of force.
    assert _now(world, refused) == TERMO_OUT


@DB
def test_a_termo_refusal_cleared_by_a_version_move_never_reads_in_force(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given the termo lapses after this client's claim, so dispatch saves the
    # versioned termo refusal, and the worker dies before settling it.
    work = import_module("apps.integrations.serpro.work")
    lapsed = {"now": False}
    real_termo = work.termo_in_force

    def termo_in_force(*args: Any) -> bool:  # noqa: ANN401
        return not lapsed["now"] and real_termo(*args)

    monkeypatch.setattr(work, "termo_in_force", termo_in_force)
    query = _stopped_at_settlement(world, monkeypatch, lambda: lapsed.update(now=True))
    [call] = world.calls()
    assert call.provider_code.startswith(TERMO_PREFIX)
    # When SERPRO refuses the renewal: the version moves, so the saved blocker no
    # longer holds by identity, and no termo is in force.
    lapsed["now"] = False
    _termo(world, denied(code=TERMO_020))
    lease_runs_out(world, query.pk)
    settled = payments.run_payment_query(query.tenant_id, query.pk)
    assert settled.failure_code.removeprefix("encerrado-") == call.provider_code
    # Then the panel reads the termo as it is now, never as back in force.
    assert _now(world, settled) == TERMO_OUT


@DB
def test_a_recorded_issue_reads_open_then_closed_by_its_own_state(world: World) -> None:
    # Given the firm's issue refuses this consultation while it is open.
    _block_without_a_403(world)
    refused = world.consult()
    assert refused.failure_code == first_issue(world)
    assert _now(world, refused) == ISSUE_OPEN
    # When that issue is resolved and a different one opens on the connection,
    # then the refusal reads its own issue: closed.
    issue = refused.failure_code.removeprefix("pendencia-")[:36]
    with tenant_context(world.termo.tenant.pk):
        FirmIntegrationIssue.objects.filter(pk=issue).update(state="resolvida")
    _block_without_a_403(world)
    with tenant_context(world.termo.tenant.pk):
        assert (
            FirmIntegrationIssue.objects.exclude(pk=issue)
            .filter(state__in=ACTIVE_STATES)
            .exists()
        )
    assert _now(world, refused) == ISSUE_CLOSED


@DB
def test_a_cleared_issue_refusal_reads_that_same_issue_as_it_is_now(
    world: World,
) -> None:
    # Given a refusal settled with its issue's cleared code, while that same issue
    # is open now.
    _block_without_a_403(world)
    refused = _refusal(world, "falha", f"encerrado-{first_issue(world)}")
    # Then the cleared code proves nothing about now: that issue reads as open.
    assert _now(world, refused) == ISSUE_OPEN


@DB
@pytest.mark.parametrize(
    "code",
    [
        "autorizacao_procurador_ausente",
        ADMISSION_REFUSED,
        "bloqueio-AcessoNegado-ICGERENCIADOR-020",
        "encerrado-autorizacao_procurador_ausente",
    ],
)
def test_a_firm_refusal_with_no_blocker_identity_claims_nothing_now(
    world: World, code: str
) -> None:
    # Given a refusal recorded with no identity for its blocker, while a firm
    # issue is open on the connection.
    _block_without_a_403(world)
    refused = _refusal(world, "falha", code)
    # Then nothing is inferred about the present: no open or closed blocker.
    assert _now(world, refused) == ""


@DB
def test_a_client_refusal_reads_the_clients_authority_as_it_is_now(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given the client's refusal settled while its 00004 is revoked.
    refused = _client_refused(world, monkeypatch)
    assert _now(world, refused) == CLIENT_NONE
    # When staff declare a new 00004, then it awaits verification.
    _declare(world)
    assert _now(world, refused) == CLIENT_PENDING
    # When it is verified, then it is in force now.
    _verify(world)
    assert _now(world, refused) == CLIENT_IN_FORCE


@DB
@pytest.mark.parametrize("kind", ["starts-later", "expired"])
def test_a_client_refusal_words_a_verified_authority_not_in_force_by_its_dates(
    world: World, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    # Given the client's refusal settled, then a verified 00004 that is not in
    # force today: it starts tomorrow, or it ended yesterday.
    refused = _client_refused(world, monkeypatch)
    today = timezone.localdate()
    if kind == "starts-later":
        _declare(world, valid_from=today + timedelta(days=1))
        _verify(world)
        expected = (
            "A procuração do cliente já foi verificada e vale a partir de "
            f"{today + timedelta(days=1):%d/%m/%Y}; consulte a partir dessa data."
        )
    else:
        earlier = today - timedelta(days=10)
        _declare(world, valid_to=today - timedelta(days=1), today=earlier)
        _verify(world, today=earlier)
        expected = CLIENT_EXPIRED
    # Then the panel words it from that decision, never "registre" for a new start.
    assert _now(world, refused) == expected


@DB
def test_the_panel_reads_the_present_once_however_many_refusals_it_lists(
    world: World,
) -> None:
    # Given one consultation refused for each kind of present reading: the
    # client's authority, the firm's termo and a firm issue.
    _block_without_a_403(world)
    issue = first_issue(world)
    rows = [
        _refusal(world, "sem_procuracao", CLIENT_ABSENT),
        _refusal(world, "falha", "termo_ausente"),
        _refusal(world, "falha", issue),
    ]
    with CaptureQueriesContext(connection) as few:
        history(world, rows[0])
    # When the panel lists two more refusals of the same kinds.
    _refusal(world, "sem_procuracao", CLIENT_ABSENT)
    _refusal(world, "falha", "termo_ausente")
    with CaptureQueriesContext(connection) as more:
        history(world, rows[0])
    # Then it reads the present with the same queries, not once per row.
    assert len(more) == len(few)


# 45-core-b: a SERPRO 403 is owned once, in the transaction that records its result
# (review :139-140; ledger option A). The post-call hook, a redelivery and every
# later settlement only read its cause, so a worker stopped right after finalizing
# has already owned it, and nothing written afterwards undoes a staff repair.
OWNED_403: Final = [
    pytest.param(TERMO_020, id="firm-termo"),
    pytest.param(C22, id="client-procuracao"),
]
REPAIRED: Final[tuple[str, str, list[list[str]]]] = ("ativa", "", [])


def _owners(world: World) -> tuple[str, str, list[list[str]]]:
    """The client's PAGTOWEB head (status, citing call) and open firm-issue refs."""
    with tenant_context(world.termo.tenant.pk):
        head = head_record(world.termo.client.pk, "pagtoweb")
        assert head is not None
        refs = FirmIntegrationIssue.objects.filter(
            reason="autorizacao_procurador_ausente", state__in=ACTIVE_STATES
        ).values_list("evidence_refs", flat=True)
        return str(head.status), head.source_call_ref, list(refs)


def _owned_by(code: str, call: ProviderCall) -> tuple[str, str, list[list[str]]]:
    """What owning this 403 leaves: the firm issue citing it, or the client absent."""
    if code == TERMO_020:
        return "ativa", "", [[str(call.pk)]]
    return "ausente_detectada", str(call.pk), []


def _repair(world: World, code: str) -> None:
    """Staff repair what the 403 named, as it reads now.

    A newer accepted termo; or, once the client's 00004 reads absent, 00004
    declared and verified again (one still in force needs no repair).
    """
    if code == TERMO_020:
        _termo(world, support.termo_reply())
    elif _owners(world)[0] == "ausente_detectada":
        _declare(world)
        _verify(world)


def _das(world: World) -> FederalPayment:
    """One DAS payment found by a successful consultation."""
    world.script(page([support.item("DAS000000000045")]))
    world.consult()
    with tenant_context(world.termo.tenant.pk):
        return FederalPayment.objects.get()


@DB
@pytest.mark.parametrize("code", OWNED_403)
def test_a_receipt_403_is_owned_by_the_transaction_that_finalizes_it(
    world: World, monkeypatch: pytest.MonkeyPatch, code: str
) -> None:
    # Given a DAS receipt SERPRO refuses with this code, whose worker stops right
    # after the refusal is finalized.
    das = _das(world)
    protocol = import_module("apps.integrations.call_protocol")
    finalize = protocol.finalize

    def stop(*args: Any) -> None:  # noqa: ANN401
        finalize(*args)
        raise SystemExit

    world.script(denied(code=code))
    with monkeypatch.context() as patch:
        patch.setattr(protocol, "finalize", stop)
        with pytest.raises(SystemExit):
            payments.emit_payment_receipt(
                world.termo.tenant.pk, das.pk, world.termo.actor.pk
            )
    with tenant_context(world.termo.tenant.pk):
        call = ProviderCall.objects.get(operation="SP-COMP")
    assert (call.state, call.billed, call.provider_code) == ("negada", "sim", code)
    # Then the 403 was owned with that finalization ...
    assert _owners(world) == _owned_by(code, call)
    # ... so the next consultation is refused before any byte.
    sent = len(world.sent())
    world.script(page([]))
    world.consult(nonce="consulta-2")
    assert len(world.sent()) == sent


@DB
@pytest.mark.parametrize("code", OWNED_403)
def test_a_repair_before_the_post_call_hook_stays_repaired(
    world: World, monkeypatch: pytest.MonkeyPatch, code: str
) -> None:
    # Given a DAS receipt SERPRO refuses with this code, and staff repair what it
    # named right after the refusal is finalized, before the worker returns.
    das = _das(world)
    tenant, actor = world.termo.tenant.pk, world.termo.actor
    protocol = import_module("apps.integrations.call_protocol")
    finalize = protocol.finalize

    def repaired_after(*args: Any) -> bool:  # noqa: ANN401
        finalized = bool(finalize(*args))
        _repair(world, code)
        return finalized

    world.script(denied(code=code))
    with monkeypatch.context() as patch:
        patch.setattr(protocol, "finalize", repaired_after)
        call = payments.emit_payment_receipt(tenant, das.pk, actor.pk)
    assert call is not None
    assert (call.state, call.provider_code) == ("negada", code)
    # Then nothing owns it again: the repair holds, and still holds once the same
    # receipt is redelivered.
    assert _owners(world) == REPAIRED
    assert payments.emit_payment_receipt(tenant, das.pk, actor.pk) == call
    assert _owners(world) == REPAIRED
    assert len(world.sent("/Emitir")) == 1


@DB
@pytest.mark.parametrize("code", OWNED_403)
def test_a_page_403_settled_after_its_owner_repaired_it_reopens_nothing(
    world: World, monkeypatch: pytest.MonkeyPatch, code: str
) -> None:
    # Given a consultation whose page SERPRO refuses with this code, and staff
    # repair what it named after the page call is finalized, before the
    # consultation settles it.
    real = import_module("apps.integrations.call_protocol").perform

    def repaired_after(*args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        result = real(*args, **kwargs)
        _repair(world, code)
        return result

    world.script(denied(code=code))
    with monkeypatch.context() as patch:
        patch.setattr(payments, "perform", repaired_after)
        query = world.consult()
    # Then the consultation ends by the 403's own cause, and settling it owns
    # nothing again: the repair holds.
    ending = "sem_procuracao" if code == C22 else "falha"
    assert (query.state, query.failure_code) == (ending, code)
    assert _owners(world) == REPAIRED


@pytest.mark.django_db
def test_the_hold_keeps_its_first_cause_and_each_cause_raises_one_alert(
    sentry_events: list[tuple[str, dict[str, Any]]],
    django_capture_on_commit_callbacks: Any,  # noqa: ANN401
) -> None:
    alerts = alerts_api()
    service = "AcessoNegado-ICGERENCIADOR-021"
    # Before any platform denial there is no hold to show.
    out = StringIO()
    call_command("serpro_platform_hold", stdout=out)
    assert out.getvalue().splitlines() == ["serpro_hold=none"]
    with django_capture_on_commit_callbacks(execute=True):
        alerts.hold_serpro(
            "credencial_plataforma", PLATFORM_016, dispatched_at=timezone.now()
        )
        alerts.hold_serpro(
            "servico_nao_elegivel", service, dispatched_at=timezone.now()
        )
        alerts.hold_serpro(
            "credencial_plataforma",
            "AcessoNegado-ICGERENCIADOR-045",
            dispatched_at=timezone.now(),
        )
    # One error-level event per new alert, each with its fixed fingerprint.
    assert [(m, kw["level"], kw["fingerprint"]) for m, kw in sentry_events] == [
        (f"operator_alert:serpro_{c}", "error", ["operator-alert", f"serpro_{c}"])
        for c in ("credencial_plataforma", "servico_nao_elegivel")
    ]
    hold = platform_rows("SerproPlatformHold")
    assert [(row["cause"], row["provider_code"]) for row in hold] == [
        ("credencial_plataforma", PLATFORM_016)
    ]
    assert active_alerts() == [
        ("serpro_credencial_plataforma", PLATFORM_016),
        ("serpro_servico_nao_elegivel", service),
    ]
    # Another platform alert keeps its own row, and lifting the hold leaves it.
    other = alerts.raise_operator_alert("provedor_indisponivel")
    assert alerts.active_alerts()[-1] == (other, alerts.DEFAULT_ALERT_LABEL)
    assert alerts.clear_serpro_hold() == 2
    assert (active_alerts(), alerts.serpro_held()) == (
        [("provedor_indisponivel", "")],
        False,
    )
    out = StringIO()
    call_command("serpro_platform_hold", stdout=out)
    assert out.getvalue().splitlines() == [
        "serpro_hold=none",
        f"alert=provedor_indisponivel code= since={other.raised_at.isoformat()}",
    ]
    # And a lifted hold is set again by the next platform denial.
    alerts.hold_serpro("servico_nao_elegivel", service, dispatched_at=timezone.now())
    assert alerts.serpro_held()
    # An alert row carries codes only, never provider text.
    with pytest.raises(IntegrityError), transaction.atomic():
        alerts.OperatorAlert.objects.create(code="serpro_x", detail_code="texto livre")


@pytest.mark.django_db
def test_an_alert_reaches_sentry_through_production_scrubbing_once(
    django_capture_on_commit_callbacks: Any,  # noqa: ANN401
) -> None:
    # Given the production before_send hook and a capturing transport.
    alerts = alerts_api()
    code = "serpro_credencial_plataforma"

    def emit() -> None:
        with django_capture_on_commit_callbacks(execute=True):
            alerts.raise_operator_alert(code, PLATFORM_016)
            alerts.raise_operator_alert(code, PLATFORM_016)

    # When the same alert is raised twice.
    events = captured_events(emit)
    # Then one error-level event arrives, with its fixed fingerprint and codes only.
    assert [
        (event["message"], event["level"], event["fingerprint"], event["tags"])
        for event in events
    ] == [
        (
            f"operator_alert:{code}",
            "error",
            ["operator-alert", code],
            {"alert_code": code, "provider_code": PLATFORM_016},
        )
    ]


@DB
def test_the_listing_command_names_each_demoted_authority_and_writes_nothing(
    world: World,
) -> None:
    assert "serpro_denied_authorities" in get_commands()
    # Given a client 403 that demoted the client's PAGTOWEB authority.
    world.script(denied(code="Erro-ICGERENCIADOR-032"))
    world.consult()
    [call] = world.calls()

    def counts() -> tuple[int, ...]:
        with tenant_context(world.termo.tenant.pk):
            return tuple(
                model.objects.count()
                for model in (ProviderCall, IntegrationIssue, FirmIntegrationIssue)
            )

    before = counts()
    out = StringIO()
    call_command("serpro_denied_authorities", stdout=out)
    # Then it lists that revision with the stored code, and changes nothing.
    line = (
        f"tenant={world.termo.tenant.pk} client={world.termo.client.pk} "
        f"service=pagtoweb call={call.pk} code=Erro-ICGERENCIADOR-032 "
        "cause=procuracao_cliente current="
    )
    assert out.getvalue().splitlines() == [f"{line}sim", "authorities_listed=1"]
    assert counts() == before
    # When staff declare and verify it again, the demotion is history only.
    support.declare_and_verify(world.termo)
    out = StringIO()
    call_command("serpro_denied_authorities", stdout=out)
    assert out.getvalue().splitlines() == [f"{line}nao", "authorities_listed=1"]
