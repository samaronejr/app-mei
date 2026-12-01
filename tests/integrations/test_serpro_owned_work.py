"""Billed SERPRO refusal work converges for independent database sessions.

A 403 is owned in the transaction that records its result (AXRM-045 core-b): live
finalization, or the journal restore that settles a result the database lost.
"""

from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, BrokenBarrierError
from uuid import uuid4

import pytest
from django.core.management import call_command
from django.db import connection, connections
from django.test import override_settings

from apps.audit.models import Event
from apps.clients.models import ClientCompany
from apps.core.tenancy import tenant_context
from apps.integrations import call_protocol
from apps.integrations.budget_models import ProviderBudget, ProviderReservation
from apps.integrations.budget_settlement import billing_result
from apps.integrations.call_contracts import CallResult, Claim
from apps.integrations.call_dispatch import begin_io, record_result, transmit
from apps.integrations.call_models import CallState, ProviderCall
from apps.integrations.models import ClientProviderLink, IntegrationIssue
from apps.integrations.serpro.models import ACTIVE_STATES, FirmIntegrationIssue
from apps.integrations.serpro.work import PROC_MISSING
from tests.fakes.serpro import FakeSerpro
from tests.integrations.pagtoweb_support import denied
from tests.integrations.serpro_retry_support import (
    client_dispatch,
    provider_link,
    spend_link,
)
from tests.integrations.test_provider_restore import restore_before_call

pytestmark = pytest.mark.django_db(transaction=True)
__all__ = ["provider_link", "spend_link"]
# A6: 020 is the firm's procurador token missing or expired.
TERMO_020 = "AcessoNegado-ICGERENCIADOR-020"


def _second_link(link: ClientProviderLink) -> ClientProviderLink:
    """Another client of the same firm connection."""
    with tenant_context(link.tenant_id):
        other = ClientCompany.objects.create(
            tenant_id=link.tenant_id,
            legal_name="Outro sintetico",
            cnpj="11444777000161",
            is_mei=True,
        )
        return ClientProviderLink.objects.create(
            tenant_id=link.tenant_id,
            client=other,
            connection=link.connection,
            provider_company_ref="synthetic-company-b",
            status="ativa",
        )


def _sent(
    link: ClientProviderLink, origin: str
) -> tuple[ProviderCall, Claim, CallResult]:
    """Reserve, claim, send and journal one SP-DAS call, not yet finalized."""
    row, ticket, adapter = client_dispatch(link, origin)
    dispatch = begin_io(ticket)
    result = billing_result(dispatch.receipt, transmit(dispatch, adapter))
    record_result(dispatch, result)
    return row, ticket, result


def _firm_issue(link: ClientProviderLink, rows: list[ProviderCall]) -> None:
    """One owned, minimized firm issue citing exactly these calls; no client work."""
    with tenant_context(link.tenant_id):
        issues = list(
            FirmIntegrationIssue.objects.filter(
                connection=link.connection,
                reason=PROC_MISSING,
                state__in=ACTIVE_STATES,
            )
        )
        assert len(issues) == 1, issues
        issue = issues[0]
        assert issue.owner_id is not None
        assert sorted(issue.evidence_refs) == sorted(str(row.pk) for row in rows)
        assert (
            Event.objects.filter(
                action="integrations.firm_issue_opened", object_id=str(issue.pk)
            ).count()
            == 1
        )
        assert not IntegrationIssue.objects.exists()


def test_two_finalized_403s_converge_on_one_firm_issue(
    spend_link: ClientProviderLink,
) -> None:
    # Given two clients of one firm, each with a billed SERPRO 403 of the firm's
    # procurador token, sent and journaled but not yet finalized.
    other = _second_link(spend_link)
    with FakeSerpro((denied(code=TERMO_020), denied(code=TERMO_020))) as peer:
        sent = [_sent(link, peer.origin) for link in (spend_link, other)]
        assert len(peer.requests) == 2
    # Bounded below the sessions' statement timeout: a finalization that cannot
    # reach the lookup while the other waits there breaks it, never a statement.
    absent = Barrier(2, timeout=5)
    together: list[bool] = []

    def finalize(ticket: Claim, result: CallResult) -> int:
        stopped = False

        def after_query(
            execute: Callable[..., object],
            sql: str,
            params: object,
            many: bool,
            context: object,
        ) -> object:
            nonlocal stopped
            value = execute(sql, params, many, context)
            if (
                not stopped
                and sql.startswith("SELECT")
                and 'FROM "integrations_firmintegrationissue"' in sql
            ):
                stopped = True
                try:
                    absent.wait()
                except BrokenBarrierError:
                    together.append(False)
                else:
                    together.append(True)
            return value

        try:
            with connection.cursor() as cursor:
                cursor.execute("SET ROLE app_runtime")
                cursor.execute("SET statement_timeout = '10s'")
                cursor.execute("SELECT pg_backend_pid()")
                backend = cursor.fetchone()
                assert backend is not None
            with connection.execute_wrapper(after_query):
                assert call_protocol.finalize(ticket, result)
            return int(backend[0])
        finally:
            connections.close_all()

    # When both finalizations pass the firm-issue lookup before either inserts.
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(finalize, ticket, result) for _, ticket, result in sent]
        backends = [future.result(timeout=15) for future in futures]
    # Then both reached the owner lookup together, holding no budget lock, and
    # both commit, on two sessions, owning one firm issue that cites both; each
    # billed 403 settles its own reservation.
    assert together == [True, True]
    assert len(set(backends)) == 2
    rows = [row for row, _, _ in sent]
    _firm_issue(spend_link, rows)
    with tenant_context(spend_link.tenant_id):
        states = ProviderReservation.objects.filter(call__in=rows)
        assert sorted(states.values_list("state", flat=True)) == ["known", "known"]
        assert ProviderBudget.objects.get().known_liability == 2 * 240_000


def test_a_restored_403_is_owned_by_the_restore_that_settles_it(
    spend_link: ClientProviderLink,
) -> None:
    # Given a billed SERPRO 403 of the firm's procurador token, newer than a
    # restored database that has neither its call nor the work it opened.
    with FakeSerpro((denied(code=TERMO_020),)) as peer:
        row, ticket, adapter = client_dispatch(spend_link, peer.origin)
        result = call_protocol._perform_once(ticket, adapter)
        assert (result.state, result.billed) == (CallState.DENIED, "sim")
    restore_before_call()
    with connection.cursor() as cursor:
        cursor.execute("RESET ROLE")
        try:
            cursor.execute("DELETE FROM integrations_firmintegrationissue")
        finally:
            cursor.execute("SET ROLE app_runtime")
    # When the independent journal is reconciled, twice.
    with override_settings(PROVIDERS_PAUSED=True):
        for _ in range(2):
            call_command("reconcile_provider_operations", restore_ref=str(uuid4()))
    # Then the restore that settled the 403 owned it, once.
    _firm_issue(spend_link, [row])
