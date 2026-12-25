"""Texts of the client page that said more, or another day, than is recorded (AXRM-076).

The authority section printed the UTC day of a stored moment: from 21:00 to midnight
in Brasília, the next day. The payment history called a page sent from a start alone,
from an attempt proven never to have left, and from one without a recorded answer.
"""

import re
import socket
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Final, NoReturn
from uuid import UUID, uuid4

import pytest
from django.test import override_settings
from django.utils import timezone

from apps.core.tenancy import tenant_context
from apps.integrations import call_dispatch, call_protocol, provider_replay
from apps.integrations.budget_models import ProviderReservation
from apps.integrations.call_contracts import CallResult
from apps.integrations.call_dispatch import Adapter, Dispatch, transmit
from apps.integrations.call_models import ProviderCall, ProviderCallAttempt
from apps.integrations.models import (
    AuthorityRecord,
    ClientProviderLink,
    ProviderConnection,
)
from apps.integrations.serpro.models import PaymentQuery
from apps.integrations.serpro.payments import page_numbers, run_payment_query
from tests.fakes.provider import Reply
from tests.integrations.pagtoweb_support import WINDOW, World, page, world
from tests.integrations.test_authority_workspace import firm
from tests.integrations.test_pagtoweb_ownership import history_of, lease_runs_out
from tests.ui.factories import Firm

__all__ = ["firm", "world"]

pytestmark = pytest.mark.django_db(transaction=True)

# 23:30 on 15/09/2026 in Brasília, already the 16th in UTC; and noon of the 15th.
EVENING: Final = datetime(2026, 9, 16, 2, 30, tzinfo=UTC)
NOON: Final = datetime(2026, 9, 15, 15, 0, tzinfo=UTC)


def _authority(firm: Firm, at: datetime, **fields: object) -> None:
    """Store the client's first PAGTOWEB revision, recorded `at` that moment."""
    with tenant_context(firm.tenant.pk):
        AuthorityRecord.objects.create(
            tenant=firm.tenant,
            client=firm.clients[0],
            kind="procuracao_ecac",
            service="pagtoweb",
            code="00004",
            valid_from=date(2026, 1, 1),
            valid_to=date(2099, 12, 31),
            created_at=at,
            **fields,
        )


def _verified(firm: Firm, at: datetime) -> None:
    _authority(firm, at, status="ativa", declared_by=firm.owner, verified_by=firm.owner)


def _revoked(firm: Firm, at: datetime) -> None:
    _authority(firm, at, status="revogada", declared_by=firm.owner)


def _refused(firm: Firm, at: datetime) -> None:
    _authority(firm, at, status="ausente_detectada", source_call_ref="synthetic-call")


def _certificate(firm: Firm, at: datetime) -> None:
    firm.tenant.features = [*firm.tenant.features, "document_capture"]
    firm.tenant.save(update_fields=["features"])
    with tenant_context(firm.tenant.pk):
        connection = ProviderConnection.objects.create(
            tenant=firm.tenant, provider="focus", environment="fake", status="ativa"
        )
        ClientProviderLink.objects.create(
            tenant=firm.tenant,
            client=firm.clients[0],
            connection=connection,
            provider_company_ref="client-page-texts",
            status="ativa",
            credential_state="ativa",
            certificate_valid_to=date(2099, 12, 31),
            certificate_synced_at=at,
        )


def _authority_section(firm: Firm) -> str:
    """The section of the real client page, as the firm's owner reads it."""
    response = firm.as_owner().get(f"/clientes/{firm.clients[0].pk}/")
    assert response.status_code == 200
    html = response.content.decode()
    return html.split("data-authority-panel", 1)[1].split("</section>", 1)[0]


@pytest.mark.parametrize(
    ("store", "words"),
    [
        pytest.param(_verified, "Verificada por Ana em", id="verified"),
        pytest.param(_revoked, "Revogação registrada por Ana em", id="revoked"),
        pytest.param(_refused, "O provedor recusou a consulta em", id="refused"),
        pytest.param(_certificate, "Informado pelo provedor em", id="certificate"),
    ],
)
def test_the_authority_card_shows_the_local_day(
    firm: Firm, store: Callable[[Firm, datetime], None], words: str
) -> None:
    store(firm, EVENING)
    section = _authority_section(firm)
    assert re.findall(rf"{words} [\d/]+", section) == [f"{words} 15/09/2026"]


def test_noon_and_plain_dates_stay_as_they_are(firm: Firm) -> None:
    _verified(firm, NOON)
    section = _authority_section(firm)
    assert "Verificada por Ana em 15/09/2026" in section
    assert "Vigente de 01/01/2026 a 31/12/2099." in section


End = Callable[[Dispatch, Adapter], CallResult]
Arrange = Callable[[World], UUID]


def _dies(*_args: object) -> NoReturn:
    raise SystemExit


def _lease_ends(dispatch: Dispatch, at: datetime) -> None:
    with tenant_context(dispatch.claim.tenant_id):
        ProviderCall.objects.filter(pk=dispatch.claim.call_id).update(lease_until=at)


def _late_send(dispatch: Dispatch, adapter: Adapter) -> CallResult:
    """The lease is over before the send."""
    _lease_ends(dispatch, timezone.now() - timedelta(seconds=1))
    return transmit(dispatch, adapter)


@dataclass(frozen=True, slots=True)
class _Hooked:
    adapter: Adapter
    before_wire: Callable[[], None]

    def send(self, dispatch: Dispatch) -> CallResult:
        self.before_wire()
        return self.adapter.send(dispatch)


def _late_byte(dispatch: Dispatch, adapter: Adapter) -> CallResult:
    """The lease holds at the check before the send and is over at the first byte."""
    now = timezone.now()
    clock = [now - timedelta(seconds=2)]
    _lease_ends(dispatch, now - timedelta(seconds=1))
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(timezone, "now", lambda: clock[-1])
        try:
            return transmit(dispatch, _Hooked(adapter, lambda: clock.append(now)))
        finally:
            assert clock[-1] == now, "the check before the send already refused"


def _replay() -> None:
    with override_settings(PROVIDERS_PAUSED=True):
        provider_replay.reconcile(uuid4())


def _replayed(dispatch: Dispatch, adapter: Adapter) -> CallResult:
    """A replay sees the start alone and moves the epoch, so the send is refused."""
    _replay()
    return transmit(dispatch, adapter)


def _consult(world: World, end: End, attempt: int = 1) -> UUID:
    """Consult page 1: `attempt` ends as `end` says, after a complete 401 if second."""

    def send(dispatch: Dispatch, adapter: Adapter) -> CallResult:
        act = end if dispatch.receipt.attempt_number == attempt else transmit
        return act(dispatch, adapter)

    if attempt > 1:
        world.script(Reply(status=401))
    with pytest.MonkeyPatch.context() as patch, suppress(SystemExit):
        patch.setattr(call_protocol, "transmit", send)
        world.consult()
    with tenant_context(world.termo.tenant.pk):
        return PaymentQuery.objects.get().pk


def _started(end: End, *, attempt: int = 1, replayed: bool = False) -> Arrange:
    """Only the attempt's start is recorded, or also what a replay makes of it."""

    def arrange(world: World) -> UUID:
        query_id = _consult(world, end, attempt)
        if replayed:
            _replay()
        return query_id

    return arrange


def _unsent(end: End, *, attempt: int = 1, dies: bool = False) -> Arrange:
    """The attempt writes its proof, a replay stores it, the page is redelivered."""

    def arrange(world: World) -> UUID:
        with pytest.MonkeyPatch.context() as patch:
            if dies:
                patch.setattr(call_dispatch, "release_unsent", _dies)
            query_id = _consult(world, end, attempt)
        with tenant_context(world.termo.tenant.pk):
            slots = ProviderReservation.objects.order_by("-attempt_number")
            assert slots[0].state == ("reserved" if dies else "released")
        _replay()
        lease_runs_out(world, query_id)
        run_payment_query(world.termo.tenant.pk, query_id)
        return query_id

    return arrange


def _billed(world: World) -> UUID:
    world.script(page([]))
    return _consult(world, transmit)


def _row(call: ProviderCall, **fields: object) -> None:
    ProviderCallAttempt.objects.create(
        tenant_id=call.tenant_id,
        client_id=call.client_id,
        call=call,
        fence=1,
        **fields,
    )


# What `rewind_unopened` leaves on the row and on the call. On this base only the paid
# report can have it, never a payment page, so these rows are stored by hand.
VETO: Final[dict[str, object]] = {
    "provider_code": "wire_veto",
    "billed": "nao",
    "settled_microbrl": 0,
}


def _stored(
    world: World, state: str, pages: list[dict[str, object]], code: str = ""
) -> UUID:
    """Store by hand a consultation and what its history reads of each page call."""
    termo = world.termo
    with tenant_context(termo.tenant.pk):
        query = PaymentQuery.objects.create(
            tenant=termo.tenant,
            client=termo.client,
            link=world.link,
            request_key=uuid4().hex * 2,
            range_start=WINDOW.start,
            range_end=WINDOW.end,
            environment="fake",
            state=state,
            failure_code=code,
        )
        for key, fields in zip(page_numbers(query), pages, strict=False):
            ProviderCall.objects.create(
                tenant=termo.tenant,
                client=termo.client,
                link=world.link,
                operation="SP-PAG",
                request_key=key,
                fence=1,
                x_request_tag=uuid4(),
                **fields,
            )
    return query.pk


def _refused_permit(world: World) -> UUID:
    page_1: dict[str, object] = {"state": "aguardar_nova_tentativa", **VETO}
    query_id = _stored(world, "falha", [page_1], "wire_veto")
    [call] = world.calls()
    with tenant_context(world.termo.tenant.pk):
        _row(call, attempt_id=call.x_request_tag, outcome="falhou", **VETO)
    return query_id


def _refused_permit_then_started(world: World) -> UUID:
    query_id = _consult(world, _dies)
    [call] = world.calls()
    with tenant_context(world.termo.tenant.pk):
        _row(call, attempt_id=uuid4(), outcome="falhou", **VETO)
        # The later start clears neither the code nor the charge.
        ProviderCall.objects.filter(pk=call.pk).update(fence=2, **VETO)
    return query_id


def _started_after_a_billed_page(world: World) -> UUID:
    paid: dict[str, object] = {
        "http_status": 200,
        "provider_code": "serpro_http_200",
        "billed": "sim",
    }
    now = timezone.now()
    started = {"state": "despacho_iniciado", "dispatch_started_at": now}
    first: dict[str, object] = {"state": "sucesso", "dispatch_started_at": now, **paid}
    query_id = _stored(world, "em_andamento", [first, started, started])
    [call] = [call for call in world.calls() if call.state == "sucesso"]
    with tenant_context(world.termo.tenant.pk):
        _row(call, attempt_id=call.x_request_tag, outcome="sucesso", **paid)
    return query_id


def _history(world: World, arrange: Arrange, codes: list[str], requests: int) -> str:
    """The payment history's sentence, once the stored state is the intended one."""
    query_id = arrange(world)
    with tenant_context(world.termo.tenant.pk):
        rows = ProviderCallAttempt.objects.values_list("provider_code", flat=True)
        assert sorted(rows) == codes
    assert len(world.sent()) == requests
    return history_of(world, query_id)


NEVER: Final = "dispatch_never_sent"
START: Final = "journal_start_only"


@pytest.mark.parametrize(
    ("arrange", "codes"),
    [
        pytest.param(_unsent(_late_send), [NEVER], id="live-lease"),
        pytest.param(_unsent(_late_byte), [NEVER], id="live-first-byte"),
        pytest.param(_unsent(_late_send, dies=True), [NEVER], id="crash-lease"),
        pytest.param(_unsent(_late_byte, dies=True), [NEVER], id="crash-first-byte"),
        pytest.param(_unsent(_replayed), [NEVER, START], id="replayed-before-proof"),
        pytest.param(_refused_permit, ["wire_veto"], id="refused-permit"),
    ],
)
def test_a_page_proven_unsent_is_not_called_sent(
    world: World, arrange: Arrange, codes: list[str]
) -> None:
    history = _history(world, arrange, codes, requests=0)
    assert history.endswith("Nenhuma página foi enviada."), history


NOT_KNOWN: Final = "Não se sabe se a página 1 foi enviada nem se foi cobrada."


@pytest.mark.parametrize(
    ("arrange", "codes", "sentence"),
    [
        pytest.param(_started(_late_send), [], NOT_KNOWN, id="started-not-replayed"),
        pytest.param(
            _started(_dies, replayed=True),
            [START],
            NOT_KNOWN,
            id="start-only-replayed",
        ),
        pytest.param(
            _refused_permit_then_started,
            ["wire_veto"],
            NOT_KNOWN,
            id="unsent-then-started",
        ),
        pytest.param(
            _started_after_a_billed_page,
            ["serpro_http_200"],
            "A página 1 foi enviada e cobrada. Não se sabe se as páginas 2 e 3 foram "
            "enviadas nem se foram cobradas.",
            id="started-after-a-billed-page",
        ),
    ],
)
def test_a_page_with_only_a_start_is_not_called_sent(
    world: World, arrange: Arrange, codes: list[str], sentence: str
) -> None:
    history = _history(world, arrange, codes, requests=0)
    assert history.endswith(sentence), history


@pytest.mark.parametrize(
    ("arrange", "codes", "sentence"),
    [
        pytest.param(
            _started(_dies, attempt=2),
            ["serpro_401"],
            "A página 1 foi enviada: a cobrança não é conhecida para a página 1.",
            id="401-then-started",
        ),
        pytest.param(
            _unsent(_late_send, attempt=2),
            [NEVER, "serpro_401"],
            "A página 1 foi enviada, sem cobrança.",
            id="401-then-unsent",
        ),
        pytest.param(
            _billed,
            ["serpro_http_200"],
            "A página 1 foi enviada e cobrada.",
            id="billed",
        ),
    ],
)
def test_a_page_that_did_leave_is_still_called_sent(
    world: World, arrange: Arrange, codes: list[str], sentence: str
) -> None:
    history = _history(world, arrange, codes, requests=1)
    assert history.endswith(sentence), history


def _connection_refused(world: World) -> UUID:
    """The provider's port is bound and never listens, until the consultation ended."""
    with socket.socket() as bound:
        bound.bind(("127.0.0.1", 0))
        origin = f"http://127.0.0.1:{bound.getsockname()[1]}"
        with override_settings(SERPRO_FAKE_ORIGIN=origin):
            return world.consult().pk


def _connection_reset(world: World) -> UUID:
    """The provider takes the whole request and cuts the connection unanswered."""
    world.script(Reply(reset=True))
    return world.consult().pk


@pytest.mark.parametrize(
    ("arrange", "requests"),
    [
        pytest.param(_connection_refused, 0, id="refused"),
        pytest.param(_connection_reset, 1, id="reset"),
    ],
)
def test_a_page_without_an_answer_is_not_called_sent(
    world: World, arrange: Arrange, requests: int
) -> None:
    history = _history(world, arrange, ["conexao_interrompida"], requests)
    assert "O resultado é incerto (registro conexao_interrompida)." in history
    assert history.endswith(NOT_KNOWN), history
