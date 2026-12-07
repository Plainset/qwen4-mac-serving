# Changelog

## 0.1.0: initial release

- 3+1 deployment for Qwen4-35B-A3B on Splash 1.7.7 (`26e237fd`): launch scripts, launchd services, health, smoke and rollback tools.
- Context-aware router with a subagent lane on a second Mac, session affinity and failover.
- Agent-tuned request profile.
- Engine configuration for multi-agent serving (`--decode-share 4`, resident experts, deterministic verification).
- Optional D-MTP drafter patch against Splash (opt-in).
- Benchmarks and raw data: four-agent concurrency runs, single-agent matrix, upstream comparison, agent-feel A/B, SWE-Bench Pro V2 12-task subset.
