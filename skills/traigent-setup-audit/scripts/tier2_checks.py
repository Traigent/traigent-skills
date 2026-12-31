#!/usr/bin/env python3
"""Tier 2 of the Traigent setup audit: the approval-gated, Traigent-backed checks.

Tier 1 (``audit_project.py``) is free, local and contacts nothing. It ends with a
list of questions code alone cannot answer. This script turns each of those into
ONE named Traigent check, and it has two modes:

offer mode (the default)
    prints one approval card per applicable check and makes **zero** network
    calls and spawns **zero** processes. The same network guard
    ``audit_project.py`` installs is installed here and then verified, so "no
    call was made" is a measurement rather than a claim.

run mode (``--approve <check-id>``, repeatable)
    runs ONLY the approved checks, each touching ONLY the endpoints its card
    named, and writes a receipt of every request made and every process spawned.

Verdicts are relayed as the service returned them: an abstain is printed as an
abstain and said not to be a pass, a ``low`` confidence stays ``low``, and no
number is computed here — every number printed is the service's own or the
caller's own cap.

The API key is read from ``TRAIGENT_API_KEY`` and travels only in the
``X-API-Key`` request header, the header the SDK itself uses. It is never
printed, never written to the receipt, never placed on a command line, and never
echoed back out of a response body.

Standard library plus ``httpx``, which the Traigent SDK already depends on. This
script never imports ``traigent``; it reads the installed distribution's version
out of the package metadata so the request carries the SDK's own User-Agent.
"""

from __future__ import annotations



import argparse
import ipaddress
import json
import math
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import quote, urlsplit

if TYPE_CHECKING:
    import httpx

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

# The guard is imported, never copied: one implementation, one set of tests.
from audit_project import (  # noqa: E402
    SCORER_MEASURED,
    _unique_members,
    install_network_guard,
    knob_step,
    knob_wiring,
    printable_text,
    probe_consequence,
    probe_metrics,
    probe_remedy,
    probe_symptom,
    validate_probe_evidence,
    verify_network_guard,
)

SCHEMA = "traigent-setup-audit-tier2/v1"
RECEIPT_SCHEMA = "traigent-setup-audit-tier2-receipt/v1"
TIER1_SCHEMA = "traigent-setup-audit/v1"

DEFAULT_BACKEND_URL = "https://portal.traigent.ai"
KEY_ENV_NAME = "TRAIGENT_API_KEY"
BACKEND_URL_ENV_NAME = "TRAIGENT_BACKEND_URL"
API_KEY_HEADER = "X-API-Key"

DEFAULT_MAX_TRIALS = 6
DEFAULT_OBJECTIVE = "accuracy"
DEFAULT_TIMEOUT_SECONDS = 30.0

# The experiments listing is a page, not the whole account. The number is
# printed with the result so a short list is never read as "that is all there is".
# It is also the CEILING on how many follow-up requests one `list-runs` approval
# may make: an approval is for a bounded number of requests, and a server that
# answers a limit=10 page with 500 experiments must not turn that into 501
# authenticated requests.
EXPERIMENTS_PAGE_LIMIT = 10

# A run id is interpolated into a URL path. `..` segments in one made the server
# see a different endpoint than the receipt recorded, because httpx normalizes
# the path AFTER this script has built it. Every id is quoted before it reaches a
# path, and the one the USER supplies is checked against this pattern first and
# refused outright: a run id that is not this shape is a mistake or an attack,
# and neither should reach the wire. UUIDs satisfy it.
RUN_ID_RE = re.compile(r"^[A-Za-z0-9_-]{8,64}$")
PROJECT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
# The public experiment run reference the run-read addresses take: the prefix and
# 32 lowercase hex characters, the same syntax the service checks.
RUN_REF_RE = re.compile(r"^experiment_run_[0-9a-f]{32}$")

# Model-id prefix -> the provider `traigent models --provider` expects. An id
# that matches nothing here is skipped with a printed line rather than guessed:
# a wrong provider produces a confident "unknown model" that is an artefact of
# this table, not a fact about the id.
PROVIDER_PREFIXES = (
    ("gpt-", "openai"),
    ("o1", "openai"),
    ("o3", "openai"),
    ("chatgpt", "openai"),
    ("claude-", "anthropic"),
    ("gemini", "gemini"),
    ("mistral", "mistral"),
    ("amazon.", "bedrock"),
    ("anthropic.", "bedrock"),
    ("meta.", "bedrock"),
)

STOP_SENTENCE = (
    "Stopping here is a valid outcome, and a complete one: Tier 1 already "
    "stands on its own. Silence is not approval — nothing below runs until you "
    "pass --approve."
)


# --------------------------------------------------------------------------
# the catalogue
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class Check:
    """One named Traigent check, its endpoints, and what approving it costs.

    ``offer`` is what the check RETRIEVES, never what it settles, and ``caveat``
    is what the same check returned on the dogfood run of 2026-09-13. The pair
    is the honesty contract: an offer with no caveat reads as a promise.
    """

    id: str
    question: str
    offer: str
    caveat: str
    runs: str
    egress: str
    key_line: str
    cost: str
    needs: str
    stop_rule: str
    endpoints: tuple[str, ...] = ()


KEY_IN_HEADER = (
    "your Traigent API key travels in the `X-API-Key` request header (the "
    "header the portal accepts for an API key); its value is never printed"
)
KEY_VIA_CLI = (
    "your Traigent API key travels in the `X-API-Key` request header, put there "
    "by the SDK from the environment — never on the command line"
)
KEY_NOT_SENT = "no Traigent API key is sent: nothing here contacts the service"


READ_COST = '$0 read.'
RUN_ID_REQUIREMENT = 'a completed portal run id (--run-id) and the project that owns it (--project-id)'
RUN_REF_REQUIREMENT = (
    'the completed run\'s public experiment run reference (--run-ref, '
    '`experiment_run_` plus 32 hex characters) or, to have it read first, its '
    'run id (--run-id); and the project that owns it (--project-id)'
)
RUN_RESULTS_PATH = (
    "/api/v1/projects/{project_id}/experiment-runs/{run_id}/results?per_page=1"
)
ONE_REQUEST_STOP_RULE = 'one request; any non-200 stops the check and is reported as a status.'

CATALOGUE: tuple[Check, ...] = (
    Check(
        id="model-ids",
        question="are the model ids I declared real ids at the provider?",
        offer=(
            "Validate each declared model id against the provider's own known "
            "model list, before a run discovers the id is wrong."
        ),
        caveat=(
            "an id can be real and still be unreachable from your account; this "
            "check reads the provider's catalogue, not your entitlements"
        ),
        runs=(
            "`traigent models --provider <provider> --check <model-id> --json`, "
            "once per declared id"
        ),
        egress=(
            "the model id, to the PROVIDER (OpenAI, Anthropic, Gemini, Mistral "
            "or Bedrock) — not to Traigent. Anthropic answers from a shipped "
            "snapshot with no call at all. The provider key is read from your "
            "environment by the SDK; this script never reads its value"
        ),
        key_line=KEY_NOT_SENT + " — the provider key is the SDK's to send",
        cost="$0. Egress goes to the provider, not to Traigent.",
        needs=("model ids declared in the configuration space, a provider key, "
               "and the `traigent` CLI on PATH"),
        stop_rule="one CLI call per declared id, then stop.",
    ),
    Check(
        id="plan",
        question="what should my first run be?",
        offer=(
            "Request an advisory run plan using your stated cap and constraints, "
            "then review it before execution."
        ),
        caveat=(
            "on our own dogfood run the plan came back at `evidence_level: low`, "
            "echoed the cap we passed, suggested models the account could not "
            "reach, named a command that had been retired from the SDK, and "
            "returned the cost objective oriented to maximize. It is advisory "
            "text to read, not a script to run"
        ),
        runs=(
            "`traigent plan --backend-url <url> --task-description <text> "
            "--dataset-size <n> --has-holdout/--no-holdout --objective "
            "<objective> --max-trials <n> --cost-limit <usd> --json`"
        ),
        egress=(
            "the task description you supply, the dataset row COUNT, whether a "
            "holdout slice exists, the objective name, the trial ceiling and "
            "your own cost cap. No row, prompt, output or score is sent"
        ),
        key_line=KEY_VIA_CLI,
        cost=(
            "$0 read. The plan's `cost_limit_usd` echoes the cap YOU passed; it "
            "is not a budget the service authored."
        ),
        needs=("an API key, the `traigent` CLI on PATH, and a --cost-limit that is "
               "a finite number above zero (the cap is yours to set)"),
        stop_rule="one CLI call, then stop.",
    ),
    Check(
        id="evaluator-quality",
        question="is my scorer reliable on real model output?",
        offer=(
            "Check whether this run has an independent correctness signal and an "
            "evaluator-quality verdict."
        ),
        caveat=(
            "on our own dogfood run it returned `status: abstain`, "
            "`anchor.anchor_type: none` and `evaluators: []` — no evaluator was "
            "assessed. A completed run is necessary for this read and is not "
            "sufficient for an answer"
        ),
        runs="`GET /api/v1/projects/{project_id}/analytics/runs/{run_id}/evaluator-quality`",
        egress=(
            "the project id and the portal run id. Nothing from your code, dataset or scorer leaves "
            "this machine — the run is already on the service"
        ),
        key_line=KEY_IN_HEADER,
        cost=READ_COST,
        needs=RUN_ID_REQUIREMENT,
        stop_rule=ONE_REQUEST_STOP_RULE,
        endpoints=("GET /api/v1/projects/{project_id}/analytics/runs/{run_id}/evaluator-quality",),
    ),
    Check(
        id="example-insights",
        question="which of my rows are mislabelled, redundant or too hard?",
        offer=(
            "Retrieve any available examples flagged for review, without treating "
            "a flag as proof of mislabelling."
        ),
        caveat=(
            "on our own dogfood run it returned zero examples alongside "
            "`dataset_quality: low`, which is no row-level diagnosis at all"
        ),
        runs="`GET /api/v1/projects/{project_id}/analytics/runs/{run_id}/example-insights`",
        egress=(
            "the project id and the portal run id. The service returns its own projection of the run "
            "it already holds; nothing is uploaded"
        ),
        key_line=KEY_IN_HEADER,
        cost=READ_COST,
        needs=RUN_ID_REQUIREMENT,
        stop_rule=ONE_REQUEST_STOP_RULE,
        endpoints=("GET /api/v1/projects/{project_id}/analytics/runs/{run_id}/example-insights",),
    ),
    Check(
        id="example-scoring",
        question="has per-example scoring already been computed for this run?",
        offer=(
            "Check whether example-scoring results already exist and retrieve the "
            "available metadata."
        ),
        caveat=(
            "READ ONLY. On our own dogfood run the summary returned "
            "`computed: false` and the compute request that would have produced a "
            "result returned HTTP 500, so this skill does not trigger scoring at "
            "all — `computed: false` means not computed, never permission to start "
            "a job"
        ),
        runs=(
            "`GET /api/v1/projects/{project_id}/example-scoring/{run_id}/summary`, and then "
            "`GET /api/v1/projects/{project_id}/example-scoring/{run_id}/dataset-quality` only "
            "if the summary says `computed: true`"
        ),
        egress=(
            "the project id and the portal run id. Nothing is uploaded and no job is started"
        ),
        key_line=KEY_IN_HEADER,
        cost="$0 read. No compute is requested, so nothing can be charged for one.",
        needs=RUN_ID_REQUIREMENT,
        stop_rule=(
            "one request; a second one only when the first says results exist. "
            "`computed: false` ends the check."
        ),
        endpoints=(
            "GET /api/v1/projects/{project_id}/example-scoring/{run_id}/summary",
            "GET /api/v1/projects/{project_id}/example-scoring/{run_id}/dataset-quality",
        ),
    ),
    Check(
        id="decision-brief",
        question="what should I do next, given my own numbers?",
        offer=(
            "Retrieve the service's suggested next action together with its "
            "confidence and supporting evidence."
        ),
        caveat=(
            "on our own dogfood run it suggested running more trials at `low` "
            "confidence because the sample was small — honest, and thin. The "
            "confidence is relayed at the level returned and never upgraded"
        ),
        runs="`GET /api/v1/projects/{project_id}/experiment-runs/{experiment_run_ref}/decision-payload`",
        egress=(
            "the project id and the run's public experiment run reference. The service decides; this script only relays"
        ),
        key_line=KEY_IN_HEADER,
        cost=READ_COST,
        needs=RUN_REF_REQUIREMENT,
        stop_rule=ONE_REQUEST_STOP_RULE,
        endpoints=("GET /api/v1/projects/{project_id}/experiment-runs/{experiment_run_ref}/decision-payload",),
    ),
    Check(
        id="list-runs",
        question="which completed PORTAL runs does my account already have?",
        offer=(
            "List completed portal runs with enough project, experiment and time "
            "context to choose the intended one yourself."
        ),
        caveat=(
            "nothing is auto-selected: you pass the run id you chose. A local "
            "session id (`tv0_…`) and an `optimization_id` are NOT portal run ids "
            "and return 404 on every analytics endpoint. The listing asks for at "
            "most 10 experiments, so more may exist than are shown"
        ),
        runs=(
            "`GET /api/v1beta/projects/{project_id}/experiments` then "
            "`GET /api/v1/projects/{project_id}/experiment-runs?experiment_id={experiment_id}`"
        ),
        egress=(
            "nothing of yours is uploaded, but the reply names your experiments "
            "and runs — which is why this helper has a card of its own"
        ),
        key_line=KEY_IN_HEADER,
        cost=READ_COST,
        needs="an API key and the project to list (--project-id)",
        stop_rule="one experiments page, then one runs request per experiment listed.",
        endpoints=(
            "GET /api/v1beta/projects/{project_id}/experiments",
            "GET /api/v1/projects/{project_id}/experiment-runs?experiment_id={experiment_id}",
        ),
    ),
    Check(
        id="bounded-run",
        question="does tuning move the score at all, and which knob moves it?",
        offer=(
            "Hand over for one separately approved optimization within your cap "
            "and stop rule, reporting a flat or negative result honestly."
        ),
        caveat=(
            "never approve a run merely to make an analysis service answer. On "
            "our own dogfood run the eight-trial search did find the best "
            "configuration, and it established neither held-out performance nor "
            "any Traigent-specific lift"
        ),
        runs=(
            "nothing here. This skill does not start runs. The card hands over "
            "to `traigent-optimize-run` (mock dry-run first), and you come back "
            "with --run-id"
        ),
        egress=(
            "your prompts, your rows and your model calls would leave the "
            "machine — which is exactly why this skill does not start the run "
            "for you"
        ),
        key_line=KEY_NOT_SENT,
        cost=(
            "real provider spend. Approval, a cap and a plan come first, and a "
            "flat or negative result is a real outcome: no lift is promised."
        ),
        needs="at least one knob the decorated body actually reads, a dataset and a scorer",
        stop_rule="not executed here; `traigent-optimize-run` owns its own stop rule.",
    ),
    Check(
        id="stop-here",
        question="is the honest next move to stop and fix what Tier 1 found?",
        offer=(
            "Stop. Do the local next step Tier 1 already named, and come back "
            "only when there is a completed run worth reading."
        ),
        caveat=(
            "this is a real option, not a polite one. The free tier already "
            "produced findings you can act on today, and none of the readers "
            "above can answer without a run you would have to buy first"
        ),
        runs="nothing at all. No request, no process, no spend.",
        egress="nothing",
        key_line=KEY_NOT_SENT,
        cost="$0.",
        needs="nothing",
        stop_rule="there is nothing to stop.",
    ),
)

CATALOGUE_BY_ID = {check.id: check for check in CATALOGUE}


def as_offered(check: Check, run_id: str | None, run_ref: str | None) -> Check:
    """The card this invocation would run: every request it sends, named.

    With a run id and no run reference the decision brief takes two requests,
    so the card the user approves names both.
    """
    if check.id != "decision-brief" or run_ref or not run_id:
        return check
    brief = check.endpoints[0]
    return replace(
        check,
        runs=f"two requests: `GET {RUN_RESULTS_PATH}`, then `{brief}`",
        egress=(
            "the project id and the portal run id (first request), then the "
            "project id and the run reference that request returns. The service "
            "decides; this script only relays"
        ),
        stop_rule=(
            "two requests at most; the second is not sent if the first fails or "
            "the run has no reference."
        ),
        endpoints=(f"GET {RUN_RESULTS_PATH}", brief),
    )

# The checks that spawn the `traigent` CLI rather than call the backend.
CLI_CHECKS = ("model-ids", "plan")

RUN_DEPENDENT = ("evaluator-quality", "example-insights", "example-scoring")
# Read by the run's public reference, not its internal id.
REF_DEPENDENT = ("decision-brief",)
# These read under one project's address, so they also need --project-id.
PROJECT_DEPENDENT = ("evaluator-quality", "example-insights", "example-scoring",
                     "decision-brief", "list-runs")
NOT_EXECUTED_HERE = ("bounded-run", "stop-here")


# --------------------------------------------------------------------------
# reading the Tier 1 report
# --------------------------------------------------------------------------


@dataclass
class Tier1:
    """The handful of Tier 1 numbers a card is allowed to quote."""

    path: Path
    root: str
    branch: str
    next_step_line: str
    entry_points: list[dict]
    knob_count: int
    read_knob_count: int
    # Tier 1's own reading of the stored knobs (`knob_wiring`), or the verdict
    # "unreadable" when the stored entry points could not be read.
    knob_wiring: dict
    # The stored area statuses; "" when the report carries none.
    agent_status: str
    dataset_status: str
    # The first stored dataset fact behind a Dataset status, or "".
    dataset_detail: str
    # How many stored Python files went uninventoried, as a clause, or "".
    python_gap: str
    datasets: list[dict]
    scorers: list[dict]
    # "repeatable", "unreliable", "not-run" or "none": the probe's OUTCOME,
    # read with the same rule Tier 1 used, never just whether it ran.
    probe_verdict: str
    probe_symptom: str
    probe_remedy: str
    probe_consequence: str
    model_ids: list[str]
    dataset_candidates: int
    python_files: int
    key_names_set: list[str]

    @property
    def stale_subjects(self) -> list[tuple[str, str]]:
        """Each part of the report's own evidence that does not read clear, as
        (subject, detail). A missing or malformed area counts as not clear."""
        subjects: list[tuple[str, str]] = []
        if self.agent_status != "ok" or self.knob_wiring.get("verdict") != "read":
            subjects.append((
                "Agent area",
                self.knob_wiring.get("summary") or self.python_gap or (
                    f"its card reads `{self.agent_status}`" if self.agent_status
                    else "it is missing from the report"
                ),
            ))
        if self.probe_verdict != "repeatable":
            # A not-run symptom is already a whole clause naming its subject.
            symptom = self.probe_symptom if self.probe_verdict == "not-run" else (
                f"the scorer {self.probe_symptom}"
            )
            subjects.append(("scorer probe", symptom if self.probe_symptom else ""))
        if self.dataset_status != "ok":
            subjects.append((
                "Dataset area",
                self.dataset_detail or (
                    f"its card reads `{self.dataset_status}`" if self.dataset_status
                    else "it is missing from the report"
                ),
            ))
        return subjects

    @property
    def stale_all_clear(self) -> bool:
        """The report records the all-clear its own area or probe evidence does
        not support."""
        return self.branch == "g" and bool(self.stale_subjects)

    @property
    def largest_dataset(self) -> dict | None:
        return max(self.datasets, key=lambda item: item.get("rows") or 0, default=None)

    @property
    def smallest_dataset(self) -> dict | None:
        return min(self.datasets, key=lambda item: item.get("rows") or 0, default=None)

    @property
    def has_holdout(self) -> bool:
        return any((item.get("holdout_rows") or 0) > 0 for item in self.datasets)

    @property
    def dataset_size(self) -> int:
        largest = self.largest_dataset
        return int(largest.get("rows") or 0) if largest else 0


def _read_tier1_report(path: Path) -> dict:
    try:
        report = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_unique_members)
    except (OSError, ValueError) as exc:
        raise ValueError(
            f"--from-audit {path} could not be read as JSON ({type(exc).__name__}). "
            "Produce it with: audit_project.py --root <project> --json <path>"
        ) from exc
    if not isinstance(report, dict) or report.get("schema") != TIER1_SCHEMA:
        raise ValueError(
            f"--from-audit {path} is not a {TIER1_SCHEMA} report. Produce one with: "
            "audit_project.py --root <project> --json <path>"
        )
    return report


def _stored(mapping: dict[str, Any], key: str, default: Any) -> Any:
    """``mapping[key]``, or ``default`` when it is absent or falsy."""
    return mapping.get(key) or default


def _dict_items(value: object) -> list[dict]:
    return [item for item in (value or []) if isinstance(item, dict)]


def _stored_probe_metrics(probe: dict) -> dict:
    """The parent's reading of a stored probe, validated first."""
    if not probe:
        return {"verdict": "none"}
    # Report metadata was added by the parent, never by the child.
    metadata = {"requested_repeats", "payload_source", "stderr_bytes",
                "framed_result_lines", "dropped_keys", "partial_probed"}
    payload = {key: value for key, value in probe.items() if key not in metadata}
    if "requested_repeats" in probe and probe["requested_repeats"] is None:
        raise ValueError("requested repeats must be a positive integer")
    # Only an explicit false skips the partial case; anything else
    # (absent, as in older reports) still requires one.
    partial_probed = probe.get("partial_probed") is not False
    clean, dropped = validate_probe_evidence(
        payload, probe.get("requested_repeats"), partial_probed=partial_probed
    )
    clean["dropped_keys"] = dropped or probe.get("dropped_keys", 0)
    clean["partial_probed"] = partial_probed
    return probe_metrics(clean)


def _probe_outcome(metrics: dict) -> tuple[str, str, str, str]:
    """``(verdict, symptom, remedy, consequence)`` for one probe reading."""
    if metrics["verdict"] == "none":
        return "none", "", "", ""
    if metrics["verdict"] != "ran":
        return "not-run", metrics.get("sentence", ""), "", ""
    if metrics["ready"]:
        return "repeatable", "", "", ""
    return (
        "unreliable",
        probe_symptom(metrics),
        probe_remedy(metrics),
        probe_consequence(metrics),
    )


def _stored_probe_outcome(probe: dict) -> tuple[str, str, str, str]:
    """The stored probe is the one input to this reading the parent never
    validated: a malformed one reads as not run, so a stored all-clear over
    it is answered with a re-run rather than a traceback."""
    try:
        return _probe_outcome(_stored_probe_metrics(probe))
    except (TypeError, AttributeError, ValueError, OverflowError, KeyError):
        return "not-run", "its stored probe result could not be read", "", ""


def _stored_knob_wiring(entry_points: list[dict], knob_count: int) -> dict:
    """The same reading Tier 1 used, applied to the stored entry points, so an
    edited `areas` block cannot make this script contradict the knobs."""
    try:
        return knob_wiring(entry_points)
    except (TypeError, AttributeError, KeyError, ValueError):
        return {"verdict": "unreadable",
                "summary": "its stored entry points could not be read",
                "knob_count": knob_count, "read_count": 0, "entry": None,
                "knobs": []}


def _stored_area_statuses(areas: object) -> dict[str, str]:
    statuses = {}
    for name in ("agent", "dataset"):
        area = areas.get(name) if isinstance(areas, dict) else None
        statuses[name] = str(area.get("status") or "") if isinstance(area, dict) else ""
    return statuses


def _stored_dataset_detail(datasets: list[dict], files: dict) -> str:
    """The first stored dataset finding, else the first file not analysed."""
    return next(
        (f"{item.get('file')}: {finding}" for item in datasets
         for finding in (item.get("findings") or []) if isinstance(finding, str)),
        "",
    ) or next(
        (item for item in (files.get("dataset_files_not_analysed") or [])
         if isinstance(item, str)),
        "",
    )


def _stored_python_gap(files: dict) -> str:
    python_total = int(files.get("python_total") or 0)
    python_parsed = int(files.get("python_parsed") or 0)
    return (
        f"{python_total - python_parsed} Python file(s) were not inventoried"
        if python_total > python_parsed else ""
    )


def load_tier1(path: Path) -> Tier1:
    report = _read_tier1_report(path)
    entry_points = _dict_items(report.get("entry_points"))
    knobs = [knob for entry in entry_points for knob in _stored(entry, "knobs", [])]
    probe = _stored(report, "scorer_probe", {})
    files = _stored(report, "files", {})
    setup = _stored(report, "setup", {})
    keys = _stored(setup, "keys", {})
    next_step = _stored(report, "next_step", {})
    verdict, symptom, remedy, consequence = _stored_probe_outcome(probe)
    wiring = _stored_knob_wiring(entry_points, len(knobs))
    statuses = _stored_area_statuses(report.get("areas"))
    datasets = _dict_items(report.get("datasets"))
    dataset_detail = _stored_dataset_detail(datasets, files)
    python_gap = _stored_python_gap(files)

    return Tier1(
        path=path,
        root=str(_stored(report, "root", "")),
        branch=str(_stored(next_step, "branch", "")),
        next_step_line=str(_stored(next_step, "line", "")),
        entry_points=entry_points,
        knob_count=len(knobs),
        read_knob_count=sum(1 for knob in knobs if knob.get("status") == "read"),
        knob_wiring=wiring,
        agent_status=statuses["agent"],
        dataset_status=statuses["dataset"],
        dataset_detail=dataset_detail,
        python_gap=python_gap,
        datasets=datasets,
        scorers=_dict_items(report.get("scorers")),
        probe_verdict=verdict,
        probe_symptom=symptom,
        probe_remedy=remedy,
        probe_consequence=consequence,
        model_ids=[str(item) for item in _stored(setup, "model_ids_declared", [])],
        dataset_candidates=int(_stored(files, "dataset_candidates", 0)),
        python_files=int(_stored(files, "python_parsed", 0)),
        key_names_set=[str(name) for name in _stored(keys, "names_set_in_environment", [])],
    )


def _model_ids_motivation(tier1: Tier1) -> str:
    return (
        f"Tier 1 collected {len(tier1.model_ids)} model id(s) "
        f"({', '.join(tier1.model_ids)}) and validated none of them: checking "
        "an id against a provider is a network call, which Tier 1 does not make."
    )


def _plan_motivation(tier1: Tier1) -> str:
    dataset = tier1.largest_dataset
    if dataset is None:
        where = (
            f"no evaluation dataset was found among "
            f"{tier1.dataset_candidates} JSONL/JSON/CSV file(s)"
        )
    else:
        where = (
            f"`{dataset.get('file')}` has {dataset.get('rows')} row(s) and a "
            f"{dataset.get('holdout_rows')}-row holdout slice"
        )
    if tier1.knob_wiring.get("verdict") in {"read", "none"}:
        knobs = (
            f"{len(tier1.entry_points)} entry point(s) declare "
            f"{tier1.knob_count} knob(s), {tier1.read_knob_count} of which "
            "the body reads"
        )
    else:
        knobs = tier1.knob_wiring.get("summary", "")
    return (
        f"{where}, and {knobs}. The plan request sends the dataset size and "
        "holdout flag above, your trial ceiling and your cap; it does not "
        "send knob counts. Tier 1's own next step was: "
        f"{tier1.next_step_line or 'not recorded'}"
    )


def _evaluator_quality_basis(tier1: Tier1) -> str:
    if tier1.probe_verdict == "unreliable":
        # Only a scorer that scored every call is judged unreliable, or
        # said to be repeat-scored; a failed or non-finite call leaves that
        # not established.
        judged = (
            "repeat-scored your scorer and it is NOT reliable: it "
            if tier1.probe_consequence == SCORER_MEASURED
            else "probed your scorer and it "
        )
        return (
            f"Tier 1 {judged}"
            f"{tier1.probe_symptom}, so {tier1.probe_consequence}. Next: "
            f"{tier1.probe_remedy}, with `traigent-eval-build`"
        )
    if tier1.probe_verdict == "repeatable":
        return (
            "Tier 1 repeat-scored your scorer and found it repeatable. "
            "Repeatability is not correctness: a scorer that returns the "
            "same wrong number every time passes that probe"
        )
    if tier1.scorers:
        return (
            f"Tier 1 found {len(tier1.scorers)} scorer(s) and could measure "
            "none of them here (a judge or a code-executing scorer is never "
            "run by the audit)"
        )
    return (
        f"Tier 1 found no scorer in {tier1.python_files} Python file(s), "
        "so nothing local ranks a configuration"
    )


def _evaluator_quality_motivation(tier1: Tier1) -> str:
    return (
        f"{_evaluator_quality_basis(tier1)}. Whether the scorer agrees with an "
        "independent signal on real model output is computed by the service "
        "from a completed run."
    )


def _example_motivation(check_id: str, tier1: Tier1) -> str:
    """`example-insights` and `example-scoring`: the smallest dataset's rows."""
    dataset = tier1.smallest_dataset
    if dataset is None:
        return (
            f"No evaluation dataset was found among {tier1.dataset_candidates} "
            "JSONL/JSON/CSV file(s). Per-example scoring works on the rows a "
            "completed run used, so it can speak about rows the audit never saw."
        )
    findings = dataset.get("findings") or []
    first = findings[0] if findings else "no dataset finding was noted"
    tail = (
        "A per-example result would name which of those rows the service "
        "flagged, IF it holds any; Tier 1 can only count them."
        if check_id == "example-insights"
        else "This reads whether per-example scores already exist for a run; "
        "it does not compute them, and Tier 1 can only count the rows."
    )
    return (
        f"`{dataset.get('file')}` has {dataset.get('rows')} row(s) — {first}. "
        + tail
    )


def _decision_brief_motivation(tier1: Tier1) -> str:
    return (
        "Tier 1's next step was chosen from your code alone: "
        f"{tier1.next_step_line or 'not recorded'} The decision brief is the "
        "service's answer to the same question from a completed run, and it "
        "is relayed here exactly as returned."
    )


def _list_runs_motivation(tier1: Tier1) -> str:
    return (
        "Four of the checks above need a completed run id and none was given "
        "(--run-id). This lists the completed runs the named project already has."
    )


def _missing_run_inputs(tier1: Tier1) -> list[str]:
    """What Tier 1 found missing that a run would need to score anything."""
    missing = []
    if not tier1.datasets:
        missing.append(
            f"no evaluation dataset among {tier1.dataset_candidates} "
            "JSONL/JSON/CSV file(s) (`traigent-dataset-curate` builds one)"
        )
    if not tier1.scorers:
        missing.append(
            f"no scorer in {tier1.python_files} Python file(s) "
            "(`traigent-eval-build` wires one)"
        )
    return missing


def _bounded_run_motivation(tier1: Tier1) -> str:
    wiring = tier1.knob_wiring
    if wiring.get("verdict") == "unreadable":
        return (
            "Tier 1's stored entry points could not be read, so whether the "
            "decorated body reads its knobs is not established here — re-run "
            "the free audit before spending anything."
        )
    step = knob_step(wiring)
    if step is not None:
        return (
            f"Tier 1's own reading of your knobs: {step['line']} A bounded run "
            "before that is settled spends on trials Tier 1 cannot vouch for."
        )
    if tier1.knob_count == 0:
        return (
            f"{len(tier1.entry_points)} entry point(s) declare 0 knobs, so "
            "every trial would evaluate the same configuration. Define a "
            "configuration space first with `traigent-optimize-config-space`; "
            "there is nothing for a run to search yet."
        )
    missing = _missing_run_inputs(tier1)
    if missing:
        return (
            f"{tier1.read_knob_count} of {tier1.knob_count} declared knob(s) "
            f"are read by the decorated body, but Tier 1 found "
            f"{' and '.join(missing)}, so a run would have nothing to score "
            "a configuration against."
        )
    return (
        f"{tier1.read_knob_count} of {tier1.knob_count} declared knob(s) are "
        "read by the decorated body, and a dataset and scorer exist. Whether "
        "tuning moves the score is the one question only a real run answers."
    )


def _stale_all_clear_motivation(tier1: Tier1) -> str:
    subjects = tier1.stale_subjects
    names = [name for name, _ in subjects]
    subject = (names[0] if len(names) == 1
               else f"{', '.join(names[:-1])} and {names[-1]}")
    verb = "does" if len(names) == 1 else "do"
    # Two areas missing from the report share one detail; say it once.
    details = "; ".join(dict.fromkeys(detail for _, detail in subjects if detail))
    root = shlex.quote(tier1.root) if tier1.root else "<project>"
    return (
        f"This report records the all-clear, but its own {subject} {verb} "
        f"not support it{f' ({details})' if details else ''} — "
        "it was written by an older audit or edited. Re-run the free audit "
        "before anything else, with the same options you used before (for "
        "example --scorer, --dataset, --repeats): audit_project.py --root "
        f"{root} --json {shlex.quote(str(tier1.path))}"
    )


def _stop_here_motivation(tier1: Tier1) -> str:
    if tier1.stale_all_clear:
        return _stale_all_clear_motivation(tier1)
    return (
        "Tier 1 named a local next step and it is still open: "
        f"{tier1.next_step_line or 'not recorded'} Every reader above needs a "
        "completed run you do not have, and the service may abstain or return "
        "nothing even once you do — so a run bought to make it answer buys "
        "nothing you can count on."
    )


def motivation(check_id: str, tier1: Tier1, run_id: str | None) -> str:
    """The Tier 1 finding that motivates one offer, in the user's own numbers."""
    if check_id in {"example-insights", "example-scoring"}:
        return _example_motivation(check_id, tier1)
    writer = {
        "model-ids": _model_ids_motivation,
        "plan": _plan_motivation,
        "evaluator-quality": _evaluator_quality_motivation,
        "decision-brief": _decision_brief_motivation,
        "list-runs": _list_runs_motivation,
        "bounded-run": _bounded_run_motivation,
        "stop-here": _stop_here_motivation,
    }.get(check_id)
    return writer(tier1) if writer is not None else ""


def applicable(check_id: str, tier1: Tier1, run_id: str | None,
               want_list_runs: bool) -> tuple[bool, str]:
    """Whether a card is offered at all, and why not when it is not."""
    if check_id == "model-ids" and not tier1.model_ids:
        return False, (
            "no model id was declared in any configuration space, so there is "
            "nothing to validate"
        )
    if check_id == "list-runs" and not want_list_runs:
        return False, "pass --list-runs to be offered the run-discovery helper"
    return True, ""


def blocked_reason(check_id: str, tier1: Tier1, run_id: str | None,
                   cost_limit: float | None, project_id: str | None = None,
                   run_ref: str | None = None) -> str:
    """Why an offered card cannot be approved yet — empty when it can."""
    if check_id in RUN_DEPENDENT and not run_id:
        return (
            "needs a completed run; pass --run-id, or re-run this script with "
            "--list-runs and approve `list-runs` to find one, or hand over to "
            "`traigent-optimize-run` to produce one"
        )
    if check_id in REF_DEPENDENT and not (run_ref or run_id):
        return (
            "needs a completed run; pass --run-ref (`experiment_run_` plus 32 "
            "hex characters), or --run-id to have the reference read first "
            "(`list-runs` shows run ids). A run that predates references has no "
            "decision brief to read"
        )
    if check_id in PROJECT_DEPENDENT and not project_id:
        return (
            "needs the project that owns the data; pass --project-id (the "
            "portal project id), which is never guessed or taken from a default"
        )
    if check_id == "plan" and cost_limit is None:
        return "needs --cost-limit; the cap is yours to set, not the service's"
    if check_id == "bounded-run":
        return "never executed by this skill; `traigent-optimize-run` owns it"
    if check_id == "stop-here":
        return (
            "nothing to approve: this is the option of doing nothing further "
            "here, and it is a complete outcome"
        )
    return ""


def recommended_id(tier1: Tier1, run_id: str | None,
                   offered: list[str]) -> str | None:
    """One recommendation, chosen by Tier 1's own ladder.

    A stored all-clear that the report's own area or probe evidence does not
    support (``Tier1.stale_all_clear``) is answered first, in either mode:
    re-run the audit. Then two rules, in this order:

    1. With a completed run in hand, read it — a scorer nobody trusts is read
       about before a dataset is grown, because the dataset would otherwise be
       measured with that scorer.
    2. With NO run, and a Tier 1 next step that is local work (anything but the
       all-clear branch `g`), the recommendation is to STOP and do that local
       work. Recommending a reader here would mean recommending a paid run whose
       only purpose is to make an analysis service answer, and the service may
       still abstain. `plan` is recommended only when Tier 1 found nothing left
       to fix locally, which is exactly when sizing a first run is the question.
    """
    if tier1.stale_all_clear and "stop-here" in offered:
        return "stop-here"
    if run_id:
        if tier1.branch in {"d", "e"} and "evaluator-quality" in offered:
            return "evaluator-quality"
        if tier1.branch == "f" and "example-insights" in offered:
            return "example-insights"
        if "decision-brief" in offered:
            return "decision-brief"
    if tier1.branch and tier1.branch != "g" and "stop-here" in offered:
        return "stop-here"
    if "plan" in offered:
        return "plan"
    return offered[0] if offered else None


# --------------------------------------------------------------------------
# transport
# --------------------------------------------------------------------------


def resolve_backend_url(flag: str | None) -> str:
    return flag or os.getenv(BACKEND_URL_ENV_NAME) or DEFAULT_BACKEND_URL


def check_backend_url(url: str) -> str:
    """Accept an ORIGIN over https; accept plain http only on loopback.

    The backend URL is the origin — `https://portal.traigent.ai`, with no
    `/api/v1`. Appending the prefix here doubles it on every path this script
    builds, which is the shape that made `traigent plan` 404 on the dogfood run.
    It is refused rather than silently repaired, because the same URL is what the
    user pastes into the other skills.
    """
    parts = urlsplit(url)
    trimmed = url.rstrip("/")
    if parts.path.strip("/"):
        raise ValueError(
            f"refusing backend URL {url!r}: pass the ORIGIN with no path — "
            f"{DEFAULT_BACKEND_URL}, not {DEFAULT_BACKEND_URL}/api/v1. Every path "
            "this script sends already begins with /api/v1, and a base URL "
            "carrying it again produces a doubled path that 404s."
        )
    if (parts.scheme == "https" and parts.hostname) or (
        parts.scheme == "http" and is_loopback(parts.hostname)
    ):
        return trimmed
    raise ValueError(
        f"refusing backend URL {url!r}: an API key travels in a request header, "
        "so the transport must be https (plain http is accepted only on the "
        "loopback interface, for a local test server)"
    )


def segment(value: object) -> str:
    """One URL path segment, safe to interpolate.

    Everything that becomes a path segment goes through here: the run id the user
    supplies AND the experiment id the SERVER hands back. A `..` in either walked
    the request to a different endpoint than the receipt recorded, because httpx
    normalizes the path after this script builds it — so the escaping happens
    before the string is a path, not after.

    Quoting alone is not enough for one case: `.` is unreserved, so `quote("..")`
    is `".."`, still a dot segment a normalizer will resolve. A segment that is
    nothing but dots therefore has its dots encoded too. Ordinary ids keep their
    dots and stay readable in the receipt.
    """
    quoted = quote(str(value), safe="")
    if quoted and set(quoted) == {"."}:
        return quoted.replace(".", "%2E")
    return quoted


def is_loopback(host: str | None) -> bool:
    if not host:
        return False
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def sdk_user_agent() -> str | None:
    """``traigent-sdk/<installed version>`` — the SDK's own User-Agent.

    Read from the installed distribution's metadata, which does not import
    ``traigent``. The portal rejects the standard-library default User-Agent at
    the edge, so a request without this one never reaches the service.
    """
    import importlib.metadata as metadata

    try:
        return f"traigent-sdk/{metadata.version('traigent')}"
    except metadata.PackageNotFoundError:
        return None


@dataclass
class Transport:
    """Every HTTP request Tier 2 makes, and the receipt of having made it."""

    backend_url: str
    api_key: str
    user_agent: str
    timeout: float
    requests: list[dict] = field(default_factory=list)
    _client: object | None = None

    def headers(self) -> dict[str, str]:
        return {API_KEY_HEADER: self.api_key, "User-Agent": self.user_agent}

    def client(self) -> httpx.Client:
        import httpx

        if self._client is None:
            self._client = httpx.Client(timeout=self.timeout)
        return self._client

    def close(self) -> None:
        if self._client is not None:
            self._client.close()
            self._client = None

    def request(self, method: str, path: str) -> tuple[object | None, dict]:
        """Perform one request and return ``(parsed body or None, receipt row)``.

        The receipt records the path that was actually PUT ON THE WIRE, read back
        off the request object, not the string this script assembled. httpx
        resolves `..` segments and drops anything after `#` after the caller
        hands it a URL, so the two can differ — and a receipt that disagrees with
        the server's own log is worse than no receipt.
        """
        started = time.monotonic()
        entry: dict = {"method": method, "path": path, "path_sent": False}
        try:
            response = self.client().request(
                method, self.backend_url + path, headers=self.headers()
            )
        except Exception as exc:  # noqa: BLE001 - the TYPE is all that is relayed
            entry.update(
                {
                    "status": None,
                    "response_bytes": 0,
                    "elapsed_ms": round((time.monotonic() - started) * 1000, 1),
                    "error_type": type(exc).__name__,
                }
            )
            self.requests.append(entry)
            return None, entry

        body = response.content
        entry.update(
            {
                "path": response.request.url.raw_path.decode("ascii", "replace"),
                "path_sent": True,
                "status": int(response.status_code),
                "response_bytes": len(body),
                "elapsed_ms": round((time.monotonic() - started) * 1000, 1),
            }
        )
        self.requests.append(entry)
        if response.status_code != 200:
            return None, entry
        try:
            return json.loads(body.decode("utf-8")), entry
        except (UnicodeDecodeError, ValueError):
            entry["unparsable_body"] = True
            return None, entry


def envelope_data(payload: object, allow_list: bool = False) -> dict | list | None:
    """The service's ``data`` object, or None when the envelope is not one.

    Only the two discovery listings pass ``allow_list``: their ``data`` may be
    the list itself. Every other check still requires an object.
    """
    if not isinstance(payload, dict):
        return None
    if payload.get("success") is not True:
        return None
    data = payload.get("data")
    if isinstance(data, dict) or (allow_list and isinstance(data, list)):
        return data
    return None


def safe_dump(value: object, api_key: str) -> str | None:
    """Serialize a service payload, refusing if it echoes the key back."""
    text = json.dumps(value, indent=2, sort_keys=True)
    if api_key and api_key in text:
        return None
    return text


# --------------------------------------------------------------------------
# relaying a verdict, as returned
# --------------------------------------------------------------------------


def _relay_decision_brief(data: dict, lines: list[str]) -> None:
    brief = data.get("decision_brief")
    if isinstance(brief, dict):
        for key in ("headline", "confidence"):
            if key in brief:
                lines.append(f"`{key}: {brief[key]!r}`, relayed as returned.")
        if "confidence" in brief:
            lines.append(
                "a confidence is never upgraded here: it is printed at the level "
                "the service returned."
            )
    elif "confidence" in data:
        lines.append(f"`confidence: {data['confidence']!r}`, relayed as returned.")


def relay_lines(data: dict) -> list[str]:
    """Statements about the payload that are TRUE OF THE PAYLOAD, and nothing more.

    Nothing here infers, upgrades or scores. An abstain is said to be an
    abstain; an empty list is said to be empty; a confidence is quoted.
    """
    lines: list[str] = []
    status = data.get("status")
    if isinstance(status, str) and status.lower() == "abstain":
        lines.append(
            f"the service abstained (reason: {data.get('reason')!r}). "
            "This is not a pass — no verdict was produced."
        )
    elif isinstance(status, str):
        lines.append(f"`status: {status}`, relayed as returned.")

    anchor = data.get("anchor")
    if isinstance(anchor, dict) and "anchor_type" in anchor:
        lines.append(f"`anchor.anchor_type: {anchor['anchor_type']}`.")

    evaluators = data.get("evaluators")
    if isinstance(evaluators, list) and not evaluators:
        lines.append("no evaluator was assessed (`evaluators: []`).")

    rows = data.get("example_rows")
    if isinstance(rows, list) and not rows:
        lines.append("no example rows were returned (`example_rows: []`).")

    _relay_scoped_fields(data, lines)

    _relay_decision_brief(data, lines)

    if not lines:
        lines.append(
            "the payload carried none of the fields this check knows how to "
            "summarise; read the verbatim body above."
        )
    return lines


def _relay_scoped_fields(data: dict, lines: list[str]) -> None:
    # The same field name appears at the top level AND inside `summary`, with
    # different values. Printing both unlabelled read as one field contradicting
    # itself, so the nested scope is named.
    for prefix, scope in (("", data), ("summary.", data.get("summary"))):
        if not isinstance(scope, dict):
            continue
        for key in ("dataset_quality", "example_count", "recommendation",
                    "computed", "privacy_mode"):
            if key in scope:
                lines.append(
                    f"`{prefix}{key}: {scope[key]!r}`, relayed as returned."
                )


UNEXPECTED = (
    "the service returned an unexpected payload — no `success: true` envelope "
    "with a `data` object. No verdict is relayed and none is guessed. The "
    "receipt records the request."
)


def request_line(entry: dict) -> str:
    """``METHOD path -> outcome``, the first line printed for every request."""
    shown = f"{entry['method']} {entry['path']} -> "
    if entry.get("status") is None:
        return shown + f"no response ({entry.get('error_type', 'unknown error')})"
    return shown + (
        f"{entry['status']}, {entry['response_bytes']} byte(s), "
        f"{entry['elapsed_ms']} ms"
    )


def report_result(check_id: str, entry: dict, payload: object, api_key: str,
                  out: list[str], allow_list: bool = False) -> dict:
    """Print one endpoint's outcome honestly and return the relay record."""
    status = entry.get("status")
    out.append(request_line(entry))

    record: dict = {"check": check_id, "request": entry}
    if status is None:
        out.append(
            "  the request did not complete. Only the exception TYPE is shown: a "
            "message can carry a key."
        )
        record["relayed"] = False
        return record
    if status != 200:
        out.append(
            f"  HTTP {status}. The body is NOT relayed (only its length above): an "
            "error body has been observed echoing the request back, key included. "
            "Read the status, not a guess."
        )
        record["relayed"] = False
        return record

    data = envelope_data(payload, allow_list)
    if data is None:
        out.append(f"  {UNEXPECTED}")
        record["relayed"] = False
        record["unexpected_payload"] = True
        return record

    dumped = safe_dump(data, api_key)
    if dumped is None:
        out.append(
            "  the response echoed a value equal to your API key. It is NOT "
            "shown. Rotate the key and report this."
        )
        record["relayed"] = False
        record["key_echo_refused"] = True
        return record

    out.append("  the service returned, verbatim:")
    out.extend("  " + line for line in dumped.splitlines())
    out.append("  relayed as returned:")
    if isinstance(data, dict):
        for line in relay_lines(data):
            out.append(f"  - {line}")
    record["relayed"] = True
    record["data"] = data
    return record


# --------------------------------------------------------------------------
# the checks themselves
# --------------------------------------------------------------------------


def run_evaluator_quality(
    transport: Transport, project_id: str, run_id: str, out: list[str]
) -> dict:
    payload, entry = transport.request(
        "GET",
        f"/api/v1/projects/{segment(project_id)}/analytics/runs/"
        f"{segment(run_id)}/evaluator-quality",
    )
    return report_result("evaluator-quality", entry, payload, transport.api_key, out)


def run_example_insights(
    transport: Transport, project_id: str, run_id: str, out: list[str]
) -> dict:
    payload, entry = transport.request(
        "GET",
        f"/api/v1/projects/{segment(project_id)}/analytics/runs/"
        f"{segment(run_id)}/example-insights",
    )
    return report_result("example-insights", entry, payload, transport.api_key, out)


def _read_run_ref(
    transport: Transport, project_id: str, run_id: str, out: list[str]
) -> tuple[str | None, dict]:
    """``(run reference, record)`` from a one-row read of the run's results.

    The reference is None when the brief must not be requested; the reason is
    already printed. Nothing else in the results answer is relayed.
    """
    payload, entry = transport.request(
        "GET",
        RUN_RESULTS_PATH.format(
            project_id=segment(project_id), run_id=segment(run_id)
        ),
    )
    if entry.get("status") != 200:
        return None, report_result(
            "decision-brief", entry, payload, transport.api_key, out
        )
    out.append(request_line(entry))
    record: dict = {"check": "decision-brief", "request": entry, "relayed": False}
    answer = payload if isinstance(payload, dict) else {}
    run_ref = answer.get("experiment_run_ref")
    if "experiment_run_ref" in answer and run_ref is None:
        out.append(
            "  this run predates run references, so it has no decision brief to "
            "read. Nothing more was requested."
        )
        record["no_run_ref"] = True
        return None, record
    if not isinstance(run_ref, str) or not RUN_REF_RE.fullmatch(run_ref):
        out.append(
            "  the results answer carried no valid run reference. Nothing more "
            "was requested."
        )
        record["unexpected_payload"] = True
        return None, record
    return run_ref, record


def run_decision_brief(
    transport: Transport, project_id: str, run_ref: str | None,
    run_id: str | None, out: list[str]
) -> dict:
    if run_ref is None and run_id:
        run_ref, record = _read_run_ref(transport, project_id, run_id, out)
        if run_ref is None:
            return record
    # A value that is not a public run reference (an internal run id, a null
    # reference from a run that predates references, junk) is refused before any
    # request is built.
    if not isinstance(run_ref, str) or not RUN_REF_RE.match(run_ref):
        raise ValueError(
            "the decision brief is read by the run's public experiment run "
            "reference (`experiment_run_` plus 32 lowercase hex characters); "
            "this value is not one, so nothing was requested"
        )
    payload, entry = transport.request(
        "GET",
        f"/api/v1/projects/{segment(project_id)}/experiment-runs/"
        f"{run_ref}/decision-payload",
    )
    return report_result("decision-brief", entry, payload, transport.api_key, out)


def run_example_scoring(
    transport: Transport, project_id: str, run_id: str, out: list[str]
) -> dict:
    """A READER. It never starts a scoring job.

    The compute endpoint that would produce a result returned HTTP 500 on the
    dogfood run of 2026-09-13, and a successful GET proves nothing about it. Until
    there is a successful runtime witness AND a known charging boundary, this
    check reads what already exists and stops. ``computed: false`` means NOT
    COMPUTED — it is never read here as permission to POST.
    """
    base = (
        f"/api/v1/projects/{segment(project_id)}/example-scoring/{segment(run_id)}"
    )
    payload, entry = transport.request("GET", f"{base}/summary")
    record = report_result("example-scoring", entry, payload, transport.api_key, out)
    data = envelope_data(payload)
    if data is None:
        return record

    if data.get("computed") is not True:
        out.append(
            "  the scoring service has not computed results for this run "
            "(`computed: false`). That is the end of this check: this skill does "
            "not trigger scoring, so nothing here can start a job, and no "
            "conclusion about your rows follows from it."
        )
        record["computed"] = False
        return record

    payload, entry = transport.request("GET", f"{base}/dataset-quality")
    report_result("example-scoring", entry, payload, transport.api_key, out)
    record["computed"] = True
    return record


def _discovery_list(
    data: dict | list | None, keys: tuple[str, ...]
) -> tuple[list[dict], bool]:
    """Keep usable results, but distinguish an empty list from unreadable rows.

    The data may be the list itself or an object holding it under one of
    ``keys``; any other shape is unreadable (``readable`` False), never a crash.
    """
    if isinstance(data, list):
        return ([item for item in data if isinstance(item, dict)],
                all(isinstance(item, dict) for item in data))
    if isinstance(data, dict):
        for key in keys:
            values = data.get(key)
            if isinstance(values, list):
                return ([item for item in values if isinstance(item, dict)],
                        all(isinstance(item, dict) for item in values))
    return [], False


def _collect_run_rows(
    transport: Transport, project_id: str, out: list[str], experiments: list,
    discovery: dict,
) -> list[dict]:
    rows: list[dict] = []
    for experiment in experiments:
        experiment_id = experiment.get("experiment_id") or experiment.get("id")
        if not experiment_id:
            discovery["complete"] = False
            discovery["unidentified_experiments"] += 1
            continue
        payload, entry = transport.request(
            "GET",
            f"/api/v1/projects/{segment(project_id)}/experiment-runs"
            f"?experiment_id={segment(experiment_id)}",
        )
        result = report_result(
            "list-runs", entry, payload, transport.api_key, out, allow_list=True
        )
        # A failed or refused payload is not a source of usable rows, even if
        # it happens to carry a success-shaped body.
        runs, readable = _discovery_list(result.get("data"), ("runs", "items", "results"))
        statusless = [
            run for run in runs
            if run.get("run_id")
            and not (isinstance(run.get("status"), str) and run["status"].strip())
        ]
        if statusless:
            discovery["complete"] = False
            discovery.setdefault("notes", []).append(
                f"{len(statusless)} run(s) in experiment {experiment_id} carry no "
                "readable status, so completeness cannot be determined"
            )
        if not readable or any(not run.get("run_id") for run in runs):
            discovery["complete"] = False
            discovery["failed_experiments"].append(experiment_id)
        for run in runs:
            if run.get("run_id"):
                rows.append({"experiment": experiment, "run": run})
    return rows


def _discovery_summary(discovery: dict, out: list[str]) -> None:
    if not discovery["complete"]:
        out.append(
            "  discovery is incomplete: a page bound, failed lookup, or unreadable "
            "record limited these results. You may retry this check or supply a "
            "known --run-id."
        )
    out.append(
        "  results cover only the returned pages; account-wide coverage has not "
        "been verified."
    )


def run_list_runs(transport: Transport, project_id: str, out: list[str]) -> dict:
    """List completed PORTAL runs with enough context to choose one by hand.

    Nothing is auto-selected. Silently taking the newest run means silently
    analysing someone else's experiment, and the run id is the one input every
    reader depends on.
    """
    payload, entry = transport.request(
        "GET",
        f"/api/v1beta/projects/{segment(project_id)}/experiments"
        f"?limit={EXPERIMENTS_PAGE_LIMIT}",
    )
    record = report_result(
        "list-runs", entry, payload, transport.api_key, out, allow_list=True
    )
    experiments, readable = _discovery_list(
        record.get("data"), ("experiments", "items", "results")
    )
    discovery = {
        "scope": "returned_pages",
        "complete": readable,
        "account_coverage": "not_verified",
        "experiment_page_full": len(experiments) >= EXPERIMENTS_PAGE_LIMIT,
        "failed_experiments": [],
        "unidentified_experiments": 0,
    }
    record.update(discovery=discovery, completed_runs=[], experiments_listed=0)
    if discovery["experiment_page_full"]:
        discovery["complete"] = False
    if not experiments:
        out.append(
            "  no experiment was listed, so no run id can be offered from here."
        )
        _discovery_summary(discovery, out)
        return record

    # One approval buys a BOUNDED number of requests. A server answering a
    # limit=10 page with 500 experiments must not turn one approval into 501
    # authenticated requests, so the page size is enforced here as well as asked
    # for in the query.
    over_page = max(0, len(experiments) - EXPERIMENTS_PAGE_LIMIT)
    if over_page:
        out.append(
            f"  the reply carried {len(experiments)} experiment(s) for a "
            f"limit={EXPERIMENTS_PAGE_LIMIT} page. Only the first "
            f"{EXPERIMENTS_PAGE_LIMIT} are read: one approval is one bounded set "
            f"of requests, so {over_page} were not fetched."
        )
        experiments = experiments[:EXPERIMENTS_PAGE_LIMIT]

    rows = _collect_run_rows(transport, project_id, out, experiments, discovery)

    completed = [row for row in rows
                 if str(row["run"].get("status") or "").lower()
                 in {"completed", "complete"}]
    completed.sort(key=lambda row: str(row["run"].get("completed_at") or ""),
                   reverse=True)

    out.append("  completed portal runs, newest first:")
    if not completed:
        out.append("  - no completed runs found in the inspected experiments.")
    for row in completed:
        experiment, run = row["experiment"], row["run"]
        out.append(f"  - portal run id : {run.get('run_id')}")
        out.append(
            "    run reference : "
            f"{run.get('experiment_run_ref') or 'not in this listing'}"
        )
        out.append(f"    project id    : {_first(experiment, run, 'project_id')}")
        out.append(f"    experiment id : {_first(experiment, run, 'experiment_id', 'id')}")
        out.append(f"    experiment    : {_first(experiment, run, 'name', 'description')}")
        out.append(f"    status        : {run.get('status')}")
        out.append(f"    completed_at  : {run.get('completed_at')}")
        out.append(
            f"    configuration runs: "
            f"{_first(run, experiment, 'configuration_runs_count', 'configuration_runs', 'trial_count')}"
        )
        out.append(f"    description   : {run.get('description')}")
    out.append(
        f"  this listing asked for at most {EXPERIMENTS_PAGE_LIMIT} experiment(s) "
        f"and got {len(experiments)}"
        + (
            "; the page is full, so more experiments may exist than are shown here."
            if len(experiments) >= EXPERIMENTS_PAGE_LIMIT
            else "."
        )
    )
    out.append(
        "  nothing is selected for you: pass the one you want as --run-id (the "
        "decision brief reads the run reference from it). A "
        "LOCAL session id (a `tv0_` id, or an `optimization_id` out of a local "
        "session file) is not a portal run id and returns 404 on every analytics "
        "endpoint."
    )
    record["completed_runs"] = [row["run"].get("run_id") for row in completed]
    record["experiments_listed"] = len(experiments)
    _discovery_summary(discovery, out)
    return record


def _first(primary: dict, secondary: dict, *keys: str) -> object:
    """The first of ``keys`` present in either payload, or a plain 'not returned'.

    The live probe recorded which KEYS these endpoints carry, not a schema, so a
    missing field is reported as missing instead of being invented or dropped.
    """
    for source in (primary, secondary):
        for key in keys:
            if isinstance(source, dict) and source.get(key) is not None:
                return source[key]
    return "not returned by this endpoint"



# --------------------------------------------------------------------------
# the two CLI-backed checks
# --------------------------------------------------------------------------


def provider_for(model_id: str) -> str | None:
    lowered = model_id.lower()
    for prefix, provider in PROVIDER_PREFIXES:
        if lowered.startswith(prefix):
            return provider
    return None


def run_cli(argv: list[str], executable: str, subprocesses: list[dict],
            out: list[str]) -> dict | None:
    """Run one `traigent` command, record its argv, and return parsed JSON.

    The key is never on the command line: the SDK reads it from the environment
    this process already has, so the recorded argv is safe to print and to keep.
    `executable` is the CLI `execute` resolved on PATH before anything ran; the
    recorded argv keeps its `traigent` spelling.
    """
    record: dict = {"argv": list(argv)}
    try:
        completed = subprocess.run(
            [executable, *argv[1:]],
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        record["error_type"] = type(exc).__name__
        subprocesses.append(record)
        out.append(f"  the command did not complete ({type(exc).__name__}).")
        return None
    record["returncode"] = completed.returncode
    record["stdout_bytes"] = len(completed.stdout.encode("utf-8"))
    record["stderr_bytes"] = len(completed.stderr.encode("utf-8"))
    subprocesses.append(record)
    out.append(f"  $ {' '.join(argv)}")
    out.append(f"  exit {completed.returncode}, "
               f"{record['stdout_bytes']} byte(s) of stdout")
    if completed.returncode != 0:
        out.append(
            "  the command failed. Its output is not relayed here — stderr has "
            "been observed carrying a key. Re-run the command yourself to read it."
        )
        return None
    try:
        return json.loads(completed.stdout)
    except ValueError:
        out.append(
            "  the command printed something other than JSON, so nothing is "
            "relayed. Re-run it yourself to read the output."
        )
        return None


def run_model_ids(tier1: Tier1, executable: str, subprocesses: list[dict],
                  key_value: str,
                  out: list[str]) -> dict:
    record: dict = {"check": "model-ids", "results": []}
    for model_id in tier1.model_ids:
        provider = provider_for(model_id)
        if provider is None:
            out.append(
                f"  {model_id}: skipped — no provider can be inferred from the id, "
                "and guessing one would produce a confident wrong answer. Name it "
                "yourself with `traigent models --provider <provider> --check "
                f"{model_id} --json`."
            )
            record["results"].append({"model_id": model_id, "skipped": True})
            continue
        payload = run_cli(
            ["traigent", "models", "--provider", provider, "--check", model_id,
             "--json"],
            executable,
            subprocesses,
            out,
        )
        if payload is None:
            record["results"].append({"model_id": model_id, "relayed": False})
            continue
        dumped = safe_dump(payload, key_value)
        if dumped is None:
            out.append("  the output echoed a value equal to your API key; not shown.")
            record["results"].append({"model_id": model_id, "relayed": False})
            continue
        out.append("  the CLI returned, verbatim:")
        out.extend("  " + line for line in dumped.splitlines())
        record["results"].append({"model_id": model_id, "relayed": True,
                                  "payload": payload})
    return record


def run_plan(tier1: Tier1, args: argparse.Namespace, backend_url: str, executable: str,
             subprocesses: list[dict],
             key_value: str,
             out: list[str]) -> dict:
    task = args.task or default_task(tier1)
    argv = [
        "traigent", "plan",
        "--backend-url", backend_url,
        "--task-description", task,
        "--dataset-size", str(tier1.dataset_size),
        "--has-holdout" if tier1.has_holdout else "--no-holdout",
        "--objective", args.objective,
        "--max-trials", str(args.max_trials),
        "--cost-limit", str(args.cost_limit),
        "--json",
    ]
    out.append(
        f"  the numbers sent are yours: dataset-size {tier1.dataset_size} (Tier 1 "
        f"row count), holdout {'yes' if tier1.has_holdout else 'no'}, max-trials "
        f"{args.max_trials}, cost-limit {args.cost_limit} USD (your cap)."
    )
    payload = run_cli(argv, executable, subprocesses, out)
    record: dict = {"check": "plan", "relayed": False}
    if payload is None:
        return record
    dumped = safe_dump(payload, key_value)
    if dumped is None:
        out.append("  the output echoed a value equal to your API key; not shown.")
        return record
    out.append("  the service returned, verbatim:")
    out.extend("  " + line for line in dumped.splitlines())
    out.append(
        f"  the plan's cost limit is the {args.cost_limit} USD cap YOU passed, "
        "echoed back. It is not a budget the service authored, and nothing here "
        "computes one."
    )
    evidence = find_key(payload, "evidence_level")
    out.append(
        f"  `evidence_level: {evidence!r}`, relayed verbatim."
        if evidence is not None
        else "  the payload carried no `evidence_level`."
    )
    objectives = find_key(payload, "objectives")
    if objectives is None:
        out.append("  the payload carried no `objectives` block to show.")
    else:
        out.append("  `objectives`, as returned — read the orientation yourself:")
        out.extend("  " + line
                   for line in json.dumps(objectives, indent=2,
                                          sort_keys=True).splitlines())
    out.append(
        "  the plan's steps are ADVISORY text, not a script. They have been "
        "observed naming a command that is not in the installed CLI and "
        "returning a cost objective oriented to maximize; check any command "
        "against `--help` before running it, and read the orientation above "
        "rather than assuming it."
    )
    record.update({"relayed": True, "payload": payload})
    return record


def find_key(payload: object, key: str) -> object | None:
    """The first value for ``key`` anywhere in a payload of unpinned shape.

    The plan CLI prints the raw backend payload and the probe recorded its
    FIELDS, not its envelope. Searching for the field is honest about that;
    hard-coding a path would quietly print nothing the day the envelope moves.
    """
    if isinstance(payload, dict):
        if key in payload:
            return payload[key]
        for value in payload.values():
            found = find_key(value, key)
            if found is not None:
                return found
    elif isinstance(payload, list):
        for item in payload:
            found = find_key(item, key)
            if found is not None:
                return found
    return None


def default_task(tier1: Tier1) -> str:
    if tier1.entry_points:
        entry = tier1.entry_points[0]
        return (
            f"optimize the {entry.get('function')} function in "
            f"{entry.get('file')}"
        )
    return "optimize an LLM agent function audited by traigent-setup-audit"


# --------------------------------------------------------------------------
# rendering
# --------------------------------------------------------------------------


def render_card(check: Check, tier1: Tier1, run_id: str | None, backend_url: str,
                blocked: str, is_recommended: str, invocation: str) -> list[str]:
    lines = ["=" * 72]
    suffix = "   (recommended)" if is_recommended else ""
    lines.append(f"APPROVAL CARD — {check.id}{suffix}")
    lines.append("=" * 72)
    lines.append(f"Question it answers : {check.question}")
    lines.append(f"What it retrieves   : {check.offer}")
    lines.append(f"Caveat              : {check.caveat}.")
    lines.append(f"Why, in your numbers: {motivation(check.id, tier1, run_id)}")
    lines.append(f"What runs           : {check.runs}")
    if check.endpoints:
        lines.append(f"                      against {backend_url}")
    lines.append(f"Leaves this machine : {check.egress}.")
    lines.append(f"Your API key        : {check.key_line}.")
    lines.append(f"Cost                : {check.cost}")
    lines.append(f"Needs               : {check.needs}")
    lines.append(f"Stop rule           : {check.stop_rule}")
    if check.id == "stop-here":
        lines.append(
            "How to take it      : do nothing here. Act on the local next step "
            "quoted above; this card needs no approval, and `--approve "
            "stop-here` is an error."
        )
    elif blocked:
        lines.append(f"BLOCKED             : {blocked}.")
    else:
        lines.append(f"Approve with        : {invocation}")
    return lines


def render_offer(tier1: Tier1, args: argparse.Namespace, backend_url: str, guard: str,
                 cards: list[tuple[Check, str, bool]], skipped: list[tuple[str, str]],
                 invocations: dict[str, str]) -> str:
    out = [
        "# Traigent setup audit — Tier 2 offer",
        "",
        f"Offer mode. No network call was made: the network guard is installed "
        f"and reports `{guard}`, which is a measurement of this process, not a "
        f"claim about it.",
        ("No process was spawned either — that half is by construction, not by "
        "the guard, which covers sockets only: the two checks that shell out are "
        "reachable only through `--approve`, and nothing here passed one."),
        f"Read from `{tier1.path}` ({TIER1_SCHEMA}, project `{tier1.root}`).",
        f"Backend that an approved check would call: {backend_url}",
        f"`{KEY_ENV_NAME}` is "
        + ("set in this environment (name only — the value is never read here)."
           if KEY_ENV_NAME in os.environ else
           "NOT set. A backend check cannot run without it."),
        "",
        ("Each card below is an offer, not a plan. Approve the ones you want, one "
        "`--approve <check-id>` each."),
        "",
    ]
    for check, blocked, is_recommended in cards:
        out.extend(
            render_card(check, tier1, args.run_id, backend_url, blocked,
                        "recommended" if is_recommended else "",
                        invocations[check.id])
        )
        out.append("")
    if skipped:
        out.append("## Not offered")
        out.append("")
        for check_id, reason in skipped:
            out.append(f"- `{check_id}`: {reason}.")
        out.append("")
    out.append("## What you get back, and what you do not")
    out.append("")
    out.extend(
        [
            ("- Verdicts are relayed exactly as the service returns them. An "
            "abstain is printed as an abstain and is not a pass; a `low` "
            "confidence stays `low`."),
            ("- No budget is computed here. Every number printed is the service's "
            "own or the cap you passed."),
            ("- No lift is promised by any of this. A flat or negative result is a "
            "real outcome."),
            ("- Every approved run writes a receipt (`--receipt <path>`) listing "
            "each request and each process. Keep it: it is the record of what "
            "left this machine."),
            f"- {STOP_SENTENCE}",
        ]
    )
    out.append("")
    # Cards quote the audited project's own text — model ids, dataset file
    # names, a source line. A planted escape sequence in any of them rewrites
    # the line the user is reading, consent lines included, so the whole card
    # goes through the Tier 1 filter rather than each interpolation separately.
    return "\n".join(printable_text(line) for line in out)


def invocation_for(check_id: str, args: argparse.Namespace, script: str) -> str:
    parts = [f"python3 {script}", f"--from-audit {args.from_audit}"]
    if check_id in RUN_DEPENDENT and args.run_id:
        parts.append(f"--run-id {args.run_id}")
    if check_id in REF_DEPENDENT:
        if args.run_ref or not args.run_id:
            parts.append(f"--run-ref {args.run_ref or '<experiment-run-ref>'}")
        else:
            parts.append(f"--run-id {args.run_id}")
    if check_id in PROJECT_DEPENDENT:
        parts.append(f"--project-id {args.project_id or '<project-id>'}")
    if check_id == "plan":
        parts.append(f"--cost-limit {args.cost_limit if args.cost_limit is not None else '<usd>'}")
    if check_id == "list-runs":
        parts.append("--list-runs")
    parts.append(f"--approve {check_id}")
    parts.append("--receipt receipt.json")
    return " ".join(parts)


# --------------------------------------------------------------------------
# entry point
# --------------------------------------------------------------------------


def _finite_above_zero(text: str) -> float:
    try:
        value = float(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{text!r} is not a number") from None
    if not math.isfinite(value) or value <= 0:
        raise argparse.ArgumentTypeError(f"{text!r} is not a finite number above zero")
    return value


def _at_least_one(text: str) -> int:
    try:
        value = int(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{text!r} is not a whole number") from None
    if value < 1:
        raise argparse.ArgumentTypeError(f"{text!r} is below 1")
    return value


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="tier2_checks.py",
        # No abbreviations: `--appr <id>` must not be an approval this script
        # only discovers after it has decided it is in offer mode.
        allow_abbrev=False,
        description=(
            "Offer, and on explicit approval run, the Traigent-backed checks that "
            "answer what the free Tier 1 audit could not."
        ),
    )
    parser.add_argument("--from-audit", required=True,
                        help="the Tier 1 JSON report (audit_project.py --json)")
    parser.add_argument("--approve", action="append", default=[], metavar="CHECK_ID",
                        help="run this check; repeatable. Without it nothing runs.")
    parser.add_argument("--run-id", help="a completed run id the checks read")
    parser.add_argument("--run-ref",
                        help="the completed run's public experiment run reference "
                             "(experiment_run_ plus 32 hex characters) the decision "
                             "brief reads; without it, decision-brief reads it "
                             "from --run-id first")
    parser.add_argument("--project-id",
                        help="the portal project id that owns the run; the checks "
                             "that read a run or list runs address it explicitly")
    parser.add_argument("--list-runs", action="store_true",
                        help="also offer the run-discovery helper")
    parser.add_argument("--task", help="task description sent to the planning service")
    parser.add_argument("--objective", default=DEFAULT_OBJECTIVE,
                        help=f"objective name for the plan (default {DEFAULT_OBJECTIVE})")
    parser.add_argument("--max-trials", type=_at_least_one, default=DEFAULT_MAX_TRIALS,
                        help=f"trial ceiling for the plan (default {DEFAULT_MAX_TRIALS})")
    parser.add_argument("--cost-limit", type=_finite_above_zero,
                        help="YOUR spend cap in USD, required by the plan check")
    parser.add_argument("--backend-url",
                        help=f"backend base URL (else ${BACKEND_URL_ENV_NAME}, "
                             f"else {DEFAULT_BACKEND_URL})")
    parser.add_argument("--receipt", help="write the request/process receipt here")
    parser.add_argument("--json", dest="json_out",
                        help="also write this run's record as JSON")
    parser.add_argument("--timeout", type=_finite_above_zero, default=DEFAULT_TIMEOUT_SECONDS,
                        help="per-request timeout in seconds")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    raw = list(sys.argv[1:] if argv is None else argv)

    # Parse FIRST, then decide the mode from the parsed namespace. Reading the
    # mode out of the raw argv text was wrong twice over: argparse used to accept
    # any unambiguous prefix, so `--appr <id>` was an approval the textual scan
    # did not see — it installed the guard and then ran run mode, which refused
    # its own request and wrote a receipt implying one had been attempted.
    # `allow_abbrev=False` closes the prefix, and the namespace is the authority
    # on what was asked for. Parsing opens no socket and spawns no process.
    try:
        args = parse_args(raw)
    except SystemExit:
        return 2

    guard = "not installed (run mode)"
    if not args.approve:
        install_network_guard()
        guard = verify_network_guard()

    try:
        tier1 = load_tier1(Path(args.from_audit).expanduser())
        backend_url = check_backend_url(resolve_backend_url(args.backend_url))
    except ValueError as exc:
        print(f"tier2_checks.py: {exc}", file=sys.stderr)
        return 2

    if args.run_id is not None and not RUN_ID_RE.match(args.run_id):
        print(
            "tier2_checks.py: --run-id is not a run id "
            "(expected 8-64 characters of letters, digits, `-` or `_`, which a "
            "portal run id always is). Nothing was requested. Find the id with "
            "--list-runs.",
            file=sys.stderr,
        )
        return 2

    if args.run_ref is not None and not RUN_REF_RE.match(args.run_ref):
        print(
            "tier2_checks.py: --run-ref is not an experiment run reference "
            "(expected `experiment_run_` followed by 32 lowercase hex "
            "characters). Nothing was requested. Drop it and pass --run-id to "
            "have the reference read for you.",
            file=sys.stderr,
        )
        return 2

    if args.project_id is not None and not PROJECT_ID_RE.match(args.project_id):
        print(
            "tier2_checks.py: --project-id is not a project id "
            "(expected 1-64 characters of letters, digits, `-` or `_`). "
            "Nothing was requested.",
            file=sys.stderr,
        )
        return 2

    unknown = [name for name in args.approve if name not in CATALOGUE_BY_ID]
    if unknown:
        print(
            "tier2_checks.py: no such check: " + ", ".join(sorted(unknown))
            + ". The catalogue is: " + ", ".join(check.id for check in CATALOGUE),
            file=sys.stderr,
        )
        return 2

    script = sys.argv[0] if argv is None else str(SCRIPT_DIR / "tier2_checks.py")
    invocations = {check.id: invocation_for(check.id, args, script)
                   for check in CATALOGUE}

    if not args.approve:
        cards: list[tuple[Check, str, bool]] = []
        skipped: list[tuple[str, str]] = []
        for check in CATALOGUE:
            offered, reason = applicable(check.id, tier1, args.run_id, args.list_runs)
            if not offered:
                skipped.append((check.id, reason))
                continue
            card = as_offered(check, args.run_id, args.run_ref)
            cards.append((card, blocked_reason(check.id, tier1, args.run_id,
                                                args.cost_limit,
                                                args.project_id,
                                                args.run_ref), False))
        # The recommendation is chosen over every OFFERED card, not only the
        # unblocked ones: a card blocked for want of a run id or a cap is still
        # the right next thing to do, and its BLOCKED line says what to supply.
        # Choosing only among unblocked cards left a first-time user — no run,
        # no cap — with no recommendation at all, which is the one outcome the
        # ladder exists to prevent.
        chosen = recommended_id(tier1, args.run_id,
                                [check.id for check, _, _ in cards])
        cards = [(check, blocked, check.id == chosen) for check, blocked, _ in cards]
        print(render_offer(tier1, args, backend_url, guard, cards, skipped,
                           invocations))
        return 0

    return execute(args, tier1, backend_url, invocations)


def _refuse(message: str) -> int:
    """Print one refusal to stderr; run mode exits 2 having attempted nothing."""
    print(f"tier2_checks.py: {message}", file=sys.stderr)
    return 2


def _blocked_refusal(
    approved: list[str], tier1: Tier1, args: argparse.Namespace
) -> str | None:
    """The first approved check that cannot run yet, as a refusal, or None."""
    for check_id in approved:
        blocked = blocked_reason(check_id, tier1, args.run_id, args.cost_limit,
                                 args.project_id, args.run_ref)
        if blocked:
            return f"`{check_id}` {blocked}"
    return None


def _resolve_cli(approved: list[str]) -> tuple[str | None, str | None]:
    """``(refusal, executable)`` for the approved checks that spawn the CLI.

    Resolved once, before anything is attempted: a CLI check that cannot spawn
    did not run, and exit 0 means the approved checks ran."""
    cli_checks = [check_id for check_id in approved if check_id in CLI_CHECKS]
    executable = shutil.which("traigent") if cli_checks else None
    if cli_checks and executable is None:
        return (
            "`traigent` is not on PATH, so "
            + ", ".join(f"`{check_id}`" for check_id in cli_checks)
            + ' cannot run. Install the SDK (`pip install "traigent>=0.27.0"`) '
            "and try again. No approved check was attempted."
        ), None
    return None, executable


def _preflight(
    approved: list[str], tier1: Tier1, args: argparse.Namespace
) -> tuple[str | None, str, str | None, str | None]:
    """``(refusal, api key, user agent, executable)``, checked in this order:
    a blocked check, the key, the SDK's User-Agent, the CLI. The refusal is
    None when every approved check can be attempted."""
    refusal = _blocked_refusal(approved, tier1, args)
    if refusal:
        return refusal, "", None, None
    needs_backend = [check_id for check_id in approved if check_id != "model-ids"]
    api_key = os.getenv(KEY_ENV_NAME) or ""
    if needs_backend and not api_key:
        return (
            f"{KEY_ENV_NAME} is not set in this environment, so "
            "no Traigent check can run. Set it and try again; its value is never "
            "printed or stored by this script."
        ), api_key, None, None
    user_agent = sdk_user_agent()
    if needs_backend and user_agent is None:
        return (
            "the traigent distribution is not installed, so the "
            "SDK's own User-Agent cannot be built. Install it "
            '(`pip install "traigent>=0.27.0"`) and try again.'
        ), api_key, user_agent, None
    refusal, executable = _resolve_cli(approved)
    return refusal, api_key, user_agent, executable


def _run_check(check_id: str, args: argparse.Namespace, tier1: Tier1, backend_url: str,
               transport: Transport, executable: str | None,
               subprocesses: list[dict], api_key: str, out: list[str]) -> dict | None:
    """Run one approved check and return its record (None for a check that
    run mode never executes)."""
    if check_id == "evaluator-quality":
        return run_evaluator_quality(transport, args.project_id, args.run_id, out)
    if check_id == "example-insights":
        return run_example_insights(transport, args.project_id, args.run_id, out)
    if check_id == "decision-brief":
        return run_decision_brief(
            transport, args.project_id, args.run_ref, args.run_id, out
        )
    if check_id == "example-scoring":
        return run_example_scoring(transport, args.project_id, args.run_id, out)
    if check_id == "list-runs":
        return run_list_runs(transport, args.project_id, out)
    if check_id == "model-ids":
        return run_model_ids(tier1, executable, subprocesses, api_key, out)
    if check_id == "plan":
        return run_plan(tier1, args, backend_url, executable, subprocesses, api_key, out)
    return None


def _receipt_line(args: argparse.Namespace, receipt: dict, transport: Transport,
                  subprocesses: list[dict]) -> str:
    """Write the receipt when asked for, and say what was made either way."""
    if not args.receipt:
        return (
            f"{len(transport.requests)} request(s) and {len(subprocesses)} "
            "process(es) were made. Pass --receipt <path> to keep the record."
        )
    path = Path(args.receipt)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(receipt, indent=2, sort_keys=True) + "\n",
                    encoding="utf-8")
    return (
        f"Receipt written to `{args.receipt}`: "
        f"{len(transport.requests)} request(s) and {len(subprocesses)} "
        f"process(es) were made — both counted, not assumed. "
        "Keep it: it is the record of what left this machine. No key is in it."
    )


def _write_run_json(json_out: str, receipt: dict, records: list[dict]) -> None:
    path = Path(json_out)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({"schema": SCHEMA, "receipt": receipt, "records": records},
                   indent=2, sort_keys=True, default=str) + "\n",
        encoding="utf-8",
    )


def execute(
    args: argparse.Namespace, tier1: Tier1, backend_url: str, invocations: dict[str, str]
) -> int:
    """Run mode: only the approved checks, only their named endpoints."""
    approved = [check.id for check in CATALOGUE if check.id in args.approve]

    refusal, api_key, user_agent, executable = _preflight(approved, tier1, args)
    if refusal:
        return _refuse(refusal)

    transport = Transport(
        backend_url=backend_url,
        api_key=api_key,
        user_agent=user_agent or "",
        timeout=args.timeout,
    )
    subprocesses: list[dict] = []
    records: list[dict] = []
    out: list[str] = [
        "# Traigent setup audit — Tier 2 run",
        "",
        f"Approved: {', '.join(approved)}. Nothing else ran.",
        f"Backend: {backend_url}",
        f"Read from `{tier1.path}`.",
        "",
    ]

    try:
        for check_id in approved:
            out.append(f"## {check_id}")
            out.append("")
            record = _run_check(check_id, args, tier1, backend_url, transport,
                                executable, subprocesses, api_key, out)
            if record is not None:
                records.append(record)
            out.append("")
    finally:
        transport.close()

    receipt = {
        "schema": RECEIPT_SCHEMA,
        "backend_url": backend_url,
        "approved": approved,
        "run_id": args.run_id,
        "project_id": args.project_id,
        "from_audit": str(tier1.path),
        "requests": transport.requests,
        "subprocesses": subprocesses,
        "finished_utc": datetime.now(timezone.utc).isoformat(),
    }
    out.append(_receipt_line(args, receipt, transport, subprocesses))
    out.append("")
    out.append(STOP_SENTENCE)

    if args.json_out:
        _write_run_json(args.json_out, receipt, records)

    # Same filter as the offer: these lines carry the project's text AND the
    # service's, and neither is ours.
    print("\n".join(printable_text(line) for line in out))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
