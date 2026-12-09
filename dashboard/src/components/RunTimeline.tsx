import type { CSSProperties, ReactNode } from "react";
import type { RunView } from "../types";
import type { Playback } from "../playback/usePlayback";
import type { PlaybackEvent } from "../playback/gaps";
import {
  checkPassed,
  isBenchmarkEvent,
  isFinalResultEvent,
  isVerificationEvent,
} from "../playback/events";
import { formatSpeedup } from "../playback/result";

interface Span {
  key: string;
  label: string;
  start: number;
  end: number;
  active: boolean;
  future: boolean;
}

function spanStyle(span: Span, duration: number): CSSProperties {
  const left = Math.max(0, Math.min(100, (span.start / duration) * 100));
  const width = Math.max(0.6, Math.min(100 - left, ((span.end - span.start) / duration) * 100));
  return { left: `${left}%`, width: `${width}%` };
}

function phaseSpans(events: PlaybackEvent[], duration: number, activePhase: string | null): Span[] {
  const starts = new Map<string, PlaybackEvent>();
  const spans: Span[] = [];
  const endFor = new Set<string>();
  for (const event of events) {
    if (event.kind !== "phase") continue;
    const name = event.phase || event.label.split(" ")[0];
    const key = `${name}:${event.round ?? ""}:${event.region_id ?? ""}`;
    const label = event.label.toLowerCase();
    if (label.includes("start")) {
      starts.set(key, event);
      continue;
    }
    if (label.includes("end") && starts.has(key)) {
      const start = starts.get(key) as PlaybackEvent;
      endFor.add(key);
      spans.push({
        key,
        label: name,
        start: start.display_ms,
        end: event.display_ms,
        active: name === activePhase,
        future: false,
      });
    }
  }
  for (const [key, start] of starts) {
    if (endFor.has(key)) continue;
    spans.push({
      key,
      label: key.split(":")[0],
      start: start.display_ms,
      end: duration,
      active: key.split(":")[0] === activePhase,
      future: false,
    });
  }
  return spans.sort((left, right) => left.start - right.start);
}

function agentSpans(events: PlaybackEvent[], duration: number): Span[] {
  const starts = new Map<string, PlaybackEvent>();
  const spans: Span[] = [];
  const ended = new Set<string>();
  for (const event of events) {
    if (event.kind !== "agent_session" || !event.session) continue;
    const label = event.label.toLowerCase();
    if (label.includes("start")) {
      starts.set(event.session, event);
    } else if (label.includes("end") && starts.has(event.session)) {
      const start = starts.get(event.session) as PlaybackEvent;
      ended.add(event.session);
      spans.push({
        key: event.session,
        label: event.session,
        start: start.display_ms,
        end: event.display_ms,
        active: false,
        future: false,
      });
    }
  }
  for (const [session, start] of starts) {
    if (ended.has(session)) continue;
    spans.push({
      key: session,
      label: session,
      start: start.display_ms,
      end: duration,
      active: false,
      future: false,
    });
  }
  return spans.sort((left, right) => left.start - right.start);
}

function Mark({
  event,
  clockMs,
  duration,
  tone,
  label,
  failed = false,
}: {
  event: PlaybackEvent;
  clockMs: number;
  duration: number;
  tone: "benchmark" | "check" | "final";
  label?: string;
  failed?: boolean;
}) {
  const left = Math.max(0, Math.min(100, (event.display_ms / duration) * 100));
  const future = event.display_ms > clockMs + 1;
  return (
    <span
      className={`timeline-mark ${tone}${failed ? " failed" : ""}${future ? " future" : ""}`}
      style={{ left: `${left}%` }}
      title={`${event.kind}: ${event.label}`}
      aria-label={label || event.label}
    >
      {label && <span className="timeline-mark-label">{label}</span>}
    </span>
  );
}

function Lane({
  label,
  ratio,
  children,
}: {
  label: string;
  ratio: number;
  children: ReactNode;
}) {
  return (
    <div className="lane">
      <span className="lane-label">{label}</span>
      <div className="lane-track">
        {children}
        <span className="playhead" style={{ left: `${Math.max(0, Math.min(100, ratio))}%` }} aria-hidden="true" />
      </div>
    </div>
  );
}

export function RunTimeline({ playback, view }: { playback: Playback; view: RunView }) {
  if (!playback.events.length || playback.durationMs <= 0) {
    return (
      <section className="run-timeline unavailable" aria-label="Run timeline">
        <div className="timeline-unavailable">
          <strong>Timeline unavailable</strong>
          <span>This run has no recorded event timeline. The recorded result is shown below.</span>
        </div>
      </section>
    );
  }

  const { events, durationMs, clockMs } = playback;
  const ratio = durationMs > 0 ? (clockMs / durationMs) * 100 : 0;
  const phases = phaseSpans(events, durationMs, playback.state.activePhase);
  const agents = agentSpans(events, durationMs);
  const benchmarks = events.filter((event) => isBenchmarkEvent(event) && !isFinalResultEvent(event));
  const checks = events.filter(isVerificationEvent);
  const finalEvent = events.find(isFinalResultEvent);
  const finalRevealed = Boolean(finalEvent && finalEvent.display_ms <= clockMs + 1);
  const finalValue = finalRevealed ? formatSpeedup(view.final?.overall ?? null) : null;

  const withFuture = (span: Span): Span => ({
    ...span,
    future: span.start > clockMs + 1,
    active: span.active && span.start <= clockMs + 1 && clockMs < span.end + 1,
  });

  return (
    <section
      className="run-timeline"
      aria-label={`Run timeline. ${phases.length} phases, ${agents.length} agent sessions, ${benchmarks.length} benchmark marks, ${checks.length} checks.`}
    >
      <div className="timeline-head">
        <span className="panel-kicker">Run timeline</span>
        <span className="timeline-legend" aria-hidden="true">
          <span className="legend-dot playhead-dot" /> playhead
          <span className="legend-dot writer-dot" /> writer
          <span className="legend-dot bench-dot" /> benchmark
          <span className="legend-dot check-dot" /> checks
          <span className="legend-dot result-dot" /> result
        </span>
      </div>
      <div className="timeline-lanes">
        <Lane label="Phases" ratio={ratio}>
          {phases.length === 0 && <span className="lane-empty">no phase marks</span>}
          {phases.map((span) => {
            const row = withFuture(span);
            return (
              <span
                className={`phase-span${row.active ? " active" : ""}${row.future ? " future" : ""}`}
                style={spanStyle(row, durationMs)}
                title={`${row.label}${row.active ? " (active)" : ""}`}
                key={row.key}
              >
                {row.label}
              </span>
            );
          })}
        </Lane>
        <Lane label="Agents" ratio={ratio}>
          {agents.length === 0 && <span className="lane-empty">no agent marks</span>}
          {agents.map((span) => {
            const row = withFuture(span);
            return (
              <span
                className={`agent-span${row.future ? " future" : ""}`}
                style={spanStyle(row, durationMs)}
                title={row.label}
                key={row.key}
              >
                {row.label}
              </span>
            );
          })}
        </Lane>
        <Lane label="Benchmarks" ratio={ratio}>
          {benchmarks.length === 0 && <span className="lane-empty">no benchmark marks</span>}
          {benchmarks.map((event) => (
            <Mark key={event.seq} event={event} clockMs={clockMs} duration={durationMs} tone="benchmark" />
          ))}
        </Lane>
        <Lane label="Checks" ratio={ratio}>
          {checks.length === 0 && <span className="lane-empty">no check marks</span>}
          {checks.map((event) => {
            const passed = checkPassed(event);
            return (
              <Mark
                key={event.seq}
                event={event}
                clockMs={clockMs}
                duration={durationMs}
                tone="check"
                failed={passed === false}
                label={passed == null ? undefined : passed ? "pass" : "fail"}
              />
            );
          })}
        </Lane>
        <Lane label="Result" ratio={ratio}>
          {!finalEvent && <span className="lane-empty">result not recorded</span>}
          {finalEvent && (
            <Mark
              event={finalEvent}
              clockMs={clockMs}
              duration={durationMs}
              tone="final"
              label={finalValue || "final"}
            />
          )}
        </Lane>
      </div>
    </section>
  );
}
