from pathlib import Path

import duckdb
import pytest

from harness.contract import DEFAULT_CONTRACT, ContractError, load_contract, parse_contract
from harness.checks import evaluate
from harness.data import load

DATA = Path(__file__).resolve().parents[1] / "data"
CONTRACT = load_contract()

# A small clean yellow-like file: one month, every day, two payment types, fare 10 of gross 14.
CLEAN = """
SELECT TIMESTAMP '2026-01-01 08:00' + INTERVAL (i % 31) DAY + INTERVAL (i // 31) MINUTE AS tpep_pickup_datetime,
       TIMESTAMP '2026-01-01 08:12' + INTERVAL (i % 31) DAY + INTERVAL (i // 31) MINUTE AS tpep_dropoff_datetime,
       (1 + i % 2)::BIGINT AS payment_type,
       10.0 AS fare_amount,
       14.0 AS total_amount,
       CASE WHEN i % 2 = 0 THEN 2.0 ELSE 0.0 END AS tip_amount
FROM range(1000) t(i)
"""


def make_file(tmp_path: Path, select: str = CLEAN) -> Path:
    path = tmp_path / "trips.parquet"
    duckdb.execute(f"COPY ({select}) TO '{path}' (FORMAT parquet)")
    return path


def outcomes(ev) -> dict[str, str]:
    return {f.rule_id: f.outcome for f in ev.findings}


# --- Contract validation


def test_default_contract_loads():
    assert CONTRACT.rules and CONTRACT.sha256 == load_contract(DEFAULT_CONTRACT).sha256


def _contract_text() -> str:
    return DEFAULT_CONTRACT.read_text()


@pytest.mark.parametrize("old, new, error", [
    ('cells = "all"\naction = "Period totals', 'action = "Period totals', "must name its cells"),
    ('bands = [{ op = ">", at = 0, outcome = "flag" }]\ncells = ["pickup_date", "payment_type"]',
     'bands = [{ op = ">", at = 0, outcome = "withhold" }]\ncells = ["pickup_date", "payment_type"]',
     "withhold must list output metrics"),
    ("> ${max_dollars} * 100", "> ${missing_param} * 100", "placeholders without a value"),
    ('aliases = ["tip_amount"]', 'aliases = ["fare_amount"]', "is used by both"),
    ('{ op = "<", at = 0.80, outcome = "refuse_failed" }', '{ op = "<", at = 0.80, outcome = "maybe" }', "outcome must be"),
])
def test_contract_rejects_malformed_edits(old, new, error):
    text = _contract_text()
    assert old in text
    with pytest.raises(ContractError, match=error):
        parse_contract(text.replace(old, new, 1))


# --- Engine on synthetic files


def test_clean_file_passes(tmp_path):
    ev = evaluate(make_file(tmp_path), CONTRACT)
    assert ev.verdict == "PASS", ev.findings
    assert ev.counts == {"file_rows": 1000, "in_scope": 1000, "outside_period": 0, "null_amounts": 0, "excluded": 0}
    assert sum(r["trips"] for r in ev.table) == 1000


def test_changing_a_threshold_changes_the_verdict_without_code(tmp_path):
    # Fare is 71% of gross; tighten the contract's lower bound past it and the same file refuses.
    text = _contract_text().replace('{ op = "<", at = 0.50, outcome = "refuse_failed" }',
                                    '{ op = "<", at = 0.80, outcome = "refuse_failed" }')
    ev = evaluate(make_file(tmp_path), parse_contract(text))
    assert ev.verdict == "REFUSED_FAILED"
    assert outcomes(ev)["fare_share_of_gross"] == "refuse_failed"


def test_missing_file_refuses(tmp_path):
    ev = evaluate(tmp_path / "nope.parquet", CONTRACT)
    assert ev.verdict == "REFUSED_FAILED" and outcomes(ev) == {"file_unreadable": "refuse_failed"}


def test_empty_file_refuses(tmp_path):
    ev = evaluate(make_file(tmp_path, CLEAN + " LIMIT 0"), CONTRACT)
    assert ev.verdict == "REFUSED_FAILED" and outcomes(ev)["file_empty"] == "refuse_failed"


def test_missing_role_is_absent(tmp_path):
    ev = evaluate(make_file(tmp_path, CLEAN.replace("(1 + i % 2)::BIGINT AS payment_type,", "")), CONTRACT)
    assert ev.verdict == "REFUSED_ABSENT"


def test_two_columns_for_one_role_refuses(tmp_path):
    select = CLEAN.replace("AS tpep_pickup_datetime,", "AS tpep_pickup_datetime, TIMESTAMP '2026-01-02' AS pickup_datetime,")
    ev = evaluate(make_file(tmp_path, select), CONTRACT)
    assert outcomes(ev)["role_ambiguous"] == "refuse_failed"


def test_string_payment_codes_refuse(tmp_path):
    ev = evaluate(make_file(tmp_path, CLEAN.replace("(1 + i % 2)::BIGINT", "'CASH'")), CONTRACT)
    assert outcomes(ev)["role_wrong_type"] == "refuse_failed"


def test_whole_float_codes_are_accepted(tmp_path):
    # Green 2019 stores payment_type as DOUBLE.
    ev = evaluate(make_file(tmp_path, CLEAN.replace("(1 + i % 2)::BIGINT", "(1 + i % 2)::DOUBLE")), CONTRACT)
    assert ev.verdict == "PASS"


def test_fractional_float_codes_refuse(tmp_path):
    ev = evaluate(make_file(tmp_path, CLEAN.replace("(1 + i % 2)::BIGINT", "(1.5 + i % 2)::DOUBLE")), CONTRACT)
    assert outcomes(ev)["role_wrong_type"] == "refuse_failed"


def test_defaulted_payment_type_refuses(tmp_path):
    ev = evaluate(make_file(tmp_path, CLEAN.replace("(1 + i % 2)::BIGINT", "2::BIGINT")), CONTRACT)
    assert outcomes(ev)["one_code_dominates"] == "refuse_failed"


def test_missing_day_flags_that_date(tmp_path):
    ev = evaluate(make_file(tmp_path, CLEAN.replace("(i % 31)", "(i % 30)")), CONTRACT)
    flag = next(f for f in ev.findings if f.rule_id == "zero_row_days")
    assert ev.verdict == "FLAG" and str(flag.cells["pickup_date"][0]) == "2026-01-31"


# --- Acceptance: the real files (skipped when not downloaded)

ACCEPTANCE = [
    ("yellow_tripdata_2025-06.parquet", "FLAG"),  # one $325k cash fare (implausible_trip_amount)
    ("yellow_tripdata_2026-01.parquet", "PASS"),
    ("green_tripdata_2026-01.parquet", "REFUSED_ABSENT"),  # code alone: green's lpep_* names are unknown (a full run asks the agents)
    ("fhvhv_tripdata_2026-01.parquet", "REFUSED_ABSENT"),
    ("fhv_tripdata_2026-01.parquet", "REFUSED_ABSENT"),
]


@pytest.mark.parametrize("name, verdict", ACCEPTANCE)
def test_acceptance(name, verdict):
    path = DATA / name
    if not path.exists():
        pytest.skip(f"{name} not downloaded")
    ev = evaluate(path, CONTRACT)
    assert ev.verdict == verdict, [(f.rule_id, f.outcome, f.message) for f in ev.findings]
    if ev.table is not None:
        assert sum(r["trips"] for r in ev.table) == ev.counts["in_scope"] == ev.counts["file_rows"] - ev.counts["excluded"]


def test_withhold_blanks_only_the_named_metric_in_the_named_cells(tmp_path):
    # The engine supports withholding (no taxi rule uses it today): a contract rule names cells and a metric.
    rule = """
[[rules]]
id = "cash_fare_untrusted"
title = "test"
sql = "SELECT 1 AS value, [2] AS payment_type"
bands = [{ op = "always", outcome = "withhold" }]
cells = ["payment_type"]
withhold = ["fare_revenue_cents"]
action = "Use gross for cash."
message = "withheld"
"""
    contract = parse_contract(_contract_text() + rule)
    ev = evaluate(make_file(tmp_path), contract)
    assert ev.verdict == "FLAG"
    assert all((r["fare_revenue_cents"] is None) == (r["payment_type"] == 2) for r in ev.table)
    assert all(r.get("withheld_by") == ["cash_fare_untrusted"] for r in ev.table if r["payment_type"] == 2)


# --- Fixes from an outside test of the system (C1, M2, M4, m1, m2)


def test_repeated_names_differing_by_case_refuse():  # C1: DuckDB would rename the second to FARE_AMOUNT_1
    ev = evaluate(Path(__file__).parent / "fixtures" / "repeated_fare_names.parquet", CONTRACT)
    assert ev.verdict == "REFUSED_FAILED" and outcomes(ev)["role_ambiguous"] == "refuse_failed"


@pytest.mark.parametrize("tip", [
    "'v' || (i % 2) AS tip_amount",                                    # wrong type: dropped at the screen
    "CASE WHEN i = 0 THEN 'NaN'::DOUBLE ELSE 1.0 END AS tip_amount",  # NaN money: dropped by the value check
])
def test_bad_optional_role_is_dropped_with_a_note(tmp_path, tip):  # M2
    select = CLEAN.replace("CASE WHEN i % 2 = 0 THEN 2.0 ELSE 0.0 END AS tip_amount", tip)
    ev = evaluate(make_file(tmp_path, select), CONTRACT)
    assert outcomes(ev)["optional_role_unusable"] == "note"
    # without tips nothing confirms the payment codes: flagged, not refused
    assert (ev.verdict, outcomes(ev).get("role_unconfirmed")) == ("FLAG", "flag")


@pytest.mark.parametrize("value, rule", [
    ("'NaN'::DOUBLE", "role_bad_values"), ("'Infinity'::DOUBLE", "role_bad_values"), ("1e16", "role_bad_values"),
])
def test_unusable_required_amount_refuses_by_name(tmp_path, value, rule):  # m1
    select = CLEAN.replace("14.0 AS total_amount", f"CASE WHEN i = 0 THEN {value} ELSE 14.0 END AS total_amount")
    ev = evaluate(make_file(tmp_path, select), CONTRACT)
    assert ev.verdict == "REFUSED_FAILED" and outcomes(ev)[rule] == "refuse_failed"


def test_nan_in_float_payment_codes_is_a_type_error(tmp_path):  # m2
    select = CLEAN.replace("(1 + i % 2)::BIGINT", "CASE WHEN i = 0 THEN 'NaN'::DOUBLE ELSE (1 + i % 2)::DOUBLE END")
    ev = evaluate(make_file(tmp_path, select), CONTRACT)
    assert [f.rule_id for f in ev.findings if f.outcome == "refuse_failed"] == ["role_wrong_type"]


def test_reconciliation_catches_a_lost_or_repeated_cell(tmp_path):  # M4
    from harness.checks import check, reconcile, recompute
    from harness.data import load
    from harness.mapping import screen

    path = make_file(tmp_path)
    mapping, findings = screen(path, CONTRACT)
    ds = load(path)
    ev = check(ds, CONTRACT, mapping, findings)
    table = recompute(ds.con, CONTRACT)
    assert ev.verdict == "PASS" and reconcile(ds.con, CONTRACT, table, ev.counts) == []
    assert {f.rule_id for f in reconcile(ds.con, CONTRACT, table[1:], ev.counts)} == {"reconciliation_break"}
    assert "duplicate_group" in {f.rule_id for f in reconcile(ds.con, CONTRACT, table + table[:1], ev.counts)}
    broken = {**ev.counts, "outside_period": ev.counts["outside_period"] + 1}
    assert reconcile(ds.con, CONTRACT, table, broken)[0].message.startswith("Rows don't add up")


def test_null_dominant_group_is_named(tmp_path):  # m3
    select = CLEAN.replace("(1 + i % 2)::BIGINT", "CASE WHEN i % 100 = 0 THEN 1 END::BIGINT")
    ev = evaluate(make_file(tmp_path, select), CONTRACT)
    msg = next(f.message for f in ev.findings if f.rule_id == "one_code_dominates")
    assert msg.startswith("Code NULL (no payment type) holds")


def test_file_name_month_that_disagrees_with_the_data_flags(tmp_path):  # M3
    path = make_file(tmp_path)
    named = path.rename(tmp_path / "yellow_tripdata_2025-12.parquet")
    ev = evaluate(named, CONTRACT)
    f = next(f for f in ev.findings if f.rule_id == "filename_month")
    assert ev.verdict == "FLAG" and f.outcome == "flag" and f.cells == "all" and "2026-01" in f.action
    assert evaluate(named.rename(tmp_path / "yellow_tripdata_2026-01.parquet"), CONTRACT).verdict == "PASS"


def test_unknown_layout_is_said(tmp_path):  # M3
    select = CLEAN.replace("AS tpep_pickup_datetime", "AS pickup_datetime")
    ev = evaluate(make_file(tmp_path, select), CONTRACT)
    assert ev.verdict == "PASS" and "Not the layout the thresholds were calibrated on" in next(f.message for f in ev.findings if f.rule_id == "layout")


def test_implausible_trip_flags_its_cell(tmp_path):  # O2
    select = CLEAN.replace("14.0 AS total_amount", "CASE WHEN i = 0 THEN 6014.0 ELSE 14.0 END AS total_amount") \
                  .replace("10.0 AS fare_amount", "CASE WHEN i = 0 THEN 6010.0 ELSE 10.0 END AS fare_amount")
    ev = evaluate(make_file(tmp_path, select), CONTRACT)
    f = next(f for f in ev.findings if f.rule_id == "implausible_trip_amount")
    assert ev.verdict == "FLAG" and f.outcome == "flag" and f.action
    assert [str(d) for d in f.cells["pickup_date"]] == ["2026-01-01"] and f.cells["payment_type"] == [1]


def test_null_payment_type_above_half_the_money_refuses(tmp_path):  # O3
    select = CLEAN.replace("(1 + i % 2)::BIGINT", "CASE WHEN i % 10 < 6 THEN NULL ELSE (1 + i % 2) END::BIGINT")
    ev = evaluate(make_file(tmp_path, select), CONTRACT)
    assert ev.verdict == "REFUSED_FAILED" and outcomes(ev)["null_payment_type"] == "refuse_failed"


@pytest.mark.parametrize("scale, verdict", [(100, "REFUSED_FAILED"), (0.001, "REFUSED_FAILED"), (1, "PASS")])
def test_money_in_the_wrong_unit_refuses(tmp_path, scale, verdict):  # cents or thousands pass every ratio rule
    select = CLEAN.replace("10.0 AS fare_amount", f"10.0 * {scale} AS fare_amount").replace("14.0 AS total_amount", f"14.0 * {scale} AS total_amount")
    ev = evaluate(make_file(tmp_path, select), CONTRACT)
    assert ev.verdict == verdict and (verdict == "PASS" or outcomes(ev)["fare_scale"] == "refuse_failed")


@pytest.mark.parametrize("bad_every, verdict, outcome", [(1, "REFUSED_FAILED", "refuse_failed"),  # swapped columns
                                                         (50, "FLAG", "flag"),                     # 2% clock errors
                                                         (0, "PASS", None)])
def test_dropoff_before_pickup_refuses_when_swapped_and_flags_clock_errors(tmp_path, bad_every, verdict, outcome):
    early = f"i % {bad_every} = 0" if bad_every else "false"  # these trips end 10 minutes before they start
    select = f"""SELECT * REPLACE (tpep_pickup_datetime + CASE WHEN {early} THEN -1 ELSE 1 END * INTERVAL 10 MINUTE
                 AS tpep_dropoff_datetime) FROM ({CLEAN.replace("SELECT ", "SELECT i, ", 1)})"""
    ev = evaluate(make_file(tmp_path, select), CONTRACT)
    assert ev.verdict == verdict and outcomes(ev).get("pickup_after_dropoff") == outcome


def test_rows_that_last_like_meals_are_not_trips(tmp_path):  # C1/C2: a restaurant check lasts ~75 min
    select = CLEAN.replace("TIMESTAMP '2026-01-01 08:12'", "TIMESTAMP '2026-01-01 09:15'")
    ev = evaluate(make_file(tmp_path, select), CONTRACT)
    assert ev.verdict == "REFUSED_FAILED" and outcomes(ev)["trip_duration"] == "refuse_failed"


def test_mostly_uncharged_trips_refuse(tmp_path):  # M1: ratio rules see only positive amounts
    select = CLEAN.replace("10.0 AS fare_amount", "-10.0 AS fare_amount").replace("14.0 AS total_amount", "-14.0 AS total_amount")
    ev = evaluate(make_file(tmp_path, select), CONTRACT)
    assert ev.verdict == "REFUSED_FAILED" and outcomes(ev)["positive_totals"] == "refuse_failed"


def test_a_file_appended_to_itself_refuses_even_with_a_row_id(tmp_path):  # C3
    select = f"SELECT row_number() OVER () AS row_id, * FROM (({CLEAN}) UNION ALL ({CLEAN}))"
    ev = evaluate(make_file(tmp_path, select), CONTRACT)
    assert ev.verdict == "REFUSED_FAILED" and outcomes(ev)["repeated_trips"] == "refuse_failed"


def test_amounts_too_large_for_cents_refuse_by_name_not_crash(tmp_path):  # M2
    select = CLEAN.replace("14.0 AS total_amount", "CASE WHEN i = 0 THEN 2e14 ELSE 14.0 END AS total_amount")
    assert outcomes(evaluate(make_file(tmp_path, select), CONTRACT))["role_bad_values"] == "refuse_failed"


def test_a_period_past_year_9999_refuses_not_crash(tmp_path):  # M5
    select = CLEAN.replace("TIMESTAMP '2026-01-01", "TIMESTAMP '9999-12-01")
    assert outcomes(evaluate(make_file(tmp_path, select), CONTRACT))["no_usable_period"] == "refuse_absent"


def test_checks_cli_exit_code_follows_the_verdict(tmp_path, capsys):  # m3
    from harness.checks import main
    assert main([str(make_file(tmp_path))]) == 0
    assert main([str(tmp_path / "missing.parquet")]) == 20


def test_engine_time_zone_is_utc_whatever_the_host(tmp_path):  # M3: agents' epoch conversions must agree
    ds = load(make_file(tmp_path))
    assert ds.con.execute("SELECT current_setting('TimeZone')").fetchone()[0] == "UTC"


def test_every_rule_is_recorded_with_what_it_measured(tmp_path):
    # The brief's trace must say what was checked: passing rules too, not only those that fired.
    ev = evaluate(make_file(tmp_path), CONTRACT)
    assert [r["rule"] for r in ev.checked] == [r.id for r in CONTRACT.rules]
    assert all(r["result"] == "pass" or r["result"] in ("note", "flag") for r in ev.checked)
    assert next(r for r in ev.checked if r["rule"] == "fare_share_of_gross")["value"] is not None
