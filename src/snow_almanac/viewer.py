"""FastAPI viewer served straight from SQLite.

No generated data.json. A blob export drifts from the DB between runs and the
sibling atlases have already paid for that failure mode. Connections open
read-only with a busy timeout so the viewer coexists with a running ingest.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from .db import DB_PATH, REPO, SHEET_QUERY, stats

STATIC = REPO / "viewer"


def _ro_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 5000")
    return conn


def build_app() -> FastAPI:
    app = FastAPI(title="snow-almanac viewer")

    @app.get("/api/stats")
    def api_stats():
        with _ro_conn() as conn:
            return stats(conn)

    @app.get("/api/stations")
    def api_stations(
        state: str | None = None,
        network: str | None = None,
        reporting_only: bool = False,
    ):
        q = SHEET_QUERY
        clauses, params = [], {}
        if reporting_only:
            clauses.append("w.value IS NOT NULL")
        if state:
            clauses.append("s.state = :state")
            params["state"] = state
        if network:
            clauses.append("s.network = :network")
            params["network"] = network
        if clauses:
            q += " WHERE " + " AND ".join(clauses)
        q += " ORDER BY s.state, s.name"
        with _ro_conn() as conn:
            return [dict(r) for r in conn.execute(q, params).fetchall()]

    @app.get("/api/stations/{triplet:path}/series")
    def api_series(triplet: str, element: str = Query("WTEQ")):
        """Daily series for one station. The path converter is required: a
        triplet embeds colons and Starlette splits a plain segment before the
        route matches."""
        with _ro_conn() as conn:
            rows = conn.execute(
                """
                SELECT obs_date, value, median, unit, qc_flag
                FROM (
                    SELECT obs_date, value, median, unit, qc_flag,
                           ROW_NUMBER() OVER (
                               PARTITION BY obs_date ORDER BY retrieved_at DESC, obs_id DESC
                           ) AS rn
                    FROM snow_observation
                    WHERE triplet = ? AND element = ?
                )
                WHERE rn = 1 ORDER BY obs_date
                """,
                (triplet, element),
            ).fetchall()
        if not rows:
            raise HTTPException(404, f"no {element} series for {triplet}")
        return JSONResponse([dict(r) for r in rows])

    @app.get("/")
    def index():
        return FileResponse(STATIC / "index.html")

    app.mount("/static", StaticFiles(directory=STATIC), name="static")
    return app
