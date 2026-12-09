import type { CheckCounts, TimelineEvent } from "../types";

export type Category = "discovery" | "change" | "check" | "recovery" | "review" | "measure" | "result";
export type Beat = { category: Category; title: string; detail?: string; tone: string };

const phases: Record<string, Beat> = {
  discovery: { category: "discovery", title: "Find the Python hotspot", tone: "amber" },
  research: { category: "discovery", title: "Find the Python hotspot", tone: "amber" },
  freeze: { category: "discovery", title: "Freeze the benchmark inputs", tone: "amber" },
  baseline: { category: "measure", title: "Measure the Python baseline", tone: "amber" },
  writer: { category: "change", title: "Port the hot path to Rust", tone: "violet" },
  verification: { category: "check", title: "Verify the candidate wheel", detail: "Rust build and lint, wheel packaging, and upstream tests", tone: "amber" },
  verify: { category: "check", title: "Verify the candidate wheel", detail: "Rust build and lint, wheel packaging, and upstream tests", tone: "amber" },
  correctness_repair: { category: "recovery", title: "Repair a correctness issue", tone: "red" },
  review_repair: { category: "recovery", title: "Address review findings", tone: "red" },
  performance_repair: { category: "recovery", title: "Rework the candidate for performance", tone: "red" },
  recovery_preflight: { category: "recovery", title: "Check the recovered workspace", tone: "red" },
  implementation_review: { category: "review", title: "Review the implementation independently", tone: "violet" },
  review: { category: "review", title: "Review the implementation independently", tone: "violet" },
  final_confirmation: { category: "measure", title: "Benchmark the reviewed build", tone: "amber" },
  final: { category: "measure", title: "Benchmark the reviewed build", tone: "amber" },
};

const recovery: Record<string, string> = {
  controller_intervention: "Controller intervened",
  machine_recovery: "Recovered the worker VM",
  controller_continuation: "Resumed the run",
  run_interrupted: "Run interrupted",
  controller_candidate_repair: "Controller repaired the candidate",
  controller_checkpoint_restore: "Restored a checkpoint",
  cumulative_repair_rejected: "Rejected a repair",
  run_failed: "Run attempt failed",
  api_error: "Model request failed",
  api_pause: "Paused model requests",
  budget_pause: "Paused at budget limit",
};

export const checkNames: Record<string, string> = {
  mapped_tests: "Upstream tests",
  check: "Rust build check",
  clippy: "Rust lint",
  wheel: "Wheel build",
  smoke: "Smoke test",
  review_witnesses: "Regression checks",
};

export const words = (value: string) => value.replace(/_/g, " ");

export function testSummary(result: CheckCounts): string | undefined {
  const { passed, executed, count } = result;
  if (executed == null) return undefined;
  const ran = executed.toLocaleString();
  const total = count != null && count !== executed ? ` · ${count.toLocaleString()} collected` : "";
  return passed ? `${ran}/${ran} executed without failure${total}` : `${ran} tests ran · suite failed${total}`;
}

export function resultState(event: TimelineEvent): string | null {
  if (!["project_result", "run_finished", "final_result"].includes(event.kind)) return null;
  return event.evidence?.state ?? event.label.replace(/^(result|finished)\s+/, "");
}

export function terminalEvent<T extends TimelineEvent>(events: T[]): T | undefined {
  return [...events].reverse().find((event) => resultState(event) !== null) ??
    [...events].reverse().find((event) => event.kind === "metrics_snapshot" && /^final\b/.test(event.label));
}

export function storyBeat(event: TimelineEvent, terminal?: TimelineEvent): Beat | null {
  const { kind, evidence, label, files, phase } = event;
  if (event === terminal) {
    const state = resultState(event);
    const success = !state || ["accepted", "completed"].includes(state);
    return {
      category: "result", title: state ? `Run ${words(state)}` : "Final measurement",
      tone: success ? "pink" : "red",
    };
  }
  const state = resultState(event);
  if (state) {
    if (["accepted", "completed"].includes(state)) {
      return { category: "measure", title: "Recorded the final result", tone: "amber" };
    }
    return { category: "recovery", title: `Attempt ${words(state)}`, tone: "red" };
  }
  if (kind === "project_phase" || (kind === "phase" && /\bstart\b/.test(label))) {
    return phases[phase ?? ""] ?? (phase ? { category: "discovery", title: words(phase), tone: "amber" } : null);
  }
  if (kind === "research_plan" && evidence?.target) {
    return { category: "discovery", title: "Selected a hotspot", detail: evidence.target, tone: "amber" };
  }
  if (evidence?.edit_path) {
    const path = evidence.edit_path.replace(/^candidate\//, "");
    const count = evidence.replacements;
    return { category: "change", title: "Edited file",
      detail: count == null ? path : `${path} · ${count} ${count === 1 ? "replacement" : "replacements"}`, tone: "violet" };
  }
  if (evidence?.worker_test) {
    const test = evidence.worker_test;
    return { category: "check", title: test.passed ? "Worker tests passed" : "Worker tests failed",
      detail: testSummary(test), tone: test.passed ? "green" : "red" };
  }
  if (evidence?.paths?.length || files?.length || kind === "checkpoint" || kind === "round_diff") {
    const paths = evidence?.paths ?? files?.map((file) => String(file.path ?? "")).filter(Boolean) ?? [];
    return {
      category: "change", tone: "violet",
      title: kind === "checkpoint" ? "Saved a checkpoint" : kind === "round_diff" ? "Recorded a patch" : "Worker submitted code",
      detail: paths.length ? paths[0] + (paths.length > 1 ? ` +${paths.length - 1} more` : "") : undefined,
    };
  }
  if (kind === "verification_result" || kind === "check_result") {
    const failed = event.severity === "error" || /\b(failed?|error|timed out)\b/i.test(label);
    const passed = /\b(passed?|ok)\b/i.test(label);
    const command = label.replace(/^verify /, "").replace(/ (pass|fail)$/, "");
    return {
      category: "check", title: `${checkNames[command] ?? words(command)} ${failed ? "failed" : passed ? "passed" : "reported"}`,
      detail: evidence?.check_counts ? testSummary(evidence.check_counts) : undefined,
      tone: failed ? "red" : passed ? "green" : "amber",
    };
  }
  if (kind === "review_result" || kind === "implementation_review" || evidence?.verdict) {
    const verdict = evidence?.verdict ?? label.replace(/^review /, "");
    return {
      category: "review", title: verdict === "approve" ? "Review approved" : verdict === "changes_required" ? "Review requested changes" : "Review returned a verdict",
      detail: verdict === "approve" ? undefined : words(verdict), tone: verdict === "approve" ? "green" : "red",
    };
  }
  if (recovery[kind]) return { category: "recovery", title: recovery[kind], tone: "red" };
  if (kind === "baseline_metrics" || kind === "workload_baseline" || kind === "metrics_snapshot") {
    return {
      category: "measure",
      title: kind === "metrics_snapshot" ? "Recorded benchmark results" : "Python baseline measured",
      tone: "amber",
    };
  }
  return null;
}
