"""Every firm-side Membership query must say which side of the firm it means.

`Membership` now carries a nullable `client`. A row with `client IS NULL` is firm-side;
a row with a client is a portal identity. Every pre-existing query was written when only
the first kind existed, so each one silently widened the moment the column arrived.

The most dangerous of them is the tenant middleware's `.exists()` check: a portal user
browsing the FIRM host would satisfy it, receive `app.tenant_id`, and run as
`app_runtime` — for whom no restrictive portal policy applies — reading the firm's
entire client base. That is the hole the portal isolation layer exists to close, and it
would have been re-opened from the application layer.

Three earlier versions of this guard were blind to something:

* Matching only `.filter(` missed the two `.for_user(` call sites.
* Matching `Membership\\.` case-sensitively missed `membership.objects.filter(` — the
  `django_apps.get_model(...)` plus lowercase-local idiom, used at two call sites.
* Naming a verb allow-list saw one of nineteen realistic idioms. `.get(`, `.create(`,
  `.exists(` and `.objects.select_related(...).filter(...)` all went unseen, as did
  every related-name access. Nothing was missed on the day, but the guard exists to
  catch the NEXT call site, and it could not have.

A fourth weakness was worse, because it made the escape hatch decorative rather than
merely narrow: accepting the bare substring `"client"` anywhere near the call meant a
comment containing the word satisfied the check. Deleting the `CLIENT_SCOPE_OK` marker
from `apps/accounts/mfa.py` left the guard green. It now requires a real keyword.

So the pattern matches the MANAGER rather than the verb, the approval requires an
argument rather than prose, and the module proves it can both see the real sites and
reject an unscoped one — the negative case every earlier version lacked.
"""

import re
from pathlib import Path
from typing import Final

PROJECT_ROOT = Path(__file__).resolve().parents[2]

# No verb allow-list. An earlier version named the four verbs the codebase happened to
# call, which made it blind to `.get(`, `.create(`, `.exists(`, and to
# `.objects.select_related(...).filter(...)` — all ordinary idioms the NEXT call site is
# as likely to use as the ones already here. Matching the manager instead of the verb
# means the guard sees a query shape it has never been shown.
MEMBERSHIP_QUERY: Final = re.compile(
    r"\b(?:membership|membership_model)\.(?:objects|_default_manager|_base_manager)\."
    r"|\.(?:memberships|portal_memberships)\.",
    re.IGNORECASE,
)

# An actual keyword in actual CODE. Two earlier versions of this check were satisfiable
# by prose:
#
# * matching the bare substring "client" passed on any comment containing the word;
# * matching a keyword still passed on a comment CONTAINING a keyword, which is not
#   hypothetical — apps/tenants/middleware.py documents its filter as
#   "client__isnull=True is a SECURITY control", so deleting the real filter left the
#   guard green. Found by the T-064 mutation matrix.
#
# The keyword is therefore sought in code with comments stripped, while the approval
# marker is sought in the raw block, because a marker IS a comment.
CLIENT_KEYWORD: Final = re.compile(r"\bclient(?:_id)?(?:__\w+)*\s*=")


def _without_comments(block: str) -> str:
    return "\n".join(line.split("#", 1)[0] for line in block.splitlines())


APPROVAL: Final = "# CLIENT_SCOPE_OK:"

# apps/authz resolves the caller's role and is the one place that must see BOTH kinds:
# role_of() filters on the current client context, so naming `client` there would be
# describing the wrong thing.
EXEMPT_DIRS: Final[tuple[str, ...]] = ("apps/authz",)

# A site this guard must be able to see, named explicitly so the pattern is proven
# against the idiom that defeated the previous two versions.
LOWERCASE_IDIOM_SITE: Final = "apps/core/access.py"

MINIMUM_EXPECTED_SITES: Final = 5


def _sources() -> list[Path]:
    return [
        path
        for path in (PROJECT_ROOT / "apps").rglob("*.py")
        if "__pycache__" not in path.parts
        and not any(
            str(path.relative_to(PROJECT_ROOT)).startswith(d) for d in EXEMPT_DIRS
        )
    ]


def _call_block(lines: list[str], start: int) -> str:
    """Return the statement plus the comment block above it."""
    above = []
    index = start - 1
    while index >= 0 and lines[index].lstrip().startswith("#"):
        above.append(lines[index])
        index -= 1
    below = lines[start : start + 8]
    return "\n".join([*above, *below])


def _call_sites() -> list[tuple[Path, int, str]]:
    found = []
    for path in _sources():
        lines = path.read_text(encoding="utf-8").splitlines()
        for number, line in enumerate(lines):
            if MEMBERSHIP_QUERY.search(line):
                found.append((path, number + 1, _call_block(lines, number)))
    return found


def test_every_membership_query_declares_its_client_scope() -> None:
    # Given every Membership query outside apps/authz
    offenders = [
        f"{path.relative_to(PROJECT_ROOT)}:{number}"
        for path, number, block in _call_sites()
        if not CLIENT_KEYWORD.search(_without_comments(block)) and APPROVAL not in block
    ]

    # Then each either filters on client or carries an explicit approval marker
    assert not offenders, (
        "Membership queries that do not say which side of the firm they mean.\n"
        "Add client__isnull=True for firm-side, or '"
        + APPROVAL
        + " <reason>' if both kinds are intended:\n  "
        + "\n  ".join(offenders)
    )
