"""Real firm HTTP: frozen facts, scoped decisions, conflicts and owner policy."""

import json
import re
from dataclasses import dataclass
from datetime import timedelta
from http import HTTPStatus
from typing import TYPE_CHECKING, Any

import pytest
from django.core.exceptions import PermissionDenied
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from pytest_django.fixtures import SettingsWrapper

from apps.authz.models import GrantLevel, RoleGrant
from apps.clients.maintenance import ContactData, save_contact
from apps.clients.models import ClientAssignment
from apps.clients.services import unassign_client
from apps.core.tenancy import tenant_context
from apps.cycles.approval_views import REASON_LABELS, _redact_frozen
from apps.cycles.effects.inputs import ProposalDraft, ProposalInput
from apps.cycles.effects.manifest import ActionKind
from apps.cycles.evidence import EvidenceRequest, RequestPurpose, RequestState
from apps.cycles.models import ActionProposal, Approval, CycleEvent, ProposalState
from apps.cycles.services.approvals import propose
from apps.obligations.generator import generate_das_calendar
from apps.obligations.models import ObservationKind, SourceObservation
from apps.security.csp import HEADER, build_policy
from apps.tenants.models import Membership, TenantRole
from tests.browser.harness import mfa_session_cookie
from tests.cycles.approval_fixtures import ApprovalGraph, approval_graph
from tests.integrations.capture_fixtures import CaptureWorld
from tests.integrations.test_capture_sync import world
from tests.support import enrol_totp
from tests.ui.refusal_contract import assert_readable_page

if TYPE_CHECKING:
    from django.test.client import _MonkeyPatchedWSGIResponse

__all__ = ["world"]
pytestmark = pytest.mark.django_db(transaction=True)


@dataclass(frozen=True, slots=True)
class Desk:
    """Two real authenticated firm sessions, not a bypassed request decorator."""

    setup: ApprovalGraph
    owner: Client
    staff: Client


@pytest.fixture
def desk(settings: SettingsWrapper) -> Desk:
    settings.ALLOWED_HOSTS = [".localhost", "localhost", "testserver"]
    setup = approval_graph("approval-http")
    host = f"{setup.graph.tenant.slug}.localhost"
    owner, staff = Client(SERVER_NAME=host), Client(SERVER_NAME=host)
    for user, session in ((setup.graph.actor, owner), (setup.graph.staff, staff)):
        enrol_totp(user)
        cookie = mfa_session_cookie(user, f"http://{host}/")
        session.cookies[cookie["name"]] = cookie["value"]
    return Desk(setup, owner, staff)


def test_card_is_a_read_only_view_of_frozen_facts_before_decisions(desk: Desk) -> None:
    setup = desk.setup
    with tenant_context(setup.graph.tenant.pk):
        before = bytes(setup.proposal.manifest_bytes)
        save_contact(
            actor=setup.graph.actor,
            tenant_id=setup.graph.tenant.pk,
            client_id=setup.graph.client.pk,
            contact_id=setup.contact.pk,
            data=ContactData(name="Changed label", email="changed@example.test"),
            expected_version=setup.contact.version,
        )
        event_count = CycleEvent.objects.count()
    response = desk.owner.get(f"/acoes/{setup.proposal.pk}/")
    assert response.status_code == 200
    assert response.headers[HEADER] == build_policy()
    html = response.content.decode()
    assert "recipient@example.test" in html
    assert "changed@example.test" not in html
    assert html.index('id="frozen-recipients"') < html.index("data-decision-controls")
    assert html.index('id="frozen-policy"') < html.index("data-decision-controls")
    with tenant_context(setup.graph.tenant.pk):
        setup.proposal.refresh_from_db()
        assert bytes(setup.proposal.manifest_bytes) == before
        assert setup.proposal.state == ProposalState.AWAITING
        assert CycleEvent.objects.count() == event_count


def test_card_names_each_frozen_recipient_beside_its_address(desk: Desk) -> None:
    html = desk.owner.get(f"/acoes/{desk.setup.proposal.pk}/").content.decode()
    section = html[
        html.index('id="frozen-recipients"') : html.index('id="frozen-message"')
    ]
    assert desk.setup.contact.name in section
    assert "recipient@example.test" in section


def test_approve_post_persists_exact_decision_and_stale_post_is_409(desk: Desk) -> None:
    setup = desk.setup
    url = f"/acoes/{setup.proposal.pk}/"
    assert desk.owner.get(url).status_code == 200
    accepted = desk.owner.post(url, {"action": "approve", "expected_version": 1})
    assert accepted.status_code == 302
    with tenant_context(setup.graph.tenant.pk):
        decision = Approval.objects.get(proposal=setup.proposal)
        assert decision.digest == setup.proposal.digest
        before = CycleEvent.objects.count()
    stale = desk.owner.post(
        url, {"action": "reject", "reason": "Stale refusal", "expected_version": 1}
    )
    assert stale.status_code == 409
    with tenant_context(setup.graph.tenant.pk):
        assert Approval.objects.filter(proposal=setup.proposal).count() == 1
        assert CycleEvent.objects.count() == before
        setup.proposal.refresh_from_db()
        assert setup.proposal.state == ProposalState.APPROVED


def test_denied_capability_and_revoked_portfolio_never_write_decisions(
    desk: Desk,
) -> None:
    setup = desk.setup
    url = f"/acoes/{setup.proposal.pk}/"
    denied = desk.staff.post(url, {"action": "approve", "expected_version": 1})
    assert denied.status_code == 403
    with tenant_context(setup.graph.tenant.pk):
        assignment = ClientAssignment.objects.get(
            client=setup.graph.client, user=setup.graph.staff
        )
        unassign_client(actor=setup.graph.actor, assignment=assignment)
        before = CycleEvent.objects.count()
    assert desk.staff.get(url).status_code == 404
    assert (
        desk.staff.post(url, {"action": "cancel", "expected_version": 1}).status_code
        == 404
    )
    with tenant_context(setup.graph.tenant.pk):
        assert not Approval.objects.exists()
        assert CycleEvent.objects.count() == before
    read_grant = RoleGrant.objects.get(
        role=TenantRole.OWNER, capability__slug="clients.view_assigned"
    )
    read_grant.level = GrantLevel.NONE
    read_grant.save(update_fields=["level"])
    denied_read = desk.owner.get(url)
    assert denied_read.status_code == 404
    assert b"recipient@example.test" not in denied_read.content


def test_create_form_uses_real_selected_ids_and_escapes_frozen_text(desk: Desk) -> None:
    setup = desk.setup
    url = f"/ciclos/{setup.cycle.pk}/propor/"
    body = "<script>window.approvalInjected = true</script>"
    response = desk.staff.post(
        url,
        {
            "expected_version": setup.cycle.version,
            "action_kind": "email_notice",
            "step_key": "http-notice",
            "occurrence": 1,
            "recipients": [str(setup.contact.pk)],
            "subject": "Synthetic subject",
            "body": body,
            "expires_at": timezone.localtime(
                timezone.now() + timedelta(hours=2)
            ).strftime("%Y-%m-%dT%H:%M"),
        },
    )
    assert response.status_code == 302
    card = desk.owner.get(response.headers["Location"])
    assert card.status_code == 200
    html = card.content.decode()
    assert "<script>window.approvalInjected" not in html
    assert "&lt;script&gt;window.approvalInjected" in html
    with tenant_context(setup.graph.tenant.pk):
        created = ActionProposal.objects.exclude(pk=setup.proposal.pk).get()
        frozen = json.loads(bytes(created.manifest_bytes))
        assert frozen["payload"]["body"] == body
        assert frozen["recipients"][0]["contact_id"] == str(setup.contact.pk)
        assert not Approval.objects.filter(proposal=created).exists()


def test_a_refused_decision_reads_in_plain_sentences(desk: Desk) -> None:
    """AXR1-054: a refusal without a reason is the service's sentence on the card."""
    response = desk.owner.post(
        f"/acoes/{desk.setup.proposal.pk}/",
        {"action": "reject", "reason": "", "expected_version": 1},
    )
    assert_readable_page(
        response,
        status=HTTPStatus.UNPROCESSABLE_CONTENT,
        reason="Informe o motivo para não aprovar.",
    )


def test_a_refused_proposal_reads_in_plain_sentences(desk: Desk) -> None:
    """AXR1-054: propose's ValidationError is a form error in sentences."""
    setup = desk.setup
    response = desk.staff.post(
        f"/ciclos/{setup.cycle.pk}/propor/",
        {
            "expected_version": setup.cycle.version,
            "action_kind": "email_notice",
            "step_key": "http-notice-expired",
            "occurrence": 1,
            "recipients": [str(setup.contact.pk)],
            "subject": "Synthetic subject",
            "body": "Synthetic body",
            "expires_at": timezone.localtime(
                timezone.now() - timedelta(hours=2)
            ).strftime("%Y-%m-%dT%H:%M"),
        },
    )
    assert_readable_page(
        response,
        status=HTTPStatus.UNPROCESSABLE_CONTENT,
        reason="Informe uma validade futura e um início anterior ao vencimento.",
    )


def test_create_form_offers_the_period_calendar_observation(desk: Desk) -> None:
    setup = desk.setup
    with tenant_context(setup.graph.tenant.pk):
        generate_das_calendar(
            setup.graph.client, starting_from=setup.cycle.period_start
        )
        calendar = SourceObservation.objects.get(
            client=setup.graph.client,
            period=setup.cycle.period_start,
            kind=ObservationKind.CALENDAR_SCHEDULED,
        )
    response = desk.staff.get(f"/ciclos/{setup.cycle.pk}/propor/")
    assert response.status_code == 200
    assert f'value="{calendar.pk}"' in response.content.decode()


def test_malformed_revision_link_is_a_422_not_a_server_error(desk: Desk) -> None:
    response = desk.owner.get(
        f"/ciclos/{desk.setup.cycle.pk}/propor/", {"revisao_de": "not-a-uuid"}
    )
    assert response.status_code == 422


def test_policy_route_is_owner_only_and_versioned(desk: Desk) -> None:
    assert desk.staff.get("/gestao/aprovacoes/").status_code == 403
    assert desk.owner.get("/gestao/aprovacoes/").status_code == 200
    saved = desk.owner.post("/gestao/aprovacoes/", {"expected_version": 1, "quorum": 2})
    assert saved.status_code == 302
    stale = desk.owner.post("/gestao/aprovacoes/", {"expected_version": 1, "quorum": 1})
    assert stale.status_code == 409
    desk.setup.graph.tenant.refresh_from_db()
    assert desk.setup.graph.tenant.approval_quorum == 2


def test_approval_card_read_has_a_bounded_query_cost(desk: Desk) -> None:
    url = f"/acoes/{desk.setup.proposal.pk}/"
    assert desk.owner.get(url).status_code == 200
    with CaptureQueriesContext(connection) as queries:
        response = desk.owner.get(url)
    assert response.status_code == 200
    assert len(queries) <= 25, [query["sql"] for query in queries.captured_queries]


def publication_author(world: CaptureWorld) -> Client:
    setup = world.setup
    graph = setup.graph
    with tenant_context(world.tenant_id):
        ClientAssignment.objects.get_or_create(
            tenant=graph.tenant, client=graph.client, user=graph.staff
        )
        setup.contact.membership = Membership.objects.get(
            tenant=graph.tenant, client=graph.client, user=setup.portal_user
        )
        setup.contact.save(update_fields=["membership"])
    return setup.firm(graph.staff)


def submit(world: CaptureWorld, **fields: object) -> "_MonkeyPatchedWSGIResponse":
    cycle = world.setup.cycle
    author = publication_author(world)
    with tenant_context(world.tenant_id):
        cycle.refresh_from_db()
    return author.post(
        f"/ciclos/{cycle.pk}/propor/",
        {
            "expected_version": cycle.version,
            "action_kind": "client_publication",
            "step_key": "period",
            "occurrence": 1,
            "recipients": [str(world.setup.contact.pk)],
            "subject": "Documentos",
            "body": "Confira os documentos.",
            "expires_at": timezone.localtime(
                timezone.now() + timedelta(hours=2)
            ).strftime("%Y-%m-%dT%H:%M"),
            **fields,
        },
    )


def post_action(world: CaptureWorld, **fields: object) -> ActionProposal:
    cycle, response = world.setup.cycle, submit(world, **fields)
    assert response.status_code == 302, response.content
    with tenant_context(world.tenant_id):
        return cycle.proposals.get(pk=response.headers["Location"].split("/")[-2])


def assert_pin(proposal: ActionProposal, request: EvidenceRequest) -> None:
    rows = json.loads(bytes(proposal.manifest_bytes))["evidence"]
    versions = [r["revision"] for r in rows if r["request_id"] == str(request.pk)]
    assert versions == [request.version]


def assert_unbound(proposal: ActionProposal) -> None:
    assert "fiscal_version" not in proposal.input_spec
    assert "fiscal_binding" not in json.loads(bytes(proposal.manifest_bytes))["payload"]


@pytest.mark.parametrize("case", ["on-demand"])
def test_period_summary_selection_is_private(world: CaptureWorld, case: str) -> None:
    cycle = world.setup.cycle
    with tenant_context(world.tenant_id):
        rows = cycle.requests.filter(purpose=RequestPurpose.PERIOD_FISCAL_DOCUMENTS)
        assert not rows.exists()
    proposal = post_action(world, period_summary="on")
    with tenant_context(world.tenant_id):
        assert rows.count() == 1
        request = rows.get()
        assert request.created_by_id is None
        assert request.state == RequestState.INTERNAL
        assert not request.required
        assert request.internals.get().request_id == request.pk
        assert_pin(proposal, request)
    assert world.setup.portal().get(f"/solicitacoes/{request.pk}/").status_code == 404


@pytest.mark.parametrize("case", ["revise"])
def test_period_summary_revision_preserves_selection(
    world: CaptureWorld, case: str
) -> None:
    cycle = world.setup.cycle
    world.ingest()
    with tenant_context(world.tenant_id):
        old = cycle.requests.get(purpose=RequestPurpose.PERIOD_FISCAL_DOCUMENTS)
    ids = [str(old.pk), str(world.setup.request.pk)]
    first = post_action(world, period_summary="on", evidence_requests=ids)
    assert_pin(first, old)
    assert_pin(first, world.setup.request)
    frozen = bytes(first.manifest_bytes)
    author = world.setup.firm(world.setup.graph.staff)
    with CaptureQueriesContext(connection) as queries:
        response = author.get(f"/ciclos/{cycle.pk}/propor/?revisao_de={first.pk}")
    assert response.status_code == 200
    assert not any(
        re.match(r"(INSERT|UPDATE|DELETE).*cycles_", q["sql"]) for q in queries
    )
    assert re.search(rb'<input[^>]*name="period_summary"[^>]*checked', response.content)
    world.ingest(version=2)
    current = world.setup.reload(old)
    assert current.version == old.version + 1
    second = post_action(
        world, previous_id=first.pk, previous_version=first.version, period_summary="on"
    )
    assert second.previous_id == first.pk
    assert_pin(second, current)
    with tenant_context(world.tenant_id):
        first.refresh_from_db()
        assert bytes(first.manifest_bytes) == frozen


@pytest.mark.parametrize("case", ["plain", "evidence-only"])
def test_unselected_publication_is_not_a_summary(
    world: CaptureWorld, case: str
) -> None:
    if case == "evidence-only":
        world.ingest()
        with tenant_context(world.tenant_id):
            rows = world.setup.cycle.requests
            period = rows.get(purpose=RequestPurpose.PERIOD_FISCAL_DOCUMENTS)
        selected = post_action(world, evidence_requests=[str(period.pk)])
        assert_pin(selected, period)
        assert_unbound(selected)
        return
    author = publication_author(world)
    url = f"/ciclos/{world.setup.cycle.pk}/propor/"
    assert author.get(url).status_code == 200
    assert author.post(url, {"period_summary": "on"}).status_code == 422
    ordinary = post_action(world)
    assert not json.loads(bytes(ordinary.manifest_bytes))["evidence"]
    with tenant_context(world.tenant_id):
        purpose = RequestPurpose.PERIOD_FISCAL_DOCUMENTS
        assert not EvidenceRequest.objects.filter(purpose=purpose).exists()
    peer = world.setup.other_request
    assert world.setup.reload(peer).version == peer.version
    assert_unbound(ordinary)


@pytest.mark.parametrize("case", ["form", "service"])
def test_period_summary_requires_document_capture(
    world: CaptureWorld, case: str
) -> None:
    setup = world.setup
    tenant, cycle = setup.graph.tenant, setup.cycle
    tenant.features = ["cycles_r1", "scan_required"]
    tenant.save(update_fields=["features"])
    author = publication_author(world)
    if case == "form":
        page = author.get(f"/ciclos/{cycle.pk}/propor/")
        assert page.status_code == 200
        assert b'name="period_summary"' not in page.content
        assert submit(world, period_summary="on").status_code == 422
    else:
        # Untyped on purpose: the parent input has no opt-in field to name.
        fields: dict[str, Any] = {
            "action_kind": ActionKind.CLIENT_PUBLICATION,
            "step_key": "period",
            "recipient_ids": (setup.contact.pk,),
            "subject": "Documentos",
            "body": "Confira os documentos.",
            "period_summary": True,
        }
        expiry = timezone.now() + timedelta(hours=2)
        draft = ProposalDraft(ProposalInput(**fields), expiry)
        with tenant_context(world.tenant_id):
            cycle.refresh_from_db()
        with tenant_context(world.tenant_id), pytest.raises(PermissionDenied):
            propose(setup.graph.staff, cycle.pk, draft, expected_version=cycle.version)
    with tenant_context(world.tenant_id):
        assert not cycle.proposals.exists()
        purpose = RequestPurpose.PERIOD_FISCAL_DOCUMENTS
        assert not cycle.requests.filter(purpose=purpose).exists()


@pytest.mark.parametrize("case", ["redacted", "labelled"])
def test_fiscal_pin_is_redacted_and_labelled(case: str) -> None:
    if case == "redacted":
        frozen = {"payload": {"fiscal_binding": "ab" * 32, "body": "x"}}
        assert "fiscal_binding" not in _redact_frozen(frozen)["payload"]
    else:
        assert "documento_fiscal_alterado" in REASON_LABELS
