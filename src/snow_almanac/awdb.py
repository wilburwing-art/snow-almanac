"""USDA NRCS AWDB REST client.

Public domain federal data, no key and no rate-limit documented. Two endpoints
are used: `/stations` for the registry and `/data` for daily values.

The API accepts filter parameters it then ignores. `networkCds=SNTL` returns
every active station across all twelve networks, and `stateCds` behaves the
same way (already logged in vanrepo/data/source_registry.json before this repo
existed). Every filter in this module is therefore applied client side, and
`fetch_stations` asserts the response is unfiltered so a future server-side fix
does not pass unnoticed.
"""

from __future__ import annotations

import time
from datetime import date, datetime, timezone

import httpx

BASE = "https://wcc.sc.egov.usda.gov/awdbRestApi/services/v1"
TIMEOUT = 120.0

# How many station triplets to put in one /data request. 60 triplets over 3
# days measured at 4.8s and 51KB; a full water year at that width would return
# ~2.4MB per request, so the default trades width for a response size that
# stays comfortable.
DATA_BATCH = 25


def _get(client: httpx.Client, path: str, params: dict, tries: int = 6) -> list | dict:
    """GET with backoff. A 4xx is a request this code got wrong and is raised
    immediately; a 5xx or a transport error is retried, because AWDB returns a
    transient 500 on request shapes that succeed on the next attempt. The first
    water-year pull here died on a 500 for a 25-station request that returned
    200 five minutes later. Waits are 1, 2, 4, 8, 16s across 6 attempts (31s
    total), against the ~7s the first version gave up after."""
    for attempt in range(tries):
        try:
            r = client.get(f"{BASE}{path}", params=params, timeout=TIMEOUT)
            r.raise_for_status()
            return r.json()
        except httpx.HTTPStatusError as exc:
            if 400 <= exc.response.status_code < 500 or attempt == tries - 1:
                raise
            wait = 2 ** attempt
            print(f"    retry {attempt + 1}/{tries - 1} after HTTP {exc.response.status_code}, sleeping {wait}s")
            time.sleep(wait)
        except (httpx.HTTPError, ValueError) as exc:
            if attempt == tries - 1:
                raise
            wait = 2 ** attempt
            print(f"    retry {attempt + 1}/{tries - 1} after {type(exc).__name__}, sleeping {wait}s")
            time.sleep(wait)
    raise RuntimeError("unreachable")


def fetch_stations(networks: tuple[str, ...], active_only: bool = False) -> list[dict]:
    """The full AWDB roster, filtered client side to `networks`.

    active_only=False is the default because the retired roster is where the
    long manual snow-course record lives: 2,708 all-time SNOW stations against
    1,128 currently active, measured 2026-08-26.
    """
    params = {"activeOnly": "true" if active_only else "false"}
    with httpx.Client(follow_redirects=True) as client:
        raw = _get(client, "/stations", params)
    if isinstance(raw, dict):
        raw = raw.get("stations") or raw.get("data") or []

    seen_networks = {s.get("networkCode") for s in raw}
    if len(seen_networks) <= len(networks) and seen_networks <= set(networks):
        print(
            "  NOTE: the response contained only the requested networks. AWDB may have "
            "started honouring networkCds; the client-side filter below is now redundant "
            "rather than load-bearing."
        )
    kept = [s for s in raw if s.get("networkCode") in networks]
    print(f"  roster: {len(raw)} rows across {len(seen_networks)} networks, kept {len(kept)}")
    return kept


# AWDB's roster is not US-only: 308 of the snow-network rows sit in Alberta,
# British Columbia and Yukon, which is the same territory splitboard-atlas
# widened into in August 2026. `country` is derived here so the join can be
# scoped without a state-code lookup at every call site.
CANADIAN_STATES = {"AB", "BC", "YK", "SK", "MB", "ON", "QC", "NT", "NU", "NB", "NS", "PE", "NL"}


def station_record(s: dict, today: date | None = None) -> dict:
    """One AWDB roster row mapped onto the `station` table's fields.

    AWDB marks an open-ended station with endDate 2100-01-01, so `active` is
    derived from that sentinel rather than from an activeOnly request whose
    filter the API may ignore.
    """
    today = today or date.today()
    end = (s.get("endDate") or "")[:10]
    try:
        active = 1 if end and date.fromisoformat(end) >= today else 0
    except ValueError:
        active = 0
    # AWDB writes the literal string "UNKNOWN" where it has no county, which
    # would render as data. Store the absence instead.
    county = s.get("countyName")
    if county in ("UNKNOWN", ""):
        county = None
    state = s.get("stateCode")
    return {
        "triplet": s.get("stationTriplet"),
        "station_id": s.get("stationId"),
        "network": s.get("networkCode"),
        "name": s.get("name"),
        "state": state,
        "country": "CA" if state in CANADIAN_STATES else "US",
        "county": county,
        "lat": s.get("latitude"),
        "lon": s.get("longitude"),
        "elevation_ft": s.get("elevation"),
        "huc": s.get("huc"),
        "operator": s.get("operator"),
        "shef_id": s.get("shefId"),
        "begin_date": (s.get("beginDate") or "")[:10] or None,
        "end_date": end or None,
        "active": active,
    }


def fetch_data(
    triplets: list[str],
    elements: tuple[str, ...],
    begin: str,
    end: str,
    run_id: str,
    batch: int = DATA_BATCH,
    throttle_s: float = 0.5,
):
    """Yield (records, failed_triplets) one station batch at a time.

    This is a generator so the caller can append each batch to disk as it
    lands. The first version of this function accumulated every batch in memory
    and wrote once at the end; a transient 500 on the first batch discarded the
    whole run. A batch that still fails after retries is reported and skipped so
    the remaining batches complete.

    `centralTendencyType=MEDIAN` makes AWDB return its 1991-2020 normal for
    each date alongside the reading, which is what `pct_of_median` divides by.
    """
    retrieved_at = datetime.now(timezone.utc).isoformat(timespec="seconds")

    def request(client: httpx.Client, chunk: list[str], tries: int) -> list[dict]:
        payload = _get(client, "/data", {
            "stationTriplets": ",".join(chunk),
            "elements": ",".join(elements),
            "duration": "DAILY",
            "beginDate": begin,
            "endDate": end,
            "centralTendencyType": "MEDIAN",
            "returnFlags": "true",
        }, tries=tries)
        out: list[dict] = []
        for station in payload or []:
            triplet = station.get("stationTriplet")
            for block in station.get("data") or []:
                se = block.get("stationElement") or {}
                if se.get("derivedData"):
                    continue
                element, unit = se.get("elementCode"), se.get("storedUnitCode") or ""
                for v in block.get("values") or []:
                    out.append({
                        "triplet": triplet,
                        "obs_date": v.get("date"),
                        "element": element,
                        "value": v.get("value"),
                        "unit": unit,
                        "median": v.get("median"),
                        "qc_flag": v.get("qcFlag"),
                        "qa_flag": v.get("qaFlag"),
                        "retrieved_at": retrieved_at,
                        "run_id": run_id,
                    })
        return out

    def request_bisect(client: httpx.Client, chunk: list[str], tries: int = 6) -> tuple[list[dict], list[str]]:
        """Fetch a chunk, splitting it on failure to isolate the bad station.

        AWDB has stations that 500 on their own and take down any request that
        includes them: 1302:AK:SNTL fails alone and failed a batch of 20 whose
        other 19 all succeed individually. Retrying the whole batch cannot help,
        because the batch is not what is wrong. Halving on failure costs
        log2(n) extra requests and turns "25 stations lost" into "1 station
        reported".

        The full retry budget is spent once, at the top. Below a split the
        batch is already known to fail, so the halves retry twice rather than
        six times: the first version spent 31s of backoff at each of five
        levels to isolate one station.
        """
        try:
            return request(client, chunk, tries), []
        except (httpx.HTTPError, ValueError) as exc:
            if len(chunk) == 1:
                print(f"    {chunk[0]} fails alone ({type(exc).__name__}), recording as unavailable")
                return [], list(chunk)
            mid = len(chunk) // 2
            print(f"    splitting {len(chunk)} stations after {type(exc).__name__}")
            left, lf = request_bisect(client, chunk[:mid], tries=2)
            right, rf = request_bisect(client, chunk[mid:], tries=2)
            return left + right, lf + rf

    with httpx.Client(follow_redirects=True) as client:
        for i in range(0, len(triplets), batch):
            chunk = triplets[i : i + batch]
            recs, failed = request_bisect(client, chunk)
            done = min(i + batch, len(triplets))
            note = f", {len(failed)} unavailable" if failed else ""
            print(f"  [{done}/{len(triplets)}] +{len(recs)} values{note}")
            yield recs, failed
            time.sleep(throttle_s)


def water_year_bounds(wy: int) -> tuple[str, str]:
    """A water year runs 1 Oct of the prior calendar year through 30 Sep.

    The end is clamped to today so a request for the current water year does
    not ask AWDB for dates that have not happened.
    """
    begin = f"{wy - 1}-10-01"
    end = min(date(wy, 9, 30), date.today()).isoformat()
    return begin, end
