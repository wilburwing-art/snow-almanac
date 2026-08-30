"""Schema, connection, and the read-time derived queries.

Two tables carry everything: `station` is the curated registry (the index),
`snow_observation` is append-only telemetry. No column anywhere stores a
"current" value or a percent of median. Those are computed in SQL at read
time, so the sheet can never disagree with the observation history.

`snow_observation.median` is the one number that looks derived and is not.
AWDB supplies it per date (the 1991-2020 normal for that station and day) and
we store it verbatim as an upstream reference, the same way price-almanac
stores catalog list price alongside observed retail prices. The metric derived
from it, `pct_of_median`, is computed below and never stored.
"""

import json
import sqlite3
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
DB_PATH = REPO / "data" / "snow.db"

# Networks in AWDB whose stations measure snow. SCAN, USGS, COOP, BOR and the
# rest of the AWDB roster are excluded: they answer soil, streamflow, and
# general climate questions.
SNOW_NETWORKS = ("SNTL", "SNOW", "SNTLT", "MSNT")

# Elements pulled. WTEQ is the one that matters for the atlas join; the others
# give it context. Units come back from the API per element and are stored on
# the row rather than assumed.
ELEMENTS = ("WTEQ", "SNWD", "PREC", "TOBS")

ELEMENT_LABELS = {
    "WTEQ": "snow water equivalent",
    "SNWD": "snow depth",
    "PREC": "accumulated precipitation",
    "TOBS": "observed air temperature",
}

SCHEMA = """
-- The station registry. One row per telemetry site. `triplet` is AWDB's own
-- stable identifier ("766:UT:SNTL") and is what the atlas repos crossref on,
-- so it is the primary key rather than a locally minted slug.
CREATE TABLE IF NOT EXISTS station (
    triplet       TEXT PRIMARY KEY,
    station_id    TEXT,
    network       TEXT NOT NULL,
    name          TEXT NOT NULL,
    state         TEXT,
    country       TEXT,
    county        TEXT,
    lat           REAL,
    lon           REAL,
    elevation_ft  REAL,
    huc           TEXT,
    operator      TEXT,
    shef_id       TEXT,
    begin_date    TEXT,
    end_date      TEXT,
    active        INTEGER NOT NULL DEFAULT 1,
    added_at      TEXT DEFAULT (date('now'))
);

CREATE INDEX IF NOT EXISTS idx_station_network ON station(network);
CREATE INDEX IF NOT EXISTS idx_station_state   ON station(state);
CREATE INDEX IF NOT EXISTS idx_station_coords  ON station(lat, lon);

-- Append-only. A value AWDB later revises (provisional to validated, or a
-- corrected reading) arrives as an additional row with a newer retrieved_at,
-- and the read-time queries take the newest. Uniqueness includes `value` so a
-- replay of the same JSONL is idempotent while a genuine revision still lands.
--
-- Uniqueness lives in the expression index below rather than in a table-level
-- UNIQUE(...value): SQLite treats NULLs as distinct in a unique index, so a
-- row where AWDB reported no reading escaped the constraint and re-inserted on
-- every replay. That put 97 duplicate rows in the first real ingest here and
-- made a rebuild disagree with an incremental run.
CREATE TABLE IF NOT EXISTS snow_observation (
    obs_id       INTEGER PRIMARY KEY AUTOINCREMENT,
    triplet      TEXT NOT NULL REFERENCES station(triplet),
    obs_date     TEXT NOT NULL,
    element      TEXT NOT NULL,
    value        REAL,
    unit         TEXT NOT NULL,
    median       REAL,
    qc_flag      TEXT,
    qa_flag      TEXT,
    retrieved_at TEXT NOT NULL,
    run_id       TEXT
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_obs_identity
    ON snow_observation(triplet, obs_date, element, COALESCE(value, -9.99e30));

CREATE INDEX IF NOT EXISTS idx_obs_station_date ON snow_observation(triplet, obs_date);
CREATE INDEX IF NOT EXISTS idx_obs_element      ON snow_observation(element, obs_date);
"""


def migrate(conn: sqlite3.Connection) -> list[str]:
    """Add columns introduced after a database was first created.

    CREATE TABLE IF NOT EXISTS leaves an existing table alone, so a new column
    needs an explicit ALTER. Same convention as the sibling atlases.
    """
    applied = []
    for table, column, ddl in [
        ("station", "country", "ALTER TABLE station ADD COLUMN country TEXT"),
    ]:
        cols = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
        if column not in cols:
            conn.execute(ddl)
            applied.append(f"{table}.{column}")
    # Indexes on migrated columns belong here rather than in SCHEMA, which
    # executescript runs before this function and would hit a missing column.
    conn.execute("CREATE INDEX IF NOT EXISTS idx_station_country ON station(country)")

    # A database created before idx_obs_identity existed can hold null-valued
    # duplicates that the index would now reject. Clear them before it is built,
    # keeping the earliest row of each group.
    dupes = conn.execute("""
        SELECT COUNT(*) FROM (SELECT 1 FROM snow_observation WHERE value IS NULL
        GROUP BY triplet, obs_date, element HAVING COUNT(*) > 1)""").fetchone()[0]
    if dupes:
        conn.execute("""
            DELETE FROM snow_observation WHERE obs_id NOT IN (
                SELECT MIN(obs_id) FROM snow_observation WHERE value IS NULL
                GROUP BY triplet, obs_date, element)
            AND value IS NULL""")
        applied.append(f"deduped {dupes} null-valued observation groups")
        conn.commit()
    if applied:
        conn.commit()
    return applied


def connect(path: Path | None = None) -> sqlite3.Connection:
    p = Path(path) if path else DB_PATH
    p.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(p)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 5000")
    conn.executescript(SCHEMA)
    migrate(conn)
    return conn


def connect_ro(path: Path | None = None) -> sqlite3.Connection:
    """A read-only connection that runs no schema work.

    `connect` applies SCHEMA and then `migrate`, and migrate's null-duplicate
    check is a full scan of snow_observation. At 13.4 million rows that is 17
    seconds, which every query command would otherwise pay before reading a
    single value: the normals query it precedes takes 0.02 seconds. Opening
    mode=ro also makes it structurally impossible for a query command to write,
    which is worth having on its own.

    A caller that needs the schema created or migrated wants `connect`.
    """
    p = Path(path) if path else DB_PATH
    if not p.exists():
        raise FileNotFoundError(
            f"no database at {p}. Run `snow-almanac init`, `load-stations` and `ingest` first."
        )
    conn = sqlite3.connect(f"file:{p}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 5000")
    return conn


STATION_FIELDS = (
    "triplet", "station_id", "network", "name", "state", "country", "county", "lat", "lon",
    "elevation_ft", "huc", "operator", "shef_id", "begin_date", "end_date", "active",
)


def upsert_station(conn: sqlite3.Connection, row: dict) -> None:
    """The AWDB roster is the source of truth for station metadata, so a
    re-fetch overwrites. COALESCE keeps an existing coordinate when a later
    roster pull omits one."""
    conn.execute(
        """
        INSERT INTO station (triplet, station_id, network, name, state, country, county, lat, lon,
                             elevation_ft, huc, operator, shef_id, begin_date, end_date, active)
        VALUES (:triplet, :station_id, :network, :name, :state, :country, :county, :lat, :lon,
                :elevation_ft, :huc, :operator, :shef_id, :begin_date, :end_date, :active)
        ON CONFLICT(triplet) DO UPDATE SET
            station_id   = excluded.station_id,
            network      = excluded.network,
            name         = excluded.name,
            state        = excluded.state,
            country      = excluded.country,
            county       = excluded.county,
            lat          = COALESCE(excluded.lat, station.lat),
            lon          = COALESCE(excluded.lon, station.lon),
            elevation_ft = COALESCE(excluded.elevation_ft, station.elevation_ft),
            huc          = excluded.huc,
            operator     = excluded.operator,
            shef_id      = excluded.shef_id,
            begin_date   = excluded.begin_date,
            end_date     = excluded.end_date,
            active       = excluded.active
        """,
        {k: row.get(k) for k in STATION_FIELDS},
    )


def insert_observation(conn: sqlite3.Connection, row: dict) -> int:
    cur = conn.execute(
        """
        INSERT OR IGNORE INTO snow_observation
            (triplet, obs_date, element, value, unit, median, qc_flag, qa_flag, retrieved_at, run_id)
        VALUES
            (:triplet, :obs_date, :element, :value, :unit, :median, :qc_flag, :qa_flag, :retrieved_at, :run_id)
        """,
        row,
    )
    return cur.rowcount


# One row per station carrying its most recent reading of each element, plus
# the water-year peak. Every number here is computed from snow_observation.
SHEET_QUERY = """
WITH newest AS (
    -- Latest retrieval wins for a given (station, date, element), so an AWDB
    -- revision supersedes the provisional row it replaces.
    SELECT triplet, obs_date, element, value, unit, median,
           ROW_NUMBER() OVER (
               PARTITION BY triplet, obs_date, element
               ORDER BY retrieved_at DESC, obs_id DESC
           ) AS rn
    FROM snow_observation
    WHERE value IS NOT NULL
),
current AS (
    SELECT triplet, element, obs_date, value, unit, median,
           ROW_NUMBER() OVER (
               PARTITION BY triplet, element ORDER BY obs_date DESC
           ) AS rn
    FROM newest WHERE rn = 1
),
peak AS (
    SELECT triplet, value AS peak_wteq_in, obs_date AS peak_date,
           ROW_NUMBER() OVER (
               PARTITION BY triplet ORDER BY value DESC, obs_date ASC
           ) AS rn
    FROM newest
    WHERE rn = 1 AND element = 'WTEQ'
),
counts AS (
    SELECT triplet, COUNT(*) AS n_observations,
           MIN(obs_date) AS first_observed, MAX(obs_date) AS last_observed
    FROM snow_observation GROUP BY triplet
)
SELECT s.triplet, s.name, s.network, s.state, s.country, s.county,
       s.lat, s.lon, s.elevation_ft, s.active,
       w.value  AS wteq_in,
       w.median AS wteq_median_in,
       CASE WHEN w.median > 0 THEN ROUND(100.0 * w.value / w.median, 1) END AS pct_of_median,
       d.value  AS snow_depth_in,
       t.value  AS air_temp_f,
       w.obs_date AS as_of,
       p.peak_wteq_in, p.peak_date,
       CAST(julianday('now') - julianday(w.obs_date) AS INTEGER) AS days_since_report,
       c.n_observations, c.first_observed, c.last_observed
FROM station s
LEFT JOIN current w ON w.triplet = s.triplet AND w.element = 'WTEQ' AND w.rn = 1
LEFT JOIN current d ON d.triplet = s.triplet AND d.element = 'SNWD' AND d.rn = 1
LEFT JOIN current t ON t.triplet = s.triplet AND t.element = 'TOBS' AND t.rn = 1
LEFT JOIN peak    p ON p.triplet = s.triplet AND p.rn = 1
LEFT JOIN counts  c ON c.triplet = s.triplet
"""


def sheet_rows(conn: sqlite3.Connection, reporting_only: bool = False) -> list[dict]:
    q = SHEET_QUERY
    if reporting_only:
        q += " WHERE w.value IS NOT NULL"
    q += " ORDER BY s.state, s.name"
    return [dict(r) for r in conn.execute(q).fetchall()]


# The proximity join the atlas repos consume. Haversine in SQL keeps this a
# single query with no Python-side scan of the registry. The bounding-box
# prefilter is what keeps it fast without an R-tree.
NEAR_QUERY = """
SELECT * FROM (
    SELECT s.triplet, s.name, s.network, s.state, s.lat, s.lon, s.elevation_ft,
           s.active,
           ROUND(
             6371.0 * 2 * ASIN(SQRT(
               POWER(SIN(RADIANS(s.lat - :lat) / 2), 2) +
               COS(RADIANS(:lat)) * COS(RADIANS(s.lat)) *
               POWER(SIN(RADIANS(s.lon - :lon) / 2), 2)
             )), 2) AS distance_km,
           ROUND(s.elevation_ft - :elevation_ft, 0) AS elevation_delta_ft
    FROM station s
    WHERE s.lat IS NOT NULL AND s.lon IS NOT NULL
      AND s.lat BETWEEN :lat - :dlat AND :lat + :dlat
      AND s.lon BETWEEN :lon - :dlon AND :lon + :dlon
      AND (:active_only = 0 OR s.active = 1)
      AND (:network IS NULL OR s.network = :network)
)
WHERE distance_km <= :radius_km
ORDER BY distance_km
LIMIT :limit
"""


def stations_near(
    conn: sqlite3.Connection,
    lat: float,
    lon: float,
    radius_km: float = 25.0,
    elevation_ft: float | None = None,
    network: str | None = None,
    active_only: bool = True,
    limit: int = 10,
) -> list[dict]:
    """Stations within radius_km of a point, nearest first.

    `elevation_ft` is optional and only fills `elevation_delta_ft`. Callers
    writing a crossref should store both that delta and `distance_km` next to
    the id. A station 3 km from a resort and 900 m below its base is measuring
    a different snowpack, and distance alone will happily bind the two.
    """
    import math

    dlat = radius_km / 111.0
    coslat = math.cos(math.radians(lat))
    dlon = radius_km / (111.0 * coslat) if abs(coslat) > 1e-6 else 180.0
    params = {
        "lat": lat, "lon": lon, "radius_km": radius_km,
        "dlat": dlat, "dlon": dlon,
        "elevation_ft": elevation_ft if elevation_ft is not None else 0.0,
        "network": network, "active_only": 1 if active_only else 0,
        "limit": limit,
    }
    rows = [dict(r) for r in conn.execute(NEAR_QUERY, params).fetchall()]
    if elevation_ft is None:
        for r in rows:
            r["elevation_delta_ft"] = None
    return rows


def stats(conn: sqlite3.Connection) -> dict:
    g = lambda q: conn.execute(q).fetchone()[0]
    by_network = {
        r["network"]: r["n"]
        for r in conn.execute(
            "SELECT network, COUNT(*) AS n FROM station GROUP BY network ORDER BY n DESC"
        )
    }
    return {
        "stations": g("SELECT COUNT(*) FROM station"),
        "stations_active": g("SELECT COUNT(*) FROM station WHERE active = 1"),
        "stations_with_coords": g("SELECT COUNT(*) FROM station WHERE lat IS NOT NULL AND lon IS NOT NULL"),
        "by_network": by_network,
        "observations": g("SELECT COUNT(*) FROM snow_observation"),
        "stations_reporting": g("SELECT COUNT(DISTINCT triplet) FROM snow_observation"),
        "date_range": (
            g("SELECT COALESCE(MIN(obs_date), '') FROM snow_observation"),
            g("SELECT COALESCE(MAX(obs_date), '') FROM snow_observation"),
        ),
    }


def load_stations_jsonl(conn: sqlite3.Connection, path: Path) -> int:
    n = 0
    with open(path) as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            upsert_station(conn, json.loads(line))
            n += 1
    conn.commit()
    return n
