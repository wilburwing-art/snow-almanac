# snow-almanac

Snow telemetry as an almanac: a station registry plus append-only daily
observations, with a proximity query the atlas repos call to answer "what is
the snowpack doing near this place right now, and how does that compare to
normal."

Scaffolded 2026-08-26 via the `build-database` skill, template `price-almanac`
(no-geo tabular tracking, sortable table viewer, derived metrics computed at
read time, recurring re-ingest cadence). Coordinates are carried here for the
proximity join and for nothing else: there is no map, no polygon, and no
`ultraplan` export.

## Why this is an Almanac

A telemetry site fails the ultraplan membership test. Nobody plans a trip to
SNOTEL 766. The unit of record is an instrument, which puts it in the same
category as the asset and transaction rows that got `coastal-parcel-db` and
`slc-deal-finder` deregistered from the hub in August 2026.

The value is the timeseries. A registry of stations with no observations
attached is 3,900 dots that answer nothing, so the registry is the index and
the observation history is the product. That is the Almanac shape, and it puts
this repo next to `price-almanac` rather than next to the atlases.

`ski-atlas`, `nordic-atlas` and `splitboard-atlas` consume this through a
crossref id, the same convention `splitboard-atlas.tour` already uses for
`trailhead_id` and `hut_id`. `splitboard-atlas/schema.sql` has been carrying a
`refine once SNOTEL-linked` comment on `zone.season_start_typical` since it was
written; this is what it was waiting for.

## Scope

**In:** the four AWDB networks that measure snow.

| network | what it is                            | active | all time |
|---------|---------------------------------------|--------|----------|
| SNTL    | SNOTEL, automated, daily              | 914    | 929      |
| SNOW    | manual snow courses, monthly readings | 1,128  | 2,708    |
| SNTLT   | SNOLITE, reduced sensor set           | 58     | 59       |
| MSNT    | MSNT                                  | 161    | 202      |

Counts measured against the live API on 2026-08-26. SNOTEL is under half of
the snow point set, and the retired snow-course roster is 2.4x the active one,
which is where the long manual record lives. `fetch-stations` keeps retired
stations for that reason.

The roster reaches past the US border: 308 of the 3,898 rows sit in Alberta,
British Columbia and Yukon, which is the territory `splitboard-atlas` widened
into in August 2026. `station.country` is derived from the state code so the
join can be scoped without a lookup at every call site.

AWDB writes the literal string `UNKNOWN` in `countyName` where it has no
county, on 310 rows. That is stored as an absence, so the viewer renders it as
an italic "unknown" rather than as data.

Three of the four networks serve `duration=DAILY` and are pulled that way:
SNTL, MSNT (BC's automated snow pillows, which is what the Canadian
`splitboard-atlas` zones join to) and SNTLT. `SNOW` is manual snow courses read
a few times a season, and a DAILY request against one returns `[]`. Those need
`SEMIMONTHLY` or `MONTHLY` and are registry-only until that fetch is written.

**Out:** SCAN, USGS, COOP, BOR and the rest of the AWDB roster answer soil,
streamflow and general climate questions.

**RAWS is excluded.** NIFC publishes 3,220 stations and the network is
fire-weather instrumentation: wind, humidity, fuel moisture. Most RAWS do not
measure snow water equivalent and many are unheated or shut down over winter,
so the selection rule that makes a SNOTEL row worth keeping does not carry
over. The one NIFC layer named for the exception, `RAWS_Snow_Flags`, is a
four-row Oregon/Washington join with both snow columns null, so the per-station
snow capability roster is not published in usable form. Admitting RAWS is a
research problem before it is an ingest problem, and it stays out until someone
does that research.

## Data model

Two tables. `station` is the registry, keyed on AWDB's own `stationTriplet`
("766:UT:SNTL") so the atlas crossrefs point at an upstream-stable id.
`snow_observation` is append-only.

No column stores a current value or a percent of median. `pct_of_median`,
`peak_wteq_in`, `days_since_report` and the rest are SQL window functions
evaluated at read time (`db.SHEET_QUERY`), so the sheet cannot disagree with
the history behind it.

`snow_observation.median` is the exception that proves the rule: AWDB supplies
its own 1991-2020 normal for each station and date, and that arrives as an
upstream reference value stored verbatim, the way `price-almanac` stores a
catalog list price alongside observed retail prices. The metric derived from
it is computed and never stored.

AWDB publishes a 1991-2020 normal only for `WTEQ` and `PREC`, and only where a
station has the record length to support one, so `median` is NULL on `SNWD`,
`TOBS`, and on newer stations. The viewer renders that as an italic "unknown",
which keeps it distinguishable from a real zero.

An AWDB revision (provisional promoted to validated, or a corrected reading)
lands as an additional row with a newer `retrieved_at`. Every read-time query
takes the newest row per (station, date, element), which preserves the
revision trail while keeping the sheet current.

Uniqueness lives in the expression index `idx_obs_identity`
(`triplet, obs_date, element, COALESCE(value, -9.99e30)`) rather than in a
table-level `UNIQUE(..., value)`. SQLite treats NULLs as distinct in a unique
index, so a row where AWDB reported no reading escaped the constraint and
re-inserted on every replay. That put 97 duplicate rows in the first real
ingest and made `rebuild` disagree with an incremental `ingest`. Replay is
verified idempotent three ways in `tests/test_append_only.py` and by running
`ingest`, `ingest` again, and `rebuild` to the same count.

## Re-fetch contract

`data/stations/*.jsonl` is tracked in git. It is small, and it is the index
every crossref keys on.

`data/observations/*.jsonl` is gitignored, which inverts the `price-almanac`
convention this repo was stamped from. price-almanac tracks its observations
because an LLM agent's finding has no other copy. AWDB is a federal archive
that serves the same historical values on every request, so any observation
file here is reproducible with:

```
uv run snow-almanac fetch-obs --water-year <YYYY> --network SNTL
```

A full water year of daily values across ~970 active SNOTEL stations runs to
hundreds of MB, which is the second reason it stays out of git.

## Usage

```bash
uv sync
uv run snow-almanac init
uv run snow-almanac fetch-stations      # AWDB roster to data/stations/stations.jsonl
uv run snow-almanac load-stations       # registry into SQLite
uv run snow-almanac fetch-obs -y 2026   # current water year, active SNOTEL
uv run snow-almanac ingest              # every JSONL in data/observations/
uv run snow-almanac sheet --state UT
uv run snow-almanac status
uv run snow-almanac serve               # viewer on :8753
```

The join the atlases call:

```bash
uv run snow-almanac near 40.5829,-111.6551 --radius 15 --elevation 8100
uv run snow-almanac near 40.5829,-111.6551 --json   # for a crossref script
```

Canadian coverage is thinner than US coverage and the default 25 km radius will
miss it: the nearest station to Whistler is Squamish Upper at 34 km, and it is
MSNT. Scope a Canadian crossref pass to a wider radius than a US one.

Store `distance_km` and `elevation_delta_ft` next to any crossref id you write.
Nearest-station assignment is algorithmic, the same caveat
`splitboard-atlas.accident.zone_id` already carries. A station 3 km from a
resort and 900 m below its base is measuring a different snowpack, and
proximity alone will bind the two.

## Timing queries

Ten water years landed on 2026-08-29: **13,377,151 observations, 2016-10-01 to
2026-08-26, across 1,132 reporting stations.** Until then the database held one
season, so no comparative question was answerable. The layer that reads them is
`quality.py`, `timing.py` and `places.py`, and every command in it is
read-only.

### The plausibility gate comes first

AWDB's own QC flags do not catch physically impossible values, so `qc_flag` is
not a quality filter. Measured on the live database:

* 187 rows carry a **negative** snow water equivalent and every one of them has
  an **empty** qc_flag.
* Four impossible air temperatures carry `V`, AWDB's validated flag, including
  -415.3 degF at Echo Lake, Colorado.
* The largest snow water equivalent in the corpus is 816.3 inches, roughly six
  times the largest credible reading anywhere in it.

`quality.BOUNDS` holds one bound per element with the reason it sits where it
does, and `quality.plausible_sql` is the single predicate every timing query
runs behind. Nothing here re-expresses it as a WHERE clause.

```bash
uv run snow-almanac gate
```

| element | unit | bound | excluded | qc_flag on the excluded rows |
|---------|------|-------|----------|------------------------------|
| WTEQ    | in   | 0 to 200    | 192 | empty on all 192 |
| SNWD    | in   | 0 to 500    | 2   | E |
| PREC    | in   | 0 to 300    | 0   | |
| TOBS    | degF | -85 to 130  | 13  | E on 9, V on 4 |

**207 rows excluded**, plus 16,543 rows carrying no reading at all, which are
counted apart so "no reading" never reads as a zero. An element with no
declared bound is reported under `ungated_elements` rather than passing
through.

### normals

The per-day distribution across the water years on hand, for one station or for
an atlas place.

```bash
uv run snow-almanac normals --station 766:UT:SNTL --element SNWD
uv run snow-almanac normals --atlas splitboard --place "Salt Lake" --month 12
```

**Ten years is not a climatological normal**, which is defined on thirty. The
year count rides on every row and the caveat prints under every table, because
the number is what travels: a median lifted into a trip plan arrives without its
documentation. Mill Creek Canyon has two years of WTEQ, and its rows say `2`.

The day key is month-day rather than an integer day of water year, so 29
February needs no leap alignment. It shows up with two or three years behind it
and `n_years` says so.

### years-meeting

A threshold, a window, and a count of the years that met it. The years come
back, not only the count.

```bash
# The motivating question: which Utah nordic areas have had skiable depth by
# Thanksgiving in at least seven of the last ten years.
uv run snow-almanac years-meeting --atlas nordic --region Utah   --element SNWD --threshold 12 --by thanksgiving --min-years 7
```

103 of the 375 Utah nordic areas clear that bar. Those 375 areas resolve to
only 16 distinct stations and the 103 that clear it sit at 4 of them, which is
the grain to keep in mind: nordic-atlas is a segment-grain table, so many rows
share one instrument and the answer is really about those stations.

* `--on 11-27` one day, `--by thanksgiving` water-year start through that day,
  `--window 12-15:02-28` an explicit range.
* `--by thanksgiving` resolves **per water year**. Thanksgiving was 22 November
  in 2018 and 28 November in 2019, and six days of late-November snowfall
  separate those two questions.
* `--mode any` is one qualifying day, `--mode all` is every reporting day.
  `--op le` asks the question downward, for temperature.
* `--min-days` makes a window carried by a single reading count as no data
  rather than as a miss.

**The denominator is the station's own record, never the number of years
asked for.** The Salt Lake splitboard zone matches Mill Creek Canyon, which
came online in 2024, so it reports `1/2` and names the eight years it cannot
answer for. Reporting `1/10` there would be a wrong answer rather than a
cautious one.

Every result carries `snow_station_distance_km` from the crossref. A station
3 km from a zone and one 48 km away are both "the nearest station" and they are
not the same claim.

### Places with no station

```bash
uv run snow-almanac places --atlas nordic --list-regions
uv run snow-almanac places --atlas splitboard --region UT
```

All 3,472 nordic areas in Maine, New Hampshire, New York and Vermont have no
station and never will: **AWDB has zero stations east of -100 longitude.** The
command says that instead of returning an empty result, which would read as an
absence of snow rather than an absence of instruments.

### Two performance notes worth keeping

`db.connect_ro` exists because `connect` applies the schema and then runs
`migrate`, whose null-duplicate check is a full scan of `snow_observation`. At
13.4 million rows that is 17 seconds before a query command reads anything, and
the normals query it precedes takes 0.02 seconds.

`INDEXED BY idx_obs_station_date` plus **CROSS JOIN** is what makes the batch
query fast, and both halves are needed. `INDEXED BY` alone pins which index
`snow_observation` uses but not the join order, and the planner made
`snow_observation` the outer loop and scanned all 13.4 million index entries to
find 16 stations: 20.7 seconds. SQLite does not reorder a CROSS JOIN, so
writing the small tables first turns the same query into one index range per
station and window, 0.005 seconds. The database has never been ANALYZEd, which
is why the planner has no reason to prefer either.

### Tests

```bash
uv run pytest                      # 100 tests, about 45s
uv run pytest -m "not livedb"      # 91 tests, 0.13s
```

Tests marked `livedb` read `data/snow.db` or a sibling atlas and skip when it
is absent. They pin the excluded counts above, so a change is either new data
or a moved bound and either one gets looked at.

## AWDB gotchas

**Filters are accepted and ignored.** `networkCds=SNTL`
returns all 4,391 active stations across twelve networks, and the first row
comes back as a soil station in Alabama. `stateCds` behaves the same way, which
`vanrepo/data/source_registry.json` had already logged before this repo
existed. Every filter in `awdb.py` runs client side, and `fetch_stations`
prints a note if a response ever arrives pre-filtered, so a future server-side
fix does not pass unnoticed.

**One station can fail a whole batch.** `1302:AK:SNTL` returns HTTP 500 on its
own and returns 500 for any multi-station request that includes it, while the
other 19 stations in its batch each return 200 alone. Retrying the batch cannot
help, because the batch is not what is wrong. `fetch_data` halves a failed
chunk and recurses to the individual station, so one unservable station costs
one station. The full retry budget is spent once at the top; halves below a
split retry twice, which cut isolation time from roughly 155s to 36s.

**A transient 500 reads as "request too large".** The first national pull died
on a 500 and the obvious response was to chunk by a second axis. Re-probing the
exact failing shape, plus four smaller ones, returned 200 on all five. Probe
before redesigning.

## Crossref into the atlases

Each atlas owns its four columns and adds them in its own additive migration
(`_ensure_columns` in ski-atlas, nordic-atlas and splitboard-atlas). This repo
only fills them, and `crossref` exits 2 rather than altering a target table it
does not own:

```
snow_station_triplet            TEXT
snow_station_distance_km        REAL
snow_station_elevation_delta_ft REAL
snow_station_matched_at         TEXT
```

The three targets below are sibling atlas databases in private repos, so these commands will not run from a fresh clone. Any SQLite table with `lat` and `lon` columns works as a `--target`.

Run, as of 2026-08-27:

```bash
# splitboard-atlas: 60 km, because a zone is a broad avalanche-forecast area
# and the row's coordinate is its centroid, not a point feature
uv run snow-almanac crossref --target ~/repos/splitboard-atlas/data/splitboard.db   --table zone --id-col zone_id --radius 60

# ski-atlas: 30 km, point feature. --elev-unit m because that table stores
# metres while this one stores feet
uv run snow-almanac crossref --target ~/repos/ski-atlas/data/ski.db   --table resort --id-col resort_id --elev-col elevation_base_m --elev-unit m   --where "superseded_by IS NULL" --radius 30

# nordic-atlas: 30 km, no --elev-col because nordic_area has no elevation
uv run snow-almanac crossref --target ~/repos/nordic-atlas/data/nordic.db   --table nordic_area --id-col nordic_area_id   --where "superseded_by IS NULL" --radius 30
```

| target | rows | matched | with elevation delta |
|---|---|---|---|
| splitboard-atlas `zone` | 119 | 114 | 0 |
| ski-atlas `resort` | 6,971 | 375 (337 US, 38 CA) | 127 |
| nordic-atlas `nordic_area` | 50,886 | 8,245 (6,649 US, 1,596 CA) | 0 |

Every match lands in the US or Canada, which is the whole footprint of the
AWDB snow networks. **There are zero stations east of -100 longitude**, so
splitboard-atlas's Presidential Range and Adirondack Park zones can never
match, and neither can any eastern nordic area. That is a permanent boundary
of the source rather than a gap to fill.

`--reporting-only` is on by default, so a station with no observations is
skipped even when it is nearer. The timeseries is the point of the join, and
the SNOW manual courses have no daily series. Turning it off changes real
results: at Snowbird the nearer Alta Central snow course wins.

The elevation delta is only computable where the target knows its own
elevation. ski-atlas fills 127 of 375 (`elevation_base_m` is set on 314 rows
overall). nordic-atlas has no elevation column and splitboard-atlas's
`elevation_band_low_ft` is empty on all 120 zones, so the delta is written NULL
there rather than derived from something else.

A re-run is idempotent, and narrowing the radius clears a row that no longer
matches instead of leaving a stale id behind.

## Viewer

`viewer/` is a sortable table served straight from SQLite by `viewer.py`
(FastAPI, read-only connections with a busy timeout so it coexists with a
running ingest). There is no generated `data.json`: a blob export drifts from
the database between runs, and the sibling atlases have already paid for that.

Columns render only when at least one loaded row carries a value for the key,
and `app.js` logs a warning when a declared key is absent from the API rows.
A fill-rate gate on its own cannot tell "no data" from "wrong key", so the
warning is what keeps a typo from hiding a column permanently.

Port 8753.
