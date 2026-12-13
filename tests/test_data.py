import duckdb
import pytest

from harness.data import LoadError, load, read_schema


def make(tmp_path, select="SELECT 2.9::DOUBLE AS fare_amount, 1::BIGINT AS payment_type"):
    path = tmp_path / "f.parquet"
    duckdb.execute(f"COPY ({select}) TO '{path}' (FORMAT parquet)")
    return path


def test_non_parquet_is_refused_by_magic_bytes(tmp_path):
    path = tmp_path / "f.parquet"
    path.write_text("a,b\n1,2\n")
    with pytest.raises(LoadError) as e:
        read_schema(path)
    assert e.value.code == "unsupported_format"


def test_missing_file(tmp_path):
    with pytest.raises(LoadError) as e:
        load(tmp_path / "nope.parquet")
    assert e.value.code == "unreadable"


def test_engine_is_locked_after_load(tmp_path):
    path = make(tmp_path)
    ds = load(path)
    assert ds.n_rows == 1 and ds.columns["fare_amount"] == "DOUBLE"
    with pytest.raises(duckdb.Error):
        ds.con.execute(f"SELECT * FROM read_parquet('{path}')")
    with pytest.raises(duckdb.Error):
        ds.con.execute("SET enable_external_access = true")


@pytest.mark.parametrize("x, cents", [(2.9, 290), (0.285, 28), (-2560.2, -256020), (19.999, 2000), (0.1 + 0.2, 30)])
def test_to_cents(tmp_path, x, cents):
    ds = load(make(tmp_path))
    assert ds.con.execute(f"SELECT to_cents({x!r}::DOUBLE)").fetchone()[0] == cents
