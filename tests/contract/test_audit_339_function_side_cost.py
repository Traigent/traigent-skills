"""Function-side cost reporting must reach `results.total_cost`.

Runs the optimize-run `traigent.with_usage` snippet, its tuple form, and the
structural-spine form (custom accuracy metric, scored as the docs say) on the
installed SDK. Each must report per-example cost x dataset size. Also keeps the
Python skills from teaching reserved cost keys in the function's metrics.
"""
from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

import pytest
from packaging.version import Version

from .extract import _iter_fenced_blocks
from .test_runnable_snippets import _offline_mock_env


ROOT = Path(__file__).resolve().parents[2]
RUN_SKILL = ROOT / "skills" / "traigent-optimize-run" / "SKILL.md"
SPINE = (
    ROOT / "skills" / "traigent-optimize-config-space" / "references" / "structural-spine.md"
)
MOCK_MODE = ROOT / "skills" / "traigent-debugging" / "references" / "mock-mode.md"
RECIPE = ROOT / "skills" / "traigent-boost-agent" / "references" / "instrument-recipe.md"
QUICKSTART = ROOT / "skills" / "traigent-setup-quickstart" / "SKILL.md"
COMPOSITE = ROOT / "skills" / "traigent-optimize-composite-knobs" / "SKILL.md"
EVAL_BUILD = ROOT / "skills" / "traigent-eval-build" / "SKILL.md"
# What every page tells a custom scorer to read when the agent returns `with_usage(...)`.
DOCUMENTED_SCORER_VALUE = (
    'output["text"] if isinstance(output, dict) and "__traigent_meta__" in output else output'
)
# The last release that hands scorers the wrapper dict (Traigent/Traigent#2870).
LAST_SDK_WITH_WRAPPER = "0.37.2"
# Earlier releases raise TypeError when `with_usage(...)` gets an answer that is not text.
FIRST_SDK_WITH_DICT_ANSWERS = "0.31.0"
DATASET = (
    '{"input": {"question": "What is 2+2?"}, "output": "4"}\n'
    '{"input": {"question": "Capital of France?"}, "output": "Paris"}\n'
    '{"input": {"question": "Color of the sky?"}, "output": "blue"}\n'
)

DRIVER = r'''
import json
import traigent
import traigent.testing

traigent.testing.enable_mock_mode_for_quickstart()
import snippet

out = {}
r = snippet.answer.optimize_sync(max_trials=1, algorithm="grid")
out["documented"] = {"total_cost": r.total_cost, "trial_cost": r.trials[0].metrics.get("cost"),
                     "accuracy": r.trials[0].metrics.get("accuracy")}


@traigent.optimize(eval_dataset="qa_test.jsonl", objectives=["accuracy", "cost"], offline=True,
                   configuration_space={"prompt_style": ["short"]})
def tuple_form(question: str):
    traigent.get_config()
    return traigent.with_usage("4", total_cost=0.01), {"latency_ms": 5.0}


r = tuple_form.optimize_sync(max_trials=1, algorithm="grid")
out["tuple"] = {"total_cost": r.total_cost, "latency_ms": r.trials[0].metrics.get("latency_ms"),
                "accuracy": r.trials[0].metrics.get("accuracy")}


spine_received = []


def accuracy_metric(output, expected, **kwargs):
    spine_received.append(type(output).__name__)
    text = DOCUMENTED_SCORER_VALUE
    return 0.9 if text == expected else 0.0   # 0.9, not 1.0: tells it apart from built-in


@traigent.optimize(eval_dataset="qa_test.jsonl", objectives=["accuracy", "cost"], offline=True,
                   configuration_space={"prompt_style": ["short"]},
                   metric_functions={"accuracy": accuracy_metric})
def spine_form(question: str):
    traigent.get_config()
    return traigent.with_usage("4", total_cost=0.01)


def dict_answer(answer, kind):
    received = []

    def score(output, expected, **kwargs):
        received.append(type(output).__name__ + ("*" if "__traigent_meta__" in output else ""))
        value = DOCUMENTED_SCORER_VALUE
        return 1.0 if value == answer else 0.0

    scorer = {"scoring_function": score} if kind == "scoring" else {"metric_functions": {"accuracy": score}}

    @traigent.optimize(eval_dataset="qa_test.jsonl", objectives=["accuracy", "cost"], offline=True,
                       configuration_space={"prompt_style": ["short"]}, **scorer)
    def agent(question: str):
        traigent.get_config()
        return traigent.with_usage(answer, total_cost=0.01)

    metrics = agent.optimize_sync(max_trials=1, algorithm="grid").trials[0].metrics
    return [metrics.get("accuracy"), sorted(set(received))]


out["answers"] = [
    dict_answer(answer, kind)
    for answer in ["4"] + DICT_ANSWERS
    for kind in ("scoring", "metric")
]
r = spine_form.optimize_sync(max_trials=1, algorithm="grid")
out["spine"] = {"total_cost": r.total_cost, "accuracy": r.trials[0].metrics.get("accuracy"),
                "received": sorted(set(spine_received))}
out["outside"] = snippet.call_my_endpoint("q", "short")[0] == traigent.with_usage("4", total_cost=0.01)
print("PROBE_JSON=" + json.dumps(out))
'''.replace("DOCUMENTED_SCORER_VALUE", DOCUMENTED_SCORER_VALUE)

CAP_DRIVER = r'''
import json
import traigent
import traigent.testing

traigent.testing.enable_mock_mode_for_quickstart()


@traigent.optimize(eval_dataset="qa_test.jsonl", objectives=["accuracy", "cost"], offline=True,
                   configuration_space={"prompt_style": ["a", "b", "c", "d", "e"]})
def answer(question: str):
    traigent.get_config()
    return traigent.with_usage("4", total_cost=0.01)


r = answer.optimize_sync(max_trials=5, algorithm="grid")
print("PROBE_JSON=" + json.dumps({"stop_reason": r.stop_reason, "trials": len(r.trials)}))
'''


def _with_usage_snippet() -> str:
    blocks = [
        block.text
        for block in _iter_fenced_blocks(RUN_SKILL.read_text(encoding="utf-8").splitlines())
        if block.language == "python" and "traigent.with_usage(" in block.text
    ]
    assert blocks, "optimize-run SKILL.md documents no traigent.with_usage snippet"
    return blocks[0]


def _run(tmp_path: Path, driver: str, extra_env: dict[str, str] | None = None) -> dict:
    (tmp_path / "qa_test.jsonl").write_text(DATASET, encoding="utf-8")
    (tmp_path / "driver.py").write_text(driver, encoding="utf-8")
    env = _offline_mock_env()
    env["HOME"] = str(tmp_path)
    env.update(extra_env or {})
    completed = subprocess.run(
        [sys.executable, "driver.py"], cwd=tmp_path, env=env, text=True,
        capture_output=True, timeout=180, check=False,
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr
    line = next(r for r in completed.stdout.splitlines() if r.startswith("PROBE_JSON="))
    return json.loads(line.split("=", 1)[1])


@pytest.fixture()
def sdk_027(sdk_version_label: str) -> None:
    if sdk_version_label != "develop" and Version(sdk_version_label) < Version("0.27.0"):
        pytest.skip("function-side cost behaviour verified on SDK 0.27.0+")


@pytest.mark.parametrize(
    "page",
    [RUN_SKILL, SPINE, MOCK_MODE, RECIPE, QUICKSTART, COMPOSITE, EVAL_BUILD],
    ids=lambda p: p.relative_to(ROOT / "skills").as_posix(),
)
def test_every_page_scores_the_value_that_works_on_each_sdk(page: Path) -> None:
    text = " ".join(page.read_text(encoding="utf-8").split())
    assert f"`{DOCUMENTED_SCORER_VALUE}`" in text
    assert f"SDK {LAST_SDK_WITH_WRAPPER} and earlier" in text
    # The bare form raises or scores 0.0 on an SDK that passes the plain text.
    assert '`output["text"]`' not in text


def test_documented_cost_forms_reach_results_total_cost(
    tmp_path: Path, sdk_027, sdk_version_label: str
) -> None:
    (tmp_path / "snippet.py").write_text(_with_usage_snippet(), encoding="utf-8")
    takes_dicts = sdk_version_label == "develop" or Version(sdk_version_label) >= Version(
        FIRST_SDK_WITH_DICT_ANSWERS
    )
    dict_answers = [{"category": "billing"}, {"text": "hi", "label": "x"}] if takes_dicts else []
    data = _run(tmp_path, DRIVER.replace("DICT_ANSWERS", repr(dict_answers)))
    expected_total = 0.01 * 3
    assert data["documented"]["total_cost"] == pytest.approx(expected_total)
    assert data["documented"]["trial_cost"] == pytest.approx(expected_total)
    assert data["documented"]["accuracy"] == pytest.approx(1 / 3)
    assert data["tuple"]["total_cost"] == pytest.approx(expected_total)
    assert data["tuple"]["latency_ms"] == pytest.approx(5.0)
    assert data["tuple"]["accuracy"] == pytest.approx(1 / 3)
    assert data["spine"]["total_cost"] == pytest.approx(expected_total)
    # The custom metric ran (0.9 per match, not the built-in 1.0) on the value this SDK
    # passes: the wrapper dict up to LAST_SDK_WITH_WRAPPER, the plain text after it.
    wrapped = sdk_version_label != "develop" and Version(sdk_version_label) <= Version(
        LAST_SDK_WITH_WRAPPER
    )
    assert data["spine"]["received"] == (["dict"] if wrapped else ["str"]), (
        "the SDK changed what a custom scorer receives; update the pages above"
    )
    assert data["spine"]["accuracy"] == pytest.approx(0.9 / 3)
    # The documented form is right for text and for answers that are dicts themselves, and
    # `scoring_function` receives the same value as `metric_functions`.
    types = ["str"] * 2 + ["dict"] * 2 * len(dict_answers)
    expected = ["dict*"] * len(types) if wrapped else types
    assert data["answers"] == [[1.0, [received]] for received in expected]
    # Outside an optimization run `with_usage` hands back the plain text.
    assert data["outside"] is True


def test_function_side_cost_reaches_the_cost_cap(tmp_path: Path, sdk_027) -> None:
    # SDK develop (#2498) declines a non-interactive run up front when its dataset-sampled
    # pre-run estimate (which cannot see function-side cost) exceeds the limit. The
    # approval acknowledges only that estimate; the runtime cap this test pins still stops
    # the run on the cost the function reports.
    data = _run(
        tmp_path, CAP_DRIVER,
        {"TRAIGENT_RUN_COST_LIMIT": "0.05", "TRAIGENT_COST_APPROVED": "true"},
    )
    assert data["stop_reason"] == "cost_limit"
    assert data["trials"] < 5


def test_python_skills_do_not_teach_reserved_cost_keys() -> None:
    run_text = RUN_SKILL.read_text(encoding="utf-8")
    assert "per-trial metrics using `total_cost`, `cost`" not in run_text
    spine_text = SPINE.read_text(encoding="utf-8")
    assert '"cost": cost_metric' not in spine_text
    assert "traigent.with_usage(answer, total_cost=" in spine_text


def test_quickstart_dry_run_scores_with_the_documented_form(tmp_path):
    """The dry-run template wraps the agent in with_usage, so its scorer needs the form too."""
    pytest.importorskip("openai")
    blocks = re.findall(r"```python\n(# dry_run\.py.*?)```", QUICKSTART.read_text("utf-8"), re.S)
    assert len(blocks) == 1
    call = "print(agent.answer.optimize_sync(max_trials=2).best_config)"
    assert call in blocks[0]
    scores = (
        "result = agent.answer.optimize_sync(max_trials=2)\n"
        "print('scores', [trial.metrics['accuracy'] for trial in result.trials])"
    )
    (tmp_path / "dry_run.py").write_text(blocks[0].replace(call, scores))
    (tmp_path / "qa.jsonl").write_text('{"input": {"question": "q"}, "output": "canned reply"}\n')
    (tmp_path / "agent.py").write_text(
        "import openai, traigent\n"
        "def score(output, expected, **_):\n"
        f"    text = {DOCUMENTED_SCORER_VALUE}\n"
        "    return float(text.strip() == expected)\n"
        '@traigent.optimize(eval_dataset="qa.jsonl", objectives=["accuracy"],\n'
        '                   scoring_function=score, configuration_space={"style": ["a", "b"]})\n'
        "def answer(question):\n"
        "    traigent.get_config()\n"
        "    client = openai.OpenAI()\n"
        "    return client.chat.completions.create(model='m').choices[0].message.content\n"
    )
    run = subprocess.run(
        [sys.executable, "dry_run.py"],
        cwd=tmp_path,
        env={**_offline_mock_env(), "HOME": str(tmp_path)},
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert run.returncode == 0, run.stderr[-2000:]
    assert "scores [1.0, 1.0]" in run.stdout, run.stdout[-500:] + run.stderr[-2000:]
