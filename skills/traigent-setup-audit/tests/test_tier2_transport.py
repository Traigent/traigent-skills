"""How the key travels, and where it is allowed to travel at all.

The live probe of the portal settled both of these (2026-09-13): the API key is
accepted only in `X-API-Key`, and the standard-library default User-Agent is
refused at the edge with HTTP 403 before the service ever sees the request. Both
are asserted here against a real listener's record of the headers it received.
"""

from __future__ import annotations

from pathlib import Path

from conftest import run_tier2
from tier2_fake_backend import EXPERIMENT_ID, FakeBackend, PROJECT_ID, RUN_ID, RUN_REF
from urllib.parse import urlsplit


def test_every_request_carries_the_api_key_header_and_the_sdk_user_agent(
    healthy_tier1: Path, sentinel_key: str
) -> None:
    with FakeBackend() as backend:
        completed = run_tier2(
            "--from-audit", str(healthy_tier1),
            "--backend-url", backend.url,
            "--run-id", RUN_ID, "--project-id", PROJECT_ID,
            "--approve", "evaluator-quality",
            "--approve", "example-insights",
            "--approve", "example-scoring",
            "--run-ref", RUN_REF,
            "--approve", "decision-brief",
        )
        assert completed.returncode == 0, completed.stderr
        assert len(backend.log) == 4
        for row in backend.log:
            assert row["has_api_key"], row
            assert (row["user_agent"] or "").startswith("traigent-sdk/"), row
            assert "authorization" not in row["header_names"], row


def test_a_plain_http_backend_is_refused_unless_it_is_loopback(
    healthy_tier1: Path, sentinel_key: str
) -> None:
    completed = run_tier2(
        "--from-audit", str(healthy_tier1),
        "--backend-url", "http://example.invalid",
        "--run-id", RUN_ID, "--project-id", PROJECT_ID,
        "--approve", "evaluator-quality",
    )
    assert completed.returncode == 2
    assert "refusing backend URL" in completed.stderr


def test_the_refusal_is_not_a_refusal_of_every_http_url(
    healthy_tier1: Path, sentinel_key: str
) -> None:
    """Teeth: the loopback exception is what the whole test suite runs on."""
    with FakeBackend() as backend:
        completed = run_tier2(
            "--from-audit", str(healthy_tier1),
            "--backend-url", backend.url,
            "--run-id", RUN_ID, "--project-id", PROJECT_ID,
            "--approve", "evaluator-quality",
        )
        assert completed.returncode == 0, completed.stderr
        assert len(backend.log) == 1


def test_an_https_backend_is_accepted_without_being_called(
    healthy_tier1: Path
) -> None:
    completed = run_tier2(
        "--from-audit", str(healthy_tier1),
        "--backend-url", "https://portal.traigent.ai",
    )
    assert completed.returncode == 0, completed.stderr
    # Compare the announced backend as a parsed URL, not as a substring: the
    # header names exactly one origin, and its scheme and host must match.
    announced = [
        line.split(":", 1)[1].strip()
        for line in completed.stdout.splitlines()
        if line.startswith("Backend that an approved check would call:")
    ]
    assert len(announced) == 1, completed.stdout
    parts = urlsplit(announced[0])
    assert (parts.scheme, parts.netloc, parts.path) == ("https", "portal.traigent.ai", "")


def test_every_request_url_the_script_builds_is_pinned(
    healthy_tier1: Path, sentinel_key: str
) -> None:
    """The exact path of every request, against the ORIGIN as the base URL.

    `BackendAnalyticsClient`, `ExampleInsightsClient` and `traigent plan` take the
    ORIGIN (no `/api/v1`). This script uses raw httpx and builds full
    `/api/v1/...` paths onto the origin, so the whole set is pinned here rather
    than left to convention.
    """
    with FakeBackend(computed=True) as backend:
        completed = run_tier2(
            "--from-audit", str(healthy_tier1),
            "--backend-url", backend.url,
            "--run-id", RUN_ID, "--project-id", PROJECT_ID,
            "--list-runs", "--project-id", PROJECT_ID,
            "--approve", "evaluator-quality",
            "--approve", "example-insights",
            "--approve", "example-scoring",
            "--run-ref", RUN_REF,
            "--approve", "decision-brief",
            "--approve", "list-runs",
        )
        assert completed.returncode == 0, completed.stderr
        assert [row["path"] for row in backend.log] == [
            f"/api/v1/projects/{PROJECT_ID}/analytics/runs/{RUN_ID}/evaluator-quality",
            f"/api/v1/projects/{PROJECT_ID}/analytics/runs/{RUN_ID}/example-insights",
            f"/api/v1/projects/{PROJECT_ID}/example-scoring/{RUN_ID}/summary",
            f"/api/v1/projects/{PROJECT_ID}/example-scoring/{RUN_ID}/dataset-quality",
            f"/api/v1/projects/{PROJECT_ID}/experiment-runs/{RUN_REF}/decision-payload",
            f"/api/v1beta/projects/{PROJECT_ID}/experiments?limit=10",
            f"/api/v1/projects/{PROJECT_ID}/experiment-runs?experiment_id={EXPERIMENT_ID}",
        ]
        # Never a doubled prefix, whatever the base URL was.
        assert not any("/api/v1/api/v1" in row["path"] for row in backend.log)
