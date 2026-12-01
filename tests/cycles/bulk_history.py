"""Bulk-history helpers shared by the 22-05b witnesses (no assertions here).

From the pre-split tests/cycles/test_fiscal_manifestation_closed.py, which 22-04
trimmed to its propose cases: an older preview, frozen while its subject was still
eligible, queued as a confirmation would have queued it.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from django.utils import timezone

from apps.core.identifiers import uuid7
from apps.core.tenancy import tenant_context
from apps.cycles.bulk import (
    BulkItem,
    BulkItemState,
    BulkOperation,
    BulkOperationState,
)
from apps.cycles.bulk_contracts import digest

if TYPE_CHECKING:
    from uuid import UUID


def _as_eligible_before_this_part(
    operation: BulkOperation, subject: UUID
) -> BulkOperation:
    """Insert the preview an earlier run would have frozen, with the subject eligible.

    A preview's identity is immutable, so the older preview is its own frozen row.
    """
    pk = uuid7()
    snapshot = {
        **operation.snapshot_json,
        "operation_id": str(pk),
        "items": [
            {**row, "eligible": True, "reason": ""}
            if row["subject_ref"] == str(subject)
            else row
            for row in operation.snapshot_json["items"]
        ],
    }
    with tenant_context(operation.tenant_id):
        older = BulkOperation(
            pk=pk,
            tenant_id=operation.tenant_id,
            requested_by_id=operation.requested_by_id,
            kind=operation.kind,
            created_at=operation.created_at,
            valid_until=operation.valid_until,
            snapshot_json=snapshot,
            snapshot_digest=digest(snapshot),
            idempotency_key=digest([str(operation.tenant_id), str(pk)]),
        )
        older.save(force_insert=True)
        return BulkOperation.objects.get(pk=pk)


def _queued_before_this_part(operation: BulkOperation) -> None:
    """Queue every eligible frozen item as a confirmation of that preview would."""
    with tenant_context(operation.tenant_id):
        for position, row in enumerate(operation.snapshot_json["items"]):
            eligible = bool(row["eligible"])
            BulkItem.objects.create(
                tenant_id=operation.tenant_id,
                client_id=row["client_id"],
                operation=operation,
                subject_ref=row["subject_ref"],
                expected_version=row["expected_version"],
                effect_key=digest(
                    [
                        str(operation.tenant_id),
                        str(row["client_id"]),
                        str(operation.pk),
                        str(row["subject_ref"]),
                    ]
                ),
                position=position,
                state=BulkItemState.PENDING
                if eligible
                else BulkItemState.SKIPPED_INELIGIBLE,
                result_json={} if eligible else {"code": row["reason"]},
                finished_at=None if eligible else timezone.now(),
            )
        BulkOperation.objects.filter(pk=operation.pk).update(
            state=BulkOperationState.QUEUED,
            confirmed_at=timezone.now(),
            version=operation.version + 1,
        )
