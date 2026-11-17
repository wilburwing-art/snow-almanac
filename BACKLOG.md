# snow-almanac session backlog

The queue for one-item-per-session work. Written 2026-11-17 from measurements on that date: `data/snow.db` holds 3,898 `station` rows (SNOW 2,708, SNTL 929, MSNT 202, SNTLT 59; 2,261 active; 1,132 reporting) and 13,377,151 `snow_observation` rows from 2016-10-01 to 2026-08-26; `data/` is 5.5 GB, gitignored, with 33 observation JSONL files and a `MANIFEST.json` (re-fetchable from the AWDB service, roughly an hour); `uv run --with pytest python -m pytest -q` passes 100 tests in 72 s; 33 tracked files; latest commit 2026-08-29; 0 unpushed; no CI; no daily job is loaded (`launchctl list` shows none) and `SCHEDULE.md` still reads placeholder with a `TODO confirm` cadence, so the newest observation is 83 days old and the new snow season (water year 2027, from 2026-10-01) is absent. The almanac is read by the crossref columns in splitboard-atlas, ski-atlas and nordic-atlas. Re-measure before starting an item, because the counts move.

**How to read it**

- Take the first unticked item in "Queue" from the top that is not marked "Needs owner". One item per session.
- Estimates are hours for one session. Check with `uv run snow-almanac status` (counts and date range).

## Queue

- [ ] **1. Pull water year 2027.** ~1 h. Run `uv run snow-almanac fetch-obs --water-year 2027` for SNTL, MSNT and SNTLT (about 6 minutes and 300 MB per year), then `ingest`. Done: `status` shows a date range ending within two days of the run, the manifest records the new files, and the re-fetched current year does not double any `(station, date, element)` row (the identity index keys on the value, so a revised value inserts a second row; measure that case first on one station).

- [ ] **2. Wire the daily job on launchd.** ~2 h. The notes say the job belongs on the routines spine but the data lives in a gitignored 5.5 GB database that a cloud routine cannot see, so use a launchd agent with a FAILED marker like `price-almanac`. Done: the agent is loaded, one scheduled run succeeds, `SCHEDULE.md` and `routines/scheduled_jobs.yaml` match what is loaded.

- [ ] **3. Revision handling.** ~3 h. AWDB revises provisional values to validated ones, and a re-fetch inserts a second row. Done: ingest either updates the existing row (keyed on station, date, element) or keeps both with a `revised_at` stamp, a test pins the choice, and the crossref queries read the latest value.

- [ ] **4. Back up the observation JSONL.** ~1 h. The JSONL files are the replay source for `rebuild`. Done: the 33 files and `MANIFEST.json` are copied outside the working tree (or the owner accepts a re-fetch), and the README says which.

- [ ] **5. Re-run the crossref fills after the backfill.** ~1 h. A completion verdict on a join into an almanac depends on its time depth. Done: `uv run atlas-kit crossref` reports splitboard zones, ski resorts and nordic areas at their ceilings, and any station that began reporting is picked up.

- [ ] **6. Canadian and eastern gaps.** ~2 h. AWDB has no station east of -100 longitude and thin Canadian coverage, so those atlas rows never match. Done: the README states the footprint and a named second source (Environment Canada, NRCS successors) is scoped, with its terms read by direct fetch.

- [ ] **7. Viewer browser check.** ~1 h. Confirm the viewer port is free with `lsof`, serve, exercise sort, filter and the station sheet. Done: each control works.

## Needs owner

- **Whether the 5.5 GB data directory needs an off-machine copy** or a re-fetch is acceptable.
- **A second data source** for places outside the AWDB footprint (item 6).
