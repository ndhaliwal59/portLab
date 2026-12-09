const TONE: Record<string, string> = {
  accepted: "good",
  completed: "good",
  no_worthwhile_hotspot: "good",
  candidate_accepted: "good",
  paused: "warn",
  blocked: "warn",
  failed: "bad",
  api_pause: "warn",
  checks_failed: "bad",
  performance_failed: "bad",
};

export function StateBadge({ state }: { state?: string | null }) {
  const label = state || "unknown";
  return <span className={`badge ${TONE[label] || "neutral"}`}>{label.replace(/_/g, " ")}</span>;
}
