export function ArtifactDrawer({
  path,
  content,
  loading,
  error,
  onClose,
}: {
  path: string | null;
  content: string | null;
  loading: boolean;
  error: string | null;
  onClose: () => void;
}) {
  if (!path) return null;
  return (
    <div className="drawer-backdrop" onClick={onClose}>
      <aside className="drawer" onClick={(event) => event.stopPropagation()}>
        <header>
          <div>
            <span className="muted">Artifact</span>
            <h3 className="mono">{path}</h3>
          </div>
          <button onClick={onClose}>Close</button>
        </header>
        {loading && <p className="muted">Loading patch…</p>}
        {error && <p className="error-text">{error}</p>}
        {!loading && !error && content != null && <pre className="patch">{content}</pre>}
      </aside>
    </div>
  );
}
