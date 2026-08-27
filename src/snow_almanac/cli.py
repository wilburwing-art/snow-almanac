"""snow-almanac CLI."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import typer
from rich.console import Console
from rich.table import Table

from . import awdb
from .db import (
    DB_PATH,
    ELEMENTS,
    REPO,
    SNOW_NETWORKS,
    connect,
    load_stations_jsonl,
    sheet_rows,
    stations_near,
    stats,
)
from .crossref import CROSSREF_COLUMNS, TargetSchemaError, crossref as run_crossref
from .export import export_csv, export_json
from .ingest import ingest_dir, ingest_observations

app = typer.Typer(help="Snow telemetry almanac: station registry plus append-only SWE history.")
console = Console(emoji=False)  # station triplets embed ":ID:", which rich renders as an emoji

STATIONS_JSONL = REPO / "data" / "stations" / "stations.jsonl"
OBS_DIR = REPO / "data" / "observations"
VIEWER_PORT = 8753


def _run_id() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


@app.command()
def init() -> None:
    """Create the database and its schema."""
    conn = connect()
    conn.close()
    console.print(f"[green]schema ready[/green] {DB_PATH}")


@app.command("fetch-stations")
def fetch_stations(
    active_only: bool = typer.Option(False, help="Skip retired stations. Off by default: the retired snow-course roster is most of the historical record."),
) -> None:
    """Pull the AWDB roster and write data/stations/stations.jsonl."""
    console.print(f"[cyan]AWDB /stations[/cyan] networks={','.join(SNOW_NETWORKS)}")
    raw = awdb.fetch_stations(SNOW_NETWORKS, active_only=active_only)
    recs = [awdb.station_record(s) for s in raw]
    STATIONS_JSONL.parent.mkdir(parents=True, exist_ok=True)
    with open(STATIONS_JSONL, "w") as fh:
        for r in recs:
            fh.write(json.dumps(r) + "\n")
    console.print(f"[green]wrote[/green] {len(recs)} stations to {STATIONS_JSONL}")


@app.command("load-stations")
def load_stations() -> None:
    """Load data/stations/stations.jsonl into the registry."""
    conn = connect()
    n = load_stations_jsonl(conn, STATIONS_JSONL)
    s = stats(conn)
    console.print(f"[green]loaded[/green] {n} rows")
    console.print(f"  registry: {s['stations']} stations, {s['stations_active']} active, "
                  f"{s['stations_with_coords']} with coordinates")
    console.print(f"  by network: {s['by_network']}")
    conn.close()


@app.command("fetch-obs")
def fetch_obs(
    water_year: int = typer.Option(..., "--water-year", "-y", help="Water year: 1 Oct of the prior year through 30 Sep, clamped to today."),
    network: str = typer.Option("SNTL", help="Registry network to pull. SNOW stations are manual courses with no daily series."),
    active_only: bool = typer.Option(True, help="Only stations still reporting."),
    state: str = typer.Option(None, help="Limit to one state code, for a cheap trial run."),
    limit: int = typer.Option(0, help="Cap station count, for a cheap trial run."),
    resume: bool = typer.Option(False, help="Pull only stations absent from this water year's existing files."),
) -> None:
    """Pull daily values for a water year and write data/observations/<run>.jsonl."""
    conn = connect()
    q = "SELECT triplet FROM station WHERE network = ?"
    params: list = [network]
    if active_only:
        q += " AND active = 1"
    if state:
        q += " AND state = ?"
        params.append(state)
    q += " ORDER BY triplet"
    triplets = [r[0] for r in conn.execute(q, params)]
    conn.close()
    if limit:
        triplets = triplets[:limit]
    if not triplets:
        raise typer.BadParameter(f"no stations matched network={network} state={state}. Run load-stations first.")

    if resume:
        # A batch that fails after retries leaves a hole rather than aborting the
        # run, so the cheap recovery is to diff what landed against what was
        # asked for. Reads the triplet out of each line rather than trusting a
        # run to have finished.
        have: set[str] = set()
        for f in OBS_DIR.glob(f"wy{water_year}-{network.lower()}-*.jsonl"):
            with open(f) as fh:
                for line in fh:
                    if line.strip():
                        have.add(json.loads(line)["triplet"])
        before = len(triplets)
        triplets = [t for t in triplets if t not in have]
        console.print(f"[cyan]resume[/cyan] {before} requested, {len(have)} already on disk, "
                      f"{len(triplets)} to pull")
        if not triplets:
            console.print("[green]nothing missing[/green]")
            return

    begin, end = awdb.water_year_bounds(water_year)
    run_id = _run_id()
    console.print(f"[cyan]AWDB /data[/cyan] {len(triplets)} {network} stations, {begin} to {end}")

    OBS_DIR.mkdir(parents=True, exist_ok=True)
    out = OBS_DIR / f"wy{water_year}-{network.lower()}-{run_id}.jsonl"
    total, failed = 0, []
    # Append per batch. A run that dies partway leaves every completed batch on
    # disk, and `ingest` is idempotent, so a re-run costs only the missing part.
    with open(out, "w") as fh:
        for recs, failed_chunk in awdb.fetch_data(triplets, ELEMENTS, begin, end, run_id):
            for r in recs:
                fh.write(json.dumps(r) + "\n")
            fh.flush()
            total += len(recs)
            failed.extend(failed_chunk)

    if total == 0:
        # A --resume that recovers nothing would otherwise leave an empty file
        # that the next --resume has to glob and read.
        out.unlink()
        console.print("[yellow]no values returned, removed the empty output file[/yellow]")
    else:
        console.print(f"[green]wrote[/green] {total} values to {out}")
    if failed:
        # Triplets embed a state code that rich reads as markup: ":ID:" renders
        # as an emoji, so an Idaho station comes out as "1305<emoji>SNTL".
        console.print(f"[red]{len(failed)} stations AWDB could not serve[/red]: "
                      + ", ".join(failed) )
        console.print("[dim]Each was isolated by bisection and fails on its own, so a re-run "
                      "will not recover it. Re-run with --resume once AWDB fixes the station.[/dim]")
        raise typer.Exit(code=1)


@app.command()
def ingest(path: Path = typer.Argument(None, help="One JSONL file. Omit to ingest every file in data/observations/.")) -> None:
    """Load observation JSONL into the database."""
    conn = connect()
    reports = [ingest_observations(conn, path)] if path else ingest_dir(conn, OBS_DIR)
    if not reports:
        console.print("[yellow]no observation files found[/yellow]")
    for rep in reports:
        console.print(
            f"  {rep['file']}: inserted {rep['inserted']}, duplicate {rep['skipped_duplicate']}, "
            f"orphan {rep['orphan_station']}, null value {rep['null_value']}"
        )
    s = stats(conn)
    console.print(f"[green]total[/green] {s['observations']} observations across "
                  f"{s['stations_reporting']} stations, {s['date_range'][0]} to {s['date_range'][1]}")
    conn.close()


@app.command()
def rebuild() -> None:
    """Wipe observations and replay every JSONL. Idempotent by construction."""
    conn = connect()
    conn.execute("DELETE FROM snow_observation")
    conn.commit()
    load_stations_jsonl(conn, STATIONS_JSONL)
    for rep in ingest_dir(conn, OBS_DIR):
        console.print(f"  {rep['file']}: inserted {rep['inserted']}")
    console.print(f"[green]rebuilt[/green] {stats(conn)['observations']} observations")
    conn.close()


def parse_coords(text: str) -> tuple[float, float]:
    """Parse "lat,lon".

    A single argument rather than two, because a bare negative longitude looks
    like an option to the parser: `near 40.58 -111.65` fails with "No such
    option: -1", and `--` only helps when every option already precedes it.
    """
    parts = [p.strip() for p in text.replace(" ", "").split(",")]
    if len(parts) != 2:
        raise typer.BadParameter(f'expected "lat,lon", got {text!r}')
    try:
        lat, lon = float(parts[0]), float(parts[1])
    except ValueError:
        raise typer.BadParameter(f'expected two numbers in "lat,lon", got {text!r}')
    if not (-90 <= lat <= 90) or not (-180 <= lon <= 180):
        raise typer.BadParameter(f"coordinates out of range: {lat}, {lon}")
    return lat, lon


@app.command()
def near(
    at: str = typer.Argument(..., metavar="LAT,LON", help='Coordinate pair, e.g. "40.5829,-111.6551".'),
    radius_km: float = typer.Option(25.0, "--radius", "-r"),
    elevation_ft: float = typer.Option(None, "--elevation", "-e", help="Elevation of the place, to report the delta."),
    network: str = typer.Option(None, help="Restrict to one network."),
    limit: int = typer.Option(10, "-n"),
    as_json: bool = typer.Option(False, "--json", help="Machine-readable, for a crossref script."),
) -> None:
    """Stations near a coordinate, nearest first. This is the atlas join."""
    lat, lon = parse_coords(at)
    conn = connect()
    rows = stations_near(conn, lat, lon, radius_km, elevation_ft, network, True, limit)
    wanted = {x["triplet"] for x in rows}
    current = {r["triplet"]: r for r in sheet_rows(conn, reporting_only=True) if r["triplet"] in wanted}
    conn.close()
    if as_json:
        for r in rows:
            c = current.get(r["triplet"], {})
            r["wteq_in"] = c.get("wteq_in")
            r["pct_of_median"] = c.get("pct_of_median")
            r["peak_wteq_in"] = c.get("peak_wteq_in")
            r["as_of"] = c.get("as_of")
        print(json.dumps(rows, indent=1))
        return
    t = Table(title=f"stations within {radius_km} km of {lat}, {lon}")
    for col in ("triplet", "name", "net", "km", "elev ft", "delta ft", "SWE in", "% median", "peak in", "as of"):
        t.add_column(col)
    for r in rows:
        c = current.get(r["triplet"], {})
        t.add_row(
            r["triplet"], r["name"], r["network"], f"{r['distance_km']:.1f}",
            _fmt(r["elevation_ft"]), _fmt(r["elevation_delta_ft"]),
            _fmt(c.get("wteq_in")), _fmt(c.get("pct_of_median")),
            _fmt(c.get("peak_wteq_in")), str(c.get("as_of") or "-"),
        )
    console.print(t)
    console.print("[dim]Store distance_km and elevation_delta_ft alongside any crossref id. "
                  "A station 3 km away and 900 m below a resort base measures a different snowpack.[/dim]")


def _fmt(v) -> str:
    return "-" if v is None else (f"{v:g}" if isinstance(v, (int, float)) else str(v))


@app.command()
def sheet(
    state: str = typer.Option(None, help="Limit to one state."),
    reporting_only: bool = typer.Option(True, help="Hide stations with no observations pulled yet."),
    limit: int = typer.Option(40, "-n"),
) -> None:
    """The derived station sheet."""
    conn = connect()
    rows = sheet_rows(conn, reporting_only=reporting_only)
    conn.close()
    if state:
        rows = [r for r in rows if r["state"] == state]
    t = Table(title=f"snow almanac sheet ({len(rows)} stations)")
    for col in ("triplet", "name", "st", "elev ft", "SWE in", "median", "% median", "depth in", "peak in", "peak date", "as of"):
        t.add_column(col)
    for r in rows[:limit]:
        t.add_row(
            r["triplet"], r["name"], r["state"] or "-", _fmt(r["elevation_ft"]),
            _fmt(r["wteq_in"]), _fmt(r["wteq_median_in"]), _fmt(r["pct_of_median"]),
            _fmt(r["snow_depth_in"]), _fmt(r["peak_wteq_in"]), str(r["peak_date"] or "-"),
            str(r["as_of"] or "-"),
        )
    console.print(t)
    if len(rows) > limit:
        console.print(f"[dim]{len(rows) - limit} more, raise -n or run export[/dim]")


@app.command()
def export(
    csv_path: Path = typer.Option(REPO / "exports" / "sheet.csv", "--csv"),
    json_path: Path = typer.Option(None, "--json"),
) -> None:
    """Write the derived sheet to exports/."""
    conn = connect()
    n = export_csv(conn, csv_path)
    console.print(f"[green]wrote[/green] {n} rows to {csv_path}")
    if json_path:
        export_json(conn, json_path)
        console.print(f"[green]wrote[/green] {n} rows to {json_path}")
    conn.close()


@app.command()
def crossref(
    target: Path = typer.Option(..., help="Sibling atlas SQLite file to write into."),
    table: str = typer.Option(..., help="Table in the target, e.g. resort."),
    id_col: str = typer.Option(..., "--id-col", help="Primary key column of that table."),
    lat_col: str = typer.Option("lat", "--lat-col"),
    lng_col: str = typer.Option("lng", "--lng-col"),
    elev_col: str = typer.Option(None, "--elev-col", help="Elevation column. Omit when the table has none; the delta is then written NULL."),
    elev_unit: str = typer.Option("ft", "--elev-unit", help="Unit of --elev-col: ft or m. ski-atlas stores metres."),
    radius_km: float = typer.Option(25.0, "--radius", "-r"),
    where: str = typer.Option(None, help="Extra SQL predicate, e.g. \"superseded_by IS NULL\"."),
    reporting_only: bool = typer.Option(True, help="Match only stations that have observations. The timeseries is the point of the join."),
    dry_run: bool = typer.Option(False, "--dry-run", help="Report the match without writing."),
) -> None:
    """Write nearest-station crossref columns into a sibling atlas.

    The target table must already carry the four columns; add them in that
    repo's own migration first. See README "Crossref into the atlases".
    """
    try:
        rep = run_crossref(
            target_db=target, snow_db=DB_PATH, table=table, id_col=id_col,
            lat_col=lat_col, lng_col=lng_col, elev_col=elev_col, elev_unit=elev_unit,
            radius_km=radius_km, where=where, reporting_only=reporting_only,
            dry_run=dry_run,
        )
    except TargetSchemaError as exc:
        console.print(f"[red]{exc}[/red]")
        console.print(f"[dim]columns needed: {', '.join(f'{k} {v}' for k, v in CROSSREF_COLUMNS.items())}[/dim]")
        raise typer.Exit(code=2)
    console.print_json(json.dumps(rep, indent=1))
    if rep["matched"] and not rep["with_elevation_delta"]:
        console.print("[yellow]no elevation delta on any row[/yellow] "
                      "(the target has no usable elevation, so proximity is the only evidence stored)")


@app.command()
def status() -> None:
    """Registry and observation counts."""
    conn = connect()
    s = stats(conn)
    conn.close()
    console.print_json(json.dumps(s, indent=1))


@app.command()
def serve(port: int = typer.Option(VIEWER_PORT)) -> None:
    """Serve the viewer straight from SQLite on http://127.0.0.1:<port>/."""
    import uvicorn
    from .viewer import build_app

    console.print(f"[green]viewer[/green] http://127.0.0.1:{port}/")
    uvicorn.run(build_app(), host="127.0.0.1", port=port, log_level="warning")


def main() -> None:
    app()


if __name__ == "__main__":
    main()
