import html
import re
from http import HTTPStatus
from typing import TYPE_CHECKING, Final

import pytest
from django.template import Context, Template
from django.test import Client
from django.urls import reverse
from pytest_django.fixtures import SettingsWrapper

from apps.accounts import forms as accounts_forms
from apps.accounts.models import User
from apps.clients.models import ClientStatus, GovBrTrustLevel, OnboardingStatus
from apps.core.templatetags import ptbr
from apps.obligations.models import ObligationStatus
from apps.tenants.models import Invite, TenantRole
from tests.support import enrol_totp
from tests.ui.factories import Firm, add_member, make_firm

if TYPE_CHECKING:
    from django.test.client import _MonkeyPatchedWSGIResponse

FILTER_CASES: Final[tuple[tuple[str, str, str], ...]] = (
    ("papel", TenantRole.OWNER.value, "Proprietário"),
    ("papel", TenantRole.STAFF_ACCOUNTANT.value, "Contador"),
    (
        "papel",
        TenantRole.OPERATIONS_ADMIN.value,
        "Administrador de operações",
    ),
    ("papel", TenantRole.CLIENT_OWNER.value, "Titular do MEI"),
    (
        "papel",
        TenantRole.CLIENT_COLLABORATOR.value,
        "Colaborador do MEI",
    ),
    ("situacao_cliente", ClientStatus.ONBOARDING.value, "Em onboarding"),
    ("situacao_cliente", ClientStatus.ACTIVE.value, "Ativo"),
    ("situacao_cliente", ClientStatus.SUSPENDED.value, "Suspenso"),
    ("situacao_cliente", ClientStatus.CLOSED.value, "Encerrado"),
    (
        "situacao_obrigacao",
        ObligationStatus.SCHEDULED.value,
        "Programada",
    ),
    ("situacao_obrigacao", ObligationStatus.DUE.value, "A pagar"),
    ("situacao_obrigacao", ObligationStatus.PAID.value, "Paga"),
    ("situacao_obrigacao", ObligationStatus.OVERDUE.value, "Em atraso"),
    ("situacao_obrigacao", ObligationStatus.WAIVED.value, "Dispensada"),
    ("situacao_onboarding", OnboardingStatus.PENDING.value, "Pendente"),
    ("situacao_onboarding", OnboardingStatus.BLOCKED.value, "Travado"),
    ("situacao_onboarding", OnboardingStatus.DONE.value, "Concluído"),
    (
        "situacao_onboarding",
        OnboardingStatus.NOT_APPLICABLE.value,
        "Não se aplica",
    ),
    ("nivel_govbr", GovBrTrustLevel.UNKNOWN.value, "Não informado"),
    ("nivel_govbr", GovBrTrustLevel.BRONZE.value, "Bronze"),
    ("nivel_govbr", GovBrTrustLevel.PRATA.value, "Prata"),
    ("nivel_govbr", GovBrTrustLevel.OURO.value, "Ouro"),
)


def test_the_recorded_tier_never_reads_as_the_word_for_an_unmapped_value() -> None:
    """`Não informado` and `Desconhecido` must stay two different sentences.

    UNKNOWN is a real, default, extremely common state -- `GovBrTrustLevel`'s docstring
    calls it "nobody has asked". `Desconhecido` is what every filter in this family
    renders for a value NO map knows, which is a defect. Collapsing the two would hide
    the second inside the first on the one card where both could appear.
    """
    recorded = ptbr.register.filters["nivel_govbr"](GovBrTrustLevel.UNKNOWN.value)
    unmapped = ptbr.register.filters["nivel_govbr"]("tier_that_does_not_exist")

    assert recorded != unmapped, (
        f"a recorded-but-unasked gov.br tier and a value no map knows both render "
        f"{recorded!r}, so an unmapped member is indistinguishable from the default"
    )
    assert unmapped == "Desconhecido", unmapped


@pytest.mark.parametrize(("filter_name", "value", "expected"), FILTER_CASES)
def test_each_filter_renders_the_approved_word(
    filter_name: str,
    value: str,
    expected: str,
) -> None:
    assert ptbr.register.filters[filter_name](value) == expected


@pytest.mark.parametrize(
    "filter_name",
    [
        "papel",
        "situacao_cliente",
        "situacao_obrigacao",
        "situacao_onboarding",
        "nivel_govbr",
    ],
)
def test_unmapped_values_render_desconhecido_without_disclosing_the_raw_value(
    filter_name: str,
) -> None:
    raw_value = "internal_future_value"
    rendered = ptbr.register.filters[filter_name](raw_value)

    assert rendered == "Desconhecido"
    assert raw_value not in rendered


def test_the_filters_are_available_to_templates() -> None:
    planted = (
        "{% load ptbr %}"
        "{{ role|papel }}|"
        "{{ client|situacao_cliente }}|"
        "{{ obligation|situacao_obrigacao }}|"
        "{{ onboarding|situacao_onboarding }}"
    )
    rendered = Template(planted).render(
        Context(
            {
                "role": TenantRole.OWNER.value,
                "client": ClientStatus.ACTIVE.value,
                "obligation": ObligationStatus.DUE.value,
                "onboarding": OnboardingStatus.BLOCKED.value,
            }
        )
    )

    assert rendered == "Proprietário|Ativo|A pagar|Travado"


# ---------------------------------------------------- the five reader-facing surfaces
#
# The filters above are a mechanism. Everything below is asserted on a RENDER, because
# a mechanism nobody calls translates nothing. Five surfaces name a `TenantRole` to a
# reader and each one reaches the word by a different route, which is why one fix could
# not cover them: two `team.html` cells and one `invite_confirm.html` paragraph go
# through `get_role_display()` (the model's own label, unreachable from a form), the
# firm invite chooser goes through `firm_role_choices()` at the form boundary, and the
# Django admin renders the field itself with no template of ours in between.
#
# Every absence is fenced by something positive: each surface is refused unless it
# answered 200 and carries the cells, options or filter links the assertion reads, so
# an English word cannot be missing because the page never rendered.

FIRM_SLUG: Final = "papeis-equipe"
INVITED: Final = "convidada@example.com"
OPERATOR: Final = "operador@plataforma.example"

FIRM_ROLE_WORDS: Final[dict[str, str]] = {
    TenantRole.OWNER.value: "Proprietário",
    TenantRole.STAFF_ACCOUNTANT.value: "Contador",
    TenantRole.OPERATIONS_ADMIN.value: "Administrador de operações",
}
EVERY_ROLE_WORD: Final[dict[str, str]] = {
    **FIRM_ROLE_WORDS,
    TenantRole.CLIENT_OWNER.value: "Titular do MEI",
    TenantRole.CLIENT_COLLABORATOR.value: "Colaborador do MEI",
}

# The msgids `gettext_lazy` hands back untranslated, written out rather than imported.
# What is refused is the ENGLISH: a label rewritten in English under a new msgid must
# red here too.
ENGLISH_ROLE_WORDS: Final[tuple[str, ...]] = (
    "owner",
    "staff accountant",
    "operations admin",
    "MEI client owner",
    "MEI client collaborator",
)

SCRIPT_OR_STYLE: Final = re.compile(
    r"<(script|style)\b.*?</\1>",
    re.DOTALL | re.IGNORECASE,
)
HTML_COMMENT: Final = re.compile(r"<!--.*?-->", re.DOTALL)
TAG: Final = re.compile(r"<[^>]*>")
RUN_OF_SPACE: Final = re.compile(r"\s+")

# The team table's role cell, found by the column name it regrows on a phone rather
# than by position -- `.row-stack` makes `data-label` the one attribute every cell in
# that column is guaranteed to carry.
TEAM_ROLE_CELL: Final = re.compile(
    r'<td[^>]*data-label="Papel"[^>]*>(?P<text>.*?)</td>',
    re.DOTALL | re.IGNORECASE,
)
OPTION: Final = re.compile(
    r'<option value="(?P<value>[^"]*)"[^>]*>(?P<text>.*?)</option>',
    re.DOTALL | re.IGNORECASE,
)
LABEL_FOR: Final = re.compile(
    r'<label[^>]*\bfor="(?P<field>[^"]+)"[^>]*>(?P<text>.*?)</label>',
    re.DOTALL | re.IGNORECASE,
)
# The changelist column Django names after the callable that draws it, and the filter
# links it builds out of that filter's own lookups.
ADMIN_ROLE_CELL: Final = re.compile(
    r'<t[dh] class="field-role(?:_\w+)?">(?P<text>.*?)</t[dh]>',
    re.DOTALL | re.IGNORECASE,
)
ADMIN_ROLE_FILTER_LINK: Final = re.compile(
    r'<a href="\?[^"]*\brole=(?P<value>\w+)[^"]*"[^>]*>(?P<text>.*?)</a>',
    re.DOTALL | re.IGNORECASE,
)

# The required marker `partials/pure/field.html` appends INSIDE the label element.
REQUIRED_MARK: Final = "*"

# An address, which the shipped factory spells `owner@<slug>.example.com` on every
# firm it builds. Matched loosely on purpose: this is a thing to EXCLUDE from a prose
# scan, so over-matching one token costs nothing and under-matching costs a false red.
EMAIL_ADDRESS: Final = re.compile(r"\S+@\S+")

MEMBERSHIP_CHANGELIST: Final = "/admin/tenants/membership/"
INVITE_CHANGELIST: Final = "/admin/tenants/invite/"
INVITE_ADD_FORM: Final = "/admin/tenants/invite/add/"


@pytest.fixture(autouse=True)
def _hosts(settings: SettingsWrapper) -> None:
    settings.ALLOWED_HOSTS = ["testserver", "localhost", ".localhost"]


@pytest.fixture
def _admin_urls(settings: SettingsWrapper) -> None:
    settings.ROOT_URLCONF = "tests.admin.urls"


def _plain(fragment: str) -> str:
    """Reduce one markup fragment to the words inside it, without the required mark."""
    without_code = HTML_COMMENT.sub(" ", SCRIPT_OR_STYLE.sub(" ", fragment))
    text = RUN_OF_SPACE.sub(" ", html.unescape(TAG.sub(" ", without_code))).strip()
    return text.removesuffix(REQUIRED_MARK).strip()


def _english_words(text: str) -> list[str]:
    """Return every refused English role name appearing as a WORD in the given text.

    Whole words over stripped text, which is the shape `tests/ui/test_invitation_
    labels.py` proved: boundaries alone red on `value="owner"`, which is correct markup
    that must never be translated, and a substring scan reds on the letters of a longer
    pt-BR word.

    Email addresses are dropped first, for the same reason that scan drops markup. A
    word boundary sits either side of the local part of `owner@acme.example.com`, so
    `\\bowner\\b` matches an address the product is required to render verbatim -- and
    every firm the shipped factory builds signs its owner in under exactly that one.
    An address is a stored identifier, never prose, and nothing in it is translatable.
    `test_the_scan_still_notices_an_english_role_beside_an_address` is the fence that
    keeps this from quietly becoming a hole.
    """
    prose = EMAIL_ADDRESS.sub(" ", text)
    return sorted(
        word
        for word in ENGLISH_ROLE_WORDS
        if re.search(rf"\b{re.escape(word)}\b", prose, re.IGNORECASE)
    )


def _body(response: "_MonkeyPatchedWSGIResponse", what: str) -> str:
    assert response.status_code == HTTPStatus.OK, (
        f"{what} answered {response.status_code}, so nothing asserted about it is a "
        f"statement about a rendered page"
    )
    return str(response.content.decode())


@pytest.fixture
def firm() -> Firm:
    """A firm holding all three firm-side roles, with one invitation outstanding."""
    made = make_firm(FIRM_SLUG)
    add_member(
        made.tenant,
        f"ops@{FIRM_SLUG}.example.com",
        TenantRole.OPERATIONS_ADMIN,
    )
    return made


@pytest.fixture
def pending_invite(firm: Firm) -> Invite:
    invite, _token = Invite.issue(
        tenant=firm.tenant,
        email=INVITED,
        role=TenantRole.OPERATIONS_ADMIN,
    )
    return invite


def _team_halves(firm: Firm) -> tuple[str, str]:
    """Return the team page split at the pending-invites heading.

    Both tables label their role column `Papel`, so a scan of the whole document could
    not say WHICH table carried a word. The split is on the heading's own id, and the
    halves are checked to be non-degenerate before either is read.
    """
    body = _body(firm.as_owner().get(reverse("team")), "the team screen")
    members, separator, invites = body.partition('id="convites"')
    assert separator, (
        "the pending-invites heading is not on the team page, so the document cannot "
        "be split into the two tables this module reads separately"
    )
    assert INVITED in invites, (
        f"the outstanding invite for {INVITED} is not in the second half of the page, "
        f"so the invites table fell to its empty state and every assertion about an "
        f"invite row is a statement about nothing"
    )
    return members, invites


def _admin_session() -> Client:
    """A platform operator with no membership, so the console is reached directly."""
    operator = User.objects.create_superuser(email=OPERATOR)
    enrol_totp(operator)
    session = Client()
    session.force_login(operator)
    return session


# ------------------------------------------------- (1) the team page's members table


# ------------------------------------------------ (2) the team page's pending invites


# -------------------------------------------------- (3) the revoke confirmation prose


# --------------------------------------------------------- (4) the firm invite chooser


# ---------------------------------------------------------------- (5) the admin console


# ---------------------------------------------- one word list, not two that agree today


def test_the_form_role_maps_are_slices_of_the_single_label_source() -> None:
    """The maps in `apps/accounts/forms.py` must not be a second list of these words.

    Two independently typed lists agree until one of them is edited, and the one that
    is not edited then puts a different word in front of a different reader. The two
    form-boundary maps are therefore read out of `TENANT_ROLE_LABELS`, and this holds
    them to covering it exactly once between them.
    """
    firm_labels = getattr(accounts_forms, "FIRM_ROLE_LABELS", {})
    client_labels = getattr(accounts_forms, "CLIENT_ROLE_LABELS", {})

    overlap = sorted(set(firm_labels) & set(client_labels))
    assert overlap == [], f"a role is named by both maps: {overlap}"
    assert {**firm_labels, **client_labels} == ptbr.TENANT_ROLE_LABELS, (
        "the form-boundary role maps and TENANT_ROLE_LABELS disagree; a role named in "
        "one and not the other falls back to the model's English label on whichever "
        "surface reads the map that lost it"
    )
