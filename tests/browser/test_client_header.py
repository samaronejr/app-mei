"""AXRM-072: a long responsible address stays readable in the client page's header."""

import json
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from typing import Final
from uuid import UUID

import pytest

from apps.accounts.models import User
from apps.clients.models import Engagement, TaxProfile
from apps.core.tenancy import tenant_context
from apps.tenants.models import TenantRole
from tests.browser.harness import BrowserPage, assert_policed_roles, axe_check
from tests.browser.test_cycle_layout import Firms, OpenPage, Seen
from tests.ui.factories import add_client, add_member

pytestmark = pytest.mark.browser

PERIOD: Final = date(2026, 9, 1)
EXPIRES: Final = date(2027, 9, 30)
# The page orders services by primary key, so written-out keys fix the order.
SERVICES: Final = (
    (UUID("00000000-0000-4000-8000-000000000001"), "mei_mensal", "MEI mensal"),
    (
        UUID("00000000-0000-4000-8000-000000000002"),
        "documentos_mensal",
        "Documentos mensal",
    ),
    (UUID("00000000-0000-4000-8000-000000000003"), "outro", "Outro serviço"),
)
SHORT: Final = ("ana@example.test", "bia@example.test")
# No hyphen to break at, and letters wide enough to pass the desktop column too.
LONG: Final = (f"{'w' * 47}@example.test", f"{'m' * 47}@example.test")
NOBODY: Final = "Não atribuído"
PROFILE_TEXT: Final = [
    "Perfil e cobertura",
    "Regime: MEI",
    "Cadastro interno. Não é verificação oficial.",
    "Cobertura de fontes: desconhecida. Autorizações não verificadas neste espaço.",
    "Validade do certificado digital",
    f"{EXPIRES:%d/%m/%Y}",
    "Informação de cadastro. Não é uma verificação do certificado.",
]
# Correctly wrapped text can end 1/64 px past its box. The header and the page get none.
SLACK: Final = 0.05
# Edges are document coordinates, [left, top, right, bottom].
# `widths`: each long address on one line, in its own service paragraph's font.
# `steady`: the pose held for two frames, and still holds once everything is measured.
LOOK: Final = """async (profile, names) => {
    const column = profile.previousElementSibling, header = column.closest('header');
    const root = document.documentElement, range = document.createRange();
    const everything = [header, ...header.querySelectorAll('*')];
    const edges = r =>
        [r.left + scrollX, r.top + scrollY, r.right + scrollX, r.bottom + scrollY];
    const box = el => edges(el.getBoundingClientRect());
    const pose = () => JSON.stringify(
        [scrollX, scrollY, innerWidth, innerHeight, everything.map(box)]);
    await document.fonts.ready;
    const lines = [...column.querySelectorAll('[data-engagement-id]')];
    const widths = names.map((name, index) => {
        const probe = document.createElement('span');
        probe.textContent = name;
        probe.style.whiteSpace = 'nowrap';
        probe.style.position = 'absolute';
        lines[index].append(probe);
        const {width} = probe.getBoundingClientRect();
        probe.remove();
        return width;
    });
    column.scrollIntoView({block: 'center', behavior: 'instant'});
    let still = 0, last = pose();
    for (let frame = 0; frame < 90 && still < 2; frame++) {
        await new Promise(requestAnimationFrame);
        still = last === (last = pose()) ? still + 1 : 0;
    }
    const services = lines.map(line => {
        const [node] = line.childNodes, flaws = [], missed = [], chars = [];
        for (let el = line; el !== header.parentElement; el = el.parentElement) {
            const s = getComputedStyle(el);
            if (`${s.overflow} ${s.opacity} ${s.clipPath} ${s.maskImage} `
                    + s.webkitLineClamp !== 'visible 1 none none none'
                    || el.scrollWidth > el.clientWidth) flaws.push(el.tagName);
        }
        for (let at = node.data.indexOf(' · ') + 3; at < node.length; at++) {
            if (node.data[at] === ' ') continue;
            range.setStart(node, at);
            range.setEnd(node, at + 1);
            const rects = [...range.getClientRects()]
                .filter(r => r.width > 0 && r.height > 0);
            if (rects.some(r => line !== document.elementFromPoint(
                (r.left + r.right) / 2, (r.top + r.bottom) / 2))) missed.push(at);
            chars.push(rects.map(edges));
        }
        return {line: [line.dataset.engagementId, line.dataset.serviceKind, line.id,
            line.innerText], box: box(line), chars, flaws, missed};
    });
    const inside = [...profile.querySelectorAll('*')];
    return {services, widths, header: box(header), column: box(column),
        root: [root.scrollWidth, root.clientWidth], place: box(profile),
        profile: {text: profile.innerText, classed: profile.hasAttribute('class'),
            data: [profile, profile.querySelector('#certificado')].map(
                el => ({id: el.id, ...el.dataset})),
            wraps: [...new Set([profile, ...inside].map(
                el => getComputedStyle(el).overflowWrap))],
            sizes: inside.map(el => el.getBoundingClientRect())
                .map(r => [r.width, r.height])},
        boxes: everything.map(
            el => [el.dataset.serviceKind || el.id || el.tagName, box(el)]),
        steady: [still === 2, last === pose()]};
}"""


@dataclass(frozen=True)
class Scene:
    """The client page, drawn with short addresses, and the two long-address members."""

    page: BrowserPage
    tenant_id: UUID
    client_id: UUID
    profile_id: UUID
    long: list[User]

    def look(self) -> Seen:
        seen: Seen = self.page.page.locator("#perfil-tributario").evaluate(
            LOOK, list(LONG)
        )
        assert seen["steady"] == [True, True], f"not at rest: {seen['steady']}"
        return seen


def _scene(live_firm: Firms, open_page: OpenPage) -> Scene:
    """Three services: two with different short-address members, one with nobody."""
    live = live_firm()
    firm, tenant = live.firm, live.firm.tenant
    client = add_client(firm, legal_name="Oficina Gama", base="112223330001")
    ana, bia, *long = (
        add_member(tenant, mail, TenantRole.STAFF_ACCOUNTANT) for mail in SHORT + LONG
    )
    scope = {"tenant": tenant, "client": client, "provenance": "staff_entry"}
    with tenant_context(tenant.pk):
        client.certificate_expires_on = EXPIRES
        client.save(update_fields=["certificate_expires_on"])
        profile = TaxProfile.objects.create(**scope, regime="mei", valid_from=PERIOD)
        for (key, kind, _), person in zip(SERVICES, (ana, bia, None), strict=True):
            Engagement.objects.create(
                **scope, pk=key, service_kind=kind, starts_on=PERIOD, responsible=person
            )
    page = open_page(live, None)
    page.goto(live.url(f"/clientes/{client.pk}/?periodo={PERIOD:%Y-%m}"))
    return Scene(page, tenant.pk, client.pk, profile.pk, long)


def _lines(seen: Seen, mails: tuple[str, str]) -> None:
    """Exactly the three services, in order, each with its full address or nobody."""
    want = [
        [str(key), kind, f"servico-{key}", f"{label} · {person}"]
        for (key, kind, label), person in zip(SERVICES, (*mails, NOBODY), strict=True)
    ]
    assert [service["line"] for service in seen["services"]] == want


def _painted_inside(seen: Seen) -> None:
    """Every character is painted inside its paragraph, column, header and page."""
    past: dict[str, set[str]] = {}
    for service in seen["services"]:
        limits = {
            "paragraph": (service["box"], SLACK),
            "column": (seen["column"], SLACK),
            "header": (seen["header"], 0),
        }
        for rects in service["chars"]:
            out: set[str] = set() if rects else {"unpainted"}
            for left, top, right, bottom in rects:
                if left < 0 or right > seen["root"][1]:
                    out.add("page")
                for name, ((a, b, c, d), slack) in limits.items():
                    if min(left - a, top - b, c - right, d - bottom) < -slack:
                        out.add(name)
            if out:
                past.setdefault(service["line"][1], set()).update(out)
    found = {kind: sorted(names) for kind, names in past.items()}
    boxes = {name: seen[name] for name in ("root", "header", "column", "services")}
    assert not found, f"painted past {found}: {boxes}"


def _in_full(seen: Seen) -> None:
    """The page is no wider than the screen, and nothing clips or covers a service."""
    assert seen["root"][0] <= seen["root"][1], str(seen["root"])
    flaws = [[service["flaws"], service["missed"]] for service in seen["services"]]
    assert flaws == [[[], []]] * 3, str(flaws)


def _profile(seen: Seen, viewport: str) -> Seen:
    """What must not move; on a phone the column may start lower, under the services."""
    left, top, right, _ = seen["place"]
    spot = [left, right - left, top if viewport == "desktop" else None]
    return {**seen["profile"], "spot": spot}


@pytest.fixture
def swapped(live_firm: Firms, open_page: OpenPage) -> tuple[Scene, Seen]:
    """Two responsible members changed for long addresses, after a short first look.

    A long address that would fit on one line could not show the defect, so that is an
    error here and never a pass. The first look gives the width to compare with: with
    the defect, the column of the second look has already grown.
    """
    scene = _scene(live_firm, open_page)
    short = scene.look()
    _lines(short, SHORT)
    assert [len(mail) for mail in LONG] == [60, 60]
    room = short["column"][2] - short["column"][0]
    assert min(short["widths"]) > room, f"{short['widths']} fit in {room}"
    with tenant_context(scene.tenant_id):
        for (key, *_), member in zip(SERVICES[:2], scene.long, strict=True):
            Engagement.objects.filter(pk=key).update(responsible=member)
    scene.page.page.reload()
    return scene, short


def test_long_owner_stays_in_header(swapped: tuple[Scene, Seen]) -> None:
    scene, short = swapped
    page, seen = scene.page, scene.look()
    _lines(seen, LONG)
    _painted_inside(seen)  # B stops here: past the page at 390, the column at 1440
    _in_full(seen)
    assert _profile(seen, page.viewport) == _profile(short, page.viewport)
    axe_check(page.page)
    page.assert_clean_console()
    assert_policed_roles()


def test_short_owner_header_layout(
    live_firm: Firms,
    open_page: OpenPage,
    record_property: Callable[[str, object], None],
) -> None:
    scene = _scene(live_firm, open_page)
    seen = scene.look()
    record_property("header_boxes", json.dumps(seen["boxes"]))
    _lines(seen, SHORT)
    _painted_inside(seen)
    _in_full(seen)
    (left, top, right, bottom), place = seen["column"], seen["place"]
    if scene.page.viewport == "desktop":
        assert (place[1], place[2] - place[0]) == (top, right - left), str(seen)
        assert right < place[0], str(seen)
    else:
        assert (place[0], place[2]) == (left, right), str(seen)
        assert bottom < place[1], str(seen)
    profile = seen["profile"]
    text = [line for line in profile["text"].splitlines() if line.strip()]
    assert text == PROFILE_TEXT, str(text)
    data = {"id": "perfil-tributario", "profileId": str(scene.profile_id)}
    data |= {"regime": "mei", "period": f"{PERIOD:%Y-%m}"}
    certificate = {"id": "certificado", "clientId": str(scene.client_id)}
    assert profile["data"] == [data, certificate], str(profile["data"])
    assert (profile["classed"], profile["wraps"]) == (False, ["normal"]), str(profile)
    scene.page.assert_clean_console()
    assert_policed_roles()
