# D-MTP drafter research

## 1. Drafter architecture: D-MTP on Qwen4-35B-A3B

The integration uses a two-stage speculative drafter. Native one-layer Qwen4 MTP predicts `T1` and `h_MTP`, retaining a full-context int8 MTP KV cache. A rank-256 `mtp_prefix_conditioner` adds a residual to slot 1. The five-layer D-MTP block uses hyper-connections (HC, four streams), `block_size=8`, and predicts `T2..T7`. Layers L0–L3 use sliding-2048 BF16 ring attention; L4 retains full-context int8 KV FlashDecoding. Outputs use the shared target `lm_head` and rank-256 bilinear `DraftSelector` codebooks, integrated with Splash lookup, tree construction and `VerifyBudget`.

These are configuration/implementation descriptions, not speed measurements. The diagnosis document supports the conditioner and five-layer architecture; the exact deployed cache, selector and HC details above are supplied integration specifications, not independently audited engine code in the records reviewed here. The earlier architecture blueprint describes alternative designs and must not be mistaken for this deployed checkpoint.

## 2. Training recipe and data source

The deployed model is the pretrained community checkpoint `Piggy12/Qwen4-35B-A3B-dmtp`, quantized to AF4G64 at load time in Splash. **We did not train D-MTP from scratch.** Our work evaluated and integrated the existing checkpoint and optimized inference kernels and draft selection.

The assessment records a strict tensor load and checkpoint/config verification. Its summary of the public model card describes continued pretraining on agent, vision-language and long-context data, with coding specialization suggested as future work. That is upstream-reported provenance: the records do not establish exact corpus identities, mixture weights, optimizer, learning rate, training duration or reproducible upstream training commands. No such recipe is claimed here. Architecture/configuration knowledge does not establish the training-data recipe.

Earlier EAGLE-3 exploration did involve local training on captured target features. [Measured] The diagnosis records a final validation accepted length of 1.252 after 733,457 training tokens, with a peak of 1.375 followed by regression while training loss fell. This is evidence of limited-data overfitting in that separate exploration, not the provenance of the deployed D-MTP weights.

## 3. Final measured results and engineering progression

**Evidence labels:** `[Measured]` denotes a result supported by the reviewed experiment records, including explicitly identified calculations from measurements. `[Projected]` denotes an untested proposal, never an observed gain. `[Measured—reported, unverified]` preserves a supplied experimental claim whose underlying measurement was unavailable; it must not be treated as independently verified or as a projection. Architecture dimensions, experiment names and hardware names are identifiers/configuration rather than benchmark results.

Primary record: the internal integration record (not published), especially its provenance, performance tables, kernel attribution and live-results sections. It traces offline measurements to the experiment return archives. The offline results have one run per cell; stock and earlier builds used a different configured maximum width from the final build. No confidence intervals or broad correctness claim follow from these tables. B3 rates are per lane; B1 is a single lane.

| Workload | [Measured] M6 B3, 2K optc2 / stock-auto, tok/s/lane | [Measured] M6 B3, 16K optc2 / stock-auto, tok/s/lane |
|---|---:|---:|
| agentic | 100.1 / 68.9 | 59.7 / 56.8 |
| toolcall | 79.9 / 58.9 | 60.6 / 63.0 |
| codegen | 72.3 / 81.3 | 67.3 / 78.8 |
| reasoning | 44.7 / 52.2 | 41.2 / 68.3 |

[Measured, rounded] The short-context comparison is 100 vs 69 for agentic (+45%, calculated) and 80 vs 59 for toolcall (+36%, calculated), with codegen 72 vs 81 and reasoning 45 vs 52. [Measured, rounded] The long-context vectors in the same class order are 60/61/67/41 vs 57/63/79/68. [Measured] M6 B1 short-context agentic reaches 149.9 tok/s, conventionally rounded to 150, with 7.22 committed tok/cycle.

The live HTTP harness is distinct from offline `decode-profile`. The integration record explicitly labels its live figures as supplied results without raw logs. Configuration: `--decode-share 4 --verify-rows auto`, concurrent `3+1` HTTP workload.

| Workload | [Measured—reported, unverified] M6 live optc2 tok/s | [Measured—reported, unverified] stock tok/s |
|---|---:|---:|
| agentic | 107–201 | 97–127 |
| toolcall | 97–140 | 72–93 |
| codegen | 113–126 | 113–141 |
| reasoning | 62–80 | 76–98 |

[Measured—reported, unverified] Slowest agent overall: 59–77 for optc2, where M6 long-context reasoning binds, versus 59.5–81 for stock, where M4 binds. Run counts are unavailable; ranges are not confidence intervals.

The requested M4 side-by-side table is absent from the reviewed records; the integration report explicitly says it could not verify it. Preserve it only as reported evidence, under `K=1 --expert-memory 16G`:

| Workload | [Measured—reported, unverified] M4 optc2 / stock tok/s |
|---|---:|
| agentic | 73.2 / 60.7 |
| toolcall | 71.0 / 51.1 |
| codegen | 47.1 / 78.8 |
| reasoning | 51.0 / 58.0 |

[Measured—reported, unverified] Swap growth was reported as 0.0 MiB. The live-verification section also reports this result, without the underlying memory log.

Engineering progression, as described in the integration record:

- `dmtp-gate`: native Metal draft execution, batched lanes and context commit.
- `opta`: integration with `DraftSelector::add()` and the existing tree/lookup machinery.
- `optb`: skip unused stock DFlash2 weights and size D-MTP KV to active capacity.
- `optc`: replace scalar SWA with BF16 `simdgroup_matrix` split-K attention.
- `optc2`: restore probability-sensitive `VerifyBudget` and pruning floor.

[Measured] Short-context B3 agentic throughput progresses 68.3 → 79.6 → 95.2 → 100.1 tok/s/lane across gate, opta, optc and optc2; no optb throughput cell is available in that summary. [Measured] Final `dmtp_attn_swa` costs 1.57 ms, and all 30 `dmtp_*` kernels sum to 4.15 ms. [Measured—reported, unverified baseline] The claimed scalar-to-matrix change is 17.02 → 1.57 ms, or 10.8× calculated; only the endpoint is verified in the integration record.

Stock DFlash2 remains the supported default. D-MTP is an opt-in for agentic/toolcall-heavy work: codegen and reasoning regress offline, and at long context toolcall also trails stock.

## 4. Failed or abandoned approaches

**L4 sliding-window truncation.** [Measured] The JSON records `dmtp-16k-l4full.json`, `dmtp-16k-l4w2048.json` and `dmtp-16k-l4w4096.json` show mean accepted speculative length 3.5000 full-context, 2.3065 with a 2048 window and 2.4032 with a 4096 window, on the same 62 anchors. Keep L4 full attention. The requested “~74% of long-context gain lost” is not independently derivable without specifying the short-context baseline defining that gain. [Measured, calculated] Relative to full-context acceptance itself, the losses are 34.1% and 31.3%; these are different denominators.

**EAGLE-3 draft path.** [Measured—reported, unverified] Splash gate timing was supplied as 4.81 ms B1 / 6.56 ms B6 for seven waves. Those exact timings were not found in the scanned comparison documents. It was superseded by pretrained D-MTP for agentic/toolcall acceptance; timing gates alone do not establish useful accepted yield. [Measured] The separate RadixArk chain-only comparison records aggregate accepted lengths of 2.515 for RadixArk versus 4.1945 for D-MTP on its prompt set. This is an offline chain comparison, not a complete tree-serving throughput comparison or a direct EAGLE result.

**Chain-only `dmtp_select_chain`.** [Measured—reported, unverified] The supplied B3 costs are 15.3 ms for sequential 16-pass top-k over approximately 248K vocabulary versus 0.25 ms for Splash `DraftSelector::add()`. Underlying kernel logs were not found; retain the selection integration rationale without claiming verified attribution.

**Flat `VerifyBudget` prior.** The integration manifest supports restoration to `slope=0.7`. [Measured—reported, unverified] The supplied diagnosis says `slope=0` suppressed 100% of neural branches for the first 64 cycles, with M4 reasoning at 35.7 tok/s and a +43% recovery after restoration. The arithmetic `0.85^7 ≈ 0.321 > 0.15` explains the stated threshold conflict but is a calculation, not proof of observed suppression; those policy traces and M4 timing logs were unavailable.

**Scalar SWA attention.** [Measured—reported, unverified] The scalar B3 range was supplied as 15.8–17.0 ms (17.02 ms precise baseline). [Measured] The matrix split-K endpoint is 1.57 ms. The integration summary explicitly warns that the scalar baseline was not verified there.

**Stock DFlash2 co-residency.** `optb` is documented as avoiding unused stock weight loading. [Measured—reported, unverified] Approximately 750 MiB of GPU RAM and unused context-commit dispatches were reportedly wasted before that change; neither the allocation delta nor dispatch trace was available for independent verification.

## 5. Open opportunities for a future phase

- **RTX 3070 Ti adaptation.** [Projected] Test LoRA or lightweight distillation of the existing D-MTP checkpoint, potentially with reasoning/codegen adapters, using Qwen4-35B-A3B self-generated traces and disjoint evaluation data. Capture target features and native MTP conditioning for offline training; retain corpus provenance and avoid evaluation leakage. [Measured, rounded] The current short-context reasoning gap is 45 vs 52 tok/s and codegen is 72 vs 81. [Projected] Fit `VerifyBudget` intercepts/temperature to D-MTP logits, and evaluate acceptance and net throughput separately. No training run, device fit, training duration or speedup is established for this GPU.
- **Long-context attention efficiency.** [Projected] Explore 16K–128K attention using fp16 KV or wider Q-head tiling, including memory and acceptance checks. [Measured—reported, unverified] The supplied long-context attribution is approximately +5 ms for `dmtp_mtp_attn_step`, +3 ms for `dmtp_attn_l4_full_split` at B3, and 1.9 TFLOP/s for the latter in an earlier kernel experiment. The integration record says it lacks long-context kernel attribution, so these are optimization leads rather than verified budgets. Its offline runs exercised a configured context ceiling of 32768; they do not validate 128K serving.
- **Per-lane adaptive draft-or-skip / dual drafter.** [Projected] In mixed three-lane batches, shorten or skip D-MTP on low-acceptance reasoning lanes, or select the stock drafter. Measure complete cycle costs and mixed-batch tails; better acceptance on one lane can still slow another.
- **Second shifted D-MTP pass.** [Projected] Test `gamma=13` through `DraftSelector::addShiftPrepare` / `addShiftMerge`, skipping native MTP on the second pass. The motivation is the supplied claim of roughly 85% conditional accuracy across `d2..d7`, which is not universal: [Measured] the full-context long-context JSON spans 73.68–88.46% at those depths. Extra accepted tokens must repay the second pass; no resulting throughput gain has been measured.

### Evidence

The figures above come from internal experiment records and JSON result files of the drafter workstream. They are not published here. No private conversations or benchmark reference solutions are reproduced.
