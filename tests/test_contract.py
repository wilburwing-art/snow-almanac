"""A malformed record aborts the ingest instead of being patched."""

import json

import pytest

from snow_almanac.ingest import ContractError, ingest_observations, validate_observation
from conftest import obs


def _bad(tmp_path, rec):
    p = tmp_path / "bad.jsonl"
    p.write_text(json.dumps(rec) + "\n")
    return p


def test_unknown_element_rejected(tmp_path, conn):
    with pytest.raises(ContractError, match="outside"):
        ingest_observations(conn, _bad(tmp_path, obs("766:UT:SNTL", "2026-03-01", element="SOIL")))


def test_bad_date_rejected(tmp_path, conn):
    with pytest.raises(ContractError, match="YYYY-MM-DD"):
        ingest_observations(conn, _bad(tmp_path, obs("766:UT:SNTL", "03/01/2026")))


def test_missing_field_rejected(tmp_path, conn):
    rec = obs("766:UT:SNTL", "2026-03-01")
    del rec["unit"]
    with pytest.raises(ContractError, match="missing"):
        ingest_observations(conn, _bad(tmp_path, rec))


def test_orphan_station_counted_not_inserted(tmp_path, conn):
    p = tmp_path / "orphan.jsonl"
    p.write_text(json.dumps(obs("0000:ZZ:SNTL", "2026-03-01")) + "\n")
    rep = ingest_observations(conn, p)
    assert rep["orphan_station"] == 1
    assert rep["inserted"] == 0


def test_null_value_is_allowed_and_counted(tmp_path, conn):
    p = tmp_path / "null.jsonl"
    p.write_text(json.dumps(obs("766:UT:SNTL", "2026-03-01", value=None)) + "\n")
    rep = ingest_observations(conn, p)
    assert rep["null_value"] == 1
    validate_observation(obs("766:UT:SNTL", "2026-03-01", value=None), 1, p)
