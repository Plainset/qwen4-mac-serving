"""Live SWE-Bench Pro V2 agent driver: tool-using models in disconnected containers.

For each (task, arm) the driver starts a ``--network=none`` sandbox from the official
image on the Docker daemon given by ``--docker-host`` / ``SWE_DOCKER_HOST`` (an x86_64 Linux host), deletes any ``/tests`` and
``/solution`` copies inside that sandbox, and lets the model act only through five
bounded repository tools. The emitted ``git diff`` is then replayed in a fresh pristine
``--network=none`` grader container (see ``grader.py``), whose exit code is the verdict.

Run from the repository root (live; not executed by the test suite)::

    python3 -m bench.swebench_pro_v2.live_driver --tasks-dir DIR --arms qwen \\
        --qwen-base-url http://HOST:PORT/v1 --qwen-model-id ID --resume

    python3 -m bench.swebench_pro_v2.live_driver --cleanup-images
"""

from __future__ import annotations

import argparse
from collections import Counter
from dataclasses import asdict, dataclass, field
import fcntl
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import sys
import time
from typing import Any, BinaryIO, Callable, Iterable, Sequence
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import ProxyHandler, Request, build_opener
from uuid import uuid4

from .grader import (
    HarnessError, check_disk_free, docker_prefix, grade_patch_in_container, isolated_run_options, run_command,
)
from .protocol import (
    IMAGE_REPOSITORY, OPUS_MODEL_ID, HarborTask, parse_harbor_task, require_opus_model_id, task_image,
)
from .runner import NoRedirect, Usage, read_usage, sum_known

ARM_QWEN = "qwen4_independent"
ARM_OPUS = "opus_4_8_independent"
ARMS = (ARM_QWEN, ARM_OPUS)
DEFAULT_DOCKER_HOST = os.environ.get("SWE_DOCKER_HOST", "ssh://<user>@<x86-docker-host>")
DEFAULT_WORK_DIR = Path("/tmp/swebench_pro_v2_work")
DEFAULT_RESULTS = Path(__file__).resolve().parents[2] / "artifacts/swebench_pro_v2/live_results.jsonl"
DEFAULT_MANIFEST = Path(__file__).with_name("subset_manifest_real.json")
MANIFEST_SCHEMA = "swebench-pro-v2-real-subset/v1"
RESULT_SCHEMA = "swebench-pro-v2-live-trial/v1"
ANTHROPIC_URL = "https://api.anthropic.com/v1/messages"
IMAGE_FILTER = f"reference={IMAGE_REPOSITORY}:*"
IMAGE_ID = re.compile(r"(?:sha256:)?[0-9a-f]{12,64}")
COMMIT = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")

MAX_TURNS = 25
MAX_CALLS_PER_TURN = 8
COMMAND_TIMEOUT_S = 60
EXEC_TIMEOUT_S = COMMAND_TIMEOUT_S + 30
MODEL_TIMEOUT_S = 900
SETUP_TIMEOUT_S = 60
# Matched protocol v2 knobs (defaults reproduce the original 4,096-token protocol; main() overrides them).
PROTOCOL = {"name": "matched-4096-v1", "continue_on_length": 0, "agent_wall_limit_s": None,
            "qwen_sampling": "greedy", "opus_thinking": "off", "context_envelope": None}
# v2.1: both arms share a total-token envelope (Qwen's deployed 131,072 window); each request asks for
# min(per-turn cap, envelope - estimated next input - margin) and the episode stops as context_limit
# when fewer than MIN_TURN_OUTPUT tokens of room remain.
CONTEXT_MARGIN = 2048
MIN_TURN_OUTPUT = 4096
BUDGET_STOPS = frozenset({"max_turns", "wall_limit", "output_limit", "context_limit"})
EXPLICIT_CLEAN_STOPS = frozenset({"stop", "end_turn", "tool_use", "tool_calls", "stop_sequence"})


class ContextLimitError(HarnessError):
    """The provider rejected a request because the input exceeds its context window."""


def protocol_fingerprint() -> str:
    blob = json.dumps(dict(PROTOCOL, command_timeout_s=COMMAND_TIMEOUT_S, setup_timeout_s=SETUP_TIMEOUT_S,
                           model_timeout_s=MODEL_TIMEOUT_S, max_calls=MAX_CALLS_PER_TURN,
                           system_prompt=SYSTEM_PROMPT, tools=TOOL_SCHEMAS), sort_keys=True, default=str)
    return hashlib.sha256(blob.encode()).hexdigest()[:16]
LENGTH_CONTINUE_PROMPT = ("Your previous response reached the per-turn output limit before you called a tool. "
                          "Continue the task now: take your next action with a tool call, or give your final answer if you are done.")
PULL_TIMEOUT_S = 1800
OUTPUT_CHARS = 8000
READ_MAX_LINES = 400
RETRYABLE_HTTP = frozenset({408, 409, 429})
WORKSPACE_CANDIDATES = ("/app", "/testbed")  # same fallback order as grader.REPLAY
HIDDEN_PATHS = ("/tests", "/solution")
# Blocks absolute references to hidden paths only; "/app/tests" is a repository path and stays allowed.
HIDDEN_REFERENCE = re.compile(r"(?:^|[\s'\"=;&|(<>])/(?:tests|solution)(?![\w.-])")

SYSTEM_PROMPT = (
    "You are resolving a GitHub issue in the repository checked out in this sandbox. "
    "Use the tools to find and fix the problem. The sandbox has no network access. "
    "When the fix is complete, stop calling tools; the harness records your changes as a git diff."
)
TOOL_SCHEMAS = (
    {
        "name": "list_files",
        "description": "List files under a repository directory (depth-limited, at most 400 lines).",
        "parameters": {"type": "object", "properties": {
            "path": {"type": "string", "description": "Repository-relative directory; default '.'"},
        }, "required": []},
    },
    {
        "name": "grep_repo",
        "description": "Search repository text files for a regular expression (at most 200 matches).",
        "parameters": {"type": "object", "properties": {
            "pattern": {"type": "string"},
            "path": {"type": "string", "description": "Repository-relative directory; default '.'"},
        }, "required": ["pattern"]},
    },
    {
        "name": "read_file",
        "description": "Read lines start_line..end_line (1-based, inclusive) of a repository file.",
        "parameters": {"type": "object", "properties": {
            "path": {"type": "string"},
            "start_line": {"type": "integer"},
            "end_line": {"type": "integer"},
        }, "required": ["path"]},
    },
    {
        "name": "apply_edit",
        "description": "Replace old_str with new_str in a repository file. old_str must occur exactly once.",
        "parameters": {"type": "object", "properties": {
            "path": {"type": "string"},
            "old_str": {"type": "string"},
            "new_str": {"type": "string"},
        }, "required": ["path", "old_str", "new_str"]},
    },
    {
        "name": "run_cmd",
        "description": "Run a shell command from the repository root with no network access (60 s limit).",
        "parameters": {"type": "object", "properties": {
            "cmd": {"type": "string"},
        }, "required": ["cmd"]},
    },
)

# Shell scripts run through `sh -c SCRIPT sh ARGS...`, so model text never reaches a host shell.
_RESOLVE = r"""
root=$1
rel=$2
file=$(readlink -f "$root/$rel") || { echo "cannot resolve path" >&2; exit 3; }
case "$file" in "$root"|"$root"/*) ;; *) echo "path escapes the repository" >&2; exit 3 ;; esac
"""
LIST_SCRIPT = _RESOLVE + r"""
cd "$file" 2>/dev/null || { echo "not a directory: $rel" >&2; exit 4; }
find . -path ./.git -prune -o -print | sed 's|^\./||' | head -n 400
"""
GREP_SCRIPT = _RESOLVE + r"""
cd "$file" 2>/dev/null || { echo "not a directory: $rel" >&2; exit 4; }
# Keep a slow repository search inside its own tool budget. The model can
# narrow the path on its next turn even if this search times out.
exec timeout -s KILL 60 sh -c 'git grep --untracked -In -e "$1" -- . 2>&1 | head -n 200' sh "$3"
"""
READ_SCRIPT = _RESOLVE + r"""
[ -f "$file" ] || { echo "not a regular file: $rel" >&2; exit 4; }
awk -v s="$3" -v e="$4" 'NR >= s && NR <= e { printf "%d\t%s\n", NR, $0 } NR > e { exit }' "$file"
"""
CAT_SCRIPT = _RESOLVE + r"""
[ -f "$file" ] || { echo "not a regular file: $rel" >&2; exit 4; }
cat -- "$file"
"""
WRITE_SCRIPT = _RESOLVE + r"""
[ -f "$file" ] || { echo "not a regular file: $rel" >&2; exit 4; }
cat > "$file"
"""
RUN_SCRIPT = r"""
cd "$1" || exit 3
exec timeout -s KILL "$3" sh -c "$2" 2>&1
"""
WORKSPACE_SCRIPT = r"""
for d do
  if [ -d "$d" ]; then exec readlink -f "$d"; fi
done
exit 5
"""
BASE_SCRIPT = 'git -C "$1" rev-parse --verify HEAD'
DIFF_SCRIPT = r"""
root=$1
base=$2
# Excluded: interpreter caches and runtime data written by the image's own services (Redis AOF/RDB
# files appear in the repository root while the sandbox's Redis runs; the grading container
# creates the same files, so including them makes `git apply` refuse the patch).
set -- . ':(exclude,glob)**/__pycache__/**' ':(exclude,glob)**/.pytest_cache/**' \
    ':(exclude,glob)appendonlydir/**' ':(exclude)dump.rdb'
git -C "$root" add -N -- "$@" || exit 6
git -C "$root" diff --binary --no-ext-diff --no-textconv "$base" -- "$@"
"""
STRIP_SCRIPT = "rm -rf -- " + " ".join(HIDDEN_PATHS) + " && " + " && ".join(
    f"test ! -e {path} && test ! -L {path}" for path in HIDDEN_PATHS
)
TOOL_PROBE_SCRIPT = "readlink -f / >/dev/null && awk 'BEGIN { exit 0 }' && timeout -s KILL 5 sh -c ':'"


class ToolError(Exception):
    """A tool call the model can correct; returned to the model, never a harness failure."""


@dataclass(frozen=True)
class ToolCall:
    call_id: str
    name: str
    arguments: dict | None  # None when the model's arguments were not a JSON object


@dataclass(frozen=True)
class ToolResult:
    call_id: str
    name: str
    content: str


@dataclass(frozen=True)
class ModelTurn:
    text: str
    tool_calls: tuple[ToolCall, ...]
    verified_model_id: str
    usage: Usage
    wall_s: float
    finish_reason: str | None = None


def _clip(text: str) -> str:
    if len(text) <= OUTPUT_CHARS:
        return text
    return f"{text[:OUTPUT_CHARS]}\n[truncated {len(text) - OUTPUT_CHARS} characters]"


def _arg(args: dict, key: str, default: Any = None) -> Any:
    value = args.get(key)
    return default if value is None else value


def _text_arg(args: dict, key: str, default: str | None = None) -> str:
    value = _arg(args, key, default)
    if not isinstance(value, str):
        raise ToolError(f"{key} must be a string")
    return value


def _line_arg(args: dict, key: str, default: int) -> int:
    value = _arg(args, key, default)
    if type(value) is not int or value < 1:
        raise ToolError(f"{key} must be a positive integer")
    return value


def _repo_path(raw: object) -> str:
    if not isinstance(raw, str) or not raw or "\x00" in raw:
        raise ToolError("path must be a non-empty string")
    path = PurePosixPath(raw)
    if path.is_absolute() or ".." in path.parts:
        raise ToolError("path must be relative to the repository root and must not contain '..'")
    return path.as_posix()


def _stderr(result: Any) -> str:
    """Tail of a subprocess.CompletedProcess's stderr (typed loosely so test runners can be simple fakes)."""
    text = result.stderr.decode(errors="replace").strip()
    return text[-500:] or f"exit status {result.returncode}"


class ContainerSession:
    """One disconnected agent sandbox. Every tool call is a bounded `docker exec`."""

    def __init__(
        self, task: HarborTask, docker_host: str = DEFAULT_DOCKER_HOST, *,
        min_free_gib: float = 6.0, runner: Callable[..., Any] | None = None,
    ):
        self.task = task
        self.docker = docker_prefix(docker_host)
        self.min_free_gib = min_free_gib
        self._runner = runner
        self.name = f"sbp-live-{uuid4().hex}"
        self.root: str | None = None
        self.base_commit: str | None = None
        self.log: list[dict] = []
        self._created = False

    def _run(self, command: list[str], *, timeout: float, data: bytes | None = None):
        try:
            return (self._runner or run_command)(command, timeout=timeout, data=data)
        except HarnessError as exc:
            operation = command[len(self.docker)]
            raise HarnessError(f"sandbox {operation} ({timeout:g}s limit): {exc}") from exc

    def _exec(self, script: str, args: Iterable[str], *, timeout: float | None = None, data: bytes | None = None):
        timeout = COMMAND_TIMEOUT_S + 30 if timeout is None else timeout
        flags = ["-i"] if data is not None else []
        command = self.docker + ["exec", *flags, self.name, "sh", "-c", script, "sh", *args]
        return self._run(command, timeout=timeout, data=data)

    def _best_effort_remove(self) -> None:
        try:
            self._run(self.docker + ["rm", "-f", self.name], timeout=30)
        except HarnessError:
            pass
        self._created = False

    def ensure_image(self) -> None:
        """Pull the official image once; later arms reuse the cached copy."""
        inspected = self._run(
            self.docker + ["image", "inspect", "--format", "{{.Id}}", self.task.image], timeout=60,
        )
        if inspected.returncode == 0:
            return
        check_disk_free(self.docker, self.min_free_gib)
        pulled = self._run(self.docker + ["pull", "--platform=linux/amd64", self.task.image], timeout=PULL_TIMEOUT_S)
        if pulled.returncode:
            raise HarnessError(f"cannot pull {self.task.image}: {_stderr(pulled)}")

    def open(self) -> None:
        check_disk_free(self.docker, self.min_free_gib, staged_image=self.task.image)
        command = self.docker + isolated_run_options(self.task) + [
            "-d", "--name", self.name, self.task.image, "-c", "exec tail -f /dev/null",
        ]
        try:
            started = self._run(command, timeout=120)
        except HarnessError:
            self._best_effort_remove()  # the daemon may have started the sandbox before the timeout
            raise
        if started.returncode:
            self._best_effort_remove()
            raise HarnessError(f"cannot start disconnected agent sandbox: {_stderr(started)}")
        self._created = True
        hidden = self._exec(STRIP_SCRIPT, [], timeout=SETUP_TIMEOUT_S)
        if hidden.returncode:
            raise HarnessError("could not remove /tests and /solution from the agent sandbox")
        probe = self._exec(TOOL_PROBE_SCRIPT, [], timeout=15)
        if probe.returncode:
            raise HarnessError(f"agent sandbox tool prerequisites failed: {_stderr(probe)}")
        workspace = self._exec(WORKSPACE_SCRIPT, WORKSPACE_CANDIDATES, timeout=SETUP_TIMEOUT_S)
        root = workspace.stdout.decode(errors="replace").strip()
        if workspace.returncode or not root.startswith("/") or root == "/":
            raise HarnessError("no repository workspace found in the agent sandbox")
        self.root = root
        base = self._exec(BASE_SCRIPT, [root], timeout=SETUP_TIMEOUT_S)
        commit = base.stdout.decode(errors="replace").strip()
        if base.returncode or not COMMIT.fullmatch(commit):
            raise HarnessError("repository has no readable HEAD commit")
        self.base_commit = commit

    def close(self) -> None:
        if self._created:
            result = self._run(self.docker + ["rm", "-f", self.name], timeout=30)
            if result.returncode:
                raise HarnessError("could not remove the agent sandbox")
            self._created = False

    def call_tool(self, name: str, arguments: dict | None) -> str:
        try:
            output = self._dispatch(name, arguments)
        except ToolError as exc:
            output = f"ERROR: {exc}"
        self.log.append({"tool": name, "arguments": arguments, "output": output[:500]})
        return _clip(output)

    def _dispatch(self, name: str, arguments: dict | None) -> str:
        if not isinstance(arguments, dict):
            raise ToolError("tool arguments must be a JSON object")
        if name == "list_files":
            return self._list_files(arguments)
        if name == "grep_repo":
            return self._grep_repo(arguments)
        if name == "read_file":
            return self._read_file(arguments)
        if name == "apply_edit":
            return self._apply_edit(arguments)
        if name == "run_cmd":
            return self._run_cmd(arguments)
        raise ToolError(f"unknown tool {name!r}")

    def _list_files(self, args: dict) -> str:
        path = _repo_path(_arg(args, "path", "."))
        result = self._exec(LIST_SCRIPT, [self.root, path])
        if result.returncode:
            raise ToolError(_stderr(result))
        return result.stdout.decode(errors="replace") or "(no files)"

    def _grep_repo(self, args: dict) -> str:
        pattern = _text_arg(args, "pattern")
        if not pattern or len(pattern) > 500 or "\x00" in pattern:
            raise ToolError("pattern must be 1-500 characters")
        path = _repo_path(_arg(args, "path", "."))
        result = self._exec(GREP_SCRIPT, [self.root, path, pattern])
        output = result.stdout.decode(errors="replace")
        if result.returncode in (124, 137):
            return f"{output}\n[search timed out after 60 s; narrow the search path]"
        if result.returncode:
            raise ToolError(_stderr(result))
        return output or "no matches"

    def _read_file(self, args: dict) -> str:
        path = _repo_path(_arg(args, "path"))
        start = _line_arg(args, "start_line", 1)
        end = _line_arg(args, "end_line", 200)
        if end < start:
            raise ToolError("end_line must not be before start_line")
        end = min(end, start + READ_MAX_LINES - 1)
        result = self._exec(READ_SCRIPT, [self.root, path, str(start), str(end)])
        if result.returncode:
            raise ToolError(_stderr(result))
        return result.stdout.decode(errors="replace") or "(no lines in range)"

    def _apply_edit(self, args: dict) -> str:
        path = _repo_path(_arg(args, "path"))
        old = _text_arg(args, "old_str")
        new = _text_arg(args, "new_str")
        if not old:
            raise ToolError("old_str must not be empty")
        current = self._exec(CAT_SCRIPT, [self.root, path])
        if current.returncode:
            raise ToolError(_stderr(current))
        count = current.stdout.count(old.encode())
        if count != 1:
            raise ToolError(f"old_str must occur exactly once; it occurs {count} times")
        updated = current.stdout.replace(old.encode(), new.encode(), 1)
        written = self._exec(WRITE_SCRIPT, [self.root, path], data=updated)
        if written.returncode:
            raise ToolError(_stderr(written))
        return f"edited {path}"

    def _run_cmd(self, args: dict) -> str:
        cmd = _text_arg(args, "cmd")
        if not cmd.strip():
            raise ToolError("cmd must not be empty")
        if "\x00" in cmd:
            raise ToolError("cmd must not contain NUL characters")
        if HIDDEN_REFERENCE.search(cmd):
            raise ToolError("command refers to a path that is not available in this sandbox")
        result = self._exec(RUN_SCRIPT, [self.root, cmd, str(COMMAND_TIMEOUT_S)])
        text = result.stdout.decode(errors="replace")
        if result.returncode in (124, 137):
            return f"{text}\n[timed out after {COMMAND_TIMEOUT_S} s]"
        if result.returncode:
            return f"{text}\n[exit {result.returncode}]"
        return text or "(no output)"

    def extract_patch(self) -> bytes:
        """Return the agent's full change against the base commit, including new files."""
        if self.root is None or self.base_commit is None:
            raise HarnessError("sandbox is not open")
        result = self._exec(DIFF_SCRIPT, [self.root, self.base_commit], timeout=120)
        if result.returncode:
            raise HarnessError(f"could not collect the agent's git diff: {_stderr(result)}")
        return result.stdout


def _check_endpoint(url: str) -> str:
    parts = urlsplit(url)
    if (parts.scheme not in {"http", "https"} or not parts.hostname or parts.username
            or parts.password or parts.query or parts.fragment):
        raise ValueError("endpoint must be a fixed HTTP(S) URL without credentials, query or fragment")
    return url


def _post_json(
    url: str, headers: dict[str, str], payload: dict, timeout: float, *,
    attempts: int | None = None, sleep: Callable[[float], None] = time.sleep,
    read: Callable[[Any], Any] = json.load,
) -> dict:
    """POST JSON without redirects or environment proxies; retry transient failures only."""
    # Transport retries are infrastructure policy (not part of the protocol fingerprint): v2.1 retry
    # passes use 6 attempts with 5-80 s backoff so transient gateway 429/5xx do not void a trial.
    if attempts is None:
        attempts = 6 if PROTOCOL["name"] != "matched-4096-v1" else 3
    data = json.dumps(payload).encode()
    opener = build_opener(ProxyHandler({}), NoRedirect())
    last: BaseException | None = None
    for attempt in range(attempts):
        request = Request(url, data=data, headers={"Content-Type": "application/json", **headers}, method="POST")
        try:
            with opener.open(request, timeout=timeout) as response:
                body = read(response)
        except HTTPError as exc:
            if exc.code not in RETRYABLE_HTTP and exc.code < 500:
                try:
                    detail = exc.read(4096).decode(errors="replace")
                except Exception:  # noqa: BLE001 - the status code alone still classifies the error
                    detail = ""
                if exc.code == 400 and ("context_length" in detail or "context length" in detail):
                    raise ContextLimitError("model API rejected the request: context_length_exceeded") from exc
                raise HarnessError(f"model API returned HTTP {exc.code}") from exc
            last = exc
        except (URLError, OSError, ValueError) as exc:
            last = exc
        else:
            if not isinstance(body, dict):
                raise HarnessError("model API returned a non-object response")
            return body
        if attempt + 1 < attempts:
            sleep(2**attempt if PROTOCOL["name"] == "matched-4096-v1" else 5 * 2**min(attempt, 4))
    raise HarnessError(f"model API request failed after {attempts} attempts: {last.__class__.__name__}") from last


def _read_anthropic_sse(response: Any) -> dict:
    """Reassemble a streamed Messages API response into the non-streaming message object."""
    message: dict | None = None
    blocks: dict[int, dict] = {}
    partial_json: dict[int, list[str]] = {}
    event_data: list[str] = []

    def handle(data: str) -> None:
        nonlocal message
        event = json.loads(data)
        kind = event.get("type")
        if kind == "message_start":
            message = dict(event["message"])
        elif kind == "content_block_start":
            blocks[event["index"]] = dict(event["content_block"])
        elif kind == "content_block_delta":
            block, delta = blocks[event["index"]], event["delta"]
            dtype = delta.get("type")
            if dtype == "text_delta":
                block["text"] = block.get("text", "") + delta["text"]
            elif dtype == "thinking_delta":
                block["thinking"] = block.get("thinking", "") + delta["thinking"]
            elif dtype == "signature_delta":
                block["signature"] = block.get("signature", "") + delta["signature"]
            elif dtype == "input_json_delta":
                partial_json.setdefault(event["index"], []).append(delta["partial_json"])
            elif dtype == "citations_delta":
                block.setdefault("citations", []).append(delta["citation"])
        elif kind == "content_block_stop":
            index = event["index"]
            if index in partial_json:
                raw = "".join(partial_json.pop(index))
                blocks[index]["input"] = json.loads(raw) if raw else {}
        elif kind == "message_delta":
            if message is None:
                raise ValueError("message_delta before message_start")
            message.update({k: v for k, v in event.get("delta", {}).items() if v is not None})
            usage = dict(message.get("usage") or {})
            usage.update({k: v for k, v in (event.get("usage") or {}).items() if v is not None})
            message["usage"] = usage
        elif kind == "error":
            # Mid-stream errors (e.g. overloaded) are transient transport failures: retry the call.
            raise ValueError(f"stream error: {event.get('error', {}).get('type')}")

    for raw_line in response:
        line = raw_line.decode("utf-8").rstrip("\r\n")
        if not line:
            if event_data:
                handle("\n".join(event_data))
                event_data = []
            continue
        if line.startswith("data:"):
            event_data.append(line[5:].lstrip())
    if event_data:
        handle("\n".join(event_data))
    if message is None or message.get("stop_reason") is None:
        raise ValueError("stream ended before the message completed")
    message["content"] = [blocks[index] for index in sorted(blocks)]
    return message


def _post_anthropic_stream(url: str, headers: dict[str, str], payload: dict, timeout: float, **kwargs: Any) -> dict:
    """Stream the Messages call so proxies with short non-streaming upstream timeouts (the shared gateway
    cuts non-streaming calls at 120 s) cannot void long Opus turns. Same request otherwise; the
    reassembled message is identical in shape to the non-streaming response. Infrastructure only:
    not part of the protocol fingerprint."""
    return _post_json(url, headers, {**payload, "stream": True}, timeout, read=_read_anthropic_sse, **kwargs)


def _spec_for_protocol(spec: dict) -> dict:
    if "(60 s limit)" in spec["description"]:
        return {**spec, "description": spec["description"].replace("(60 s limit)", f"({COMMAND_TIMEOUT_S} s limit)")}
    return spec


def openai_tools() -> list[dict]:
    return [{"type": "function", "function": {
        "name": spec["name"], "description": spec["description"], "parameters": spec["parameters"],
    }} for spec in map(_spec_for_protocol, TOOL_SCHEMAS)]


def anthropic_tools() -> list[dict]:
    return [{"name": spec["name"], "description": spec["description"], "input_schema": spec["parameters"]}
            for spec in map(_spec_for_protocol, TOOL_SCHEMAS)]


def _openai_call(raw: dict) -> ToolCall:
    call_id = raw["id"]
    if not isinstance(call_id, str) or not call_id:
        raise ValueError("tool call without an id")
    function = raw["function"]
    name = function["name"]
    if not isinstance(name, str) or not name:
        raise ValueError("tool call without a function name")
    raw_args = function.get("arguments")
    try:
        parsed = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
    except (ValueError, RecursionError):
        parsed = None
    if not isinstance(parsed, dict):
        parsed = None
    return ToolCall(call_id, name, parsed)


@dataclass
class OpenAIChatClient:
    """Tool-calling client for an OpenAI-compatible chat endpoint (the local Qwen4 server)."""

    base_url: str
    model_id: str
    max_tokens: int = 4096
    post: Callable[..., dict] = _post_json
    history: list[dict] = field(default_factory=list)
    api_key: str | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        self.base_url = _check_endpoint(self.base_url).rstrip("/")
        if not self.model_id.strip() or self.max_tokens <= 0:
            raise ValueError("model_id and a positive max_tokens are required")

    def start(self, instruction: str) -> None:
        self.history = [{"role": "system", "content": SYSTEM_PROMPT}, {"role": "user", "content": instruction}]

    def next_turn(self, timeout: float) -> ModelTurn:
        payload = {
            "model": self.model_id, "messages": self.history, "tools": openai_tools(),
            "tool_choice": "auto", "max_tokens": self.max_tokens,
        }
        if PROTOCOL["qwen_sampling"] == "greedy":
            payload["temperature"] = 0  # v1; v2 uses the server's stock model sampling defaults
        key = self.api_key or os.environ.get("SPLASH_API_KEY")
        headers = {"Authorization": f"Bearer {key}"} if key else {}
        started = time.monotonic()
        body = self.post(f"{self.base_url}/chat/completions", headers, payload, timeout)
        wall = time.monotonic() - started
        verified = body.get("model")
        if verified != self.model_id:
            raise HarnessError(f"requested {self.model_id!r}, endpoint reported {verified!r}")
        try:
            message = body["choices"][0]["message"]
            text = message.get("content") or ""
            raw_calls = message.get("tool_calls") or []
            if not isinstance(text, str) or not isinstance(raw_calls, list):
                raise TypeError("unexpected content types")
            calls = tuple(_openai_call(raw) for raw in raw_calls)
        except (KeyError, IndexError, TypeError, AttributeError, ValueError) as exc:
            raise HarnessError("malformed chat completion response") from exc
        entry: dict[str, Any] = {"role": "assistant", "content": text if not raw_calls else (text or None)}
        reasoning = message.get("reasoning_content")
        if reasoning is None:
            reasoning = message.get("reasoning")
        if isinstance(reasoning, str):
            entry["reasoning_content"] = reasoning
        if raw_calls:
            entry["tool_calls"] = raw_calls
        self.history.append(entry)
        return ModelTurn(text, calls, verified, read_usage(body, "openai"), wall, body["choices"][0].get("finish_reason"))

    def add_tool_results(self, results: Sequence[ToolResult]) -> None:
        for result in results:
            content = result.content
            if content.startswith("ERROR: "):
                content = json.dumps({"error": content.removeprefix("ERROR: ")})
            self.history.append({"role": "tool", "tool_call_id": result.call_id, "content": content})

    def add_user_text(self, text: str) -> None:
        self.history.append({"role": "user", "content": text})


@dataclass
class AnthropicMessagesClient:
    """Tool-use client for the Anthropic Messages API, pinned to claude-opus-4-8."""

    model_id: str = OPUS_MODEL_ID
    api_key_env: str = "ANTHROPIC_API_KEY"
    url: str = ANTHROPIC_URL
    max_tokens: int = 8192
    post: Callable[..., dict] = _post_anthropic_stream
    history: list[dict] = field(default_factory=list)

    def __post_init__(self) -> None:
        require_opus_model_id(self.model_id)  # raises ValueError for any other model, e.g. claude-opus-5-5
        _check_endpoint(self.url)
        if self.max_tokens <= 0:
            raise ValueError("max_tokens must be positive")

    def start(self, instruction: str) -> None:
        self.history = [{"role": "user", "content": instruction}]

    def next_turn(self, timeout: float) -> ModelTurn:
        key = os.environ.get(self.api_key_env)  # the key is never placed in errors or records
        if not key:
            raise HarnessError(f"missing credential environment variable {self.api_key_env}")
        payload = {
            "model": self.model_id, "max_tokens": self.max_tokens, "system": SYSTEM_PROMPT,
            "messages": self.history, "tools": anthropic_tools(),
        }
        if PROTOCOL["opus_thinking"] == "adaptive":
            payload["thinking"] = {"type": "adaptive"}
        headers = {"x-api-key": key, "anthropic-version": "2023-06-01"}
        started = time.monotonic()
        body = self.post(self.url, headers, payload, timeout)
        wall = time.monotonic() - started
        verified = body.get("model")
        if verified != self.model_id:
            raise HarnessError(f"requested {self.model_id!r}, API reported {verified!r}")
        try:
            blocks = body["content"]
            if not isinstance(blocks, list):
                raise TypeError("content is not a list")
            text = "\n".join(block["text"] for block in blocks if block.get("type") == "text")
            calls = tuple(
                ToolCall(block["id"], block["name"], block["input"] if isinstance(block.get("input"), dict) else None)
                for block in blocks if block.get("type") == "tool_use"
            )
        except (KeyError, TypeError, AttributeError) as exc:
            raise HarnessError("malformed Messages API response") from exc
        self.history.append({"role": "assistant", "content": blocks})
        return ModelTurn(text, calls, verified, read_usage(body, "anthropic"), wall, body.get("stop_reason"))

    def add_tool_results(self, results: Sequence[ToolResult]) -> None:
        self.history.append({"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": result.call_id, "content": result.content,
             "is_error": result.content.startswith("ERROR:")}
            for result in results
        ]})

    def add_user_text(self, text: str) -> None:
        self.history.append({"role": "user", "content": text})


def make_client(
    arm: str, *, qwen_base_url: str | None = None, qwen_model_id: str | None = None,
    qwen_api_key: str | None = None, opus_model_id: str = OPUS_MODEL_ID,
    max_tokens: int | None = None, opus_gateway_url: str | None = None,
):
    """Build an unstarted client. Raises ValueError for an unknown arm or a non-claude-opus-4-8 frontier model."""
    if max_tokens is not None and max_tokens <= 0:
        raise ValueError("max_tokens must be positive")
    if arm == ARM_OPUS:
        if opus_gateway_url:
            endpoint = urlsplit(_check_endpoint(opus_gateway_url))
            if endpoint.hostname not in {"localhost", "127.0.0.1", "::1"}:
                raise ValueError("the local Opus gateway must use a loopback address")
            return AnthropicMessagesClient(model_id=opus_model_id, url=opus_gateway_url,
                                           api_key_env="SWE_OPUS_GATEWAY_KEY", max_tokens=max_tokens or 8192)
        return AnthropicMessagesClient(model_id=opus_model_id, max_tokens=max_tokens or 8192)
    if arm == ARM_QWEN:
        if not qwen_base_url or not qwen_model_id:
            raise ValueError("the Qwen4 arm needs --qwen-base-url and --qwen-model-id")
        return OpenAIChatClient(base_url=qwen_base_url, model_id=qwen_model_id, api_key=qwen_api_key,
                                max_tokens=max_tokens or 4096)
    raise ValueError(f"unknown arm {arm!r}")


@dataclass(frozen=True)
class AgentOutcome:
    turns: tuple[ModelTurn, ...]
    stop_reason: str  # model_finished | output_limit | max_turns


def _estimate_tokens(results: Sequence[ToolResult]) -> int:
    return sum(len(r.content) for r in results) // 3 + 64 * len(results)


def run_agent(
    client: Any, session: Any, instruction: str, *, max_turns: int = MAX_TURNS, timeout: float | None = None,
    completed_turns: list[ModelTurn] | None = None,
) -> AgentOutcome:
    if max_turns < 1:
        raise ValueError("max_turns must be positive")
    timeout = MODEL_TIMEOUT_S if timeout is None else timeout
    client.start(instruction)
    turns = [] if completed_turns is None else completed_turns
    began = time.monotonic()
    limit_s = PROTOCOL["agent_wall_limit_s"]
    deadline = None if limit_s is None else began + limit_s
    envelope = PROTOCOL.get("context_envelope")
    base_cap = getattr(client, "max_tokens", None)
    continued = 0
    pending_input = 0  # estimated tokens appended since the last measured prompt
    for index in range(max_turns):
        call_timeout = timeout
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return AgentOutcome(tuple(turns), "wall_limit")
            call_timeout = min(timeout, remaining)
        if envelope is not None and base_cap is not None:
            last = turns[-1] if turns else None
            measured = 0 if last is None else (last.usage.prompt_tokens or 0) + (last.usage.output_tokens or 0)
            room = envelope - measured - pending_input - CONTEXT_MARGIN
            if room < MIN_TURN_OUTPUT:
                return AgentOutcome(tuple(turns), "context_limit")
            client.max_tokens = min(base_cap, room)
        try:
            turn = client.next_turn(call_timeout)
        except ContextLimitError:
            if envelope is None:
                raise
            return AgentOutcome(tuple(turns), "context_limit")
        turns.append(turn)
        pending_input = 0
        if deadline is not None and time.monotonic() >= deadline:
            return AgentOutcome(tuple(turns), "wall_limit")
        if not turn.tool_calls:
            cap = getattr(client, "max_tokens", None)
            if turn.finish_reason in ("length", "max_tokens"):
                hit = True
            elif turn.finish_reason in EXPLICIT_CLEAN_STOPS:
                hit = False
            else:
                hit = cap is not None and turn.usage.output_tokens is not None and turn.usage.output_tokens >= cap
            if hit and continued < PROTOCOL["continue_on_length"] and index + 1 < max_turns:
                continued += 1  # per-episode allowance, never reset
                client.add_user_text(LENGTH_CONTINUE_PROMPT)
                pending_input = len(LENGTH_CONTINUE_PROMPT) // 3 + 16
                continue
            if hit and index + 1 >= max_turns and continued < PROTOCOL["continue_on_length"]:
                return AgentOutcome(tuple(turns), "max_turns")
            return AgentOutcome(tuple(turns), "output_limit" if hit else "model_finished")
        results = []
        for call_index, call in enumerate(turn.tool_calls):
            if deadline is not None and time.monotonic() >= deadline:
                output = "ERROR: episode wall-clock limit reached before this call ran"
            elif call_index < MAX_CALLS_PER_TURN:
                output = session.call_tool(call.name, call.arguments)
            else:
                output = "ERROR: too many tool calls in one turn"
            results.append(ToolResult(call.call_id, call.name, output))
        client.add_tool_results(results)
        pending_input = _estimate_tokens(results)
        if deadline is not None and time.monotonic() >= deadline:
            return AgentOutcome(tuple(turns), "wall_limit")
    return AgentOutcome(tuple(turns), "max_turns")


@dataclass(frozen=True)
class TrialRecord:
    instance_id: str
    repo: str
    is_hard51: bool
    arm: str
    requested_model_id: str
    verified_model_id: str | None
    resolved: bool
    agent_wall_s: float | None
    grade_wall_s: float | None
    turns_used: int
    prompt_tokens: int | None
    cached_tokens: int | None
    completion_tokens: int | None
    reasoning_tokens: int | None
    avg_decode_tok_s: float | None
    patch_bytes: int | None
    failure_class: str  # none | model_failure | harness_failure
    stop_reason: str | None
    detail: str = ""
    protocol: str = "matched-4096-v1"
    protocol_fingerprint: str | None = None

    def to_json(self) -> dict:
        return {"schema": RESULT_SCHEMA, **asdict(self)}


def _round(value: float | None) -> float | None:
    return None if value is None else round(value, 3)


def run_trial(
    task: HarborTask, is_hard51: bool, arm: str, client_factory: Callable[[str], Any], *,
    docker_host: str = DEFAULT_DOCKER_HOST, min_free_gib: float = 6.0, keep_image: bool = True,
    max_turns: int = MAX_TURNS, work_dir: Path = DEFAULT_WORK_DIR, runner: Callable[..., Any] | None = None,
) -> TrialRecord:
    client = client_factory(arm)
    trial_dir = Path(work_dir) / arm / task.instance_id
    trial_dir.mkdir(parents=True, exist_ok=True)
    if (trial_dir / "transcript.json").exists():
        previous = trial_dir / f"previous-{uuid4().hex}"
        previous.mkdir()
        for name in ("transcript.json", "patch.diff"):
            artifact = trial_dir / name
            if artifact.exists():
                artifact.rename(previous / name)
    session = ContainerSession(task, docker_host, min_free_gib=min_free_gib, runner=runner)
    failures: list[str] = []
    outcome: AgentOutcome | None = None
    turns: list[ModelTurn] = []
    began: float | None = None
    patch: bytes | None = None
    agent_wall: float | None = None
    grade = None
    grade_wall: float | None = None
    try:
        instruction = task.read_file("instruction.md").decode("utf-8")
        session.ensure_image()
        session.open()
        began = time.monotonic()
        outcome = run_agent(client, session, instruction, max_turns=max_turns, completed_turns=turns)
        patch = session.extract_patch()
    except (HarnessError, OSError, ValueError) as exc:
        failures.append(str(exc))
    finally:
        if began is not None:
            agent_wall = time.monotonic() - began
        try:
            session.close()
        except HarnessError as exc:
            failures.append(str(exc))

    if not failures:
        try:
            grade = grade_patch_in_container(
                task, patch, docker_host=docker_host, min_free_gib=min_free_gib,
                prune_image_after_grade=not keep_image,
            )
            grade_wall = grade.container_grade_wall_s
        except HarnessError as exc:
            failures.append(str(exc))
            grade_wall = exc.container_grade_wall_s
        except (OSError, ValueError) as exc:
            failures.append(str(exc))

    if failures or grade is None:
        failure_class = "harness_failure"
    elif grade.resolved:
        failure_class = "none"
    elif PROTOCOL["name"] != "matched-4096-v1" and outcome is not None and outcome.stop_reason in BUDGET_STOPS:
        failure_class = "budget_exhausted"
    else:
        failure_class = "model_failure"
    resolved = failure_class == "none"

    decode_parts = [t.usage.decode_wall_s if t.usage.decode_wall_s is not None else t.wall_s for t in turns]
    completion = sum_known(t.usage.output_tokens for t in turns)
    decode_s = sum(decode_parts)
    record = TrialRecord(
        instance_id=task.instance_id, repo=task.repository, is_hard51=is_hard51, arm=arm,
        requested_model_id=client.model_id,
        verified_model_id=turns[-1].verified_model_id if turns else None,
        resolved=resolved, agent_wall_s=_round(agent_wall), grade_wall_s=_round(grade_wall),
        turns_used=len(turns),
        prompt_tokens=sum_known(t.usage.prompt_tokens for t in turns),
        cached_tokens=sum_known(t.usage.cached_tokens for t in turns),
        completion_tokens=completion,
        reasoning_tokens=sum_known(t.usage.reasoning_tokens for t in turns),
        avg_decode_tok_s=_round(completion / decode_s) if completion and decode_s > 0 else None,
        patch_bytes=None if patch is None else len(patch),
        failure_class=failure_class,
        stop_reason=outcome.stop_reason if outcome else None,
        detail="; ".join(failures) if failures else (grade.detail if grade else ""),
        protocol=PROTOCOL["name"], protocol_fingerprint=protocol_fingerprint(),
    )
    (trial_dir / "patch.diff").write_bytes(patch or b"")
    (trial_dir / "transcript.json").write_text(json.dumps(
        {"record": record.to_json(), "messages": client.history, "tool_log": session.log,
         "provider_finish_reasons": [turn.finish_reason for turn in turns],
         "turn_usage": [asdict(turn.usage) for turn in turns],
         "max_output_tokens_per_turn": getattr(client, "max_tokens", None), "protocol": dict(PROTOCOL, max_turns=max_turns, command_timeout_s=COMMAND_TIMEOUT_S, setup_timeout_s=SETUP_TIMEOUT_S, model_timeout_s=MODEL_TIMEOUT_S),
         "grade": asdict(grade) if grade else None}, indent=2, default=str,
    ))
    return record


def _completed_pairs(handle: BinaryIO) -> set[tuple[str, str]]:
    completed = set()
    handle.seek(0)
    while line := handle.readline():
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except (ValueError, RecursionError) as exc:
            if line.endswith(b"\n"):
                raise ValueError("invalid JSONL in the resume file") from exc
            # An interrupted write can leave a partial last record.
            handle.truncate(handle.tell() - len(line))
            break
        if (isinstance(row, dict) and row.get("schema") == RESULT_SCHEMA
                and row.get("failure_class") in ("none", "model_failure", "budget_exhausted")
                and row.get("protocol", "matched-4096-v1") == PROTOCOL["name"]
                and (PROTOCOL["name"] == "matched-4096-v1"
                     or row.get("protocol_fingerprint") == protocol_fingerprint())
                and isinstance(row.get("instance_id"), str) and isinstance(row.get("arm"), str)):
            completed.add((row["instance_id"], row["arm"]))
    return completed


def run_matrix(
    tasks: Sequence[tuple[HarborTask, bool]], arms: Sequence[str], client_factory: Callable[[str], Any], *,
    results_path: Path, resume: bool = False, **trial_kwargs: Any,
) -> list[TrialRecord]:
    results_path = Path(results_path)
    results_path.parent.mkdir(parents=True, exist_ok=True)
    records: list[TrialRecord] = []
    with results_path.open("a+b") as handle:
        # A concurrent resume can load verdicts after the current run saves them.
        fcntl.flock(handle, fcntl.LOCK_EX)
        completed = _completed_pairs(handle) if resume else set()
        needs_newline = False
        if handle.seek(0, os.SEEK_END):
            handle.seek(-1, os.SEEK_END)
            needs_newline = handle.read(1) != b"\n"
        for task, is_hard51 in tasks:
            for arm in arms:
                pair = (task.instance_id, arm)
                if pair in completed:
                    continue
                record = run_trial(task, is_hard51, arm, client_factory, **trial_kwargs)
                line = json.dumps(record.to_json(), sort_keys=True).encode() + b"\n"
                handle.write(b"\n" + line if needs_newline else line)
                handle.flush()
                needs_newline = False
                records.append(record)
                if resume and record.failure_class != "harness_failure":
                    completed.add(pair)
    return records


def read_real_manifest(path: Path = DEFAULT_MANIFEST) -> tuple[dict, ...]:
    """Validate the published real subset manifest (its own schema, not protocol's frozen one)."""
    manifest = json.loads(Path(path).read_text(encoding="utf-8"))
    rows = manifest.get("tasks")
    if manifest.get("schema") != MANIFEST_SCHEMA or not isinstance(rows, list) \
            or manifest.get("subset_size") != len(rows):
        raise ValueError("unexpected real subset manifest schema or size")
    ids = [row["instance_id"] for row in rows]
    if len(set(ids)) != len(ids):
        raise ValueError("duplicate instance IDs in the manifest")
    for row in rows:
        if not isinstance(row.get("is_hard51"), bool):
            raise ValueError(f"{row['instance_id']}: is_hard51 must be a boolean")
        if row.get("docker_image") != task_image(row["instance_id"]):
            raise ValueError(f"{row['instance_id']}: docker_image does not match the official tag")
    if sum(row["is_hard51"] for row in rows) != manifest.get("hard51_count"):
        raise ValueError("HARD-51 count does not match the manifest")
    return tuple(rows)


def load_real_subset(
    tasks_dir: Path, manifest: Path = DEFAULT_MANIFEST, *, instance_ids: Sequence[str] = (),
    limit: int | None = None,
) -> tuple[tuple[HarborTask, bool], ...]:
    rows = read_real_manifest(manifest)
    if instance_ids:
        for selector in instance_ids:
            if not any(selector in row["instance_id"] for row in rows):
                raise ValueError(f"no instance IDs match {selector!r}")
        rows = tuple(row for row in rows if any(selector in row["instance_id"] for selector in instance_ids))
    loaded = []
    for row in rows[:limit]:
        task = parse_harbor_task(Path(tasks_dir) / row["instance_id"])
        if task.image != row["docker_image"]:
            raise ValueError(f"{row['instance_id']}: Harbor task does not name the manifest image")
        loaded.append((task, row["is_hard51"]))
    return tuple(loaded)


def cleanup_image_list_command(docker: list[str]) -> list[str]:
    return docker + ["images", "--quiet", "--no-trunc", "--filter", IMAGE_FILTER]


def cleanup_image_remove_command(docker: list[str], image_ids: Sequence[str]) -> list[str]:
    return docker + ["rmi", *image_ids]


def remove_work_dir(work_dir: Path) -> bool:
    path = Path(work_dir)
    if path.name != DEFAULT_WORK_DIR.name:
        raise ValueError(f"refusing to remove {path}: the directory must be named {DEFAULT_WORK_DIR.name}")
    if path.is_symlink():
        raise ValueError("refusing to remove a symlink")
    if not path.exists():
        return False
    if not path.is_dir():
        raise ValueError(f"{path} is not a directory")
    # Older runs may have written their results under the scratch directory.
    if any(path.rglob("*.jsonl")):
        return False
    shutil.rmtree(path)
    return True


def cleanup(
    docker_host: str = DEFAULT_DOCKER_HOST, *, work_dir: Path = DEFAULT_WORK_DIR,
    runner: Callable[..., Any] | None = None,
) -> dict:
    """Remove the cached Pro V2 images and discard local scratch files unless they contain JSONL results."""
    docker = docker_prefix(docker_host)
    run = runner or run_command
    listed = run(cleanup_image_list_command(docker), timeout=120)
    if listed.returncode:
        raise HarnessError(f"cannot list {IMAGE_REPOSITORY} images: {_stderr(listed)}")
    ids = tuple(dict.fromkeys(listed.stdout.decode(errors="replace").split()))
    if not all(IMAGE_ID.fullmatch(image_id) for image_id in ids):
        raise HarnessError("unexpected output from docker images")
    if ids:
        removed = run(cleanup_image_remove_command(docker, ids), timeout=600)
        if removed.returncode:
            raise HarnessError(f"cannot remove images: {_stderr(removed)}")
    return {"images_removed": list(ids), "work_dir_removed": remove_work_dir(work_dir)}


def summarize(records: Sequence[TrialRecord]) -> dict:
    summary = {}
    for arm in ARMS:
        rows = [record for record in records if record.arm == arm]
        summary[arm] = {
            "trials": len(rows),
            "resolved": sum(record.resolved for record in rows),
            "failure_classes": dict(Counter(record.failure_class for record in rows)),
        }
    return summary


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--cleanup-images", action="store_true",
                        help="remove cached images and discard the work directory if it contains no JSONL files")
    parser.add_argument("--tasks-dir", type=Path, help="directory containing <instance_id> Harbor task folders")
    parser.add_argument("--manifest", type=Path, default=DEFAULT_MANIFEST)
    parser.add_argument("--arms", choices=("both", "qwen", "opus"), default="both")
    parser.add_argument("--instance-ids", action="append", default=[], metavar="ID[,ID...]",
                        help="run manifest tasks whose IDs contain any of these values (repeatable)")
    parser.add_argument("--limit", type=int, help="run only the first N selected manifest tasks")
    parser.add_argument("--qwen-base-url", help="OpenAI-compatible base URL serving Qwen4")
    parser.add_argument("--qwen-model-id", help="exact model ID the endpoint must report for Qwen4")
    parser.add_argument("--qwen-api-key", help="bearer token for Qwen4 (defaults to SPLASH_API_KEY)")
    parser.add_argument("--opus-model-id", default=OPUS_MODEL_ID)
    parser.add_argument("--opus-gateway-url", help="local Messages API endpoint using SWE_OPUS_GATEWAY_KEY")
    parser.add_argument("--max-tokens-per-turn", type=int, help="completion-token limit for each evaluated arm")
    parser.add_argument("--docker-host", default=DEFAULT_DOCKER_HOST)
    parser.add_argument("--work-dir", type=Path, default=DEFAULT_WORK_DIR)
    parser.add_argument("--results", type=Path, default=DEFAULT_RESULTS,
                        help="JSONL results file (default: artifacts/swebench_pro_v2/live_results.jsonl)")
    parser.add_argument("--resume", action="store_true", help="skip existing verdicts and retry harness failures")
    parser.add_argument("--max-turns", type=int, default=MAX_TURNS)
    parser.add_argument("--protocol", choices=("matched-4096-v1", "matched-v2.1", "ceiling-v2.1"), default="matched-4096-v1",
                        help="matched-v2: 32K turns with length continuation, 100 turns, 60-min agent wall, "
                             "300 s commands, stock Qwen sampling, Opus adaptive thinking (applied to both arms); "
                             "ceiling-v2.1: SUPPLEMENTARY larger ceiling for capped tasks (262,144-token envelope, "
                             "200 turns, 120-min wall), never merged into matched results")
    parser.add_argument("--min-free-gib", type=float, default=6.0)
    parser.add_argument("--keep-image", action=argparse.BooleanOptionalAction, default=True,
                        help="keep the pulled image cached across arms (default)")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.results.resolve().is_relative_to(args.work_dir.resolve()):
        parser.error("--results must be outside --work-dir so image cleanup preserves results")
    if args.cleanup_images:
        print(json.dumps(cleanup(args.docker_host, work_dir=args.work_dir), indent=2))
        return 0
    if args.tasks_dir is None:
        parser.error("--tasks-dir is required")
    if args.max_turns < 1:
        parser.error("--max-turns must be positive")
    instance_ids = tuple(value.strip() for group in args.instance_ids for value in group.split(",") if value.strip())
    if args.instance_ids and not instance_ids:
        parser.error("--instance-ids requires at least one non-empty selector")
    arms = {"both": ARMS, "qwen": (ARM_QWEN,), "opus": (ARM_OPUS,)}[args.arms]
    global COMMAND_TIMEOUT_S, SETUP_TIMEOUT_S, MODEL_TIMEOUT_S
    if args.protocol in ("matched-v2.1", "ceiling-v2.1"):
        ceiling = args.protocol == "ceiling-v2.1"
        PROTOCOL.update(name=args.protocol, continue_on_length=3, agent_wall_limit_s=7200.0 if ceiling else 3600.0,
                        qwen_sampling="stock", opus_thinking="adaptive",
                        context_envelope=262144 if ceiling else 131072)
        COMMAND_TIMEOUT_S, SETUP_TIMEOUT_S, MODEL_TIMEOUT_S = 300, 300, 1800
        if "--max-turns" not in (argv if argv is not None else sys.argv[1:]):
            args.max_turns = 200 if ceiling else 100
        if args.max_tokens_per_turn is None:
            args.max_tokens_per_turn = 32768

    def factory(arm: str):
        return make_client(arm, qwen_base_url=args.qwen_base_url, qwen_model_id=args.qwen_model_id,
                           qwen_api_key=args.qwen_api_key, opus_model_id=args.opus_model_id,
                           max_tokens=args.max_tokens_per_turn, opus_gateway_url=args.opus_gateway_url)

    try:
        for arm in arms:  # validate configuration before any Docker work
            factory(arm)
        subset = load_real_subset(args.tasks_dir, args.manifest, instance_ids=instance_ids, limit=args.limit)
        records = run_matrix(
            subset, arms, factory, results_path=args.results, resume=args.resume,
            docker_host=args.docker_host, min_free_gib=args.min_free_gib, keep_image=args.keep_image,
            max_turns=args.max_turns, work_dir=args.work_dir,
        )
    except ValueError as exc:
        parser.error(str(exc))
    print(json.dumps(summarize(records), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
