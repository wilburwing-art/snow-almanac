"""Replay is idempotent and an AWDB revision supersedes what it replaces."""

from snow_almanac.db import insert_observation, sheet_rows
from conftest import obs


def test_identical_replay_inserts_nothing(conn):
    r = obs("766:UT:SNTL", "2026-03-01", value=22.4)
    assert insert_observation(conn, r) == 1
    assert insert_observation(conn, dict(r)) == 0
    conn.commit()
    assert conn.execute("SELECT COUNT(*) FROM snow_observation").fetchone()[0] == 1


def test_revision_lands_and_wins(conn):
    insert_observation(conn, obs("766:UT:SNTL", "2026-03-01", value=22.4,
                                 retrieved="2026-03-02T00:00:00+00:00"))
    insert_observation(conn, obs("766:UT:SNTL", "2026-03-01", value=22.9,
                                 retrieved="2026-06-01T00:00:00+00:00"))
    conn.commit()
    assert conn.execute("SELECT COUNT(*) FROM snow_observation").fetchone()[0] == 2
    row = next(r for r in sheet_rows(conn, reporting_only=True) if r["triplet"] == "766:UT:SNTL")
    assert row["wteq_in"] == 22.9  # newest retrieval wins, history retained


def test_null_valued_replay_is_also_idempotent(conn):
    """SQLite treats NULLs as distinct in a unique index, so a table-level
    UNIQUE(..., value) lets a no-reading row re-insert on every replay. This is
    the case the first version of this schema got wrong."""
    r = obs("766:UT:SNTL", "2026-03-01", value=None)
    assert insert_observation(conn, r) == 1
    assert insert_observation(conn, dict(r)) == 0
    conn.commit()
    assert conn.execute("SELECT COUNT(*) FROM snow_observation").fetchone()[0] == 1


def test_a_real_revision_of_a_null_still_lands(conn):
    insert_observation(conn, obs("766:UT:SNTL", "2026-03-01", value=None,
                                 retrieved="2026-03-02T00:00:00+00:00"))
    insert_observation(conn, obs("766:UT:SNTL", "2026-03-01", value=22.4,
                                 retrieved="2026-06-01T00:00:00+00:00"))
    conn.commit()
    assert conn.execute("SELECT COUNT(*) FROM snow_observation").fetchone()[0] == 2
    row = next(r for r in sheet_rows(conn, reporting_only=True) if r["triplet"] == "766:UT:SNTL")
    assert row["wteq_in"] == 22.4
