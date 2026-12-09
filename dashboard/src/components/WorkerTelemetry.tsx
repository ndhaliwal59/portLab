import type { RunView, TimelineEvent } from "../types";

function runTime(ms: number | undefined) {
  if (ms == null) return "—";
  const seconds = Math.max(0, Math.floor(ms / 1000));
  if (seconds < 60) return `${seconds}s`;
  const minutes = Math.floor(seconds / 60);
  return minutes < 60 ? `${minutes}m ${seconds % 60}s` : `${Math.floor(minutes / 60)}h ${minutes % 60}m`;
}

export function WorkerTelemetry({ view, events, finished }: {
  view: RunView; events: TimelineEvent[]; finished: boolean;
}) {
  let modelSeconds: number | null = null;
  const models = new Set<string>();
  let toolCalls = 0;
  let responses = 0;
  let cachedInput = 0;
  let totalInput = 0;
  let tokens: number | null = null;
  let cost: number | null = null;

  for (const event of events) {
    if (event.kind === "api_timing" && event.evidence?.duration_seconds != null) {
      modelSeconds = (modelSeconds ?? 0) + event.evidence.duration_seconds;
    }
    if (event.kind === "tool_result") toolCalls += 1;
    if (event.kind === "usage") {
      responses += 1;
      if (event.evidence?.model) models.add(event.evidence.model);
      if (event.tokens != null) tokens = (tokens ?? 0) + event.tokens;
      if (event.cost_usd != null) cost = (cost ?? 0) + event.cost_usd;
      const usage = event.evidence?.usage;
      cachedInput += usage?.cache_read_input_tokens ?? 0;
      totalInput += (usage?.input_tokens ?? 0) + (usage?.cache_read_input_tokens ?? 0) +
        (usage?.cache_creation_input_tokens ?? 0);
    }
  }
  if (finished) {
    tokens ??= view.run.tokens ?? null;
    if (!responses) cost = view.run.cost_usd ?? null;
  }

  const latest = events[events.length - 1];
  const wallTime = finished && view.run.duration_seconds != null ? view.run.duration_seconds * 1000 : latest?.offset_ms;
  const hasTimeline = view.timeline.length > 0;
  const modelLabel = [...models].map((model) => model === "deepseek-flash" ? "DeepSeek Flash" : model).join(", ");

  return (
    <section className="worker-telemetry" aria-labelledby="overview-worker">
      <h2 id="overview-worker">Worker telemetry</h2>
      {(modelLabel || responses > 0) && <p className="overview-model" title={modelLabel}>
        {[modelLabel, responses ? `${responses.toLocaleString()} ${responses === 1 ? "response" : "responses"}` : "",
          totalInput ? `${Math.round(100 * cachedInput / totalInput)}% cached input` : "",
          modelSeconds == null ? "" : `${runTime(modelSeconds * 1000)} in model requests`].filter(Boolean).join(" · ")}
      </p>}
      <dl className="overview-metrics">
        <div><dt>Run time</dt><dd>{runTime(wallTime)}</dd></div>
        <div><dt>Tool calls</dt><dd>{hasTimeline ? toolCalls.toLocaleString() : "—"}</dd></div>
        <div><dt>Tokens</dt><dd>{tokens?.toLocaleString() ?? "—"}</dd></div>
        <div title={responses ? "USD estimate from recorded responses, excluding unsettled requests" : "Archived USD estimate"}>
          <dt>Est. API cost</dt><dd>{cost == null ? "—" : `$${cost.toFixed(2)}`}</dd>
        </div>
      </dl>
    </section>
  );
}
