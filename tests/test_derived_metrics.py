"""The sheet must be computed from observations, never from a stored column."""

from snow_almanac.db import insert_observation, sheet_rows
from conftest import obs


def test_pct_of_median_is_computed(conn):
    insert_observation(conn, obs("766:UT:SNTL", "2026-03-01", value=22.4, median=27.6))
    conn.commit()
    row = next(r for r in sheet_rows(conn, reporting_only=True) if r["triplet"] == "766:UT:SNTL")
    assert row["wteq_in"] == 22.4
    assert row["pct_of_median"] == 81.2  # 100 * 22.4 / 27.6


def test_no_stored_current_or_pct_column(conn):
    cols = {r[1] for r in conn.execute("PRAGMA table_info(snow_observation)")}
    assert "pct_of_median" not in cols
    assert "current_wteq" not in cols
    station_cols = {r[1] for r in conn.execute("PRAGMA table_info(station)")}
    assert not station_cols & {"wteq_in", "pct_of_median", "current_swe", "as_of"}


def test_zero_median_does_not_divide(conn):
    insert_observation(conn, obs("766:UT:SNTL", "2026-08-01", value=0.0, median=0.0))
    conn.commit()
    row = next(r for r in sheet_rows(conn, reporting_only=False) if r["triplet"] == "766:UT:SNTL")
    assert row["pct_of_median"] is None


def test_peak_is_max_over_history(conn):
    for d, v in [("2026-02-01", 12.0), ("2026-04-01", 31.5), ("2026-06-01", 4.0)]:
        insert_observation(conn, obs("766:UT:SNTL", d, value=v))
    conn.commit()
    row = next(r for r in sheet_rows(conn, reporting_only=True) if r["triplet"] == "766:UT:SNTL")
    assert row["peak_wteq_in"] == 31.5
    assert row["peak_date"] == "2026-04-01"
    assert row["wteq_in"] == 4.0  # current is the latest date, not the peak
