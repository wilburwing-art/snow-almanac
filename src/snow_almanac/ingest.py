"""JSONL to SQLite, with the contract enforced at the door.

A malformed record is reported verbatim and aborts the run. Nothing here
patches, guesses, or drops a bad row quietly: an ingest that repairs its input
makes the JSONL and the DB disagree, and the JSONL is what a rebuild replays.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from .db import ELEMENTS, insert_observation

OBS_REQUIRED = ("triplet", "obs_date", "element", "unit", "retrieved_at")


class ContractError(ValueError):
    pass


def validate_observation(rec: dict, lineno: int, path: Path) -> None:
    missing = [f for f in OBS_REQUIRED if rec.get(f) in (None, "")]
    if missing:
        raise ContractError(f"{path}:{lineno} missing {missing}: {json.dumps(rec)}")
    if rec["element"] not in ELEMENTS:
        raise ContractError(
            f"{path}:{lineno} element {rec['element']!r} outside {ELEMENTS}: {json.dumps(rec)}"
        )
    d = rec["obs_date"]
    if not (isinstance(d, str) and len(d) == 10 and d[4] == "-" and d[7] == "-"):
        raise ContractError(f"{path}:{lineno} obs_date {d!r} is not YYYY-MM-DD: {json.dumps(rec)}")
    if rec.get("value") is not None and not isinstance(rec["value"], (int, float)):
        raise ContractError(f"{path}:{lineno} value {rec['value']!r} is not numeric: {json.dumps(rec)}")


def ingest_observations(conn: sqlite3.Connection, path: Path) -> dict:
    """Load one observation JSONL. Returns counts.

    A record whose station is absent from the registry is counted as an orphan
    and left out rather than inserted, because the foreign key would reject it
    anyway. Orphans mean the roster needs a re-fetch before this file replays.
    """
    known = {r[0] for r in conn.execute("SELECT triplet FROM station")}
    inserted = skipped = orphan = null_valued = 0
    with open(path) as fh:
        for lineno, line in enumerate(fh, 1):
            line = line.strip()
            if not line:
                continue
            rec = json.loads(line)
            validate_observation(rec, lineno, path)
            if rec["triplet"] not in known:
                orphan += 1
                continue
            if rec.get("value") is None:
                null_valued += 1
            rec.setdefault("median", None)
            rec.setdefault("qc_flag", None)
            rec.setdefault("qa_flag", None)
            rec.setdefault("run_id", None)
            if insert_observation(conn, rec):
                inserted += 1
            else:
                skipped += 1
    conn.commit()
    return {
        "file": path.name,
        "inserted": inserted,
        "skipped_duplicate": skipped,
        "orphan_station": orphan,
        "null_value": null_valued,
    }


def ingest_dir(conn: sqlite3.Connection, directory: Path) -> list[dict]:
    return [ingest_observations(conn, p) for p in sorted(directory.glob("*.jsonl"))]
