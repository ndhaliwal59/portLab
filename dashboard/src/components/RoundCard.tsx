import type { RoundRow } from "../types";

export function RoundCard({ round }: { round: RoundRow }) {
  const metrics = round.metrics || {};
  const overall = (metrics.overall as Record<string, unknown> | undefined) || {};
  const interval = Array.isArray(overall.speedup_ci95) ? overall.speedup_ci95 : null;
  return (
    <article className="card round-card">
      <header>
        <h3>Round {round.round}</h3>
        <span className="muted">{round.region_id || "no region"}</span>
        {round.retained != null && (
          <span className={`badge ${round.retained ? "good" : "neutral"}`}>
            {round.retained ? "retained" : "rejected"}
          </span>
        )}
      </header>
      <dl className="facts">
        <div>
          <dt>Speedup</dt>
          <dd>{round.gain != null ? `${round.gain.toFixed(3)}x` : "not recorded"}</dd>
        </div>
        <div>
          <dt>95% CI</dt>
          <dd>{interval ? `${Number(interval[0]).toFixed(2)}–${Number(interval[1]).toFixed(2)}` : "not recorded"}</dd>
        </div>
        <div>
          <dt>Timing</dt>
          <dd>{round.timing_seconds != null ? `${round.timing_seconds.toFixed(1)} s` : "not recorded"}</dd>
        </div>
        <div>
          <dt>Stage</dt>
          <dd>{round.stage || "-"}</dd>
        </div>
      </dl>
      {(round.verification || []).length > 0 && (
        <ul className="checks">
          {(round.verification || []).map((check, index) => (
            <li key={`${check.command}-${index}`} className={check.passed ? "pass" : "fail"}>
              {check.passed ? "pass" : "fail"} · {check.command}
              {check.duration_seconds != null ? ` · ${check.duration_seconds.toFixed(1)}s` : ""}
            </li>
          ))}
        </ul>
      )}
    </article>
  );
}
