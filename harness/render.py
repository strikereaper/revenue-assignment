"""Write a finished run: output.csv (only if numbers ship), report.md, run.json, closing trace event."""

from __future__ import annotations

import csv
import hashlib
import json
import time
from collections import defaultdict
from dataclasses import asdict
from decimal import Decimal
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .controller import Run

MEANING = {
    "PASS": "The numbers are proven: the builder's table equals a fixed-code recompute to the cent, and an independent checker agrees.",
    "FLAG": "The numbers are proven, but some cells need care before use: see Flags.",
    "REFUSED_FAILED": "No numbers: the answer may be in this file, but it could not be proven.",
    "REFUSED_ABSENT": "No numbers: this file does not hold what the question needs.",
}


def money(cents: int | None) -> str:
    return "" if cents is None else f"{Decimal(cents) / 100:.2f}"


def answer_sha(run: "Run") -> str:
    """Same file + same harness → same hash on every run that ships. Nothing time- or model-dependent."""
    body = {"verdict": run.verdict, "rows": run.shipped, "contract": run.contract.sha256,
            "file": run.ds.sha256 if run.ds else None}
    return hashlib.sha256(json.dumps(body, sort_keys=True, default=str).encode()).hexdigest()


def write_run(run: "Run") -> None:
    run.run_dir.mkdir(parents=True, exist_ok=True)
    sha = answer_sha(run)
    if run.shipped is not None:
        _write_csv(run)
    run.trace.event("controller", "verdict", verdict=run.verdict, answer_sha=sha,
                    findings=[asdict(f) for f in run.findings])
    summary = {
        "verdict": run.verdict,
        "transient": any(f.details.get("transient") for f in run.findings if f.outcome.startswith("refuse")),
        "file": str(run.path), "file_sha256": run.ds.sha256 if run.ds else None,
        "contract_sha256": run.contract.sha256, "answer_sha": sha, "trace_head": run.trace.head,
        "period": run.period, "counts": run.counts, "mapping": _mappings(run),
        "agents": {a: o.attempts for a, o in run.agents.items()},
        "audit": None if run.audit is None else {"submitted": run.audit.submitted, "probes": run.audit.probes_run,
                                                  "steps": run.audit.loop.steps, "tokens": run.audit.loop.tokens},
        "findings": [asdict(f) for f in run.findings], "checked": run.checked, "stages": run.stages, "models": run.models,
        "seconds": round(time.time() - run.started, 1),
    }
    (run.run_dir / "run.json").write_text(json.dumps(summary, indent=2, default=str))
    (run.run_dir / "report.md").write_text(report(run, summary))
    say(f"\n{run.verdict}  {run.run_dir}  answer_sha {sha[:12]}  trace {run.trace.head[:12]}")


def say(line: str) -> None:
    """Console output is a courtesy: a closed pipe (`run.py FILE | head`) must not stop the run folder."""
    try:
        print(line, flush=True)
    except OSError:
        pass


def label(contract, dim, value) -> str:
    """A code dimension's label from its [codes] table; a null code is its own group."""
    if value is None:
        return f"no {dim.name.replace('_', ' ')}"
    return contract.codes[dim.labels].get(value, "undocumented") if dim.labels else str(value)


def _write_csv(run: "Run") -> None:
    c = run.contract
    header = []
    for d in c.dimensions:
        header += [d.name] + ([f"{d.name}_label"] if d.labels else [])
    header += [m.shown_as for m in c.metrics] + ["withheld_by"]
    with (run.run_dir / "output.csv").open("w", newline="") as f:
        w = csv.writer(f)
        w.writerow(header)
        for r in run.shipped:
            row = []
            for d in c.dimensions:
                row += ["" if r[d.name] is None else r[d.name]] + ([label(c, d, r[d.name])] if d.labels else [])
            row += [money(r[m.name]) if m.type == "money" else r[m.name] for m in c.metrics]
            w.writerow(row + [";".join(r.get("withheld_by", []))])


def _mappings(run: "Run") -> dict[str, dict[str, str | None]]:
    """Each role's source as code and each agent mapped it, kept even when the run stopped before code had one."""
    agents = {a: (o.accepted.mapping if o.accepted else {}) for a, o in run.agents.items()}
    roles = [r for r in run.contract.roles if r in run.mapping or any(r in m for m in agents.values())]
    return {r: {"code": run.mapping.get(r)} | {a: m.get(r) for a, m in agents.items()} for r in roles}


def report(run: "Run", s: dict[str, Any]) -> str:
    c, lines = run.contract, []
    add = lines.append
    add(f"# {run.verdict.replace('_', ' · ')}\n\n{MEANING[run.verdict]}\n")
    add(f"File `{run.path.name}`, period {run.period or 'not computed (refused before the period step)'}. Question: {c.question}\n")

    if run.shipped is not None:
        add("## Answer\n")
        by = next((d for d in c.dimensions if d.labels), None)  # totals by the labelled code dimension
        add(f"Full table: `output.csv`, {len(run.shipped)} rows "
            f"({' × '.join(d.name.replace('_', ' ') for d in c.dimensions)}). Totals for the period:\n")
        head = by.name.replace("_", " ") if by else "all"
        add(f"| {head} | " + " | ".join(m.shown_as.replace("_", " ") for m in c.metrics) + " |\n|---|"
            + "---:|" * len(c.metrics))
        totals: dict[Any, dict[str, Any]] = defaultdict(lambda: {m.name: 0 for m in c.metrics})
        for r in run.shipped:
            t = totals[r[by.name] if by else None]
            for m in c.metrics:
                t[m.name] = None if t[m.name] is None or r[m.name] is None else t[m.name] + r[m.name]
        for key in sorted(totals, key=lambda k: (k is not None, k)):
            name = "all rows" if by is None else (f"({label(c, by, key)})" if key is None else f"{key} {label(c, by, key)}")
            cells = ["withheld" if v is None else (f"{Decimal(v) / 100:,.2f}" if m.type == "money" else f"{v:,}")
                     for m, v in ((m, totals[key][m.name]) for m in c.metrics)]
            add(f"| {name} | " + " | ".join(cells) + " |")
        add("")

    add("## Why\n")
    if run.shipped is not None:
        add("Each agent's result is the evidence ID of its own SQL query, stored in `evidence/<id>.json` "
            "(query, columns, rows, result hash). Code re-ran each query, got the same hash, and compared "
            "the table with its own recompute cell by cell, in integer cents.\n")
    for st in run.stages:
        add(f"- **{st['stage']}**: {st['status']}. {st['text']}")
    add("")

    findings = [f for f in run.findings if f.rule_id != "audit_objection"]
    if findings:
        add("## Flags and notes\n")
        for f in sorted(findings, key=lambda f: ["refuse_absent", "refuse_failed", "withhold", "flag", "note"].index(f.outcome)):
            add(f"- **{f.outcome}** `{f.rule_id}`: {f.message}" + (f" Action: {f.action}" if f.action else ""))
        add("")

    if run.checked:
        add("## Checks run\n")
        add(f"Every rule in the contract, run by code on this file ({len(run.checked)} rules). "
            "Thresholds and the numbers behind them are in the contract.\n")
        add("| rule | what it checks | measured | result |\n|---|---|---:|---|")
        for r in run.checked:
            v = r["value"]
            add(f"| `{r['rule']}` | {r['title']} | {'-' if v is None else v} | {r['result']} |")
        add("")

    if s["mapping"]:
        agents = list(run.agents)
        add("## Column mapping\n")
        add("| role | code | " + " | ".join(agents) + " |\n|---|---|" + "---|" * len(agents))
        for role, m in s["mapping"].items():
            add(f"| {role} | {m['code']} | " + " | ".join(str(m.get(a) or '-') for a in agents) + " |")
        add("")

    if run.counts:
        n = run.counts
        add("## Exclusions\n")
        add(f"{n['file_rows']:,} rows in the file = {n['in_scope']:,} in scope + {n['outside_period']:,} outside "
            f"{run.period} (or no {c.period_role}) + {n['null_amounts']:,} with a required amount null. "
            "Each part is counted separately; code checks they add up, and that the cells sum to the totals.\n")

    add("## Definition\n")
    subs = defaultdict(str, {r: f"<{r}>" for r in c.roles} | {r: f"`{col}`" for r, col in run.mapping.items()} | {"period": run.period or "not set",
                       "period_start": "<first day of the month>", "period_end": "<first day of the next month>"})
    if run.period:
        y, m = map(int, run.period.split("-"))
        subs |= {"period_start": f"{y}-{m:02d}-01 00:00:00", "period_end": f"{y + m // 12}-{m % 12 + 1:02d}-01 00:00:00"}
    add("\n".join(f"{i}. {line.format_map(subs)}" for i, line in enumerate(c.definition, 1)) + "\n")

    if run.audit is not None:
        add("## Audit (checker, phase 2)\n")
        add(f"{len(run.audit.probes_run)} probes; objections are notes and do not change the verdict.")
        if run.audit.probes_run:
            add(f"Probes (evidence): {', '.join(run.audit.probes_run)}.")
        add("")
        for o in run.audit.objections:
            add(f"- {o.claim} (evidence {', '.join(o.evidence_ids)})")
        add("")

    add("## Run details\n")
    add(f"- models: " + "; ".join(f"{a} = {m}" for a, m in run.models.items()))
    for a, attempts in s["agents"].items():
        add(f"- {a}: " + "; ".join(f"{x['status']}, {x['steps']} steps, {x['tokens']:,} tokens" for x in attempts))
    add(f"- contract sha256 `{s['contract_sha256']}`\n- file sha256 `{s['file_sha256']}`")
    add(f"- answer_sha `{s['answer_sha']}`\n- trace head `{s['trace_head']}` (`trace.jsonl`; evidence in `evidence/`)")
    add(f"- {s['seconds']} s\n")
    return "\n".join(lines)
