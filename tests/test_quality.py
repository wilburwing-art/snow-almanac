"""The physical plausibility gate.

The bounds are pinned here on purpose. Loosening one is a decision about what
the instrument can measure, and it should have to change a test that says so.
"""

import sqlite3

import pytest

from snow_almanac import quality
from snow_almanac.db import DB_PATH, connect_ro, insert_observation

from conftest import obs


@pytest.fixture
def live():
    if not DB_PATH.exists():
        pytest.skip(f"no live database at {DB_PATH}")
    c = connect_ro()
    yield c
    c.close()


def test_every_element_has_a_bound():
    from snow_almanac.db import ELEMENTS
    assert set(quality.BOUNDS) == set(ELEMENTS)


@pytest.mark.parametrize("element,low,high,unit", [
    ("WTEQ", 0.0, 200.0, "in"),
    ("SNWD", 0.0, 500.0, "in"),
    ("PREC", 0.0, 300.0, "in"),
    ("TOBS", -85.0, 130.0, "degF"),
])
def test_bounds_are_pinned(element, low, high, unit):
    b = quality.bounds(element)
    assert (b.low, b.high, b.unit) == (low, high, unit)
    assert b.why, "a bound with no stated reason is a magic number"


def test_negative_swe_is_rejected_whatever_the_flag_says():
    # The 187 rows this exists for all carry an empty qc_flag, so no flag
    # filter would have caught them.
    assert not quality.is_plausible("WTEQ", -0.1)
    assert quality.is_plausible("WTEQ", 0.0)


def test_impossible_temperature_is_rejected():
    assert not quality.is_plausible("TOBS", -415.3)   # qc_flag "V", validated
    assert not quality.is_plausible("TOBS", -147.8)
    assert quality.is_plausible("TOBS", -60.0)        # cold, and real


def test_null_is_not_plausible():
    # A missing reading cannot be averaged. It is excluded here and counted
    # separately, so "no reading" never reads as a zero.
    for element in quality.BOUNDS:
        assert not quality.is_plausible(element, None)


def test_unknown_element_raises_rather_than_passing():
    with pytest.raises(quality.UnknownElement):
        quality.is_plausible("SMS", 4.0)
    with pytest.raises(quality.UnknownElement):
        quality.plausible_sql("SMS")


def test_predicate_and_python_agree(conn):
    for element, b in quality.BOUNDS.items():
        for v in (b.low - 1, b.low, (b.low + b.high) / 2, b.high, b.high + 1, None):
            # The predicate names its column three times (null check, floor,
            # ceiling), so a placeholder form needs three bindings.
            got = conn.execute(
                f"SELECT {quality.plausible_sql(element, '?')}", (v, v, v)
            ).fetchone()[0]
            assert bool(got) == quality.is_plausible(element, v), (element, v)


def test_gate_report_counts_and_flags(conn):
    rows = [
        obs("766:UT:SNTL", "2025-11-01", "WTEQ", -3.0),      # negative SWE
        obs("766:UT:SNTL", "2025-11-02", "WTEQ", 900.0),     # above the ceiling
        obs("766:UT:SNTL", "2025-11-03", "WTEQ", 12.0),      # kept
        obs("766:UT:SNTL", "2025-11-04", "WTEQ", None),      # no reading
    ]
    rows[0]["qc_flag"] = None
    rows[1]["qc_flag"] = "V"
    for r in rows:
        insert_observation(conn, r)
    conn.commit()
    rep = quality.gate_report(conn)
    wteq = next(e for e in rep["per_element"] if e["element"] == "WTEQ")
    assert (wteq["below_floor"], wteq["above_ceiling"], wteq["excluded"]) == (1, 1, 2)
    assert wteq["null_value"] == 1
    assert wteq["kept"] == 1
    assert wteq["excluded_qc_flags"] == {"<empty>": 1, "V": 1}
    assert rep["ungated_elements"] == []


@pytest.mark.livedb
def test_live_excluded_counts_are_what_was_measured(live):
    """Pins the gate against data/snow.db as measured on 2026-08-29.

    A change here is either new data or a moved bound, and both deserve to be
    looked at rather than absorbed. Re-measure before editing the numbers:

        uv run snow-almanac gate
    """
    rep = quality.gate_report(live)
    got = {e["element"]: e["excluded"] for e in rep["per_element"]}
    assert got == {"WTEQ": 192, "SNWD": 2, "PREC": 0, "TOBS": 13}
    assert rep["excluded_total"] == 207
    assert rep["null_total"] == 16543
    assert rep["ungated_elements"] == []
    wteq = next(e for e in rep["per_element"] if e["element"] == "WTEQ")
    # The finding this whole module exists for: every physically impossible
    # snow water equivalent carries an empty QC flag.
    assert wteq["excluded_qc_flags"] == {"<empty>": 192}
    tobs = next(e for e in rep["per_element"] if e["element"] == "TOBS")
    # And four impossible temperatures carry "V", AWDB's validated flag.
    assert tobs["excluded_qc_flags"].get("V") == 4


@pytest.mark.livedb
def test_live_no_duplicate_identity_rows(live):
    """0 collisions today. Every aggregate is still written to survive one."""
    n = live.execute(
        "SELECT COUNT(*) FROM (SELECT 1 FROM snow_observation "
        "GROUP BY triplet, obs_date, element HAVING COUNT(*) > 1)"
    ).fetchone()[0]
    assert n == 0


@pytest.mark.livedb
def test_query_connection_cannot_write(live):
    with pytest.raises(sqlite3.OperationalError):
        live.execute("DELETE FROM snow_observation WHERE obs_id = -1")
