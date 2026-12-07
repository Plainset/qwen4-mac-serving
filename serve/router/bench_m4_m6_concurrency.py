#!/usr/bin/env python3
"""Compare direct M6 and routed M4+M6 with synchronized OpenAI SSE waves.

Each pair uses identical per-lane prompts, model, temperature and output limit.
Use --warmup to send one unmeasured wave before each measured wave, and
--prompt-file for a representative long context. The default prompt is short.
Output is JSON. Wall tok/s includes TTFT and uses all-K wall time. Inter-output
gaps are measured between SSE output events, which can carry multiple IDs.
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
from threading import Barrier
import time
from uuid import uuid4

from m4_m6_router import (
    BackendURL, CHAT, Completion, UPSTREAM_ERRORS, WORKLOADS, aggregate_decode_rate, percentile,
)


def stream_lane(address, body, headers, barrier, timeout, lane):
    barrier.wait()
    observation = Completion(time.monotonic(), track_gaps=True)
    backend, error = None, None
    try:
        with closing(address.connect(timeout)) as connection:
            connection.request("POST", address.base_path + CHAT, body=body, headers=headers)
            with connection.getresponse() as response:
                backend = response.getheader("X-Routed-Host")
                if response.status != 200:
                    detail = response.read(512).decode(errors="replace").strip()
                    error = f"HTTP {response.status}: {detail}"
                elif response.headers.get_content_type() != "text/event-stream":
                    error = "Expected text/event-stream"
                else:
                    for line in response:
                        observation.read_sse_line(line, time.monotonic())
                    if observation.error or not observation.done:
                        error = "Stream ended without successful completion"
                    elif observation.completion_tokens is None:
                        error = "Backend omitted completion token usage and token timings"
    except UPSTREAM_ERRORS as exc:
        error = f"{type(exc).__name__}: {exc}"

    finished = time.monotonic()
    report = observation.summary(finished)
    report.update({
        "lane": lane,
        "backend": backend,
        "workload_class": headers["X-Workload-Class"],
        "inter_output_gap_p50_ms": percentile(observation.output_gaps, 0.50),
        "inter_output_gap_p95_ms": percentile(observation.output_gaps, 0.95),
        "inter_output_gap_p99_ms": percentile(observation.output_gaps, 0.99),
        "output_events": len(observation.output_gaps) + 1 if observation.first_output is not None else 0,
        "error": error,
    })
    return report, observation.decode_window(finished), finished, observation.output_gaps


def run_wave(address, requests, timeout, *, direct):
    started = []
    barrier = Barrier(len(requests), action=lambda: started.append(time.monotonic()))
    with ThreadPoolExecutor(max_workers=len(requests)) as pool:
        futures = [pool.submit(stream_lane, address, body, headers, barrier, timeout, lane)
                   for lane, (body, headers) in enumerate(requests, start=1)]
        results = [future.result() for future in futures]
    wall = max(finished for _, _, finished, _ in results) - started[0]
    lanes = [report for report, _, _, _ in results]
    if direct:
        for lane in lanes:
            lane["backend"] = "m6"
    complete = all(lane["error"] is None for lane in lanes)
    tokens = sum(lane["completion_tokens"] or 0 for lane in lanes)
    ttft = [lane["ttft_ms"] for lane in lanes if lane["ttft_ms"] is not None]
    decode_rates = [lane["decode_tok_s"] for lane in lanes if lane["decode_tok_s"] is not None]
    edges = sorted((timestamp, delta) for _, window, _, _ in results if window
                   for timestamp, delta in zip(window, (1, -1)))
    active = peak = 0
    for _, delta in edges:
        active += delta
        peak = max(peak, active)
    return {
        "wall_seconds": wall,
        "successful_lanes": sum(lane["error"] is None for lane in lanes),
        "completion_tokens": tokens if complete else None,
        "aggregate_tok_s": tokens / wall if complete else None,
        "aggregate_decode_tok_s": aggregate_decode_rate(
            (window, report["completion_tokens"]) for report, window, _, _ in results
        ) if complete else None,
        "ttft_p50_ms": percentile(ttft, 0.50),
        "ttft_p95_ms": percentile(ttft, 0.95),
        "ttft_p99_ms": percentile(ttft, 0.99),
        "inter_output_gap_p95_ms": percentile(
            [gap for _, _, _, gaps in results for gap in gaps], 0.95
        ),
        "slowest_lane_decode_tok_s": min(decode_rates) if len(decode_rates) == len(lanes) else None,
        "peak_overlapping_decode_lanes": peak if complete else None,
        "lanes": lanes,
    }


def make_requests(args, concurrency, run_id, prompts, api_key):
    requests = []
    for lane in range(concurrency):
        session = f"bench-{run_id}-k{concurrency}-lane{lane + 1}"
        workload = args.workload_classes[lane % len(args.workload_classes)]
        prompt = prompts[lane % len(prompts)]
        payload = {
            "model": args.model,
            "messages": [
                {"role": "system", "content": "Follow the user's instructions."},
                {"role": "user", "content": f"Benchmark lane {session}.\n\n{prompt}"},
            ],
            "stream": True,
            "stream_options": {"include_usage": True},
            "temperature": 0,
            "max_tokens": args.max_tokens,
        }
        headers = {
            "Content-Type": "application/json",
            "Accept": "text/event-stream",
            "X-Workload-Class": workload,
            "X-Session-Id": session,
        }
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        requests.append((json.dumps(payload).encode(), headers))
    return requests


def prompt_suite(args):
    if not args.prompt_jsonl:
        prompt = (args.prompt_file.read_text(encoding="utf-8") if args.prompt_file else
                  "Print successive integers starting at 1, one per line, through 100000. Output only integers.")
        return ["custom" if args.prompt_file else "default"], [prompt]
    with args.prompt_jsonl.open() as source:
        rows = [json.loads(line) for line in source if line.strip()]
    rows = [row for row in rows
            if len(row["messages"]) == 1 and row["messages"][0]["role"] == "user"]
    history = [
        f"Reference task {row['id']}\n{row['messages'][0]['content']}"
        for row in rows
    ]
    prompts = []
    for row in rows:
        task = row["messages"][0]["content"]
        output_request = ("\n\nInclude the proposed implementation or patch, its rationale, and concrete "
                          "tests for the main and edge cases. Use the available response budget.")
        if args.populated:
            context = "\n\n".join(history + history[:4])
            task = (f"The following reference tasks provide project context.\n\n{context}\n\n"
                    f"Answer only the current task below.\n\n{task}")
        prompts.append(task + output_request)
    if not prompts:
        raise ValueError("prompt suite contains no standalone user tasks")
    return [row["id"] for row in rows], prompts


def routing_arms(concurrency, splits, m4_counts=None):
    arms = [("M6-only", concurrency)]
    if not splits:
        return arms + [("M4+M6-routed", None)]
    if concurrency == 1:
        return arms + [("M6-routed", 1)]
    counts = m4_counts or ([1, 2] if concurrency >= 6 else [1])
    return arms + [("M4+M6-routed", concurrency - m4) for m4 in counts]


def wave_requests(requests, m6_lanes, cache_salt=None):
    batch = []
    for index, (body, headers) in enumerate(requests):
        if m6_lanes is not None:
            headers = {**headers, "X-Target-Host": "m6" if index < m6_lanes else "m4"}
        if cache_salt:
            payload = json.loads(body)
            payload["cache_salt"] = f"{cache_salt}-lane{index + 1}"
            body = json.dumps(payload).encode()
        batch.append((body, headers))
    return batch


def write_results(output, config, results):
    report = json.dumps({"config": config, "results": results}, indent=2) + "\n"
    if output is None:
        print(report, end="")
    else:
        partial = output.with_suffix(output.suffix + ".tmp")
        partial.write_text(report)
        partial.replace(output)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--m6-url", default="http://primary.invalid:8080")
    parser.add_argument("--router-url", default="http://127.0.0.1:8082")
    parser.add_argument("--model", required=True, help="Pinned model ID served by both replicas")
    parser.add_argument("--concurrency", type=int, nargs="+", default=[1, 2, 4])
    parser.add_argument("--max-tokens", type=int, default=256)
    parser.add_argument("--rounds", type=int, default=1, help="Repeat pairs, alternating the order of the two arms")
    parser.add_argument("--timeout", type=float, default=300, help="Socket timeout in seconds")
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--prompt-file", type=Path)
    source.add_argument("--prompt-jsonl", type=Path, help="Held-out coding task corpus")
    parser.add_argument("--populated", action="store_true", help="Prepend a populated context from the corpus")
    parser.add_argument("--replica-splits", action="store_true", help="Pin K-1 and, for K>=6, K-2 lanes to M6")
    parser.add_argument("--m4-lanes", type=int, nargs="+",
                        help="Test these explicit M4 lane counts at each selected width")
    parser.add_argument("--isolate-cache", action="store_true", help="Set a Splash cache salt for each wave and lane")
    parser.add_argument("--sustain-seconds", "--sustained-seconds", dest="sustain_seconds",
                        type=float, help="Repeat the K-1 split at one width")
    parser.add_argument("--output", type=Path, help="Write results atomically after every wave")
    parser.add_argument("--workload-classes", nargs="+", choices=WORKLOADS, default=["interactive"],
                        help="Workload classes to cycle through in lane order")
    parser.add_argument("--warmup", action="store_true")
    parser.add_argument("--dry-run", action="store_true", help="Print the comparison plan without opening sockets")
    args = parser.parse_args(argv)
    if min(*args.concurrency, args.rounds, args.max_tokens) < 1 or not 0 < args.timeout < math.inf:
        parser.error("concurrency, rounds, max-tokens, and timeout must be positive")
    if args.populated and not args.prompt_jsonl:
        parser.error("--populated requires --prompt-jsonl")
    if args.m4_lanes and (not args.replica_splits or min(args.m4_lanes) < 1
                         or max(args.m4_lanes) >= min(args.concurrency)):
        parser.error("--m4-lanes requires --replica-splits and counts between 1 and K-1")
    if args.sustain_seconds is not None and (
        not 0 < args.sustain_seconds < math.inf or not args.replica_splits
        or len(args.concurrency) != 1 or args.concurrency[0] < 2
        or len(args.m4_lanes or []) > 1
    ):
        parser.error("--sustain-seconds requires a positive duration, --replica-splits, and one width >= 2")
    try:
        endpoints = {"M6-only": BackendURL(args.m6_url), "M4+M6-routed": BackendURL(args.router_url)}
        prompt_ids, prompts = prompt_suite(args)
    except (ValueError, OSError) as exc:
        parser.error(str(exc))

    config = {
        "endpoints": {mode: address.url for mode, address in endpoints.items()},
        "model": args.model,
        "concurrency": args.concurrency,
        "workload_classes": args.workload_classes,
        "max_tokens": args.max_tokens,
        "rounds": args.rounds,
        "warmup": args.warmup,
        "prompt_ids": prompt_ids,
        "prompt_bytes": ([len(prompt.encode()) for prompt in prompts] if args.prompt_jsonl
                         else len(prompts[0].encode())),
        "temperature": 0,
        "populated": args.populated,
        "replica_splits": args.replica_splits,
        "m4_lanes": args.m4_lanes,
        "isolate_cache": args.isolate_cache,
        "sustain_seconds": args.sustain_seconds,
        "dry_run": args.dry_run,
    }
    results = []
    failed = False
    if not args.dry_run:
        run_id = uuid4().hex
        config["run_id"] = run_id
        api_key = os.environ.get("SPLASH_API_KEY")
        for concurrency in args.concurrency:
            deadline = time.monotonic() + (args.sustain_seconds or 0)
            round_index = 0
            while True:
                if args.sustain_seconds:
                    if time.monotonic() >= deadline or failed:
                        break
                elif round_index >= args.rounds:
                    break
                pass_id = f"{run_id}-{round_index + 1}" if args.replica_splits else run_id
                requests = make_requests(args, concurrency, pass_id, prompts, api_key)
                arms = routing_arms(concurrency, args.replica_splits, args.m4_lanes)
                if args.sustain_seconds:
                    arms = arms[1:2]
                elif round_index % 2:
                    arms.reverse()
                for mode, m6_lanes in arms:
                    direct = mode == "M6-only"
                    address = endpoints["M6-only" if direct else "M4+M6-routed"]
                    salt = (f"{run_id}-r{round_index + 1}-k{concurrency}-{mode}-{m6_lanes}"
                            if args.isolate_cache else None)
                    batch = wave_requests(requests, None if direct else m6_lanes, salt)
                    warmup = run_wave(address, batch, args.timeout, direct=direct) if args.warmup else None
                    started_at = datetime.now(timezone.utc).isoformat()
                    wave = run_wave(address, batch, args.timeout, direct=direct)
                    wave.update({"mode": mode, "concurrency": concurrency, "round": round_index + 1,
                                 "planned_m6_lanes": m6_lanes, "started_at": started_at,
                                 "finished_at": datetime.now(timezone.utc).isoformat()})
                    for lane in wave["lanes"]:
                        lane["prompt_id"] = prompt_ids[(lane["lane"] - 1) % len(prompt_ids)]
                    if m6_lanes is not None:
                        expected = ["m6"] * m6_lanes + ["m4"] * (concurrency - m6_lanes)
                        wave["placement_matches"] = [lane["backend"] for lane in wave["lanes"]] == expected
                    if warmup is not None:
                        wave["warmup_failures"] = [lane for lane in warmup["lanes"] if lane["error"]]
                    failed |= (wave["successful_lanes"] != concurrency or not wave.get("placement_matches", True)
                               or bool(wave.get("warmup_failures")))
                    results.append(wave)
                    if args.output:
                        write_results(args.output, config, results)
                round_index += 1
    write_results(args.output, config, results)
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(main())
