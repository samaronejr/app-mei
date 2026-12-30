"""The statutory rights channel, and the guard that keeps PII out of the audit trail.

The PII guard is the load-bearing part. `audit_event` and `audit_platformevent` reject
`UPDATE` and `DELETE` for every role including the table owner, so anything written
into them is permanent. LGPD art. 18 grants erasure rights. A CPF in `metadata` would
therefore be an unerasable store of exactly the data the law grants rights over —
which is why events carry `object_type` and `object_id` and nothing more.
"""

import re
from collections.abc import Iterable
from datetime import UTC, datetime
from http import HTTPStatus
from unittest.mock import Mock

import pytest
from django.conf import settings
from django.core import mail
from django.db import transaction
from django.test import Client, RequestFactory
from pytest_django.fixtures import (
    DjangoCaptureOnCommitCallbacks,
    SettingsWrapper,
)

from apps.audit.models import (
    AuditAction,
    DataSubjectRelationship,
    DataSubjectRequest,
    DataSubjectRequestType,
    Event,
    PlatformEvent,
)
from apps.core.rls import is_exempt_from_tenant_policy
from apps.core.tenancy import tenant_context
from apps.lgpd.views import data_subject_request_view
from apps.tenants.models import Tenant

pytestmark = pytest.mark.django_db(transaction=True)

DSR_URL = "/lgpd/solicitacao/"

# A CPF is 11 digits. A CNPJ is 14 characters — alphanumeric from July 2026 — with a
# two-digit check suffix.
#
# Every separator is optional in both, because `normalize_document` strips the mask
# before the value reaches the column: the realistic leak this guard exists to catch
# is `metadata={"cnpj": company.cnpj}`, which carries the BARE form. A CNPJ pattern
# requiring the mask could not match anything the database actually holds, so that
# half of the guard scanned real rows and was structurally incapable of finding a
# document in them.
#
# Widening costs nothing in precision: both patterns still demand a full-length run
# bounded by `\b` and ending in two digits, which no UUID (in any casing), timestamp,
# action slug or identifier the audit tables carry can satisfy. The controls below
# assert exactly that, in both directions.
CPF_SHAPE = re.compile(r"\b\d{3}\.?\d{3}\.?\d{3}-?\d{2}\b")
CNPJ_SHAPE = re.compile(
    r"\b[A-Z0-9]{2}\.?[A-Z0-9]{3}\.?[A-Z0-9]{3}/?[A-Z0-9]{4}-?\d{2}\b",
)


@pytest.fixture(autouse=True)
def _urls(settings: SettingsWrapper) -> None:
    settings.ROOT_URLCONF = "tests.accounts.urls"
    settings.ALLOWED_HOSTS = ["testserver", ".localhost", "localhost"]


@pytest.fixture
def tenant() -> Tenant:
    return Tenant.objects.create(name="Alpha", slug="alpha")


VALID_REQUEST = {
    "requester_name": "Maria Souza",
    "cpf": "529.982.247-25",
    "email": "maria@exemplo.example",
    "relationship": DataSubjectRelationship.HOLDER,
    "request_type": DataSubjectRequestType.DELETION,
    "detail": "Solicito a exclusão dos meus dados.",
}


def test_a_valid_submission_creates_one_request_and_sends_one_email(
    django_capture_on_commit_callbacks: DjangoCaptureOnCommitCallbacks,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Given an anonymous data subject — art. 18 rights belong to the subject, not to
    # an account holder, and most of the people processed here have no login at all
    client = Client()
    stamped_at = datetime(2026, 8, 10, 12, tzinfo=UTC)
    clock = Mock(return_value=stamped_at)
    monkeypatch.setattr("apps.lgpd.views.now", clock)

    # When they submit the form
    with django_capture_on_commit_callbacks(execute=True):
        response = client.post(DSR_URL, VALID_REQUEST)

    # Then exactly one request is recorded and the encarregado is notified once
    assert response.status_code == HTTPStatus.FOUND
    assert DataSubjectRequest.objects.count() == 1
    assert len(mail.outbox) == 1
    assert settings.LGPD_ENCARREGADO_EMAIL in mail.outbox[0].to

    dsr = DataSubjectRequest.objects.get()
    assert dsr.request_type == DataSubjectRequestType.DELETION
    assert dsr.cpf == VALID_REQUEST["cpf"]
    assert dsr.encarregado_notified_at == stamped_at
    clock.assert_called_once_with()

    message = mail.outbox[0].body
    assert str(dsr.pk) in message
    assert dsr.request_type in message
    assert dsr.relationship in message
    assert dsr.requester_name not in message
    assert dsr.cpf not in message
    assert dsr.email not in message
    assert dsr.detail not in message


def test_a_send_failure_is_durable_and_never_surfaces_from_the_callback(
    django_capture_on_commit_callbacks: DjangoCaptureOnCommitCallbacks,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Given the encarregado's mail server is unavailable
    error = RuntimeError("SMTP indisponível")
    unavailable = Mock(side_effect=error)
    captured = Mock()
    monkeypatch.setattr("apps.lgpd.views.send_mail", unavailable)
    monkeypatch.setattr("sentry_sdk.capture_exception", captured)

    # When an anonymous data subject files a legal request
    with django_capture_on_commit_callbacks(execute=True):
        response = Client(raise_request_exception=False).post(
            DSR_URL,
            VALID_REQUEST,
            follow=True,
        )

    # Then the filing survives the delivery failure. Losing this row would silently
    # erase the statutory request merely because a separate notification failed.
    dsr = DataSubjectRequest.objects.get()
    assert dsr.encarregado_notified_at is None
    assert dsr.notification_last_error == str(error)
    assert VALID_REQUEST["cpf"] not in dsr.notification_last_error
    assert "Uma solicitação de titular" not in dsr.notification_last_error
    unavailable.assert_called_once()
    captured.assert_called_once_with(error)
    assert response.status_code == HTTPStatus.OK
    assert "Sua solicitação foi registrada" in response.content.decode()


def test_a_rolled_back_submission_never_runs_its_notification(
    django_capture_on_commit_callbacks: DjangoCaptureOnCommitCallbacks,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Given a notification registered by an intake transaction
    send = Mock()
    monkeypatch.setattr("apps.lgpd.views.send_mail", send)
    request = RequestFactory().post(DSR_URL, VALID_REQUEST)

    # When later work makes that transaction roll back
    with (
        django_capture_on_commit_callbacks(execute=True),
        transaction.atomic(),
    ):
        data_subject_request_view(request)
        transaction.set_rollback(True)

    # Then commit-dependent work never runs against a row that does not exist
    assert DataSubjectRequest.objects.count() == 0
    send.assert_not_called()


def test_the_submission_is_recorded_as_a_platform_event_without_the_cpf(
    django_capture_on_commit_callbacks: DjangoCaptureOnCommitCallbacks,
) -> None:
    # Given a submitted request
    with django_capture_on_commit_callbacks(execute=True):
        Client().post(DSR_URL, VALID_REQUEST)

    # When the audit record is read
    event = PlatformEvent.objects.get(action=AuditAction.DSR_SUBMITTED)

    # Then it names the request, not the document number. The audit trail is
    # append-only; a CPF written there could never be erased.
    dsr = DataSubjectRequest.objects.get()
    assert event.metadata["request_id"] == str(dsr.pk)
    assert VALID_REQUEST["cpf"] not in str(event.metadata)
    assert VALID_REQUEST["cpf"] not in event.subject


def test_an_incomplete_submission_is_rejected_without_creating_a_row() -> None:
    # Given a submission missing the CPF
    incomplete = {**VALID_REQUEST, "cpf": ""}

    # When it is posted
    response = Client().post(DSR_URL, incomplete)

    # Then nothing is recorded and no mail is sent
    assert response.status_code == HTTPStatus.BAD_REQUEST
    assert DataSubjectRequest.objects.count() == 0
    assert mail.outbox == []


def test_the_intake_route_is_reachable_without_authentication() -> None:
    # Given no session at all
    # When the form is requested
    response = Client().get(DSR_URL)

    # Then it is served. Gating it would put an access wall in front of a statutory
    # obligation owed to people who have no account here.
    assert response.status_code == HTTPStatus.OK


def test_the_request_table_is_allow_listed_and_not_append_only(
    django_capture_on_commit_callbacks: DjangoCaptureOnCommitCallbacks,
) -> None:
    # Given the row-level-security allow-list
    # When the table is classified
    assert is_exempt_from_tenant_policy("audit_datasubjectrequest")

    # Then, unlike the audit tables, its rows can be erased — which is the point, as
    # it holds a CPF and the subject may later ask for it to be removed
    with django_capture_on_commit_callbacks(execute=True):
        Client().post(DSR_URL, VALID_REQUEST)
    assert DataSubjectRequest.objects.count() == 1
    DataSubjectRequest.objects.all().delete()
    assert DataSubjectRequest.objects.count() == 0


def _values_of(metadatas: Iterable[dict[str, object]]) -> list[str]:
    return [str(value) for metadata in metadatas for value in metadata.values()]


def _platform_metadata_values() -> list[str]:
    return _values_of(PlatformEvent.objects.values_list("metadata", flat=True))


def _tenant_metadata_values() -> list[str]:
    """Collect Event metadata for every tenant, one tenant's context at a time.

    Read outside a tenant context this returns NOTHING: audit_event is RLS-forced and
    app_runtime holds no bypass, so the fail-closed policy hides every row and the
    scan would silently examine an empty set. `all_objects` does not help — it skips
    the ORM's ContextVar filter, not the database policy. Entering each tenant's
    context in turn is the only way this half of the guard sees anything at all.
    """
    values: list[str] = []
    for tenant in Tenant.objects.all():  # PLATFORM_QUERY_OK: test-only integrity scan
        with tenant_context(tenant.pk):
            values.extend(
                # ALL_OBJECTS_OK: the scan must reach every row this tenant holds,
                # and RLS still bounds it to the context entered above.
                _values_of(Event.all_objects.values_list("metadata", flat=True)),
            )
    return values


def _document_shaped(values: list[str]) -> list[str]:
    return [v for v in values if CPF_SHAPE.search(v) or CNPJ_SHAPE.search(v)]


# Every form a document is written in anywhere near this product. The two BARE CNPJs
# are the load-bearing entries: `normalize_document` strips the mask, so those are the
# only forms a column — and therefore a leak out of one — can hold. The masked forms
# come back out of `apps.fiscal.formatting`, so a value copied off a rendered page is
# in scope too.
STORED_DOCUMENTS = (
    "12ABC34501DE35",
    "12345678000195",
    "52998224725",
)
MASKED_DOCUMENTS = (
    "12.ABC.345/01DE-35",
    "12.345.678/0001-95",
    "529.982.247-25",
)

# What the audit tables genuinely do carry. A guard that fires on any of these would
# be reverted the first time it went red on a release, which is a slower way of having
# no guard at all — so the widening above is asserted not to have reached them.
ORDINARY_METADATA = (
    "ClientCompany",
    "owner",
    "invite_issued",
    "dsr_submitted",
    "EXPORT",
    "csv",
    "12",
    "0198f3c1-6a2b-7c4d-8e9f-0a1b2c3d4e5f",
    "0198F3C1-6A2B-7C4D-8E9F-0A1B2C3D4E5F",
    "0198f3c16a2b7c4d8e9f0a1b2c3d4e5f",
    "0198F3C16A2B7C4D8E9F0A1B2C3D4E5F",
    "2026-07-28T14:30:00+00:00",
    "2026-07-28 14:30:00.123456+00:00",
    "2026-07-28",
    "1785678901.123456",
    "maria@exemplo.example",
)
