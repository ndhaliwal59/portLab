import type { TimelineEvent } from "../types";

export function eventText(event: TimelineEvent): string {
  return `${event.kind} ${event.label} ${event.outcome ?? ""}`.toLowerCase();
}

export function isBaselineEvent(event: TimelineEvent): boolean {
  const text = eventText(event);
  return /baseline/.test(text) && !/\b(start|end)\b/.test(text);
}

export function isCheckpointEvent(event: TimelineEvent): boolean {
  return event.kind === "checkpoint" || event.kind === "round_diff" || Boolean(event.files?.length);
}

export function isVerificationEvent(event: TimelineEvent): boolean {
  const text = eventText(event);
  return (
    event.kind === "verification_result" ||
    event.kind === "check_result" ||
    /\bverify\b/.test(text) ||
    (/(test|check|verification)/.test(text) && /(pass|fail|error|ok)/.test(text))
  );
}

export function isBenchmarkEvent(event: TimelineEvent): boolean {
  return event.kind === "baseline_metrics" || event.kind === "metrics_snapshot" || /(benchmark|metric)/.test(event.kind);
}

export function isReviewEvent(event: TimelineEvent): boolean {
  return event.kind === "review_result" || event.kind.startsWith("review_");
}

export function isFinalStartEvent(event: TimelineEvent): boolean {
  const text = eventText(event);
  return event.kind === "phase" && (event.phase === "final" || /\bfinal\b/.test(text)) && /\bstart\b/.test(text);
}

export function isFinalResultEvent(event: TimelineEvent): boolean {
  return (
    (event.kind === "metrics_snapshot" && /\bfinal\b/.test(eventText(event))) ||
    event.kind === "run_finished" ||
    event.kind === "final_result"
  );
}

export function checkPassed(event: TimelineEvent): boolean | null {
  const text = eventText(event);
  if (/\b(fail|failed|failure|error|timed out)\b/.test(text)) return false;
  if (/\b(pass|passed|ok)\b/.test(text)) return true;
  if (event.kind === "verification_result") {
    const outcome = (event.outcome || "").toLowerCase();
    if (outcome) return !/(fail|error)/.test(outcome);
    return true;
  }
  return null;
}

export function latestCheck(events: TimelineEvent[]): TimelineEvent | null {
  for (let index = events.length - 1; index >= 0; index -= 1) {
    if (isVerificationEvent(events[index])) return events[index];
  }
  return null;
}

export interface MilestoneFlags {
  baseline: boolean;
  checkpoint: boolean;
  verification: boolean;
  review: boolean;
  finalStart: boolean;
  result: boolean;
}

export function milestones(events: TimelineEvent[]): MilestoneFlags {
  return {
    baseline: events.some(isBaselineEvent),
    checkpoint: events.some(isCheckpointEvent),
    verification: events.some(isVerificationEvent),
    review: events.some(isReviewEvent),
    finalStart: events.some(isFinalStartEvent),
    result: events.some(isFinalResultEvent),
  };
}

export type EventTone = "neutral" | "writer" | "benchmark" | "check" | "final";

export function eventTone(event: TimelineEvent): { tone: EventTone; failed: boolean } {
  if (isFinalResultEvent(event)) return { tone: "final", failed: false };
  if (isVerificationEvent(event)) return { tone: "check", failed: checkPassed(event) === false };
  if (isBenchmarkEvent(event)) return { tone: "benchmark", failed: false };
  if (event.kind === "agent_session" || event.role === "writer" || isCheckpointEvent(event)) {
    return { tone: "writer", failed: false };
  }
  return { tone: "neutral", failed: false };
}
