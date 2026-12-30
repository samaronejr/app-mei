"""Fail-closed targets/resources and recomputable benchmark statistics."""

import pytest

from ops.perf.configuration import (
    require_local_targets,
)


@pytest.mark.parametrize(
    ("database", "redis", "production", "allowed"),
    [
        (
            "postgres://app_runtime@127.0.0.1/axr1_t28",
            "redis://localhost/0",
            "live",
            True,
        ),
        (
            "postgres://app_runtime@remote/axr1_t28",
            "redis://localhost/0",
            "live",
            False,
        ),
        ("postgres://app_runtime@localhost/live", "redis://localhost/0", "live", False),
        (
            "postgres://app_runtime@localhost/axr1_t28",
            "redis://remote/0",
            "live",
            False,
        ),
        (
            "postgres://app_test@localhost/axr1_t28",
            "redis://localhost/0",
            "live",
            False,
        ),
        (
            "postgres://app_runtime@localhost/axr1_t28",
            "redis://localhost/0",
            "axr1_t28",
            False,
        ),
    ],
)
def test_only_isolated_loopback_runtime_targets_are_admitted(
    database: str,
    redis: str,
    production: str,
    allowed: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("DATABASE_URL", database)
    monkeypatch.setenv("REDIS_URL", redis)
    monkeypatch.setenv("POSTGRES_DB", production)
    if allowed:
        require_local_targets()
    else:
        with pytest.raises(ValueError, match="loopback"):
            require_local_targets()
