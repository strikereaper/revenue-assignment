"""Findings and the verdict they add up to."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

VERDICTS = ("PASS", "FLAG", "REFUSED_FAILED", "REFUSED_ABSENT")


@dataclass
class Finding:
    rule_id: str
    outcome: str  # contract.OUTCOMES
    message: str
    action: str | None = None
    cells: dict[str, list] | str | None = None  # {dimension: [values]} or "all"
    details: dict[str, Any] = field(default_factory=dict)


EXIT_CODES = {"PASS": 0, "FLAG": 10, "REFUSED_FAILED": 20, "REFUSED_ABSENT": 20}


def decide(findings: list[Finding]) -> str:
    """Absent beats failed beats flag beats pass. Notes never change the verdict."""
    outcomes = {f.outcome for f in findings}
    if "refuse_absent" in outcomes:
        return "REFUSED_ABSENT"
    if "refuse_failed" in outcomes:
        return "REFUSED_FAILED"
    if outcomes & {"flag", "withhold"}:
        return "FLAG"
    return "PASS"


def refused(findings: list[Finding]) -> bool:
    return decide(findings).startswith("REFUSED")
