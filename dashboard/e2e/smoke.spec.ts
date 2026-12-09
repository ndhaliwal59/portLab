import { readFileSync } from "node:fs";
import { expect, test, type Page } from "@playwright/test";

const view = JSON.parse(readFileSync(new URL("../tests/fixtures/runview.json", import.meta.url), "utf8"));
const JOB = "e2e12345abc";

async function expectNoHorizontalOverflow(page: Page) {
  const widths = await page.evaluate(() => ({
    scrollWidth: document.documentElement.scrollWidth,
    clientWidth: document.documentElement.clientWidth,
  }));
  expect(widths.scrollWidth).toBeLessThanOrEqual(widths.clientWidth + 1);
}

async function seekTo(page: Page, edge: "start" | "end") {
  const slider = page.getByRole("slider", { name: "Replay time" });
  await slider.focus();
  await page.keyboard.press(edge === "end" ? "End" : "Home");
}

async function expectSceneOnScreen(page: Page) {
  const fit = await page.evaluate(() => {
    window.scrollTo(0, 0);
    const scene = document.querySelector(".replay-page") as HTMLElement | null;
    const rect = scene?.getBoundingClientRect();
    return {
      top: rect?.top ?? 0,
      bottom: rect?.bottom ?? 0,
      viewportHeight: window.innerHeight,
    };
  });
  expect(fit.top).toBeGreaterThanOrEqual(0);
  expect(fit.bottom).toBeLessThanOrEqual(fit.viewportHeight + 1);
}

test.beforeEach(async ({ page }) => {
  await page.route(/\/api\/runs(?:\?.*)?$/, async (route) => {
    await route.fulfill({
      json: {
        runs: [
          {
            job_id: JOB,
            project_name: "sqlparse",
            version: "0.5.0",
            target: "sqlparse",
            state: "accepted",
            duration_seconds: 400,
            cost_usd: 0.42,
            rounds: 1,
            files_changed: 2,
          },
        ],
        next_cursor: null,
      },
    });
  });
  await page.route(new RegExp(`/api/runs/${JOB}/logs(?:\\?.*)?$`), async (route) => {
    await route.fulfill({
      json: {
        logs: [
          {
            kind: "activity",
            body: "worker started\ncontroller finished state=accepted\n",
            truncated: false,
            clip_mode: "none",
          },
        ],
      },
    });
  });
  await page.route(`**/api/runs/${JOB}/artifacts/**`, async (route) => {
    await route.fulfill({
      contentType: "text/plain",
      body: [
        "diff --git a/src/core.py b/src/core.py",
        "--- a/src/core.py",
        "+++ b/src/core.py",
        "@@ -10,7 +10,7 @@",
        " def hot_path(values):",
        "-    return [value * 2 for value in values]",
        "+    return [value << 1 for value in values]",
        "",
      ].join("\n"),
    });
  });
  await page.route(`**/api/runs/${JOB}`, async (route) => {
    await route.fulfill({ json: { ...view, demo: true } });
  });
});

test("leads the archive with a prominent open replay action", async ({ page }) => {
  await page.setViewportSize({ width: 1280, height: 720 });
  await page.goto("/#/");
  await expect(page.getByRole("heading", { name: "Run archive" })).toBeVisible();
  const open = page.getByRole("link", { name: /Open replay/ }).first();
  await expect(open).toBeVisible();
  await expect(open).toHaveAttribute("href", `#/run/${JOB}`);
  await expectNoHorizontalOverflow(page);
  await page.screenshot({ path: "test-results/archive-1280.png" });

  await page.setViewportSize({ width: 375, height: 812 });
  await page.reload();
  await expect(page.getByRole("heading", { name: "Run archive" })).toBeVisible();
  await expect(page.getByRole("link", { name: /Open replay/ }).first()).toBeVisible();
  await expectNoHorizontalOverflow(page);
  await page.screenshot({ path: "test-results/archive-375.png" });
});

test("replays, rewinds, and opens evidence by keyboard", async ({ page }) => {
  await page.goto("/#/run/" + JOB);
  await expect(page.getByTestId("final-speedup")).toHaveText("1.24×");
  await expectSceneOnScreen(page);
  await page.getByRole("button", { name: "Replay run" }).click();
  await expect(page.getByTestId("final-speedup")).toHaveCount(0);
  await expectSceneOnScreen(page);
  await page.getByRole("button", { name: "Pause" }).click();
  await seekTo(page, "end");
  const evidence = page.getByRole("button", { name: "Evidence", exact: true });
  await evidence.focus();
  await page.keyboard.press("Enter");
  await expect(page.getByRole("dialog")).toBeVisible();
  await page.getByRole("button", { name: "Files", exact: true }).click();
  await page.getByRole("button", { name: "Open patch for src/core.py" }).click();
  await expect(page.locator(".patch")).toContainText("+++ b/src/core.py");
  await page.getByRole("button", { name: "Logs", exact: true }).click();
  await page.getByRole("searchbox").fill("worker started");
  await expect(page.getByText("1 group", { exact: true })).toBeVisible();
  await page.getByLabel("Raw text").check();
  await expect(page.locator(".log-body")).toContainText("worker started");
  await page.keyboard.press("Escape");
  await expect(page.getByRole("dialog")).toHaveCount(0);
  await seekTo(page, "start");
  await expect(page.getByTestId("final-speedup")).toHaveCount(0);
  await seekTo(page, "end");
  await expect(page.getByTestId("final-speedup")).toHaveText("1.24×");
});

test("fits the replay and supports reduced motion and narrow viewports", async ({ page }) => {
  await page.route(`**/api/runs/${JOB}`, (route) => route.fulfill({
    json: { ...view, final: { ...view.final, cases: Array.from({ length: 12 }, (_, index) => ({
      ...view.final.cases[0], id: `workload-${index + 1}`,
    })) } },
  }));
  await page.route(`**/api/runs/${JOB}/logs?kind=vm_feed`, (route) => route.fulfill({
    json: { logs: [{
      kind: "vm_feed",
      body: Array.from({ length: 10 }, (_, index) => `1970-01-01T00:00:0${index}Z VM entry ${index}`).join("\n"),
    }] },
  }));
  await page.emulateMedia({ reducedMotion: "reduce" });
  await page.setViewportSize({ width: 1280, height: 720 });
  await page.goto("/#/run/" + JOB);
  await expect(page.getByRole("heading", { name: /sqlparse/ })).toBeVisible();
  await expectSceneOnScreen(page);
  const frame = page.getByRole("region", { name: "Run replay", exact: true });
  await expect(frame.getByRole("link", { name: "PortLab" })).toBeVisible();
  await expect(frame.getByRole("heading", { name: /sqlparse/ })).toBeVisible();
  const finalFrame = (await frame.boundingBox())!;
  const replay = (await page.getByRole("button", { name: "Replay run" }).boundingBox())!;
  const scrubber = (await page.getByRole("slider", { name: "Replay time" }).boundingBox())!;
  expect(replay.y + replay.height).toBeLessThanOrEqual(finalFrame.y);
  expect(scrubber.y).toBeGreaterThanOrEqual(finalFrame.y + finalFrame.height);
  await expect(frame.locator(".replay-track")).toBeVisible();
  expect(finalFrame.width).toBeLessThan(1100);
  expect(finalFrame.width / finalFrame.height).toBeCloseTo(16 / 9, 3);
  expect(finalFrame.x + finalFrame.width / 2).toBeCloseTo(640, 1);
  const vmOutput = frame.getByRole("region", { name: "Recorded activity" }).getByRole("region", { name: "VM log excerpt" });
  await expect(vmOutput.getByText("VM entry", { exact: false })).toHaveCount(8);
  await expect(vmOutput.getByText("VM entry 9")).toBeInViewport({ ratio: 1 });
  await expect(frame.locator(".transcript-rows li").nth(5)).toBeInViewport({ ratio: 1 });
  await seekTo(page, "start");
  expect(await frame.boundingBox()).toEqual(finalFrame);
  await expectSceneOnScreen(page);
  await expect(page.getByTestId("final-speedup")).toHaveCount(0);
  await seekTo(page, "end");
  await page.setViewportSize({ width: 1920, height: 1080 });
  await expect.poll(() => frame.boundingBox()).toMatchObject({ width: 1200, height: 675 });
  await expect(frame.locator(".transcript-rows li").nth(7)).toBeInViewport({ ratio: 1 });
  await expectSceneOnScreen(page);
  const workloads = page.locator(".case-speedups");
  await expect(workloads.locator("dt")).toHaveCount(12);
  const laterWorkload = workloads.getByText("workload-5", { exact: true });
  await laterWorkload.scrollIntoViewIfNeeded();
  await expect(laterWorkload).toBeInViewport({ ratio: 0.95 });
  await expect(page.getByRole("heading", { name: "Worker telemetry" })).toBeInViewport({ ratio: 1 });
  await page.setViewportSize({ width: 1366, height: 690 });
  await expect.poll(() => frame.boundingBox()).toMatchObject({ width: 960, height: 540 });
  await expectSceneOnScreen(page);
  for (const width of [768, 375, 320]) {
    await page.setViewportSize({ width, height: 812 });
    await expectNoHorizontalOverflow(page);
  }
});

test("shows a partial failed run without inventing a result or patch", async ({ page }) => {
  await page.route(`**/api/runs/${JOB}`, async (route) => {
    await route.fulfill({ json: {
      ...view, run: { ...view.run, state: "blocked" }, artifacts: [], final: null,
      capabilities: { ...view.capabilities, timeline: "partial" },
      timeline: view.timeline.filter((event: { offset_ms: number }) => event.offset_ms <= 110_000),
    } });
  });
  await page.goto("/#/run/" + JOB);
  await expect(page.getByRole("slider", { name: "Replay time" })).toBeVisible();
  await expect(page.getByText("Phase markers are available. Some steps lack individual timestamps.")).toHaveCount(0);
  await expect(page.getByTestId("final-speedup")).toHaveCount(0);
  await page.getByRole("button", { name: "Evidence", exact: true }).click();
  await page.getByRole("button", { name: "Files", exact: true }).click();
  await expect(page.getByRole("button", { name: /Open patch/ })).toHaveCount(0);
});

test("automatically reveals the result and can replay it again", async ({ page }) => {
  await page.goto("/#/run/" + JOB);
  const replay = page.getByRole("button", { name: "Replay run" });
  await page.getByLabel("Speed").selectOption("8");
  await replay.click();
  await expect(page.getByTestId("final-speedup")).toHaveCount(0);
  await expect(page.getByTestId("final-speedup")).toHaveText("1.24×");
  await expect(replay).toBeVisible();
  await replay.click();
  await expect(page.getByTestId("final-speedup")).toHaveCount(0);
});

test("shows evidence in its stream and collapses inactive feeds on rewind", async ({ page }) => {
  await page.setViewportSize({ width: 1280, height: 720 });
  await page.goto("/#/run/" + JOB);
  const console = page.getByRole("region", { name: "Recorded activity" });
  const evidence = page.getByRole("region", { name: "Run evidence" });
  await expect(evidence).toContainText("src/core.py");
  await expect(evidence).toContainText("1/1 checks passed");
  await expect(page.getByRole("region", { name: "Worker telemetry" })).toContainText("Est. API cost");
  for (const tone of ["violet", "green", "amber"]) {
    const segment = console.locator(`.event-signal .played .tone-${tone}`).first();
    const count = console.locator(`.console-filters .tone-${tone} small`);
    await expect(segment).toHaveCSS("background-color", await count.evaluate(el => getComputedStyle(el).color));
  }
  await console.screenshot({ path: "test-results/transcript.png" });
  await console.getByRole("button", { name: /^Checks \d/ }).click();
  await expect(console).toContainText("Review approved");
  await console.getByRole("button", { name: /^Controller \d/ }).click();
  await expect(console).toContainText("Run accepted");
  await expectSceneOnScreen(page);
  await seekTo(page, "start");
  await expect(console.getByRole("button", { name: /^Worker \d/ })).toHaveCount(0);
  await expect(console.getByRole("button", { name: /^Checks \d/ })).toHaveCount(0);
  await expectSceneOnScreen(page);
});

test("attributes the estimate to model responses and excludes budget reservations", async ({ page }) => {
  await page.route(`**/api/runs/${JOB}`, async (route) => {
    const extra = [
      { seq: 501, at_ms: 1001, offset_ms: 1000, kind: "reservation", label: "reservation", cost_usd: 90, tokens: 1000 },
      { seq: 502, at_ms: 2001, offset_ms: 2000, kind: "usage", label: "usage", cost_usd: 0.25, tokens: 100,
        evidence: { model: "deepseek-flash", usage: { input_tokens: 50, cache_read_input_tokens: 40, output_tokens: 10 } } },
    ];
    await route.fulfill({ json: { ...view, run: { ...view.run, cost_usd: 99 }, timeline: [...view.timeline, ...extra] } });
  });
  await page.goto("/#/run/" + JOB);
  const meter = page.getByRole("region", { name: "Worker telemetry" });
  await expect(meter).toContainText("DeepSeek Flash · 1 response · 44% cached input");
  await expect(meter).toContainText("$0.25");
  await expect(meter).not.toContainText("$99");
  await seekTo(page, "start");
  await expect(meter).not.toContainText("DeepSeek Flash");
  await expect(meter).not.toContainText("$0.25");
});

test("replays archived result receipts and the worker activity stream", async ({ page }) => {
  await page.route(`**/api/runs/${JOB}`, async (route) => {
    await route.fulfill({ json: {
      ...view, files: [], verification: [], reviews: [],
      timeline: [
        { seq: 1, at_ms: 1000, offset_ms: 0, kind: "created", label: "created" },
        { seq: 2, at_ms: 2000, offset_ms: 1000, kind: "tool_result", label: "tool result patch_file" },
        { seq: 3, at_ms: 3000, offset_ms: 2000, kind: "agent_end", label: "agent end",
          evidence: { paths: ["candidate/png.py"] } },
        { seq: 4, at_ms: 4000, offset_ms: 3000, kind: "project_result", label: "result accepted",
          evidence: { state: "accepted", paths: ["candidate/png.py", "candidate/native/src/lib.rs"],
            checks: [{ name: "mapped_tests", passed: true, duration_seconds: 5 }] } },
        { seq: 5, at_ms: 5000, offset_ms: 4000, kind: "run_finished", label: "finished accepted" },
      ],
    } });
  });
  await page.goto("/#/run/" + JOB);
  const console = page.getByRole("region", { name: "Recorded activity" });
  await console.getByRole("button", { name: "Worker 2" }).click();
  await expect(console.getByRole("listitem")).toHaveCount(2);
  await expect(console).toContainText("patch file");
  const evidence = page.getByRole("region", { name: "Run evidence" });
  await expect(evidence).toContainText("native/src/lib.rs");
  await evidence.getByRole("button", { name: "2 files accepted" }).click();
  await expect(page.getByRole("dialog")).toContainText("candidate/native/src/lib.rs");
  await page.keyboard.press("Escape");
  await expect(evidence).toContainText("1/1 checks passed");
  await expect(evidence.getByText("Upstream tests ✓")).toHaveAttribute("title", "5.00s");
  await seekTo(page, "start");
  await expect(evidence.getByText("checks passed")).toHaveCount(0);
  await expect(console.getByRole("button", { name: "Worker 2" })).toHaveCount(0);
});

test("shows ordered file edits and tests and browses every event from the same replay", async ({ page }) => {
  await page.route(`**/api/runs/${JOB}`, async (route) => {
    await route.fulfill({ json: {
      ...view,
      timeline: [
        { seq: 1, at_ms: 1000, offset_ms: 0, kind: "created", label: "created" },
        { seq: 2, at_ms: 2000, offset_ms: 1000, kind: "tool_result", label: "tool result patch_file",
          evidence: { edit_path: "candidate/src/core.py", replacements: 2 } },
        { seq: 3, at_ms: 3000, offset_ms: 2000, kind: "tool_result", label: "tool result write_file",
          evidence: { edit_path: "candidate/native/src/lib.rs" } },
        { seq: 4, at_ms: 4000, offset_ms: 3000, kind: "tool_result", label: "tool result run_cmd",
          evidence: { worker_test: { passed: true, executed: 175, count: 186 } } },
        { seq: 5, at_ms: 5000, offset_ms: 4000, kind: "context_checkpoint", label: "context checkpoint" },
        { seq: 6, at_ms: 6000, offset_ms: 5000, kind: "run_finished", label: "finished accepted" },
      ],
    } });
  });
  await page.goto("/#/run/" + JOB);
  const worker = page.getByRole("region", { name: "Recorded activity" });
  await expect(worker.getByRole("listitem")).toHaveCount(6);
  await expect(worker).toContainText("context checkpoint");
  await worker.getByRole("button", { name: "Worker 2" }).click();
  await expect(worker.locator("li").nth(0)).toContainText("native/src/lib.rs");
  await expect(worker.locator("li").nth(1)).toContainText("src/core.py · 2 replacements");
  await worker.getByRole("button", { name: "Checks 1" }).click();
  await expect(worker).toContainText("175/175 executed without failure");
  await expect(page.getByRole("button", { name: /Browse all events/ })).toContainText("6 / 6");
  await seekTo(page, "start");
  await page.getByRole("button", { name: "Browse all events" }).click();
  const dialog = page.getByRole("dialog");
  await expect(dialog.getByText("context checkpoint")).toBeVisible();
  await dialog.getByRole("button", { name: "Jump to 0:01 event 2" }).click();
  await expect(page.getByTestId("now-state")).toHaveText("Edited file");
  await expect(page.getByRole("region", { name: "Current action" })).toContainText("src/core.py");
});


test("advances verification progress across an archived interval with no check events", async ({ page }) => {
  await page.setViewportSize({ width: 1280, height: 720 });
  await page.clock.install();
  await page.route(`**/api/runs/${JOB}/logs?kind=vm_feed`, (route) => route.fulfill({
    json: { logs: [{ kind: "vm_feed", body: [
      "1970-01-01T00:00:03Z build running",
      "1970-01-01T00:01:32Z review started",
      "1970-01-01T00:01:33Z review finished",
      "1970-01-01T00:01:34Z confirmation running",
      "1970-01-01T00:01:35Z package ready",
      "1970-01-01T00:01:35Z state accepted",
    ].join("\n") }] },
  }));
  await page.route(`**/api/runs/${JOB}`, async (route) => {
    await route.fulfill({ json: {
      ...view, files: [], verification: [], reviews: [],
      timeline: [
        { seq: 1, at_ms: 1000, offset_ms: 0, kind: "created", label: "created" },
        { seq: 2, at_ms: 2000, offset_ms: 1000, kind: "project_phase", label: "phase verification", phase: "verification" },
        { seq: 3, at_ms: 92000, offset_ms: 91000, kind: "project_phase", label: "phase implementation_review", phase: "implementation_review" },
        { seq: 4, at_ms: 93000, offset_ms: 92000, kind: "project_phase", label: "phase final_confirmation", phase: "final_confirmation" },
        { seq: 5, at_ms: 94000, offset_ms: 93000, kind: "project_phase", label: "phase project_result", phase: "project_result" },
        { seq: 6, at_ms: 95000, offset_ms: 94000, kind: "run_finished", label: "finished accepted" },
      ],
    } });
  });
  await page.goto("/#/run/" + JOB);
  await page.getByRole("button", { name: "Evidence", exact: true }).click();
  await page.getByRole("button", { name: "Jump to 0:01 event 2" }).click();
  const progress = page.getByRole("progressbar", { name: "Verification phase replay progress" });
  await expect(page.getByTestId("now-state")).toHaveText("Verify the candidate wheel");
  await expect(progress).toHaveAttribute("value", "0");
  await page.getByRole("button", { name: "Resume" }).click();
  await page.clock.runFor(600);
  expect(Number(await progress.getAttribute("value"))).toBeGreaterThan(0);
  await expect(page.getByRole("region", { name: "Run evidence" }).getByText("checks passed")).toHaveCount(0);
  const vm = page.getByRole("region", { name: "VM log excerpt" });
  await expect(vm).toContainText("build running");
  await expect(vm).not.toContainText("review started");
  await page.getByRole("button", { name: "Next record" }).click();
  await expect(vm).toContainText("review started");
  await vm.getByRole("button", { name: "Full log" }).click();
  await expect(page.getByLabel("Source")).toHaveValue("vm_feed");
  await page.keyboard.press("Escape");
  await seekTo(page, "end");
  await expect(progress).toHaveCount(0);
  const vmLines = vm.locator(":scope > div");
  await expect(vmLines).toHaveCount(6);
  await expect(vmLines.first()).toContainText("build running");
  await expect(vmLines.last()).toContainText("state accepted");
  await expect(vmLines.first()).toBeInViewport({ ratio: 1 });
  await expect(vmLines.last()).toBeInViewport({ ratio: 1 });
});

test("keeps long timestamps and channel labels in separate aligned columns", async ({ page }) => {
  const timeline = [
    { seq: 1, at_ms: 0, offset_ms: 0, kind: "created", label: "created" },
    { seq: 2, at_ms: 40567000, offset_ms: 40567000, kind: "usage", label: "usage" },
    { seq: 3, at_ms: 40568000, offset_ms: 40568000, kind: "run_finished", label: "finished accepted" },
  ];
  await page.route(`**/api/runs/${JOB}`, route => route.fulfill({ json: { ...view, timeline } }));
  await page.goto("/#/run/" + JOB);
  const rows = page.locator(".transcript-rows button");
  await expect(rows.first().locator("time")).toHaveText("11:16:08");
  for (const width of [1440, 375]) {
    await page.setViewportSize({ width, height: 900 });
    const boxes = await rows.evaluateAll(buttons => buttons.map(button => {
      const [time, channel, entry] = Array.from(button.children);
      const textEnd = (element: Element) => {
        const range = document.createRange();
        range.selectNodeContents(element);
        return range.getBoundingClientRect().right;
      };
      return {
        timeEnd: textEnd(time), channelStart: channel.getBoundingClientRect().left,
        channelEnd: textEnd(channel), entryStart: entry.getBoundingClientRect().left,
      };
    }));
    for (const box of boxes) {
      expect(box.timeEnd).toBeLessThan(box.channelStart);
      expect(box.channelEnd).toBeLessThan(box.entryStart);
      expect(box.entryStart).toEqual(boxes[0].entryStart);
      expect(box.channelStart).toEqual(boxes[0].channelStart);
    }
  }
});

test("summarizes archived benchmarks and keeps the original output available", async ({ page }) => {
  await page.setViewportSize({ width: 375, height: 812 });
  await page.route(`**/api/runs/${JOB}/logs`, (route) => route.fulfill({ json: { logs: [{
    kind: "activity", truncated: true, clip_mode: "tail", original_bytes: 70062157, stored_bytes: 524288,
    body: [
      "$ /usr/bin/bwrap --clearenv -- /venv/bin/python -I /harness/project_benchmark.py --workload-file /tmp/candidate-EUI.json",
      JSON.stringify({ results: [{
        id: "discovery-EUI-56", samples_ns: [8000, 7000, 6000], measurement_mode: "final",
        timing_api_invocations: 18432, timing_target_met: true,
        route_observation: { result_selection: "native_used", candidate_extension_symbols: { "netaddr._portlab_native.eui_str": 1 } },
      }] }),
      ...Array.from({ length: 50 }, (_, index) => `2026-12-06T17:25:16Z # controller check ${index}`),
    ].join("\n"),
  }] } }));
  await page.goto("/#/run/" + JOB);
  await page.getByRole("button", { name: "Evidence", exact: true }).click();
  await page.getByRole("button", { name: "Logs", exact: true }).click();
  await expect(page.getByText(/Showing the archived tail/)).toBeVisible();
  await expect(page.getByText("discovery-EUI-56", { exact: true })).toHaveCount(0);
  await page.getByRole("button", { name: "Show earlier groups" }).click();
  const row = page.locator(".log-group").filter({ hasText: "discovery-EUI-56" });
  const summary = row.locator(":scope > summary");
  await expect(summary).toContainText("Candidate · final · 7.0 µs median · Native result used");

  await page.getByRole("combobox", { name: "Show", exact: true }).selectOption("benchmark");
  await page.getByRole("searchbox").fill("eui_str");
  await expect(page.getByRole("status").filter({ hasText: "1 group" })).toBeVisible();
  await summary.click();
  await expect(row.getByText("18,432")).toBeVisible();
  await expect(row.getByText("netaddr._portlab_native.eui_str", { exact: true })).toBeVisible();
  await expect(row.locator(".log-body")).toBeHidden();
  await row.getByText("Original log output").click();
  await expect(row.locator(".log-body")).toBeVisible();
  await expectNoHorizontalOverflow(page);
});
