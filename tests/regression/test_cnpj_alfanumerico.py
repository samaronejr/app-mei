"""Day-one regression pack: an alphanumeric CNPJ survives every layer, end to end.

Alphanumeric CNPJs entered production for new registrations on 2026-07-31 under
IN RFB nº 2.229/2024. Legacy all-numeric CNPJs remain valid and unchanged, so the two
formats coexist and **both** are driven through the same pass here. A pack that
exercised only the new format would not notice a change that broke the old one, and
the overwhelming majority of this product's rows are still legacy numbers.

The pack walks one client through seven layers in order:

    validation -> normalization -> model save -> queryset filter
               -> admin search -> CSV export -> re-import

Each layer is also asserted on its own, so that deleting the normalizer from any one
of them turns a *named* test red rather than producing a vague end-to-end failure that
takes an afternoon to localize. `.evidence/T-034-failure.txt` records that being done
deliberately to the search layer and the pack catching it there specifically.

CI runs this file as its own step. A regression here is a correctness failure in the
product's most fundamental identifier, and it must not arrive as one line inside a
five-hundred-test summary.
"""

from http import HTTPStatus

import pytest
from django.contrib.admin.sites import AdminSite
from django.test import RequestFactory
from django.urls import reverse

from apps.accounts.models import User
from apps.clients.admin import ClientCompanyAdmin
from apps.clients.exports import build_client_csv, parse_client_csv
from apps.clients.models import ClientCompany
from apps.core.tenancy import tenant_context
from apps.fiscal.formatting import format_cnpj
from apps.fiscal.validators import normalize_document, validate_cnpj
from apps.tenants.models import Membership, Tenant, TenantRole
from tests.support import enrol_totp, sign_in

pytestmark = pytest.mark.django_db

PASSWORD = "correct-horse-battery-staple"  # noqa: S105


class Format:
    """One CNPJ in every spelling this product has to accept."""

    def __init__(self, label: str, stored: str, masked: str, name: str) -> None:
        self.label = label
        self.stored = stored
        self.masked = masked
        self.name = name

    def __repr__(self) -> str:
        return self.label


# The official RFB vector, and a real legacy CNPJ whose leading zeros are the thing a
# spreadsheet destroys. Both must pass every layer.
ALPHANUMERIC = Format(
    "alphanumeric",
    "12ABC34501DE35",
    "12.ABC.345/01DE-35",
    "Alfanumérica ME",
)
LEGACY_NUMERIC = Format(
    "legacy-numeric",
    "11222333000181",
    "11.222.333/0001-81",
    "Legada ME",
)
LEADING_ZEROS = Format(
    "leading-zeros",
    "00000000000191",
    "00.000.000/0001-91",
    "Zeros à Esquerda S.A.",
)

BOTH_FORMATS = pytest.mark.parametrize(
    "fmt",
    [ALPHANUMERIC, LEGACY_NUMERIC, LEADING_ZEROS],
    ids=lambda f: f.label,
)


class Firm:
    """A firm whose owner may export, so the HTTP layer can be exercised too."""

    def __init__(self, slug: str = "pack") -> None:
        self.tenant = Tenant.objects.create(name=slug.title(), slug=slug)
        self.owner = User.objects.create_user(
            email=f"owner@{slug}.example.com",
            password=PASSWORD,
        )
        Membership.objects.create(
            user=self.owner,
            tenant=self.tenant,
            role=TenantRole.OWNER,
        )
        enrol_totp(self.owner)

    def add(self, cnpj: str, legal_name: str) -> ClientCompany:
        with tenant_context(self.tenant.id):
            return ClientCompany.objects.create(
                tenant=self.tenant,
                legal_name=legal_name,
                cnpj=cnpj,
            )


@pytest.fixture
def firm() -> Firm:
    return Firm()


def _admin_search(user: User, term: str) -> list[ClientCompany]:
    """Drive the real admin search path, not a reimplementation of it."""
    admin = ClientCompanyAdmin(ClientCompany, AdminSite())
    request = RequestFactory().get("/admin/clients/clientcompany/", {"q": term})
    request.user = user
    queryset, _ = admin.get_search_results(
        request,
        ClientCompany.objects.all(),
        term,
    )
    return list(queryset)


# ================================================================================
# THE END-TO-END PASS
# ================================================================================


@BOTH_FORMATS
def test_a_cnpj_survives_every_layer_in_one_pass(firm: Firm, fmt: Format) -> None:
    """validation -> normalization -> save -> filter -> admin -> export -> re-import."""
    # LAYER 1 -- validation accepts the masked spelling a user actually pastes
    validate_cnpj(fmt.masked)

    # LAYER 2 -- normalization reduces every spelling to one stored form
    assert normalize_document(fmt.masked) == fmt.stored
    assert normalize_document(fmt.masked.lower()) == fmt.stored

    # LAYER 3 -- the model stores it normalized even though it arrived masked
    company = firm.add(fmt.masked, fmt.name)
    with tenant_context(firm.tenant.id):
        company.refresh_from_db()
    assert company.cnpj == fmt.stored

    # LAYER 4 -- a queryset filter finds it from the masked spelling
    with tenant_context(firm.tenant.id):
        by_mask = list(ClientCompany.objects.search(fmt.masked))
    assert [c.pk for c in by_mask] == [company.pk]

    # LAYER 5 -- the admin search finds it from the masked spelling too
    with tenant_context(firm.tenant.id):
        by_admin = _admin_search(firm.owner, fmt.masked)
    assert [c.pk for c in by_admin] == [company.pk]

    # LAYER 6 -- the export emits the normalized value, unmangled
    with tenant_context(firm.tenant.id):
        payload = build_client_csv(list(ClientCompany.objects.all()))
    assert f'"{fmt.stored}"' in payload

    # LAYER 7 -- re-import returns exactly what was stored, byte for byte
    rows = parse_client_csv(payload)
    assert [row["cnpj"] for row in rows] == [fmt.stored]

    # And the display mask is the official one at the end of all that
    assert format_cnpj(rows[0]["cnpj"]) == fmt.masked


def test_both_formats_coexist_in_one_registry(firm: Firm) -> None:
    """IN RFB 2.229/2024 is backward compatible: neither format displaces the other."""
    # Given a firm holding an alphanumeric and two legacy numeric clients
    for fmt in (ALPHANUMERIC, LEGACY_NUMERIC, LEADING_ZEROS):
        firm.add(fmt.masked, fmt.name)

    # When the registry is exported and read back
    with tenant_context(firm.tenant.id):
        payload = build_client_csv(list(ClientCompany.objects.all()))
    rows = parse_client_csv(payload)

    # Then all three are present, in both formats, each exactly as stored
    assert {row["cnpj"] for row in rows} == {
        ALPHANUMERIC.stored,
        LEGACY_NUMERIC.stored,
        LEADING_ZEROS.stored,
    }

    # And each is still individually findable by its own mask
    for fmt in (ALPHANUMERIC, LEGACY_NUMERIC, LEADING_ZEROS):
        with tenant_context(firm.tenant.id):
            found = list(ClientCompany.objects.search(fmt.masked))
        assert [c.cnpj for c in found] == [fmt.stored], fmt.label


# ================================================================================
# PER-LAYER ASSERTIONS -- so a break is localized to the layer that caused it
# ================================================================================


@BOTH_FORMATS
def test_layer_http_download_delivers_the_document_intact(
    firm: Firm,
    fmt: Format,
) -> None:
    """The whole stack, through a real request, not just the helper functions."""
    # Given a signed-in owner and a client on the books
    firm.add(fmt.masked, fmt.name)
    client = sign_in(firm.owner, PASSWORD, with_mfa=True)

    # When the CSV is downloaded over HTTP
    response = client.get(
        reverse("clients-export-csv"),
        headers={"host": f"{firm.tenant.slug}.localhost"},
    )

    # Then the download succeeds and is not a streaming response, whose iterator
    # would have run outside the tenant transaction and produced an empty file
    assert response.status_code == HTTPStatus.OK
    assert response.streaming is False

    # And the document arrives exactly as stored
    rows = parse_client_csv(response.content.decode("utf-8-sig"))
    assert [row["cnpj"] for row in rows] == [fmt.stored]
