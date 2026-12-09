import type { FileRow } from "../types";

export function FileChangeTable({
  rows,
  onOpen,
  canOpen = () => true,
}: {
  rows: FileRow[];
  onOpen: (path: string) => void;
  canOpen?: (path: string) => boolean;
}) {
  if (!rows.length) {
    return <p className="muted">No file changes were recorded for this run.</p>;
  }
  return (
    <div className="table-wrap">
      <table className="table file-table">
        <thead>
          <tr>
            <th>Status</th>
            <th>Path</th>
            <th>+</th>
            <th>−</th>
            <th>Round</th>
            <th>Commit</th>
          </tr>
        </thead>
        <tbody>
          {rows.map((row) => (
            <tr key={`${row.path}-${row.commit}-${row.round}`}>
              <td>
                <span className="badge neutral">{row.status}</span>
              </td>
              <td className="mono">
                {canOpen(row.path) ? <button
                  type="button"
                  className="patch-link"
                  onClick={() => onOpen(row.path)}
                  aria-label={`Open patch for ${row.path}`}
                  title={`Open patch for ${row.path}`}
                >
                  {row.path}
                </button> : row.path}
              </td>
              <td>{row.binary ? "binary" : row.additions ?? "-"}</td>
              <td>{row.binary ? "binary" : row.deletions ?? "-"}</td>
              <td>{row.round ?? "-"}</td>
              <td className="mono">{(row.commit || "-").slice(0, 10)}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}
