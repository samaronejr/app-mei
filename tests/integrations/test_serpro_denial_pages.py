"""Staff see a SERPRO 403's recorded cause where they meet its work (AXRM-045).

The cycle page and the client page render a SITFIS report's or a DAS guide's
pendência with the 403 its own call recorded, next to the fixed registry text;
the cycle's guide section states how this cycle's newest attempt ended; the bulk
results show each guide 403's bounded code. The portal never sees any of it.
"""

from __future__ import annotations

import json
import re
from datetime import date
from typing import TYPE_CHECKING

import pytest
from django.db import IntegrityError
from django.db.models import F
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from apps.core.tenancy import tenant_context
from apps.cycles.bulk import BulkKind, BulkOperation
from apps.cycles.bulk_contracts import PreviewExpectation, Selection
from apps.cycles.bulk_runner import claim_next, execute_claim
from apps.cycles.models import Exception as CycleException
from apps.cycles.models import PlaybookVersion
from apps.cycles.services.bulk import preview_bulk, run_bulk
from apps.cycles.services.cycle import open_cycle
from apps.integrations import call_protocol
from apps.integrations.budget_models import ProviderBudget
from apps.integrations.call_models import ProviderCall
from apps.integrations.models import ProviderConnection
from apps.integrations.serpro import pgmei
from apps.integrations.serpro.denials import denial_text
from apps.obligations.models import FederalConsultation, FiscalSituationReport
from tests.browser.harness import mfa_session_cookie
from tests.fakes.provider import Reply
from tests.fakes.serpro import FakeSerpro
from tests.integrations.pgmei_support import (
    PERIOD,
    PRICE_MICROBRL,
    GuideWorld,
    das_reply,
    guide_world,
    portal_member,
    session,
)
from tests.integrations.sitfis_support import (
    World,
    clock,
    denied_403,
    protocol_reply,
    world,
)
from tests.support import enrol_totp

if TYPE_CHECKING:
    from collections.abc import Callable
    from uuid import UUID

    from pytest_django.fixtures import SettingsWrapper

    from apps.accounts.models import User
    from apps.tenants.models import Tenant

pytestmark = pytest.mark.django_db(transaction=True)
__all__ = ["clock", "guide_world", "world"]

CLIENT_022 = "AcessoNegado-ICGERENCIADOR-022"
TERMO_054 = "AcessoNegado-ICGERENCIADOR-054"
UNKNOWN_099 = "AcessoNegado-ICGERENCIADOR-099"
REPORT_FAILED = "situacao_fiscal_nao_obtida"
# The per-cause guide outcomes this file drives (A6, AXRM-045).
OUTCOMES = {
    CLIENT_022: "guia_sem_procuracao",
    TERMO_054: "guia_termo_recusado",
    UNKNOWN_099: "guia_recusa_desconhecida",
}
DETAIL = re.compile(r"data-exception-detail>([^<]*)</p>")
STATUS = re.compile(r'data-das-guide-status="([^"]*)">([^<]*)</p>')
# What the guide section says of a refused attempt once whatever refused it has
# lifted: what happened to it then, never the condition now (AXRM-045).
NO_QUOTA = (
    "O pedido foi recusado antes do envio: não havia cota mensal do SERPRO disponível."
)
PAUSED = (
    "O pedido foi recusado antes do envio: a integração com o SERPRO estava pausada."
)
NO_AUTHORITY = (
    "O pedido foi recusado antes do envio: a autorização para o SERPRO não estava "
    "válida."
)
# Each refusal's provider code, the requests SERPRO received, and that sentence.
REFUSED = {
    "over-quota": ("cota_esgotada", 0, NO_QUOTA),
    "no-budget": ("cota_ausente", 0, NO_QUOTA),
    "paused": ("pausada", 0, PAUSED),
    "authority": ("bloqueada_autoridade", 0, NO_AUTHORITY),
    "cancelled": ("", 0, "O pedido foi cancelado antes do envio."),
    "after-401": ("serpro_401", 1, "O pedido foi cancelado depois de um envio."),
}


def _denied(code: str) -> Reply:
    body = {"status": 403, "mensagens": [{"codigo": f"[{code}]"}], "dados": ""}
    return Reply(status=403, body=json.dumps(body).encode())


def _item(tenant_id: UUID, reason: str) -> CycleException:
    with tenant_context(tenant_id):
        return CycleException.objects.get(reason_code=reason)


def _staff(tenant: Tenant, user: User) -> Client:
    enrol_totp(user)
    host = f"{tenant.slug}.localhost"
    browser = Client(SERVER_NAME=host)
    cookie = mfa_session_cookie(user, f"http://{host}/")
    browser.cookies[cookie["name"]] = cookie["value"]
    return browser


def _pages(browser: Client, item: CycleException) -> tuple[str, str]:
    """The cycle page and the client page, each with this item's drawer open."""
    cycle = browser.get(
        reverse("cycle-detail", args=[item.cycle_id]) + f"?pendencia={item.pk}"
    )
    client = browser.get(
        reverse("client-detail", args=[item.client_id])
        + f"?periodo={PERIOD:%Y-%m}&pendencia={item.pk}"
    )
    assert (cycle.status_code, client.status_code) == (200, 200)
    return cycle.content.decode(), client.content.decode()


def _obtain(world: GuideWorld, reply: Reply, *, refused: bool = False) -> int:
    with FakeSerpro((reply, das_reply())) as peer:
        if refused:
            with pytest.raises(pgmei.GuideRefused):
                pgmei.obtain_das_guide(
                    world.owner, world.tenant_id, world.cycle.pk, origin=peer.origin
                )
            return len(peer.requests)
        pgmei.obtain_das_guide(
            world.owner, world.tenant_id, world.cycle.pk, origin=peer.origin
        )
        return len(peer.requests)


@pytest.mark.parametrize("code", [CLIENT_022, UNKNOWN_099], ids=["client", "unknown"])
def test_a_denied_guide_shows_its_recorded_403_to_staff_only(
    guide_world: GuideWorld, code: str
) -> None:
    # Given SERPRO refused this cycle's billed guide with one 403 (022 on SP-DAS
    # is W2: it ends as the client-procuração outcome and demotes no authority).
    _obtain(guide_world, _denied(code))
    item = _item(guide_world.tenant_id, pgmei.GUIDE_NOT_OBTAINED)
    cycle_page, client_page = _pages(
        _staff(guide_world.termo.tenant, guide_world.owner), item
    )
    # Then both staff pages show, next to the fixed next action, the 403 that the
    # item's own call recorded; "sem procuração" only for the client's own.
    recorded = denial_text(code)
    for page in (cycle_page, client_page):
        assert DETAIL.findall(page) == [f"Recusa registrada: {recorded}"]
        assert "Confira a recusa da Receita para a guia DAS oficial." in page
    assert ("Sem procuração" in recorded) is (code == CLIENT_022)
    # And the cycle's guide section states how this attempt ended, by its cause.
    assert STATUS.findall(cycle_page) == [
        (OUTCOMES[code], f"Guia não obtida. {recorded}")
    ]
    # And the portal never sees it.
    portal = session(guide_world, portal_member(guide_world).user, portal=True)
    home = portal.get("/").content.decode()
    assert code not in home
    assert "Recusa registrada" not in home


def _not_linked(world: GuideWorld, monkeypatch: pytest.MonkeyPatch) -> Reply:
    def refuse(*_args: object) -> object:
        raise IntegrityError

    monkeypatch.setattr(pgmei, "_link_in_cycle", refuse)
    return das_reply()


def _budget(world: GuideWorld, **change: object) -> Reply:
    with tenant_context(world.tenant_id):
        ProviderBudget.objects.update(**change)
    return das_reply()


def _before(
    patcher: pytest.MonkeyPatch, owner: object, name: str, step: Callable[[], object]
) -> None:
    """Run `step` before each call `owner` makes to its `name`."""
    original = getattr(owner, name)

    def stepped(*args: object) -> object:
        step()
        return original(*args)

    patcher.setattr(owner, name, stepped)


@pytest.mark.parametrize(
    ("scenario", "code"),
    [
        ("refused-400", "guia_nao_obtida"),
        ("malformed", "resultado_incerto"),
        ("over-quota", "cota_esgotada"),
        ("no-budget", "cota_esgotada"),
        ("paused", "provedor_pausado"),
        ("authority", "sem_autorizacao"),
        ("cancelled", "cancelada"),
        ("after-401", "cancelada"),
        ("not-linked", "guia_nao_vinculada"),
    ],
)
def test_the_guide_section_states_how_the_newest_attempt_ended(
    guide_world: GuideWorld,
    settings: SettingsWrapper,
    monkeypatch: pytest.MonkeyPatch,
    scenario: str,
    code: str,
) -> None:
    staff = _staff(guide_world.termo.tenant, guide_world.owner)
    url = reverse("cycle-detail", args=[guide_world.cycle.pk])
    # Given no attempt yet: the section states none.
    assert STATUS.findall(staff.get(url).content.decode()) == []

    def pause() -> None:
        settings.SERPRO_PAUSED = True

    def move_authority() -> None:
        with tenant_context(guide_world.tenant_id):
            ProviderConnection.objects.update(version=F("version") + 1)

    # When the cycle's only attempt ends without a guide and without a 403. Six are
    # refused: by the quota at reservation, by a moved authority or a pause at the
    # claim, by a pause at dispatch, or by a pause at a 401's retry claim.
    replies = {
        "refused-400": lambda: Reply(status=400, body=b'{"status":400}'),
        "malformed": lambda: Reply(body=b"<html>gateway</html>"),
        "over-quota": lambda: _budget(guide_world, cap_microbrl=PRICE_MICROBRL - 1),
        "no-budget": lambda: _budget(guide_world, window_start=date(2020, 1, 1)),
        "after-401": lambda: Reply(status=401),
        "not-linked": lambda: _not_linked(guide_world, monkeypatch),
    }
    steps = {
        "paused": (pgmei, "perform", pause),
        "authority": (pgmei, "claim", move_authority),
        "cancelled": (pgmei, "claim", pause),
        "after-401": (call_protocol, "claim", pause),
    }
    if scenario in steps:
        _before(monkeypatch, *steps[scenario])
    reply = replies.get(scenario, das_reply)()
    sends = _obtain(guide_world, reply, refused=scenario in REFUSED)
    # And whatever refused it has lifted: SERPRO resumes, this month's budget has
    # room, and a moved authority is the current one.
    settings.SERPRO_PAUSED = False
    month = timezone.now().date().replace(day=1)
    _budget(guide_world, window_start=month, cap_microbrl=2_000_000)
    page = staff.get(url).content.decode()
    # Then the section states its recorded outcome, and no item shows a 403: a
    # refused attempt as what happened to it, true of its call and of what SERPRO
    # received.
    status = pgmei.OUTCOME_LABELS.get(code)
    if scenario in REFUSED:
        provider_code, sent, status = REFUSED[scenario]
        with tenant_context(guide_world.tenant_id):
            call = ProviderCall.objects.get(operation=pgmei.OPERATION)
        assert (call.provider_code, sends) == (provider_code, sent)
    assert STATUS.findall(page) == [(code, status)]
    assert DETAIL.findall(page) == []


def test_the_guide_section_states_only_this_cycles_newest_attempt(
    guide_world: GuideWorld,
) -> None:
    # Given this cycle's first attempt is refused by the quota before any I/O, and
    # a newer one, under the next key, is refused by SERPRO with a 403.
    reply = _budget(guide_world, cap_microbrl=PRICE_MICROBRL - 1)
    _obtain(guide_world, reply, refused=True)
    _budget(guide_world, cap_microbrl=2_000_000)
    _obtain(guide_world, _denied(UNKNOWN_099))
    # And the client's next cycle has a newer attempt of its own.
    with tenant_context(guide_world.tenant_id):
        definition = PlaybookVersion.objects.get(
            playbook__key="mei-mensal", state="published"
        )
        ref = open_cycle(
            guide_world.owner,
            guide_world.engagement.pk,
            date(2026, 11, 1),
            definition.pk,
            idempotency_key="axrm045-next-cycle",
        )
    with FakeSerpro((_denied(CLIENT_022),)) as peer:
        pgmei.obtain_das_guide(
            guide_world.owner, guide_world.tenant_id, ref.id, origin=peer.origin
        )
    # Then each cycle's section states its own newest attempt, never the
    # client's latest call.
    staff = _staff(guide_world.termo.tenant, guide_world.owner)
    for cycle_id, code in ((guide_world.cycle.pk, UNKNOWN_099), (ref.id, CLIENT_022)):
        page = staff.get(reverse("cycle-detail", args=[cycle_id])).content.decode()
        assert STATUS.findall(page) == [
            (OUTCOMES[code], f"Guia não obtida. {denial_text(code)}")
        ]


def _protocol_received(world: World) -> FiscalSituationReport:
    world.script(protocol_reply())
    return world.advance(world.request())


def _ended(world: World, code: str) -> None:
    report = _protocol_received(world)
    world.clock.advance(seconds=30)
    world.script(denied_403(code))
    world.advance(report)


@pytest.mark.parametrize("code", [TERMO_054, UNKNOWN_099], ids=["termo", "unknown"])
def test_a_denied_sitfis_report_shows_the_403_of_the_call_that_ended_it(
    world: World, code: str
) -> None:
    # Given SERPRO refused the paid emission that ended this month's report.
    _ended(world, code)
    item = _item(world.tenant_id, REPORT_FAILED)
    cycle_page, client_page = _pages(
        _staff(world.termo.tenant, world.termo.actor), item
    )
    # Then both staff pages show that call's 403 next to the fixed next action:
    # the firm's termo or the bounded unknown code, never the client's procuração.
    for page in (cycle_page, client_page):
        assert DETAIL.findall(page) == [f"Recusa registrada: {denial_text(code)}"]
        assert "Nenhuma nova emissão é feita automaticamente" in page
        assert "Sem procuração" not in DETAIL.findall(page)[0]


def test_a_report_ended_without_a_call_keeps_its_fixed_text_alone(
    world: World, settings: SettingsWrapper
) -> None:
    # Given this month's first report ended on a 403, so a denied call exists,
    # and the next one ends on a pause before its emission is sent: its receipt
    # records no call.
    _ended(world, UNKNOWN_099)
    report = _protocol_received(world)
    settings.SERPRO_PAUSED = True
    world.clock.advance(seconds=30)
    ended = world.advance(report)
    with tenant_context(world.tenant_id):
        consultation = FederalConsultation.objects.get(pk=ended.consultation_id)
        item = CycleException.objects.get(
            reason_code=REPORT_FAILED, subject_ref=ended.pk
        )
    assert (ended.state, consultation.provider_ref) == ("protocolo_expirado", "")
    # Then both staff pages render its item with the fixed text alone: the one
    # recorded 403 shown is the first report's.
    for page in _pages(_staff(world.termo.tenant, world.termo.actor), item):
        assert "Nenhuma nova emissão é feita automaticamente" in page
        assert DETAIL.findall(page) == [
            f"Recusa registrada: {denial_text(UNKNOWN_099)}"
        ]


@pytest.mark.parametrize("code", [TERMO_054, UNKNOWN_099], ids=["termo", "unknown"])
def test_the_bulk_results_show_each_guide_403_with_its_code(
    guide_world: GuideWorld, monkeypatch: pytest.MonkeyPatch, code: str
) -> None:
    # Given a confirmed bulk guide run whose item SERPRO refuses with one 403.
    staff = _staff(guide_world.termo.tenant, guide_world.owner)
    with tenant_context(guide_world.tenant_id):
        operation = preview_bulk(
            guide_world.owner,
            BulkKind.OBTAIN_DAS_GUIDES,
            Selection((guide_world.cycle.pk,)),
        )
        queued = run_bulk(
            guide_world.owner,
            operation.pk,
            confirm_count=1,
            exclusions=(),
            expectation=PreviewExpectation(
                operation.version, operation.snapshot_digest
            ),
        )
    with FakeSerpro((_denied(code),)) as peer:
        monkeypatch.setattr(pgmei, "fake_origin", lambda: peer.origin)
        claim = claim_next(guide_world.tenant_id, queued.pk)
        assert claim is not None
        execute_claim(claim)
    with tenant_context(guide_world.tenant_id):
        row = BulkOperation.objects.get(pk=queued.pk).items.get()
    # Then the results page shows the item's cause with its bounded code.
    page = staff.get(reverse("bulk-detail", args=[queued.pk]))
    assert f"Guia não obtida. {denial_text(code)}" in page.content.decode()
    assert (row.state, row.result_json["code"]) == ("failed", OUTCOMES[code])
