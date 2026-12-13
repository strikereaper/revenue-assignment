"""What code shares with any agent: the brief, the tools, and submission validation.

The brief is the contract as an agent sees it: roles by meaning (never the known column
names), codes, the definition in plain words, the period, the output columns, and the
column list of v. Agents never see the engine's mapping, findings, or each other.

Numbers in a submission are never typed by the agent: it cites the evidence ID of a
query result, and code re-runs that query and builds the table from it.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from .agent_loop import LoopResult, Tool, ToolError
from .contract import Contract
from .data import Dataset, Period, QueryError, run_select
from .trace import EvidenceStore

PREVIEW_ROWS = 10
MAX_PROFILE_COLUMNS = 30


@dataclass
class Accepted:
    """A validated submission."""
    status: str  # ok | cannot_answer
    reason: str | None
    mapping: dict[str, str]  # role -> source: a column of v, or a conversion expression over one
    result_evidence_id: str | None
    table: dict[tuple, dict[str, int]]  # one key per cell: dimension values in contract order (dates as ISO text)


@dataclass
class AgentRun:
    loop: LoopResult
    accepted: Accepted | None  # the validated submission, if any


def with_note(user: str, note: str | None) -> str:
    return user if not note else f"{user}\n\nRETRY: {note}"


def answer_roles(contract: Contract) -> list[str]:
    return [r.name for r in contract.roles.values() if r.required]


def optional_roles(contract: Contract) -> list[str]:
    return [r.name for r in contract.roles.values() if not r.required]


def used_roles(contract: Contract) -> list[str]:
    """Required roles the definition uses: an agent's result query must read their columns."""
    text = "\n".join(contract.definition)
    return [r for r in answer_roles(contract) if "{" + r + "}" in text]


def output_fields(contract: Contract) -> list[str]:
    return [c.name for c in (*contract.dimensions, *contract.metrics)]


def brief(contract: Contract, period: Period | None, ds: Dataset, column_profile: dict[str, dict]) -> str:
    """`period` is None when code could not name the period column: the agents then find the month too."""
    roles = answer_roles(contract)
    pr = f"<{contract.period_role}>"
    if period:
        subs = {"period": period.label, "period_start": f"{period.start:%Y-%m-%d %H:%M:%S}",
                "period_end": f"{period.end:%Y-%m-%d %H:%M:%S}"}
        period_line = (f"{period.label}, from {period.start:%Y-%m-%d %H:%M:%S} (inclusive) to "
                       f"{period.end:%Y-%m-%d %H:%M:%S} (exclusive).")
    else:
        subs = {"period": "the period", "period_start": "<first day of that month 00:00:00>",
                "period_end": "<first day of the next month 00:00:00>"}
        period_line = f"the calendar month holding the most non-null {pr} values. Find it with a query."
    subs = {r: f"<{r}>" for r in contract.roles} | subs
    definition = "\n".join(f"{i}. {line.format_map(subs)}" for i, line in enumerate(contract.definition, 1))
    role_lines = "\n".join(f"- <{r}> ({contract.roles[r].type}): {contract.roles[r].meaning}" for r in roles)
    optional_lines = "\n".join(f"- <{r}> ({contract.roles[r].type}): {contract.roles[r].meaning}"
                               for r in optional_roles(contract))
    codes = "\n".join(f"- {t}: " + ", ".join(f"{k} = {v}" for k, v in sorted(table.items()))
                      for t, table in contract.codes.items())
    zone = (f" Timestamps are local time in {contract.timezone}, without a zone: convert epoch numbers or zoned "
            f"values with timezone('{contract.timezone}', <value as TIMESTAMPTZ>).") if contract.timezone else ""
    columns = "\n".join(f"- {c} ({t}, {float(column_profile[c]['null_pct']):.1f}% null)" for c, t in ds.columns.items())
    return f"""TASK: {contract.question}

ROWS: each row of v must be {contract.subject}. If the rows of v are something else, submit status
"cannot_answer" and say what they are, citing your evidence; do not map another kind of data onto these roles.

PERIOD: {period_line}

ROLES. Work out which column of v plays each role, from the data, and cite evidence:
{role_lines}
Optional roles: map them too if a column plays them (they feed the data checks, not the answer):
{optional_lines}
TYPES: timestamp = a TIMESTAMP;{zone} code = a whole number (see CODES); money = an amount in currency units.
If the column playing a role does not already hold values of that type (for example text dates, or text
labels for codes), also give an `expression`: one DuckDB scalar expression over that column that converts each
value, NULL where a value can't be converted. Use the same conversion in your result query.

CODES:
{codes}

DEFINITION. Follow it exactly:
{definition}

OUTPUT: one row per ({", ".join(d.name for d in contract.dimensions)}), with exactly these result columns:
{", ".join(output_fields(contract))}

TABLE v: {ds.n_rows:,} rows. Columns:
{columns}

CONTRACT SHA: {contract.sha256}"""


def submission_schema(contract: Contract) -> dict:
    role_choice = {"type": "object", "properties": {
        "column": {"type": "string"},
        "expression": {"type": "string", "description": "Only if the column needs converting to the role's type: "
                       "a scalar SQL expression over the column (no SELECT, no comments, no ';')."},
        "evidence_ids": {"type": "array", "items": {"type": "string"}, "minItems": 1}},
        "required": ["column", "evidence_ids"]}
    return {"type": "object", "properties": {
        "contract_sha": {"type": "string"},
        "status": {"type": "string", "enum": ["ok", "cannot_answer"]},
        "reason": {"type": "string", "description": "Required when status is cannot_answer: why, citing the "
                   "evidence ID of at least one of your own profile or sql results that shows it."},
        "mapping": {"type": "object", "properties": {r: role_choice for r in contract.roles},
                    "description": "The column you chose for each required role (and any optional role you found), "
                                   "with the evidence IDs you relied on."},
        "result_evidence_id": {"type": "string", "description": "Evidence ID of the sql result holding the answer."},
        "result_columns": {"type": "object", "additionalProperties": {"type": "string"},
                           "description": f"Result column name -> output field, one of {output_fields(contract)}."},
    }, "required": ["contract_sha", "status"]}


def make_tools(agent: str, ds: Dataset, contract: Contract, store: EvidenceStore,
               column_profile: dict[str, dict], accepted: list[Accepted]) -> list[Tool]:
    """profile, sql, submit for one agent. A valid submit appends to `accepted`."""

    def profile_tool(args: dict) -> dict:
        cols = args.get("columns") or []
        unknown = [c for c in cols if c not in column_profile]
        if unknown or not cols or len(cols) > MAX_PROFILE_COLUMNS:
            raise ToolError(f"Give 1 to {MAX_PROFILE_COLUMNS} columns of v. Unknown: {unknown}. "
                            f"Columns: {list(column_profile)}")
        stats = {c: column_profile[c] for c in cols}
        ev = store.add("profile", agent, "profile: " + ", ".join(cols), ["column", "stats"],
                       [[c, json.dumps(s, default=str)] for c, s in stats.items()])
        return {"evidence_id": ev.id, "columns": stats}

    def sql_tool(args: dict) -> dict:
        query = (args.get("query") or "").strip()
        try:
            columns, rows = run_select(ds.con, query)
        except QueryError as e:
            raise ToolError(str(e)) from e
        ev = store.add("sql", agent, query, columns, rows)
        return {"evidence_id": ev.id, "row_count": len(rows), "columns": columns,
                "rows": [[_plain(v) for v in r] for r in rows[:PREVIEW_ROWS]],
                "truncated": len(rows) > PREVIEW_ROWS}

    def submit_tool(args: dict) -> dict:
        accepted.append(validate(args, agent, ds, contract, store))
        return {"accepted": True}

    return [
        Tool("profile", f"Statistics for up to {MAX_PROFILE_COLUMNS} columns of v: type, nulls, distinct values, range, "
             "quartiles, every value of low-cardinality columns, rows per month of timestamps.",
             {"type": "object", "properties": {"columns": {"type": "array", "items": {"type": "string"}}},
              "required": ["columns"]}, profile_tool),
        Tool("sql", "Run one read-only SELECT on table v (DuckDB SQL). Returns an evidence_id, the row count "
             f"and the first {PREVIEW_ROWS} rows. Results over 10,000 rows are rejected: aggregate first.",
             {"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]}, sql_tool),
        Tool("submit", "Submit your answer. Ends your work. Invalid submissions are returned with the problems.",
             submission_schema(contract), submit_tool, terminal=True),
    ]


def validate(sub: dict, agent: str, ds: Dataset, contract: Contract, store: EvidenceStore) -> Accepted:
    """Code checks a submission. Raises ToolError listing every problem, so the agent can fix them."""
    problems = []
    if sub.get("contract_sha") != contract.sha256:
        problems.append("contract_sha does not match the CONTRACT SHA in your brief.")
    status = sub.get("status")
    if status == "cannot_answer":
        reason = sub.get("reason") or ""
        cited = [e for e in re.findall(r"EV-[0-9a-f]{12}", reason) if e in store and store.get(e).producer == agent]
        if not reason:
            problems.append("cannot_answer needs a reason.")
        elif not cited:  # a refusal comes from the data too, not from the column list alone
            problems.append("cannot_answer must cite, in its reason, the evidence ID of at least one of your own "
                            "profile or sql results that shows why.")
        if problems:
            raise ToolError(" ".join(problems))
        return Accepted("cannot_answer", sub["reason"], {}, None, {})
    if status != "ok":
        raise ToolError("status must be 'ok' or 'cannot_answer'.")

    mapping = {}
    given = sub.get("mapping") or {}
    for role in [*answer_roles(contract), *(r for r in optional_roles(contract) if r in given)]:
        choice = given.get(role) or {}
        col, eids, expr = choice.get("column"), choice.get("evidence_ids") or [], choice.get("expression")
        if col not in ds.columns:
            problems.append(f"mapping.{role}.column {col!r} is not a column of v.")
            continue
        if expr and (problem := _expression_problem(ds, expr, col)):
            problems.append(f"mapping.{role}.expression: {problem}")
            continue
        if not eids:
            problems.append(f"mapping.{role} cites no evidence.")
        for eid in eids:
            if eid not in store or store.get(eid).producer != agent:
                problems.append(f"mapping.{role}: {eid} is not evidence you produced.")
            elif not _references(store.get(eid).query, col):
                problems.append(f"mapping.{role}: {eid} does not involve column {col!r}.")
        mapping[role] = expr.strip() if expr else col

    eid = sub.get("result_evidence_id")
    fields = output_fields(contract)
    result_cols = sub.get("result_columns") or {}
    if not eid or eid not in store or store.get(eid).producer != agent or store.get(eid).kind != "sql":
        problems.append("result_evidence_id must be the evidence ID of one of your sql results.")
    else:
        ev = store.get(eid)
        if sorted(result_cols.values()) != sorted(fields) or not set(result_cols) <= set(ev.columns):
            problems.append(f"result_columns must map columns of {eid} ({ev.columns}) to each of {fields} exactly once.")
        unused = [f"{r}={given[r]['column']!r}" for r in used_roles(contract)
                  if r in mapping and not _references(ev.query, given[r]["column"])]
        if unused:
            problems.append(f"Your result query does not use your own mapped columns: {', '.join(unused)}.")
    if problems:
        raise ToolError(" ".join(problems))

    # Reproduce: code re-runs the result query; the result must be identical.
    ev = store.get(eid)
    columns, rows = run_select(ds.con, ev.query)
    if store.add("sql", agent, ev.query, columns, rows).result_sha != ev.result_sha:
        raise ToolError(f"Re-running {eid} gave a different result; the query is not deterministic.")
    return Accepted("ok", None, mapping, eid, _normalise(ev.columns, ev.rows, result_cols, contract))


def _normalise(columns: list[str], rows: list, result_cols: dict[str, str], contract: Contract) -> dict:
    """Agent result -> {(dimension values, in contract order): {metric: int}}. Dates become ISO text,
    codes integers (a null code is its own cell); metrics are exact integers."""
    idx = {field: columns.index(col) for col, field in result_cols.items()}
    metrics = [m.name for m in contract.metrics]
    table: dict[tuple, dict[str, int]] = {}
    for r in rows:
        try:
            key = tuple(dim_value(d.type, r[idx[d.name]]) for d in contract.dimensions)
            values = {m: _as_int(r[idx[m]]) for m in metrics}
        except (TypeError, ValueError) as e:
            raise ToolError(f"Result row {r} does not fit the output (dates, integer codes, integer metrics): {e}")
        if key in table:
            raise ToolError(f"Result has two rows for {key}; group by {', '.join(d.name for d in contract.dimensions)}.")
        table[key] = values
    return table


def _expression_problem(ds: Dataset, expr: str, column: str) -> str | None:
    """An agent's conversion is run by code later, outside the SQL guard: it must be one scalar
    expression over v that reads its column and evaluates on every row."""
    if re.search(r"\bselect\b|;|--|/\*", expr, re.IGNORECASE):
        return "must be a single scalar expression: no SELECT, ';' or comments."
    if not _references(expr, column):
        return f"must read the column {column!r}."
    try:
        cols, _ = run_select(ds.con, f"SELECT ({expr}) AS x FROM v LIMIT 1")
        if cols != ["x"]:
            return "must be exactly one expression."
        run_select(ds.con, f"SELECT count(({expr})) FROM v")  # every row, so a value that fails shows now
    except QueryError as e:
        return str(e)
    return None


def _references(query: str, column: str) -> bool:
    if query.startswith("profile: "):
        return column in query[len("profile: "):].split(", ")
    return re.search(r'(?<![\w"])"?' + re.escape(column) + r'"?(?![\w"])', query, re.IGNORECASE) is not None


def dim_value(kind: str, v: Any) -> str | int | None:
    """A dimension value in comparable form: dates as ISO text, codes as integers, null kept."""
    if v is None:
        return None
    return _as_date(v) if kind == "date" else _as_int(v)


def _as_date(v: Any) -> str:
    if isinstance(v, datetime):
        return v.date().isoformat()
    if isinstance(v, date):
        return v.isoformat()
    return date.fromisoformat(str(v)[:10]).isoformat()


def _as_int(v: Any) -> int:
    """Exact whole numbers only: 1.7 is not code 1, and a null metric is not 0."""
    if v is None:
        raise ValueError("a metric is null; every metric must be a number (use coalesce where the definition says 0)")
    d = Decimal(str(v))
    if d != d.to_integral_value():
        raise ValueError(f"{v} is not a whole number (codes and cents are integers)")
    return int(d)


def _plain(v: Any) -> Any:
    return v if isinstance(v, (int, float, str, bool, type(None))) else str(v)
