# snow-almanac

Snow telemetry as an almanac: an AWDB station registry plus append-only daily observations, with proximity queries and crossref columns written into the ski, nordic and splitboard atlases. README.md has the design; SCHEDULE.md the job.

## Workflow

Read by the user-level `/spec`, `/next` and `/gaps` commands. One backlog item per fresh session.

- **Backlog files:** `BACKLOG.md` (the "Queue" section, top to bottom).
- **Session rules:** none beyond this block. Use subagents for broad search. A re-fetch of a water year costs about 300 MB and 6 minutes: run one only when an item says so.
- **Verify:** `uv run snow-almanac status` after any ingest, `uv run --with pytest python -m pytest -q` (about 72 s) before a commit that changes shared code. A claimed count or date comes from `status` run that session.
- **Blocked markers:** "Needs owner" in an item's text or under the "Needs owner" heading.
- **Commit and push:** stage by named path only. `data/` stays out of git. Push straight to main after `git fetch` shows nothing new upstream. Crossref columns are written into sibling atlases by `snow-almanac crossref`, which exits non-zero rather than creating columns in a table it does not own; those repos commit their own changes. No attribution lines.
- **Standing rules:** this is an almanac, so it never registers in ultraplan and carries no map. Ski elevation is metres and station elevation is feet: convert before comparing. A plausibility gate excludes physically impossible values and reports them. A verdict that a join is complete is relative to the almanac's time depth: re-check after any backfill.
- **Lenses for `/gaps`:**
  1. `freshness`: days since the newest observation, active stations not reporting.
  2. `revisions`: duplicate or conflicting rows for one station, date and element.
  3. `coverage`: atlas rows outside the station footprint and their distances.
  4. `crossref`: ceilings versus filled counts per sibling atlas.
  5. `resilience`: backups, job liveness, tests.
