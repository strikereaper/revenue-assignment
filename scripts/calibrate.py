# /// script
# requires-python = ">=3.11"
# dependencies = ["duckdb>=1.1"]
# ///
"""Print calibration metrics for TLC trip parquet files, one table per metric.

Usage: uv run scripts/calibrate.py FILE.parquet [FILE.parquet ...]

Deterministic profiling only (DuckDB, no LLM). Used to set the thresholds in
the contract: a clean real file must not trip them.
"""

import sys
from pathlib import Path

import duckdb

PICKUP_COLUMNS = ("tpep_pickup_datetime", "lpep_pickup_datetime", "pickup_datetime")
NA = "n/a"


def pct(x: float | None) -> str:
    return NA if x is None else f"{100 * x:.3f}%"


def money(x: float | None) -> str:
    return NA if x is None else f"{x:,.2f}"


def pt_label(code) -> str:
    return "null" if code is None else str(code)


def profile(con: duckdb.DuckDBPyConnection, path: str) -> dict[str, dict[str, str]]:
    """Return {metric: {row_label: formatted value}} for one file."""
    con.execute(f"CREATE OR REPLACE VIEW t AS SELECT * FROM read_parquet({path!r})")
    cols = {name.lower(): name for name, *_ in con.execute("DESCRIBE t").fetchall()}

    def col(name: str) -> str | None:
        return f'"{cols[name]}"' if name in cols else None

    pickup = next((col(c) for c in PICKUP_COLUMNS if c in cols), None)
    pt, total, fare, tip = col("payment_type"), col("total_amount"), col("fare_amount"), col("tip_amount")
    q = lambda sql: con.execute(sql).fetchall()  # noqa: E731

    n = q("SELECT count(*) FROM t")[0][0]
    m: dict[str, dict[str, str]] = {"total rows": {"rows": f"{n:,}"}}
    if n == 0:
        return m

    # Pickup month concentration.
    if pickup:
        months = q(f"""SELECT strftime(date_trunc('month', {pickup}), '%Y-%m') AS mo, count(*) AS c
                       FROM t GROUP BY 1 ORDER BY c DESC LIMIT 2""")
        m["pickup month share"] = {
            rank: f"{pct(c / n)} ({mo})" for rank, (mo, c) in zip(("dominant", "next"), months)
        }
        dom = months[0][0]
        if dom is None:
            m["zero-row days in dominant month"] = {"days": NA}
        else:
            empty = q(f"""
                SELECT strftime(d, '%m-%d') FROM range(DATE '{dom}-01', DATE '{dom}-01' + INTERVAL 1 MONTH, INTERVAL 1 DAY) r(d)
                WHERE d::DATE NOT IN (SELECT DISTINCT {pickup}::DATE FROM t WHERE {pickup} IS NOT NULL)""")
            m["zero-row days in dominant month"] = {
                "count": str(len(empty)),
                "days": ", ".join(d for (d,) in empty) or "-",
            }

    # Payment-type mix, negatives.
    if pt and total:
        rows = q(f"""SELECT {pt}, count(*), sum({total}),
                            count(*) FILTER (WHERE {total} < 0), sum({total}) FILTER (WHERE {total} < 0)
                     FROM t GROUP BY 1 ORDER BY 1 NULLS LAST""")
        grand = sum(r[2] or 0 for r in rows)
        m["share of rows by payment_type"] = {pt_label(r[0]): pct(r[1] / n) for r in rows}
        m["share of total_amount by payment_type"] = {
            pt_label(r[0]): pct((r[2] or 0) / grand) if grand else NA for r in rows
        }
        m["negative total_amount: count"] = {pt_label(r[0]): f"{r[3]:,}" for r in rows}
        m["negative total_amount: sum"] = {pt_label(r[0]): money(r[4] or 0) for r in rows}

    # Null rates.
    m["null rate"] = {
        name: pct(q(f"SELECT avg(({c} IS NULL)::INT) FROM t")[0][0]) if c else NA
        for name, c in (("payment_type", pt), ("total_amount", total))
    }

    # Fingerprints.
    if total and fare:
        r = q(f"SELECT avg(({total} >= {fare})::INT), count(*) FROM t WHERE {fare} > 0")[0]
        m["total_amount >= fare_amount (fare > 0)"] = {"rate": pct(r[0]), "rows": f"{r[1]:,}"}
    if pt and tip:
        r = q(f"SELECT avg(({tip} = 0)::INT), count(*) FROM t WHERE {pt} = 2")[0]
        m["tip_amount = 0 among payment_type = 2"] = {"rate": pct(r[0]), "rows": f"{r[1]:,}"}

    return m


def print_table(title: str, files: list[str], per_file: list[dict[str, str]]) -> None:
    labels = list(dict.fromkeys(k for d in per_file for k in d))
    header = ["", *files]
    body = [[label, *(d.get(label, "-") for d in per_file)] for label in labels]
    widths = [max(len(row[i]) for row in [header, *body]) for i in range(len(header))]
    line = lambda cells: "  ".join(c.ljust(w) if i == 0 else c.rjust(w) for i, (c, w) in enumerate(zip(cells, widths)))  # noqa: E731
    print(f"\n## {title}")
    print(line(header))
    print("  ".join("-" * w for w in widths))
    for row in body:
        print(line(row))


def main(paths: list[str]) -> None:
    if not paths:
        sys.exit(__doc__)
    con = duckdb.connect()
    profiles = [profile(con, p) for p in paths]
    names = [Path(p).stem.replace("_tripdata", "") for p in paths]
    for metric in dict.fromkeys(k for prof in profiles for k in prof):
        print_table(metric, names, [prof.get(metric, {}) for prof in profiles])


if __name__ == "__main__":
    main(sys.argv[1:])
