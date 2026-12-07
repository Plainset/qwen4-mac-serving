# Benchmarks

Every number here is a **measurement** on the hardware in [HARDWARE-AND-LIMITATIONS](HARDWARE-AND-LIMITATIONS.md) unless it is labelled *projection*. Raw results are in [`results/`](../results/); one run per configuration unless stated.

## 1. Four concurrent agents (3+1)

Setup: each wave sends four streaming requests at the same moment through the router: three agents on the M6 Mac (primary context 2K, 16K or 32K) and one subagent on the M4 Mac (2K). The workloads are agentic, codegen, tool-call and reasoning, and the one sent to the M4 rotates each wave. Every request has its own session id, so waves do not share prompt cache. Decode tok/s is measured per stream over its own output window, so it includes slowdown from the other agents' prefills. "Slowest agent" is the slowest of the four streams in a wave.

Every 3+1 run, in the order it was run (none omitted; data in [`results/concurrency/`](../results/concurrency/)):

| Run | What changed | Waves | Slowest agent: median (p10; min–max) | M6 agents median | M4 agent median | Errors |
| --- | --- | ---: | --- | ---: | ---: | ---: |
| `live3p1-stock-auto` | upstream defaults, `--verify-rows auto` | 4 | 42.4 (39.0; 37.8–54.0) | 62.6 | 60.5 | 0 |
| `live3p1-stock-all` | upstream defaults, `--verify-rows all` (**before tuning**) | 4 | 39.2 (37.4; 37.1–47.5) | 47.9 | 74.0 | 0 |
| `live3p1-stock-all-ds2` | `--decode-share 2` | 4 | 65.0 (54.7; 53.4–72.5) | 92.2 | 74.2 | 0 |
| `live3p1-stock-all-ds4` | **`--decode-share 4`** | 4 | **74.0** (63.3; 59.5–80.9) | 94.3 | 74.0 | 0 |
| `live3p1-ds8-m4e18` | `--decode-share 8`, M4 experts fully resident (rejected) | 4 | 76.2 (69.1; 68.3–82.4) | 94.8 | 76.3 | 0 |
| `live3p1-final-ds4-m4e18` | released engine config, 2K/16K/32K confirmation | 6 | 73.3 (66.5; 60.2–82.1) | 91.6 | 79.6 | 0 |
| `sustained-900s-final` | released engine config, no request profile, 15 min at 16K | 21 | **63.6** (52.3; 50.7–81.6) | 99.6 | 70.9 | 0 |
| `sustained-900s-agent-tuned` | **full production setup** with the agent-tuned profile, 15 min at 16K | 20 | **51.0** (45.1; 43.8–73.4) | 82.6 | 51.0 | 0 |
| `live3p1-optc2-ds4` | experimental D-MTP drafter build (not deployed) | 4 | 62.7 (60.0; 59.0–77.0) | 102.5 | 74.9 | 0 |

What the runs show:

- **Biggest gain: `--decode-share 4`, 39.2 → 74.0 tok/s (+89%)**, with only that flag changed. Upstream lets decode run 0.5 s per second of prefill; with several agents, every long prompt stalls everyone else's decode.
- **Deterministic verification costs a little** with four agents (`auto` 42.4 → `all` 39.2, −7.5%). It is kept for repeatable answers.
- **`--decode-share 8`** was not adopted: the slowest agent barely moved and aggregate throughput fell (see the CSV).
- **The request profile trades stream speed for shorter tasks.** With the agent-tuned profile, the slowest agent drops from 63.6 to 51.0 tok/s, with the same harness, prompts and engine flags (the no-profile run used benchmark-started M4 server and router processes). The profile uses thinking-mode sampling (temperature 1.0), which plausibly lowers speculative acceptance (not measured here), and agents often stop early on a tool call. Its payoff is in the agent A/B (section 3): −46% wall time per task at the same pass rate.
- Memory in the production run: min free 12% on the M6 and 14% on the M4, swap flat, pressure normal.
- The 90 tok/s-per-agent objective was **not met**. After tuning, the M4 subagent is usually the slowest stream.
- One run per configuration; the "before → after" sustained comparison also changes M4 expert residency and the wave schedule, so only the single-flag rows are isolated.

**Why 3+1 across two Macs.** A pre-tuning sweep (about 1.7K-token prompts, 2 rounds per arm) compared the M6 alone with the M4 and M6 behind the router. At four agents, routing gave the slowest agent 62.6 vs 55.1 tok/s and aggregate 171 vs 120 tok/s. Rows `run=coding` in `concurrency-results.csv`.

Reproduce: `bench/concurrency/four_agent_load.py --context 16k --sustain-seconds 900`. Our runs used prompts partly derived from private agent transcripts. The public generator uses synthetic prompts of the same sizes, so expect similar but not identical numbers.

## 2. Single-agent speed (upstream Splash + DFlash2)

One agent on the M6 Mac, engine level (Splash's decode profiler, no HTTP), released flags, `--verify-rows all`. Output tok/s, with committed tokens per decode cycle (target token plus accepted draft tokens) in brackets. This is upstream Splash and DFlash2 performance on this hardware; we do not claim it as our engine work.

| Workload | 2K | 16K | 32K | 64K | 128K |
| --- | ---: | ---: | ---: | ---: | ---: |
| agentic | 99.9 (4.00) | 108.7 (4.31) | 114.2 (4.44) | 112.0 (4.41) | 128.4 (5.08) |
| codegen | 155.5 (6.16) | 138.7 (5.62) | 139.3 (5.59) | 130.2 (5.28) | 124.7 (5.08) |
| toolcall | 85.3 (3.31) | 94.2 (3.66) | 97.5 (3.72) | 96.4 (3.72) | 95.4 (3.71) |
| reasoning | 93.6 (3.62) | 93.4 (3.72) | 98.4 (3.84) | 102.2 (4.06) | 118.8 (4.83) |

| Context | Prefill tok/s (mean) | Engine time to first token | Peak engine footprint |
| --- | ---: | ---: | ---: |
| 2K | 1,752 | 1.2 s | 21.6 GiB |
| 16K | 1,577 | 10.4 s | 21.8 GiB |
| 32K | 1,517 | 21.6 s | 22.0 GiB |
| 64K | 1,469 | 44.6 s | 22.4 GiB |
| 128K | 1,393 | 94.1 s | n/a |

- **Against the latest upstream** (Splash `fff7d4e0`, 15 commits newer, built clean, same session, identical flags, 19 cells): −0.6% to +0.7%, median 0.0%. Data: [`results/single-agent/upstream-comparison.csv`](../results/single-agent/upstream-comparison.csv).
- **End to end through the production server** (one request at a time, temperature 0): time to first token 1.5–1.8 s at 2K, 10.3–10.7 s at 16K, 21.5–22.0 s at 32K and 44–45.5 s at 64K for a new prompt; 0.04–0.17 s for the same prompt again (99–100% prefix-cache hit).
- The final configuration was qualified up to 128K; its 256K cells were not run (the single-agent queue was stopped when the work moved to concurrency). The production server is capped at 128K context including output (`--max-context 131072`). One trial per cell. Data: [`results/single-agent/single-agent-performance.csv`](../results/single-agent/single-agent-performance.csv), `measurement_set=final`.

### Earlier 256K engine measurement (measured, not the final configuration)

An earlier qualification run on the same M6 Mac, the same Splash binary (`26e237fd`), model, drafter and prompts did measure 256K. It differs from the table above in one setting: Splash's default `--verify-rows auto` instead of `all`. It is an engine-level measurement (Splash's decode profiler, one lane, 24 decode cycles at 128K and 256K), not a production-server measurement: the production server does not accept 256K prompts.

| Workload | 128K, earlier run | **256K, earlier run** | 128K, final config (above) |
| --- | ---: | ---: | ---: |
| codegen | 138.7 | **134.2** | 124.7 |
| agentic | 121.5 | **117.5** | 128.4 |
| reasoning | 115.5 | **97.6** | 118.8 |
| toolcall | 94.3 | **88.9** | 95.4 |

At 256K: prefill 1,288–1,322 tok/s (198–204 s to first token for a new 256K prompt), peak process footprint 24.4–24.5 GiB, and no swapouts during any of the four rows. Rows `measurement_set=earlier-verify-auto` in the same CSV. Because the verify setting differs, read the two columns as separate measurements, not as a like-for-like trend.

## 3. Agent-feel A/B (request profile)

Seven multi-turn coding and debugging tasks with hidden tests, on the M6 Mac directly, one trial per task and arm. Harness: [`bench/agent_feel`](../bench/agent_feel/).

| Arm | Pass | Wall vs A | Thinking-cap triggers |
| --- | --- | --- | --- |
| A `qwen4-default` | 5/7 | — | n/a |
| **B `qwen4-agent-tuned`** (shipped) | 5/7 | **−46%** | 0 of 38 turns |
| B with a 2,048 main cap | 6/7 | −37% | 2 of 34 |
| B + bias-to-action prompt | 6/7 | −50% | 0 of 31 |

Most of the gain comes from two tasks where A had a runaway or very long thinking turn. On the other five tasks, wall time is about equal. One of A's requests ran past the 180 s timeout and is counted as a failure.

## 4. SWE-Bench Pro V2: predetermined 12-task subset

> **This is a predetermined 12-task subset of SWE-Bench Pro V2 (11 repositories, 6 HARD-51 tasks and 6 standard tasks). It is not an official SWE-Bench score.**

Protocol matched-v2.1 (fingerprint `9f1384e993d55fd7`), identical for both arms:
- 100 turns;
- 32,768 output tokens per turn, with up to 3 length continuations, inside a 131,072-token envelope;
- 60-minute agent wall clock;
- 300 s command timeout.

Grading ran in the official SWE-Bench Pro containers on an x86_64 Docker host. The agent sandbox deletes `/tests` and `/solution` before the agent starts. Reference solutions are never shown to the agent.

| Arm | Overall | HARD-51 | Standard | Agent wall (12 tasks) | Mean decode |
| --- | --- | --- | --- | --- | --- |
| Qwen4, baseline profile (M6 Mac, one agent at a time) | **9/12** | 5/6 | 4/6 | 2.44 h | 90.6 tok/s (84–106) |
| Claude Opus 4.8 (API, adaptive thinking) | **10/12** | 6/6 | 4/6 | 1.66 h | — |
| Qwen4, **agent-tuned profile** (final config) | not yet run | | | | |

Paired outcomes, baseline: both pass 9, Opus only 1 (ansible, where Qwen hit the context limit and still failed under a larger ceiling), Qwen only 0, both fail 2.

**Harness failures and scoring policy.**
- Each trial ends in one of four classes: `none` (resolved), `model_failure`, `budget_exhausted` or `harness_failure`. Only the first three are verdicts. A `harness_failure` means the infrastructure failed (the model API call still failed after the driver's transport retries, or grading could not produce a result). It is never scored as a pass or a fail.
- A task with a harness failure is run again from the start (`--resume`), until it gets a verdict. The scoreboard uses each task's single graded attempt. There is no best-of-n: an attempt that reached a verdict is final, whether pass or fail.
- Transport retries inside one trial are infrastructure policy, not part of the protocol fingerprint. Retryable responses are HTTP 408, 409, 429 and 5xx, plus mid-stream errors. The first pass allowed 3 attempts per call; retry passes allow 6, with 5–80 s backoff.
- **Two harness failures occurred, both in the Opus arm, both on the ansible task.** Each ended with "model API request failed" after the transport retries (3 and 6 attempts). The cause was the API proxy used for the Opus arm: it cut non-streaming calls at 120 s, and long adaptive-thinking turns on ansible ran longer. The driver was changed to stream the same request and reassemble the identical message object. The third attempt completed, was graded, and resolved the task. The Qwen arm had no harness failures. Both are counted in the scoreboard's "harness failure attempts" column.
- One Opus verdict (NodeBB `00c7…`) was regraded after a grading-side fix: Redis runtime files written by the task image had been swept into the patch and blocked `git apply`. The regrade excluded those files. The verdict stayed `model_failure` (patch applied; 1 of 2 required tests passed).

Per-task details: [`results/swebench-pro-v2-subset/baseline-matched-v2.1/scoreboard.md`](../results/swebench-pro-v2-subset/baseline-matched-v2.1/scoreboard.md). The Opus 4.8 arm is reused for the agent-tuned comparison: the model, tasks, protocol and grading are unchanged, and only the Qwen serving profile differs.

Reproduce:
1. Fetch the task directories from the [SWE-Bench Pro dataset](https://huggingface.co/datasets/ScaleAI/SWE-bench_Pro).
2. Run `python -m bench.swebench_pro_v2.live_driver --protocol matched-v2.1 --arms qwen --tasks-dir <tasks> --qwen-base-url http://127.0.0.1:18197/v1 --qwen-model-id local/matched --docker-host ssh://<user>@<x86-docker-host> --results out.jsonl`.
