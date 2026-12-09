import { useMemo, useState, type ReactNode } from "react";
import type { PlaybackEvent } from "../playback/gaps";
import { storyBeat, words, type Beat } from "../playback/story";

const feeds = [
  { id: "worker", title: "Worker feed", tone: "violet" },
  { id: "checks", title: "Checks and review", tone: "green" },
  { id: "controller", title: "Controller feed", tone: "amber" },
] as const;
const bucketCount = 72;
const laneLabels = { worker: "Worker", checks: "Checks", controller: "Controller" };

type Lane = typeof feeds[number]["id"];

function classify(event: PlaybackEvent, terminal?: PlaybackEvent): { lane: Lane; beat: Beat } {
  if (event.kind === "created") {
    return { lane: "controller", beat: { category: "discovery", title: "Run initialized", tone: "amber" } };
  }
  const beat = storyBeat(event, terminal);
  if (beat?.category === "check" || beat?.category === "review") return { lane: "checks", beat };
  if (beat?.category === "change" && (event.evidence?.edit_path || event.evidence?.paths?.length || event.files?.length || event.kind === "checkpoint")) {
    return { lane: "worker", beat };
  }
  const { evidence } = event;
  if (event.kind === "tool_result") {
    const name = event.label.replace(/^tool result /, "");
    const lane = name === "run_review_witness" || name === "submit_review" ? "checks" : "worker";
    return { lane, beat: { category: lane === "checks" ? "check" : "change", title: words(name),
      tone: evidence?.tool_failed ? "red" : lane === "checks" ? "green" : "violet",
      detail: evidence?.tool_failed ? "Tool error" : undefined } };
  }
  if (event.kind === "usage") {
    return { lane: "worker", beat: { category: "change", title: "Model response", tone: "violet",
      detail: event.tokens == null ? undefined : `${event.tokens.toLocaleString()} tokens` } };
  }
  if (beat) return { lane: "controller", beat };
  const lane = /review/i.test(event.session ?? event.role ?? "") ? "checks" :
    event.session || ["message", "response", "tool_started", "api_timing", "tool_timing"].includes(event.kind)
      ? "worker" : "controller";
  return { lane, beat: {
    category: lane === "checks" ? "review" : lane === "worker" ? "change" : "discovery",
    title: words(event.label || event.kind),
    tone: event.severity === "error" ? "red" : lane === "checks" ? "green" : lane === "worker" ? "violet" : "amber",
  } };
}

export function ReplayFeeds({ events, timeline, terminal, formatTime, durationMs, clockMs, select, children }: {
  events: PlaybackEvent[];
  timeline: PlaybackEvent[];
  clockMs: number;
  select: (event: PlaybackEvent) => void;
  terminal?: PlaybackEvent;
  formatTime: (ms: number) => string;
  durationMs: number;
  children: ReactNode;
}) {
  const [filter, setFilter] = useState<Lane | "all">("all");
  const index = useMemo(() => timeline.map((event) => ({ event, ...classify(event, terminal) })), [timeline, terminal]);
  const bins = useMemo(() => {
    const counts = Array.from({ length: bucketCount }, () => ({ total: 0, worker: 0, checks: 0, controller: 0 }));
    for (const { event, lane } of index) {
      const bin = Math.min(bucketCount - 1, Math.floor(bucketCount * event.display_ms / Math.max(1, durationMs)));
      counts[bin].total++;
      counts[bin][lane]++;
    }
    return counts;
  }, [index, durationMs]);
  const peak = Math.max(1, ...bins.map(bin => bin.total));
  const visible = index.slice(0, events.length);
  const counts = { worker: 0, checks: 0, controller: 0 };
  for (const row of visible) counts[row.lane]++;
  const activeFilter = filter !== "all" && counts[filter] ? filter : "all";
  const rows = activeFilter === "all" ? visible : visible.filter((row) => row.lane === activeFilter);
  return (
    <section className="event-console" aria-label="Recorded activity">
      <header className="console-head"><h2>Run transcript</h2>
        <span>{events.length.toLocaleString()} / {timeline.length.toLocaleString()} events</span>
      </header>
      <div className="event-signal" aria-hidden="true">
        {bins.map((bin, i) => (
          <span key={i} className={i / bucketCount <= clockMs / Math.max(1, durationMs) ? "played" : ""}
            style={{ height: bin.total ? 3 + 20 * Math.sqrt(bin.total / peak) : 1 }}>
            {feeds.filter(({ id }) => bin[id] > 0).map(({ id, tone }) => (
              <i key={id} className={`tone-${tone}`} style={{ flexGrow: bin[id] }} />
            ))}
          </span>
        ))}
      </div>
      <nav className="console-filters" aria-label="Transcript channels">
        <button aria-pressed={activeFilter === "all"} onClick={() => setFilter("all")}>All</button>
        {feeds.filter(({ id }) => counts[id]).map(({ id, title, tone }) => (
          <button key={id} title={title} className={`tone-${tone}`} aria-pressed={activeFilter === id}
            onClick={() => setFilter(id)}>{laneLabels[id]} <small>{counts[id].toLocaleString()}</small></button>
        ))}
      </nav>
      {rows.length ? <ol className="transcript-rows" aria-label="Latest recorded events">
        {rows.slice(-40).reverse().map(({ event, lane, beat }) => {
          const detail = [beat.detail, event.evidence?.duration_seconds == null ? "" : `${event.evidence.duration_seconds.toFixed(2)}s`,
            event.evidence?.model, event.session, event.round == null ? "" : `round ${event.round}`].filter(Boolean).join(" · ");
          return <li key={event.seq}><button onClick={() => select(event)} className={`tone-${beat.tone}`}
            title={`Inspect event ${event.seq} · ${beat.title} ${detail}`}>
            <time>{formatTime(event.offset_ms)}</time><span className="source">{laneLabels[lane]}</span>
            <span className="entry-text"><strong>{beat.title}</strong> <small>{detail}</small></span>
          </button></li>;
        })}
      </ol> : <p className="console-empty">No timestamped events were archived for this run.</p>}
      {children}
    </section>
  );
}
