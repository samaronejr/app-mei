"""Registration, projection and byte retention share the same evidence facts.

Rulings R3 and R4: one day decoder drives the register and the date projection;
one review case holds every exact original offered for a pending day, and its
open members and document purge claims fence each other.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, date, datetime
from hashlib import sha256
from importlib import import_module, util
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any, NamedTuple
from unittest.mock import patch
from uuid import uuid4

import pytest
from django.apps import apps
from django.core.exceptions import ValidationError
from django.core.files.storage import default_storage
from django.db import DatabaseError, models, transaction

from apps.audit.models import Event
from apps.core.tenancy import tenant_context
from apps.cycles.evidence import DocumentIntake
from apps.cycles.retention_records import ContentPurgeClaim
from apps.cycles.retention_tasks import purge_tenant
from apps.cycles.scanning import FakeScanner
from apps.obligations.fiscal_ingest import FiscalSource, prepare_fiscal_document
from apps.obligations.models import (
    Document,
    FiscalRevision,
    Obligation,
    RevisionArtifact,
)
from tests.obligations.fiscal_fixtures import dated, nfe
from tests.obligations.test_fiscal_documents import document, revision_of, setup

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from apps.obligations.fiscal_ingest import PreparedFiscalDocument
    from tests.portal.request_fixtures import PortalSetup

__all__ = ["setup"]

pytestmark = pytest.mark.django_db(transaction=True)
ISSUED = date(2026, 9, 15)
VERIFIED = date(2026, 9, 16)
DAY = "2026-09-16T08:00:00-03:00"
LAST = "9999-10-02T08:00:00-03:00"
TOO_LATE = "9999-10-03T08:00:00-03:00"
PURGE_ON = datetime(2026, 10, 7, 12, tzinfo=UTC)
RETAINED = "fiscal.authorization_evidence_retained"
DATES = "apps.obligations.fiscal_dates"
STAFF = "equipe:nfe_recebidas"


@pytest.fixture(autouse=True)
def _collation_stable_keys() -> Iterator[None]:
    """Draw storage keys that sort the same in Python and in the database.

    Random base64url keys can order differently under the database collation than
    under Python's `sorted`, which the sweep's claim descriptor uses; that existing
    mismatch is reported separately. Lowercase hex keys keep these sweeps exact.
    """
    stable = SimpleNamespace(token_urlsafe=lambda _size: "k" + uuid4().hex)
    with patch("apps.obligations.models.documents.secrets", stable):
        yield


def prepare(
    setup: PortalSetup, payload: bytes, version: str = "12", namespace: str = STAFF
) -> PreparedFiscalDocument:
    graph = setup.graph
    context = FiscalSource(
        graph.tenant.pk,
        graph.client.pk,
        "importacao_equipe",
        "",
        version,
        "fake",
        "destinatario",
        namespace,
        "",
        graph.actor,
        None,
    )
    with patch(
        "apps.obligations.fiscal_ingest.scanner_from_settings",
        return_value=FakeScanner(),
    ):
        result = prepare_fiscal_document(context, payload_bytes=payload, summary=None)
    assert result is not None
    return result


def register(setup: PortalSetup, prepared: PreparedFiscalDocument) -> str:
    """The disposition, or the refusal, as one comparable value."""
    try:
        with tenant_context(setup.graph.tenant.pk):
            result = prepared.register("held-original-test")
    except (ValidationError, DatabaseError) as error:
        return f"refused:{getattr(error, 'code', None) or type(error).__name__}"
    return str(getattr(result, "outcome", "no explicit disposition"))


class Case(NamedTuple):
    """Stored provenance, offered receipt time and what both readers conclude."""

    provenance: object
    offer: str
    outcome: str
    basis: str | None = None
    day: date | None = None


AUTHORIZATION = "authorization"
NULL_DAY = {"authorized_on": None}
STORED_DAY = {"authorized_on": "2026-09-16"}


@pytest.mark.parametrize(
    "case",
    [
        pytest.param(Case({}, "", "accepted", "issue_date", ISSUED), id="missing"),
        pytest.param(
            Case(NULL_DAY, "", "accepted", "issue_date", ISSUED), id="inner-null"
        ),
        pytest.param(
            Case(NULL_DAY, DAY, "held", "issue_date", ISSUED), id="null-then-day"
        ),
        pytest.param(
            Case(STORED_DAY, "", "unchanged", AUTHORIZATION, VERIFIED),
            id="day-then-absent",
        ),
        pytest.param(
            Case(STORED_DAY, DAY, "accepted", AUTHORIZATION, VERIFIED), id="same-day"
        ),
        pytest.param(
            Case(
                {"authorized_on": "2026-09-17"},
                DAY,
                "conflict",
                AUTHORIZATION,
                date(2026, 9, 17),
            ),
            id="different-day",
        ),
        pytest.param(
            Case({"authorized_on": "20260916"}, DAY, "conflict"), id="compact"
        ),
        pytest.param(Case({"authorized_on": "2026-W38-3"}, "", "conflict"), id="week"),
        pytest.param(
            Case({"authorized_on": "2026-09-16T08:00:00"}, "", "conflict"),
            id="datetime",
        ),
        pytest.param(Case({"authorized_on": ""}, "", "conflict"), id="blank"),
        pytest.param(
            Case({"authorized_on": "2026-02-31"}, DAY, "conflict"), id="impossible"
        ),
        pytest.param(Case({"authorized_on": True}, "", "conflict"), id="bool"),
        pytest.param(Case({"authorized_on": 20260916}, "", "conflict"), id="number"),
        pytest.param(Case({"authorized_on": {}}, "", "conflict"), id="nested-object"),
        pytest.param(Case(None, "", "conflict"), id="outer-json-null"),
        pytest.param(Case([], DAY, "conflict"), id="outer-array"),
        pytest.param(
            Case(
                {"authorized_on": "9999-10-02"},
                LAST,
                "accepted",
                AUTHORIZATION,
                date(9999, 10, 2),
            ),
            id="last-usable",
        ),
        pytest.param(
            Case({"authorized_on": "9999-10-03"}, "", "conflict"), id="stored-too-late"
        ),
        pytest.param(
            Case({}, TOO_LATE, "conflict", "issue_date", ISSUED), id="offered-too-late"
        ),
    ],
)
def test_stored_day_has_one_meaning_for_registration_and_projection(
    setup: PortalSetup, case: Case
) -> None:
    # An ordinary invoice without a bound day carries an inner null: absent.
    assert register(setup, prepare(setup, nfe(), "11")) == "accepted"
    fiscal = document(setup)
    prior = revision_of(fiscal)
    tid = setup.graph.tenant.pk
    with tenant_context(tid):
        # Historical input is written once; no append-only guard is disabled.
        stored = FiscalRevision.objects.create(
            tenant_id=tid,
            client_id=fiscal.client_id,
            document=fiscal,
            source_namespace=prior.source_namespace,
            provider_version="12",
            semantic_digest=prior.semantic_digest,
            fiscal_state=prior.fiscal_state,
            provenance=(
                models.Value(None, output_field=models.JSONField())
                if case.provenance is None
                else case.provenance
            ),
        )
        fiscal.current_revision = stored
        fiscal.save(update_fields=["current_revision"])
    prepared = prepare(setup, dated(case.offer) if case.offer else nfe())
    outcome = register(setup, prepared)
    current = document(setup)
    assert current.current_revision_id == stored.pk
    assert revision_of(current).provenance == case.provenance
    assert revision_of(current).semantic_digest == prior.semantic_digest
    with tenant_context(tid):
        linked = RevisionArtifact.objects.filter(
            revision=stored, document=prepared.original
        ).exists()
    assert linked == (case.outcome == "accepted")
    assert outcome == case.outcome
    assert (current.fiscal_state == "incerta") == (case.outcome == "conflict")
    assert util.find_spec(DATES) is not None, "no shared date projection"
    dates = import_module(DATES).CienciaDates.from_document(current)
    if case.basis is None:
        assert dates is None
    else:
        assert dates is not None
        assert (dates.deadline_basis, dates.basis_date) == (case.basis, case.day)
        assert dates.general_deadline <= date.max


def test_an_unusable_offer_creates_no_fresh_revision_or_hold(
    setup: PortalSetup,
) -> None:
    outcome = register(setup, prepare(setup, dated(TOO_LATE)))
    with tenant_context(setup.graph.tenant.pk):
        assert not FiscalRevision.objects.exists()
        assert not RevisionArtifact.objects.exists()
    assert outcome == "refused:unusable_authorization_day"


def _membership() -> tuple[Any, Any]:
    """The review models, read from the registry so a parent fails by assertion."""
    catalog = apps.all_models["obligations"]
    case = catalog.get("fiscalauthorizationhold")
    member = catalog.get("fiscalholdmember")
    assert case is not None, "no review case"
    assert member is not None, "no immutable member for each exact original"
    return case, member


def _members(member: type[models.Model], hold: models.Model) -> set[object]:
    rows = member._default_manager.filter(hold=hold)
    return set(rows.values_list("document_id", flat=True))


def _age(setup: PortalSetup, *originals: Document) -> None:
    tid = setup.graph.tenant.pk
    with tenant_context(tid):
        aged = Obligation.objects.create(
            tenant_id=tid,
            client=setup.graph.client,
            obligation_type_id="DAS",
            competence_month=date(2018, 9, 1),
            nominal_due_date=date(2018, 10, 20),
            resolved_due_date=date(2018, 10, 20),
        )
        Document.objects.filter(pk__in=[item.pk for item in originals]).update(
            obligation=aged
        )


def _claim(original: Document) -> ContentPurgeClaim:
    intake = DocumentIntake.objects.get(document=original)
    return ContentPurgeClaim.objects.create(
        tenant_id=original.tenant_id,
        client_id=original.client_id,
        content_kind="document",
        content_id=original.pk,
        storage_keys=sorted({original.storage_key, intake.quarantine_key} - {""}),
    )


def _refused(statement: Callable[[], object]) -> str:
    try:
        with transaction.atomic():
            statement()
    except DatabaseError as error:
        return str(error)
    return ""


def test_every_open_member_survives_an_otherwise_eligible_purge(
    setup: PortalSetup,
) -> None:
    register(setup, prepare(setup, nfe()))
    fiscal = document(setup)
    a = prepare(setup, dated(DAY))
    b = prepare(setup, dated("2026-09-16T09:00:00-03:00"))
    c = prepare(setup, nfe(total="99.00"))
    _age(setup, a.original, b.original, c.original)
    assert [register(setup, offer) for offer in (a, b, b)] == ["held"] * 3
    case, member = _membership()
    tid = setup.graph.tenant.pk
    held = [a.original.pk, b.original.pk]
    with tenant_context(tid):
        [hold] = case._default_manager.filter(resolution="")
        assert _members(member, hold) == set(held)
        events = Event.objects.filter(action=RETAINED, object_id=str(hold.pk))
        assert events.count() == len(held)
        assert not RevisionArtifact.objects.filter(document_id__in=held).exists()
        assert document(setup).current_revision_id == fiscal.current_revision_id
    dry = purge_tenant(tid, dry_run=True, now=PURGE_ON)
    assert (dry["held"], dry["eligible"]) == (2, 1)
    with tenant_context(tid):
        assert not ContentPurgeClaim.objects.exists()
    live = purge_tenant(tid, dry_run=False, now=PURGE_ON)
    assert (live["held"], live["purged"]) == (dry["held"], dry["eligible"])
    with tenant_context(tid):
        claimed = ContentPurgeClaim.objects.values_list("content_id", flat=True)
        assert list(claimed) == [c.original.pk]
    for retained in (a.original, b.original):
        with default_storage.open(retained.storage_key, "rb") as stored:
            assert sha256(stored.read()).hexdigest() == retained.sha256
    assert not default_storage.exists(c.original.storage_key)
    with tenant_context(tid):
        case._default_manager.filter(pk=hold.pk).update(resolution="revisada")
    assert purge_tenant(tid, dry_run=False, now=PURGE_ON)["purged"] == len(held)
    assert not any(default_storage.exists(x.original.storage_key) for x in (a, b))


def test_another_open_case_keeps_protecting_a_shared_original(
    setup: PortalSetup,
) -> None:
    other = "equipe:outra"
    for namespace in (STAFF, other):
        register(setup, prepare(setup, nfe(), namespace=namespace))
    shared = prepare(setup, dated(DAY))
    again = replace(shared, context=replace(shared.context, source_namespace=other))
    _age(setup, shared.original)
    assert [register(setup, offer) for offer in (shared, again)] == ["held"] * 2
    case, member = _membership()
    tid = setup.graph.tenant.pk
    with tenant_context(tid):
        first, second = case._default_manager.order_by("created_at")
        assert first.revision_id != second.revision_id
        assert _members(member, first) == _members(member, second)
        case._default_manager.filter(pk=first.pk).update(resolution="revisada")
    counts = purge_tenant(tid, dry_run=False, now=PURGE_ON)
    assert (counts["held"], counts["purged"]) == (1, 0)
    assert default_storage.exists(shared.original.storage_key)


def test_a_purge_claim_that_won_first_refuses_a_prepared_offer(
    setup: PortalSetup,
) -> None:
    register(setup, prepare(setup, nfe()))
    prepared = prepare(setup, dated(DAY))
    tid = setup.graph.tenant.pk
    with tenant_context(tid):
        claim = _claim(prepared.original)
        claim.error_code = "storage_failed"
        claim.save(update_fields=["error_code"])
    outcome = register(setup, prepared)
    with tenant_context(tid):
        assert not Event.objects.filter(action=RETAINED).exists()
        assert Document.objects.get(pk=prepared.original.pk).purged_at is None
        assert not RevisionArtifact.objects.filter(document=prepared.original).exists()
    assert outcome == "refused:retained_original_unavailable"


def test_the_database_fences_claims_and_never_reopens_a_resolved_case(
    setup: PortalSetup,
) -> None:
    register(setup, prepare(setup, nfe()))
    prepared = prepare(setup, dated(DAY))
    assert register(setup, prepared) == "held"
    case, member = _membership()
    tid = setup.graph.tenant.pk
    with tenant_context(tid):
        [hold] = case._default_manager.filter(resolution="")
        assert _members(member, hold) == {prepared.original.pk}
        assert "held for review" in _refused(lambda: _claim(prepared.original))
        rows = case._default_manager.filter(pk=hold.pk)
        assert rows.update(resolution="revisada") == 1
        _claim(prepared.original)
        assert "resolution is final" in _refused(lambda: rows.update(resolution=""))
    assert register(setup, prepared) == "unchanged"
    with tenant_context(tid):
        assert not case._default_manager.filter(resolution="").exists()
        assert Event.objects.filter(action=RETAINED).count() == 1


def test_the_database_admits_no_claimed_or_duplicate_original(
    setup: PortalSetup,
) -> None:
    register(setup, prepare(setup, nfe()))
    first = prepare(setup, dated(DAY))
    assert register(setup, first) == "held"
    late = prepare(setup, dated("2026-09-16T10:00:00-03:00"))
    case, member = _membership()
    tid = setup.graph.tenant.pk
    with tenant_context(tid):
        [hold] = case._default_manager.filter(resolution="")
        scope = {"tenant_id": tid, "client_id": hold.client_id}
        _claim(late.original)
        claimed = _refused(
            lambda: member._default_manager.create(
                **scope, hold=hold, document=late.original
            )
        )
        duplicate = _refused(
            lambda: member._default_manager.create(
                **scope,
                hold=case._default_manager.create(
                    **scope,
                    revision_id=hold.revision_id,
                    offered_on=hold.offered_on,
                    resolution="revisada",
                ),
                document=first.original,
            )
        )
    assert "no longer available" in claimed
    assert "already held for this fiscal revision" in duplicate
