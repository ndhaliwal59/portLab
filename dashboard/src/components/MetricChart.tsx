import {
  Bar,
  BarChart,
  CartesianGrid,
  ComposedChart,
  ErrorBar,
  Legend,
  Line,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from "recharts";
import type { RunView } from "../types";

function speedup(value: unknown): number | null {
  const parsed = Number(value);
  return Number.isFinite(parsed) ? parsed : null;
}

function ci(row: Record<string, unknown>): [number, number] | null {
  const value = row.ci95 || row.speedup_ci95;
  if (Array.isArray(value) && value.length === 2) {
    const low = Number(value[0]);
    const high = Number(value[1]);
    return Number.isFinite(low) && Number.isFinite(high) ? [low, high] : null;
  }
  return null;
}

export function MetricChart({ view }: { view: RunView }) {
  const roundRows = view.rounds.map((round) => {
    const metrics = round.metrics || {};
    const overall = (metrics.overall as Record<string, unknown> | undefined) || {};
    const firstCase = Array.isArray(metrics.cases) && metrics.cases.length
      ? (metrics.cases[0] as Record<string, unknown>)
      : {};
    const speed = speedup(round.gain) ?? speedup(overall.speedup) ?? speedup(firstCase.speedup);
    const interval = ci(overall) || ci(firstCase);
    const row: Record<string, unknown> = {
      name: `R${round.round}`,
      speedup: speed,
      target: 1,
    };
    if (interval) {
      row.ci = interval;
    }
    return row;
  });

  const caseRows = new Map<string, { name: string; baseline?: number; final?: number }>();
  for (const raw of view.baseline?.results || []) {
    const row = raw as Record<string, unknown>;
    const name = String(row.id || row.workload || "workload");
    caseRows.set(name, {
      name,
      baseline: Number(row.median_ns) || 0,
    });
  }
  for (const raw of view.final?.cases || []) {
    const row = raw as Record<string, unknown>;
    const name = String(row.id || row.workload || "workload");
    const medians = (row.medians as Record<string, unknown> | undefined) || {};
    const current = caseRows.get(name) || { name };
    current.baseline = Number(medians.baseline) || current.baseline || 0;
    current.final = Number(medians.candidate) || Number(row.candidate_ns) || 0;
    caseRows.set(name, current);
  }
  const bars = Array.from(caseRows.values());

  if (!roundRows.length && !bars.length && !view.final) {
    return <p className="muted">No metrics were recorded for this run.</p>;
  }

  return (
    <div className="charts">
      {roundRows.length > 0 && (
        <figure>
          <figcaption>Speedup by round (95% CI)</figcaption>
          <div className="chart-wrap">
            <ResponsiveContainer width="100%" height={200}>
              <ComposedChart data={roundRows} margin={{ top: 10, right: 20, bottom: 0, left: 0 }}>
                <CartesianGrid strokeDasharray="3 3" stroke="#262a33" />
                <XAxis dataKey="name" stroke="#7b8291" />
                <YAxis stroke="#7b8291" domain={[0.8, "auto"]} />
                <Tooltip contentStyle={{ background: "#0d0f13", border: "1px solid #292d37" }} />
                <Line type="monotone" dataKey="speedup" stroke="#ff6fb5" strokeWidth={2}>
                  <ErrorBar dataKey="ci" width={6} strokeWidth={2} stroke="#ffc52f" />
                </Line>
                <Line type="monotone" dataKey="target" stroke="#7b8291" strokeDasharray="4 4" dot={false} />
              </ComposedChart>
            </ResponsiveContainer>
          </div>
        </figure>
      )}
      {bars.length > 0 && (
        <figure>
          <figcaption>Baseline vs final median time (ns)</figcaption>
          <div className="chart-wrap">
            <ResponsiveContainer width="100%" height={200}>
              <BarChart data={bars} margin={{ top: 10, right: 20, bottom: 0, left: 0 }}>
                <CartesianGrid strokeDasharray="3 3" stroke="#262a33" />
                <XAxis dataKey="name" stroke="#7b8291" />
                <YAxis stroke="#7b8291" />
                <Tooltip contentStyle={{ background: "#0d0f13", border: "1px solid #292d37" }} />
                <Legend />
                <Bar dataKey="baseline" fill="#5c6473" name="baseline" />
                <Bar dataKey="final" fill="#ff6fb5" name="final" />
              </BarChart>
            </ResponsiveContainer>
          </div>
        </figure>
      )}
    </div>
  );
}
