"""The timing layer: what was it like here, and when.

Every other store in this portfolio answers "what is there". This one answers
"what was it like, and when", and that only became askable once ten water years
landed. A registry with one season attached cannot compare anything.

Two capabilities:

  `normals`       the per-day-of-water-year distribution at one station, across
                  the years on hand. Ten years is NOT a climatological normal,
                  which is thirty, so every result carries its year count and
                  the word "normal" never appears unqualified.

  `years_meeting` given an element, a threshold and a window, which water years
                  met it at this station. Returns the years, not just a count:
                  "7 of 10" is a number to trust, "2019, 2021, 2022 ..." is a
                  number to check.

Three rules hold everywhere in this module.

1. Every value passes `quality.is_plausible` before it is counted. The gate is
   imported, never re-expressed as a WHERE clause here.

2. Every query takes the newest row per (triplet, obs_date, element) before
   aggregating. `idx_obs_identity` keys on the value, so a re-fetch of a year
   AWDB has since revised would land a second row for the same day rather than
   replacing the first. There are 0 such collisions today, and an average
   written without the dedup would double-count them the day there is one.

3. The denominator is what the station actually has, never the number of years
   requested. A station that came online in 2019 has six years, not ten, and
   "3 of 10" for it is a wrong answer rather than a partial one. Years with no
   usable reading in the window come back in `years_no_data` and are excluded
   from the denominator.
"""

from __future__ import annotations

import math
import sqlite3
from calendar import monthrange
from dataclasses import dataclass
from datetime import date, timedelta

from .quality import bounds, plausible_sql

# A water year runs 1 Oct of the prior calendar year through 30 Sep, the same
# convention awdb.water_year_bounds already fetches on.
WATER_YEAR_START = (10, 1)

# AWDB's snow networks stop at the 100th meridian. A place east of it can never
# match a station, which is a property of the source and not a gap to fill, so
# a caller that returns nothing there should say which of the two it is.
AWDB_EAST_LIMIT_LON = -100.0

# What a real climatological normal takes. Anything shorter is a sample and is
# labelled as one in every output.
CLIMATOLOGICAL_NORMAL_YEARS = 30


class WindowError(ValueError):
    pass


def water_year(d: date) -> int:
    return d.year + 1 if (d.month, d.day) >= WATER_YEAR_START else d.year


def water_year_span(wy: int) -> tuple[date, date]:
    return date(wy - 1, *WATER_YEAR_START), date(wy, 9, 30)


def thanksgiving(year: int) -> date:
    """US Thanksgiving: the fourth Thursday of November.

    A moving date, which is why `--by thanksgiving` resolves per water year
    rather than being flattened to one month-day. In 2019 it was 28 November
    and in 2024 it was the 28th as well, but in 2018 it was the 22nd: six days
    of late-November snowfall separate those two questions.
    """
    first = date(year, 11, 1)
    offset = (3 - first.weekday()) % 7  # weekday 3 is Thursday
    return first + timedelta(days=offset + 21)


NAMED_DAYS = {"thanksgiving": thanksgiving}


def resolve_day(spec: str, wy: int) -> date:
    """A day within water year `wy`, given "MM-DD" or a named day.

    "MM-DD" is placed in the correct calendar year for its water year: 11-27
    falls in wy-1 because November precedes October's rollover, 03-15 falls in
    wy itself.
    """
    key = spec.strip().lower()
    if key in NAMED_DAYS:
        d = NAMED_DAYS[key](wy - 1)
        if water_year(d) != wy:  # a named day outside the water year it was asked for
            raise WindowError(f"{spec!r} for water year {wy} resolves to {d}, outside that year")
        return d
    parts = key.split("-")
    if len(parts) != 2:
        raise WindowError(
            f'expected "MM-DD" or one of {sorted(NAMED_DAYS)}, got {spec!r}'
        )
    try:
        month, day = int(parts[0]), int(parts[1])
    except ValueError:
        raise WindowError(f'expected "MM-DD", got {spec!r}') from None
    if not 1 <= month <= 12:
        raise WindowError(f"month {month} out of range in {spec!r}")
    year = wy - 1 if (month, 1) >= WATER_YEAR_START else wy
    last = monthrange(year, month)[1]
    if not 1 <= day <= last:
        # 02-29 in a non-leap water year is the honest case here: clamp to the
        # 28th rather than raising, so a ten-year sweep does not lose the years
        # that have no 29th.
        if (month, day) == (2, 29):
            day = 28
        else:
            raise WindowError(f"day {day} out of range for month {month} in {spec!r}")
    return date(year, month, day)


@dataclass(frozen=True)
class Window:
    """One water year's slice of the calendar, plus how it was asked for."""
    water_year: int
    start: date
    end: date


def build_windows(
    water_years: list[int],
    on: str | None = None,
    by: str | None = None,
    window: str | None = None,
) -> list[Window]:
    """Resolve a window spec into one concrete date range per water year.

    Ranges are built per year rather than as a month-day predicate because a
    named day moves (Thanksgiving is 22 November in 2018 and 28 November in
    2019) and because a window that crosses the new year ("12-15:01-15") has no
    single month-day expression.

      on      one day, e.g. "11-27" or "thanksgiving"
      by      water-year start through that day inclusive, the "had it by X" form
      window  "MM-DD:MM-DD", start through end, wrapping into the next calendar
              year when the end month precedes the start month
    """
    given = [x for x in (on, by, window) if x]
    if len(given) != 1:
        raise WindowError("give exactly one of --on, --by or --window")
    out = []
    for wy in water_years:
        if on:
            d = resolve_day(on, wy)
            out.append(Window(wy, d, d))
        elif by:
            out.append(Window(wy, date(wy - 1, *WATER_YEAR_START), resolve_day(by, wy)))
        else:
            parts = window.split(":")
            if len(parts) != 2:
                raise WindowError(f'expected "MM-DD:MM-DD", got {window!r}')
            start, end = resolve_day(parts[0], wy), resolve_day(parts[1], wy)
            if end < start:
                raise WindowError(
                    f"window {window!r} ends before it starts in water year {wy} "
                    f"({start} to {end}). A window crossing 30 September spans two "
                    f"water years and this layer does not straddle them."
                )
            out.append(Window(wy, start, end))
    return out


def db_water_years(conn: sqlite3.Connection) -> list[int]:
    """Every water year the database holds an observation in, ascending.

    Read from the data rather than assumed, so a partial first or last year is
    visible instead of being counted as whole.
    """
    lo, hi = conn.execute(
        "SELECT MIN(obs_date), MAX(obs_date) FROM snow_observation"
    ).fetchone()
    if lo is None:
        return []
    return list(range(water_year(date.fromisoformat(lo)), water_year(date.fromisoformat(hi)) + 1))


def _percentile(sorted_vals: list[float], q: float) -> float | None:
    """Linear interpolation between order statistics, the same convention numpy
    calls "linear". Written out rather than pulled in: this module has no other
    reason to depend on numpy."""
    if not sorted_vals:
        return None
    if len(sorted_vals) == 1:
        return sorted_vals[0]
    pos = q * (len(sorted_vals) - 1)
    lo, hi = math.floor(pos), math.ceil(pos)
    if lo == hi:
        return sorted_vals[int(pos)]
    return sorted_vals[lo] + (sorted_vals[hi] - sorted_vals[lo]) * (pos - lo)


# Newest row per (triplet, obs_date), gated, for one element. Every aggregate
# below is built on this rather than on snow_observation directly.
#
# INDEXED BY is not decoration. Left to itself the planner picks idx_obs_element
# for `element = ? AND triplet = ?` and scans 3.4 million rows to find one
# station's 3,650, because the database has never been ANALYZEd and both
# predicates look equally cheap to it. Pinning the station index took one
# station's normals from 24 seconds to under one. It also fails loudly if the
# index is ever renamed, which a hint that silently stopped applying would not.
def _gated_days_sql(element: str) -> str:
    return f"""
    WITH gated AS (
        SELECT triplet, obs_date, value,
               ROW_NUMBER() OVER (
                   PARTITION BY triplet, obs_date
                   ORDER BY retrieved_at DESC, obs_id DESC
               ) AS rn
        FROM snow_observation INDEXED BY idx_obs_station_date
        WHERE triplet = :triplet
          AND element = :element
          AND {plausible_sql(element)}
    )
    SELECT triplet, obs_date, value FROM gated WHERE rn = 1
    """


def normals(
    conn: sqlite3.Connection,
    triplet: str,
    element: str = "WTEQ",
    days: list[str] | None = None,
) -> dict:
    """Per-day-of-water-year distribution at one station.

    `days` filters to specific "MM-DD" keys; omit it for every day the station
    reported. The day key is month-day rather than an integer day-of-water-year
    so that 29 February needs no leap alignment: it simply shows up with two or
    three years behind it instead of ten, and `n_years` on the row says so.
    """
    b = bounds(element)
    rows = conn.execute(
        _gated_days_sql(element), {"element": element, "triplet": triplet}
    ).fetchall()

    by_day: dict[str, list[tuple[int, float]]] = {}
    years: set[int] = set()
    for r in rows:
        d = date.fromisoformat(r["obs_date"])
        wy = water_year(d)
        years.add(wy)
        by_day.setdefault(f"{d.month:02d}-{d.day:02d}", []).append((wy, r["value"]))

    wanted = set(days) if days else None
    out_days = []
    for md in sorted(by_day, key=_water_year_sort_key):
        if wanted and md not in wanted:
            continue
        pairs = sorted(by_day[md])
        vals = sorted(v for _, v in pairs)
        out_days.append({
            "md": md,
            "n_years": len(vals),
            "years": [wy for wy, _ in pairs],
            "min": vals[0],
            "p25": round(_percentile(vals, 0.25), 2),
            "median": round(_percentile(vals, 0.50), 2),
            "p75": round(_percentile(vals, 0.75), 2),
            "max": vals[-1],
        })

    n_years = len(years)
    return {
        "triplet": triplet,
        "element": element,
        "element_unit": b.unit,
        "water_years": sorted(years),
        "n_water_years": n_years,
        "baseline_caveat": baseline_caveat(n_years),
        "gate": {"low": b.low, "high": b.high},
        "days": out_days,
    }


def baseline_caveat(n_years: int) -> str:
    """The sentence that stops a ten-year median being read as a normal.

    It goes on every result rather than in the README, because the number is
    what travels: a median lifted into a trip plan or an atlas cell arrives
    without its documentation.
    """
    if n_years >= CLIMATOLOGICAL_NORMAL_YEARS:
        return (f"{n_years}-year sample, at or past the {CLIMATOLOGICAL_NORMAL_YEARS}-year "
                f"length a climatological normal is defined on.")
    return (f"{n_years}-year sample, NOT a climatological normal. A normal is defined on "
            f"{CLIMATOLOGICAL_NORMAL_YEARS} years; this is {n_years}, so read it as "
            f"'the median of the {n_years} years on hand' and nothing stronger.")


def _water_year_sort_key(md: str) -> tuple[int, int]:
    m, d = int(md[:2]), int(md[3:])
    return (m - WATER_YEAR_START[0]) % 12, d


EXTREME_FOR = {
    ("ge", "any"): "MAX",   # any day reached the threshold
    ("ge", "all"): "MIN",   # the worst day still reached it
    ("le", "any"): "MIN",
    ("le", "all"): "MAX",
}


def years_meeting(
    conn: sqlite3.Connection,
    triplets: list[str],
    element: str,
    threshold: float,
    windows: list[Window],
    op: str = "ge",
    mode: str = "any",
    min_days: int = 1,
) -> dict[str, dict]:
    """Which water years met `threshold` in `windows`, per station.

    `mode` is what "met" means over a multi-day window: "any" is at least one
    day (had it by Thanksgiving), "all" is every reporting day (held it through
    February). `op` is the direction, "ge" for depth and "le" for temperature.

    `min_days` is the guard against a window carried by a single reading: a
    year with fewer reporting days than this counts as no data, not as a miss,
    and lands in `years_no_data`.
    """
    if op not in ("ge", "le"):
        raise ValueError(f"op must be 'ge' or 'le', got {op!r}")
    if mode not in ("any", "all"):
        raise ValueError(f"mode must be 'any' or 'all', got {mode!r}")
    if not triplets:
        return {}
    extreme = EXTREME_FOR[(op, mode)]
    order = "DESC" if extreme == "MAX" else "ASC"

    conn.execute("DROP TABLE IF EXISTS temp._tq")
    conn.execute("CREATE TEMP TABLE _tq (triplet TEXT PRIMARY KEY)")
    conn.executemany("INSERT OR IGNORE INTO _tq VALUES (?)", [(t,) for t in triplets])
    conn.execute("DROP TABLE IF EXISTS temp._win")
    conn.execute("CREATE TEMP TABLE _win (water_year INT, start_date TEXT, end_date TEXT)")
    conn.executemany(
        "INSERT INTO _win VALUES (?, ?, ?)",
        [(w.water_year, w.start.isoformat(), w.end.isoformat()) for w in windows],
    )

    # CROSS JOIN, and the order it forces, is the whole performance story here.
    # INDEXED BY alone is not enough: it pins which index snow_observation uses
    # but not the join order, and the planner made snow_observation the outer
    # loop and full-scanned all 13.4 million index entries to find the 16
    # stations asked for. 20.7 seconds. SQLite does not reorder a CROSS JOIN, so
    # writing the two small tables first turns the same query into one index
    # range per (station, window): 218 rows in 0.005 seconds.
    sql = f"""
    WITH raw AS (
        SELECT o.triplet, w.water_year, o.obs_date, o.value, o.retrieved_at, o.obs_id
        FROM _tq q
        CROSS JOIN _win w
        CROSS JOIN snow_observation o INDEXED BY idx_obs_station_date
          ON o.triplet = q.triplet
         AND o.obs_date BETWEEN w.start_date AND w.end_date
        WHERE o.element = :element
          AND {plausible_sql(element, 'o.value')}
    ),
    newest AS (
        SELECT triplet, water_year, obs_date, value,
               ROW_NUMBER() OVER (
                   PARTITION BY triplet, water_year, obs_date
                   ORDER BY retrieved_at DESC, obs_id DESC
               ) AS rn
        FROM raw
    ),
    ranked AS (
        SELECT triplet, water_year, obs_date, value,
               COUNT(*)     OVER (PARTITION BY triplet, water_year) AS n_days,
               ROW_NUMBER() OVER (
                   PARTITION BY triplet, water_year
                   ORDER BY value {order}, obs_date ASC
               ) AS vr
        FROM newest WHERE rn = 1
    )
    SELECT triplet, water_year, n_days, value AS extreme_value, obs_date AS extreme_date
    FROM ranked WHERE vr = 1
    """
    hits = conn.execute(sql, {"element": element}).fetchall()

    out: dict[str, dict] = {
        t: {
            "triplet": t, "element": element, "threshold": threshold, "op": op,
            "mode": mode, "min_days": min_days,
            "per_year": [], "years_met": [], "years_missed": [], "years_no_data": [],
        }
        for t in triplets
    }
    seen: set[tuple[str, int]] = set()
    for r in hits:
        rec = out[r["triplet"]]
        seen.add((r["triplet"], r["water_year"]))
        if r["n_days"] < min_days:
            rec["years_no_data"].append(r["water_year"])
            rec["per_year"].append({
                "water_year": r["water_year"], "n_days": r["n_days"],
                "value": r["extreme_value"], "value_date": r["extreme_date"],
                "met": None, "reason": f"only {r['n_days']} reporting day(s), below --min-days {min_days}",
            })
            continue
        met = (r["extreme_value"] >= threshold) if op == "ge" else (r["extreme_value"] <= threshold)
        (rec["years_met"] if met else rec["years_missed"]).append(r["water_year"])
        rec["per_year"].append({
            "water_year": r["water_year"], "n_days": r["n_days"],
            "value": r["extreme_value"], "value_date": r["extreme_date"], "met": met,
        })

    for t, rec in out.items():
        for w in windows:
            if (t, w.water_year) not in seen:
                rec["years_no_data"].append(w.water_year)
                rec["per_year"].append({
                    "water_year": w.water_year, "n_days": 0, "value": None,
                    "value_date": None, "met": None,
                    "reason": "no plausible reading in the window",
                })
        for k in ("years_met", "years_missed", "years_no_data"):
            rec[k] = sorted(rec[k])
        rec["per_year"].sort(key=lambda x: x["water_year"])
        rec["met"] = len(rec["years_met"])
        # The denominator is the years this station could actually answer for.
        # Dividing by len(windows) would report a station that came online in
        # 2019 as failing the years it did not exist for.
        rec["denominator"] = len(rec["years_met"]) + len(rec["years_missed"])
        rec["years_requested"] = len(windows)
        rec["short_record"] = rec["denominator"] < len(windows)
        rec["summary"] = (
            f"{rec['met']} of {rec['denominator']} years"
            + (f" (asked for {len(windows)}; {len(rec['years_no_data'])} had no usable reading)"
               if rec["short_record"] else "")
        )
    return out


def element_record(conn: sqlite3.Connection, triplets: list[str], element: str) -> dict[str, dict]:
    """First and last date each station reported a plausible value of `element`.

    The window query alone cannot tell "this station has no November record"
    from "this station has no record at all", and those are different answers.
    """
    if not triplets:
        return {}
    conn.execute("DROP TABLE IF EXISTS temp._tr")
    conn.execute("CREATE TEMP TABLE _tr (triplet TEXT PRIMARY KEY)")
    conn.executemany("INSERT OR IGNORE INTO _tr VALUES (?)", [(t,) for t in triplets])
    rows = conn.execute(
        f"""SELECT o.triplet AS triplet, MIN(o.obs_date) AS first_obs,
                   MAX(o.obs_date) AS last_obs, COUNT(*) AS n_days
            FROM _tr r
            CROSS JOIN snow_observation o INDEXED BY idx_obs_station_date
              ON o.triplet = r.triplet
            WHERE o.element = :element
              AND {plausible_sql(element, 'o.value')}
            GROUP BY o.triplet""",
        {"element": element},
    ).fetchall()
    return {
        r["triplet"]: {
            "first_obs": r["first_obs"], "last_obs": r["last_obs"], "n_days": r["n_days"],
            "first_water_year": water_year(date.fromisoformat(r["first_obs"])),
            "last_water_year": water_year(date.fromisoformat(r["last_obs"])),
        }
        for r in rows
    }
