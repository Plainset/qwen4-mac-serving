"""Offline tests for the live matched-v2 scoreboard."""

import json

import pytest

from bench.swebench_pro_v2 import live_driver as live
from bench.swebench_pro_v2 import report_matched_v2 as report
from bench.swebench_pro_v2.protocol import OPUS_MODEL_ID

QWEN, OPUS = live.ARMS


def trial(index, arm, failure="none", stop="model_finished"):
    task = live.read_real_manifest()[index]
    model = OPUS_MODEL_ID if arm == OPUS else "local/matched"
    return live.TrialRecord(
        instance_id=task["instance_id"], repo=task["repo"], is_hard51=task["is_hard51"], arm=arm,
        requested_model_id=model, verified_model_id=model, resolved=failure == "none",
        agent_wall_s=20.5, grade_wall_s=4.0, turns_used=3, prompt_tokens=100, cached_tokens=50,
        completion_tokens=30, reasoning_tokens=12, avg_decode_tok_s=40.5, patch_bytes=256,
        failure_class=failure, stop_reason=stop,
    ).to_json()


def write_run(base, name, *rows):
    results = base / f"{name}.jsonl"
    results.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    return results, base / name


def write_transcript(work_dir, record, *, archive=None, messages=(), tools=()):
    trial_dir = work_dir / record["arm"] / record["instance_id"]
    if archive:
        trial_dir /= f"previous-{archive}"
    trial_dir.mkdir(parents=True, exist_ok=True)
    path = trial_dir / "transcript.json"
    path.write_text(json.dumps({
        "record": record, "messages": list(messages),
        "tool_log": [{"tool": name, "arguments": {}, "output": ""} for name in tools],
        "provider_finish_reasons": [], "turn_usage": [], "protocol": {"name": "matched-v2"},
    }), encoding="utf-8")
    return path


def test_latest_verdicts_pair_across_files_and_count_harness_attempts(tmp_path):
    passing = trial(0, QWEN, stop="max_turns")
    stale = trial(0, QWEN, "model_failure")
    retry = trial(0, QWEN, "harness_failure", "wall_limit")
    qwen_first = write_run(tmp_path, "qwen-first", stale, retry)
    qwen_last = write_run(
        tmp_path, "qwen-last", stale, passing, retry, trial(1, QWEN), trial(6, QWEN, "model_failure"),
        trial(7, QWEN, "model_failure", "output_limit"), trial(8, QWEN),
    )
    opus_a = write_run(tmp_path, "opus-a", trial(0, OPUS), trial(1, OPUS, "model_failure"),
                       trial(8, OPUS, "harness_failure"))
    failed = trial(7, OPUS, "model_failure", "wall_limit")
    opus_b = write_run(tmp_path, "opus-b", trial(6, OPUS), failed)

    prompt = {"role": "user", "content": live.LENGTH_CONTINUE_PROMPT}
    write_transcript(qwen_first[1], stale, tools=["list_files"])
    write_transcript(qwen_last[1], retry, tools=["grep_repo"])
    write_transcript(qwen_last[1], passing, archive="verdict", messages=[
        prompt, {"role": "assistant", "content": prompt["content"]},
        {"role": "user", "content": prompt["content"] + " "},
        {"role": "user", "content": [{"type": "tool_result", "content": prompt["content"]}]}, prompt,
    ], tools=["run_cmd", "read_file", "run_cmd"])
    write_transcript(opus_b[1], failed)
    runs = {QWEN: [qwen_first, qwen_last], OPUS: [opus_a, opus_b]}
    scoreboard = report.build_scoreboard(live.DEFAULT_MANIFEST, runs)

    assert scoreboard["header"] == "matched-v2.1 protocol; 12-task predetermined subset; not an official SWE-Bench score"
    assert scoreboard["pair_outcomes"] == {
        "both_pass": 1, "qwen_only": 1, "opus_only": 1, "both_fail": 1, "pending": 8,
    }
    assert scoreboard["matched_completed_scores"] == {
        QWEN: {"passed": 2, "completed": 4}, OPUS: {"passed": 2, "completed": 4},
    }
    assert scoreboard["subset_scores"] == {
        QWEN: {"Overall": {"passed": 3, "scheduled": 12}, "HARD-51": {"passed": 2, "scheduled": 6},
               "Standard": {"passed": 1, "scheduled": 6}},
        OPUS: {"Overall": {"passed": 2, "scheduled": 12}, "HARD-51": {"passed": 1, "scheduled": 6},
               "Standard": {"passed": 1, "scheduled": 6}},
    }
    assert scoreboard["harness_failure_attempts"] == {QWEN: 2, OPUS: 1}
    tasks = scoreboard["tasks"]
    assert [task["instance_id"] for task in tasks] == [task["instance_id"] for task in live.read_real_manifest()]
    first = tasks[0]["arms"]
    assert first[QWEN] == {"harness_failure_attempts": 2, "verdict": {
        "resolved": True, "failure_class": "none", "stop_reason": "max_turns", "turns_used": 3,
        "prompt_tokens": 100, "completion_tokens": 30, "reasoning_tokens": 12,
        "agent_wall_s": 20.5, "grade_wall_s": 4.0, "qwen_decode_tok_s": 40.5,
        "budget_exhaustion": False, "length_continuations": 2, "tool_calls": {"read_file": 1, "run_cmd": 2},
    }}
    assert first[OPUS]["verdict"]["length_continuations"] is None
    assert first[OPUS]["verdict"]["tool_calls"] is None
    assert "qwen_decode_tok_s" not in first[OPUS]["verdict"]
    assert tasks[8]["arms"][OPUS] == {"harness_failure_attempts": 1, "verdict": None}
    assert tasks[7]["arms"][OPUS]["verdict"]["tool_calls"] == {}
    assert tasks[7]["arms"][OPUS]["verdict"]["length_continuations"] == 0

    markdown = report.render_markdown(scoreboard)
    assert "| Qwen4 | 2 / 4 | 3 / 12 | 2 / 6 | 1 / 6 | 2 |" in markdown
    assert "| Opus 4.8 | 2 / 4 | 2 / 12 | 1 / 6 | 1 / 6 | 1 |" in markdown
    assert "| 40.5 | no | 2 | read_file × 1, run_cmd × 2 |" in markdown
    assert "| — | no | — | — |" in markdown


@pytest.mark.parametrize(("reason", "exhausted"), [
    ("max_turns", True), ("wall_limit", True), ("output_limit", True), ("model_finished", False),
])
def test_budget_exhaustion_requires_an_unresolved_budget_stop(tmp_path, reason, exhausted):
    run = write_run(tmp_path, "qwen", trial(0, QWEN, "model_failure", reason))
    scoreboard = report.build_scoreboard(live.DEFAULT_MANIFEST, {QWEN: [run]})
    assert scoreboard["tasks"][0]["arms"][QWEN]["verdict"]["budget_exhaustion"] is exhausted


def test_cli_writes_reports_for_empty_split_and_live_partial_writes(tmp_path):
    qwen = write_run(tmp_path, "qwen", trial(0, QWEN))
    opus_a = write_run(tmp_path, "opusA")
    opus_b = write_run(tmp_path, "opusB", trial(0, OPUS))
    with qwen[0].open("ab") as handle:
        handle.write(b'{"instance_id":"unfinished\xc3')
    transcript = write_transcript(qwen[1], trial(0, QWEN))
    transcript.write_text('{"record":', encoding="utf-8")
    out = tmp_path / "reports"
    assert report.main([
        "--output-dir", str(out), "--qwen-run", *(map(str, qwen)),
        "--opus-run", *(map(str, opus_a)), "--opus-run", *(map(str, opus_b)),
    ]) == 0
    scoreboard = json.loads((out / "scoreboard.json").read_text(encoding="utf-8"))
    assert scoreboard["pair_outcomes"]["both_pass"] == 1
    assert scoreboard["pair_outcomes"]["pending"] == 11
    assert scoreboard["tasks"][0]["arms"][QWEN]["verdict"]["length_continuations"] is None
    assert (out / "scoreboard.md").read_text(encoding="utf-8") == report.render_markdown(scoreboard)


def test_invalid_finished_line_is_reported(tmp_path):
    run = write_run(tmp_path, "qwen", trial(0, QWEN))
    with run[0].open("a", encoding="utf-8") as handle:
        handle.write('{"unfinished":\n')
    with pytest.raises(ValueError, match=r"qwen\.jsonl:2:"):
        report.build_scoreboard(live.DEFAULT_MANIFEST, {QWEN: [run]})
