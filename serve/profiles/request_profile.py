"""Optional request shaping for the Qwen4 OpenAI chat endpoint."""

from dataclasses import dataclass
from pathlib import Path

THINKING_SAMPLING = dict(temperature=1.0, top_p=0.95, top_k=20, presence_penalty=0.0)
NON_THINKING_SAMPLING = dict(temperature=0.7, top_p=0.80, presence_penalty=1.5)


@dataclass(frozen=True)
class Profile:
    preserve_thinking: bool = False
    main_effort: bool = False
    subagent_low: bool = False
    thinking_cap: int | None = None  # main-agent (high effort) per-turn cap: runaway seatbelt
    subagent_thinking_cap: int | None = None  # background/subagent (low effort) per-turn cap
    sampling: bool = False
    non_thinking_subagents: bool = False

    def __post_init__(self):
        for cap in (self.thinking_cap, self.subagent_thinking_cap):
            if cap is not None and (type(cap) is not int or cap < 0):
                raise ValueError("thinking caps must be non-negative integers or None")


DEFAULT = Profile()
AGENT_TUNED = Profile(
    preserve_thinking=True, main_effort=True, subagent_low=True,
    # Qwen4 treats <=4,096 thinking tokens as "low"; a hard 2,048 cut on a high-effort
    # main turn risks mid-thought truncation, so main gets an 8,192 seatbelt only.
    thinking_cap=8192, subagent_thinking_cap=2048, sampling=True,
)


def load_profile(selector, env):
    """An @file selector is read for every request and can be atomically replaced."""
    if selector.startswith("@"):
        selector = Path(selector[1:]).read_text(encoding="utf-8").strip()
    if selector in {"default", "qwen4-default"}:
        return DEFAULT
    if selector not in {"agent-tuned", "qwen4-agent-tuned"}:
        raise ValueError("expected default or agent-tuned")

    def enabled(key, default="1"):
        value = env.get(f"QWEN4_{key}", default)
        if value not in {"0", "1"}:
            raise ValueError(f"QWEN4_{key} must be 0 or 1")
        return value == "1"

    def cap_value(key, default):
        value = env.get(key, env.get("QWEN4_THINKING_CAP", str(default)))
        return None if value == "off" else int(value)

    effort = enabled("EFFORT_SPLIT")
    return Profile(
        preserve_thinking=enabled("PRESERVE_THINKING"),
        main_effort=effort,
        subagent_low=enabled("SUBAGENT_LOW", "1" if effort else "0"),
        thinking_cap=cap_value("QWEN4_THINKING_CAP_MAIN", AGENT_TUNED.thinking_cap),
        subagent_thinking_cap=cap_value("QWEN4_THINKING_CAP_SUBAGENT", AGENT_TUNED.subagent_thinking_cap),
        sampling=enabled("SAMPLING"),
        non_thinking_subagents=enabled("NON_THINKING_SUBAGENTS", "0"),
    )


def rewrite_chat(payload, headers, profile):
    """Leave routing metadata and the caller's request object intact."""
    if profile == DEFAULT:
        return payload
    raw_kwargs = payload.get("chat_template_kwargs")
    if raw_kwargs is not None and not isinstance(raw_kwargs, dict):
        return payload  # Let Splash validate malformed options.

    body = dict(payload)
    kwargs = dict(raw_kwargs or {})
    metadata = payload.get("metadata")
    workload = metadata.get("workload_class") if isinstance(metadata, dict) else None
    for name, value in headers.items():
        if name.lower() == "x-workload-class":
            workload = value
            break
    subagent = isinstance(workload, str) and workload.strip().lower() == "background"
    if profile.preserve_thinking:
        kwargs["preserve_thinking"] = False
        body.pop("preserve_thinking", None)

    effort = None
    if subagent and profile.non_thinking_subagents:
        effort = "none"
    elif subagent and profile.subagent_low:
        effort = "low"
    elif not subagent and profile.main_effort:
        effort = "high"
    if effort is not None:
        body["reasoning_effort"] = effort
        body.pop("enable_thinking", None)
        kwargs.pop("enable_thinking", None)
        kwargs.pop("reasoning_effort", None)

    cap = profile.subagent_thinking_cap if subagent else profile.thinking_cap
    if cap is not None:
        body["thinking_token_budget"] = cap
    if profile.sampling:
        enabled = body.get("enable_thinking")
        if enabled is None:
            enabled = kwargs.get("enable_thinking")
        effective_effort = kwargs.get("reasoning_effort", body.get("reasoning_effort"))
        non_thinking = enabled is False or (
            enabled is None and effective_effort in ("none", "off")
        )
        if subagent and non_thinking:
            body.update(NON_THINKING_SAMPLING)
        elif not non_thinking:
            body.update(THINKING_SAMPLING)

    if kwargs or isinstance(raw_kwargs, dict):
        body["chat_template_kwargs"] = kwargs
    return body
