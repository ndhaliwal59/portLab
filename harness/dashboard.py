"""Read-only dashboard API and static SPA server.

The server is not reachable from a worker or model. It has no write routes and
only serves artifacts indexed in Postgres. Access is unauthenticated: anyone who
can reach the listening port can read the dashboard.
"""
from __future__ import annotations

import argparse
import json
import mimetypes
import os
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

from .release import ReleaseSource
from .runview import build_run_view
from .runtime import ROOT

SCHEMA_VERSION = 1
DEFAULT_STATIC = ROOT / "dashboard" / "dist"


class ApiError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def _row_dict(cursor, row):
    return {column.name: value for column, value in zip(cursor.description, row)}


def _json_safe(value):
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    if isinstance(value, dict):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    if hasattr(value, "isoformat"):
        return value.isoformat()
    return str(value)


class PostgresSource:
    """Read-only projection over portlab_* tables."""

    def __init__(self, url, *, connect=None):
        if not url:
            raise ValueError("dashboard requires a database URL")
        self.url = url
        self._connect = connect
        self._connection = None

    def connection(self):
        if self._connection is None:
            if self._connect is not None:
                self._connection = self._connect(self.url)
            else:
                import psycopg
                self._connection = psycopg.connect(self.url, connect_timeout=15,
                                                   autocommit=True)
                self._connection.execute("SET default_transaction_read_only = on")
        return self._connection

    def close(self):
        if self._connection is not None:
            self._connection.close()
            self._connection = None

    def runs(self, limit=50, cursor=None):
        limit = max(1, min(int(limit), 200))
        offset = 0
        if cursor:
            try:
                offset = max(0, int(cursor))
            except (TypeError, ValueError):
                raise ApiError(400, "invalid cursor")
        query = """
            SELECT job_id, project_id, project_name, version, target, state,
                   finished_at, started_at, duration_seconds, turns, tokens,
                   cost_usd, rounds, files_changed, stop_reason
            FROM portlab_runs
            ORDER BY COALESCE(finished_at, uploaded_at) DESC, job_id DESC
            LIMIT %s OFFSET %s
        """
        with self.connection().cursor() as cursor_row:
            cursor_row.execute(query, (limit, offset))
            rows = [_json_safe(_row_dict(cursor_row, row)) for row in cursor_row]
        next_cursor = str(offset + limit) if len(rows) == limit else None
        return {"runs": rows, "next_cursor": next_cursor}

    def run_row(self, job_id):
        query = """
            SELECT job_id, project_id, project_name, version, target, state,
                   source_hash, guide_hash, configuration_hash, workload_hash,
                   started_at, finished_at, duration_seconds, turns, tokens,
                   cost_usd, accepted_commit, stop_reason, rounds, files_changed,
                   environment, schema_version
            FROM portlab_runs WHERE job_id = %s
        """
        with self.connection().cursor() as cursor:
            cursor.execute(query, (job_id,))
            row = cursor.fetchone()
            if row is None:
                return None
            return _row_dict(cursor, row)

    def events(self, job_id, after_seq=None):
        query = """
            SELECT seq, run_id, at, kind, session, role, round, region_id,
                   payload, payload_bytes, payload_ref
            FROM portlab_events WHERE job_id = %s
        """
        params = [job_id]
        if after_seq is not None:
            query += " AND seq > %s"
            params.append(int(after_seq))
        query += " ORDER BY seq"
        with self.connection().cursor() as cursor:
            cursor.execute(query, params)
            rows = []
            for row in cursor:
                item = _row_dict(cursor, row)
                item["at"] = item["at"].timestamp() if hasattr(item["at"], "timestamp") else item["at"]
                rows.append(_json_safe(item))
            return rows

    def artifacts(self, job_id):
        query = ("SELECT path, kind, sha256, bytes, blob_name "
                 "FROM portlab_artifacts WHERE job_id = %s ORDER BY path")
        with self.connection().cursor() as cursor:
            cursor.execute(query, (job_id,))
            return [_json_safe(_row_dict(cursor, row)) for row in cursor]

    def logs(self, job_id, kind=None):
        query = ("SELECT kind, body, bytes, truncated, original_bytes, stored_bytes, "
                 "clip_mode FROM portlab_logs WHERE job_id = %s")
        params = [job_id]
        if kind:
            query += " AND kind = %s"
            params.append(kind)
        query += " ORDER BY kind"
        with self.connection().cursor() as cursor:
            cursor.execute(query, params)
            return [_json_safe(_row_dict(cursor, row)) for row in cursor]

    def view(self, job_id):
        run = self.run_row(job_id)
        if run is None:
            return None
        events = self.events(job_id)
        artifacts = self.artifacts(job_id)
        return build_run_view(run, events, artifacts,
                              schema_version=run.get("schema_version") or SCHEMA_VERSION)

    def artifact(self, job_id, path):
        query = ("SELECT sha256, bytes, blob_name FROM portlab_artifacts "
                 "WHERE job_id = %s AND path = %s")
        with self.connection().cursor() as cursor:
            cursor.execute(query, (job_id, path))
            row = cursor.fetchone()
            if row is None:
                raise ApiError(404, "artifact is not in the allowlist")
            sha256, expected_bytes, blob_name = row
            if not blob_name:
                raise ApiError(404, "artifact body was not uploaded for this run")
            cursor.execute("SELECT body, kind FROM portlab_blobs WHERE job_id = %s AND name = %s",
                           (job_id, blob_name))
            blob = cursor.fetchone()
            if blob is None:
                raise ApiError(404, "artifact body was not uploaded for this run")
        body, kind = blob
        import hashlib
        if hashlib.sha256(bytes(body)).hexdigest() != sha256:
            raise ApiError(409, "artifact body failed its hash check")
        content_type = mimetypes.guess_type(path)[0] or "application/octet-stream"
        if content_type.startswith("text/") or path.endswith((".patch", ".diff", ".json")):
            content_type = "text/plain; charset=utf-8"
        else:
            content_type = "application/octet-stream"
        return bytes(body), content_type


class JsonSource:
    """Offline source for exported RunViews and dashboard tests."""

    def __init__(self, documents):
        if isinstance(documents, (str, Path)):
            documents = json.loads(Path(documents).read_text())
        if isinstance(documents, dict) and "runs" in documents and "timeline" in documents:
            documents = [documents]
        if isinstance(documents, dict):
            documents = list(documents.values())
        self.documents = {}
        for document in documents:
            run = document.get("run") if isinstance(document, dict) else None
            if not isinstance(run, dict):
                continue
            self.documents[run.get("job_id") or run.get("run_id")] = document

    def runs(self, limit=50, cursor=None):
        rows = []
        for document in self.documents.values():
            run = document.get("run", {})
            rows.append({"job_id": run.get("job_id"), "project_name": run.get("project"),
                         "version": run.get("version"), "target": run.get("target"),
                         "state": run.get("state"), "finished_at": run.get("started_at"),
                         "duration_seconds": run.get("duration_seconds"),
                         "turns": run.get("turns"), "tokens": run.get("tokens"),
                         "cost_usd": run.get("cost_usd"), "rounds": run.get("rounds"),
                         "files_changed": run.get("files_changed"),
                         "stop_reason": run.get("stop_reason")})
        offset = int(cursor or 0)
        limit = max(1, min(int(limit), 200))
        return {"runs": rows[offset:offset + limit],
                "next_cursor": str(offset + limit) if len(rows) > offset + limit else None}

    def view(self, job_id):
        return self.documents.get(job_id)

    def events(self, job_id, after_seq=None):
        document = self.documents.get(job_id) or {}
        rows = document.get("timeline") or []
        if after_seq is not None:
            rows = [row for row in rows if int(row.get("seq") or 0) > int(after_seq)]
        return rows

    def artifact(self, job_id, path):
        document = self.documents.get(job_id) or {}
        for artifact in document.get("artifacts") or []:
            if artifact.get("path") == path and artifact.get("body") is not None:
                return artifact["body"].encode(), "text/plain; charset=utf-8"
        raise ApiError(404, "artifact body was not uploaded for this run")

    def logs(self, job_id, kind=None):
        document = self.documents.get(job_id) or {}
        rows = document.get("logs") or []
        if kind:
            rows = [row for row in rows if row.get("kind") == kind]
        return rows


def _read_file(path):
    if path.is_symlink() or not path.is_file():
        return None
    return path.read_bytes()


def make_handler(source, static_dir):
    static_root = Path(static_dir).resolve()

    class DashboardHandler(BaseHTTPRequestHandler):
        server_version = "PortLabDashboard/1"

        def log_message(self, fmt, *args):
            # Keep request logs free of tokens and query strings.
            try:
                self.server.request_log.append(fmt % args)
            except Exception:
                pass

        def _send(self, status, body, content_type="application/json; charset=utf-8",
                  extra=None):
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            for key, value in (extra or {}).items():
                self.send_header(key, value)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def _json(self, status, value):
            payload = json.dumps(value, sort_keys=True, allow_nan=False).encode()
            self._send(status, payload)

        def do_HEAD(self):
            self.do_GET()

        def do_GET(self):
            parsed = urlparse(self.path)
            path = parsed.path
            try:
                if path == "/api/health":
                    self._json(200, {"ok": True, "schema_version": SCHEMA_VERSION})
                    return
                if path == "/api/runs":
                    query = parse_qs(parsed.query)
                    limit = (query.get("limit") or ["50"])[0]
                    cursor = (query.get("cursor") or [None])[0]
                    self._json(200, source.runs(limit=limit, cursor=cursor))
                    return
                if path.startswith("/api/runs/"):
                    remainder = unquote(path[len("/api/runs/"):])
                    job_id, _, rest = remainder.partition("/")
                    if not job_id:
                        raise ApiError(404, "run not found")
                    if rest.startswith("timeline"):
                        query = parse_qs(parsed.query)
                        after = (query.get("after_seq") or [None])[0]
                        self._json(200, {"events": source.events(job_id, after_seq=after)})
                        return
                    if rest.startswith("logs"):
                        query = parse_qs(parsed.query)
                        kind = (query.get("kind") or [None])[0]
                        self._json(200, {"logs": source.logs(job_id, kind=kind)})
                        return
                    if rest.startswith("artifacts/"):
                        artifact_path = unquote(rest[len("artifacts/"):])
                        if not artifact_path or artifact_path.startswith("/") or ".." in Path(artifact_path).parts:
                            raise ApiError(400, "invalid artifact path")
                        try:
                            body, content_type = source.artifact(job_id, artifact_path)
                        except FileNotFoundError as error:
                            raise ApiError(404, str(error)) from error
                        self._send(200, body, content_type)
                        return
                    if rest:
                        raise ApiError(404, "not found")
                    view = source.view(job_id)
                    if view is None:
                        raise ApiError(404, "run not found")
                    self._json(200, view)
                    return
                self._static(path)
            except ApiError as error:
                self._json(error.status, {"error": str(error)})
            except (BrokenPipeError, ConnectionResetError):
                return
            except Exception as error:  # pragma: no cover - defensive boundary
                self._json(500, {"error": type(error).__name__})

        def _static(self, path):
            relative = path.lstrip("/") or "index.html"
            target = (static_root / relative).resolve()
            if static_root not in target.parents and target != static_root:
                self._json(404, {"error": "not found"})
                return
            data = _read_file(target)
            if data is None and "." not in Path(relative).name:
                data = _read_file(static_root / "index.html")
                target = static_root / "index.html"
            if data is None:
                self._json(404, {"error": "not found"})
                return
            content_type = mimetypes.guess_type(str(target))[0] or "application/octet-stream"
            if content_type.startswith("text/") or target.suffix in {".js", ".css"}:
                content_type += "; charset=utf-8"
            self._send(200, data, content_type)

        def _reject_write(self):
            self._json(HTTPStatus.METHOD_NOT_ALLOWED, {"error": "read-only server"})

        do_POST = do_PUT = do_PATCH = do_DELETE = _reject_write

    return DashboardHandler


def serve(*, host="127.0.0.1", port=8787, source=None, static_dir=DEFAULT_STATIC):
    if source is None:
        raise ValueError("dashboard source is required")
    handler = make_handler(source, static_dir)
    server = ThreadingHTTPServer((host, int(port)), handler)
    server.request_log = []
    return server


def main(argv=None):
    parser = argparse.ArgumentParser(description="PortLab read-only run dashboard")
    parser.add_argument("--port", type=int, default=8787)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--static", type=Path, default=DEFAULT_STATIC)
    parser.add_argument("--release-root", type=Path,
                        help="serve downloaded benchmark release evidence instead of Postgres")
    args = parser.parse_args(argv)
    if args.release_root is not None:
        source = ReleaseSource(args.release_root)
    else:
        url = os.environ.get("DATABASE_URL", "")
        if not url:
            from .logstore import database_url_from_credentials
            url = database_url_from_credentials()
        source = PostgresSource(url)
    server = serve(host=args.host, port=args.port, source=source,
                   static_dir=args.static)
    print(json.dumps({"listening": f"http://{args.host}:{args.port}"}))
    try:
        server.serve_forever()
    finally:
        source.close()


if __name__ == "__main__":
    main()
