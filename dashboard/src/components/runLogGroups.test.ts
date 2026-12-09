import { expect, it } from "vitest";
import { groupHeading, groupLog } from "./runLogGroups";

it("extracts benchmark results from archived command output without changing the samples or raw lines", () => {
  const command = "$ /usr/bin/bwrap --clearenv -- /venv/bin/python -I /harness/project_benchmark.py --workload-file /tmp/candidate-EUI.json";
  const output = JSON.stringify({ results: [{
    id: "discovery-EUI-56",
    samples_ns: [8000, 6000, 7000, 10000],
    measurement_mode: "final",
    timing_api_invocations: 18432,
    route_observation: {
      result_selection: "native_used",
      candidate_extension_symbols: { "netaddr._portlab_native.eui_str": 1 },
    },
    native_timed_calls: { delta: 4, expected: 4 },
  }] });
  const [benchmark, event] = groupLog([command, output, "2026-12-06T17:25:16Z # controller finished state=accepted"].join("\n"));
  expect(groupHeading(benchmark)).toBe("discovery-EUI-56");
  expect(benchmark.variant).toBe("Candidate");
  expect(benchmark.lines).toEqual([command, output]);
  expect(benchmark.benchmarks[0]).toMatchObject({
    medianNs: 7500, samples: 4, timedCalls: 18432, route: "native_used",
    symbols: ["netaddr._portlab_native.eui_str"], observed: 4, expected: 4,
  });
  expect(event.kind).toBe("event");
});

it("keeps clipped JSON and unrelated output readable and recognizes smoke observations without timings", () => {
  const [fragment, check, smoke] = groupLog([
    '"samples_ns":[123]}]}',
    "$ /usr/bin/bwrap --clearenv -- /venv/bin/python -m pytest",
    '{"results":[{"message":"test output"}]}',
    "$ python project_benchmark.py --reference-baseline",
    '{"results":[null,{"id":"smoke","samples_ns":[],"result":{"status":"exception"}}]}',
  ].join("\n"));
  expect(fragment.benchmarks).toEqual([]);
  expect(groupHeading(check)).toBe("Sandbox command · python");
  expect(check.benchmarks).toEqual([]);
  expect(smoke.variant).toBe("Reference");
  expect(smoke.benchmarks[0]).toMatchObject({ samples: 0, medianNs: undefined, outcome: "exception" });
});
