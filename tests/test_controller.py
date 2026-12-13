"""The controller end to end on a synthetic file, with scripted stub models (no network)."""

import csv
import json

import duckdb
import pytest

from harness.controller import main, run_file
from harness.trace import verify
from tests.test_agents import CONTRACT, RESULT_SQL, StubLLM, last_evidence, submission
from tests.test_checks import CLEAN

WRONG_SQL = RESULT_SQL.replace("sum(to_cents(fare_amount)) AS f", "sum(to_cents(fare_amount)) + 1 AS f")
MODELS = {"builder": "stub-b", "checker": "stub-c"}


def answers(sql=RESULT_SQL):
    return [lambda m: [("sql", {"query": sql})], submission]


AUDIT_OK = [lambda m: [("submit_audit", {"contract_sha": CONTRACT.sha256, "objections": [], "probes_run": []})]]


class Refuse:
    """An LLM that must not be called."""
    def chat(self, messages, tools):
        raise AssertionError("no model should be called")


@pytest.fixture
def clean(tmp_path):
    path = tmp_path / "trips.parquet"
    duckdb.execute(f"COPY ({CLEAN}) TO '{path}' (FORMAT parquet)")
    return path


def go(path, tmp_path, builder, checker):
    llms = {"builder": builder if hasattr(builder, "chat") else StubLLM(builder),
            "checker": checker if hasattr(checker, "chat") else StubLLM(checker)}
    return run_file(path, tmp_path / "runs", llms, MODELS)


def outcomes(run):
    return {f.rule_id: f.outcome for f in run.findings}


def test_pass_writes_everything_and_answer_sha_repeats(clean, tmp_path):
    run, code = go(clean, tmp_path, answers(), answers() + AUDIT_OK)
    assert (run.verdict, code) == ("PASS", 0)
    rows = list(csv.DictReader((run.run_dir / "output.csv").open()))
    assert len(rows) == 62 and rows[0]["fare_revenue"] == "170.00" and rows[0]["payment_type_label"] == "Credit card"
    assert "# PASS" in (run.run_dir / "report.md").read_text()
    assert verify(run.run_dir / "trace.jsonl") == run.trace.head
    again, _ = go(clean, tmp_path, answers(), answers() + AUDIT_OK)
    assert again.run_dir != run.run_dir  # same second, separate folders
    first = json.loads((run.run_dir / "run.json").read_text())["answer_sha"]
    assert first == json.loads((again.run_dir / "run.json").read_text())["answer_sha"]


def test_builder_mismatch_is_retried_once_with_a_note_that_has_no_numbers(clean, tmp_path):
    builder = StubLLM(answers(WRONG_SQL) + answers())
    seen = []
    original = builder.chat
    builder.chat = lambda messages, tools: (seen.append(messages[1]["content"]), original(messages, tools))[1]
    run, code = go(clean, tmp_path, builder, answers() + AUDIT_OK)
    assert code == 0 and [a["problem"] for a in run.agents["builder"].attempts] == ["mismatch", None]
    note = seen[-1].split("RETRY:")[1]
    assert "differs from an independent recomputation" in note and not any(ch.isdigit() for ch in note)


def test_builder_wrong_twice_refuses_and_checker_never_runs(clean, tmp_path):
    run, code = go(clean, tmp_path, answers(WRONG_SQL) * 2, Refuse())
    assert (run.verdict, code) == ("REFUSED_FAILED", 20)
    assert outcomes(run)["builder_mismatch"] == "refuse_failed"
    assert not (run.run_dir / "output.csv").exists() and "checker" not in run.agents


def test_checker_wrong_twice_flags_the_cells(clean, tmp_path):
    run, code = go(clean, tmp_path, answers(), answers(WRONG_SQL) * 2)
    assert (run.verdict, code) == ("FLAG", 10)
    flag = next(f for f in run.findings if f.rule_id == "checker_disagrees")
    assert flag.action and len(flag.cells["pickup_date"]) == 31 and (run.run_dir / "output.csv").exists()


def test_checker_without_answer_refuses_as_transient(clean, tmp_path):
    run, code = go(clean, tmp_path, answers(), [lambda m: "thinking", lambda m: "still thinking"])
    assert code == 20 and outcomes(run)["checker_no_submission"] == "refuse_failed"
    assert json.loads((run.run_dir / "run.json").read_text())["transient"] is True


def test_mapping_disagreement_refuses_after_retry(clean, tmp_path):
    swapped = lambda m: [("submit", {**submission(m)[0][1], "mapping": {
        **submission(m)[0][1]["mapping"],
        "fare": {"column": "total_amount", "evidence_ids": submission(m)[0][1]["mapping"]["gross"]["evidence_ids"]}}})]
    run, code = go(clean, tmp_path, [answers()[0], swapped] * 2, Refuse())
    assert code == 20 and outcomes(run)["mapping_disagreement"] == "refuse_failed"


def test_file_refused_by_code_calls_no_model(tmp_path):
    # every trip has the same payment code: the rules refuse before any agent runs
    path = tmp_path / "defaulted.parquet"
    duckdb.execute(f"COPY ({CLEAN.replace('(1 + i % 2)::BIGINT', '1::BIGINT')}) TO '{path}' (FORMAT parquet)")
    run, code = go(path, tmp_path, Refuse(), Refuse())
    assert (run.verdict, code) == ("REFUSED_FAILED", 20) and outcomes(run)["one_code_dominates"] == "refuse_failed"
    assert (run.run_dir / "report.md").exists() and not run.agents


def test_engine_views_are_gone_before_agents_start(clean, tmp_path):
    peek = [lambda m: [("sql", {"query": "SELECT count(*) FROM trips"})]]
    run, _ = go(clean, tmp_path, peek + answers(), answers() + AUDIT_OK)
    errors = [c for c in json.loads(json.dumps(run.trace.events)) if c.get("tool") == "sql" and c.get("error")]
    assert errors and "trips" in errors[0]["error"]


def test_internal_error_still_writes_the_run_folder(clean, tmp_path):
    run, code = run_file(clean, tmp_path / "runs", {}, MODELS)  # no models: KeyError inside a stage
    assert code == 20 and outcomes(run)["internal_error"] == "refuse_failed"
    assert (run.run_dir / "run.json").exists() and verify(run.run_dir / "trace.jsonl")


def test_same_model_for_both_agents_exits_2(clean, monkeypatch):
    monkeypatch.setenv("BUILDER_MODEL", "x/y")
    monkeypatch.setenv("CHECKER_MODEL", "x/y")
    assert main([str(clean)]) == 2


# --- Adjudication fixes m3-m7


def test_closed_stdout_still_writes_the_run_folder(clean, tmp_path, monkeypatch):  # m5
    import builtins
    def broken(*a, **k):
        raise BrokenPipeError
    monkeypatch.setattr(builtins, "print", broken)
    run, code = go(clean, tmp_path, answers(), answers() + AUDIT_OK)
    assert code == 0 and (run.run_dir / "run.json").exists() and (run.run_dir / "report.md").exists()


def test_cut_trace_tail_is_detected_and_report_shows_period(clean, tmp_path):  # m6, m4
    from harness.trace import verify_run
    run, _ = go(clean, tmp_path, answers(), answers() + AUDIT_OK)
    assert verify_run(run.run_dir) == run.trace.head
    trace = run.run_dir / "trace.jsonl"
    trace.write_text("".join(trace.read_text().splitlines(keepends=True)[:-1]))
    with pytest.raises(ValueError, match="ends early"):
        verify_run(run.run_dir)
    assert "[2026-01-01 00:00:00, 2026-02-01 00:00:00)" in (run.run_dir / "report.md").read_text()


@pytest.mark.parametrize("old, new", [
    ("payment_type AS p", "payment_type + 0.7 AS p"),                     # 1.7 is not code 1
    ("coalesce(sum(to_cents(total_amount)) FILTER (WHERE total_amount < 0), 0)",
     "sum(to_cents(total_amount)) FILTER (WHERE total_amount < 0)"),       # null is not 0
])
def test_submission_values_must_be_exact(clean, tmp_path, old, new):  # m7
    assert old in RESULT_SQL
    run, code = go(clean, tmp_path, answers(RESULT_SQL.replace(old, new)) * 8, Refuse())
    assert code == 20 and run.agents["builder"].accepted is None


# --- Agent fallback: a required role with no column by name


RENAMED = CLEAN.replace("10.0 AS fare_amount", "10.0 AS meter_fare").replace("FROM range", ", 3.0 AS trip_distance FROM range")


def mapped(fare_col, sql_col=None):
    """An agent that maps fare to `fare_col` and computes the table from `sql_col` (default: the same)."""
    sql = RESULT_SQL.replace("fare_amount", sql_col or fare_col)
    def submit(m):
        sub = submission(m)[0][1]
        sub["mapping"]["fare"]["column"] = fare_col
        return [("submit", sub)]
    return [lambda m: [("sql", {"query": sql})], submit]


@pytest.fixture
def renamed(tmp_path):
    path = tmp_path / "trips.parquet"
    duckdb.execute(f"COPY ({RENAMED}) TO '{path}' (FORMAT parquet)")
    return path


def test_a_renamed_column_both_agents_find_is_a_note_not_a_flag(renamed, tmp_path):
    # an existing column under another name, confirmed by the rules, is not an irregularity
    run, code = go(renamed, tmp_path, mapped("meter_fare"), mapped("meter_fare") + AUDIT_OK)
    assert (run.verdict, code) == ("PASS", 0) and run.mapping["fare"] == "meter_fare"
    note = next(f for f in run.findings if f.rule_id == "roles_mapped_by_agents")
    assert note.outcome == "note" and "meter_fare" in note.message
    rows = list(csv.DictReader((run.run_dir / "output.csv").open()))
    assert len(rows) == 62 and rows[0]["fare_revenue"] == "170.00"
    assert [a["problem"] for a in run.agents["builder"].attempts] == [None]  # first run reused, not repeated


def test_agents_that_disagree_on_a_renamed_column_refuse(renamed, tmp_path):
    run, code = go(renamed, tmp_path, mapped("meter_fare"), mapped("trip_distance"))
    assert code == 20 and outcomes(run)["mapping_disagreement"] == "refuse_failed"


def test_a_wrong_column_both_agents_agree_on_is_caught_by_the_confirming_rules(renamed, tmp_path):
    run, code = go(renamed, tmp_path, mapped("trip_distance"), mapped("trip_distance"))
    assert code == 20 and outcomes(run)["fare_share_of_gross"] == "refuse_failed"  # 3.0 of 14.0 is no fare


def test_agents_that_find_nothing_leave_the_role_absent(renamed, tmp_path):
    nothing = [lambda m: [("sql", {"query": "SELECT count(*) FROM v"})],
               lambda m: [("submit", {"contract_sha": CONTRACT.sha256, "status": "cannot_answer",
                                      "reason": f"no column holds a meter fare ({last_evidence(m)})"})]]
    run, code = go(renamed, tmp_path, nothing, nothing)
    assert (run.verdict, code) == ("REFUSED_ABSENT", 20)


def test_a_role_whose_confirming_rules_cannot_run_is_not_accepted(tmp_path):
    # payment_type renamed and there is no tip column, so nothing can tell codes from passenger counts
    path = tmp_path / "trips.parquet"
    no_tip = CLEAN.replace("CASE WHEN i % 2 = 0 THEN 2.0 ELSE 0.0 END AS tip_amount", "1 AS t")
    duckdb.execute(f"COPY ({no_tip.replace('AS payment_type', 'AS pay_code')}) TO '{path}' (FORMAT parquet)")
    sql = RESULT_SQL.replace("payment_type AS p", "pay_code AS p")
    def submit(m):
        sub = submission(m)[0][1]
        sub["mapping"]["payment_type"]["column"] = "pay_code"
        return [("submit", sub)]
    agent = [lambda m: [("sql", {"query": sql})], submit]
    run, code = go(path, tmp_path, list(agent), list(agent))
    assert code == 20 and outcomes(run)["agent_mapping_unconfirmed"] == "refuse_failed"


def test_agents_try_however_many_roles_are_unnamed(tmp_path):
    # FHV-like: three of four roles have no column by name. The agents are asked; finding none, it stays absent.
    select = CLEAN.replace("AS fare_amount", "AS f1").replace("AS total_amount", "AS g1").replace("AS payment_type", "AS p1")
    path = tmp_path / "trips.parquet"
    duckdb.execute(f"COPY ({select}) TO '{path}' (FORMAT parquet)")
    nothing = [lambda m: [("sql", {"query": "SELECT count(*) FROM v"})],
               lambda m: [("submit", {"contract_sha": CONTRACT.sha256, "status": "cannot_answer",
                                      "reason": f"no payment code column ({last_evidence(m)})"})]]
    run, code = go(path, tmp_path, nothing, nothing)
    assert (run.verdict, code) == ("REFUSED_ABSENT", 20) and "builder and checker found none either" in run.findings[-1].message
    assert set(run.agents) == {"builder", "checker"}  # their work is on record even though the run stopped


TEXT_CODES = CLEAN.replace("(1 + i % 2)::BIGINT AS payment_type", "CASE i % 2 WHEN 0 THEN 'Credit' ELSE 'Cash' END AS payment_type")


def converted(expr):
    """An agent that maps payment_type with a conversion expression and uses it in its result query."""
    sql = RESULT_SQL.replace("payment_type AS p", f"({expr}) AS p")
    def submit(m):
        sub = submission(m)[0][1]
        sub["mapping"]["payment_type"]["expression"] = expr
        return [("submit", sub)]
    return [lambda m: [("sql", {"query": sql})], submit]


@pytest.fixture
def text_codes(tmp_path):
    path = tmp_path / "trips.parquet"
    duckdb.execute(f"COPY ({TEXT_CODES}) TO '{path}' (FORMAT parquet)")
    return path


def test_a_wrongly_typed_column_is_converted_when_both_agents_agree_on_every_row(text_codes, tmp_path):
    # different SQL, same value on every row: that is agreement
    b = converted("CASE payment_type WHEN 'Credit' THEN 1 WHEN 'Cash' THEN 2 END")
    k = converted("CASE upper(left(payment_type, 2)) WHEN 'CR' THEN 1 WHEN 'CA' THEN 2 END")
    run, code = go(text_codes, tmp_path, b, k + AUDIT_OK)
    assert (run.verdict, code) == ("FLAG", 10) and "CASE payment_type" in run.mapping["payment_type"]
    assert outcomes(run)["roles_mapped_by_agents"] == "flag"  # converted values: a shared mistake would pass
    rows = list(csv.DictReader((run.run_dir / "output.csv").open()))
    assert len(rows) == 62 and rows[0]["fare_revenue"] == "170.00" and rows[0]["payment_type_label"] == "Credit card"
    assert [a["problem"] for a in run.agents["checker"].attempts] == [None]


def test_conversions_that_differ_on_some_rows_refuse(text_codes, tmp_path):
    b = converted("CASE payment_type WHEN 'Credit' THEN 1 WHEN 'Cash' THEN 2 END")
    k = converted("CASE payment_type WHEN 'Credit' THEN 2 WHEN 'Cash' THEN 1 END")
    run, code = go(text_codes, tmp_path, b, k)
    assert code == 20 and outcomes(run)["mapping_disagreement"] == "refuse_failed"
    assert "different values on 1,000 rows" in run.findings[-1].message


def test_a_conversion_must_be_one_scalar_expression_over_its_column(text_codes):
    from harness.data import load
    from harness.tools import _expression_problem
    ds = load(text_codes)
    ok = "CASE payment_type WHEN 'Credit' THEN 1 END"
    assert _expression_problem(ds, ok, "payment_type") is None
    for bad in ["(SELECT 1) + length(payment_type)", "payment_type -- x", "1", "payment_type), (1",
                "CAST(payment_type AS INTEGER)"]:  # the last fails on 'Credit': caught on every row, now
        assert _expression_problem(ds, bad, "payment_type"), bad


def test_brief_without_a_known_period_asks_the_agent_to_find_it(clean):
    from harness.data import load
    from harness.tools import brief
    ds = load(clean)
    text = brief(CONTRACT, None, ds, {c: {"null_pct": 0} for c in ds.columns})
    assert "the calendar month holding the most non-null <pickup_at> values" in text
