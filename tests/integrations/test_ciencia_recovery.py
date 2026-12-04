"""Pre-send identity is written and read back before the FC-CIE wire permit."""

from __future__ import annotations

import io
import json
from typing import TYPE_CHECKING

import pytest
from django.core.files.storage import default_storage

from apps.clients.models import Engagement
from apps.core.tenancy import tenant_context
from apps.integrations import call_dispatch, provider_journal
from apps.integrations.call_models import ProviderCall
from apps.integrations.call_protocol import begin_io, claim, reserve
from apps.integrations.ciencia_models import CienciaRecord
from apps.integrations.focus.adapter import request_digest
from apps.integrations.focus.capture_wire import digest
from apps.integrations.focus.ciencia_binding import registration_request
from tests.fakes.focus import FakeFocus
from tests.integrations.capture_fixtures import key
from tests.integrations.ciencia_fixtures import (
    CienciaWorld,
    ciencia_world,
    install_ciencia,
    outcome,
    provider_state,
    register_ciencia,
    request_of,
)

if TYPE_CHECKING:
    from pathlib import Path

    from django.core.files.base import File
    from pytest_django.fixtures import SettingsWrapper

    from apps.integrations.call_contracts import Claim
    from apps.integrations.call_dispatch import Dispatch
    from apps.integrations.journal_schema import JournalRecord

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture
def world(
    settings: SettingsWrapper, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> CienciaWorld:
    register_ciencia(monkeypatch)
    install_ciencia(monkeypatch)
    monkeypatch.setattr(call_dispatch, "_ISSUED", {})
    return ciencia_world(settings, tmp_path, monkeypatch, received=1)


def _claimed(world: CienciaWorld, **stored: str) -> tuple[ProviderCall, Claim]:
    """Queue the key, write any stored change, then reserve and claim it (KD-6)."""
    world.queued()
    if stored:
        with tenant_context(world.tenant_id):
            ProviderCall.objects.filter(operation="FC-CIE").update(**stored)
    call = world.calls()[0]
    reserved = outcome(lambda: reserve(world.tenant_id, call.link_id, request_of(call)))
    assert isinstance(reserved, ProviderCall), reserved
    ticket = claim(world.tenant_id, call.pk)
    assert ticket is not None
    return call, ticket


def _no_permit(world: CienciaWorld, ticket: Claim) -> None:
    started = outcome(lambda: begin_io(ticket))
    assert isinstance(started, provider_journal.JournalError), started
    assert provider_journal.read(world.tenant_id) == []
    assert call_dispatch._ISSUED == {}


def test_recovery_is_verified_before_the_post_permit_is_issued(
    world: CienciaWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    call, ticket = _claimed(world)
    issue = call_dispatch.issue_dispatch
    witnessed: list[object] = []

    def require_recovery(dispatch: Dispatch) -> None:
        path = (
            f"provider-recovery/ciencia/{world.tenant_id}/{call.pk}-{ticket.owner}.json"
        )
        assert default_storage.exists(path), "no verified identity before the permit"
        with default_storage.open(path, "rb") as stored:
            witnessed.append(json.loads(stored.read()))
        issue(dispatch)

    monkeypatch.setattr(call_dispatch, "issue_dispatch", require_recovery)
    begin_io(ticket)
    cycle = world.capture.setup.cycle
    with tenant_context(world.tenant_id):
        record = CienciaRecord.objects.get(call_id=call.pk)
        owner = Engagement.objects.get(pk=cycle.engagement_id).responsible_id
    assert witnessed == [
        {
            "schema_version": 1,
            "tenant_id": str(world.tenant_id),
            "client_id": str(call.client_id),
            "environment": "fake",
            "chave": key(1),
            "issued_on": "2026-09-15",
            "authorized_on": None,
            "date_basis": "issue_date",
            "annex_ii": False,
            "owner_ref": str(owner),
            "engagement_ref": str(cycle.engagement_id),
            "proposal_ref": str(call.proposal_id),
            "cycle_ref": str(cycle.pk),
            "fiscal_revision_ref": str(call.fiscal_revision_id),
            "registration_call_id": str(call.pk),
            "record_id": str(record.pk),
            "read_sequence": 0,
            "call_id": str(call.pk),
            "attempt_id": str(ticket.owner),
            "link_id": str(call.link_id),
            "operation": "FC-CIE",
            "request_key": call.request_key,
            "request_digest": call.request_digest,
            "business_effect_key": call.business_effect_key,
        }
    ]


@pytest.mark.parametrize("failure", ["write", "readback"])
def test_unverified_recovery_never_authorizes_a_post(
    world: CienciaWorld, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    _call, ticket = _claimed(world)
    save = default_storage.save
    read = default_storage.open

    def broken_save(
        name: str, content: File[bytes], max_length: int | None = None
    ) -> str:
        if name.startswith("provider-recovery/ciencia/") and failure == "write":
            message = "synthetic recovery write failure"
            raise OSError(message)
        return save(name, content, max_length=max_length)

    def broken_read(name: str, mode: str = "rb") -> File[bytes] | io.BytesIO:
        if name.startswith("provider-recovery/ciencia/") and failure == "readback":
            return io.BytesIO(b"{}")
        return read(name, mode)

    monkeypatch.setattr(default_storage, "save", broken_save)
    monkeypatch.setattr(default_storage, "open", broken_read)
    _no_permit(world, ticket)


@pytest.mark.parametrize("unbound", ["request_digest", "business_effect_key"])
def test_a_call_that_does_not_bind_its_key_gets_no_permit(
    world: CienciaWorld, unbound: str
) -> None:
    other = (
        request_digest(registration_request(key(2)))
        if unbound == "request_digest"
        else digest("ciencia-effect-of-another-key")
    )
    _call, ticket = _claimed(world, **{unbound: other})
    _no_permit(world, ticket)


def test_a_write_start_is_still_checked_as_a_write(world: CienciaWorld) -> None:
    _call, ticket = _claimed(world)
    started = outcome(lambda: begin_io(ticket))
    assert not isinstance(started, Exception), started


def test_the_read_recovery_is_verified_before_its_permit_is_issued(
    world: CienciaWorld, settings: SettingsWrapper, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.queued()
    (call,) = world.calls()
    world.uncertain(call, monkeypatch)
    issue = call_dispatch.issue_dispatch
    witnessed: list[tuple[JournalRecord, object]] = []

    def require_recovery(dispatch: Dispatch) -> None:
        receipt = dispatch.receipt
        path = (
            f"provider-recovery/ciencia/{world.tenant_id}/"
            f"{receipt.call_id}-{receipt.attempt_id}.json"
        )
        with default_storage.open(path, "rb") as stored:
            witnessed.append((receipt, json.loads(stored.read())))
        issue(dispatch)

    monkeypatch.setattr(call_dispatch, "issue_dispatch", require_recovery)
    with FakeFocus((provider_state(),)) as fake:
        settings.FOCUS_FAKE_ORIGIN = fake.origin
        assert outcome(lambda: world.read(call)) is True
    (read,) = world.calls(operation="FC-CIE-R")
    cycle = world.capture.setup.cycle
    with tenant_context(world.tenant_id):
        record = CienciaRecord.objects.get(call_id=call.pk)
        owner = Engagement.objects.get(pk=cycle.engagement_id).responsible_id
    ((receipt, stored),) = witnessed
    assert stored == {
        "schema_version": 1,
        "tenant_id": str(world.tenant_id),
        "client_id": str(call.client_id),
        "environment": "fake",
        "chave": key(1),
        "issued_on": "2026-09-15",
        "authorized_on": None,
        "date_basis": "issue_date",
        "annex_ii": False,
        "owner_ref": str(owner),
        "engagement_ref": str(cycle.engagement_id),
        "proposal_ref": str(call.proposal_id),
        "cycle_ref": str(cycle.pk),
        "fiscal_revision_ref": str(call.fiscal_revision_id),
        "registration_call_id": str(call.pk),
        "record_id": str(record.pk),
        "read_sequence": 1,
        "call_id": str(read.pk),
        "attempt_id": str(receipt.attempt_id),
        "link_id": str(call.link_id),
        "operation": "FC-CIE-R",
        "request_key": digest(str(call.pk), "readback", "1"),
        "request_digest": read.request_digest,
        "business_effect_key": digest(call.business_effect_key, "readback", "1"),
    }
