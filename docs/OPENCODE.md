# OpenCode configuration

Tested with OpenCode 2.4.4. Add a provider that points at the router, with **two model entries**: the main model and a subagent model that carries the background header.

```json
{
  "model": "splash/qwen4-35b-a3b",
  "providers": {
    "splash": {
      "name": "Qwen4 (local router)",
      "package": "@opencode/ai/providers/openai-compatible",
      "settings": {
        "baseURL": "http://127.0.0.1:18197/v1",
        "apiKey": "{file:~/.config/qwen4-3plus1/splash_api_key}"
      },
      "models": {
        "qwen4-35b-a3b": {
          "name": "Qwen4-35B-A3B",
          "modelID": "local/matched",
          "capabilities": { "tools": true, "reasoning": { "supported": true } },
          "compatibility": { "reasoningField": "reasoning_content", "maxTokensField": "max_tokens", "streamUsage": true },
          "limit": { "context": 131072, "output": 16384 },
          "body": { "max_tokens": 16384 }
        },
        "qwen4-35b-a3b-subagent": {
          "name": "Qwen4-35B-A3B subagent",
          "modelID": "local/matched",
          "headers": { "X-Workload-Class": "background" },
          "capabilities": { "tools": true, "reasoning": { "supported": true } },
          "compatibility": { "reasoningField": "reasoning_content", "maxTokensField": "max_tokens", "streamUsage": true },
          "limit": { "context": 131072, "output": 16384 },
          "body": { "max_tokens": 16384 }
        }
      }
    }
  },
  "agents": {
    "qwen-short": {
      "description": "Handle a short, self-contained delegated task.",
      "mode": "subagent",
      "model": "splash/qwen4-35b-a3b-subagent"
    }
  }
}
```

**Gotcha (verified with a capture server).** OpenCode 2.4.4 silently ignores `agents.<name>.request.headers`, so the header must sit on the model entry. OpenCode also sends the parent's `X-Session-Id` on subagent calls, and the router handles this by giving background traffic its own affinity key.

**Check placement.** Run `curl -s -H "Authorization: Bearer $(cat ~/.config/qwen4-3plus1/splash_api_key)" http://127.0.0.1:18197/metrics` before and after a delegated turn. The replica's `completed_requests` should rise.

**Several users.** Each user runs their own OpenCode with this config. Sessions are isolated by OpenCode session ids. In a tested run, two concurrent users each delegated one subagent: answers were correct and distinct, and nothing failed. One subagent ran on the replica, and the concurrent second one failed over to the primary, as designed.
