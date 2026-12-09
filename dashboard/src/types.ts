export type Capability = "full" | "partial" | "unavailable";
export type Capabilities = Record<string, Capability>;

export interface RunSummary {
  job_id: string;
  project_name?: string | null;
  project_id?: string | null;
  version?: string | null;
  target?: string | null;
  state?: string | null;
  finished_at?: string | null;
  started_at?: string | null;
  duration_seconds?: number | null;
  turns?: number | null;
  tokens?: number | null;
  cost_usd?: number | null;
  rounds?: number | null;
  files_changed?: number | null;
  stop_reason?: string | null;
}

export interface CheckCounts {
  passed: boolean;
  executed?: number;
  count?: number;
  replayed?: number;
}

export interface TimelineEvent {
  seq: number;
  at_ms: number;
  offset_ms: number;
  kind: string;
  label: string;
  phase?: string | null;
  session?: string | null;
  role?: string | null;
  round?: number | null;
  region_id?: string | null;
  severity?: "info" | "warning" | "error" | string;
  ref?: number | string | null;
  tokens?: number | null;
  cost_usd?: number | null;
  files?: Array<Record<string, unknown>> | null;
  hotspots?: Array<Record<string, unknown>> | null;
  outcome?: string | null;
  evidence?: {
    target?: string;
    model?: string;
    usage?: {
      input_tokens?: number;
      cache_read_input_tokens?: number;
      cache_creation_input_tokens?: number;
      output_tokens?: number;
    };
    paths?: string[];
    state?: string;
    verdict?: string;
    duration_seconds?: number;
    tool_failed?: boolean;
    edit_path?: string;
    replacements?: number;
    worker_test?: CheckCounts;
    check_counts?: CheckCounts;
    checks?: (CheckCounts & { name: string; duration_seconds?: number })[];
  };
}

export interface PhaseRow {
  phase: string;
  start_ms: number | null;
  end_ms: number | null;
  status: string;
  round?: number | null;
  region_id?: string | null;
  detail?: string | null;
  elapsed_seconds?: number | null;
}

export interface SessionRow {
  session: string;
  role?: string | null;
  model?: string | null;
  round?: number | null;
  region_id?: string | null;
  start_ms: number | null;
  end_ms: number | null;
  turns?: number | null;
  tokens?: number | null;
  cost_usd?: number | null;
  status?: string | null;
  terminal_tool?: string | null;
  prompt_sha256?: string | null;
  prompt_bytes?: number | null;
}

export interface HotspotRow {
  rank?: number | null;
  id?: string | null;
  file?: string | null;
  qualname?: string | null;
  line?: number | null;
  share?: number | null;
  gain_estimate?: number | null;
  status?: string | null;
  region_id?: string | null;
}

export interface BaselineRow {
  workloads?: Array<Record<string, unknown>>;
  results?: Array<Record<string, unknown>>;
  overall_reference_total_ns?: number | null;
  workload_hash?: string | null;
  reference_wheel_sha256?: string | null;
}

export interface RoundRow {
  round: number;
  region_id?: string | null;
  stage?: string | null;
  metrics?: Record<string, unknown> | null;
  files?: Array<Record<string, unknown>>;
  verification?: VerificationRow[];
  gain?: number | null;
  retained?: boolean | null;
  timing_seconds?: number | null;
  wheel?: string | null;
}

export interface FileRow {
  path: string;
  status: string;
  additions?: number | null;
  deletions?: number | null;
  binary?: boolean;
  commit?: string | null;
  round?: number | null;
  at_ms?: number | null;
}

export interface VerificationRow {
  round?: number | null;
  region_id?: string | null;
  command?: string | null;
  returncode?: number | null;
  timed_out?: boolean | null;
  duration_seconds?: number | null;
  output_tail?: string | null;
  passed?: boolean | null;
  executed?: number;
  count?: number;
  replayed?: number;
  at_ms?: number | null;
}

export interface ReviewRow {
  review_round?: number | null;
  verdict?: string | null;
  issues?: unknown[];
  duration_seconds?: number | null;
  session?: string | null;
  diff_stat?: Record<string, unknown> | null;
  at_ms?: number | null;
}

export interface FinalRow {
  overall?: number | null;
  cases?: Array<Record<string, unknown>>;
  accepted_commit?: string | null;
  wheel?: string | null;
  compared_to_baseline?: boolean;
  passed?: boolean | null;
  reference_total_ns?: number | null;
  candidate_total_ns?: number | null;
  speedup_ci95?: [number, number] | number[] | null;
  process_pairs?: number | null;
  workload_count?: number | null;
}

export interface ArtifactRow {
  path: string;
  sha256?: string | null;
  bytes?: number | null;
  kind?: string | null;
  blob_name?: string | null;
  body?: string | null;
}

export interface RunView {
  schema_version: number;
  demo?: boolean;
  capabilities: Capabilities;
  run: {
    job_id: string;
    run_id: string;
    project?: string | null;
    version?: string | null;
    target?: string | null;
    state?: string | null;
    stop_reason?: string | null;
    started_at?: number | null;
    duration_seconds?: number | null;
    turns?: number | null;
    tokens?: number | null;
    cost_usd?: number | null;
    accepted_commit?: string | null;
    rounds?: number | null;
    files_changed?: number | null;
    hashes?: Record<string, string | null>;
  };
  environment: Record<string, unknown> | null;
  phases: PhaseRow[];
  sessions: SessionRow[];
  hotspots: HotspotRow[];
  baseline: BaselineRow | null;
  rounds: RoundRow[];
  files: FileRow[];
  verification: VerificationRow[];
  reviews: ReviewRow[];
  errors: Array<Record<string, unknown>>;
  final: FinalRow | null;
  artifacts: ArtifactRow[];
  timeline: TimelineEvent[];
}
