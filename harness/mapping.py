"""Screen: map contract roles to file columns by name and type, from the schema alone.

Runs before any data is copied, so a file that can't answer (FHV) is refused cheaply.
"""

from __future__ import annotations

from pathlib import Path

from .contract import Contract, Role
from .data import TIMESTAMP_TYPES, LoadError, is_numeric, raw_column_names, read_schema
from .decide import Finding


def screen(path: Path, contract: Contract) -> tuple[dict[str, str], list[Finding]]:
    """Returns (role -> column, findings)."""
    try:
        columns = read_schema(path)
        raw = raw_column_names(path)
    except LoadError as e:
        return {}, [Finding(f"file_{e.code}", "refuse_failed", str(e))]

    seen: dict[str, list[str]] = {}
    for name in raw:
        seen.setdefault(name.lower(), []).append(name)
    repeated = {k: v for k, v in seen.items() if len(v) > 1}

    mapping, missing, findings = {}, [], []
    for role in contract.roles.values():
        matches = [c for c in columns if c.lower() in role.aliases]
        clash = [n for k, names in repeated.items() if k in role.aliases for n in names]
        if clash:
            findings.append(Finding("role_ambiguous", "refuse_failed" if role.required else "note",
                                    f"The file has columns {clash} for role {role.name!r} (names repeated, "
                                    "ignoring case); choosing one would be a guess."))
            continue
        if not matches:
            if role.required:
                missing.append(role.name)
            else:
                findings.append(Finding("optional_role_absent", "note",
                                        f"No column for optional role {role.name!r}; rules skipped: {skipped_rules(contract, role.name)}.",
                                        details={"role": role.name}))
        elif len(matches) > 1:
            findings.append(Finding("role_ambiguous", "refuse_failed",
                                    f"Columns {matches} all match role {role.name!r}; choosing one would be a guess."))
        elif problem := type_problem(columns[matches[0]], role):
            if role.required:
                findings.append(Finding("role_wrong_type", "refuse_failed",
                                        f"Column {matches[0]!r} for role {role.name!r} {problem}.",
                                        details={"role": role.name, "column": matches[0]}))
            else:  # an optional role only feeds checks; losing it must not refuse the answer
                findings.append(Finding("optional_role_unusable", "note",
                                        f"Column {matches[0]!r} for optional role {role.name!r} {problem}; "
                                        f"rules skipped: {skipped_rules(contract, role.name)}.", details={"role": role.name}))
        else:
            mapping[role.name] = matches[0]
    others = [names for k, names in repeated.items() if not any(k in r.aliases for r in contract.roles.values())]
    if others:
        findings.append(Finding("repeated_column_names", "note",
                                f"Column names repeated (ignoring case), not used by any role: {others}."))
    if missing:
        findings.append(Finding("role_missing", "refuse_absent",
                                f"No column can play {missing}; the answer isn't in this file. "
                                f"Columns present: {sorted(columns)}.",
                                details={"missing_roles": missing, "columns": columns}))
    return mapping, findings


def skipped_rules(contract: Contract, role: str) -> list[str] | str:
    return [r.id for r in contract.rules if role in r.requires] or "none"


def type_problem(dtype: str, role: Role) -> str | None:
    ok = dtype in TIMESTAMP_TYPES if role.type == "timestamp" else is_numeric(dtype)
    return None if ok else f"has type {dtype}, expected {role.type}"
