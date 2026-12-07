# Architecture

```
 agent clients (OpenCode, any OpenAI-compatible client)
            │  http://<router>:18197/v1   (Bearer key, checked by Splash; the router only forwards it)
            ▼
 ┌──────────────────────────────┐
 │ router  (serve/serve_router) │  applies the request profile, then routes
 └──────┬──────────────┬────────┘
        │ interactive  │ background (subagent), prompt ≤ 24,000 tokens, ≤ 1 active
        ▼              ▼
  primary Mac        replica Mac
  Splash :18195      Splash :18196
  128K context       40,945-token window
  3 agent lanes      1 subagent lane
  (tested: M6, 32GB) (tested: M4, 32GB)
```

Both Macs serve the **same full model** (Qwen4-35B-A3B oQ4e, identical settings), so a request gives the same quality wherever it lands. Routing changes speed, not quality.

## Router policy ([serve/router/m4_m6_router.py](../serve/router/m4_m6_router.py))

1. **Request profile.** The profile in [serve/profiles](../serve/profiles/README.md) is applied first, in `serve_router.py`.
2. **Prompt-length gate.** The router asks the replica's Splash token counter (`/v1/chat/completions/count_tokens`) for the rendered prompt length, including system prompt and tools. Prompts above `REPLICA_PROMPT_LIMIT` (default 24,000), and prompts whose count fails, go only to the primary. So do all long-context requests.
3. **Workload class.** `X-Workload-Class: interactive` (the default) prefers the primary. `background`, `review` and `test` prefer the replica.
4. **Capacity.** The replica admits at most one active chat. If it is busy, the request fails over to the primary. The primary soft cap (`PRIMARY_SOFT_CAP`, default 3) makes surplus eligible work overflow to the replica.
5. **Session affinity.** `X-Session-Id` (or the first-user-turn prefix) pins a conversation to the host that holds its KV cache. **Background traffic gets a separate affinity key.** OpenCode subagents reuse their parent's session id, and without that separation they would stick to the parent's primary home.
6. **Overrides and visibility.** `X-Target-Host: m6|m4` forces a host, within eligibility. Each response carries `X-Routed-Host`. `/metrics` reports per-host active, completed, failed, overflow and failover counts, TTFT, decode rates and cache reuse. `/health` probes both backends.

## Single machine

Set `PRIMARY_URL` and `REPLICA_URL` to the same Splash server. Routing degenerates to one backend, but the profile, metrics and health endpoints still apply.

## Why 3+1 and not tensor/pipeline splitting

Splitting one model across two Macs was investigated and rejected; see [FINDINGS](FINDINGS.md). Two full replicas with request-level routing avoid every per-token network hop. The cost is that the smaller Mac sets the speed of whatever lands on it.
