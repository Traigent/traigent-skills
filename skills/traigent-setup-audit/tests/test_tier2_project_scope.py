"""The run readers address one project, and that project is always explicit.

Four checks read under a project's address: evaluator-quality, example-insights,
decision-brief and list-runs. Each must put the project the user named in the
URL, refuse to send anything when no project was named or the id is malformed,
and never fall back to an account-wide address.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from conftest import run_tier2
from tier2_fake_backend import FakeBackend, PROJECT_ID, RUN_ID

OTHER_PROJECT = "project_other_0123456789abcdef"
PROJECT_CHECKS = ("evaluator-quality", "example-insights", "decision-brief")


@pytest.mark.parametrize("check", PROJECT_CHECKS)
def test_the_named_project_is_in_the_url(
    check: str, healthy_tier1: Path, sentinel_key: str
) -> None:
    with FakeBackend(project_id=OTHER_PROJECT) as backend:
        completed = run_tier2(
            "--from-audit", str(healthy_tier1),
            "--backend-url", backend.url,
            "--run-id", RUN_ID, "--project-id", OTHER_PROJECT,
            "--approve", check,
        )
    assert completed.returncode == 0, completed.stderr
    assert [row["status"] for row in backend.log] == [200]
    assert backend.log[0]["route"].startswith(
        f"/api/v1beta/projects/{OTHER_PROJECT}/analytics/runs/{RUN_ID}/"
    )


@pytest.mark.parametrize("check", (*PROJECT_CHECKS, "list-runs"))
def test_no_project_means_no_request(
    check: str, healthy_tier1: Path, sentinel_key: str
) -> None:
    with FakeBackend() as backend:
        completed = run_tier2(
            "--from-audit", str(healthy_tier1),
            "--backend-url", backend.url,
            "--run-id", RUN_ID, "--list-runs",
            "--approve", check,
        )
    assert completed.returncode == 2
    assert "--project-id" in completed.stderr
    assert backend.log == []


@pytest.mark.parametrize("check", PROJECT_CHECKS)
def test_another_project_does_not_answer_for_this_one(
    check: str, healthy_tier1: Path, sentinel_key: str
) -> None:
    """The fake serves only its own project: a swapped project is a 404, reported."""
    with FakeBackend() as backend:
        completed = run_tier2(
            "--from-audit", str(healthy_tier1),
            "--backend-url", backend.url,
            "--run-id", RUN_ID, "--project-id", OTHER_PROJECT,
            "--approve", check,
        )
    assert completed.returncode == 0, completed.stderr
    assert [row["status"] for row in backend.log] == [404]


@pytest.mark.parametrize("bad", ["../x", "a/b", "", "p" * 65, "a b"])
def test_a_malformed_project_id_is_refused_before_any_request(
    bad: str, healthy_tier1: Path, sentinel_key: str
) -> None:
    with FakeBackend() as backend:
        completed = run_tier2(
            "--from-audit", str(healthy_tier1),
            "--backend-url", backend.url,
            "--run-id", RUN_ID, "--project-id", bad,
            "--approve", "decision-brief",
        )
    assert completed.returncode == 2
    assert backend.log == []


def test_no_check_still_reaches_a_retired_account_wide_address(
    healthy_tier1: Path, sentinel_key: str
) -> None:
    with FakeBackend() as backend:
        completed = run_tier2(
            "--from-audit", str(healthy_tier1),
            "--backend-url", backend.url,
            "--run-id", RUN_ID, "--project-id", PROJECT_ID, "--list-runs",
            "--approve", "evaluator-quality",
            "--approve", "example-insights",
            "--approve", "decision-brief",
            "--approve", "list-runs",
        )
    assert completed.returncode == 0, completed.stderr
    routes = [row["route"] for row in backend.log]
    assert routes
    assert all(f"/projects/{PROJECT_ID}/" in route for route in routes)
    assert not any(
        route.startswith(("/api/v1/analytics/runs", "/api/v1/experiments",
                          "/api/v1/experiment-runs"))
        for route in routes
    )
