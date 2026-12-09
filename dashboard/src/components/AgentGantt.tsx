import type { SessionRow } from "../types";

function fmt(value: number | null | undefined): string {
  if (value == null) return "-";
  return `${Math.round(value).toLocaleString()}`;
}

export function AgentGantt({ sessions, clockMs }: { sessions: SessionRow[]; clockMs: number }) {
  if (!sessions.length) {
    return <p className="muted">No agent sessions were recorded for this run.</p>;
  }
  const origin = Math.min(...sessions.map((session) => session.start_ms ?? 0));
  const end = Math.max(...sessions.map((session) => session.end_ms ?? clockMs), origin + 1);
  const span = Math.max(1, end - origin);
  return (
    <div className="gantt">
      {sessions.map((session) => {
        const start = session.start_ms ?? origin;
        const stop = session.end_ms ?? Math.max(clockMs, start);
        const left = (start - origin) / span * 100;
        const width = Math.max(1.5, (stop - start) / span * 100);
        return (
          <div className="gantt-row" key={session.session}>
            <div className="gantt-label">
              <strong>{session.session}</strong>
              <span className="muted">
                {session.role || "agent"}
                {session.model ? ` · ${session.model}` : ""}
                {session.round != null ? ` · round ${session.round}` : ""}
              </span>
            </div>
            <div className="gantt-track">
              <div
                className={`gantt-bar ${session.status || "recorded"}`}
                style={{ left: `${left}%`, width: `${width}%` }}
                title={`${session.session} ${session.status || "recorded"}`}
              />
            </div>
            <div className="gantt-meta">
              <span>{fmt(session.tokens)} tok</span>
              <span>${(session.cost_usd ?? 0).toFixed(4)}</span>
              <span>{session.status || "recorded"}</span>
            </div>
          </div>
        );
      })}
    </div>
  );
}
