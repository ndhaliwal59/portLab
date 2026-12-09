import { useEffect, useState } from "react";
import { getLogs } from "../api";

const VISIBLE_LINES = 8;

interface LogLine { at: number; text: string }

function stampedLines(body: string): LogLine[] {
  const rows: LogLine[] = [];
  for (const line of body.split("\n")) {
    const match = /^(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?Z)\s+(?:# )?(.+)$/.exec(line);
    if (!match) continue;
    const at = Date.parse(match[1]);
    if (!Number.isFinite(at)) continue;
    const command = /^ssh\s+(\S+)/.exec(match[2]);
    const text = command ? `Remote command · ${command[1].split("/").pop()}` : match[2].slice(0, 240);
    rows.push({ at, text });
  }
  return rows.sort((a, b) => a.at - b.at);
}

export function ReplayVmLog({ jobId, at, open }: { jobId: string; at: number; open: () => void }) {
  const [lines, setLines] = useState<LogLine[]>([]);
  useEffect(() => {
    let active = true;
    getLogs(jobId, "vm_feed").then(({ logs }) => {
      const log = logs.find((item) => item.kind === "vm_feed");
      if (active && log) setLines(stampedLines(log.body));
    }).catch(() => { /* The transcript remains available when the VM feed is missing. */ });
    return () => { active = false; };
  }, [jobId]);
  const recent = lines.filter((line) => line.at <= at).slice(-VISIBLE_LINES);
  if (!recent.length) return null;
  return <section className="vm-log" aria-label="VM log excerpt">
    <header><h2>VM output</h2><button onClick={open}>Full log ↗</button></header>
    {recent.map((line, index) => <div key={index}>
      <time>{new Date(line.at).toISOString().slice(11, 19)}Z</time>
      <span title={line.text}>{line.text}</span>
    </div>)}
  </section>;
}
