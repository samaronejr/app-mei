"""AXRM-079: no horizontal scroll to read either empty payments note."""

from typing import Final

import pytest
from playwright.sync_api import expect

from tests.browser.harness import assert_policed_roles
from tests.browser.test_cycle_layout import Firms, OpenPage
from tests.browser.test_federal_payments_panel import FLAGS, _seed

NOTES: Final = (
    "Nenhum DAS desta competência foi associado. Isso não indica falta de pagamento.",
    "Pagamentos que não correspondem a um DAS-MEI aparecem aqui para revisão.",
)
MEASURE: Final = """async note => {
    const clip = note.closest('.table-wrap'), root = document.documentElement;
    await document.fonts.ready;
    window.scrollTo({top: scrollY + note.getBoundingClientRect().top - innerHeight/2,
                     behavior: 'instant'});
    const pose = () => JSON.stringify([note.getBoundingClientRect(),
        clip.getBoundingClientRect(), clip.scrollLeft, scrollX, scrollY]);
    let last = pose(), still = 0;
    for (let i = 0; i < 90 && still < 2; i++) {
        await new Promise(requestAnimationFrame);
        still = last === (last = pose()) ? still + 1 : 0;
    }
    const box = clip.getBoundingClientRect(), range = document.createRange();
    const left = box.left + clip.clientLeft, top = box.top + clip.clientTop;
    const right = Math.min(left + clip.clientWidth, root.clientWidth);
    const bottom = Math.min(top + clip.clientHeight, innerHeight);
    const node = note.firstChild, missed = [];
    for (let i = 0; i < node.length; i++) {
        if (node.data[i] === ' ') continue;
        range.setStart(node, i);
        range.setEnd(node, i+1);
        const rects = [...range.getClientRects()];
        if (!rects.length || rects.some(r => !r.width || !r.height ||
            r.left < Math.max(0,left) || r.right > right ||
            r.top < Math.max(0,top) || r.bottom > bottom ||
            !note.contains(document.elementFromPoint(
                (r.left+r.right)/2, (r.top+r.bottom)/2)))) missed.push(i);
    }
    return [still, scrollX, clip.scrollLeft, node.data, missed];
}"""


@pytest.mark.parametrize(
    ("case", "viewport"),
    [
        pytest.param((0,), "mobile", id="Q12-associated"),
        pytest.param((1,), "mobile", id="Q12-not-associated"),
        pytest.param((0, 1), "desktop", id="QC8"),
    ],
)
def test_client_page_contract(
    live_firm: Firms, open_page: OpenPage, case: tuple[int, ...]
) -> None:
    live = live_firm("notices", features=FLAGS)
    filled = _seed(live)
    opened = open_page(live, None)
    page = opened.page
    mobile = len(case) == 1
    assert page.viewport_size == (
        {"width": 390, "height": 844} if mobile else {"width": 1440, "height": 900}
    )
    opened.goto(live.url(filled))
    panel = page.locator("[data-federal-payments-panel]")
    rows = panel.locator("[data-federal-payment]")
    expect(rows).to_have_count(2)
    expect(rows.get_by_role("button", name="Emitir comprovante")).to_have_count(2)
    expect(
        rows.locator('input[name="csrfmiddlewaretoken"][value]:not([value=""])')
    ).to_have_count(2)
    region = panel.get_by_role(
        "region", name="Pagamentos associados a obrigações desta competência"
    )
    expect(region).to_have_attribute("tabindex", "0")
    expect(region.locator("caption")).to_have_text(
        "Pagamentos associados a obrigações desta competência"
    )
    if mobile:
        assert region.evaluate("el => el.scrollWidth > el.clientWidth")
        region.press("ArrowRight")
        page.wait_for_function(
            "el => el.scrollLeft > 0", arg=region.element_handle(), timeout=3000
        )

    opened.goto(live.url(filled.replace("2026-09", "2026-08")))
    notes = panel.locator('.table-wrap [data-ui-state="empty"] > p:last-child')
    expect(notes).to_have_count(2)
    for index in case:
        note = notes.nth(index)
        expect(note).to_have_text(NOTES[index])
        steady, window_left, table_left, text, missed = note.evaluate(MEASURE)
        assert (steady, window_left, table_left, text) == (2, 0, 0, NOTES[index])
        assert missed == [], "empty payment note clipped"
    opened.assert_clean_console()
    assert_policed_roles()
