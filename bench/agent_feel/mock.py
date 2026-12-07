"""Replay benchmark references through an OpenAI-compatible mock HTTP handler.

Reference only: requires the mock handler package (not distributed); see README.md.
"""

from http.client import HTTPConnection
from io import BytesIO
import json
import socket
from threading import Thread
from types import SimpleNamespace
from urllib.parse import urlsplit

from bench.agentic_qual.mock_openai import Handler, Scenario


def call(name, arguments):
    return {"function": {"name": name, "arguments": arguments}}


class TrialScenario(Scenario):
    def __init__(self, task, profile, prompt, options, addendum, checkpoint):
        self.profile = profile
        self.prompt = prompt
        self.options = options
        self.addendum = addendum
        self.checkpoint = checkpoint
        steps = []
        if options.max_turns >= 5 and task.prompt_id == "cat1_01" and not profile.preserve_thinking:
            thought = "repeat the same thought without advancing to an edit " * 6
            steps += [{"finish_reason": "length",
                       "message": {"content": "<think>" + thought}}] * 2
        steps += [
            {"message": {"reasoning_content": "Inspect the existing code and tests.",
                         "tool_calls": [
                             call("read_file", {"path": task.target_files[0]}),
                             call("run_tests", {}),
                             call("read_file", "{"),
                         ]}},
            {"message": {"reasoning_content": "Apply the planned change.",
                         "tool_calls": [
                             call("write_file", {"path": path, "content": (
                                 task.root / "reference" / path
                             ).read_text()}) for path in task.target_files
                         ]}},
            {"message": {"tool_calls": [call("run_tests", {}), call("submit", {})]}},
        ]
        super().__init__({"fallback": steps, "model": options.model})

    def dispatch(self, path, body):
        profile = self.profile
        options = self.options
        kwargs = body.get("chat_template_kwargs", {})
        assert (kwargs.get("preserve_thinking") is False) == profile.preserve_thinking
        assert body.get("thinking_token_budget") == profile.thinking_cap
        system = body["messages"][0]["content"]
        assert (self.addendum in system) == self.prompt
        background = options.workload_class == "background"
        non_thinking = background and profile.non_thinking_subagents
        effort = ("none" if non_thinking else
                  "low" if background and profile.subagent_low else
                  "high" if not background and profile.main_effort else None)
        assert body.get("reasoning_effort") == effort
        expected = ((0.7, 0.80, None, 1.5) if non_thinking else (1.0, 0.95, 20, 0.0))
        samples = tuple(body.get(k) for k in ("temperature", "top_p", "top_k", "presence_penalty"))
        assert samples == (expected if profile.sampling else (None,) * 4)
        assert body["max_tokens"] == options.max_output

        # The third scripted action is only reached after a real workspace edit
        # and a new user turn. Exercise that protocol in every dry-run trial.
        serial, step, message, usage, finish = super().dispatch(path, body)
        if any(c["function"]["name"] == "submit" for c in message.get("tool_calls", [])):
            assert body["messages"][-1] == {"role": "user", "content": self.checkpoint}
        return serial, step, message, usage, finish


class MockOpener:
    """Use an unnamed Unix socket pair. No TCP listener or endpoint is opened."""

    def __init__(self, scenario):
        self.server = SimpleNamespace(scenario=scenario)

    def open(self, request, timeout):
        client, peer = socket.socketpair()
        peer.settimeout(5)
        client.settimeout(5)
        failures = []

        def serve():
            with peer:
                try:
                    Handler(peer, ("mock", 0), self.server)
                except Exception as exc:
                    failures.append(exc)

        thread = Thread(target=serve)
        connection = HTTPConnection("agent-feel.invalid")
        connection.sock = client
        thread.start()
        try:
            headers = dict(request.header_items()) | {"Connection": "close"}
            connection.request(request.get_method(), urlsplit(request.full_url).path,
                               body=request.data, headers=headers)
            with connection.getresponse() as response:
                assert response.status == 200
                result = BytesIO(response.read())
                result.headers = response.headers
        finally:
            connection.close()
            thread.join()
            if failures:
                raise failures[0]
        return result


def trial_opener(task, profile, prompt, options, addendum, checkpoint):
    return MockOpener(TrialScenario(task, profile, prompt, options, addendum, checkpoint))
