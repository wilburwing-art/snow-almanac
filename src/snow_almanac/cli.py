"""snow-almanac CLI."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import typer
from rich.console import Console
from rich.table import Table

from . import awdb, places, quality, timing
from .db import (
    DB_PATH,
    ELEMENTS,
    REPO,
    SNOW_NETWORKS,
    connect,
    connect_ro,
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


# ---------------------------------------------------------------------------
# The timing layer. Everything below reads; nothing below writes.
# ---------------------------------------------------------------------------


@app.command()
def gate() -> None:
    """What the physical plausibility gate excludes, per element.

    Run this before trusting any average out of this repo. AWDB's qc_flag does
    not catch physically impossible values, and the crosstab printed here is
    the evidence: the 187 negative snow water equivalents all carry an empty
    flag, and the -415.3 degF reading carries "V" for validated.
    """
    conn = connect_ro()
    rep = quality.gate_report(conn)
    conn.close()
    t = Table(title=f"plausibility gate over {rep['observations']:,} observations")
    for col in ("element", "unit", "bound", "rows", "null", "below", "above", "excluded", "observed range"):
        t.add_column(col)
    for e in rep["per_element"]:
        t.add_row(
            e["element"], e["unit"], f"{e['low']:g} to {e['high']:g}", f"{e['rows']:,}",
            f"{e['null_value']:,}", f"{e['below_floor']:,}", f"{e['above_ceiling']:,}",
            f"{e['excluded']:,}", f"{_fmt(e['observed_min'])} to {_fmt(e['observed_max'])}",
        )
    console.print(t)
    console.print(f"[bold]{rep['excluded_total']:,} rows excluded[/bold] as physically "
                  f"impossible, plus {rep['null_total']:,} rows with no reading at all.")
    for e in rep["per_element"]:
        if e["excluded_qc_flags"]:
            flags = ", ".join(f"{k}={v}" for k, v in e["excluded_qc_flags"].items())
            console.print(f"  {e['element']} excluded rows by qc_flag: {flags}")
    console.print("[dim]A qc_flag filter would not have caught these. The gate is physical, "
                  "not procedural.[/dim]")
    if rep["ungated_elements"]:
        console.print(f"[red]elements with no declared bound[/red]: {rep['ungated_elements']}")
        console.print("[dim]Those rows are excluded from every timing query. Declare a bound "
                      "in quality.BOUNDS.[/dim]")
    for e in rep["per_element"]:
        console.print(f"[dim]{e['element']}: {e['why']}[/dim]")


def _water_years(conn: sqlite3.Connection, last: int) -> list[int]:
    wys = timing.db_water_years(conn)
    if not wys:
        raise typer.BadParameter("the database holds no observations. Run fetch-obs and ingest.")
    return wys[-last:] if last else wys


def _resolve_targets(atlas: str, place: str, place_id: str, region: str, station: str) -> tuple[list[dict], list[dict]]:
    """Return (places, unmatched_places). A bare --station has no atlas row."""
    if station:
        return [{"place_id": station, "name": station, "region": None, "atlas": None,
                 "snow_station_triplet": station, "snow_station_distance_km": None,
                 "snow_station_elevation_delta_ft": None}], []
    if not atlas:
        raise typer.BadParameter("give either --station or --atlas")
    try:
        matched = places.find_places(atlas, search=place, region=region, place_id=place_id,
                                     with_station_only=True)
        unmatched = [r for r in places.find_places(atlas, search=place, region=region,
                                                   place_id=place_id, with_station_only=False)
                     if not r["snow_station_triplet"]]
    except places.AtlasUnavailable as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=2)
    return matched, unmatched


@app.command(name="places")
def places_cmd(
    atlas: str = typer.Option(..., help="nordic, ski or splitboard."),
    place: str = typer.Option(None, "--place", help="Substring of the place name."),
    region: str = typer.Option(None, help="Region in that atlas's own vocabulary; run --list-regions."),
    list_regions: bool = typer.Option(False, "--list-regions", help="Regions this atlas holds, with crossref coverage."),
    include_unmatched: bool = typer.Option(False, "--include-unmatched", help="Also list rows with no station, and why."),
    limit: int = typer.Option(30, "-n"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    """Atlas rows and the snow station each one crossrefs to. Read-only."""
    try:
        if list_regions:
            rows = places.regions(atlas)
            if as_json:
                print(json.dumps(rows, indent=1))
                return
            t = Table(title=f"{places.atlas(atlas).repo} regions")
            for col in ("region", "rows", "with station", "distinct stations"):
                t.add_column(col)
            for r in rows[:limit]:
                t.add_row(str(r["region"]), f"{r['rows']:,}", f"{r['with_station']:,}", f"{r['stations']:,}")
            console.print(t)
            return
        rows = places.find_places(atlas, search=place, region=region,
                                  with_station_only=not include_unmatched)
    except places.AtlasUnavailable as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=2)
    if as_json:
        print(json.dumps(rows, indent=1))
        return
    t = Table(title=f"{places.atlas(atlas).repo}: {len(rows)} rows")
    for col in ("place_id", "name", "region", "station", "km", "delta ft", "note"):
        t.add_column(col)
    for r in rows[:limit]:
        t.add_row(r["place_id"], r["name"], str(r["region"] or "-"),
                  r["snow_station_triplet"] or "-",
                  _fmt(r["snow_station_distance_km"]),
                  _fmt(r["snow_station_elevation_delta_ft"]),
                  r.get("no_station_reason", "")[:60])
    console.print(t)
    if len(rows) > limit:
        console.print(f"[dim]{len(rows) - limit} more, raise -n[/dim]")


@app.command()
def normals(
    station: str = typer.Option(None, help="Station triplet, e.g. 766:UT:SNTL."),
    atlas: str = typer.Option(None, help="Resolve the station from an atlas row instead."),
    place: str = typer.Option(None, "--place", help="Substring of the atlas place name."),
    element: str = typer.Option("WTEQ", help=f"One of {', '.join(ELEMENTS)}."),
    date_md: str = typer.Option(None, "--date", help='One day, "MM-DD".'),
    month: int = typer.Option(None, help="One month, 1 to 12."),
    all_days: bool = typer.Option(False, "--all-days", help="Every day, not just the 1st and 15th."),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    """Per-day distribution across the water years on hand.

    This is a sample, not a climatological normal: a normal is defined on 30
    years and this database holds ten. The year count rides on every row and
    the caveat prints under every table.
    """
    targets, _ = _resolve_targets(atlas, place, None, None, station)
    if not targets:
        console.print("[yellow]no place matched[/yellow]")
        raise typer.Exit(code=1)
    if len(targets) > 1:
        console.print(f"[yellow]{len(targets)} places matched[/yellow]; narrow --place or use --station")
        for r in targets[:10]:
            console.print(f"  {r['name']} ({r['region']}) -> {r['snow_station_triplet']}")
        raise typer.Exit(code=1)
    tgt = targets[0]
    triplet = tgt["snow_station_triplet"]

    conn = connect_ro()
    try:
        # --month and the default anchors filter the finished result; only
        # --date can be pushed down, because the other two need every day
        # present before they can pick from it.
        rep = timing.normals(conn, triplet, element, days=[date_md] if date_md else None)
    except (quality.UnknownElement, timing.WindowError) as exc:
        conn.close()
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=2)
    name_row = conn.execute("SELECT name, state, elevation_ft FROM station WHERE triplet = ?",
                            (triplet,)).fetchone()
    conn.close()
    if not rep["days"]:
        console.print(f"[yellow]no plausible {element} readings at {triplet}[/yellow]")
        raise typer.Exit(code=1)

    rows = rep["days"]
    if month:
        rows = [d for d in rows if int(d["md"][:2]) == month]
    elif not date_md and not all_days:
        rows = [d for d in rows if d["md"][3:] in ("01", "15")]
    if as_json:
        print(json.dumps({**rep, "days": rows, "station_name": name_row["name"] if name_row else None,
                          "place": tgt["name"] if tgt["atlas"] else None,
                          "atlas": tgt["atlas"],
                          "station_distance_km": tgt["snow_station_distance_km"]}, indent=1))
        return

    title = f"{triplet} {name_row['name'] if name_row else ''} {element} ({rep['element_unit']})"
    if tgt["atlas"]:
        title += f"\nfor {tgt['name']}, {tgt['snow_station_distance_km']:g} km away"
    t = Table(title=title)
    for col in ("day", "years", "min", "p25", "median", "p75", "max"):
        t.add_column(col)
    for d in rows:
        t.add_row(d["md"], str(d["n_years"]), _fmt(d["min"]), _fmt(d["p25"]),
                  _fmt(d["median"]), _fmt(d["p75"]), _fmt(d["max"]))
    console.print(t)
    console.print(f"water years {rep['water_years'][0]} to {rep['water_years'][-1]} "
                  f"({rep['n_water_years']} of them)")
    console.print(f"[yellow]{rep['baseline_caveat']}[/yellow]")
    if not all_days and not date_md and not month:
        console.print("[dim]1st and 15th of each month; --all-days for every day, "
                      "--month N for one month, --date MM-DD for one.[/dim]")


@app.command(name="years-meeting")
def years_meeting_cmd(
    element: str = typer.Option("SNWD", help=f"One of {', '.join(ELEMENTS)}."),
    threshold: float = typer.Option(..., help="The value that counts as met, in the element's own unit."),
    on: str = typer.Option(None, help='One day: "11-27" or "thanksgiving".'),
    by: str = typer.Option(None, help='Water-year start through this day: "thanksgiving", "12-25".'),
    window: str = typer.Option(None, help='Explicit range: "12-15:02-28".'),
    op: str = typer.Option("ge", help="ge for at or above the threshold, le for at or below."),
    mode: str = typer.Option("any", help="any: one qualifying day is enough. all: every reporting day must qualify."),
    min_days: int = typer.Option(1, "--min-days", help="A year with fewer reporting days counts as no data, not as a miss."),
    last: int = typer.Option(10, help="Most recent N water years. 0 for every year in the database."),
    station: str = typer.Option(None, help="Station triplet."),
    atlas: str = typer.Option(None, help="nordic, ski or splitboard."),
    place: str = typer.Option(None, "--place", help="Substring of the atlas place name."),
    place_id: str = typer.Option(None, "--place-id"),
    region: str = typer.Option(None, help="Region in that atlas's own vocabulary."),
    min_years: int = typer.Option(0, "--min-years", help="Only report places meeting it in at least this many years."),
    limit: int = typer.Option(40, "-n"),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    """How many of the last N water years met a threshold, and which ones.

    The motivating shape: a threshold, a window, and a count of years. The years
    themselves come back rather than only the count, because "7 of 10" is a
    number to trust and "2018, 2019, 2021, 2022, 2023, 2025, 2026" is one to
    check.
    """
    targets, unmatched = _resolve_targets(atlas, place, place_id, region, station)
    if not targets:
        console.print("[yellow]no place with a crossref station matched[/yellow]")
        if unmatched:
            console.print(f"[dim]{len(unmatched)} matching rows have no station. "
                          f"First: {unmatched[0]['no_station_reason']}[/dim]")
        raise typer.Exit(code=1)

    conn = connect_ro()
    try:
        wys = _water_years(conn, last)
        windows = timing.build_windows(wys, on=on, by=by, window=window)
        triplets = sorted({t["snow_station_triplet"] for t in targets})
        result = timing.years_meeting(conn, triplets, element, threshold, windows,
                                      op=op, mode=mode, min_days=min_days)
        record = timing.element_record(conn, triplets, element)
        names = {r["triplet"]: r["name"] for r in
                 conn.execute(f"SELECT triplet, name FROM station WHERE triplet IN "
                              f"({','.join('?' * len(triplets))})", triplets)}
    except (timing.WindowError, quality.UnknownElement, ValueError) as exc:
        conn.close()
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=2)
    conn.close()

    out = []
    for tgt in targets:
        tr = tgt["snow_station_triplet"]
        r = result[tr]
        out.append({
            "place_id": tgt["place_id"], "place": tgt["name"], "region": tgt["region"],
            "atlas": tgt["atlas"],
            "station": tr, "station_name": names.get(tr),
            "station_distance_km": tgt["snow_station_distance_km"],
            "station_elevation_delta_ft": tgt["snow_station_elevation_delta_ft"],
            "met": r["met"], "denominator": r["denominator"],
            "years_requested": r["years_requested"],
            "years_met": r["years_met"], "years_missed": r["years_missed"],
            "years_no_data": r["years_no_data"], "short_record": r["short_record"],
            "summary": r["summary"], "per_year": r["per_year"],
            "station_record": record.get(tr),
        })
    out = [r for r in out if r["met"] >= min_years]
    out.sort(key=lambda r: (-r["met"], -r["denominator"], r["place"] or ""))

    win = windows[0]
    ask = (f"{element} {'>=' if op == 'ge' else '<='} {threshold:g} "
           f"({'any' if mode == 'any' else 'every'} reporting day) "
           f"{'on' if on else 'by' if by else 'during'} "
           f"{on or by or window}")
    if as_json:
        print(json.dumps({
            "question": ask, "water_years": wys,
            "window_example": {"water_year": win.water_year,
                               "start": win.start.isoformat(), "end": win.end.isoformat()},
            "gate": {"low": quality.bounds(element).low, "high": quality.bounds(element).high},
            "baseline_caveat": timing.baseline_caveat(len(wys)),
            "places_without_station": len(unmatched),
            "results": out,
        }, indent=1))
        return

    t = Table(title=f"{ask}\nwater years {wys[0]} to {wys[-1]}")
    single = len(out) == 1
    for col in ("place", "region", "station", "km", "met", "years met"):
        t.add_column(col)
    for r in out[:limit]:
        t.add_row(
            (r["place"] or "")[:34], str(r["region"] or "-"), r["station"],
            _fmt(r["station_distance_km"]),
            f"{r['met']}/{r['denominator']}" + (" *" if r["short_record"] else ""),
            ", ".join(str(y) for y in r["years_met"]) or "-",
        )
    console.print(t)
    if len(out) > limit:
        console.print(f"[dim]{len(out) - limit} more, raise -n or use --json[/dim]")
    if any(r["short_record"] for r in out[:limit]):
        console.print("[yellow]* short record[/yellow]: the denominator is the years that "
                      "station could answer for, not the years asked about.")
        for r in out[:limit]:
            if r["short_record"]:
                rec = r["station_record"]
                span = f"{rec['first_obs']} to {rec['last_obs']}" if rec else "no record of this element"
                console.print(f"  [dim]{r['station']}: no usable reading in "
                              f"{', '.join(str(y) for y in r['years_no_data'])}; "
                              f"{element} record {span}[/dim]")
    if single:
        r = out[0]
        pt = Table(title=f"{r['station']} year by year")
        for col in ("water year", "days", "value", "on", "met"):
            pt.add_column(col)
        for y in r["per_year"]:
            pt.add_row(str(y["water_year"]), str(y["n_days"]), _fmt(y["value"]),
                       str(y["value_date"] or "-"),
                       "yes" if y["met"] else ("no" if y["met"] is False else y.get("reason", "no data")))
        console.print(pt)
    if unmatched:
        console.print(f"[dim]{len(unmatched)} matching atlas rows carry no station. "
                      f"First reason: {unmatched[0]['no_station_reason']}[/dim]")
    console.print(f"[dim]gate: {element} kept between "
                  f"{quality.bounds(element).low:g} and {quality.bounds(element).high:g} "
                  f"{quality.bounds(element).unit}. Run `snow-almanac gate` for what that "
                  f"excludes.[/dim]")
    console.print(f"[yellow]{timing.baseline_caveat(len(wys))}[/yellow]")
