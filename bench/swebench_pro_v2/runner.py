"""Run matched SWE-bench Pro V2 trials with a host-side, endpoint-only model loop.

Invoke with python -m bench.swebench_pro_v2.runner --help. Images must be
staged on the daemon before running. Use --instance-id to grade a staged
image, then --prune-image-after-grade to remove it after all arms finish.

The endpoints JSON holds a "qwen" object with "endpoint", "provider_instance_id",
"model_id" and "api_format": "openai", and an "opus" object with "endpoint"
and "provider_instance_id". Opus defaults to the Anthropic Messages API and
claude-opus-4-8. Set "api_key_env" to the name of the credential variable.
Per-trial telemetry is null when the provider does not report the measurement.
"""

from __future__ import annotations

import argparse
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field, replace
import json
import math
import os
from pathlib import Path
import re
import time
from urllib.error import URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener
from uuid import uuid4

from .grader import (
    HarnessError, check_disk_free, docker_prefix, grade_patch_in_container,
    isolated_run_options, remove_image, run_command, validate_two_sided,
)
from .protocol import DEFAULT_MANIFEST, HarborTask, OPUS_MODEL_ID, load_frozen_subset, require_opus_model_id

INDEPENDENT = ("qwen4_independent", "opus_4_8_independent")
SUPERVISED = ("qwen4_opus_4_8_supervised",)
AGENT_TIMEOUT_S = 50 * 60
REPO_CWD = "cd /app 2>/dev/null || cd /testbed || exit 125"
AGENT_PROMPT = """Resolve the issue in the checked-out repository.
Your only tool is the sandbox shell. To run one Bash command, respond with a JSON
object {"command":"..."}; the next message will contain its output. When done,
respond with {"finish":true}. The harness captures your changes as a Git diff."""
CAPTURE = REPO_CWD + """
git add -A &&
git --no-pager diff --cached --binary --no-ext-diff --no-textconv "$1" --
"""


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


@dataclass(frozen=True)
class ModelEndpoint:
    endpoint: str
    provider_instance_id: str
    model_id: str = OPUS_MODEL_ID
    api_format: str = "anthropic"
    api_key_env: str | None = None
    max_output_tokens: int = 8192

    def __post_init__(self):
        url = urlsplit(self.endpoint)
        if (
            url.scheme not in {"http", "https"} or not url.hostname
            or url.username or url.password or url.fragment or url.query
        ):
            raise ValueError("endpoint must be a fixed HTTP(S) model API URL")
        if self.api_format not in {"anthropic", "openai"}:
            raise ValueError("api_format must be anthropic or openai")
        if not self.provider_instance_id.strip() or not self.model_id.strip() or self.max_output_tokens <= 0:
            raise ValueError("provider instance, exact model ID and a positive token limit are required")

    def ask(self, messages: list[dict[str, str]], timeout: float) -> Reply:
        payload = {"model": self.model_id, "messages": messages, "max_tokens": self.max_output_tokens}
        headers = {"Content-Type": "application/json"}
        key = os.environ.get(self.api_key_env) if self.api_key_env else None
        if self.api_key_env and not key:
            raise HarnessError(f"missing credential environment variable {self.api_key_env}")
        if self.api_format == "anthropic":
            headers["anthropic-version"] = "2023-06-01"
            if key:
                headers["x-api-key"] = key
        elif key:
            headers["Authorization"] = f"Bearer {key}"
        req = Request(self.endpoint, data=json.dumps(payload).encode(), headers=headers, method="POST")
        try:
            # Only this literal endpoint gets requests. No tool capability,
            # redirect target or environment proxy is passed to the model.
            with build_opener(ProxyHandler({}), NoRedirect()).open(req, timeout=timeout) as response:
                body = json.load(response)
        except (URLError, OSError, ValueError) as exc:
            raise HarnessError(f"request to {self.provider_instance_id} failed: {exc.__class__.__name__}") from exc
        if not isinstance(body, dict):
            raise HarnessError(f"{self.provider_instance_id}: expected a model response object")
        actual_model = body.get("model")
        if self.model_id == OPUS_MODEL_ID:
            require_opus_model_id(actual_model)
        if actual_model != self.model_id:
            raise ValueError(f"expected {self.model_id!r}, provider returned {actual_model!r}")
        if body.get("provider_instance_id", self.provider_instance_id) != self.provider_instance_id:
            raise ValueError(f"provider instance differs from {self.provider_instance_id!r}")
        try:
            if self.api_format == "anthropic":
                content = "\n".join(block["text"] for block in body["content"] if block["type"] == "text")
            else:
                content = body["choices"][0]["message"]["content"] or ""
            if not isinstance(content, str):
                raise TypeError("expected text content")
            return Reply(content, actual_model, read_usage(body, self.api_format))
        except (IndexError, KeyError, TypeError) as exc:
            raise HarnessError(f"{self.provider_instance_id}: malformed model response") from exc


@dataclass(frozen=True)
class Usage:
    prompt_tokens: int | None = None
    cached_tokens: int | None = None
    reasoning_tokens: int | None = None
    output_tokens: int | None = None
    decode_wall_s: float | None = None
    peak_ram_gib: float | None = None


@dataclass(frozen=True)
class Reply:
    content: str
    verified_model_id: str
    usage: Usage


def nonnegative(value: object, kind: type = int):
    if type(value) in ({int} if kind is int else {int, float}) and math.isfinite(value) and value >= 0:
        return value
    return None


def read_usage(body: dict, api_format: str) -> Usage:
    usage = body.get("usage") or {}
    if api_format == "anthropic":
        cached = nonnegative(usage.get("cache_read_input_tokens", 0)) if usage else None
        written = nonnegative(usage.get("cache_creation_input_tokens", 0))
        input_tokens = nonnegative(usage.get("input_tokens"))
        prompt = None if None in (input_tokens, cached, written) else input_tokens + cached + written
        output = usage.get("output_tokens")
        reasoning = usage.get("reasoning_tokens")
    else:
        prompt = usage.get("prompt_tokens")
        cached = (usage.get("prompt_tokens_details") or {}).get("cached_tokens")
        reasoning = (usage.get("completion_tokens_details") or {}).get("reasoning_tokens")
        output = usage.get("completion_tokens")
    timing = body.get("timings") or {}
    decode_s = nonnegative(usage.get("decode_wall_s"), float)
    predicted_ms = nonnegative(timing.get("predicted_ms"), float)
    if decode_s is None and predicted_ms is not None:
        decode_s = predicted_ms / 1000
    return Usage(
        nonnegative(prompt), nonnegative(cached), nonnegative(reasoning), nonnegative(output),
        decode_s, nonnegative(usage.get("peak_ram_gib"), float),
    )


def sum_known(values):
    values = tuple(values)
    return sum(values) if values and all(value is not None for value in values) else None


@dataclass(frozen=True)
class TrialResult:
    instance_id: str
    arm: str
    provider_instance_id: str
    verified_model_id: str | None = None
    supervisor_provider_instance_id: str | None = None
    supervisor_verified_model_id: str | None = None
    resolved: bool = False
    completion_wall_s: float | None = None
    decode_tok_s: float | None = None
    prompt_tokens: int | None = None
    cached_tokens: int | None = None
    reasoning_tokens: int | None = None
    output_tokens: int | None = None
    peak_ram_gib: float | None = None
    container_grade_wall_s: float | None = None
    failure_class: str = "none"
    detail: str = ""


@dataclass
class TrialTelemetry:
    replies: list[Reply] = field(default_factory=list)
    supervisor: Reply | None = None

    def record(self, row: TrialResult, wall_s: float) -> TrialResult:
        # In a supervised run these metrics describe the primary model.
        # Both provider identities are recorded and wall time includes supervision.
        usage = [reply.usage for reply in self.replies]
        output = sum_known(entry.output_tokens for entry in usage)
        decode_s = sum_known(entry.decode_wall_s for entry in usage)
        peaks = [entry.peak_ram_gib for entry in usage if entry.peak_ram_gib is not None]
        return replace(
            row, completion_wall_s=wall_s,
            verified_model_id=self.replies[-1].verified_model_id if self.replies else None,
            supervisor_verified_model_id=self.supervisor.verified_model_id if self.supervisor else None,
            decode_tok_s=output / decode_s if output is not None and decode_s else None,
            prompt_tokens=sum_known(entry.prompt_tokens for entry in usage),
            cached_tokens=sum_known(entry.cached_tokens for entry in usage),
            reasoning_tokens=sum_known(entry.reasoning_tokens for entry in usage),
            output_tokens=output, peak_ram_gib=max(peaks, default=None),
        )


@contextmanager
def agent_container(task: HarborTask, docker_host: str, min_free_gib: float):
    docker = docker_prefix(docker_host)
    check_disk_free(docker, min_free_gib, staged_image=task.image)
    name = f"sbp-agent-{uuid4().hex}"
    command = docker + isolated_run_options(task) + [
        "-d", "--name", name, task.image, "-c", "exec sleep infinity",
    ]
    try:
        result = run_command(command, timeout=30)
    except HarnessError:
        # The command can time out after the daemon has started the sandbox.
        try:
            run_command(docker + ["rm", "-f", name], timeout=30)
        except HarnessError:
            pass
        raise
    if result.returncode:
        raise HarnessError(f"cannot start disconnected agent container: {result.stderr.decode(errors='replace')}")
    try:
        yield docker + ["exec", name, "/bin/bash", "-c"]
    finally:
        result = run_command(docker + ["rm", "-f", name], timeout=30)
        if result.returncode:
            raise HarnessError("could not remove the agent sandbox")


def capture_patch(shell: list[str], base_commit: str) -> bytes:
    captured = run_command(shell + [CAPTURE, "sbp-capture", base_commit], timeout=30)
    if captured.returncode:
        raise HarnessError("could not collect the agent's Git diff")
    return captured.stdout


def generate_patch(
    task: HarborTask, model: ModelEndpoint, supervisor: ModelEndpoint | None,
    telemetry: TrialTelemetry, *, docker_host: str, min_free_gib: float,
) -> bytes:
    try:
        instruction = task.read_file("instruction.md").decode()
    except (OSError, ValueError) as exc:
        raise HarnessError(f"cannot read task instruction: {exc}") from exc
    messages = [{"role": "user", "content": f"{AGENT_PROMPT}\n\n{instruction}"}]
    observation = ""
    with agent_container(task, docker_host, min_free_gib) as shell:
        base = run_command(shell + [f"{REPO_CWD}\ngit rev-parse --verify HEAD"], timeout=30)
        base_commit = base.stdout.decode(errors="replace").strip()
        if base.returncode or not re.fullmatch(r"[a-f0-9]{40}|[a-f0-9]{64}", base_commit):
            raise HarnessError("could not identify the agent sandbox base commit")
        deadline = time.monotonic() + AGENT_TIMEOUT_S
        while (remaining := deadline - time.monotonic()) > 0:
            if observation:
                messages.append({"role": "user", "content": observation})
            try:
                reply = model.ask(messages, remaining)
            except HarnessError:
                if time.monotonic() >= deadline:
                    break  # Grade the partial diff when the model exhausts its budget.
                raise
            telemetry.replies.append(reply)
            messages.append({"role": "assistant", "content": reply.content or "(empty response)"})
            if time.monotonic() >= deadline:
                break
            try:
                action = json.loads(reply.content)
            except json.JSONDecodeError:
                action = None
            if isinstance(action, dict) and set(action) == {"finish"} and action["finish"] is True:
                patch = capture_patch(shell, base_commit)
                if supervisor is None or telemetry.supervisor is not None:
                    return patch
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return patch
                review = [{"role": "user", "content": (
                    "Review the proposed patch against the issue. Give concise corrective feedback.\n"
                    f"{instruction}\n\nProposed patch:\n{patch[:64000].decode(errors='replace')}"
                )}]
                try:
                    telemetry.supervisor = supervisor.ask(review, remaining)
                except HarnessError:
                    if time.monotonic() >= deadline:
                        return patch
                    raise
                observation = f"Supervisor feedback:\n{telemetry.supervisor.content}"
            elif (isinstance(action, dict) and set(action) == {"command"}
                  and isinstance(action["command"], str) and "\x00" not in action["command"]):
                remaining = deadline - time.monotonic()
                if remaining < 7:
                    break
                seconds = min(120, int(remaining) - 6)
                script = REPO_CWD + """
set -o pipefail
timeout --kill-after=5s "$1" bash --noprofile --norc -c "$2" 2>&1 | tail -c 16000
"""
                result = run_command(shell + [script, "sbp-shell", str(seconds), action["command"]], timeout=seconds + 6)
                if result.returncode and result.stderr:
                    raise HarnessError(f"sandbox exec failed: {result.stderr.decode(errors='replace')}")
                observation = f"Shell exit {result.returncode}\n{result.stdout.decode(errors='replace')}"
            else:
                observation = 'Respond with {"command":"..."} or {"finish":true}.'
        return capture_patch(shell, base_commit)


def run_trial(
    task: HarborTask, row: TrialResult, model: ModelEndpoint, supervisor: ModelEndpoint | None,
    *, docker_host: str, min_free_gib: float,
) -> TrialResult:
    telemetry = TrialTelemetry()
    start = time.monotonic()
    options = {"docker_host": docker_host, "min_free_gib": min_free_gib}
    try:
        patch = generate_patch(task, model, supervisor, telemetry, **options)
    except (HarnessError, OSError) as exc:
        return telemetry.record(
            replace(row, failure_class="harness_failure", detail=str(exc)), time.monotonic() - start,
        )
    row = telemetry.record(row, time.monotonic() - start)
    if supervisor is not None and telemetry.supervisor is None:
        return replace(row, failure_class="model_failure", detail="no Opus review completed within the budget")
    try:
        grade = grade_patch_in_container(task, patch, **options)
    except (HarnessError, OSError) as exc:
        return replace(
            row, failure_class="harness_failure", detail=str(exc),
            container_grade_wall_s=getattr(exc, "container_grade_wall_s", None),
        )
    return replace(
        row, resolved=grade.resolved, container_grade_wall_s=grade.container_grade_wall_s,
        failure_class="none" if grade.resolved else "model_failure", detail=grade.detail,
    )


def run_comparison(
    tasks: tuple[HarborTask, ...], qwen: ModelEndpoint, opus: ModelEndpoint,
    *, supervised: bool = False, docker_host: str | None = None,
    min_free_gib: float = 6.0, prune_image_after_grade: bool = False,
):
    """Yield result rows serially, reusing each staged image across the comparison arms."""
    require_opus_model_id(opus.model_id)
    if not re.fullmatch(r"qwen4(?:[.:-][\w.:-]+)?", qwen.model_id.rsplit("/", 1)[-1], re.IGNORECASE):
        raise ValueError(f"expected an exact Qwen4 model ID, received {qwen.model_id!r}")
    docker = docker_prefix(docker_host)
    options = {"docker_host": docker[-1], "min_free_gib": min_free_gib}
    arms = [(INDEPENDENT[0], qwen, None), (INDEPENDENT[1], opus, None)]
    if supervised:
        arms.append((SUPERVISED[0], qwen, opus))
    for task in tasks:
        gate_error = None
        try:
            validate_two_sided(task, **options)
        except (HarnessError, OSError, ValueError) as exc:
            gate_error = str(exc)
        for arm, model, supervisor in arms:
            row = TrialResult(
                task.instance_id, arm, model.provider_instance_id,
                supervisor_provider_instance_id=supervisor.provider_instance_id if supervisor else None,
            )
            if gate_error is not None:
                row = replace(row, failure_class="harness_failure", detail=gate_error)
            else:
                row = run_trial(task, row, model, supervisor, **options)
            yield row
        if prune_image_after_grade:
            try:
                remove_image(docker, task)
            except HarnessError as exc:
                # Stop staging work before the host accumulates more images.
                raise HarnessError(f"image cleanup failed after {task.instance_id}: {exc}") from exc


def aggregate_results(rows) -> dict:
    groups = {"independent": {}, "supervised": {}}
    seen = set()
    for row in rows:
        if row.arm in INDEPENDENT:
            group = groups["independent"]
        elif row.arm in SUPERVISED:
            group = groups["supervised"]
        else:
            raise ValueError(f"unknown comparison arm {row.arm!r}")
        key = (row.instance_id, row.arm)
        if key in seen:
            raise ValueError(f"duplicate result {key}")
        seen.add(key)
        tally = group.setdefault(row.arm, {"scheduled": 0, "resolved": 0, "model_failures": 0, "harness_failures": 0})
        tally["scheduled"] += 1
        tally["resolved"] += int(row.resolved)
        tally["model_failures"] += int(row.failure_class == "model_failure")
        tally["harness_failures"] += int(row.failure_class == "harness_failure")
    for group in groups.values():
        for tally in group.values():
            graded = tally["scheduled"] - tally["harness_failures"]
            tally["graded"] = graded
            tally["resolve_rate"] = tally["resolved"] / graded if graded else None
    return groups


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("tasks_dir", type=Path, help="local Harbor v2/tasks directory")
    parser.add_argument("endpoints", type=Path, help="JSON with qwen and opus ModelEndpoint settings")
    parser.add_argument("--manifest", type=Path, default=DEFAULT_MANIFEST)
    parser.add_argument("--instance-id", action="append", help="run selected frozen IDs only")
    parser.add_argument("--results", type=Path, required=True, help="new JSONL path for per-instance results")
    parser.add_argument("--supervised", action="store_true", help="also run the Qwen4 plus Opus review arm")
    parser.add_argument("--docker-host", help="local Unix or remote ssh:// Docker endpoint")
    parser.add_argument("--min-free-gib", type=float, default=6.0)
    parser.add_argument("--prune-image-after-grade", action="store_true")
    args = parser.parse_args()
    tasks = load_frozen_subset(args.tasks_dir, args.manifest)
    if args.instance_id:
        ids = set(args.instance_id)
        if ids - {task.instance_id for task in tasks}:
            parser.error("--instance-id must belong to the frozen subset")
        tasks = tuple(task for task in tasks if task.instance_id in ids)
    endpoints = json.loads(args.endpoints.read_text())
    qwen, opus = ModelEndpoint(**endpoints["qwen"]), ModelEndpoint(**endpoints["opus"])
    rows = []
    with args.results.open("x", encoding="utf-8") as handle:
        for row in run_comparison(
            tasks, qwen, opus, supervised=args.supervised, docker_host=args.docker_host,
            min_free_gib=args.min_free_gib, prune_image_after_grade=args.prune_image_after_grade,
        ):
            handle.write(json.dumps(asdict(row)) + "\n")
            handle.flush()
            rows.append(row)
    print(json.dumps(aggregate_results(rows), indent=2))


if __name__ == "__main__":
    main()
