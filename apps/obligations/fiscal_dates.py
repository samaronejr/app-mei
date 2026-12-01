"""Calendar bounds shared by exact Ciencia approval and its owned follow-up.

One decoder reads a provenance's authorization day for the date projection, the
same-version register decision and the pending-day comparison (ruling R3).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

if TYPE_CHECKING:
    from apps.obligations.models import FiscalDocument

CIENCIA_DAYS = 10
CONCLUSIVE_DAYS = 90
ANNEX_II_DAYS = 10
FISCAL_TIMEZONE = ZoneInfo("America/Sao_Paulo")


def conclusive_deadline(authorized_on: date) -> date:
    """SINIEF 07/05 cl. 15-C, amended by 14/26: ninety days from authorization."""
    return authorized_on + timedelta(days=CONCLUSIVE_DAYS)


@dataclass(frozen=True, slots=True)
class AuthorizationDay:
    """Stored or offered authorization evidence: absent, a usable day, or unusable."""

    day: date | None = None
    usable: bool = True


def authorization_day(provenance: object) -> AuthorizationDay:
    """Read `authorized_on` the one way every reader must (ruling R3).

    Only a missing key or JSON null inside an object is absent. Anything else must
    be a real civil day spelled exactly `YYYY-MM-DD` from which the general
    deadline can still be computed; other spellings or types, and provenance that
    is not an object, are unusable evidence, never absence.
    """
    if not isinstance(provenance, dict):
        return AuthorizationDay(usable=False)
    raw = provenance.get("authorized_on")
    if raw is None:
        return AuthorizationDay()
    try:
        day = date.fromisoformat(raw)
    except (TypeError, ValueError):
        return AuthorizationDay(usable=False)
    if day.isoformat() != raw or not CienciaDates(None, day).computable:
        return AuthorizationDay(usable=False)
    return AuthorizationDay(day)


@dataclass(frozen=True, slots=True)
class CienciaDates:
    """Use issue date conservatively until authorization has been verified."""

    issue_date: date | None
    authorized_on: date | None = None
    annex_ii: bool = False

    @classmethod
    def from_document(cls, document: FiscalDocument) -> CienciaDates | None:
        """Read the locked projection and provenance; None when no date is usable.

        Unusable stored authorization evidence makes the projection unavailable even
        beside a good issue date; only a genuinely absent day falls back to the
        labelled issue date. Callers fail closed on None.
        """
        revision = document.current_revision
        evidence = authorization_day(revision.provenance if revision else {})
        if not evidence.usable or (evidence.day or document.issue_date) is None:
            return None
        dates = cls(document.issue_date, evidence.day)
        return dates if dates.computable else None

    @property
    def computable(self) -> bool:
        """Whether the basis still yields its general deadline on the calendar.

        Ninety days is the farthest date derived from the basis, so the admission
        end and the Annex II deadline exist whenever the general deadline does.
        """
        return self.basis_date <= date.max - timedelta(days=CONCLUSIVE_DAYS)

    @property
    def basis_date(self) -> date:
        """Authorization controls; the earlier issue date is the labelled substitute."""
        basis = self.authorized_on or self.issue_date
        if basis is None:
            msg = "CienciaDates needs an authorization or an issue date."
            raise ValueError(msg)
        return basis

    @property
    def deadline_basis(self) -> str:
        """Keep a conservative warning distinct from a known authorization."""
        return "authorization" if self.authorized_on else "issue_date"

    @property
    def admission_deadline(self) -> date:
        """The tenth following local calendar day is the last admissible day."""
        return self.basis_date + timedelta(days=CIENCIA_DAYS)

    @property
    def admission_end(self) -> datetime:
        """Admission ends at the exclusive midnight after the last admissible day."""
        return datetime.combine(
            self.admission_deadline + timedelta(days=1), time.min, FISCAL_TIMEZONE
        )

    @property
    def general_deadline(self) -> date:
        """The general conclusive-event date also controls confirmation by silence."""
        return conclusive_deadline(self.basis_date)

    @property
    def deadline(self) -> date:
        """An explicit Annex II classification uses the shortest possible warning."""
        return (
            self.basis_date + timedelta(days=ANNEX_II_DAYS)
            if self.annex_ii
            else self.general_deadline
        )

    @property
    def deadline_rule(self) -> str:
        """Expose which rule produced the owned work's date."""
        return "annex_ii_minimum" if self.annex_ii else "general_90_days"
