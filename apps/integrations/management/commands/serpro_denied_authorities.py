"""List the client authorities a SERPRO 403 demoted, with the stored code (AXRM-045).

Read-only; it repairs nothing. Before AXRM-045 every 403 except code 016 was
stored as one generic code, so history cannot tell the causes apart: a listed
authority is restored only by staff declaring and verifying it again.
"""

from typing import Any

from django.core.management.base import BaseCommand

from apps.core.tenancy import tenant_context
from apps.integrations.authority import head_record
from apps.integrations.call_models import ProviderCall
from apps.integrations.models import AuthorityRecord, AuthorityStatus
from apps.integrations.serpro.denials import denial_cause
from apps.tenants.models import Tenant


class Command(BaseCommand):
    """One line per demoting revision; ids and codes only, never provider text."""

    def handle(self, *_args: Any, **_options: Any) -> None:  # noqa: ANN401
        """Walk every firm in its own tenant context and write nothing."""
        listed = 0
        # PLATFORM_QUERY_OK: the operator's read-only audit spans every firm.
        for tenant_id in Tenant.objects.order_by("pk").values_list("pk", flat=True):
            with tenant_context(tenant_id):
                # A provider-detected absence always names its refused call.
                records = AuthorityRecord.objects.filter(
                    status=AuthorityStatus.AUSENTE_DETECTADA
                ).order_by("created_at", "pk")
                codes = {
                    str(pk): code
                    for pk, code in ProviderCall.objects.filter(
                        pk__in=[record.source_call_ref for record in records]
                    ).values_list("pk", "provider_code")
                }
                for record in records:
                    code = codes[record.source_call_ref]
                    head = head_record(record.client_id, record.service)
                    current = head is not None and head.pk == record.pk
                    self.stdout.write(
                        f"tenant={tenant_id} client={record.client_id} "
                        f"service={record.service} call={record.source_call_ref} "
                        f"code={code} cause={denial_cause(code)} "
                        f"current={'sim' if current else 'nao'}"
                    )
                    listed += 1
        self.stdout.write(f"authorities_listed={listed}")
