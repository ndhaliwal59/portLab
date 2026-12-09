import type { PlaybackEvent } from "../playback/gaps";
import { checkNames, testSummary, words } from "../playback/story";
import type { CheckCounts, RunView } from "../types";

export function ReplayEvidence({ events, terminal, view, finished, openEvidence }: {
  events: PlaybackEvent[];
  terminal?: PlaybackEvent;
  view: RunView;
  finished: boolean;
  openEvidence: (tab: "Files" | "Benchmark") => void;
}) {
  const paths = new Set<string>();
  let acceptedPaths: string[] | undefined;
  const results = new Map<string, CheckCounts & { seconds?: number }>();
  for (const event of events) {
    for (const path of event.evidence?.paths ?? []) paths.add(path);
    for (const { path } of event.files ?? []) if (typeof path === "string") paths.add(path);
    if (event.kind === "project_result" && (event.evidence?.state ?? event.label.replace(/^result /, "")) === "accepted") {
      acceptedPaths = event.evidence?.paths;
    }
    if (event.kind === "verification_result" || event.kind === "check_result") {
      const match = /^verify (.+) (pass|fail)$/.exec(event.label);
      if (match) results.set(match[1], event.evidence?.check_counts ?? { passed: match[2] === "pass" });
    }
    const checks = event.evidence?.checks;
    for (const check of checks ?? []) {
      results.set(check.name, { ...check, seconds: check.duration_seconds });
    }
  }

  if (finished) {
    for (const file of view.files) paths.add(file.path);
    for (const check of view.verification) {
      if (check.command && check.passed != null && (terminal == null || check.at_ms == null || check.at_ms <= terminal.at_ms)) {
        results.set(check.command, { ...check, passed: check.passed, seconds: check.duration_seconds ?? undefined });
      }
    }
  }
  const files = acceptedPaths ?? [...paths];
  const fileCount = files.length || (finished ? view.run.files_changed : 0);
  const passed = [...results.values()].filter((check) => check.passed).length;
  const checkExample = [...results].find(([, check]) => !check.passed) ??
    [...results].find(([name]) => name === "mapped_tests") ?? results.entries().next().value;
  if (!fileCount && !checkExample) return null;
  return (
    <section className="replay-evidence" aria-label="Run evidence">
      <h2>Run evidence</h2>
      {Boolean(fileCount) && <div className="stream-evidence tone-violet">
        <button onClick={() => openEvidence("Files")} disabled={!files.length}>
          {fileCount} {fileCount === 1 ? "file" : "files"} {acceptedPaths?.length ? "accepted" : files.length ? "recorded" : "reported"}
        </button>
        {files.length > 0 && <ul>
          {files.slice(0, 3).map((path) => <li key={path} title={path}>{path.replace(/^candidate\//, "")}</li>)}
        </ul>}
      </div>}
      {checkExample && <div className={`stream-evidence tone-${passed === results.size ? "green" : "red"}`}>
        {finished ? <button onClick={() => openEvidence("Benchmark")}>{passed}/{results.size} checks passed</button>
          : <strong>{passed}/{results.size} checks passed</strong>}
        <span title={checkExample[1].seconds == null ? undefined : `${checkExample[1].seconds.toFixed(2)}s`}>
          {testSummary(checkExample[1]) ?? `${checkNames[checkExample[0]] ?? words(checkExample[0])} ${checkExample[1].passed ? "✓" : "×"}`}
        </span>
      </div>}
    </section>
  );
}
