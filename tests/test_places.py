"""Reading the crossref back out of the sibling atlases.

Every connection this module opens is read-only. The atlas repos own their
rows; `crossref` is the only thing in this repo that writes to one, and it
refuses a target whose schema it does not find.
"""

import sqlite3

import pytest

from snow_almanac import places
from snow_almanac.timing import AWDB_EAST_LIMIT_LON


def _skip_unless(key):
    a = places.atlas(key)
    if not a.db.exists():
        pytest.skip(f"{a.repo} database not on disk at {a.db}")
    return a


def test_registry_covers_the_three_crossref_targets():
    assert set(places.ATLASES) == {"nordic", "ski", "splitboard"}
    for a in places.ATLASES.values():
        assert a.db.name.endswith(".db")
        assert a.table and a.id_col and a.name_col and a.region_col


def test_unknown_atlas_names_the_known_ones():
    with pytest.raises(places.AtlasUnavailable) as exc:
        places.atlas("hut")
    assert "nordic" in str(exc.value)


def test_missing_database_is_a_clear_error(tmp_path):
    with pytest.raises(places.AtlasUnavailable):
        places.open_ro(tmp_path / "nope.db")


def test_east_of_the_100th_meridian_is_a_source_boundary_not_a_gap():
    east = places.no_station_reason(-72.5)     # Vermont
    assert f"{AWDB_EAST_LIMIT_LON:g}" in east
    assert "not an absence of snow" in east
    west = places.no_station_reason(-111.6)    # Utah
    assert "radius" in west
    assert "no coordinate" in places.no_station_reason(None)


def test_connection_is_read_only(tmp_path):
    db = tmp_path / "toy.db"
    w = sqlite3.connect(db)
    w.execute("CREATE TABLE t (a INT)")
    w.commit()
    w.close()
    conn = places.open_ro(db)
    with pytest.raises(sqlite3.OperationalError):
        conn.execute("INSERT INTO t VALUES (1)")
    conn.close()


@pytest.mark.livedb
@pytest.mark.parametrize("key", ["nordic", "ski", "splitboard"])
def test_atlas_carries_the_crossref_columns(key):
    a = _skip_unless(key)
    conn = places.open_ro(a.db)
    try:
        places._check_crossref(conn, a)
    finally:
        conn.close()


@pytest.mark.livedb
def test_distance_travels_with_every_match():
    """A station 3 km from a place and one 48 km away are both 'the nearest
    station'. Dropping the distance once the triplet is resolved turns a weak
    match into a confident-looking one."""
    _skip_unless("nordic")
    rows = places.find_places("nordic", region="Utah")
    assert rows
    assert all(r["snow_station_triplet"] for r in rows)
    assert all(r["snow_station_distance_km"] is not None for r in rows)
    assert all(r["atlas"] == "nordic" for r in rows)


@pytest.mark.livedb
def test_eastern_places_have_no_station_and_say_why():
    _skip_unless("nordic")
    rows = places.find_places("nordic", region="Vermont", with_station_only=False)
    assert rows, "nordic-atlas should hold Vermont areas"
    assert all(r["snow_station_triplet"] is None for r in rows)
    assert all("not an absence of snow" in r["no_station_reason"] for r in rows)


@pytest.mark.livedb
def test_regions_reports_crossref_coverage():
    _skip_unless("splitboard")
    rows = places.regions("splitboard")
    assert rows
    by_region = {r["region"]: r for r in rows}
    assert by_region["UT"]["with_station"] == by_region["UT"]["rows"]
