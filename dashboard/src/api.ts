import type { RunSummary, RunView, TimelineEvent } from "./types";
import mockRunData from "./mock/run.json";

export class ApiError extends Error {
  status: number;

  constructor(status: number, message: string) {
    super(message);
    this.status = status;
  }
}

async function getJson<T>(path: string): Promise<T> {
  const response = await fetch(path, { cache: "no-store" });
  if (!response.ok) {
    let message = response.statusText;
    try {
      const payload = await response.json();
      message = payload.error || message;
    } catch {
      // Keep the status text.
    }
    throw new ApiError(response.status, message);
  }
  return (await response.json()) as T;
}

const MOCK_RUN = mockRunData as unknown as RunView;
const MOCK_JOB_ID = MOCK_RUN.run.job_id;
const MOCK_SUMMARY: RunSummary = {
  job_id: MOCK_RUN.run.job_id,
  project_name: MOCK_RUN.run.project,
  project_id: MOCK_RUN.run.project,
  version: MOCK_RUN.run.version,
  target: MOCK_RUN.run.target,
  state: MOCK_RUN.run.state,
  duration_seconds: MOCK_RUN.run.duration_seconds,
  turns: MOCK_RUN.run.turns,
  tokens: MOCK_RUN.run.tokens,
  cost_usd: MOCK_RUN.run.cost_usd,
  rounds: MOCK_RUN.run.rounds,
  files_changed: MOCK_RUN.run.files_changed,
  stop_reason: MOCK_RUN.run.stop_reason,
};

const MOCK_LOGS: LogRow[] = [
  {
    kind: "activity",
    body: [
      "2026-11-30T14:00:00Z # demo run: research started",
      "2026-11-30T14:00:10Z # demo run: baseline measured 1.0ms",
      "2026-11-30T14:00:20Z # demo run: writer submitted round 1",
      "2026-11-30T14:00:30Z # demo run: verification passed",
      "2026-11-30T14:00:40Z # demo run: accepted 1.24x",
    ].join("\n"),
  },
];

const MOCK_PATCH = [
  "--- a/src/core.py",
  "+++ b/src/core.py",
  "@@ -10,7 +10,7 @@",
  " def hot_path(values):",
  "-    return [value * 2 for value in values]",
  "+    return [value << 1 for value in values]",
].join("\n");

export interface RunsPageResponse {
  runs: RunSummary[];
  next_cursor: string | null;
  demo?: boolean;
  demo_reason?: string;
}

function demoPage(reason: string): RunsPageResponse {
  return { runs: [MOCK_SUMMARY], next_cursor: null, demo: true, demo_reason: reason };
}

export async function listRuns(cursor?: string): Promise<RunsPageResponse> {
  const params = new URLSearchParams({ limit: "50" });
  if (cursor) {
    params.set("cursor", cursor);
  }
  try {
    const page = await getJson<{ runs: RunSummary[]; next_cursor: string | null }>(
      `/api/runs?${params.toString()}`,
    );
    if (!page.runs.length && !cursor) {
      return demoPage("No runs have been uploaded yet.");
    }
    return page;
  } catch (reason) {
    if (!cursor) {
      return demoPage("No uploaded runs are available yet.");
    }
    throw reason;
  }
}

export function getRun(jobId: string): Promise<RunView> {
  if (jobId === MOCK_JOB_ID) {
    return Promise.resolve(MOCK_RUN);
  }
  return getJson(`/api/runs/${encodeURIComponent(jobId)}`);
}

export function getTimeline(jobId: string, afterSeq?: number): Promise<{ events: TimelineEvent[] }> {
  if (jobId === MOCK_JOB_ID) {
    return Promise.resolve({ events: MOCK_RUN.timeline as unknown as TimelineEvent[] });
  }
  const suffix = afterSeq === undefined ? "" : `?after_seq=${afterSeq}`;
  return getJson(`/api/runs/${encodeURIComponent(jobId)}/timeline${suffix}`);
}

export interface LogRow {
  kind: string;
  body: string;
  bytes?: number | null;
  truncated?: boolean;
  original_bytes?: number | null;
  stored_bytes?: number | null;
  clip_mode?: string | null;
}

export function getLogs(jobId: string, kind?: string): Promise<{ logs: LogRow[] }> {
  if (jobId === MOCK_JOB_ID) {
    const logs = kind ? MOCK_LOGS.filter((row) => row.kind === kind) : MOCK_LOGS;
    return Promise.resolve({ logs });
  }
  const suffix = kind ? `?kind=${encodeURIComponent(kind)}` : "";
  return getJson(`/api/runs/${encodeURIComponent(jobId)}/logs${suffix}`);
}

export async function getArtifact(jobId: string, path: string): Promise<string> {
  if (jobId === MOCK_JOB_ID) {
    return Promise.resolve(`diff --git a/${path} b/${path}\n${MOCK_PATCH}\n`);
  }
  const encoded = path.split("/").map(encodeURIComponent).join("/");
  const response = await fetch(`/api/runs/${encodeURIComponent(jobId)}/artifacts/${encoded}`, {
    cache: "no-store",
  });
  if (!response.ok) {
    throw new ApiError(response.status, "artifact body is not available");
  }
  return response.text();
}
