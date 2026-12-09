import type { RunView } from "../types";
import type { Playback } from "../playback/usePlayback";
import { isBaselineEvent, isFinalResultEvent } from "../playback/events";
import { finalComparison, formatNs, formatSpeedup } from "../playback/result";

function percentage(value: number | null, max: number): number {
  if (value == null || max <= 0) return 0;
  return Math.max(4, Math.min(100, (value / max) * 100));
}

export function BenchmarkSummary({
  view,
  playback,
  hasTimeline,
}: {
  view: RunView;
  playback: Playback;
  hasTimeline: boolean;
}) {
  const comparison = finalComparison(view);
  const round = view.rounds[0];
  const metrics = (round?.metrics as Record<string, unknown> | undefined) || {};
  const overall = (metrics.overall as Record<string, unknown> | undefined) || {};
  const interval = Array.isArray(overall.speedup_ci95)
    ? overall.speedup_ci95
    : Array.isArray(metrics.speedup_ci95)
      ? metrics.speedup_ci95
      : Array.isArray(view.final?.speedup_ci95)
        ? view.final.speedup_ci95
        : null;
  const roundSpeedup = round?.gain ?? comparison.speedup;
  const baseline = comparison.baselineNs;
  const candidate = comparison.candidateNs;
  const max = Math.max(baseline ?? 0, candidate ?? 0);
  const processPairs = metrics.process_pairs ?? view.final?.process_pairs;
  const atEnd =
    hasTimeline && playback.durationMs > 0 && playback.clockMs >= playback.durationMs && !playback.playing;
  const baselineReached = !hasTimeline || atEnd || playback.visible.some((event) => isBaselineEvent(event));
  const roundReached =
    !hasTimeline ||
    atEnd ||
    playback.visible.some((event) => event.kind === "metrics_snapshot" && !isFinalResultEvent(event));
  const finalReached = !hasTimeline || atEnd || playback.visible.some((event) => isFinalResultEvent(event));

  return (
    <section className="benchmark-summary" aria-label="Benchmark summary" data-testid="benchmark-summary">
      <header className="feed-header">
        <span className="panel-kicker">Benchmarks</span>
        <span className="bench-chip">{round ? `R${round.round}` : "FINAL"}</span>
      </header>

      {roundSpeedup == null && baseline == null ? (
        <p className="muted bench-empty">No benchmark data recorded.</p>
      ) : (
        <>
          <div className={`bench-speed${roundReached ? "" : " waiting"}`} data-testid="bench-round">
            <strong>{roundReached ? formatSpeedup(roundSpeedup) || "—" : "—"}</strong>
            <span>
              {!roundReached
                ? "round pending"
                : interval
                  ? `95% CI ${Number(interval[0]).toFixed(2)}–${Number(interval[1]).toFixed(2)}`
                  : round
                    ? "round speedup"
                    : "final speedup"}
            </span>
          </div>

          {baseline != null || candidate != null ? (
            <div className="bench-bars">
              <div className={`bench-bar-row${baselineReached ? "" : " waiting"}`} data-testid="bench-baseline">
                <span>baseline</span>
                <div className="bench-track">
                  <i className="baseline" style={{ width: `${baselineReached ? percentage(baseline, max) : 0}%` }} />
                </div>
                <strong>{baselineReached ? formatNs(baseline) : "waiting"}</strong>
              </div>
              <div className={`bench-bar-row${finalReached ? "" : " waiting"}`} data-testid="bench-final">
                <span>final</span>
                <div className="bench-track">
                  <i className="final" style={{ width: `${finalReached ? percentage(candidate, max) : 0}%` }} />
                </div>
                <strong>{finalReached ? formatNs(candidate) : "waiting"}</strong>
              </div>
            </div>
          ) : (
            <p className="muted bench-empty">Median comparison not recorded.</p>
          )}

          <p className="bench-meta">
            {comparison.caseName || "workload"}
            {roundReached && processPairs != null ? ` · ${processPairs} process pairs` : ""}
            {roundReached && round?.timing_seconds != null ? ` · ${round.timing_seconds.toFixed(1)}s` : ""}
          </p>
        </>
      )}
    </section>
  );
}
