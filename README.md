# qwen4-mac-serving

Serve **Qwen4-35B-A3B** to several coding agents at once from Apple Silicon Mac minis. It runs on one Mac, or on two Macs in a "3+1" layout: three agents on the larger Mac (Apple M6) and one short-context subagent on the smaller Mac (Apple M4), behind a context-aware router.

This repository packages a working deployment: launch scripts, tuned engine settings, the router, an agent-tuned request profile, benchmark harnesses, and a record of what did and did not work. It builds on the upstream [Splash](https://github.com/incoai/splash) engine and its DFlash2 speculative decoding, and is explicit about which parts are upstream and which are ours (see [the stack](#the-stack-what-is-upstream-and-what-is-ours)).

> **Status: measured, not a product.** Everything below was measured on two specific Macs (see [Hardware](docs/HARDWARE-AND-LIMITATIONS.md)). One run per configuration unless stated. Raw data for every number is in [`results/`](results/).

## Biggest measured gain

> **One engine setting, `--decode-share 4`, raised the slowest of four simultaneous agents from 39.2 to 74.0 tok/s (+89%).**
> Only that flag changed between the two runs (4 waves each, 0 errors; ranges 37.1–47.5 vs 59.5–80.9 tok/s). Splash's default lets decode run 0.5 s per second of prefill, so agents stall whenever another agent's long prompt is being prefilled; at 4 they keep decoding. On a single agent it has no effect. Data: [`results/optimisation-impact.csv`](results/optimisation-impact.csv), runs `live3p1-stock-all` vs `live3p1-stock-all-ds4` in [`results/concurrency/`](results/concurrency/).

## Headline results: four agents at once (measured)

Four simultaneous streaming requests per wave (agentic, codegen, tool-call and reasoning workloads): three on the M6 at 16K context and one subagent on the M4 at 2K, through the router. "Slowest agent" is the slowest of the four streams in each wave; the median is over waves.

| Configuration | Slowest agent, median | p10 / min | Waves | Errors |
| --- | --- | --- | --- | --- |
| Before tuning (upstream defaults, 2K/16K) | 39.2 tok/s | 37.4 / 37.1 | 4 | 0 |
| Tuned engine, request profile off, **15-minute sustained** | **63.6 tok/s** | 52.3 / 50.7 | 21 | 0 |
| Full production setup with the agent-tuned request profile, **15-minute sustained** | **51.0 tok/s** | 45.1 / 43.8 | 20 | 0 |

- The agent-tuned profile turns on thinking-mode sampling (temperature 1.0). That costs per-stream speed (most likely through lower speculative acceptance; not separately measured), but it cut wall time per task by 46% at the same pass rate in the agent A/B below, because agents produce far fewer runaway thinking turns.
- After tuning, the slowest stream is usually the M4 subagent (M6 agents' median 82.6 tok/s vs M4 51.0 in the production run). Memory stayed healthy (min free 12% M6, 14% M4; swap flat).
- The original goal, 90 tok/s for every one of four agents, was **not met**.

All 15 concurrency runs, including failed and experimental ones, are listed in [`results/concurrency/concurrency-results.csv`](results/concurrency/concurrency-results.csv), with every wave and every stream in `concurrency-waves.csv`. Details: [BENCHMARKS](docs/BENCHMARKS.md).

## Other results (measured)

| What | Result |
| --- | --- |
| Single agent, engine level, one M6 Mac (Splash + DFlash2), 2K–128K context | 85–156 tok/s depending on workload; prefill ~1,400–1,750 tok/s ([table](docs/BENCHMARKS.md#2-single-agent-speed-upstream-splash--dflash2)) |
| Single agent at a **populated 256K context**, engine level, earlier qualification run (`--verify-rows auto`; the final config was qualified to 128K) | codegen **134.2 tok/s**, agentic 117.5, reasoning 97.6, tool calls 88.9; 24.5 GiB peak footprint, no swapouts; about 200 s to prefill a new 256K prompt ([details](docs/BENCHMARKS.md#earlier-256k-engine-measurement-measured-not-the-final-configuration)) |
| Our build vs latest upstream Splash, same session, identical flags (19 cells) | −0.6% to +0.7%: single-agent speed is upstream's, not ours |
| Prompt cache, production server: repeated 64K prompt | time to first token 44–45 s cold → under 0.1 s warm |
| SWE-Bench Pro V2, **predetermined 12-task subset** (not an official score), Qwen4 vs Claude Opus 4.8 | Qwen4 **9/12**, Opus 4.8 10/12 (baseline profile) |
| Agent-tuned request profile vs default (7 agent tasks, 1 run each) | same pass rate (5/7), **−46% wall time** |

## Quick start: one Mac

You need an Apple Silicon Mac with at least 32 GB of unified memory and macOS 27 or later. Allow about 35 GB of free disk for the model (about 33 GiB once downloaded).

```sh
# 1. Install Splash 1.7.7 (upstream instructions), pinned to the tested commit
#    26e237fdc067d1f0622bba42a063835ef9656b2f. See docs/INSTALL.md.
# 2. Download the Qwen4-35B-A3B oQ4e model through Splash (docs/INSTALL.md).
git clone https://github.com/Plainset/qwen4-mac-serving.git && cd qwen4-mac-serving
mkdir -p ~/.config/qwen4-3plus1
cat > ~/.config/qwen4-3plus1/env <<'EOF'
SPLASH_HOME=$HOME/splash
SPLASH_MODEL_DIR=$HOME/splash-data/models/.resolved/<model-hash>
PRIMARY_URL=http://127.0.0.1:18195
REPLICA_URL=http://127.0.0.1:18195
EOF
serve/install-service.sh primary      # Splash on :18195 (creates a random API key file)
serve/install-service.sh router       # router + agent-tuned profile on :18197
PRIMARY_URL=http://127.0.0.1:18195 serve/health-check.sh
```

Point your agent client at `http://127.0.0.1:18197/v1`, using the key from `~/.config/qwen4-3plus1/splash_api_key`. For OpenCode, see [docs/OPENCODE.md](docs/OPENCODE.md).

For two Macs, see [docs/INSTALL.md § Dual machine](docs/INSTALL.md#dual-machine-31).

## Running the tests

```sh
pip install -r requirements-dev.txt
python3 -m pytest -q
```

The tests need no GPU, model or server. Six agent-feel tests are skipped because they need the private task suite (see [bench/agent_feel](bench/agent_feel/README.md)).

## Documentation

| Doc | Contents |
| --- | --- |
| [INSTALL](docs/INSTALL.md) | Splash and model install, single- and dual-machine deployment, services |
| [ARCHITECTURE](docs/ARCHITECTURE.md) | 3+1 topology, router policy, session affinity, subagent lane |
| [CONFIGURATION](docs/CONFIGURATION.md) | Every engine flag we set and why: decode-share, expert residency, verify rows, KV and cache formats |
| [AGENT-PROFILE](serve/profiles/README.md) | Agent-tuned request profile (thinking caps, effort split, sampling), A/B results, rollback |
| [OPENCODE](docs/OPENCODE.md) | Client configuration, including subagent routing |
| [BENCHMARKS](docs/BENCHMARKS.md) | Measured results and how to reproduce every table |
| [FINDINGS](docs/FINDINGS.md) | What worked, what failed (with numbers), and open opportunities |
| [D-MTP](docs/dmtp/) / [Drafter research](docs/drafter/) | Optional D-MTP engine modification and drafter research |
| [HARDWARE-AND-LIMITATIONS](docs/HARDWARE-AND-LIMITATIONS.md) | Tested hardware, requirements, known limitations |
| [TROUBLESHOOTING](docs/TROUBLESHOOTING.md) | Common failures and fixes |
| [results/](results/) | Raw data behind every number (CSV and JSON) |
| [CONTRIBUTING](CONTRIBUTING.md) / [SECURITY](SECURITY.md) / [CHANGELOG](CHANGELOG.md) | How to contribute, report vulnerabilities, and what changed |

## The stack: what is upstream and what is ours

| Layer | Component | Origin |
| --- | --- | --- |
| Engine | Splash 1.7.7 (commit `26e237fd`): Metal inference engine, OpenAI-compatible server, KV, state and expert-memory machinery | **Upstream** [incoai/splash](https://github.com/incoai/splash) (Apache-2.0). Linked, not vendored. |
| Speculative decoding | DFlash2 drafter ([RadixArk/Qwen4-35B-A3B-Dflash2](https://huggingface.co/RadixArk/Qwen4-35B-A3B-Dflash2)), on by default in Splash; 3.3–6.2 committed tokens per decode cycle in our measurements | **Upstream**, stock |
| Model | Qwen4-35B-A3B, oQ4e quantisation with MTP head | **Upstream**; see [NOTICE](NOTICE.md). Linked, never redistributed. |
| Engine configuration | `--decode-share 4` (the [biggest gain](#biggest-measured-gain)), all routed experts resident on a 32 GB Mac, deterministic `--verify-rows all` | **Ours** (configuration of upstream features; see [CONFIGURATION](docs/CONFIGURATION.md)) |
| Router | `serve/router/`: context-aware 3+1 router (prompt-length gate, single-lane subagent pool, session affinity with a separate subagent key, failover, metrics) | **Ours** |
| Request profile | `serve/profiles/`: agent-tuned profile (role-split thinking caps, effort split, sampling), switchable live | **Ours** |
| Drafter research | D-MTP drafter integration as an optional patch against Splash, and an evaluation of a newer upstream MTP head; neither adopted as default | **Ours** ([docs/dmtp](docs/dmtp/), [docs/drafter](docs/drafter/)) |
| Service tooling | `serve/`: launch scripts, launchd services, health, smoke and rollback tools | **Ours** |
| Harnesses | `bench/`: four-agent load generator, agent-feel A/B harness, SWE-Bench Pro V2 subset driver | **Ours**. SWE-Bench Pro data and grading images are upstream and not included. |

Our own code is licensed under Apache-2.0 ([LICENSE](LICENSE)). Third-party components keep their own licences; see [NOTICE](NOTICE.md).
