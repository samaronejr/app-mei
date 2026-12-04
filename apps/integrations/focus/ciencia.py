"""Run only exact approved Ciencia writes; ambiguity is reconciled by GET only."""

from __future__ import annotations

from typing import TYPE_CHECKING, cast

from django.core.files.storage import default_storage

from apps.clients.models import ClientCompany
from apps.core.tasks import assert_no_transaction
from apps.core.tenancy import tenant_context
from apps.integrations import call_protocol
from apps.integrations.call_contracts import (
    AdmissionDeniedError,
    CallRequest,
    StaleClaimError,
)
from apps.integrations.call_models import CallState, ProviderCall
from apps.integrations.ciencia_models import CienciaRecord
from apps.integrations.focus.adapter import request_digest
from apps.integrations.focus.capture_lock import SharedTokenRateLimiter, token_guard
from apps.integrations.focus.capture_wire import company_token, digest, response_key
from apps.integrations.focus.ciencia_binding import registration_request
from apps.integrations.focus.ciencia_policy import decision_lock
from apps.integrations.focus.ciencia_wire import CienciaAdapter, readback
from apps.integrations.focus.ciencia_work import keep_confirmation, keep_registered
from apps.integrations.focus.company import _environment, _transport
from apps.integrations.transport_types import ProviderRequest
from apps.obligations.fiscal_dates import conclusive_deadline

if TYPE_CHECKING:
    from uuid import UUID

    from apps.integrations.focus.capture_lock import TokenGuard
    from apps.obligations.models import FiscalRevision

__all__ = [
    "conclusive_deadline",
    "process_batch",
    "process_registration",
    "reconcile_ciencia",
]


def _load(tenant_id: UUID, call_id: UUID) -> ProviderCall:
    with tenant_context(tenant_id):
        return (
            ProviderCall.objects.select_related(
                "link__connection", "client", "fiscal_revision__document"
            )
            .filter(operation="FC-CIE")
            .get(pk=call_id)
        )


def _confirmed(call: ProviderCall) -> bool:
    with tenant_context(call.tenant_id):
        return CienciaRecord.objects.filter(
            call=call, verified_at__isnull=False
        ).exists()


def _read_call(call: ProviderCall, request: ProviderRequest) -> ProviderCall:
    """Reuse a confirmed read; unsuccessful GETs never permit a POST retry."""
    with tenant_context(call.tenant_id):
        ClientCompany.objects.select_for_update(no_key=True).get(pk=call.client_id)
        record = (
            CienciaRecord.objects.select_for_update(of=("self",))
            .select_related("read_call")
            .get(call=call)
        )
        latest = record.read_call
        if latest is not None and latest.state not in {
            CallState.FAILED,
            CallState.DENIED,
            CallState.UNCERTAIN,
            CallState.CANCELLED,
        }:
            return latest
        ordinal = record.read_sequence + 1
        read = ProviderCall.objects.create(
            tenant_id=call.tenant_id,
            client_id=call.client_id,
            link=call.link,
            proposal_id=call.proposal_id,
            fiscal_revision_id=call.fiscal_revision_id,
            operation="FC-CIE-R",
            operation_revision="v1",
            operation_class="read",
            provider="focus",
            environment=call.environment,
            request_key=digest(str(call.pk), "readback", str(ordinal)),
            business_effect_key=digest(
                call.business_effect_key, "readback", str(ordinal)
            ),
            request_digest=request_digest(request),
            billing_class="incluido_no_plano",
            connection_version=call.link.connection.version,
            link_version=call.link.version,
            credential_generation=call.link.credential_generation,
        )
        record.read_call = read
        record.read_sequence = ordinal
        record.save(update_fields=["read_call", "read_sequence"])
        return read


def _reconcile(call: ProviderCall, guard: TokenGuard) -> bool:
    with tenant_context(call.tenant_id):
        record = CienciaRecord.objects.filter(call=call).first()
    if record is None or record.verified_at is not None:
        return record is not None
    chave = record.document_key
    request = ProviderRequest(
        subject=chave,
        query=(("cnpj", call.client.cnpj), ("completa", "1")),
    )
    read = _read_call(call, request)
    if read.state != CallState.SUCCESS:
        if not SharedTokenRateLimiter().acquire(guard.token):
            return False
        try:
            read = call_protocol.reserve(
                call.tenant_id,
                call.link_id,
                CallRequest(
                    read.operation,
                    read.request_key,
                    read.request_digest,
                    read.business_effect_key,
                ),
            )
            ticket = call_protocol.claim(call.tenant_id, read.pk)
            if ticket is None:
                return False
            adapter = CienciaAdapter(
                _transport(_environment(call.link)),
                request,
                token=guard.token,
                guard=guard,
                recipient=call.client.cnpj,
            )
            result = call_protocol.perform(ticket, adapter)
        except (AdmissionDeniedError, StaleClaimError):
            return False
        if result.state != CallState.SUCCESS:
            return False
    guard.require_owned()
    with default_storage.open(response_key(read, page=True), "rb") as stored:
        proof = readback(stored.read(), chave=chave, recipient=call.client.cnpj)
    keep_confirmation(call.tenant_id, call.pk, read.pk, proof)
    return True


def _register(call: ProviderCall, guard: TokenGuard) -> None:
    if not SharedTokenRateLimiter().acquire(guard.token):
        return
    revision = cast("FiscalRevision", call.fiscal_revision)
    request = registration_request(revision.document.document_key)
    try:
        reserved = call_protocol.reserve(
            call.tenant_id,
            call.link_id,
            CallRequest(
                call.operation,
                call.request_key,
                call.request_digest,
                call.business_effect_key,
            ),
        )
        ticket = call_protocol.claim(call.tenant_id, reserved.pk)
        if ticket is None:
            return
        adapter = CienciaAdapter(
            _transport(_environment(call.link)),
            request,
            token=guard.token,
            guard=guard,
            recipient=call.client.cnpj,
        )
        result = call_protocol.perform(ticket, adapter)
    except (AdmissionDeniedError, StaleClaimError):
        return
    if result.state == CallState.SUCCESS:
        keep_registered(call.tenant_id, call.pk)
        _reconcile(_load(call.tenant_id, call.pk), guard)


def process_registration(tenant_id: UUID, call_id: UUID) -> None:
    """Claim and journal at most one POST; quota refusal leaves queued work unsent."""
    assert_no_transaction()
    call = _load(tenant_id, call_id)
    if call.state not in {CallState.QUEUED, CallState.RESERVED, CallState.SUCCESS}:
        if call.state in {CallState.CLAIMED, CallState.STARTED}:
            call_protocol.claim(tenant_id, call.pk)
        return
    if call.state != CallState.SUCCESS:
        with tenant_context(tenant_id):
            if not decision_lock(call):
                return
    else:
        keep_registered(tenant_id, call.pk)
    token = company_token(call.link)
    if token is None:
        return
    with token_guard(token) as guard:
        if guard is not None:
            if call.state == CallState.SUCCESS:
                _reconcile(call, guard)
            else:
                _register(call, guard)


def process_batch(tenant_id: UUID, proposal_id: UUID) -> None:
    """Run exactly the queued finite set; never select another live document."""
    assert_no_transaction()
    with tenant_context(tenant_id):
        ids = list(
            ProviderCall.objects.filter(proposal_id=proposal_id, operation="FC-CIE")
            .order_by("created_at", "pk")
            .values_list("pk", flat=True)
        )
    for call_id in ids:
        process_registration(tenant_id, call_id)


def reconcile_ciencia(tenant_id: UUID, call_id: UUID) -> bool:
    """Read provider state for an existing started write, without registering again."""
    assert_no_transaction()
    call = _load(tenant_id, call_id)
    if call.state == CallState.RECONCILED or _confirmed(call):
        return True
    if call.state not in {CallState.UNCERTAIN, CallState.SUCCESS}:
        return False
    token = company_token(call.link)
    if token is None:
        return False
    with token_guard(token) as guard:
        return guard is not None and _reconcile(call, guard)
