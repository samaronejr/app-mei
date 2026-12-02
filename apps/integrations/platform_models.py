"""Platform rows without tenant data: operator alerts and the SERPRO hold (A11).

Neither table is tenant-scoped, and app_portal is granted only named tables
(roles.sql), so the portal reads neither. Both keep codes and timestamps only,
never provider text.
"""

from typing import ClassVar

from django.db import models
from django.db.models import Q
from django.utils import timezone


class OperatorAlert(models.Model):
    """One platform alert that stays on the automations page until cleared."""

    code = models.CharField(max_length=48)
    detail_code = models.CharField(max_length=64, blank=True, default="")
    raised_at = models.DateTimeField(default=timezone.now)
    cleared_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        """One active alert per code; codes only."""

        constraints: ClassVar[list[models.BaseConstraint]] = [
            models.UniqueConstraint(
                fields=("code",),
                condition=Q(cleared_at__isnull=True),
                name="operatoralert_one_active",
            ),
            models.CheckConstraint(
                condition=Q(code__regex=r"^[a-z0-9_]{1,48}$")
                & Q(detail_code__regex=r"^[A-Za-z0-9_.-]{0,64}$"),
                name="operatoralert_codes_only",
            ),
        ]

    def __str__(self) -> str:
        """Name the alert code, never any tenant content."""
        return f"Operator alert {self.code}"


class SerproPlatformHold(models.Model):
    """Platform singleton read at admission, in the manner of the execution epoch."""

    id = models.PositiveSmallIntegerField(primary_key=True, default=1)
    held_since = models.DateTimeField(null=True, blank=True)
    cause = models.CharField(max_length=32, blank=True, default="")
    provider_code = models.CharField(max_length=64, blank=True, default="")

    class Meta:
        """A single row for the whole platform."""

        constraints: ClassVar[list[models.BaseConstraint]] = [
            models.CheckConstraint(condition=Q(id=1), name="serpro_hold_one"),
        ]

    def __str__(self) -> str:
        """Say whether SERPRO is held, never any tenant content."""
        return f"SERPRO hold since {self.held_since}" if self.held_since else "SERPRO"
