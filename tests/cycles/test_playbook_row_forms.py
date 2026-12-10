"""The playbook pages' row actions, clicked the way a browser submits them.

`partials/ui/table.html` renders each row through an `only` include. Every other
playbook test posts these actions through Django's test client, which skips the CSRF
check, so it passes whether or not the row rendered a token. Here the session enforces
CSRF: each test reads the page and posts the form exactly as it rendered.
"""

from http import HTTPStatus

import pytest
from django.test import Client
from django.urls import reverse

from apps.core.tenancy import tenant_context
from apps.cycles.models import Playbook, PlaybookVersion, VersionState
from apps.cycles.rules import StepSpec
from apps.cycles.services import playbooks
from tests.browser.harness import mfa_session_cookie
from tests.support import RenderedForm, submit_rendered_form
from tests.ui.factories import Firm, make_firm

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture
def published() -> tuple[Firm, Playbook]:
    """A firm's own playbook with v1 published and no draft open."""
    firm = make_firm("row-forms")
    firm.tenant.features = ["cycles_r1"]
    firm.tenant.save(update_fields=["features"])
    step = StepSpec(
        key="a",
        kind="task",
        label_ptbr="a",
        due_rule={"kind": "period_end_offset", "days": 5},
    )
    playbook = playbooks.create_playbook(
        actor=firm.owner,
        tenant=firm.tenant,
        key="row-forms",
        name="Row forms",
        steps=[step],
    )
    with tenant_context(firm.tenant.pk):
        draft = playbook.versions.get(number=1)
    playbooks.publish_version(
        actor=firm.owner,
        tenant=firm.tenant,
        playbook_pk=playbook.pk,
        number=1,
        expected_version=draft.version,
    )
    return firm, playbook


def _browser(firm: Firm) -> Client:
    """The owner's firm-host session, checking CSRF as the live server does."""
    session = Client(SERVER_NAME=firm.host, enforce_csrf_checks=True)
    cookie = mfa_session_cookie(firm.owner, f"http://{firm.host}/")
    session.cookies[cookie["name"]] = cookie["value"]
    return session


def _accepted(button: str, form: RenderedForm, status: int) -> str:
    return (
        f"{button} answered {status}; the form rendered "
        f"csrfmiddlewaretoken={form.fields.get('csrfmiddlewaretoken')!r}"
    )


def test_clonar_in_a_list_row_clones_the_playbook(
    published: tuple[Firm, Playbook],
) -> None:
    firm, playbook = published
    form, response = submit_rendered_form(
        _browser(firm),
        reverse("playbook-list"),
        "Clonar",
        fields={"action": "clone", "playbook": str(playbook.pk)},
    )
    assert response.status_code == HTTPStatus.FOUND, _accepted(
        "Clonar", form, response.status_code
    )
    with tenant_context(firm.tenant.pk):
        assert Playbook.objects.filter(is_system=False).count() == 2


def test_nova_versao_in_a_list_row_opens_the_next_draft(
    published: tuple[Firm, Playbook],
) -> None:
    firm, playbook = published
    form, response = submit_rendered_form(
        _browser(firm),
        reverse("playbook-list"),
        "Nova versão",
        fields={"action": "new_draft", "playbook": str(playbook.pk)},
    )
    assert response.status_code == HTTPStatus.FOUND, _accepted(
        "Nova versão", form, response.status_code
    )
    assert response["Location"] == reverse(
        "playbook-editor", kwargs={"pk": playbook.pk, "number": 2}
    )


def test_retirar_in_a_version_row_retires_the_published_version(
    published: tuple[Firm, Playbook],
) -> None:
    firm, playbook = published
    form, response = submit_rendered_form(
        _browser(firm),
        reverse("playbook-detail", kwargs={"pk": playbook.pk}),
        "Retirar",
    )
    assert response.status_code == HTTPStatus.FOUND, _accepted(
        "Retirar", form, response.status_code
    )
    with tenant_context(firm.tenant.pk):
        version = PlaybookVersion.objects.get(playbook=playbook, number=1)
    assert version.state == VersionState.RETIRED


def test_control_the_detail_pages_own_new_draft_form_is_accepted(
    published: tuple[Firm, Playbook],
) -> None:
    """The same action and endpoint as the row's, rendered outside the table."""
    firm, playbook = published
    form, response = submit_rendered_form(
        _browser(firm),
        reverse("playbook-detail", kwargs={"pk": playbook.pk}),
        "Nova versão em rascunho",
    )
    assert form.fields["csrfmiddlewaretoken"]
    assert response.status_code == HTTPStatus.FOUND
    assert response["Location"] == reverse(
        "playbook-editor", kwargs={"pk": playbook.pk, "number": 2}
    )
