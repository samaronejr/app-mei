"""Journal the outcome of each reviewed wire reply, never a second POST."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from apps.core.tenancy import tenant_context
from apps.cycles.effects.build import FISCAL_EFFECTS
from apps.cycles.effects.manifest import ActionKind
from apps.integrations import provider_journal
from apps.integrations.call_models import CallState, ProviderEffectBarrier
from apps.integrations.ciencia_models import CienciaRecord
from apps.integrations.focus import ciencia, tasks
from apps.integrations.focus.capture_lock import SharedTokenRateLimiter
from apps.integrations.models import IntegrationIssue, IssueReason, IssueState
from apps.integrations.transport import ProviderTransport
from tests.fakes.focus import FakeFocus
from tests.fakes.provider import Reply
from tests.integrations.ciencia_fixtures import ciencia_world, provider_state
from tests.integrations.test_transport_representation import REFUSED, REGISTERED
from tests.integrations.test_transport_response_completion import (
    CHUNKED,
    CLOSE,
    EARLY_HINTS,
    HTTP11,
    chunk,
    framed,
)
from tests.integrations.transport_tls import tls_context

if TYPE_CHECKING:
    from pathlib import Path

    from pytest_django.fixtures import SettingsWrapper

    from apps.integrations.call_models import ProviderCall
    from tests.integrations.ciencia_fixtures import CienciaWorld

pytestmark = pytest.mark.django_db(transaction=True)


def _admit_post_only(monkeypatch: pytest.MonkeyPatch) -> None:
    acquire = SharedTokenRateLimiter.acquire
    permissions = iter((True,))

    def post_only(limiter: SharedTokenRateLimiter, token: str) -> bool:
        return next(permissions, False) and acquire(limiter, token)

    monkeypatch.setattr(SharedTokenRateLimiter, "acquire", post_only)


def _check_uncertain_readbacks(
    world: CienciaWorld, call: ProviderCall, peer: FakeFocus
) -> None:
    with tenant_context(world.tenant_id):
        issue = IntegrationIssue.objects.get(
            client_id=call.client_id,
            reason=IssueReason.CHAMADA_PROVEDOR_INCERTA,
            service=call.operation,
        )
        assert (issue.state, issue.evidence_refs) == (
            IssueState.ABERTA,
            [str(call.pk)],
        )
    assert tasks.dispatch_ciencia() == 1
    assert world.calls()[0].state == CallState.UNCERTAIN
    with tenant_context(world.tenant_id):
        record = CienciaRecord.objects.get(call=call)
        assert record.confirmed_at is None
        assert record.cycle_exception_id is None
    assert tasks.dispatch_ciencia() == 1
    assert world.calls()[0].state == CallState.RECONCILED
    with tenant_context(world.tenant_id):
        issue.refresh_from_db()
        assert (issue.state, issue.evidence_refs) == (
            IssueState.ABERTA,
            [str(call.pk)],
        )
        record.refresh_from_db()
        assert record.verified_at is not None
        assert record.confirmed_at is not None
        assert record.cycle_exception_id is not None
        assert record.owner_id == world.capture.setup.cycle.engagement.responsible_id
    key = world.documents[0].document_key
    recipient = world.capture.setup.graph.client.cnpj
    read_path = f"/v2/nfes_recebidas/{key}?cnpj={recipient}&completa=1"
    assert [r.path for r in peer.requests[1:]] == [read_path, read_path]


@pytest.mark.parametrize(
    "event",
    [
        (
            b"HTTP/1.0 200 OK\r\n" + CHUNKED + b"\r\n" + chunk(REGISTERED),
            CallState.UNCERTAIN,
            "plain",
        ),
        (HTTP11 + CLOSE + REFUSED, CallState.UNCERTAIN, "tls"),
        (
            HTTP11 + b"Content-Length: 55, ,55\r\n\r\n" + REFUSED,
            CallState.FAILED,
            "plain",
        ),
        (
            EARLY_HINTS + HTTP11 + framed(REGISTERED, "length"),
            CallState.SUCCESS,
            "plain",
        ),
        (
            HTTP11
            + CHUNKED
            + b"Trailer: Server-Timing\r\n\r\n"
            + chunk(REFUSED, b"Server-Timing: db,\r\n app\r\n"),
            CallState.FAILED,
            "plain",
        ),
        (
            HTTP11 + b"Content-Encoding: ,\r\n" + framed(REGISTERED, "length"),
            CallState.SUCCESS,
            "plain",
        ),
        (
            HTTP11 + b"Content-Encoding: identity, \r\n" + framed(REFUSED, "length"),
            CallState.FAILED,
            "plain",
        ),
        (
            HTTP11
            + b"Content-Encoding: identity, x-unknown\r\n"
            + framed(REFUSED, "length"),
            CallState.UNCERTAIN,
            "plain",
        ),
        (
            b"HTTP/0.9 200 OK\r\n" + framed(REGISTERED, "length"),
            CallState.UNCERTAIN,
            "plain",
        ),
        (
            HTTP11 + b"Transfer-Encoding: ,\r\n" + CLOSE + REFUSED,
            CallState.FAILED,
            "tls-close-notify",
        ),
        (
            HTTP11 + b"Transfer-Encoding: ,\r\n" + framed(REGISTERED, "length"),
            CallState.UNCERTAIN,
            "plain",
        ),
        (
            b"HTTP/1.1 103 Early Hints\r\nTransfer-Encoding: ,\r\n\r\n"
            + HTTP11
            + framed(REFUSED, "length"),
            CallState.UNCERTAIN,
            "plain",
        ),
    ],
    ids=[
        "http10-transfer",
        "tls-incomplete-close",
        "length-empty-member",
        "early-hints-final",
        "folded-trailer",
        "content-coding-empty-list",
        "content-coding-identity-list",
        "unknown-content-coding",
        "http09-status-line",
        "empty-transfer-list-close-notify",
        "empty-transfer-field-with-length",
        "interim-empty-transfer-field",
    ],
)
def test_final_framing_decides_the_journaled_write(
    settings: SettingsWrapper,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    event: tuple[bytes, str, str],
) -> None:
    wire, expected, mode = event
    tls = mode != "plain"
    assert ActionKind.FISCAL_MANIFESTATION in FISCAL_EFFECTS
    world = ciencia_world(settings, tmp_path, monkeypatch, received=1)
    world.queued()
    context, ca = tls_context(tmp_path) if tls else (None, "")
    script = (
        Reply(raw_response=wire, tls_close_notify=mode == "tls-close-notify"),
        provider_state(manifestation=None),
        provider_state(),
    )
    with FakeFocus(script, tls=context) as peer:
        settings.FOCUS_FAKE_ORIGIN = peer.origin
        if tls:
            # Trust only this ephemeral CA; real hostname/certificate checks
            # and every transport/dispatch layer remain in use.
            monkeypatch.setattr(
                ciencia,
                "_transport",
                lambda env: ProviderTransport("focus", env, peer.origin, ca),
            )
        with monkeypatch.context() as delayed:
            _admit_post_only(delayed)
            assert tasks.dispatch_ciencia() == 1
        call = world.calls()[0]
        assert (call.state, call.attempts) == (expected, 1)
        assert call.provider_code
        assert [
            (row.result.state, row.result.provider_code)
            for row in provider_journal.read(world.tenant_id)
            if row.call_id == call.pk and row.result is not None
        ] == [(expected, call.provider_code)]
        assert [request.method for request in peer.requests] == ["POST"]
        with tenant_context(world.tenant_id):
            barrier = ProviderEffectBarrier.objects.get(call=call)
            record = CienciaRecord.objects.get(call=call)
            assert (record.cycle_exception_id is not None) == (
                expected == CallState.SUCCESS
            )
            assert (record.confirmed_at is not None) == (expected == CallState.SUCCESS)
            assert record.verified_at is None
        if expected == CallState.FAILED:
            assert call.provider_code == "evento_recusado"
            assert tasks.dispatch_ciencia() == 0
        elif expected == CallState.UNCERTAIN:
            _check_uncertain_readbacks(world, call, peer)
        assert [r.method for r in peer.requests].count("POST") == 1
        with tenant_context(world.tenant_id):
            assert ProviderEffectBarrier.objects.get(call=call).pk == barrier.pk
