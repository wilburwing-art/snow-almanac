"""The physical plausibility gate every timing query runs behind.

AWDB's own QC flags do not catch physically impossible readings, so filtering
on `qc_flag` is not a quality gate. Measured against data/snow.db on
2026-08-29, across 13,377,151 observations:

  * 187 rows carry a NEGATIVE snow water equivalent and every one of them has
    an empty qc_flag, so `WHERE qc_flag IN ('V','E','C')` drops them while
    `WHERE qc_flag IS NOT NULL OR qc_flag = ''` keeps them. Either way nothing
    reports that negative snowpack just entered a ten-year median.
  * The coldest air temperature in the corpus is -415.3 degF at Echo Lake,
    Colorado, and it carries qc_flag "V" for validated.
  * The largest snow water equivalent is 816.3 inches at Middle Boulder 3,
    California, roughly six times the largest credible reading anywhere in the
    corpus (130.1 inches).

So the gate is physical, not procedural: a bound per element, derived from what
the instrument can measure and what the continent has ever recorded, held in
one named predicate rather than copied into each query. Every caller in
timing.py goes through it, and `gate_report` prints what it removed so an
exclusion is a reported number rather than an invisible one.

The gate deliberately does NOT look at qc_flag at all. A flag tells you what
AWDB thinks of a reading; the bound tells you whether the reading can exist.
Those are separate claims and the second one is the one that was missing.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass


class UnknownElement(ValueError):
    """Raised rather than passing an unbounded element through the gate."""


@dataclass(frozen=True)
class Bound:
    element: str
    unit: str
    low: float
    high: float
    why: str


# One entry per element in db.ELEMENTS. An element absent from this table is an
# error at the gate rather than a silent pass: `gate_report` counts any such row
# under "ungated" so a newly pulled element cannot slip past unexamined.
BOUNDS: dict[str, Bound] = {
    "WTEQ": Bound(
        element="WTEQ", unit="in", low=0.0, high=200.0,
        why=("Snow water equivalent is a mass, so it cannot be negative. The ceiling "
             "sits above the largest credible reading in the corpus (130.1 in at "
             "Meadow Lake, California) with room for a record year. 192 rows fall "
             "outside: 187 negative, 5 above 200."),
    ),
    "SNWD": Bound(
        element="SNWD", unit="in", low=0.0, high=500.0,
        why=("Snow depth cannot be negative. The deepest credible reading in the "
             "corpus is 334 in; the deepest ever measured on the ground in the US is "
             "451 in (Tamarack, California, March 1911), so 500 is above anything a "
             "station could truthfully report. 2 rows fall outside, 559 and 729 in."),
    ),
    "PREC": Bound(
        element="PREC", unit="in", low=0.0, high=300.0,
        why=("PREC is precipitation accumulated since the start of the water year, so "
             "it is non-negative and monotonic within a year. Corpus max is 239.6 in "
             "at a coastal station, which is why the ceiling is well above the other "
             "depths here. 0 rows currently fall outside."),
    ),
    "TOBS": Bound(
        element="TOBS", unit="degF", low=-85.0, high=130.0,
        why=("The coldest temperature ever recorded in North America is -81.4 degF "
             "(Snag, Yukon, 1947) and the hottest on Earth is 134 degF, so a reading "
             "outside this range is the sensor, not the weather. 13 rows fall below "
             "the floor: one -415.3, nine -147.8, one -90.6 and two near -108."),
    ),
}


def bounds(element: str) -> Bound:
    try:
        return BOUNDS[element]
    except KeyError:
        raise UnknownElement(
            f"no plausibility bound declared for element {element!r}. Add one to "
            f"quality.BOUNDS rather than querying it ungated; known elements are "
            f"{', '.join(sorted(BOUNDS))}."
        ) from None


def is_plausible(element: str, value: float | None) -> bool:
    """The gate, one row at a time. A NULL value is not plausible: it is the
    absence of a reading and cannot be averaged, so it is excluded here and
    counted separately by `gate_report`."""
    if value is None:
        return False
    b = bounds(element)
    return b.low <= value <= b.high


def plausible_sql(element: str, col: str = "value") -> str:
    """SQL predicate for one element. The numbers are literals from BOUNDS
    rather than bound parameters so a caller can drop this into any query
    without threading params through, and so the predicate reads as itself in
    an EXPLAIN."""
    b = bounds(element)
    return f"({col} IS NOT NULL AND {col} >= {b.low!r} AND {col} <= {b.high!r})"


def plausible_sql_any(value_col: str = "value", element_col: str = "element") -> str:
    """SQL predicate across every element, for a query that spans elements.

    ELSE 0 excludes an element with no declared bound. That is the safe
    direction, and `gate_report` is what keeps it from being a silent one.
    """
    arms = "\n         ".join(
        f"WHEN {element_col} = {e!r} THEN ({value_col} >= {b.low!r} AND {value_col} <= {b.high!r})"
        for e, b in BOUNDS.items()
    )
    return f"({value_col} IS NOT NULL AND CASE\n         {arms}\n         ELSE 0 END)"


def gate_report(conn: sqlite3.Connection) -> dict:
    """What the gate removes, per element, with the qc_flag crosstab of the
    excluded rows.

    The crosstab is the part worth reading: it is the evidence that the flag
    column would not have caught these.
    """
    per_element = []
    for element, b in BOUNDS.items():
        row = conn.execute(
            f"""
            SELECT COUNT(*) AS total,
                   SUM(value IS NULL) AS null_value,
                   SUM(value IS NOT NULL AND value < ?) AS below_floor,
                   SUM(value IS NOT NULL AND value > ?) AS above_ceiling,
                   MIN(value) AS observed_min,
                   MAX(value) AS observed_max
            FROM snow_observation WHERE element = ?
            """,
            (b.low, b.high, element),
        ).fetchone()
        excluded_flags = {
            (r["qc_flag"] if r["qc_flag"] not in (None, "") else "<empty>"): r["n"]
            for r in conn.execute(
                f"""
                SELECT qc_flag, COUNT(*) AS n FROM snow_observation
                WHERE element = ? AND value IS NOT NULL AND NOT {plausible_sql(element)}
                GROUP BY qc_flag ORDER BY n DESC
                """,
                (element,),
            )
        }
        implausible = (row["below_floor"] or 0) + (row["above_ceiling"] or 0)
        per_element.append({
            "element": element,
            "unit": b.unit,
            "low": b.low,
            "high": b.high,
            "rows": row["total"],
            "null_value": row["null_value"] or 0,
            "below_floor": row["below_floor"] or 0,
            "above_ceiling": row["above_ceiling"] or 0,
            "excluded": implausible,
            "kept": row["total"] - implausible - (row["null_value"] or 0),
            "observed_min": row["observed_min"],
            "observed_max": row["observed_max"],
            "excluded_qc_flags": excluded_flags,
            "why": b.why,
        })

    ungated = [
        {"element": r["element"], "rows": r["n"]}
        for r in conn.execute(
            f"""SELECT element, COUNT(*) AS n FROM snow_observation
                WHERE element NOT IN ({','.join('?' * len(BOUNDS))})
                GROUP BY element ORDER BY n DESC""",
            tuple(BOUNDS),
        )
    ]
    return {
        "observations": conn.execute("SELECT COUNT(*) FROM snow_observation").fetchone()[0],
        "per_element": per_element,
        "excluded_total": sum(e["excluded"] for e in per_element),
        "null_total": sum(e["null_value"] for e in per_element),
        "ungated_elements": ungated,
    }
