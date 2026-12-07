# Qwen4 request profiles

The deployment router defaults to `QWEN4_PROFILE=qwen4-default`, which forwards the original OpenAI chat body to its routing policy. `QWEN4_PROFILE=qwen4-agent-tuned` applies these settings before prompt counting and forwarding. The existing router accepts `background` as the workload class used by the documented `qwen-short` subagent. The request header takes precedence over `metadata.workload_class`.

| Tuned setting | Default | Override |
| --- | --- | --- |
| Drop earlier thinking history | `chat_template_kwargs.preserve_thinking=false` | `QWEN4_PRESERVE_THINKING=0` |
| Main-agent effort | `reasoning_effort="high"` | `QWEN4_EFFORT_SPLIT=0` |
| Background effort | `reasoning_effort="low"` | `QWEN4_SUBAGENT_LOW=0` disables it and `1` enables it independently. Defaults to the effort split switch |
| Main-agent thinking cap (runaway seatbelt) | `thinking_token_budget=8192` on high-effort main turns. Qwen4 treats ≤4,096 as low effort, so a 2,048 cut would truncate high-effort traces mid-thought | `QWEN4_THINKING_CAP_MAIN=off` or a nonnegative integer |
| Subagent thinking cap | `thinking_token_budget=2048` on low-effort `background` turns | `QWEN4_THINKING_CAP_SUBAGENT=off` or a nonnegative integer. `QWEN4_THINKING_CAP` sets both when the role-specific variable is absent |
| Thinking sampling | `temperature=1.0`, `top_p=0.95`, `top_k=20`, `presence_penalty=0.0` | `QWEN4_SAMPLING=0` |
| Optional non-thinking background turns | Off | `QWEN4_NON_THINKING_SUBAGENTS=1` applies `reasoning_effort="none"`. With sampling enabled, it applies `temperature=0.7`, `top_p=0.80`, `presence_penalty=1.5` |

The effort settings override client effort and `enable_thinking` fields for the workload they cover. The optional non-thinking setting takes precedence over background low effort. The non-thinking sampler leaves caller-supplied `top_k` alone. The prompt addendum is a separate harness input in [bias-to-action.txt](bias-to-action.txt).

## Switch without restarting

At the next authorized router launch, set `QWEN4_PROFILE=@/path/to/qwen4-profile`, where the file contains `qwen4-default` or `qwen4-agent-tuned`. The router reads the selector on each new chat request. Use an atomic rename in the same directory to activate or roll back the profile. Existing in-flight requests finish with the profile they received.

```sh
profile_file=/path/to/qwen4-profile
printf '%s\n' qwen4-default > "${profile_file}.next"
mv "${profile_file}.next" "$profile_file"
```

Use `qwen4-agent-tuned` in the same command to activate. A direct environment value also works when selecting the profile at launch.

## Splash and OpenCode compatibility

The Splash 1.7.7 Python frontend (and the D-MTP build) read top-level `thinking_token_budget` on Chat Completions in `server/frontend.py` and call `NativeBackend._thinking_budget` in `server/backend.py` to populate the engine frame. The accepted values are nonnegative integers and `-1` for an explicit uncapped request. The engine closes the thinking segment at the cap while leaving the remaining output budget available. Context clamping can reduce the effective cap. Both frontends validate the four sampling fields in `server/frontend.py` and `server/request_fields.py`. The local Qwen4 template accepts `high` and `low` directly and defaults to `high` with thinking enabled. A forced server-side effort overrides the request effort in Splash.

OpenCode v2.4.4's openai-compatible provider sends a per-model `body` overlay and per-model `headers`. Use the router profile for one switch across clients and for workload-dependent settings, and give the subagent its own model entry carrying `X-Workload-Class: background`. See [OPENCODE](../../docs/OPENCODE.md).

## Measuring the cap

`bench.agent_feel.evaluate` reports an `arm_summary` per arm: pass rate, retry loops, turns, the applied budget, `thinking_budget_turns`, `thinking_budget_triggered_turns` (reasoning tokens reached the budget), the trigger rate, and `tasks_with_budget_trigger_and_fail`. Arm `B-main2048` repeats B with a hard 2,048 main-agent cap, and `main_cap_2048_vs_8192` compares the two directly. The harness default output cap is 16,384 tokens (the OpenCode provider cap), so an 8,192 cap can trigger.
