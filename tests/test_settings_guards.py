"""The settings guards must reject exactly the silent no-ops they exist to catch."""

from django.test import override_settings

from apps.core.checks import check_transaction_and_cookie_policy


def _ids() -> set[str | None]:
    return {m.id for m in check_transaction_and_cookie_policy(None)}


@override_settings(SESSION_COOKIE_DOMAIN=".example.com")
def test_parent_domain_session_cookie_is_rejected() -> None:
    # Given a session cookie scoped to the parent domain
    # When the guards run
    # Then core.E002 fires
    assert "core.E002" in _ids()


@override_settings(CSRF_COOKIE_HTTPONLY=False)
def test_javascript_readable_csrf_cookie_is_rejected() -> None:
    # Given a CSRF cookie that JavaScript can read
    # When the guards run
    # Then core.E004 fires
    assert "core.E004" in _ids()
