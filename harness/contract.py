"""Load and validate a contract (contract/*.toml).

A contract is everything domain-specific: the question, what a row must be, the roles and their
meanings, code tables, the definition, the output, and the rules. The engine knows none of it.
This module only checks the file is well-formed, so a bad edit fails at load time.
"""

from __future__ import annotations

import hashlib
import operator
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from string import Template
from typing import Any

DEFAULT_CONTRACT = Path(__file__).resolve().parents[1] / "contract" / "revenue.toml"

OUTCOMES = ("note", "flag", "withhold", "refuse_failed", "refuse_absent")
ROLE_TYPES = ("timestamp", "code", "money")
DIMENSION_TYPES = ("date", "code")
METRIC_TYPES = ("count", "money")
SQL_GLOBALS = frozenset({"period_start", "period_end"})  # plus codes_<table> for each [codes.<table>]
_OPS = {
    "<": operator.lt,
    "<=": operator.le,
    ">": operator.gt,
    ">=": operator.ge,
    "always": lambda value, at: True,
}


class ContractError(ValueError):
    """The contract file is malformed."""


def _check(condition: bool, message: str) -> None:
    if not condition:
        raise ContractError(message)


@dataclass(frozen=True)
class Role:
    name: str
    aliases: tuple[str, ...]  # lower-case; never shown to agents
    type: str
    required: bool
    meaning: str
    confirmed_by: tuple[str, ...] = ()  # rules that judge an agent-identified column for this role


@dataclass(frozen=True)
class Band:
    op: str
    at: float | None
    outcome: str

    def matches(self, value: float) -> bool:
        return _OPS[self.op](value, self.at)


@dataclass(frozen=True)
class Rule:
    id: str
    title: str
    sql: str
    bands: tuple[Band, ...]
    message: str
    params: dict[str, Any] = field(default_factory=dict)
    requires: tuple[str, ...] = ()
    cells: tuple[str, ...] | str | None = None  # output dimensions, or "all"
    action: str | None = None
    withhold: tuple[str, ...] = ()

    def render_sql(self, sql_globals: dict[str, str]) -> str:
        return Template(self.sql).substitute({**sql_globals, **{k: str(v) for k, v in self.params.items()}})


@dataclass(frozen=True)
class Column:
    name: str
    expr: str
    type: str  # dimensions: date | code; metrics: count | money (integer cents)
    labels: str | None = None  # a code dimension's [codes.<table>]

    @property
    def shown_as(self) -> str:
        """Output-file name: money metrics are shown in currency units, without the _cents suffix."""
        return self.name.removesuffix("_cents") if self.type == "money" else self.name


@dataclass(frozen=True)
class Contract:
    version: str
    question: str
    subject: str  # what each row must be; agents answer cannot_answer otherwise
    period_role: str
    require_non_null: tuple[str, ...]
    roles: dict[str, Role]
    codes: dict[str, dict[int, str]]  # [codes.<table>]: code -> label
    definition: tuple[str, ...]
    dimensions: tuple[Column, ...]
    metrics: tuple[Column, ...]
    rules: tuple[Rule, ...]
    sha256: str
    filename_month: str = "note"  # outcome when a YYYY-MM in the file name isn't the data's month
    layouts: dict[str, tuple[str, ...]] = field(default_factory=dict)  # layout name -> its columns (lower-case)
    timezone: str | None = None  # the zone timestamps are recorded in, for converting zoned or epoch values


def load_contract(path: str | Path = DEFAULT_CONTRACT) -> Contract:
    raw = Path(path).read_bytes()
    return parse_contract(raw.decode(), sha256=hashlib.sha256(raw).hexdigest())


def parse_contract(text: str, sha256: str | None = None) -> Contract:
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as e:
        raise ContractError(f"not valid TOML: {e}") from e
    sha256 = sha256 or hashlib.sha256(text.encode()).hexdigest()

    roles = _parse_roles(data.get("roles", {}))
    period_role = data.get("period", {}).get("role")
    _check(period_role in roles, f"[period].role {period_role!r} is not a role")
    _check(roles[period_role].type == "timestamp", "[period].role must be a timestamp role")
    _check(roles[period_role].required, "[period].role must be required")
    filename_month = data["period"].get("filename_month", "note")
    _check(filename_month in ("note", "flag"), "[period].filename_month must be note or flag")
    layouts = {str(k): tuple(str(c).lower() for c in v) for k, v in data.get("layouts", {}).items()}
    _check(bool(data.get("subject")), "subject is empty: say what one row must be")
    require_non_null = tuple(data.get("population", {}).get("require_non_null", ()))
    for name in require_non_null:
        _check(name in roles and roles[name].required, f"[population] {name!r} must be a required role")

    codes = {}
    for table, entries in data.get("codes", {}).items():
        _check(bool(entries), f"[codes.{table}] is empty")
        try:
            codes[table] = {int(k): str(v) for k, v in entries.items()}
        except ValueError as e:
            raise ContractError(f"[codes.{table}] keys must be integers: {e}") from e

    definition = tuple(data.get("definition", {}).get("text", ()))
    _check(bool(definition), "[definition].text is empty")

    output = data.get("output", {})
    dimensions = _parse_columns(output.get("dimensions", []), "output.dimensions", DIMENSION_TYPES)
    metrics = _parse_columns(output.get("metrics", []), "output.metrics", METRIC_TYPES)
    names = [c.name for c in (*dimensions, *metrics)]
    _check(len(names) == len(set(names)), "output dimension and metric names must be unique")
    for d in dimensions:
        _check(d.labels is None or d.labels in codes, f"dimension {d.name!r}: labels names no [codes] table")

    sql_globals = SQL_GLOBALS | {f"codes_{t}" for t in codes}
    rules = tuple(_parse_rule(r, roles, {d.name for d in dimensions}, {m.name for m in metrics}, sql_globals)
                  for r in data.get("rules", []))
    ids = [r.id for r in rules]
    _check(len(ids) == len(set(ids)), "rule ids must be unique")
    for role in roles.values():
        for rid in role.confirmed_by:
            _check(rid in ids, f"role {role.name!r}: confirmed_by names unknown rule {rid!r}")

    return Contract(
        version=str(data.get("version", "")),
        question=str(data.get("question", "")),
        subject=str(data["subject"]),
        period_role=period_role,
        require_non_null=require_non_null,
        roles=roles,
        codes=codes,
        definition=definition,
        dimensions=dimensions,
        metrics=metrics,
        rules=rules,
        sha256=sha256,
        filename_month=filename_month,
        layouts=layouts,
        timezone=data["period"].get("timezone"),
    )


def _parse_roles(spec: dict) -> dict[str, Role]:
    _check(bool(spec), "[roles] is empty")
    roles, seen = {}, {}
    for name, r in spec.items():
        aliases = tuple(a.lower() for a in r.get("aliases", ()))
        _check(bool(aliases), f"role {name!r} has no aliases")
        _check(r.get("type") in ROLE_TYPES, f"role {name!r}: type must be one of {ROLE_TYPES}")
        for a in aliases:
            _check(a not in seen, f"alias {a!r} is used by both {seen.get(a)!r} and {name!r}")
            seen[a] = name
        _check(bool(r.get("meaning")), f"role {name!r} has no meaning (agents are told the meaning, not the aliases)")
        roles[name] = Role(name, aliases, r["type"], bool(r.get("required", False)), r["meaning"],
                           tuple(r.get("confirmed_by", ())))
    return roles


def _parse_columns(spec: list, where: str, types: tuple[str, ...]) -> tuple[Column, ...]:
    _check(bool(spec), f"[{where}] is empty")
    for c in spec:
        _check({"name", "expr"} <= c.keys(), f"[{where}] entries need name and expr")
        _check(c.get("type") in types, f"[{where}] {c.get('name')!r}: type must be one of {types}")
    return tuple(Column(c["name"], c["expr"], c["type"], c.get("labels")) for c in spec)


def _parse_rule(r: dict, roles: dict[str, Role], dims: set[str], metrics: set[str], sql_globals: set[str]) -> Rule:
    rid = r.get("id", "?")
    for key in ("id", "title", "sql", "bands", "message"):
        _check(key in r, f"rule {rid!r}: missing {key!r}")

    bands = []
    for b in r["bands"]:
        _check(b.get("op") in _OPS, f"rule {rid!r}: band op must be one of {list(_OPS)}")
        _check(b.get("outcome") in OUTCOMES, f"rule {rid!r}: band outcome must be one of {OUTCOMES}")
        _check(b["op"] == "always" or isinstance(b.get("at"), (int, float)), f"rule {rid!r}: band needs a numeric 'at'")
        bands.append(Band(b["op"], b.get("at"), b["outcome"]))
    outcomes = {b.outcome for b in bands}

    params = dict(r.get("params", {}))
    unknown = set(Template(r["sql"]).get_identifiers()) - sql_globals - params.keys()
    _check(not unknown, f"rule {rid!r}: SQL placeholders without a value: {sorted(unknown)}")

    requires = tuple(r.get("requires", ()))
    for role in requires:
        _check(role in roles, f"rule {rid!r}: requires unknown role {role!r}")

    cells = r.get("cells")
    if isinstance(cells, list):
        cells = tuple(cells)
        _check(set(cells) <= dims, f"rule {rid!r}: cells must be output dimensions {sorted(dims)}")
    else:
        _check(cells in (None, "all"), f"rule {rid!r}: cells must be a list of dimensions or 'all'")

    # A flag must name the affected cells and tell the reader what to do; otherwise it is a note.
    if outcomes & {"flag", "withhold"}:
        _check(cells is not None, f"rule {rid!r}: a rule that can flag must name its cells")
        _check(bool(r.get("action")), f"rule {rid!r}: a rule that can flag must give the reader an action")

    withhold = tuple(r.get("withhold", ()))
    if "withhold" in outcomes:
        _check(bool(withhold) and set(withhold) <= metrics, f"rule {rid!r}: withhold must list output metrics")
        _check(isinstance(cells, tuple), f"rule {rid!r}: withhold needs cells as dimensions, not 'all'")

    return Rule(
        id=rid, title=r["title"], sql=r["sql"], bands=tuple(bands), message=r["message"],
        params=params, requires=requires, cells=cells, action=r.get("action"), withhold=withhold,
    )
