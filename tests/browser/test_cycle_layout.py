"""AXRM-070: the favicon resolves; the task list and exception row fit 390 px."""

import base64
import re
from collections.abc import Callable
from datetime import date
from itertools import combinations
from pathlib import Path
from typing import Any, Final
from urllib.parse import urlsplit

import pytest
from django.templatetags.static import static
from django.test import Client
from playwright.sync_api import APIResponse, Locator, Page, expect
from pytest_django.fixtures import SettingsWrapper
from pytest_django.live_server_helper import LiveServer

from apps.accounts.models import User
from apps.clients.models import ClientAssignment, Engagement, TaxProfile
from apps.core.tenancy import tenant_context
from apps.cycles.models import Exception as CycleException
from apps.cycles.models import PlaybookVersion, ServiceCycle, TaskState
from apps.cycles.openers import CERTIFICATE_EXPIRING
from apps.cycles.services.cycle import open_cycle
from apps.cycles.services.exceptions import ACTIVE_STATES, open_exception
from apps.tenants.models import TenantRole
from tests.browser.harness import BrowserPage, LiveFirm, assert_policed_roles
from tests.integrations.pgmei_support import build_world
from tests.support import enrol_totp
from tests.ui.factories import Firm, add_client, add_member

pytestmark = pytest.mark.browser

Firms = Callable[..., LiveFirm]
OpenPage = Callable[[LiveFirm, User | None], BrowserPage]
Seen = dict[str, Any]
COLD: Final = {"Cache-Control": "no-cache", "Pragma": "no-cache"}
RESPONSIBLE: Final = "pq-serpro-621a78d9bd1742f4be21e383f764e42e@example.test"
DRAWER_OWNER: Final = f"{'w' * 60}@example.test"
PERIOD: Final = date(2026, 9, 1)
REVIEW_ON: Final = date(2026, 9, 15)
REASON: Final = "Motivo sintético"
CONTROLS: Final = ("SELECT", "INPUT", "BUTTON")
CYCLE_DETAIL: Final = "/ciclos/{cycle}/"
WORKSPACE: Final = "/clientes/{client}/?periodo={period:%Y-%m}"
SUMMARY: Final = re.compile(
    rf"^Responsável: {re.escape(DRAWER_OWNER)}\. "
    rf"Revisar até {REVIEW_ON:%d/%m/%Y}\. Aberta"
)
DECODE: Final = """async source => {
    const image = new Image();
    image.src = source;
    return image.decode().then(
        () => [image.naturalWidth, image.naturalHeight], error => [0, 0, `${error}`]);
}"""
# Edges are document coordinates: a frame taken after focus scrolled still compares.
TASKS: Final = """() => {
    const root = document.documentElement, range = document.createRange();
    const edges = r =>
        [r.left + scrollX, r.right + scrollX, r.top + scrollY, r.bottom + scrollY];
    const list = document.querySelector("section[aria-labelledby='graph-title'] > ul");
    const cell = el => {
        const clips = [];
        for (let a = el; a !== list.parentElement; a = a.parentElement) {
            const s = getComputedStyle(a);
            if (s.clipPath !== 'none' || (a !== el &&
                    `${s.overflowX} ${s.overflowY}` !== 'visible visible'))
                clips.push(a.tagName);
        }
        el.scrollIntoView({block: 'center', inline: 'center', behavior: 'instant'});
        const r = el.getBoundingClientRect();
        range.selectNodeContents(el);
        return {tag: el.tagName, box: edges(r), clips,
            hit: el.contains(document.elementFromPoint(
                (r.left + r.right) / 2, (r.top + r.bottom) / 2)),
            parts: [...range.getClientRects()].filter(r => r.width && r.height)
                .map(edges),
            local: [el.scrollWidth, el.clientWidth],
            usable: !el.disabled && el.checkVisibility(
                {visibilityProperty: true, opacityProperty: true})};
    };
    return {root: [root.scrollWidth, root.clientWidth],
        list: edges(list.getBoundingClientRect()),
        spills: [...list.querySelectorAll('*')]
            .map(el => [el.tagName, el.getBoundingClientRect().right + scrollX])
            .filter(spill => spill[1] > root.clientWidth),
        rows: [...list.children].map(li => ({
            box: edges(li.getBoundingClientRect()), text: li.innerText,
            reason: li.querySelector('input[name=reason]')?.value,
            action: li.querySelector('select')?.value,
            cells: [...li.querySelectorAll(
                'h3, p, label, select, input[name=reason], button')].map(cell)}))};
}"""
ROW: Final = """(row, token) => {
    const root = document.documentElement, range = document.createRange();
    const span = r => [r.left + scrollX, r.right + scrollX];
    const line = row.querySelector(':scope > p');
    const boxes = [row.parentElement, row, line];
    const node = [...line.childNodes].find(n => n.data?.includes(token));
    range.setStart(node, node.data.indexOf(token));
    range.setEnd(node, node.data.indexOf(token) + token.length);
    const [grid, box, paragraph] = boxes.map(el => span(el.getBoundingClientRect()));
    return {root: [root.scrollWidth, root.clientWidth], grid, row: box, line: paragraph,
        parts: [...range.getClientRects()].filter(r => r.width && r.height).map(span),
        local: boxes.map(el => [el.scrollWidth, el.clientWidth]),
        clip: boxes.map(el => getComputedStyle(el).overflowX), text: line.innerText};
}"""


def _watch(page: Page) -> list[str]:
    """Record console errors, uncaught errors and failed or refused resources."""
    noise: list[str] = []
    page.on("console", lambda m: noise.append(m.text) if m.type == "error" else None)
    page.on("pageerror", lambda error: noise.append(f"uncaught: {error}"))
    page.on("requestfailed", lambda request: noise.append(f"failed: {request.url}"))
    page.on(
        "response",
        lambda r: noise.append(f"{r.status}: {r.url}") if r.status >= 400 else None,
    )
    return noise


def _cold_chain(page: Page, origin: str, target: str) -> list[APIResponse]:
    """GET /favicon.ico uncached; a second hop exists only for a 302 to `target`."""
    api = page.context.request
    hops = [api.get(f"{origin}/favicon.ico", max_redirects=0, headers=COLD)]
    if hops[0].status == 302 and hops[0].headers.get("location") == target:
        hops.append(api.get(origin + target, max_redirects=0, headers=COLD))
    return hops


def test_favicon(live_firm: Firms, open_page: OpenPage) -> None:
    live = live_firm()
    target = static("favicon.svg")
    firm, portal = open_page(live, None), open_page(live, None)
    portal.page.context.clear_cookies()  # the portal context holds no credentials
    sites = [(firm, live.url("")), (portal, live.url("", portal=True))]
    noise = [_watch(site.page) for site, _ in sites]
    for site, origin in sites:
        site.goto(f"{origin}/")
    chains = [_cold_chain(site.page, origin, target) for site, origin in sites]
    bodies = [chain[-1].body() for chain in chains]
    seen = [
        (
            [(hop.status, hop.url, hop.headers.get("location")) for hop in chain],
            chain[-1].headers.get("content-type"),
            len(body),
        )
        for chain, body in zip(chains, bodies, strict=True)
    ]
    assert [chain[-1].status for chain in chains] == [200, 200], f"{seen} {noise}"
    # A streamed redirect looks the same over HTTP, so ask Django for the response.
    host = urlsplit(live.url("", portal=True)).netloc
    reply = Client(HTTP_HOST=host).get("/favicon.ico", follow=False)
    assert (reply.status_code, reply.get("Location")) == (302, target), str(reply)
    assert reply.streaming is False, str(reply)
    authored = (Path(__file__).parents[2] / "static" / "favicon.svg").read_bytes()
    for (site, origin), chain, body in zip(sites, chains, bodies, strict=True):
        assert [hop.status for hop in chain] == [302, 200], str(seen)
        kind = chain[-1].headers.get("content-type", "").split(";")[0]
        assert kind == "image/svg+xml", str(seen)
        assert body == authored != b"", (len(body), len(authored))
        picture = f"data:image/svg+xml;base64,{base64.b64encode(body).decode()}"
        size = site.page.evaluate(DECODE, picture)
        assert min(size[:2]) > 0, size
        probe = site.page.context.request.get(
            f"{origin}/favicon.ico?v=1", max_redirects=0, headers=COLD
        )
        assert (probe.status, probe.headers.get("location")) == (302, target)
    assert noise == [[], []]
    assert_policed_roles()


def _frame(page: Page) -> Seen:
    """Measure once the payments panel has swapped in and the fonts are loaded."""
    expect(page.locator("[data-federal-payments-placeholder]")).to_have_count(0)
    page.evaluate("document.fonts.ready")
    frame: Seen = page.evaluate(TASKS)
    return frame


def _readable(frame: Seen, *, inline: bool) -> None:
    """Every row's text and controls sit unclipped inside the list and the screen."""
    (low, high), client = frame["list"][:2], frame["root"][1]
    for row in frame["rows"]:
        left, right = row["box"][:2]
        assert 0 <= low <= left <= right <= high <= client, str(row)
        for cell in row["cells"]:
            start, end = cell["box"][:2]
            field = cell["tag"] in CONTROLS[:2]  # a field carries no text of its own
            assert cell["usable"], str(cell)
            assert left <= start <= end <= right, f"{cell} {row['box']}"
            assert field or cell["parts"], str(cell)
            assert field or cell["local"][0] <= cell["local"][1], str(cell)
            assert all(start <= a <= b <= end for a, b, *_ in cell["parts"]), str(cell)
            assert not cell["clips"], str(cell)
            assert cell["hit"] or cell["tag"] not in CONTROLS, str(cell)
        boxes = [cell["box"] for cell in row["cells"]]
        assert not any(
            a[0] < b[1] and b[0] < a[1] and a[2] < b[3] and b[2] < a[3]
            for a, b in combinations(boxes, 2)
        ), str(row)
        if inline:
            select, reason, button = (
                cell["box"] for cell in row["cells"] if cell["tag"] in CONTROLS
            )
            assert select[1] <= reason[0] <= reason[1] <= button[0], str(row)
            assert select[3] == reason[3] == button[3], str(row)


def test_cycle_tasks(
    browser_server: LiveServer,
    open_page: OpenPage,
    settings: SettingsWrapper,
    tmp_path: Path,
    viewport: str,
) -> None:
    world = build_world(settings, tmp_path)
    world.owner.email = RESPONSIBLE
    world.owner.save(update_fields=["email"])
    enrol_totp(world.staff)
    firm = Firm(world.termo.tenant, world.owner, world.staff, [world.termo.client])
    live = LiveFirm(firm, browser_server.thread.port)
    with tenant_context(world.tenant_id):
        steps = {step.key: step for step in world.cycle.playbook_version.steps.all()}
        facts = {
            task.step_key: [
                steps[task.step_key].label_ptbr,
                task.get_state_display(),
                str(task.owner or "Fila da equipe"),
                f"{task.due_on:%d/%m/%Y}",
                *steps[task.step_key].depends_on,
                "Próximo estado da tarefa",
                "Motivo para dispensa",
                "Salvar tarefa",
            ]
            for task in sorted(
                world.cycle.tasks.select_related("owner"),
                key=lambda task: steps[task.step_key].position,
            )
        }
    staff = open_page(live, world.staff)
    staff.goto(live.url(f"/ciclos/{world.cycle.pk}/"))
    rows = staff.page.locator("section[aria-labelledby='graph-title'] > ul > li")
    expect(rows).to_have_count(8)
    frames = [_frame(staff.page)]
    for row in rows.all():
        row.get_by_label("Motivo para dispensa").press_sequentially(REASON)
    frames.append(_frame(staff.page))
    for row in rows.all():
        # Forced for collection only: a hidden control then fails `usable`, not a wait.
        row.get_by_label("Próximo estado da tarefa").select_option(index=1, force=True)
    frames.append(_frame(staff.page))
    staff.page.reload()
    frames.append(_frame(staff.page))
    pairs = [frame["root"] for frame in frames]
    spills = frames[0]["spills"]
    assert all(scroll <= client for scroll, client in pairs), f"{pairs} {spills}"
    for frame in frames:
        _readable(frame, inline=viewport == "desktop")
    for control in rows.locator("select, input[name=reason], button").all():
        control.click(trial=True)
    for row in rows.all():
        row.get_by_label("Próximo estado da tarefa").select_option(TaskState.WAIVED)
    chosen = rows.locator("select").evaluate_all("selects => selects.map(s => s.value)")
    assert chosen == [TaskState.WAIVED] * 8, str(chosen)
    shown = [row["text"] for row in frames[-1]["rows"]]
    for text, (key, lines) in zip(shown, facts.items(), strict=True):
        assert all(line in text for line in lines), f"{key} {lines} {text!r}"
    assert RESPONSIBLE in facts["aprovacao-envio"]
    assert [row["reason"] for row in frames[1]["rows"]] == [REASON] * 8
    assert [bool(row["action"]) for row in frames[2]["rows"]] == [True] * 8
    assert_policed_roles()


def _summary(
    live_firm: Firms, open_page: OpenPage, route: str
) -> tuple[BrowserPage, Locator, Seen]:
    """One active exception owned by DRAWER_OWNER, bound to its rendered summary."""
    live = live_firm()
    tenant, owner = live.firm.tenant, live.firm.owner
    client = add_client(live.firm, legal_name="Oficina Gama", base="112223330001")
    scope = {"tenant": tenant, "client": client, "provenance": "staff_entry"}
    with tenant_context(tenant.pk):
        engagement = Engagement.objects.create(
            **scope, service_kind="mei_mensal", starts_on=PERIOD, responsible=owner
        )
        TaxProfile.objects.create(**scope, regime="mei", valid_from=PERIOD)
        pack = PlaybookVersion.objects.get(
            playbook__key="mei-mensal", state="published"
        )
        opened = open_cycle(
            owner, engagement.pk, PERIOD, pack.pk, idempotency_key="axrm-070"
        )
    url = live.url(route.format(cycle=opened.id, client=client.pk, period=PERIOD))
    page = open_page(live, None)
    page.goto(url)
    section = page.page.locator("#pendencias")
    expect(section).to_contain_text("Nenhuma pendência aberta")
    staff = add_member(tenant, DRAWER_OWNER, TenantRole.STAFF_ACCOUNTANT)
    with tenant_context(tenant.pk):
        ClientAssignment.objects.create(tenant=tenant, client=client, user=staff)
        cycle = ServiceCycle.objects.get(pk=opened.id)
        open_exception(
            CERTIFICATE_EXPIRING,
            client.pk,
            actor=owner,
            cycle_id=cycle.pk,
            expected_version=cycle.version,
            owner=staff,
            review_on=REVIEW_ON,
        )
        problem = CycleException.objects.get(
            cycle=cycle, owner=staff, review_on=REVIEW_ON, state__in=ACTIVE_STATES
        )
    page.goto(url)
    expect(section.locator("[data-exception-id]")).to_have_count(1)
    row = section.locator(
        f":scope > div.grid > div[data-exception-id='{problem.pk}']"
        f"[data-reason='{CERTIFICATE_EXPIRING}']"
    )
    expect(row.locator("dialog")).to_be_hidden()
    expect(row.locator(":scope > a[aria-haspopup='dialog']")).to_be_visible()
    expect(row.locator(":scope > p")).to_be_visible()
    expect(row.locator(":scope > p")).to_have_text(SUMMARY)
    page.page.evaluate("document.fonts.ready")
    seen: Seen = row.evaluate(ROW, DRAWER_OWNER)
    return page, row, seen


def _stays_readable(page: BrowserPage, row: Locator, seen: Seen) -> None:
    """Nothing scrolls or clips, and the drawer opens and closes by keyboard."""
    assert seen["root"][0] <= seen["root"][1], str(seen)
    assert seen["parts"], str(seen)
    assert all(scroll <= client for scroll, client in seen["local"]), str(seen)
    assert seen["clip"] == ["visible"] * 3, str(seen)
    trigger = row.locator(":scope > a[aria-haspopup='dialog']")
    trigger.focus()
    with page.page.expect_navigation(wait_until="load"):
        page.page.keyboard.press("Enter")
    expect(row.locator("dialog")).to_be_visible()
    page.page.keyboard.press("Escape")
    expect(row.locator("dialog")).to_be_hidden()
    expect(trigger).to_be_focused()
    assert row.evaluate(ROW, DRAWER_OWNER) == seen
    assert_policed_roles()


def _row_fits(page: BrowserPage, row: Locator, seen: Seen) -> None:
    """D: the row DIV and its direct P stay inside the grid and the viewport."""
    grid, client = seen["grid"], seen["root"][1]
    assert all(
        grid[0] <= left <= right <= grid[1] and 0 <= left <= right <= client
        for left, right in (seen["row"], seen["line"])
    ), str(seen)
    _stays_readable(page, row, seen)


def _owner_fits(page: BrowserPage, row: Locator, seen: Seen) -> None:
    """E: every fragment of the owner token stays inside the P and the viewport."""
    line, client = seen["line"], seen["root"][1]
    assert all(
        line[0] <= left <= right <= line[1] and 0 <= left <= right <= client
        for left, right in seen["parts"]
    ), str(seen)
    _stays_readable(page, row, seen)


def test_cycle_detail_exception_row(live_firm: Firms, open_page: OpenPage) -> None:
    _row_fits(*_summary(live_firm, open_page, CYCLE_DETAIL))


def test_cycle_detail_exception_owner(live_firm: Firms, open_page: OpenPage) -> None:
    _owner_fits(*_summary(live_firm, open_page, CYCLE_DETAIL))


def test_workspace_exception_row(live_firm: Firms, open_page: OpenPage) -> None:
    _row_fits(*_summary(live_firm, open_page, WORKSPACE))


def test_workspace_exception_owner(live_firm: Firms, open_page: OpenPage) -> None:
    _owner_fits(*_summary(live_firm, open_page, WORKSPACE))
