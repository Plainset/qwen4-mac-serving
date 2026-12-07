# Troubleshooting

| Symptom | Cause and fix |
| --- | --- |
| `service.sh: key file ... missing` in the log | Run `serve/install-service.sh <role>`, or copy the shared key to `~/.config/qwen4-3plus1/splash_api_key` with mode 0600. |
| Router `/health` shows the replica unhealthy | The replica is still loading; allow about 1–2 minutes after start. Check `replica.log`. Requests fail over to the primary meanwhile. |
| Subagents always land on the primary | The `X-Workload-Class: background` header is missing. In OpenCode it must sit on the model entry, not the agent (see [OPENCODE](OPENCODE.md)). Check placement in `/metrics`. |
| Second subagent runs on the primary | Expected: the replica has one lane. |
| Requests above about 24K tokens never use the replica | Expected: the prompt-length gate. |
| `401` from the router | The client key differs from the server key. Every Mac and client must use the same key file. |
| Long non-streaming requests time out | Raise `ROUTER_TIMEOUT` (seconds), or stream. |
| Swap grows and decode slows on a 32 GB Mac | Lower `SPLASH_MAX_MEMORY`, close other GPU apps, and make sure only one Splash runs per Mac. |
| Different answers from run to run | `SPLASH_VERIFY_ROWS=auto` is non-deterministic. Use `all`, the default. |
| Agent turns stall in very long thinking | Use the `qwen4-agent-tuned` profile, which caps thinking per turn. |
| Need to take the router out of the path | `serve/rollback.py --m6-base-url http://<primary>:18195/v1 <opencode.json>` |
