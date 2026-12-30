"""Pin that opening a bearer-credential link never spends the credential."""

from http import HTTPStatus

import pytest
from allauth.account.models import EmailAddress
from django.test import Client
from django.urls import reverse
from pytest_django.fixtures import SettingsWrapper

from apps.accounts.models import User
from apps.clients.models import ClientCompany
from apps.core.tenancy import tenant_context
from apps.tenants.models import Invite, Membership, Tenant, TenantRole


@pytest.fixture(autouse=True)
def _hosts(settings: SettingsWrapper) -> None:
    settings.ALLOWED_HOSTS = ["testserver", ".localhost", "localhost"]


def _email_address(user: User, *, verified: bool) -> EmailAddress:
    return EmailAddress.objects.create(
        user=user,
        email=user.email,
        verified=verified,
        primary=True,
    )


@pytest.mark.django_db(transaction=True)
def test_get_does_not_consume_firm_or_portal_invitations() -> None:
    tenant = Tenant.objects.create(name="Alpha Contabilidade", slug="alpha")
    with tenant_context(tenant.pk):
        # ALL_OBJECTS_OK: fixture seeding under an established tenant context.
        company = ClientCompany.all_objects.create(
            tenant=tenant,
            legal_name="PADARIA ALPHA",
            cnpj="11222333000181",
            is_mei=True,
        )

    firm_user = User.objects.create_user(email="firm@alpha.example")
    portal_user = User.objects.create_user(email="portal@alpha.example")
    _email_address(firm_user, verified=True)
    _email_address(portal_user, verified=True)
    firm_invite, firm_token = Invite.issue(
        tenant=tenant,
        email=firm_user.email,
        role=TenantRole.STAFF_ACCOUNTANT,
    )
    portal_invite, portal_token = Invite.issue(
        tenant=tenant,
        client=company,
        email=portal_user.email,
        role=TenantRole.CLIENT_OWNER,
    )

    firm_browser = Client()
    firm_browser.force_login(firm_user)
    firm_response = firm_browser.get(reverse("invite-accept", args=[firm_token]))

    portal_browser = Client()
    portal_browser.force_login(portal_user)
    portal_response = portal_browser.get(
        reverse(
            "portal-invite-accept",
            args=[portal_token],
            urlconf="apps.portal.urls",
        ),
        headers={"host": "alpha-portal.localhost"},
    )

    assert firm_response.status_code == HTTPStatus.OK
    assert portal_response.status_code == HTTPStatus.OK
    for invite in (firm_invite, portal_invite):
        invite.refresh_from_db()
        assert invite.accepted_at is None
        assert invite.revoked_at is None
    assert not Membership.objects.exists()
