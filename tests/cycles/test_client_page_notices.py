"""AXRM-079: what the client pages can say given the records behind them."""

import re
from collections.abc import Callable
from datetime import date
from pathlib import Path
from typing import Final
from unittest.mock import patch
from uuid import uuid4

import pytest
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from django.utils.html import strip_tags
from pytest_django.fixtures import SettingsWrapper

from apps.authz.models import GrantLevel, Role, RoleGrant
from apps.clients.models import OnboardingItem, TaxProfile
from apps.core.tenancy import tenant_context
from apps.cycles.models import ReviewDecision
from apps.cycles.services.review import record_review
from apps.integrations.authority import (
    authority_for,
    declare_authority,
    record_authority_denial,
    verify_authority,
)
from apps.integrations.models import ClientProviderLink
from apps.integrations.serpro.models import PaymentQuery
from apps.integrations.serpro.pagtoweb import PAGE_OPERATION
from apps.integrations.serpro.payments import CHECKS
from apps.integrations.serpro.work import CLIENT_ABSENT
from apps.obligations.models import FederalPayment, Obligation
from tests.cycles.cycle_fixtures import PERIOD
from tests.cycles.document_fixtures import reviewed
from tests.cycles.observation_fixtures import payment_claim
from tests.integrations import test_pagtoweb_panel as panel
from tests.obligations.test_coverage import _generate, _write_fact
from tests.portal.request_fixtures import PortalSetup
from tests.support import rendered_post_form, submit_rendered_form
from tests.ui.test_firm_copy import BLOCKED_REASON, _mark_checklist

pytestmark = pytest.mark.django_db(transaction=True)
setup = panel.setup
TODAY: Final = date(2026, 12, 26)
INTRO: Final = (
    "Itens a conferir no cadastro deste cliente. "
    "O programa não atualiza esta lista automaticamente"
)
NOTICE: Final = (
    "Nenhuma autorização do cliente pode ser usada agora para consultar pagamentos."
)
HINT: Final = "Use Consultar pagamentos"
NO_SOURCE: Final = "Nenhuma fonte informou o pagamento desta obrigação."
Record = Callable[[str, str], None]


@pytest.fixture(autouse=True)
def _clock(
    settings: SettingsWrapper, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings.MEDIA_ROOT = tmp_path
    settings.CLAMAV_ENABLED = True
    monkeypatch.setattr(timezone, "localdate", lambda *_args, **_kwargs: TODAY)


def _get(session: Client, path: str) -> str:
    response = session.get(path)
    assert response.status_code == 200, path
    return response.content.decode()


def _text(html: str) -> str:
    return " ".join(strip_tags(html).split())


def _section(html: str, marker: str) -> str:
    return html.split(marker, 1)[1].split(">", 1)[1].split("</section>", 1)[0]


def _declare(w: PortalSetup, start: date = PERIOD, end: date | None = None) -> None:
    g = w.graph
    with tenant_context(g.tenant.pk):
        declare_authority(
            g.actor,
            g.client.pk,
            service="pagtoweb",
            code="00004",
            valid_from=start,
            valid_to=end,
            expected_version=0,
            today=PERIOD,
        )


def _profile(w: PortalSetup, case: str) -> None:
    g = w.graph
    _declare(w)
    payment_claim(
        _generate(g), source="official_api", verification="verified", outcome="accepted"
    )
    with tenant_context(g.tenant.pk):
        verify_authority(g.actor, g.client.pk, service="pagtoweb", expected_version=1)
        g.client.certificate_expires_on = date(2027, 9, 30)
        g.client.save(update_fields=["certificate_expires_on"])
    page = _get(w.firm(), panel._workspace(w))
    assert "Verificada por" in _section(page, 'id="autorizacoes"')
    assert "Verificado" in _section(page, 'id="cobertura"')
    header = page.split('id="perfil-tributario"', 1)[1].split("</header>", 1)[0]
    assert "Regime: MEI" in header
    assert "30/09/2027" in header
    assert "Cadastro interno. Não é verificação oficial." in header
    assert "Cobertura de fontes: desconhecida" not in header, "fixed source denial"
    assert "Autorizações não verificadas" not in header
    assert "Perfil tributário" in header


def _checklist(w: PortalSetup, case: str) -> None:
    g = w.graph
    older = case != "Q11"
    if older:
        g.tenant.features = []
        g.tenant.save(update_fields=["features"])
    with tenant_context(g.tenant.pk):
        items = OnboardingItem.objects.filter(client=g.client).order_by("position")
        labels = list(items.values_list("label", flat=True))
        assert len(labels) == 6
        assert labels[0] == "Perfil fiscal completo"
        assert items.filter(status="pending").count() == 6
        if case == "QC10":
            _mark_checklist(g.client)
    session = w.firm()
    marker = 'aria-labelledby="onboarding"' if older else 'id="cadastro"'
    page = _get(session, panel._workspace(w))
    section = _section(page, marker)
    rows = re.findall(r"<li\b[^>]*>(.*?)</li>", section, re.DOTALL)
    assert len(rows) == 6
    for label, row in zip(labels, rows, strict=True):
        assert label in _text(row)
    if case == "QC10":
        for word, row in zip(
            ("Travado", "Concluído", "Não se aplica"), rows[:3], strict=True
        ):
            assert f">{word}</span>" in row, word
        assert BLOCKED_REASON in rows[0]
        return
    if not older:
        assert "Regime: MEI" in page
    with tenant_context(g.tenant.pk):
        items.delete()
    empty = _section(_get(session, panel._workspace(w)), marker)
    assert INTRO not in _text(empty)
    empty_label = "Nenhum item de onboarding" if older else "Checklist não registrado"
    assert empty_label in empty
    assert "Pendente" not in section, "seeded checklist shown as pending"
    assert [_text(row) for row in rows] == labels
    assert all("·" not in row for row in rows)
    suffix = (
        "; um item sem marcação não está registrado como conferido."
        if older
        else ", e ela não mostra quais já foram conferidos."
    )
    assert INTRO + suffix in _text(section), "missing checklist explanation"


def _document(w: PortalSetup, case: str) -> None:
    intake, link = reviewed(w, "nfe_emitente_cliente.xml")
    with tenant_context(w.graph.tenant.pk):
        w.request.refresh_from_db()
        result = record_review(
            w.graph.actor,
            link.pk,
            decision=ReviewDecision.ACCEPTED,
            client_reason="",
            corrections=[],
            expected_version=w.request.version,
        )
    assert result.decision == ReviewDecision.ACCEPTED
    docs = _section(_get(w.firm(), panel._workspace(w)), 'id="documentos"')
    day = timezone.localtime(intake.document.created_at)
    assert f"nfe_emitente_cliente.xml · recebido em {day:%d/%m/%Y}" in docs
    assert "revisão não informada" not in docs, "review denied after acceptance"


def _unbound(w: PortalSetup, case: str) -> None:
    g = w.graph
    gap = case == "Q3-no-profile"
    if gap:
        _generate(g)
    with tenant_context(g.tenant.pk):
        if gap:
            TaxProfile.objects.filter(client=g.client).update(
                valid_from=date(2026, 10, 1)
            )
        assert (
            Obligation.objects.filter(
                client=g.client, competence_month=PERIOD, obligation_type_id="DAS"
            ).exists()
            == gap
        )
    session = w.firm()
    workspace = session.get(panel._workspace(w))
    assert workspace.status_code == 200
    assert (workspace.context["cycle_context"].tax_profile is None) == gap
    cycle = session.get(f"/ciclos/{w.cycle.pk}/")
    assert cycle.status_code == 200
    assert cycle.context["cycle"] == w.cycle
    for page in (workspace, cycle):
        [item] = page.context["coverage"]
        assert (item.state, item.obligation_id, item.facets) == ("unknown", None, {})
        row = _section(page.content.decode(), 'id="cobertura"')
        assert 'data-obligation-id=""' in row
        assert NO_SOURCE not in row, "payment of an unidentified obligation"
        assert "Pagamento" not in row
        assert "status-badge" not in row
        assert (
            "O programa não pôde identificar qual obrigação corresponde a este "
            "serviço nesta competência. Confira o perfil tributário e as obrigações."
        ) in _text(row)


def _coverage(w: PortalSetup, case: str) -> None:
    subject = _generate(w.graph)
    head = None
    if case == "Q16":
        head = payment_claim(
            subject, source="official_api", verification="verified", outcome="accepted"
        )
    if case.startswith("Q17-"):
        rejected = case == "Q17-rejected"
        with tenant_context(w.graph.tenant.pk):
            previous = _write_fact(
                subject,
                source_kind="client_submitted" if rejected else "staff_recorded",
                verification_status="pending_review" if rejected else "unknown",
                outcome="submitted" if rejected else "recorded",
            )
            head = _write_fact(
                subject,
                verification_status="unsupported",
                outcome=case.removeprefix("Q17-"),
                supersedes=previous,
            )
    session = w.firm()
    for path in (panel._workspace(w), f"/ciclos/{w.cycle.pk}/"):
        response = session.get(path)
        assert response.status_code == 200
        [item] = response.context["coverage"]
        assert item.obligation_id == subject.pk
        assert item.head_id == (head.pk if head else None)
        page = response.content.decode()
        row = _section(page, 'id="cobertura"')
        headline, facets = row.split("data-facets", 1)
        assert 'data-facet="payment"' in facets
        assert ">Pagamento</span>" in headline
        if case == "Q16":
            assert item.state == "verified"
            assert "Verificado" in headline
            due = _section(page, 'id="obrigacoes"')
            name = subject.obligation_type.name
            assert f"{name} · prazo legal {subject.resolved_due_date:%d/%m/%Y}" in due
            assert "situação de pagamento não verificada aqui" not in due, (
                "verified payment denied"
            )
            return
        assert item.state == "unknown"
        assert "Sem informação" in headline
        if head is None:
            assert NO_SOURCE in headline
        else:
            assert f'data-observation-id="{head.pk}"' in facets
            assert NO_SOURCE not in headline, "existing payment report denied"
            assert (
                "Nenhuma informação válida sobre o pagamento desta obrigação. "
                "O que foi registrado não serve como prova de pagamento."
            ) in _text(headline)


def _history(w: PortalSetup, state: str) -> None:
    g = w.graph
    with tenant_context(g.tenant.pk):
        PaymentQuery.objects.create(
            tenant=g.tenant,
            client=g.client,
            link=ClientProviderLink.objects.get(client=g.client),
            request_key=uuid4().hex * 2,
            range_start=PERIOD,
            range_end=TODAY,
            environment="fake",
            state=state,
            failure_code=CLIENT_ABSENT if state == "sem_procuracao" else "",
            finished_at=None if state == "na_fila" else timezone.now(),
        )


def _unusable(w: PortalSetup, case: str) -> None:
    g = w.graph
    if case == "Q2-expired":
        _declare(w, end=date(2026, 12, 25))
    with tenant_context(g.tenant.pk):
        if case == "Q2-refused":
            record_authority_denial(
                g.client,
                PAGE_OPERATION,
                http_status=403,
                source_call_ref="synthetic-refusal",
                dispatched_at=timezone.now(),
            )
        decision = authority_for(g.client, PAGE_OPERATION)
        assert (
            decision.reason
            == {
                "Q2-missing": "sem_registro",
                "Q2-refused": "ausente_detectada",
                "Q2-expired": "vencida",
            }[case]
        )
        assert not decision.usable
    session = w.firm()
    destination = panel._workspace(w)
    assert 'id="autorizacoes"' in _get(session, destination)
    fragments = [
        _get(session, path)
        for path in (panel._section_url(w), panel._cycle_section_url(w))
    ]
    for html in fragments:
        assert "Nenhuma consulta registrada" in html
        assert "Consultar pagamentos desde" not in html, "unusable consultation offered"
        assert "/pagamentos/consultar/" not in html
        assert HINT not in html
        [notice] = [
            p
            for p in re.findall(r"<p\b[^>]*>(.*?)</p>", html, re.DOTALL)
            if NOTICE in p
        ]
        assert _text(notice) == NOTICE + " Confira em Autorizações e certificados."
        assert re.findall(r'<a\b[^>]*href="([^"]+)"[^>]*>(.*?)</a>', notice) == [
            (destination + "#autorizacoes", "Autorizações e certificados")
        ]


def _future(w: PortalSetup, case: str) -> None:
    _history(w, "sem_procuracao")
    _declare(w, date(2027, 1, 1))
    with tenant_context(w.graph.tenant.pk):
        record = authority_for(w.graph.client, PAGE_OPERATION).record
        assert record is not None
        assert record.status == "ativa"
        assert record.verified_by_id is None
    history = _get(w.firm(), panel._section_url(w))
    assert "já foi verificada" not in history, "future declaration called verified"
    assert (
        "A procuração do cliente foi registrada e vale a partir de 01/01/2027; "
        "consulte a partir dessa data."
    ) in _text(history)


def _queue(w: PortalSetup, case: str) -> None:
    session = w.firm()
    if case == "QC1":
        _declare(w)
        assert HINT in _get(session, panel._section_url(w))
    with patch("apps.integrations.serpro.tasks.run_payment_query_task.delay") as delay:
        if case == "QC1":
            _, response = submit_rendered_form(
                session, panel._section_url(w), "Consultar pagamentos desde set/2026"
            )
        else:
            response = session.post(
                reverse("client-federal-payments-consult", args=[w.graph.client.pk]),
                {"periodo": "2026-09", "ultima": "", "nonce": uuid4().hex},
            )
    assert response.status_code == 302
    with tenant_context(w.graph.tenant.pk):
        [query] = PaymentQuery.objects.filter(client=w.graph.client)
    assert query.state == "na_fila"
    assert query.requested_by_id == w.graph.actor.pk
    delay.assert_called_once_with(str(w.graph.tenant.pk), str(query.pk))


def _receipt(w: PortalSetup, case: str) -> None:
    panel._results(w)
    with tenant_context(w.graph.tenant.pk):
        assert not authority_for(w.graph.client, PAGE_OPERATION).usable
        payment = FederalPayment.objects.get(tipo="DAS")
    action = reverse(
        "client-federal-payment-receipt", args=[payment.client_id, payment.pk]
    )
    html = _get(w.firm(), panel._section_url(w))
    form = rendered_post_form(html, "Emitir comprovante", action=action)
    assert form.fields["csrfmiddlewaretoken"]


def _queries(w: PortalSetup, case: str, record: Record) -> None:
    session = w.firm()
    g = w.graph

    def count(cell: str, size: int) -> list[int]:
        counts = []
        for path in (
            panel._workspace(w),
            panel._section_url(w),
            panel._cycle_section_url(w),
        ):
            with CaptureQueriesContext(connection) as queries:
                html = _get(session, path)
            counts.append(len(queries))
            if path == panel._workspace(w):
                assert panel.PLACEHOLDER in html
                continue
            assert html.count("data-federal-payment=") == size
            if case in {"QC14", "QC15"}:
                assert NOTICE not in html
                assert HINT not in html
                assert "/pagamentos/consultar/" not in html
                assert not any(
                    "integrations_authorityrecord" in q["sql"] for q in queries
                )
                assert ("data-federal-running" in html) == (case == "QC15")
                if case == "QC15":
                    assert "Consulta em andamento" in html.split("<h3", 1)[0]
                assert 'data-federal-query="' in html
        record(cell, str(counts))
        return counts

    if case == "QC14":
        assert (
            RoleGrant.objects.filter(role=Role.OWNER, capability__slug=CHECKS).update(
                level=GrantLevel.NONE
            )
            == 1
        )
        _history(w, "nada_localizado")
        count("reader", 0)
    elif case == "QC15":
        _history(w, "na_fila")
        count("running", 0)
    else:
        count("empty", 0)
        panel._results(w)
        few = count("few", 2)
        for _ in range(5):
            panel._foreign_payment(g.tenant, g.client)
        assert count("many", 7) == few
        _history(w, "sem_procuracao")
        count("refused", 7)
        _history(w, "na_fila")
        count("active", 7)


CASES: Final = {
    "Q1": _profile,
    "Q11": _checklist,
    "Q11-older": _checklist,
    "Q2-missing": _unusable,
    "Q2-refused": _unusable,
    "Q2-expired": _unusable,
    "Q3-no-obligation": _unbound,
    "Q3-no-profile": _unbound,
    "Q15": _document,
    "Q16": _coverage,
    "Q17-rejected": _coverage,
    "Q17-retracted": _coverage,
    "Q18": _future,
    "QC1": _queue,
    "QC2": _queue,
    "QC3": _coverage,
    "QC7": _receipt,
    "QC10": _checklist,
}


@pytest.mark.parametrize("case", [*CASES, "QC4", "QC14", "QC15"])
def test_client_page_contract(
    setup: PortalSetup, case: str, record_property: Record
) -> None:
    if case in CASES:
        CASES[case](setup, case)
    else:
        _queries(setup, case, record_property)
