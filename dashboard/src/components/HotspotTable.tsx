import type { HotspotRow } from "../types";

export function HotspotTable({ rows }: { rows: HotspotRow[] }) {
  if (!rows.length) {
    return <p className="muted">No hotspot inventory was recorded for this run.</p>;
  }
  return (
    <div className="table-wrap">
      <table className="table hotspot-table">
        <thead>
          <tr>
            <th>#</th>
            <th>Function</th>
            <th>File</th>
            <th>Share</th>
            <th>Est. gain</th>
            <th>Status</th>
          </tr>
        </thead>
        <tbody>
          {rows.map((row) => (
            <tr key={`${row.id}-${row.region_id}`}>
              <td>{row.rank ?? "-"}</td>
              <td>{row.qualname || row.id || "-"}</td>
              <td>
                {row.file || "-"}
                {row.line ? `:${row.line}` : ""}
              </td>
              <td>{row.share != null ? `${(row.share * 100).toFixed(1)}%` : "-"}</td>
              <td>{row.gain_estimate != null ? `${(row.gain_estimate * 100).toFixed(1)}%` : "-"}</td>
              <td>{row.status || "ranked"}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}
