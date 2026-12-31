# Check the regression set in CI (`traigent regression check`)

Requires `traigent>=0.37.0`.

REGRESSION SET: re-run the armed rows of the committed regression set and fail the job when
one of them now fails.

```bash
traigent regression check --module agent.py:answer --config configs/baseline.json --json
```

Options: `--module` and `--config` (both required; `--config` is a flat JSON object of
parameter values, not the `export_config` wrapper, which this command does not unwrap),
`--dir` (default `tests/regression`), `--repeats N` (default 1, at least 1),
`--fail-on-intermittent`, `--json`, `--show-output`. There is no `--max-cost`: the command
makes about (armed rows x `--repeats`) calls of your function through your own model provider,
so keep the armed set and `--repeats` small, or mock the model in the PR job as `traigent-ci-safety-gate` describes for its own checks
. Whether `TRAIGENT_RUN_COST_LIMIT` bounds this command is unverified.

What it gates. Only `armed` rows: rows that passed every repeat in a confirm run, so a failure now
is a change, not an old problem. Known failures, unconfirmed rows and (unless
`--fail-on-intermittent`) intermittent rows are listed as not gated. Gating a known failure
would turn the job red on day one and on every later run for a defect you already know about.
A row whose content changed since it was confirmed is also listed as not gated, with its own
`content_changed` entry in the output.

How a row is judged over its `--repeats` attempts: it passes only when more scored attempts
pass than fail; it regresses when more fail than pass; a tie (as many passes as fails) is
inconclusive, listed with reason `tie`. Errored attempts are not scored. With the default
`--repeats 1` a tie cannot happen; a row whose only attempt errored is inconclusive.

Exit codes:

| code | meaning | what the workflow does |
|---|---|---|
| 0 | every armed row passed, or none are armed | step passes |
| 1 | an armed row regressed | fail the job; this is a real finding |
| 2 | inconclusive: an armed row has no scored attempt or tied, the run stopped before every repeat finished, or the function or config could not be used | fail the job, but report it as "could not verify", not as a regression |
| 3 | regression file missing, corrupt, or edited by hand | fail the job; fix the file |

Exit 1 wins: when one row regressed and another is inconclusive, the code is 1. Never write
`|| true` after the step, and never map exit 2 to success: an inconclusive check verified
nothing. Exit 2 is reasonable to retry once, since a tie or an errored attempt can come from
a transient provider failure; if it persists, read the `--json` `inconclusive` list, then
`traigent-debugging`. Exit 3 is never retried.

`--json` prints one object on stdout, schema `traigent.regression_check/1`: `verdict`
(`pass`, `regression`, `inconclusive`, or `error`), `exit_code`, `repeats`, `armed`, `passed`,
`run_complete`, `regressions` and `inconclusive` (each row: `id`, `attempts`, `passes`,
`fails`, `errored`, `pass_rate_low`, `pass_rate_high`, plus `reason` where one applies), and
`not_gated` (ids per status plus `content_changed`). When the command cannot run,
`verdict` is `error`, with a closed `error` reason, and the message is on stderr. Output never
contains example content. `--show-output` prints what your code and the SDK wrote while
running, on stderr, and that may contain example content: leave it off in shared CI logs.

`check` writes nothing: not the regression file, its lock file, nor the directory, and it keeps
Python from writing `__pycache__` while it imports your module. CI never changes your
repository. Arming and disarming happen only through `traigent regression confirm`, locally,
and the result goes through a normal pull request.

Trust: the regression file is edited by people and is not authenticated evidence. A hand edit
that stays internally consistent can arm or disarm a row. Treat changes to
`tests/regression/regression.jsonl` like changes to the test suite: they need review.

## Workflow step

Add it after the checkout and SDK install steps of the CI job. The job needs your provider
key or a mocked model, as the other checks in `traigent-ci-safety-gate` do.

```yaml
steps:
  - name: Regression set (armed rows only)
    run: |
      set +e
      traigent regression check --module agent.py:answer \
        --config configs/baseline.json --json > regression-check.json
      code=$?
      cat regression-check.json
      case "$code" in
        0) ;;
        1) echo "::error::regression: an armed row now fails"; exit 1 ;;
        2) echo "::error::regression check inconclusive (not a pass)"; exit 2 ;;
        *) echo "::error::regression check failed to run (exit $code)"; exit "$code" ;;
      esac
```
