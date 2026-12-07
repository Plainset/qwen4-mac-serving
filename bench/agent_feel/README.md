# Qwen4 agent behaviour benchmark

> **Reference harness; the task suite is not distributed.** The seven tasks behind the published A/B come from a private task suite with hidden tests and reference solutions, withheld so they cannot leak into training data or reach agents. `run.py` and `mock.py` are published for transparency and are not runnable on their own: `run.py` expects a task package with the interface it imports (`runner`, `verified_loop_runner`), and `mock.py` expects an OpenAI-compatible mock handler. To use the harness, provide your own task package with that interface. `evaluate.py` is standalone and works on any results file.

Each task runs in a fresh temporary workspace. The agent gets the brief, the file list, read/edit tools and the public tests. Each task includes a user verification checkpoint after the first edit, so that the preserve-thinking setting has a chance to change the rendered history. A task passes only when the workspace passes both the public and the hidden pytest suites. Candidate code runs in a local sandbox.

Evaluate a results file:

```sh
python3 -B -m bench.agent_feel.evaluate <results.json>   # a results file written by run.py
```

## Run after serving configuration is locked

Use the same backend and model throughout. Export `SPLASH_API_KEY` through the existing credential mechanism when needed. The harness uses the deployment rewrite function at the request boundary, so point it at Splash directly or at a router running `qwen4-default`. When a router reports `X-Routed-Host`, the harness verifies the requested backend served the turn.

```sh
python3 -B -m bench.agent_feel.run \
  --endpoint http://<primary-mac>:18195/v1 --target-host m6 --model local/matched \
  --arms A B C --output artifacts/agent-feel/qwen4-abc.json
python3 -B -m bench.agent_feel.evaluate artifacts/agent-feel/qwen4-abc.json
```

Each task runs A, B and C before the next task. A uses the endpoint defaults. B applies the tuned request fields. C applies B and adds the text in the [prompt file](../../serve/profiles/bias-to-action.txt). The harness gives each trial a fresh cache salt and keeps it constant across that trial's turns. Each arm has a 12-turn limit, a 16,384-token per-response output ceiling and a 180-second HTTP request timeout. The tuned thinking caps are 8,192 (main) and 2,048 (subagent). Budget roughly 7–28 minutes per arm for seven tasks assuming one to four minutes per task. This estimate depends on the qualified server's decode rate and the agent's turns and output length.

For a per-lever decision, add `--ablate` to the paired command and change the output path. It adds one trial per task for each of preserve-thinking, effort, cap, sampling and the prompt alone. To qualify delegated work, run a separate paired matrix with `--workload-class background`. The effort ablation then tests subagent low. Add `--non-thinking-subagents` only for a separate matrix testing that option. The same commands also support a default-profile router at `http://127.0.0.1:18197/v1` as the fixed endpoint. See the [deployment profile controls](../../serve/profiles/README.md).

## Metrics and decision

The results file is updated after each trial. Each row includes pass, elapsed wall time through grading, output and thinking tokens, thinking share, turns to first edit, tool calls, retries and failure counters. Usage totals are null when any turn omits the relevant count.

- A cap failure is a `length` finish with an open inline `<think>` block or only reasoning output. Splash closes thinking at the native budget without returning a dedicated hit flag. The harness also counts turns within two reported reasoning tokens of the requested cap or beyond it as an approximation. A context-clamped hit can fall below that threshold.
- A repetition turn has four non-overlapping occurrences of an eight-word sequence in the same reasoning or answer field. A retry loop repeats a failure on consecutive turns without a new edit on the retrying turn. Invalid tool argument JSON is counted separately when Splash returns the malformed argument in a tool call.
- KEEP requires zero pass-to-fail task regressions, at least the baseline pass rate, and zero increases in retries per task or retry kind. The candidate also needs at least a 15% reduction in total paired wall time or a 50% reduction in turns with cap or repetition failures. PARTIAL KEEP identifies individually qualifying levers when neither bundle qualifies. C is also compared directly with B to measure the prompt on top of the tuned fields. Harness errors block a KEEP decision, and incomplete pairs are rejected. Mock decisions are labeled `dry_run` and serve as protocol checks.
