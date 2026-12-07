#!/usr/bin/env python3
"""Send one tool call and one text stream through the replica router."""

import argparse
import http.client
import json
import os
import sys
from urllib.error import HTTPError, URLError
from urllib.request import ProxyHandler, Request, build_opener


TOOL = "echo_value"
VALUE = "replica-smoke"
TOOL_REQUEST = {
    "messages": [{"role": "user", "content": f"Call {TOOL} with the value {VALUE}."}],
    "tools": [{
        "type": "function",
        "function": {
            "name": TOOL,
            "description": "Echo a supplied text value.",
            "parameters": {
                "type": "object",
                "properties": {"value": {"type": "string"}},
                "required": ["value"],
                "additionalProperties": False,
            },
        },
    }],
    "tool_choice": {"type": "function", "function": {"name": TOOL}},
    "parallel_tool_calls": False,
    "stream": False,
}
STREAM_REQUEST = {
    "messages": [{"role": "user", "content": "Reply with the single word Ready."}],
    "stream": True,
}


def require(condition, message):
    if not condition:
        raise ValueError(message)


def check_envelope(data, object_type, model):
    require(isinstance(data, dict) and not data.get("error"), "invalid completion envelope")
    require(data.get("object") == object_type, f"expected object {object_type}")
    require(isinstance(data.get("id"), str) and data["id"], "missing completion id")
    require(type(data.get("created")) is int, "missing completion timestamp")
    require(data.get("model") == model, "unexpected response model")
    require(isinstance(data.get("choices"), list), "missing choices")


def only_choice(data):
    choices = data["choices"]
    require(len(choices) == 1 and isinstance(choices[0], dict), "expected one choice")
    require(choices[0].get("index") == 0, "expected choice index zero")
    return choices[0]


def validate_tool(raw, model):
    data = json.loads(raw)
    check_envelope(data, "chat.completion", model)
    choice = only_choice(data)
    require(choice.get("finish_reason") == "tool_calls", "expected tool_calls finish reason")
    message = choice.get("message")
    require(isinstance(message, dict) and message.get("role") == "assistant", "missing assistant message")
    calls = message.get("tool_calls")
    require(isinstance(calls, list) and len(calls) == 1, "expected one tool call")
    call = calls[0]
    require(isinstance(call, dict) and call.get("type") == "function", "expected function tool call")
    require(isinstance(call.get("id"), str) and call["id"], "missing tool call id")
    function = call.get("function")
    require(isinstance(function, dict) and function.get("name") == TOOL, "unexpected tool name")
    arguments = function.get("arguments")
    require(isinstance(arguments, str), "tool arguments must be a JSON string")
    require(json.loads(arguments) == {"value": VALUE}, "unexpected tool arguments")


def sse_data(lines):
    fields = []
    for raw in lines:
        line = raw.decode("utf-8").rstrip("\r\n")
        if not line:
            if fields:
                yield "\n".join(fields)
                fields.clear()
        elif line == "data" or line.startswith("data:"):
            fields.append(line.partition(":")[2].removeprefix(" "))
    require(not fields, "unterminated SSE event")


def validate_stream(lines, model):
    content = []
    stream_id = None
    finish_reason = None
    done = False
    for event in sse_data(lines):
        require(not done, "received an SSE event after [DONE]")
        if event == "[DONE]":
            require(finish_reason is not None and any(part.strip() for part in content),
                    "stream ended without content or finish reason")
            done = True
            continue
        data = json.loads(event)
        check_envelope(data, "chat.completion.chunk", model)
        if stream_id is None:
            stream_id = data["id"]
        require(data["id"] == stream_id, "completion id changed mid-stream")
        if not data["choices"] and isinstance(data.get("usage"), dict):
            continue
        choice = only_choice(data)
        delta = choice.get("delta")
        require(isinstance(delta, dict), "missing delta object")
        part = delta.get("content")
        if part is not None:
            require(isinstance(part, str), "delta content must be a string")
            content.append(part)
        reason = choice.get("finish_reason")
        if reason is not None:
            require(reason in ("stop", "length"), "unexpected streaming finish reason")
            finish_reason = reason
    require(done, "stream ended without [DONE]")


def run(args):
    headers = {"Content-Type": "application/json"}
    if key := os.getenv("SPLASH_API_KEY"):
        headers["Authorization"] = f"Bearer {key}"
    if args.target:
        headers["X-Target-Host"] = args.target
    url = args.router_url.rstrip("/") + "/v1/chat/completions"
    opener = build_opener(ProxyHandler({}))
    for name, fields, media, validate, workload in (
        ("tool call", TOOL_REQUEST, "application/json", validate_tool, "interactive"),
        ("streaming chat", STREAM_REQUEST, "text/event-stream", validate_stream, "background"),
    ):
        body = json.dumps({
            "model": args.model, "max_tokens": 256, "temperature": 0,
            "chat_template_kwargs": {"enable_thinking": False}, **fields,
        }).encode()
        request = Request(url, data=body, headers={**headers, "X-Workload-Class": workload})
        with opener.open(request, timeout=args.timeout) as response:
            require(response.status == 200 and response.headers.get_content_type() == media,
                    f"unexpected HTTP status or Content-Type for {name}")
            host = response.headers.get("X-Routed-Host")
            require(host in ("m4", "m6"), f"missing or invalid route for {name}")
            require(args.target is None or host == args.target, f"{name} routed to {host}, expected {args.target}")
            validate(response if fields.get("stream") else response.read(), args.model)
            print(f"{name} passed via {host}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--router-url", default=os.getenv("ROUTER_URL", "http://127.0.0.1:18197"))
    parser.add_argument("--model", default="local/matched")
    parser.add_argument("--target", choices=("m4", "m6"))
    parser.add_argument("--timeout", type=float, default=120)
    args = parser.parse_args()
    try:
        run(args)
    except HTTPError as exc:
        print(f"smoke test failed with HTTP {exc.code}", file=sys.stderr)
        return 1
    except (URLError, OSError, ValueError, http.client.HTTPException) as exc:
        print(f"smoke test failed: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
