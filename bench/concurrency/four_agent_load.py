#!/usr/bin/env python3
"""Four concurrent streaming chat lanes against an OpenAI-compatible router.

Three interactive lanes and one background lane (X-Workload-Class: background) start
together on a barrier and send streaming chat requests. Every request is one of four
synthetic workload classes (agentic, toolcall, codegen, reasoning) built from generated
log text or generated code plus a task instruction. No real transcripts are used.

The background lane's class rotates every wave; the interactive lanes rotate too, with
a different offset, so each wave mixes classes.

Measurements per request:
  ttft_ms         request sent -> first output delta (content, reasoning or tool-call delta)
  decode_tok_s    (tokens - 1) / (last delta - first delta)
  tokens          usage.completion_tokens (stream_options.include_usage is requested);
                  falls back to the number of output deltas when usage is absent
                  (recorded as tokens_source = "stream_deltas")

A lane's decode tok/s for a wave is total (tokens - 1) over total decode seconds of its
successful requests. The wave's slowest lane is the lowest lane decode tok/s.

Example:
  SPLASH_API_KEY=... python3 bench/concurrency/four_agent_load.py \\
      --base-url http://127.0.0.1:18197/v1 --context 16k --waves 4 \\
      --sustain-seconds 60 --max-tokens 512 --out load.json

Stdlib only. Exit status: 0 when every request succeeded, 1 when any request failed,
2 for bad usage (for example, SPLASH_API_KEY unset).
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import http.client
import json
import math
import os
from pathlib import Path
import random
import statistics
import sys
import threading
import time
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener
import uuid

CLASSES = ("agentic", "toolcall", "codegen", "reasoning")
CONTEXTS = {"2k": 2048, "16k": 16384, "32k": 32768}
CHARS_PER_TOKEN = 4  # rough sizing only; the server's usage.prompt_tokens is recorded when present
INTERACTIVE = ("interactive-1", "interactive-2", "interactive-3")
INSTRUCTIONS = {
    "agentic": ("You are working in a repository. From the log above, choose the next file to open and "
                "the test to run. Answer with a three-step numbered plan."),
    "toolcall": ("Summarise the log above by calling the summarize_log tool with the error count and the "
                 "most frequent component. Reply with the tool call only."),
    "codegen": ("Refactor the module above to remove duplicated helper logic while keeping behaviour "
                "identical. Return the complete revised module in one code block."),
    "reasoning": ("Reason step by step about whether the cache invalidation in the module above can serve "
                  "stale entries. End with yes or no and one sentence of justification."),
}
LOG_LEVELS = ("INFO", "DEBUG", "WARN", "ERROR")
LOG_COMPONENTS = ("scheduler", "kv-cache", "tokenizer", "router", "loader", "decoder")
CODE_WORDS = ("parse", "route", "cache", "merge", "score", "batch", "reduce", "index")


def log_filler(rng, chars):
    lines, size, number = [], 0, 0
    while size < chars:
        number += 1
        line = (f"2026-01-01T00:{number // 60 % 60:02d}:{number % 60:02d}.{rng.randrange(1000):03d}Z "
                f"{rng.choice(LOG_LEVELS)} [{rng.choice(LOG_COMPONENTS)}] "
                f"request={rng.getrandbits(48):012x} latency_ms={rng.randrange(1, 900)} "
                f"tokens={rng.randrange(1, 4096)} status={rng.choice(('ok', 'retry', 'timeout'))}")
        lines.append(line)
        size += len(line) + 1
    return "\n".join(lines)


def code_filler(rng, chars):
    blocks, size, index = [], 0, 0
    while size < chars:
        index += 1
        block = (f"def stage_{index:04d}_{rng.choice(CODE_WORDS)}(values, scale={rng.randrange(2, 9)}):\n"
                 "    total = 0\n"
                 "    for item in values:\n"
                 f"        if item % {rng.randrange(2, 11)} == 0:\n"
                 "            total += item * scale\n"
                 "        else:\n"
                 "            total -= item\n"
                 "    return total\n")
        blocks.append(block)
        size += len(block) + 1
    return "\n".join(blocks)


def build_prompt(workload, context_tokens, rng):
    """Synthetic material of roughly context_tokens tokens, then the task instruction."""
    filler = log_filler if workload in ("agentic", "toolcall") else code_filler
    material = filler(rng, context_tokens * CHARS_PER_TOKEN)
    return f"<material>\n{material}\n</material>\n\n{INSTRUCTIONS[workload]}"


def percentile(values, fraction):
    if not values:
        return None
    ordered = sorted(values)
    position = (len(ordered) - 1) * fraction
    low, high = math.floor(position), math.ceil(position)
    return ordered[low] + (ordered[high] - ordered[low]) * (position - low)


def lane_plan(wave):
    """(name, workload class, is_background) for each lane in one wave."""
    plan = [(name, CLASSES[(wave + index + 1) % len(CLASSES)], False)
            for index, name in enumerate(INTERACTIVE)]
    plan.append(("background", CLASSES[wave % len(CLASSES)], True))
    return plan


def consume_stream(lines, clock):
    """Parse an SSE chat stream. clock() is called once per output delta."""
    first = last = None
    deltas = 0
    usage = None
    done = False
    error = None
    for raw in lines:
        line = raw.decode("utf-8", "replace").strip() if isinstance(raw, bytes) else raw.strip()
        if not line.startswith("data:"):
            continue  # blank separators, keepalive comments and other SSE fields
        data = line[len("data:"):].strip()
        if data == "[DONE]":
            done = True
            break
        try:
            event = json.loads(data)
        except json.JSONDecodeError:
            error = "invalid JSON in stream"
            break
        if not isinstance(event, dict):
            error = "stream event is not a JSON object"
            break
        if event.get("error"):
            error = f"stream error: {str(event['error'])[:200]}"
            break
        if isinstance(event.get("usage"), dict):
            usage = event["usage"]
        for choice in event.get("choices") or []:
            delta = choice.get("delta") or {}
            if delta.get("content") or delta.get("reasoning_content") or delta.get("tool_calls"):
                now = clock()
                first = now if first is None else first
                last = now
                deltas += 1
    return {"first": first, "last": last, "deltas": deltas, "usage": usage, "done": done, "error": error}


def run_request(url, headers, body, timeout):
    opener = build_opener(ProxyHandler({}))  # loopback and LAN endpoints: ignore environment proxies
    started = time.perf_counter()
    try:
        with opener.open(Request(url, data=body, headers=headers, method="POST"), timeout=timeout) as response:
            stream = consume_stream(response, time.perf_counter)
    except HTTPError as exc:
        detail = exc.read(200).decode("utf-8", "replace").strip()
        return _failed(f"HTTP {exc.code}: {detail}", time.perf_counter() - started)
    except (OSError, http.client.HTTPException) as exc:
        return _failed(f"{type(exc).__name__}: {exc}", time.perf_counter() - started)
    finished = time.perf_counter()

    error = stream["error"]
    if error is None and not stream["done"]:
        error = "stream ended without [DONE]"
    if error is None and stream["deltas"] == 0:
        error = "stream produced no output"
    usage = stream["usage"] or {}
    if isinstance(usage.get("completion_tokens"), int):
        tokens, source = usage["completion_tokens"], "usage"
    else:
        tokens, source = stream["deltas"], "stream_deltas"
    first, last = stream["first"], stream["last"]
    decode_seconds = last - first if first is not None and tokens >= 2 and last > first else None
    return {
        "error": error,
        "wall_seconds": finished - started,
        "ttft_ms": (first - started) * 1000 if first is not None else None,
        "decode_seconds": decode_seconds,
        "decode_tok_s": (tokens - 1) / decode_seconds if decode_seconds else None,
        "tokens": tokens,
        "tokens_source": source,
        "prompt_tokens": usage.get("prompt_tokens") if isinstance(usage.get("prompt_tokens"), int) else None,
    }


def _failed(error, wall_seconds):
    return {"error": error, "wall_seconds": wall_seconds, "ttft_ms": None, "decode_seconds": None,
            "decode_tok_s": None, "tokens": 0, "tokens_source": None, "prompt_tokens": None}


def run_lane(name, workload, background, wave, args, url, api_key, run_id, barrier, deadline):
    headers = {
        "Content-Type": "application/json",
        "Accept": "text/event-stream",
        "Authorization": f"Bearer {api_key}",
        "X-Session-Id": f"load-{run_id}-{name}",
        "X-Workload-Class": "background" if background else "interactive",
    }
    barrier.wait()
    requests = []
    attempt = 0
    while True:
        rng = random.Random(f"{args.seed}:{wave}:{name}:{attempt}")
        payload = {
            "model": args.model,
            "messages": [{"role": "system", "content": "Follow the user's instructions."},
                         {"role": "user", "content": build_prompt(workload, CONTEXTS[args.context], rng)}],
            "stream": True,
            "stream_options": {"include_usage": True},
            "temperature": 0,
            "max_tokens": args.max_tokens,
        }
        record = run_request(url, headers, json.dumps(payload).encode(), args.timeout)
        requests.append(record)
        attempt += 1
        if time.monotonic() >= deadline:
            break
    return {"lane": name, "workload_class": workload, "background": background, "requests": requests}


def summarize_lane(lane):
    ok = [r for r in lane["requests"] if r["error"] is None]
    timed = [(r["tokens"] - 1, r["decode_seconds"]) for r in ok if r["decode_seconds"]]
    ttfts = [r["ttft_ms"] for r in ok if r["ttft_ms"] is not None]
    prompts = [r["prompt_tokens"] for r in ok if r["prompt_tokens"] is not None]
    errors = [r["error"] for r in lane["requests"] if r["error"]]
    return {
        "lane": lane["lane"],
        "workload_class": lane["workload_class"],
        "background": lane["background"],
        "requests": len(lane["requests"]),
        "errors": len(errors),
        "error_samples": errors[:3],
        "completion_tokens": sum(r["tokens"] for r in ok),
        "decode_tok_s": (sum(t for t, _ in timed) / sum(s for _, s in timed)) if timed else None,
        "ttft_ms_median": statistics.median(ttfts) if ttfts else None,
        "prompt_tokens_median": statistics.median(prompts) if prompts else None,
    }


def summarize_wave(wave, lanes):
    summaries = {lane["lane"]: summarize_lane(lane) for lane in lanes}
    rated = [(s["decode_tok_s"], name) for name, s in summaries.items() if s["decode_tok_s"] is not None]
    slowest_rate, slowest = min(rated) if rated else (None, None)
    return {
        "wave": wave,
        "background_class": next(s["workload_class"] for s in summaries.values() if s["background"]),
        "slowest_lane": slowest,
        "slowest_lane_tok_s": slowest_rate,
        "errors": sum(s["errors"] for s in summaries.values()),
        "lanes": summaries,
    }


def run_wave(wave, args, url, api_key, run_id):
    plan = lane_plan(wave)
    barrier = threading.Barrier(len(plan))
    deadline = time.monotonic() + args.sustain_seconds
    with ThreadPoolExecutor(max_workers=len(plan)) as pool:
        futures = [pool.submit(run_lane, name, workload, background, wave, args, url, api_key, run_id,
                               barrier, deadline) for name, workload, background in plan]
        lanes = [future.result() for future in futures]
    return summarize_wave(wave, lanes), lanes


def summarize_run(waves, raw_lanes):
    rates = [w["slowest_lane_tok_s"] for w in waves if w["slowest_lane_tok_s"] is not None]
    ttfts = [r["ttft_ms"] for lanes in raw_lanes for lane in lanes for r in lane["requests"]
             if r["error"] is None and r["ttft_ms"] is not None]
    requests = sum(len(lane["requests"]) for lanes in raw_lanes for lane in lanes)
    return {
        "waves": len(waves),
        "waves_with_rate": len(rates),
        "slowest_lane_tok_s_median": statistics.median(rates) if rates else None,
        "slowest_lane_tok_s_p10": percentile(rates, 0.10),
        "slowest_lane_tok_s_min": min(rates) if rates else None,
        "ttft_ms_median": statistics.median(ttfts) if ttfts else None,
        "requests": requests,
        "errors": sum(w["errors"] for w in waves),
    }


def _format_rate(value):
    return "n/a" if value is None else f"{value:.1f}"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--base-url", default="http://127.0.0.1:18197/v1",
                        help="OpenAI-compatible base URL that ends in /v1")
    parser.add_argument("--model", default="local/matched")
    parser.add_argument("--context", choices=tuple(CONTEXTS), default="2k",
                        help="target prompt size per request (approximate)")
    parser.add_argument("--waves", type=int, default=4, help="waves; four waves rotate through every class")
    parser.add_argument("--sustain-seconds", type=float, default=0.0,
                        help="keep each lane sending back-to-back requests for at least this long per wave "
                             "(default 0: one request per lane per wave)")
    parser.add_argument("--max-tokens", type=int, default=256)
    parser.add_argument("--timeout", type=float, default=300.0, help="per-request socket timeout in seconds")
    parser.add_argument("--seed", type=int, default=0, help="seed for the synthetic filler")
    parser.add_argument("--out", type=Path, help="write the full JSON report here")
    args = parser.parse_args(argv)
    if args.waves < 1 or args.max_tokens < 1 or args.sustain_seconds < 0 or not args.timeout > 0:
        parser.error("waves and max-tokens must be positive; sustain-seconds nonnegative; timeout positive")

    api_key = os.environ.get("SPLASH_API_KEY", "").strip()
    if not api_key:
        print("SPLASH_API_KEY is not set; export the router's Bearer token first.", file=sys.stderr)
        return 2

    url = args.base_url.rstrip("/") + "/chat/completions"
    run_id = uuid.uuid4().hex[:8]
    started_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    waves, raw_lanes = [], []
    for wave in range(args.waves):
        summary, lanes = run_wave(wave, args, url, api_key, run_id)
        waves.append(summary)
        raw_lanes.append(lanes)
        rate = _format_rate(summary["slowest_lane_tok_s"])
        print(f"wave {wave + 1}/{args.waves} background={summary['background_class']} "
              f"slowest={summary['slowest_lane'] or 'none'} {rate} tok/s errors={summary['errors']}",
              flush=True)

    overall = summarize_run(waves, raw_lanes)
    print(f"summary over {overall['waves_with_rate']}/{overall['waves']} waves: "
          f"median {_format_rate(overall['slowest_lane_tok_s_median'])} tok/s, "
          f"p10 {_format_rate(overall['slowest_lane_tok_s_p10'])}, "
          f"min {_format_rate(overall['slowest_lane_tok_s_min'])}; "
          f"requests {overall['requests']}, errors {overall['errors']}", flush=True)

    report = {
        "config": {"base_url": args.base_url, "model": args.model, "context": args.context,
                   "context_tokens": CONTEXTS[args.context], "max_tokens": args.max_tokens,
                   "waves": args.waves, "sustain_seconds": args.sustain_seconds,
                   "timeout": args.timeout, "seed": args.seed, "run_id": run_id,
                   "started_at": started_at},
        "waves": [{**summary, "lane_detail": lanes} for summary, lanes in zip(waves, raw_lanes)],
        "summary": overall,
    }
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
        print(f"wrote {args.out}")
    return 1 if overall["errors"] else 0


if __name__ == "__main__":
    sys.exit(main())
