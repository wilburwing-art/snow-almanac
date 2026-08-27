# Schedule

- **Job:** `snow-almanac-daily`
- **What runs:** `fetch-obs` for the current water year over active SNOTEL,
  then `ingest`. AWDB posts daily values overnight, so a morning pull picks up
  the previous day plus any value revised from provisional to validated.
- **Cadence:** daily, `0 6 * * *` (6:00 AM America/Denver). TODO confirm.
- **Trigger:** routine. Recurring ingest and synthesis is the default lane on
  the routines spine.
- **Seasonality:** the pull is cheap year round and returns zeroes through
  summer at most stations. Worth revisiting as an Oct through Jun window if the
  runtime ever matters.
- **Registry:** `routines/scheduled_jobs.yaml` -> `snow-almanac`.
- **TODO:** wire the routine and flip `status` off placeholder.
