"""22-05 ii(b) R7: byte deduplication matches the database's own uniqueness key.

`document_tenant_client_sha256_uniq` keys tenant, client, SHA-256, portal visibility
and obligation, with NULLs equal. Both the normal lookup and the recovery from that
named insertion race must use the same key, so identical bytes under obligations A,
B and none stay three originals in either order, and an unbound upload never reuses
an obligation's row. The race is installed at the stager's own insert, no timing.
"""

from __future__ import annotations

from datetime import date
from hashlib import sha256
from typing import TYPE_CHECKING, Any

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile

from apps.core.tenancy import tenant_context
from apps.cycles import intake
from apps.obligations.models import Document, Obligation
from tests.obligations.fiscal_fixtures import nfe
from tests.obligations.ingest_fixtures import ingest_setup

if TYPE_CHECKING:
    from pathlib import Path

    from pytest_django.fixtures import SettingsWrapper

    from tests.portal.request_fixtures import PortalSetup

pytestmark = pytest.mark.django_db(transaction=True)

BYTES = nfe()


@pytest.fixture
def setup(settings: SettingsWrapper, tmp_path: Path) -> PortalSetup:
    return ingest_setup(settings, tmp_path / "media")


def _obligation(setup: PortalSetup, month: int) -> Obligation:
    period = date(2026, month, 1)
    return Obligation.objects.create(
        tenant=setup.graph.tenant,
        client=setup.graph.client,
        obligation_type_id="DAS",
        competence_month=period,
        nominal_due_date=period,
        resolved_due_date=period,
        portal_visible=True,
    )


def _upload(setup: PortalSetup, obligation: Obligation | None) -> object:
    """The portal vault upload, or how it failed (asserted by the caller)."""
    try:
        return intake.vault_upload(
            setup.portal_user,
            SimpleUploadedFile("nota.xml", BYTES),
            tenant=setup.graph.tenant,
            client=setup.graph.client,
            obligation_id=None if obligation is None else obligation.pk,
        )
    except Exception as error:  # noqa: BLE001 - a wrong-scope lookup fails here
        return f"failed: {type(error).__name__}"


def _scopes() -> list[tuple[object, bool]]:
    return sorted(
        Document.objects.filter(sha256=sha256(BYTES).hexdigest()).values_list(
            "obligation_id", "portal_visible"
        ),
        key=str,
    )


@pytest.mark.parametrize("order", ["A-B-none", "none-B-A"])
def test_identical_bytes_under_each_obligation_are_separate_originals(
    setup: PortalSetup, order: str
) -> None:
    with tenant_context(setup.graph.tenant.pk):
        first, second = _obligation(setup, 8), _obligation(setup, 9)
        named = {"A": first, "B": second, "none": None}
        for name in order.split("-"):
            scope = named[name]
            result = _upload(setup, scope)
            assert isinstance(result, tuple), result
            document, already_sent = result
            expected = None if scope is None else scope.pk
            assert (document.obligation_id, already_sent) == (expected, False), name
        assert _scopes() == sorted(
            [(first.pk, True), (second.pk, True), (None, True)], key=str
        )


def test_an_exact_retry_reuses_only_its_own_scope(setup: PortalSetup) -> None:
    with tenant_context(setup.graph.tenant.pk):
        bound = _obligation(setup, 8)
        first = _upload(setup, bound)
        unbound = _upload(setup, None)
        again = _upload(setup, bound)
        assert isinstance(first, tuple), first
        assert isinstance(unbound, tuple), unbound
        assert isinstance(again, tuple), again
        assert again == (first[0], True)
        assert unbound[0] != first[0]
        assert unbound[0].obligation_id is None


def test_the_named_insertion_race_recovers_the_same_scope_row(
    setup: PortalSetup, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Another scope already holds the bytes; a concurrent upload of THIS scope wins."""
    with tenant_context(setup.graph.tenant.pk):
        bound, other = _obligation(setup, 8), _obligation(setup, 9)
        unrelated = _upload(setup, other)
        assert isinstance(unrelated, tuple), unrelated
        winner: list[Document] = []
        real = intake._store

        def lose_the_race(**kwargs: Any) -> object:  # noqa: ANN401 - _store's own
            winner.append(
                Document.objects.create(
                    tenant=setup.graph.tenant,
                    client=setup.graph.client,
                    obligation=bound,
                    sha256=sha256(BYTES).hexdigest(),
                    original_filename="concurrent.xml",
                    content_type="application/xml",
                    byte_size=len(BYTES),
                    uploaded_by=setup.portal_user,
                )
            )
            return real(**kwargs)

        monkeypatch.setattr(intake, "_store", lose_the_race)
        result = _upload(setup, bound)
        # A lookup that ignores the obligation reuses `unrelated` and never races.
        assert winner, ("the upload reused another scope's row", result)
        assert result == (winner[0], True), result
        assert unrelated[0] != winner[0]


def test_private_and_visible_bytes_stay_split(setup: PortalSetup) -> None:
    """Control (AXRM-012): a staff original is never the client's visible row."""
    with tenant_context(setup.graph.tenant.pk):
        private, _ = intake.staff_upload(
            setup.graph.actor,
            SimpleUploadedFile("nota.xml", BYTES),
            tenant=setup.graph.tenant,
            client=setup.graph.client,
        )
        visible = _upload(setup, None)
        assert isinstance(visible, tuple), visible
        assert visible[0] != private
        assert (private.portal_visible, visible[0].portal_visible) == (False, True)
