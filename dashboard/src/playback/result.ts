import type { RunView } from "../types";

function positive(value: unknown): number | null {
  return typeof value === "number" && Number.isFinite(value) && value > 0 ? value : null;
}

function interval(value: unknown): number[] | null {
  return Array.isArray(value) && value.length === 2 && value.every(positive) ? value : null;
}

export function finalComparison(view: Pick<RunView, "final">) {
  const final = view.final;
  const reference = positive(final?.reference_total_ns);
  const candidate = positive(final?.candidate_total_ns);
  if (reference && candidate) {
    return {
      speedup: positive(final?.overall) ?? reference / candidate,
      baselineNs: reference,
      candidateNs: candidate,
      caseName: null,
      ci: interval(final?.speedup_ci95),
      pairs: final?.process_pairs,
      workloads: final?.workload_count,
    };
  }
  for (const row of final?.cases ?? []) {
    const medians = row.medians as Record<string, unknown> | undefined;
    const baselineNs = positive(medians?.baseline ?? row.reference_median_ns);
    const candidateNs = positive(medians?.candidate ?? row.candidate_median_ns ?? row.candidate_ns);
    if (baselineNs && candidateNs) {
      return {
        speedup: positive(row.speedup) ?? baselineNs / candidateNs,
        baselineNs,
        candidateNs,
        caseName: String(row.id ?? row.workload ?? row.name ?? "Recorded workload"),
        ci: interval(row.speedup_ci95 ?? row.ci95),
        pairs: final?.process_pairs,
        workloads: null,
      };
    }
  }
  return {
    speedup: positive(final?.overall), baselineNs: null, candidateNs: null, caseName: null,
    ci: interval(final?.speedup_ci95), pairs: final?.process_pairs, workloads: final?.workload_count,
  };
}

export function formatNs(value: number | null): string {
  if (value == null || !Number.isFinite(value)) return "Unavailable";
  if (value >= 1_000_000_000) return `${(value / 1_000_000_000).toFixed(2)} s`;
  if (value >= 100_000) return `${(value / 1_000_000).toFixed(2)} ms`;
  if (value >= 1_000) return `${(value / 1_000).toFixed(1)} µs`;
  return `${value.toFixed(0)} ns`;
}

export function formatSpeedup(value: number | null): string | null {
  return value != null && Number.isFinite(value) ? `${value.toFixed(2)}×` : null;
}
