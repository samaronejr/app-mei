"""Verified private recovery identity, beside the minimized independent journal."""

from __future__ import annotations

import hashlib
import json
from collections import defaultdict
from datetime import date
from typing import TYPE_CHECKING, Any
from uuid import UUID

from botocore.exceptions import BotoCoreError, ClientError
from django.core.files.storage import default_storage

from apps.accounts.models import User
from apps.clients.models import ClientCompany
from apps.core.tenancy import tenant_context
from apps.cycles.effects.build import NFE_KEY_LENGTH
from apps.cycles.effects.manifest import canonicalize
from apps.integrations import provider_journal
from apps.integrations.authority import client_owner
from apps.integrations.call_models import CallState, ProviderCall
from apps.integrations.ciencia_models import CienciaRecord
from apps.integrations.focus.adapter import request_digest
from apps.integrations.focus.capture_wire import digest
from apps.integrations.focus.ciencia_binding import registration_request
from apps.integrations.focus.ciencia_wire import Readback, readback
from apps.integrations.focus.ciencia_work import keep_confirmation, materialize
from apps.integrations.journal_schema import JournalError
from apps.integrations.transport_wire import XML_LIMIT
from apps.tenants.models import Membership, TenantRole

if TYPE_CHECKING:
    from apps.integrations.call_dispatch import Dispatch
    from apps.integrations.journal_schema import JournalRecord

FIELDS = frozenset(
    {
        "schema_version",
        "tenant_id",
        "client_id",
        "environment",
        "chave",
        "issued_on",
        "authorized_on",
        "date_basis",
        "annex_ii",
        "owner_ref",
        "engagement_ref",
        "proposal_ref",
        "cycle_ref",
        "fiscal_revision_ref",
        "registration_call_id",
        "record_id",
        "read_sequence",
        "call_id",
        "attempt_id",
        "link_id",
        "operation",
        "request_key",
        "request_digest",
        "business_effect_key",
    }
)


def object_path(receipt: JournalRecord) -> str:
    """Bind the private recovery object's path to its exact start receipt."""
    return (
        f"provider-recovery/ciencia/{receipt.tenant_id}/"
        f"{receipt.call_id}-{receipt.attempt_id}.json"
    )


def _prepare(receipt: JournalRecord) -> CienciaRecord:
    """Freeze the winning dispatch's approved target before any external I/O."""
    with tenant_context(receipt.tenant_id):
        ClientCompany.objects.select_for_update(no_key=True).get(pk=receipt.client_id)
        if receipt.operation == "FC-CIE-R":
            return CienciaRecord.objects.select_related("call").get(
                client_id=receipt.client_id, read_call_id=receipt.call_id
            )
        call = ProviderCall.objects.select_related(
            "proposal__cycle__engagement", "fiscal_revision__document"
        ).get(pk=receipt.call_id, client_id=receipt.client_id, operation="FC-CIE")
        proposal, revision = call.proposal, call.fiscal_revision
        if proposal is None or revision is None:
            raise JournalError
        frozen = json.loads(bytes(proposal.manifest_bytes))
        details = next(
            row
            for row in frozen["payload"]["document_details"]
            if row["chave"] == revision.document.document_key
        )
        cycle = proposal.cycle
        if cycle.engagement.responsible_id is None:
            raise JournalError
        record, _created = CienciaRecord.objects.get_or_create(
            tenant_id=receipt.tenant_id,
            client_id=receipt.client_id,
            environment=receipt.environment,
            document_key=revision.document.document_key,
            defaults={
                "call": call,
                "proposal_ref": proposal.pk,
                "cycle_ref": cycle.pk,
                "fiscal_revision_ref": revision.pk,
                "engagement_ref": cycle.engagement_id,
                "owner_id": cycle.engagement.responsible_id,
                "issued_on": date.fromisoformat(details["date"]),
                "authorized_on": (
                    date.fromisoformat(details["authorized_on"])
                    if details["authorized_on"]
                    else None
                ),
                "annex_ii": frozen["payload"]["conclusive_manifestation_annex_ii"],
            },
        )
        if record.call_id != receipt.call_id:
            raise JournalError
        record.call = call
        return record


def _payload(record: CienciaRecord, receipt: JournalRecord) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "tenant_id": str(receipt.tenant_id),
        "client_id": str(receipt.client_id),
        "environment": record.environment,
        "chave": record.document_key,
        "issued_on": record.issued_on.isoformat(),
        "authorized_on": (
            record.authorized_on.isoformat() if record.authorized_on else None
        ),
        "date_basis": "authorization_date" if record.authorized_on else "issue_date",
        "annex_ii": record.annex_ii,
        "owner_ref": str(record.owner_id),
        "engagement_ref": str(record.engagement_ref),
        "proposal_ref": str(record.proposal_ref),
        "cycle_ref": str(record.cycle_ref),
        "fiscal_revision_ref": str(record.fiscal_revision_ref),
        "registration_call_id": str(record.call_id),
        "record_id": str(record.pk),
        "read_sequence": record.read_sequence,
        "call_id": str(receipt.call_id),
        "attempt_id": str(receipt.attempt_id),
        "link_id": str(receipt.link_id),
        "operation": receipt.operation,
        "request_key": receipt.request_key,
        "request_digest": receipt.request_digest,
        "business_effect_key": receipt.business_effect_key,
    }


def _validate_target(data: dict[str, Any], receipt: JournalRecord) -> None:
    """Bind the protected key to the exact journaled request and permanent effect."""
    if (
        not isinstance(data["chave"], str)
        or len(data["chave"]) != NFE_KEY_LENGTH
        or not data["chave"].isascii()
        or not data["chave"].isalnum()
    ):
        raise JournalError
    effect = hashlib.sha256(
        canonicalize(
            [
                str(receipt.tenant_id),
                str(receipt.client_id),
                receipt.environment,
                "ciencia",
                data["chave"],
            ]
        )
    ).hexdigest()
    if receipt.operation == "FC-CIE":
        if (
            data["registration_call_id"] != str(receipt.call_id)
            or receipt.request_digest
            != request_digest(registration_request(data["chave"]))
            or receipt.business_effect_key != effect
        ):
            raise JournalError
    elif (
        data["read_sequence"] < 1
        or receipt.business_effect_key
        != digest(effect, "readback", str(data["read_sequence"]))
        or receipt.request_key
        != digest(data["registration_call_id"], "readback", str(data["read_sequence"]))
    ):
        raise JournalError


def _decode(raw: bytes, receipt: JournalRecord) -> dict[str, Any]:
    try:
        if (
            receipt.provider != "focus"
            or receipt.operation not in {"FC-CIE", "FC-CIE-R"}
            or receipt.operation_revision != "v1"
        ):
            raise JournalError
        data = json.loads(raw)
        if not isinstance(data, dict) or set(data) != FIELDS:
            raise JournalError
        expected = {
            "schema_version": 1,
            "tenant_id": str(receipt.tenant_id),
            "client_id": str(receipt.client_id),
            "environment": receipt.environment,
            "call_id": str(receipt.call_id),
            "attempt_id": str(receipt.attempt_id),
            "link_id": str(receipt.link_id),
            "operation": receipt.operation,
            "request_key": receipt.request_key,
            "request_digest": receipt.request_digest,
            "business_effect_key": receipt.business_effect_key,
        }
        if any(data[key] != value for key, value in expected.items()):
            raise JournalError
        for key in (
            "owner_ref",
            "engagement_ref",
            "proposal_ref",
            "cycle_ref",
            "fiscal_revision_ref",
            "registration_call_id",
            "record_id",
        ):
            if not isinstance(data[key], str) or str(UUID(data[key])) != data[key]:
                raise JournalError
        if (
            type(data["schema_version"]) is not int
            or type(data["annex_ii"]) is not bool
            or type(data["read_sequence"]) is not int
            or data["read_sequence"] < 0
        ):
            raise JournalError
        date.fromisoformat(data["issued_on"])
        if data["authorized_on"] is not None:
            date.fromisoformat(data["authorized_on"])
        basis = "authorization_date" if data["authorized_on"] else "issue_date"
        if data["date_basis"] != basis:
            raise JournalError
        _validate_target(data, receipt)
    except (ValueError, TypeError, KeyError):
        raise JournalError from None
    return data


def before_io(dispatch: Dispatch) -> None:
    """Write and read-verify identity before begin_io can issue a wire permit."""
    record = _prepare(dispatch.receipt)
    raw = json.dumps(_payload(record, dispatch.receipt), sort_keys=True).encode()
    _decode(raw, dispatch.receipt)
    provider_journal.save_protected(object_path(dispatch.receipt), raw)


def _read_proof(receipt: JournalRecord, data: dict[str, Any]) -> date | None:
    """Recover the already-attributed read's date without making a provider request."""
    result = receipt.result
    if result is None or result.state != CallState.SUCCESS:
        return None
    path = f"capture-pages/{receipt.tenant_id.hex}/{receipt.call_id.hex}.json"
    try:
        with default_storage.open(path, "rb") as stored:
            raw = stored.read(XML_LIMIT + 1)
        if (
            len(raw) > XML_LIMIT
            or hashlib.sha256(raw).hexdigest() != result.response_digest
        ):
            raise JournalError
        with tenant_context(receipt.tenant_id):
            client = ClientCompany.objects.get(pk=receipt.client_id)
            recipient = client.cnpj
        return readback(raw, chave=data["chave"], recipient=recipient).authorized_on
    except (OSError, BotoCoreError, ClientError, ValueError):
        raise JournalError from None


def _recovery_attempts(
    records: list[JournalRecord],
) -> list[tuple[JournalRecord, dict[str, Any]]]:
    grouped: dict[UUID, list[JournalRecord]] = defaultdict(list)
    for receipt in records:
        if receipt.operation in {"FC-CIE", "FC-CIE-R"}:
            grouped[receipt.call_id].append(receipt)
    recovered: list[tuple[JournalRecord, dict[str, Any]]] = []
    for rows in grouped.values():
        starts = [row for row in rows if row.result is None]
        for start in starts:
            _decode(provider_journal.read_protected(object_path(start)), start)
        latest = max(starts, key=lambda row: (row.attempt_number, row.fence))
        result = next(
            (
                row
                for row in rows
                if row.attempt_id == latest.attempt_id and row.result is not None
            ),
            latest,
        )
        data = _decode(provider_journal.read_protected(object_path(latest)), latest)
        recovered.append((result, data))
    return sorted(
        recovered, key=lambda row: (row[0].operation != "FC-CIE", row[0].occurred_at)
    )


def _recover_call(
    receipt: JournalRecord, data: dict[str, Any], *, latest_read: bool
) -> None:
    authorized_on = (
        _read_proof(receipt, data) if receipt.operation == "FC-CIE-R" else None
    )
    success = receipt.result is not None and receipt.result.state == CallState.SUCCESS
    with tenant_context(receipt.tenant_id):
        client = ClientCompany.objects.select_for_update(no_key=True).get(
            pk=receipt.client_id
        )
        subject = User.objects.filter(pk=data["owner_ref"], is_active=True).first()
        membership = (
            Membership.objects.for_user(subject)
            .select_related("user")
            .filter(
                client__isnull=True,
                tenant_id=receipt.tenant_id,
                user_id=data["owner_ref"],
                is_active=True,
            )
            .first()
            if subject is not None
            else None
        )
        owner = membership.user if membership is not None else client_owner(client)
        if owner is None:
            raise JournalError
        original = ProviderCall.objects.get(
            pk=data["registration_call_id"],
            client=client,
            environment=receipt.environment,
            operation="FC-CIE",
        )
        record, _created = CienciaRecord.objects.get_or_create(
            client=client,
            environment=receipt.environment,
            document_key=data["chave"],
            defaults={
                "id": UUID(data["record_id"]),
                "tenant_id": receipt.tenant_id,
                "call": original,
                TenantRole.OWNER.value: owner,
                "proposal_ref": UUID(data["proposal_ref"]),
                "cycle_ref": UUID(data["cycle_ref"]),
                "fiscal_revision_ref": UUID(data["fiscal_revision_ref"]),
                "engagement_ref": UUID(data["engagement_ref"]),
                "issued_on": date.fromisoformat(data["issued_on"]),
                "authorized_on": (
                    date.fromisoformat(data["authorized_on"])
                    if data["authorized_on"]
                    else None
                ),
                "annex_ii": data["annex_ii"],
            },
        )
        if (
            record.pk != UUID(data["record_id"])
            or record.call_id != original.pk
            or record.proposal_ref != UUID(data["proposal_ref"])
            or record.cycle_ref != UUID(data["cycle_ref"])
            or record.fiscal_revision_ref != UUID(data["fiscal_revision_ref"])
            or record.engagement_ref != UUID(data["engagement_ref"])
            or record.issued_on != date.fromisoformat(data["issued_on"])
            or record.annex_ii != data["annex_ii"]
        ):
            raise JournalError
        record.recovered = True
        call = ProviderCall.objects.get(pk=receipt.call_id, client=client)
        if receipt.operation == "FC-CIE-R":
            if not latest_read or data["read_sequence"] < record.read_sequence:
                return
            record.read_call = call
            record.read_sequence = data["read_sequence"]
        elif success:
            record.confirmed_at = record.confirmed_at or receipt.occurred_at
        record.save()
        if record.confirmed_at is not None:
            materialize(record)
    if receipt.operation == "FC-CIE-R" and success:
        keep_confirmation(
            receipt.tenant_id,
            UUID(data["registration_call_id"]),
            receipt.call_id,
            Readback(authorized_on),
        )


def recover(records: list[JournalRecord]) -> None:
    """Rebuild domain identity after protocol replay, with providers still paused."""
    attempts = _recovery_attempts(records)
    latest_reads: dict[tuple[UUID, str], int] = {}
    # Even a reset displaces earlier successes, regardless of receipt times.
    for receipt, data in attempts:
        if receipt.operation == "FC-CIE-R":
            registration = (receipt.tenant_id, data["registration_call_id"])
            latest_reads[registration] = max(
                latest_reads.get(registration, 0), data["read_sequence"]
            )
    for receipt, data in attempts:
        _recover_call(
            receipt,
            data,
            latest_read=data["read_sequence"]
            == latest_reads.get((receipt.tenant_id, data["registration_call_id"]), 0),
        )
