"""The crossref writes into a sibling atlas, so its guards matter more than most."""

import sqlite3
from pathlib import Path

import pytest

from snow_almanac.crossref import CROSSREF_COLUMNS, TargetSchemaError, crossref
from snow_almanac.db import connect, insert_observation, upsert_station
from conftest import obs


@pytest.fixture
def snow_db(tmp_path):
    p = tmp_path / "snow.db"
    c = connect(p)
    # Snowbird SNOTEL, real coordinates and elevation.
    upsert_station(c, {"triplet": "766:UT:SNTL", "network": "SNTL", "name": "Snowbird",
                       "state": "UT", "country": "US", "lat": 40.56914, "lon": -111.65852,
                       "elevation_ft": 9170, "active": 1})
    # A station with no observations, to prove reporting_only excludes it.
    upsert_station(c, {"triplet": "11J61:UT:SNOW", "network": "SNOW", "name": "Alta Central",
                       "state": "UT", "country": "US", "lat": 40.5800, "lon": -111.6400,
                       "elevation_ft": 8750, "active": 1})
    # An inactive station right on top of the target.
    upsert_station(c, {"triplet": "999:UT:SNTL", "network": "SNTL", "name": "Retired",
                       "state": "UT", "country": "US", "lat": 40.5829, "lon": -111.6551,
                       "elevation_ft": 8000, "active": 0})
    insert_observation(c, obs("766:UT:SNTL", "2026-03-01", value=22.4))
    c.commit()
    c.close()
    return p


def _target(tmp_path, *, with_columns=True, elevation=None, elev_col_decl="REAL"):
    p = tmp_path / "atlas.db"
    c = sqlite3.connect(p)
    cols = "id TEXT PRIMARY KEY, name TEXT, lat REAL, lng REAL, elev " + elev_col_decl
    if with_columns:
        cols += ", " + ", ".join(f"{k} {v}" for k, v in CROSSREF_COLUMNS.items())
    c.execute(f"CREATE TABLE resort ({cols})")
    c.execute("INSERT INTO resort (id, name, lat, lng, elev) VALUES ('snowbird','Snowbird',40.5829,-111.6551,?)",
              (elevation,))
    c.execute("INSERT INTO resort (id, name, lat, lng, elev) VALUES ('chamonix','Chamonix',45.9237,6.8694,NULL)")
    c.commit()
    c.close()
    return p


def test_refuses_a_target_missing_the_columns(tmp_path, snow_db):
    t = _target(tmp_path, with_columns=False)
    with pytest.raises(TargetSchemaError, match="missing"):
        crossref(t, snow_db, "resort", "id")


def test_refuses_a_missing_table(tmp_path, snow_db):
    t = _target(tmp_path)
    with pytest.raises(TargetSchemaError, match="does not exist"):
        crossref(t, snow_db, "nope", "id")


def test_raises_rather_than_matching_against_nothing(tmp_path):
    t = _target(tmp_path)
    with pytest.raises(FileNotFoundError, match="snow-almanac DB not found"):
        crossref(t, tmp_path / "absent.db", "resort", "id")


def test_matches_nearest_reporting_station_and_leaves_out_of_range_null(tmp_path, snow_db):
    t = _target(tmp_path)
    rep = crossref(t, snow_db, "resort", "id", radius_km=25)
    assert rep["matched"] == 1 and rep["unmatched"] == 1
    c = sqlite3.connect(t)
    rows = dict(c.execute("SELECT id, snow_station_triplet FROM resort").fetchall())
    assert rows["snowbird"] == "766:UT:SNTL"   # not the inactive station sitting on top
    assert rows["chamonix"] is None            # no station within 25 km of the Alps
    c.close()


def test_reporting_only_excludes_a_station_with_no_observations(tmp_path, snow_db):
    t = _target(tmp_path)
    crossref(t, snow_db, "resort", "id", radius_km=25, reporting_only=False)
    c = sqlite3.connect(t)
    relaxed = c.execute("SELECT snow_station_triplet FROM resort WHERE id='snowbird'").fetchone()[0]
    c.close()
    # Alta Central is nearer but has no observations, so it only wins when the
    # reporting filter is off.
    assert relaxed == "11J61:UT:SNOW"


def test_metres_are_converted_before_the_delta(tmp_path, snow_db):
    """ski-atlas stores elevation in metres and this repo stores feet. Getting
    this wrong produces a delta that looks plausible and is off by 3.28x."""
    t = _target(tmp_path, elevation=2469)          # 2469 m = 8100 ft
    crossref(t, snow_db, "resort", "id", elev_col="elev", elev_unit="m", radius_km=25)
    c = sqlite3.connect(t)
    delta = c.execute("SELECT snow_station_elevation_delta_ft FROM resort WHERE id='snowbird'").fetchone()[0]
    c.close()
    assert delta == pytest.approx(9170 - 2469 * 3.28084, abs=1)

    ft_dir = tmp_path / "ft"
    ft_dir.mkdir()
    t2 = _target(ft_dir, elevation=8100)           # same place, already in feet
    crossref(t2, snow_db, "resort", "id", elev_col="elev", elev_unit="ft", radius_km=25)
    c = sqlite3.connect(t2)
    assert c.execute("SELECT snow_station_elevation_delta_ft FROM resort WHERE id='snowbird'").fetchone()[0] == 1070
    c.close()


def test_rejects_an_unknown_elevation_unit(tmp_path, snow_db):
    with pytest.raises(ValueError, match="elev_unit"):
        crossref(_target(tmp_path), snow_db, "resort", "id", elev_unit="furlongs")


def test_no_elevation_column_leaves_the_delta_null(tmp_path, snow_db):
    """nordic_area has no elevation at all. The delta must stay NULL rather than
    be derived from something else."""
    t = _target(tmp_path)
    rep = crossref(t, snow_db, "resort", "id", elev_col=None, radius_km=25)
    assert rep["with_elevation_delta"] == 0
    c = sqlite3.connect(t)
    assert c.execute("SELECT snow_station_elevation_delta_ft FROM resort WHERE id='snowbird'").fetchone()[0] is None
    c.close()


def test_dry_run_writes_nothing(tmp_path, snow_db):
    t = _target(tmp_path)
    rep = crossref(t, snow_db, "resort", "id", radius_km=25, dry_run=True)
    assert rep["matched"] == 1 and rep["written"] is False
    c = sqlite3.connect(t)
    assert c.execute("SELECT COUNT(snow_station_triplet) FROM resort").fetchone()[0] == 0
    c.close()


def test_rerun_is_stable_and_clears_a_row_that_no_longer_matches(tmp_path, snow_db):
    t = _target(tmp_path)
    crossref(t, snow_db, "resort", "id", radius_km=25)
    crossref(t, snow_db, "resort", "id", radius_km=25)
    c = sqlite3.connect(t)
    assert c.execute("SELECT COUNT(snow_station_triplet) FROM resort").fetchone()[0] == 1
    c.close()
    # Narrowing the radius must clear the stale id rather than leave it behind.
    crossref(t, snow_db, "resort", "id", radius_km=0.1)
    c = sqlite3.connect(t)
    assert c.execute("SELECT COUNT(snow_station_triplet) FROM resort").fetchone()[0] == 0
    c.close()
