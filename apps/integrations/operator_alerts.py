"""Platform operator alerts and the SERPRO platform hold (A11, AXRM-045).

An alert is one error-level Sentry event with a fixed fingerprint per alert code
(Sentry's own rule carries it to the operator) plus an automations-page row that
stays until an operator clears it. Both carry codes only. A SERPRO platform
denial sets the hold: every tenant's SERPRO dispatch is refused at admission
until `manage.py serpro_platform_hold --clear`, so the denial raises one alert,
never one per refused call.
"""

from datetime import datetime
from typing import Final

import sentry_sdk
from django.db import IntegrityError, transaction
from django.utils import timezone

from apps.integrations.platform_models import OperatorAlert, SerproPlatformHold
from apps.integrations.serpro.denials import DenialCause

SERPRO_ALERT_PREFIX: Final = "serpro_"
ALERT_LABELS: Final = {
    f"{SERPRO_ALERT_PREFIX}{DenialCause.CREDENCIAL_PLATAFORMA}": (
        "SERPRO suspenso: a Receita recusou as credenciais da plataforma. Nenhuma "
        "consulta ou emissão é enviada, em nenhum escritório, até a operação "
        "corrigir e liberar."
    ),
    f"{SERPRO_ALERT_PREFIX}{DenialCause.SERVICO_NAO_ELEGIVEL}": (
        "SERPRO suspenso: a Receita informou um serviço que não aceita procuração "
        "eletrônica. Nenhuma consulta ou emissão é enviada, em nenhum escritório, "
        "até a operação revisar o catálogo e liberar."
    ),
}
DEFAULT_ALERT_LABEL: Final = "Alerta da plataforma aguardando a operação."


def _report(code: str, detail_code: str) -> None:
    sentry_sdk.capture_message(
        f"operator_alert:{code}",
        level="error",
        fingerprint=["operator-alert", code],
        tags={"alert_code": code, "provider_code": detail_code},
    )


def raise_operator_alert(code: str, detail_code: str = "") -> OperatorAlert:
    """Open the one active alert for `code`; Sentry hears only of a new one."""
    try:
        with transaction.atomic():
            alert = OperatorAlert.objects.create(code=code, detail_code=detail_code)
    except IntegrityError:
        # The active alert for this code exists (`operatoralert_one_active`).
        return OperatorAlert.objects.get(code=code, cleared_at__isnull=True)
    transaction.on_commit(lambda: _report(code, detail_code))
    return alert


def active_alerts() -> list[tuple[OperatorAlert, str]]:
    """Every alert still waiting for an operator, oldest first, with its copy."""
    return [
        (alert, ALERT_LABELS.get(alert.code, DEFAULT_ALERT_LABEL))
        for alert in OperatorAlert.objects.filter(cleared_at__isnull=True).order_by(
            "raised_at", "pk"
        )
    ]


def serpro_held() -> bool:
    """Whether the platform hold refuses SERPRO dispatches for every tenant."""
    return SerproPlatformHold.objects.filter(pk=1, held_since__isnull=False).exists()


def hold_serpro(cause: str, provider_code: str, *, dispatched_at: datetime) -> None:
    """Hold SERPRO for every tenant and raise the alert for this cause.

    The first cause and code stay on the hold until it is lifted; each cause
    keeps its own alert. An operator who cleared this cause's alert after the
    403's dispatch start already acted on it: that 403 holds nothing (C2).
    """
    code = f"{SERPRO_ALERT_PREFIX}{cause}"
    with transaction.atomic():
        hold, _ = SerproPlatformHold.objects.select_for_update().get_or_create(pk=1)
        alerts = OperatorAlert.objects.filter(code=code, cleared_at__gt=dispatched_at)
        if alerts.exists():
            return
        if hold.held_since is None:
            hold.held_since = timezone.now()
            hold.cause = cause
            hold.provider_code = provider_code
            hold.save()
        raise_operator_alert(code, provider_code)


def clear_serpro_hold() -> int:
    """Operator command: lift the hold and clear the SERPRO alerts it raised."""
    now = timezone.now()
    with transaction.atomic():
        SerproPlatformHold.objects.filter(pk=1).update(held_since=None)
        return OperatorAlert.objects.filter(
            code__startswith=SERPRO_ALERT_PREFIX, cleared_at__isnull=True
        ).update(cleared_at=now)
