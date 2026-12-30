"""The default suite runs as three balanced parallel CI shards with zero overlap.

`test` runs lint, types, checks, migrations, tests/integrations, the standalone
timing budget, tests/isolation/, and tests/regression/test_cnpj_alfanumerico.py;
`test-cycles` runs tests/cycles, tests/delivery, and tests/portal; `test-rest`
ignores every path selected by the other two jobs so every test runs once.
"""

import shlex
from pathlib import Path
from typing import Any, Final

import yaml

PROJECT_ROOT: Final = Path(__file__).resolve().parents[2]
CI_WORKFLOW: Final = PROJECT_ROOT / ".github" / "workflows" / "ci.yml"

GROUP_JOB: Final = "test"
MID_JOB: Final = "test-cycles"
REST_JOB: Final = "test-rest"
# Branch protection on main requires this exact check context.
GROUP_JOB_NAME: Final = "Lint, types, migrations, tests, isolation"
GROUP_PATHS: Final = ("tests/integrations",)
MID_PATHS: Final = ("tests/cycles", "tests/delivery", "tests/portal")
DEDICATED_TEST_PATHS: Final = (
    "tests/isolation",
    "tests/regression/test_cnpj_alfanumerico.py",
)
ALL_IGNORED_IN_REST: Final = (*GROUP_PATHS, *MID_PATHS, *DEDICATED_TEST_PATHS)
GUARD_STEPS: Final = (
    "Checkout",
    "Assert checked-out source identity",
    "Install dependencies",
    "Bootstrap database roles",
    "Assert effective role cannot bypass RLS",
)
SUITE_STEP: Final = "Tests with coverage"
CEILING_MINUTES: Final = 30
TIMING_TESTS: Final = (
    (
        "tests/integrations/test_privacy_scan.py::"
        "test_repetitive_known_value_scan_completes_under_one_second"
    ),
)


def load_workflow() -> dict[Any, Any]:
    workflow: dict[Any, Any] = yaml.safe_load(CI_WORKFLOW.read_text(encoding="utf-8"))
    return workflow


def step(job: dict[str, Any], name: str) -> dict[str, Any]:
    matches = [s for s in job["steps"] if s.get("name") == name]
    assert len(matches) == 1, f"{name!r} appears {len(matches)} times"
    found: dict[str, Any] = matches[0]
    return found


def suite_arguments(job: dict[str, Any]) -> list[str]:
    tokens = shlex.split(step(job, SUITE_STEP)["run"].replace("\\\n", " "))
    assert tokens[:3] == ["uv", "run", "pytest"], tokens
    return tokens[3:]


def split_paths_and_flags(arguments: list[str]) -> tuple[list[str], list[str]]:
    first_option = next(
        (i for i, a in enumerate(arguments) if a.startswith("-")), len(arguments)
    )
    return arguments[:first_option], arguments[first_option:]


def test_the_three_suite_shards_select_the_whole_suite_exactly_once() -> None:
    jobs = load_workflow()["jobs"]
    group_paths, group_flags = split_paths_and_flags(suite_arguments(jobs[GROUP_JOB]))
    mid_paths, mid_flags = split_paths_and_flags(suite_arguments(jobs[MID_JOB]))
    rest_paths, rest_raw_flags = split_paths_and_flags(suite_arguments(jobs[REST_JOB]))
    ignored = [
        a.removeprefix("--ignore=") for a in rest_raw_flags if a.startswith("--ignore=")
    ]
    rest_flags = [a for a in rest_raw_flags if not a.startswith("--ignore=")]

    assert tuple(group_paths) == GROUP_PATHS
    assert tuple(mid_paths) == MID_PATHS
    assert rest_paths == []
    assert sorted(ignored) == sorted(ALL_IGNORED_IN_REST)
    assert group_flags == mid_flags == rest_flags
    assert [rest_flags[i : i + 3] for i in range(len(rest_flags))].count(
        ["-n", "auto", "--dist"]
    ) == 1
    assert "--dist" in rest_flags
    assert rest_flags[rest_flags.index("--dist") + 1] == "loadfile"

    for path in (*GROUP_PATHS, *MID_PATHS, "tests/isolation"):
        assert (PROJECT_ROOT / path / "__init__.py").is_file(), path
    assert (PROJECT_ROOT / "tests/regression/test_cnpj_alfanumerico.py").is_file()


def test_all_shards_share_services_env_and_guard_steps() -> None:
    jobs = load_workflow()["jobs"]
    group = jobs[GROUP_JOB]
    assert group["name"] == GROUP_JOB_NAME

    for job_name in (MID_JOB, REST_JOB):
        shard = jobs[job_name]
        assert shard["services"] == group["services"]
        assert shard["env"] == group["env"]
        assert shard["runs-on"] == group["runs-on"]
        assert shard["timeout-minutes"] == CEILING_MINUTES
        for name in GUARD_STEPS:
            assert step(shard, name) == step(group, name), (job_name, name)

    assert group["timeout-minutes"] == CEILING_MINUTES
    assert set(jobs["deploy-pilot"]["needs"]) == {
        GROUP_JOB,
        MID_JOB,
        REST_JOB,
        "container-smoke",
        "browser",
    }
    assert (
        step(group, "Isolation suite")["run"]
        == "uv run pytest tests/isolation/ -v -n auto --dist loadfile"
    )
    step(group, "CNPJ alfanumerico regression pack")
    for shard_name in (GROUP_JOB, MID_JOB, REST_JOB):
        args = suite_arguments(jobs[shard_name])
        deselected = [args[i + 1] for i, a in enumerate(args) if a == "--deselect"]
        assert deselected == list(TIMING_TESTS), shard_name
