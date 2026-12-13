"""One bounded tool loop, used by both agents.

Stops on: a successful terminal tool call (submit), the step budget, the token budget,
no progress (the same call repeated, or errors in a row), or the model not calling tools.
Every stop other than submit is a refusal upstream. Nothing loops forever.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Callable

from .llm import LLM
from .trace import Trace


class ToolError(Exception):
    """A tool rejected its input. The message goes back to the model so it can fix the call."""


@dataclass
class Tool:
    name: str
    description: str
    parameters: dict  # JSON schema
    fn: Callable[[dict], dict]
    terminal: bool = False  # a successful call ends the loop

    def schema(self) -> dict:
        return {"type": "function", "function": {"name": self.name, "description": self.description,
                                                 "parameters": self.parameters}}


@dataclass
class Budget:
    max_steps: int = 15
    warn_at: int = 10
    max_repeats: int = 3  # the same tool call this many times = no progress
    max_errors_in_row: int = 5
    max_tokens: int = 150_000  # a runaway guard; a normal run uses 30-70k
    keep_recent: int = 4  # tool results older than this many steps shrink to one line


@dataclass
class LoopResult:
    status: str  # submitted | budget | no_progress | llm_error
    reason: str = ""
    submission: dict | None = None
    steps: int = 0
    tokens: int = 0
    calls: list[dict] = field(default_factory=list)


def run_loop(llm: LLM, agent: str, system: str, user: str, tools: list[Tool],
             trace: Trace, budget: Budget = Budget()) -> LoopResult:
    by_name = {t.name: t for t in tools}
    schemas = [t.schema() for t in tools]
    final_schemas = [t.schema() for t in tools if t.terminal]  # the last step can only submit
    terminal_names = " or ".join(t.name for t in tools if t.terminal)
    messages: list[dict[str, Any]] = [{"role": "system", "content": system}, {"role": "user", "content": user}]
    result = LoopResult(status="budget")
    seen: dict[str, int] = {}
    errors_in_row = 0
    nudged = False
    shrinkable: list[tuple[int, int, str]] = []  # (message index, step, one-line summary)

    for step in range(1, budget.max_steps + 1):
        result.steps = step
        last = step == budget.max_steps
        if step == budget.warn_at and not last:
            messages.append({"role": "user", "content": f"{budget.max_steps - step + 1} steps left. Submit soon."})
        if last:
            messages.append({"role": "user", "content": f"Last step: call {terminal_names} now with what you have."})
        for i, at, summary in shrinkable:
            if step - at > budget.keep_recent:
                messages[i]["content"] = summary

        try:
            message, usage = llm.chat(messages, final_schemas if last else schemas)
        except Exception as e:  # network, provider, malformed response
            trace.event(agent, "llm_error", step=step, error=repr(e))
            result.status, result.reason = "llm_error", repr(e)
            return result
        result.tokens += usage["prompt_tokens"] + usage["completion_tokens"]
        trace.event(agent, "llm_call", step=step, model=llm.spec.model, **usage)
        messages.append(message)

        calls = message.get("tool_calls") or []
        if not calls:
            if nudged:
                result.status, result.reason = "no_progress", "model stopped calling tools"
                return result
            nudged = True
            messages.append({"role": "user", "content": "Use the tools. To finish, call submit."})
            continue

        for call in calls:
            name, raw = call["function"]["name"], call["function"]["arguments"]
            key = f"{name}:{raw}"
            seen[key] = seen.get(key, 0) + 1
            out, error = _invoke(by_name, name, raw)
            errors_in_row = errors_in_row + 1 if error else 0
            result.calls.append({"step": step, "tool": name, "arguments": raw, "error": error,
                                 "evidence_id": (out or {}).get("evidence_id")})
            trace.event(agent, "tool_call", step=step, tool=name, arguments=raw, error=error,
                        evidence_id=(out or {}).get("evidence_id"))
            content = json.dumps({"error": error} if error else out, default=str)
            messages.append({"role": "tool", "tool_call_id": call["id"], "content": content})
            shrinkable.append((len(messages) - 1, step, _summary(name, out, error)))

            if not error and by_name[name].terminal:
                result.status, result.submission = "submitted", json.loads(raw)
                return result
            if seen[key] >= budget.max_repeats:
                result.status, result.reason = "no_progress", f"same {name} call repeated {seen[key]} times"
                return result
            if errors_in_row >= budget.max_errors_in_row:
                result.status, result.reason = "no_progress", f"{errors_in_row} tool errors in a row"
                return result

        if result.tokens > budget.max_tokens:
            result.status, result.reason = "budget", f"{result.tokens:,} tokens used"
            return result

    result.reason = f"{budget.max_steps} steps used without a submission"
    return result


def _invoke(by_name: dict[str, Tool], name: str, raw: str) -> tuple[dict | None, str | None]:
    if name not in by_name:
        return None, f"Unknown tool {name!r}. Tools: {sorted(by_name)}."
    try:
        args = json.loads(raw or "{}")
    except json.JSONDecodeError as e:
        return None, f"Arguments are not valid JSON: {e}"
    try:
        return by_name[name].fn(args), None
    except ToolError as e:
        return None, str(e)


def _summary(name: str, out: dict | None, error: str | None) -> str:
    if error:
        return json.dumps({"older_result": name, "error": error[:200]})
    keep = {k: out[k] for k in ("evidence_id", "row_count") if k in (out or {})}
    return json.dumps({"older_result": name, **keep})
