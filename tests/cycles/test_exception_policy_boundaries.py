"""Independent certificate boundary and wrong-company security-waiver cases."""

from datetime import timedelta

import pytest

from apps.core.tenancy import tenant_context
from apps.cycles.models import Exception as CycleException
from apps.cycles.openers import CERTIFICATE_EXPIRING, evaluate_tenant_exceptions
from tests.cycles.cycle_fixtures import cycle_setup
from tests.cycles.test_exceptions import TODAY, _cycle

pytestmark = pytest.mark.django_db


def test_fresh_day_31_certificate_does_not_open_an_exception() -> None:
    setup = cycle_setup("day-31")
    with tenant_context(setup.tenant.pk):
        _cycle(setup)
        setup.client.certificate_expires_on = TODAY + timedelta(days=31)
        setup.client.save(update_fields=["certificate_expires_on"])
        assert not CycleException.objects.exists()
        evaluate_tenant_exceptions(setup.tenant, today=TODAY)
        assert not CycleException.objects.filter(
            reason_code=CERTIFICATE_EXPIRING
        ).exists()
