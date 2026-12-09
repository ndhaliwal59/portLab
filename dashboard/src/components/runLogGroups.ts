type JsonObject = Record<string, unknown>;

function object(value: unknown): JsonObject | undefined {
  return value !== null && typeof value === "object" && !Array.isArray(value)
    ? value as JsonObject : undefined;
}

function number(value: unknown): number | undefined {
  return typeof value === "number" && Number.isFinite(value) && value >= 0 ? value : undefined;
}

export interface BenchmarkLogResult {
  id: string;
  mode?: string;
  medianNs?: number;
  samples: number;
  timedCalls?: number;
  batchSize?: number;
  targetMet?: boolean;
  route?: string;
  symbols: string[];
  observed?: number;
  expected?: number;
  peakRss?: number;
  outcome?: string;
}

function benchmarkResults(line: string): BenchmarkLogResult[] {
  if (!line.startsWith("{") || !line.includes('"results"')) return [];
  let payload: JsonObject | undefined;
  try {
    payload = object(JSON.parse(line));
  } catch {
    return [];
  }
  if (!Array.isArray(payload?.results)) return [];
  return payload.results.flatMap((entry: unknown) => {
    const row = object(entry);
    if (typeof row?.id !== "string" || !Array.isArray(row.samples_ns)) return [];
    const samples = row.samples_ns.map(number)
      .filter((sample): sample is number => sample !== undefined)
      .sort((a, b) => a - b);
    const middle = Math.floor(samples.length / 2);
    const medianNs = samples.length
      ? samples[middle] / 2 + samples[Math.floor((samples.length - 1) / 2)] / 2
      : undefined;
    const route = object(row.route_observation);
    const native = object(row.native_timed_calls);
    const outcome = object(row.result)?.status;
    return [{
      id: row.id,
      mode: typeof row.measurement_mode === "string" ? row.measurement_mode : undefined,
      medianNs,
      samples: samples.length,
      timedCalls: number(row.timing_api_invocations ?? object(row.api_invocation_counts)?.timed),
      batchSize: number(row.timing_batch_size),
      targetMet: typeof row.timing_target_met === "boolean" ? row.timing_target_met : undefined,
      route: typeof route?.result_selection === "string" ? route.result_selection : undefined,
      symbols: Object.keys(object(route?.candidate_extension_symbols) ?? object(native?.symbols) ?? {}),
      observed: number(native?.delta),
      expected: number(native?.expected),
      peakRss: number(row.peak_rss_bytes),
      outcome: typeof outcome === "string" ? outcome : undefined,
    }];
  });
}

export interface LogGroup {
  start: number;
  heading: string;
  kind: "event" | "command" | "output";
  variant?: string;
  lines: string[];
  benchmarks: BenchmarkLogResult[];
}

function commandHeading(line: string, executable: string): string {
  const name = executable.split("/").pop();
  if (name !== "bwrap") return `Command output · ${name}`;
  const target = / -- (\S+)(?:\s+(?:-I\s+)?(\S+))?/.exec(line);
  const program = target?.[1].split("/").pop();
  const script = target?.[2]?.endsWith(".py") ? target[2].split("/").pop() : undefined;
  if (script === "project_benchmark.py") return "Benchmark process";
  return program ? `Sandbox command · ${script ?? program}` : "Command output · bwrap";
}

export function groupLog(text: string): LogGroup[] {
  const groups: LogGroup[] = [];
  let group: LogGroup = { start: 0, heading: "Output", kind: "output", lines: [], benchmarks: [] };
  function finish() {
    if (group.lines.some((line) => line.trim())) groups.push(group);
  }
  for (const [index, line] of text.split("\n").entries()) {
    const marker = /^(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ) # (.+)$/.exec(line);
    const command = /^\$\s+(\S+)/.exec(line);
    if (marker || command) {
      finish();
      const heading = marker
        ? `${marker[1].slice(11, 19)} UTC · ${marker[2]}`
        : commandHeading(line, command?.[1] ?? "");
      const workload = command && / --workload-file (\S+)/.exec(line)?.[1].split("/").pop();
      const variant = command && / --reference-baseline(?:\s|$)/.test(line) ? "Reference"
        : workload && /^candidate-/.test(workload) ? "Candidate" : undefined;
      group = { start: index, heading, kind: marker ? "event" : "command", variant, lines: [], benchmarks: [] };
    }
    group.lines.push(line);
    group.benchmarks.push(...benchmarkResults(line.trimStart()));
  }
  finish();
  return groups;
}

export function routeLabel(route: string | undefined): string | undefined {
  if (route === "native_used") return "Native result used";
  if (route === "declined") return "Native route declined";
  if (route === "unknown-without-shim-marker") return "Route unconfirmed";
  return route;
}

export function groupHeading(group: LogGroup): string {
  if (!group.benchmarks.length) return group.heading;
  return group.benchmarks.length === 1 ? group.benchmarks[0].id : `${group.benchmarks.length} benchmark results`;
}
