# D-MTP patch for Splash

Upstream repository: https://github.com/incoai/splash

Exact upstream base: `26e237fdc067d1f0622bba42a063835ef9656b2f` (`26e237fd`). All existing Splash code, including the files modified below and the operators reused by D-MTP, is attributed to `github.com/incoai/splash`. This patch adds our D-MTP implementation; it does not claim authorship of upstream Splash.

## Final source and extraction

The final implementation is `optc2`, commit `b734e8b082346f52532588c8f16904326fa8334e`, plus the `serve-native` allocation-accounting and memory-plan fix in `8ef70ff918032eb85ca3ce024ade172f050a98fc`.

D-MTP history included: `46475dee` (initial files), `8d8cf82d` (target taps and decode KV commit), `c9df5c3d` (native baseline), `04f1ec6e` (selector/tree wiring and budget), `be0cc5dd` (skip stock draft allocations and size KV by lanes), `1dfdd5f1` (split-K attention), `b734e8b0` (probability-sensitive prior and restored pruning floor), and `8ef70ff9` (allocation accounting).

The four new files and all modified D-MTP hook files except `Runtime.cpp` are copied exactly from the final source commit. `Runtime.cpp` is adapted to remove EAGLE-3, two-pass DFlash experiments, and profiling additions; local context-buffer aliases are renamed for D-MTP. EAGLE-3 files, temporary benchmarks, benchmark Makefile targets, profiling/distillation instrumentation, and two-pass DFlash changes are excluded.

The final D-MTP selector uses earlier lookup and CostLine work that is absent from upstream base. Those required runtime changes are separated in `patches/0001-lookup-costline-prerequisites.patch`: `0a66bb96`, `72fe98b3`, `69ff5c20`, `f19aeb8e`, `d1091c82`, `9dfb7dc9`, `957d60a7`, and `cc659fdd`. Only their runtime files are included. `patches/0002-dmtp-optc2.patch` contains the D-MTP implementation and hooks against that prerequisite state. The combined `dmtp-splash.patch` is the same final tree expressed directly against upstream base. Apply either the combined patch or the numbered series, never both.

## File manifest

### New files we wrote

| File | Purpose |
| --- | --- |
| `runtime/metal/abi/Dmtp.h` | Shared D-MTP host/Metal constants and dispatch parameters. |
| `runtime/metal/kernels/decode/dmtp.metal` | D-MTP kernels, int8 full-context KV, SWA split-K attention, MTP operations and selector packing. |
| `runtime/model/DmtpDraft.hpp` | D-MTP loader/runtime interface, persistent lane state, allocation and file accounting. |
| `runtime/model/DmtpDraft.cpp` | Checkpoint loading, D-MTP/MTP graph construction, prefill/decode KV commits and selector integration. |

### Minimal D-MTP hooks in existing upstream Splash files

D-MTP activation is gated by a nonempty `SPLASH_DMTP_DIR`. Shared declarations and helper APIs are compiled normally; D-MTP-specific allocations and runtime dispatch paths are selected by the gate. The following are modifications to upstream Splash code, attributed to `github.com/incoai/splash`.

| Files | D-MTP changes |
| --- | --- |
| `runtime/model/ModelFactory.cpp`, `runtime/model/ModelFactory.hpp` | Load shared D-MTP draft, retain target directory, bypass stock draft weights when enabled, expose draft operators/lane count and account for allocations/files. |
| `runtime/model/Qwen4Exp.cpp`, `runtime/model/Qwen4Exp.hpp` | Optional feature taps and hyperconnection stream capture. |
| `runtime/model/Qwen4ExpTarget.cpp`, `runtime/model/Qwen4ExpTarget.hpp` | Allocate and expose gated target feature/stream buffers and account for their memory. |
| `runtime/model/Qwen4Steps.cpp`, `runtime/model/Qwen4Steps.hpp` | Wire target tap and stream capture into target steps. |
| `runtime/model/QwenTarget.hpp` | Default virtual accessors for optional D-MTP features/streams. |
| `runtime/model/SafetensorsImage.cpp`, `runtime/model/SafetensorsImage.hpp` | Reusable stored-tensor builder interface for D-MTP checkpoint images. |
| `runtime/model/Runtime.cpp` | Select D-MTP, skip stock draft dispatches, commit prefill/decode state, reset/advance lanes, wire selector lookup/tree behavior and D-MTP verify budget. |
| `runtime/model/VerifyBudget.cpp`, `runtime/model/VerifyBudget.hpp` | Configurable prior, D-MTP slope 0.7 prior, and prior-aware fitting; stock prior remains the default. |
| `runtime/engine/RuntimeResources.mm` | Pass draft execution plans and lane count into loading for native serving memory planning. |

### Required shared prerequisites (separate first patch)

These changes extend existing upstream Splash code; they are not new D-MTP files. They include shared behavior and optional environment controls, rather than only D-MTP-gated hooks.

| Files | Purpose |
| --- | --- |
| `runtime/model/StepCosts.cpp`, `runtime/model/StepCosts.hpp` | Robust CostLine floor/cold-start guard, wide lookup horizon, bounds fixes and lane guard. |
| `runtime/model/LookupProposals.cpp`, `runtime/model/LookupProposals.hpp` | Multiple lookup matches, read-only suffix queries and bridge matches. |
| `runtime/metal/abi/Sampling.h` | Multi-branch lookup/tree dispatch ABI. |
| `runtime/metal/kernels/decode/sampling.metal` | GPU lookup branches and neural bridge selection. |
| `runtime/ops/DraftSelector.cpp`, `runtime/ops/DraftSelector.hpp` | Selector wiring for branch chains and bridge triggers. |
| `runtime/model/RuntimeArenas.cpp` | Storage for multiple branch chains. |
| `runtime/model/Runtime.cpp` | Shared lookup branch/bridge construction and lane limits. |

## Licence and notices

The patch files modify Apache-2.0 Splash source. As Apache-2.0 section 4 requires, each patch file starts with a notice that it changes Splash files, and the diff lists every changed file. The modifications, including the new files listed above, are licensed under Apache-2.0. Splash ships no NOTICE file, so there is no upstream NOTICE text to carry forward. None of the patched files are covered by Splash's `THIRD_PARTY_NOTICES` (the ggml-derived quantisation tables and kernels, and the MIT-licensed scoring dialect). Keep Splash's own `LICENSE` and `THIRD_PARTY_NOTICES` in any tree you patch. The header is plain text before the first `diff --git` line, so `git apply` and `patch -p1` ignore it.

## Apply

Start from a clean upstream checkout at the exact base, with this package's combined patch copied into the checkout:

```sh
cd ~/splash
git checkout 26e237fdc067d1f0622bba42a063835ef9656b2f
git apply --check dmtp-splash.patch
git apply dmtp-splash.patch
```

Alternatively, from that same base apply `patches/0001-lookup-costline-prerequisites.patch` followed by `patches/0002-dmtp-optc2.patch`.

Set `SPLASH_DMTP_DIR=~/models/dmtp` using the shell-expanded home directory, for example `export SPLASH_DMTP_DIR="$HOME/models/dmtp"`. `SPLASH_DMTP_TARGET_DIR` can override the target directory; otherwise the loaded model's target directory is used. Checkpoints are not included.

## Verification

Verified the combined patch with `git apply --check` and actual application to a fresh `git archive` of the full upstream base SHA. Independently checked and applied both numbered patches in order to a second fresh archive, then compared the resulting files with the combined-patch result. Checked patch whitespace and scanned all patch files and this document for personal identities, personal filesystem paths, network addresses, and private conversation content. Temporary extraction and verification directories were removed.

This verifies patch applicability and extraction consistency. No compilation, GPU execution, or performance benchmark was performed for this package; the extracted tree is not claimed to have been independently build-tested here. The source repository and its history were not modified.
