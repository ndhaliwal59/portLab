import { useEffect, useMemo, useState } from "react";
import { getLogs, type LogRow } from "../api";
import { formatNs } from "../playback/result";
import { groupHeading, groupLog, routeLabel, type BenchmarkLogResult } from "./runLogGroups";

const PAGE_SIZE = 50;

function BenchmarkLogDetails({ result }: { result: BenchmarkLogResult }) {
  return (
    <div className="log-benchmark">
      <strong>{result.id}</strong>
      <dl>
        <div><dt>Median per invocation</dt><dd>{formatNs(result.medianNs ?? null)}</dd></div>
        <div><dt>Timing samples</dt><dd>{result.samples.toLocaleString()}</dd></div>
        {result.timedCalls !== undefined && <div><dt>Timed invocations</dt><dd>{result.timedCalls.toLocaleString()}</dd></div>}
        {result.batchSize !== undefined && <div><dt>Invocations per batch</dt><dd>{result.batchSize.toLocaleString()}</dd></div>}
        {result.targetMet !== undefined && <div><dt>Batch timing target</dt><dd>{result.targetMet ? "Met" : "Missed"}</dd></div>}
        {result.peakRss !== undefined && <div><dt>Peak resident memory</dt><dd>{(result.peakRss / 1024 ** 2).toFixed(1)} MiB</dd></div>}
        {result.outcome && <div><dt>Observed outcome</dt><dd>{result.outcome}</dd></div>}
        {result.route && <div><dt>Observed dispatch</dt><dd>{routeLabel(result.route)}</dd></div>}
        {result.observed !== undefined && result.expected !== undefined && (
          <div><dt>Native call accounting</dt><dd>{result.observed.toLocaleString()} observed / {result.expected.toLocaleString()} expected</dd></div>
        )}
      </dl>
      {result.symbols.length > 0 && <p>Observed native symbols <code>{result.symbols.join(", ")}</code></p>}
    </div>
  );
}

export function RunLogs({ jobId, initialKind = "activity" }: { jobId: string; initialKind?: string }) {
  const [logs, setLogs] = useState<LogRow[]>();
  const [error, setError] = useState("");
  const [kind, setKind] = useState(initialKind);
  const [filter, setFilter] = useState("all");
  const [query, setQuery] = useState("");
  const [raw, setRaw] = useState(false);
  const [limit, setLimit] = useState(PAGE_SIZE);

  useEffect(() => {
    let active = true;
    getLogs(jobId)
      .then(({ logs: rows }) => { if (active) setLogs(rows); })
      .catch((reason) => { if (active) setError(String(reason)); });
    return () => { active = false; };
  }, [jobId]);

  const log = logs?.find((row) => row.kind === kind);
  const groups = useMemo(() => log ? groupLog(log.body) : [], [log]);
  const search = query.trim().toLowerCase();
  const includesSearch = (value: string) => value.toLowerCase().includes(search);
  const matches = groups.filter((group) => {
    const category = group.benchmarks.length ? "benchmark" : group.kind;
    if (filter !== "all" && filter !== category) return false;
    return !search || includesSearch(group.heading) || includesSearch(groupHeading(group)) ||
      includesSearch(group.variant ?? "") || group.lines.some(includesSearch) ||
      group.benchmarks.some((result) => includesSearch(routeLabel(result.route) ?? ""));
  });

  return (
    <section aria-label="Run logs">
      <div className="evidence-controls log-controls">
        <label>Source <select value={kind} onChange={(event) => { setKind(event.target.value); setLimit(PAGE_SIZE); }}>
          <option value="activity">Activity log</option><option value="vm_feed">VM feed</option>
        </select></label>
        {!raw && <>
          <label>Show <select value={filter} onChange={(event) => { setFilter(event.target.value); setLimit(PAGE_SIZE); }}>
            <option value="all">All output</option>
            <option value="benchmark">Benchmark results</option>
            <option value="event">Timestamped events</option>
            <option value="command">Other commands</option>
          </select></label>
          <label>Search <input type="search" value={query} onChange={(event) => { setQuery(event.target.value); setLimit(PAGE_SIZE); }} /></label>
        </>}
        <label><input type="checkbox" checked={raw} onChange={(event) => setRaw(event.target.checked)} /> Raw text</label>
      </div>
      {error && <p role="alert">{error}</p>}
      {!logs && !error && <p>Loading logs…</p>}
      {logs && !log && <p>No log was recorded for this source.</p>}
      {log?.truncated && <p className="muted">
        {log.clip_mode === "tail" ? "Showing the archived tail." : "The archive contains a clipped excerpt."}
        {" "}{log.stored_bytes?.toLocaleString()} of {log.original_bytes?.toLocaleString()} bytes available.
      </p>}
      {log && (raw ? <pre className="log-body">{log.body}</pre> : (
        <>
          <p className="muted" role="status">{matches.length === 0 ? "No matching log groups." :
            `${matches.length.toLocaleString()} ${matches.length === 1 ? "group" : "groups"}${matches.length > limit ? ` · showing the latest ${limit}` : ""}`}</p>
          {matches.slice(-limit).reverse().map((group) => {
            const result = group.benchmarks.length === 1 ? group.benchmarks[0] : undefined;
            return (
              <details className="log-group" key={`${kind}-${group.start}`}>
                <summary>
                  {groupHeading(group)}
                  {group.benchmarks.length > 0 ? <span className="log-summary-meta">
                    {[group.variant, result?.mode, result?.medianNs !== undefined ? `${formatNs(result.medianNs)} median` : undefined,
                      routeLabel(result?.route)].filter(Boolean).join(" · ") || "Benchmark output"}
                  </span> : <span className="muted"> ({group.lines.filter((line) => line.trim()).length} lines)</span>}
                </summary>
                {group.benchmarks.map((entry, index) => <BenchmarkLogDetails key={index} result={entry} />)}
                {group.benchmarks.length > 0
                  ? <details className="log-original"><summary>Original log output</summary><pre className="log-body">{group.lines.join("\n")}</pre></details>
                  : <pre className="log-body">{group.lines.join("\n")}</pre>}
              </details>
            );
          })}
          {matches.length > limit && <button onClick={() => setLimit(limit + PAGE_SIZE)}>Show earlier groups</button>}
        </>
      ))}
    </section>
  );
}
