#!/usr/bin/env python3
"""Rank tuned variables by observed optimization impact.

This script is intentionally dependency-light: stdlib only for the core method,
with an optional Traigent SDK variance-importance cross-check when available.
"""

from __future__ import annotations



import argparse
import csv
import html
import io
import json
import math
import random
import sys
from collections import defaultdict
from contextlib import redirect_stderr
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Sequence

BOOTSTRAP_SEED = 55
# Permutation resolution needs draws + 1 >= 10 * family_size / alpha: at the default
# alpha of 0.05, 2000 draws resolve families of up to 10 eligible knobs.
DEFAULT_BOOTSTRAP_DRAWS = 2000
MIN_TRIALS_PER_KNOB = 20
MIN_TRIALS_PER_VALUE = 5
PERMUTATION_RESOLUTION_MULTIPLIER = 10
DEFAULT_ALPHA = 0.05
MAX_ALPHA = 0.10
# Pairwise knob-dependence screen for the randomized design. A per-pair level of
# 0.05 flags 25-50% of genuinely independent 4-6 knob runs; 0.001 flags about 1%
# while still catching constrained or conditional spaces that couple a knob to
# another one strongly enough to fake its effect.
KNOB_DEPENDENCE_P = 0.001
# Bound recursive grouping and output transformations independently of Python's stack.
MAX_INPUT_NESTING = 100


def check_input_nesting(value: Any, path: str) -> None:
    pending = [(value, 0)]
    while pending:
        item, depth = pending.pop()
        if not isinstance(item, (dict, list, tuple)):
            continue
        if depth > MAX_INPUT_NESTING:
            raise ValueError(f"{path}: nesting exceeds {MAX_INPUT_NESTING} levels")
        children = item.values() if isinstance(item, dict) else item
        pending.extend((child, depth + 1) for child in children)


def load_json_text(text: str, path: str) -> Any:
    try:
        return json.loads(text)
    except RecursionError as exc:
        raise ValueError(f"{path}: JSON nesting exceeds the parser limit") from exc



@dataclass(frozen=True)
class Trial:
    objective: float
    config: dict[str, Any]
    cost: float | None
    raw: dict[str, Any]


@dataclass
class KnobImportance:
    knob: str
    spread: float
    variance_share: float
    ci_low: float
    ci_high: float
    label: str
    best_value: Any
    best_value_mean_acc: float
    cost_effect: float | None
    cost_effect_pct: float | None
    worst_value: Any
    worst_value_mean_acc: float
    value_means: dict[str, float]
    group_sizes: dict[str, int]
    p_value: float
    p_adjusted: float
    correction: str
    family_size: int
    inference_status: str
    sampling_design: str
    relevant_trials: int
    min_group_size: int
    permutation_draws: int
    permutation_p_floor: float
    alpha: float = DEFAULT_ALPHA

    def required_dict(self) -> dict[str, Any]:
        return {
            "knob": self.knob,
            "spread": round_float(self.spread),
            "variance_share": round_float(self.variance_share),
            "ci_low": round_float(self.ci_low),
            "ci_high": round_float(self.ci_high),
            "label": self.label,
            "best_value": json_knob_value(self.best_value),
            "best_value_mean_acc": round_float(self.best_value_mean_acc),
            "cost_effect": round_float_or_none(self.cost_effect),
            "p_value": self.p_value,
            "p_adjusted": self.p_adjusted,
            "correction": self.correction,
            "family_size": self.family_size,
            "inference_status": self.inference_status,
            "sampling_design": self.sampling_design,
            "relevant_trials": self.relevant_trials,
            "min_group_size": self.min_group_size,
            "permutation_draws": self.permutation_draws,
            "permutation_p_floor": self.permutation_p_floor,
            "alpha": self.alpha,
        }


def round_float(value: float) -> float:
    return round(float(value), 6)


def round_float_or_none(value: float | None) -> float | None:
    if value is None:
        return None
    return round_float(value)


def canonical_value(value: Any) -> str:
    # Grouping identity only, never written to an artifact: it keeps the number
    # Infinity (key `Infinity`) apart from the string "Infinity" (key `"Infinity"`).
    try:
        return json.dumps(value, sort_keys=True, ensure_ascii=False)
    except TypeError:
        return json.dumps(str(value), ensure_ascii=False)


def display_value(value: Any) -> str:
    if isinstance(value, str):
        return value
    return json.dumps(value, sort_keys=True, ensure_ascii=False)


def json_knob_value(value: Any) -> Any:
    """Spell a non-finite knob number as a string, so strict JSON can carry it.

    Used only where a raw knob value enters a JSON artifact (``best_value``);
    grouping and human-readable output keep the original value.
    """
    if isinstance(value, float) and not math.isfinite(value):
        return json.dumps(value)
    if isinstance(value, dict):
        return {key: json_knob_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [json_knob_value(item) for item in value]
    return value


def nonfinite_value_path(value: Any, path: str) -> tuple[str, float] | None:
    """Return the path and value of the first non-finite float inside ``value``."""
    if isinstance(value, float):
        return None if math.isfinite(value) else (path, value)
    if isinstance(value, dict):
        children = (
            (f"{path}[{json.dumps(str(key), ensure_ascii=False)}]", item)
            for key, item in value.items()
        )
    elif isinstance(value, (list, tuple)):
        children = ((f"{path}[{index}]", item) for index, item in enumerate(value))
    else:
        return None
    for child_path, item in children:
        found = nonfinite_value_path(item, child_path)
        if found is not None:
            return found
    return None


def _is_unicode_text(text: str) -> bool:
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def invalid_text_error(value: Any, path: str) -> str | None:
    """Describe the first key or string inside ``value`` that is not valid Unicode text.

    ``json.loads`` accepts a lone surrogate escape such as ``"\\ud800"``, which no
    report file can encode as UTF-8. Path parts are ASCII-escaped, so the
    message itself can always be printed.
    """
    if isinstance(value, str):
        if _is_unicode_text(value):
            return None
        return f"{path} must be valid Unicode text, got {json.dumps(value)}"
    if isinstance(value, dict):
        return _invalid_dict_text_error(value, path)
    elif isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            found = invalid_text_error(item, f"{path}[{index}]")
            if found is not None:
                return found
    return None


def _invalid_dict_text_error(value: dict, path: str) -> str | None:
    for key, item in value.items():
        child_path = f"{path}[{json.dumps(str(key))}]"
        if not _is_unicode_text(str(key)):
            return f"{child_path} names a key that is not valid Unicode text"
        found = invalid_text_error(item, child_path)
        if found is not None:
            return found
    return None


def contains_nan(value: Any) -> bool:
    if isinstance(value, float):
        return math.isnan(value)
    if isinstance(value, dict):
        return any(contains_nan(item) for item in value.values())
    if isinstance(value, (list, tuple)):
        return any(contains_nan(item) for item in value)
    return False


def nonfinite_knob_summary(
    trials: list[Trial],
) -> tuple[int, list[str], list[str], bool]:
    """Count measured trials with a NaN/Infinity knob value, and where they are.

    Returns the trial count, the knobs carrying such a value, the knobs on
    which a number and a string share one spelling once JSON outputs write the
    number as a string (they stay separate values in the ranking), and whether
    any of those values is a NaN.
    """
    count = 0
    has_nan = False
    knobs: set[str] = set()
    values_by_knob: dict[str, list[Any]] = defaultdict(list)
    for trial in trials:
        carries = False
        for knob, value in trial.config.items():
            values_by_knob[knob].append(value)
            if nonfinite_value_path(value, "") is not None:
                knobs.add(knob)
                carries = True
                has_nan = has_nan or contains_nan(value)
        count += carries
    collisions = [
        knob
        for knob in sorted(knobs)
        if len({canonical_value(json_knob_value(value)) for value in values_by_knob[knob]})
        < len({canonical_value(value) for value in values_by_knob[knob]})
    ]
    return count, sorted(knobs), collisions, has_nan


def measured_number(value: Any, field: str, *, nonnegative: bool = False) -> float | None:
    """Keep missing measurements distinct from invalid ones and measured zero."""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{field} must be a finite number, got {value!r}")
    number = float(value)
    if not math.isfinite(number) or (nonnegative and number < 0):
        raise ValueError(f"{field} must be finite{' and nonnegative' if nonnegative else ''}, got {value!r}")
    return number


def extract_metric(record: dict[str, Any], objective: str) -> float | None:
    if record.get(objective) is not None:
        return measured_number(record[objective], objective)
    metrics = record.get("metrics")
    if isinstance(metrics, dict):
        return measured_number(metrics.get(objective), objective)
    return None


def extract_cost(record: dict[str, Any]) -> float | None:
    for key in ("cost", "mock_cost"):
        value = record.get(key)
        if value is not None:
            return measured_number(value, key, nonnegative=True)
    metrics = record.get("metrics")
    if isinstance(metrics, dict):
        for key in ("cost", "mock_cost"):
            value = metrics.get(key)
            if value is not None:
                return measured_number(value, key, nonnegative=True)
    return None


def read_trials(path: Path, objective: str) -> list[Trial]:
    return read_trial_file(path, objective)[0]


def read_trial_file(path: Path, objective: str) -> tuple[list[Trial], int]:
    """Return the completed trials and how many non-completed rows were skipped.

    Kept as a two-tuple for existing callers; the missing-objective count is
    available from ``_read_trial_file_with_counts``.
    """
    trials, skipped_non_completed, _ = _read_trial_file_with_counts(path, objective)
    return trials, skipped_non_completed


def _read_trial_file_with_counts(
    path: Path, objective: str
) -> tuple[list[Trial], int, int]:
    """Return measured trials plus the non-completed and missing-objective skips.

    A failed, pruned or cancelled SDK trial still carries a metrics dict (a
    failed trial scores 0.0), so it must not enter the ranking as a measured
    score. Rows without a ``status`` field are read as measured. A completed or
    status-unspecified row with no value for ``objective`` is dropped too, but
    counted, so a reader can see how much of the run the ranking rests on.
    """
    trials: list[Trial] = []
    skipped_non_completed = 0
    skipped_missing_objective = 0
    with path.open("r", encoding="utf-8") as handle:
        for line_number, line in enumerate(handle, 1):
            stripped = line.strip()
            if not stripped:
                continue
            read = _read_trial_line(path, line_number, stripped, objective)
            if read == SKIPPED_NON_COMPLETED:
                skipped_non_completed += 1
            elif read == SKIPPED_MISSING_OBJECTIVE:
                skipped_missing_objective += 1
            else:
                trials.append(read)
    if not trials:
        raise ValueError(
            f"No completed trials with numeric objective '{objective}' found in {path}"
            f" ({skipped_non_completed} non-completed trial(s) skipped;"
            f" {skipped_missing_objective} completed or status-unspecified trial(s)"
            f" with no value for '{objective}' skipped)"
        )
    return trials, skipped_non_completed, skipped_missing_objective


SKIPPED_NON_COMPLETED = "non-completed"
SKIPPED_MISSING_OBJECTIVE = "missing-objective"


def _read_trial_line(
    path: Path, line_number: int, stripped: str, objective: str
) -> Trial | str:
    """The measured trial on one non-blank line, or why it was skipped
    (``SKIPPED_NON_COMPLETED`` or ``SKIPPED_MISSING_OBJECTIVE``)."""
    record, config = _trial_record(path, line_number, stripped)
    status = record.get("status")
    if isinstance(status, str) and status.lower() != "completed":
        return SKIPPED_NON_COMPLETED
    try:
        metric = extract_metric(record, objective)
        cost = extract_cost(record) if metric is not None else None
    except ValueError as exc:
        raise ValueError(f"{path}:{line_number}: {exc}") from exc
    if metric is None:
        return SKIPPED_MISSING_OBJECTIVE
    # Only a measured row's config reaches a report; a skipped row
    # (failed, or no objective value) is counted and never encoded.
    check_input_nesting(config, f"{path}:{line_number}: config")
    text_error = invalid_text_error(config, "config")
    if text_error is not None:
        raise ValueError(f"{path}:{line_number}: {text_error}")
    return Trial(
        objective=metric,
        config=dict(config),
        cost=cost,
        raw=record,
    )


def _trial_record(
    path: Path, line_number: int, stripped: str
) -> tuple[dict[str, Any], dict[str, Any]]:
    """``(record, config)`` of one line; raise unless it is a JSON object with
    an object ``config``."""
    try:
        record = load_json_text(stripped, f"{path}:{line_number}")
    except json.JSONDecodeError as exc:
        raise ValueError(f"{path}:{line_number}: invalid JSONL record: {exc}") from exc
    if not isinstance(record, dict):
        raise ValueError(f"{path}:{line_number}: trial must be a JSON object")
    config = record.get("config")
    if not isinstance(config, dict):
        raise ValueError(f"{path}:{line_number}: missing object field 'config'")
    return record, config


def read_config_space(path: Path | None) -> dict[str, list[Any]] | None:
    if path is None:
        return None
    with path.open("r", encoding="utf-8") as handle:
        data = load_json_text(handle.read(), str(path))
    check_input_nesting(data, str(path))
    if not isinstance(data, dict):
        raise ValueError(f"{path}: config-space JSON must be an object")
    text_error = invalid_text_error(data, "config_space")
    if text_error is not None:
        raise ValueError(f"{path}: {text_error}")
    config_space: dict[str, list[Any]] = {}
    for key, values in data.items():
        if isinstance(values, list):
            config_space[str(key)] = values
        else:
            config_space[str(key)] = [values]
    return config_space


def infer_knobs(
    trials: list[Trial], config_space: dict[str, list[Any]] | None
) -> list[str]:
    seen: set[str] = set()
    knobs: list[str] = []
    if config_space:
        for knob in config_space:
            if knob not in seen:
                knobs.append(knob)
                seen.add(knob)
    for trial in trials:
        for knob in trial.config:
            if knob not in seen:
                knobs.append(knob)
                seen.add(knob)
    return knobs


def mean(values: list[float]) -> float:
    return sum(values) / len(values) if values else 0.0


def percentile(values: list[float], probability: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    position = probability * (len(ordered) - 1)
    lower = math.floor(position)
    upper = math.ceil(position)
    if lower == upper:
        return ordered[int(position)]
    weight = position - lower
    return ordered[lower] * (1.0 - weight) + ordered[upper] * weight


def grouped_trials(trials: list[Trial], knob: str) -> dict[str, list[Trial]]:
    groups: dict[str, list[Trial]] = defaultdict(list)
    for trial in trials:
        if knob in trial.config:
            groups[canonical_value(trial.config[knob])].append(trial)
    return groups


def spread_for_groups(groups: dict[str, list[Trial]]) -> float:
    means = [
        mean([trial.objective for trial in group]) for group in groups.values() if group
    ]
    if len(means) < 2:
        return 0.0
    return max(means) - min(means)


def variance_share_for_groups(groups: dict[str, list[Trial]]) -> float:
    values = [trial.objective for group in groups.values() for trial in group]
    if len(values) < 2:
        return 0.0
    overall = mean(values)
    total_ss = sum((value - overall) ** 2 for value in values)
    if total_ss <= 0.0:
        return 0.0
    between_ss = 0.0
    for group in groups.values():
        if not group:
            continue
        group_values = [trial.objective for trial in group]
        between_ss += len(group_values) * (mean(group_values) - overall) ** 2
    return max(0.0, min(1.0, between_ss / total_ss))


def bootstrap_spread_ci(
    trials: list[Trial],
    knob: str,
    confidence: float,
    draws: int = DEFAULT_BOOTSTRAP_DRAWS,
    seed: int = BOOTSTRAP_SEED,
) -> tuple[float, float]:
    relevant = [trial for trial in trials if knob in trial.config]
    if len(relevant) < 2 or draws <= 0:
        return (0.0, 0.0)
    rng = random.Random(seed)
    spreads: list[float] = []
    n = len(relevant)
    for _ in range(draws):
        sample = [relevant[rng.randrange(n)] for _ in range(n)]
        spreads.append(spread_for_groups(grouped_trials(sample, knob)))
    alpha = 1.0 - confidence
    return (
        percentile(spreads, alpha / 2.0),
        percentile(spreads, 1.0 - alpha / 2.0),
    )


def permutation_spread_pvalue(
    trials: list[Trial],
    knob: str,
    draws: int = DEFAULT_BOOTSTRAP_DRAWS,
    seed: int = BOOTSTRAP_SEED,
) -> float:
    """Label-shuffled permutation p-value for a knob's per-value mean spread.

    The max-min spread is non-negative by construction, so asking whether its own
    resample CI clears 0 is not a test against a no-effect null. Instead, under the
    null the knob value is unrelated to the objective: hold the per-value group
    sizes fixed and shuffle the objective values across trials, recomputing the
    spread each draw. The p-value is the fraction of shuffled-null spreads that
    reach the observed spread (add-one smoothed). A small p-value means the observed
    spread is larger than label-shuffled noise; a large one means it is not.
    """
    inputs = _permutation_inputs(trials, knob, draws)
    if inputs is None:
        return 1.0
    labels, objectives, observed = inputs
    rng = random.Random(seed)
    at_or_above = 0
    for _ in range(draws):
        shuffled = objectives[:]
        rng.shuffle(shuffled)
        if _shuffled_spread_reaches(labels, shuffled, observed):
            at_or_above += 1
    return (at_or_above + 1) / (draws + 1)


def _permutation_inputs(
    trials: list[Trial], knob: str, draws: int
) -> tuple[list[str], list[float], float] | None:
    """``(value labels, objectives, observed spread)`` of the trials carrying
    the knob, or ``None`` when there is nothing to test: fewer than two trials
    or values, no draws, or no observed spread."""
    relevant = [trial for trial in trials if knob in trial.config]
    if len(relevant) < 2 or draws <= 0:
        return None
    labels = [canonical_value(trial.config[knob]) for trial in relevant]
    if len(set(labels)) < 2:
        return None
    observed = spread_for_groups(grouped_trials(relevant, knob))
    if observed <= 0.0:
        return None
    return labels, [trial.objective for trial in relevant], observed


def _shuffled_spread_reaches(
    labels: list[str], shuffled: list[float], observed: float
) -> bool:
    """Whether the per-value mean spread of one shuffle reaches the observed
    spread, ties within roundoff included."""
    groups: dict[str, list[float]] = defaultdict(list)
    for label_key, value in zip(labels, shuffled):
        groups[label_key].append(value)
    group_means = [mean(values) for values in groups.values() if values]
    null_spread = max(group_means) - min(group_means) if len(group_means) >= 2 else 0.0
    # Roundoff can make a mathematical tie slightly smaller. Use a relative
    # tolerance (as in scipy.stats.permutation_test), so tiny-scale metrics
    # do not collapse every permutation into a tie.
    return null_spread >= observed or math.isclose(
        null_spread, observed, rel_tol=100 * sys.float_info.epsilon,
        # Roundoff in the spread grows with the group means, not the spread:
        # large-offset objectives (token counts, latency in ms) need an
        # absolute term scaled by the means, or true ties are dropped.
        abs_tol=100 * sys.float_info.epsilon * max(abs(m) for m in group_means),
    )


def chi2_survival(statistic: float, dof: int) -> float:
    """Upper tail of the chi-square distribution: Q(dof/2, statistic/2).

    Regularized upper incomplete gamma by series (x < a + 1) or Lentz continued
    fraction, as in Numerical Recipes; stdlib only.
    """
    if statistic <= 0.0 or dof <= 0:
        return 1.0
    a = dof / 2.0
    x = statistic / 2.0
    log_prefactor = -x + a * math.log(x) - math.lgamma(a)
    if x < a + 1.0:
        term = total = 1.0 / a
        denominator = a
        for _ in range(10_000):
            denominator += 1.0
            term *= x / denominator
            total += term
            if abs(term) < abs(total) * 1e-15:
                break
        return min(1.0, max(0.0, 1.0 - total * math.exp(log_prefactor)))
    tiny = 1e-300
    b = x + 1.0 - a
    c = 1.0 / tiny
    d = 1.0 / b
    h = d
    for i in range(1, 10_000):
        an = -i * (i - a)
        b += 2.0
        d = an * d + b
        d = tiny if abs(d) < tiny else d
        c = b + an / c
        c = tiny if abs(c) < tiny else c
        d = 1.0 / d
        delta = d * c
        h *= delta
        if abs(delta - 1.0) < 1e-15:
            break
    return min(1.0, max(0.0, math.exp(log_prefactor) * h))


def knob_dependence_pvalue(trials: list[Trial], first: str, second: str) -> float:
    """Chi-square test of independence between two knobs' observed values."""
    pairs = [
        (canonical_value(trial.config[first]), canonical_value(trial.config[second]))
        for trial in trials
        if first in trial.config and second in trial.config
    ]
    n = len(pairs)
    first_counts: dict[str, int] = defaultdict(int)
    second_counts: dict[str, int] = defaultdict(int)
    joint: dict[tuple[str, str], int] = defaultdict(int)
    for left, right in pairs:
        first_counts[left] += 1
        second_counts[right] += 1
        joint[(left, right)] += 1
    if len(first_counts) < 2 or len(second_counts) < 2:
        return 1.0
    statistic = 0.0
    for left, left_count in first_counts.items():
        for right, right_count in second_counts.items():
            expected = left_count * right_count / n
            statistic += (joint.get((left, right), 0) - expected) ** 2 / expected
    dof = (len(first_counts) - 1) * (len(second_counts) - 1)
    return chi2_survival(statistic, dof)


def dependent_knobs(trials: list[Trial], knobs: list[str]) -> set[str]:
    """Knobs whose assignment depends on another eligible knob's assignment."""
    flagged: set[str] = set()
    for index, first in enumerate(knobs):
        for second in knobs[index + 1 :]:
            if knob_dependence_pvalue(trials, first, second) < KNOB_DEPENDENCE_P:
                flagged.update((first, second))
    return flagged


def holm_adjust(p_values: list[float]) -> list[float]:
    """Return Holm step-down adjusted p-values in the input order."""
    family_size = len(p_values)
    adjusted = [1.0] * family_size
    running_max = 0.0
    for rank, (index, p_value) in enumerate(
        sorted(enumerate(p_values), key=lambda item: (item[1], item[0]))
    ):
        candidate = min(1.0, (family_size - rank) * p_value)
        running_max = max(running_max, candidate)
        adjusted[index] = running_max
    return adjusted


def value_from_key(groups: dict[str, list[Trial]], key: str, knob: str) -> Any:
    return groups[key][0].config[knob]


def analyze_knob(
    trials: list[Trial],
    knob: str,
    confidence: float,
    bootstrap_draws: int,
    total_n: int,
    sampling_design: str = "unknown",
) -> KnobImportance | None:
    groups = grouped_trials(trials, knob)
    groups = {key: group for key, group in groups.items() if group}
    if len(groups) < 2:
        return None

    group_means = {
        key: mean([trial.objective for trial in group]) for key, group in groups.items()
    }
    best_key = max(group_means, key=lambda key: (group_means[key], key))
    worst_key = min(group_means, key=lambda key: (group_means[key], key))
    cost_effect, cost_effect_pct = _cost_effect(groups[best_key], groups[worst_key])

    spread = max(group_means.values()) - min(group_means.values())
    ci_low, ci_high = bootstrap_spread_ci(
        trials=trials,
        knob=knob,
        confidence=confidence,
        draws=bootstrap_draws,
    )
    # Significance is gated against a label-shuffled no-effect null, not the CI
    # lower bound of a non-negative spread (which is > 0 for pure noise). The
    # bootstrap CI is retained only as a scale/whisker annotation.
    p_value = permutation_spread_pvalue(
        trials=trials,
        knob=knob,
        draws=bootstrap_draws,
    )
    relevant_trials = sum(len(group) for group in groups.values())
    min_group_size = min(len(group) for group in groups.values())
    value_means, group_sizes = _value_tables(groups, group_means, knob)

    return KnobImportance(
        knob=knob,
        spread=spread,
        variance_share=variance_share_for_groups(groups),
        ci_low=max(0.0, ci_low),
        ci_high=max(0.0, ci_high),
        label="directional",
        best_value=value_from_key(groups, best_key, knob),
        best_value_mean_acc=group_means[best_key],
        cost_effect=cost_effect,
        cost_effect_pct=cost_effect_pct,
        worst_value=value_from_key(groups, worst_key, knob),
        worst_value_mean_acc=group_means[worst_key],
        value_means=value_means,
        group_sizes=group_sizes,
        p_value=p_value,
        p_adjusted=p_value,
        correction="holm",
        family_size=1,
        inference_status="unadjusted",
        sampling_design=sampling_design,
        relevant_trials=relevant_trials,
        min_group_size=min_group_size,
        permutation_draws=bootstrap_draws,
        permutation_p_floor=1.0 / (bootstrap_draws + 1),
    )


def _cost_effect(
    best_group: list[Trial], worst_group: list[Trial]
) -> tuple[float | None, float | None]:
    """``(best minus worst mean cost, that as a % of worst)``; ``None`` where a
    group has no cost, and no percentage against a zero worst cost."""
    best_costs = [trial.cost for trial in best_group if trial.cost is not None]
    worst_costs = [trial.cost for trial in worst_group if trial.cost is not None]
    cost_effect: float | None = None
    cost_effect_pct: float | None = None
    if best_costs and worst_costs:
        best_cost = mean(best_costs)
        worst_cost = mean(worst_costs)
        cost_effect = best_cost - worst_cost
        if worst_cost != 0.0:
            cost_effect_pct = (cost_effect / worst_cost) * 100.0
    return cost_effect, cost_effect_pct


def _value_tables(
    groups: dict[str, list[Trial]], group_means: dict[str, float], knob: str
) -> tuple[dict[str, float], dict[str, int]]:
    """Per displayed value: the rounded mean objective and the trial count."""
    value_means = {
        display_value(value_from_key(groups, key, knob)): round_float(value)
        for key, value in sorted(group_means.items())
    }
    group_sizes = {
        display_value(value_from_key(groups, key, knob)): len(group)
        for key, group in sorted(groups.items())
    }
    return value_means, group_sizes


def analyze_importance(
    trials: list[Trial],
    config_space: dict[str, list[Any]] | None,
    confidence: float,
    bootstrap_draws: int,
    sampling_design: str = "unknown",
    alpha: float = DEFAULT_ALPHA,
) -> list[KnobImportance]:
    _check_importance_inputs(trials, sampling_design, alpha)
    total_n = len(trials)
    rows: list[KnobImportance] = []
    for knob in infer_knobs(trials, config_space):
        row = analyze_knob(
            trials=trials,
            knob=knob,
            confidence=confidence,
            bootstrap_draws=bootstrap_draws,
            total_n=total_n,
            sampling_design=sampling_design,
        )
        if row is not None:
            rows.append(row)
    family_size = len(rows)
    adjusted = holm_adjust([row.p_value for row in rows])
    # The significance level is its own setting: the bootstrap CI confidence only
    # sets whisker width and must never loosen the test.
    coupled = (
        dependent_knobs(trials, [row.knob for row in rows])
        if sampling_design == "randomized"
        else set()
    )
    resolved = bootstrap_draws + 1 >= _required_draws_plus_one(family_size, alpha)
    for row, p_adjusted in zip(rows, adjusted):
        row.p_adjusted = p_adjusted
        row.family_size = family_size
        row.alpha = alpha
        row.inference_status = _inference_status(
            row, resolved, sampling_design, row.knob in coupled
        )
        row.label = (
            "significant"
            if row.inference_status == "tested"
            and row.spread > 0.0
            and row.p_adjusted < alpha
            else "directional"
        )
    rows.sort(key=lambda row: (-row.spread, -row.variance_share, row.knob))
    return rows


def _check_importance_inputs(
    trials: list[Trial], sampling_design: str, alpha: float
) -> None:
    """Raise ``ValueError`` for an alpha out of range, an unknown sampling
    design, or a trial whose objective or cost is not a valid measurement."""
    if not 0.0 < alpha <= MAX_ALPHA:
        raise ValueError(f"alpha must satisfy 0 < alpha <= {MAX_ALPHA}")
    if sampling_design not in {"randomized", "adaptive", "unknown"}:
        raise ValueError(
            "sampling_design must be 'randomized', 'adaptive', or 'unknown'"
        )
    for trial in trials:
        if measured_number(trial.objective, "objective") is None:
            raise ValueError("objective must be a finite number")
        measured_number(trial.cost, "cost", nonnegative=True)


def _required_draws_plus_one(family_size: int, alpha: float) -> int:
    """Permutation draws + 1 needed to resolve ``family_size`` knobs at alpha."""
    if not family_size:
        return 0
    return math.ceil(PERMUTATION_RESOLUTION_MULTIPLIER * family_size / alpha)


def _inference_status(
    row: KnobImportance, resolved: bool, sampling_design: str, coupled: bool
) -> str:
    """The first reason the knob's test cannot be trusted, else ``tested``."""
    if row.relevant_trials < MIN_TRIALS_PER_KNOB or row.min_group_size < MIN_TRIALS_PER_VALUE:
        return "insufficient_per_knob_samples"
    if not resolved:
        return "insufficient_permutation_resolution"
    if sampling_design == "adaptive":
        return "adaptive_sampling"
    if sampling_design == "unknown":
        return "exchangeability_unknown"
    if coupled:
        return "knobs_not_independent"
    return "tested"


def sdk_cross_check_payload(results: dict[Any, Any]) -> dict[str, Any]:
    """Validate SDK importance output before it can reach a report artifact.

    Scores and interval endpoints follow the same finite-number rule as trial
    measurements, checked before rounding (which would turn a boolean into 1.0).
    Every field is type-checked by name, so an error says which one is invalid.
    """
    for name in results:
        # Knob names become JSON object keys and are sorted below.
        if not isinstance(name, str):
            raise ValueError(f"knob name {name!r} is not a string")
    payload: dict[str, Any] = {}
    for name, result in sorted(results.items()):
        try:
            score, interval, method, sample_size = _checked_sdk_result(result)
        except ValueError as exc:
            raise ValueError(f"{name}: {exc}") from exc
        payload[name] = {
            "importance_score": round_float(score),
            "confidence_interval": (
                None
                if interval is None
                else [round_float(interval[0]), round_float(interval[1])]
            ),
            "method": method,
            "sample_size": sample_size,
        }
    return payload


_MISSING = object()


def _sdk_field(result: Any, name: str) -> Any:
    value = getattr(result, name, _MISSING)
    if value is _MISSING:
        raise ValueError(f"{name} is missing")
    return value


def _checked_sdk_result(result: Any) -> tuple[Any, Sequence[Any] | None, str, int]:
    """``(score, interval, method, sample_size)`` of one SDK result, each
    checked in that order; ``ValueError`` names the first invalid field.

    An interval that is present and ``None`` means the SDK reports none
    (0.34.1 and later, variance method); an absent one is invalid."""
    score = _sdk_field(result, "importance_score")
    interval = _sdk_field(result, "confidence_interval")
    measurements = [("importance_score", score)]
    if interval is not None:
        if not isinstance(interval, (list, tuple)) or len(interval) != 2:
            raise ValueError("confidence_interval is not a pair of endpoints")
        measurements += [
            ("confidence_interval[0]", interval[0]),
            ("confidence_interval[1]", interval[1]),
        ]
    for label, value in measurements:
        if measured_number(value, label) is None:
            raise ValueError(f"{label} is missing")
    method = _sdk_field(result, "method")
    if not isinstance(method, str):
        raise ValueError("method is not a string")
    sample_size = _sdk_field(result, "sample_size")
    if isinstance(sample_size, bool) or not isinstance(sample_size, int) or sample_size < 0:
        raise ValueError("sample_size is not a nonnegative integer")
    return score, interval, method, sample_size


def attempt_sdk_importance(
    trials: list[Trial], objective: str
) -> tuple[str, dict[str, Any]]:
    try:
        with redirect_stderr(io.StringIO()):
            from traigent.utils.importance import ParameterImportanceAnalyzer
    except Exception as exc:  # pragma: no cover - depends on external SDK env
        return (
            "Traigent SDK ParameterImportanceAnalyzer was unavailable; used the "
            f"skill variance/bootstrap method. Import error: {type(exc).__name__}: {exc}",
            {},
        )

    try:
        # read_trial_file() already dropped non-completed rows.
        sdk_trials = [
            SimpleNamespace(
                status="completed",
                metrics={objective: trial.objective},
                config=trial.config,
            )
            for trial in trials
        ]
        analyzer = ParameterImportanceAnalyzer(objective=objective)
        results = analyzer.analyze_variance_based(sdk_trials)
    except Exception as exc:  # pragma: no cover - defensive around SDK internals
        return (
            "Traigent SDK ParameterImportanceAnalyzer could not be adapted cleanly; "
            f"used the skill variance/bootstrap method. SDK error: {type(exc).__name__}: {exc}",
            {},
        )

    if not results:
        return (
            "Traigent SDK ParameterImportanceAnalyzer returned no variance-based output "
            "(often because sample size or trial shape was insufficient); used the "
            "skill variance/bootstrap method, inspired by the SDK analyzer.",
            {},
        )

    try:
        payload = sdk_cross_check_payload(results)
    except Exception as exc:
        return (
            "Traigent SDK ParameterImportanceAnalyzer returned output this report cannot "
            "use, so no SDK cross-check is reported; used the skill variance/bootstrap "
            f"method. SDK output error: {type(exc).__name__}: {exc}",
            {},
        )
    return (
        "Traigent SDK ParameterImportanceAnalyzer variance-based output was computed "
        "as a cross-check (see the SDK cross-check table below and sdk_cross_check.json); "
        "ranking and labels in this report use the skill's bootstrap spread method.",
        payload,
    )


def read_heldout(path: Path | None) -> dict[str, Any] | None:
    if path is None:
        return None
    with path.open("r", encoding="utf-8") as handle:
        data = load_json_text(handle.read(), str(path))
    check_input_nesting(data, str(path))
    if not isinstance(data, dict):
        raise ValueError(f"{path}: heldout report must be a JSON object")
    return data


def heldout_card_metrics(
    heldout: dict[str, Any] | None,
    objective: str,
) -> tuple[float | None, float | None]:
    if not heldout:
        return (None, None)

    sections: dict[str, dict[str, Any]] = {}
    for name in ("baseline", "optimized", "delta"):
        section = heldout.get(name)
        sections[name] = section if isinstance(section, dict) else {}

    def number(name: str, key: str, *, nonnegative: bool = False) -> float | None:
        # Same rule as trial evidence: a NaN or boolean here would reach the
        # video card as invalid JSON or a fake measurement.
        return measured_number(
            sections[name].get(key), f"heldout.{name}.{key}", nonnegative=nonnegative
        )

    # Validate every present value, including ones a reported delta makes unused.
    acc_delta = number("delta", objective)
    base_acc = number("baseline", objective)
    opt_acc = number("optimized", objective)
    if acc_delta is None and base_acc is not None and opt_acc is not None:
        acc_delta = opt_acc - base_acc

    costs = [
        (
            number("baseline", key, nonnegative=True),
            number("optimized", key, nonnegative=True),
            number("delta", key),
        )
        for key in ("cost", "mock_cost")
    ]
    return (acc_delta, _heldout_cost_delta_pct(costs))


def _heldout_cost_delta_pct(
    costs: list[tuple[float | None, float | None, float | None]],
) -> float | None:
    """The optimized-vs-baseline cost change in %, from the first cost key
    with a baseline or optimized value; ``None`` when that key has no nonzero
    baseline or nothing to compare it with."""
    for base_cost, opt_cost, cost_delta in costs:
        if base_cost is None and opt_cost is None:
            continue
        if base_cost is None or base_cost == 0.0:
            return None
        if opt_cost is not None:
            return ((opt_cost - base_cost) / base_cost) * 100.0
        if cost_delta is not None:
            return (cost_delta / base_cost) * 100.0
        return None
    return None


def strict_json_text(payload: Any, artifact: str) -> str:
    """Serialize a report artifact as strict JSON, naming any non-finite value."""
    check_input_nesting(payload, artifact)
    text_error = invalid_text_error(payload, artifact)
    if text_error is not None:
        raise ValueError(text_error)
    found = nonfinite_value_path(payload, artifact)
    if found is not None:
        path, value = found
        raise ValueError(
            f"{artifact}: {path} is {value!r}: a number derived from the inputs is "
            "not finite, so it cannot be written as strict JSON"
        )
    return json.dumps(payload, indent=2, ensure_ascii=False, allow_nan=False)


def build_importance_payload(rows: list[KnobImportance]) -> list[dict[str, Any]]:
    return [row.required_dict() for row in rows]


def write_importance_json(path: Path, rows: list[KnobImportance]) -> None:
    payload = build_importance_payload(rows)
    # Strict JSON: a non-finite value raises before the file is opened.
    path.write_text(strict_json_text(payload, path.name) + "\n", encoding="utf-8")


def build_sdk_cross_check_payload(note: str, payload: dict[str, Any]) -> dict[str, Any]:
    return {"computed": bool(payload), "note": note, "results": payload}


def write_sdk_cross_check_json(
    path: Path, note: str, payload: dict[str, Any]
) -> None:
    """Always written, so the cross-check claim in insights.md is inspectable."""
    data = build_sdk_cross_check_payload(note, payload)
    # Strict JSON: a non-finite value raises before the file is opened.
    path.write_text(strict_json_text(data, path.name) + "\n", encoding="utf-8")


def write_importance_csv(path: Path, rows: list[KnobImportance]) -> None:
    fieldnames = [
        "knob",
        "spread",
        "variance_share",
        "ci_low",
        "ci_high",
        "label",
        "best_value",
        "best_value_mean_acc",
        "cost_effect",
        "p_value",
        "p_adjusted",
        "correction",
        "family_size",
        "inference_status",
        "sampling_design",
        "relevant_trials",
        "min_group_size",
        "permutation_draws",
        "permutation_p_floor",
        "alpha",
    ]
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames)
        writer.writeheader()
        for row in rows:
            payload = row.required_dict()
            payload["best_value"] = display_value(row.best_value)
            writer.writerow(payload)


def svg_text(value: Any) -> str:
    return html.escape(str(value), quote=False)


def write_svg(
    path: Path,
    rows: list[KnobImportance],
    top_k: int,
    n_trials: int,
    objective: str,
    alpha: float = DEFAULT_ALPHA,
    *,
    objective_unit: str = "native",
) -> None:
    scale, effect_unit = objective_display_units(objective_unit)
    width = 1280
    height = 720
    top_rows = rows[:top_k]
    max_extent = max(
        [row.ci_high for row in top_rows] + [row.spread for row in top_rows] + [0.01]
    )
    chart_x = 330
    chart_y = 210
    chart_w = 760
    row_h = 82
    bar_h = 28
    axis_w = chart_w
    # An empty ranking has no confidence to describe, whatever the run size.
    if not top_rows:
        caption = f"n={n_trials}: no tuned variable could be ranked (no knob had two or more observed values)"
    elif n_trials < 20:
        caption = f"directional (n={n_trials}): fewer than 20 trials to test against a null"
    else:
        caption = f"n={n_trials}; significant requires Holm-adjusted permutation evidence from randomized sampling at alpha={alpha:g} (CI whiskers show scale only)"

    parts = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" viewBox="0 0 {width} {height}" role="img" aria-label="Significant tuned variables">',
        "<defs>",
        '<linearGradient id="bar" x1="0" y1="0" x2="1" y2="0">',
        '<stop offset="0%" stop-color="#38bdf8"/>',
        '<stop offset="100%" stop-color="#22c55e"/>',
        "</linearGradient>",
        '<filter id="shadow" x="-20%" y="-20%" width="140%" height="140%">',
        '<feDropShadow dx="0" dy="10" stdDeviation="10" flood-color="#000000" flood-opacity="0.35"/>',
        "</filter>",
        "</defs>",
        '<rect width="1280" height="720" fill="#08111f"/>',
        '<rect x="34" y="34" width="1212" height="652" rx="26" fill="#0f172a" stroke="#243244" filter="url(#shadow)"/>',
        '<text x="80" y="92" fill="#e5f0ff" font-family="Inter, Arial, sans-serif" font-size="34" font-weight="700">Which tuned variables were associated with score differences?</text>',
        f'<text x="80" y="130" fill="#91a4bd" font-family="Inter, Arial, sans-serif" font-size="18">Objective: {svg_text(objective)}. Bars show mean spread; whiskers show bootstrap CI.</text>',
        f'<text x="80" y="655" fill="#91a4bd" font-family="Inter, Arial, sans-serif" font-size="17">{svg_text(caption)}</text>',
        f'<line x1="{chart_x}" y1="{chart_y - 28}" x2="{chart_x + axis_w}" y2="{chart_y - 28}" stroke="#334155" stroke-width="1"/>',
        f'<text x="{chart_x}" y="{chart_y - 42}" fill="#91a4bd" font-family="Inter, Arial, sans-serif" font-size="15">0 {effect_unit}</text>',
        f'<text x="{chart_x + axis_w - 90}" y="{chart_y - 42}" fill="#91a4bd" font-family="Inter, Arial, sans-serif" font-size="15">{objective_number(max_extent, objective_unit, 1)} {effect_unit}</text>',
    ]

    for index, row in enumerate(top_rows):
        y = chart_y + index * row_h
        bar_w = max(2.0, (row.spread / max_extent) * axis_w)
        ci_low_x = chart_x + (row.ci_low / max_extent) * axis_w
        ci_high_x = chart_x + (row.ci_high / max_extent) * axis_w
        bar_y = y + 18
        label_color = "#86efac" if row.label == "significant" else "#facc15"
        mean = f"{row.best_value_mean_acc * scale:.1f}%" if objective_unit == "fraction" else f"{row.best_value_mean_acc:g} units"
        value_note = f"best: {display_value(row.best_value)} ({mean})"
        parts.extend(
            [
                f'<text x="80" y="{y + 28}" fill="#f8fafc" font-family="Inter, Arial, sans-serif" font-size="23" font-weight="700">{svg_text(row.knob)}</text>',
                f'<text x="80" y="{y + 56}" fill="#91a4bd" font-family="Inter, Arial, sans-serif" font-size="16">{svg_text(value_note)}</text>',
                f'<rect x="{chart_x}" y="{bar_y}" width="{bar_w:.2f}" height="{bar_h}" rx="8" fill="url(#bar)"/>',
                f'<line x1="{ci_low_x:.2f}" y1="{bar_y + bar_h + 14}" x2="{ci_high_x:.2f}" y2="{bar_y + bar_h + 14}" stroke="#dbeafe" stroke-width="3" stroke-linecap="round"/>',
                f'<line x1="{ci_low_x:.2f}" y1="{bar_y + bar_h + 7}" x2="{ci_low_x:.2f}" y2="{bar_y + bar_h + 21}" stroke="#dbeafe" stroke-width="3"/>',
                f'<line x1="{ci_high_x:.2f}" y1="{bar_y + bar_h + 7}" x2="{ci_high_x:.2f}" y2="{bar_y + bar_h + 21}" stroke="#dbeafe" stroke-width="3"/>',
                f'<text x="{chart_x + axis_w + 24}" y="{y + 34}" fill="#e5f0ff" font-family="Inter, Arial, sans-serif" font-size="22" font-weight="700">{objective_number(row.spread, objective_unit, 1)} {effect_unit}</text>',
                f'<text x="{chart_x + axis_w + 24}" y="{y + 61}" fill="{label_color}" font-family="Inter, Arial, sans-serif" font-size="15" font-weight="700">{svg_text(row.label.upper())}</text>',
            ]
        )

    if not top_rows:
        parts.append(
            '<text x="80" y="220" fill="#f8fafc" font-family="Inter, Arial, sans-serif" font-size="24">No multi-value tuned variables found.</text>'
        )

    parts.append("</svg>")
    path.write_text("\n".join(parts) + "\n", encoding="utf-8")


def objective_display_units(objective_unit: str) -> tuple[float, str]:
    """Only an explicit fraction declaration authorizes percentage conversion."""
    if objective_unit == "fraction":
        return 100.0, "pp"
    if objective_unit == "native":
        return 1.0, "units"
    raise ValueError("objective_unit must be native or fraction")


def format_objective_delta(value: float | None, objective_unit: str) -> str:
    _, unit = objective_display_units(objective_unit)
    if value is None:
        return "n/a"
    sign = "+" if value >= 0 else ""
    return f"{sign}{objective_number(value, objective_unit)} {unit}"


def objective_number(value: float, objective_unit: str, decimals: int = 2) -> str:
    """Native scales can be arbitrarily small; decimal places would erase them."""
    scale, _ = objective_display_units(objective_unit)
    return f"{value * scale:.{decimals}f}" if objective_unit == "fraction" else f"{value:.6g}"


def format_pct(value: float | None) -> str:
    if value is None:
        return "n/a"
    sign = "+" if value >= 0 else ""
    return f"{sign}{value:.1f}%"


DEFAULT_SLICE_LABEL = 'this evaluation slice'

def build_video_card_payload(
    rows: list[KnobImportance],
    top_k: int,
    n_trials: int,
    objective: str,
    heldout: dict[str, Any] | None,
    slice_label: str = DEFAULT_SLICE_LABEL,
    skipped_non_completed: int = 0,
    alpha: float = DEFAULT_ALPHA,
    *,
    skipped_missing_objective: int = 0,
    objective_unit: str = "native",
) -> dict[str, Any]:
    heldout_objective_delta, heldout_cost_delta_pct = heldout_card_metrics(
        heldout, objective
    )
    # Per-knob fields carry the knob's OWN measured effect, never the run-level
    # heldout delta — copying the whole-run gain onto every top knob overclaims
    # per-knob attribution. The run-level delta stays a single card-level field.
    top_variables: list[dict[str, Any]] = []
    for row in rows[:top_k]:
        top_variables.append(
            {
                "knob": row.knob,
                "best_value": json_knob_value(row.best_value),
                "objective_spread": row.spread,
                "cost_delta_pct": round_float_or_none(row.cost_effect_pct),
                "label": row.label,
                "p_value": row.p_value,
                "p_adjusted": row.p_adjusted,
                "family_size": row.family_size,
                "inference_status": row.inference_status,
                "sampling_design": row.sampling_design,
            }
        )

    objective_display_units(objective_unit)

    has_heldout = heldout_objective_delta is not None or heldout_cost_delta_pct is not None
    if has_heldout:
        delta_clause = (
            f"heldout optimized-vs-baseline {format_objective_delta(heldout_objective_delta, objective_unit)}, "
            f"{format_pct(heldout_cost_delta_pct)} cost"
        )
    else:
        delta_clause = (
            "card deltas use optimization-slice spread and best-vs-worst cost"
        )

    if not top_variables:
        # all([]) is True: without this branch an empty ranking would read as a
        # weak "directional only" result instead of "nothing could be ranked".
        caption = (
            f"On {slice_label}, in this run: no tuned variable could be ranked "
            "(no multi-value tuned variables were available to rank)"
            + (f"; run-level {delta_clause}" if has_heldout else "")
            + "."
        )
    else:
        label_clause = (
            "directional only"
            if all(row.label == "directional" for row in rows[:top_k])
            else "mixed confidence"
        )
        caption = (
            f"On {slice_label}, in this run: "
            f"{label_clause}; {delta_clause}. "
            "Per-knob deltas are that knob's own effect; the heldout delta is "
            "run-level. Variable ranking is observational, not a causal proof."
        )
    payload = {
        "top_variables": top_variables,
        "n_trials": n_trials,
        "skipped_non_completed": skipped_non_completed,
        "skipped_missing_objective": skipped_missing_objective,
        "alpha": alpha,
        "objective": objective,
        "objective_unit": objective_unit,
        "heldout_objective_delta": heldout_objective_delta,
        "heldout_cost_delta_pct": round_float_or_none(heldout_cost_delta_pct),
        "caption": caption,
    }
    return payload


def write_video_card_json(
    path: Path,
    rows: list[KnobImportance],
    top_k: int,
    n_trials: int,
    objective: str,
    heldout: dict[str, Any] | None,
    slice_label: str = DEFAULT_SLICE_LABEL,
    skipped_non_completed: int = 0,
    alpha: float = DEFAULT_ALPHA,
    *,
    skipped_missing_objective: int = 0,
    objective_unit: str = "native",
) -> dict[str, Any]:
    payload = build_video_card_payload(
        rows,
        top_k,
        n_trials,
        objective,
        heldout,
        slice_label,
        skipped_non_completed,
        alpha,
        skipped_missing_objective=skipped_missing_objective,
        objective_unit=objective_unit,
    )
    # Strict JSON: a non-finite value raises before the file is opened.
    path.write_text(strict_json_text(payload, path.name) + "\n", encoding="utf-8")
    return payload


def write_insights_md(
    path: Path,
    rows: list[KnobImportance],
    n_trials: int,
    objective: str,
    confidence: float,
    heldout: dict[str, Any] | None,
    sdk_note: str,
    slice_label: str = DEFAULT_SLICE_LABEL,
    skipped_non_completed: int = 0,
    alpha: float = DEFAULT_ALPHA,
    sdk_payload: dict[str, Any] | None = None,
    *,
    skipped_missing_objective: int = 0,
    nonfinite_trials: int = 0,
    nonfinite_knobs: Sequence[str] = (),
    nonfinite_collisions: Sequence[str] = (),
    nonfinite_has_nan: bool = False,
    objective_unit: str = "native",
) -> None:
    heldout_objective_delta, heldout_cost_delta_pct = heldout_card_metrics(
        heldout, objective
    )
    lines = [
        "# Tuned Variable Associations",
        "",
        f"On {slice_label}, in this run, {len(rows)} tuned variables had at least two observed values across {n_trials} trials.",
        "",
    ]
    lines += _skipped_trial_lines(
        skipped_non_completed, skipped_missing_objective, n_trials, objective
    )
    if nonfinite_trials:
        paragraph = _nonfinite_paragraph(
            nonfinite_trials, nonfinite_knobs, nonfinite_collisions, nonfinite_has_nan
        )
        lines.extend([paragraph, ""])
    lines += [
        f"Honesty rule: `significant` requires randomized assignment with each knob assigned independently of the others, at least 20 observations for that knob and 5 per observed value, adequate permutation resolution, and a Holm-adjusted p-value below alpha={alpha:g}. Adaptive or unknown sampling stays `directional` because label exchangeability is not established, and so does a knob whose values were assigned together with another knob's (`knobs_not_independent`). The bootstrap CI is a scale annotation, not the significance test.",
        "",
    ]
    if heldout_objective_delta is not None or heldout_cost_delta_pct is not None:
        lines.extend(
            [
                f"Heldout optimized-vs-baseline context: {format_objective_delta(heldout_objective_delta, objective_unit)} {objective}, {format_pct(heldout_cost_delta_pct)} cost.",
                "",
            ]
        )
    lines += _resolution_lines(rows, alpha)
    lines.extend(["## Ranking", ""])
    lines += _ranking_lines(rows, confidence, objective, objective_unit)
    lines.extend(
        [
            "",
            "## Method Note",
            "",
            "The primary ranking uses per-value mean objective spread, with variance-decomposition share reported as a companion statistic. Bootstrap intervals resample trials with replacement using seed 55.",
            "",
            sdk_note,
            "",
        ]
    )
    lines += _sdk_table_lines(sdk_payload)
    path.write_text("\n".join(lines), encoding="utf-8")


def _skipped_trial_lines(
    skipped_non_completed: int, skipped_missing_objective: int, n_trials: int, objective: str
) -> list[str]:
    """One paragraph per kind of skipped trial, when any were skipped."""
    lines: list[str] = []
    if skipped_non_completed:
        lines.extend(
            [
                f"{skipped_non_completed} non-completed trial(s) (failed, pruned or cancelled) were skipped: they carry no measured {objective}.",
                "",
            ]
        )
    if skipped_missing_objective:
        lines.extend(
            [
                f"{skipped_missing_objective} completed or status-unspecified trial(s) were skipped because they carry no value for {objective}; the ranking rests on the remaining {n_trials} measured trial(s).",
                "",
            ]
        )
    return lines


def _nonfinite_paragraph(
    nonfinite_trials: int,
    nonfinite_knobs: Sequence[str],
    nonfinite_collisions: Sequence[str],
    nonfinite_has_nan: bool,
) -> str:
    """How NaN/Infinity knob values are spelled, grouped and kept apart."""
    knob_list = ", ".join(f"`{knob}`" for knob in nonfinite_knobs)
    paragraph = (
        f"{nonfinite_trials} measured trial(s) carry a NaN or Infinity knob value ({knob_list}); "
        'wherever such a value appears in JSON outputs, it is written as the string "NaN", '
        '"Infinity" or "-Infinity".'
    )
    if nonfinite_has_nan:
        paragraph += (
            " Every NaN value is grouped as one value; if NaN marks a knob that does not apply "
            "to a trial, omit the key instead — each knob is ranked over the trials that carry it."
        )
    for knob in nonfinite_collisions:
        paragraph += (
            f" On `{knob}`, a number and a string share one spelling in the outputs; "
            "they are ranked as separate values."
        )
    return paragraph


def _resolution_lines(rows: list[KnobImportance], alpha: float) -> list[str]:
    """The rerun advice when the permutation draws cannot resolve the family."""
    short = [row for row in rows if row.inference_status == "insufficient_permutation_resolution"]
    if not short:
        return []
    needed = math.ceil(PERMUTATION_RESOLUTION_MULTIPLIER * short[0].family_size / alpha)
    return [
        f"Permutation resolution is too low for {short[0].family_size} eligible knobs at alpha={alpha:g}: rerun with `--bootstrap-draws {needed}` or more (draws + 1 must be at least 10 x knobs / alpha).",
        "",
    ]


def _ranking_lines(
    rows: list[KnobImportance], confidence: float, objective: str, objective_unit: str = "native"
) -> list[str]:
    """One numbered line per ranked knob, or the no-ranking line."""
    _, effect_unit = objective_display_units(objective_unit)
    if not rows:
        return ["No multi-value tuned variables were available to rank."]
    lines: list[str] = []
    for index, row in enumerate(rows, 1):
        mean = f"{row.best_value_mean_acc:.3f}" if objective_unit == "fraction" else f"{row.best_value_mean_acc:.6g}"
        cost_clause = (
            "cost unavailable"
            if row.cost_effect is None
            else f"cost effect vs worst value {row.cost_effect:+.6f}"
        )
        lines.append(
            f"{index}. `{row.knob}`: {objective_number(row.spread, objective_unit)} {effect_unit} spread, "
            f"variance share {row.variance_share:.3f}, "
            f"{int(confidence * 100)}% CI [{objective_number(row.ci_low, objective_unit)}, {objective_number(row.ci_high, objective_unit)}] {effect_unit}, "
            f"raw p={row.p_value:.6g}, Holm-adjusted p={row.p_adjusted:.6g} "
            f"across {row.family_size} eligible knobs, `{row.label}` "
            f"(`{row.inference_status}`). Best observed value: `{display_value(row.best_value)}` "
            f"({mean} mean {objective}); {cost_clause}."
        )
    return lines


def _sdk_table_lines(sdk_payload: dict[str, Any] | None) -> list[str]:
    """The SDK cross-check table, when the SDK produced one."""
    if not sdk_payload:
        return []
    lines = [
        "## SDK cross-check",
        "",
        "Traigent SDK `ParameterImportanceAnalyzer` variance-based output (also in `sdk_cross_check.json`); it does not change the ranking or labels above.",
        "",
        "| knob | importance_score | confidence_interval | sample_size |",
        "| --- | --- | --- | --- |",
    ]
    for name, result in sdk_payload.items():
        interval = result["confidence_interval"]
        shown = (
            "not reported"
            if interval is None
            else f"[{interval[0]:.6g}, {interval[1]:.6g}]"
        )
        lines.append(
            f"| `{name}` | {result['importance_score']:.6g} | {shown} | {result['sample_size']} |"
        )
    lines.append("")
    return lines


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Rank tuned variables by observed optimization importance and emit a video-card SVG."
    )
    parser.add_argument("--trials", required=True, type=Path, help="Trials JSONL path")
    parser.add_argument(
        "--config-space", type=Path, help="Optional config_space JSON path"
    )
    parser.add_argument(
        "--heldout", type=Path, help="Optional heldout report JSON path"
    )
    parser.add_argument(
        "--objective", default="accuracy", help="Objective field to maximize"
    )
    parser.add_argument("--objective-unit", choices=("native", "fraction"), default="native",
                        help="Metric units: native by default; fraction explicitly enables percentages")
    parser.add_argument(
        "--top-k", type=int, default=4, help="Number of variables on the 1280x720 SVG/card (1–5)"
    )
    parser.add_argument(
        "--confidence",
        type=float,
        default=0.9,
        help="Bootstrap CI confidence (display only; does not affect significance)",
    )
    parser.add_argument(
        "--alpha",
        type=float,
        default=DEFAULT_ALPHA,
        help=(
            "Family-wise significance level for the Holm-adjusted permutation test; "
            f"default {DEFAULT_ALPHA}, must satisfy 0 < alpha <= {MAX_ALPHA}"
        ),
    )
    parser.add_argument(
        "--output-dir", required=True, type=Path, help="Directory for artifacts"
    )
    parser.add_argument(
        "--slice-label",
        default=DEFAULT_SLICE_LABEL,
        help="Human label for the eval slice used in captions, e.g. 'this HotpotQA slice'",
    )
    parser.add_argument(
        "--bootstrap-draws",
        type=int,
        default=DEFAULT_BOOTSTRAP_DRAWS,
        help=(
            "Bootstrap and permutation draws per knob; default 2000. A significant "
            "label needs draws + 1 >= 10 * eligible knobs / alpha"
        ),
    )
    parser.add_argument(
        "--sampling-design",
        choices=("randomized", "adaptive", "unknown"),
        default="unknown",
        help=(
            "How knob values were assigned. Only randomized establishes the "
            "exchangeability needed for statistically significant labels; default unknown"
        ),
    )
    return parser.parse_args()


def validate_args(args: argparse.Namespace) -> None:
    if not 0.0 < args.confidence < 1.0:
        raise ValueError("--confidence must be between 0 and 1")
    if not 0.0 < args.alpha <= MAX_ALPHA:
        raise ValueError(f"--alpha must satisfy 0 < alpha <= {MAX_ALPHA}")
    if not 1 <= args.top_k <= 5:
        raise ValueError("--top-k must be between 1 and 5 for the 1280x720 card; the full ranking remains in importance.json and insights.md")
    if args.bootstrap_draws < 1:
        raise ValueError("--bootstrap-draws must be at least 1")


def main() -> int:
    args = parse_args()
    validate_args(args)
    args.output_dir.mkdir(parents=True, exist_ok=True)

    trials, skipped_non_completed, skipped_missing_objective = (
        _read_trial_file_with_counts(args.trials, args.objective)
    )
    nonfinite_trials, nonfinite_knobs, nonfinite_collisions, nonfinite_has_nan = (
        nonfinite_knob_summary(trials)
    )
    config_space = read_config_space(args.config_space)
    heldout = read_heldout(args.heldout)
    rows = analyze_importance(
        trials=trials,
        config_space=config_space,
        confidence=args.confidence,
        bootstrap_draws=args.bootstrap_draws,
        sampling_design=args.sampling_design,
        alpha=args.alpha,
    )
    sdk_note, sdk_payload = attempt_sdk_importance(trials, args.objective)

    # Check every JSON output before the first file is written, so a non-finite
    # derived number leaves the previous run's report whole. The writers below
    # then write in place, as before.
    card_payload = build_video_card_payload(
        rows,
        args.top_k,
        len(trials),
        args.objective,
        heldout,
        args.slice_label,
        skipped_non_completed,
        args.alpha,
        skipped_missing_objective=skipped_missing_objective,
        objective_unit=args.objective_unit,
    )
    try:
        strict_json_text(build_importance_payload(rows), "importance.json")
        strict_json_text(
            build_sdk_cross_check_payload(sdk_note, sdk_payload), "sdk_cross_check.json"
        )
        strict_json_text(card_payload, "video_card.json")
        card_text = strict_json_text(card_payload, "stdout card")
    except ValueError as exc:
        raise ValueError(
            f"{exc}. No report file in {args.output_dir} was written or replaced."
        ) from exc

    write_importance_json(args.output_dir / "importance.json", rows)
    write_sdk_cross_check_json(
        args.output_dir / "sdk_cross_check.json", sdk_note, sdk_payload
    )
    write_importance_csv(args.output_dir / "importance.csv", rows)
    write_svg(
        args.output_dir / "significant_variables.svg",
        rows=rows,
        top_k=args.top_k,
        n_trials=len(trials),
        objective=args.objective,
        alpha=args.alpha,
        objective_unit=args.objective_unit,
    )
    write_insights_md(
        args.output_dir / "insights.md",
        rows=rows,
        n_trials=len(trials),
        objective=args.objective,
        confidence=args.confidence,
        heldout=heldout,
        sdk_note=sdk_note,
        slice_label=args.slice_label,
        skipped_non_completed=skipped_non_completed,
        alpha=args.alpha,
        sdk_payload=sdk_payload,
        skipped_missing_objective=skipped_missing_objective,
        objective_unit=args.objective_unit,
        nonfinite_trials=nonfinite_trials,
        nonfinite_knobs=nonfinite_knobs,
        nonfinite_collisions=nonfinite_collisions,
        nonfinite_has_nan=nonfinite_has_nan,
    )
    write_video_card_json(
        args.output_dir / "video_card.json",
        rows=rows,
        top_k=args.top_k,
        n_trials=len(trials),
        objective=args.objective,
        heldout=heldout,
        slice_label=args.slice_label,
        skipped_non_completed=skipped_non_completed,
        alpha=args.alpha,
        skipped_missing_objective=skipped_missing_objective,
        objective_unit=args.objective_unit,
    )

    if skipped_non_completed:
        print(f"skipped {skipped_non_completed} non-completed trial(s)")
    if skipped_missing_objective:
        print(
            f"skipped {skipped_missing_objective} completed or status-unspecified "
            f"trial(s) with no value for objective '{args.objective}'"
        )
    if nonfinite_trials:
        print(
            f"{nonfinite_trials} measured trial(s) carry a NaN or Infinity knob value "
            f"({', '.join(nonfinite_knobs)}); wherever such a value appears in JSON "
            'outputs, it is written as the string "NaN", "Infinity" or "-Infinity"'
        )
    for knob in nonfinite_collisions:
        print(
            f"knob '{knob}': a number and a string share one spelling in the outputs; "
            "they are ranked as separate values"
        )
    print(f"Wrote {len(rows)} ranked tuned variables to {args.output_dir}")
    if rows:
        for index, row in enumerate(rows[: args.top_k], 1):
            print(
                f"{index}. {row.knob}: spread={row.spread:.6f}, "
                f"variance_share={row.variance_share:.6f}, "
                f"ci=[{row.ci_low:.6f}, {row.ci_high:.6f}], "
                f"raw_p={row.p_value:.6g}, adjusted_p={row.p_adjusted:.6g}, "
                f"family={row.family_size}, status={row.inference_status}, "
                f"label={row.label}, best={display_value(row.best_value)}"
            )
    print(card_text)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        raise SystemExit(2) from None
