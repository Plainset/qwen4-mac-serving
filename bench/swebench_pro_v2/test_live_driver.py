"""Offline tests for the live driver: every Docker, SSH and model call is a fake."""

from copy import deepcopy
from dataclasses import replace
import io
import json
import subprocess
import tarfile
from pathlib import Path
from urllib.error import HTTPError

import pytest

from bench.swebench_pro_v2 import grader, live_driver as live, protocol
from bench.swebench_pro_v2.grader import HarnessError
from bench.swebench_pro_v2.runner import Usage

DOCKER = "ssh://user@example.invalid"
INSTANCE = (
    "instance_ansible__ansible-40ade1f84b8bb10a63576b0ac320c13f57c87d34-"
    "v6382ea168a93d80a64aab1fbd8c4f02dc5ada5bf"
)
SHA = "a" * 40
PATCH = b"diff --git a/x b/x\n--- a/x\n+++ b/x\n@@ -1 +1 @@\n-old\n+new\n"
RECORD_KEYS = {
    "schema", "instance_id", "repo", "is_hard51", "arm", "requested_model_id", "verified_model_id",
    "resolved", "agent_wall_s", "grade_wall_s", "turns_used", "prompt_tokens", "cached_tokens",
    "completion_tokens", "reasoning_tokens", "avg_decode_tok_s", "patch_bytes", "failure_class",
    "stop_reason", "detail", "protocol", "protocol_fingerprint",
}


def completed(code=0, out=b"", err=b""):
    return subprocess.CompletedProcess(args=[], returncode=code, stdout=out, stderr=err)


@pytest.fixture(autouse=True)
def no_live_calls(monkeypatch):
    """Any path that reaches a real subprocess fails loudly. Tests opt in with fakes."""

    def refuse(command, **kwargs):
        raise AssertionError(f"unexpected live command: {command[:4]}")

    monkeypatch.setattr(live, "run_command", refuse)
    monkeypatch.setattr(grader, "run_command", refuse)
    monkeypatch.setattr(live, "check_disk_free", lambda *a, **k: 100.0)
    monkeypatch.setattr(grader, "check_disk_free", lambda *a, **k: 100.0)


def make_task(root: Path, instance_id: str = INSTANCE) -> protocol.HarborTask:
    path = root / instance_id
    (path / "tests").mkdir(parents=True)
    (path / "solution").mkdir()
    for name in ("test.sh", "run_script.sh", "parser.py", "test_patch.patch"):
        (path / "tests" / name).write_text(f"# {name}\n")
    (path / "tests" / "config.json").write_text('{"fail_to_pass": [], "pass_to_pass": []}')
    (path / "instruction.md").write_text("Fix the bug in the parser.\n")
    (path / "task.toml").write_text('[agent]\nnetwork_mode = "no-network"\n')
    (path / "solution" / "gold_patch.diff").write_text("diff --git\n")
    return protocol.parse_harbor_task(path)


class FakeHost:
    """Stands in for `docker --host ssh://...`. Records every command and answers by subcommand."""

    def __init__(self, *, patch=PATCH, hidden_rc=0, file_text=b"x\nold\ny\n", exec_outputs=None):
        self.commands: list[tuple[list[str], bytes | None]] = []
        self.patch = patch
        self.hidden_rc = hidden_rc
        self.file_text = file_text
        self.exec_outputs = exec_outputs or {}

    def __call__(self, command, *, timeout, data=None):
        self.commands.append((list(command), data))
        sub = command[3]  # ["docker", "--host", host, SUBCOMMAND, ...]
        if sub != "exec":
            return completed(0)
        script = command[command.index("-c") + 1]
        if script == live.STRIP_SCRIPT:
            return completed(self.hidden_rc)
        if script == live.WORKSPACE_SCRIPT:
            return completed(0, b"/app")
        if script == live.BASE_SCRIPT:
            return completed(0, SHA.encode() + b"\n")
        if script == live.DIFF_SCRIPT:
            return completed(0, self.patch)
        if script == live.CAT_SCRIPT:
            return completed(0, self.file_text)
        return self.exec_outputs.get(script, completed(0, b"ok\n"))

    def execs(self):
        return [cmd for cmd, _ in self.commands if cmd[3] == "exec"]

    def scripts(self):
        return [cmd[cmd.index("-c") + 1] for cmd in self.execs()]


def grader_host(monkeypatch, *, code=0):
    """Fake the grader's pristine replay: it is the only place the grader calls run_command."""
    calls = []

    def run(command, *, timeout, data=None):
        calls.append((list(command), data))
        return completed(code) if command[3] == "run" else completed(0)

    monkeypatch.setattr(grader, "run_command", run)
    return calls


class ScriptedClient:
    """Model stand-in: `script(n)` returns the n-th ModelTurn."""

    def __init__(self, script, model_id="qwen4-test"):
        self.script = script
        self.model_id = model_id
        self.served = 0
        self.history: list[dict] = []
        self.results: list = []

    def start(self, instruction):
        self.history = [{"role": "user", "content": instruction}]

    def next_turn(self, timeout):
        reply = self.script(self.served)
        self.served += 1
        return reply

    def add_tool_results(self, results):
        self.results.append(list(results))


class FakeSession:
    def __init__(self):
        self.calls = []

    def call_tool(self, name, arguments):
        self.calls.append(name)
        return "ok"


def turn(*calls, text="", model="qwen4-test"):
    usage = Usage(prompt_tokens=10, cached_tokens=4, output_tokens=5, decode_wall_s=0.5)
    return live.ModelTurn(text, tuple(calls), model, usage, 0.6)


def open_session(tmp_path, host=None):
    session = live.ContainerSession(make_task(tmp_path / "tasks"), DOCKER, runner=host or FakeHost())
    session.open()
    return session


# --- sandbox: no mounts, no /tests or /solution, no network ------------------------------------

def test_agent_sandbox_has_no_network_mounts_or_hidden_paths(tmp_path):
    host = FakeHost()
    open_session(tmp_path, host)
    run_cmd = next(cmd for cmd, _ in host.commands if cmd[3] == "run")
    assert "--network=none" in run_cmd and "--pull=never" in run_cmd
    assert protocol.task_image(INSTANCE) in run_cmd
    assert not any(tok.startswith(("-v", "--volume", "--mount", "--tmpfs")) for tok in run_cmd)
    assert not any("/tests" in tok or "/solution" in tok for tok in run_cmd)


def test_hidden_paths_are_deleted_before_any_tool_runs(tmp_path):
    host = FakeHost()
    open_session(tmp_path, host)
    scripts = host.scripts()
    assert scripts[0] == live.STRIP_SCRIPT
    assert "rm -rf -- /tests /solution" in scripts[0]
    assert "test ! -L /tests" in scripts[0] and "test ! -L /solution" in scripts[0]


def test_sandbox_fails_closed_if_hidden_paths_survive(tmp_path):
    with pytest.raises(HarnessError, match="could not remove /tests and /solution"):
        open_session(tmp_path, FakeHost(hidden_rc=1))


def test_sandbox_preflights_portable_tools(tmp_path):
    host = FakeHost(exec_outputs={live.TOOL_PROBE_SCRIPT: completed(127, err=b"awk: not found")})
    with pytest.raises(HarnessError, match="agent sandbox tool prerequisites failed: awk: not found"):
        open_session(tmp_path, host)
    assert host.scripts() == [live.STRIP_SCRIPT, live.TOOL_PROBE_SCRIPT]


@pytest.mark.parametrize(("name", "args"), [
    ("read_file", {"path": "/tests/config.json"}),
    ("read_file", {"path": "../solution/gold_patch.diff"}),
    ("list_files", {"path": "/solution"}),
    ("grep_repo", {"pattern": "x", "path": "/tests"}),
    ("apply_edit", {"path": "/tests/test.sh", "old_str": "a", "new_str": "b"}),
    ("run_cmd", {"cmd": "cat /solution/gold_patch.diff"}),
    ("run_cmd", {"cmd": "ls /tests"}),
])
def test_hidden_paths_are_refused_without_running_anything(tmp_path, name, args):
    host = FakeHost()
    session = open_session(tmp_path, host)
    before = len(host.commands)
    assert session.call_tool(name, args).startswith("ERROR:")
    assert len(host.commands) == before


def test_repository_test_directory_is_not_mistaken_for_hidden_path(tmp_path):
    host = FakeHost()
    session = open_session(tmp_path, host)
    assert not session.call_tool("run_cmd", {"cmd": "pytest /app/tests/test_x.py"}).startswith("ERROR:")


def test_exactly_five_tools_are_exposed():
    assert [spec["name"] for spec in live.TOOL_SCHEMAS] == [
        "list_files", "grep_repo", "read_file", "apply_edit", "run_cmd",
    ]


@pytest.mark.parametrize("raw", ["../x", "/app/x", "a/../../b", "", "x\x00y", 7])
def test_repo_paths_are_relative_and_contained(raw):
    with pytest.raises(live.ToolError):
        live._repo_path(raw)


def test_tool_arguments_must_be_an_object(tmp_path):
    session = open_session(tmp_path)
    assert session.call_tool("read_file", None).startswith("ERROR:")
    assert session.call_tool("nope", {}).startswith("ERROR:")


def test_apply_edit_refuses_ambiguous_match_without_writing(tmp_path):
    host = FakeHost(file_text=b"old\nold\n")
    session = open_session(tmp_path, host)
    assert "occurs 2 times" in session.call_tool("apply_edit", {"path": "f", "old_str": "old", "new_str": "new"})
    assert not any(data is not None for _, data in host.commands)


def test_apply_edit_writes_a_unique_match(tmp_path):
    host = FakeHost(file_text=b"x\nold\ny\n")
    session = open_session(tmp_path, host)
    assert session.call_tool("apply_edit", {"path": "f", "old_str": "old", "new_str": "new"}) == "edited f"
    writes = [data for _, data in host.commands if data is not None]
    assert writes == [b"x\nnew\ny\n"]


@pytest.mark.parametrize("code", [124, 137])
def test_run_cmd_reports_the_sixty_second_timeout(tmp_path, code):
    host = FakeHost(exec_outputs={live.RUN_SCRIPT: completed(code, b"partial")})
    session = open_session(tmp_path, host)
    out = session.call_tool("run_cmd", {"cmd": "sleep 999"})
    assert "partial" in out and "timed out after 60 s" in out


def test_shell_tools_work_with_symlinked_workspace(tmp_path):
    repo = tmp_path.resolve() / "repo"
    repo.mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(repo, target_is_directory=True)
    subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
    (repo / "lines.txt").write_text("one\ntwo\nthree\n")

    def shell(script, *args):
        return subprocess.check_output(["sh", "-c", script, "sh", *map(str, args)])

    assert shell(live.WORKSPACE_SCRIPT, alias).decode().strip() == str(repo)
    assert shell(live.READ_SCRIPT, repo, "lines.txt", 2, 2) == b"2\ttwo\n"
    assert shell(live.GREP_SCRIPT, repo, ".", "two") == b"lines.txt:2:two\n"
    assert shell(live.RUN_SCRIPT, repo, "cat lines.txt", 5) == b"one\ntwo\nthree\n"


def test_tool_output_is_clipped(tmp_path):
    host = FakeHost(exec_outputs={live.READ_SCRIPT: completed(0, b"z" * 20000)})
    out = open_session(tmp_path, host).call_tool("read_file", {"path": "f"})
    assert len(out) < 9000 and "[truncated" in out


# --- git diff extraction and pristine re-grade ----------------------------------------------------

def test_git_diff_is_taken_against_the_base_commit(tmp_path):
    host = FakeHost()
    session = open_session(tmp_path, host)
    assert session.extract_patch() == PATCH
    diff_cmd = [cmd for cmd, _ in host.commands if cmd[3] == "exec" and live.DIFF_SCRIPT in cmd][0]
    assert diff_cmd[-2:] == ["/app", SHA]
    assert "--binary" in live.DIFF_SCRIPT and "add -N" in live.DIFF_SCRIPT
    assert "appendonlydir/**" in live.DIFF_SCRIPT and "dump.rdb" in live.DIFF_SCRIPT


def test_git_diff_includes_new_files_and_excludes_python_cache_directories(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()

    def git(*args):
        return subprocess.check_output(["git", "-C", str(repo), *args], stderr=subprocess.STDOUT)

    git("init", "-q")
    (repo / "tracked.txt").write_text("old\n")
    git("add", "tracked.txt")
    git("-c", "user.name=Tester", "-c", "user.email=tester@example.test", "commit", "-qm", "base")
    base = git("rev-parse", "HEAD").decode().strip()
    (repo / "tracked.txt").write_text("new\n")
    (repo / "new.py").write_text("new = True\n")
    for cache in ("__pycache__/root.pyc", "nested/.pytest_cache/v/cache/nodeids", "nested/__pycache__/test.pyc"):
        file = repo / cache
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text("generated\n")
    git("add", "--force", "__pycache__/root.pyc")
    diff = subprocess.check_output(["sh", "-c", live.DIFF_SCRIPT, "sh", str(repo), base])
    assert b"diff --git a/new.py b/new.py" in diff
    assert b"diff --git a/tracked.txt b/tracked.txt" in diff
    assert b"__pycache__" not in diff and b".pytest_cache" not in diff


def test_pristine_grade_is_network_none_mounts_nothing_and_ships_tests_by_stdin(tmp_path, monkeypatch):
    calls = grader_host(monkeypatch, code=0)
    task = make_task(tmp_path / "tasks")
    grade = grader.grade_patch_in_container(task, PATCH, docker_host=DOCKER, min_free_gib=1)
    assert grade.resolved is True
    command, data = calls[0]
    assert "--network=none" in command and "--pull=never" in command and "-i" in command
    assert not any(tok.startswith(("-v", "--volume", "--mount")) for tok in command)
    with tarfile.open(fileobj=io.BytesIO(data)) as archive:
        names = set(archive.getnames())
        assert {"tests/test.sh", "tests/config.json", "tmp/sbp-model.patch"} <= names
        assert archive.extractfile("tmp/sbp-model.patch").read() == PATCH
        assert not any(name.startswith("solution") for name in names)


@pytest.mark.parametrize(("code", "resolved", "applied"), [(0, True, True), (10, False, True), (11, False, False)])
def test_reward_exit_codes_map_to_verdicts(tmp_path, monkeypatch, code, resolved, applied):
    grader_host(monkeypatch, code=code)
    grade = grader.grade_patch_in_container(make_task(tmp_path / "tasks"), PATCH, docker_host=DOCKER, min_free_gib=1)
    assert (grade.resolved, grade.patch_applied) == (resolved, applied)


def test_reward_replay_reads_the_verifier_reward_file():
    assert "/logs/verifier/reward.txt" in grader.REPLAY and "1:0)" in grader.REPLAY


def test_unexpected_verifier_exit_is_a_harness_error(tmp_path, monkeypatch):
    grader_host(monkeypatch, code=12)
    with pytest.raises(HarnessError):
        grader.grade_patch_in_container(make_task(tmp_path / "tasks"), PATCH, docker_host=DOCKER, min_free_gib=1)


# --- model arms ------------------------------------------------------------------------------------

def test_opus_arm_rejects_claude_opus_5_5():
    with pytest.raises(ValueError, match="claude-opus-4-8"):
        live.AnthropicMessagesClient(model_id="claude-opus-5-5")
    with pytest.raises(ValueError):
        live.make_client(live.ARM_OPUS, opus_model_id="claude-opus-5-5")


def test_opus_arm_defaults_to_claude_opus_4_8():
    assert live.make_client(live.ARM_OPUS).model_id == "claude-opus-4-8"


def test_qwen_arm_needs_its_endpoint_and_model():
    with pytest.raises(ValueError):
        live.make_client(live.ARM_QWEN)


def test_anthropic_mismatched_model_is_a_harness_failure(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test-secret")
    client = live.AnthropicMessagesClient(post=lambda *a: {"model": "claude-opus-5-5", "content": []})
    client.start("fix it")
    with pytest.raises(HarnessError, match="claude-opus-4-8") as caught:
        client.next_turn(5)
    assert "sk-test-secret" not in str(caught.value)


def test_anthropic_missing_key_is_a_harness_failure(monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    client = live.AnthropicMessagesClient(post=lambda *a: {})
    client.start("fix it")
    with pytest.raises(HarnessError, match="ANTHROPIC_API_KEY"):
        client.next_turn(5)


def test_openai_turn_parses_tool_calls_usage_and_verified_model():
    seen = []
    body = {
        "model": "qwen4-test",
        "choices": [{"finish_reason": "tool_calls", "message": {"content": "", "tool_calls": [{
            "id": "t1", "type": "function",
            "function": {"name": "list_files", "arguments": '{"path": "."}'},
        }]}}],
        "usage": {"prompt_tokens": 100, "completion_tokens": 20,
                  "prompt_tokens_details": {"cached_tokens": 40},
                  "completion_tokens_details": {"reasoning_tokens": 5}},
        "timings": {"predicted_ms": 500.0},
    }
    client = live.OpenAIChatClient(
        "http://127.0.0.1:8080/v1", "qwen4-test",
        post=lambda url, headers, payload, timeout: seen.append(url) or body,
    )
    client.start("fix it")
    reply = client.next_turn(5)
    assert seen == ["http://127.0.0.1:8080/v1/chat/completions"]
    assert reply.finish_reason == "tool_calls"
    assert reply.verified_model_id == "qwen4-test"
    assert reply.tool_calls == (live.ToolCall("t1", "list_files", {"path": "."}),)
    usage = reply.usage
    assert (usage.prompt_tokens, usage.cached_tokens, usage.output_tokens, usage.reasoning_tokens) == (100, 40, 20, 5)
    assert usage.decode_wall_s == 0.5


@pytest.mark.parametrize("content", [None, ""])
def test_splash_turn_replays_reasoning_and_recovers_from_invalid_tool_arguments(tmp_path, content):
    raw_calls = [
        {"id": f"t{i}", "type": "function", "function": {"name": "list_files", "arguments": arguments}}
        for i, arguments in enumerate(['{"path":', [], None, "", '{"path":"."}'])
    ]
    replies = iter([
        {"content": content, "reasoning_content": "Inspect the files first.", "tool_calls": raw_calls},
        {"content": "done"},
    ])
    requests = []

    def post(url, headers, payload, timeout):
        requests.append(deepcopy(payload))
        return {"model": "qwen4-test", "choices": [{"message": next(replies)}]}

    host = FakeHost()
    session = open_session(tmp_path, host)
    client = live.OpenAIChatClient("http://127.0.0.1:8080/v1", "qwen4-test", post=post)
    outcome = live.run_agent(client, session, "fix it")
    assert outcome.stop_reason == "model_finished" and len(outcome.turns) == 2
    assert outcome.turns[0].text == ""
    assistant, *results = requests[1]["messages"][2:]
    assert assistant == {
        "role": "assistant", "content": None, "reasoning_content": "Inspect the files first.",
        "tool_calls": raw_calls,
    }
    assert [r["tool_call_id"] for r in results] == [call["id"] for call in raw_calls]
    assert all(r["role"] == "tool" for r in results)
    assert all(json.loads(r["content"]) == {"error": "tool arguments must be a JSON object"} for r in results[:-1])
    assert results[-1]["content"] == "ok\n"
    assert host.scripts().count(live.LIST_SCRIPT) == 1


@pytest.mark.parametrize(("explicit", "env", "expected"), [
    ("from-cli", "from-env", {"Authorization": "Bearer from-cli"}),
    (None, "from-env", {"Authorization": "Bearer from-env"}),
    (None, None, {}),
])
def test_splash_bearer_auth(monkeypatch, explicit, env, expected):
    monkeypatch.delenv("SPLASH_API_KEY", raising=False)
    if env:
        monkeypatch.setenv("SPLASH_API_KEY", env)
    client = live.make_client(
        live.ARM_QWEN, qwen_base_url="http://127.0.0.1:8080/v1", qwen_model_id="qwen4-test",
        qwen_api_key=explicit,
    )
    seen = []

    def post(url, headers, payload, timeout):
        seen.append(headers)
        return {"model": "qwen4-test", "choices": [{"message": {"content": "done"}}]}

    client.post = post
    client.start("fix it")
    client.next_turn(5)
    assert seen == [expected]
    assert "from-cli" not in repr(client) and "from-env" not in repr(client)


def test_openai_wrong_model_is_a_harness_failure():
    client = live.OpenAIChatClient("http://127.0.0.1:8080/v1", "qwen4-test",
                                   post=lambda *a: {"model": "other", "choices": []})
    client.start("fix it")
    with pytest.raises(HarnessError):
        client.next_turn(5)


def test_transient_http_errors_retry_and_client_errors_do_not(monkeypatch):
    class FakeOpener:
        def __init__(self, errors):
            self.errors = list(errors)
            self.calls = 0

        def open(self, request, timeout):
            self.calls += 1
            raise self.errors.pop(0)

    retried = FakeOpener([HTTPError("u", 500, "x", None, None)] * 3)
    monkeypatch.setattr(live, "build_opener", lambda *handlers: retried)
    sleeps = []
    with pytest.raises(HarnessError):
        live._post_json("https://api.example.test/v1", {}, {}, 5, sleep=sleeps.append)
    assert retried.calls == 3 and sleeps == [1, 2]

    rejected = FakeOpener([HTTPError("u", 400, "x", None, None)])
    monkeypatch.setattr(live, "build_opener", lambda *handlers: rejected)
    with pytest.raises(HarnessError, match="HTTP 400"):
        live._post_json("https://api.example.test/v1", {}, {}, 5, sleep=sleeps.append)
    assert rejected.calls == 1


# --- agent loop ------------------------------------------------------------------------------------

@pytest.mark.parametrize("options, expected", [({}, 25), ({"max_turns": 2}, 2)])
def test_agent_loop_caps_model_turns(options, expected):
    session = FakeSession()
    client = ScriptedClient(lambda n: turn(live.ToolCall(f"c{n}", "list_files", {"path": "."})))
    outcome = live.run_agent(client, session, "fix it", **options)
    assert len(outcome.turns) == expected and outcome.stop_reason == "max_turns"
    assert len(session.calls) == expected


def test_plain_reply_ends_the_loop_without_tools():
    client = ScriptedClient(lambda n: turn(text="done"))
    outcome = live.run_agent(client, FakeSession(), "fix it")
    assert outcome.stop_reason == "model_finished" and len(outcome.turns) == 1


# --- trial records and failure classes -----------------------------------------------------------

def run_one(tmp_path, monkeypatch, *, grade_code=0, keep_image=True, arm=live.ARM_QWEN):
    host = FakeHost()
    grade_calls = grader_host(monkeypatch, code=grade_code)
    client = ScriptedClient(
        lambda n: turn(live.ToolCall("c1", "list_files", {"path": "."})) if n == 0 else turn(text="done"),
        model_id="claude-opus-4-8" if arm == live.ARM_OPUS else "qwen4-test",
    )
    record = live.run_trial(
        make_task(tmp_path / "tasks"), True, arm, lambda _arm: client, docker_host=DOCKER,
        keep_image=keep_image, work_dir=tmp_path / "work", runner=host,
    )
    return record, host, grade_calls


def test_full_trial_records_every_field_and_resolves(tmp_path, monkeypatch):
    record, host, _ = run_one(tmp_path, monkeypatch)
    data = record.to_json()
    assert set(data) == RECORD_KEYS
    assert data["resolved"] is True and data["failure_class"] == "none"
    assert data["turns_used"] == 2 and data["verified_model_id"] == "qwen4-test"
    assert data["patch_bytes"] == len(PATCH)
    assert data["completion_tokens"] == 10 and data["prompt_tokens"] == 20
    assert data["avg_decode_tok_s"] == 10.0
    assert data["repo"] == "ansible/ansible" and data["is_hard51"] is True


@pytest.mark.parametrize(("code", "failure"), [(10, "model_failure"), (11, "model_failure"), (12, "harness_failure")])
def test_grade_codes_map_to_failure_classes(tmp_path, monkeypatch, code, failure):
    record, _, _ = run_one(tmp_path, monkeypatch, grade_code=code)
    assert record.resolved is False and record.failure_class == failure


def test_agent_container_is_removed_and_grade_never_touches_it(tmp_path, monkeypatch):
    record, host, grade_calls = run_one(tmp_path, monkeypatch)
    sandbox = next(cmd[cmd.index("--name") + 1] for cmd, _ in host.commands if cmd[3] == "run")
    assert any(cmd[3] == "rm" and sandbox in cmd for cmd, _ in host.commands)
    assert all(sandbox not in cmd for cmd, _ in grade_calls)


def test_keep_image_true_never_removes_the_cached_image(tmp_path, monkeypatch):
    _, _, grade_calls = run_one(tmp_path, monkeypatch, keep_image=True)
    assert not any("rmi" in cmd for cmd, _ in grade_calls)


def test_keep_image_false_prunes_after_grading(tmp_path, monkeypatch):
    _, _, grade_calls = run_one(tmp_path, monkeypatch, keep_image=False)
    assert any("rmi" in cmd for cmd, _ in grade_calls)


def test_harness_failure_before_grading_skips_the_verifier(tmp_path, monkeypatch):
    host = FakeHost(hidden_rc=1)
    grade_calls = grader_host(monkeypatch, code=0)
    record = live.run_trial(
        make_task(tmp_path / "tasks"), False, live.ARM_QWEN,
        lambda _arm: ScriptedClient(lambda n: turn(text="done")), docker_host=DOCKER,
        work_dir=tmp_path / "work", runner=host,
    )
    assert record.failure_class == "harness_failure" and record.resolved is False
    assert grade_calls == [] and record.patch_bytes is None


def test_resume_skips_completed_pairs_and_retries_incomplete_records(tmp_path, monkeypatch):
    record, _, _ = run_one(tmp_path, monkeypatch)
    task = protocol.parse_harbor_task(tmp_path / "tasks" / INSTANCE)
    opus_failure = replace(record, arm=live.ARM_OPUS, resolved=False, failure_class="harness_failure")
    results = tmp_path / "results.jsonl"
    previous_lines = [json.dumps(row.to_json()) for row in (record, opus_failure)]
    results.write_text("\n".join(previous_lines) + '\n{"instance_id"')
    calls = []

    def run_trial(task, hard51, arm, factory, **kwargs):
        calls.append((task.instance_id, arm))
        return replace(record, arm=arm, resolved=False, failure_class="model_failure")

    monkeypatch.setattr(live, "run_trial", run_trial)
    options = {"results_path": results, "resume": True}
    assert len(live.run_matrix([(task, True)], live.ARMS, None, **options)) == 1
    assert live.run_matrix([(task, True)], live.ARMS, None, **options) == []
    assert calls == [(INSTANCE, live.ARM_OPUS)]
    lines = results.read_text().splitlines()
    assert lines[:2] == previous_lines
    assert json.loads(lines[2])["failure_class"] == "model_failure"


def test_resume_rejects_corrupt_complete_lines(tmp_path):
    results = tmp_path / "results.jsonl"
    results.write_text("invalid\n")
    with pytest.raises(ValueError, match="invalid JSONL"):
        live.run_matrix([], live.ARMS, None, results_path=results, resume=True)
    assert results.read_text() == "invalid\n"


# --- cleanup and manifest --------------------------------------------------------------------------

def test_cleanup_image_command_construction():
    docker = ["docker", "--host", DOCKER]
    assert live.cleanup_image_list_command(docker) == docker + [
        "images", "--quiet", "--no-trunc", "--filter", "reference=ghcr.io/scaleapi/swe-bench_pro-v2:*",
    ]
    image = "sha256:" + "b" * 64
    assert live.cleanup_image_remove_command(docker, [image]) == docker + ["rmi", image]


def test_cleanup_removes_pro_v2_images_and_only_the_work_dir(tmp_path):
    work = tmp_path / "swebench_pro_v2_work"
    work.mkdir()
    (work / "patch.diff").write_bytes(PATCH)
    results = tmp_path / "artifacts" / "live_results.jsonl"
    results.parent.mkdir()
    results.write_text("{}\n")
    calls = []

    def run(command, *, timeout, data=None):
        calls.append(list(command))
        if "images" in command:
            return completed(0, ("a" * 12 + "\n" + "b" * 64 + "\n" + "a" * 12 + "\n").encode())
        return completed(0)

    summary = live.cleanup(DOCKER, work_dir=work, runner=run)
    assert calls[1][3:] == ["rmi", "a" * 12, "b" * 64]
    assert summary == {"images_removed": ["a" * 12, "b" * 64], "work_dir_removed": True}
    assert not work.exists()
    assert results.read_text() == "{}\n"


def test_cleanup_preserves_legacy_results(tmp_path):
    work = tmp_path / live.DEFAULT_WORK_DIR.name
    work.mkdir()
    results = work / "results.jsonl"
    results.write_text("{}\n")
    summary = live.cleanup(DOCKER, work_dir=work, runner=lambda *args, **kwargs: completed())
    assert summary == {"images_removed": [], "work_dir_removed": False}
    assert results.read_text() == "{}\n"


def test_cli_rejects_results_inside_scratch(tmp_path, capsys):
    with pytest.raises(SystemExit) as exc:
        live.main(["--work-dir", str(tmp_path), "--results", str(tmp_path / "saved.jsonl"), "--cleanup-images"])
    assert exc.value.code == 2
    assert "--results must be outside --work-dir" in capsys.readouterr().err


def test_cleanup_refuses_to_delete_other_directories(tmp_path):
    other = tmp_path / "home"
    other.mkdir()
    with pytest.raises(ValueError, match="must be named"):
        live.remove_work_dir(other)
    assert other.exists()


def test_real_manifest_matches_its_declared_counts_and_images():
    rows = live.read_real_manifest()
    assert len(rows) == 12
    assert sum(row["is_hard51"] for row in rows) == 6
    assert all(row["docker_image"] == protocol.task_image(row["instance_id"]) for row in rows)


def test_cli_selects_three_python_tasks_before_loading_other_folders(tmp_path, monkeypatch):
    selected = [row["instance_id"] for row in live.read_real_manifest()
                if protocol.REPOSITORY_LANGUAGES[protocol.repository_for(row["instance_id"])] == "Python"]
    for instance_id in selected:
        make_task(tmp_path, instance_id)
    assert len(selected) == 3

    def run_matrix(tasks, arms, factory, **options):
        assert [task.instance_id for task, _ in tasks] == selected
        assert arms == (live.ARM_QWEN,)
        assert factory(live.ARM_QWEN).api_key == "from-cli"
        assert options["resume"] is True
        assert options["max_turns"] == 25
        assert options["results_path"] == live.DEFAULT_RESULTS
        assert not options["results_path"].is_relative_to(options["work_dir"])
        return []

    monkeypatch.setattr(live, "run_matrix", run_matrix)
    assert live.main([
        "--tasks-dir", str(tmp_path), "--arms", "qwen", "--qwen-base-url", "http://127.0.0.1:8080/v1",
        "--qwen-model-id", "qwen4-test", "--qwen-api-key", "from-cli", "--resume",
        "--instance-ids", f"openlibrary,{INSTANCE}", "--instance-ids", "qutebrowser",
    ]) == 0


def test_unknown_instance_selector_fails_before_loading_tasks(tmp_path):
    with pytest.raises(ValueError, match="no instance IDs match"):
        live.load_real_subset(tmp_path, instance_ids=("ansible", "bad-selector"))


def test_tool_transport_failure_preserves_completed_model_turn(tmp_path, monkeypatch):
    host = FakeHost()
    grade_calls = grader_host(monkeypatch)

    def fail_list(command, *, timeout, data=None):
        if live.LIST_SCRIPT in command:
            raise live.HarnessError("transport failed")
        return host(command, timeout=timeout, data=data)

    record = live.run_trial(
        make_task(tmp_path / "tasks"), False, live.ARM_QWEN,
        lambda _: ScriptedClient(lambda _: turn(live.ToolCall("c1", "list_files", {}))),
        docker_host=DOCKER, work_dir=tmp_path / "work", runner=fail_list,
    )
    assert record.failure_class == "harness_failure" and not grade_calls
    assert record.turns_used == 1 and record.completion_tokens == 5
    assert record.verified_model_id == "qwen4-test" and record.agent_wall_s is not None


def test_matched_v2_continues_after_length_without_tool_call(monkeypatch):
    from bench.swebench_pro_v2 import live_driver as ld
    from types import SimpleNamespace
    monkeypatch.setitem(ld.PROTOCOL, "continue_on_length", 2)

    class Client:
        max_tokens = 10
        def __init__(self):
            self.history, self.n = [], 0
        def start(self, instruction):
            self.history = [instruction]
        def next_turn(self, timeout):
            self.n += 1
            usage = SimpleNamespace(output_tokens=10 if self.n == 1 else 3)
            calls = (ld.ToolCall("c1", "list_files", {}),) if self.n == 2 else ()
            return SimpleNamespace(tool_calls=calls, finish_reason=None, usage=usage)
        def add_user_text(self, text):
            self.history.append(("user", text))
        def add_tool_results(self, results):
            self.history.append(("tool", len(results)))

    class Session:
        def call_tool(self, name, args):
            return "ok"

    client = Client()
    outcome = ld.run_agent(client, Session(), "fix it", max_turns=5)
    assert outcome.stop_reason == "model_finished"
    assert len(outcome.turns) == 3
    assert ("user", ld.LENGTH_CONTINUE_PROMPT) in client.history


def test_v1_default_still_stops_on_length(monkeypatch):
    from bench.swebench_pro_v2 import live_driver as ld
    from types import SimpleNamespace
    monkeypatch.setitem(ld.PROTOCOL, "continue_on_length", 0)

    class Client:
        max_tokens = 10
        def start(self, instruction): pass
        def next_turn(self, timeout):
            return SimpleNamespace(tool_calls=(), finish_reason=None, usage=SimpleNamespace(output_tokens=10))

    outcome = ld.run_agent(Client(), object(), "x", max_turns=5)
    assert outcome.stop_reason == "output_limit" and len(outcome.turns) == 1


def _v21_client(outputs, prompt=1000, finish=None, calls_on=()):
    from bench.swebench_pro_v2 import live_driver as ld
    from types import SimpleNamespace

    class Client:
        max_tokens = 32768
        def __init__(self):
            self.history, self.n, self.caps = [], 0, []
        def start(self, instruction): self.history = [instruction]
        def next_turn(self, timeout):
            self.caps.append(self.max_tokens)
            out = outputs[min(self.n, len(outputs) - 1)]
            self.n += 1
            calls = (ld.ToolCall(f"c{self.n}", "list_files", {}),) if self.n in calls_on else ()
            return SimpleNamespace(tool_calls=calls, finish_reason=finish,
                                   usage=SimpleNamespace(output_tokens=out, prompt_tokens=prompt))
        def add_user_text(self, text): self.history.append(("user", text))
        def add_tool_results(self, results): self.history.append(("tool", len(results)))
    return Client()


class _Session:
    def call_tool(self, name, args): return "ok"


def test_v21_continuation_allowance_is_per_episode(monkeypatch):
    from bench.swebench_pro_v2 import live_driver as ld
    monkeypatch.setitem(ld.PROTOCOL, "continue_on_length", 3)
    monkeypatch.setitem(ld.PROTOCOL, "context_envelope", None)
    # length, tool, length, tool, length, tool, length -> 4th length stop exhausts the allowance
    c = _v21_client([32768, 5, 32768, 5, 32768, 5, 32768], calls_on=(2, 4, 6))
    out = ld.run_agent(c, _Session(), "x", max_turns=20)
    assert out.stop_reason == "output_limit" and len(out.turns) == 7


def test_v21_context_envelope_clips_request_and_stops(monkeypatch):
    from bench.swebench_pro_v2 import live_driver as ld
    monkeypatch.setitem(ld.PROTOCOL, "continue_on_length", 0)
    monkeypatch.setitem(ld.PROTOCOL, "context_envelope", 131072)
    c = _v21_client([100, 100], prompt=110000, calls_on=(1,))
    out = ld.run_agent(c, _Session(), "x", max_turns=10)
    assert c.caps[0] == 32768 and c.caps[1] < 131072 - 110000
    c2 = _v21_client([100], prompt=126000, calls_on=(1,))
    out2 = ld.run_agent(c2, _Session(), "x", max_turns=10)
    assert out2.stop_reason == "context_limit" and len(out2.turns) == 1


def test_v21_explicit_clean_stop_at_cap_is_not_length(monkeypatch):
    from bench.swebench_pro_v2 import live_driver as ld
    monkeypatch.setitem(ld.PROTOCOL, "continue_on_length", 3)
    monkeypatch.setitem(ld.PROTOCOL, "context_envelope", None)
    c = _v21_client([32768], finish="stop")
    assert ld.run_agent(c, _Session(), "x", max_turns=5).stop_reason == "model_finished"


def test_v21_no_continuation_on_last_turn(monkeypatch):
    from bench.swebench_pro_v2 import live_driver as ld
    monkeypatch.setitem(ld.PROTOCOL, "continue_on_length", 3)
    monkeypatch.setitem(ld.PROTOCOL, "context_envelope", None)
    c = _v21_client([32768])
    out = ld.run_agent(c, _Session(), "x", max_turns=1)
    assert out.stop_reason == "max_turns" and ("user", ld.LENGTH_CONTINUE_PROMPT) not in c.history


def test_v21_wall_deadline_skips_tools_after_deadline(monkeypatch):
    from bench.swebench_pro_v2 import live_driver as ld
    monkeypatch.setitem(ld.PROTOCOL, "agent_wall_limit_s", 0.0001)
    monkeypatch.setitem(ld.PROTOCOL, "context_envelope", None)
    ran = []
    class S:
        def call_tool(self, name, args): ran.append(name); return "ok"
    import time as _t
    c = _v21_client([5], calls_on=(1,))
    orig = c.next_turn
    def slow(timeout):
        _t.sleep(0.01); return orig(timeout)
    c.next_turn = slow
    out = ld.run_agent(c, S(), "x", max_turns=5)
    assert out.stop_reason == "wall_limit" and ran == []


def _sse(*events):
    import io
    lines = []
    for event in events:
        lines += [f"event: {event['type']}\n".encode(), f"data: {json.dumps(event)}\n".encode(), b"\n"]
    return io.BytesIO(b"".join(lines))


def test_anthropic_sse_reassembles_thinking_text_and_tool_use():
    body = live._read_anthropic_sse(_sse(
        {"type": "message_start", "message": {"id": "m1", "model": "claude-opus-4-8", "role": "assistant",
                                              "content": [], "stop_reason": None,
                                              "usage": {"input_tokens": 10, "output_tokens": 1}}},
        {"type": "content_block_start", "index": 0, "content_block": {"type": "thinking", "thinking": ""}},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "thinking_delta", "thinking": "hm"}},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "signature_delta", "signature": "sig"}},
        {"type": "content_block_stop", "index": 0},
        {"type": "ping"},
        {"type": "content_block_start", "index": 1, "content_block": {"type": "text", "text": ""}},
        {"type": "content_block_delta", "index": 1, "delta": {"type": "text_delta", "text": "Run "}},
        {"type": "content_block_delta", "index": 1, "delta": {"type": "text_delta", "text": "it."}},
        {"type": "content_block_stop", "index": 1},
        {"type": "content_block_start", "index": 2,
         "content_block": {"type": "tool_use", "id": "t1", "name": "bash", "input": {}}},
        {"type": "content_block_delta", "index": 2, "delta": {"type": "input_json_delta", "partial_json": "{\"cmd"}},
        {"type": "content_block_delta", "index": 2, "delta": {"type": "input_json_delta", "partial_json": "\": \"ls\"}"}},
        {"type": "content_block_stop", "index": 2},
        {"type": "message_delta", "delta": {"stop_reason": "tool_use", "stop_sequence": None},
         "usage": {"output_tokens": 42}},
        {"type": "message_stop"},
    ))
    assert body["model"] == "claude-opus-4-8" and body["stop_reason"] == "tool_use"
    assert body["usage"] == {"input_tokens": 10, "output_tokens": 42}
    assert body["content"] == [
        {"type": "thinking", "thinking": "hm", "signature": "sig"},
        {"type": "text", "text": "Run it."},
        {"type": "tool_use", "id": "t1", "name": "bash", "input": {"cmd": "ls"}},
    ]


def test_anthropic_sse_error_and_truncation_are_retryable():
    start = {"type": "message_start", "message": {"model": "claude-opus-4-8", "content": [], "usage": {}}}
    with pytest.raises(ValueError):
        live._read_anthropic_sse(_sse(start, {"type": "error", "error": {"type": "overloaded_error"}}))
    with pytest.raises(ValueError):
        live._read_anthropic_sse(_sse(start))  # no message_delta / stop_reason


def test_opus_client_streams_by_default(monkeypatch):
    seen = {}

    def fake_post(url, headers, payload, timeout, **kwargs):
        seen.update(payload=payload, read=kwargs.get("read"))
        return {"model": "claude-opus-4-8", "content": [], "stop_reason": "end_turn", "usage": {}}

    monkeypatch.setattr(live, "_post_json", fake_post)
    assert live.AnthropicMessagesClient().post is live._post_anthropic_stream
    live._post_anthropic_stream("https://api.example.test/v1/messages", {}, {"model": "x"}, 5)
    assert seen["payload"] == {"model": "x", "stream": True} and seen["read"] is live._read_anthropic_sse


def test_ceiling_protocol_is_separate_and_matched_fingerprint_unchanged():
    d = live
    assert d.build_parser().parse_args(["--protocol", "ceiling-v2.1"]).protocol == "ceiling-v2.1"
    saved = (dict(d.PROTOCOL), d.COMMAND_TIMEOUT_S, d.SETUP_TIMEOUT_S, d.MODEL_TIMEOUT_S)
    try:
        d.COMMAND_TIMEOUT_S, d.SETUP_TIMEOUT_S, d.MODEL_TIMEOUT_S = 300, 300, 1800
        d.PROTOCOL.update(name="matched-v2.1", continue_on_length=3, agent_wall_limit_s=3600.0,
                          qwen_sampling="stock", opus_thinking="adaptive", context_envelope=131072)
        assert d.protocol_fingerprint() == "9f1384e993d55fd7"
        d.PROTOCOL.update(name="ceiling-v2.1", agent_wall_limit_s=7200.0, context_envelope=262144)
        assert d.protocol_fingerprint() != "9f1384e993d55fd7"
    finally:
        d.PROTOCOL.clear(); d.PROTOCOL.update(saved[0])
        d.COMMAND_TIMEOUT_S, d.SETUP_TIMEOUT_S, d.MODEL_TIMEOUT_S = saved[1:]
