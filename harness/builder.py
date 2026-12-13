"""Builder agent: computes the contract's table from the file, with real tools."""

from __future__ import annotations

from .agent_loop import Budget, run_loop
from .contract import Contract
from .data import Dataset, Period
from .llm import LLM
from .tools import Accepted, AgentRun, brief, make_tools, with_note
from .trace import EvidenceStore, Trace

SYSTEM = """You are the builder. You compute exactly the table the contract in the user message describes, using tools.

How to work:
1. Find which column of v plays each role, from the profile and from queries on its values, not from its name alone. Keep the evidence IDs you relied on for each role.
2. Write one SQL query that produces the whole output table, following the DEFINITION exactly. Use to_cents(...) for every money sum. Query only v.
3. Check your own result with queries (for example: rows in the period plus rows excluded equals all rows; the sum of your cells equals a grand total from a separate query).
4. Submit: your mapping with evidence IDs, the evidence ID of your result query, and which result column is which output field.

Rules:
- Never write a number yourself. Every number in your answer comes from a query result, cited by its evidence ID.
- Do not do arithmetic in your head. If you need a number, query it.
- If a role cannot be found, or the contract cannot be met, submit status "cannot_answer" with the reason. Do not substitute a different column or answer a different question.
- Be efficient: you have a limited number of steps."""


def run_builder(llm: LLM, ds: Dataset, contract: Contract, period: Period, column_profile: dict,
                store: EvidenceStore, trace: Trace, budget: Budget = Budget(), note: str | None = None) -> AgentRun:
    """`note`: a retry message from code, naming a rule or contested role, never a number."""
    accepted: list[Accepted] = []
    tools = make_tools("builder", ds, contract, store, column_profile, accepted)
    user = with_note(brief(contract, period, ds, column_profile), note)
    loop = run_loop(llm, "builder", SYSTEM, user, tools, trace, budget)
    return AgentRun(loop, accepted[-1] if accepted and loop.status == "submitted" else None)
