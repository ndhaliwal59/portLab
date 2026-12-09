# PortLab Dashboard

Read-only playback for finished PortLab runs. Postgres is the source; the SPA
never polls, writes, or sees database credentials.

## Build

```sh
cd dashboard
npm ci
npx playwright install chromium
npm run build          # dist/ is served by harness/dashboard.py
npm test               # Vitest: gaps, highlight pacing, derived state, playback clock
npm run test:e2e       # Playwright: highlight replay, scrubbing, patch access, layouts
```

## Replay

Opening a run shows the final recorded frame. **Replay run** plays the whole
timeline on a compressed clock, with time to follow key edits, verification,
review, and the benchmark. Playback stops when the final result appears. Verification
progress tracks the archived phase interval.

The transcript shows the latest 40 events in reverse chronological order,
with channel filters and click-to-seek rows. The histogram shows event density
on the compressed replay clock. Row timestamps show elapsed run time. During a
long interval between records, the elapsed clock interpolates between the two
timestamps. Timestamped VM log excerpts follow that clock when available.
**Raw logs** opens the full-run log viewer at any replay position.
**Browse all events** opens the complete timeline and lets you jump to a recorded
event. **Evidence** also includes benchmark results, changed files, archived
patches, and searchable logs.

## Serve

```sh
export DATABASE_URL='postgresql://...'
.venv/bin/python -m harness.cli dashboard serve --port 8787
```

To play the downloaded evidence directly from disk, extract the release
archives and point the server at the bundle root. No database is needed:

```sh
tar -xzf runs/release/benchmark-evidence-2026-12-06/portlab-construct-accepted-2026-12-04.tar.gz \
  -C runs/release/benchmark-evidence-2026-12-06
tar -xzf runs/release/benchmark-evidence-2026-12-06/portlab-pypng-accepted-2026-12-04.tar.gz \
  -C runs/release/benchmark-evidence-2026-12-06
tar -xzf runs/release/benchmark-evidence-2026-12-06/portlab-netaddr-accepted-2026-12-06.tar.gz \
  -C runs/release/benchmark-evidence-2026-12-06

.venv/bin/python -m harness.cli dashboard serve \
  --release-root runs/release/benchmark-evidence-2026-12-06 --port 8787
```

The release source reads each run's `transcript.jsonl`, report, result, activity
log, and retained artifact files. The raw activity log endpoint returns the last
512 KiB with a truncation marker; complete files remain available through the
artifact routes.

The server binds `127.0.0.1` by default. It is unauthenticated: anyone who can
reach the port can read the dashboard, so keep it on localhost or put an
authenticating proxy in front before exposing it. Do not enable CORS, and never
expose database credentials to a worker.

Create a SELECT-only role for the dashboard:

```sql
CREATE ROLE portlab_dashboard LOGIN PASSWORD '...';
GRANT CONNECT ON DATABASE portlab TO portlab_dashboard;
GRANT USAGE ON SCHEMA public TO portlab_dashboard;
GRANT SELECT ON portlab_runs, portlab_events, portlab_blobs,
                portlab_artifacts, portlab_logs TO portlab_dashboard;
```

## Backfill and export

```sh
.venv/bin/python -m harness.cli dashboard backfill --root runs/cloud
.venv/bin/python -m harness.cli dashboard export JOB_ID --out run.json
```

Backfill is idempotent on `(job_id, run_id, seq)`. Export projects a local job
without touching Postgres.

## Security boundaries

- No application login; access is limited by network reachability only.
- GET routes only: runs, one RunView, timeline, raw logs, and allowlisted
  artifact bodies.
- Artifacts must exist in `portlab_artifacts` and have an uploaded blob; path
  traversal and unlisted paths return 404/400.
- Event payloads are redacted before serialization and again before upload.
  Message and tool-result bodies are stored as stubs, with bounded blobs only
  under the job budget.
- The dashboard server is not reachable from workers or model tools.
