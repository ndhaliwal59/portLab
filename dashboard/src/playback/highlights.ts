import type { TimelineEvent } from "../types";
import { storyBeat, terminalEvent } from "./story";
import { verificationSpans } from "./verification";
import type { PlaybackEvent } from "./gaps";

export const HIGHLIGHT_RESULT_AT_MS = 13_000;
export const HIGHLIGHT_LAST_EVENT_AT_MS = 15_000;
export const HIGHLIGHT_GAP_THRESHOLD_MS = 20_000;

export interface HighlightCompression {
  events: PlaybackEvent[];
  duration_ms: number;
  real_duration_ms: number;
  gaps: Array<{ after_seq: number; gap_ms: number; at_display_ms: number }>;
  result_at_ms: number;
}

interface Anchor {
  index: number;
  offset_ms: number;
  display_ms: number;
}

function displayFor(
  event: TimelineEvent,
  index: number,
  anchors: Anchor[],
): number {
  const previous = anchors.filter((anchor) => anchor.index < index).pop();
  const next = anchors.find((anchor) => anchor.index > index);
  if (!previous) {
    return next ? next.display_ms : 0;
  }
  if (!next) return previous.display_ms;
  const offsetSpan = next.offset_ms - previous.offset_ms;
  const fraction = offsetSpan > 0
    ? (event.offset_ms - previous.offset_ms) / offsetSpan
    : (index - previous.index) / (next.index - previous.index);
  const clamped = Math.max(0, Math.min(1, fraction));
  return previous.display_ms + (next.display_ms - previous.display_ms) * clamped;
}

export function compressHighlights(timeline: TimelineEvent[]): HighlightCompression {
  const ordered = [...timeline].sort((left, right) => left.offset_ms - right.offset_ms || left.seq - right.seq);
  if (!ordered.length) {
    return {
      events: [],
      duration_ms: 0,
      real_duration_ms: 0,
      gaps: [],
      result_at_ms: HIGHLIGHT_RESULT_AT_MS,
    };
  }

  const anchors: Anchor[] = [
    { index: 0, offset_ms: ordered[0].offset_ms, display_ms: 0 },
  ];
  const terminal = terminalEvent(ordered);
  const resultIndex = terminal ? ordered.indexOf(terminal) : ordered.length - 1;
  const beforeResult = ordered.slice(1, terminal ? resultIndex : undefined);
  const selected = new Set<TimelineEvent>();
  const pick = (match: (event: TimelineEvent) => boolean) => {
    const event = beforeResult.find(match);
    if (event) selected.add(event);
  };
  pick((event) => Boolean(event.evidence?.target) || event.kind === "baseline_metrics");
  pick((event) => Boolean(event.evidence?.paths?.length || event.files?.length) ||
    ["checkpoint", "round_diff"].includes(event.kind));
  const firstEdit = beforeResult.find((event) => event.evidence?.edit_path);
  if (firstEdit) pick((event) => Boolean(event.evidence?.edit_path && event.evidence.edit_path !== firstEdit.evidence?.edit_path));
  pick((event) => Boolean(event.evidence?.worker_test));
  pick((event) => event.kind === "verification_result");
  pick((event) => storyBeat(event)?.category === "check" && !event.evidence?.worker_test);
  pick((event) => storyBeat(event)?.category === "recovery" && event.kind !== "api_error");
  pick((event) => Boolean(event.evidence?.verdict) || event.kind === "review_result");
  const measurement = [...beforeResult].reverse().find((event) =>
    storyBeat(event)?.category === "measure" && event.kind !== "baseline_metrics");
  if (measurement) selected.add(measurement);
  const verification = verificationSpans(ordered, terminal);
  for (const { start, end } of verification) {
    selected.add(start);
    selected.add(end);
  }
  const milestones = beforeResult.filter((event) => selected.has(event));
  const spacing = verification.length
    ? Math.max(1_150, 8_700 / Math.max(1, milestones.length - 1))
    : 8_700 / Math.max(1, milestones.length - 1);
  const extraTime = Math.max(0, (milestones.length - 1) * spacing - 8_700);
  const terminalTime = HIGHLIGHT_RESULT_AT_MS + extraTime;
  const lastEventTime = HIGHLIGHT_LAST_EVENT_AT_MS + extraTime;
  milestones.forEach((event, index) => {
    anchors.push({
      index: ordered.indexOf(event),
      offset_ms: event.offset_ms,
      display_ms: Math.round(1900 + index * spacing),
    });
  });
  if (terminal && resultIndex > 0) {
    anchors.push({ index: resultIndex, offset_ms: terminal.offset_ms, display_ms: terminalTime });
  }
  const resultAt = resultIndex === 0 && terminal ? 0 : Math.round(terminalTime);
  const lastIndex = ordered.length - 1;
  if (lastIndex > anchors[anchors.length - 1].index) {
    anchors.push({
      index: lastIndex, offset_ms: ordered[lastIndex].offset_ms,
      display_ms: terminal ? resultAt : lastEventTime,
    });
  }

  const rows: PlaybackEvent[] = [];
  let previousDisplay = 0;
  for (let index = 0; index < ordered.length; index += 1) {
    const event = ordered[index];
    const exact = anchors.find((anchor) => anchor.index === index);
    const rawDisplay = exact ? exact.display_ms : displayFor(event, index, anchors);
    const display = Math.max(previousDisplay, Math.round(rawDisplay));
    previousDisplay = display;
    rows.push({ ...event, display_ms: display });
  }

  const gaps: HighlightCompression["gaps"] = [];
  for (let index = 1; index < ordered.length; index += 1) {
    const gap = ordered[index].offset_ms - ordered[index - 1].offset_ms;
    if (gap > HIGHLIGHT_GAP_THRESHOLD_MS) {
      gaps.push({
        after_seq: ordered[index - 1].seq,
        gap_ms: gap,
        at_display_ms: rows[index].display_ms,
      });
    }
  }

  return {
    events: rows,
    duration_ms: terminal ? resultAt : previousDisplay + 1_000,
    real_duration_ms: ordered[ordered.length - 1].offset_ms,
    gaps,
    result_at_ms: resultAt,
  };
}
