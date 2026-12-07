# D-MTP build and run guide (Qwen4-35B-A3B on Apple Silicon)

Status as of 2026-12-07. Each claim is tagged:

- **[verified]**: checked against the Splash `Makefile` and `dev/native.mk`, or recorded in the D-MTP integration summary (internal integration record, not published).
- **[unverified]**: given in the staging spec but not confirmed in any file checked here. Treat these as a plan to test, not as facts.

## 1. Prerequisites

- **Hardware and OS:** Apple Silicon Mac on macOS 26.4 or newer. The Makefile sets `MACOS_MIN_VERSION := 26.4` and the engine refuses older systems at startup. The MPP kernels need macOS 26.2 or newer. **[verified]**
- **Toolchain:** Xcode with the Metal tools. The Makefile compiles kernels with `-std=metal4.0` and checks for `clang++`, `metal` and `metallib` through `xcrun -sdk macosx`. **[verified]**
- **Upstream Splash checkout:** `github.com/incoai/splash` at base commit `26e237fd`, patched with `docs/dmtp/dmtp-splash.patch` (or the equivalent two-patch series in `docs/dmtp/patches/`). **[verified: both apply cleanly to `26e237fd`]** The D-MTP commits named in the summary (`dmtp-gate` through `dmtp-optc2`, ending at `b734e8b0`, and the later `8ef70ff9`) live in the Splash repo and were not reachable from the integration checkout.

  ```bash
  git clone https://github.com/incoai/splash ~/splash
  git -C ~/splash checkout 26e237fd
  git -C ~/splash apply docs/dmtp/dmtp-splash.patch
  ```

- **Target checkpoint:** Qwen4-35B-A3B at `~/models/qwen4`. **[unverified]** The exact way `splash serve` is pointed at this directory was not checked. The verified `decode-profile` runs pass a resolved model directory as a positional argument.
- **D-MTP draft checkpoint:** `~/models/dmtp-piggy12`. **[verified]** as the directory name used in the verified runs.
- **Stock baseline (for Gate 1a):** a second, unpatched checkout at `26e237fd`, built the same way. Keep its binaries separate from the patched build.

## 2. Build

```bash
cd ~/splash
make build/splash.metallib build/host-step.metallib build/splash build/engine-tests/decode-profile -j8
```

**[verified]** All four targets exist:

| Target | Makefile source | Output |
|---|---|---|
| `build/splash` | `$(TARGET)` | server and CLI binary |
| `build/splash.metallib` | `$(LIB)` | production kernels |
| `build/host-step.metallib` | `$(HOST_STEP_LIB)` | awake host-step kernels |
| `build/engine-tests/decode-profile` | `dev/native.mk` (`TEST_DECODE_PROFILE`) | profiling binary |

Flags: the engine uses `-std=c++20 -O3 -Wall -Wextra -Werror -mmacosx-version-min=26.4`, and the kernels use `-std=metal4.0 -O3 -Wall -Wextra -Werror -mmacosx-version-min=26.4`. Because of `-Werror`, any warning in the patched code fails the build.

**Warning to check for:** if Metal refuses to build `host-step.metallib`, the Makefile prints `warning: Metal did not build ... awake host steps will run as plain ones` and still succeeds. The build passes but runs in a different mode. Check the build log for this line.

### Co-location requirement (critical)

`build/splash`, `build/splash.metallib` and `build/host-step.metallib` must sit in the **same directory**. The engine loads both metallibs from `executablePath().parent_path()` (`runtime/main.mm` and `MetalBackend.mm`). **[unverified]**: these two source files were not re-read for this guide. If you copy `splash` to a deploy directory, copy both metallibs with it.

`decode-profile` is built into `build/engine-tests/`, not `build/`. The verified runs staged `decode-profile`, `splash.metallib` and `host-step.metallib` in one folder. Do the same:

```bash
mkdir -p ~/splash/build/engine-tests
cp ~/splash/build/splash.metallib ~/splash/build/host-step.metallib ~/splash/build/engine-tests/
```

## 3. Running D-MTP

### Environment variables

| Variable | Status | Meaning |
|---|---|---|
| `SPLASH_DMTP_DIR=~/models/dmtp-piggy12` | **[verified]** | Enables D-MTP. Unset means stock DFlash2. |
| `SPLASH_DMTP_MAX_CTX` | value 32768 **[verified]**; range `[2048, 262144]` **[unverified]** | Context ceiling for the D-MTP KV cache. |
| `SPLASH_DMTP_TARGET_DIR` | **[unverified]** | Optional. Auto-resolved from `<MODEL_DIR>/target` according to the spec. |
| `SPLASH_DMTP_CHAIN_ONLY=1` | **[unverified]** | Optional. Bypasses the `DraftSelector` lookup/tree. |
| `SPLASH_ADAPTIVE_FLOOR=0` | **[verified]** | Set in every D-MTP run recorded. Its purpose is not documented in the summary. |

Choose `SPLASH_DMTP_MAX_CTX` by memory:

- 32 GB Macs, short context: `4096` **[unverified]**
- High-RAM Macs, long context: `131072` **[unverified]**. Not exercised in any recorded run.
- Recorded runs: `32768` **[verified]**

### Launch commands

The verified live run used the `serve-native` subcommand. The `serve` and `server.server` forms in the spec were not checked. The flags below come from the spec, with the verified ones noted.

**High-RAM Mac** (`<M6_HOST>`):

```bash
SPLASH_DMTP_DIR=~/models/dmtp-piggy12 \
SPLASH_DMTP_MAX_CTX=131072 \
SPLASH_ADAPTIVE_FLOOR=0 \
~/splash/build/splash serve-native ~/models/qwen4 \
  --expert-memory off --max-memory 26G --max-context 131072 \
  --verify-rows auto --decode-share 4
```

The verified 3+1 HTTP run on this class of machine used `--decode-share 4 --verify-rows auto` with `SPLASH_DMTP_MAX_CTX=32768`. The `--max-context 131072` combination with D-MTP is **[unverified]**.

**32 GB Mac** (`<M4_HOST>`):

```bash
SPLASH_DMTP_DIR=~/models/dmtp-piggy12 \
SPLASH_DMTP_MAX_CTX=4096 \
SPLASH_ADAPTIVE_FLOOR=0 \
~/splash/build/splash serve-native ~/models/qwen4 \
  --expert-memory 16G --max-memory 24G --ple-memory auto --verify-rows auto
```

The M4 flags are **[verified]** for one live `serve-native` run: it booted in about 3 s with 0.0 MiB swap growth, and returned greedy and sampled completions. The `SPLASH_DMTP_MAX_CTX=4096` value is **[unverified]**. `--max-memory 24G` on a 32 GiB machine (28 GiB recommended working set) worked in that one run. Longer-load swap behaviour was not reported.

### GPU memory footprint

| Setting | Lanes | Context | D-MTP GPU | Status |
|---|---|---|---|---|
| `SPLASH_DMTP_MAX_CTX=32768` | 4 | 32768 | 1561.6 MiB total | **[verified]** (from the load line) |
| `SPLASH_DMTP_MAX_CTX=4096` | — | 4096 | 1320.67 MiB for `DmtpDraft` allocations | **[unverified]** |
| 32K vs 128K table | 3 / 4 / 8 | 32K / 128K | not measured | **[unverified]** — no per-configuration table is available |

**[verified]** Peak process-group footprint, one 2048-token prompt, one lane: D-MTP on is 24,521,873,576 B and off is 23,248,607,088 B, a difference of about +1.19 GiB.

### Confirm D-MTP loaded

Check stderr for the load line. **[verified]** format:

```
D-MTP draft loaded from ... total GPU=1561.6 MiB (maxLanes=4, maxCtx=32768)
```

If the line is missing, D-MTP is off. Check that `SPLASH_DMTP_DIR` is set in the environment of that process. With `SPLASH_DMTP_DIR` unset, no D-MTP line appears. **[verified]**

### decode-profile invocation (verified shape)

Run from the folder that holds `decode-profile` and both metallibs:

```bash
SPLASH_DMTP_DIR=~/models/dmtp-piggy12 SPLASH_DMTP_MAX_CTX=32768 SPLASH_ADAPTIVE_FLOOR=0 \
./decode-profile ./splash.metallib ~/models/qwen4 \
  --activations bf16 --kv-format int8 --state-format fp32 --weights original \
  --ple-memory 226230272 --prompt-tokens 2045 \
  --widths 3 --warmup-widths 3 --cycles 32 --answer-tokens 512 \
  --warmups on --census off --attribute off --verify-rows auto \
  --prompt <ids>,<ids>,<ids>
```

The `--prompt` value is a comma-separated list of token-ID files. **[verified]** The verified prompt-ID file has digest `6329e3a4…`.

## 4. Correctness gates

Results on the Gate 1a and 1c runs are not recorded as passes in this guide. Read the outcomes below before claiming a pass.

### Gate 1a: no regression with D-MTP disabled

**Goal:** the patched binary with `SPLASH_DMTP_DIR` unset gives the same output as the unpatched stock binary.

**Use `--verify-rows all`.** `auto` is not a bit-identity test. The recorded stock runs produced different B1 digests across experiments with the same binary and the same prompt file. The summary does not establish the cause, so don't rely on `auto` for this gate. **[verified]** for the observed digest variation; the cause is **[unverified]**.

```bash
# Patched build, D-MTP disabled (variable must be unset)
env -u SPLASH_DMTP_DIR ./patched/decode-profile ./patched/splash.metallib ~/models/qwen4 \
  --verify-rows all <same args as §3> > patched-off.log 2>&1

# Stock build
./stock/decode-profile ./stock/splash.metallib ~/models/qwen4 \
  --verify-rows all <same args as §3> > stock.log 2>&1

# Compare the digest fields printed on stdout
diff <(grep -i digest stock.log) <(grep -i digest patched-off.log)
```

Pass condition: no diff. The exact line format of the digest output was not checked, so adjust the `grep` if it doesn't match.

**Status:** the M6 `auto` runs are not evidence. An M4 `--verify-rows all` run is reported as digest `84040210eaf67146` with 0.0 MiB swap growth **[unverified]**. It is not in any file checked here.

### Gate 1c: numerics equivalent up to near-ties

**Goal:** with D-MTP on, output tokens match plain decoding, except at positions where the top-2 logit margin is small enough to explain a flip.

```bash
# D-MTP on
SPLASH_DMTP_DIR=~/models/dmtp-piggy12 SPLASH_PROFILE_LOGIT_MARGIN=1 SPLASH_PROFILE_TOKENS_OUT=dmtp.txt \
  ./decode-profile ./splash.metallib ~/models/qwen4 --widths 1 --cycles 40 --prompt-tokens 2045 \
  --verify-rows auto --prompt <p2-ids>

# Plain decoding
SPLASH_PROFILE_LOGIT_MARGIN=1 SPLASH_PROFILE_TOKENS_OUT=plain.txt \
  ./decode-profile ./splash.metallib ~/models/qwen4 --widths 1 --cycles 40 --prompt-tokens 2045 \
  --verify-rows auto --prompt <p2-ids> --plain 1

diff dmtp.txt plain.txt
```

- `--widths 1` (one lane) and `--cycles 40` follow the recorded run description **[verified]**. The `--plain 1` flag is **[unverified]** in the source.
- Compare up to the first divergence. After one token flips, the continuations are conditioned on different prefixes, so positions after that point can't be compared one for one.
- Check the logged margins at the first divergence. Only a divergence whose margin is a near-tie counts as acceptable.

**Recorded outcome, one 2048-token prompt, one lane, 40 cycles [verified]:**

- The first three tokens match. Divergence is at emitted index 3 (0-based).
- Plain margin at that step: 0.336. D-MTP margin: 0.568.
- The two sequences separate after that point, and only 4 of 40 compared positions match, 3 of them before the divergence.
- The spec's "d = 0.18–0.34" range and the "73 tokens, bit-exact on M4" result are **[unverified]**. They are not in the recorded logs.

**Status: not a pass.** The one recorded run diverges at a margin of 0.336, and the near-tie threshold is not defined in the summary. Gate 1c needs more prompts across the workload classes and a stated threshold before it can be marked as passed.

### Sampled-mode sanity check (`temperature > 0`)

This checks that sampled output is coherent. It does not test the rejection-sampling distribution. **[unverified]** endpoint, model name and port. The M4 run recorded clean sampled completions at `temperature 0.7`, `top_p 0.95` **[unverified]** as well.

```bash
curl -s http://<HOST>:<PORT>/v1/chat/completions \
  -H 'Content-Type: application/json' \
  -d '{"model":"<MODEL_ID>","messages":[{"role":"user","content":"Explain what a hash table is in two sentences."}],"temperature":0.7,"top_p":0.95,"max_tokens":200}'
```

Pass condition: the reply is fluent and on-topic, with no repeated tokens or garbage text.

## 5. Performance expectations

Reported in the summary as one run per cell, so differences under about 5 tok/s per lane are noise. **[verified]** for the offline `decode-profile` numbers at 2K context, B3, per lane:

| Class | Stock | D-MTP (optc2) |
|---|---:|---:|
| agentic | 68.9 | 100.1 |
| toolcall | 58.9 | 79.9 |
| reasoning | 52.2 | 44.7 |
| codegen | 81.3 | 72.3 |

D-MTP is faster for agentic and toolcall work and slower for reasoning and codegen. The summary's release verdict is to keep stock DFlash2 as the default and enable D-MTP as an opt-in profile for agentic-heavy sessions. The live HTTP A/B results are **[unverified]** against raw logs.

## 6. Known gaps

- Splash commits `b734e8b0` and `8ef70ff9` could not be reached from the integration checkout.
- The `SPLASH_DMTP_MAX_CTX` range, `SPLASH_DMTP_TARGET_DIR` and `SPLASH_DMTP_CHAIN_ONLY` values are not confirmed against source.
- The 32K vs 128K memory table is not measured.
- Gate 1a and Gate 1c have no passing run recorded.
- The `serve`/`server.server` launch paths and the exact `--plain` flag were not confirmed.
