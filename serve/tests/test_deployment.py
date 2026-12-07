"""Offline checks for the deployment's launchers, readiness, rollback and smoke tools."""

from email.message import Message
from io import BytesIO
import json
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import rollback
import serve_router
import smoke_test


MODEL = "local/matched"
ROUTER = "http://127.0.0.1:18197/v1"
PRIMARY = "http://primary.invalid:18195/v1"
REPLICA_ROOT = "http://replica.invalid:18196"
HERE = Path(__file__).resolve().parent
SERVE = HERE.parent


def envelope(kind, choice):
    return {"id": "chatcmpl-1", "object": kind, "model": MODEL, "created": 1, "choices": [choice]}


def tool_response(arguments='{"value":"replica-smoke"}'):
    call = {"type": "function", "id": "call-1",
            "function": {"name": "echo_value", "arguments": arguments}}
    return envelope("chat.completion", {
        "index": 0, "finish_reason": "tool_calls", "message": {"role": "assistant", "tool_calls": [call]},
    })


def text_stream():
    content = envelope("chat.completion.chunk", {
        "index": 0, "finish_reason": None, "delta": {"role": "assistant", "content": "Ready"},
    })
    end = envelope("chat.completion.chunk", {"index": 0, "finish_reason": "stop", "delta": {}})
    return f": keepalive\r\n\r\ndata: {json.dumps(content)}\r\n\r\ndata: {json.dumps(end)}\n\ndata: [DONE]\n\n".encode()


def recorder(directory):
    """A stub executable that prints its argv one argument per line."""
    path = directory / "record-args"
    path.write_text('#!/bin/bash\nprintf "%s\\n" "$@"\n')
    path.chmod(0o700)
    return path


def splash_env(tmp_path, python, **overrides):
    env = {"PATH": "/usr/bin:/bin", "SPLASH_PYTHON": str(python), "SPLASH_HOME": str(tmp_path),
           "SPLASH_SOURCE": str(tmp_path), "SPLASH_MODEL_DIR": str(tmp_path / "model"),
           "SPLASH_API_KEY": "fixture"}
    env.update(overrides)
    return env


@pytest.mark.parametrize("arguments", ['{"value": 4}', "oops", {"value": "replica-smoke"}])
def test_tool_rejects_invalid_arguments(arguments):
    with pytest.raises(ValueError):
        smoke_test.validate_tool(json.dumps(tool_response(arguments)), MODEL)


@pytest.mark.parametrize("stream", [
    text_stream().removesuffix(b"data: [DONE]\n\n"),
    text_stream().removesuffix(b"\n"),
    text_stream() + b"data: {}\n\n",
    b"data: [DONE]\n\n",
])
def test_stream_rejects_incomplete_or_invalid_sse(stream):
    with pytest.raises(ValueError):
        smoke_test.validate_stream(BytesIO(stream), MODEL)


def test_smoke_posts_both_requests(monkeypatch, capsys):
    def reply(raw, content_type):
        response = BytesIO(raw)
        response.status = 200
        response.headers = Message()
        response.headers["Content-Type"] = content_type
        response.headers["X-Routed-Host"] = "m4"
        return response

    opener = Mock()
    opener.open.side_effect = [
        reply(json.dumps(tool_response()).encode(), "application/json"),
        reply(text_stream(), "text/event-stream"),
    ]
    monkeypatch.setattr(smoke_test, "build_opener", lambda *_: opener)
    monkeypatch.setenv("SPLASH_API_KEY", "fixture")
    smoke_test.run(SimpleNamespace(router_url=ROUTER.removesuffix("/v1"), model=MODEL, target="m4", timeout=2))
    first, second = [call.args[0] for call in opener.open.call_args_list]
    assert first.get_method() == second.get_method() == "POST"
    assert second.full_url == first.full_url == ROUTER + "/chat/completions"
    assert first.get_header("Authorization") == "Bearer fixture"
    assert second.get_header("X-target-host") == "m4"
    assert json.loads(first.data)["tool_choice"]["function"]["name"] == "echo_value"
    assert json.loads(second.data)["stream"] is True
    assert capsys.readouterr().out.splitlines() == ["tool call passed via m4", "streaming chat passed via m4"]


def test_smoke_rejects_wrong_target(monkeypatch):
    opener = Mock()
    response = BytesIO()
    response.status = 200
    response.headers = Message()
    response.headers["Content-Type"] = "application/json"
    response.headers["X-Routed-Host"] = "m6"
    opener.open.return_value = response
    monkeypatch.setattr(smoke_test, "build_opener", lambda *_: opener)
    with pytest.raises(ValueError, match="routed to m6, expected m4"):
        smoke_test.run(SimpleNamespace(router_url="http://router.invalid", model=MODEL, target="m4", timeout=2))
    opener.open.assert_called_once()


def test_router_readiness_and_delegation(monkeypatch):
    handler = object.__new__(serve_router.ReadinessHandler)
    handler.send_json = Mock()
    upstream_get = Mock()
    monkeypatch.setattr(serve_router.m4_m6_router.RouterHandler, "do_GET", upstream_get)
    handler.path = "/ready"
    handler.do_GET()
    handler.send_json.assert_called_once_with(200, {"status": "ready"})
    upstream_get.assert_not_called()
    handler.path = "/health"
    handler.do_GET()
    upstream_get.assert_called_once_with()


def test_router_wrapper_runs_upstream_cli_and_restores_server(monkeypatch):
    router = serve_router.m4_m6_router
    original = router.RouterServer

    def launch(argv):
        assert argv == ["--help"]
        assert router.RouterServer is serve_router.DeploymentServer
        raise SystemExit(0)

    monkeypatch.setattr(router, "main", launch)
    with pytest.raises(SystemExit) as exc:
        serve_router.main(["--help"])
    assert exc.value.code == 0
    assert router.RouterServer is original


def config(base):
    return {"providers": {"splash": {"settings": {"baseURL": base, "apiKey": "{env:SPLASH_API_KEY}"}}},
            "agents": {"qwen-short": {"mode": "subagent"}}}


def run_rollback(*paths, base=PRIMARY):
    return rollback.main([*map(str, paths), "--m6-base-url", base])


def test_rollback_only_changes_splash_url_and_is_idempotent(tmp_path):
    paths = [tmp_path / "one.json", tmp_path / "two.json"]
    for path in paths:
        path.write_text(json.dumps(config(ROUTER)))
    assert run_rollback(*paths) == 0
    for path in paths:
        assert json.loads(path.read_text()) == config(PRIMARY)
    before = [path.stat().st_ino for path in paths]
    assert run_rollback(*paths) == 0
    assert [path.stat().st_ino for path in paths] == before


def test_rollback_validates_all_configs_before_writing(tmp_path):
    first, second = tmp_path / "first.json", tmp_path / "second.json"
    first.write_text(json.dumps(config(ROUTER)))
    second.write_text(json.dumps(config("http://unexpected.invalid/v1")))
    assert run_rollback(first, second) == 1
    assert json.loads(first.read_text()) == config(ROUTER)


def test_rollback_refuses_without_primary_base_url(tmp_path, capsys):
    path = tmp_path / "one.json"
    path.write_text(json.dumps(config(ROUTER)))
    with pytest.raises(SystemExit) as exc:
        rollback.main([str(path)])
    assert exc.value.code == 2
    assert "--m6-base-url" in capsys.readouterr().err
    assert json.loads(path.read_text()) == config(ROUTER)


def test_router_launcher_flags_match_imported_router_cli():
    result = subprocess.run(
        ["bash", str(SERVE / "start-router.sh")],
        env={"PATH": "/usr/bin:/bin", "PRIMARY_URL": PRIMARY, "ROUTER_PORT": "bad-port",
             "ROUTER_PYTHON": str(Path(sys.executable).resolve())},
        capture_output=True, text=True,
    )
    assert result.returncode == 2
    assert "argument --port: invalid int value" in result.stderr
    assert "--m4-prompt-limit" in result.stderr


def test_router_launcher_defaults(tmp_path):
    flags_out = recorder(tmp_path)
    result = subprocess.run(
        ["bash", str(SERVE / "start-router.sh")],
        env={"PATH": "/usr/bin:/bin", "PRIMARY_URL": PRIMARY, "ROUTER_PYTHON": str(flags_out)},
        check=True, capture_output=True, text=True,
    )
    flags = result.stdout.splitlines()
    expected = {"--listen-host": "127.0.0.1", "--port": "18197", "--m6-url": PRIMARY,
                "--m4-url": "http://127.0.0.1:18196", "--m6-soft-cap": "3", "--m4-prompt-limit": "24000",
                "--timeout": "300", "--health-cooldown": "5"}
    for flag, value in expected.items():
        assert flags[flags.index(flag) + 1] == value


def test_router_launcher_refuses_without_primary_url():
    result = subprocess.run(["bash", str(SERVE / "start-router.sh")],
                            env={"PATH": "/usr/bin:/bin"}, capture_output=True, text=True)
    assert result.returncode != 0
    assert "PRIMARY_URL" in result.stderr


@pytest.mark.parametrize(("role", "overrides", "port", "context", "experts", "budget", "decode"), [
    ("replica", {}, "18196", "40945", "18G", "24G", "0.5"),
    ("primary", {}, "18195", "131072", "off", "26G", "4"),
    ("primary", {"SPLASH_MAX_CONTEXT": "262144"}, "18195", "262144", "off", "26G", "4"),
])
def test_splash_launch_arguments(tmp_path, role, overrides, port, context, experts, budget, decode):
    result = subprocess.run(
        ["bash", str(SERVE / "start-splash.sh"), role],
        env=splash_env(tmp_path, recorder(tmp_path), **overrides),
        check=True, capture_output=True, text=True,
    )
    flags = result.stdout.splitlines()
    expected = {"--port": port, "--max-context": context, "--expert-memory": experts,
                "--max-memory": budget, "--decode-share": decode, "--verify-rows": "all",
                "--model": MODEL, "--binary": str(tmp_path / "engine" / "splash")}
    for flag, value in expected.items():
        assert flags[flags.index(flag) + 1] == value
    assert str(tmp_path / "model") in flags


@pytest.mark.parametrize("missing", ["SPLASH_HOME", "SPLASH_MODEL_DIR", "SPLASH_API_KEY"])
def test_splash_refuses_missing_required_environment(tmp_path, missing):
    env = splash_env(tmp_path, recorder(tmp_path))
    del env[missing]
    result = subprocess.run(["bash", str(SERVE / "start-splash.sh"), "primary"],
                            env=env, capture_output=True, text=True)
    assert result.returncode != 0
    assert missing in result.stderr
    assert result.stdout == ""


def test_replica_refuses_context_beyond_its_window(tmp_path):
    result = subprocess.run(
        ["bash", str(SERVE / "start-splash.sh"), "replica"],
        env=splash_env(tmp_path, recorder(tmp_path), SPLASH_MAX_CONTEXT="40946"),
        capture_output=True, text=True,
    )
    assert result.returncode == 2
    assert "40945" in result.stderr


def test_health_checks_each_endpoint_even_when_replica_is_unavailable(tmp_path):
    curl = tmp_path / "curl"
    curl.write_text('#!/bin/bash\ncase "${!#}" in *18196/ready) echo -n 503;; *) echo -n 200;; esac\n')
    curl.chmod(0o700)
    result = subprocess.run(
        ["bash", str(SERVE / "health-check.sh")],
        env={"PATH": f"{tmp_path}:/usr/bin:/bin", "PRIMARY_URL": "http://primary.invalid:18195",
             "REPLICA_URL": REPLICA_ROOT},
        capture_output=True, text=True,
    )
    assert result.returncode == 1
    assert "Primary ready" in result.stdout
    assert "Router ready" in result.stdout
    assert "Replica unavailable" in result.stderr


def test_health_check_skips_replica_when_not_configured(tmp_path):
    curl = tmp_path / "curl"
    curl.write_text('#!/bin/bash\necho -n 200\n')
    curl.chmod(0o700)
    result = subprocess.run(
        ["bash", str(SERVE / "health-check.sh")],
        env={"PATH": f"{tmp_path}:/usr/bin:/bin", "PRIMARY_URL": "http://primary.invalid:18195"},
        capture_output=True, text=True,
    )
    assert result.returncode == 0
    assert "Replica" not in result.stdout + result.stderr


def test_health_check_refuses_without_primary_url():
    result = subprocess.run(["bash", str(SERVE / "health-check.sh")],
                            env={"PATH": "/usr/bin:/bin"}, capture_output=True, text=True)
    assert result.returncode != 0
    assert "PRIMARY_URL" in result.stderr


def test_service_rejects_unknown_role(tmp_path):
    conf = tmp_path / "conf"
    conf.mkdir()
    (conf / "splash_api_key").write_text("fixture\n")
    result = subprocess.run(["bash", str(SERVE / "service.sh"), "bogus"],
                            env={"PATH": "/usr/bin:/bin", "QWEN4_CONF_DIR": str(conf)},
                            capture_output=True, text=True)
    assert result.returncode == 2
    assert "primary|replica|router" in result.stderr


def test_service_reads_key_then_refuses_replica_without_splash_home(tmp_path):
    conf = tmp_path / "conf"
    conf.mkdir()
    (conf / "splash_api_key").write_text("fixture\n")
    result = subprocess.run(["bash", str(SERVE / "service.sh"), "replica"],
                            env={"PATH": "/usr/bin:/bin", "QWEN4_CONF_DIR": str(conf)},
                            capture_output=True, text=True)
    assert result.returncode != 0
    assert "SPLASH_HOME" in result.stderr
