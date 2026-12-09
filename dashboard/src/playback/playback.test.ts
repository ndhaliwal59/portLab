import { describe, expect, it } from "vitest";
import { compressTimeline, visibleEvents } from "./gaps";
import { deriveState } from "./derive";
import { compressHighlights, HIGHLIGHT_RESULT_AT_MS } from "./highlights";
import { finalComparison, formatNs, formatSpeedup } from "./result";
import { storyBeat, terminalEvent } from "./story";
import { advanceClock } from "./usePlayback";
import type { RunView, TimelineEvent } from "../types";

function event(seq: number, offset_ms: number, kind: string, extra: Partial<TimelineEvent> = {}): TimelineEvent {
  return {
    seq,
    at_ms: 1_000_000 + offset_ms,
    offset_ms,
    kind,
    label: `${kind} ${seq}`,
    severity: "info",
    ...extra,
  };
}

describe("gap compression", () => {
  it("collapses gaps over 20 seconds to 500 ms while keeping order", () => {
    const timeline = [event(1, 0, "phase"), event(2, 5_000, "usage"), event(3, 400_000, "run_finished")];
    const compressed = compressTimeline(timeline);
    expect(compressed.events.map((row) => row.display_ms)).toEqual([0, 5_000, 5_500]);
    expect(compressed.real_duration_ms).toBe(400_000);
    expect(compressed.duration_ms).toBe(5_500);
    expect(compressed.gaps).toEqual([{ after_seq: 2, gap_ms: 395_000, at_display_ms: 5_500 }]);
  });

  it("keeps real time when requested", () => {
    const timeline = [event(1, 0, "phase"), event(2, 400_000, "run_finished")];
    const compressed = compressTimeline(timeline, { realTime: true });
    expect(compressed.duration_ms).toBe(400_000);
    expect(compressed.gaps).toEqual([]);
  });

  it("only exposes events up to the clock", () => {
    const compressed = compressTimeline([event(1, 0, "phase"), event(2, 100_000, "run_finished")]);
    expect(visibleEvents(compressed.events, 100).map((row) => row.seq)).toEqual([1]);
  });
});

describe("derive state", () => {
  it("reduces visible events to phases, sessions, rounds, files and totals", () => {
    const visible = [
      event(1, 0, "phase", { phase: "research", label: "research start" }),
      event(2, 10, "agent_session", { session: "writer-1", label: "writer start" }),
      event(3, 20, "hotspot_inventory", {
        hotspots: [{ id: "region-1", rank: 1, file: "a.py", share: 0.8, selected: true }],
      }),
      event(4, 30, "checkpoint", {
        round: 1,
        files: [{ path: "a.py", status: "M", additions: 4, deletions: 1 }],
      }),
      event(5, 40, "metrics_snapshot", { round: 1, tokens: 1200, cost_usd: 0.12 }),
      event(6, 50, "agent_session", { session: "writer-1", label: "writer end" }),
      event(7, 60, "region_outcome", { region_id: "region-1", outcome: "candidate_accepted" }),
    ];
    const state = deriveState(visible);
    expect(state.activePhase).toBe("research");
    expect(state.runningSessions).toEqual([]);
    expect(state.completedRounds).toEqual([1]);
    expect(state.hotspots[0].status).toBe("candidate_accepted");
    expect(state.files).toEqual([
      { path: "a.py", status: "M", additions: 4, deletions: 1, binary: false, commit: null, round: 1, at_ms: 1_000_030 },
    ]);
    expect(state.tokens).toBe(1200);
    expect(state.cost_usd).toBe(0.12);
  });
});

describe("highlight compression", () => {
  const timeline = [
    event(1, 0, "run_environment", { label: "run environment" }),
    event(2, 10_000, "phase", { phase: "baseline", label: "baseline start" }),
    event(3, 50_000, "baseline_metrics", { label: "baseline measured" }),
    event(4, 80_000, "checkpoint", {
      label: "checkpoint speed up hot loop",
      files: [{ path: "a.py", status: "M", additions: 4, deletions: 1 }],
    }),
    event(5, 100_000, "verification_result", { label: "verify mapped_tests pass" }),
    event(6, 230_000, "review_result", { label: "review approve" }),
    event(7, 390_000, "metrics_snapshot", { label: "final round 1", round: 1 }),
    event(8, 400_000, "run_finished", { label: "finished accepted" }),
  ];

  it("ends playback on the same frame that reveals the result", () => {
    const compressed = compressHighlights([...timeline, event(9, 401_000, "state")]);
    expect(compressed.duration_ms).toBe(compressed.result_at_ms);
    expect(compressed.events.at(-1)?.display_ms).toBe(compressed.duration_ms);
    expect(compressed.result_at_ms).toBe(HIGHLIGHT_RESULT_AT_MS);
    expect(compressed.events.find((row) => row.seq === 3)?.display_ms).toBe(1_900);
    expect(compressed.events.find((row) => row.seq === 4)?.display_ms).toBeGreaterThan(1_900);
    expect(compressed.events.find((row) => row.seq === 8)?.display_ms).toBe(13_000);
    expect(compressed.events.every((row) => row.display_ms <= 15_000)).toBe(true);
    expect(compressed.events.every((row, index, rows) => index === 0 || row.display_ms >= rows[index - 1].display_ms)).toBe(true);
  });

  it("spreads partial runs without inventing milestones", () => {
    const compressed = compressHighlights([
      event(1, 0, "run_environment"),
      event(2, 40_000, "checkpoint", { label: "checkpoint", files: [{ path: "a.py" }] }),
    ]);
    expect(compressed.duration_ms).toBe(2_900);
    expect(compressed.events.map((row) => row.seq)).toEqual([1, 2]);
    expect(compressed.events[1].display_ms).toBe(1_900);
    expect(compressed.events.every((row) => row.display_ms <= 15_000)).toBe(true);
  });

  it("returns an empty replay when there is no timeline", () => {
    const compressed = compressHighlights([]);
    expect(compressed.events).toEqual([]);
    expect(compressed.duration_ms).toBe(0);
  });
});

describe("final comparison", () => {
  it("reads the recorded speedup and workload medians", () => {
    const view = {
      baseline: { results: [{ id: "hot", median_ns: 1_000_000 }] },
      final: {
        overall: 1.24,
        cases: [{ id: "hot", medians: { baseline: 1_000_000, candidate: 806_000 } }],
      },
    } as unknown as RunView;
    expect(finalComparison(view)).toMatchObject({
      speedup: 1_000_000 / 806_000,
      baselineNs: 1_000_000,
      candidateNs: 806_000,
      caseName: "hot",
    });
    expect(formatNs(1_000_000)).toBe("1.00 ms");
    expect(formatNs(806_000)).toBe("0.81 ms");
    expect(formatSpeedup(1.24)).toBe("1.24×");
  });
});

describe("playback clock", () => {
  it("advances by elapsed time and clamps to the run", () => {
    expect(advanceClock(0, 100, 2, 1000)).toBe(200);
    expect(advanceClock(950, 100, 2, 1000)).toBe(1000);
    expect(advanceClock(0, 100, 1, 1000)).toBe(100);
  });
});

it("holds acceptance until the terminal event after intermediate setbacks", () => {
  const timeline = [
    event(1, 0, "project_phase", { phase: "discovery" }),
    event(2, 15, "agent_end", { evidence: { paths: ["native/src/lib.rs"] } }),
    event(3, 20, "project_result", { evidence: { state: "paused" } }),
    event(4, 25, "machine_recovery"),
    event(5, 30, "project_phase", { phase: "final_confirmation" }),
    event(6, 40, "project_result", { evidence: { state: "accepted" } }),
  ];
  const { events } = compressHighlights(timeline);
  const terminal = terminalEvent(events);
  expect(terminal?.seq).toBe(6);
  expect(storyBeat(events[2], terminal)?.category).toBe("recovery");
  expect(storyBeat(events[4], terminal)?.category).toBe("measure");
  expect(visibleEvents(events, 12_999).some((row) => row === terminal)).toBe(false);
  expect(visibleEvents(events, 13_000).some((row) => row === terminal)).toBe(true);
});

it("keeps aggregate timings and case timings in their original scope", () => {
  const cases = [{ id: "one", reference_median_ns: 40, candidate_median_ns: 20, speedup: 2 }];
  const view: Pick<RunView, "final"> = { final: { overall: 4, cases, reference_total_ns: 800, candidate_total_ns: 200 } };
  expect(finalComparison(view)).toMatchObject({ caseName: null, baselineNs: 800, candidateNs: 200, speedup: 4 });
  view.final = { overall: 4, cases };
  expect(finalComparison(view)).toMatchObject({ caseName: "one", speedup: 2 });
  view.final = { overall: 4 };
  expect(finalComparison(view)).toMatchObject({ caseName: null, speedup: 4, baselineNs: null, candidateNs: null });
});
