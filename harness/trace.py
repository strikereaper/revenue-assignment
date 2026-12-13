"""Evidence registry and hash-chained trace.

Evidence: every query result an agent or the code relies on, stored under an ID that is
the same for the same query on the same file. Numbers in the output come only from here.

Trace: one JSON line per event. Each line carries the hash of the line before it, so an
edited or deleted line breaks the chain and `verify()` says where.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

GENESIS = "0" * 64


def _sha(obj: Any) -> str:
    return hashlib.sha256(json.dumps(obj, sort_keys=True, default=str).encode()).hexdigest()


@dataclass
class Evidence:
    id: str
    kind: str  # sql | profile
    producer: str  # builder | checker | code
    query: str
    columns: list[str]
    rows: list[list[Any]]
    result_sha: str  # over a canonical form: same table, same hash, however the query was written


class EvidenceStore:
    def __init__(self, file_sha: str, out_dir: Path | None = None):
        self.file_sha = file_sha
        self.out_dir = out_dir
        self._items: dict[str, Evidence] = {}
        if out_dir:
            out_dir.mkdir(parents=True, exist_ok=True)

    def add(self, kind: str, producer: str, query: str, columns: list[str], rows: list) -> Evidence:
        eid = "EV-" + _sha([kind, producer, query, self.file_sha])[:12]
        rows = [list(r) for r in rows]
        canonical = [columns, sorted(json.dumps(r, default=str) for r in rows)]
        ev = Evidence(eid, kind, producer, query, columns, rows, _sha(canonical))
        self._items[eid] = ev
        if self.out_dir:
            (self.out_dir / f"{eid}.json").write_text(json.dumps(asdict(ev), default=str))
        return ev

    def get(self, eid: str) -> Evidence:
        return self._items[eid]

    def __contains__(self, eid: str) -> bool:
        return eid in self._items


class Trace:
    def __init__(self, path: Path | None = None):
        self.path = path
        self.events: list[dict] = []
        self._prev = GENESIS
        if path:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("")

    def event(self, stage: str, type: str, **data: Any) -> dict:
        record = {"seq": len(self.events), "stage": stage, "type": type, **data, "prev_sha": self._prev}
        record = json.loads(json.dumps(record, default=str))  # freeze to what is written
        record["sha"] = _sha(record)
        self._prev = record["sha"]
        self.events.append(record)
        if self.path:
            with self.path.open("a") as f:
                f.write(json.dumps(record, sort_keys=True) + "\n")
        return record

    @property
    def head(self) -> str:
        return self._prev


def verify(path: Path, expected_head: str | None = None) -> str:
    """Re-hash the chain. Returns the head hash; raises ValueError at the first broken line,
    or if the chain ends before `expected_head` (the head recorded in run.json)."""
    prev = GENESIS
    for n, line in enumerate(path.read_text().splitlines()):
        record = json.loads(line)
        sha = record.pop("sha")
        if record.get("prev_sha") != prev or _sha(record) != sha:
            raise ValueError(f"trace broken at line {n + 1} (seq {record.get('seq')})")
        prev = sha
    if expected_head is not None and prev != expected_head:
        raise ValueError("trace ends early or was replaced: its last hash is not the one recorded in run.json")
    return prev


def verify_run(run_dir: Path) -> str:
    """`uv run python -m harness.trace runs/<id>`: check a run folder's trace against its run.json."""
    head = json.loads((run_dir / "run.json").read_text())["trace_head"]
    return verify(run_dir / "trace.jsonl", head)


if __name__ == "__main__":
    import sys
    try:
        print("trace ok, head", verify_run(Path(sys.argv[1])))
    except (ValueError, OSError, KeyError) as e:
        print("trace NOT ok:", e)
        sys.exit(20)
