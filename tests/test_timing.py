"""The timing layer: windows, normals, and the years-meeting count.

Three properties are load bearing and each has a test that fails loudly if it
regresses: the gate is applied, the newest row wins, and the denominator is the
station's own record.
"""

from datetime import date

import pytest

from snow_almanac import timing
from snow_almanac.db import insert_observation

from conftest import obs

UT = "766:UT:SNTL"


def _load(conn, rows):
    for r in rows:
        insert_observation(conn, r)
    conn.commit()


# --- water years and windows -------------------------------------------------

def test_water_year_rolls_on_1_october():
    assert timing.water_year(date(2025, 9, 30)) == 2025
    assert timing.water_year(date(2025, 10, 1)) == 2026
    assert timing.water_year(date(2026, 8, 26)) == 2026


def test_water_year_span():
    assert timing.water_year_span(2026) == (date(2025, 10, 1), date(2026, 9, 30))


@pytest.mark.parametrize("year,day", [
    (2016, 24), (2017, 23), (2018, 22), (2019, 28),
    (2020, 26), (2024, 28), (2025, 27),
])
def test_thanksgiving_is_the_fourth_thursday(year, day):
    d = timing.thanksgiving(year)
    assert (d.month, d.day) == (11, day)
    assert d.weekday() == 3


def test_thanksgiving_moves_six_days_across_the_decade():
    """The reason --by thanksgiving resolves per year instead of flattening to
    one month-day: 22 November and 28 November are different questions in a
    month when a foot of snow can fall in a week."""
    days = {timing.thanksgiving(y).day for y in range(2016, 2026)}
    assert max(days) - min(days) == 6


def test_resolve_day_places_month_in_the_right_calendar_year():
    assert timing.resolve_day("11-27", 2026) == date(2025, 11, 27)  # before the rollover
    assert timing.resolve_day("03-15", 2026) == date(2026, 3, 15)   # after it
    assert timing.resolve_day("10-01", 2026) == date(2025, 10, 1)


def test_resolve_day_clamps_29_february_in_a_common_year():
    assert timing.resolve_day("02-29", 2024) == date(2024, 2, 29)   # a leap year
    assert timing.resolve_day("02-29", 2025) == date(2025, 2, 28)   # clamped, not dropped


def test_resolve_day_rejects_junk():
    for bad in ("november", "13-01", "11-31", "11", "11-27-2025"):
        with pytest.raises(timing.WindowError):
            timing.resolve_day(bad, 2026)


def test_build_windows_needs_exactly_one_spec():
    with pytest.raises(timing.WindowError):
        timing.build_windows([2026])
    with pytest.raises(timing.WindowError):
        timing.build_windows([2026], on="11-27", by="thanksgiving")


def test_by_runs_from_the_water_year_start():
    w = timing.build_windows([2026], by="thanksgiving")[0]
    assert (w.start, w.end) == (date(2025, 10, 1), date(2025, 11, 27))


def test_on_is_a_single_day():
    w = timing.build_windows([2026], on="11-27")[0]
    assert w.start == w.end == date(2025, 11, 27)


def test_window_crossing_the_new_year():
    w = timing.build_windows([2026], window="12-15:02-28")[0]
    assert (w.start, w.end) == (date(2025, 12, 15), date(2026, 2, 28))


def test_window_that_would_straddle_water_years_is_refused():
    with pytest.raises(timing.WindowError):
        timing.build_windows([2026], window="03-01:11-01")


# --- the gate is applied -----------------------------------------------------

def test_implausible_value_does_not_make_a_year_qualify(conn):
    """Without the gate this year meets a threshold of 10 on a reading of 300
    inches of snow water equivalent, which is roughly twice anything ever
    measured. With it, the year has no usable reading at all."""
    _load(conn, [obs(UT, "2025-11-10", "WTEQ", 300.0)])
    w = timing.build_windows([2026], by="thanksgiving")
    r = timing.years_meeting(conn, [UT], "WTEQ", 10.0, w)[UT]
    assert r["years_met"] == []
    assert r["years_no_data"] == [2026]
    assert r["denominator"] == 0


def test_negative_swe_stays_out_of_the_median(conn):
    """A negative snow water equivalent would drag a median toward zero and
    nothing would report it. Only the plausible reading survives, and n_years
    on the row says the day rests on one year."""
    _load(conn, [
        obs(UT, "2024-11-01", "WTEQ", -5.0),
        obs(UT, "2025-11-01", "WTEQ", 5.0),
    ])
    rep = timing.normals(conn, UT, "WTEQ")
    day = next(d for d in rep["days"] if d["md"] == "11-01")
    assert day["n_years"] == 1
    assert day["median"] == 5.0
    assert day["min"] == 5.0


# --- a revision does not double count ---------------------------------------

def test_newest_retrieval_wins_and_the_day_counts_once(conn):
    """idx_obs_identity keys on the value, so a re-fetch of a revised year
    inserts a second row rather than replacing the first. There are 0 such
    collisions today; every aggregate is written so the first one costs
    nothing."""
    _load(conn, [
        obs(UT, "2025-11-20", "WTEQ", 5.0, retrieved="2025-11-21T00:00:00+00:00"),
        obs(UT, "2025-11-20", "WTEQ", 50.0, retrieved="2025-11-25T00:00:00+00:00"),
    ])
    assert conn.execute("SELECT COUNT(*) FROM snow_observation").fetchone()[0] == 2
    w = timing.build_windows([2026], by="thanksgiving")
    r = timing.years_meeting(conn, [UT], "WTEQ", 10.0, w)[UT]
    assert r["per_year"][0]["n_days"] == 1        # one day, not two
    assert r["per_year"][0]["value"] == 50.0      # the revision, not the original
    assert r["years_met"] == [2026]


def test_superseded_value_does_not_win_on_magnitude(conn):
    """The reverse case: the newest row is the smaller one, and the stale
    larger reading must not qualify the year."""
    _load(conn, [
        obs(UT, "2025-11-20", "WTEQ", 50.0, retrieved="2025-11-21T00:00:00+00:00"),
        obs(UT, "2025-11-20", "WTEQ", 5.0, retrieved="2025-11-25T00:00:00+00:00"),
    ])
    w = timing.build_windows([2026], by="thanksgiving")
    r = timing.years_meeting(conn, [UT], "WTEQ", 10.0, w)[UT]
    assert r["per_year"][0]["value"] == 5.0
    assert r["years_met"] == []
    assert r["years_missed"] == [2026]


def test_normals_does_not_double_count_a_revision(conn):
    _load(conn, [
        obs(UT, "2025-11-20", "WTEQ", 5.0, retrieved="2025-11-21T00:00:00+00:00"),
        obs(UT, "2025-11-20", "WTEQ", 50.0, retrieved="2025-11-25T00:00:00+00:00"),
    ])
    day = next(d for d in timing.normals(conn, UT, "WTEQ")["days"] if d["md"] == "11-20")
    assert day["n_years"] == 1
    assert day["median"] == 50.0


# --- the denominator ---------------------------------------------------------

def test_denominator_is_the_years_the_station_can_answer_for(conn):
    """A station that came online in 2024 has three years, not ten. Reporting
    it as 2 of 10 is a wrong answer, not a conservative one."""
    _load(conn, [
        obs(UT, "2023-11-10", "SNWD", 20.0),
        obs(UT, "2024-11-10", "SNWD", 20.0),
        obs(UT, "2025-11-10", "SNWD", 2.0),
    ])
    wys = list(range(2017, 2027))
    r = timing.years_meeting(conn, [UT], "SNWD", 12.0, timing.build_windows(wys, by="thanksgiving"))[UT]
    assert r["met"] == 2
    assert r["denominator"] == 3
    assert r["years_met"] == [2024, 2025]
    assert r["years_missed"] == [2026]
    assert r["years_no_data"] == [2017, 2018, 2019, 2020, 2021, 2022, 2023]
    assert r["short_record"] is True
    assert r["years_requested"] == 10
    assert "asked for 10" in r["summary"]


def test_full_record_is_not_flagged_short(conn):
    _load(conn, [obs(UT, f"{y}-11-10", "SNWD", 20.0) for y in range(2016, 2026)])
    wys = list(range(2017, 2027))
    r = timing.years_meeting(conn, [UT], "SNWD", 12.0, timing.build_windows(wys, by="thanksgiving"))[UT]
    assert (r["met"], r["denominator"]) == (10, 10)
    assert r["short_record"] is False


def test_min_days_makes_a_thin_year_no_data_not_a_miss(conn):
    _load(conn, [obs(UT, "2025-11-10", "SNWD", 2.0)])
    w = timing.build_windows([2026], by="thanksgiving")
    lenient = timing.years_meeting(conn, [UT], "SNWD", 12.0, w, min_days=1)[UT]
    assert lenient["years_missed"] == [2026] and lenient["denominator"] == 1
    strict = timing.years_meeting(conn, [UT], "SNWD", 12.0, w, min_days=5)[UT]
    assert strict["years_missed"] == [] and strict["years_no_data"] == [2026]
    assert strict["denominator"] == 0


# --- modes and directions ----------------------------------------------------

def test_any_versus_all(conn):
    _load(conn, [
        obs(UT, "2025-11-10", "SNWD", 20.0),
        obs(UT, "2025-11-11", "SNWD", 4.0),
    ])
    w = timing.build_windows([2026], by="thanksgiving")
    assert timing.years_meeting(conn, [UT], "SNWD", 12.0, w, mode="any")[UT]["years_met"] == [2026]
    assert timing.years_meeting(conn, [UT], "SNWD", 12.0, w, mode="all")[UT]["years_met"] == []


def test_le_direction_for_temperature(conn):
    _load(conn, [
        obs(UT, "2025-11-10", "TOBS", 20.0),
        obs(UT, "2025-11-11", "TOBS", 35.0),
    ])
    w = timing.build_windows([2026], by="thanksgiving")
    got = timing.years_meeting(conn, [UT], "TOBS", 25.0, w, op="le", mode="any")[UT]
    assert got["years_met"] == [2026] and got["per_year"][0]["value"] == 20.0
    strict = timing.years_meeting(conn, [UT], "TOBS", 25.0, w, op="le", mode="all")[UT]
    assert strict["years_met"] == [] and strict["per_year"][0]["value"] == 35.0


def test_bad_op_and_mode_raise(conn):
    w = timing.build_windows([2026], by="thanksgiving")
    with pytest.raises(ValueError):
        timing.years_meeting(conn, [UT], "SNWD", 1.0, w, op="gt")
    with pytest.raises(ValueError):
        timing.years_meeting(conn, [UT], "SNWD", 1.0, w, mode="most")


def test_qualifying_date_is_returned_not_just_the_count(conn):
    _load(conn, [
        obs(UT, "2025-10-20", "SNWD", 6.0),
        obs(UT, "2025-11-05", "SNWD", 30.0),
    ])
    w = timing.build_windows([2026], by="thanksgiving")
    y = timing.years_meeting(conn, [UT], "SNWD", 12.0, w)[UT]["per_year"][0]
    assert y["value_date"] == "2025-11-05"


# --- normals -----------------------------------------------------------------

def test_normals_reports_year_count_and_refuses_the_word_normal(conn):
    _load(conn, [obs(UT, f"{y}-11-01", "WTEQ", float(y - 2015)) for y in range(2016, 2026)])
    rep = timing.normals(conn, UT, "WTEQ")
    assert rep["n_water_years"] == 10
    assert "NOT a climatological normal" in rep["baseline_caveat"]
    assert "30" in rep["baseline_caveat"]
    day = next(d for d in rep["days"] if d["md"] == "11-01")
    assert day["n_years"] == 10
    assert day["min"] == 1.0 and day["max"] == 10.0
    assert day["median"] == 5.5
    assert day["years"] == list(range(2017, 2027))


def test_baseline_caveat_changes_once_the_record_is_long_enough():
    assert "NOT a climatological normal" in timing.baseline_caveat(29)
    assert "NOT a climatological normal" not in timing.baseline_caveat(30)


def test_normals_days_run_in_water_year_order(conn):
    _load(conn, [
        obs(UT, "2025-10-05", "WTEQ", 1.0),
        obs(UT, "2026-03-05", "WTEQ", 2.0),
        obs(UT, "2025-12-05", "WTEQ", 3.0),
    ])
    assert [d["md"] for d in timing.normals(conn, UT, "WTEQ")["days"]] == ["10-05", "12-05", "03-05"]


def test_normals_day_filter(conn):
    _load(conn, [obs(UT, "2025-11-01", "WTEQ", 1.0), obs(UT, "2025-11-02", "WTEQ", 2.0)])
    rep = timing.normals(conn, UT, "WTEQ", days=["11-02"])
    assert [d["md"] for d in rep["days"]] == ["11-02"]


def test_percentile_interpolates():
    assert timing._percentile([1.0, 2.0, 3.0, 4.0], 0.5) == 2.5
    assert timing._percentile([5.0], 0.5) == 5.0
    assert timing._percentile([], 0.5) is None


def test_db_water_years_is_read_from_the_data(conn):
    _load(conn, [obs(UT, "2019-11-01", "WTEQ", 1.0), obs(UT, "2025-03-01", "WTEQ", 2.0)])
    assert timing.db_water_years(conn) == [2020, 2021, 2022, 2023, 2024, 2025]


def test_element_record_reports_the_span(conn):
    _load(conn, [obs(UT, "2020-11-01", "SNWD", 4.0), obs(UT, "2025-11-01", "SNWD", 6.0)])
    rec = timing.element_record(conn, [UT], "SNWD")[UT]
    assert (rec["first_obs"], rec["last_obs"]) == ("2020-11-01", "2025-11-01")
    assert (rec["first_water_year"], rec["last_water_year"]) == (2021, 2026)


def test_two_stations_do_not_bleed_into_each_other(conn):
    _load(conn, [
        obs(UT, "2025-11-10", "SNWD", 40.0),
        obs("628:UT:SNTL", "2025-11-10", "SNWD", 1.0),
    ])
    w = timing.build_windows([2026], by="thanksgiving")
    got = timing.years_meeting(conn, [UT, "628:UT:SNTL"], "SNWD", 12.0, w)
    assert got[UT]["years_met"] == [2026]
    assert got["628:UT:SNTL"]["years_met"] == []


def test_empty_station_list_returns_nothing(conn):
    assert timing.years_meeting(conn, [], "SNWD", 1.0, timing.build_windows([2026], on="11-27")) == {}
    assert timing.element_record(conn, [], "SNWD") == {}


def test_unknown_element_raises(conn):
    from snow_almanac.quality import UnknownElement
    with pytest.raises(UnknownElement):
        timing.normals(conn, UT, "SMS")
