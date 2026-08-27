"""CSV and JSON export of the derived sheet."""

from __future__ import annotations

import csv
import json
import sqlite3
from pathlib import Path

from .db import sheet_rows


def export_csv(conn: sqlite3.Connection, path: Path, reporting_only: bool = False) -> int:
    rows = sheet_rows(conn, reporting_only=reporting_only)
    if not rows:
        return 0
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=list(rows[0].keys()))
        w.writeheader()
        w.writerows(rows)
    return len(rows)


def export_json(conn: sqlite3.Connection, path: Path, reporting_only: bool = False) -> int:
    rows = sheet_rows(conn, reporting_only=reporting_only)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(rows, indent=1))
    return len(rows)
