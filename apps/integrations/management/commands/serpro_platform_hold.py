"""Show or lift the SERPRO platform hold a platform denial set (AXRM-045, A11)."""

from argparse import ArgumentParser
from typing import Any

from django.core.management.base import BaseCommand

from apps.integrations.operator_alerts import active_alerts, clear_serpro_hold
from apps.integrations.platform_models import SerproPlatformHold


class Command(BaseCommand):
    """Codes and timestamps only; lifting is the operator's decision after a fix."""

    def add_arguments(self, parser: ArgumentParser) -> None:
        """`--clear` lifts the hold and clears the SERPRO alerts it raised."""
        parser.add_argument("--clear", action="store_true")

    def handle(self, *_args: Any, **options: Any) -> None:  # noqa: ANN401
        """Report the hold, or lift it; nothing here calls SERPRO."""
        if options["clear"]:
            cleared = clear_serpro_hold()
            self.stdout.write(f"serpro_hold=lifted; alerts_cleared={cleared}")
            return
        hold = SerproPlatformHold.objects.filter(pk=1).first()
        # Never held (no row yet), or lifted since.
        if hold is None or hold.held_since is None:
            self.stdout.write("serpro_hold=none")
        else:
            self.stdout.write(
                f"serpro_hold=held since={hold.held_since.isoformat()} "
                f"cause={hold.cause} code={hold.provider_code}"
            )
        for alert, _label in active_alerts():
            self.stdout.write(
                f"alert={alert.code} code={alert.detail_code} "
                f"since={alert.raised_at.isoformat()}"
            )
