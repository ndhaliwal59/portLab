import type { TimelineEvent } from "../types";

export function verificationSpans<T extends TimelineEvent>(events: T[], terminal?: T) {
  const spans: { start: T; end: T }[] = [];
  let start: T | undefined;

  for (const event of events) {
    const verification = event.phase === "verification" || event.phase === "verify";
    const phaseStart = event.kind === "project_phase" || (event.kind === "phase" && /\bstart$/.test(event.label));
    const verificationEnd = event.kind === "phase" && verification && /\bend$/.test(event.label);
    if (start && (event === terminal || verificationEnd || (phaseStart && !verification))) {
      spans.push({ start, end: event });
      start = undefined;
    }
    if (event === terminal) break;
    if (phaseStart && verification) start ??= event;
  }
  if (start && events.at(-1) !== start) spans.push({ start, end: events[events.length - 1] });
  return spans;
}
