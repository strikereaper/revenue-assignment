"""OpenRouter chat client (OpenAI-compatible). One model, pinned to one provider endpoint.

Settings come from the environment (or .env at the repo root):
    OPENROUTER_API_KEY
    BUILDER_MODEL / BUILDER_PROVIDER, CHECKER_MODEL / CHECKER_PROVIDER
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from openai import OpenAI

BASE_URL = "https://openrouter.ai/api/v1"
ENV_FILE = Path(__file__).resolve().parents[1] / ".env"

DEFAULTS = {
    "builder": ("deepseek/deepseek-v4.1-flash-1017", "tenstorrent/fp8"),
    "checker": ("anthropic/claude-haiku-5.5", "claude-on-aws"),  # a different family from the builder
}


def _load_env() -> None:
    if ENV_FILE.exists():
        for line in ENV_FILE.read_text().splitlines():
            key, sep, value = line.partition("=")
            if sep and not line.lstrip().startswith("#"):
                os.environ.setdefault(key.strip(), value.strip())


@dataclass(frozen=True)
class ModelSpec:
    model: str
    provider: str | None  # an OpenRouter endpoint tag, e.g. "tenstorrent/fp8"; no fallback to others

    @classmethod
    def for_agent(cls, agent: str) -> "ModelSpec":
        _load_env()
        model, provider = DEFAULTS[agent]
        model = os.environ.get(f"{agent.upper()}_MODEL", model)
        provider = os.environ.get(f"{agent.upper()}_PROVIDER", provider)
        if not model:
            raise RuntimeError(f"no model configured for {agent}; set {agent.upper()}_MODEL")
        return cls(model, provider or None)


class LLM:
    def __init__(self, spec: ModelSpec, max_tokens: int = 4000, timeout_s: float = 120):
        _load_env()
        key = os.environ.get("OPENROUTER_API_KEY")
        if not key:
            raise RuntimeError("OPENROUTER_API_KEY is not set (environment or .env)")
        self.spec = spec
        self.max_tokens = max_tokens
        self.client = OpenAI(base_url=BASE_URL, api_key=key, timeout=timeout_s, max_retries=2)

    def chat(self, messages: list[dict], tools: list[dict]) -> tuple[dict, dict]:
        """One completion. Returns (assistant message as a dict, usage)."""
        extra = {"provider": {"order": [self.spec.provider], "allow_fallbacks": False}} if self.spec.provider else {}
        r = self.client.chat.completions.create(
            model=self.spec.model, messages=messages, tools=tools, tool_choice="auto",
            temperature=0, max_tokens=self.max_tokens, extra_body=extra,
        )
        m = r.choices[0].message
        message: dict[str, Any] = {"role": "assistant", "content": m.content or ""}
        if m.tool_calls:
            message["tool_calls"] = [
                {"id": c.id, "type": "function", "function": {"name": c.function.name, "arguments": c.function.arguments}}
                for c in m.tool_calls
            ]
        usage = {"prompt_tokens": r.usage.prompt_tokens if r.usage else 0,
                 "completion_tokens": r.usage.completion_tokens if r.usage else 0,
                 "provider": getattr(r, "provider", None), "finish_reason": r.choices[0].finish_reason}
        return message, usage


def require_distinct(builder: ModelSpec, checker: ModelSpec) -> None:
    """Two runs of one model tend to make the same mistake in the same place."""
    if builder.model == checker.model:
        raise RuntimeError(f"builder and checker must use different models (both are {builder.model})")
