import { lazy, Suspense, useEffect, useMemo, useRef, useState } from "react";
import { getArtifact, getRun } from "../api";
import { deriveState } from "../playback/derive";
import { usePlayback, type Playback } from "../playback/usePlayback";
import type { PlaybackEvent } from "../playback/gaps";
import { HIGHLIGHT_GAP_THRESHOLD_MS } from "../playback/highlights";
import { verificationSpans } from "../playback/verification";
import { checkNames, resultState, storyBeat, testSummary, terminalEvent, words } from "../playback/story";
import type { FileRow, RunView, TimelineEvent } from "../types";
import { AgentGantt } from "../components/AgentGantt";
import { FileChangeTable } from "../components/FileChangeTable";
import { HotspotTable } from "../components/HotspotTable";
import { RoundCard } from "../components/RoundCard";
import { ReplayEvidence } from "../components/ReplayEvidence";
import { ReplayFeeds } from "../components/ReplayFeeds";
import { ReplayResult } from "../components/ReplayResult";
import { WorkerTelemetry } from "../components/WorkerTelemetry";
import { ReplayVmLog } from "../components/ReplayVmLog";
import { RunLogs } from "../components/RunLogs";

const MetricChart = lazy(() => import("../components/MetricChart").then((module) => ({ default: module.MetricChart })));

const empty: TimelineEvent[] = [];
const tabs = ["Activity", "Benchmark", "Files", "Logs"] as const;
type Tab = typeof tabs[number];

function elapsed(ms: number, decimal = false): string {
  const seconds = Math.max(0, Math.floor(ms / 1000));
  const minutes = Math.floor(seconds / 60);
  const suffix = `${String(seconds % 60).padStart(2, "0")}${decimal ? `.${Math.floor(ms / 100) % 10}` : ""}`;
  return minutes < 60 ? `${minutes}:${suffix}` : `${Math.floor(minutes / 60)}:${String(minutes % 60).padStart(2, "0")}:${suffix}`;
}

function eventDetail(event: TimelineEvent, storyDetail?: string) {
  const { evidence } = event;
  return [storyDetail,
    evidence?.duration_seconds == null ? undefined : `${evidence.duration_seconds.toFixed(2)}s`,
    event.kind === "usage" && event.tokens != null ? `${event.tokens.toLocaleString()} tokens` : undefined,
    event.session,
  ].filter(Boolean).join(" · ");
}

function note(view: RunView, panel: string) {
  if (view.capabilities[panel] === "unavailable") return "Not recorded in this run.";
  if (view.capabilities[panel] === "partial") return "Partial data: this run predates the richer event log.";
  return null;
}

export function RunPage({ jobId }: { jobId: string }) {
  const [view, setView] = useState<RunView>();
  const [error, setError] = useState("");
  useEffect(() => {
    let active = true;
    getRun(jobId).then((data) => { if (active) setView(data); })
      .catch((reason) => { if (active) setError(String(reason)); });
    return () => { active = false; };
  }, [jobId]);
  const playback = usePlayback(view?.timeline ?? empty);
  if (error) return <p className="error-text" role="alert">{error}</p>;
  if (!view) return <p className="muted">Loading run…</p>;
  return <RunScene jobId={jobId} view={view} playback={playback} />;
}

function RunScene({ jobId, view, playback }: { jobId: string; view: RunView; playback: Playback }) {
  const dialog = useRef<HTMLDialogElement>(null);
  const [evidenceTab, setEvidenceTab] = useState<Tab>();
  const [logSource, setLogSource] = useState("activity");
  const [activityFilter, setActivityFilter] = useState("highlights");
  const [selected, setSelected] = useState<PlaybackEvent>();
  const exactSelection = selected?.display_ms === playback.clockMs && !playback.playing &&
    playback.events.includes(selected) ? selected : undefined;
  const visibleEvents = exactSelection
    ? playback.visible.slice(0, playback.visible.indexOf(exactSelection) + 1) : playback.visible;
  const terminal = useMemo(() => terminalEvent(playback.events), [playback.events]);
  const cue = useMemo(() => playback.events.flatMap((event) => {
    const beat = storyBeat(event, terminal);
    return beat ? [{ event, ...beat }] : [];
  }), [playback.events, terminal]);
  const visible = exactSelection
    ? cue.filter(({ event }) => visibleEvents.includes(event))
    : cue.filter(({ event }) => event.display_ms <= playback.clockMs);
  const currentEvent = visibleEvents[visibleEvents.length - 1];
  const nextEvent = playback.events[visibleEvents.length];
  const intervalMs = currentEvent && nextEvent ? nextEvent.offset_ms - currentEvent.offset_ms : 0;
  const intervalFraction = currentEvent && nextEvent
    ? Math.min(1, Math.max(0, (playback.clockMs - currentEvent.display_ms) / Math.max(1, nextEvent.display_ms - currentEvent.display_ms)))
    : 0;
  const runClock = (currentEvent?.offset_ms ?? 0) + intervalMs * intervalFraction;
  const spans = useMemo(() => verificationSpans(playback.events, terminal), [playback.events, terminal]);
  const verification = spans.find(({ start, end }) =>
    start.display_ms <= playback.clockMs && playback.clockMs < end.display_ms);
  const verificationProgress = verification
    ? (playback.clockMs - verification.start.display_ms) / (verification.end.display_ms - verification.start.display_ms)
    : 0;
  const latest = exactSelection
    ? storyBeat(exactSelection, terminal) ?? { title: exactSelection.label, tone: "neutral", detail: eventDetail(exactSelection) }
    : visible[visible.length - 1];
  const target = visibleEvents.filter((event) => event.evidence?.target).slice(-1)[0]?.evidence?.target;
  const hasTimeline = playback.events.length > 0;
  const finished = terminal ? visibleEvents.includes(terminal) : !hasTimeline;
  const state = terminal ? resultState(terminal) : view.run.state;
  const accepted = state === "accepted" || state === "completed";
  const showResult = finished && Boolean(view.final) && (accepted || !state);
  const progress = playback.durationMs ? playback.clockMs / playback.durationMs : 0;
  const beforeEnd = playback.clockMs < playback.durationMs;
  const mainAction = playback.durationMs === 0 ? "Replay unavailable" : playback.playing ? "Pause"
    : beforeEnd && playback.clockMs > 0 ? "Resume" : "Replay run";

  function jump(time: number) {
    setSelected(undefined);
    playback.pause();
    playback.seek(time);
  }

  function selectEvent(event: PlaybackEvent) {
    jump(event.display_ms);
    setSelected(event);
  }

  function openEvidence(tab: Tab, filter = "highlights", source = "activity") {
    playback.pause();
    setActivityFilter(filter);
    setLogSource(source);
    setEvidenceTab(tab);
    dialog.current?.showModal();
  }

  return (
    <div className="replay-page">
      <header className="replay-header">
        <div className="replay-runline"><a href="#/">Runs</a><span> / </span>{view.demo ? "Sample run" : "Run replay"}</div>
        <div className="replay-actions">
          <button className="primary" disabled={playback.durationMs === 0} onClick={() =>
            playback.playing ? playback.pause() : playback.play()
          }>{mainAction}</button>
          <button onClick={() => openEvidence("Activity")}>Evidence</button>
        </div>
      </header>

      <section className="scene replay-scene" aria-label="Run replay">
        <header className="replay-identity">
          <a className="brand" href="#/">PortLab</a>
          <h1>{view.run.project || view.run.job_id} {view.run.version && <small>v{view.run.version}</small>}</h1>
          {target && <span className="replay-hotspot" title={target}>Hotspot · {target}</span>}
        </header>
        <div className="replay-sidebar">
          <section className={`replay-focus tone-${finished ? accepted || showResult ? "pink" : "red" : latest?.tone ?? "amber"}`} aria-label="Current action">
            <div className="replay-label"><i />{finished ? (state ? words(state) : "Final measurement") : "Current action"}{showResult && " · benchmark speedup"}</div>
            {showResult ? <ReplayResult view={view} /> : (
              <>
                <h2 className="replay-action-title" data-testid="now-state">{latest?.title ?? (currentEvent?.kind === "created" || currentEvent?.label === "state created" ? "Run initialized" : currentEvent ? words(currentEvent.label) : "Timeline unavailable")}</h2>
                <p className="replay-action-detail">{latest?.detail || (finished ? view.run.stop_reason : target)}</p>
                {intervalMs > HIGHLIGHT_GAP_THRESHOLD_MS && nextEvent && <div className="interval-readout">
                  <div><span>Elapsed run time</span><strong>{elapsed(runClock, true)}</strong></div>
                  <p>{elapsed(intervalMs)} between transcript events</p>
                  <button onClick={() => selectEvent(nextEvent)}>Next record →</button>
                </div>}
                {verification && <div className="verification-progress">
                  <label>
                    <span>Verification replay</span>
                    <progress max={1} value={verificationProgress} aria-label="Verification phase replay progress" />
                  </label>
                  <span className="muted">{elapsed(verification.end.offset_ms - verification.start.offset_ms, true)} recorded span</span>
                </div>}
                {finished && !view.final && <p className="muted">No benchmark result was recorded.</p>}
                {!hasTimeline && state && <p className="muted">Recorded outcome: {words(state)}</p>}
              </>
            )}
          </section>
          <WorkerTelemetry view={view} events={visibleEvents} finished={finished} />
          <ReplayEvidence events={visibleEvents} terminal={terminal} view={view} finished={finished} openEvidence={openEvidence} />
        </div>
        <ReplayFeeds events={visibleEvents} terminal={terminal} formatTime={elapsed} durationMs={playback.durationMs}
          timeline={playback.events} clockMs={playback.clockMs} select={selectEvent}>
          {currentEvent && <ReplayVmLog jobId={jobId} at={currentEvent.at_ms + runClock - currentEvent.offset_ms}
            open={() => openEvidence("Logs", "all", "vm_feed")} />}
        </ReplayFeeds>
        {hasTimeline && <div className="replay-track" aria-hidden="true">
          <div style={{ width: `${progress * 100}%` }} />
          {cue.map(({ event, tone }) => (
            <i key={event.seq} className={`tone-${tone}${event.display_ms > playback.clockMs ? " upcoming" : ""}`}
              style={{ left: `${100 * event.display_ms / Math.max(1, playback.durationMs)}%` }} />
          ))}
        </div>}
      </section>

      <footer className="replay-footer">
        {view.capabilities.timeline === "unavailable" && <p className="muted">{note(view, "timeline")}</p>}
        {hasTimeline && <>
          <div className="replay-scrub">
            <span className="clock" data-testid="playback-clock">{elapsed(playback.clockMs, true)} / {elapsed(playback.durationMs, true)}</span>
            <input className="scrubber" type="range" aria-label="Replay time" min={0} max={Math.max(1, playback.durationMs)}
              value={playback.clockMs} onChange={(event) => jump(Number(event.target.value))} />
          </div>
          <div className="replay-options">
            <label className="speed">Speed <select value={playback.speed} onChange={(event) => playback.setSpeed(Number(event.target.value))}>
              {[0.5, 1, 2, 4, 8].map((speed) => <option key={speed} value={speed}>{speed}×</option>)}
            </select></label>
            <button className="quiet-button" onClick={() => jump(0)}>Reset</button>
            <div className="replay-event-status">
              <button className="quiet-button" onClick={() => openEvidence("Logs")}>Raw logs</button>
              <button className="quiet-button" onClick={() => openEvidence("Activity", "all")}>
                Browse all events <span className="muted">({visibleEvents.length.toLocaleString()} / {playback.events.length.toLocaleString()})</span>
              </button>
            </div>
          </div>
        </>}
      </footer>

      <dialog ref={dialog} className="evidence-dialog" aria-labelledby="evidence-title" onClose={() => setEvidenceTab(undefined)}>
        {evidenceTab && <Evidence logSource={logSource} initialTab={evidenceTab} initialFilter={activityFilter} jobId={jobId} view={view} playback={playback} visibleEvents={visibleEvents} terminal={terminal} finished={finished || !beforeEnd} close={() => dialog.current?.close()}
          jump={(event) => { selectEvent(event); dialog.current?.close(); }} />}
      </dialog>
    </div>
  );
}

function Evidence({ logSource, initialTab, initialFilter, jobId, view, playback, visibleEvents, terminal, finished, close, jump }: {
  logSource: string; initialTab: Tab; initialFilter: string; jobId: string; view: RunView; playback: Playback; visibleEvents: PlaybackEvent[]; terminal?: TimelineEvent;
  finished: boolean; close: () => void; jump: (event: PlaybackEvent) => void;
}) {
  const [tab, setTab] = useState<Tab>(initialTab);
  const [filter, setFilter] = useState(initialFilter);
  const [limit, setLimit] = useState(50);
  const [patch, setPatch] = useState<{ path: string; body?: string; error?: string }>();
  const artifactRequest = useRef(0);
  const activityEvents = filter === "all" ? playback.events : visibleEvents;
  const rows = activityEvents.flatMap((event) => {
    const beat = storyBeat(event, terminal);
    return filter === "all" || (beat && (filter === "highlights" || filter === beat.category || (filter === "check" && beat.category === "review")))
      ? [{ event, beat }] : [];
  });
  const state = useMemo(() => deriveState(visibleEvents), [visibleEvents]);
  const filesByPath = new Map<string, FileRow>();
  for (const event of visibleEvents) {
    for (const path of event.evidence?.paths ?? []) filesByPath.set(path, { path, status: "Recorded" });
  }
  for (const file of finished ? [...view.files, ...state.files] : state.files) {
    filesByPath.set(file.path, file);
  }
  const files = [...filesByPath.values()];
  const hotspots = finished ? view.hotspots : state.hotspots;
  const environmentRows = Object.entries(view.environment ?? {}).filter(([, value]) => value != null && typeof value !== "object");
  const patchArtifacts = view.artifacts.filter((row) => row.kind === "patch");
  function canOpenPatch(path: string) {
    if (finished && view.demo) return true;
    return patchArtifacts.some((row) => row.path === path) &&
      (finished || visibleEvents.some((event) => event.files?.some((file) => file.path === path)));
  }
  function openArtifact(path: string) {
    const request = ++artifactRequest.current;
    setPatch({ path });
    getArtifact(jobId, path)
      .then((body) => {
        if (request !== artifactRequest.current) return;
        setPatch(body.startsWith("diff --git") || body.startsWith("--- ")
          ? { path, body } : { path, error: "No matching patch was recorded." });
      }).catch(() => {
        if (request === artifactRequest.current) setPatch({ path, error: "No matching patch was recorded." });
      });
  }

  return (
    <>
      <header className="evidence-header"><h2 id="evidence-title">Evidence</h2><button onClick={close}>Close evidence</button></header>
      <nav className="evidence-controls" aria-label="Evidence views">
        {tabs.map((name) => <button key={name} aria-pressed={tab === name} onClick={() => setTab(name)}>{name}</button>)}
      </nav>
      {tab === "Activity" && <>
        <label className="evidence-filter">Show <select value={filter} onChange={(event) => { setFilter(event.target.value); setLimit(50); }}>
          <option value="highlights">Key activity</option><option value="change">Changes</option>
          <option value="check">Checks and review</option><option value="recovery">Recoveries</option><option value="all">All events</option>
        </select></label>
        {rows.length === 0 && <p className="muted">No matching activity at this point in the replay.</p>}
        <ol className="evidence-events">
          {rows.slice(-limit).reverse().map(({ event, beat }) => (
            <li key={event.seq}><button onClick={() => jump(event)} aria-label={`Jump to ${elapsed(event.offset_ms)} event ${event.seq}`}>{elapsed(event.offset_ms)}</button>
              <span className={`tone-${beat?.tone ?? "neutral"}`}>{beat?.title ?? event.label}{filter === "all" ? <small>{eventDetail(event, beat?.detail)}</small> : beat?.detail && <small>{beat.detail}</small>}</span>
            </li>
          ))}
        </ol>
        {rows.length > limit && <button onClick={() => setLimit(limit + 50)}>Show earlier activity</button>}
      </>}
      {tab === "Logs" && <RunLogs key={jobId} jobId={jobId} initialKind={logSource} />}
      {tab === "Benchmark" && !finished && <p>Final benchmark evidence appears after the final recorded event.</p>}
      <div className="report">
        {tab === "Benchmark" && finished && <>
        <details className="card disclosure">
          <summary>
            <span>Benchmark details</span>
            <span className="summary-hint">expand</span>
          </summary>
          <div className="disclosure-body">
            {note(view, "metrics") && <p className="muted">{note(view, "metrics")}</p>}
            {(view.final || view.run.accepted_commit) && (
              <dl className="facts final-facts">
                <div>
                  <dt>Accepted commit</dt>
                  <dd className="mono">{(view.final?.accepted_commit || view.run.accepted_commit || "-").slice(0, 12)}</dd>
                </div>
                <div>
                  <dt>Wheel</dt>
                  <dd className="mono">{view.final?.wheel?.slice(0, 18) || "-"}</dd>
                </div>
              </dl>
            )}
            <Suspense fallback={<p className="muted">Loading charts…</p>}><MetricChart view={view} /></Suspense>
          </div>
        </details>

        <section className="card">
          <h2>Validation receipts</h2>
          {view.verification.length ? <ul className="checks">
            {view.verification.map((check, index) => <li key={index} className={check.passed ? "pass" : "fail"}>
              {checkNames[check.command ?? ""] ?? words(check.command ?? "Check")} · {check.passed ? "passed" : "failed"}
              {check.executed != null && ` · ${testSummary({ ...check, passed: check.passed === true })}`}
              {check.replayed != null && ` · ${check.replayed.toLocaleString()} regression cases replayed`}
              {check.duration_seconds != null && ` · ${check.duration_seconds.toFixed(2)}s`}
            </li>)}
          </ul> : <p className="muted">{note(view, "verification") ?? "No validation receipts recorded."}</p>}
        </section>

        <section className="card">
          <h2>Hotspots</h2>
          {note(view, "hotspots") && <p className="muted">{note(view, "hotspots")}</p>}
          <HotspotTable rows={hotspots} />
        </section>

        <section className="card">
          <h2>Rounds</h2>
          {note(view, "rounds") && <p className="muted">{note(view, "rounds")}</p>}
          {view.rounds.length ? (
            <div className="stack">
              {view.rounds.map((round) => (
                <RoundCard key={round.round} round={round} />
              ))}
            </div>
          ) : (
            <p className="muted">No rounds were recorded for this run.</p>
          )}
        </section>

        <section className="card">
          <h2>Review</h2>
          {view.reviews.length ? (
            <div className="stack">
              {view.reviews.map((review, index) => (
                <article className="review" key={`${review.review_round}-${index}`}>
                  <p>
                    Verdict: <strong>{review.verdict || "unknown"}</strong>
                    {review.duration_seconds != null ? ` · ${review.duration_seconds.toFixed(1)}s` : ""}
                  </p>
                  {review.issues?.length ? (
                    <ul>
                      {review.issues.map((issue, issueIndex) => (
                        <li key={issueIndex}>{typeof issue === "string" ? issue : JSON.stringify(issue)}</li>
                      ))}
                    </ul>
                  ) : (
                    <p className="muted">No issues reported.</p>
                  )}
                </article>
              ))}
            </div>
          ) : (
            <p className="muted">{note(view, "review") || "No review was recorded for this run."}</p>
          )}
        </section>

        <section className="card">
          <h2>Agent sessions</h2>
          {note(view, "agents") && <p className="muted">{note(view, "agents")}</p>}
          <AgentGantt sessions={view.sessions} clockMs={playback.clockMs} />
        </section>

        <details className="card disclosure">
          <summary>
            <span>Environment</span>
            <span className="summary-hint">expand</span>
          </summary>
          <div className="disclosure-body">
            {environmentRows.length ? (
              <dl className="facts">
                {environmentRows.map(([key, value]) => (
                  <div key={key}>
                    <dt>{key}</dt>
                    <dd>{String(value)}</dd>
                  </div>
                ))}
              </dl>
            ) : (
              <p className="muted">{note(view, "environment") || "Environment was not recorded."}</p>
            )}
          </div>
        </details>

        </>}
        {tab === "Files" && (
        <section className="card">
          <h2>File changes</h2>
          {note(view, "files") && <p className="muted">{note(view, "files")}</p>}
          <FileChangeTable rows={files} onOpen={openArtifact} canOpen={canOpenPatch} />
          {finished && patchArtifacts.length > 0 && <>
            <h3>Archived patches</h3>
            <ul className="archived-patches">
              {patchArtifacts.map(({ path }) => <li key={path}>
                <button className="patch-link" onClick={() => openArtifact(path)}>{path}</button>
              </li>)}
            </ul>
          </>}
        </section>

        )}
      </div>      {tab === "Files" && patch && <section className="card">
        <h3>Artifact</h3><p className="mono">{patch.path}</p>
        <button onClick={() => { artifactRequest.current += 1; setPatch(undefined); }}>Close patch</button>
        {patch.error ? <p>{patch.error}</p> : patch.body ? <pre className="patch">{patch.body}</pre> : <p>Loading patch…</p>}
      </section>}
    </>
  );
}
