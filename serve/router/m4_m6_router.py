#!/usr/bin/env python3
"""3+1 replica router. Run with --help for listener and backend settings.

A target override takes precedence over session affinity and workload class.
The M6 soft cap applies even with an override, and can be exceeded if M4 is
unhealthy. A temporary spill or failure preserves an established session home.
Request metadata may carry target_host, workload_class and session_id. Headers
override their corresponding metadata fields.

The proxy forwards SSE payloads unchanged. Supply stream_options.include_usage
for exact completion and prompt-cache counts when the backend supports it.
Metrics use the most recent 256 successful calls per host for percentiles and
rates. Decode rates divide completion IDs by the first-to-last output interval
(including the first event's IDs), or use native timing if that interval is
unobservable. Aggregate decode rates divide by the union of those intervals.
An affinity hit indicates host placement. Cache reuse comes from backend usage.
"""

from __future__ import annotations

import argparse
from collections import OrderedDict, deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import dataclass, field
import hashlib
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import math
import time
from threading import Lock
from urllib.parse import urlsplit


CHAT = "/v1/chat/completions"
MODELS = "/v1/models"
HOSTS = ("m6", "m4")
WORKLOADS = ("interactive", "background", "review", "test")
ROUTING_FIELDS = {
    "target_host": "X-Target-Host",
    "workload_class": "X-Workload-Class",
    "session_id": "X-Session-Id",
}
HOP_HEADERS = {
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
    "proxy-connection", "te", "trailer", "transfer-encoding", "upgrade",
}
UPSTREAM_ERRORS = (OSError, http.client.HTTPException)


def as_object(value):
    return value if isinstance(value, dict) else {}


def json_object(raw):
    try:
        return as_object(json.loads(raw))
    except ValueError:
        return {}


def count(value):
    return value if type(value) is int and value >= 0 else None


def percentile(values, fraction):
    if not values:
        return None
    ordered = sorted(values)
    index = (len(ordered) - 1) * fraction
    low, high = math.floor(index), math.ceil(index)
    return ordered[low] + (ordered[high] - ordered[low]) * (index - low)


@dataclass
class Completion:
    started: float
    first_output: float | None = None
    last_output: float | None = None
    output_gaps: list = field(default_factory=list)
    completion_tokens: int | None = None
    prompt_tokens: int | None = None
    cached_tokens: int | None = None
    native_decode_seconds: float | None = None
    finish_reason: str | None = None
    done: bool = False
    error: bool = False
    track_gaps: bool = False
    data_lines: list = field(default_factory=list)

    def read_sse_line(self, line, now):
        line = line.rstrip(b"\r\n")
        if line.startswith(b"data:"):
            self.data_lines.append(line[5:].removeprefix(b" "))
        elif line == b"" and self.data_lines:
            data = b"\n".join(self.data_lines)
            self.data_lines.clear()
            if data == b"[DONE]":
                self.done = True
            else:
                self.observe(json_object(data), now, streaming=True)

    def observe(self, payload, now, *, streaming=False):
        if payload.get("error"):
            self.error = True
        usage = as_object(payload.get("usage"))
        timings = as_object(payload.get("timings"))
        details = as_object(usage.get("prompt_tokens_details"))
        uncached = count(timings.get("prompt_n"))
        cached = count(timings.get("cache_n"))
        prompt_total = uncached + cached if uncached is not None and cached is not None else None
        cache_usage = count(details.get("cached_tokens"))
        if cache_usage is None:
            cache_usage = count(usage.get("cached_tokens"))
        for name, reported, native in (
            ("completion_tokens", count(usage.get("completion_tokens")), count(timings.get("predicted_n"))),
            ("prompt_tokens", count(usage.get("prompt_tokens")), prompt_total),
            ("cached_tokens", cache_usage, cached),
        ):
            if reported is not None:
                setattr(self, name, reported)
            elif getattr(self, name) is None:
                setattr(self, name, native)
        milliseconds = timings.get("predicted_ms")
        if type(milliseconds) in (int, float) and 0 < milliseconds < math.inf:
            self.native_decode_seconds = milliseconds / 1000

        choices = payload.get("choices")
        if not isinstance(choices, list):
            return
        has_output = False
        for choice in map(as_object, choices):
            if choice.get("finish_reason"):
                self.finish_reason = choice["finish_reason"]
            delta = as_object(choice.get("delta"))
            has_output |= bool(choice.get("text")) or any(delta.get(key) for key in (
                "content", "reasoning_content", "reasoning", "refusal",
                "tool_calls", "function_call", "audio",
            ))
        if streaming and has_output:
            if self.last_output is None:
                self.first_output = now
            elif self.track_gaps:
                self.output_gaps.append((now - self.last_output) * 1000)
            self.last_output = now

    def decode_window(self, finished):
        if self.first_output is not None and self.last_output > self.first_output:
            return self.first_output, self.last_output
        if self.native_decode_seconds is not None:
            return finished - self.native_decode_seconds, finished
        return None

    def summary(self, finished):
        window = self.decode_window(finished)
        rate = None
        if window and self.completion_tokens is not None:
            rate = self.completion_tokens / (window[1] - window[0])
        ttft = None if self.first_output is None else (self.first_output - self.started) * 1000
        return {
            "ttft_ms": ttft,
            "latency_ms": (finished - self.started) * 1000,
            "decode_tok_s": rate,
            "native_decode_seconds": self.native_decode_seconds,
            "completion_tokens": self.completion_tokens,
            "prompt_tokens": self.prompt_tokens,
            "cached_prompt_tokens": self.cached_tokens,
            "finish_reason": self.finish_reason,
        }


def aggregate_decode_rate(samples):
    windows = sorted((window, tokens) for window, tokens in samples
                     if window is not None and tokens is not None)
    if not windows:
        return None
    seconds, tokens = 0, 0
    end = windows[0][0][0]
    for (start, stop), size in windows:
        seconds += max(0, stop - max(start, end))
        end = max(end, stop)
        tokens += size
    return tokens / seconds if seconds else None


@dataclass(frozen=True)
class BackendURL:
    url: str
    scheme: str = field(init=False)
    host: str = field(init=False)
    port: int | None = field(init=False)
    base_path: str = field(init=False)

    def __post_init__(self):
        parsed = urlsplit(self.url)
        if (parsed.scheme not in ("http", "https") or not parsed.hostname
                or parsed.username is not None or parsed.query or parsed.fragment):
            raise ValueError(f"invalid backend URL: {self.url}")
        object.__setattr__(self, "scheme", parsed.scheme)
        object.__setattr__(self, "host", parsed.hostname)
        object.__setattr__(self, "port", parsed.port)
        object.__setattr__(self, "base_path", parsed.path.rstrip("/"))

    def connect(self, timeout):
        connection = http.client.HTTPSConnection if self.scheme == "https" else http.client.HTTPConnection
        return connection(self.host, self.port, timeout=timeout)


@dataclass
class Backend:
    address: BackendURL
    active: int = 0
    completed: int = 0
    failed: int = 0
    canceled: int = 0
    unavailable_until: float = 0
    health: str = "unknown"
    affinity_hits: int = 0
    overflows: int = 0
    failovers: int = 0
    completion_tokens: int = 0
    prompt_tokens_with_cache_usage: int = 0
    cached_prompt_tokens: int = 0
    cache_usage_requests: int = 0
    recent: deque = field(default_factory=lambda: deque(maxlen=256))


@dataclass(frozen=True)
class Route:
    workload: str
    target: str | None
    affinity_key: str | None


@dataclass(frozen=True)
class Reservation:
    host: str
    reason: str
    count_request: bool


def request_route(headers, payload, *, chat):
    metadata = as_object(payload.get("metadata"))
    options = {}
    for name, header in ROUTING_FIELDS.items():
        value = headers.get(header, metadata.get(name))
        if value is not None and (not isinstance(value, str) or not value.strip()):
            raise ValueError(f"{header} must be a non-empty string")
        options[name] = value.strip() if value is not None else None

    workload = (options["workload_class"] or "interactive").lower()
    target = options["target_host"]
    target = target.lower() if target else None
    if workload not in WORKLOADS:
        raise ValueError(f"invalid X-Workload-Class (expected one of {', '.join(WORKLOADS)})")
    if target is not None and target not in HOSTS:
        raise ValueError("invalid X-Target-Host (expected m6 or m4)")

    prefix = []
    messages = payload.get("messages")
    session_id = options["session_id"]
    key = None
    if chat and session_id:
        # OpenCode subagents reuse the parent session id; give background
        # (subagent) traffic its own home so it can take the M4 lane.
        key = ["session", session_id] + (["background"] if workload == "background" else [])
    elif chat and isinstance(messages, list):
        for message in messages:
            prefix.append(message)
            if as_object(message).get("role") == "user":
                key = ["prefix", payload.get("model"), payload.get("tools"), prefix]
                break
    affinity_key = None
    if key is not None:
        canonical = json.dumps(key, sort_keys=True, separators=(",", ":"))
        affinity_key = hashlib.sha256(canonical.encode()).hexdigest()

    if metadata.keys() & ROUTING_FIELDS.keys():
        payload["metadata"] = {name: value for name, value in metadata.items() if name not in ROUTING_FIELDS}
    return Route(workload, target, affinity_key)


class Router:
    def __init__(self, m6_url, m4_url, *, m6_soft_cap=1, timeout=300, cooldown=5,
                 m4_prompt_limit=None):
        self.backends = {
            "m6": Backend(BackendURL(m6_url)),
            "m4": Backend(BackendURL(m4_url)),
        }
        self.m6_soft_cap = m6_soft_cap
        self.timeout = timeout
        self.cooldown = cooldown
        self.m4_prompt_limit = m4_prompt_limit
        self.affinities = OrderedDict()
        self.lock = Lock()

    def reserve(self, route, attempted, *, chat, m4_prompt_ok=True):
        with self.lock:
            affinity = self.affinities.get(route.affinity_key)
            if affinity:
                self.affinities.move_to_end(route.affinity_key)
            preferred = route.target or affinity or ("m6" if route.workload == "interactive" else "m4")
            other = "m4" if preferred == "m6" else "m6"
            now = time.monotonic()
            available = {
                host for host, backend in self.backends.items()
                if host not in attempted and now >= backend.unavailable_until
            }
            if chat and self.m4_prompt_limit is not None:
                if not m4_prompt_ok:
                    preferred, other = "m6", "m4"
                if not m4_prompt_ok or self.backends["m4"].active >= 1:
                    available.discard("m4")
            if not available:
                return None
            if preferred not in available:
                host, reason = other, "failover"
            elif (chat and preferred == "m6" and other in available
                  and self.backends["m6"].active >= self.m6_soft_cap):
                host, reason = other, "overflow"
            else:
                host, reason = preferred, "affinity" if affinity == preferred else "preferred"
            if attempted:
                reason = "failover"
            backend = self.backends[host]
            if chat:
                backend.active += 1
                backend.affinity_hits += reason == "affinity"
                backend.overflows += reason == "overflow"
                backend.failovers += reason == "failover"
            return Reservation(host, reason, chat)

    def m4_accepts_prompt(self, body, headers):
        """Use Splash's rendered chat length, counted by the M4 replica itself so
        routing does not depend on the M6 being up. Unknown lengths stay on M6."""
        if self.m4_prompt_limit is None:
            return True
        address = self.backends["m4"].address
        try:
            with closing(address.connect(min(8, self.timeout))) as connection:
                connection.request("POST", address.base_path + CHAT + "/count_tokens",
                                   body=body, headers=headers)
                with connection.getresponse() as response:
                    if response.status != 200:
                        return False
                    tokens = count(json_object(response.read(4096)).get("input_tokens"))
                    return tokens is not None and tokens <= self.m4_prompt_limit
        except UPSTREAM_ERRORS:
            return False

    def set_health(self, host, healthy):
        with self.lock:
            backend = self.backends[host]
            backend.health = "healthy" if healthy else "unhealthy"
            backend.unavailable_until = 0 if healthy else time.monotonic() + self.cooldown

    def release(self, reservation, route, outcome, observation):
        if not reservation.count_request:
            return
        with self.lock:
            backend = self.backends[reservation.host]
            backend.active -= 1
            if outcome == "canceled":
                backend.canceled += 1
                return
            if outcome != "completed":
                backend.failed += 1
                return
            backend.completed += 1
            finished = time.monotonic()
            summary = observation.summary(finished)
            backend.recent.append((summary, observation.decode_window(finished)))
            backend.completion_tokens += observation.completion_tokens or 0
            if observation.prompt_tokens is not None and observation.cached_tokens is not None:
                backend.cache_usage_requests += 1
                backend.prompt_tokens_with_cache_usage += observation.prompt_tokens
                backend.cached_prompt_tokens += observation.cached_tokens
            key = route.affinity_key
            if key:
                if key not in self.affinities or route.target == reservation.host:
                    self.affinities[key] = reservation.host
                self.affinities.move_to_end(key)
                if len(self.affinities) > 4096:
                    self.affinities.popitem(last=False)

    def probe(self, host, authorization):
        address = self.backends[host].address
        headers = {"Authorization": authorization} if authorization else {}
        healthy = False
        for path in ("/health", MODELS):
            try:
                with closing(address.connect(min(2, self.timeout))) as connection:
                    connection.request("GET", address.base_path + path, headers=headers)
                    with connection.getresponse() as response:
                        if path == "/health" and response.status in (404, 405):
                            continue
                        healthy = 200 <= response.status < 300
            except UPSTREAM_ERRORS:
                pass
            break
        self.set_health(host, healthy)
        return healthy

    def health_snapshot(self, authorization):
        with ThreadPoolExecutor(max_workers=len(HOSTS)) as pool:
            probes = {host: pool.submit(self.probe, host, authorization) for host in HOSTS}
            return {host: {"healthy": probe.result()} for host, probe in probes.items()}

    def metrics(self):
        with self.lock:
            backends, windows = {}, []
            for host, backend in self.backends.items():
                recent = [sample for sample, _ in backend.recent]
                ttft = [sample["ttft_ms"] for sample in recent if sample["ttft_ms"] is not None]
                intervals = [(window, sample["completion_tokens"]) for sample, window in backend.recent]
                windows.extend(intervals)
                backends[host] = {
                    "health": backend.health,
                    "active_requests": backend.active,
                    "completed_requests": backend.completed,
                    "failed_requests": backend.failed,
                    "canceled_requests": backend.canceled,
                    "ttft_p50_ms": percentile(ttft, 0.50),
                    "ttft_p95_ms": percentile(ttft, 0.95),
                    "aggregate_decode_tok_s": aggregate_decode_rate(intervals),
                    "completion_tokens": backend.completion_tokens,
                    "cache_usage_requests": backend.cache_usage_requests,
                    "cached_prompt_tokens": backend.cached_prompt_tokens,
                    "prompt_tokens_with_cache_usage": backend.prompt_tokens_with_cache_usage,
                    "cached_prompt_fraction": (
                        backend.cached_prompt_tokens / backend.prompt_tokens_with_cache_usage
                        if backend.prompt_tokens_with_cache_usage else None
                    ),
                    "sticky_affinity_hits": backend.affinity_hits,
                    "overflow_count": backend.overflows,
                    "failover_count": backend.failovers,
                    "recent_requests": recent,
                }
            return {
                "m6_soft_cap": self.m6_soft_cap,
                "m4_prompt_limit": self.m4_prompt_limit,
                "backends": backends,
                "aggregate_decode_tok_s": aggregate_decode_rate(windows),
                "sticky_affinity_hits": sum(backend.affinity_hits for backend in self.backends.values()),
                "overflow_count": sum(backend.overflows for backend in self.backends.values()),
                "failover_count": sum(backend.failovers for backend in self.backends.values()),
            }


def end_to_end_headers(headers, *, omit=()):
    excluded = HOP_HEADERS | set(omit)
    for name, value in headers:
        if name.lower() == "connection":
            excluded.update(part.strip().lower() for part in value.split(","))
    return [(name, value) for name, value in headers if name.lower() not in excluded]


class ClientDisconnected(Exception):
    pass


class RouterHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format, *args):
        pass

    def do_GET(self):
        path = urlsplit(self.path).path
        try:
            if path == "/health":
                backends = self.server.router.health_snapshot(self.headers.get("Authorization"))
                healthy = any(backend["healthy"] for backend in backends.values())
                self.send_json(200 if healthy else 503, {"healthy": healthy, "backends": backends})
            elif path == "/metrics":
                self.send_json(200, self.server.router.metrics())
            elif path == MODELS:
                self.proxy(None)
            else:
                self.send_problem(404, "Unknown endpoint")
        except ClientDisconnected:
            pass

    def do_POST(self):
        started = time.monotonic()
        try:
            if urlsplit(self.path).path != CHAT:
                self.send_problem(404, "Unknown endpoint")
                return
            if self.headers.get("Transfer-Encoding") or self.headers.get("Content-Length") is None:
                self.send_problem(411, "A Content-Length is required")
                return
            try:
                size = int(self.headers["Content-Length"])
                if size <= 0:
                    raise ValueError
                payload = json.loads(self.rfile.read(size))
                if not isinstance(payload, dict):
                    raise ValueError
            except ValueError:
                self.send_problem(400, "Expected a JSON object")
                return
            self.proxy(payload, started)
        except (ClientDisconnected, OSError):
            self.close_connection = True

    def send_problem(self, status, message):
        error_type = "invalid_request_error" if status < 500 else "server_error"
        self.send_json(status, {"error": {"message": message, "type": error_type}})

    def send_json(self, status, payload):
        body = json.dumps(payload).encode()
        self.send_response_headers(status, [("Content-Type", "application/json")], content_length=len(body))
        self.write_body(body)

    def send_response_headers(self, status, headers, *, host=None, content_length=None):
        self.close_connection = True
        try:
            self.send_response_only(status)
            for name, value in headers:
                self.send_header(name, value)
            self.send_header("Connection", "close")
            if host:
                self.send_header("X-Routed-Host", host)
            if content_length is None:
                self.send_header("Transfer-Encoding", "chunked")
            else:
                self.send_header("Content-Length", str(content_length))
            self.end_headers()
        except OSError as exc:
            raise ClientDisconnected from exc

    def write_body(self, body):
        try:
            self.wfile.write(body)
        except OSError as exc:
            raise ClientDisconnected from exc

    def proxy(self, payload, started=None):
        chat = payload is not None
        try:
            route = request_route(self.headers, payload if chat else {}, chat=chat)
        except ValueError as exc:
            self.send_problem(400, str(exc))
            return
        body = json.dumps(payload).encode() if chat else None
        headers = dict(end_to_end_headers(
            self.headers.items(),
            omit={"host", "expect", "content-length", "accept-encoding"}
            | {header.lower() for header in ROUTING_FIELDS.values()},
        ))
        headers["Accept-Encoding"] = "identity"
        router = self.server.router
        m4_prompt_ok = not chat or router.m4_accepts_prompt(body, headers)
        attempted = set()
        while reservation := router.reserve(route, attempted, chat=chat, m4_prompt_ok=m4_prompt_ok):
            outcome = "failed"
            committed = False
            observation = Completion(started if started is not None else time.monotonic())
            host = reservation.host
            attempted.add(host)
            address = router.backends[host].address
            try:
                with closing(address.connect(router.timeout)) as connection:
                    connection.request(self.command, address.base_path + self.path, body=body, headers=headers)
                    with connection.getresponse() as response:
                        if response.status >= 500:
                            router.set_health(host, False)
                            continue
                        response_headers = end_to_end_headers(
                            response.getheaders(), omit={"content-length", "x-routed-host"})
                        is_sse = response.headers.get_content_type() == "text/event-stream"
                        success = 200 <= response.status < 300
                        if chat and success and is_sse:
                            committed = True
                            self.send_response_headers(response.status, response_headers, host=host)
                            for line in response:
                                observation.read_sse_line(line, time.monotonic())
                                self.write_body(b"%x\r\n" % len(line) + line + b"\r\n")
                            if observation.error or not observation.done:
                                router.set_health(host, False)
                                return
                            self.write_body(b"0\r\n\r\n")
                        else:
                            data = response.read()
                            if chat and success:
                                observation.observe(json_object(data), time.monotonic())
                            committed = True
                            self.send_response_headers(
                                response.status, response_headers, host=host, content_length=len(data))
                            self.write_body(data)
                        router.set_health(host, True)
                        if success and not observation.error:
                            outcome = "completed"
                        return
            except UPSTREAM_ERRORS:
                router.set_health(host, False)
                if committed:
                    return
            except ClientDisconnected:
                outcome = "canceled"
                return
            finally:
                router.release(reservation, route, outcome, observation)
        self.send_problem(502, "No replica could serve the request")


class RouterServer(ThreadingHTTPServer):
    request_queue_size = 64

    def __init__(self, address, router):
        self.router = router
        super().__init__(address, RouterHandler)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--listen-host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8082)
    parser.add_argument("--m6-url", default="http://primary.invalid:8080")
    parser.add_argument("--m4-url", default="http://127.0.0.1:8081")
    parser.add_argument("--m6-soft-cap", type=int, default=1)
    parser.add_argument("--m4-prompt-limit", type=int,
                        help="Use M6 token counting and limit M4 to one active lane up to this prompt size")
    parser.add_argument("--timeout", type=float, default=300, help="Upstream socket timeout in seconds")
    parser.add_argument("--health-cooldown", type=float, default=5, help="Seconds before retrying an unhealthy replica")
    args = parser.parse_args(argv)
    if not (args.m6_soft_cap >= 1 and 0 < args.timeout < math.inf and 0 <= args.health_cooldown < math.inf):
        parser.error("M6 soft cap and timeout must be positive, and health cooldown must be nonnegative")
    if args.m4_prompt_limit is not None and args.m4_prompt_limit < 1:
        parser.error("M4 prompt limit must be positive")
    try:
        router = Router(args.m6_url, args.m4_url, m6_soft_cap=args.m6_soft_cap,
                        timeout=args.timeout, cooldown=args.health_cooldown, m4_prompt_limit=args.m4_prompt_limit)
    except ValueError as exc:
        parser.error(str(exc))
    with RouterServer((args.listen_host, args.port), router) as server:
        print(f"Replica router listening on http://{args.listen_host}:{server.server_port}", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
