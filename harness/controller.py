"""Controller: one run, start to finish. No domain logic: it calls the modules that have it.

  screen ─► load ─► checks + recompute ─► builder ─► checker (blind) ─► audit ─► verdict
  schema    lock    engine views dropped   each agent: mapping and table compared with code;
  only              before any agent       one retry, with a note that names no number

  If a required column has no known name (any number of them):
  screen ─► load ─► builder + checker (blind) ─► both must pick the same column ─► checks on that
  choice ─► compare and retry as above ─► audit ─► verdict, FLAG at best

Any stage can end the run. Nothing loops except one retry per agent. Every exception
becomes REFUSED_FAILED, and the run folder is always written.

    uv run python run.py FILE [--out runs/]
"""

from __future__ import annotations

import argparse
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from .builder import run_builder
from .checker import AuditRun, run_audit, run_checker
from .checks import check
from .contract import DEFAULT_CONTRACT, Contract, ContractError, load_contract
from .data import CANONICAL, Dataset, LoadError, file_sha256, find_period, load, profile, source_sql, source_type
from .decide import EXIT_CODES, Finding, decide, refused
from .llm import LLM, ModelSpec, require_distinct
from .mapping import screen, type_problem
from .tools import Accepted, AgentRun, _references, answer_roles, dim_value
from .render import say, write_run
from .trace import EvidenceStore, Trace

STARTUP_ERROR = 2
ENGINE_VIEWS = ("scope", "scope_all")

RETRY_CANNOT_ANSWER = ("Code found a column for every role in this file. Map each role from the data, "
                       "then compute the table.")
RETRY_MAPPING = ("Your column for {roles} is contested by an independent mapping. Re-check it against "
                 "the role's meaning, using the data.")
RETRY_MISMATCH = ("Your table differs from an independent recomputation in some cells. Re-read the "
                  "DEFINITION and check every step: the period filter, the exclusions, groups with a null "
                  "code, and money in cents.")


@dataclass
class AgentOutcome:
    agent: str
    attempts: list[dict] = field(default_factory=list)
    accepted: Accepted | None = None
    problem: str | None = None  # None | no_submission | cannot_answer | mapping | mismatch
    detail: list = field(default_factory=list)  # loop reason, contested roles or differing cells


@dataclass
class Run:
    path: Path
    run_dir: Path
    contract: Contract
    models: dict[str, str]
    trace: Trace
    started: float = field(default_factory=time.time)
    findings: list[Finding] = field(default_factory=list)
    verdict: str = "REFUSED_FAILED"
    ds: Dataset | None = None
    period: str | None = None
    counts: dict[str, int] = field(default_factory=dict)
    mapping: dict[str, str] = field(default_factory=dict)  # the code's
    reference: list[dict[str, Any]] | None = None  # the fixed-code recompute
    agents: dict[str, AgentOutcome] = field(default_factory=dict)
    audit: AuditRun | None = None
    shipped: list[dict[str, Any]] | None = None
    stages: list[dict] = field(default_factory=list)
    checked: list[dict] = field(default_factory=list)  # every rule code ran: what it measured, what it decided


# --- Stages


def execute(run: Run, llms: dict[str, Any]) -> None:
    c, findings = run.contract, run.findings

    run.mapping, screened = screen(run.path, c)
    findings.extend(screened)
    needed = _roles_for_agents(c, findings)  # required roles code can't use; the agents map them instead
    if needed:
        findings[:] = [f for f in findings if f.rule_id not in ("role_missing", "role_wrong_type")]
        findings.append(Finding("roles_not_named", "note", "Code has no usable column for "
                                + ", ".join(f"{r} ({'no column by name' if col is None else f'{col!r} has the wrong type'})"
                                            for r, col in needed.items())
                                + "; the builder and the checker will each map them from the data."))
    if refused(findings):
        return _stop(run, "screen")
    _stage(run, "screen", "ok", " ".join(f"{r}={col}" for r, col in run.mapping.items())
           + (f"; for the agents: {', '.join(needed)}" if needed else ""))

    try:
        run.ds = ds = load(run.path)
    except LoadError as e:
        findings.append(Finding(f"file_{e.code}", "refuse_failed", str(e)))
        return _stop(run, "load")
    _stage(run, "load", "ok", f"{ds.n_rows:,} rows, sha {ds.sha256[:8]}, engine locked")

    column_profile = profile(ds.con)
    store = EvidenceStore(ds.sha256, run.run_dir / "evidence")
    first: dict[str, AgentRun] = {}
    if needed:  # the agents work first, then code checks their choice like any other mapping
        period = find_period(ds.con, source_sql(ds.columns, run.mapping[c.period_role])) if c.period_role in run.mapping else None
        for agent, fn in (("builder", run_builder), ("checker", run_checker)):
            first[agent] = r = fn(llms[agent], ds, c, period, column_profile, store, run.trace)
            run.agents[agent] = AgentOutcome(agent, [{"status": r.loop.status, "reason": r.loop.reason, "steps": r.loop.steps,
                                                      "tokens": r.loop.tokens, "problem": "mapping roles code can't use"}],
                                             r.accepted)  # replaced by _settle if the run gets that far
        if not _agree(run, needed, first):
            return _stop(run, "agents map")
    if not _code_checks(run):
        return

    common = (ds, c, find_period(ds.con, source_sql(ds.columns, run.mapping[c.period_role])), column_profile, store, run.trace)
    b = _settle(run, "builder", lambda note: run_builder(llms["builder"], *common, note=note), first.get("builder"))
    if b.problem:
        findings.append(_agent_finding(run, b))
        return _stop(run, "builder")

    k = _settle(run, "checker", lambda note: run_checker(llms["checker"], *common, note=note), first.get("checker"))
    if k.problem:
        findings.append(_agent_finding(run, k))
        if refused(findings):
            return _stop(run, "checker")
    else:
        run.audit = audit = run_audit(llms["checker"], *common, b.accepted.table)
        if audit.submitted:
            findings.extend(Finding("audit_objection", "note", o.claim, details={"cells": o.cells, "evidence_ids": o.evidence_ids})
                            for o in audit.objections)
        else:
            findings.append(Finding("audit_incomplete", "note", f"The checker's audit did not finish: {audit.loop.reason}"))
        _stage(run, "audit", "ok" if audit.submitted else "incomplete",
               f"{len(audit.probes_run)} probes, {len(audit.objections)} objection(s) as notes, "
               f"{audit.loop.steps} steps, {audit.loop.tokens:,} tokens")

    run.shipped = run.reference


def _code_checks(run: Run) -> bool:
    """Value checks, rules, recompute, reconciliation. Then drop the engine's views, so no agent
    that runs later can read the engine's answer."""
    ds, findings = run.ds, run.findings
    ev = check(ds, run.contract, run.mapping, findings)
    for view in ENGINE_VIEWS:
        ds.con.execute(f"DROP VIEW IF EXISTS {view}")
    run.period, run.counts, run.reference, run.checked = ev.period, ev.counts, ev.table, ev.checked
    if ev.checked:
        run.trace.event("controller", "rules", checked=ev.checked)
    if refused(findings):
        _stop(run, "checks")
        return False
    _stage(run, "checks", "ok", f"period {ev.period}, {ev.counts['in_scope']:,} rows in scope, "
           f"{ev.counts['excluded']:,} excluded, {len(ev.table)} cells recomputed, {_tally(findings)}")
    return True


def _roles_for_agents(c: Contract, findings: list[Finding]) -> dict[str, str | None]:
    """Required roles code can't use, which the agents will map instead: role -> the column named for it
    (present but the wrong type, to be converted), or None (no column by name). Only when nothing else
    refuses, and every unnamed role has rules that can confirm an agent's choice."""
    unnamed = next((f.details["missing_roles"] for f in findings if f.rule_id == "role_missing"), [])
    wrong = {f.details["role"]: f.details["column"] for f in findings if f.rule_id == "role_wrong_type" and f.details}
    others = [f for f in findings if f.outcome.startswith("refuse") and f.rule_id not in ("role_missing", "role_wrong_type")]
    if not (unnamed or wrong) or others or not all(c.roles[r].confirmed_by for r in unnamed):
        return {}
    return {r: None for r in unnamed} | wrong


def _same_values(run: Run, role: str, a: str, b: str) -> int:
    """Rows where two sources for a role differ, compared in the role's canonical form."""
    if a == b:
        return 0
    cast = CANONICAL[run.contract.roles[role].type]
    sa, sb = (cast.format(source_sql(run.ds.columns, s)) for s in (a, b))
    return run.ds.con.execute(f"SELECT count(*) FROM v WHERE {sa} IS DISTINCT FROM {sb}").fetchone()[0]


def _agree(run: Run, needed: dict[str, str | None], first: dict[str, AgentRun]) -> bool:
    """Use the agents' source for a role code can't use only if both agents' sources give the same value on
    every row, its type fits, it reads no column another role reads, and (when they didn't use the column
    named for it) the rules that judge it can run. Optional roles code couldn't use are taken the same way,
    when both agents mapped them; otherwise they stay out. Anything less for a required role refuses."""
    c, ds, roles = run.contract, run.ds, list(needed)
    for agent, result in first.items():
        if result.accepted is None:
            run.findings.append(Finding(f"{agent}_no_submission", "refuse_failed",
                                        f"The {agent} did not answer while mapping {roles}: "
                                        f"{result.loop.status}: {result.loop.reason}. A re-run may pass.",
                                        details={"transient": True}))
            return False
    found_none = {a: r.accepted.reason for a, r in first.items() if r.accepted.status != "ok"}
    if found_none:
        said = " ".join(f"The {a} said: {reason}" for a, reason in found_none.items())
        run.findings.append(Finding("role_missing", "refuse_absent",
                                    f"Code has no usable column for {roles}, and {' and '.join(found_none)} found none either. {said}"))
        return False

    b, k = first["builder"].accepted.mapping, first["checker"].accepted.mapping
    chosen, problems = {}, {}
    optional = [r for r in c.roles if not c.roles[r].required and r not in run.mapping and r in b and r in k]
    for role in [*roles, *optional]:
        try:
            differ = _same_values(run, role, b[role], k[role])
            wrong = None if differ else type_problem(source_type(ds.con, ds.columns, b[role]), c.roles[role])
        except Exception as e:  # an expression that fails on this data
            differ, wrong = None, f"fails on this data: {str(e)[:200]}"
        if differ:
            problems[role] = ("mapping_disagreement", f"the builder chose {b[role]!r}, the checker {k[role]!r}; "
                              f"they give different values on {differ:,} rows")
        elif wrong:
            problems[role] = ("agent_mapping_unconfirmed", f"both agents chose {b[role]!r}, which {wrong}")
        else:
            chosen[role] = b[role]
    full = {**run.mapping, **chosen}
    reads = {r: {col for col in ds.columns if col == s or _references(s, col)} for r, s in full.items()}
    rules = {r.id: r for r in c.rules}
    for role in chosen:
        if any(reads[role] & cols for r, cols in reads.items() if r != role):
            problems[role] = ("agent_mapping_unconfirmed", f"{chosen[role]!r} reads a column another role plays")
        elif role in needed and not (needed[role] and needed[role] in reads[role]):
            blind = [rid for rid in c.roles[role].confirmed_by if not all(r in full for r in rules[rid].requires)]
            if blind:
                problems[role] = ("agent_mapping_unconfirmed", f"the rules that would confirm {chosen[role]!r} for "
                                  f"{role!r} ({', '.join(blind)}) can't run on this file")
    # Screen notes about optional roles the agents have now supplied would contradict the mapping.
    run.findings[:] = [f for f in run.findings if not (f.rule_id in ("optional_role_absent", "optional_role_unusable")
                                                       and f.details.get("role") in chosen)]
    for role, (rule_id, text) in problems.items():
        chosen.pop(role, None)
        if role in needed:
            run.findings.append(Finding(rule_id, "refuse_failed", f"Code has no usable column for {role!r}: {text}."))
        else:
            run.findings.append(Finding("optional_role_unusable", "note", f"Optional role {role!r} left out: {text}."))
    if any(r in problems for r in needed):
        return False
    run.mapping.update(chosen)
    named = ", ".join(f"{r} = {s}" for r, s in chosen.items())
    said = (f"Code had no usable column for {', '.join(roles)}. Both agents independently mapped {named}, giving the "
            "same value on every row; code then ran every check on that choice, including the rules that confirm it.")
    converted = [r for r, src in chosen.items() if src not in ds.columns]
    if converted:  # values the agents transformed: a mistake both made would pass every comparison
        run.findings.append(Finding("roles_mapped_by_agents", "flag", said,
                                    action=f"Confirm the conversion of {', '.join(converted)} before acting: "
                                           "the agents rewrote these values, code did not.", cells="all"))
    else:  # an existing column under another name, confirmed by the rules: not an irregularity
        run.findings.append(Finding("roles_mapped_by_agents", "note", said))
    _stage(run, "agents map", "ok", named)
    return True


def _settle(run: Run, agent: str, attempt: Callable[[str | None], AgentRun],
            first: AgentRun | None = None) -> AgentOutcome:
    """Run an agent (or take the run it already made); if its answer disagrees with code, retry once with a note."""
    out = AgentOutcome(agent)
    run.agents[agent] = out
    note = None
    for n in (1, 2):
        result = first if n == 1 and first is not None else attempt(note)
        out.accepted = result.accepted
        out.problem, out.detail, note = _assess(run, result)
        loop = result.loop
        out.attempts.append({"status": loop.status, "reason": loop.reason, "steps": loop.steps,
                             "tokens": loop.tokens, "problem": out.problem})
        summary = f"{loop.steps} steps, {loop.tokens:,} tokens"
        if out.problem is None:
            summary += (f"; mapping agrees, {len(run.reference)} of {len(run.reference)} cells exact; "
                        f"result {out.accepted.result_evidence_id}")
        else:
            summary += f"; {out.problem}: {_short(out.detail)}"
        _stage(run, agent if n == 1 else f"{agent} retry", "ok" if out.problem is None else out.problem, summary)
        if out.problem in (None, "no_submission") or n == 2:
            break
        run.trace.event("controller", "retry", agent=agent, problem=out.problem, note=note)
    return out


def _assess(run: Run, result: AgentRun) -> tuple[str | None, list, str | None]:
    """(problem, detail, retry note). The note names roles or rules, never a number."""
    acc = result.accepted
    if acc is None:
        return "no_submission", [f"{result.loop.status}: {result.loop.reason}"], None
    if acc.status == "cannot_answer":
        return "cannot_answer", [acc.reason], RETRY_CANNOT_ANSWER
    contested = sorted(r for r in answer_roles(run.contract) if _differs(run, r, acc.mapping.get(r)))
    if contested:
        return "mapping", contested, RETRY_MAPPING.format(roles=", ".join(contested))
    cells = diff_cells(acc.table, run.reference, run.contract)
    if cells:
        return "mismatch", cells, RETRY_MISMATCH
    return None, [], None


def _differs(run: Run, role: str, source: str | None) -> bool:
    try:
        return source is None or _same_values(run, role, run.mapping[role], source) > 0
    except Exception:
        return True


def diff_cells(table: dict[tuple, dict[str, int]], reference: list[dict], contract: Contract) -> list[tuple]:
    """Cells where an agent's table and the recompute differ. Withheld metrics are not compared."""
    metrics = [m.name for m in contract.metrics]
    ref = {tuple(dim_value(d.type, r[d.name]) for d in contract.dimensions): r for r in reference}
    bad = []
    for key in set(ref) | set(table):
        r, t = ref.get(key), table.get(key)
        if r is None or t is None or any(r[m] is not None and t.get(m) != r[m] for m in metrics):
            bad.append(key)
    return sorted(bad, key=lambda k: tuple((v is not None, v) for v in k))


def _agent_finding(run: Run, out: AgentOutcome) -> Finding:
    who, n = out.agent, len(out.detail)
    if out.problem in ("no_submission", "cannot_answer"):
        what = "did not submit" if out.problem == "no_submission" else "said it cannot answer"
        return Finding(f"{who}_{out.problem}", "refuse_failed",
                       f"The {who} {what}: {out.detail[0]}. Without it the answer can't be proven; a re-run may pass.",
                       details={"transient": True})
    if out.problem == "mapping":
        theirs = {r: out.accepted.mapping[r] for r in out.detail}
        ours = {r: run.mapping.get(r) for r in out.detail}
        return Finding("mapping_disagreement", "refuse_failed",
                       f"After one retry the {who} still maps {theirs}; code maps {ours}. The column for a role is in doubt.")
    total = len(run.reference)
    if who == "builder":
        return Finding("builder_mismatch", "refuse_failed",
                       f"After one retry the builder's table differs from the recompute in {n} of {total} cells.",
                       details={"cells": out.detail[:50]})
    cells = {d.name: sorted({k[i] for k in out.detail}, key=lambda v: (v is not None, v))
             for i, d in enumerate(run.contract.dimensions)}
    return Finding("checker_disagrees", "flag",
                   f"The builder matches the recompute exactly, but after one retry the independent checker "
                   f"differs in {n} of {total} cells.",
                   action="Use these cells with care: two independent computations of them did not agree.",
                   cells=cells, details={"cells": out.detail[:50]})


# --- Bookkeeping


def _stage(run: Run, name: str, status: str, text: str = "") -> None:
    run.stages.append({"stage": name, "status": status, "text": text})
    run.trace.event("controller", "stage", name=name, status=status, text=text)
    say(f"[{name}]".ljust(16) + f"{status:<14} {text}".rstrip())


def _stop(run: Run, name: str) -> None:
    reasons = [f.message for f in run.findings if f.outcome.startswith("refuse")]
    _stage(run, name, "refused", " | ".join(reasons))


def _tally(findings: list[Finding]) -> str:
    counts: dict[str, int] = {}
    for f in findings:
        counts[f.outcome] = counts.get(f.outcome, 0) + 1
    return ", ".join(f"{v} {k}" for k, v in sorted(counts.items())) or "no findings"


def _short(detail: list) -> str:
    text = ", ".join(map(str, detail[:3])) + (f" (+{len(detail) - 3} more)" if len(detail) > 3 else "")
    return text[:200]


def run_file(path: Path, out: Path, llms: dict[str, Any], models: dict[str, str],
             contract: Contract | None = None) -> tuple[Run, int]:
    """One run, always ending in a verdict and a written run folder."""
    path = Path(path)
    contract = contract or load_contract()
    try:
        tag = file_sha256(path)[:8]
    except OSError:
        tag = "nofile"
    run_dir = out / f"{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}-{tag}"
    n = 1
    while run_dir.exists():  # never overwrite an earlier run
        n += 1
        run_dir = run_dir.with_name(f"{run_dir.name.rsplit('~', 1)[0]}~{n}")
    run = Run(path, run_dir, contract, models, Trace(run_dir / "trace.jsonl"))
    run.trace.event("controller", "start", file=str(path), contract_sha=contract.sha256, models=models)
    try:
        execute(run, llms)
    except BaseException as e:  # includes Ctrl-C: the folder still says what happened
        run.findings.append(Finding("internal_error", "refuse_failed", f"Internal error: {e!r}"))
        run.shipped = None
        _stage(run, "error", "refused", repr(e))
    if run.ds is not None and file_sha256(run.path) != run.ds.sha256:
        run.findings.append(Finding("input_changed", "refuse_failed", "The file changed during the run."))
    run.verdict = decide(run.findings)
    if run.verdict.startswith("REFUSED"):
        run.shipped = None
    write_run(run)
    return run, EXIT_CODES[run.verdict]


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Answer a contract's question from one parquet file, or refuse.")
    p.add_argument("file", type=Path)
    p.add_argument("--out", type=Path, default=Path("runs"))
    p.add_argument("--contract", type=Path, default=DEFAULT_CONTRACT, help="default: contract/revenue.toml")
    args = p.parse_args(argv)
    try:  # startup: nothing is attempted if the setup is wrong
        contract = load_contract(args.contract)
        specs = {a: ModelSpec.for_agent(a) for a in ("builder", "checker")}
        require_distinct(specs["builder"], specs["checker"])
        llms = {a: LLM(s) for a, s in specs.items()}
    except (RuntimeError, ContractError, OSError) as e:
        print(f"startup: {e}", file=sys.stderr)
        return STARTUP_ERROR
    models = {a: f"{s.model} @ {s.provider or 'any'}" for a, s in specs.items()}
    run, code = run_file(args.file, args.out, llms, models, contract)
    return code
