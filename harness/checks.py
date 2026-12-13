"""Deterministic checks on the loaded data. No LLM.

    check()     value checks, views, period, contract rules, recompute + reconciliation
    evaluate()  screen + load + check, for one file

What is checked lives in the contract; this module only executes it. The canonical
views are created here; the controller drops them before any agent starts, so agents
can't read the engine's answer.

    uv run python -m harness.checks FILE [--table]
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import duckdb

from .contract import DEFAULT_CONTRACT, Contract, Rule, load_contract
from .data import CANONICAL, Dataset, LoadError, find_period, load, source_sql
from .decide import EXIT_CODES, Finding, decide, refused
from .mapping import screen, skipped_rules


# Per role type: SQL that is true for a value the type can't hold, and what was expected.
BAD_VALUES = {
    "code": ("NOT isfinite(CAST({c} AS DOUBLE)) OR abs(CAST({c} AS DOUBLE)) >= 9.2e18 OR {c} <> trunc({c})",
             "whole-number codes (fractional, NaN, infinite or out of range)"),
    "money": ("NOT isfinite(CAST({c} AS DOUBLE)) OR abs(CAST({c} AS DOUBLE)) >= 1e13",  # to_cents overflows near 1e14
              "usable amounts (NaN, infinite, or 10 trillion or more)"),
}


@dataclass
class Evaluation:
    verdict: str
    findings: list[Finding]
    mapping: dict[str, str] = field(default_factory=dict)  # role -> source: a column of v, or an agents' expression
    period: str | None = None  # "YYYY-MM"
    sql_globals: dict[str, str] = field(default_factory=dict)
    counts: dict[str, int] = field(default_factory=dict)
    table: list[dict[str, Any]] | None = None
    checked: list[dict[str, Any]] = field(default_factory=list)  # every rule: what it measured and what it decided


# --- Check: loaded data


def check(ds: Dataset, contract: Contract, mapping: dict[str, str], findings: list[Finding]) -> Evaluation:
    con = ds.con
    if ds.n_rows == 0:
        findings.append(Finding("file_empty", "refuse_failed", f"{ds.path.name} has no rows."))
        return Evaluation(decide(findings), findings, mapping)

    # Values a role's type can't hold: a required role refuses, an optional one is dropped.
    # (Codes stored as floats are fine if every value is whole: green 2019 stores its payment codes as DOUBLE.)
    src = lambda role: source_sql(ds.columns, mapping[role])  # noqa: E731
    checked = {r: c for r, c in mapping.items() if contract.roles[r].type in BAD_VALUES}
    if checked:
        sql = ", ".join(f"count(*) FILTER (WHERE {BAD_VALUES[contract.roles[r].type][0].format(c=src(r))})"
                        for r, c in checked.items())
        for (role, col), bad in zip(checked.items(), con.execute(f"SELECT {sql} FROM v").fetchone()):
            if not bad:
                continue
            kind, expected = contract.roles[role].type, BAD_VALUES[contract.roles[role].type][1]
            if contract.roles[role].required:
                findings.append(Finding("role_wrong_type" if kind == "code" else "role_bad_values", "refuse_failed",
                                        f"Column {col!r} for role {role!r} has {bad:,} values that are not {expected}."))
            else:
                del mapping[role]
                findings.append(Finding("optional_role_unusable", "note",
                                        f"Column {col!r} for optional role {role!r} has {bad:,} values that are not "
                                        f"{expected}; rules skipped: {skipped_rules(contract, role)}.", details={"role": role}))
    if refused(findings):
        return Evaluation(decide(findings), findings, mapping)

    # Canonical views: one column per role, money in integer cents.
    select = ", ".join(f"{CANONICAL[contract.roles[r].type].format(src(r))} AS {r}" for r in mapping)
    con.execute(f"CREATE VIEW scope_all AS SELECT {select} FROM v")

    pr = contract.period_role
    found = find_period(con, src(pr))
    if found is None:
        findings.append(Finding("no_usable_period", "refuse_absent", f"No row has a usable {pr}, or its busiest month is out of range; there is no period."))
        return Evaluation(decide(findings), findings, mapping)
    period = found.label
    findings.extend(_says_so(ds, contract, period))
    sql_globals = {
        "period_start": f"TIMESTAMP '{found.start:%Y-%m-%d}'",
        "period_end": f"TIMESTAMP '{found.end:%Y-%m-%d}'",
    } | {f"codes_{t}": ", ".join(str(c) for c in sorted(codes)) for t, codes in contract.codes.items()}
    non_null = "".join(f" AND {r} IS NOT NULL" for r in contract.require_non_null)
    con.execute(f"""CREATE VIEW scope AS SELECT * FROM scope_all
                    WHERE {pr} >= {sql_globals['period_start']} AND {pr} < {sql_globals['period_end']}{non_null}""")
    in_scope = con.execute("SELECT count(*) FROM scope").fetchone()[0]
    # Exclusions counted on v directly, not derived from `scope`, so the row check below means something.
    pc = f"CAST({src(pr)} AS TIMESTAMP)"
    in_period = f"{pc} >= {sql_globals['period_start']} AND {pc} < {sql_globals['period_end']}"
    null_amount = " OR ".join(f"{src(r)} IS NULL" for r in contract.require_non_null)
    outside, null_amounts = con.execute(
        f"SELECT count(*) FILTER (WHERE {pc} IS NULL OR NOT ({in_period})), "
        f"count(*) FILTER (WHERE {in_period} AND ({null_amount})) FROM v").fetchone()
    counts = {"file_rows": ds.n_rows, "in_scope": in_scope, "outside_period": outside, "null_amounts": null_amounts,
              "excluded": outside + null_amounts}

    checked = []
    for rule in contract.rules:
        missing = [r for r in rule.requires if r not in mapping]
        if missing:
            checked.append({"rule": rule.id, "title": rule.title, "value": None, "result": f"skipped (no {', '.join(missing)})"})
            continue
        found, values = _run_rule(con, rule, sql_globals, {"period": period})
        findings.extend(found)
        checked.append({"rule": rule.id, "title": rule.title, "value": _measured(values),
                        "result": _worst(found) or "pass"})
    findings.extend(_unconfirmed(contract, mapping))

    table = None
    if not refused(findings):
        table = recompute(con, contract)
        findings.extend(reconcile(con, contract, table, counts))
        table = None if refused(findings) else withhold(table, contract, findings)
    return Evaluation(decide(findings), findings, mapping, period, sql_globals, counts, table, checked)


def _worst(found: list[Finding]) -> str | None:
    order = ["refuse_absent", "refuse_failed", "withhold", "flag", "note"]
    return min((f.outcome for f in found), key=order.index, default=None)


def _measured(values: list[Any]) -> Any:
    """The value a rule measured, for the record. A rule that lists offending rows reports how many."""
    values = [v for v in values if v is not None]
    if len(values) > 1:
        return f"{len(values)} rows"
    return float(f"{float(values[0]):.4g}") if values else "no rows"


def _unconfirmed(contract: Contract, mapping: dict[str, str]) -> list[Finding]:
    """A required role whose confirming rules can't run on this file (they need a role it lacks) is used
    unconfirmed: say so as a flag. (When agents identified the column, this refuses earlier instead.)"""
    by_id = {r.id: r for r in contract.rules}
    out = []
    for role in contract.roles.values():
        blind = [rid for rid in role.confirmed_by if not all(r in mapping for r in by_id[rid].requires)]
        if role.name in mapping and blind:
            lacking = sorted({r for rid in blind for r in by_id[rid].requires if r not in mapping})
            out.append(Finding("role_unconfirmed", "flag",
                               f"Nothing confirms that {mapping[role.name]!r} plays {role.name!r}: the rules that would "
                               f"({', '.join(blind)}) need {', '.join(lacking)}, which this file lacks.",
                               action=f"Treat the split by {role.name} as unconfirmed.", cells="all"))
    return out


def evaluate(path: str | Path, contract: Contract) -> Evaluation:
    path = Path(path)
    mapping, findings = screen(path, contract)
    if refused(findings):
        return Evaluation(decide(findings), findings, mapping)
    try:
        ds = load(path)
    except LoadError as e:
        findings.append(Finding(f"file_{e.code}", "refuse_failed", str(e)))
        return Evaluation(decide(findings), findings, mapping)
    return check(ds, contract, mapping, findings)


def _says_so(ds: Dataset, contract: Contract, period: str) -> list[Finding]:
    """Tell the reader when the file isn't what the system was built against."""
    out = []
    names = {c.lower() for c in ds.columns}
    known = [name for name, cols in contract.layouts.items() if set(cols) <= names]
    if known:
        out.append(Finding("layout", "note", f"Recognised layout: {', '.join(known)}."))
    else:
        out.append(Finding("layout", "note", f"Not the layout the thresholds were calibrated on ({', '.join(contract.layouts)}); "
                                             "every check still ran on it."))
    named = re.findall(r"(?<!\d)(\d{4})-(\d{2})(?!\d)", ds.path.stem)
    if named and f"{named[-1][0]}-{named[-1][1]}" != period:
        said = f"{named[-1][0]}-{named[-1][1]}"
        acts = contract.filename_month == "flag"
        out.append(Finding("filename_month", contract.filename_month,
                           f"The file name says {said}, but most rows are in {period}; the numbers are for {period}.",
                           action=f"Label these numbers {period}, not {said}, and check the file is the one intended." if acts else None,
                           cells="all" if acts else None))
    return out


def _run_rule(con, rule: Rule, sql_globals: dict, msg_globals: dict) -> tuple[list[Finding], list[Any]]:
    """The rule's findings, and every value it measured (kept for the record even when it passes)."""
    try:
        cur = con.execute(rule.render_sql(sql_globals))
        names = [d[0] for d in cur.description]
        rows = [dict(zip(names, row)) for row in cur.fetchall()]
    except duckdb.Error as e:
        # A rule we can't evaluate means we can't prove the answer.
        return [Finding(rule.id, "refuse_failed", f"Rule {rule.id!r} could not be evaluated: {e}")], []

    findings = []
    for row in rows:
        if row.get("value") is None:
            continue
        band = next((b for b in rule.bands if b.matches(float(row["value"]))), None)
        if band is None:
            continue
        acts = band.outcome in ("flag", "withhold")
        cells = None
        if acts:
            cells = rule.cells if rule.cells == "all" else {d: _as_list(row.get(d)) for d in rule.cells}
        findings.append(Finding(rule.id, band.outcome, _format(rule, row, msg_globals),
                                action=rule.action if acts else None, cells=cells, details=row))
    return findings, [row.get("value") for row in rows]


def _format(rule: Rule, row: dict, msg_globals: dict) -> str:
    try:
        return rule.message.format_map({**msg_globals, **rule.params, **row})
    except (KeyError, ValueError, TypeError) as e:
        # Never lose a finding to a template mistake; show the raw values instead.
        return f"{rule.title}: {row} (message template error: {e!r})"


def recompute(con, contract: Contract) -> list[dict[str, Any]]:
    """The fixed-code recompute: the contract's output over `scope`."""
    dims = ", ".join(f"{d.expr} AS {d.name}" for d in contract.dimensions)
    metrics = ", ".join(f"{m.expr} AS {m.name}" for m in contract.metrics)
    order = ", ".join(f"{d.name} NULLS LAST" for d in contract.dimensions)
    cur = con.execute(f"SELECT {dims}, {metrics} FROM scope GROUP BY ALL ORDER BY {order}")
    names = [d[0] for d in cur.description]
    return [dict(zip(names, row)) for row in cur.fetchall()]


def reconcile(con, contract: Contract, table: list[dict[str, Any]], counts: dict[str, int]) -> list[Finding]:
    """Invariants the recompute must meet on every run, whatever the definition says:
    every row accounted for, one row per cell, and cells adding up to ungrouped totals."""
    out = []
    accounted = counts["in_scope"] + counts["outside_period"] + counts["null_amounts"]
    if accounted != counts["file_rows"]:
        out.append(Finding("reconciliation_break", "refuse_failed",
                           f"Rows don't add up: {counts['in_scope']:,} in scope + {counts['outside_period']:,} outside the "
                           f"period + {counts['null_amounts']:,} null amounts = {accounted:,}, but the file has {counts['file_rows']:,}."))
    dims = [d.name for d in contract.dimensions]
    keys = [tuple(r[d] for d in dims) for r in table]
    if len(set(keys)) != len(keys):
        out.append(Finding("duplicate_group", "refuse_failed",
                           f"The recompute has {len(keys) - len(set(keys))} repeated cells; each cell must appear once."))
    metrics = [m.name for m in contract.metrics]
    totals = con.execute("SELECT " + ", ".join(m.expr for m in contract.metrics) + " FROM scope").fetchone()
    for name, total in zip(metrics, totals):
        summed = sum(r[name] or 0 for r in table)
        if summed != (total or 0):
            out.append(Finding("reconciliation_break", "refuse_failed",
                               f"Cells of {name} sum to {summed:,}, but the ungrouped total is {total or 0:,}."))
    return out


def withhold(table: list[dict[str, Any]], contract: Contract, findings: list[Finding]) -> list[dict[str, Any]]:
    """Null the metrics a withhold finding names, in the cells it names."""
    withhold = {r.id: r.withhold for r in contract.rules}
    for f in findings:
        if f.outcome == "withhold":
            for row in table:
                if all(row[d] in values for d, values in f.cells.items()):
                    for metric in withhold[f.rule_id]:
                        row[metric] = None
                    row.setdefault("withheld_by", []).append(f.rule_id)
    return table


def _as_list(v) -> list:
    return list(v) if isinstance(v, (list, tuple)) else [v]


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Run the contract's deterministic checks on one file.")
    p.add_argument("file")
    p.add_argument("--table", action="store_true", help="include the reference table")
    p.add_argument("--contract", default=str(DEFAULT_CONTRACT), help="contract file (default: contract/revenue.toml)")
    args = p.parse_args(argv)
    try:
        ev = evaluate(args.file, load_contract(args.contract))
    except Exception as e:  # an engine error is a refusal with a reason, not a traceback
        findings = [Finding("internal_error", "refuse_failed", f"{type(e).__name__}: {str(e)[:300]}")]
        ev = Evaluation(decide(findings), findings)
    out = asdict(ev)
    if not args.table:
        out["table"] = f"{len(ev.table)} rows" if ev.table is not None else None
    json.dump(out, sys.stdout, indent=2, default=str)
    print()
    return EXIT_CODES[ev.verdict]


if __name__ == "__main__":
    sys.exit(main())
