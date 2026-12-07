"""Offline tests. Every listener binds to an ephemeral loopback port."""

from contextlib import ExitStack, closing, contextmanager
from dataclasses import dataclass, field
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import subprocess
import sys
from threading import Barrier, Event, Thread
import time

import pytest

from m4_m6_router import CHAT, MODELS, Completion, Router, RouterServer, aggregate_decode_rate


USAGE = {"completion_tokens": 5, "prompt_tokens": 100, "prompt_tokens_details": {"cached_tokens": 99}}
ROLE = b'data: {"choices":[{"delta":{"role":"assistant"}}]}\r\n\r\n'
REASONING = b'data: {"choices":[{"delta":{"reasoning_content":"thinking"}}]}\n\n'
OUTPUT = b'data: {"choices": [\ndata: {"delta":{"content":"answer"}}]}\n\n'
FINISH = b'data: {"choices":[{"delta":{},"finish_reason":"length"}]}\n\n'
TRAILER = b"data: " + json.dumps({"usage": USAGE, "choices": []}).encode() + b"\n\ndata: [DONE]\n\n"
STREAM = b": keepalive\n\n" + ROLE + REASONING + OUTPUT + FINISH + TRAILER
BASE = {"model": "mock", "messages": [
    {"role": "system", "content": "System instructions"},
    {"role": "user", "content": "First user turn"},
]}
BENCH_SCRIPT = Path(__file__).with_name("bench_m4_m6_concurrency.py")


@dataclass
class MockBackend:
    name: str
    seen: list = field(default_factory=list)
    status: int = 200
    health_status: int = 200
    finish_stream: bool = True
    hold: Event = field(default_factory=Event)
    cohort_barriers: dict = field(default_factory=dict)
    input_tokens: int = 100

    def __post_init__(self):
        self.hold.set()


class MockHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format, *args):
        pass

    def reply(self, status, payload):
        data = json.dumps(payload).encode()
        self.send_response_only(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(data)
        self.close_connection = True

    def do_GET(self):
        mock = self.server.mock
        if self.path == "/health":
            self.reply(mock.health_status, {"status": mock.health_status})
        elif self.path == MODELS:
            self.reply(200, {"object": "list", "data": [{"id": mock.name}]})
        else:
            self.reply(404, {})

    def do_POST(self):
        mock = self.server.mock
        data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        mock.seen.append((data, dict(self.headers)))
        if self.path == CHAT + "/count_tokens":
            self.reply(200, {"input_tokens": mock.input_tokens})
            return
        if mock.status != 200:
            self.reply(mock.status, {"error": {"message": "mock error"}})
            return
        if not data.get("stream"):
            self.reply(200, {
                "host": mock.name, "choices": [{"message": {"content": "answer"}}],
                "usage": USAGE,
            })
            return
        self.send_response_only(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Transfer-Encoding", "chunked")
        self.send_header("Connection", "close")
        self.send_header("X-Mock-Origin", mock.name)
        self.end_headers()
        self.close_connection = True
        try:
            self.chunk(b": keepalive\n\n" + ROLE + REASONING)
            if not mock.hold.wait(timeout=3):
                return
            if mock.cohort_barriers:
                first_user = data["messages"][1]["content"].splitlines()[0]
                concurrency = int(first_user.rsplit("-k", 1)[1].split("-")[0])
                mock.cohort_barriers[concurrency].wait(timeout=3)
            self.chunk(OUTPUT + FINISH)
            if mock.finish_stream:
                self.chunk(TRAILER)
                self.wfile.write(b"0\r\n\r\n")
        except OSError:
            pass

    def chunk(self, data):
        self.wfile.write(b"%x\r\n" % len(data) + data + b"\r\n")


@contextmanager
def serve(server):
    with server:
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        try:
            yield server
        finally:
            server.shutdown()
            thread.join(timeout=2)


@contextmanager
def replica(name):
    server = ThreadingHTTPServer(("127.0.0.1", 0), MockHandler)
    server.mock = MockBackend(name)
    with serve(server):
        yield server


def url(server):
    return f"http://127.0.0.1:{server.server_port}"


@contextmanager
def local_router(m6_url, m4_url, **options):
    router = Router(m6_url, m4_url, timeout=2, **options)
    with serve(RouterServer(("127.0.0.1", 0), router)) as server:
        yield server


@pytest.fixture
def fleet():
    with replica("m6") as m6, replica("m4") as m4, local_router(url(m6), url(m4)) as router:
        yield router, m6.mock, m4.mock


@contextmanager
def request(server, *, path=CHAT, payload=None, headers=None):
    with closing(http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=4)) as connection:
        method = "GET" if payload is None else "POST"
        body = json.dumps(payload).encode() if payload is not None else None
        connection.request(method, path, body, headers=headers or {})
        with connection.getresponse() as response:
            yield response


def get_json(server, path):
    with request(server, path=path) as response:
        return response.status, json.load(response)


def chat(server, *, headers=None, payload=BASE, status=200):
    with request(server, payload=payload, headers=headers) as response:
        assert response.status == status
        return json.load(response)


def finished_metrics(server):
    deadline = time.monotonic() + 2
    while True:
        _, metrics = get_json(server, "/metrics")
        if not any(backend["active_requests"] for backend in metrics["backends"].values()):
            return metrics
        if time.monotonic() >= deadline:
            pytest.fail("Router did not release its active requests")
        time.sleep(0.005)


def test_sse_is_live_and_passes_through_unchanged_and_metrics_count_usage(fleet):
    router, m6, m4 = fleet
    m6.hold.clear()
    payload = dict(BASE, stream=True, stream_options={"include_usage": True})
    try:
        with request(router, payload=payload) as response:
            assert response.status == 200
            assert response.getheader("Content-Type") == "text/event-stream"
            assert response.getheader("X-Routed-Host") == "m6"
            assert response.getheader("X-Mock-Origin") == "m6"
            first = b": keepalive\n\n" + ROLE + REASONING
            assert response.read(len(first)) == first
            metrics = get_json(router, "/metrics")[1]
            assert metrics["backends"]["m6"]["active_requests"] == 1
            assert metrics["backends"]["m6"]["completed_requests"] == 0
            m6.hold.set()
            assert first + response.read() == STREAM
    finally:
        m6.hold.set()

    assert m6.seen[0][0] == payload
    assert not m4.seen
    metrics = finished_metrics(router)
    observed = metrics["backends"]["m6"]
    assert observed["active_requests"] == 0
    assert observed["completed_requests"] == 1
    assert observed["completion_tokens"] == 5
    assert observed["cached_prompt_tokens"] == 99
    assert observed["cached_prompt_fraction"] == 0.99
    assert observed["cache_usage_requests"] == 1
    sample = observed["recent_requests"][0]
    assert 0 < sample["ttft_ms"] < sample["latency_ms"]
    assert observed["ttft_p50_ms"] == observed["ttft_p95_ms"] == sample["ttft_ms"]
    assert metrics["aggregate_decode_tok_s"] == pytest.approx(sample["decode_tok_s"])
    assert observed["aggregate_decode_tok_s"] == pytest.approx(sample["decode_tok_s"])


@pytest.mark.parametrize(("workload", "target"), [
    ("interactive", "m6"), ("background", "m4"), ("review", "m4"), ("test", "m4"),
])
def test_workload_routing_nonstreaming(fleet, workload, target):
    router, *_ = fleet
    result = chat(router, headers={"X-Workload-Class": workload})
    assert result["host"] == target
    assert result["usage"] == USAGE
    stats = finished_metrics(router)["backends"][target]
    assert stats["completed_requests"] == 1
    assert stats["ttft_p50_ms"] is None
    assert stats["recent_requests"][0]["decode_tok_s"] is None


def test_prompt_limit_routes_long_chat_to_m6(fleet):
    router, m6, m4 = fleet
    router.router.m4_prompt_limit = 50
    m4.input_tokens = 49
    assert chat(router, headers={"X-Workload-Class": "review"})["host"] == "m4"
    m4.input_tokens = 51
    assert chat(router, headers={"X-Workload-Class": "review"})["host"] == "m6"
    # m4 counts both prompts and serves the short one; m6 serves only the long one.
    assert len([body for body, _ in m6.seen if body.get("messages")]) == 1
    assert len([body for body, _ in m4.seen if body.get("messages")]) == 3


def test_prompt_limit_keeps_only_one_m4_lane_active(fleet):
    router, m6, m4 = fleet
    router.router.m4_prompt_limit = 50
    m4.input_tokens = 10
    m4.hold.clear()
    try:
        with request(router, payload=dict(BASE, stream=True), headers={"X-Workload-Class": "review"}) as first:
            assert first.getheader("X-Routed-Host") == "m4"
            with request(router, payload=dict(BASE, stream=True), headers={"X-Workload-Class": "review"}) as second:
                assert second.getheader("X-Routed-Host") == "m6"
                assert second.read() == STREAM
            m4.hold.set()
            assert first.read() == STREAM
    finally:
        m4.hold.set()
    assert finished_metrics(router)["backends"]["m4"]["active_requests"] == 0


def test_metadata_override_precedence_and_forwarding(fleet):
    router, m6, m4 = fleet
    first = dict(BASE, metadata={"target_host": "m4", "session_id": "one", "keep": "value"})
    assert chat(router, payload=first)["host"] == "m4"
    assert m4.seen[0][0]["metadata"] == {"keep": "value"}
    second = dict(BASE, metadata={"target_host": "m4", "workload_class": "test"})
    assert chat(router, payload=second, headers={
        "X-Target-Host": "M6", "X-Workload-Class": "review", "Authorization": "Bearer mock",
    })["host"] == "m6"
    assert m6.seen[0][1]["Authorization"] == "Bearer mock"
    assert m6.seen[0][0]["metadata"] == {}
    assert "X-Workload-Class" not in m6.seen[0][1]
    assert "X-Target-Host" not in m6.seen[0][1]
    review = dict(BASE, metadata={"workload_class": "review", "session_id": "two"})
    assert chat(router, payload=review)["host"] == "m4"


def test_sticky_explicit_session_and_prefix_through_later_turns(fleet):
    router, *_ = fleet
    headers = {"X-Session-Id": "agent", "X-Workload-Class": "review"}
    assert chat(router, headers=headers)["host"] == "m4"
    changed = dict(BASE, messages=[{"role": "user", "content": "Changed first user turn"}])
    assert chat(router, payload=changed, headers={"X-Session-Id": "agent"})["host"] == "m4"

    assert chat(router, headers={"X-Workload-Class": "review"})["host"] == "m4"
    turn = dict(BASE, messages=BASE["messages"] + [
        {"role": "assistant", "content": "Response"}, {"role": "user", "content": "Follow-up"},
    ])
    assert chat(router, payload=turn)["host"] == "m4"
    assert chat(router, payload=changed)["host"] == "m6"
    assert finished_metrics(router)["sticky_affinity_hits"] == 2

    assert chat(router, headers={"X-Session-Id": "agent", "X-Target-Host": "m6"})["host"] == "m6"
    assert chat(router, headers={"X-Session-Id": "agent"})["host"] == "m6"


def test_subagent_sharing_parent_session_gets_own_home(fleet):
    router, *_ = fleet
    parent = {"X-Session-Id": "parent"}
    assert chat(router, headers=parent)["host"] == "m6"
    assert chat(router, headers={**parent, "X-Workload-Class": "background"})["host"] == "m4"
    assert chat(router, headers=parent)["host"] == "m6"
    assert chat(router, headers={**parent, "X-Workload-Class": "background"})["host"] == "m4"


@pytest.mark.parametrize("cap", [1, 2])
def test_cap_overflow_does_not_move_established_session(fleet, cap):
    router, m6, _ = fleet
    router.router.m6_soft_cap = cap
    assert chat(router, headers={"X-Session-Id": "sticky"})["host"] == "m6"
    m6.hold.clear()
    try:
        with ExitStack() as stack:
            active = []
            for index in range(cap):
                response = stack.enter_context(request(router, payload=dict(BASE, stream=True),
                    headers={"X-Session-Id": f"busy-{index}"}))
                assert response.getheader("X-Routed-Host") == "m6"
                active.append(response)
            assert get_json(router, "/metrics")[1]["backends"]["m6"]["active_requests"] == cap
            with request(router, payload=dict(BASE, stream=True), headers={"X-Session-Id": "sticky"}) as overflow:
                assert overflow.getheader("X-Routed-Host") == "m4"
                assert overflow.read() == STREAM
            m6.hold.set()
            for response in active:
                assert response.read() == STREAM
    finally:
        m6.hold.set()
    metrics = finished_metrics(router)
    assert metrics["overflow_count"] == metrics["backends"]["m4"]["overflow_count"] == 1
    assert metrics["failover_count"] == 0
    assert chat(router, headers={"X-Session-Id": "sticky"})["host"] == "m6"


@pytest.mark.parametrize(("offline", "workload"), [("m6", "interactive"), ("m4", "review")])
def test_connection_refused_failover_and_health(offline, workload):
    alive = "m4" if offline == "m6" else "m6"
    with replica(alive) as healthy, ThreadingHTTPServer(
        ("127.0.0.1", 0), MockHandler, bind_and_activate=False
    ) as unused:
        # Reserve the offline port until the router has bound its own port.
        unused.server_bind()
        endpoints = {alive: url(healthy), offline: url(unused)}
        with local_router(endpoints["m6"], endpoints["m4"]) as router:
            unused.server_close()
            assert chat(router, headers={"X-Workload-Class": workload})["host"] == alive
            stats = finished_metrics(router)
            assert stats["failover_count"] == stats["backends"][alive]["failover_count"] == 1
            assert stats["backends"][offline]["failed_requests"] == 1
            status, health = get_json(router, "/health")
            assert status == 200
            assert health["backends"] == {alive: {"healthy": True}, offline: {"healthy": False}}


def test_5xx_failover_4xx_passthrough_and_recovery(fleet):
    router, m6, m4 = fleet
    m6.status = 503
    m6.health_status = 503
    assert chat(router, headers={"X-Session-Id": "new"})["host"] == "m4"
    assert chat(router, headers={"X-Session-Id": "other"})["host"] == "m4"
    assert len(m6.seen) == 1
    m6.status = 400
    m6.health_status = 200
    assert get_json(router, "/health")[1]["backends"]["m6"]["healthy"]
    assert chat(router, headers={"X-Session-Id": "another"}, status=400)["error"]["message"] == "mock error"
    assert len(m4.seen) == 2
    assert finished_metrics(router)["failover_count"] == 2


def test_overflow_target_failure_can_exceed_soft_cap(fleet):
    router, m6, m4 = fleet
    m4.status = 503
    m6.hold.clear()
    try:
        with request(router, payload=dict(BASE, stream=True)) as primary:
            assert primary.getheader("X-Routed-Host") == "m6"
            with request(router, payload=dict(BASE, stream=True)) as fallback:
                assert fallback.getheader("X-Routed-Host") == "m6"
                stats = get_json(router, "/metrics")[1]
                assert stats["backends"]["m6"]["active_requests"] == 2
                assert stats["overflow_count"] == stats["failover_count"] == 1
                m6.hold.set()
                assert fallback.read() == primary.read() == STREAM
    finally:
        m6.hold.set()
    assert finished_metrics(router)["backends"]["m4"]["failed_requests"] == 1


def test_both_unhealthy_and_models_health_fallback(fleet):
    router, m6, m4 = fleet
    m6.health_status = m4.health_status = 503
    assert get_json(router, "/health")[0] == 503
    assert chat(router, status=502)["error"]["type"] == "server_error"
    m4.health_status = 404
    assert get_json(router, "/health")[1]["backends"]["m4"]["healthy"]
    with request(router, path=MODELS) as response:
        assert response.status == 200
        assert response.getheader("X-Routed-Host") == "m4"
        assert json.load(response)["data"] == [{"id": "m4"}]


def test_no_replay_after_truncated_stream(fleet):
    router, m6, m4 = fleet
    m6.finish_stream = False
    with request(router, payload=dict(BASE, stream=True)) as response:
        assert response.getheader("X-Routed-Host") == "m6"
        with pytest.raises(http.client.IncompleteRead) as error:
            response.read()
    assert REASONING in error.value.partial
    assert not m4.seen
    stats = finished_metrics(router)
    assert stats["backends"]["m6"]["failed_requests"] == 1
    assert stats["backends"]["m6"]["completed_requests"] == 0


def test_orphaned_route_and_invalid_hint_do_not_reach_backends(fleet):
    router, m6, m4 = fleet
    assert get_json(router, "/unknown")[0] == 404
    assert chat(router, headers={"X-Target-Host": "other"}, status=400)["error"]["type"] == "invalid_request_error"
    assert not m6.seen and not m4.seen


def test_telemetry_intervals_use_completion_ids_and_count_overlapping_wall_once():
    event = Completion(100.0, track_gaps=True)
    for part in (ROLE, REASONING, OUTPUT, FINISH, TRAILER):
        timestamp = {ROLE: 100.1, REASONING: 101, OUTPUT: 102, FINISH: 104, TRAILER: 105}[part]
        for line in part.splitlines(keepends=True):
            event.read_sse_line(line, timestamp)
    summary = event.summary(106)
    assert summary["ttft_ms"] == 1000
    assert summary["decode_tok_s"] == 5
    assert event.output_gaps == [1000]
    assert event.done
    assert aggregate_decode_rate([((101, 102), 5), ((101.5, 103), 10), ((104, 105), 3)]) == 6
    assert aggregate_decode_rate([((101, 102), None)]) is None
    native = Completion(10)
    native.observe({"timings": {"predicted_n": 20, "predicted_ms": 250, "cache_n": 100, "prompt_n": 5}}, 12)
    assert native.summary(12)["decode_tok_s"] == 80
    assert native.summary(12)["cached_prompt_tokens"] == 100
    assert native.summary(12)["prompt_tokens"] == 105
    native.observe({"usage": USAGE}, 12)
    assert native.summary(12)["completion_tokens"] == 5
    assert native.summary(12)["cached_prompt_tokens"] == 99


def test_benchmark_cli_dry_run_and_concurrent_matrix_on_loopback():
    with replica("m6") as m6, replica("m4") as m4, local_router(url(m6), url(m4)) as router:
        command = [sys.executable, "-B", str(BENCH_SCRIPT), "--model", "mock",
                   "--m6-url", url(m6), "--router-url", url(router), "--max-tokens", "5", "--timeout", "3"]
        plan = subprocess.run([*command, "--dry-run"], check=True, capture_output=True, text=True, timeout=5)
        assert json.loads(plan.stdout)["config"]["concurrency"] == [1, 2, 4]
        assert not m6.mock.seen and not m4.mock.seen

        barriers = {concurrency: Barrier(concurrency) for concurrency in (1, 2, 4)}
        m6.mock.cohort_barriers = m4.mock.cohort_barriers = barriers
        run = subprocess.run(command, check=True, capture_output=True, text=True, timeout=10)
        results = json.loads(run.stdout)["results"]
        assert len(results) == 6
        for wave in results:
            concurrency = wave["concurrency"]
            assert wave["successful_lanes"] == concurrency
            assert wave["completion_tokens"] == 5 * concurrency
            assert wave["aggregate_tok_s"] == pytest.approx(5 * concurrency / wave["wall_seconds"])
            assert wave["aggregate_decode_tok_s"] > 0
            assert wave["ttft_p95_ms"] > 0
            backends = [lane["backend"] for lane in wave["lanes"]]
            expected_m6 = concurrency if wave["mode"] == "M6-only" else 1
            assert backends.count("m6") == expected_m6
            assert backends.count("m4") == concurrency - expected_m6
            for lane in wave["lanes"]:
                assert lane["decode_tok_s"] > 0
                assert lane["inter_output_gap_p95_ms"] > 0
                assert lane["cached_prompt_tokens"] == 99
        assert all(request_body["stream_options"]["include_usage"] for request_body, _ in m6.mock.seen + m4.mock.seen)


def test_benchmark_pins_both_splits_and_keeps_arm_prompts_matched(tmp_path):
    out = tmp_path / "waves.json"
    with replica("m6") as m6, replica("m4") as m4, local_router(url(m6), url(m4)) as router:
        router.router.m6_soft_cap = 8
        command = [
            sys.executable, "-B", str(BENCH_SCRIPT), "--model", "mock",
            "--m6-url", url(m6), "--router-url", url(router),
            "--max-tokens", "5", "--timeout", "3", "--rounds", "2",
            "--concurrency", "1", "6", "--replica-splits", "--isolate-cache", "--output", str(out),
        ]
        subprocess.run(command, check=True, capture_output=True, text=True, timeout=10)
        waves = json.loads(out.read_text())["results"]
        assert [wave["planned_m6_lanes"] for wave in waves] == [1, 1, 1, 1, 6, 5, 4, 4, 5, 6]
        assert all(wave["placement_matches"] for wave in waves)
        assert all(wave["inter_output_gap_p95_ms"] > 0 for wave in waves)
        prompts_by_lane = {}
        salts = []
        for request, _ in m6.mock.seen + m4.mock.seen:
            content = request["messages"][-1]["content"]
            salts.append(request["cache_salt"])
            prompts_by_lane.setdefault(content.splitlines()[0], set()).add(content)
        assert len(prompts_by_lane) == 14
        assert all(len(prompts) == 1 for prompts in prompts_by_lane.values())
        assert len(salts) == len(set(salts))


def test_deployment_width_can_pin_one_or_two_m4_lanes(tmp_path):
    with replica("m6") as m6, replica("m4") as m4, local_router(url(m6), url(m4)) as router:
        router.router.m6_soft_cap = 4
        output = tmp_path / "k4.json"
        command = [
            sys.executable, "-B", str(BENCH_SCRIPT), "--model", "mock",
            "--m6-url", url(m6), "--router-url", url(router),
            "--max-tokens", "5", "--timeout", "3", "--rounds", "2",
            "--concurrency", "4", "--replica-splits", "--m4-lanes", "1", "2",
            "--output", str(output),
        ]
        subprocess.run(command, check=True, capture_output=True, text=True, timeout=10)
        waves = json.loads(output.read_text())["results"]
        assert [wave["planned_m6_lanes"] for wave in waves] == [4, 3, 2, 2, 3, 4]
        assert all(wave["placement_matches"] for wave in waves)
