"""Helpers shared across suites, kept out of any one feature's test module."""

from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from html.parser import HTMLParser
from http import HTTPStatus
from typing import TYPE_CHECKING, Final

import pytest
from allauth.account.models import EmailAddress
from allauth.mfa import app_settings
from allauth.mfa.totp.internal import auth as totp_auth
from allauth.mfa.totp.internal.auth import (
    TOTP,
    format_hotp_value,
    hotp_value,
    yield_hotp_counters_from_time,
)
from django.test import Client
from django.urls import reverse
from django_ratelimit import core as ratelimit_core

from apps.accounts.models import User

if TYPE_CHECKING:  # stubs-only: this type does not exist at runtime
    from django.test.client import _MonkeyPatchedWSGIResponse

TOTP_SECRET = "MFRGGZDFMZTWQ2LKNNWG23TPOBYGC4TT"  # noqa: S105

# Any fixed instant. Only its constancy matters, and `conftest` empties the buckets
# around every test, so reusing one across the suite cannot carry a count forward.
PINNED_INSTANT: Final = 1_800_000_000.0


class _PinnedClock:
    def __init__(self, instant: float = PINNED_INSTANT) -> None:
        self._instant = instant

    def time(self) -> float:
        """Return the pinned instant, so every request lands in one window."""
        return self._instant

    def advance(self, seconds: float) -> None:
        self._instant += seconds


def pin_rate_limit_window(monkeypatch: pytest.MonkeyPatch) -> None:
    """Stop a rate-limit budget from being split across two counting windows.

    django-ratelimit derives its cache key from `int(time.time())` bucketed into
    fixed periods, so the counter resets the instant a window rolls. A test that
    issues a 120-request budget and asserts the next one is refused therefore depends
    on the whole budget being issued inside a single wall-clock minute: it passes on a
    fast machine and fails on a slow runner, where the request that should be refused
    is the first of a fresh window and is served.

    That is wall-clock dependence in the test, not a defect in the limiter — proven by
    holding the clock still and rolling it by exactly one period, which flips the same
    request between 429 and 200. Pinning the clock removes the dependence without
    touching a single assertion: the budget, the refusal, and the per-user separation
    are all still exercised.

    Only `django_ratelimit.core`'s reference to `time` is replaced, so nothing else in
    the process — least of all the deadline arithmetic this product is built on — sees
    a frozen clock.
    """
    monkeypatch.setattr(ratelimit_core, "time", _PinnedClock())


@contextmanager
def pinned_totp_window(*, step: int = 0) -> Iterator[None]:
    instant = PINNED_INSTANT + (step * app_settings.TOTP_PERIOD)
    clock = _PinnedClock(instant)
    with pytest.MonkeyPatch.context() as monkeypatch:
        monkeypatch.setattr(totp_auth, "time", clock)
        yield


def enrol_totp(user: User) -> None:
    """Give a firm-side account the second factor the product requires of it.

    Anyone holding an active `Membership` — or `is_staff` — is diverted to enrolment
    before reaching any view, so a fixture that builds a firm-side user and skips this
    is exercising that redirect rather than whatever it meant to assert.
    """
    TOTP.activate(user, TOTP_SECRET)


def totp_code(secret: str = TOTP_SECRET) -> str:
    """Compute a code the real verifier will accept, right now.

    Derived from allauth's own primitives rather than switching on its insecure
    bypass code, so the login path under test is the one that ships.
    """
    counter = next(iter(yield_hotp_counters_from_time()))
    return str(format_hotp_value(hotp_value(secret, counter)))


def sign_in(
    user: User,
    password: str,
    *,
    with_mfa: bool = False,
    totp_step: int = 0,
) -> Client:
    """Drive the real login flow, including the second factor when one is enrolled."""
    EmailAddress.objects.get_or_create(
        user=user,
        email=user.email,
        defaults={"verified": True, "primary": True},
    )
    client = Client()
    response = client.post(
        reverse("account_login"),
        {"login": user.email, "password": password},
    )
    assert response.status_code == HTTPStatus.FOUND, "password was not accepted"
    if with_mfa:
        with pinned_totp_window(step=totp_step):
            response = client.post(reverse("mfa_authenticate"), {"code": totp_code()})
        assert response.status_code == HTTPStatus.FOUND, "TOTP code was not accepted"
    return client


@dataclass
class RenderedForm:
    """One rendered `<form method="post">`: where it posts and what it sends."""

    action: str
    fields: dict[str, str] = field(default_factory=dict)
    buttons: list[str] = field(default_factory=list)


def _submitted(attributes: Mapping[str, str | None]) -> bool:
    """Whether a browser sends this input with its form when no control is touched."""
    kind = (attributes.get("type") or "text").lower()
    if not attributes.get("name") or "disabled" in attributes:
        return False
    if kind in {"checkbox", "radio"}:
        return "checked" in attributes
    return kind not in {"submit", "button", "reset", "image", "file"}


class _PostForms(HTMLParser):
    """Collect each POST form's action, named inputs and button labels."""

    def __init__(self) -> None:
        super().__init__()
        self.forms: list[RenderedForm] = []
        self._form: RenderedForm | None = None
        self._label: list[str] | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attributes = dict(attrs)
        if tag == "form" and (attributes.get("method") or "").lower() == "post":
            self._form = RenderedForm(attributes.get("action") or "")
            self.forms.append(self._form)
        elif self._form is not None and tag == "input" and _submitted(attributes):
            self._form.fields[str(attributes["name"])] = attributes.get("value") or ""
        elif self._form is not None and tag == "button":
            self._label = []

    def handle_data(self, data: str) -> None:
        if self._label is not None:
            self._label.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag == "button" and self._form is not None and self._label is not None:
            self._form.buttons.append(" ".join("".join(self._label).split()))
            self._label = None
        elif tag == "form":
            self._form = None


def rendered_post_form(
    html: str,
    button: str,
    *,
    fields: Mapping[str, str] | None = None,
    action: str | None = None,
) -> RenderedForm:
    """Return the one POST form holding `button`, narrowed by its values or action.

    Its `fields` are exactly what a browser submits for it: the inputs it rendered, a
    `csrfmiddlewaretoken` included only if the template actually wrote one.
    """
    parser = _PostForms()
    parser.feed(html)
    parser.close()
    wanted = dict(fields or {})
    found = [
        form
        for form in parser.forms
        if button in form.buttons
        and all(form.fields.get(name) == value for name, value in wanted.items())
        and (action is None or form.action == action)
    ]
    assert len(found) == 1, (
        f"expected one POST form with a {button!r} button ({wanted}, {action}), "
        f"found {len(found)} among {[form.buttons for form in parser.forms]}"
    )
    return found[0]


def submit_rendered_form(
    session: Client,
    page: str,
    button: str,
    *,
    fields: Mapping[str, str] | None = None,
    action: str | None = None,
) -> tuple[RenderedForm, "_MonkeyPatchedWSGIResponse"]:
    """Read `page`, then post the form holding `button` exactly as it rendered.

    This is a click, not a crafted POST: with `enforce_csrf_checks=True` on the
    session, a form that rendered no token is refused here as a browser's would be.
    """
    shown = session.get(page)
    assert shown.status_code == HTTPStatus.OK, f"{page} answered {shown.status_code}"
    form = rendered_post_form(
        shown.content.decode(), button, fields=fields, action=action
    )
    return form, session.post(form.action or page, form.fields)
