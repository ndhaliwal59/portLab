import { useEffect, useState } from "react";
import { listRuns } from "../api";
import type { RunSummary } from "../types";
import { StateBadge } from "../components/StateBadge";

function duration(seconds?: number | null): string {
  if (seconds == null) return "-";
  const total = Math.max(0, Math.round(seconds));
  return `${Math.floor(total / 60)}m ${String(total % 60).padStart(2, "0")}s`;
}

function runHref(run: RunSummary): string {
  return `#/run/${encodeURIComponent(run.job_id)}`;
}

function RunMetrics({ run }: { run: RunSummary }) {
  return (
    <>
      <span className="run-metric">
        <small>Elapsed</small>
        <strong>{duration(run.duration_seconds)}</strong>
      </span>
      <span className="run-metric">
        <small>Compute</small>
        <strong>{run.cost_usd != null ? `$${Number(run.cost_usd).toFixed(2)}` : "-"}</strong>
      </span>
      <span className="run-metric">
        <small>Rounds</small>
        <strong>{run.rounds ?? "-"}</strong>
      </span>
    </>
  );
}

export function RunsPage() {
  const [runs, setRuns] = useState<RunSummary[]>([]);
  const [cursor, setCursor] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [demoReason, setDemoReason] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);

  const load = (next?: string) => {
    setLoading(true);
    setError(null);
    listRuns(next || undefined)
      .then((page) => {
        setRuns((current) => (next ? [...current, ...page.runs] : page.runs));
        setCursor(page.next_cursor);
        if (!next) {
          setDemoReason(page.demo ? page.demo_reason || "Showing a sample run." : null);
        }
      })
      .catch((reason) => setError(reason instanceof Error ? reason.message : "could not load runs"))
      .finally(() => setLoading(false));
  };

  useEffect(() => load(), []);

  const featured = runs[0] || null;
  const rest = runs.slice(1);

  return (
    <section className="archive">
      <header className="archive-header">
        <p className="hero-kicker">Performance lab / archive</p>
        <div className="archive-title-row">
          <div>
            <h1>Run archive</h1>
            <p className="muted">Recorded library accelerations, ready to replay.</p>
          </div>
          <button className="refresh-button" onClick={() => load()} disabled={loading}>
            ↻ <span>Refresh</span>
          </button>
        </div>
      </header>

      {demoReason && (
        <p className="archive-notice">
          <span className="sample-tag">Sample run</span>
          {demoReason}
        </p>
      )}
      {error && <p className="error-text">{error}</p>}
      {loading && !runs.length && <p className="muted">Loading runs…</p>}
      {!loading && !runs.length && !error && <p className="muted">No uploaded runs yet.</p>}

      {featured && (
        <article className="featured-run">
          <div className="featured-main">
            <div className="featured-tags">
              <span className="sample-tag">{demoReason ? "Sample" : "Newest run"}</span>
              <StateBadge state={featured.state} />
            </div>
            <h2>
              {featured.project_name || featured.project_id || featured.job_id}
              <span>{featured.version ? ` v${featured.version}` : ""}</span>
            </h2>
            <p className="featured-meta">
              {featured.target || "library"} · {duration(featured.duration_seconds)} ·{" "}
              {featured.rounds != null ? `${featured.rounds} rounds` : "rounds unknown"} ·{" "}
              {featured.files_changed != null ? `${featured.files_changed} files` : "files unknown"}
            </p>
          </div>
          <a className="primary replay-link" href={runHref(featured)}>
            Open replay <span aria-hidden="true">→</span>
          </a>
        </article>
      )}

      {rest.length > 0 && (
        <div className="run-list">
          {rest.map((run) => (
            <a className="run-row" href={runHref(run)} key={run.job_id}>
              <span className="run-identity">
                <span className="run-mark">{(run.project_name || run.project_id || "P").slice(0, 1).toUpperCase()}</span>
                <span>
                  <strong>{run.project_name || run.project_id || run.job_id}</strong>
                  <span className="muted">
                    {run.version ? `v${run.version}` : "version unknown"}
                    {run.target ? ` / ${run.target}` : ""}
                  </span>
                </span>
              </span>
              <span className="run-status">
                <StateBadge state={run.state} />
              </span>
              <RunMetrics run={run} />
              <span className="run-id mono">{run.job_id}</span>
              <span className="run-open">
                Open replay <span aria-hidden="true">→</span>
              </span>
            </a>
          ))}
        </div>
      )}

      {cursor && (
        <button onClick={() => load(cursor)} disabled={loading}>
          Load more
        </button>
      )}
    </section>
  );
}
