import type { RunView } from "../types";
import type { Playback } from "../playback/usePlayback";
import { eventTone } from "../playback/events";

function formatOffset(ms: number): string {
  const seconds = Math.max(0, Math.round(ms / 1000));
  return `${Math.floor(seconds / 60)}:${String(seconds % 60).padStart(2, "0")}`;
}

export function EventFeed({ playback, view }: { playback: Playback; view: RunView }) {
  const hasTimeline = playback.events.length > 0;
  const latest = playback.visible.slice(-5).reverse();
  const latestEvent = playback.visible[playback.visible.length - 1];
  const complete = hasTimeline && !playback.playing && playback.clockMs >= playback.durationMs;
  const now = playback.playing
    ? playback.state.activePhase || latestEvent?.label || "starting"
    : complete
      ? view.run.state || "complete"
      : playback.state.activePhase || latestEvent?.label || "ready";

  return (
    <section className="event-feed" aria-label="Event feed">
      <header className="feed-header">
        <span className="panel-kicker">Live events</span>
        <span className="now-state" data-testid="now-state" title={now}>
          {now}
        </span>
      </header>
      {!hasTimeline && <p className="muted feed-empty">No event timeline was recorded for this run.</p>}
      {hasTimeline && !latest.length && <p className="muted feed-empty">Replay to reveal the first recorded event.</p>}
      {latest.length > 0 && (
        <ol className="feed-list">
          {latest.map((event) => {
            const { tone, failed } = eventTone(event);
            return (
              <li className={`feed-item ${tone}${failed ? " failed" : ""}`} key={event.seq}>
                <span className="feed-time">{formatOffset(event.display_ms)}</span>
                <span className="feed-kind">{event.kind.replace(/_/g, " ")}</span>
                <span className="feed-label" title={event.label}>
                  {event.label}
                </span>
              </li>
            );
          })}
        </ol>
      )}
    </section>
  );
}
