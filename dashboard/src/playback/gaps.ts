import type { TimelineEvent } from "../types";

export interface PlaybackEvent extends TimelineEvent {
  display_ms: number;
  gap_before_ms?: number;
}

export interface TimelineCompression {
  events: PlaybackEvent[];
  duration_ms: number;
  real_duration_ms: number;
  gaps: Array<{ after_seq: number; gap_ms: number; at_display_ms: number }>;
}

export interface GapOptions {
  realTime?: boolean;
  thresholdMs?: number;
  replacementMs?: number;
}

const DEFAULT_THRESHOLD_MS = 20_000;
const DEFAULT_REPLACEMENT_MS = 500;

export function compressTimeline(
  events: TimelineEvent[],
  options: GapOptions = {},
): TimelineCompression {
  const threshold = options.thresholdMs ?? DEFAULT_THRESHOLD_MS;
  const replacement = options.replacementMs ?? DEFAULT_REPLACEMENT_MS;
  const ordered = [...events].sort((left, right) => left.offset_ms - right.offset_ms);
  const rows: PlaybackEvent[] = [];
  const gaps: TimelineCompression["gaps"] = [];
  let display = 0;
  let previous: TimelineEvent | null = null;
  for (const event of ordered) {
    if (previous) {
      const gap = Math.max(0, event.offset_ms - previous.offset_ms);
      if (!options.realTime && gap > threshold) {
        display += replacement;
        gaps.push({ after_seq: previous.seq, gap_ms: gap, at_display_ms: display });
      } else {
        display += gap;
      }
    }
    rows.push({ ...event, display_ms: display });
    previous = event;
  }
  const realDuration = ordered.length ? ordered[ordered.length - 1].offset_ms : 0;
  return {
    events: rows,
    duration_ms: display,
    real_duration_ms: realDuration,
    gaps,
  };
}

export function visibleEvents(events: PlaybackEvent[], clockMs: number): PlaybackEvent[] {
  return events.filter((event) => event.display_ms <= clockMs);
}
