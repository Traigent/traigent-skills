"""The run readers address one project, and that project is always explicit.

Five checks read under a project's address: evaluator-quality, example-insights,
example-scoring, decision-brief and list-runs. Each must put the project the user named in the
URL, refuse to send anything when no project was named or the id is malformed,
and never fall back to an account-wide address.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
from conftest import run_tier2
from tier2_fake_backend import FakeBackend, PROJECT_ID, RUN_ID, RUN_REF

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

from tier2_checks import run_example_scoring  # noqa: E402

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
            "--run-ref", RUN_REF,
            "--approve", check,
        )
    assert completed.returncode == 0, completed.stderr
    assert [row["status"] for row in backend.log] == [200]
    expected = {
        "evaluator-quality": f"/api/v1/projects/{OTHER_PROJECT}/analytics/runs/{RUN_ID}/evaluator-quality",
        "example-insights": f"/api/v1/projects/{OTHER_PROJECT}/analytics/runs/{RUN_ID}/example-insights",
        "decision-brief": f"/api/v1/projects/{OTHER_PROJECT}/experiment-runs/{RUN_REF}/decision-payload",
    }[check]
    assert backend.log[0]["path"] == expected


def test_both_example_scoring_requests_go_to_the_named_project(
    healthy_tier1: Path, sentinel_key: str
) -> None:
    with FakeBackend(project_id=OTHER_PROJECT, computed=True) as backend:
        completed = run_tier2(
            "--from-audit", str(healthy_tier1),
            "--backend-url", backend.url,
            "--run-id", RUN_ID, "--project-id", OTHER_PROJECT,
            "--approve", "example-scoring",
        )
    assert completed.returncode == 0, completed.stderr
    base = f"/api/v1/projects/{OTHER_PROJECT}/example-scoring/{RUN_ID}"
    assert [(row["path"], row["status"]) for row in backend.log] == [
        (f"{base}/summary", 200),
        (f"{base}/dataset-quality", 200),
    ]


def test_example_scoring_quotes_both_ids_into_the_path() -> None:
    """The CLI refuses such ids earlier; the path builder must not rely on that."""
    paths: list[str] = []

    class Recorder:
        api_key = "not-a-key"

        def request(self, method: str, path: str):
            paths.append(path)
            entry = {"method": method, "path": path, "status": 200,
                     "response_bytes": 0, "elapsed_ms": 0}
            return {"success": True, "data": {"computed": True}}, entry

    run_example_scoring(Recorder(), "p/../q", "r/s", [])
    base = "/api/v1/projects/p%2F..%2Fq/example-scoring/r%2Fs"
    assert paths == [f"{base}/summary", f"{base}/dataset-quality"]


@pytest.mark.parametrize("check", (*PROJECT_CHECKS, "example-scoring", "list-runs"))
def test_no_project_means_no_request(
    check: str, healthy_tier1: Path, sentinel_key: str
) -> None:
    with FakeBackend() as backend:
        completed = run_tier2(
            "--from-audit", str(healthy_tier1),
            "--backend-url", backend.url,
            "--run-id", RUN_ID, "--list-runs",
            "--run-ref", RUN_REF,
            "--approve", check,
        )
    assert completed.returncode == 2
    assert "--project-id" in completed.stderr
    assert backend.log == []


@pytest.mark.parametrize("check", (*PROJECT_CHECKS, "example-scoring"))
def test_another_project_does_not_answer_for_this_one(
    check: str, healthy_tier1: Path, sentinel_key: str
) -> None:
    """The fake serves only its own project: a swapped project is a 404, reported."""
    with FakeBackend() as backend:
        completed = run_tier2(
            "--from-audit", str(healthy_tier1),
            "--backend-url", backend.url,
            "--run-id", RUN_ID, "--project-id", OTHER_PROJECT,
            "--run-ref", RUN_REF,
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
            "--run-ref", RUN_REF,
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
            "--run-ref", RUN_REF,
            "--approve", "example-scoring",
            "--approve", "decision-brief",
            "--approve", "list-runs",
        )
    assert completed.returncode == 0, completed.stderr
    routes = [row["route"] for row in backend.log]
    assert routes
    assert all(f"/projects/{PROJECT_ID}/" in route for route in routes)
    assert not any(
        route.startswith(("/api/v1/analytics/", "/api/v1/experiments",
                          "/api/v1/experiment-runs"))
        for route in routes
    )
