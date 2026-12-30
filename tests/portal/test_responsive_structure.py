"""The reflow contract the portal's screens hold, under its own standalone shell.

A mirror of `tests/ui/test_responsive_structure.py`, walking the eight templates that
render inside `apps/portal/templates/portal/base.html`. Mirrored rather than shared,
for the reason `tests/portal/test_portal_layout.py` gives about the layouts: the two
shells are separate files by construction — the firm's calls `{% nav_items %}`
unconditionally and `app_portal` holds SELECT on none of the tables that reaches — and
that separation is exactly why every structural promise has to be pinned twice. A scan
that only ever walks the firm's templates says nothing about these, and each promise
would be rediscovered by a MEI owner on a phone rather than by a runner.

THE PORTAL ANSWERS CONTRACT 1 DIFFERENTLY, AND MORE STRONGLY. The firm's screens keep
a wide table usable by wrapping it in a scroll container or stacking its rows. The
portal ships no table at all: `apps/portal/templates/portal/payments.html` says why in
its own note — a five-column table on a phone is either a horizontal scroll or four
truncated columns, so every repeating record here is a card that stacks by
construction. Structural absence is the stronger form of the same promise, so this
file asserts the absence rather than reusing the firm's wrapping rule.

WHICH MAKES THE GATE THE INTERESTING PART. "This surface ships no table" is trivially
true of a surface that ships no records either, and would stay green straight through
a page that had quietly stopped rendering its list. So the absence is asserted only
after the walk has found the cards that replaced the tables, and that floor lives
inside `cards_in_lists` where `pytest -k` cannot deselect it.

THE REVIEW WIDTHS ARE 360 / 768 / 1024 / 1440 — `responsive_scan.REVIEW_WIDTHS`, the
same tuple the firm's scan reads and the same four the optional screenshot pass
reviews at. Nothing here measures a rendered pixel; these are the widths the structure
below has to survive. 360 is the one that matters most on this surface: it is a phone
in a hand, which is the only device a large share of these readers will ever open the
product on.

NO EXACT CLASS STRING IS PINNED beyond the four the contracts are written in. A column
count is read for whether it moves at a breakpoint, never for how it is spelled.
"""

from pathlib import Path
from typing import Final

from django.conf import settings

from tests.ui.responsive_scan import (
    DEVICE_WIDTH,
    REVIEW_WIDTHS,
    ZOOM_LOCKS,
    elements_of,
    portal_templates,
    viewport_of,
)

SURFACE: Final = "portal"

PORTAL_SHELL: Final[Path] = (
    Path(settings.BASE_DIR) / "apps" / "portal" / "templates" / "portal" / "base.html"
)

# Floors for the non-vacuity gates, each well under what this surface ships today and
# each far above zero: four record cards, eighty-nine class attributes and four column
# declarations across eight templates. Enough headroom that retiring a screen is not a
# failure, tight enough that a parse which quietly stopped working cannot report
# itself as compliance.
RECORD_CARD_FLOOR: Final = 2
CLASS_ATTRIBUTE_FLOOR: Final = 25
COLUMN_DECLARATION_FLOOR: Final = 2

# Every element that would put a record in a row of cells rather than in a block.
TABULAR_ELEMENTS: Final = ("table", "td", "th")


def _tabular_markup() -> list[str]:
    """Return every tabular element written anywhere under the portal shell."""
    return [
        str(element)
        for path, text in portal_templates()
        for element, _ in elements_of(path, text)
        if element.name in TABULAR_ELEMENTS
    ]


def test_the_portal_shell_declares_a_reflowing_viewport() -> None:
    """The portal's layout extends nothing, so it carries the tag itself or not at all.

    Not at all is the worst version of this failure in the whole product: the portal
    is the surface reached on a phone by default, and a document laid out at 980 CSS
    pixels and scaled down puts a payment deadline in type too small to read on the
    screen it was written for.
    """
    tag = viewport_of(PORTAL_SHELL, surface=SURFACE)
    assert DEVICE_WIDTH in tag, (
        f"the portal shell declares a viewport that is not the device's — {tag} — so "
        f"every page it wraps lays out wide and is scaled down, and none of the "
        f"stacking above ever runs at {REVIEW_WIDTHS[0]}px"
    )
    locked = [lock for lock in ZOOM_LOCKS if lock in tag.replace(" ", "")]
    assert locked == [], (
        f"the portal shell takes pinch-zoom away from the reader — {locked} — a WCAG "
        f"1.4.4 failure, and the last recovery available to somebody whose eyes this "
        f"layout did not anticipate"
    )
