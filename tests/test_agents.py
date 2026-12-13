"""The loop and submission validation, driven by a scripted stub LLM (no network)."""

import json
from types import SimpleNamespace

import duckdb
import pytest

from harness.agent_loop import Budget, run_loop
from harness.contract import load_contract
from harness.data import load
from harness.tools import Accepted, make_tools
from harness.trace import EvidenceStore, Trace

CONTRACT = load_contract()
RESULT_SQL = """SELECT CAST(tpep_pickup_datetime AS DATE) AS d, payment_type AS p, count(tpep_dropoff_datetime) AS n,
  sum(to_cents(fare_amount)) AS f, sum(to_cents(total_amount)) AS g,
  count(*) FILTER (WHERE total_amount < 0) AS r, coalesce(sum(to_cents(total_amount)) FILTER (WHERE total_amount < 0), 0) AS rc
FROM v GROUP BY ALL"""
RESULT_COLUMNS = {"d": "pickup_date", "p": "payment_type", "n": "trips", "f": "fare_revenue_cents",
                  "g": "gross_cents", "r": "reversals", "rc": "reversed_cents"}


class StubLLM:
    """Replays a script. Each entry is a function of the messages so far, returning tool calls or text."""
    spec = SimpleNamespace(model="stub")

    def __init__(self, script):
        self.script = list(script)

    def chat(self, messages, tools):
        step = self.script.pop(0) if self.script else (lambda m: "done")
        out = step(messages)
        usage = {"prompt_tokens": 10, "completion_tokens": 10, "provider": "stub", "finish_reason": "stop"}
        if isinstance(out, str):
            return {"role": "assistant", "content": out}, usage
        calls = [{"id": f"c{i}", "type": "function", "function": {"name": n, "arguments": json.dumps(a)}}
                 for i, (n, a) in enumerate(out)]
        return {"role": "assistant", "content": "", "tool_calls": calls}, usage


def last_evidence(messages):
    tool = next(m for m in reversed(messages) if m["role"] == "tool")  # the loop may add a note after it
    return json.loads(tool["content"])["evidence_id"]


def submission(messages, **override):
    eid = last_evidence(messages)
    sub = {"contract_sha": CONTRACT.sha256, "status": "ok",
           "mapping": {r: {"column": c, "evidence_ids": [eid]} for r, c in
                       {"pickup_at": "tpep_pickup_datetime", "dropoff_at": "tpep_dropoff_datetime",
                        "payment_type": "payment_type", "fare": "fare_amount", "gross": "total_amount"}.items()},
           "result_evidence_id": eid, "result_columns": RESULT_COLUMNS}
    return [("submit", {**sub, **override})]


@pytest.fixture
def env(tmp_path):
    path = tmp_path / "f.parquet"
    duckdb.execute(f"""COPY (SELECT TIMESTAMP '2026-01-01' + INTERVAL (i % 3) DAY AS tpep_pickup_datetime,
        tpep_pickup_datetime + INTERVAL 12 MINUTE AS tpep_dropoff_datetime,
        (1 + i % 2)::BIGINT AS payment_type, 10.0 AS fare_amount, CASE WHEN i = 0 THEN -14.0 ELSE 14.0 END AS total_amount
        FROM range(12) t(i)) TO '{path}' (FORMAT parquet)""")
    ds = load(path)
    store = EvidenceStore(ds.sha256)
    accepted: list[Accepted] = []
    tools = make_tools("builder", ds, CONTRACT, store, {c: {"null_pct": 0} for c in ds.columns}, accepted)
    return SimpleNamespace(ds=ds, store=store, accepted=accepted, tools=tools, trace=Trace())


def run(env, script, budget=Budget()):
    return run_loop(StubLLM(script), "builder", "sys", "brief", env.tools, env.trace, budget)


def test_valid_submission_is_accepted_and_normalised(env):
    result = run(env, [lambda m: [("sql", {"query": RESULT_SQL})], submission])
    assert result.status == "submitted"
    table = env.accepted[0].table
    assert len(table) == 6 and table[("2026-01-01", 1)] == {
        "trips": 2, "fare_revenue_cents": 2000, "gross_cents": 0, "reversals": 1, "reversed_cents": -1400}


def test_bad_submission_is_returned_with_problems_then_fixed(env):
    result = run(env, [
        lambda m: [("sql", {"query": RESULT_SQL})],
        lambda m: submission(m, contract_sha="wrong"),
        lambda m: submission([m[-3]]),  # resubmit correctly, citing the sql result
    ])
    errors = [c["error"] for c in result.calls if c["error"]]
    assert result.status == "submitted" and "contract_sha" in errors[0]


def test_numbers_must_come_from_own_evidence(env):
    result = run(env, [lambda m: [("submit", {"contract_sha": CONTRACT.sha256, "status": "ok",
                                              "result_evidence_id": "EV-made-up"})]] * 2,
                 Budget(max_steps=2))
    assert result.status == "budget" and not env.accepted
    assert "result_evidence_id" in result.calls[0]["error"]


def test_repeated_call_stops(env):
    result = run(env, [lambda m: [("sql", {"query": "SELECT 1"})]] * 10)
    assert result.status == "no_progress" and "repeated" in result.reason


def test_errors_in_a_row_stop(env):
    result = run(env, [lambda m, i=i: [("sql", {"query": f"DROP TABLE v{i}"})] for i in range(10)])
    assert result.status == "no_progress" and "errors in a row" in result.reason


def test_text_only_twice_stops(env):
    result = run(env, [lambda m: "thinking", lambda m: "still thinking"])
    assert result.status == "no_progress"


def test_step_budget(env):
    result = run(env, [lambda m, i=i: [("sql", {"query": f"SELECT {i}"})] for i in range(20)], Budget(max_steps=5))
    assert result.status == "budget" and result.steps == 5


def test_cannot_answer_needs_a_reason_backed_by_own_evidence(env):
    refuse = lambda reason: [("submit", {"contract_sha": CONTRACT.sha256, "status": "cannot_answer", "reason": reason})]  # noqa: E731
    result = run(env, [lambda m: [("submit", {"contract_sha": CONTRACT.sha256, "status": "cannot_answer"})],
                       lambda m: refuse("no payment column"),  # no evidence: refused by code
                       lambda m: [("sql", {"query": "SELECT count(*) FROM v"})],
                       lambda m: refuse(f"no payment column ({last_evidence(m)})")])
    errors = [c["error"] for c in result.calls if c["tool"] == "submit"]
    assert "needs a reason" in errors[0] and "must cite" in errors[1] and errors[2] is None
    assert result.status == "submitted" and env.accepted[0].status == "cannot_answer"


# --- Checker


def test_checker_context_holds_no_builder_data(env):
    from harness.checker import run_checker
    from harness.data import Period
    from datetime import datetime

    secret = "SELECT 'builder-secret' AS marker FROM v LIMIT 1"
    run(env, [lambda m: [("sql", {"query": secret})], lambda m: "x", lambda m: "y"])
    builder_ids = set(env.store._items)  # everything produced before the checker starts

    seen = []
    def spy(m):
        seen.append(json.dumps(m))
        return [("sql", {"query": RESULT_SQL})]
    stub = StubLLM([spy, lambda m: (seen.append(json.dumps(m)), submission(m))[1]])
    period = Period(datetime(2026, 1, 1), datetime(2026, 2, 1))
    result = run_checker(stub, env.ds, CONTRACT, period, {c: {"null_pct": 0} for c in env.ds.columns},
                         env.store, env.trace)
    assert result.accepted and result.accepted.status == "ok"
    context = " ".join(seen)
    assert "builder-secret" not in context and not any(eid in context for eid in builder_ids)


def test_checker_cannot_cite_builder_evidence(env):
    from harness.tools import validate
    from harness.agent_loop import ToolError

    run(env, [lambda m: [("sql", {"query": RESULT_SQL})], lambda m: "x", lambda m: "y"])
    builder_eid = next(iter(env.store._items))
    sub = submission([{"role": "tool", "content": json.dumps({"evidence_id": builder_eid})}])[0][1]
    with pytest.raises(ToolError, match="not evidence you produced"):
        validate(sub, "checker", env.ds, CONTRACT, env.store)


def test_audit_sees_builder_output_and_rejects_foreign_evidence(env):
    from harness.checker import run_audit
    from harness.data import Period
    from datetime import datetime

    run(env, [lambda m: [("sql", {"query": RESULT_SQL})], submission])
    table = env.accepted[0].table
    builder_eid = next(iter(env.store._items))
    period = Period(datetime(2026, 1, 1), datetime(2026, 2, 1))
    probe = "SELECT count(*) AS n, sum(trips) AS t FROM builder_output"

    def audit_submit(m, eids):
        return [("submit_audit", {"contract_sha": CONTRACT.sha256, "probes_run": eids, "objections": [
            {"cells": [], "claim": "probe shows the totals", "evidence_ids": eids}]})]

    audit = run_audit(StubLLM([
        lambda m: [("sql", {"query": probe})],
        lambda m: audit_submit(m, [builder_eid]),         # citing builder evidence: rejected
        lambda m: audit_submit(m, [last_evidence(m[:-2])]),  # citing its own probe: accepted
    ]), env.ds, CONTRACT, period, {c: {"null_pct": 0} for c in env.ds.columns}, env.store, env.trace, table)

    assert audit.submitted and len(audit.objections) == 1
    assert "own queries" in audit.loop.calls[1]["error"]
    probe_result = env.store.get(audit.probes_run[0]).rows
    assert probe_result == [[6, 12]]
    assert env.ds.con.execute("SELECT count(*) FROM duckdb_tables() WHERE table_name = 'builder_output'").fetchone()[0] == 0


def test_same_model_for_both_agents_is_refused():
    from harness.llm import ModelSpec, require_distinct
    with pytest.raises(RuntimeError, match="different models"):
        require_distinct(ModelSpec("m/x", None), ModelSpec("m/x", "p"))


def test_last_step_offers_only_submit(env):
    offered = []

    class Spy(StubLLM):
        def chat(self, messages, tools):
            offered.append([t["function"]["name"] for t in tools])
            return super().chat(messages, tools)

    script = [lambda m, i=i: [("sql", {"query": f"SELECT {i}"})] for i in range(2)]
    script += [lambda m: [("submit", {"contract_sha": CONTRACT.sha256, "status": "cannot_answer",
                                      "reason": f"out of steps ({last_evidence(m)})"})]]
    result = run_loop(Spy(script), "builder", "sys", "brief", env.tools, env.trace, Budget(max_steps=3, warn_at=2))
    assert offered[-1] == ["submit"] and offered[0] == ["profile", "sql", "submit"]
    assert result.status == "submitted"
