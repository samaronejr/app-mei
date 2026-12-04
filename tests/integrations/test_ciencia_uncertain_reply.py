"""Ambiguous registration responses keep their barrier and recover by exact GET."""

from __future__ import annotations

import gzip
import json
from typing import TYPE_CHECKING

import pytest

from apps.core.tenancy import tenant_context
from apps.cycles.models import ExceptionInternal
from apps.delivery.models import AutomationPause
from apps.integrations import call_dispatch, provider_journal
from apps.integrations.call_models import CallState, ProviderEffectBarrier
from apps.integrations.ciencia_models import CienciaRecord
from apps.integrations.focus import ciencia, tasks
from apps.integrations.focus.capture_lock import SharedTokenRateLimiter
from apps.integrations.transport_wire import XML_LIMIT
from tests.fakes.focus import FakeFocus
from tests.fakes.provider import Reply
from tests.integrations.ciencia_fixtures import (
    FOLLOW_UP,
    ciencia_world,
    install_ciencia,
    provider_state,
    register_ciencia,
)

if TYPE_CHECKING:
    from pathlib import Path

    from pytest_django.fixtures import SettingsWrapper

    from apps.integrations.call_models import ProviderCall
    from apps.integrations.transport_types import ProviderRequest
    from tests.integrations.ciencia_fixtures import CienciaWorld

pytestmark = pytest.mark.django_db(transaction=True)

REGISTERED_RESPONSE = (
    b'{"status":"evento_registrado","status_sefaz":"135",'
    b'"tipo":"ciencia","protocolo":"891170005150285"}'
)


@pytest.fixture
def world(
    settings: SettingsWrapper, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> CienciaWorld:
    register_ciencia(monkeypatch)
    install_ciencia(monkeypatch)
    monkeypatch.setattr(call_dispatch, "_ISSUED", {})
    return ciencia_world(settings, tmp_path, monkeypatch, received=1)


@pytest.mark.parametrize(
    "body",
    [
        b"{}",
        b"<html>unreadable provider reply</html>",
        b"",
        b'{"status":"erro","tipo":"ciencia"}',
        b'{"status_sefaz":"596","tipo":"ciencia"}',
        b'{"status":"erro","status_sefaz":"596"}',
        b'{"status":"erro","status_sefaz":"unknown","tipo":"ciencia"}',
        b'{"status":"erro","status_sefaz":596,"tipo":"ciencia"}',
        b"[]",
        b'{"status":"erro","status_sefaz":"573","tipo":"ciencia"}',
        b'{"status":"erro","status_sefaz":"128","tipo":"ciencia"}',
        (
            b'{"status":"evento_registrado","status_sefaz":"128",'
            b'"tipo":"ciencia","protocolo":"891170005150285"}'
        ),
        (
            b'{"status":"erro","status_sefaz":"136",'
            b'"tipo":"ciencia","protocolo":"891170005150285"}'
        ),
        b'{"status":"erro","status_sefaz":"999","tipo":"ciencia"}',
        b'{"status":"erro","status_sefaz":"135","tipo":"ciencia"}',
        b'{"status":"evento_registrado","status_sefaz":"135","tipo":"ciencia"}',
        (
            b'{"status":"evento_registrado","status_sefaz":"135",'
            b'"tipo":"ciencia","protocolo":""}'
        ),
        (
            b'{"status":"evento_registrado","status_sefaz":"135",'
            b'"tipo":"ciencia","protocolo":"   "}'
        ),
        (
            b'{"status":"evento_registrado","status_sefaz":"135",'
            b'"tipo":"ciencia","protocolo":891170005150285}'
        ),
        (
            b'{"status":"evento_registrado","status_sefaz":"135",'
            b'"tipo":"ciencia","protocolo":"unknown"}'
        ),
        (
            b'{"status":"evento_registrado","status_sefaz":"135",'
            b'"tipo":"ciencia","protocolo":"89117000515028"}'
        ),
        (
            b'{"status":"evento_registrado","status_sefaz":"135",'
            b'"tipo":"ciencia","protocolo":"891170005150285123"}'
        ),
        b'{"status":"evento_registrado","status_sefaz":"136","tipo":"ciencia"}',
        b'{"status_sefaz":"135","tipo":"ciencia","protocolo":"891170005150285"}',
        (
            b'{"status":"evento_registrado","status_sefaz":"135",'
            b'"protocolo":"891170005150285"}'
        ),
        (
            b'{"status":"evento_registrado","status_sefaz":"135",'
            b'"tipo":"confirmacao","protocolo":"891170005150285"}'
        ),
        (
            b'{"status":"em_processamento","status_sefaz":"135",'
            b'"tipo":"ciencia","protocolo":"891170005150285"}'
        ),
        (
            b'{"status":"evento_registrado","status_sefaz":135,'
            b'"tipo":"ciencia","protocolo":"891170005150285"}'
        ),
        b'{"status":"erro","status_sefaz":[],"tipo":"ciencia"}',
        b'{"status":"erro","status_sefaz":{},"tipo":"ciencia"}',
    ],
    ids=[
        "empty-json",
        "non-json",
        "empty-body",
        "missing-sefaz-status",
        "missing-outcome-status",
        "missing-event-type",
        "malformed-sefaz-status",
        "non-string-sefaz-status",
        "non-object-json",
        "duplicate-event",
        "processed-batch",
        "processed-batch-registered-marker",
        "conflicting-136",
        "unknown-sefaz-code",
        "conflicting-135",
        "registered-missing-protocol",
        "registered-empty-protocol",
        "registered-blank-protocol",
        "registered-numeric-protocol",
        "registered-malformed-protocol",
        "registered-short-protocol",
        "registered-long-protocol",
        "registered-136-missing-protocol",
        "registered-missing-outcome",
        "registered-missing-event-type",
        "registered-other-event-type",
        "registered-unknown-outcome",
        "registered-numeric-status",
        "array-sefaz-status",
        "object-sefaz-status",
    ],
)
def test_ambiguous_post_is_journaled_uncertain_and_exact_get_opens_owned_duty(
    world: CienciaWorld,
    settings: SettingsWrapper,
    body: bytes,
) -> None:
    proposal = world.queued()
    document_key = world.documents[0].document_key
    with FakeFocus((Reply(body=body), provider_state())) as fake:
        settings.FOCUS_FAKE_ORIGIN = fake.origin
        assert tasks.dispatch_ciencia() == 1
        call = world.calls()[0]
        assert call.state == CallState.UNCERTAIN
        assert call.attempts == 1
        assert [request.method for request in fake.requests] == ["POST"]
        assert fake.requests[0].path == f"/v2/nfes_recebidas/{document_key}/manifesto"
        with tenant_context(world.tenant_id):
            barrier = ProviderEffectBarrier.objects.get(call=call)
            record = CienciaRecord.objects.get(call=call)
            assert barrier.business_effect_key == call.business_effect_key
            assert (
                record.confirmed_at,
                record.verified_at,
                record.cycle_exception_id,
                record.issue_id,
            ) == (None, None, None, None)
        results = [
            (row.result.state, row.result.http_status)
            for row in provider_journal.read(world.tenant_id)
            if row.call_id == call.pk and row.result is not None
        ]
        assert results == [(CallState.UNCERTAIN, 200)]

        ciencia.process_batch(world.tenant_id, proposal.pk)
        settings.PROVIDERS_PAUSED = True
        assert tasks.dispatch_ciencia() == 0
        assert [request.method for request in fake.requests] == ["POST"]
        settings.PROVIDERS_PAUSED = False
        assert tasks.dispatch_ciencia() == 1
        call = world.calls()[0]
        assert call.state == CallState.RECONCILED
        assert call.attempts == 1
        assert [(request.method, request.path) for request in fake.requests] == [
            ("POST", f"/v2/nfes_recebidas/{document_key}/manifesto"),
            (
                "GET",
                (
                    f"/v2/nfes_recebidas/{document_key}"
                    f"?cnpj={world.capture.setup.graph.client.cnpj}&completa=1"
                ),
            ),
        ]
        read = world.calls(operation="FC-CIE-R")[0]
        assert read.state == CallState.SUCCESS
        with tenant_context(world.tenant_id):
            record.refresh_from_db()
            assert CienciaRecord.objects.filter(call=call).count() == 1
            assert record.document_key == document_key
            assert record.read_call_id == read.pk
            assert record.confirmed_at is not None
            assert record.verified_at is not None
            assert record.owner_id == (
                world.capture.setup.cycle.engagement.responsible_id
            )
            followup = record.cycle_exception
            assert followup is not None
            assert (followup.owner_id, followup.reason_code) == (
                record.owner_id,
                FOLLOW_UP,
            )
            internal = ExceptionInternal.objects.get(exception_id=followup.pk)
            assert len(internal.manifestation_documents) == 1
            assert internal.manifestation_documents[0]["record_id"] == str(record.pk)
            assert internal.manifestation_documents[0]["chave"] == document_key
            assert list(
                ProviderEffectBarrier.objects.filter(call=call).values_list(
                    "pk", flat=True
                )
            ) == [barrier.pk]

        ciencia.process_batch(world.tenant_id, proposal.pk)
        assert tasks.dispatch_ciencia() == 0
        assert [request.method for request in fake.requests] == ["POST", "GET"]


@pytest.mark.parametrize(
    "event",
    [
        ("496", ""),
        ("594", ""),
        ("596", ""),
        ("650", ""),
        ("655", ""),
        ("658", ""),
        ("596", " "),
        ("596", "\t"),
    ],
    ids=[
        "496",
        "594",
        "596",
        "650",
        "655",
        "658",
        "596-trailing-SP",
        "596-trailing-HTAB",
    ],
)
@pytest.mark.parametrize("null_protocol", [False, True], ids=["omitted", "null"])
def test_explicit_ciencia_refusal_stays_terminal_without_confirmed_duty(
    world: CienciaWorld,
    settings: SettingsWrapper,
    event: tuple[str, str],
    null_protocol: bool,
) -> None:
    status, length_ows = event
    world.queued()
    body = json.dumps(
        {
            "status": "erro",
            "status_sefaz": status,
            "tipo": "ciencia",
            **({"protocolo": None} if null_protocol else {}),
        },
        separators=(",", ":"),
    ).encode()
    refusal = Reply(
        raw_response=b"HTTP/1.1 200 OK\r\nContent-Length: "
        + f"{len(body)}{length_ows}\r\n\r\n".encode()
        + body,
    )
    with FakeFocus((refusal, provider_state())) as fake:
        settings.FOCUS_FAKE_ORIGIN = fake.origin
        assert tasks.dispatch_ciencia() == 1
        call = world.calls()[0]
        assert call.state == CallState.FAILED
        assert call.provider_code == "evento_recusado"
        assert call.attempts == 1
        assert [
            (row.result.state, row.result.provider_code)
            for row in provider_journal.read(world.tenant_id)
            if row.call_id == call.pk and row.result is not None
        ] == [(CallState.FAILED, "evento_recusado")]
        assert tasks.dispatch_ciencia() == 0
        assert [request.method for request in fake.requests] == ["POST"]
    with tenant_context(world.tenant_id):
        assert ProviderEffectBarrier.objects.filter(call=call).count() == 1
        record = CienciaRecord.objects.get(call=call)
        assert record.confirmed_at is None
        assert record.cycle_exception_id is None
        assert record.issue_id is None


@pytest.mark.parametrize(
    "reply",
    [
        Reply(body=b'{"status":"erro","status_sefaz":"135","tipo":"ciencia"}'),
        Reply(
            body=(
                b'{"status":"erro","status_sefaz":"135","tipo":"ciencia",'
                b'"protocolo":"891170005150285"}'
            )
        ),
        Reply(
            body=(
                b'{"status":"erro","status_sefaz":"596","tipo":"ciencia",'
                b'"protocolo":"891170005150285"}'
            )
        ),
        Reply(
            body=(
                b'{"status":"evento_registrado","status_sefaz":"135",'
                b'"tipo":"ciencia","protocolo":"8911700051502851"}'
            )
        ),
        Reply(body=b"", headers=(("Content-Encoding", "gzip"),)),
        Reply(
            body=gzip.compress(REGISTERED_RESPONSE, mtime=0),
            headers=(("Content-Encoding", "gzip"),),
        ),
        Reply(
            body=b"",
            headers=(("Content-Length", str(XML_LIMIT + 1)),),
            declared_length=False,
        ),
        Reply(
            body=REGISTERED_RESPONSE + b" " * XML_LIMIT,
            declared_length=False,
        ),
        Reply(
            body=REGISTERED_RESPONSE,
            headers=(("Content-Length", str(len(REGISTERED_RESPONSE) + 1)),),
            declared_length=False,
        ),
        Reply(
            body=REGISTERED_RESPONSE,
            headers=(("Content-Length", "invalid"),),
            declared_length=False,
        ),
        Reply(
            body=REGISTERED_RESPONSE,
            headers=(
                ("Content-Length", str(len(REGISTERED_RESPONSE))),
                ("Content-Length", str(len(REGISTERED_RESPONSE) + 1)),
            ),
            declared_length=False,
        ),
        Reply(
            body=(
                f"{len(REGISTERED_RESPONSE):x}\r\n".encode()
                + REGISTERED_RESPONSE
                + b"\r\n"
            ),
            headers=(("Transfer-Encoding", "chunked"),),
            declared_length=False,
        ),
        Reply(
            body=(
                f"{len(REGISTERED_RESPONSE):x}\r\n".encode()
                + REGISTERED_RESPONSE
                + b"\r\n0\r\n\r\n"
            ),
            headers=(("Transfer-Encoding", "chunked"), ("Content-Length", "0")),
            declared_length=False,
        ),
        Reply(
            body=REGISTERED_RESPONSE,
            headers=(("Transfer-Encoding", "gzip"),),
            declared_length=False,
        ),
        Reply(status=201, body=REGISTERED_RESPONSE),
        Reply(status=302, body=REGISTERED_RESPONSE),
        Reply(status=400, body=REGISTERED_RESPONSE),
        Reply(status=429, body=REGISTERED_RESPONSE),
        Reply(status=503, body=REGISTERED_RESPONSE),
        Reply(
            body=b"62\r\n" + REGISTERED_RESPONSE + b"\r\n0\r\n",
            headers=(("Transfer-Encoding", "chunked"),),
            declared_length=False,
        ),
        Reply(
            body=REGISTERED_RESPONSE,
            headers=(("Transfer-Encoding", "chunked "),),
            declared_length=False,
        ),
        Reply(
            body=b"62\r\n" + REGISTERED_RESPONSE + b"XX0\r\n\r\n",
            headers=(("Transfer-Encoding", "chunked"),),
            declared_length=False,
        ),
        Reply(
            body=b"",
            headers=(("Content-Length", "9" * 4301),),
            declared_length=False,
        ),
        Reply(
            body=(
                b'{"status":"erro","status_sefaz":"596","tipo":"ciencia",'
                b'"mensagem":"\xed\xa0\x80"}'
            )
        ),
        Reply(body=REGISTERED_RESPONSE[:-1] + b',"mensagem":"\xed\xa0\x80"}'),
        Reply(
            body=(
                b'{"status":"erro","status_sefaz":"596","tipo":"ciencia",'
                b'"mensagem":{"nested":["\\ud800"]}}'
            )
        ),
        Reply(
            raw_response=b"HTTP/1.1 200 OK\r\nContent-Length : 56\r\n\r\n"
            b'{"status":"erro","status_sefaz":"596","tipo":"ciencia"}',
        ),
        Reply(
            body=REGISTERED_RESPONSE,
            headers=(("Content-Length\t", "99"),),
            declared_length=False,
        ),
    ],
    ids=[
        "without-protocol",
        "with-protocol",
        "refusal-with-protocol",
        "sixteen-digit-protocol",
        "gzip-empty-body",
        "gzip-complete-body",
        "declared-size-cap",
        "streamed-size-cap",
        "truncated-success-prefix",
        "invalid-content-length",
        "contradictory-content-length",
        "truncated-chunk-stream",
        "mixed-framing",
        "unsupported-transfer-coding",
        "http-201",
        "http-302",
        "http-400",
        "http-429",
        "http-503",
        "reviewer-chunk-final-crlf-missing",
        "reviewer-chunk-coding-not-used",
        "chunk-data-crlf-invalid",
        "reviewer-content-length-4301-nines",
        "reviewer-refusal-encoded-surrogate",
        "registered-encoded-surrogate",
        "refusal-nested-escaped-surrogate",
        "reviewer-space-before-length-colon",
        "registered-tab-before-length-colon",
    ],
)
def test_conflicting_post_and_negative_get_never_confirm_a_duty(
    world: CienciaWorld,
    settings: SettingsWrapper,
    reply: Reply,
) -> None:
    proposal = world.queued()
    document_key = world.documents[0].document_key
    with FakeFocus(
        (reply, provider_state(manifestation=None), provider_state())
    ) as fake:
        settings.FOCUS_FAKE_ORIGIN = fake.origin
        dispatched: int | ValueError
        try:
            dispatched = tasks.dispatch_ciencia()
        except ValueError as error:
            dispatched = error
        assert dispatched == 1
        call = world.calls()[0]
        assert (call.state, call.attempts) == (CallState.UNCERTAIN, 1)
        assert [request.method for request in fake.requests] == ["POST"]
        results = [
            (row.result.state, row.result.provider_code)
            for row in provider_journal.read(world.tenant_id)
            if row.call_id == call.pk and row.result is not None
        ]
        assert results == [(CallState.UNCERTAIN, call.provider_code)]
        assert call.provider_code
        with tenant_context(world.tenant_id):
            barrier = ProviderEffectBarrier.objects.get(call=call)
            record = CienciaRecord.objects.get(call=call)
            assert (
                record.confirmed_at,
                record.verified_at,
                record.cycle_exception_id,
                record.issue_id,
            ) == (None, None, None, None)
        ciencia.process_batch(world.tenant_id, proposal.pk)
        assert tasks.dispatch_ciencia() == 1
        assert [request.method for request in fake.requests] == ["POST", "GET"]
        assert world.calls()[0].state == CallState.UNCERTAIN
        with tenant_context(world.tenant_id):
            record.refresh_from_db()
            assert (
                record.confirmed_at,
                record.verified_at,
                record.cycle_exception_id,
                record.issue_id,
            ) == (None, None, None, None)
        assert tasks.dispatch_ciencia() == 1
        call = world.calls()[0]
        reads = world.calls(operation="FC-CIE-R")
        assert (call.state, call.attempts) == (CallState.RECONCILED, 1)
        assert [read.state for read in reads] == [CallState.FAILED, CallState.SUCCESS]
        query = f"?cnpj={world.capture.setup.graph.client.cnpj}&completa=1"
        assert [(request.method, request.path) for request in fake.requests] == [
            ("POST", f"/v2/nfes_recebidas/{document_key}/manifesto"),
            ("GET", f"/v2/nfes_recebidas/{document_key}{query}"),
            ("GET", f"/v2/nfes_recebidas/{document_key}{query}"),
        ]
        with tenant_context(world.tenant_id):
            record.refresh_from_db()
            assert record.confirmed_at is not None
            assert record.verified_at is not None
            assert record.read_call_id == reads[-1].pk
            assert record.owner_id == (
                world.capture.setup.cycle.engagement.responsible_id
            )
            assert record.cycle_exception_id is not None
            assert CienciaRecord.objects.filter(call=call).count() == 1
            assert ProviderEffectBarrier.objects.get(call=call).pk == barrier.pk
        ciencia.process_batch(world.tenant_id, proposal.pk)
        assert tasks.dispatch_ciencia() == 0
        assert [request.method for request in fake.requests] == ["POST", "GET", "GET"]


@pytest.mark.parametrize(
    "event",
    [
        ("135", "891170005150285", False),
        ("135", "89117000515028512", False),
        ("136", "891170005150285", False),
        ("136", "89117000515028512", False),
        ("135", "891170005150285", True),
    ],
    ids=[
        "registered-135",
        "registered-135-long-protocol",
        "registered-136",
        "registered-136-long-protocol",
        "registered-chunked-135",
    ],
)
def test_consistent_registered_post_confirms_owned_duty_before_delayed_get(
    settings: SettingsWrapper,
    world: CienciaWorld,
    monkeypatch: pytest.MonkeyPatch,
    event: tuple[str, str, bool],
) -> None:
    status, protocol, chunked = event
    world.queued()
    acquire = SharedTokenRateLimiter.acquire
    admissions = 0

    def admit_only_post(limiter: SharedTokenRateLimiter, token: str) -> bool:
        nonlocal admissions
        admissions += 1
        return admissions == 1 and acquire(limiter, token)

    body = json.dumps(
        {
            "status": "evento_registrado",
            "status_sefaz": status,
            "tipo": "ciencia",
            "protocolo": protocol,
        }
    ).encode()
    registered = Reply(
        body=(
            f"{len(body):x}\r\n".encode() + body + b"\r\n0\r\n\r\n" if chunked else body
        ),
        headers=(("Transfer-Encoding", "chunked"),) if chunked else (),
        declared_length=not chunked,
    )
    with FakeFocus((registered, provider_state())) as fake:
        settings.FOCUS_FAKE_ORIGIN = fake.origin
        with monkeypatch.context() as delayed:
            delayed.setattr(SharedTokenRateLimiter, "acquire", admit_only_post)
            assert tasks.dispatch_ciencia() == 1
        call = world.calls()[0]
        assert (call.state, call.attempts) == (CallState.SUCCESS, 1)
        assert [request.method for request in fake.requests] == ["POST"]
        with tenant_context(world.tenant_id):
            barrier = ProviderEffectBarrier.objects.get(call=call)
            record = CienciaRecord.objects.get(call=call)
            assert record.confirmed_at is not None
            assert record.verified_at is None
            assert record.owner_id == (
                world.capture.setup.cycle.engagement.responsible_id
            )
            followup_id = record.cycle_exception_id
            assert followup_id is not None
        assert tasks.dispatch_ciencia() == 1
        assert [request.method for request in fake.requests] == ["POST", "GET"]
        assert world.calls()[0].state == CallState.SUCCESS
        with tenant_context(world.tenant_id):
            record.refresh_from_db()
            assert record.verified_at is not None
            assert record.cycle_exception_id == followup_id
            assert CienciaRecord.objects.filter(call=call).count() == 1
            assert ProviderEffectBarrier.objects.get(call=call).pk == barrier.pk
            internal = ExceptionInternal.objects.get(exception_id=followup_id)
            assert len(internal.manifestation_documents) == 1
            assert internal.manifestation_documents[0]["record_id"] == str(record.pk)
        assert tasks.dispatch_ciencia() == 0


def test_tenant_pause_at_historical_admission_preserves_the_uncertain_write(
    world: CienciaWorld, settings: SettingsWrapper, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.queued()
    read_call = ciencia._read_call

    def pause_before_reserve(
        call: ProviderCall, request: ProviderRequest
    ) -> ProviderCall:
        read = read_call(call, request)
        with tenant_context(world.tenant_id):
            AutomationPause.objects.update_or_create(
                tenant_id=world.tenant_id, defaults={"paused": True}
            )
        return read

    with FakeFocus((Reply(body=b"{}"), provider_state())) as fake:
        settings.FOCUS_FAKE_ORIGIN = fake.origin
        assert tasks.dispatch_ciencia() == 1
        call = world.calls()[0]
        assert call.state == CallState.UNCERTAIN
        with tenant_context(world.tenant_id):
            barrier = ProviderEffectBarrier.objects.get(call=call)
            record = CienciaRecord.objects.get(call=call)
        with monkeypatch.context() as paused:
            paused.setattr(ciencia, "_read_call", pause_before_reserve)
            assert tasks.dispatch_ciencia() == 1
        read = world.calls(operation="FC-CIE-R")[0]
        assert (read.state, read.attempts) == (CallState.QUEUED, 0)
        assert [request.method for request in fake.requests] == ["POST"]
        assert tasks.dispatch_ciencia() == 0
        assert world.calls()[0].state == CallState.UNCERTAIN
        with tenant_context(world.tenant_id):
            record.refresh_from_db()
            assert (record.confirmed_at, record.verified_at) == (None, None)
            assert ProviderEffectBarrier.objects.get(call=call).pk == barrier.pk
            AutomationPause.objects.filter(tenant_id=world.tenant_id).update(
                paused=False
            )
        assert tasks.dispatch_ciencia() == 1
        assert [request.method for request in fake.requests] == ["POST", "GET"]
        assert world.calls()[0].state == CallState.RECONCILED
        assert world.calls()[0].attempts == 1
        final_read = world.calls(operation="FC-CIE-R")[0]
        assert (final_read.pk, final_read.state) == (read.pk, CallState.SUCCESS)
        with tenant_context(world.tenant_id):
            record.refresh_from_db()
            assert record.confirmed_at is not None
            assert record.verified_at is not None
            assert record.cycle_exception_id is not None
            assert record.owner_id == (
                world.capture.setup.cycle.engagement.responsible_id
            )
            assert CienciaRecord.objects.filter(call=call).count() == 1
            assert ProviderEffectBarrier.objects.get(call=call).pk == barrier.pk
        assert tasks.dispatch_ciencia() == 0
