"""Ciencia-only wire results and attributable, private NF-e state read-backs."""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from datetime import date, datetime
from http import HTTPStatus
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

from apps.integrations.call_contracts import CallResult
from apps.integrations.call_models import CallState
from apps.integrations.focus.adapter import classify
from apps.integrations.focus.capture_wire import CaptureAdapter
from apps.integrations.transport_types import TransportFailure, decode_json

if TYPE_CHECKING:
    from apps.integrations.call_dispatch import Dispatch
    from apps.integrations.focus.capture_lock import TokenGuard
    from apps.integrations.transport import ProviderTransport
    from apps.integrations.transport_types import ProviderRequest, ProviderResponse


@dataclass(frozen=True, slots=True)
class Readback:
    """Provider state identifies the same recipient, key, and Ciencia event."""

    authorized_on: date | None


def readback(body: bytes, *, chave: str, recipient: str) -> Readback:
    """Require attributable Ciencia; never substitute issue date for authorization."""
    data = decode_json(body)
    if (
        not isinstance(data, dict)
        or data.get("chave_nfe") != chave
        or data.get("cnpj_destinatario") != recipient
        or data.get("manifestacao_destinatario") != "ciencia"
    ):
        message = "ciencia_nao_confirmada"
        raise ValueError(message)
    protocol = data.get("protocolo_nota_fiscal")
    authorized_on = None
    if (
        isinstance(protocol, dict)
        and protocol.get("chave_nfe") == chave
        and str(protocol.get("status")) in {"100", "150"}
        and isinstance(protocol.get("data_recebimento"), str)
    ):
        received = protocol["data_recebimento"]
        if isinstance(received, str):
            try:
                instant = datetime.fromisoformat(received)
            except ValueError:
                instant = None
            if instant is not None and instant.tzinfo is not None:
                authorized_on = instant.astimezone(ZoneInfo("America/Sao_Paulo")).date()
    return Readback(authorized_on)


def _registration_result(
    response: ProviderResponse | TransportFailure,
) -> CallResult:
    """Settle only a complete synchronous event response with consistent fields."""
    if isinstance(response, TransportFailure):
        return replace(response.result(), state=CallState.UNCERTAIN)
    result = classify("POST", "registration", response)
    if response.status != HTTPStatus.OK:
        return replace(
            result, state=CallState.UNCERTAIN, provider_code="evento_sem_confirmacao"
        )
    try:
        data = decode_json(response.body)
    except (ValueError, RecursionError):
        return replace(
            result, state=CallState.UNCERTAIN, provider_code="resposta_invalida"
        )
    state, code = CallState.UNCERTAIN, "evento_sem_confirmacao"
    if isinstance(data, dict) and data.get("tipo") == "ciencia":
        status = data.get("status_sefaz")
        protocol = data.get("protocolo")
        if isinstance(status, str):
            if (
                data.get("status") == "evento_registrado"
                and status in {"135", "136"}
                and isinstance(protocol, str)
                and re.fullmatch(r"[0-9]{15}|[0-9]{17}", protocol) is not None
                and set(protocol) != {"0"}
            ):
                return result
            if data.get("status") == "erro":
                if status == "573":
                    # The same SEFAZ event identity may already exist; exact GET
                    # must establish its state rather than settling this POST.
                    code = "evento_duplicado"
                # MOC recipient-event refusals; batch processing (128) is not one.
                elif (
                    status in {"496", "594", "596", "650", "655", "658"}
                    and protocol is None
                ):
                    state, code = CallState.FAILED, "evento_recusado"
    return replace(result, state=state, provider_code=code)


class CienciaAdapter(CaptureAdapter):
    """Reuse company authentication and protected JSON storage after quota admission."""

    def __init__(
        self,
        transport: ProviderTransport,
        request: ProviderRequest,
        *,
        token: str,
        guard: TokenGuard,
        recipient: str,
    ) -> None:
        """Keep the approved recipient beside the exact company-token request."""
        super().__init__(transport, request, token=token, guard=guard)
        self.recipient = recipient

    def _wire_result(
        self, dispatch: Dispatch, response: ProviderResponse | TransportFailure
    ) -> CallResult:
        if dispatch.receipt.operation == "FC-CIE":
            return _registration_result(response)
        return super()._wire_result(dispatch, response)

    def _unsent(self, dispatch: Dispatch) -> CallResult | None:
        # The worker acquires the shared quota before any irreversible barrier.
        # CaptureAdapter's in-send acquisition would burn a permanent write slot
        # when full, and acquiring it twice would meter one send twice.
        self.guard.require_owned()
        if not self.matches(dispatch.receipt.request_digest):
            return CallResult(CallState.FAILED, None, "pedido_divergente", "nao")
        if self._token is None:
            return CallResult(CallState.FAILED, None, "credencial_ausente", "nao")
        return None

    def send(self, dispatch: Dispatch) -> CallResult:
        """Validate an exact-key read separately from the POST's closed result."""
        result = super().send(dispatch)
        if (
            result.state == CallState.SUCCESS
            and self.response is not None
            and dispatch.receipt.operation == "FC-CIE-R"
        ):
            try:
                readback(
                    self.response.body,
                    chave=self.request.subject,
                    recipient=self.recipient,
                )
            except ValueError:
                result = replace(
                    result,
                    state=CallState.FAILED,
                    provider_code="ciencia_nao_confirmada",
                )
        return result
