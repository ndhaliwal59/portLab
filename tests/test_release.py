import io
import json
import tarfile
import threading
import urllib.error
import urllib.request

import pytest

from harness import release
from harness.dashboard import ReleaseSource, serve


def _event(seq, at, kind, payload):
    return {"seq": seq, "at": at, "kind": kind, "payload": payload}


def _events():
    project = {"id": "demo-1", "name": "demo", "version": "1.2.3", "target": "demo",
               "source_hash": "s" * 64, "guide_hash": "g" * 64,
               "configuration_hash": "c" * 64, "workload_hash": "w" * 64}
    performance = {
        "comparison": {"overall": {"speedup": 1.75, "runtime_improvement": .4286,
                                   "reference_total_ns": 1_750_000,
                                   "candidate_total_ns": 1_000_000}},
        "passed": True, "candidate_wheel_sha256": "a" * 64}
    return [
        _event(1, 1000.0, "created", {"project": project, "workflow": "test",
                                      "source_hash": "s" * 64}),
        _event(2, 1001.0, "project_phase", {"phase": "research"}),
        _event(3, 1002.0, "reservation", {"session": "writer-1"}),
        _event(4, 1003.0, "usage", {"session": "writer-1", "tokens": 120,
                                    "cost": .05}),
        _event(5, 1100.0, "project_result", {
            "state": "accepted", "accepted_commit": "b" * 40,
            "performance": performance,
            "output_hashes": {"candidate/demo.py": "d" * 64}}),
        _event(6, 1101.0, "state", {"state": "accepted"}),
    ]


def _release(tmp_path):
    directory = tmp_path / "portlab-demo-accepted"
    directory.mkdir()
    (directory / "manifest.json").write_text(json.dumps({
        "job_id": "abcdef012345", "run_id": "123456abcdef",
        "target": "demo", "state": "accepted"}))
    (directory / "RESULT.json").write_text(json.dumps({
        "library": "demo", "version": "1.2.3", "job_id": "abcdef012345",
        "state": "accepted"}))
    (directory / "transcript.jsonl").write_text(
        "".join(json.dumps(event) + "\n" for event in _events()))
    (directory / "report.json").write_text(json.dumps({"state": "accepted"}))
    (directory / "activity.log").write_text("start\n" + "x" * 600_000 + "\nend\n")
    (directory / "vm-feed.log").write_text("feed line\n")
    artifacts = directory / "artifacts"
    artifacts.mkdir()
    (artifacts / "notes.log").write_text("kept artifact\n")
    return directory


def test_release_source_projects_real_run(tmp_path):
    directory = _release(tmp_path)
    source = ReleaseSource(directory)
    runs = source.runs()["runs"]
    assert [row["job_id"] for row in runs] == ["abcdef012345"]
    assert runs[0]["state"] == "accepted"
    assert runs[0]["project_name"] == "demo"
    assert runs[0]["turns"] == 1
    assert runs[0]["tokens"] == 120
    assert runs[0]["cost_usd"] == pytest.approx(.05)

    view = source.view("abcdef012345")
    assert view["run"]["state"] == "accepted"
    assert view["final"]["overall"] == 1.75
    assert view["timeline"][0]["kind"] == "created"
    assert [row["path"] for row in view["files"]] == ["candidate/demo.py"]
    assert view["capabilities"]["files"] == "partial"
    paths = {row["path"] for row in view["artifacts"]}
    assert {"activity.log", "report.json", "artifacts/notes.log"} <= paths

    logs = source.logs("abcdef012345", kind="activity")
    assert logs[0]["truncated"] is True
    assert logs[0]["original_bytes"] > release.LOG_TAIL_BYTES
    assert len(logs[0]["body"].encode()) <= release.LOG_TAIL_BYTES
    assert logs[0]["body"].endswith("end\n")
    assert source.logs("abcdef012345", kind="vm_feed")[0]["body"] == "feed line\n"

    body, content_type = source.artifact("abcdef012345", "artifacts/notes.log")
    assert body == b"kept artifact\n" and content_type.startswith("text/plain")
    with pytest.raises(FileNotFoundError):
        source.artifact("abcdef012345", "../manifest.json")


def test_release_source_extracts_a_nested_transcript(tmp_path):
    directory = tmp_path / "portlab-nested-accepted"
    directory.mkdir()
    (directory / "acceptance-audit.json").write_text(json.dumps({
        "job_id": "abcdef012345", "run_id": "123456abcdef"}))
    payload = "".join(json.dumps(event) + "\n" for event in _events()).encode()
    with tarfile.open(directory / "artifacts.tar.gz", "w:gz") as bundle:
        info = tarfile.TarInfo("run/transcript.jsonl")
        info.size = len(payload)
        bundle.addfile(info, io.BytesIO(payload))
    source = ReleaseSource(directory)
    view = source.view("abcdef012345")
    assert (directory / "artifacts/run/transcript.jsonl").is_file()
    assert view["run"]["state"] == "accepted"
    assert view["timeline"][0]["kind"] == "created"


def test_release_source_rejects_an_empty_root(tmp_path):
    with pytest.raises(ValueError, match="no benchmark release"):
        ReleaseSource(tmp_path)


def test_release_source_is_served_by_the_dashboard(tmp_path):
    directory = _release(tmp_path)
    static = tmp_path / "static"
    static.mkdir()
    (static / "index.html").write_text("<!doctype html><title>release dashboard</title>")
    source = ReleaseSource(directory)
    server = serve(port=0, source=source, static_dir=static)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        with urllib.request.urlopen(base + "/api/runs", timeout=5) as response:
            runs = json.loads(response.read())["runs"]
        assert runs[0]["project_name"] == "demo"
        with urllib.request.urlopen(base + "/api/runs/abcdef012345", timeout=5) as response:
            view = json.loads(response.read())
        assert view["final"]["overall"] == 1.75
        with urllib.request.urlopen(
                base + "/api/runs/abcdef012345/artifacts/artifacts/notes.log", timeout=5) as response:
            assert response.read() == b"kept artifact\n"
        with pytest.raises(urllib.error.HTTPError) as error:
            urllib.request.urlopen(base + "/api/runs/abcdef012345/artifacts/missing", timeout=5)
        assert error.value.code == 404
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
