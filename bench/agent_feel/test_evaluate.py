import importlib.util

import pytest

from bench.agent_feel.evaluate import evaluate
from bench.swebench_pro_v2.runner import Usage

# run.py imports a task-suite package that is not distributed with this repository (see README).
# Tests that need run.py are skipped when it is absent.
requires_run_module = pytest.mark.skipif(
    importlib.util.find_spec("bench.internal_bench_v1") is None,
    reason="task-suite package not installed (not distributed)",
)


def matrix(*arms):
    return {
        "dry_run": False, "task_order": ["t1", "t2"], "arm_order": arms,
        "rows": [
            {"task_id": task, "arm": arm, "passed": True, "wall_seconds": 100,
             "retry_loops": 0, "retry_loop_kinds": {}, "cap_or_repetition_turns": 0,
             "harness_error": None}
            for arm in arms for task in ("t1", "t2")
        ],
    }


def row(result, task, arm, **overrides):
    return next(r for r in result["rows"] if (r["task_id"], r["arm"]) == (task, arm)).update(overrides)


def test_keep_at_exact_wall_threshold():
    results = matrix("A", "B")
    row(results, "t1", "B", wall_seconds=70)
    report = evaluate(results)
    assert report["decision"] == "KEEP"
    assert report["keep_arms"] == ["B"]


def test_sharp_failure_reduction_can_qualify_without_speedup():
    results = matrix("A", "B", "C")
    row(results, "t1", "A", cap_or_repetition_turns=4)
    row(results, "t1", "B", cap_or_repetition_turns=2, wall_seconds=150)
    row(results, "t1", "C", cap_or_repetition_turns=3)
    report = evaluate(results)
    assert report["keep_arms"] == ["B"]
    assert report["comparisons"]["C"]["decision"] == "REVERT"
    assert report["prompt_on_tuned"]["baseline"] == "B"


def test_pass_gain_on_one_task_cannot_hide_a_regression_on_another():
    results = matrix("A", "B")
    row(results, "t2", "A", passed=False)
    row(results, "t1", "B", passed=False, wall_seconds=50)
    report = evaluate(results)
    assert report["decision"] == "REVERT"
    assert report["comparisons"]["B"]["tasks"][0]["regression"] is True


def test_new_retry_kind_and_partial_keep():
    results = matrix("A", "B", "cap")
    row(results, "t1", "A", retry_loops=1, retry_loop_kinds={"run_tests": 1})
    row(results, "t1", "B", retry_loops=1, retry_loop_kinds={"repetition": 1}, wall_seconds=50)
    row(results, "t1", "cap", wall_seconds=50)
    report = evaluate(results)
    assert report["decision"] == "PARTIAL KEEP"
    assert report["comparisons"]["B"]["reasons"] == ["new retry loops"]
    assert report["individually_qualified_levers"] == ["cap"]


def test_reject_incomplete_pairs_and_flag_harness_errors():
    results = matrix("A", "B")
    row(results, "t1", "B", wall_seconds=50, harness_error="HTTP 503")
    assert evaluate(results)["comparisons"]["B"]["reasons"] == ["harness error"]
    results["rows"].pop()
    with pytest.raises(ValueError, match="incomplete matrix"):
        evaluate(results)


@requires_run_module
@pytest.mark.parametrize(("message", "reason", "inside_think"), [
    ({"content": "<think>unfinished"}, "length", True),
    ({"content": "<think>closed</think> answer"}, "length", False),
    ({"reasoning_content": "still thinking"}, "length", True),
    ({"reasoning_content": "thought", "content": "partial answer"}, "length", False),
    ({"reasoning_content": "finished"}, "stop", False),
])
def test_detect_length_stop_inside_thinking(message, reason, inside_think):
    from bench.agent_feel.run import turn_failures

    assert turn_failures(message, {"finish_reason": reason}, Usage())["think_cap"] is inside_think


@requires_run_module
def test_repetition_requires_four_nonoverlapping_eight_word_occurrences():
    from bench.agent_feel.run import repeated_ngrams

    phrase = "the same pattern of eight words keeps looping "
    assert repeated_ngrams(phrase * 4)
    assert not repeated_ngrams(phrase * 3)
    assert not repeated_ngrams("repeat " * 16)
