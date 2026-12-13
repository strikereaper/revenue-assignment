import json

import duckdb
import pytest

from harness.data import QueryError, load, run_select
from harness.trace import EvidenceStore, Trace, verify


@pytest.fixture
def ds(tmp_path):
    path = tmp_path / "f.parquet"
    duckdb.execute(f"COPY (SELECT range AS a, range * 1.5 AS b FROM range(100)) TO '{path}' (FORMAT parquet)")
    return load(path)


# --- SQL guard


def test_select_runs(ds):
    cols, rows = run_select(ds.con, "SELECT count(*) AS n, sum(to_cents(b)) AS c FROM v")
    assert cols == ["n", "c"] and rows == [(100, 742500)]


@pytest.mark.parametrize("query, message", [
    ("DROP TABLE v", "Only SELECT"),
    ("SELECT 1; DROP TABLE v", "exactly one statement"),
    ("CREATE TABLE x AS SELECT 1", "Only SELECT"),
    ("SET enable_external_access = true", "Only SELECT"),
    ("SELEC 1", "does not parse"),
    ("SELECT nope FROM v", "nope"),
])
def test_guard_rejects(ds, query, message):
    with pytest.raises(QueryError, match=message):
        run_select(ds.con, query)
    assert run_select(ds.con, "SELECT count(*) FROM v")[1] == [(100,)]  # data untouched


def test_row_cap(ds):
    with pytest.raises(QueryError, match="aggregate first"):
        run_select(ds.con, "SELECT * FROM v", max_rows=10)


def test_timeout(ds):
    with pytest.raises(QueryError, match="longer than"):
        run_select(ds.con, "SELECT count(*) FROM range(10000000000)", timeout_s=0.2)


# --- Evidence and trace


def test_evidence_id_is_stable_and_result_hash_ignores_row_order():
    store = EvidenceStore("filehash")
    a = store.add("sql", "builder", "SELECT 1", ["x"], [(1,), (2,)])
    b = EvidenceStore("filehash").add("sql", "builder", "SELECT 1", ["x"], [(2,), (1,)])
    assert a.id == b.id and a.result_sha == b.result_sha
    assert store.add("sql", "checker", "SELECT 1", ["x"], [(1,), (2,)]).id != a.id


def test_trace_chain_detects_edits(tmp_path):
    path = tmp_path / "trace.jsonl"
    t = Trace(path)
    t.event("load", "start", file="x")
    t.event("build", "tool_call", tool="sql", evidence_id="EV-1")
    t.event("decide", "verdict", verdict="PASS")
    assert verify(path) == t.head

    lines = path.read_text().splitlines()
    record = json.loads(lines[1])
    record["evidence_id"] = "EV-forged"
    path.write_text("\n".join([lines[0], json.dumps(record), lines[2]]) + "\n")
    with pytest.raises(ValueError, match="line 2"):
        verify(path)
