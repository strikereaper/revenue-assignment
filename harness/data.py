"""Load one parquet file into a locked, in-memory DuckDB database.

After `load()`, the file's rows live in table `v`, the macro `to_cents` exists, and the
engine can no longer touch the file system or change its own configuration. Every
query in the run (engine, recompute, agents) goes through this one connection.
"""

from __future__ import annotations

import hashlib
import threading
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

import duckdb

PARQUET_MAGIC = b"PAR1"

# The single definition of money for the whole system: exact integer cents.
TO_CENTS = "CREATE MACRO to_cents(x) AS CAST(CAST(x AS DECIMAL(18, 2)) * 100 AS BIGINT)"


INTEGER_TYPES = {"TINYINT", "SMALLINT", "INTEGER", "BIGINT", "HUGEINT",
                 "UTINYINT", "USMALLINT", "UINTEGER", "UBIGINT"}
FLOAT_TYPES = {"FLOAT", "DOUBLE"}
TIMESTAMP_TYPES = {"TIMESTAMP", "TIMESTAMP_NS", "TIMESTAMP_MS", "TIMESTAMP_S"}


def is_numeric(dtype: str) -> bool:
    return dtype in INTEGER_TYPES | FLOAT_TYPES or dtype.startswith("DECIMAL")


MAX_RESULT_ROWS = 10_000  # bigger results must be aggregated first
QUERY_TIMEOUT_S = 60
LOW_CARDINALITY = 50  # profile lists every value for columns with at most this many distinct values


class QueryError(Exception):
    """An agent query was rejected or failed. The message is written for the agent to act on."""


class LoadError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


@dataclass
class Dataset:
    con: duckdb.DuckDBPyConnection
    path: Path
    sha256: str
    columns: dict[str, str]  # name -> DuckDB type
    n_rows: int


def file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def check_parquet(path: Path) -> None:
    """Parquet files start and end with PAR1; trust the bytes, not the extension."""
    if not path.is_file():
        raise LoadError("unreadable", f"{path} does not exist or is not a file")
    with path.open("rb") as f:
        head = f.read(4)
        f.seek(0, 2)
        size = f.tell()
        f.seek(max(size - 4, 0))
        tail = f.read(4)
    if size < 12 or head != PARQUET_MAGIC or tail != PARQUET_MAGIC:
        raise LoadError("unsupported_format", f"{path.name} is not a parquet file (no PAR1 header and footer)")


def read_schema(path: Path) -> dict[str, str]:
    """Column names and types from the parquet footer, without reading the data."""
    check_parquet(path)
    try:
        rows = duckdb.connect().execute(f"DESCRIBE SELECT * FROM read_parquet({_literal(path)})").fetchall()
    except duckdb.Error as e:
        raise LoadError("unreadable", f"cannot read {path.name}: {e}") from e
    return {name: dtype for name, dtype, *_ in rows}


def raw_column_names(path: Path) -> list[str]:
    """Top-level column names exactly as written in the file. DuckDB renames a repeated
    name (fare_amount, FARE_AMOUNT -> FARE_AMOUNT_1), which would hide an ambiguity."""
    rows = duckdb.connect().execute(f"SELECT name, num_children FROM parquet_schema({_literal(path)})").fetchall()
    names, i = [], 1  # rows[0] is the schema root; nested fields follow their parent

    def skip(i: int) -> int:
        children = rows[i][1] or 0
        i += 1
        for _ in range(children):
            i = skip(i)
        return i

    while i < len(rows):
        names.append(rows[i][0])
        i = skip(i)
    return names


def load(path: Path) -> Dataset:
    """Copy the file into memory as table `v`, then lock the engine."""
    check_parquet(path)
    sha = file_sha256(path)
    con = duckdb.connect()
    con.execute("SET TimeZone = 'UTC'")  # conversions of zoned or epoch values must not depend on the host
    try:
        con.execute(f"CREATE TABLE v AS SELECT * FROM read_parquet({_literal(path)})")
    except duckdb.Error as e:
        raise LoadError("unreadable", f"cannot read {path.name}: {e}") from e
    con.execute(TO_CENTS)
    con.execute("SET enable_external_access = false")
    con.execute("SET lock_configuration = true")
    _assert_locked(con, path)
    columns = {name: dtype for name, dtype, *_ in con.execute("DESCRIBE v").fetchall()}
    n_rows = con.execute("SELECT count(*) FROM v").fetchone()[0]
    return Dataset(con=con, path=path, sha256=sha, columns=columns, n_rows=n_rows)


def _assert_locked(con: duckdb.DuckDBPyConnection, path: Path) -> None:
    """Startup self-check: after locking, reading any file and unlocking must both fail."""
    for probe in (f"SELECT 1 FROM read_parquet({_literal(path)}) LIMIT 1", "SET enable_external_access = true"):
        try:
            con.execute(probe)
        except duckdb.Error:
            continue
        raise RuntimeError(f"engine lock failed: {probe!r} succeeded")


def _literal(path: Path) -> str:
    return "'" + str(path).replace("'", "''") + "'"


def run_select(con: duckdb.DuckDBPyConnection, query: str,
               max_rows: int = MAX_RESULT_ROWS, timeout_s: float = QUERY_TIMEOUT_S) -> tuple[list[str], list[tuple]]:
    """Run one agent query: exactly one SELECT, time-limited, inside a transaction that is
    always rolled back. The engine lock (load) stays the second layer behind this guard."""
    try:
        statements = duckdb.extract_statements(query)
    except duckdb.Error as e:
        raise QueryError(f"SQL does not parse: {e}") from e
    if len(statements) != 1:
        raise QueryError(f"Send exactly one statement; got {len(statements)}.")
    if statements[0].type.name != "SELECT":
        raise QueryError(f"Only SELECT queries are allowed; got {statements[0].type.name}.")

    cur = con.cursor()
    timer = threading.Timer(timeout_s, cur.interrupt)
    timer.start()
    try:
        cur.execute("BEGIN TRANSACTION")
        cur.execute(query)
        columns = [d[0] for d in cur.description]
        rows = cur.fetchmany(max_rows + 1)
    except duckdb.InterruptException as e:
        raise QueryError(f"Query ran longer than {timeout_s:g}s; filter or aggregate more.") from e
    except duckdb.Error as e:
        raise QueryError(str(e)) from e
    finally:
        timer.cancel()
        try:
            cur.execute("ROLLBACK")
        except duckdb.Error:
            pass
    if len(rows) > max_rows:
        raise QueryError(f"Result has more than {max_rows:,} rows; aggregate first.")
    return columns, rows


def profile(con: duckdb.DuckDBPyConnection) -> dict[str, dict[str, Any]]:
    """Facts about every column of v from a full scan: type, nulls, distinct, range, quartiles;
    every value for low-cardinality columns; rows per month for timestamps."""
    summary = con.execute("SUMMARIZE v").fetchall()
    names = [d[0] for d in con.description]
    out: dict[str, dict[str, Any]] = {}
    for row in summary:
        s = dict(zip(names, row))
        col, dtype = s["column_name"], s["column_type"]
        q = '"' + col.replace('"', '""') + '"'
        p: dict[str, Any] = {
            "type": dtype, "rows": s["count"], "null_pct": float(s["null_percentage"]),
            "distinct_approx": s["approx_unique"], "min": s["min"], "max": s["max"],
        }
        if is_numeric(dtype):
            p.update(q25=s["q25"], median=s["q50"], q75=s["q75"])
            p["negatives"], p["zeros"] = con.execute(
                f"SELECT count(*) FILTER (WHERE {q} < 0), count(*) FILTER (WHERE {q} = 0) FROM v").fetchone()
        if s["approx_unique"] <= LOW_CARDINALITY:
            p["values"] = {str(v): n for v, n in con.execute(
                f"SELECT {q}, count(*) FROM v GROUP BY 1 ORDER BY 2 DESC LIMIT {LOW_CARDINALITY * 2}").fetchall()}
        if dtype in TIMESTAMP_TYPES:
            p["rows_per_month"] = {str(m): n for m, n in con.execute(
                f"SELECT strftime(date_trunc('month', {q}), '%Y-%m'), count(*) FROM v GROUP BY 1 ORDER BY 1").fetchall()}
        out[col] = p
    return out


@dataclass
class Period:
    start: datetime
    end: datetime  # exclusive

    @property
    def label(self) -> str:
        return f"{self.start:%Y-%m}"


# A role's source is a column of v, or a SQL expression over v that both agents wrote to convert one.
CANONICAL = {"timestamp": "CAST({} AS TIMESTAMP)", "code": "CAST({} AS BIGINT)", "money": "to_cents({})"}


def source_sql(columns: dict[str, str], source: str) -> str:
    return '"' + source.replace('"', '""') + '"' if source in columns else f"({source})"


def source_type(con: duckdb.DuckDBPyConnection, columns: dict[str, str], source: str) -> str:
    return columns[source] if source in columns else \
        con.execute(f"DESCRIBE SELECT {source_sql(columns, source)} AS x FROM v").fetchone()[1]


def find_period(con: duckdb.DuckDBPyConnection, q: str) -> Period | None:
    """The calendar month holding the most non-null values of SQL `q` (see source_sql)."""
    top = con.execute(f"""SELECT date_trunc('month', CAST({q} AS TIMESTAMP)) AS m FROM v WHERE {q} IS NOT NULL
                          GROUP BY 1 ORDER BY count(*) DESC, m LIMIT 1""").fetchone()
    if top is None:
        return None
    start = top[0]
    try:
        end = datetime(start.year + start.month // 12, start.month % 12 + 1, 1)
    except (TypeError, ValueError, OverflowError):  # December 9999, or a value that isn't a date
        return None
    return Period(start, end)
