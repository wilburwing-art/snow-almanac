"""Scope assertions. An out-of-scope pull should fail loudly."""

from snow_almanac.db import SNOW_NETWORKS
from snow_almanac.awdb import station_record, water_year_bounds


def test_registry_holds_only_snow_networks(conn):
    nets = {r[0] for r in conn.execute("SELECT DISTINCT network FROM station")}
    assert nets <= set(SNOW_NETWORKS)


def test_active_derived_from_end_date_sentinel():
    from datetime import date
    today = date(2026, 8, 26)
    open_ended = {"stationTriplet": "1:UT:SNTL", "networkCode": "SNTL", "name": "x",
                  "endDate": "2100-01-01 00:00"}
    retired = {"stationTriplet": "2:UT:SNOW", "networkCode": "SNOW", "name": "y",
               "endDate": "1998-06-30 00:00"}
    assert station_record(open_ended, today)["active"] == 1
    assert station_record(retired, today)["active"] == 0


def test_water_year_starts_in_october():
    begin, end = water_year_bounds(2026)
    assert begin == "2025-10-01"
    assert end <= "2026-09-30"
