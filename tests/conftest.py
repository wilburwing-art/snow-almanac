import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from snow_almanac.db import connect, upsert_station


@pytest.fixture
def conn():
    c = connect(":memory:")
    for t, la, lo, el, net in [
        ("766:UT:SNTL", 40.56914, -111.65852, 9170, "SNTL"),
        ("628:UT:SNTL", 40.60, -111.60, 8000, "SNTL"),
        ("999:CO:SNOW", 39.00, -106.00, 11000, "SNOW"),
    ]:
        upsert_station(c, {"triplet": t, "network": net, "name": t.split(":")[0],
                           "state": t.split(":")[1], "lat": la, "lon": lo,
                           "elevation_ft": el, "active": 1})
    c.commit()
    yield c
    c.close()


def obs(triplet, date, element="WTEQ", value=10.0, median=20.0, retrieved="2026-08-26T00:00:00+00:00"):
    return {"triplet": triplet, "obs_date": date, "element": element, "value": value,
            "unit": "in", "median": median, "qc_flag": "V", "qa_flag": "P",
            "retrieved_at": retrieved, "run_id": "test"}
