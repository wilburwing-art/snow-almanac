"""Ask the timing question of an atlas row instead of a station triplet.

`snow-almanac crossref` already wrote `snow_station_triplet` into three sibling
atlases. This module reads it back, so "which nordic areas had skiable depth by
Thanksgiving" is a question about nordic areas rather than about
`382:UT:SNTL`.

Every connection here is opened read-only (`mode=ro`). The atlas repos own
their rows; this layer is a reader and cannot become a writer by accident.

The stored distance travels with every answer. A station 3 km from a zone and
one 48 km away are both "the nearest station" and they are not the same claim,
so `snow_station_distance_km` is carried into the output rather than dropped
once the triplet has been resolved. Three British Columbia splitboard zones
share one station at 9, 29 and 48 km, and only the reader can decide which of
those readings is worth acting on.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from pathlib import Path

from .timing import AWDB_EAST_LIMIT_LON

REPOS = Path.home() / "repos"


@dataclass(frozen=True)
class Atlas:
    key: str
    repo: str
    db: Path
    table: str
    id_col: str
    name_col: str
    region_col: str
    lat_col: str = "lat"
    lng_col: str = "lng"
    where: str | None = None
    region_label: str = "region"


ATLASES: dict[str, Atlas] = {
    "nordic": Atlas(
        key="nordic", repo="nordic-atlas", db=REPOS / "nordic-atlas/data/nordic.db",
        table="nordic_area", id_col="nordic_area_id", name_col="name",
        region_col="region", where="superseded_by IS NULL",
    ),
    "ski": Atlas(
        key="ski", repo="ski-atlas", db=REPOS / "ski-atlas/data/ski.db",
        table="resort", id_col="resort_id", name_col="name",
        region_col="region", where="superseded_by IS NULL",
    ),
    "splitboard": Atlas(
        key="splitboard", repo="splitboard-atlas", db=REPOS / "splitboard-atlas/data/splitboard.db",
        table="zone", id_col="zone_id", name_col="name",
        # splitboard-atlas records a two-letter state code where the other two
        # write a full state name, so --region takes the atlas's own vocabulary
        # and `regions` lists it.
        region_col="state", region_label="state",
    ),
}

CROSSREF_COLS = (
    "snow_station_triplet", "snow_station_distance_km",
    "snow_station_elevation_delta_ft", "snow_station_matched_at",
)


class AtlasUnavailable(RuntimeError):
    pass


def open_ro(db: Path) -> sqlite3.Connection:
    if not Path(db).exists():
        raise AtlasUnavailable(f"atlas database not found at {db}")
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 5000")
    return conn


def atlas(key: str) -> Atlas:
    try:
        return ATLASES[key]
    except KeyError:
        raise AtlasUnavailable(
            f"unknown atlas {key!r}; known: {', '.join(sorted(ATLASES))}"
        ) from None


def _check_crossref(conn: sqlite3.Connection, a: Atlas) -> None:
    have = {r[1] for r in conn.execute(f"PRAGMA table_info({a.table})")}
    missing = [c for c in CROSSREF_COLS if c not in have]
    if missing:
        raise AtlasUnavailable(
            f"{a.repo}.{a.table} is missing {missing}. Run "
            f"`uv run snow-almanac crossref --target {a.db} --table {a.table} "
            f"--id-col {a.id_col}` after that repo adds the columns in its own "
            f"migration. Nothing here writes to a sibling atlas."
        )


def no_station_reason(lon: float | None) -> str:
    """Why a row has no station, which is two different answers.

    East of the 100th meridian there is no station to find and there never will
    be: AWDB's snow networks stop there. Reporting that as an empty result reads
    as "no snow", which is a claim about the weather rather than about the
    instrument roster.
    """
    if lon is None:
        return "the atlas row has no coordinate, so no station could be matched"
    if lon > AWDB_EAST_LIMIT_LON:
        return (f"east of {AWDB_EAST_LIMIT_LON:g} longitude, where the AWDB snow networks "
                f"have zero stations. This is a permanent boundary of the source, not a "
                f"gap in coverage and not an absence of snow.")
    return "no reporting station within the radius the crossref ran at"


def regions(key: str) -> list[dict]:
    a = atlas(key)
    conn = open_ro(a.db)
    try:
        _check_crossref(conn, a)
        q = (f"SELECT {a.region_col} AS region, COUNT(*) AS rows, "
             f"COUNT(snow_station_triplet) AS with_station, "
             f"COUNT(DISTINCT snow_station_triplet) AS stations FROM {a.table}")
        if a.where:
            q += f" WHERE {a.where}"
        q += " GROUP BY 1 ORDER BY with_station DESC"
        return [dict(r) for r in conn.execute(q)]
    finally:
        conn.close()


def find_places(
    key: str,
    search: str | None = None,
    region: str | None = None,
    place_id: str | None = None,
    with_station_only: bool = True,
    limit: int = 0,
) -> list[dict]:
    """Atlas rows plus their crossref station.

    `region` matches the atlas's own vocabulary case-insensitively, exactly or
    as a prefix: nordic-atlas writes "Utah" and splitboard-atlas writes "UT",
    and `regions` lists what a given atlas actually holds.
    """
    a = atlas(key)
    conn = open_ro(a.db)
    try:
        _check_crossref(conn, a)
        q = (f"SELECT {a.id_col} AS place_id, {a.name_col} AS name, "
             f"{a.region_col} AS region, {a.lat_col} AS lat, {a.lng_col} AS lng, "
             f"snow_station_triplet, snow_station_distance_km, "
             f"snow_station_elevation_delta_ft, snow_station_matched_at "
             f"FROM {a.table}")
        clauses, params = [], {}
        if a.where:
            clauses.append(f"({a.where})")
        if place_id:
            clauses.append(f"{a.id_col} = :pid")
            params["pid"] = place_id
        if search:
            clauses.append(f"LOWER({a.name_col}) LIKE :q")
            params["q"] = f"%{search.lower()}%"
        if region:
            clauses.append(f"(LOWER({a.region_col}) = :r OR LOWER({a.region_col}) LIKE :rp)")
            params["r"] = region.lower()
            params["rp"] = f"{region.lower()}%"
        if with_station_only:
            clauses.append("snow_station_triplet IS NOT NULL")
        if clauses:
            q += " WHERE " + " AND ".join(clauses)
        q += f" ORDER BY {a.name_col}"
        if limit:
            q += f" LIMIT {int(limit)}"
        rows = [dict(r) for r in conn.execute(q, params)]
    finally:
        conn.close()
    for r in rows:
        r["atlas"] = a.key
        if not r["snow_station_triplet"]:
            r["no_station_reason"] = no_station_reason(r["lng"])
    return rows
