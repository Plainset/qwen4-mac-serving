"""Build the matched-v2 scoreboard from saved results and transcripts."""

from __future__ import annotations

import argparse
import json
from collections import Counter
from html import escape
from itertools import chain
from pathlib import Path
from typing import Iterator, Sequence

from .live_driver import (
    ARM_OPUS, ARM_QWEN, ARMS, DEFAULT_MANIFEST, DEFAULT_RESULTS,
    LENGTH_CONTINUE_PROMPT, RESULT_SCHEMA, read_real_manifest,
)

OUTPUT_DIR = DEFAULT_RESULTS.parent / "matched-v2.1"
DEFAULT_RUNS = {
    ARM_QWEN: [(OUTPUT_DIR / "qwen.jsonl", Path("/tmp/matched-v2.1-qwen"))],
    ARM_OPUS: [(OUTPUT_DIR / f"{half}.jsonl", Path(f"/tmp/matched-v2.1-{half}"))
               for half in ("opusA", "opusB")],
}
HEADER = "matched-v2.1 protocol; 12-task predetermined subset; not an official SWE-Bench score"
ARM_LABELS = {ARM_QWEN: "Qwen4", ARM_OPUS: "Opus 4.8"}
COHORTS = ("Overall", "HARD-51", "Standard")
PAIRED_VERDICTS = {
    (True, True): "both_pass", (True, False): "qwen_only",
    (False, True): "opus_only", (False, False): "both_fail",
}
BUDGET_STOPS = {"max_turns", "wall_limit", "output_limit"}
TRIAL_FIELDS = (
    "resolved", "failure_class", "stop_reason", "turns_used", "prompt_tokens",
    "completion_tokens", "reasoning_tokens", "agent_wall_s", "grade_wall_s",
)
Run = tuple[Path, Path]  # Results JSONL and the driver's work directory.


def _read_rows(path: Path) -> Iterator[tuple[str, dict]]:
    with path.open("rb") as handle:
        for number, line in enumerate(handle, 1):
            if not line.strip():
                continue
            source = f"{path}:{number}"
            try:
                row = json.loads(line)
            except ValueError as exc:
                if not line.endswith(b"\n"):
                    break  # The writer may still be appending the last row.
                raise ValueError(f"{source}: {exc}") from exc
            if not isinstance(row, dict):
                raise ValueError(f"{source}: expected a trial object")
            yield source, row


def _transcript_metrics(row: dict, work_dir: Path) -> tuple[int | None, dict[str, int] | None]:
    trial_dir = work_dir / row["arm"] / row["instance_id"]
    paths = chain((trial_dir / "transcript.json",), trial_dir.glob("previous-*/transcript.json"))
    for path in paths:
        try:
            transcript = json.loads(path.read_bytes())
        except (FileNotFoundError, ValueError):
            continue
        if not isinstance(transcript, dict) or transcript.get("record") != row:
            continue
        messages = transcript.get("messages")
        tools = transcript.get("tool_log")
        continuations = sum(
            isinstance(message, dict) and message.get("role") == "user"
            and message.get("content") == LENGTH_CONTINUE_PROMPT
            for message in messages
        ) if isinstance(messages, list) else None
        calls = Counter(
            entry["tool"] for entry in tools
            if isinstance(entry, dict) and isinstance(entry.get("tool"), str)
        ) if isinstance(tools, list) else None
        return continuations, dict(sorted(calls.items())) if calls is not None else None
    return None, None


def _verdict(row: dict, work_dir: Path) -> dict:
    continuations, tool_calls = _transcript_metrics(row, work_dir)
    verdict = {field: row.get(field) for field in TRIAL_FIELDS}
    verdict.update(
        budget_exhaustion=not row["resolved"] and row.get("stop_reason") in BUDGET_STOPS,
        length_continuations=continuations,
        tool_calls=tool_calls,
    )
    if row["arm"] == ARM_QWEN:
        verdict["qwen_decode_tok_s"] = row.get("avg_decode_tok_s")
    return verdict


def build_scoreboard(manifest: Path, runs: dict[str, Sequence[Run]]) -> dict:
    """Select the latest verdict in the supplied file order, then in row order."""
    tasks = read_real_manifest(manifest)
    if len(tasks) != 12 or sum(task["is_hard51"] for task in tasks) != 6:
        raise ValueError("expected 12 subset tasks with 6 HARD-51 tasks")
    task_by_id = {task["instance_id"]: task for task in tasks}
    latest = {}
    harness_failures = Counter()
    for arm in ARMS:
        for results, work_dir in runs.get(arm, ()):
            for source, row in _read_rows(results):
                if row.get("schema") != RESULT_SCHEMA or row.get("arm") != arm:
                    raise ValueError(f"{source}: expected a {RESULT_SCHEMA} row for {arm}")
                instance = row.get("instance_id")
                task = task_by_id.get(instance) if isinstance(instance, str) else None
                if task is None or row.get("is_hard51") is not task["is_hard51"]:
                    raise ValueError(f"{source}: task does not match the subset manifest: {instance!r}")
                failure = row.get("failure_class")
                if (failure not in ("none", "model_failure", "budget_exhausted", "harness_failure")
                        or row.get("resolved") is not (failure == "none")):
                    raise ValueError(f"{source}: inconsistent trial verdict")
                key = (instance, arm)
                if failure == "harness_failure":
                    harness_failures[key] += 1
                else:
                    latest[key] = (row, work_dir)

    pairs = dict.fromkeys((*PAIRED_VERDICTS.values(), "pending"), 0)
    task_scores = []
    for task in tasks:
        instance = task["instance_id"]
        arms = {}
        for arm in ARMS:
            key = (instance, arm)
            arms[arm] = {
                "verdict": _verdict(*latest[key]) if key in latest else None,
                "harness_failure_attempts": harness_failures[key],
            }
        verdicts = [arms[arm]["verdict"] for arm in ARMS]
        outcome = ("pending" if None in verdicts else
                   PAIRED_VERDICTS[tuple(verdict["resolved"] for verdict in verdicts)])
        pairs[outcome] += 1
        task_scores.append({"instance_id": instance, "is_hard51": task["is_hard51"],
                            "outcome": outcome, "arms": arms})

    def passes(selected: Sequence[dict], arm: str) -> int:
        return sum((task["arms"][arm]["verdict"] or {}).get("resolved", False) for task in selected)

    matched = [task for task in task_scores if task["outcome"] != "pending"]
    cohorts = dict(zip(COHORTS, (
        task_scores, [task for task in task_scores if task["is_hard51"]],
        [task for task in task_scores if not task["is_hard51"]],
    )))
    return {
        "schema": "swebench-pro-v2-matched-v2-scoreboard/v1",
        "header": HEADER,
        "matched_completed_scores": {
            arm: {"passed": passes(matched, arm), "completed": len(matched)} for arm in ARMS
        },
        "subset_scores": {
            arm: {cohort: {"passed": passes(selected, arm), "scheduled": len(selected)}
                  for cohort, selected in cohorts.items()} for arm in ARMS
        },
        "pair_outcomes": pairs,
        "harness_failure_attempts": {
            arm: sum(task["arms"][arm]["harness_failure_attempts"] for task in task_scores)
            for arm in ARMS
        },
        "tasks": task_scores,
    }


def _cell(value: object) -> str:
    if value is None:
        return "—"
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, dict):
        return ", ".join(f"{_cell(name)} × {count}" for name, count in value.items()) or "0"
    return escape(" ".join(str(value).splitlines())).replace("|", "&#124;")


def render_markdown(scoreboard: dict) -> str:
    lines = [f"# SWE-Bench Pro V2 · {scoreboard['header']}", ""]

    def table(*headers: str) -> None:
        lines.extend(("| " + " | ".join(headers) + " |", "| " + " | ".join(["---"] * len(headers)) + " |"))

    def row(*values: object) -> None:
        lines.append("| " + " | ".join(map(_cell, values)) + " |")

    def score(values: dict, denominator: str) -> str:
        return f"{values['passed']} / {values[denominator]}"

    table("Arm", "Passed / matched completed", *(f"{cohort} passed / scheduled" for cohort in COHORTS),
          "Harness failure attempts")
    for arm, label in ARM_LABELS.items():
        row(label, score(scoreboard["matched_completed_scores"][arm], "completed"),
            *(score(scoreboard["subset_scores"][arm][cohort], "scheduled") for cohort in COHORTS),
            scoreboard["harness_failure_attempts"][arm])

    lines.extend(("", "## Paired outcomes", ""))
    table(*scoreboard["pair_outcomes"])
    row(*scoreboard["pair_outcomes"].values())

    lines.extend(("", "## Task results", ""))
    table("Task", "Cohort", "Pair outcome", "Arm", "Harness failure attempts", "Resolved", "Failure class",
          "Stop reason", "Turns", "Prompt tokens", "Completion tokens", "Reasoning tokens", "Agent wall (s)",
          "Grade wall (s)", "Qwen decode tok/s", "Budget exhaustion", "Length continuations", "Tool calls")
    display_fields = (*TRIAL_FIELDS, "qwen_decode_tok_s", "budget_exhaustion", "length_continuations", "tool_calls")
    for task in scoreboard["tasks"]:
        for arm, label in ARM_LABELS.items():
            result = task["arms"][arm]
            verdict = result["verdict"] or {}
            row(task["instance_id"], "HARD-51" if task["is_hard51"] else "Standard", task["outcome"], label,
                result["harness_failure_attempts"], *(verdict.get(field) for field in display_fields))
    return "\n".join(lines) + "\n"


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path, default=DEFAULT_MANIFEST)
    parser.add_argument("--output-dir", type=Path, default=OUTPUT_DIR)
    for flag in ("--qwen-run", "--opus-run"):
        parser.add_argument(flag, type=Path, nargs=2, action="append", metavar=("JSONL", "WORK_DIR"),
                            help="replace this arm's default runs; repeat in oldest-first order")
    args = parser.parse_args(argv)
    runs = {ARM_QWEN: args.qwen_run or DEFAULT_RUNS[ARM_QWEN],
            ARM_OPUS: args.opus_run or DEFAULT_RUNS[ARM_OPUS]}
    json_path = args.output_dir / "scoreboard.json"
    md_path = args.output_dir / "scoreboard.md"
    try:
        inputs = {path.resolve() for arm_runs in runs.values() for path, _ in arm_runs}
        inputs.add(args.manifest.resolve())
        outputs = {json_path.resolve(), md_path.resolve()}
        if len(outputs) != 2 or inputs & outputs:
            raise ValueError("scoreboard paths must be distinct from each other and the inputs")
        scoreboard = build_scoreboard(args.manifest, runs)
        json_document = json.dumps(scoreboard, indent=2, allow_nan=False) + "\n"
        args.output_dir.mkdir(parents=True, exist_ok=True)
        json_path.write_text(json_document, encoding="utf-8")
        md_path.write_text(render_markdown(scoreboard), encoding="utf-8")
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
