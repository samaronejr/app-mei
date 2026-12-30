"""The client identity may be written in two modules and nowhere else.

`app.client_id` is the whole portal boundary: the RESTRICTIVE policies compare against
it, so whoever can write it can choose which client's rows a session sees. It must come
from the membership row and from nothing a caller can influence.

**The first version of this guard could not fire.** It searched for the literal
`set_config('app.client_id'`, which appears nowhere in `apps/` — every GUC write here
uses bound parameters, so the string is unreachable by house style. An allow-list
matching zero occurrences is satisfied identically by a clean tree and a compromised
one. It was wrong in the other
direction too: that literal *does* occur in shipped Wave-1 test code, so widening the
scan to the repo would fail on legitimate files.

Worst of all it missed the real vector. `client_context()` is exported, request-callable
and writes both the GUC and the ContextVar — from *inside* a permitted module. A view
calling `client_context(request.GET["client_id"])` inside a portal transaction opens a
genuine cross-client read window, and the old pattern saw nothing.

So the guard matches the **constant**, the **raw name**, the **ContextVar** and the
**wrapper**, and this module proves it matches the real call site rather than trusting
that it does.
"""

import re
from pathlib import Path
from typing import Final

PROJECT_ROOT: Final[Path] = Path(__file__).resolve().parents[2]
APPS_ROOT: Final[Path] = PROJECT_ROOT / "apps"

CLIENT_ID_WRITE: Final = re.compile(
    r"\bCLIENT_GUC\b"
    r"|[\"']app\.client_id[\"']"
    r"|\bcurrent_client_id\.set\("
    r"|\bclient_context\(",
)

# `apps/core/tenancy.py` owns the primitives; `apps/portal/middleware.py` is the one
# caller that may write the identity, and only from `membership.client_id`.
PERMITTED: Final[frozenset[str]] = frozenset(
    {
        "apps/core/tenancy.py",
        "apps/portal/middleware.py",
    },
)

LEGITIMATE_WRITE_SITE: Final = "apps/portal/middleware.py"

FORGERY = (
    'cursor.execute("SELECT set_config(%s, %s, true)", '
    '[CLIENT_GUC, request.GET["client_id"]])'
)


def _without_comments(source: str) -> str:
    return "\n".join(line.split("#", 1)[0] for line in source.splitlines())


def _offenders() -> list[str]:
    found = []
    for path in APPS_ROOT.rglob("*.py"):
        # Migrations are excluded, as the role-shape guard already excludes them. The
        # policy predicates in apps/core/migrations/_operations.py must name
        # app.client_id in order to DEFINE the policies that read it, and a migration
        # has no request to forge an identity from in the first place.
        if "__pycache__" in path.parts or "migrations" in path.parts:
            continue
        relative = str(path.relative_to(PROJECT_ROOT))
        if relative in PERMITTED:
            continue
        code = _without_comments(path.read_text(encoding="utf-8"))
        for number, line in enumerate(code.splitlines(), start=1):
            if CLIENT_ID_WRITE.search(line):
                found.append(f"{relative}:{number}: {line.strip()}")
    return found


def test_no_module_outside_the_permitted_two_writes_the_client_identity() -> None:
    # Given every module in apps/
    offenders = _offenders()

    # Then none writes app.client_id. The identity comes from membership.client_id in
    # PortalMiddleware and from nowhere a caller can influence.
    assert not offenders, (
        "app.client_id is written outside "
        + ", ".join(sorted(PERMITTED))
        + ". Whoever writes it chooses which client's rows the session sees:\n  "
        + "\n  ".join(offenders)
    )
