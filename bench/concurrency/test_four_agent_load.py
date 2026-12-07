"""Offline tests for the four-lane load generator, run against a fake SSE chat server."""

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import random
import threading
import time

import pytest

from bench.concurrency import four_agent_load as load

TOKEN = "fixture-token"
LANES = {"interactive-1", "interactive-2", "interactive-3", "background"}


def fake_router(state):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))))
            state["seen"].append({"path": self.path, "headers": {k: self.headers.get(k) for k in
                                                                 ("Authorization", "X-Workload-Class",
                                                                  "X-Session-Id")},
                                  "body": body})
            if self.path != "/v1/chat/completions":
                self.send_error(404)
                return
            if self.headers.get("Authorization") != f"Bearer {state['token']}":
                self.send_error(401, "bad token")
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(b": keepalive\n\n")
            for index in range(state["tokens"]):
                event = {"choices": [{"index": 0, "delta": {"content": f"t{index}"}}]}
                self.wfile.write(f"data: {json.dumps(event)}\n\n".encode())
                time.sleep(state["delay"])
            usage = {"choices": [], "usage": {"prompt_tokens": 100, "completion_tokens": state["tokens"]}}
            self.wfile.write(f"data: {json.dumps(usage)}\n\n".encode())
            self.wfile.write(b"data: [DONE]\n\n")

    return Handler


@pytest.fixture
def router():
    state = {"token": TOKEN, "seen": [], "tokens": 6, "delay": 0.002}
    server = ThreadingHTTPServer(("127.0.0.1", 0), fake_router(state))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield state, f"http://127.0.0.1:{server.server_port}/v1"
    server.shutdown()
    server.server_close()


def test_end_to_end_two_waves_reports_every_lane(router, tmp_path, monkeypatch, capsys):
    state, base = router
    monkeypatch.setenv("SPLASH_API_KEY", TOKEN)
    out = tmp_path / "nested" / "load.json"
    code = load.main(["--base-url", base, "--waves", "2", "--context", "2k", "--max-tokens", "6",
                      "--out", str(out)])
    assert code == 0

    report = json.loads(out.read_text())
    assert report["summary"]["waves"] == 2 and report["summary"]["errors"] == 0
    assert report["summary"]["slowest_lane_tok_s_min"] > 0
    assert report["summary"]["ttft_ms_median"] > 0
    for wave in report["waves"]:
        assert set(wave["lanes"]) == LANES
        assert wave["slowest_lane_tok_s"] > 0
        for lane in wave["lanes"].values():
            assert lane["errors"] == 0
            assert lane["completion_tokens"] == 6
            assert lane["decode_tok_s"] > 0
            assert lane["ttft_ms_median"] > 0
            assert lane["prompt_tokens_median"] == 100
    assert [wave["background_class"] for wave in report["waves"]] == ["agentic", "toolcall"]
    assert "summary over 2/2 waves" in capsys.readouterr().out

    assert len(state["seen"]) == 8
    background = [r for r in state["seen"] if r["headers"]["X-Workload-Class"] == "background"]
    assert len(background) == 2
    assert all(r["headers"]["X-Workload-Class"] == "interactive" for r in state["seen"]
               if r not in background)
    assert {r["headers"]["Authorization"] for r in state["seen"]} == {f"Bearer {TOKEN}"}
    assert all(r["body"]["stream_options"] == {"include_usage": True} and r["body"]["stream"] is True
               for r in state["seen"])
    assert all(r["body"]["max_tokens"] == 6 for r in state["seen"])
    sessions = {r["headers"]["X-Session-Id"] for r in state["seen"]}
    assert len(sessions) == 4


def test_background_request_carries_the_rotating_class(router, monkeypatch):
    state, base = router
    monkeypatch.setenv("SPLASH_API_KEY", TOKEN)
    load.main(["--base-url", base, "--waves", "4", "--max-tokens", "4"])
    background = [r for r in state["seen"] if r["headers"]["X-Workload-Class"] == "background"]
    for wave, record in enumerate(background):
        instruction = load.INSTRUCTIONS[load.CLASSES[wave]]
        assert record["body"]["messages"][-1]["content"].endswith(instruction)


def test_missing_api_key_is_refused_before_any_request(router, monkeypatch, capsys):
    state, base = router
    monkeypatch.delenv("SPLASH_API_KEY", raising=False)
    assert load.main(["--base-url", base, "--waves", "1"]) == 2
    assert "SPLASH_API_KEY" in capsys.readouterr().err
    assert state["seen"] == []


def test_auth_failures_are_counted_and_exit_nonzero(router, tmp_path, monkeypatch):
    state, base = router
    monkeypatch.setenv("SPLASH_API_KEY", "wrong-token")
    out = tmp_path / "failed.json"
    assert load.main(["--base-url", base, "--waves", "1", "--out", str(out)]) == 1
    report = json.loads(out.read_text())
    assert report["summary"]["errors"] == 4 and report["summary"]["requests"] == 4
    assert report["waves"][0]["slowest_lane_tok_s"] is None
    assert all("HTTP 401" in lane["error_samples"][0] for lane in report["waves"][0]["lanes"].values())


def test_sustain_window_sends_repeated_requests_per_lane(router, monkeypatch):
    state, base = router
    monkeypatch.setenv("SPLASH_API_KEY", TOKEN)
    assert load.main(["--base-url", base, "--waves", "1", "--max-tokens", "3",
                      "--sustain-seconds", "0.3"]) == 0
    assert len(state["seen"]) > 4


def test_prompts_hit_target_size_and_use_the_right_filler():
    for workload in load.CLASSES:
        prompt = load.build_prompt(workload, 2048, random.Random(1))
        target = 2048 * load.CHARS_PER_TOKEN
        assert target <= len(prompt) <= target * 1.1
        assert prompt.endswith(load.INSTRUCTIONS[workload])
    assert "WARN [" in load.build_prompt("agentic", 256, random.Random(2))
    assert "def stage_" in load.build_prompt("codegen", 256, random.Random(2))


def test_lane_plan_rotates_background_class_and_keeps_three_interactive_lanes():
    plans = [load.lane_plan(wave) for wave in range(4)]
    assert [plan[-1][1] for plan in plans] == list(load.CLASSES)
    assert all(plan[-1][2] is True and [p[2] for p in plan[:3]] == [False] * 3 for plan in plans)
    assert [name for name, _, _ in plans[0]] == [*load.INTERACTIVE, "background"]


def test_stream_parsing_counts_usage_and_timings():
    lines = [
        b": keepalive\n",
        b'data: {"choices":[{"delta":{"role":"assistant"}}]}\n',
        b'data: {"choices":[{"delta":{"content":"a"}}]}\n',
        b'data: {"choices":[{"delta":{"reasoning_content":"b"}}]}\n',
        b'data: {"choices":[],"usage":{"prompt_tokens":7,"completion_tokens":2}}\n',
        b"data: [DONE]\n",
    ]
    clock = iter([10.0, 12.0]).__next__
    stream = load.consume_stream(lines, clock)
    assert (stream["first"], stream["last"], stream["deltas"], stream["done"], stream["error"]) == (
        10.0, 12.0, 2, True, None)
    assert stream["usage"] == {"prompt_tokens": 7, "completion_tokens": 2}


def test_stream_error_event_and_truncation_are_reported():
    error = load.consume_stream([b'data: {"error":{"message":"boom"}}\n'], time.perf_counter)
    assert error["error"].startswith("stream error")
    truncated = load.consume_stream([b'data: {"choices":[{"delta":{"content":"a"}}]}\n'], time.perf_counter)
    assert truncated["done"] is False and truncated["deltas"] == 1


def test_percentile_interpolates():
    values = [10, 20, 30, 40]
    assert load.percentile(values, 0.0) == 10
    assert load.percentile(values, 1.0) == 40
    assert load.percentile(values, 0.10) == pytest.approx(13.0)
    assert load.percentile([], 0.10) is None
