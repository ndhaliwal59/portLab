import { useEffect, useMemo, useRef, useState } from "react";
import { getArtifact } from "../api";
import type { Playback } from "../playback/usePlayback";
import type { PlaybackEvent } from "../playback/gaps";

interface ChangeItem {
  key: string;
  path: string;
  status: string;
  additions: number | null;
  deletions: number | null;
  atMs: number;
  round: number | null;
}

function collectChanges(events: PlaybackEvent[]): ChangeItem[] {
  const seen = new Set<string>();
  const items: ChangeItem[] = [];
  for (const event of events) {
    if (!Array.isArray(event.files) || !event.files.length) continue;
    if (event.kind !== "checkpoint" && event.kind !== "round_diff") continue;
    for (const raw of event.files as Array<Record<string, unknown>>) {
      const path = String(raw.path || "");
      if (!path) continue;
      const additions = raw.additions == null ? null : Number(raw.additions);
      const deletions = raw.deletions == null ? null : Number(raw.deletions);
      const key = `${path}:${event.round ?? ""}:${additions ?? ""}:${deletions ?? ""}`;
      if (seen.has(key)) continue;
      seen.add(key);
      items.push({
        key,
        path,
        status: String(raw.status || "M"),
        additions,
        deletions,
        atMs: event.display_ms,
        round: event.round ?? null,
      });
    }
  }
  return items;
}

function diffPreview(text: string | null | undefined): { removed: string[]; added: string[] } {
  if (!text) return { removed: [], added: [] };
  const lines = text.split("\n");
  const removed = lines
    .filter((line) => line.startsWith("-") && !line.startsWith("---"))
    .slice(0, 1)
    .map((line) => line.slice(1));
  const added = lines
    .filter((line) => line.startsWith("+") && !line.startsWith("+++"))
    .slice(0, 1)
    .map((line) => line.slice(1));
  return { removed, added };
}

export function ResultPanel({ playback, jobId }: { playback: Playback; jobId: string }) {
  const changes = useMemo(() => collectChanges(playback.visible), [playback.visible]);
  const [diffs, setDiffs] = useState<Record<string, string | null>>({});
  const requested = useRef<Set<string>>(new Set());

  useEffect(() => {
    requested.current = new Set();
    setDiffs({});
  }, [jobId]);

  useEffect(() => {
    for (const item of changes) {
      if (requested.current.has(item.path)) continue;
      requested.current.add(item.path);
      getArtifact(jobId, item.path)
        .then((text) => setDiffs((current) => ({ ...current, [item.path]: text })))
        .catch(() => setDiffs((current) => ({ ...current, [item.path]: null })));
    }
  }, [changes, jobId]);

  const visible = changes.slice(-2);

  return (
    <aside
      className="result-panel change-panel"
      data-testid="change-stream"
      aria-label="File changes"
      aria-live="polite"
    >
      <header className="change-head">
        <span className="panel-kicker">File changes</span>
        <span className="change-count">
          {changes.length} file{changes.length === 1 ? "" : "s"}
        </span>
      </header>

      {changes.length === 0 && <p className="change-empty">Waiting for the first file change…</p>}
      {changes.length > 2 && (
        <p className="change-more">+{changes.length - 2} earlier change{changes.length - 2 === 1 ? "" : "s"}</p>
      )}

      {visible.length > 0 && (
        <ol className="change-list">
          {visible.map((item) => {
            const preview = diffPreview(diffs[item.path]);
            const hasPreview = preview.removed.length > 0 || preview.added.length > 0;
            return (
              <li className="change-item" key={item.key} data-testid="change-item">
                <div className="change-row">
                  <span className="change-status">{item.status}</span>
                  <span className="change-path mono" title={item.path}>
                    {item.path}
                  </span>
                  <span className="change-stat">
                    <span className="add">+{item.additions ?? "?"}</span>{" "}
                    <span className="del">−{item.deletions ?? "?"}</span>
                  </span>
                </div>
                {hasPreview ? (
                  <pre className="change-diff" aria-label={`Diff for ${item.path}`}>
                    {preview.removed.map((line, index) => (
                      <span className="diff-del" key={`removed-${index}`}>
                        − {line}
                      </span>
                    ))}
                    {preview.added.map((line, index) => (
                      <span className="diff-add" key={`added-${index}`}>
                        + {line}
                      </span>
                    ))}
                  </pre>
                ) : (
                  <p className="change-no-diff">
                    {diffs[item.path] === null ? "diff not uploaded" : "loading diff…"}
                  </p>
                )}
              </li>
            );
          })}
        </ol>
      )}
    </aside>
  );
}
