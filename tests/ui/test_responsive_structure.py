"""The reflow contract the firm's screens hold, scanned across every template.

WHAT THIS PROTECTS. An accountant opens this product on a laptop and a phone in the
same morning. Four structural promises are what make the second one usable, and all
four fail the same way — silently, on a device nobody develops against, on the day
somebody adds a column:

  1. A wide table either scrolls inside its own container or dissolves into labelled
     blocks. Neither, and it pushes the whole page sideways at 360.
  2. Nothing is pinned to a pixel count. A box that cannot shrink is a box that
     overflows, and one that cannot grow clips a reader who enlarged their type.
  3. The shell declares the viewport. Without it the document lays out at 980 CSS
     pixels and is scaled down — every figure too small to read, every control too
     small to hit — and every other promise here is then measured against a viewport
     that is not the device's.
  4. A grid that lays out three or more columns declares that only behind a
     breakpoint. Three columns of 360 minus the gutters is not a layout, it is four
     truncated words.

WHAT THIS IS NOT. It is not a snapshot of utility classes. `sm:grid-cols-2` is read
for the PROPERTY it carries — a column count that moves at a breakpoint — and never
compared against its own spelling, because a suite that reddens on a legitimate
restyle stops being read, and a suite nobody reads catches nothing at all. The only
literals here are the four the contracts are written in: `.data-table`, `.table-wrap`,
`.row-stack` and `data-label`.

THE REVIEW WIDTHS ARE 360 / 768 / 1024 / 1440 — `responsive_scan.REVIEW_WIDTHS`.
Nothing below measures a rendered pixel, because a Django test client has no viewport;
these are the widths the structure scanned here has to survive, and they are the same
four the optional screenshot pass reviews at. Named in one place so the two cannot
drift apart without somebody editing that tuple.

THE NON-VACUITY GATES LIVE IN THE HELPERS, not in sentinel cases of their own. Every
claim below is an assertion that some list is empty, and an empty list is exactly what
a scan that reached no files, a surface that lost its tables, or a regex edited into
uselessness all produce. A standalone sentinel is one `pytest -k` away from being
deselected while the cases depending on it keep running green over nothing; an assert
inside the helper each case calls cannot be deselected at all.

The portal holds the same four promises under its own standalone shell and is scanned
by `tests/portal/test_responsive_structure.py`. Mirrored rather than shared, for the
reason `tests/portal/test_portal_layout.py` gives: the two layouts are different files
by construction, so a scan that only ever walks this one says nothing about that one.
"""

from pathlib import Path
from typing import Final

from django.conf import settings

from tests.ui.responsive_scan import (
    DEVICE_WIDTH,
    REVIEW_WIDTHS,
    ZOOM_LOCKS,
    viewport_of,
)

SURFACE: Final = "firm"

# The firm's shell, and the standalone entrance shell every allauth screen renders
# inside. The second one extends nothing — see its own note for why sharing the first
# would 500 the portal's sign-in page — so it holds the viewport promise separately or
# not at all, and "not at all" is a sign-in page scaled down to illegibility on the
# first screen anybody ever sees.
FIRM_SHELL: Final[Path] = Path(settings.BASE_DIR) / "templates" / "base.html"
ENTRANCE_SHELL: Final[Path] = (
    Path(settings.BASE_DIR) / "templates" / "allauth" / "layouts" / "base.html"
)

# The four grids this contract is named for: two metric ramps, the twelve-month DAS
# calendar, and the client identity facts. Named by template rather than by class
# string — the claim is that each of these surfaces moves its column count at a
# breakpoint, not that it does so with any particular utility.
RESPONSIVE_GRID_SURFACES: Final = (
    "obligations/_counts.html",
    "core/dashboard.html",
    "obligations/_calendar_strip.html",
    "clients/_identity.html",
)

# Floors for the non-vacuity gates, each well under what the surface ships today and
# each far above zero. Seven tables live across five templates, so five survives
# retiring a whole screen while still refusing a surface that lost the family. The
# other three are round numbers under 332 class attributes, 36 data cells and 11
# column declarations: enough headroom for ordinary churn, tight enough that a parse
# which quietly stopped working cannot report itself as compliance.
TABLE_FLOOR: Final = 5
CLASS_ATTRIBUTE_FLOOR: Final = 100
DATA_CELL_FLOOR: Final = 20
COLUMN_DECLARATION_FLOOR: Final = len(RESPONSIVE_GRID_SURFACES)


def test_the_firm_shell_declares_a_reflowing_viewport() -> None:
    """Without the tag the layout is measured against a viewport nobody has."""
    tag = viewport_of(FIRM_SHELL, surface=SURFACE)
    assert DEVICE_WIDTH in tag, (
        f"{FIRM_SHELL.name} declares a viewport that is not the device's — {tag} — so "
        f"every page it wraps lays itself out at a desktop width and is then scaled "
        f"down, and none of the reflow above ever runs at {REVIEW_WIDTHS[0]}px"
    )
    locked = [lock for lock in ZOOM_LOCKS if lock in tag.replace(" ", "")]
    assert locked == [], (
        f"{FIRM_SHELL.name} takes pinch-zoom away from the reader — {locked} — which "
        f"is a WCAG 1.4.4 failure and the one recovery left to somebody whose eyes "
        f"the layout did not anticipate"
    )


def test_the_entrance_shell_declares_a_reflowing_viewport() -> None:
    """The allauth layout extends nothing, so it holds the promise on its own.

    It is also the shell rendered on BOTH hosts: `/accounts/` is mounted at the same
    path on the firm's subdomain and on the portal's, so this file is the sign-in page
    a MEI owner meets before any other screen in the product.
    """
    tag = viewport_of(ENTRANCE_SHELL, surface="entrance")
    assert DEVICE_WIDTH in tag, (
        f"the entrance shell declares a viewport that is not the device's — {tag} — "
        f"so the sign-in card is laid out wide and scaled down on the first screen a "
        f"client ever sees"
    )
    locked = [lock for lock in ZOOM_LOCKS if lock in tag.replace(" ", "")]
    assert locked == [], f"the entrance shell takes pinch-zoom away: {locked}"
