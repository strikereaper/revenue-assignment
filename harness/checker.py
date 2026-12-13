"""Checker agent: solve it blind, then audit the builder's output.

Phase 1 (blind): the same brief and tools as the builder, a fresh context, a different
model. It never sees anything the builder produced. Code compares its mapping and table.

Phase 2 (audit): a fresh context that adds the builder's output table, queryable as
`builder_output`, and nothing else from the builder (no SQL, mapping or reasoning).
It looks for ways the shared answer could still be wrong. Its objections are notes:
the verdict is decided by code checks, which run on every run regardless.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .agent_loop import Budget, LoopResult, Tool, ToolError, run_loop
from .contract import Contract
from .data import Dataset, Period
from .llm import LLM
from .tools import Accepted, AgentRun, brief, make_tools, output_fields, with_note
from .trace import EvidenceStore, Trace

MAX_OBJECTIONS = 10
MAX_CLAIM_CHARS = 300

SYSTEM_BLIND = """You are the checker. You check a calculation by doing it yourself, independently, from the contract in the user message.

How to work:
1. Find which column of v plays each role, from the profile and from queries on its values, not from its name alone. Keep the evidence IDs you relied on for each role.
2. Write one SQL query that produces the whole output table, following the DEFINITION exactly. Use to_cents(...) for every money sum. Query only v.
3. Check your own result with queries before you submit.
4. Submit: your mapping with evidence IDs, the evidence ID of your result query, and which result column is which output field.

Rules:
- Never write a number yourself. Every number in your answer comes from a query result, cited by its evidence ID.
- Do not do arithmetic in your head. If you need a number, query it.
- If a role cannot be found, or the contract cannot be met, submit status "cannot_answer" with the reason.
- Be efficient: you have a limited number of steps."""

SYSTEM_AUDIT = """You are an auditor. The table builder_output was produced by someone else from table v, following the contract in the user message. You do not know how it was produced. An independent recomputation already agrees with it exactly, so do not re-derive it cell by cell.

Look for ways the answer could still be wrong or misleading. Ideas (probe anything else you think of):
- duplicate rows (the same timestamps and amounts repeated)
- days of the period missing from builder_output
- one row dominating a cell; extreme values
- negative amounts concentrated in one cell
- a code whose rows behave unlike its label
- a role column whose values don't fit its meaning for some subset of rows

Rules:
- Every objection cites the evidence ID of one of your own queries that shows the problem, and names the cells it affects (by builder_output's dimension columns; empty if file-wide).
- Report only what your evidence shows. An empty list of objections is a valid answer.
- Do not judge the overall verdict. Submit with submit_audit; list every probe's evidence ID in probes_run.
- You have few steps: run your most informative probes (several per step if useful), then submit."""


@dataclass
class Objection:
    cells: list[dict]
    claim: str
    evidence_ids: list[str]


@dataclass
class AuditRun:
    loop: LoopResult
    objections: list[Objection] = field(default_factory=list)
    probes_run: list[str] = field(default_factory=list)
    submitted: bool = False


def run_checker(llm: LLM, ds: Dataset, contract: Contract, period: Period, column_profile: dict,
                store: EvidenceStore, trace: Trace, budget: Budget = Budget(), note: str | None = None) -> AgentRun:
    accepted: list[Accepted] = []
    tools = make_tools("checker", ds, contract, store, column_profile, accepted)
    user = with_note(brief(contract, period, ds, column_profile), note)
    loop = run_loop(llm, "checker", SYSTEM_BLIND, user, tools, trace, budget)
    return AgentRun(loop, accepted[-1] if accepted and loop.status == "submitted" else None)


def run_audit(llm: LLM, ds: Dataset, contract: Contract, period: Period, column_profile: dict,
              store: EvidenceStore, trace: Trace, builder_table: dict[tuple, dict[str, int]],
              budget: Budget = Budget(max_steps=8, warn_at=6)) -> AuditRun:
    """`builder_table` is the builder's normalised output, the only builder data the checker ever sees."""
    _load_builder_output(ds, contract, builder_table)
    try:
        audit = AuditRun(loop=LoopResult(status="budget"))
        tools = [t for t in make_tools("audit", ds, contract, store, column_profile, []) if t.name != "submit"]
        tools.append(_submit_audit_tool(contract, store, audit))
        user = (brief(contract, period, ds, column_profile)
                + f"\n\nOUTPUT TO AUDIT: table builder_output, {len(builder_table)} rows, "
                  f"columns {', '.join(output_fields(contract))}.")
        audit.loop = run_loop(llm, "audit", SYSTEM_AUDIT, user, tools, trace, budget)
        return audit
    finally:
        ds.con.execute("DROP TABLE IF EXISTS builder_output")


def _load_builder_output(ds: Dataset, contract: Contract, table: dict[tuple, dict[str, int]]) -> None:
    metrics = [m.name for m in contract.metrics]
    sql_type = {"date": "DATE", "code": "BIGINT"}
    cols = ", ".join([*(f"{d.name} {sql_type[d.type]}" for d in contract.dimensions), *(f"{m} BIGINT" for m in metrics)])
    ds.con.execute(f"CREATE OR REPLACE TABLE builder_output ({cols})")
    rows = [[*key, *(values[m] for m in metrics)] for key, values in table.items()]
    if rows:
        ds.con.executemany(f"INSERT INTO builder_output VALUES ({', '.join('?' * len(rows[0]))})", rows)


def _submit_audit_tool(contract: Contract, store: EvidenceStore, audit: AuditRun) -> Tool:
    def own(eid: str) -> bool:
        return eid in store and store.get(eid).producer == "audit"

    def submit_audit(args: dict) -> dict:
        problems = []
        if args.get("contract_sha") != contract.sha256:
            problems.append("contract_sha does not match the CONTRACT SHA in your brief.")
        objections = args.get("objections") or []
        if len(objections) > MAX_OBJECTIONS:
            problems.append(f"At most {MAX_OBJECTIONS} objections.")
        parsed = []
        for i, o in enumerate(objections):
            eids, claim = o.get("evidence_ids") or [], (o.get("claim") or "").strip()
            if not eids or not all(own(e) for e in eids):
                problems.append(f"objections[{i}] must cite evidence IDs of your own queries in this audit.")
            if not claim or len(claim) > MAX_CLAIM_CHARS:
                problems.append(f"objections[{i}].claim must be 1 to {MAX_CLAIM_CHARS} characters.")
            parsed.append(Objection(o.get("cells") or [], claim, eids))
        probes = args.get("probes_run") or []
        if not all(own(e) for e in probes):
            problems.append("probes_run must list evidence IDs of your own queries in this audit.")
        if problems:
            raise ToolError(" ".join(problems))
        audit.objections, audit.probes_run, audit.submitted = parsed, probes, True
        return {"accepted": True}

    cell = {"type": "object", "properties": {d.name: {"type": "string" if d.type == "date" else ["integer", "null"]}
                                              for d in contract.dimensions}}
    schema = {"type": "object", "properties": {
        "contract_sha": {"type": "string"},
        "objections": {"type": "array", "maxItems": MAX_OBJECTIONS, "items": {"type": "object", "properties": {
            "cells": {"type": "array", "items": cell},
            "claim": {"type": "string", "description": f"What your evidence shows, at most {MAX_CLAIM_CHARS} characters."},
            "evidence_ids": {"type": "array", "items": {"type": "string"}, "minItems": 1}},
            "required": ["cells", "claim", "evidence_ids"]}},
        "probes_run": {"type": "array", "items": {"type": "string"}}},
        "required": ["contract_sha", "objections", "probes_run"]}
    return Tool("submit_audit", "Submit your audit. Ends your work. An empty objections list is valid.",
                schema, submit_audit, terminal=True)
