"""Hourly platform capture; each stream owns its short database phases."""

from celery import Task, shared_task
from django.conf import settings
from django.db.models import Exists, OuterRef, Q

from apps.core.flags import tenant_has
from apps.core.tasks import PlatformTask, assert_no_transaction
from apps.core.tenancy import tenant_context
from apps.delivery.models import AutomationPause
from apps.integrations.call_models import CallState, ProviderCall
from apps.integrations.ciencia_models import CienciaRecord
from apps.integrations.focus.capture import sweep
from apps.integrations.focus.ciencia import process_registration, reconcile_ciencia

DISPATCH_LIMIT = 100


@shared_task(base=PlatformTask, bind=True)
def capture_documents(_task: Task) -> int:
    """Visit enabled tenants fairly; capture refuses every closed control."""
    return sweep()


@shared_task(base=PlatformTask, bind=True)
def dispatch_ciencia(_task: Task) -> int:
    """Visit only persisted approved calls; never expand a batch from live documents."""
    assert_no_transaction()
    if settings.PROVIDERS_PAUSED or settings.FOCUS_PAUSED:
        return 0
    visited = 0
    for tenant_id in PlatformTask.tenant_ids():
        with tenant_context(tenant_id):
            if not tenant_has(tenant_id, "document_capture"):
                continue
            if AutomationPause.objects.filter(paused=True).exists():
                continue
            records = CienciaRecord.objects.filter(call_id=OuterRef("pk"))
            confirmed = records.filter(
                Q(verified_at__isnull=False) | Q(resolution__isnull=False)
            )
            pending = list(
                ProviderCall.objects.filter(
                    operation="FC-CIE",
                    state__in=(
                        CallState.QUEUED,
                        CallState.RESERVED,
                        CallState.CLAIMED,
                        CallState.STARTED,
                        CallState.SUCCESS,
                        CallState.UNCERTAIN,
                    ),
                )
                .annotate(
                    has_recovery=Exists(records),
                    read_verified=Exists(confirmed),
                )
                .filter(
                    Q(proposal__isnull=False, fiscal_revision__isnull=False)
                    | Q(has_recovery=True)
                )
                .exclude(state=CallState.UNCERTAIN, has_recovery=False)
                .filter(read_verified=False)
                .order_by("created_at", "pk")
                .values_list("pk", "state")[:DISPATCH_LIMIT]
            )
        for call_id, state in pending:
            if state == CallState.UNCERTAIN:
                reconcile_ciencia(tenant_id, call_id)
            else:
                process_registration(tenant_id, call_id)
            visited += 1
    return visited
