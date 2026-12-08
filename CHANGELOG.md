# Changelog

## 0.1.2: final pre-publication checks

- ARCHITECTURE: identical weights do not guarantee identical outputs across machines; repeatability applies per machine and build.

## 0.1.1: pre-publication review

- BENCHMARKS and README: added the measured earlier 256K engine results (`--verify-rows auto`), kept separate from the final configuration's 128K qualification.
- SWE-Bench subset: documented the two Opus harness-failure attempts and the retry and scoring policy.
- SECURITY: the router delegates authentication to the backend and must not be exposed directly to untrusted networks.
- D-MTP patches: Apache-2.0 change notice at the top of each patch file.
- README: real clone URL.

## 0.1.0: initial release

- 3+1 deployment for Qwen4-35B-A3B on Splash 1.7.7 (`26e237fd`): launch scripts, launchd services, health, smoke and rollback tools.
- Context-aware router with a subagent lane on a second Mac, session affinity and failover.
- Agent-tuned request profile.
- Engine configuration for multi-agent serving (`--decode-share 4`, resident experts, deterministic verification).
- Optional D-MTP drafter patch against Splash (opt-in).
- Benchmarks and raw data: four-agent concurrency runs, single-agent matrix, upstream comparison, agent-feel A/B, SWE-Bench Pro V2 12-task subset.
