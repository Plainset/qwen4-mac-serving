# Notice and attribution

Copyright 2026 Plainset.

This repository contains only original code, configuration and documentation, licensed under Apache-2.0 ([LICENSE](LICENSE)). It does **not** contain third-party source code, model weights or benchmark task content. The components below are referenced by URL and installed by the user.

| Component | Role | Upstream | Licence | In this repo |
|---|---|---|---|---|
| Splash 1.7.7 (commit `26e237fdc067d1f0622bba42a063835ef9656b2f`) | Metal inference engine, OpenAI-compatible server, DFlash2 speculative decoding | https://github.com/incoai/splash | Apache-2.0 | Linked. The optional D-MTP patch in `docs/dmtp/` is a derivative of Splash, licensed Apache-2.0. |
| Splash third-party components | Bundled inside Splash (see its `THIRD_PARTY_NOTICES`) | the Splash tree | Various permissive licences | Linked |
| Qwen4-35B-A3B | Base model | https://huggingface.co/Qwen/Qwen4-35B-A3B | Apache-2.0 | Linked |
| Qwen4-35B-A3B-oQ4e-mtp | Quantised weights served by Splash | https://huggingface.co/mlx-community/Qwen4-35B-A3B-oQ4e-mtp | Apache-2.0 | Linked (about 33 GiB, never redistributed) |
| oQ quantiser (oMLX) | Produced the oQ4e checkpoint | https://github.com/jundot/omlx | Apache-2.0 | Linked |
| DFlash2 drafter for Qwen4-35B-A3B | Speculative drafter loaded by Splash | https://huggingface.co/RadixArk/Qwen4-35B-A3B-Dflash2 | Apache-2.0 | Linked |
| D-MTP drafter checkpoint `Piggy12/Qwen4-35B-A3B-dmtp` | Optional drafter for the D-MTP patch | https://huggingface.co/Piggy12/Qwen4-35B-A3B-dmtp | Apache-2.0 per its model card (no licence file shipped; see docs/drafter/WEIGHTS.md) | Linked, never redistributed |
| OpenCode 2.4.4 | Agent client | https://github.com/anomalyco/opencode | MIT | Linked (config examples only) |
| SWE-Bench Pro harness and dataset | Benchmark tasks and official grading images | https://github.com/scaleapi/SWE-bench_Pro-os, https://huggingface.co/datasets/ScaleAI/SWE-bench_Pro | Harness MIT; task content under each upstream repository's licence | Linked. Only instance IDs and image tags are listed in `bench/swebench_pro_v2/subset_manifest*.json`. No problem statements, tests or reference solutions are included. |

Claude Opus 4.8 results in `results/` are outputs of the Anthropic API, used as a comparison arm.
