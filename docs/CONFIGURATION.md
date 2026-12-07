# Engine configuration

All flags are upstream Splash 1.7.7 options. [serve/start-splash.sh](../serve/start-splash.sh) exposes each as a `SPLASH_*` environment override. Defaults are the released configuration.

| Flag | Primary | Replica | Why |
| --- | --- | --- | --- |
| `--max-context` | 131072 | 40945 | The replica window is the largest that fits 32 GB with resident experts. |
| `--expert-memory` | `off` (resident) | `18G` | 18G holds all 17.3 GiB of routed experts resident on the 32 GB M4. Measured: removes expert streaming from the replica decode path. |
| `--max-memory` | 26G | 24G | Upper bound for the engine. Swap stayed flat in a 15-minute four-agent run. |
| `--decode-share` | **4** | 0.5 | Seconds of decode allowed per second of prefill. The upstream default is 0.5. At 4, agents keep decoding while another agent's long prompt is prefilled. Measured: slowest of four agents rose from a median of 39.2 to 74.0 tok/s (+89%), the biggest single gain in this project. On a single lane it has no effect. |
| `--verify-rows` | `all` | `all` | "Repeatable answers": deterministic speculative verification. `auto` is slightly faster but non-deterministic from run to run. |
| `--kv-format` / `--state-format` / `--cached-states` | int8 / fp32 / int8 | same | Upstream recommended for this model |
| `--ple-memory` | auto | auto | |
| `--activations` / `--weights` / `--idle-release` | bf16 / original / off | same | |
| `--model` | `local/matched` | same | Served model id. Clients must use it. |

**Speculative decoding.** DFlash2, upstream and on by default for this model in Splash, is used on both Macs. The optional D-MTP drafter ([docs/dmtp](dmtp/)) is opt-in through `SPLASH_DMTP=on`. It is faster on agentic and tool-call work and slower on reasoning and code generation, and it changes numerics: it does not pass the near-tie numerics gate (Gate 1c). It was **not** made the default.

**256K context.** `SPLASH_MAX_CONTEXT=262144 SPLASH_EXPERT_MEMORY=off` on the primary starts and runs a single lane. Multi-agent 256K operation was not qualified.
