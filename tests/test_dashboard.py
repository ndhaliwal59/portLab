import json
import threading
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from harness.dashboard import JsonSource, PostgresSource, serve
from harness.runview import build_run_view

FIXTURES = Path(__file__).parent / "fixtures" / "runview"


def _document():
    run = json.loads((FIXTURES / "new" / "run.json").read_text())
    events = json.loads((FIXTURES / "new" / "events.json").read_text())
    view = build_run_view(run, events, [])
    view["artifacts"].append({"path": "src/core.py.patch", "kind": "patch",
                              "sha256": "x" * 64, "bytes": 12,
                              "blob_name": "artifact/src/core.py.patch",
                              "body": "--- a\n+++ b\n"})
    view["logs"] = [{"kind": "activity", "body": "worker started\n", "truncated": False,
                     "clip_mode": "none"}]
    return view


@pytest.fixture
def server(tmp_path):
    static = tmp_path / "static"
    static.mkdir()
    (static / "index.html").write_text("<!doctype html><title>dashboard</title>")
    (static / "app.js").write_text("console.log('ok')")
    source = JsonSource([_document()])
    instance = serve(port=0, source=source, static_dir=static)
    thread = threading.Thread(target=instance.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{instance.server_address[1]}"
    finally:
        instance.shutdown()
        instance.server_close()
        thread.join(timeout=5)


def request(url, *, method="GET", body=None, headers=None):
    req = urllib.request.Request(url, method=method, data=body, headers=dict(headers or {}))
    try:
        with urllib.request.urlopen(req, timeout=5) as response:
            return response.status, response.headers, response.read()
    except urllib.error.HTTPError as error:
        return error.code, error.headers, error.read()


def test_health_runs_and_run_view(server):
    status, headers, body = request(server + "/api/health")
    assert status == 200 and json.loads(body)["ok"] is True
    assert headers["Cache-Control"] == "no-store"
    status, _headers, body = request(server + "/api/runs")
    runs = json.loads(body)["runs"]
    assert status == 200 and runs[0]["job_id"] == "aaaabbbbcccc"
    status, _headers, body = request(server + "/api/runs/aaaabbbbcccc")
    view = json.loads(body)
    assert status == 200 and view["run"]["state"] == "accepted"
    status, _headers, body = request(server + "/api/runs/aaaabbbbcccc/timeline?after_seq=20")
    events = json.loads(body)["events"]
    assert status == 200 and events[0]["seq"] == 21


def test_only_allowlisted_artifacts_are_served(server):
    status, headers, body = request(
        server + "/api/runs/aaaabbbbcccc/artifacts/src/core.py.patch")
    assert status == 200
    assert headers["Content-Type"].startswith("text/plain")
    assert body == b"--- a\n+++ b\n"
    assert request(server + "/api/runs/aaaabbbbcccc/artifacts/secret.txt")[0] == 404
    assert request(server + "/api/runs/aaaabbbbcccc/artifacts/%2e%2e/secret")[0] == 400


def test_raw_logs_route_returns_only_uploaded_logs(server):
    status, _headers, body = request(server + "/api/runs/aaaabbbbcccc/logs?kind=activity")
    logs = json.loads(body)["logs"]
    assert status == 200 and logs[0]["kind"] == "activity"
    assert "worker started" in logs[0]["body"]


def test_write_methods_are_rejected(server):
    for method in ("POST", "PUT", "PATCH", "DELETE"):
        status, _headers, body = request(server + "/api/runs", method=method, body=b"{}")
        assert status == 405
        assert json.loads(body)["error"] == "read-only server"


def test_static_spa_is_same_origin(server):
    status, headers, body = request(server + "/")
    assert status == 200 and b"dashboard" in body
    assert headers["Content-Type"].startswith("text/html")
    assert request(server + "/app.js")[0] == 200
    # Both the shell and the data routes are public.
    assert request(server + "/api/runs")[0] == 200
    assert request(server + "/../etc/passwd")[0] == 404


def test_server_requires_a_source(tmp_path):
    with pytest.raises(ValueError):
        serve(port=0, source=None, static_dir=tmp_path)


def test_postgres_source_is_the_only_live_source():
    with pytest.raises(ValueError):
        PostgresSource("")
