"""AXRM-071: an exception's owner is chosen from radios that paint each full name."""

import re
from dataclasses import dataclass
from urllib.parse import parse_qs, urlsplit

import pytest
from django.urls import reverse
from playwright.sync_api import Locator, Request, expect

from apps.accounts.models import User
from apps.core.tenancy import tenant_context
from apps.cycles import models as cycles
from apps.tenants.models import Membership, TenantRole
from tests.browser import test_cycle_layout as layout
from tests.browser.harness import BrowserPage, LiveFirm, assert_policed_roles, axe_check
from tests.browser.test_cycle_layout import Firms, OpenPage, Seen
from tests.ui.factories import Firm, add_member, assign

pytestmark = pytest.mark.browser

EVENT = ["type", "aggregate_type", "aggregate_id", "tenant_id", "actor_id", "payload"]
# `marks`: each painted copy of the token in the form (never an <option>).
# `steady`: the pose held for two frames, and still holds once everything is measured.
STATE = """async (form, token) => {
    const dialog = form.closest('dialog'), root = document.documentElement;
    const shown = {visibilityProperty: true, opacityProperty: true};
    const pose = () => JSON.stringify([scrollX, scrollY, innerWidth, innerHeight,
        [...document.querySelectorAll('*')].filter(el => el.contains(dialog)
            || dialog.contains(el)).map(el => [el === document.activeElement,
            el.scrollLeft, el.scrollTop, el.getBoundingClientRect()])]);
    await document.fonts.ready;
    let still = 0, last = pose();
    for (let frame = 0; frame < 90 && still < 2; frame++) {
        await new Promise(requestAnimationFrame);
        still = last === (last = pose()) ? still + 1 : 0;
    }
    const marks = [], walker = document.createTreeWalker(form, NodeFilter.SHOW_TEXT);
    for (let node; (node = walker.nextNode());) {
        const at = node.data.indexOf(token), host = node.parentElement;
        if (at < 0 || host.closest('option') || !host.checkVisibility(shown)) continue;
        const range = document.createRange(), out = [], flaws = [];
        const boxes = [[0, 0, innerWidth, innerHeight]];
        for (let el = host; el !== dialog.parentElement; el = el.parentElement) {
            const s = getComputedStyle(el), r = el.getBoundingClientRect();
            const x = r.left + el.clientLeft, y = r.top + el.clientTop;
            boxes.push(el === dialog ? [x, y, x + el.clientWidth, y + el.clientHeight]
                : [r.left, r.top, r.right, r.bottom]);
            if (`${s.opacity} ${s.clipPath} ${s.maskImage} ${s.webkitLineClamp}`
                    !== '1 none none none' || el.scrollWidth > el.clientWidth
                    || el !== dialog && s.overflow !== 'visible' || el === host
                    && /[,/] ?0[)]$/.test(s.color)) flaws.push(el.tagName);
        }
        const chars = [...token].map((_, index) => {
            range.setStart(node, at + index);
            range.setEnd(node, at + index + 1);
            return [...range.getClientRects()].filter(r => r.width > 0 && r.height > 0)
                .map(r => {
                    const x = (r.left + r.right) / 2, y = (r.top + r.bottom) / 2;
                    if (document.elementFromPoint(x, y) !== host) flaws.push(index);
                    if (boxes.some(([a, b, c, d]) => r.left < a || r.top < b
                        || r.right > c || r.bottom > d)) out.push(index);
                    return [r.left, r.top, r.right, r.bottom];
                });
        });
        marks.push({text: host.innerText.trim(), chars, boxes, out, flaws});
    }
    const owners = [...form.elements].filter(e => e.name === 'owner_id');
    const group = form.querySelector('fieldset'), legend = group?.firstElementChild;
    const radios = [...(group?.querySelectorAll('input') ?? [])];
    const active = document.activeElement, focusCss = getComputedStyle(active);
    return {marks, root: [root.scrollWidth, root.clientWidth],
        picked: owners.flatMap(e => e.tagName === 'SELECT'
            ? [...e.selectedOptions].map(o => [o.value, o.text]) : e.checked
            ? [[e.value, [...e.labels].map(l => l.innerText.trim()).join()]] : []),
        focus: [active.getAttribute('value'), dialog.contains(active),
            focusCss.outlineStyle !== 'none' && parseFloat(focusCss.outlineWidth) > 0],
        sent: new FormData(form).getAll('owner_id'), fields: owners.length,
        refused: form.refused ??= (form.addEventListener('invalid',
            e => form.refused.push(e.target.value), true), []),
        legend: [form.querySelectorAll('fieldset').length, legend?.tagName,
            legend?.innerText.trim(), legend?.checkVisibility(shown)],
        valid: [form.matches(':valid'), group?.matches(':valid')],
        radios: radios.map(e => {
            const [label] = e.labels, box = label?.getBoundingClientRect();
            return [e.type, e.getAttribute('name'), e.getAttribute('value'), e.required,
                e.disabled, e.form === form, e.labels.length === 1 && label.contains(e)
                && label.htmlFor === e.id
                && document.querySelectorAll(`[id="${e.id}"]`).length === 1,
                label?.innerText.trim(), Math.min(box?.width, box?.height) >= 24
                && e.offsetWidth * e.offsetHeight > 0 && e.checkVisibility(shown)];
        }),
        checks: radios.map(e => [e.checked, e.defaultChecked]),
        missing: radios.map(e => e.validity.valueMissing),
        steady: [still === 2, last === pose()]};
}"""


def _painted(seen: Seen, token: str) -> None:
    """At rest, the token is painted once, each character inside every box around it."""
    marks = seen["marks"]
    assert seen["steady"] == [True, True], f"not at rest: {seen['steady']}"
    painted = [[mark["text"], sum(map(bool, mark["chars"]))] for mark in marks]
    assert painted == [[token, len(token)]], f"{seen['picked']} painted {marks}"
    assert not marks[0]["out"], str(marks[0])
    spill = (marks[0]["flaws"], seen["root"][0] > seen["root"][1])
    assert spill == ([], False), str(seen)


@dataclass(frozen=True)
class Scene:
    """One open exception on one consumer, and what the journey compares it with."""

    page: BrowserPage
    row: Locator
    form: Locator
    firm: Firm
    problem: cycles.Exception
    sent: list[Request]
    target: str
    origin: str

    def state(self, token: str) -> Seen:
        seen: Seen = self.form.evaluate(STATE, token)
        return seen

    def cut(self) -> tuple[Seen, list[tuple[object, ...]]]:
        with tenant_context(self.firm.tenant.pk):
            events = cycles.CycleEvent.objects.order_by("occurred_at", "id")
            record = cycles.Exception.objects.values().get(pk=self.problem.pk)
            return dict(record), list(events.values_list("id", *EVENT))

    def enter(self) -> None:
        self.row.locator(":scope > a[aria-haspopup='dialog']").focus()
        with self.page.page.expect_navigation(wait_until="load"):
            self.page.page.keyboard.press("Enter")
        expect(self.row.locator("dialog")).to_be_visible()

    def closed(self, owner: User) -> None:
        said = f"Responsável: {owner.email}. Revisar até 15/09/2026. Aberta"
        expect(self.row.locator("dialog")).to_be_hidden()
        expect(self.row.locator(":scope > p")).to_contain_text(said)

    def leave(self, owner: User) -> None:
        self.page.page.keyboard.press("Escape")
        expect(self.row.locator(":scope > a[aria-haspopup='dialog']")).to_be_focused()
        self.closed(owner)
        self.page.page.reload()
        self.closed(owner)

    def roles(self) -> list[tuple[str, str, str]]:
        tree = self.form.locator("fieldset").aria_snapshot()
        return re.findall(r'(group|radio) "(.*)"( \[checked\])?', tree)

    def chosen(self, member: User) -> Seen:
        """Only this member is checked; the full name is painted, sent and valid."""
        seen, mine = self.state(member.email), [str(member.pk)]
        ready = (seen["steady"], seen["focus"][1], seen["picked"])
        assert ready == ([True, True], True, [[*mine, member.email]]), str(seen)
        _painted(seen, member.email)
        assert (seen["sent"], seen["valid"]) == (mine, [True, True]), str(seen)
        checked = [name for _, name, mark in self.roles() if mark]
        assert checked == [member.email], checked
        return seen

    def census(self, roster: list[User], saved: User | None) -> None:
        """One required radio per eligible member, in order; only `saved` is checked."""
        seen, nobody = self.state(roster[0].email), saved is None
        assert seen["steady"] == [True, True], f"not at rest: {seen['steady']}"
        assert seen["legend"] == [1, "LEGEND", "Responsável", True], str(seen)
        fixed = ["radio", "owner_id", True, False, True, True]
        rows = [[*fixed[:2], str(m.pk), *fixed[2:], m.email, True] for m in roster]
        assert seen["radios"] == rows, str(seen["radios"])
        assert seen["checks"] == [[m == saved] * 2 for m in roster], str(seen["checks"])
        sent = [] if saved is None else [str(saved.pk)]
        assert (seen["fields"], seen["sent"]) == (len(roster), sent), str(seen)
        valid = (seen["valid"], seen["missing"])
        assert valid == ([not nobody] * 2, [nobody] * len(roster)), str(seen)
        said = [("radio", m.email, " [checked]" if m == saved else "") for m in roster]
        assert self.roles() == [("group", "Responsável", ""), *said], self.roles()

    def assign(self, member: User, version: int) -> None:
        """Atribuir sends one exact assignment and lands on the open drawer."""
        before, page = len(self.sent), self.page.page
        with page.expect_navigation(wait_until="load") as landing:
            self.form.get_by_role("button", name="Atribuir", exact=True).click()
        new = self.sent[before:]
        assert len(new) == 1, [post.url for post in new]
        body = parse_qs(new[0].post_data or "", keep_blank_values=True)
        action = reverse("cycle-exception-action", args=[self.problem.pk])
        urls = [new[0].url, landing.value.url, page.url]
        paths = [urlsplit(url)._replace(scheme="", netloc="").geturl() for url in urls]
        there = self.target.split("#")[0]
        assert paths == [f"{action}?origem={self.origin}", there, self.target], paths
        want = {"action": ["assign"], "expected_version": [str(version)]}
        want |= {"origin": [self.origin], "owner_id": [str(member.pk)]}
        token, answer = body.pop("csrfmiddlewaretoken", []), new[0].response()
        assert ([*map(bool, token)], body) == ([True], want), body
        assert answer is not None
        found = (answer.status, answer.headers.get("location"), landing.value.status)
        assert found == (302, self.target, 200), found
        expect(self.row.locator("dialog")).to_be_visible()


def _reads(scene: Scene, viewer: User, staff: User) -> None:
    """Nothing here saves: the first reading, the keys, an owner no longer eligible."""
    page, original = scene.page.page, scene.cut()
    scene.chosen(staff)  # B stops here: a select paints no full name
    scene.census([viewer, staff], staff)
    faces = [radio.screenshot() for radio in scene.form.locator("fieldset input").all()]
    assert faces[0] != faces[1], "the checked radio looks like the unchecked one"
    expect(scene.form.locator("fieldset")).to_be_visible()
    axe_check(page)
    for _ in range(12):
        if scene.state(staff.email)["focus"][0] != str(staff.pk):
            page.keyboard.press("Tab")
    assert scene.chosen(staff)["focus"] == [str(staff.pk), True, True]
    for key, member in (("ArrowUp", viewer), ("ArrowDown", staff)):
        page.keyboard.press(key)
        assert scene.chosen(member)["focus"] == [str(member.pk), True, True]
    scene.leave(staff)
    assert (scene.sent, scene.cut()) == ([], original)
    seat = Membership.objects.filter(tenant=scene.firm.tenant, user=staff)
    seat.update(is_active=False)  # the saved owner is no longer eligible
    try:
        page.reload()
        scene.closed(staff)
        scene.enter()
        scene.census([viewer], None)
        scene.form.get_by_role("button", name="Atribuir", exact=True).click()
        at = scene.state(viewer.email)
        heard = (at["steady"], at["refused"], at["missing"], scene.sent, scene.cut())
        assert heard == ([True, True], [str(viewer.pk)], [True], [], original)
        scene.form.locator("fieldset label").click()
        scene.chosen(viewer)
        scene.leave(staff)
        assert (scene.sent, scene.cut()) == ([], original)
    finally:
        seat.update(is_active=True)
    scene.enter()
    scene.census([viewer, staff], staff)
    assert (scene.sent, scene.cut()) == ([], original)


def _writes(scene: Scene, viewer: User, staff: User) -> None:
    """One changed assignment saves, 42 members stay readable, a repeat is a no-op."""
    page, firm, (was, events) = scene.page.page, scene.firm, scene.cut()
    labels = scene.form.locator("fieldset label")
    labels.first.click()
    scene.chosen(viewer)
    scene.assign(viewer, was["version"])
    saved = scene.cut()
    assert saved[0]["owner_id"] == viewer.pk, f"version {saved[0]['version']}"
    assert saved[0] == {**was, "owner_id": viewer.pk, "version": was["version"] + 1}
    pk, home = scene.problem.pk, firm.tenant.pk
    told = ("exception.assigned", "Exception", pk, home, viewer.pk)
    new = (saved[1][-1][0], *told, {"owner_id": str(viewer.pk)})
    assert saved[1] == [*events, new], saved[1][len(events) :]
    page.reload()
    scene.chosen(viewer)
    scene.leave(viewer)
    scene.enter()
    scene.census([viewer, staff], viewer)
    assert (len(scene.sent), scene.cut()) == (1, saved)
    mail = [*(f"z{n:02}@example.test" for n in range(39)), f"{'z' * 60}@example.test"]
    extra = [add_member(firm.tenant, m, TenantRole.STAFF_ACCOUNTANT) for m in mail]
    for member in extra:
        assign(firm, firm.clients[-1], member)
    roster = [viewer, staff, *extra]
    page.reload()
    scene.census(roster, viewer)
    for index, member in enumerate(roster):
        labels.nth(index).scroll_into_view_if_needed()
        _painted(scene.state(member.email), member.email)
    labels.last.click()
    scene.chosen(extra[-1])
    for key, member in (("ArrowDown", viewer), ("ArrowUp", extra[-1])):
        page.keyboard.press(key)
        assert scene.chosen(member)["focus"] == [str(member.pk), True, True]
    labels.first.click()
    scene.chosen(viewer)
    page.keyboard.press("Tab")
    button = scene.form.get_by_role("button", name="Atribuir", exact=True)
    expect(button).to_be_focused()
    expect(button).to_be_in_viewport()
    scene.leave(viewer)
    assert (len(scene.sent), scene.cut()) == (1, saved)
    scene.enter()
    scene.assign(viewer, saved[0]["version"])
    assert (len(scene.sent), scene.cut()) == (2, saved)


def _journey(live_firm: Firms, open_page: OpenPage, route: str, origin: str) -> None:
    lives: list[LiveFirm] = []
    sent: list[Request] = []

    def watched(live: LiveFirm, user: User | None = None) -> BrowserPage:
        lives.append(live)
        new = open_page(live, user)
        new.page.on("request", lambda r: sent.append(r) if r.method == "POST" else None)
        return new

    page, row, _ = layout._summary(live_firm, watched, route)
    firm, form = lives[0].firm, "dialog form:has(input[name='action'][value='assign'])"
    with tenant_context(firm.tenant.pk):
        problem = cycles.Exception.objects.select_related("owner").get(
            owner__email=layout.DRAWER_OWNER, review_on=layout.REVIEW_ON, state="aberta"
        )
    there = {"cycle": problem.cycle_id, "client": problem.client_id}
    target = route.format(**there, period=layout.PERIOD)
    target += f"{'&' if '?' in target else '?'}pendencia={problem.pk}#pendencias"
    scene = Scene(page, row, row.locator(form), firm, problem, sent, target, origin)
    assert row.get_attribute("data-exception-id") == str(problem.pk)
    scene.enter()
    _reads(scene, firm.owner, problem.owner)
    _writes(scene, firm.owner, problem.owner)
    page.assert_clean_console()
    assert_policed_roles()


def test_cycle_detail_owner_radio(live_firm: Firms, open_page: OpenPage) -> None:
    _journey(live_firm, open_page, layout.CYCLE_DETAIL, "ciclo")


def test_workspace_owner_radio(live_firm: Firms, open_page: OpenPage) -> None:
    _journey(live_firm, open_page, layout.WORKSPACE, "cliente")
