import type { FileRow, HotspotRow, TimelineEvent } from "../types";

export interface DerivedState {
  activePhase: string | null;
  runningSessions: string[];
  completedRounds: number[];
  hotspots: HotspotRow[];
  hotspotStatuses: Record<string, string>;
  files: FileRow[];
  tokens: number;
  cost_usd: number;
  logLines: TimelineEvent[];
  errors: TimelineEvent[];
}

function number(value: unknown): number {
  const parsed = Number(value);
  return Number.isFinite(parsed) ? parsed : 0;
}

function fileRow(raw: Record<string, unknown>, event: TimelineEvent): FileRow {
  return {
    path: String(raw.path || ""),
    status: String(raw.status || "M"),
    additions: raw.additions === undefined ? null : number(raw.additions),
    deletions: raw.deletions === undefined ? null : number(raw.deletions),
    binary: Boolean(raw.binary),
    commit: (raw.commit as string | null | undefined) ?? null,
    round: event.round ?? null,
    at_ms: event.at_ms,
  };
}

export function deriveState(visible: TimelineEvent[]): DerivedState {
  const open = new Set<string>();
  const sessions = new Set<string>();
  const rounds = new Set<number>();
  const hotspotMap = new Map<string, HotspotRow>();
  const hotspotStatuses: Record<string, string> = {};
  const files = new Map<string, FileRow>();
  const errors: TimelineEvent[] = [];
  let tokens = 0;
  let cost = 0;
  let activePhase: string | null = null;

  for (const event of visible) {
    tokens += number(event.tokens);
    cost += number(event.cost_usd);
    if (event.severity === "error" || event.severity === "warning") {
      errors.push(event);
    }
    if (event.kind === "phase") {
      const phase = event.phase || event.label.split(" ")[0];
      if (event.label.includes("start")) {
        open.add(phase);
        activePhase = phase;
      } else {
        open.delete(phase);
        if (activePhase === phase) {
          activePhase = open.size ? Array.from(open).pop() || null : null;
        }
      }
    }
    if (event.kind === "project_phase") {
      activePhase = event.phase || event.label.replace(/^phase /, "");
    }
    if (event.kind === "agent_session" && event.session) {
      if (event.label.includes("start")) {
        sessions.add(event.session);
      } else {
        sessions.delete(event.session);
      }
    }
    if (event.kind === "metrics_snapshot" && event.round != null) {
      rounds.add(event.round);
    }
    if (event.kind === "hotspot_inventory" && Array.isArray(event.hotspots)) {
      for (const raw of event.hotspots as Array<Record<string, unknown>>) {
        const identifier = String(raw.id || raw.function || raw.qualname || "");
        if (!identifier) continue;
        const row: HotspotRow = {
          rank: raw.rank === undefined ? null : number(raw.rank),
          id: identifier,
          file: (raw.file as string | null | undefined) ?? null,
          qualname: (raw.qualname as string | null | undefined) ?? null,
          line: raw.line === undefined ? null : number(raw.line),
          share: raw.share === undefined ? null : number(raw.share),
          gain_estimate: raw.gain_estimate === undefined ? null : number(raw.gain_estimate),
          status: raw.selected ? "selected" : "ranked",
          region_id: (raw.region_id as string | null | undefined) ?? identifier,
        };
        hotspotMap.set(identifier, row);
      }
    }
    if (event.kind === "region_outcome" && event.region_id) {
      const status = String(event.outcome || "completed");
      hotspotStatuses[event.region_id] = status;
      const row = hotspotMap.get(event.region_id);
      if (row) row.status = status;
    }
    if (Array.isArray(event.files)) {
      for (const raw of event.files as Array<Record<string, unknown>>) {
        const row = fileRow(raw, event);
        if (row.path) files.set(row.path, row);
      }
    }
  }

  return {
    activePhase,
    runningSessions: Array.from(sessions),
    completedRounds: Array.from(rounds).sort((left, right) => left - right),
    hotspots: Array.from(hotspotMap.values()).sort((left, right) => number(left.rank) - number(right.rank)),
    hotspotStatuses,
    files: Array.from(files.values()).sort((left, right) => left.path.localeCompare(right.path)),
    tokens,
    cost_usd: Math.round(cost * 1e8) / 1e8,
    logLines: visible,
    errors,
  };
}
