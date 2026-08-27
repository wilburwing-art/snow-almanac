"""Write a nearest-station crossref into a sibling atlas.

The atlas repos own their schema: this refuses to run unless the target table
already carries the four crossref columns, added by that repo's own additive
migration. It only fills them.

One implementation lives here rather than three copies of the same haversine in
ski-atlas, nordic-atlas and splitboard-atlas. The convention those repos use for
sibling links (`trailhead_id`, `hut_id`, `ski_resort_crossref`) is a plain
string id with no cross-database foreign key, and that holds here.

The match is algorithmic, the same standing as `splitboard_atlas.accident
.zone_id`. `distance_km` and `elevation_delta_ft` are written alongside the id
so the doubt travels with it: a station 3 km from a resort and 900 m below its
base is measuring a different snowpack, and distance alone will bind the two.
"""

from __future__ import annotations

import sqlite3
from datetime import date
from pathlib import Path

M_TO_FT = 3.28084

CROSSREF_COLUMNS = {
    "snow_station_triplet": "TEXT",
    "snow_station_distance_km": "REAL",
    "snow_station_elevation_delta_ft": "REAL",
    "snow_station_matched_at": "TEXT",
}


class TargetSchemaError(RuntimeError):
    pass


def _check_target(conn: sqlite3.Connection, table: str) -> None:
    have = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
    if not have:
        raise TargetSchemaError(f"table {table!r} does not exist in the target database")
    missing = [c for c in CROSSREF_COLUMNS if c not in have]
    if missing:
        raise TargetSchemaError(
            f"{table} is missing {missing}. Add them in that repo's own additive "
            f"migration (its _ensure_columns / migrate function), then re-run. "
            f"This tool fills the columns; the atlas repo owns them."
        )


# Nearest reporting station to one point. The bbox predicate is what lets the
# index on station(lat, lon) do the work; without it this is a full scan per row.
NEAREST = """
SELECT triplet, name, network, elevation_ft, distance_km FROM (
    SELECT s.triplet, s.name, s.network, s.elevation_ft,
           6371.0 * 2 * ASIN(SQRT(
             POWER(SIN(RADIANS(s.lat - :lat) / 2), 2) +
             COS(RADIANS(:lat)) * COS(RADIANS(s.lat)) *
             POWER(SIN(RADIANS(s.lon - :lon) / 2), 2)
           )) AS distance_km
    FROM snow.station s
    WHERE s.lat BETWEEN :lat - :dlat AND :lat + :dlat
      AND s.lon BETWEEN :lon - :dlon AND :lon + :dlon
      AND s.active = 1
      AND (:reporting_only = 0 OR s.triplet IN (SELECT triplet FROM reporting))
)
WHERE distance_km <= :radius_km
ORDER BY distance_km
LIMIT 1
"""


def crossref(
    target_db: Path,
    snow_db: Path,
    table: str,
    id_col: str,
    lat_col: str = "lat",
    lng_col: str = "lng",
    elev_col: str | None = None,
    elev_unit: str = "ft",
    radius_km: float = 25.0,
    where: str | None = None,
    reporting_only: bool = True,
    dry_run: bool = False,
    progress_every: int = 5000,
) -> dict:
    """Match every row of `table` to its nearest station and write the columns.

    `elev_col` may be None: nordic-atlas has no elevation column at all, and
    splitboard-atlas's elevation_band_*_ft are empty on all 120 zones. In both
    cases `snow_station_elevation_delta_ft` is written NULL rather than derived
    from something else, so an absent delta stays distinguishable from a
    measured zero.
    """
    import math

    if elev_unit not in ("ft", "m"):
        raise ValueError(f"elev_unit must be 'ft' or 'm', got {elev_unit!r}")
    if not Path(snow_db).exists():
        raise FileNotFoundError(
            f"snow-almanac DB not found at {snow_db}. Run its fetch-stations, "
            f"load-stations and ingest first rather than matching against nothing."
        )
    if not Path(target_db).exists():
        raise FileNotFoundError(f"target DB not found at {target_db}")

    conn = sqlite3.connect(target_db)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 5000")
    conn.execute("ATTACH DATABASE ? AS snow", (str(snow_db),))
    try:
        _check_target(conn, table)
        # Materialise the reporting set once. As a correlated subquery inside
        # NEAREST it would re-scan 1.2M observations for every target row.
        conn.execute("CREATE TEMP TABLE reporting AS "
                     "SELECT DISTINCT triplet FROM snow.snow_observation")
        conn.execute("CREATE UNIQUE INDEX temp.idx_reporting ON reporting(triplet)")
        n_reporting = conn.execute("SELECT COUNT(*) FROM reporting").fetchone()[0]

        sel = f"SELECT {id_col} AS _id, {lat_col} AS _lat, {lng_col} AS _lng"
        sel += f", {elev_col} AS _elev" if elev_col else ", NULL AS _elev"
        sel += f" FROM {table} WHERE {lat_col} IS NOT NULL AND {lng_col} IS NOT NULL"
        if where:
            sel += f" AND ({where})"
        rows = conn.execute(sel).fetchall()

        matched = unmatched = with_delta = 0
        updates = []
        today = date.today().isoformat()
        for i, r in enumerate(rows, 1):
            lat, lon = r["_lat"], r["_lng"]
            dlat = radius_km / 111.0
            coslat = math.cos(math.radians(lat))
            dlon = radius_km / (111.0 * coslat) if abs(coslat) > 1e-6 else 180.0
            hit = conn.execute(NEAREST, {
                "lat": lat, "lon": lon, "dlat": dlat, "dlon": dlon,
                "radius_km": radius_km, "reporting_only": 1 if reporting_only else 0,
            }).fetchone()
            if hit is None:
                unmatched += 1
                updates.append((None, None, None, today, r["_id"]))
                continue
            matched += 1
            delta = None
            if r["_elev"] is not None and hit["elevation_ft"] is not None:
                target_ft = r["_elev"] * (M_TO_FT if elev_unit == "m" else 1.0)
                delta = round(hit["elevation_ft"] - target_ft, 0)
                with_delta += 1
            updates.append((hit["triplet"], round(hit["distance_km"], 2), delta, today, r["_id"]))
            if progress_every and i % progress_every == 0:
                print(f"  {i}/{len(rows)} rows matched")

        if not dry_run:
            conn.executemany(
                f"UPDATE {table} SET snow_station_triplet = ?, snow_station_distance_km = ?, "
                f"snow_station_elevation_delta_ft = ?, snow_station_matched_at = ? "
                f"WHERE {id_col} = ?",
                updates,
            )
            conn.commit()
    finally:
        conn.close()

    return {
        "table": table,
        "rows_considered": len(rows),
        "matched": matched,
        "unmatched": unmatched,
        "with_elevation_delta": with_delta,
        "reporting_stations_available": n_reporting,
        "radius_km": radius_km,
        "written": not dry_run,
    }
