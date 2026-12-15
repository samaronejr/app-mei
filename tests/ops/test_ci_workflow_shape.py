"""The default suite runs as four parallel CI jobs that select every test once.

AXRM-003 split the single `test` job (65m51s of its 75-minute ceiling) by directory:
`test` runs tests/cycles, tests/delivery and tests/integrations; `test-rest` ignores
exactly those directories. AXRM-022 22-06 then moved the isolation suite and the CNPJ
pack into `test-isolation` (`test` took 92 minutes on #170, run 46950597537), and
`test-rest` ignores those too. AXRM-024 moves integrations and its separate timing
budget to `test-integrations`. All four jobs share guards and gate deployment.
"""

import shlex
from pathlib import Path
from typing import Any, Final

import pytest
import yaml

PROJECT_ROOT: Final = Path(__file__).resolve().parents[2]
CI_WORKFLOW: Final = PROJECT_ROOT / ".github" / "workflows" / "ci.yml"

GROUP_JOB: Final = "test"
REST_JOB: Final = "test-rest"
ISOLATION_JOB: Final = "test-isolation"
# Branch protection on main requires this exact check context.
GROUP_JOB_NAME: Final = "Lint, types, migrations, tests, isolation"
GROUP_PATHS: Final = ("tests/cycles", "tests/delivery")
INTEGRATIONS_JOB: Final = "test-integrations"
INTEGRATIONS_PATH: Final = "tests/integrations"
COVERAGE_JOBS: Final = (GROUP_JOB, REST_JOB, INTEGRATIONS_JOB)
ISOLATION_STEP: Final = "Isolation suite"
CNPJ_STEP: Final = "CNPJ alfanumerico regression pack"
ISOLATION_PATHS: Final = (
    "tests/isolation",
    "tests/regression/test_cnpj_alfanumerico.py",
)
GUARD_STEPS: Final = (
    "Checkout",
    "Assert checked-out source identity",
    "Install uv",
    "Install dependencies",
    "Bootstrap database roles",
    "Assert effective role cannot bypass RLS",
)
SUITE_STEP: Final = "Tests with coverage"
# Owner decision 2026-12-01: 75 -> 100 after both jobs took 70-72 minutes on #160.
CEILING_MINUTES: Final = 100
TIMING_STEP: Final = "Timing budgets without coverage"
# Wall-clock budgets measure the code only without coverage tracing and xdist load.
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


def isolation_paths(job: dict[str, Any]) -> list[str]:
    """The paths the isolation job's two pytest steps select, in step order."""
    paths: list[str] = []
    for name in (ISOLATION_STEP, CNPJ_STEP):
        tokens = shlex.split(step(job, name)["run"])
        assert tokens[:3] == ["uv", "run", "pytest"], tokens
        paths += [a.rstrip("/") for a in tokens[3:] if a.startswith("tests/")]
    return paths


def selection_problems(workflow: dict[Any, Any]) -> list[str]:
    """Return why the suite steps would not select the whole suite exactly once."""
    group = suite_arguments(workflow["jobs"][GROUP_JOB])
    integrations = suite_arguments(workflow["jobs"][INTEGRATIONS_JOB])
    rest = suite_arguments(workflow["jobs"][REST_JOB])
    # Paths are the positionals before the first option; option values follow it.
    first_option = next(i for i, a in enumerate(group) if a.startswith("-"))
    group_paths, group_flags = group[:first_option], group[first_option:]
    ignored = [a.removeprefix("--ignore=") for a in rest if a.startswith("--ignore=")]
    rest_flags = [a for a in rest if not a.startswith("--ignore=")]
    problems = []
    if tuple(group_paths) != GROUP_PATHS:
        problems.append(f"{GROUP_JOB} selects {group_paths}, not {list(GROUP_PATHS)}")
    isolated = isolation_paths(workflow["jobs"][ISOLATION_JOB])
    if isolated != list(ISOLATION_PATHS):
        problems.append(
            f"{ISOLATION_JOB} selects {isolated}, not {list(ISOLATION_PATHS)}"
        )
    excluded = [*group_paths, INTEGRATIONS_PATH, *isolated]
    if sorted(ignored) != sorted(excluded):
        problems.append(f"{REST_JOB} ignores {ignored}, not {excluded}")
    if rest and not rest[0].startswith("-"):
        problems.append(f"{REST_JOB} names paths, so it would narrow testpaths")
    if group_flags != rest_flags:
        problems.append(f"flags differ: {group_flags} vs {rest_flags}")
    if group_flags[:4] != ["-n", "auto", "--dist", "loadfile"]:
        problems.append("the group no longer runs as -n auto --dist loadfile")
    expected = [INTEGRATIONS_PATH, "-n", "4", *group_flags[2:]]
    if integrations != expected:
        problems.append(f"{INTEGRATIONS_JOB} selects {integrations}, not {expected}")
    return problems


def test_pull_requests_to_stacked_branches_run_ci() -> None:
    workflow = load_workflow()
    # PyYAML reads the bare `on:` key as the boolean True.
    branches = workflow[True]["pull_request"]["branches"]

    assert branches == ["main", "axr1/**", "axrm/**"]


def test_the_suite_steps_select_the_whole_suite_exactly_once() -> None:
    assert selection_problems(load_workflow()) == []
    for path in (*GROUP_PATHS, INTEGRATIONS_PATH):
        assert (PROJECT_ROOT / path / "__init__.py").is_file(), path
    for path in ISOLATION_PATHS:
        assert (PROJECT_ROOT / path).exists(), path


@pytest.mark.parametrize(
    ("job", "old", "new"),
    [
        (REST_JOB, "--ignore=tests/integrations ", ""),
        (GROUP_JOB, "tests/delivery ", ""),
        (GROUP_JOB, "tests/delivery", "tests/delivery tests/integrations"),
        (INTEGRATIONS_JOB, "tests/integrations ", "tests/cycles "),
        (INTEGRATIONS_JOB, "-n 4", "-n auto"),
        (INTEGRATIONS_JOB, "--cov=apps", ""),
        (INTEGRATIONS_JOB, "--dist loadfile", "--dist load"),
        (REST_JOB, "--dist loadfile", "--dist load"),
        (REST_JOB, "--ignore=tests/isolation", ""),
        (REST_JOB, "--ignore=tests/regression/test_cnpj_alfanumerico.py", ""),
    ],
    ids=[
        "rest-runs-a-group-directory",
        "group-drops-a-directory",
        "group-reruns-integrations",
        "integrations-selects-wrong-directory",
        "integration-worker-drift",
        "integration-coverage-drift",
        "integration-dist-drift",
        "dist-mode-drift",
        "rest-reruns-isolation",
        "rest-reruns-cnpj",
    ],
)
def test_the_selection_guard_fires_on_drift(job: str, old: str, new: str) -> None:
    workflow = load_workflow()
    suite = step(workflow["jobs"][job], SUITE_STEP)
    assert old in suite["run"]
    suite["run"] = suite["run"].replace(old, new)

    assert selection_problems(workflow) != []


@pytest.mark.parametrize("job", [REST_JOB, ISOLATION_JOB, INTEGRATIONS_JOB])
def test_every_test_job_shares_services_env_and_guard_steps(job: str) -> None:
    jobs = load_workflow()["jobs"]
    group, other = jobs[GROUP_JOB], jobs[job]

    assert group["name"] == GROUP_JOB_NAME
    assert other["services"] == group["services"]
    assert other["env"] == group["env"]
    assert other["runs-on"] == group["runs-on"]
    for name in GUARD_STEPS:
        assert step(other, name) == step(group, name), name


def test_isolation_and_cnpj_steps_live_only_in_the_isolation_job() -> None:
    jobs = load_workflow()["jobs"]

    isolation = step(jobs[ISOLATION_JOB], ISOLATION_STEP)["run"]
    assert isolation == "uv run pytest tests/isolation/ -v -n auto --dist loadfile"
    cnpj = step(jobs[ISOLATION_JOB], CNPJ_STEP)["run"]
    assert cnpj == "uv run pytest tests/regression/test_cnpj_alfanumerico.py -v"
    for job in COVERAGE_JOBS:
        names = [s.get("name") for s in jobs[job]["steps"]]
        assert ISOLATION_STEP not in names, job
        assert CNPJ_STEP not in names, job


def test_every_test_job_gates_the_deploy_under_the_unchanged_ceiling() -> None:
    jobs = load_workflow()["jobs"]

    assert set(jobs["deploy-pilot"]["needs"]) == {
        GROUP_JOB,
        REST_JOB,
        ISOLATION_JOB,
        INTEGRATIONS_JOB,
        "container-smoke",
        "browser",
    }
    assert jobs[INTEGRATIONS_JOB]["name"] == "Integration tests with coverage"
    for job in (*COVERAGE_JOBS, ISOLATION_JOB):
        assert jobs[job]["timeout-minutes"] == CEILING_MINUTES, job
        assert "if" not in jobs[job]
        assert not jobs[job].get("continue-on-error")
        for item in jobs[job]["steps"]:
            if item["name"] != "Upload coverage":
                assert "if" not in item
                assert not item.get("continue-on-error")


def test_timing_budgets_run_once_and_never_under_coverage() -> None:
    jobs = load_workflow()["jobs"]
    for job in COVERAGE_JOBS:
        arguments = suite_arguments(jobs[job])
        deselected = [
            arguments[index + 1]
            for index, argument in enumerate(arguments)
            if argument == "--deselect"
        ]
        assert deselected == list(TIMING_TESTS), job
    timing = shlex.split(step(jobs[INTEGRATIONS_JOB], TIMING_STEP)["run"])

    assert timing[:3] == ["uv", "run", "pytest"]
    assert [a for a in timing[3:] if not a.startswith("-")] == list(TIMING_TESTS)
    assert not [a for a in timing if a.startswith(("--cov", "-n", "--numprocesses"))]
    for job in (GROUP_JOB, REST_JOB, ISOLATION_JOB):
        assert TIMING_STEP not in [s.get("name") for s in jobs[job]["steps"]]


def test_each_job_uploads_its_own_coverage_artifact() -> None:
    jobs = load_workflow()["jobs"]
    for job in COVERAGE_JOBS:
        upload = step(jobs[job], "Upload coverage")
        assert upload["with"]["name"] == f"coverage-{job}-" + "${{ github.run_id }}"
        assert upload["with"]["path"] == "coverage.xml"
        assert upload["with"]["if-no-files-found"] == "error"
