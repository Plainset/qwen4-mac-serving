# Experimental findings

This document records measured optimisation work for serving Qwen4-35B-A3B with the Splash engine on two Apple Silicon Macs: what worked, what failed (with the numbers), and what is still untested.

| Label | Meaning |
|---|---|
| **MEASURED** | Observed in a run with recorded artifacts. The run type (live HTTP, engine-level, microbenchmark or synthetic) is stated where it matters. |
| **PROJECTION** | Arithmetic or model output. Not run on the target configuration. |

Speed figures are decode tokens per second (tok/s) per agent unless stated. "Slowest agent" is the minimum across lanes in one wave.

| Term | Meaning |
|---|---|
| M6 Mac | 32 GB unified memory, 153.6 GB/s large-stream GPU rate. Primary Splash server, up to three agent lanes. |
| M4 Mac | 32 GB unified memory, 104.5 GB/s large-stream GPU proxy. Full model replica, one short-context lane. |
| Model | Qwen4-35B-A3B, oQ4e. 30 gated-DeltaNet (GDN) layers and 10 full-attention layers; 256 routed experts, top-8. |
| Engine | Splash 1.7.7 (`26e237fd`) unless stated, with stock DFlash2 speculative decoding. |
| Released configuration | M6 `--decode-share 4`; M4 `--expert-memory 18G --max-memory 24G`; `--verify-rows all`; router prompt limit 24,000. Benchmarks use temperature 0 and 512 output tokens per agent. |

## Summary

- **Biggest gain: M6 decode share 0.5 → 4.** Slowest of four agents rose from a median of 39.2 to 74.0 tok/s (+89%), with only that flag changed. **MEASURED.**
- **Released 3+1 configuration:** slowest-agent median **63.6 tok/s** over a 15-minute, 21-wave run with the request profile off (39.2 before tuning), and **51.0 tok/s** over a 15-minute, 20-wave run of the full production setup with the agent-tuned profile. **MEASURED.** The 90 tok/s-per-agent objective was **not met**. With the profile off, the binding lane is the M4 Mac on reasoning or tool-call work (lane medians 52.5 and 52.9 tok/s).
- **Resident experts on the M6 Mac:** short-probe decode rose from 79–90 to 89–94 tok/s. **MEASURED.**
- **Context-aware routing** beat M6-only placement on populated prompts of about 18K tokens: 39.9 vs 21.0 tok/s mean wall rate. **MEASURED.**
- **Several promising paths did not hold up:** adaptive verification, wider verify rows, two attention/GDN kernel ports, a draft-vocabulary row trim, and stateless remote-GPU offload (section 2).

---

## 1. What worked

### 1.1 Four-agent serving, released configuration (MEASURED)

Four distinct agents at once (agentic, codegen, tool-call and reasoning prompts), three on the M6 Mac and one on the M4 Mac, through the live router. Decode rate is per agent over its own output window, so it includes slowdown from other agents' prefills.

| Workload | M6 lanes, release runs | M6 median, 900 s run | M4 lane, release runs | M4 median, 900 s run | M6 / M4 median, 900 s production run (agent-tuned profile) |
|---|---|---:|---|---:|---:|
| Agentic | 87–124 | 109.5 | 71–78 | 72.2 | 96.6 / 65.4 |
| Codegen | 104–144 | 129.9 | 81–83 | 83.4 | 83.1 / 48.9 |
| Tool call | 71–97 | 92.2 | 52–53 | 52.9 | 79.4 / 51.8 |
| Reasoning | 60–87 | 79.2 | 51–53 | 52.5 | 74.5 / 45.4 |

| Run | Slowest agent tok/s | Config |
|---|---|---|
| Before tuning, same harness | 37–48 (median 39.2) | M6 decode share 0.5; M4 16G |
| Released, 2K/16K/32K confirmation, 6 waves | 60.2–82.1 (median 73.3) | M6 decode share 4; M4 18G |
| Released, 15-minute run at 16K, 21 waves | **median 63.6** (p10 52.3, min 50.7) | Same, request profile off; 0 errors; memory pressure normal |
| Production setup with agent-tuned profile, 15 minutes at 16K, 20 waves | **median 51.0** (p10 45.1, min 43.8) | Same engine; thinking-mode sampling (temperature 1.0) from the profile; 0 errors; min free memory 12% M6, 14% M4 |

### 1.2 M6 decode share (MEASURED)

Four-agent waves; M4 Mac at 16G; prompts of 2K and 16K; 4 waves of 4 lanes per arm.

| M6 `--decode-share` | Slowest lane, median (range) | Aggregate decode, median |
|---|---|---:|
| 0.5 (upstream default) | 39.2 (37.1–47.5) | 89.0 |
| 2 | 65.0 (53.4–72.5) | 102.2 |
| **4 (released)** | **74.0 (59.5–80.9)** | 104.5 |

Per-class M6 lane medians (2–4 lanes per cell, so noisy):

| M6 lane | Share 0.5 | Share 2 | Share 4 |
|---|---:|---:|---:|
| Agentic | 44.7 | 120.5 | 112.0 |
| Codegen | 71.4 | 89.3 | 127.0 |
| Tool call | 39.2 | 92.2 | 91.5 |
| Reasoning | 89.0 | 68.1 | 88.0 |

A decode-share 8 arm (median 76.2, range 68.3–82.4) used different prompt lengths, so it isn't matched. There is no evidence that 8 beats 4.

### 1.3 M4 Mac expert residency, 16G → 18G (MEASURED)

| M4 `--expert-memory` | M4 agentic median | M4 codegen median | Slowest lane, median (range) |
|---|---:|---:|---:|
| 16G | 65.9 (n=2) | 79.5 (n=2) | 74.0 (59.5–80.9), 4 waves |
| 18G (all 17.3 GiB routed experts resident) | 73.5 (n=3) | 82.1 (n=3) | 73.3 (60.2–82.1), 6 waves |

The M4 agentic lane gained about 8 tok/s. The M4 reasoning and tool-call lanes, which bind the long run, weren't measured at 16G.

### 1.4 M6 Mac expert residency (MEASURED, one lane, short probes)

| M6 `--expert-memory` | Decode tok/s (two probes) | Cold TTFT, short prompt |
|---|---:|---:|
| 14G (streamed) | 79.1 / 88.4 | 1.2 s |
| 16G (streamed) | 80.0 / 89.8 | 1.2 s |
| **off (all routed experts resident, 26G budget)** | **89.0 / 92.8–94.0** | **0.1 s** |

With streamed experts at 16G, 99.7% of the expert-load time came from cache misses: 8.23 ms per cycle, against 0.02 ms on all-hit cycles. A larger PLE row cache gave no gain (93.4 vs 94.0) and reduced KV capacity.

### 1.5 Context-aware routing (MEASURED)

Four streams, two passes; the M6 Mac at 131,072 context, the M4 Mac at 16G with a 40,945-token ceiling.

| Placement | Coding prompts, mean wall tok/s | Populated (~18K) prompts, mean wall tok/s | Populated wave duration |
|---|---:|---:|---:|
| 4+0 (M6 only) | 88.6 | 21.0 | — |
| **3+1 (routed)** | **159.0** | **39.9** | **51.3 s** |
| 2+2 (routed) | — | — | 97.7 s |

**Functional check:** two isolated OpenCode instances, each running a primary agent that delegated to a subagent at the same time. Answers were correct, sessions stayed separate, and nothing failed. The second concurrent subagent failed over to the M6 Mac, because the M4 Mac admits one chat at a time.

The 24,000-token limit is the launch default and wasn't swept.

### 1.6 Verify rows: `all` vs `auto` (MEASURED)

| `--verify-rows` | Slowest lane, median (range) | Aggregate, median |
|---|---:|---:|
| `all` | 39.2 (37.1–47.5) | 89.0 |
| `auto` | 42.4 (37.8–54.0) | 91.8 |

The ranges overlap at n=4. The release keeps `all`, which keeps answers repeatable.

### 1.7 Agent-tuned request profile (MEASURED; 7 tasks, one trial each)

| Arm | Passed | Wall vs default | Thinking-cap triggers |
|---|---:|---:|---:|
| A, default | 5/7 | — | — |
| **B, agent-tuned (caps 8,192 main / 2,048 subagent)** | 5/7 | **−46%** | 0 of 38 |
| B with a 2,048 main cap | 6/7 | −37% | 2 of 34 |
| C, B + bias-to-action prompt | 6/7 | −50% | 0 of 31 |

Most of the gain comes from two tasks where the default had a very long or runaway turn. On the other five tasks, wall time was about equal.

### 1.8 Single-lane long context on the M6 Mac (MEASURED, cache-heavy follow-ups)

| Profile | Populated tokens | Decode tok/s | Notes |
|---|---:|---:|---|
| 256K, 12G experts | 262,154 | 72.2 | Pressure level 1; 99.990% prefix reuse; 0.33 s TTFT |
| 256K, experts resident | 245,249 | 124.0–143.8 | Pressure level 2 (warning) |
| 131K, two turns | 115,123 → 115,239 | 118.2 → 134.7 | Turn 1 cold TTFT 82 s; turn 2 TTFT 0.20 s |

Multi-lane 256K isn't qualified.

### 1.9 Engine-level baseline by lane count (MEASURED, M6 Mac, no HTTP)

Per-lane mean tok/s (aggregate divided by lanes); each cell is the range across contexts.

| Lanes | Agentic | Codegen | Tool call | Reasoning | Contexts |
|---|---|---|---|---|---|
| 1 | 91.7–121.5 | 127.7–143.3 | 83.7–94.3 | 90.3–115.5 | 2K–256K |
| 2 | 75.4–78.9 | 79.5–113.6 | 64.4–73.3 | 66.0–80.5 | 2K–128K |
| 3 | 56.8–68.9 | 58.7–81.3 | 58.0–63.0 | 52.2–68.3 | 2K–64K |
| 4 | 52.6–60.4 | 53.2–78.1 | 47.3–52.3 | 46.8–52.9 | 2K–64K |

Single-lane cycle time stays at about 39–43 ms out to 256K. The drop is set by concurrency, not context length.

### 1.10 Refit moved off the engine thread (MEASURED, M4 Mac synthetic; opt-in)

The engine-thread time on a refit cycle fell from 8,222/14,575 µs to 14/41 µs (p50/p95), enabled with `SPLASH_ENGINE_OVERLAP=1`. Not measured end to end on the M6 Mac, and there is no tok/s figure.

### 1.11 What limits single-lane decode

- **MEASURED:** 36.2 ms per cycle at 3.4 tokens per cycle (94 tok/s), one lane, resident experts.
- **PROJECTION:** about 3.88 GB of weight traffic per cycle gives 25.3 ms at 153.6 GB/s. The remaining ~10.9 ms is unattributed.
- **PROJECTION:** draft quality limits tokens per cycle. The expected accepted path is about 2.4 positions, against a ceiling of 7.
- **MEASURED (M4 microbenchmark):** GDN recurrent layers scale linearly in lanes and are bound by fp32 state bandwidth at two lanes and above.
- **MEASURED:** host time between cycles is 0.21–0.26 ms, or 0.5–0.7% of a cycle.

---

## 2. What failed or was abandoned

| Attempt | Measured result | Outcome |
|---|---|---|
| Adaptive verification (per-lane acceptance calibration) | M6, one lane, `auto`: stock 100.5; adaptive 133.6 with a floor, 104.1 without | **Not promoted.** Both adaptive arms change output hashes, so the speeds aren't comparable outputs. |
| Single-lane verify-width sweep | M6: width 6 82.8, stock 81.1, width 16 78.3 tok/s | Wider rows lost at one lane. A claimed larger gain failed replication. |
| Verify-width fidelity | 32K greedy runs diverge at token 40 across widths; sampled-width gate fails the 0.01 TV threshold | That's why the release keeps `--verify-rows all`, and why changes are judged against a near-tie gate. |
| Dropping the anchor row from the draft vocabulary projection | M4: 9.473 vs 9.476 ms (reversed: 9.471 vs 9.602) | No repeatable saving. |
| Register-resident attention scoring (NanoAttention-style port) | M4: 32.9 vs 44.3 µs at 8K; 458.9 vs 846.5 µs at 262K | Rejected: slower at every width. |
| Direct-stripe attention variant | M6, 262K: −221.9 µs per layer at 8 rows | Rejected: slower, and it changed BF16 outputs. |
| GDN verify kernel port | M6: −1 to −8 µs per layer at 1–8 chains; +8 µs at a 16-row tree | Mixed. Not adopted. |
| Fused MoE kernel from an older sweep | Synthetic: 1,716 → 1,102 µs | Doesn't transfer: stock Splash already fuses these paths. |
| Native MTP, 7 drafts, synthetic pack | 35.8 vs 161.3 tok/s plain; 0 accepted drafts | Rejected for that pack. |
| Broad 6-bit dense precision | Saved 0.34 GiB; verify wall +23.7%; token agreement 1.95% | Not repeated. |
| Checkpoint-level expert repacking | Replay predicts 0.18–1.41% fewer reads | Held: not worth a rewrite. |
| Streamed experts on the M6 Mac | 79–90 vs 89–94 tok/s resident | Superseded by resident experts. |
| Four-worker tool loop, aggregate throughput | Aggregate 59.3 → 83.4 tok/s, but graded passes per minute 1.62 → 1.40 | Aggregate gains didn't become completed work; per-agent rate is the target. |
| D-MTP drafter as default | Matched pair: agentic 154 vs 112 and tool call 110 vs 92 up; reasoning 70 vs 88 and codegen 119 vs 127 down; slowest lane 62.7 vs 74.0 | **Opt-in only.** Changes numerics and does not pass the near-tie gate (1c); no SWE-Bench check yet. That arm also used `auto` verify rows. |
| Updated upstream native MTP head ("1207" revision) in D-MTP | M4, one lane, 2K: reasoning 44.2 → 43.6, codegen 43.1 → 45.1 tok/s (within run noise); stock DFlash2 55.0 / 80.5. Greedy output bit-identical | **Not adopted.** Higher deep-depth acceptance, lower first-token acceptance on reasoning. Details: [dmtp/MTP-1207.md](dmtp/MTP-1207.md). Retraining D-MTP on the new head is untested. |
| Stateless remote-GPU offload (tensor ops over SSH to a CUDA box) | Parity 21/21, but 683–5,669× slower than local CPU | Falsified for small and medium work. Persistent heavy jobs not tested. |
| M4 with 18G experts and a 27G budget at two lanes | Sustained pressure level 2 with growing swap | Replaced by 18G/24G with one active chat. |
| Thunderbolt hop to the M4 replica | The listener closed connections under one Python build | The router runs on the M4 and reaches it over loopback. |
| Splitting one model across both Macs (pipeline or tensor parallel) | PROJECTION only: best 1.22× at four lanes, below 1× at one lane | Not built. Replicas with request routing were chosen. |

---

## 3. Untested or deferred

### 3.1 Untested on target hardware

| Candidate | Evidence | Gate before promotion |
|---|---|---|
| bf16 recurrent state (`--state-format bf16`) | MEASURED (M4 kernel): −21–29% GDN time. PROJECTION (M6): 0.4–2.3 ms per cycle | Graded A/B on agent tasks and the SWE subset |
| Single-lane paired MoE kernel | MEASURED: bit-identical on model-free checks. PROJECTION: 0–1.5 ms per cycle | Whole-cycle parity and a one-lane wall A/B on the M6 |
| Thin attention split, live | MEASURED probe: 34–60 µs per layer at 262K. PROJECTION: 0.3–0.6 ms per cycle | Live cycle A/B |
| 16-row decode attention tile | PROJECTION: 2–4 ms per wide lane per cycle at 32K | Build, byte parity, live A/B |
| Precision tiers (AF6 dense, AF3 middle-layer experts) | MEASURED (synthetic): error 0.04 (AF6), 0.27 (AF3); up to 3.2 GiB saved | KL screen, then paired graded runs |
| D-MTP drafter | Does not pass the near-tie gate (1c); mixed speed | A gate pass, then its own SWE-Bench check |
| Agent-tuned profile | Active; 7 tasks × 1 trial | More trials; SWE-Bench subset rerun (see BENCHMARKS) |
| Engine overlap on the M6 Mac | M4 proxy only | End-to-end tok/s |
| Router prompt limit | Default 24,000, not swept | Sweep against M4 wall time and M6 p95 latency |

### 3.2 Needs extra hardware

| Item | Requirement | Status |
|---|---|---|
| D-MTP head training, the drafter workstream (see [drafter](drafter/)) | A discrete GPU such as an RTX 3070 Ti (8 GB) for offline training against a frozen target | Deferred until that GPU is available |
| Stronger remote drafter | A trained drafter. PROJECTION: wins only at 6 or more accepted IDs per cycle | Not started |
| Four or more agents at 256K | PROJECTION: about 23 GiB of KV and experts at 4 × 131K on 32 GB, before weights and arenas | Needs streamed experts or more memory |

### 3.3 Projections (not measured)

| Scenario | 1 lane | 2 lanes | 4 lanes | 6 lanes |
|---|---:|---:|---:|---:|
| Pipeline-parallel split across both Macs | 0.81× | 0.99× | 1.22× | 1.05× |
| Remote draft, stock yield | 0.85× | 0.89× | 0.94× | 0.95× |
| Remote draft, 6 IDs per cycle (yield not observed) | 1.50× | 1.57× | 1.65× | 1.67× |

At four lanes, 100 tok/s per agent would need about 400 tok/s aggregate, beyond the weight-stream model for this hardware. **PROJECTION.**

---

## 4. Limitations of this evidence

- Most live cells are 2–6 lanes from 2–4 waves. Treat differences under about 10 tok/s as noise.
- Release comparisons used 512 output tokens.
- The released configuration doesn't change model numerics. The agent-tuned profile and D-MTP change generation behaviour and are checked separately.
- SWE-Bench figures come from a predetermined 12-task subset, never an official score.
- All numbers are for the two Macs and the model described above.
