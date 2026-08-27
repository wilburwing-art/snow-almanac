"""The proximity join: the reason this repo exists."""

from snow_almanac.db import stations_near


def test_returns_all_matches_in_radius(conn):
    rows = stations_near(conn, 40.56914, -111.65852, radius_km=25)
    assert len(rows) == 2  # the two UT stations, not the CO one
    assert rows[0]["distance_km"] == 0.0
    assert rows[0]["triplet"] == "766:UT:SNTL"


def test_radius_excludes(conn):
    assert stations_near(conn, 40.56914, -111.65852, radius_km=2) == [
        r for r in stations_near(conn, 40.56914, -111.65852, radius_km=2)
    ]
    assert len(stations_near(conn, 40.56914, -111.65852, radius_km=2)) == 1


def test_elevation_delta_reported_when_given(conn):
    rows = stations_near(conn, 40.56914, -111.65852, radius_km=25, elevation_ft=9170)
    assert rows[1]["elevation_delta_ft"] == -1170


def test_elevation_delta_none_when_not_given(conn):
    rows = stations_near(conn, 40.56914, -111.65852, radius_km=25)
    assert all(r["elevation_delta_ft"] is None for r in rows)


def test_network_filter(conn):
    assert stations_near(conn, 39.0, -106.0, radius_km=50, network="SNTL") == []
    assert len(stations_near(conn, 39.0, -106.0, radius_km=50, network="SNOW")) == 1


def test_parse_coords_accepts_negative_longitude():
    from snow_almanac.cli import parse_coords
    assert parse_coords("40.5829,-111.6551") == (40.5829, -111.6551)
    assert parse_coords(" 40.5829 , -111.6551 ") == (40.5829, -111.6551)


def test_parse_coords_rejects_junk():
    import typer
    import pytest as _pytest
    from snow_almanac.cli import parse_coords
    for bad in ("40.58", "a,b", "40,-111,9", "95.0,-111.0"):
        with _pytest.raises(typer.BadParameter):
            parse_coords(bad)
