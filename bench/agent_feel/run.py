"""Paired coding-agent trials against a fixed Splash chat endpoint.

Reference harness: requires a task-suite package (not distributed) that provides
`runner` and `verified_loop_runner`; see README.md.
"""

import argparse
from collections import Counter
from dataclasses import asdict, replace
import json
import os
from pathlib import Path
import re
import shutil
import sys
import tempfile
import time
from urllib.error import URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener
from uuid import uuid4

from bench.internal_bench_v1 import runner as tasks
from bench.internal_bench_v1 import verified_loop_runner as verified
from bench.swebench_pro_v2.runner import read_usage, sum_known

PROFILES = Path(__file__).resolve().parents[2] / "serve"
sys.path.insert(0, str(PROFILES))
from profiles.request_profile import AGENT_TUNED, DEFAULT, rewrite_chat

TASK_IDS = (
    "c1_01_interval_merge_ledger", "c1_03_lsm_memtable",
    "c1_04_rate_limiter_sliding", "c2_01_cache_stampede_ttl",
    "c2_02_event_sourcing_replay", "c2_03_btree_split_bug",
    "c2_04_async_circuit_breaker",
)
SYSTEM = """Solve the coding task in the disposable workspace. Read files using the tools.
Only tool calls edit files. Use run_tests to check your work and submit when done.
The user will send a verification checkpoint after the first edit. Hidden tests
grade the submitted workspace."""
CHECKPOINT = "Check the edit against the brief and public tests. Finish any remaining work and submit."
NUDGE = "Continue with the workspace tools or use submit when the solution is ready."
BIAS_PROMPT = PROFILES / "profiles/bias-to-action.txt"
TEST = verified.tool("run_tests", "Run the public tests and return the failure summary.")
EDIT = verified.tool("edit_file", "Replace one exact unique match in a declared target.",
                     "path", "old", "new")
TOOLS = {
    entry["function"]["name"]: entry
    for entry in (verified.READ, verified.WRITE, EDIT, TEST, verified.SUBMIT)
}
MAX_OUTPUT = 16384  # matches the OpenCode Splash provider output cap
MAX_TURNS = 12
MAX_RESPONSE = 2 * 1024 * 1024


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def endpoint_url(base):
    parsed = urlsplit(base)
    if (parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username
            or parsed.password or parsed.query or parsed.fragment):
        raise ValueError("endpoint must be an HTTP(S) base URL without credentials")
    base = base.rstrip("/")
    if not parsed.path.strip("/"):
        base += "/v1"
    return base if base.endswith("/chat/completions") else base + "/chat/completions"


def arm_settings(cap, non_thinking, subagent_cap=AGENT_TUNED.subagent_thinking_cap):
    tuned = replace(AGENT_TUNED, thinking_cap=cap, subagent_thinking_cap=subagent_cap,
                    non_thinking_subagents=non_thinking)
    return {
        "A": (DEFAULT, False), "B": (tuned, False), "C": (tuned, True),
        # Main-agent cap sensitivity: B with a hard 2,048 cut on high-effort turns.
        "B-main2048": (replace(tuned, thinking_cap=2048), False),
        "preserve": (replace(DEFAULT, preserve_thinking=True), False),
        "effort": (replace(DEFAULT, main_effort=True, subagent_low=True), False),
        "cap": (replace(DEFAULT, thinking_cap=cap, subagent_thinking_cap=subagent_cap), False),
        "sampling": (replace(DEFAULT, sampling=True), False),
        "prompt": (DEFAULT, True),
        "subagent-low": (replace(DEFAULT, subagent_low=True), False),
        "non-thinking-subagents": (replace(DEFAULT, non_thinking_subagents=True), False),
    }


def pytest_workspace(ws, task, *, hidden=False):
    site = verified._pytest_site()
    args = ["-q", "--tb=line", "-p", "no:cacheprovider"]
    script = verified.sandbox.RUN_PYTEST
    roots = [site]
    if hidden:
        # Mount only the oracle for the final test process. It is never a tool
        # result, and no further model turn follows that process.
        roots.append(str(task.hidden_dir.resolve()))
        args.append(str(task.hidden_dir / task.hidden_test))
        script = 'import os\nos.environ["TASK_REPO"] = os.getcwd()\n' + script
    else:
        args.append(tasks.PUBLIC_TEST_FILE)
    result = verified.scratch_python(ws, ["-c", script, site, *args], extra_roots=roots)
    output = result.get("output", "")
    summary = next((line.strip(" =") for line in reversed(output.splitlines())
                    if re.search(r"\d+ (passed|failed|error|skipped)", line)), None)
    result["summary"] = summary
    result["ok"] = bool(result["ok"] and summary and re.search(r"\b[1-9]\d* passed\b", summary)
                        and not re.search(r"\b\d+ (skipped|xfailed|xpassed)\b", summary))
    return result


def run_tool(name, args, ws, task):
    path = args.get("path")
    if name == "read_file":
        return {"ok": True, "content": ws.read(path)}
    if name == "run_tests":
        report = pytest_workspace(ws, task)
        return {
            "ok": report["ok"],
            "output": report.get("output", "")[-3000:],
            "timeout": report["timeout"],
        }
    if name == "submit":
        public = pytest_workspace(ws, task)
        hidden = pytest_workspace(ws, task, hidden=True)
        return {"ok": public["ok"] and hidden["ok"], "submitted": True,
                "public": public, "hidden": hidden}
    if path not in task.target_files:
        raise ValueError("only declared targets can be edited")
    before = ws.read(path) if ws.path(path).is_file() else None
    if name == "edit_file":
        result = ws.edit(path, args["old"], args["new"])
    else:
        result = ws.write(path, args["content"])
    return {"ok": True, "changed": before != ws.read(path), **result}


def decode_call(call):
    function = call["function"]
    name = function["name"]
    try:
        args = json.loads(function["arguments"], parse_constant=verified.reject_json_constant)
        if not isinstance(args, dict):
            raise ValueError("arguments must be a JSON object")
    except (ValueError, TypeError, KeyError) as exc:
        return name, None, f"Invalid tool-call JSON: {exc}"
    return name, args, None


def repeated_ngrams(text):
    words = re.findall(r"[\w]+", text.casefold())
    previous = {}
    counts = Counter()
    for i in range(len(words) - 7):
        gram = tuple(words[i:i + 8])
        if i >= previous.get(gram, -8) + 8:
            previous[gram] = i
            counts[gram] += 1
            if counts[gram] >= 4:
                return True
    return False


def turn_failures(message, choice, usage):
    content = message.get("content") or ""
    reasoning = message.get("reasoning_content") or ""
    calls = message.get("tool_calls") or []
    unfinished_tag = content.rfind("<think>") > content.rfind("</think>")
    reasoning_only = not content.strip() and not calls and (
        bool(reasoning.strip()) or (usage.output_tokens is not None
                                    and usage.reasoning_tokens == usage.output_tokens
                                    and usage.output_tokens > 0)
    )
    return {
        "think_cap": choice.get("finish_reason") == "length" and (unfinished_tag or reasoning_only),
        "repetition": repeated_ngrams(reasoning) or repeated_ngrams(content),
    }


def request_turn(opener, endpoint, headers, body, timeout):
    request = Request(endpoint, json.dumps(body).encode(), headers, method="POST")
    with opener.open(request, timeout=timeout) as response:
        host = response.headers.get("X-Routed-Host")
        raw = response.read(MAX_RESPONSE + 1)
    if len(raw) > MAX_RESPONSE:
        raise ValueError("completion response exceeds the size limit")
    data = json.loads(raw)
    tasks.verify_served_model(body["model"], data.get("model"))
    return data, host


def run_trial(task, arm, profile, addendum, options, opener, endpoint):
    started = time.monotonic()
    row = {
        "task_id": task.task_id, "arm": arm, "passed": False, "turns": 0,
        "turns_to_first_edit": None, "tool_calls": 0, "retry_loops": 0,
        "retry_loop_kinds": {}, "think_cap_turns": 0, "thinking_budget_near_turns": 0, "thinking_budget_turns": 0,
        "thinking_budget_value": None,
        "repetition_turns": 0, "cap_or_repetition_turns": 0, "invalid_tool_call_json": 0,
        "routed_hosts": [], "failure": None, "harness_error": None,
    }
    usages = []
    workspace = None
    recent_failures = set()
    retry_kinds = Counter()
    try:
        workspace = tasks.make_workspace(task)
        ws = verified.sandbox.Workspace(workspace, protected=(tasks.PUBLIC_TEST_FILE,))
        system = SYSTEM + ("\n\n" + addendum if addendum else "")
        brief = (task.root / "BRIEF.md").read_text()
        files = "\n".join(f"- {path}" for path in tasks.starter_files(task))
        targets = "\n".join(f"- {path}" for path in task.target_files)
        messages = [{"role": "system", "content": system},
                    {"role": "user", "content": f"{brief}\n\nWorkspace files\n{files}\n\n"
                                               f"Editable files\n{targets}"}]
        trial_id = uuid4().hex
        headers = {
            "Content-Type": "application/json", "X-Target-Host": options.target_host,
            "X-Workload-Class": options.workload_class, "X-Session-Id": trial_id,
        }
        if not options.dry_run and (key := os.getenv("SPLASH_API_KEY")):
            headers["Authorization"] = f"Bearer {key}"
        for turn in range(1, options.max_turns + 1):
            row["turns"] = turn
            body = rewrite_chat({
                "model": options.model, "messages": messages, "tools": list(TOOLS.values()),
                "tool_choice": "auto", "max_tokens": options.max_output, "cache_salt": trial_id,
            }, headers, profile)
            data, host = request_turn(opener, endpoint, headers, body, options.timeout)
            if host and host not in row["routed_hosts"]:
                row["routed_hosts"].append(host)
            if host and host != options.target_host:
                raise ValueError(f"router served {host}, expected {options.target_host}")
            choice = data["choices"][0]
            message = choice["message"]
            usage = read_usage(data, "openai")
            usages.append(usage)
            failures = turn_failures(message, choice, usage)
            row["think_cap_turns"] += failures["think_cap"]
            row["repetition_turns"] += failures["repetition"]
            row["cap_or_repetition_turns"] += any(failures.values())
            budget = body.get("thinking_token_budget")
            if budget is not None:
                row["thinking_budget_turns"] += 1
                row["thinking_budget_value"] = budget
            if budget is not None and usage.reasoning_tokens:
                row["thinking_budget_near_turns"] += usage.reasoning_tokens >= max(1, budget - 2)

            calls = message.get("tool_calls") or []
            row["tool_calls"] += len(calls)
            if len(calls) > verified.MAX_TOOL_CALLS:
                row["failure"] = "tool_call_limit"
                break
            assistant = {key: message[key] for key in ("content", "reasoning_content", "tool_calls")
                         if key in message}
            messages.append({"role": "assistant", **assistant})
            current_failures = set()
            if not calls:
                current_failures.add(("no_tool_call", ""))
                messages.append({"role": "user", "content": NUDGE})
            if failures["repetition"]:
                current_failures.add(("repetition", ""))
            if failures["think_cap"]:
                current_failures.add(("think_cap", ""))
            first_edit = False
            changed = False
            for call in calls:
                name, args, invalid = decode_call(call)
                if invalid:
                    row["invalid_tool_call_json"] += 1
                    # Splash parses historical arguments; echo a valid placeholder
                    # while reporting the original failure in the tool response.
                    call["function"]["arguments"] = "{}"
                    result = {"ok": False, "error": invalid}
                else:
                    try:
                        schema = TOOLS[name]["function"]["parameters"]
                        if (set(args) != set(schema["required"])
                                or any(not isinstance(value, str) for value in args.values())):
                            raise ValueError("arguments must match the tool schema")
                        if name == "submit" and (row["turns_to_first_edit"] is None or first_edit):
                            raise ValueError("perform an edit and respond to the verification checkpoint")
                        result = run_tool(name, args, ws, task)
                    except (KeyError, ValueError, OSError) as exc:
                        result = {"ok": False, "error": str(exc)}

                if result.get("submitted"):
                    row["passed"] = result["ok"]
                    for suite in ("public", "hidden"):
                        report = result[suite]
                        row[f"{suite}_test_summary"] = report["summary"]
                        if not report["ok"] and row["failure"] is None:
                            row["failure"] = f"{suite}_test_timeout" if report["timeout"] else f"{suite}_tests"
                    break
                if result.get("changed"):
                    changed = True
                    if row["turns_to_first_edit"] is None:
                        row["turns_to_first_edit"] = turn
                        first_edit = True
                if not result["ok"]:
                    kind = "invalid_json" if invalid else name
                    current_failures.add((kind, json.dumps(args, sort_keys=True)))
                messages.append({"role": "tool", "tool_call_id": call["id"],
                                 "content": json.dumps(result, ensure_ascii=False)})
            if not changed:
                for kind, _ in sorted(recent_failures & current_failures):
                    retry_kinds[kind] += 1
            recent_failures = current_failures
            if row["passed"] or row["failure"]:
                break
            if first_edit:
                messages.append({"role": "user", "content": CHECKPOINT})
        else:
            row["failure"] = "turn_limit"
    except (URLError, TimeoutError, ValueError, LookupError, OSError, RuntimeError,
            TypeError, AttributeError) as exc:
        row["harness_error"] = (f"HTTP {exc.code}" if hasattr(exc, "code")
                                else f"{type(exc).__name__}: {exc}")
    finally:
        if workspace is not None:
            shutil.rmtree(workspace)
    output = sum_known(usage.output_tokens for usage in usages)
    thinking = sum_known(usage.reasoning_tokens for usage in usages)
    row.update(
        wall_seconds=time.monotonic() - started, output_tokens=output, thinking_tokens=thinking,
        thinking_token_share=thinking / output if output and thinking is not None else None,
        retry_loops=sum(retry_kinds.values()), retry_loop_kinds=dict(retry_kinds),
    )
    return row


def save(path, data):
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as file:
        temp = Path(file.name)
        try:
            json.dump(data, file, indent=2, allow_nan=False)
            file.write("\n")
            file.close()
            temp.replace(path)
        finally:
            temp.unlink(missing_ok=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--endpoint", help="fixed Splash or default-profile router base URL")
    parser.add_argument("--model", default="local/matched")
    parser.add_argument("--target-host", choices=("m6", "m4"), default="m6")
    parser.add_argument("--workload-class", choices=("interactive", "background"), default="interactive")
    parser.add_argument("--arms", nargs="+", choices=tuple(arm_settings(1, False)), default=["A", "B", "C"])
    parser.add_argument("--ablate", action="store_true", help="add single-lever trials to the requested arms")
    parser.add_argument("--thinking-cap", type=int, default=AGENT_TUNED.thinking_cap)
    parser.add_argument("--subagent-thinking-cap", type=int, default=AGENT_TUNED.subagent_thinking_cap)
    parser.add_argument("--non-thinking-subagents", action="store_true")
    parser.add_argument("--max-turns", type=int, default=MAX_TURNS)
    parser.add_argument("--max-output", type=int, default=MAX_OUTPUT)
    parser.add_argument("--timeout", type=float, default=180)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--output", type=Path, required=True)
    options = parser.parse_args(argv)
    if options.dry_run == bool(options.endpoint):
        parser.error("choose exactly one of --dry-run or --endpoint")
    if (options.max_turns < 3 or options.max_output <= options.thinking_cap
            or options.thinking_cap < 0 or options.timeout <= 0):
        parser.error("require at least 3 turns, 0 <= thinking cap < max output, and positive timeout")
    if options.non_thinking_subagents and options.workload_class != "background":
        parser.error("--non-thinking-subagents requires --workload-class background")
    try:
        endpoint = endpoint_url(options.endpoint or "http://agent-feel.invalid")
    except ValueError as exc:
        parser.error(str(exc))
    settings = arm_settings(options.thinking_cap, options.non_thinking_subagents,
                            options.subagent_thinking_cap)
    arms = options.arms.copy()
    if options.ablate:
        arms += ["preserve", "cap", "sampling", "prompt"]
        arms += ["subagent-low"] if options.workload_class == "background" else ["effort"]
        if options.workload_class == "background" and options.non_thinking_subagents:
            arms += ["non-thinking-subagents"]
    arms = list(dict.fromkeys(arms))
    selected = tasks.discover_tasks(verified.BENCH, split="all", tasks=TASK_IDS)
    by_id = {task.task_id: task for task in selected}
    result = {
        "schema_version": 1, "dry_run": options.dry_run, "endpoint": endpoint, "model": options.model,
        "target_host": options.target_host, "workload_class": options.workload_class,
        "max_turns": options.max_turns, "max_output": options.max_output, "timeout": options.timeout,
        "task_order": TASK_IDS, "arm_order": arms, "rows": [],
        "arms": {arm: {"profile": asdict(settings[arm][0]), "prompt": settings[arm][1]} for arm in arms},
    }
    options.output.parent.mkdir(parents=True, exist_ok=True)
    addendum = BIAS_PROMPT.read_text().strip()
    if options.dry_run:
        from .mock import trial_opener
    else:
        opener = build_opener(ProxyHandler({}), NoRedirect())
    for task_id in TASK_IDS:
        task = by_id[task_id]
        for arm in arms:
            profile, prompt = settings[arm]
            if options.dry_run:
                opener = trial_opener(task, profile, prompt, options, addendum, CHECKPOINT)
            row = run_trial(task, arm, profile, addendum if prompt else "", options, opener, endpoint)
            result["rows"].append(row)
            save(options.output, result)
            label = "PASS" if row["passed"] else "FAIL"
            print(f"{task_id} {arm} {label} {row['wall_seconds']:.2f}s"
                  f" {row['harness_error'] or row['failure'] or ''}".rstrip(), flush=True)
    return int(any(row["harness_error"] or (options.dry_run and not row["passed"])
                   for row in result["rows"]))


if __name__ == "__main__":
    raise SystemExit(main())
