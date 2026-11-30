"""Record the professional Annex II classification and retain its private history."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from typing import TYPE_CHECKING
from unittest.mock import patch

import pytest
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.files.storage import default_storage
from django.db import connections
from django.http import Http404
from django.test import override_settings
from django.urls import reverse

from apps.accounts.models import User
from apps.audit.models import Event
from apps.authz.models import Capability, GrantLevel, UserCapabilityGrant
from apps.authz.objects import load_visible_client
from apps.authz.portfolio import PortfolioScope, portfolio_scope
from apps.authz.services import resolve_level
from apps.clients.models import ClientAssignment, ClientCompany
from apps.clients.services import unassign_client
from apps.core.tenancy import tenant_context
from apps.cycles.evidence import DocumentIntake
from apps.integrations import authority
from apps.integrations.authority import revoke_authority
from apps.integrations.models import AuthorityRecord, IntegrationIssue, IssueReason
from apps.integrations.services import InvalidTransitionError
from apps.obligations.models import Document
from tests.integrations.ciencia_fixtures import CienciaWorld, ciencia_world
from tests.obligations.ingest_fixtures import PDF
from tests.portal.request_fixtures import upload

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path
    from uuid import UUID

    from django.db.models import QuerySet
    from pytest_django.fixtures import SettingsWrapper

pytestmark = pytest.mark.django_db(transaction=True)
NOTE = "Nota OG-R6: cliente com operacoes do Anexo II do Ajuste SINIEF 07/05."


def test_staff_records_the_annex_ii_classification_from_the_authority_panel(
    settings: SettingsWrapper, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = ciencia_world(settings, tmp_path, monkeypatch)
    client = world.capture.setup.firm()
    response = client.post(
        reverse(
            "client-authority-action",
            args=[world.capture.link.client_id, "ciencia", "avaliar_conclusiva"],
        ),
        {
            "expected_version": world.authority.version,
            "conclusive_manifestation_annex_ii": "true",
            "conclusive_manifestation_note": NOTE,
        },
    )
    assert response.status_code == 302
    with tenant_context(world.tenant_id):
        assessment = AuthorityRecord.objects.get(supersedes=world.authority)
        assert assessment.status == "ativa"
        assert assessment.conclusive_manifestation_annex_ii is True
        assert assessment.conclusive_manifestation_note == NOTE
        assert assessment.evidence_document_id == world.authority.evidence_document_id
    assert world.calls() == []


@pytest.mark.parametrize(
    "case",
    [
        ("ciencia", "", 1, 422),
        ("ciencia", NOTE, 0, 409),
        ("captura_nfe", NOTE, 1, 404),
    ],
)
def test_assessment_refusals_append_no_authority_or_provider_call(
    settings: SettingsWrapper,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    case: tuple[str, str, int, int],
) -> None:
    service, note, version, status = case
    world = ciencia_world(settings, tmp_path, monkeypatch)
    response = world.capture.setup.firm().post(
        reverse(
            "client-authority-action",
            args=[world.capture.link.client_id, service, "avaliar_conclusiva"],
        ),
        {
            "expected_version": version,
            "conclusive_manifestation_annex_ii": "true",
            "conclusive_manifestation_note": note,
        },
    )
    assert response.status_code == status
    with tenant_context(world.tenant_id):
        assert not AuthorityRecord.objects.filter(supersedes=world.authority).exists()
    assert world.calls() == []


def test_revocation_retains_the_professional_assessment_as_private_history(
    settings: SettingsWrapper, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = ciencia_world(settings, tmp_path, monkeypatch)
    with tenant_context(world.tenant_id):
        assessment = AuthorityRecord.objects.create(
            tenant_id=world.tenant_id,
            client_id=world.capture.link.client_id,
            kind="autorizacao_ciencia",
            service="ciencia",
            code="autorizacao_cliente",
            status="ativa",
            valid_from=world.authority.valid_from,
            evidence_document=world.authority.evidence_document,
            declared_by=world.capture.setup.graph.actor,
            supersedes=world.authority,
            version=2,
            conclusive_manifestation_annex_ii=True,
            conclusive_manifestation_note=NOTE,
        )
        revoked = revoke_authority(
            world.capture.setup.graph.actor,
            world.capture.link.client_id,
            service="ciencia",
            expected_version=assessment.version,
        )
        assert revoked.status == "revogada"
        assert revoked.conclusive_manifestation_annex_ii is True
        assert revoked.conclusive_manifestation_note == NOTE


def _assess(world: object, *, annex_ii: bool, note: str, version: int) -> object:
    """Call the service directly; the outcome (record or refusal) is the assertion."""
    assert hasattr(authority, "assess_conclusive_manifestation"), (
        "AXRM-022 22-05 must deliver the Annex II assessment service."
    )
    try:
        return authority.assess_conclusive_manifestation(
            world.capture.setup.graph.actor,  # type: ignore[attr-defined]
            world.capture.link.client_id,  # type: ignore[attr-defined]
            annex_ii=annex_ii,
            note=note,
            expected_version=version,
        )
    except Exception as error:  # noqa: BLE001 - the outcome is the assertion
        return error


def test_the_service_refuses_annex_ii_without_a_professional_note(
    settings: SettingsWrapper, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = ciencia_world(settings, tmp_path, monkeypatch)
    with tenant_context(world.tenant_id):
        outcome = _assess(
            world, annex_ii=True, note="   ", version=world.authority.version
        )
        assert isinstance(outcome, ValidationError), outcome
        assert outcome.code == "conclusive_manifestation_note"
        assert not AuthorityRecord.objects.filter(supersedes=world.authority).exists()


def test_a_revoked_authority_cannot_be_assessed(
    settings: SettingsWrapper, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = ciencia_world(settings, tmp_path, monkeypatch)
    with tenant_context(world.tenant_id):
        revoked = revoke_authority(
            world.capture.setup.graph.actor,
            world.capture.link.client_id,
            service="ciencia",
            expected_version=world.authority.version,
        )
        outcome = _assess(world, annex_ii=True, note=NOTE, version=revoked.version)
        assert isinstance(outcome, InvalidTransitionError), outcome
        assert not AuthorityRecord.objects.filter(supersedes=revoked).exists()


def test_staff_records_the_general_rule_from_the_authority_panel(
    settings: SettingsWrapper, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = ciencia_world(settings, tmp_path, monkeypatch)
    client = world.capture.setup.firm()
    client.raise_request_exception = False
    response = client.post(
        reverse(
            "client-authority-action",
            args=[world.capture.link.client_id, "ciencia", "avaliar_conclusiva"],
        ),
        {
            "expected_version": world.authority.version,
            "conclusive_manifestation_annex_ii": "false",
            "conclusive_manifestation_note": "",
        },
    )
    assert response.status_code == 302, response.status_code
    with tenant_context(world.tenant_id):
        assessment = AuthorityRecord.objects.get(supersedes=world.authority)
        assert assessment.conclusive_manifestation_annex_ii is False
        assert assessment.conclusive_manifestation_note == ""
    assert world.calls() == []


GENERAL_NOTE = "Avaliacao profissional: regra geral, sem operacoes do Anexo II."


def test_a_general_rule_assessment_keeps_its_professional_note(
    settings: SettingsWrapper, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The note is kept even when the Annex II CHECK does not require it."""
    world = ciencia_world(settings, tmp_path, monkeypatch)
    with tenant_context(world.tenant_id):
        outcome = _assess(
            world, annex_ii=False, note=GENERAL_NOTE, version=world.authority.version
        )
        assert isinstance(outcome, AuthorityRecord), outcome
        outcome.refresh_from_db()
        assert outcome.conclusive_manifestation_annex_ii is False
        assert outcome.conclusive_manifestation_note == GENERAL_NOTE


def test_a_later_revision_keeps_a_general_rule_note(
    settings: SettingsWrapper, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = ciencia_world(settings, tmp_path, monkeypatch)
    with tenant_context(world.tenant_id):
        assessment = AuthorityRecord.objects.create(
            tenant_id=world.tenant_id,
            client_id=world.capture.link.client_id,
            kind="autorizacao_ciencia",
            service="ciencia",
            code="autorizacao_cliente",
            status="ativa",
            valid_from=world.authority.valid_from,
            evidence_document=world.authority.evidence_document,
            declared_by=world.capture.setup.graph.actor,
            supersedes=world.authority,
            version=2,
            conclusive_manifestation_annex_ii=False,
            conclusive_manifestation_note=GENERAL_NOTE,
        )
        revoked = revoke_authority(
            world.capture.setup.graph.actor,
            world.capture.link.client_id,
            service="ciencia",
            expected_version=assessment.version,
        )
        assert revoked.conclusive_manifestation_note == GENERAL_NOTE


def _assessor(world: object) -> object:
    """A second manager of the client: the assessment's own actor."""
    from apps.accounts.models import User  # noqa: PLC0415
    from apps.clients.models import ClientAssignment  # noqa: PLC0415
    from apps.tenants.models import Membership, TenantRole  # noqa: PLC0415

    graph = world.capture.setup.graph  # type: ignore[attr-defined]
    with tenant_context(world.tenant_id):  # type: ignore[attr-defined]
        user = User.objects.create_user(email="assessor-og-r6@example.test")
        Membership.objects.create(
            tenant=graph.tenant, user=user, role=TenantRole.OPERATIONS_ADMIN
        )
        ClientAssignment.objects.create(
            tenant=graph.tenant, client=graph.client, user=user
        )
    return user


def test_an_assessment_keeps_the_authorization_s_people_and_records_its_own_event(
    settings: SettingsWrapper, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = ciencia_world(settings, tmp_path, monkeypatch)
    assessor = _assessor(world)
    head = world.authority
    with tenant_context(world.tenant_id):
        assert hasattr(authority, "assess_conclusive_manifestation")
        record = authority.assess_conclusive_manifestation(
            assessor,  # type: ignore[arg-type]
            world.capture.link.client_id,
            annex_ii=False,
            note="",
            expected_version=head.version,
        )
        assert (
            record.declared_by_id,
            record.verified_by_id,
            record.evidence_document_id,
            record.valid_from,
            record.valid_to,
        ) == (
            head.declared_by_id,
            head.verified_by_id,
            head.evidence_document_id,
            head.valid_from,
            head.valid_to,
        )
        events = list(
            Event.objects.filter(
                object_type="AuthorityRecord", object_id=str(record.pk)
            ).values_list("action", "actor_id")
        )
    assert events == [("integrations.authority_assessed", assessor.pk)]  # type: ignore[attr-defined]


def test_a_visible_non_manager_is_refused_before_any_version_diagnostic(
    settings: SettingsWrapper, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = ciencia_world(settings, tmp_path, monkeypatch)
    staff = world.capture.setup.graph.staff  # assigned, without fiscal.authority.manage
    with tenant_context(world.tenant_id):
        assert hasattr(authority, "assess_conclusive_manifestation")
        try:
            outcome: object = authority.assess_conclusive_manifestation(
                staff,
                world.capture.link.client_id,
                annex_ii=False,
                note="",
                expected_version=world.authority.version + 7,
            )
        except Exception as error:  # noqa: BLE001 - the outcome is the assertion
            outcome = error
        assert isinstance(outcome, PermissionDenied), outcome
        assert not AuthorityRecord.objects.filter(supersedes=world.authority).exists()


def _manager(world: object, email: str) -> User:
    """Another assigned operations admin: a distinct verifier or assessor."""
    from apps.clients.models import ClientAssignment  # noqa: PLC0415
    from apps.tenants.models import Membership, TenantRole  # noqa: PLC0415

    graph = world.capture.setup.graph  # type: ignore[attr-defined]
    with tenant_context(world.tenant_id):  # type: ignore[attr-defined]
        user = User.objects.create_user(email=email)
        Membership.objects.create(
            tenant=graph.tenant, user=user, role=TenantRole.OPERATIONS_ADMIN
        )
        ClientAssignment.objects.create(
            tenant=graph.tenant, client=graph.client, user=user
        )
    return user


def _ciencia_row(world: object, today: object) -> object:
    from apps.integrations.workspace import authority_panel  # noqa: PLC0415

    graph = world.capture.setup.graph  # type: ignore[attr-defined]
    with tenant_context(world.tenant_id):  # type: ignore[attr-defined]
        panel = authority_panel(graph.actor, graph.client, today)  # type: ignore[arg-type]
    assert panel is not None
    return next(row for row in panel.rows if row.service == "ciencia")


def _head(world: object) -> AuthorityRecord:
    with tenant_context(world.tenant_id):  # type: ignore[attr-defined]
        head = (
            AuthorityRecord.objects.filter(service="ciencia")
            .order_by("-version")
            .first()
        )
    assert head is not None
    return head


def test_a_root_carrying_a_verifier_without_a_verification_is_undated(
    settings: SettingsWrapper, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import datetime as dt  # noqa: PLC0415

    world = ciencia_world(settings, tmp_path, monkeypatch)
    row = _ciencia_row(world, dt.date(2026, 12, 3))
    shown = row.status_label + row.detail  # type: ignore[attr-defined]
    assert "(data não estabelecida)" in shown, shown
    assert " em " not in row.status_label, row.status_label  # type: ignore[attr-defined]


def test_the_panel_dates_the_verification_and_names_the_assessor(
    settings: SettingsWrapper, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Declarer, verifier and assessor differ; the day is the real verification's."""
    import datetime as dt  # noqa: PLC0415

    from django.utils import timezone  # noqa: PLC0415

    world = ciencia_world(settings, tmp_path, monkeypatch)
    graph = world.capture.setup.graph
    client_id = world.capture.link.client_id
    verifier = _manager(world, "verifier-og-r6@example.test")
    assessor = _manager(world, "assessor-og-r6@example.test")
    later = _manager(world, "reassessor-og-r6@example.test")
    assert hasattr(authority, "assess_conclusive_manifestation")
    assert world.authority.valid_from is not None
    with tenant_context(world.tenant_id):
        # The seeded root's verifier is carried; this chain is then redeclared.
        revoked = authority.revoke_authority(
            graph.actor, client_id, service="ciencia", expected_version=1
        )
        declared = authority.declare_authority(
            graph.actor,
            client_id,
            service="ciencia",
            code="autorizacao_cliente",
            valid_from=world.authority.valid_from,
            evidence_document=world.authority.evidence_document,
            expected_version=revoked.version,
        )
    # 01:30 UTC on 2 December is still 1 December in São Paulo.
    with monkeypatch.context() as clock:
        clock.setattr(
            timezone, "now", lambda: dt.datetime(2026, 12, 2, 1, 30, tzinfo=dt.UTC)
        )
        with tenant_context(world.tenant_id):
            verified = authority.verify_authority(
                verifier,
                client_id,
                service="ciencia",
                expected_version=declared.version,
            )
    # Two assessments at one instant: the newer revision decides, not the clock.
    with monkeypatch.context() as clock:
        clock.setattr(
            timezone, "now", lambda: dt.datetime(2026, 12, 2, 15, 0, tzinfo=dt.UTC)
        )
        with tenant_context(world.tenant_id):
            first = authority.assess_conclusive_manifestation(
                assessor,
                client_id,
                annex_ii=False,
                note="",
                expected_version=verified.version,
            )
            authority.assess_conclusive_manifestation(
                later,
                client_id,
                annex_ii=True,
                note="Operações do Anexo II identificadas.",
                expected_version=first.version,
            )
    head = _head(world)
    assert (head.declared_by_id, head.verified_by_id) == (
        graph.actor.pk,
        verifier.pk,
    )
    row = _ciencia_row(world, dt.date(2026, 12, 3))
    shown = row.status_label + row.detail  # type: ignore[attr-defined]
    assessment = getattr(row, "assessment", "")
    assert "Verificada por verifier-og-r6@example.test em 01/12/2026" in shown, shown
    assert "reassessor-og-r6@example.test" in assessment, assessment
    assert "operações do Anexo II" in assessment, assessment
    assert "em 02/12/2026" in assessment, assessment


def _outsider(world: object) -> object:
    """A firm member outside the client's portfolio (no assignment)."""
    from apps.accounts.models import User  # noqa: PLC0415
    from apps.tenants.models import Membership, TenantRole  # noqa: PLC0415

    graph = world.capture.setup.graph  # type: ignore[attr-defined]
    with tenant_context(world.tenant_id):  # type: ignore[attr-defined]
        user = User.objects.create_user(email="outsider-og-r6@example.test")
        Membership.objects.create(
            tenant=graph.tenant, user=user, role=TenantRole.STAFF_ACCOUNTANT
        )
    return user


@pytest.mark.parametrize("caller", ["outsider", "non-manager", "manager"])
def test_authority_is_checked_before_an_invalid_assessment_input(
    settings: SettingsWrapper,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caller: str,
) -> None:
    """:709 finding 2: portfolio 404, then management 403, then the input."""
    world = ciencia_world(settings, tmp_path, monkeypatch)
    graph = world.capture.setup.graph
    actor = (
        _outsider(world)
        if caller == "outsider"
        else graph.staff
        if caller == "non-manager"
        else graph.actor
    )
    expected = {
        "outsider": Http404,
        "non-manager": PermissionDenied,
        "manager": ValidationError,
    }[caller]
    with tenant_context(world.tenant_id):
        events = Event.objects.filter(
            action__startswith="integrations.authority"
        ).count()
        assert hasattr(authority, "assess_conclusive_manifestation")
        try:
            outcome: object = authority.assess_conclusive_manifestation(
                actor,  # type: ignore[arg-type]
                world.capture.link.client_id,
                annex_ii=True,
                note="   ",
                expected_version=world.authority.version,
            )
        except Exception as error:  # noqa: BLE001 - the outcome is the assertion
            outcome = error
        assert type(outcome) is expected, outcome
        assert not AuthorityRecord.objects.filter(supersedes=world.authority).exists()
        assert (
            Event.objects.filter(action__startswith="integrations.authority").count()
            == events
        )


@pytest.mark.parametrize("case", [("false", 302), ("true", 422)])
def test_the_assessment_form_reaches_no_provider_on_any_operation(
    settings: SettingsWrapper,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    case: tuple[str, int],
) -> None:
    """The scoped all-operation journal and a recording transport both stay empty."""
    annex, status = case
    from apps.integrations.call_models import ProviderCall  # noqa: PLC0415
    from apps.integrations.transport import ProviderTransport  # noqa: PLC0415

    world = ciencia_world(settings, tmp_path, monkeypatch)
    sent: list[str] = []

    def record(_transport: object, operation: str, _request: object) -> object:
        sent.append(operation)
        raise AssertionError(operation)

    monkeypatch.setattr(ProviderTransport, "send", record)
    response = world.capture.setup.firm().post(
        reverse(
            "client-authority-action",
            args=[world.capture.link.client_id, "ciencia", "avaliar_conclusiva"],
        ),
        {
            "expected_version": world.authority.version,
            "conclusive_manifestation_annex_ii": annex,
            "conclusive_manifestation_note": "",
        },
    )
    assert response.status_code == status
    assert sent == []
    with tenant_context(world.tenant_id):
        assert not ProviderCall.objects.filter(
            client_id=world.capture.link.client_id
        ).exists()


@pytest.mark.parametrize("operation", ["assess", "declare", "verify"])
def test_management_lost_on_entering_the_lock_is_refused_under_it(
    settings: SettingsWrapper,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    operation: str,
) -> None:
    """The early check passes; the lock's own acquisition revokes management."""
    from apps.tenants.models import Membership, TenantRole  # noqa: PLC0415

    world = ciencia_world(settings, tmp_path, monkeypatch)
    graph = world.capture.setup.graph
    manager = _manager(world, "lock-manager@example.test")
    with tenant_context(world.tenant_id):
        head = _ready_head(world, operation)
        before = _authority_effects(head.client_id)

    def revoke_management() -> None:
        Membership.objects.filter(user=manager, tenant=graph.tenant).update(
            role=TenantRole.STAFF_ACCOUNTANT
        )

    _at_lock(monkeypatch, revoke_management)
    with tenant_context(world.tenant_id):
        outcome = _command(world, manager, operation, head.version)
        assert isinstance(outcome, PermissionDenied), outcome
        assert load_visible_client(manager, head.client_id).pk == head.client_id
        assert _authority_effects(head.client_id) == before


def _at_lock(monkeypatch: pytest.MonkeyPatch, before_lock: Callable[[], None]) -> None:
    lock = ClientCompany.objects.select_for_update
    entered = False

    def interleave(*, no_key: bool = False) -> QuerySet[ClientCompany]:
        nonlocal entered
        if not entered:
            entered = True
            before_lock()
        return lock(no_key=no_key)

    monkeypatch.setattr(ClientCompany.objects, "select_for_update", interleave)


def _accountant(world: CienciaWorld, *, manage: bool) -> ClientAssignment:
    graph = world.capture.setup.graph
    with tenant_context(world.tenant_id):
        if manage:
            UserCapabilityGrant.objects.create(
                tenant=graph.tenant,
                user=graph.staff,
                capability=Capability.objects.get(slug=authority.MANAGE_CAPABILITY),
                level=GrantLevel.FULL,
                granted_by=graph.actor,
            )
        assert portfolio_scope(graph.staff) is PortfolioScope.ASSIGNED
        assert resolve_level(graph.staff, authority.MANAGE_CAPABILITY) == (
            GrantLevel.FULL if manage else GrantLevel.NONE
        )
        assert load_visible_client(graph.staff, graph.client.pk).pk == graph.client.pk
        return ClientAssignment.objects.get(client=graph.client, user=graph.staff)


def _withdraw_at_lock(
    world: CienciaWorld, assignment: ClientAssignment, monkeypatch: pytest.MonkeyPatch
) -> None:
    def withdraw() -> None:
        try:
            with tenant_context(world.tenant_id):
                unassign_client(
                    actor=world.capture.setup.graph.actor, assignment=assignment
                )
        finally:
            connections.close_all()

    def win_the_lock() -> None:
        # Commit the actual assignment writer's change on another connection. A
        # rollback by the denied authority command must not undo the withdrawal.
        with ThreadPoolExecutor(max_workers=1) as writer:
            writer.submit(withdraw).result(timeout=10)

    _at_lock(monkeypatch, win_the_lock)


def _assert_withdrawal(assignment: ClientAssignment, uid: UUID) -> None:
    assert not ClientAssignment.objects.filter(pk=uid).exists()
    assert (
        resolve_level(assignment.user, authority.MANAGE_CAPABILITY) == GrantLevel.FULL
    )
    assert portfolio_scope(assignment.user) is PortfolioScope.ASSIGNED


def _ready_head(world: CienciaWorld, operation: str) -> AuthorityRecord:
    head = world.authority
    owner = world.capture.setup.graph.actor
    if operation in {"declare", "verify"}:
        head = revoke_authority(
            owner, head.client_id, service="ciencia", expected_version=head.version
        )
    if operation == "verify":
        assert world.authority.valid_from is not None
        head = authority.declare_authority(
            owner,
            head.client_id,
            service="ciencia",
            code=head.code,
            valid_from=world.authority.valid_from,
            expected_version=head.version,
            evidence_document=world.authority.evidence_document,
        )
    return head


def _command(
    world: CienciaWorld,
    actor: User,
    operation: str,
    version: int,
    *,
    invalid: bool = False,
) -> AuthorityRecord | Exception:
    client_id = world.capture.link.client_id
    assert world.authority.valid_from is not None
    try:
        if operation == "assess":
            assert hasattr(authority, "assess_conclusive_manifestation")
            return authority.assess_conclusive_manifestation(
                actor, client_id, annex_ii=invalid, note="", expected_version=version
            )
        if operation == "declare":
            return authority.declare_authority(
                actor,
                client_id,
                service="ciencia",
                code="invalido" if invalid else world.authority.code,
                valid_from=world.authority.valid_from,
                expected_version=version,
            )
        command = (
            authority.verify_authority if operation == "verify" else revoke_authority
        )
        return command(
            actor,
            client_id,
            service="invalido" if invalid else "ciencia",
            expected_version=version,
        )
    except AssertionError:
        raise
    except Exception as error:  # noqa: BLE001 - the outcome is the assertion
        return error


def _authority_effects(client_id: UUID) -> tuple[object, ...]:
    return (
        AuthorityRecord.objects.filter(client_id=client_id).count(),
        Event.objects.filter(action__startswith="integrations.authority").count(),
        Event.objects.filter(action="integrations.issue_resolved").count(),
        list(
            IntegrationIssue.objects.filter(client_id=client_id)
            .order_by("pk")
            .values_list("state", "version")
        ),
    )


def _open_issue(world: CienciaWorld, client_id: UUID) -> None:
    review_on = world.capture.link.capture_start_month
    if review_on is None:
        message = "The authority test fixture requires a capture start month."
        raise ValueError(message)
    # Verification would resolve this issue if the guard were bypassed.
    IntegrationIssue.objects.create(
        tenant_id=world.tenant_id,
        client_id=client_id,
        service="ciencia",
        reason=IssueReason.AUTORIZACAO_AUSENTE,
        review_on=review_on,
        owner=world.capture.setup.graph.actor,
    )


def _stored(client_id: UUID, media: Path) -> tuple[object, ...]:
    quarantine = media / "quarantine"
    return (
        Document.objects.filter(client_id=client_id).count(),
        DocumentIntake.objects.filter(client_id=client_id).count(),
        {
            path.relative_to(quarantine): path.read_bytes()
            for path in quarantine.rglob("*")
            if path.is_file()
        },
    )


@pytest.mark.parametrize("operation", ["assess", "declare", "verify", "revoke"])
@pytest.mark.parametrize("submission", ["current", "stale", "invalid"])
def test_portfolio_withdrawal_wins_at_the_service_lock(
    settings: SettingsWrapper,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    operation: str,
    submission: str,
) -> None:
    world = ciencia_world(settings, tmp_path, monkeypatch)
    assignment = _accountant(world, manage=True)
    uid = assignment.pk
    with tenant_context(world.tenant_id):
        head = _ready_head(world, operation)
        _open_issue(world, head.client_id)
        before = _authority_effects(head.client_id)
    _withdraw_at_lock(world, assignment, monkeypatch)
    with tenant_context(world.tenant_id):
        outcome = _command(
            world,
            assignment.user,
            operation,
            head.version - (submission == "stale"),
            invalid=submission == "invalid",
        )
        assert _authority_effects(head.client_id) == before
        assert isinstance(outcome, Http404), outcome
        _assert_withdrawal(assignment, uid)


def test_a_client_missing_at_lock_acquisition_is_not_found(
    settings: SettingsWrapper,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = ciencia_world(settings, tmp_path, monkeypatch)
    lock = ClientCompany.objects.select_for_update
    # Emulate the lock lookup returning no row after the successful visible read.
    monkeypatch.setattr(
        ClientCompany.objects, "select_for_update", lambda: lock().none()
    )
    with tenant_context(world.tenant_id):
        before = _authority_effects(world.authority.client_id)
        outcome = _command(world, world.capture.setup.graph.actor, "revoke", 1)
        assert isinstance(outcome, Http404), outcome
        assert _authority_effects(world.authority.client_id) == before


@pytest.mark.parametrize(
    "case",
    [
        pytest.param(("invalid-form", "withdraw", 404), id="withdraw-invalid"),
        pytest.param(("stale-form", "withdraw", 404), id="withdraw-stale"),
        pytest.param(("multipart", "withdraw", 404), id="withdraw-multipart"),
        pytest.param(("bad-evidence", "withdraw", 404), id="withdraw-evidence"),
        pytest.param(("bad-evidence", "allowed", 422), id="allowed-evidence"),
        pytest.param(("invalid-form", "non-manager", 403), id="visible-403"),
        pytest.param(("invalid-form", "invisible", 404), id="invisible-404"),
        pytest.param(("invalid-form", "allowed", 422), id="allowed-422"),
        pytest.param(("stale-form", "allowed", 409), id="allowed-409"),
        pytest.param(("multipart", "allowed", 302), id="allowed-multipart"),
        pytest.param(("bad-code", "allowed", 422), id="bad-code"),
        pytest.param(("bad-dates", "allowed", 422), id="bad-dates"),
        pytest.param(("bad-transition", "allowed", 409), id="bad-transition"),
    ],
)
def test_the_real_post_gates_diagnostics_and_quarantine(
    settings: SettingsWrapper,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    case: tuple[str, str, int],
) -> None:
    submission, access, status = case
    world = ciencia_world(settings, tmp_path, monkeypatch)
    assignment = _accountant(world, manage=access in {"withdraw", "allowed"})
    uid = assignment.pk
    setup = world.capture.setup
    with tenant_context(world.tenant_id):
        head = (
            world.authority
            if submission == "bad-transition"
            else _ready_head(world, "declare")
        )
        before = _authority_effects(head.client_id)
        docs = Document.objects.filter(client_id=head.client_id).count()
        intakes = DocumentIntake.objects.filter(client_id=head.client_id).count()
    if access == "withdraw":
        _withdraw_at_lock(world, assignment, monkeypatch)
    target = setup.other_client.pk if access == "invisible" else head.client_id
    browser = setup.firm(assignment.user)
    browser.raise_request_exception = False
    data = {
        "expected_version": head.version - (submission == "stale-form"),
        "code": "invalido" if submission == "bad-code" else head.code,
        "valid_from": "invalido" if submission == "invalid-form" else head.valid_from,
        "valid_to": "2000-01-01" if submission == "bad-dates" else "",
        "evidence": upload(
            "client.pfx" if submission == "bad-evidence" else "competent-proof.pdf",
            PDF,
        ),
    }
    with patch.object(default_storage, "save", wraps=default_storage.save) as save:
        response = browser.post(
            reverse("client-authority-action", args=[target, "ciencia", "declarar"]),
            data,
        )
    assert response.status_code == status
    writes = int(status == 302)
    assert save.call_count == writes
    quarantine = tmp_path / "media" / "quarantine"
    assert [
        entry.read_bytes() for entry in quarantine.rglob("*") if entry.is_file()
    ] == ([PDF] if writes else [])
    with tenant_context(world.tenant_id):
        if access == "withdraw":
            _assert_withdrawal(assignment, uid)
        assert (
            Document.objects.filter(client_id=head.client_id).count() == docs + writes
        )
        assert (
            DocumentIntake.objects.filter(client_id=head.client_id).count()
            == intakes + writes
        )
        if not writes:
            assert _authority_effects(head.client_id) == before
        else:
            declared = AuthorityRecord.objects.get(supersedes=head)
            assert declared.evidence_document_id is not None
            assert declared.declared_by_id == assignment.user_id


@pytest.mark.parametrize(
    "case",
    [
        pytest.param(("assess", "", 404), id="withdraw-assess-note"),
        pytest.param(("assess", "", 422), id="allowed-assess-note"),
        pytest.param(("assess", NOTE, 404), id="withdraw-assess"),
        pytest.param(("verify", "", 404), id="withdraw-verify"),
        pytest.param(("revoke", "", 404), id="withdraw-revoke"),
    ],
)
def test_portfolio_withdrawal_wins_at_the_lock_through_each_real_command_post(
    settings: SettingsWrapper,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    case: tuple[str, str, int],
) -> None:
    """A blank Annex II note passes the form; only the admitted command diagnoses it."""
    operation, note, status = case
    action = {
        "assess": "avaliar_conclusiva",
        "verify": "verificar",
        "revoke": "revogar",
    }[operation]
    world = ciencia_world(settings, tmp_path, monkeypatch)
    assignment = _accountant(world, manage=True)
    uid = assignment.pk
    browser = world.capture.setup.firm(assignment.user)
    browser.raise_request_exception = False
    media = tmp_path / "media"
    with tenant_context(world.tenant_id):
        head = _ready_head(world, operation)
        _open_issue(world, head.client_id)
        before = _authority_effects(head.client_id), _stored(head.client_id, media)

    data: dict[str, object] = {"expected_version": head.version}
    if operation == "assess":
        data.update(
            conclusive_manifestation_annex_ii="true",
            conclusive_manifestation_note=note,
        )
    if status == 404:
        _withdraw_at_lock(world, assignment, monkeypatch)
    with (
        override_settings(DEBUG=False),
        patch.object(default_storage, "save", wraps=default_storage.save) as save,
    ):
        response = browser.post(
            reverse(
                "client-authority-action", args=[head.client_id, "ciencia", action]
            ),
            data,
        )
    assert response.status_code == status
    assert save.call_count == 0
    with tenant_context(world.tenant_id):
        if status == 404:
            _assert_withdrawal(assignment, uid)
        current = authority.head_record(head.client_id, "ciencia")
        assert current is not None
        assert (current.pk, current.version) == (head.pk, head.version)
        assert (
            _authority_effects(head.client_id),
            _stored(head.client_id, media),
        ) == before
    body = response.content.decode()
    note_reason = "Registre a nota OG-R6 para aplicar o menor prazo do Anexo II."
    if status == 404:
        assert "Este endereço não existe ou não está disponível." in body
        assert note_reason not in body
        assert "Nada foi salvo" not in body
    else:
        assert note_reason in body
