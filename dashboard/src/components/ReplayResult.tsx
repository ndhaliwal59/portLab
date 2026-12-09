import type { RunView } from "../types";
import { finalComparison, formatNs, formatSpeedup } from "../playback/result";

export function ReplayResult({ view }: { view: RunView }) {
  const result = finalComparison(view);
  const speed = formatSpeedup(result.speedup);
  const { baselineNs, candidateNs } = result;
  const cases = (view.final?.cases ?? []).flatMap((row) => {
    const name = row.id ?? row.workload ?? row.name;
    const ratio = typeof row.speedup === "number" ? formatSpeedup(row.speedup) : null;
    return typeof name === "string" && ratio ? [{ name, ratio }] : [];
  });
  return (
    <>
      {speed ? <div className="replay-score" data-testid="final-speedup">{speed}</div>
        : <p className="replay-scope">No speedup was recorded.</p>}
      {speed && <p className="replay-scope">
        {result.caseName ? `Workload: ${result.caseName}` : result.workloads || baselineNs ? "Frozen primary workload mix" : "Recorded benchmark speedup"}
      </p>}
      {baselineNs && candidateNs && (
        <div className="replay-bars" aria-label="Measured runtimes">
          {([["Python baseline", baselineNs], ["Rust candidate", candidateNs]] as const).map(([name, ns]) => (
            <div key={name}>
              <span>{name}</span><strong>{formatNs(ns)}</strong>
              <div className="replay-bar-track"><i style={{ width: `${100 * ns / Math.max(baselineNs, candidateNs)}%` }} /></div>
            </div>
          ))}
        </div>
      )}
      {(result.ci || result.pairs) && <p className="replay-confidence">
        {result.ci && `95% CI ${result.ci.map((bound) => bound.toFixed(2)).join("–")}×`}
        {result.ci && result.pairs ? " · " : ""}
        {result.pairs && `${result.pairs.toLocaleString()} process pairs per case`}
      </p>}
      {cases.length > 1 && <dl className="case-speedups" aria-label="Speedup by workload" tabIndex={0}>
        {cases.map(({ name, ratio }, index) => <div key={index}><dt>{name}</dt><dd>{ratio}</dd></div>)}
      </dl>}
    </>
  );
}
