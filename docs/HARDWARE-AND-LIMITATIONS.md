# Hardware and limitations

## Tested hardware (all measurements)

| Role | Machine | Memory | OS |
| --- | --- | --- | --- |
| Primary | Mac mini, Apple M6, 12-core CPU, 12-core GPU | 32 GB unified | macOS 27.0 |
| Replica + router | Mac mini, Apple M4, 10-core CPU, 10-core GPU | 32 GB unified | macOS 27.2.1 |
| Link | Thunderbolt bridge between the two Macs | | |
| SWE-Bench grading only | x86_64 Linux host running Docker (official SWE-Bench Pro images) | | |

Minimum: an Apple Silicon Mac with 32 GB for one full replica. A smaller Mac cannot hold the model with resident experts.

## Limitations

- **Four-agent target not met.** The slowest of four agents sustained a median of 63.6 tok/s with the request profile off and 51.0 tok/s with the agent-tuned profile, against a 90 tok/s goal. The replica Mac's single lane is usually the bound (about 52 tok/s on reasoning and tool-call work with the profile off).
- The replica serves prompts of at most 24,000 tokens, within a 40,945-token window. Long-context work always runs on the primary.
- The replica takes one active request. Concurrent subagents beyond the first fail over to the primary and share its lanes.
- The primary soft cap is 3. Beyond that, work overflows or queues, and per-agent speed drops.
- KV cache and affinity are per host. Moving a session to another host costs a fresh prefill.
- A stream that fails after it has started needs a client retry.
- 256K context is single-lane only. It is not qualified for multiple agents.
- The optional D-MTP drafter changes numerics: it does not pass the near-tie numerics gate (Gate 1c; see [dmtp/BUILD.md](dmtp/BUILD.md)). It is slower on reasoning and codegen. It is not the default and has no SWE-Bench check.
- The agent-tuned profile caps thinking at 8,192 tokens per turn for the main agent and 2,048 for subagents.
- All measurements come from one pair of machines, and the agent-feel A/B ran one trial per task.
