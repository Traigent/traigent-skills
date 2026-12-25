# Terminal-First Analytics — MCP Tool Contract

This reference documents the `traigent-analytics` MCP server surface that the skill may
call for cloud/portal runs. The skill orchestrates and narrates; it must not compute
analytics, rank trials, fit Pareto frontiers, infer hidden fields, or run auth/tenant logic.

## Install and Register

The server is the SDK's `traigent-analytics-mcp` console command. It needs the `mcp` extra
(`pip install "traigent[mcp]>=0.24.0"`; the `recommended` and `all` extras include it) and reuses the SDK
credentials from `traigent auth login` or `TRAIGENT_API_KEY`. Register it with the coding
assistant as a stdio server named `traigent-analytics`:

```json
{"mcpServers": {"traigent-analytics": {"command": "traigent-analytics-mcp"}}}
```

Use the absolute path to `traigent-analytics-mcp` when the SDK lives in a virtualenv. The
server's `health_check` and `auth_status` tools report readiness and masked credential status
with no network call; they are not analytics tools and return no run data.

Confirm the `analytics_*` tools are listed before calling them. If they are not listed, check
whether `traigent-analytics` is already registered in this client's MCP config (its MCP list
command, e.g. `claude mcp list` / `codex mcp list`, or the config file). Not registered: register
it, then have the user restart/reload the session or reconnect once, and re-run the request.
Registered but not listed: this session has not loaded it yet (it may have been registered from
another session or terminal) — have the user restart/reload or reconnect once, then re-run; it is
**not loaded yet**, not unreachable. Never re-register a server that is already registered; the
portal deep-link can be offered meanwhile. If the tools are still not listed after that one
restart, reload or reconnect, or a call fails, use the skill's portal deep-link fallback.

## Registered Tools

Use only these analytics tool names:

| Tool | Signature | Use |
|---|---|---|
| `analytics_get_experiment_run_ref` | `(project_id, run_id)` | Get a run's public `experiment_run_ref`, which the brief and report tools take. |
| `analytics_get_run_decision_brief` | `(project_id, experiment_run_ref, intent="iterate")` | Fetch the v0 decision payload for one run. Call first. |
| `analytics_get_run_report` | `(project_id, experiment_run_ref)` | Fetch the backend analytics report payload for one run. |
| `analytics_get_project_overview` | `(project_id)` | Fetch the project-level optimization overview. |
| `analytics_compare_runs` | `(project_id, run_ids)` | Compare two or more runs. |
| `analytics_list_experiment_groups` | `(project_id, agent_id=None, dataset_id=None)` | List experiment-group cohorts keyed by agent+dataset. Requires an SDK build that exposes the experiment-group analytics tools. |
| `analytics_get_experiment_group` | `(project_id, group_id)` | Fetch one experiment-group cohort's metadata and column manifest. Same SDK gate. |
| `analytics_list_experiment_group_configuration_runs` | `(project_id, group_id, cursor=None, limit=20)` | Fetch one page of source-preserving configuration-run rows across the cohort's runs. Same SDK gate. |
| `analytics_get_single_run_pareto` | `(project_id, run_id, x_measure="cost", y_measure="quality", request_count=1)` | Fetch one run's Pareto frontier (cost/quality trade-off). |
| `analytics_get_correlation_matrix` | `(project_id, run_id, method="pearson", min_sample=3)` | Fetch one run's measure/parameter correlations. |
| `analytics_get_run_leaderboard` | `(project_id, run_id, objective="weighted", weights=None, constraints=None, request_count=1, limit=50)` | Rank a run's configs by a weighted objective. |
| `analytics_get_parameter_insights` | `(project_id, run_id, target_measure="quality", min_trials=10, top_k=10)` | Parameter-importance insights for one run. |
| `analytics_get_example_insights` | `(project_id, run_id)` | Privacy-bounded example / dataset-quality insights (safe projection only — coarse counts, cohorts, redacted refs; never raw signals). |
| `analytics_render_chart` | `(payload, kind, output_path=None)` | Render an already-fetched payload. `kind` must be `run_pareto` or `run_correlations`. |

Do not call unlisted analytics tool names. If a tool response has `ok: false`, report the
failure at a high level and do not invent missing data.

## Decision Brief

Call this first:

```text
analytics_get_run_decision_brief(
    project_id = "<explicit project id>",
    experiment_run_ref = "<the run's public reference>",
    intent     = "iterate" | "deploy" | "debug" | "report",
)
```

With SDK 0.37.0 or newer, the report and brief tools take the run's public `experiment_run_ref`, not its run id; `analytics_get_experiment_run_ref(project_id, run_id)` gets it from a run id.

The MCP tool returns:

```json
{
  "ok": true,
  "decision_brief": {
    "run_id": "string",
    "project_id": "string",
    "intent": "iterate | deploy | debug | report",
    "headline": "string",
    "confidence": "low | medium | high",
    "recommended_action": {
      "kind": "string",
      "config_id": "string | null",
      "why": "string"
    },
    "evidence": [
      {"type": "string", "summary": "string"}
    ],
    "drilldowns": [
      {"label": "string", "tool": "string"}
    ],
    "warnings": ["string"]
  }
}
```

Narrate only the fields present in the decision-payload schema above. If a field is absent,
omit it; do not reference or invent fields that are not in the schema.

## Run Report, Overview, and Comparison

Use these registered read tools when the user asks for broader context:

```text
analytics_get_run_report(project_id = "<project id>", experiment_run_ref = "<the run's public reference>")
analytics_get_project_overview(project_id = "<project id>")
analytics_compare_runs(project_id = "<project id>", run_ids = ["<run a>", "<run b>"])
```

They return `ok: true` plus one payload key named after the requested object:
`run_report`, `project_overview`, or `run_comparison`. Treat those payloads as backend-owned
open objects. Do not claim a field exists unless it is present.

## Experiment Groups and Cohort Tables

Use these tools when the user asks for multi-run, history, "across my runs", or cohort results
for one agent+dataset:

```text
analytics_list_experiment_groups(project_id = "<project id>", agent_id = "<optional agent id>", dataset_id = "<optional dataset id>")
analytics_get_experiment_group(project_id = "<project id>", group_id = "<group id>")
analytics_list_experiment_group_configuration_runs(project_id = "<project id>", group_id = "<group id>", cursor = "<optional next_cursor>", limit = <optional 1..100>)
```

Requires an SDK build that exposes the experiment-group analytics tools. If unavailable, fall back
to `analytics_compare_runs` for explicit `run_ids` or the portal.

Return shape summary:

- `analytics_list_experiment_groups` returns `ok: true` plus an experiment-group list, with each
  group keyed by agent+dataset and including its `group_id` and source metadata when present.
- `analytics_get_experiment_group` returns `ok: true` plus one experiment-group metadata object
  with its `column_manifest`. It does not include source experiments.
- `analytics_list_experiment_group_configuration_runs` returns `ok: true` plus one page:
  configuration-run rows (`items`), `column_manifest`, `limit`, `next_cursor`, and `has_more`.
  Each row preserves source ids such as `experiment_run_id`, `configuration_run_id`, and
  `trial_number`, plus `configuration`, `measures`, status, and timestamp fields when present.

`cursor` and `limit` need an SDK build whose tool accepts them. While `has_more` is true, call
again with `cursor` set to `next_cursor`, unchanged; rows from one page are not the whole cohort.

Present the configuration-run response as one table labelled `grouped by agent+dataset — rows
remain individual source runs`. This table is a presentation aggregation over source rows, not a
merged analytics run. Keep source ids visible in every row, join on ids, and never deduplicate or
merge rows by configuration hash. Per-run analytics still use the single-run drilldown tools.

## Chart Rendering

The render tool is local rendering only:

```text
analytics_render_chart(
    payload     = <backend-produced run_pareto or run_correlations object>,
    kind        = "run_pareto" | "run_correlations",
    output_path = "<png-or-svg-output-path>",
)
```

It does not fetch Pareto/correlation data and does not recompute analytics. Call it only when
you already have a backend-produced payload matching the selected `kind` — typically the
`run_pareto` payload from `analytics_get_single_run_pareto` or the `run_correlations` payload
from `analytics_get_correlation_matrix` (or one already present in a run-report response).

The success response is:

```json
{
  "ok": true,
  "kind": "run_pareto",
  "chart_path": "string"
}
```

## Single-Run Drilldowns

These single-run drilldowns are **registered** (SDK >= 0.18.0.dev0). Call them directly for a
focused view; pull at most one extra drilldown per turn, and only when the user asks or the
brief's `recommended_action` / `warnings` clearly call for it. Full signatures (all optional
params and defaults) are in the **Registered Tools** table above.

| Drilldown | Tool | Notes |
|---|---|---|
| Pareto frontier | `analytics_get_single_run_pareto` | Returns a `run_pareto` payload; pass it to `analytics_render_chart` with `kind="run_pareto"` to draw it. |
| Correlations | `analytics_get_correlation_matrix` | Returns a `run_correlations` payload; render with `kind="run_correlations"`. |
| Leaderboard | `analytics_get_run_leaderboard` | Ranked configs by weighted objective. |
| Parameter insights | `analytics_get_parameter_insights` | Parameter importance for one run. |
| Example insights | `analytics_get_example_insights` | Safe projection only — coarse counts, cohorts, redacted refs, templated recommendations. Never surface raw per-example signals. |

The portal deep-link remains a **fallback for interactive exploration** (hover / zoom / filter)
or for any view that has no registered tool — not because these tools are missing:

```text
https://portal.traigent.ai/experiments/view/<experiment_id>?run_id=<run_id>
```

Prefer the SDK's printed `Portal URL:` / `results.cloud_url` over constructing the link; `experiment_id` comes from `results.cloud_url` or the run's experiment field in the analytics payload.

Treat every tool response as authoritative. If a tool returns `ok: false`, report the failure
at a high level. Never print invented rankings, example ids, chart captions, or field shapes.
