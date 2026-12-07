"""Offline tests for the deployment request hook."""

from copy import deepcopy
from dataclasses import replace
from unittest.mock import Mock

import pytest

from serve_router import ReadinessHandler, m4_m6_router
from profiles.request_profile import AGENT_TUNED, DEFAULT, Profile, load_profile, rewrite_chat


def test_default_is_passthrough_and_other_levers_preserve_unrelated_options():
    payload = {"messages": [], "metadata": {"session_id": "s", "workload_class": "interactive"},
               "chat_template_kwargs": {"custom": 1, "enable_thinking": True}, "top_p": 0.42}
    before = deepcopy(payload)
    assert rewrite_chat(payload, {}, DEFAULT) is payload
    result = rewrite_chat(payload, {}, Profile(preserve_thinking=True))
    assert result["chat_template_kwargs"] == {
        "custom": 1, "enable_thinking": True, "preserve_thinking": False,
    }
    assert result["top_p"] == 0.42
    assert result["metadata"] == before["metadata"]
    assert payload == before


@pytest.mark.parametrize(("metadata", "headers", "effort"), [
    ({"workload_class": "background"}, {}, "low"),
    ({}, {"x-workload-class": " BACKGROUND "}, "low"),
    ({"workload_class": "background"}, {"X-Workload-Class": "review"}, "high"),
    ({"workload_class": "test"}, {}, "high"),
    ({}, {}, "high"),
])
def test_profile_effort_and_field_mapping(metadata, headers, effort):
    payload = {"metadata": metadata, "chat_template_kwargs": {"reasoning_effort": "xhigh"},
               "enable_thinking": False, "preserve_thinking": True}
    result = rewrite_chat(payload, headers, AGENT_TUNED)
    assert result == {"metadata": metadata, "chat_template_kwargs": {"preserve_thinking": False},
                      "reasoning_effort": effort,
                      "thinking_token_budget": 2048 if effort == "low" else 8192,
                      "temperature": 1.0, "top_p": 0.95, "top_k": 20, "presence_penalty": 0.0}


def test_non_thinking_sampling_and_independent_subagent_switch():
    headers = {"X-Workload-Class": "background"}
    profile = replace(DEFAULT, non_thinking_subagents=True, sampling=True)
    assert rewrite_chat({}, headers, profile) == {
        "reasoning_effort": "none", "temperature": 0.7, "top_p": 0.8, "presence_penalty": 1.5,
    }
    assert rewrite_chat({"enable_thinking": None, "chat_template_kwargs": {"enable_thinking": False}},
                        headers, Profile(sampling=True))["temperature"] == 0.7
    assert "reasoning_effort" not in rewrite_chat({}, headers, replace(AGENT_TUNED, subagent_low=False))
    assert rewrite_chat({}, headers, Profile(subagent_low=True)) == {"reasoning_effort": "low"}
    assert rewrite_chat({}, headers, Profile(subagent_thinking_cap=0)) == {"thinking_token_budget": 0}
    assert rewrite_chat({}, headers, Profile(thinking_cap=0)) == {}  # main cap never applies to subagents
    assert rewrite_chat({}, {}, Profile(thinking_cap=8192)) == {"thinking_token_budget": 8192}


def test_role_caps_from_environment():
    env = {"QWEN4_THINKING_CAP_MAIN": "2048", "QWEN4_THINKING_CAP_SUBAGENT": "off"}
    profile = load_profile("agent-tuned", env)
    assert (profile.thinking_cap, profile.subagent_thinking_cap) == (2048, None)
    assert load_profile("agent-tuned", {}).thinking_cap == 8192
    assert load_profile("agent-tuned", {}).subagent_thinking_cap == 2048


def test_independent_environment_controls_and_hot_rollback(tmp_path):
    selector = tmp_path / "profile"
    selector.write_text("qwen4-agent-tuned\n")
    env = {"QWEN4_EFFORT_SPLIT": "0", "QWEN4_SUBAGENT_LOW": "1", "QWEN4_THINKING_CAP": "off",
           "QWEN4_PRESERVE_THINKING": "0", "QWEN4_SAMPLING": "0"}
    assert load_profile(f"@{selector}", env) == Profile(subagent_low=True)
    selector.write_text("qwen4-default\n")
    assert load_profile(f"@{selector}", env) == DEFAULT
    with pytest.raises(ValueError):
        load_profile("agent-tuned", {"QWEN4_THINKING_CAP": "-1"})


def test_router_hook_runs_before_existing_proxy_and_skips_nonchat(monkeypatch):
    upstream = Mock()
    monkeypatch.setattr(m4_m6_router.RouterHandler, "proxy", upstream)
    monkeypatch.setenv("QWEN4_PROFILE", "agent-tuned")
    handler = object.__new__(ReadinessHandler)
    handler.headers = {}
    payload = {"metadata": {"workload_class": "background"}}
    handler.proxy(payload, 5)
    assert upstream.call_args.args[0]["reasoning_effort"] == "low"
    assert upstream.call_args.args[0]["metadata"] == payload["metadata"]
    assert upstream.call_args.args[1] == 5
    handler.proxy(None)
    upstream.assert_called_with(None, None)


def test_invalid_profile_returns_configuration_error_without_proxy(monkeypatch):
    upstream = Mock()
    monkeypatch.setattr(m4_m6_router.RouterHandler, "proxy", upstream)
    monkeypatch.setenv("QWEN4_PROFILE", "bad-profile")
    handler = object.__new__(ReadinessHandler)
    handler.send_problem = Mock()
    handler.proxy({})
    handler.send_problem.assert_called_once_with(500, "Invalid QWEN4 profile configuration")
    upstream.assert_not_called()
