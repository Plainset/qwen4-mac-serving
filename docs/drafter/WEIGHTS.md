# Drafter Weights: Redistribution Decision

Status: decision record. Scope: the DMTP drafter checkpoint `Piggy12/Qwen4-35B-A3B-dmtp` and its relationship to the Qwen4-35B-A3B base model.

This is an engineering and provenance record, not legal advice. Where a licence is stated as unverified below, it has not been checked against the upstream source.

## 1. Answer

**No. The drafter weights should not be redistributed in this public repository.** The repository should link to the upstream Hugging Face repository and provide download instructions with checksums. This is recommendation `LINK`, detailed in section 4.

## 2. Licensing and Provenance Analysis

### 2a. Upstream base model: Qwen4-35B-A3B

| Item | Status |
|---|---|
| LICENSE / NOTICE / COPYING file in the local base-model tree | **Absent.** None found. |
| Licence field in the local base-model metadata (`model.json`) | **Absent.** The metadata records file digests, sources and format only. |
| Licence field in the local base-model `config.json` | **Absent.** |
| Upstream licence text (Qwen4-35B-A3B model card / repository) | **Unverified.** Must be read from the official upstream repository before any statement about the base model's terms is made. No licence text is reproduced here. |

What this means: nothing on disk establishes the base model's terms. Whatever those terms are, a derivative drafter inherits obligations from them that a tag on a downstream repository cannot override. The upstream licence must be checked before any redistribution decision is revisited.

Note also that the local base-model tree holds a separate draft subtree (a Dflash2 baseline, 790,326,352 bytes, digest `50dd263e…`). That is **not** the DMTP checkpoint below, and the two must not be conflated.

### 2b. Community drafter checkpoint: `Piggy12/Qwen4-35B-A3B-dmtp`

**Local directory:** `~/models/dmtp-piggy12` (inspected read-only).

| File | Bytes | SHA256 | Verification |
|---|---:|---|---|
| `model.safetensors` | 717,727,840 (≈684.5 MiB) | `63b3df9128975077d50b8242fa595bb0608e8fea17b44f04013b424acfbe4c6a` | Computed locally; matches shipped `SHA256SUMS` |
| `config.json` | 5,154 | `2c94bf59925f95942182737c0875e79b4a50ddf47cdbf02ad842a7db7e57eaaa` | Computed locally; matches shipped `SHA256SUMS` |
| `README.md` | 5,866 | `96310b30a98b733beb7aa51dc55a5fb75021e72274474657fe8c612d659e1a59` | Computed locally; matches shipped `SHA256SUMS` |
| `SHA256SUMS` | 238 | (not hashed) | Shipped by the uploader; its three entries all match the computed values above |

Licence signals present in the checkpoint directory:

- **No `LICENSE`, `NOTICE` or `COPYING` file.** None present.
- **`README.md` YAML front matter:** `license: apache-2.0`. This is an explicit SPDX-style tag, as is the `## License` section ("draft weights are released under Apache-2.0"). This is the uploader's **declaration**, not a licence text shipped with the files.
- **`config.json`:** contains no licence field.

What is verified versus what is not:

- Verified: the uploader's README declares Apache-2.0 for the draft weights.
- Not verified: that the uploader had the right to apply that licence to a derivative of Qwen4 weights. A downstream tag cannot widen rights the upstream terms do not grant.
- Not verified: the README's `base_model: Qwen/Qwen4-35B-A3B` link and the upstream terms that attach to it.

**Training data provenance gap.** The README says the checkpoint was trained on "continual pre-training (CPT) data, primarily covering agent, vision-language, and long-context tasks", and may be fine-tuned on "OPC and other coding datasets". No corpus is named, and no corpus licence or dataset card is provided. We downloaded this checkpoint from Hugging Face; we did not train it and cannot independently attest to the licensing of its training data. This gap alone is enough to justify not vendoring the weights.

Also relevant: the README points to a separate SGLang fork and PR for the runtime. That code has its own licence and is not covered by the weights decision.

### 2c. Repository practicality

- The safetensors file is ≈684.5 MiB of binary BF16 data.
- Vendoring it would bloat clone size for every contributor, and git stores each revision of a binary in full.
- Binary weights do not diff, review or merge meaningfully. Their integrity is better expressed as a checksum than as committed bytes.
- The repository's own original code, patches and documentation are small and can be licensed and reviewed on their own terms. Keeping third-party weights out keeps that separation clean.

## 3. Reasons the Weights Should Not Be Vendored

1. **Unverified training-data provenance.** The checkpoint's corpus is unnamed and unlicensed as far as we can tell from the card.
2. **Missing local licence metadata.** There is no licence file on disk, only an uploader's tag.
3. **Upstream derivative-work obligations.** A drafter trained or fine-tuned from Qwen4 weights may carry attribution and other obligations of the upstream licence. Those obligations are verified only against the upstream text, which is not present here.
4. **Clean separation.** Original code and patches stay under this repository's own licence. Third-party weights stay upstream, with their own terms.
5. **Git hygiene.** A ≈684.5 MiB binary in a lightweight repository is a poor fit for version control.

## 4. Recommendation: `LINK`

Do **not** include or redistribute the weights in the public repository. Instead:

- Link to the upstream repository: `https://huggingface.co/Piggy12/Qwen4-35B-A3B-dmtp`
- Record the checksums from section 2b, so a downloaded copy can be checked.
- Provide the download command below.

Sanitized download instructions:

```bash
# Requires the Hugging Face CLI (`pip install -U huggingface_hub`) and, if the
# upstream terms require it, an accepted access agreement on the Hugging Face site.
hf download Piggy12/Qwen4-35B-A3B-dmtp --local-dir ~/models/dmtp-piggy12

# Verify against the recorded checksums (run from the download directory).
cd ~/models/dmtp-piggy12
shasum -a 256 model.safetensors config.json README.md
# Expected:
#   63b3df9128975077d50b8242fa595bb0608e8fea17b44f04013b424acfbe4c6a  model.safetensors
#   2c94bf59925f95942182737c0875e79b4a50ddf47cdbf02ad842a7db7e57eaaa  config.json
#   96310b30a98b733beb7aa51dc55a5fb75021e72274474657fe8c612d659e1a59  README.md
```

The base model (Qwen4-35B-A3B) is downloaded separately from its official upstream source, under its own licence. It is not part of this repository.

### When to withhold instead

Switch from `LINK` to **withhold** (do not link, and remove any existing reference) if any of the following occurs:

- The upstream Hugging Face repository is removed, gated in a way this project cannot satisfy, or its checkpoint is changed without a new checksum.
- The upstream Qwen4 terms, or the checkpoint's own terms, declare the weights non-redistributable or restrict them to non-commercial use, and this project's use does not fit those terms.
- The uploader's Apache-2.0 declaration is contradicted by upstream terms, or the uploader withdraws or changes it.
- The training-data provenance is clarified in a way that identifies a corpus with incompatible terms.

Re-check the upstream licence and the checksums before each release that refers to this checkpoint.

## 5. Open Items

- [ ] Read the official Qwen4-35B-A3B licence and record its exact terms and version here.
- [ ] Confirm the Apache-2.0 declaration with the upstream repository or the uploader, if the project needs to rely on it.
- [ ] Re-verify the three checksums against a fresh download before any release.

## 6. Sanitization Check

This document was checked for the following before being saved:

- No account names, personal directory names or real hostnames/IP addresses. Local paths use the `~/models/dmtp-piggy12` form only.
- No private agent or orchestration text.
- Third-party identifiers appear only where needed for the public link: the Hugging Face repository `Piggy12/Qwen4-35B-A3B-dmtp`, and the upstream base model `Qwen/Qwen4-35B-A3B`.
- No binary weights, credentials or GPU-specific details are included.
