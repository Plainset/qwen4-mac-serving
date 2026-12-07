"""Evaluate paired agent-feel results."""

import argparse
from collections import Counter
import json
import math
from pathlib import Path


WALL_REDUCTION = 0.15
FAILURE_REDUCTION = 0.50


def paired_rows(result):
    tasks = result["task_order"]
    arms = result["arm_order"]
    if not tasks or len(tasks) != len(set(tasks)) or len(arms) != len(set(arms)) or "A" not in arms:
        raise ValueError("expected unique tasks and arms with baseline A")
    rows = {}
    for row in result["rows"]:
        key = row["task_id"], row["arm"]
        if key in rows or key[0] not in tasks or key[1] not in arms:
            raise ValueError(f"duplicate or unexpected row {key}")
        if type(row["passed"]) is not bool or not math.isfinite(row["wall_seconds"]) or row["wall_seconds"] <= 0:
            raise ValueError(f"invalid pass or wall time in {key}")
        rows[key] = row
    missing = [(task, arm) for task in tasks for arm in arms if (task, arm) not in rows]
    if missing:
        raise ValueError(f"incomplete matrix, missing {missing}")
    return rows


TIMEOUT_AS_FAILURE = False


def _blocking(error):
    """A request timeout is an unbounded generation (runaway turn) when --timeout-as-failure is
    set: the row is already a fail, so it no longer blocks the decision as a harness error."""
    if not error:
        return False
    return not (TIMEOUT_AS_FAILURE and "TimeoutError" in str(error))


def compare(rows, tasks, baseline, candidate):
    breakdown = []
    for task in tasks:
        a, b = rows[task, baseline], rows[task, candidate]
        new_kinds = Counter(b["retry_loop_kinds"]) - Counter(a["retry_loop_kinds"])
        breakdown.append({
            "task_id": task, "baseline_passed": a["passed"], "candidate_passed": b["passed"],
            "regression": a["passed"] and not b["passed"],
            "baseline_wall_seconds": a["wall_seconds"], "candidate_wall_seconds": b["wall_seconds"],
            "baseline_cap_or_repetition": a["cap_or_repetition_turns"],
            "candidate_cap_or_repetition": b["cap_or_repetition_turns"],
            "baseline_retry_loops": a["retry_loops"], "candidate_retry_loops": b["retry_loops"],
            "new_retry_loops": max(sum(new_kinds.values()), b["retry_loops"] - a["retry_loops"]),
            "new_retry_loop_kinds": dict(new_kinds),
            "baseline_harness_error": a["harness_error"], "candidate_harness_error": b["harness_error"],
        })

    def total(key):
        return sum(row[key] for row in breakdown)

    base_pass, trial_pass = total("baseline_passed"), total("candidate_passed")
    base_fail, trial_fail = total("baseline_cap_or_repetition"), total("candidate_cap_or_repetition")
    base_time, trial_time = total("baseline_wall_seconds"), total("candidate_wall_seconds")
    wall_reduction = 1 - trial_time / base_time
    failure_reduction = (1 - trial_fail / base_fail) if base_fail else None
    reasons = []
    if trial_pass < base_pass or total("regression"):
        reasons.append("pass regression")
    if total("new_retry_loops"):
        reasons.append("new retry loops")
    if trial_time > base_time * (1 - WALL_REDUCTION) and (
        failure_reduction is None or failure_reduction < FAILURE_REDUCTION
    ):
        reasons.append("insufficient improvement")
    if any(_blocking(row["baseline_harness_error"]) or _blocking(row["candidate_harness_error"])
           for row in breakdown):
        reasons.append("harness error")
    return {
        "baseline": baseline, "candidate": candidate, "decision": "REVERT" if reasons else "KEEP",
        "reasons": reasons, "baseline_pass_rate": base_pass / len(tasks),
        "candidate_pass_rate": trial_pass / len(tasks), "wall_reduction": wall_reduction,
        "cap_or_repetition_reduction": failure_reduction, "tasks": breakdown,
    }


def arm_summary(rows, tasks, arm):
    """Per-arm view of whether the thinking cap helps or cuts useful reasoning."""
    picked = [rows[task, arm] for task in tasks]
    budget_turns = sum(row.get("thinking_budget_turns", 0) for row in picked)
    triggered = sum(row.get("thinking_budget_near_turns", 0) for row in picked)
    return {
        "pass_rate": sum(row["passed"] for row in picked) / len(picked),
        "retry_loops": sum(row["retry_loops"] for row in picked),
        "turns": sum(row.get("turns", 0) for row in picked),
        "thinking_budget": sorted({row.get("thinking_budget_value") for row in picked} - {None}),
        "thinking_budget_turns": budget_turns,
        "thinking_budget_triggered_turns": triggered,
        "thinking_budget_trigger_rate": triggered / budget_turns if budget_turns else None,
        "think_cap_turns": sum(row.get("think_cap_turns", 0) for row in picked),
        "tasks_with_budget_trigger_and_fail": sum(
            1 for row in picked if row.get("thinking_budget_near_turns", 0) and not row["passed"]),
    }


def evaluate(result):
    rows = paired_rows(result)
    tasks = result["task_order"]
    arms = result["arm_order"]
    comparisons = {arm: compare(rows, tasks, "A", arm) for arm in arms if arm != "A"}
    bundles = {arm for arm in ("B", "C") if arm in comparisons}
    levers = [arm for arm in arms if arm != "A" and arm not in bundles
              and comparisons[arm]["decision"] == "KEEP"]
    keep = [arm for arm in arms if arm in bundles and comparisons[arm]["decision"] == "KEEP"]
    if not comparisons:
        raise ValueError("expected at least one candidate arm")
    return {
        "decision": "KEEP" if keep else "PARTIAL KEEP" if levers else "REVERT",
        "dry_run": result["dry_run"],
        "keep_arms": keep, "individually_qualified_levers": levers,
        "arm_summary": {arm: arm_summary(rows, tasks, arm) for arm in arms},
        "comparisons": comparisons,
        "prompt_on_tuned": compare(rows, tasks, "B", "C") if {"B", "C"} <= bundles else None,
        "main_cap_2048_vs_8192": (compare(rows, tasks, "B", "B-main2048")
                                  if {"B", "B-main2048"} <= set(arms) else None),
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("results", type=Path)
    parser.add_argument("--timeout-as-failure", action="store_true",
                        help="count request timeouts as task failures (runaway turns), not harness errors")
    args = parser.parse_args(argv)
    global TIMEOUT_AS_FAILURE
    TIMEOUT_AS_FAILURE = args.timeout_as_failure
    try:
        decision = evaluate(json.loads(args.results.read_text()))
    except (OSError, ValueError, KeyError, TypeError) as exc:
        parser.error(str(exc))
    print(json.dumps(decision, indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
