import hashlib
import json
from pathlib import Path
import subprocess
import tarfile

import pytest

from harness import cloud


class FakeCloud:
    def __init__(self):
        self.keys = []
        self.droplets = []
        self.deleted_droplets = []
        self.deleted_keys = []

    def find_key(self, name):
        return [key for key in self.keys if key["name"] == name]

    def key_create(self, name, public_key):
        key = {"id": 17, "name": name, "public_key": public_key, "fingerprint": "fake-fingerprint"}
        self.keys.append(key)
        return key

    def region(self, slug):
        return {"available": True, "slug": slug, "sizes": ["s-4vcpu-8gb", "s-4vcpu-8gb-amd"]}

    def size(self, slug):
        return {"available": True, "slug": slug, "regions": ["nyc3", "nyc1", "tor1"]}

    def image(self, slug):
        return {"slug": slug, "regions": ["nyc3", "nyc1", "tor1"]}

    def list_droplets(self, name):
        return [item for item in self.droplets if item["name"] == name]

    def droplet_create(self, *, name, region, size, image, key_id, user_data):
        item = {"id": 23, "name": name, "region": {"slug": region}, "size_slug": size,
                "image": {"slug": image}, "user_data": user_data,
                "status": "active", "networks": {"v4": [{"type": "public", "ip_address": "192.0.2.2"}]}}
        self.droplets.append(item)
        return item

    def get_droplet(self, droplet_id):
        return next(item for item in self.droplets if item["id"] == droplet_id)

    def droplet_delete(self, droplet_id):
        self.deleted_droplets.append(droplet_id)

    def key_delete(self, key_id):
        self.deleted_keys.append(key_id)


def _git(repo, *args):
    return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True,
                          text=True, env={"PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
                                         "HOME": str(Path(repo).parent / "git-home"),
                                         "GIT_CONFIG_NOSYSTEM": "1"}).stdout.strip()


def _project_bundle(tmp_path):
    repo = tmp_path / "project"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "PortLab Test")
    _git(repo, "config", "user.email", "portlab-test@example.invalid")
    (repo / "reference.py").write_text("source\n")
    _git(repo, "add", "reference.py")
    _git(repo, "commit", "-m", "Pin reference")
    base = _git(repo, "rev-parse", "HEAD")
    _git(repo, "switch", "-c", "port/project-worker-123456789abc")
    (repo / "checkpoint.py").write_text("checkpoint\n")
    _git(repo, "add", "checkpoint.py")
    _git(repo, "commit", "-m", "Checkpoint worker output")
    _git(repo, "switch", "main")
    (repo / "accepted.py").write_text("accepted\n")
    _git(repo, "add", "accepted.py")
    _git(repo, "commit", "-m", "PortLab accept project-worker-123456789abc")
    accepted = _git(repo, "rev-parse", "HEAD")
    bundle = tmp_path / "project.bundle"
    _git(repo, "bundle", "create", str(bundle), "--all")
    return bundle, base, accepted


def test_resolve_droplet_size_does_not_switch_to_amd():
    class Client:
        def region(self, slug):
            return {"slug": slug, "available": True,
                    "sizes": ["s-4vcpu-8gb-amd", "s-2vcpu-4gb-amd"]}

        def size(self, slug):
            return {"slug": slug, "available": True, "regions": ["nyc1"]}

    with pytest.raises(RuntimeError, match="not available together"):
        cloud._resolve_droplet_size(Client(), "nyc3", "s-4vcpu-8gb")


def test_dry_run_has_defaults_and_creates_nothing(tmp_path):
    result = cloud.run("demo", live=True, dry_run=True, root=tmp_path)
    assert result["dry_run"]["region"] == "nyc3"
    assert result["dry_run"]["size"] == "s-4vcpu-8gb"
    assert result["dry_run"]["image"] == "ubuntu-24-04-x64"
    assert result["dry_run"]["live_model_calls"] is True
    assert result["dry_run"]["test_profile"] is None
    assert not (tmp_path / "runs/cloud").exists()


def test_remote_prepare_transfers_and_pins_worker_config(monkeypatch, tmp_path):
    from types import SimpleNamespace

    job_id = "abcdef012345"
    job = cloud._job_root(job_id, tmp_path)
    job.mkdir(parents=True)
    config = tmp_path / "worker.toml"
    config.write_text((Path(__file__).parents[1] / "harness/config.toml").read_text())
    config_hash = hashlib.sha256(config.read_bytes()).hexdigest()
    guide = b"approved guide"
    transferred = []
    record = {"job_id": job_id, "target": "demo", "status": "bootstrapped",
              "test_profile": "dependency-groups:dev",
              "worker_config": str(config), "worker_config_hash": config_hash,
              "ip_address": "192.0.2.2"}

    def transfer(_record, local, remote, *, root):
        transferred.append((Path(local), remote))

    def ssh(_record, _argv, *, root, timeout):
        request = json.loads((job / "request.json").read_text())
        assert request["test_profile"] == "dependency-groups:dev"
        assert request["worker_config_hash"] == config_hash
        assert request["worker_config_file"].endswith("/worker-config.toml")
        return SimpleNamespace(stdout=json.dumps({
            "project_id": "demo-1234567890", "project": {},
            "guide_hash": hashlib.sha256(guide).hexdigest(), "source_hash": "a" * 64,
            "run_id": "123456abcdef", "state": "awaiting_guide",
            "worker_config_hash": config_hash,
        }).encode())

    def scp(argv, **_kwargs):
        Path(argv[-1]).write_bytes(guide)
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(cloud, "_transfer", transfer)
    monkeypatch.setattr(cloud, "_ssh", ssh)
    monkeypatch.setattr(cloud.subprocess, "run", scp)

    cloud._remote_prepare(record, tmp_path)

    local_config, remote_config = next(item for item in transferred if item[1].endswith("worker-config.toml"))
    assert local_config.read_bytes() == config.read_bytes()
    assert local_config.stat().st_mode & 0o777 == 0o600
    assert remote_config == "/var/lib/portlab/jobs/abcdef012345/worker-config.toml"
    assert record["worker_config_hash"] == config_hash


def test_digitalocean_api_looks_up_region_and_size_in_collection_endpoints():
    class Response:
        status = 200

        def __init__(self, body):
            self.body = json.dumps(body).encode()

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def read(self):
            return self.body

    requests = []
    bodies = {
        "/regions?per_page=200": {"regions": [{"slug": "tor1", "available": True}]},
        "/sizes?per_page=200": {"sizes": [{"slug": "s-4vcpu-8gb", "available": True,
                                                   "regions": ["tor1"]}]},
        "/images/ubuntu-24-04-x64": {"image": {"slug": "ubuntu-24-04-x64",
                                                      "regions": ["tor1"]}},
    }

    def opener(request, timeout):
        requests.append((request.full_url, request.get_method(), request.get_header("Authorization")))
        path = request.full_url.removeprefix(cloud.API)
        return Response(bodies[path])

    client = cloud.DigitalOcean("offline-token", opener=opener)
    assert client.region("tor1")["available"]
    assert "tor1" in client.size("s-4vcpu-8gb")["regions"]
    assert "tor1" in client.image("ubuntu-24-04-x64")["regions"]
    assert [item[0].removeprefix(cloud.API) for item in requests] == list(bodies)
    assert all(item[2] == "Bearer offline-token" for item in requests)


def test_digitalocean_accepts_the_underscore_token_name(monkeypatch):
    monkeypatch.delenv("DIGITALOCEAN_TOKEN", raising=False)
    monkeypatch.setenv("DIGITAL_OCEAN_TOKEN", "do-underscore-token")

    client = cloud.DigitalOcean(opener=lambda *_args, **_kwargs: None)

    assert client.token == "do-underscore-token"


def test_digitalocean_reads_a_private_local_token_file(tmp_path, monkeypatch):
    monkeypatch.delenv("DIGITALOCEAN_TOKEN", raising=False)
    monkeypatch.delenv("DIGITAL_OCEAN_TOKEN", raising=False)
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: tmp_path))
    token_file = tmp_path / ".config/portlab/digitalocean_token"
    token_file.parent.mkdir(parents=True)
    token_file.write_text("offline-file-token\n")
    token_file.chmod(0o600)

    client = cloud.DigitalOcean(opener=lambda *_args, **_kwargs: None)
    assert client.token == "offline-file-token"

    token_file.chmod(0o644)
    with pytest.raises(ValueError, match="permissions must be private"):
        cloud.DigitalOcean(opener=lambda *_args, **_kwargs: None)


def test_cloud_config_is_bounded_and_keeps_secret_out():
    user_data = cloud.cloud_config("ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAATEST key")
    assert len(user_data.encode()) < 64 * 1024
    assert "  - libncurses-dev\n" in user_data
    assert "libncursesw5-dev" not in user_data
    assert "DIGITALOCEAN_TOKEN" not in user_data
    assert "DEEPSEEK_API_KEY" not in user_data
    assert "NOPASSWD: /usr/local/sbin/portlab-start" in user_data
    assert "NOPASSWD: /usr/local/sbin/portlab-start, /usr/local/sbin/portlab-cloud-init" in user_data
    assert "/usr/local/sbin/portlab-controller" in user_data
    assert "NOPASSWD:ALL" not in user_data
    assert "  - path: /usr/local/sbin/portlab-cloud-init\n    owner: root:root\n    permissions: '0755'" in user_data
    assert "  - apparmor\n" in user_data
    assert "/usr/bin/bwrap flags=(unconfined) {\n        userns,\n" in user_data
    assert "[apparmor_parser, -r, -W, /etc/apparmor.d/portlab-bwrap]" in user_data


def test_cloud_init_override_requires_the_observed_obsolete_package_and_replacement(monkeypatch, tmp_path):
    from types import SimpleNamespace
    record = {"job_id": "abcdef012345", "cloud_init_override": {"approved": True}}
    job = cloud._job_root(record["job_id"], tmp_path)
    job.mkdir(parents=True)
    cloud._atomic_json(job / "job.json", record)
    calls = []

    def ssh(_record, args, **_kwargs):
        calls.append(args)
        if args[:3] == ["/usr/bin/cloud-init", "status", "--wait"]:
            return SimpleNamespace(returncode=1, stdout=b"libncursesw5-dev failed", stderr=b"")
        if args[0] == "/usr/bin/dpkg-query":
            return SimpleNamespace(returncode=0, stdout=b"install ok installed", stderr=b"")
        return SimpleNamespace(returncode=0, stdout=b"", stderr=b"")

    monkeypatch.setattr(cloud, "_ssh", ssh)
    cloud._check_cloud_init(record, root=tmp_path)
    assert record["cloud_init_override"]["verified"].startswith("obsolete libncursesw5-dev")
    assert any("bootstrap-ready" in " ".join(args) for args in calls)

    record["cloud_init_override"]["verified"] = None
    monkeypatch.setattr(cloud, "_ssh", lambda *_args, **_kwargs:
                        SimpleNamespace(returncode=1, stdout=b"unrelated cloud-init failure", stderr=b""))
    with pytest.raises(RuntimeError, match="does not match the observed package failure"):
        cloud._check_cloud_init(record, root=tmp_path)


def test_cloud_init_failure_stops_without_job_scoped_approval(monkeypatch, tmp_path):
    from types import SimpleNamespace
    record = {"job_id": "abcdef012345"}
    monkeypatch.setattr(cloud, "_ssh", lambda *_args, **_kwargs:
                        SimpleNamespace(returncode=1, stdout=b"libncursesw5-dev failed", stderr=b""))
    with pytest.raises(RuntimeError, match="did not finish successfully"):
        cloud._check_cloud_init(record, root=tmp_path)


def test_linux_bootstrap_populates_precreated_virtualenv_directory(tmp_path, monkeypatch):
    import sys
    from scripts.bootstrap_linux import ensure_venv

    old_bin = tmp_path / ".venv" / "bin"
    (old_bin).mkdir(parents=True)
    (old_bin / "python").write_text("old runtime")
    (tmp_path / ".venv" / "lib").mkdir()
    original_access = __import__("os").access
    monkeypatch.setattr("scripts.bootstrap_linux.os.access",
                        lambda path, mode: False if Path(path) in {
                            old_bin, tmp_path / ".venv" / "lib"} else original_access(path, mode))
    venv = ensure_venv(tmp_path, Path(sys.executable), {"PATH": "/usr/bin:/bin"})
    assert (venv / "bin/python").is_file()
    assert list(venv.glob(".portlab-old-bin-*"))


def test_linux_bootstrap_renames_root_owned_cache_directory(tmp_path, monkeypatch):
    import os
    from scripts.bootstrap_linux import ensure_writable_directory

    path = tmp_path / ".toolchain" / "cargo"
    path.mkdir(parents=True)
    (path / "old-cache").write_text("keep for inspection")
    original_access = os.access
    monkeypatch.setattr("scripts.bootstrap_linux.os.access",
                        lambda candidate, mode: False if Path(candidate) == path else original_access(candidate, mode))
    ensure_writable_directory(path)
    assert path.is_dir() and not list(path.iterdir())
    assert list(path.parent.glob("cargo.portlab-old-*"))


def test_cloud_installer_makes_existing_runtime_contents_user_writable(tmp_path):
    import os
    from scripts.portlab_cloud_init import set_runtime_ownership

    runtime = tmp_path / ".toolchain" / "cargo" / "bin"
    runtime.mkdir(parents=True)
    binary = runtime / "cargo"
    binary.write_text("tool")
    set_runtime_ownership(tmp_path, os.getuid(), os.getgid())
    assert binary.stat().st_uid == os.getuid()
    assert runtime.stat().st_uid == os.getuid()


def test_project_profiler_creates_declared_runs_read_root(tmp_path, monkeypatch):
    from types import SimpleNamespace
    import harness.project_analysis as analysis

    for name in ("reference", "candidate"):
        (tmp_path / name / "src").mkdir(parents=True)
    captured = {}

    class Sandbox:
        env = {}

        def preflight(self):
            pass

    def sandbox_for(_root, readable, *_args):
        captured["readable"] = readable
        return Sandbox()

    monkeypatch.setattr(analysis, "sandbox_for", sandbox_for)
    spec = SimpleNamespace(id="demo-1234567890", root=str(tmp_path), reference="reference",
                           candidate="candidate", import_root="src")
    analysis.ProjectProfiler(spec)
    assert (tmp_path / "runs").is_dir()
    assert tmp_path / "runs" in captured["readable"]


def test_resume_retries_missing_guide_download_for_a_blocked_job(monkeypatch, tmp_path):
    job_id = "abcdef012345"
    job = cloud._job_root(job_id, tmp_path)
    job.mkdir(parents=True)
    record = {"schema_version": 1, "job_id": job_id, "status": "blocked",
              "project_id": "segno-1234567890", "droplet_id": 23, "ip_address": "192.0.2.2"}
    cloud._atomic_json(job / "job.json", record)
    calls = []
    monkeypatch.setattr(cloud, "_provision", lambda path, *_args, **_kwargs: calls.append(path) or record)
    assert cloud.resume(job_id, client=FakeCloud(), root=tmp_path) is record
    assert calls == [job]


def test_resume_retries_corrupt_partial_guide_download(monkeypatch, tmp_path):
    job_id = "abcdef012345"
    job = cloud._job_root(job_id, tmp_path)
    job.mkdir(parents=True)
    (job / "OPTIMIZING.md").write_text("truncated download")
    record = {"schema_version": 1, "job_id": job_id, "status": "awaiting_guide",
              "project_id": "segno-1234567890", "guide_hash": "a" * 64,
              "droplet_id": 23, "ip_address": "192.0.2.2"}
    cloud._atomic_json(job / "job.json", record)
    calls = []
    monkeypatch.setattr(cloud, "_provision", lambda path, *_args, **_kwargs: calls.append(path) or record)

    assert cloud.resume(job_id, client=FakeCloud(), root=tmp_path) is record
    assert calls == [job]


def _resume_job(tmp_path, *, status="guide_approved", approval=None):
    job_id = "abcdef012345"
    job = cloud._job_root(job_id, tmp_path)
    job.mkdir(parents=True)
    guide = b"approved guide contents"
    guide_hash = hashlib.sha256(guide).hexdigest()
    source_hash = "a" * 64
    record = {"schema_version": 1, "job_id": job_id, "status": status,
              "ip_address": "192.0.2.2", "droplet_id": 23, "live_requested": True,
              "project_id": "segno-1234567890", "run_id": "123456789abc",
              "source_hash": source_hash, "guide_hash": guide_hash}
    (job / "OPTIMIZING.md").write_bytes(guide)
    cloud._atomic_json(job / "job.json", record)
    if approval is not None:
        cloud._atomic_json(job / "guide-approval.json", approval(
            {"guide_hash": guide_hash, "source_hash": source_hash,
             "project_id": record["project_id"], "reviewer": "reviewer"}))
    return job_id, job, record


def test_live_resume_refuses_a_finished_no_speedup_job(monkeypatch, tmp_path):
    job_id, _job, _record = _resume_job(tmp_path, status="no_worthwhile_hotspot")
    monkeypatch.setattr(cloud, "_ssh",
                        lambda *_args, **_kwargs: pytest.fail("resumed a finished search"))

    with pytest.raises(ValueError, match="already finished"):
        cloud.resume(job_id, live=True, client=FakeCloud(), root=tmp_path)


def test_live_resume_refuses_to_start_without_guide_approval(monkeypatch, tmp_path):
    job_id, _job, _record = _resume_job(tmp_path, status="awaiting_guide")
    monkeypatch.setattr(cloud, "_read_deepseek_key",
                        lambda *_args, **_kwargs: pytest.fail("read key before approval"))
    monkeypatch.setattr(cloud, "_ssh",
                        lambda *_args, **_kwargs: pytest.fail("launched worker before approval"))

    with pytest.raises(ValueError, match="not approved for execution"):
        cloud.resume(job_id, live=True, client=FakeCloud(), root=tmp_path)


def test_live_resume_rejects_approval_for_a_different_guide(monkeypatch, tmp_path):
    job_id, _job, record = _resume_job(tmp_path, approval=lambda value: {
        **value, "guide_hash": "b" * 64})
    monkeypatch.setattr(cloud, "_read_deepseek_key",
                        lambda *_args, **_kwargs: pytest.fail("read key before approval check"))
    monkeypatch.setattr(cloud, "_ssh",
                        lambda *_args, **_kwargs: pytest.fail("launched with mismatched approval"))

    with pytest.raises(ValueError, match="approve this exact cloud guide"):
        cloud.resume(job_id, live=True, client=FakeCloud(), root=tmp_path)


def test_live_resume_delivers_key_only_over_ssh_stdin(monkeypatch, tmp_path):
    job_id, _job, _record = _resume_job(tmp_path, approval=lambda value: value)
    secret = "sk-test-controller-secret"
    observed = {}
    monkeypatch.setattr(cloud, "_read_deepseek_key", lambda *_args, **_kwargs: secret)
    monkeypatch.setattr(cloud, "_pin_host_key", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(cloud, "_transfer", lambda *args, **_kwargs: observed.setdefault("transfer", args))

    def ssh(_record, args, **kwargs):
        observed.update({"args": args, "input_data": kwargs.get("input_data")})
        return None

    monkeypatch.setattr(cloud, "_ssh", ssh)

    result = cloud.resume(job_id, live=True, client=FakeCloud(), root=tmp_path)

    assert result["status"] == "running"
    assert secret not in repr(observed["args"])
    assert observed["input_data"] == (secret + "\n").encode()


def test_live_resume_continues_blocked_collected_run(monkeypatch, tmp_path):
    job_id, _job, record = _resume_job(tmp_path, status="blocked", approval=lambda value: value)
    record["collection_status"] = "collected"
    cloud._atomic_json(cloud._job_root(job_id, tmp_path) / "job.json", record)
    monkeypatch.setattr(cloud, "_read_deepseek_key", lambda *_args, **_kwargs: "sk-test-key")
    monkeypatch.setattr(cloud, "_pin_host_key", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(cloud, "_transfer", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(cloud, "_ssh", lambda *_args, **_kwargs: None)

    result = cloud.resume(job_id, live=True, client=FakeCloud(), root=tmp_path)

    assert result["status"] == "running"
    assert result["collection_status"] == "stale"


def test_guide_file_match_rejects_symlinks_and_hash_mismatch(tmp_path):
    job_id = "abcdef012345"
    job = cloud._job_root(job_id, tmp_path)
    job.mkdir(parents=True)
    target = tmp_path / "guide-target.md"
    target.write_text("expected guide")
    record = {"job_id": job_id,
              "guide_hash": hashlib.sha256(target.read_bytes()).hexdigest()}
    guide = job / "OPTIMIZING.md"
    guide.write_text("partial")
    assert not cloud._guide_file_matches(record, tmp_path)
    guide.unlink()
    guide.symlink_to(target)
    assert not cloud._guide_file_matches(record, tmp_path)


def test_status_merge_preserves_fields_saved_while_ssh_poll_runs(monkeypatch, tmp_path):
    from types import SimpleNamespace

    job_id = "abcdef012345"
    job = cloud._job_root(job_id, tmp_path)
    job.mkdir(parents=True)
    record = {"schema_version": 1, "job_id": job_id, "status": "bootstrapped",
              "ip_address": "192.0.2.2", "droplet_id": 23}
    cloud._atomic_json(job / "job.json", record)

    def ssh(_record, _args, **_kwargs):
        latest = cloud.load_job(job_id, tmp_path)
        latest.update({"project_id": "segno-1234567890", "run_id": "123456789abc",
                       "source_hash": "a" * 64, "status": "awaiting_guide"})
        cloud._atomic_json(job / "job.json", latest)
        return SimpleNamespace(stdout=b'{"state":"created"}')

    monkeypatch.setattr(cloud, "_ssh", ssh)

    result = cloud.status(job_id, root=tmp_path)

    assert result["status"] == "awaiting_guide"
    assert result["project_id"] == "segno-1234567890"
    assert result["run_id"] == "123456789abc"
    assert result["source_hash"] == "a" * 64
    assert result["remote_status"]["state"] == "created"


def test_status_normalizes_terminal_workflow_failure(monkeypatch, tmp_path):
    from types import SimpleNamespace

    job_id = "abcdef012345"
    job = cloud._job_root(job_id, tmp_path)
    job.mkdir(parents=True)
    cloud._atomic_json(job / "job.json", {
        "schema_version": 1, "job_id": job_id, "status": "running",
        "ip_address": "192.0.2.2", "droplet_id": 23,
    })
    monkeypatch.setattr(cloud, "_ssh", lambda *_args, **_kwargs:
                        SimpleNamespace(stdout=b'{"state":"writer_failed"}'))

    result = cloud.status(job_id, root=tmp_path)

    assert result["status"] == "failed"
    assert result["workflow_status"] == "writer_failed"
    assert result["remote_status"]["state"] == "writer_failed"


def test_status_normalizes_interrupted_run(monkeypatch, tmp_path):
    from types import SimpleNamespace

    job_id = "abcdef012345"
    job = cloud._job_root(job_id, tmp_path)
    job.mkdir(parents=True)
    cloud._atomic_json(job / "job.json", {
        "schema_version": 1, "job_id": job_id, "status": "running",
        "ip_address": "192.0.2.2", "droplet_id": 23,
    })
    monkeypatch.setattr(cloud, "_ssh", lambda *_args, **_kwargs:
                        SimpleNamespace(stdout=b'{"state":"interrupted"}'))

    result = cloud.status(job_id, root=tmp_path)

    assert result["status"] == "interrupted"
    assert result["workflow_status"] == "interrupted"
    assert result["remote_status"]["state"] == "interrupted"


def test_status_keeps_the_remote_exception_tail(monkeypatch, tmp_path):
    job_id = "abcdef012345"
    job = cloud._job_root(job_id, tmp_path)
    job.mkdir(parents=True)
    cloud._atomic_json(job / "job.json", {
        "schema_version": 1, "job_id": job_id, "status": "bootstrapped",
        "ip_address": "192.0.2.2", "droplet_id": 23,
    })
    detail = ("x" * 600) + "FileNotFoundError: [Errno 2] No such file or directory: remote-job.json"

    def ssh(*_args, **_kwargs):
        raise RuntimeError(detail)

    monkeypatch.setattr(cloud, "_ssh", ssh)

    result = cloud.status(job_id, root=tmp_path)

    assert result["status"] == "bootstrapped"
    assert result["remote_status_error"].endswith(
        "FileNotFoundError: [Errno 2] No such file or directory: remote-job.json")
    assert len(result["remote_status_error"]) <= 500


def test_preparing_poll_does_not_change_the_local_job(monkeypatch, tmp_path):
    from types import SimpleNamespace

    job_id = "abcdef012345"
    job = cloud._job_root(job_id, tmp_path)
    job.mkdir(parents=True)
    cloud._atomic_json(job / "job.json", {
        "schema_version": 1, "job_id": job_id, "status": "awaiting_guide",
        "ip_address": "192.0.2.2", "run_id": "123456789abc",
    })
    monkeypatch.setattr(cloud, "_ssh", lambda *_args, **_kwargs:
                        SimpleNamespace(stdout=b'{"ready": false, "state": "preparing"}'))

    result = cloud.status(job_id, root=tmp_path)

    assert result["status"] == "awaiting_guide"
    assert result["run_id"] == "123456789abc"
    assert result["remote_status"]["state"] == "preparing"


def test_approve_guide_reloads_the_job_inside_the_lock(monkeypatch, tmp_path):
    from contextlib import contextmanager

    job_id = "abcdef012345"
    job = cloud._job_root(job_id, tmp_path)
    job.mkdir(parents=True)
    guide = job / "OPTIMIZING.md"
    guide.write_text("guide\n")
    digest = hashlib.sha256(guide.read_bytes()).hexdigest()
    cloud._atomic_json(job / "job.json", {
        "schema_version": 1, "job_id": job_id, "status": "awaiting_guide",
        "guide_hash": digest, "source_hash": "a" * 64, "project_id": "sqlparse-test",
        "project": {}, "worker_config_hash": None,
    })
    real_lock = cloud._local_lock

    @contextmanager
    def lock(*args, **kwargs):
        latest = cloud.load_job(job_id, tmp_path)
        latest["droplet_status"] = "active"
        cloud._atomic_json(job / "job.json", latest)
        with real_lock(*args, **kwargs):
            yield

    monkeypatch.setattr(cloud, "_local_lock", lock)

    result = cloud.approve_guide(job_id, "portlab", root=tmp_path)

    assert result["status"] == "guide_approved"
    assert result["droplet_status"] == "active"
    assert result["approval"]["project_id"] == "sqlparse-test"
    saved = cloud.load_job(job_id, tmp_path)
    assert saved["status"] == "guide_approved"
    assert saved["droplet_status"] == "active"


def test_overlapping_atomic_json_writes_publish_their_own_bytes(monkeypatch, tmp_path):
    import os
    import threading

    path = tmp_path / "job.json"
    entered = threading.Event()
    release = threading.Event()
    real_replace = os.replace
    calls = {"n": 0}

    def replace(src, dst):
        calls["n"] += 1
        if calls["n"] == 1:
            entered.set()
            assert release.wait(2)
        real_replace(src, dst)

    monkeypatch.setattr(cloud.os, "replace", replace)
    errors = []

    def first():
        try:
            cloud._atomic_json(path, {"n": 1})
        except Exception as error:
            errors.append(error)

    thread = threading.Thread(target=first)
    thread.start()
    assert entered.wait(2)
    cloud._atomic_json(path, {"n": 2})
    release.set()
    thread.join(2)
    assert not thread.is_alive()
    assert errors == []
    assert json.loads(path.read_text()) == {"n": 1}
    assert [item.name for item in tmp_path.iterdir()] == ["job.json"]


def test_remote_guide_staging_is_repeatable(monkeypatch, tmp_path):
    from types import SimpleNamespace
    import harness.projects as projects
    import harness.portlab_remote as remote

    project_root = tmp_path / "project"
    project_root.mkdir()
    (project_root / "OPTIMIZING.md").write_text("review exact guide")
    monkeypatch.setattr(projects, "load_project", lambda *_args, **_kwargs:
                        SimpleNamespace(root=str(project_root), guide="OPTIMIZING.md"))
    job = tmp_path / "job"
    job.mkdir()
    for _ in range(2):
        remote._stage_guide(job, "demo-1234567890")
    assert (job / "OPTIMIZING.md").read_text() == "review exact guide"


def test_blocked_intake_can_be_collected_without_a_run_id(monkeypatch, tmp_path):
    import subprocess
    from types import SimpleNamespace
    import harness.projects as projects
    import harness.portlab_remote as remote

    project_root = tmp_path / "project"
    project_root.mkdir()
    (project_root / "runs/bundle").mkdir(parents=True)
    (project_root / "runs/bundle/reference-profile.json").write_text("{}")
    (project_root / "OPTIMIZING.md").write_text("guide")
    (project_root / "project.json").write_text("{}")
    (project_root / "source-lock.json").write_text("{}")
    subprocess.run(["git", "init", "-b", "main"], cwd=project_root, check=True,
                   capture_output=True)
    (project_root / "tracked.txt").write_text("pinned")
    subprocess.run(["git", "add", "tracked.txt"], cwd=project_root, check=True,
                   capture_output=True)
    subprocess.run(["git", "-c", "user.name=PortLab", "-c", "user.email=portlab@localhost",
                    "commit", "-m", "pinned"], cwd=project_root, check=True, capture_output=True)
    project = SimpleNamespace(id="demo-1234567890", root=str(project_root), guide="OPTIMIZING.md",
                              metadata=lambda: {"id": "demo-1234567890"})
    monkeypatch.setattr(projects, "load_project", lambda *_args, **_kwargs: project)
    job = tmp_path / "job"
    job.mkdir()
    (job / "remote-job.json").write_text(json.dumps({"project_id": project.id,
        "run_id": None, "state": "blocked"}))
    monkeypatch.setattr(remote, "_job", lambda _job_id: job)
    monkeypatch.setattr(remote, "ROOT", tmp_path)
    result = remote._collect("abcdef012345")
    assert result["run_id"] is None
    assert result["state"] == "blocked"
    assert result["files"]["project-evidence/reference-profile.json"]
    assert (job / "artifacts.tar.gz").is_file()


def test_source_bundle_is_hashed_and_excludes_runtime_secrets(tmp_path):
    source = tmp_path / "repo"
    (source / "harness").mkdir(parents=True)
    (source / "scripts").mkdir()
    (source / "harness/cli.py").write_text("print('safe')\n")
    (source / "scripts/bootstrap_linux.py").write_text("print('safe')\n")
    workflow_modules = ("project_writer", "project_checks", "project_profiling",
                        "project_review", "project_run_state")
    for module in workflow_modules:
        module_path = Path(cloud.__file__).with_name(module + ".py")
        (source / "harness" / module_path.name).write_bytes(module_path.read_bytes())
    (source / "runs/cloud").mkdir(parents=True)
    (source / "runs/cloud/private.py").write_text("secret")
    (source / ".env").write_text("DEEPSEEK_API_KEY=do-not-copy")
    support = source / "harness/test_support"
    support.mkdir()
    for filename in ("construct-2.10.70-tests.tar.gz", "toml-0.10.2-corpus.tar.gz",
                     "jmespath-1.1.0-tests.tar.gz", "unapproved.tar.gz"):
        (support / filename).write_bytes(b"offline support fixture")
    archive = tmp_path / "source.tar.gz"
    manifest = cloud.create_source_bundle(archive, source)
    assert hashlib.sha256(archive.read_bytes()).hexdigest() == manifest["bundle_sha256"]
    with __import__("tarfile").open(archive, "r:gz") as bundle:
        names = bundle.getnames()
    assert "portlab/harness/cli.py" in names
    assert "portlab/scripts/bootstrap_linux.py" in names
    assert "portlab/harness/test_support/jmespath-1.1.0-tests.tar.gz" in names
    assert "portlab/harness/test_support/toml-0.10.2-corpus.tar.gz" in names
    assert not any("unapproved.tar.gz" in name for name in names)
    for module in workflow_modules:
        relative = "harness/" + module + ".py"
        assert "portlab/" + relative in names
        assert manifest["files"][relative] == hashlib.sha256(
            (source / relative).read_bytes()).hexdigest()
    assert all("runs/" not in name and ".env" not in name for name in names)
    assert all("private" not in name for name in names)


def test_cloud_provider_reuses_named_resources_and_records_bootstrap(monkeypatch, tmp_path):
    import harness.cloud as module

    def keygen(job, prefix):
        private = job / "id_ed25519"
        private.write_text("private")
        private.with_suffix(".pub").write_text("ssh-ed25519 AAAA fake-key")
        return private, "ssh-ed25519 AAAA fake-key"

    monkeypatch.setattr(module, "_new_key", keygen)
    fake = FakeCloud()
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    (scripts / "portlab_cloud_init.py").write_text("print('init')\n")
    (scripts / "portlab_start.py").write_text("print('start')\n")
    (scripts / "portlab_controller.py").write_text("print('controller')\n")
    job_id = "abcdef012345"
    job = cloud._job_root(job_id, tmp_path)
    job.mkdir(parents=True)
    record = {"schema_version": 1, "job_id": job_id, "status": "created",
        "region": "tor1", "size": "s-4vcpu-8gb", "image": "ubuntu-24-04-x64",
        "ssh_key_id": None, "droplet_id": None}
    cloud._atomic_json(job / "job.json", record)
    cloud._ensure_resources(fake, record, tmp_path)
    assert record["ssh_key_id"] == 17
    assert record["droplet_id"] == 23
    assert record["ip_address"] == "192.0.2.2"
    assert fake.droplets[0]["user_data"].startswith("#cloud-config\n")
    # A retry uses the saved IDs and does not register a second key or droplet.
    cloud._ensure_resources(fake, record, tmp_path)
    assert len(fake.keys) == 1
    assert len(fake.droplets) == 1


def test_provision_timeout_reconciles_the_named_droplet(monkeypatch, tmp_path):
    import harness.cloud as module

    def keygen(job, prefix):
        private = job / "id_ed25519"
        private.write_text("private")
        private.with_suffix(".pub").write_text("ssh-ed25519 AAAA fake-key")
        return private, "ssh-ed25519 AAAA fake-key"

    class DelayedCloud(FakeCloud):
        def get_droplet(self, droplet_id):
            item = super().get_droplet(droplet_id)
            item["status"] = "new"
            return item

    monkeypatch.setattr(module, "_new_key", keygen)
    fake = DelayedCloud()
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    (scripts / "portlab_cloud_init.py").write_text("print('init')\n")
    (scripts / "portlab_start.py").write_text("print('start')\n")
    (scripts / "portlab_controller.py").write_text("print('controller')\n")
    job_id = "abcdef012345"
    job = cloud._job_root(job_id, tmp_path)
    job.mkdir(parents=True)
    record = {"schema_version": 1, "job_id": job_id, "status": "created",
        "region": "tor1", "size": "s-4vcpu-8gb", "image": "ubuntu-24-04-x64",
        "ssh_key_id": None, "droplet_id": None}
    cloud._atomic_json(job / "job.json", record)
    monkeypatch.setattr(module, "_wait_active", lambda *args, **kwargs:
                        (_ for _ in ()).throw(RuntimeError("droplet did not become active")))
    with pytest.raises(RuntimeError, match="did not become active"):
        cloud._ensure_resources(fake, record, tmp_path)
    assert record["droplet_id"] == 23
    fake.droplets[0]["status"] = "active"
    monkeypatch.setattr(module, "_wait_active", lambda api, state, root: state.update(ip_address="192.0.2.2"))
    cloud._ensure_resources(fake, record, tmp_path)
    assert len(fake.droplets) == 1


def test_interrupted_source_upload_resumes_without_reinstalling(monkeypatch, tmp_path):
    import harness.cloud as module

    (tmp_path / "harness").mkdir()
    (tmp_path / "scripts").mkdir()
    (tmp_path / "harness/cli.py").write_text("print('cli')\n")
    (tmp_path / "scripts/bootstrap_linux.py").write_text("print('bootstrap')\n")
    job_id = "abcdef012345"
    job = cloud._job_root(job_id, tmp_path)
    job.mkdir(parents=True)
    record = {"schema_version": 1, "job_id": job_id, "status": "droplet_created"}
    cloud._atomic_json(job / "job.json", record)
    transferred = []
    commands = []

    def transfer(state, local, remote, *, root):
        transferred.append(remote)
        if len(transferred) == 2:
            raise RuntimeError("connection dropped")

    monkeypatch.setattr(module, "_transfer", transfer)
    monkeypatch.setattr(module, "_ssh", lambda state, args, **kwargs: commands.append(args))
    with pytest.raises(RuntimeError, match="connection dropped"):
        cloud._source_transfer(record, tmp_path)
    assert record["status"] == "droplet_created"
    monkeypatch.setattr(module, "_transfer", lambda state, local, remote, *, root: transferred.append(remote))
    cloud._source_transfer(record, tmp_path)
    assert record["status"] == "bootstrapped"
    assert sum(len(command) > 3 and command[3] == "install" for command in commands) == 1
    assert sum(command[-1:] == ["bootstrap"] for command in commands) == 1


def test_local_run_rejects_an_existing_active_job(tmp_path):
    job_id = "abcdef012345"
    job = cloud._job_root(job_id, tmp_path)
    job.mkdir(parents=True)
    cloud._atomic_json(job / "job.json", {"schema_version": 1, "job_id": job_id,
        "status": "running", "region": "test-region", "size": "test-size", "image": "test-image"})
    with pytest.raises(RuntimeError, match="already active"):
        cloud.run("demo", client=FakeCloud(), root=tmp_path)


def test_cloud_intake_rejects_ambiguous_test_profiles_before_provision(monkeypatch, tmp_path):
    monkeypatch.setattr(cloud.platform, "system", lambda: "Linux")
    from types import SimpleNamespace
    from harness import projects

    monkeypatch.setattr(cloud.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(projects, "prepare_project", lambda *_args, **_kwargs:
        SimpleNamespace(name="demo", version="1.0", contract={
            "dependencies": {"selection_required": True,
                             "test_profiles": {"optional-dependencies:dev": [],
                                               "tox:test": []}},
            "tests": {"files": ["tests/test_api.py"]}}))
    provider = FakeCloud()
    with pytest.raises(ValueError, match="before provisioning.*--test-profile"):
        cloud.run("demo", client=provider, root=tmp_path)
    assert provider.keys == []
    assert provider.droplets == []
    assert not list((tmp_path / "runs/cloud").glob("*/job.json"))


def test_provider_failure_reports_the_saved_job_id_for_resume(monkeypatch, tmp_path):
    monkeypatch.setattr(cloud.platform, "system", lambda: "Linux")
    monkeypatch.setattr(cloud.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(cloud.secrets, "token_hex", lambda _n: "abcdef012345")
    monkeypatch.setattr(cloud, "_preflight_intake", lambda *_args, **_kwargs:
                        {"distribution": "demo", "version": "1.0",
                         "selected_test_profile": None, "test_count": 1})
    monkeypatch.setattr(cloud, "_provision", lambda *_args, **_kwargs:
                        (_ for _ in ()).throw(RuntimeError("provider denied request")))
    with pytest.raises(RuntimeError, match="cloud job abcdef012345 is saved and can be resumed"):
        cloud.run("demo", client=FakeCloud(), root=tmp_path)
    record = cloud.load_job("abcdef012345", tmp_path)
    assert record["status"] == "created"


def test_collected_archive_must_match_file_manifest(tmp_path):
    payload = b"verified evidence"
    source = tmp_path / "evidence.txt"
    source.write_bytes(payload)
    bundle, _base, _accepted = _project_bundle(tmp_path)
    report = tmp_path / "report.json"
    report.write_text(json.dumps({"state": "completed", "project_results": []}))
    archive_path = tmp_path / "evidence.tar.gz"
    with tarfile.open(archive_path, "w:gz") as archive:
        archive.add(source, arcname="evidence.txt")
        archive.add(bundle, arcname="project.bundle")
        archive.add(report, arcname="report.json")
    files = {"evidence.txt": hashlib.sha256(payload).hexdigest(),
             "project.bundle": hashlib.sha256(bundle.read_bytes()).hexdigest(),
             "report.json": hashlib.sha256(report.read_bytes()).hexdigest()}
    manifest = {"state": "completed", "files": files,
                "archive_sha256": hashlib.sha256(archive_path.read_bytes()).hexdigest()}
    destination = tmp_path / "collected"
    cloud._verify_and_extract(archive_path, manifest, destination)
    assert (destination / "evidence.txt").read_bytes() == payload
    manifest["files"]["evidence.txt"] = "0" * 64
    with pytest.raises(ValueError, match="file hash"):
        cloud._verify_and_extract(archive_path, manifest, destination)


def test_collected_manifest_is_bound_to_the_local_job_project_and_run():
    expected = {"job_id": "abcdef012345", "project_id": "demo-1234567890",
                "run_id": "123456789abc"}
    manifest = {"schema_version": 1, **expected, "files": {"report.json": "0" * 64}}
    assert cloud._verify_artifact_identity(manifest, expected) is None
    manifest["project_id"] = "other-1234567890"
    with pytest.raises(ValueError, match="project_id does not match"):
        cloud._verify_artifact_identity(manifest, expected)


def test_collection_rejects_another_jobs_manifest_before_cleanup(monkeypatch, tmp_path):
    job_id = "abcdef012345"
    job = cloud._job_root(job_id, tmp_path)
    job.mkdir(parents=True)
    record = {"schema_version": 1, "job_id": job_id, "status": "running",
              "droplet_id": 23, "ssh_key_id": 17, "project_id": "demo-1234567890",
              "source_hash": "a" * 64, "guide_hash": "b" * 64,
              "run_id": "123456789abc", "ip_address": "192.0.2.2"}
    cloud._atomic_json(job / "job.json", record)
    (job / "known_hosts").write_text("192.0.2.2 ssh-ed25519 AAAA\n")
    responses = [
        subprocess.CompletedProcess([], 0, stdout=b'{"state":"accepted"}', stderr=b""),
        subprocess.CompletedProcess([], 0, stdout=json.dumps({"schema_version": 1,
            "job_id": "ffffffffffff", "project_id": record["project_id"],
            "run_id": record["run_id"], "state": "accepted",
            "files": {"report.json": "0" * 64}}).encode(), stderr=b""),
    ]
    calls = []
    monkeypatch.setattr(cloud, "_ssh", lambda *_args, **_kwargs: calls.append(1) or responses.pop(0))
    provider = FakeCloud()
    with pytest.raises(ValueError, match="job_id does not match"):
        cloud._collect_locked(job_id, client=provider, root=tmp_path)
    assert calls == [1, 1]
    assert provider.deleted_droplets == []
    assert provider.deleted_keys == []
    assert cloud.load_job(job_id, tmp_path)["status"] == "running"


def test_accepted_collection_with_corrupt_git_bundle_retains_droplet(monkeypatch, tmp_path):
    job_id, project_id, run_id = "abcdef012345", "demo-1234567890", "123456789abc"
    source_hash, guide_hash = "a" * 64, "b" * 64
    job = cloud._job_root(job_id, tmp_path)
    job.mkdir(parents=True)
    record = {"schema_version": 1, "job_id": job_id, "status": "running",
              "droplet_id": 23, "ssh_key_id": 17, "project_id": project_id,
              "source_hash": source_hash, "guide_hash": guide_hash,
              "run_id": run_id, "ip_address": "192.0.2.2"}
    cloud._atomic_json(job / "job.json", record)
    (job / "known_hosts").write_text("192.0.2.2 ssh-ed25519 AAAA\n")
    report = json.dumps({"state": "accepted", "project": {"id": project_id,
        "source_hash": source_hash, "guide_hash": guide_hash},
        "run": {"id": run_id, "state": "accepted"}, "project_results": []}).encode()
    corrupt_bundle = b"not a Git bundle"
    archive_path = tmp_path / "remote-artifacts.tar.gz"
    with tarfile.open(archive_path, "w:gz") as archive:
        for name, data in (("report.json", report), ("project.bundle", corrupt_bundle)):
            member = tarfile.TarInfo(name)
            member.size = len(data)
            import io
            archive.addfile(member, io.BytesIO(data))
    manifest = {"schema_version": 1, "job_id": job_id, "project_id": project_id,
        "run_id": run_id, "state": "accepted", "archive_sha256": hashlib.sha256(
            archive_path.read_bytes()).hexdigest(), "files": {
                "report.json": hashlib.sha256(report).hexdigest(),
                "project.bundle": hashlib.sha256(corrupt_bundle).hexdigest()}}
    responses = [
        subprocess.CompletedProcess([], 0, stdout=json.dumps({"state": "accepted"}).encode(), stderr=b""),
        subprocess.CompletedProcess([], 0, stdout=json.dumps(manifest).encode(), stderr=b""),
    ]
    monkeypatch.setattr(cloud, "_ssh", lambda *_args, **_kwargs: responses.pop(0))
    real_run = subprocess.run

    def copy_scp(argv, **kwargs):
        if argv[0] == "scp":
            import shutil
            shutil.copyfile(archive_path, argv[-1])
            return subprocess.CompletedProcess(argv, 0, stdout=b"", stderr=b"")
        return real_run(argv, **kwargs)

    monkeypatch.setattr(cloud.subprocess, "run", copy_scp)
    provider = FakeCloud()
    with pytest.raises(ValueError, match="project bundle could not be fetched"):
        cloud._collect_locked(job_id, client=provider, root=tmp_path)
    assert provider.deleted_droplets == []
    assert provider.deleted_keys == []
    assert cloud.load_job(job_id, tmp_path)["status"] == "running"


@pytest.mark.parametrize("outcome", ["completed", "interrupted", "accepted", "accepted-wrong-wheel"])
def test_completed_collection_verifies_artifacts_then_cleans_up(monkeypatch, tmp_path, outcome):
    job_id, project_id, run_id = "abcdef012345", "demo-1234567890", "123456789abc"
    source_hash, guide_hash = "a" * 64, "b" * 64
    job = cloud._job_root(job_id, tmp_path)
    job.mkdir(parents=True)
    record = {"schema_version": 1, "job_id": job_id, "status": "running",
              "droplet_id": 23, "ssh_key_id": 17, "project_id": project_id,
              "source_hash": source_hash, "guide_hash": guide_hash,
              "run_id": run_id, "ip_address": "192.0.2.2"}
    cloud._atomic_json(job / "job.json", record)
    (job / "known_hosts").write_text("192.0.2.2 ssh-ed25519 AAAA\n")
    (job / "id_ed25519").write_text("private key")
    (job / "id_ed25519.pub").write_text("public key")
    bundle, base, accepted = _project_bundle(tmp_path)
    state = outcome if outcome in {"completed", "interrupted"} else "accepted"
    wheel_name = "wheels/demo-1-cp312-cp312-linux_x86_64.whl"
    wheel_data = b"assembled final distribution"
    results = [] if state == "completed" else [{"payload": {
        "accepted_commit": accepted, "integration_base": base,
        "task": "/opt/portlab/runs/projects/demo/.tasks/project-worker-123456789abc",
        "verification": {"wheel": {"final_wheel": "/remote/final-wheelhouse/" + Path(wheel_name).name,
            "final_wheel_sha256": hashlib.sha256(wheel_data).hexdigest()}}}}]
    report = json.dumps({"state": state, "project": {"id": project_id,
        "source_hash": source_hash, "guide_hash": guide_hash},
        "run": {"id": run_id, "state": state}, "project_results": results}).encode()
    artifact_inputs = {"report.json": report, "project.bundle": bundle.read_bytes()}
    if state == "accepted":
        artifact_inputs[wheel_name] = (b"intermediate native wheel" if outcome == "accepted-wrong-wheel"
                                       else wheel_data)
    archive_path = tmp_path / "remote-artifacts.tar.gz"
    with tarfile.open(archive_path, "w:gz") as archive:
        import io
        for name, data in artifact_inputs.items():
            member = tarfile.TarInfo(name)
            member.size = len(data)
            archive.addfile(member, io.BytesIO(data))
    manifest = {"schema_version": 1, "job_id": job_id, "project_id": project_id,
        "run_id": run_id, "state": state, "archive_sha256": hashlib.sha256(
            archive_path.read_bytes()).hexdigest(), "files": {
                name: hashlib.sha256(data).hexdigest() for name, data in artifact_inputs.items()}}
    responses = [
        subprocess.CompletedProcess([], 0, stdout=json.dumps({"state": state}).encode(), stderr=b""),
        subprocess.CompletedProcess([], 0, stdout=json.dumps(manifest).encode(), stderr=b""),
    ]
    monkeypatch.setattr(cloud, "_ssh", lambda *_args, **_kwargs: responses.pop(0))
    real_run = subprocess.run

    def copy_scp(argv, **kwargs):
        if argv[0] == "scp":
            import shutil
            shutil.copyfile(archive_path, argv[-1])
            return subprocess.CompletedProcess(argv, 0, stdout=b"", stderr=b"")
        return real_run(argv, **kwargs)

    monkeypatch.setattr(cloud.subprocess, "run", copy_scp)
    provider = FakeCloud()
    if outcome == "accepted-wrong-wheel":
        with pytest.raises(ValueError, match="differs from the accepted final wheel"):
            cloud._collect_locked(job_id, client=provider, root=tmp_path)
        assert provider.deleted_droplets == []
        assert provider.deleted_keys == []
        assert (job / "id_ed25519").is_file()
        assert cloud.load_job(job_id, tmp_path)["status"] == "running"
        return
    result = cloud._collect_locked(job_id, client=provider, root=tmp_path)
    assert result["status"] == "destroyed"
    assert provider.deleted_droplets == [23]
    assert provider.deleted_keys == [17]
    assert (job / "collected/report.json").is_file()
    assert not (job / "id_ed25519").exists()


def test_collection_checks_delivered_wheel_against_acceptance_before_cleanup(tmp_path):
    final = tmp_path / "wheels/demo-1-cp312-cp312-linux_x86_64.whl"
    final.parent.mkdir()
    final.write_bytes(b"accepted assembled wheel")
    digest = hashlib.sha256(final.read_bytes()).hexdigest()
    (tmp_path / "report.json").write_text(json.dumps({"project_results": [{"payload": {
        "accepted_commit": "a" * 40, "verification": {"wheel": {
            "final_wheel": "/remote/final-wheelhouse/" + final.name,
            "final_wheel_sha256": digest}}}}]}))
    manifest = {"state": "accepted", "files": {"wheels/" + final.name: digest}}
    cloud._verify_accepted_wheel(tmp_path, manifest)

    final.write_bytes(b"intermediate extension wheel")
    manifest["files"]["wheels/" + final.name] = hashlib.sha256(final.read_bytes()).hexdigest()
    with pytest.raises(ValueError, match="differs from the accepted final wheel"):
        cloud._verify_accepted_wheel(tmp_path, manifest)


def test_accepted_collection_requires_squash_commit_and_checkpoint_history(tmp_path):
    bundle, base, accepted = _project_bundle(tmp_path)
    report = {"state": "accepted", "project": {"id": "demo-1234567890",
        "source_hash": "a" * 64, "guide_hash": "b" * 64},
              "run": {"id": "123456789abc", "state": "accepted"},
              "project_results": [{"payload": {
        "accepted_commit": accepted, "integration_base": base,
        "task": "/opt/portlab/runs/projects/demo/.tasks/project-worker-123456789abc"}}]}
    report_path = tmp_path / "report.json"
    report_path.write_text(json.dumps(report))
    manifest = {"state": "accepted", "run_id": "123456789abc"}
    expected = {"project_id": "demo-1234567890", "source_hash": "a" * 64,
                "guide_hash": "b" * 64}
    assert cloud._verify_git_history(tmp_path, manifest, expected=expected) is None
    report["project"]["source_hash"] = "0" * 64
    report_path.write_text(json.dumps(report))
    with pytest.raises(ValueError, match="pinned project, source, and guide"):
        cloud._verify_git_history(tmp_path, manifest, expected=expected)
    report["project"]["source_hash"] = expected["source_hash"]
    report["project_results"][0]["payload"]["accepted_commit"] = "0" * 40
    report_path.write_text(json.dumps(report))
    with pytest.raises(ValueError, match="squash commit or checkpoint branch"):
        cloud._verify_git_history(tmp_path, manifest, expected=expected)


def test_accepted_legacy_collection_is_bound_to_run_and_preserves_checkpoint_ref(tmp_path):
    bundle, _base, _accepted = _project_bundle(tmp_path)
    report = tmp_path / "report.json"
    report.write_text(json.dumps({"state": "accepted",
        "run": {"id": "123456789abc", "state": "accepted"}, "project_results": []}))
    manifest = {"state": "accepted", "run_id": "123456789abc"}
    assert cloud._verify_git_history(tmp_path, manifest) is None
    manifest["run_id"] = "aaaaaaaaaaaa"
    report_value = json.loads(report.read_text())
    report_value["run"]["id"] = manifest["run_id"]
    report.write_text(json.dumps(report_value))
    with pytest.raises(ValueError, match="checkpoint branch is missing"):
        cloud._verify_git_history(tmp_path, manifest)


def test_ssh_subprocess_receives_only_the_explicit_stdin_secret(monkeypatch, tmp_path):
    secret = "sk-cloud-canary"
    record = {"job_id": "abcdef012345", "ip_address": "192.0.2.2"}
    job = cloud._job_root(record["job_id"], tmp_path)
    job.mkdir(parents=True)
    (job / "id_ed25519").write_text("private")
    (job / "known_hosts").write_text("192.0.2.2 ssh-ed25519 AAAA\n")

    observed = {}

    def fake_run(argv, **kwargs):
        observed.update(argv=argv, **kwargs)
        return subprocess.CompletedProcess(argv, 0, stdout=b"ok", stderr=b"")

    monkeypatch.setattr(cloud.subprocess, "run", fake_run)
    result = cloud._ssh(record, ["fixed-command"], root=tmp_path,
                        input_data=(secret + "\n").encode())
    assert result.stdout == b"ok"
    assert observed["input"] == (secret + "\n").encode()
    assert secret not in " ".join(observed["argv"])
    assert secret not in observed["env"].values()


def test_job_lock_rejects_a_second_operation(tmp_path):
    with cloud._local_lock(tmp_path):
        with pytest.raises(RuntimeError, match="another cloud operation"):
            with cloud._local_lock(tmp_path):
                pass


def test_collected_blocked_job_keeps_cloud_slot_until_droplet_is_destroyed(tmp_path):
    job_id = "abcdef012345"
    job = cloud._job_root(job_id, tmp_path)
    job.mkdir(parents=True)
    cloud._atomic_json(job / "job.json", {"schema_version": 1, "job_id": job_id,
        "status": "blocked", "collection_status": "collected", "droplet_id": 23,
        "region": "tor1", "size": "s-4vcpu-8gb", "image": "ubuntu-24-04-x64"})

    assert [item["job_id"] for item in cloud._active_jobs(tmp_path)] == [job_id]

    cloud._atomic_json(job / "job.json", {"schema_version": 1, "job_id": job_id,
        "status": "destroyed", "collection_status": "collected", "droplet_id": 23,
        "region": "tor1", "size": "s-4vcpu-8gb", "image": "ubuntu-24-04-x64"})
    assert cloud._active_jobs(tmp_path) == []


def test_other_portlab_backends_do_not_occupy_the_cloud_worker_slot(tmp_path):
    job_id = "abcdef012345"
    job = cloud._job_root(job_id, tmp_path)
    job.mkdir(parents=True)
    cloud._atomic_json(job / "job.json", {"schema_version": 1, "job_id": job_id,
        "status": "cancelled", "target": "polyline", "backend": "persistent-v1",
        "role": "orchestrator"})

    assert cloud._active_jobs(tmp_path) == []


def test_destroy_deletes_only_job_resources_and_removes_local_ssh_key(tmp_path):
    fake = FakeCloud()
    job_id = "abcdef012345"
    job = cloud._job_root(job_id, tmp_path)
    job.mkdir(parents=True)
    record = {"schema_version": 1, "job_id": job_id, "status": "failed",
              "droplet_id": 23, "ssh_key_id": 17}
    cloud._atomic_json(job / "job.json", record)
    for name in ("id_ed25519", "id_ed25519.pub", "known_hosts"):
        (job / name).write_text("local credential")
    result = cloud.destroy(job_id, client=fake, root=tmp_path)
    assert result["status"] == "destroyed"
    assert fake.deleted_droplets == [23]
    assert fake.deleted_keys == [17]
    assert not any((job / name).exists() for name in ("id_ed25519", "id_ed25519.pub", "known_hosts"))


def test_destroy_failure_keeps_key_and_job_for_retry(tmp_path):
    class FailingDelete(FakeCloud):
        def droplet_delete(self, droplet_id):
            raise RuntimeError("provider unavailable")

    job_id = "abcdef012345"
    job = cloud._job_root(job_id, tmp_path)
    job.mkdir(parents=True)
    cloud._atomic_json(job / "job.json", {"schema_version": 1, "job_id": job_id,
        "status": "failed", "droplet_id": 23, "ssh_key_id": 17})
    (job / "id_ed25519").write_text("private")
    with pytest.raises(RuntimeError, match="provider unavailable"):
        cloud.destroy(job_id, client=FailingDelete(), root=tmp_path)
    assert cloud.load_job(job_id, tmp_path)["status"] == "failed"
    assert (job / "id_ed25519").is_file()


def test_init_hands_the_job_to_the_vm_controller(monkeypatch, tmp_path):
    calls = []
    record = {"job_id": "abcdef012345", "status": "controller_started", "target": "sqlparse",
              "vm_log": "runs/cloud/abcdef012345/vm.log"}
    monkeypatch.setattr(cloud, "require_verified_image", lambda *args, **kwargs: "777")
    monkeypatch.setattr(cloud, "resolve_test_profile", lambda *_args, **_kwargs: "metadata-extra:test")

    def run(*_args, **kwargs):
        calls.append(("run", kwargs.get("test_profile"), kwargs.get("controller")))
        assert kwargs["workflow"] == "cumulative-v1"
        return dict(record)

    monkeypatch.setattr(cloud, "run", run)
    monkeypatch.setattr(cloud, "follow", lambda *_args, **_kwargs: calls.append("follow") or dict(record, status="destroyed"))
    monkeypatch.setattr(cloud, "approve_guide", lambda *_args, **_kwargs: calls.append("approve"))
    monkeypatch.setattr(cloud, "resume", lambda *_args, **_kwargs: calls.append("resume"))
    monkeypatch.setattr(cloud, "collect", lambda *_args, **_kwargs: calls.append("collect"))
    monkeypatch.setattr(cloud, "destroy", lambda *_args, **_kwargs: calls.append("destroy"))

    result = cloud.init("sqlparse", root=tmp_path, sleep=lambda *_args: None)

    assert calls == [("run", "metadata-extra:test", True), "follow"]
    assert result["status"] == "destroyed"


def test_init_stops_following_without_deleting_the_droplet(monkeypatch, tmp_path):
    calls = []
    record = {"schema_version": 1, "job_id": "abcdef012345", "status": "controller_started",
              "target": "sqlparse"}
    job = cloud._job_root(record["job_id"], tmp_path)
    job.mkdir(parents=True)
    cloud._atomic_json(job / "job.json", record)
    monkeypatch.setattr(cloud, "require_verified_image", lambda *args, **kwargs: "777")
    monkeypatch.setattr(cloud, "resolve_test_profile", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(cloud, "run", lambda *_args, **_kwargs: dict(record))

    def stop(*_args, **_kwargs):
        calls.append("follow")
        raise KeyboardInterrupt

    monkeypatch.setattr(cloud, "follow", stop)
    monkeypatch.setattr(cloud, "destroy", lambda *_args, **_kwargs: calls.append("destroy"))

    result = cloud.init("sqlparse", root=tmp_path, sleep=lambda *_args: None)

    assert calls == ["follow"]
    assert result["status"] == "controller_started"


def test_init_deletes_the_droplet_when_handoff_is_interrupted(monkeypatch, tmp_path):
    calls = []
    failure = KeyboardInterrupt()
    failure.job_id = "abcdef012345"
    monkeypatch.setattr(cloud, "require_verified_image", lambda *args, **kwargs: "777")
    monkeypatch.setattr(cloud, "resolve_test_profile", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(cloud, "run", lambda *_args, **_kwargs: (_ for _ in ()).throw(failure))
    monkeypatch.setattr(cloud, "destroy", lambda *_args, **_kwargs: calls.append("destroy") or {"status": "destroyed"})

    with pytest.raises(KeyboardInterrupt):
        cloud.init("sqlparse", root=tmp_path, sleep=lambda *_args: None)
    assert calls == ["destroy"]


@pytest.mark.parametrize("ready_via_marker", [False, True])
def test_follow_picks_up_a_package_and_marks_a_deleted_droplet(monkeypatch, tmp_path, ready_via_marker):
    job_id = "abcdef012345"
    record = {"schema_version": 1, "job_id": job_id, "status": "controller_started",
              "ip_address": "192.0.2.10", "droplet_id": 23, "ssh_key_id": 17}
    job = cloud._job_root(job_id, tmp_path)
    job.mkdir(parents=True)
    cloud._atomic_json(job / "job.json", record)
    (job / "id_ed25519").write_text("private")
    calls = []

    def sync(active, root=tmp_path):
        if ready_via_marker:
            assert calls == ["pickup"]
        state = cloud._vm_log_state(job_id, root)
        state["package_ready"] = True
        cloud._save_vm_log_state(job_id, root, state)

    def pickup(active, root=tmp_path):
        calls.append("pickup")
        saved = cloud.load_job(job_id, root)
        saved["collection_status"] = "collected"
        cloud._atomic_json(job / "job.json", saved)
        return saved

    class Client:
        def get_droplet(self, droplet_id):
            raise RuntimeError(f"DigitalOcean API GET /droplets/{droplet_id} failed with HTTP 404")

        def key_delete(self, key_id):
            calls.append(("key", key_id))

    monkeypatch.setattr(cloud, "_sync_vm_activity", sync)
    monkeypatch.setattr(cloud, "_ssh", lambda *_args, **_kwargs:
                        subprocess.CompletedProcess([], 0 if ready_via_marker else 1, b"", b""))
    monkeypatch.setattr(cloud, "_pickup_artifacts", pickup)
    monkeypatch.setattr(cloud, "destroy", lambda *_args, **_kwargs: calls.append("destroy"))

    result = cloud.follow(job_id, client=Client(), root=tmp_path, sleep=lambda *_args: None)

    assert calls == ["pickup", ("key", 17)]
    assert result["status"] == "destroyed"
    assert not (job / "id_ed25519").exists()


def test_controller_start_sends_credentials_only_on_stdin(monkeypatch, tmp_path):
    from types import SimpleNamespace
    job_id = "abcdef012345"
    record = {"schema_version": 1, "job_id": job_id, "status": "source_uploaded",
              "ip_address": "192.0.2.10", "droplet_id": 23, "ssh_key_id": 17,
              "target": "sqlparse", "worker_config_hash": None}
    job = cloud._job_root(job_id, tmp_path)
    job.mkdir(parents=True)
    cloud._atomic_json(job / "job.json", record)
    seen = {}

    def transfer(_record, local_path, remote_path, root=tmp_path):
        seen["controller"] = json.loads(Path(local_path).read_text())
        seen["remote"] = remote_path

    def ssh(_record, args, root=tmp_path, input_data=None, timeout=60):
        seen["args"] = args
        seen["stdin"] = input_data
        assert b"dop_v1_secret" not in " ".join(args).encode()
        return SimpleNamespace(stdout=b"portlab-controller-" + job_id.encode(), stderr=b"")

    monkeypatch.setattr(cloud, "_transfer", transfer)
    monkeypatch.setattr(cloud, "_ssh", ssh)
    monkeypatch.setattr(cloud, "_read_deepseek_key", lambda root=tmp_path: "sk-test-secret")
    monkeypatch.delenv("DATABASE_URL", raising=False)

    updated = cloud._start_remote_controller(record, SimpleNamespace(token="dop_v1_secret"), root=tmp_path)

    assert seen["args"] == ["/usr/bin/sudo", "-n", "/usr/local/sbin/portlab-controller", "start", job_id]
    assert seen["stdin"] == b"sk-test-secret\ndop_v1_secret\n"
    assert seen["controller"] == {"job_id": job_id, "droplet_id": 23, "ssh_key_id": 17}
    assert "dop_v1_secret" not in json.dumps(seen["controller"])
    assert updated["status"] == "controller_started"


def test_controller_start_sends_database_url_only_on_stdin(monkeypatch, tmp_path):
    from types import SimpleNamespace
    job_id = "abcdef012345"
    record = {"schema_version": 1, "job_id": job_id, "status": "source_uploaded",
              "ip_address": "192.0.2.10", "droplet_id": 23, "ssh_key_id": 17,
              "target": "sqlparse", "worker_config_hash": None}
    job = cloud._job_root(job_id, tmp_path)
    job.mkdir(parents=True)
    cloud._atomic_json(job / "job.json", record)
    url = "postgresql://portlab:secret@db.example/portlab?sslmode=require"
    seen = {}

    def transfer(_record, local_path, remote_path, root=tmp_path):
        seen["controller"] = json.loads(Path(local_path).read_text())

    def ssh(_record, args, root=tmp_path, input_data=None, timeout=60):
        seen["stdin"] = input_data
        assert url.encode() not in " ".join(args).encode()
        return SimpleNamespace(stdout=b"portlab-controller-" + job_id.encode(), stderr=b"")

    monkeypatch.setattr(cloud, "_transfer", transfer)
    monkeypatch.setattr(cloud, "_ssh", ssh)
    monkeypatch.setattr(cloud, "_read_deepseek_key", lambda root=tmp_path: "sk-test-secret")
    monkeypatch.setenv("DATABASE_URL", url)

    cloud._start_remote_controller(record, SimpleNamespace(token="dop_v1_secret"), root=tmp_path)

    assert seen["stdin"] == b"sk-test-secret\ndop_v1_secret\n" + url.encode() + b"\n"
    assert seen["controller"] == {"job_id": job_id, "droplet_id": 23, "ssh_key_id": 17}
    assert "secret@db.example" not in json.dumps(seen["controller"])


def test_controller_start_rejects_a_malformed_database_url(monkeypatch, tmp_path):
    from types import SimpleNamespace
    job_id = "abcdef012345"
    record = {"schema_version": 1, "job_id": job_id, "status": "source_uploaded",
              "ip_address": "192.0.2.10", "droplet_id": 23, "ssh_key_id": 17,
              "target": "sqlparse", "worker_config_hash": None}
    job = cloud._job_root(job_id, tmp_path)
    job.mkdir(parents=True)
    cloud._atomic_json(job / "job.json", record)
    monkeypatch.setenv("DATABASE_URL", "mysql://not-postgres")
    monkeypatch.setattr(cloud, "_transfer", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(cloud, "_read_deepseek_key", lambda root=tmp_path: "sk-test-secret")
    monkeypatch.setattr(cloud, "_ssh", lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("ssh started")))

    with pytest.raises(ValueError, match="DATABASE_URL"):
        cloud._start_remote_controller(record, SimpleNamespace(token="dop_v1_secret"), root=tmp_path)


def test_cloud_wait_ignores_a_previous_failure_while_resumed_worker_is_running(monkeypatch, tmp_path):
    records = iter([
        {"status": "running", "workflow_status": "failed", "remote_status": {"state": "running"}},
        {"status": "failed", "workflow_status": "writer_failed"},
    ])
    monkeypatch.setattr(cloud, "status", lambda *_args, **_kwargs: next(records))
    monkeypatch.setattr(cloud, "_sync_vm_activity", lambda *_args, **_kwargs: None)
    sleeps = []

    result = cloud._wait_for_cloud_job("abcdef012345", root=tmp_path, sleep=sleeps.append)

    assert result["status"] == "failed"
    assert result["workflow_status"] == "writer_failed"
    assert sleeps == [cloud._VM_LOG_POLL_SECONDS]


def test_init_deletes_a_droplet_when_provisioning_fails(monkeypatch, tmp_path):
    calls = []
    failure = RuntimeError("cloud job abcdef012345 is saved and can be resumed: bootstrap failed")
    failure.job_id = "abcdef012345"
    monkeypatch.setattr(cloud, "require_verified_image", lambda *args, **kwargs: "777")
    monkeypatch.setattr(cloud, "resolve_test_profile", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(cloud, "run", lambda *_args, **_kwargs: (_ for _ in ()).throw(failure))
    monkeypatch.setattr(cloud, "destroy", lambda job_id, **_kwargs: calls.append(job_id) or {"status": "destroyed"})

    with pytest.raises(RuntimeError, match="bootstrap failed"):
        cloud.init("sqlparse", root=tmp_path, sleep=lambda *_args: None)
    assert calls == ["abcdef012345"]


def test_test_profile_preference_is_stable():
    assert cloud._prefer_test_profile(["tox:test", "optional-dependencies:dev", "metadata-extra:test"]) == "metadata-extra:test"
    assert cloud._prefer_test_profile(["tox:py312", "optional-dependencies:typing"]) == "optional-dependencies:typing"
    assert cloud._prefer_test_profile(["dependency-groups:dev", "dependency-groups:tests"]) == "dependency-groups:tests"
    assert cloud._prefer_test_profile(["dependency-groups:dev", "dependency-groups:testing"]) == "dependency-groups:testing"


def test_streaming_redactor_hides_a_credential_split_across_chunks():
    from harness.runtime import StreamingRedactor

    parts = []
    writer = StreamingRedactor(parts.append)
    writer.write(b"start sk-super")
    assert b"sk-" not in b"".join(parts)
    writer.write(b"secretvalue end\n")
    writer.flush()
    text = b"".join(parts).decode()
    assert "sk-supersecretvalue" not in text
    assert "[REDACTED]" in text
    assert "start " in text and "end" in text


def test_vm_activity_mirrors_command_output_and_redacts_credentials(monkeypatch, tmp_path, capsys):
    from harness.runtime import execute
    import sys

    monkeypatch.setenv("PORTLAB_VM_LOG", "1")
    execute([sys.executable, "-c",
             "print('sk-' + 'supersecretvalue' + ' hello-from-command')"], tmp_path,
            {"PATH": "/usr/bin:/bin", "PYTHONDONTWRITEBYTECODE": "1"})
    mirrored = capsys.readouterr().err
    assert "hello-from-command" in mirrored
    assert "sk-supersecretvalue" not in mirrored
    assert "[REDACTED]" in mirrored

    monkeypatch.delenv("PORTLAB_VM_LOG")
    activity = tmp_path / "job" / "activity.log"
    monkeypatch.setenv("PORTLAB_ACTIVITY_LOG", str(activity))
    execute([sys.executable, "-c", "print('sk-' + 'supersecretvalue' + ' from-activity')"], tmp_path,
            {"PATH": "/usr/bin:/bin", "PYTHONDONTWRITEBYTECODE": "1"})
    saved = activity.read_text()
    assert "from-activity" in saved
    assert "sk-supersecretvalue" not in saved
    assert "from-activity" not in capsys.readouterr().err

    monkeypatch.delenv("PORTLAB_ACTIVITY_LOG")
    execute([sys.executable, "-c", "print('quiet-command')"], tmp_path,
            {"PATH": "/usr/bin:/bin", "PYTHONDONTWRITEBYTECODE": "1"})
    assert "quiet-command" not in capsys.readouterr().err


def test_ssh_stream_appends_remote_output_and_hides_stdin_secret(monkeypatch, tmp_path):
    import io
    import os

    secret = "sk-cloud-canary-stdin"
    record = {"job_id": "abcdef012345", "ip_address": "192.0.2.2"}
    job = cloud._job_root(record["job_id"], tmp_path)
    job.mkdir(parents=True)
    (job / "id_ed25519").write_text("private")
    (job / "known_hosts").write_text("192.0.2.2 ssh-ed25519 AAAA\n")
    (job / "stream-vm-log").write_text("")
    read_fd, write_fd = os.pipe()
    os.write(write_fd, b"building wheel\nsk-supersecretvalue\n")
    os.close(write_fd)
    err_read, err_write = os.pipe()
    os.write(err_write, b"compile ok\n")
    os.close(err_write)

    class CapturingStdin(io.BytesIO):
        def close(self):
            self.snapshot = bytes(self.getbuffer())
            super().close()

    class Proc:
        def __init__(self):
            self.stdout = os.fdopen(read_fd, "rb")
            self.stderr = os.fdopen(err_read, "rb")
            self.stdin = CapturingStdin()
            self.returncode = None

        def poll(self):
            return self.returncode

        def wait(self, timeout=None):
            self.returncode = 0
            return 0

        def kill(self):
            self.returncode = -9

    holder = {}

    def fake_popen(argv, **kwargs):
        holder["argv"] = argv
        holder["proc"] = Proc()
        return holder["proc"]

    monkeypatch.setattr(cloud.subprocess, "Popen", fake_popen)
    result = cloud._ssh(record, ["fixed-command"], root=tmp_path,
                        input_data=(secret + "\n").encode())
    feed = (job / "vm.log").read_text()
    detail = (job / "vm-detail.log").read_text()
    assert result.stdout == b"building wheel\nsk-supersecretvalue\n"
    assert secret not in feed and secret not in detail
    assert "sk-supersecretvalue" not in feed and "sk-supersecretvalue" not in detail
    assert "[REDACTED]" in detail
    assert "building wheel" in detail and "compile ok" in detail
    assert "fixed-command" in feed
    assert secret not in " ".join(holder["argv"])
    assert holder["proc"].stdin.snapshot == (secret + "\n").encode()


def test_vm_log_refuses_a_symlink(tmp_path):
    job_id = "abcdef012345"
    job = cloud._job_root(job_id, tmp_path)
    job.mkdir(parents=True)
    outside = tmp_path / "outside.log"
    outside.write_text("existing")
    (job / "vm.log").symlink_to(outside)
    with pytest.raises(RuntimeError, match="symbolic link"):
        cloud._append_vm_log(job_id, tmp_path, "activity\n")
    assert outside.read_text() == "existing"


def test_sync_vm_activity_appends_new_lines_once(monkeypatch, tmp_path):
    job_id = "abcdef012345"
    job = cloud._job_root(job_id, tmp_path)
    job.mkdir(parents=True)
    record = {"job_id": job_id, "ip_address": "192.0.2.2"}
    cursor = "s=abc;i=2;b=def;m=1;t=2;x=1"
    payloads = [
        {"next_seq": 2, "cursor": cursor, "state": "running", "boot_read": True,
         "activity_offset": 24,
         "boot": "cloud-init started\nsk-supersecretvalue\n",
         "feed": ["2026-11-12T15:00:00Z phase research_review\n"],
         "detail": ("2026-11-12T15:00:00Z event {\"seq\": 2, \"kind\": \"project_phase\"}\n"
                    "2026-11-12T15:00:01Z journal compiling\n"
                    "building native module\n")},
        {"next_seq": 2, "cursor": cursor, "state": "running", "boot_read": True,
         "activity_offset": 24,
         "boot": "cloud-init started\n", "feed": [], "detail": ""},
    ]

    def ssh(_record, args, **kwargs):
        assert "logs" in args
        assert "status" not in args
        body = json.dumps(payloads.pop(0)).encode()
        return subprocess.CompletedProcess(args, 0, stdout=body, stderr=b"")

    monkeypatch.setattr(cloud, "_ssh", ssh)
    cloud._sync_vm_activity(record, root=tmp_path)
    cloud._sync_vm_activity(record, root=tmp_path)
    feed = (job / "vm.log").read_text()
    detail = (job / "vm-detail.log").read_text()
    assert feed.count("phase research_review") == 1
    assert "project_phase" not in feed
    assert detail.count("compiling") == 1
    assert detail.count("building native module") == 1
    assert detail.count("cloud-init started") == 1
    assert "sk-supersecretvalue" not in feed and "sk-supersecretvalue" not in detail
    assert "[REDACTED]" in detail
    assert "state remote running" in feed
    state = json.loads((job / "vm-log.state.json").read_text())
    assert state["after_seq"] == 2
    assert state["after_cursor"] == cursor
    assert state["activity_offset"] == 24
    assert state["boot_copied"] is True


def test_prebaked_cloud_config_skips_package_installation():
    user_data = cloud.cloud_config("ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAATEST key", prebaked=True)
    assert "package_update" not in user_data
    assert "bubblewrap" not in user_data
    assert "portlab-bootstrap" in user_data


def test_baked_marker_is_not_ready_until_this_boot_finishes():
    assert cloud.droplet_boot_ready(marker_exists=True, cloud_init_status="status: running") is False
    assert cloud.droplet_boot_ready(marker_exists=True, cloud_init_status="status: done") is True
    assert cloud.readiness_log_reason("status: running", "status: running\npip installing", 10) is None
    assert cloud.readiness_log_reason("status: running", "status: done", 1) == "status"
    assert cloud.readiness_log_reason("status: running", "status: running", 60) == "heartbeat"


def test_partial_stamp_reruns_only_the_stale_step(tmp_path):
    from scripts.bootstrap_linux import stamp_identity, steps_to_run
    identity = stamp_identity(tmp_path)
    stamp = {**identity, "ownership": "full", "steps": {
        "pip": identity["requirements_lock_sha256"], "cargo": identity["cargo_locks"],
        "rust": identity["rust"], "python": identity["python"],
        "uv": identity["uv"], "hooks": identity["pyproject_hooks"],
        "py_spy": {**identity["py_spy"], "binary_sha256": "verified-binary"}}}
    assert steps_to_run(stamp, identity, python_ok=True) == set()
    stale = json.loads(json.dumps(stamp))
    stale["steps"]["pip"] = "old"
    assert steps_to_run(stale, identity, python_ok=True) == {"pip"}
    assert "python" in steps_to_run({}, identity, python_ok=False)


def test_source_install_does_not_walk_a_prepared_venv(tmp_path):
    from scripts.portlab_cloud_init import install_chown_roots
    destination = tmp_path / "portlab"
    (destination / ".venv" / "bin").mkdir(parents=True)
    (destination / ".toolchain").mkdir()
    (destination / "harness").mkdir()
    (destination / ".toolchain" / "portlab-ready.json").write_text(json.dumps({"ownership": "full"}))
    roots = install_chown_roots(destination)
    assert destination / ".venv" not in roots
    assert destination / ".toolchain" not in roots
    assert destination / "harness" in roots


def _bake_ssh(client):
    def ssh(record, command, **kwargs):
        client.actions.append({"ssh": list(command), "job": record["job_id"]})
        text = ""
        if command[:2] == ["/usr/bin/cloud-init", "status"]:
            text = "status: done\n"
        elif command[:3] == ["/usr/bin/ssh-keygen", "-lf", "/etc/ssh/ssh_host_ed25519_key.pub"]:
            text = "256 SHA256:" + record["job_id"] + " root@host (ED25519)\n"
        return subprocess.CompletedProcess(command, 0, stdout=text.encode())
    return ssh


def test_cloud_bake_powers_off_snapshots_and_deletes(monkeypatch, tmp_path):
    client = FakeCloud()
    client.actions = []
    client.next_id = 23
    cloud.promote_registered_image("nyc3", image_id="111", minimum_disk_gb=1, size="s-4vcpu-8gb",
                                   fingerprint=cloud.toolchain_fingerprint(tmp_path), snapshot_name="old", root=tmp_path)

    def droplet_create(**kwargs):
        item = FakeCloud.droplet_create(client, **kwargs)
        item["id"] = client.next_id
        client.next_id += 1
        return item

    def droplet_action(droplet_id, action_type, **extra):
        action = {"id": len(client.actions) + 1, "status": "completed", "type": action_type,
                  "resource_id": droplet_id, **extra}
        client.actions.append(action)
        if action_type == "snapshot":
            client.snapshot_name = extra.get("name")
            client.snapshot_droplet = droplet_id
        return action

    client.droplet_create = droplet_create
    client.droplet_action = droplet_action
    client.get_action = lambda action_id: next(item for item in client.actions if item["id"] == action_id)
    client.list_droplet_snapshots = lambda droplet_id: (
        [{"id": 777, "name": client.snapshot_name, "min_disk_size": 160, "regions": ["nyc3"]}]
        if droplet_id == client.snapshot_droplet else [])
    monkeypatch.setattr(cloud, "_pin_host_key", lambda *args, **kwargs: None)
    monkeypatch.setattr(cloud, "_source_transfer", lambda *args, **kwargs: None)
    monkeypatch.setattr(cloud, "cloud_config", lambda *args, **kwargs: "#cloud-config\n")

    result = cloud.bake(rebuild=True, client=client, root=tmp_path, ssh=_bake_ssh(client), sleep=lambda _seconds: None)
    types = [item.get("type") for item in client.actions if item.get("type")]
    assert types == ["shutdown", "snapshot"]
    scrub = cloud.bake_cleanup_commands()[0]
    scrub_at = next(index for index, item in enumerate(client.actions) if item.get("ssh") == scrub)
    snapshot_at = next(index for index, item in enumerate(client.actions) if item.get("type") == "snapshot")
    assert scrub_at < snapshot_at
    assert client.deleted_droplets == [23, 24]
    assert result["powered_off"] is True
    assert result["image"] == "777"
    assert result["image"] != "23"
    assert result["size"] == "s-4vcpu-8gb"
    assert result["verified"] is True
    assert result["minimum_disk_gb"] == 160
    assert result["previous_image_id"] == "111"
    assert result["cleanup"]["builder"]["droplet"] == "deleted"
    assert result["cleanup"]["verification"]["droplet"] == "deleted"
    registry = json.loads((tmp_path / ".toolchain/cloud-images.json").read_text())
    assert registry["regions"]["nyc3"]["image_id"] == "777"
    assert registry["regions"]["nyc3"]["previous_image_id"] == "111"


def test_cloud_bake_records_cleanup_when_the_snapshot_id_is_missing(monkeypatch, tmp_path):
    client = FakeCloud()
    client.actions = []
    client.droplet_action = lambda droplet_id, action_type, **extra: client.actions.append(
        {"id": 1, "status": "completed", "type": action_type, "resource_id": droplet_id, **extra}) or client.actions[-1]
    client.get_action = lambda action_id: client.actions[0]
    client.list_droplet_snapshots = lambda droplet_id: []
    monkeypatch.setattr(cloud, "_pin_host_key", lambda *args, **kwargs: None)
    monkeypatch.setattr(cloud, "_source_transfer", lambda *args, **kwargs: None)
    monkeypatch.setattr(cloud, "cloud_config", lambda *args, **kwargs: "#cloud-config\n")
    with pytest.raises(RuntimeError, match="snapshot listing"):
        cloud.bake(client=client, root=tmp_path, ssh=_bake_ssh(client), sleep=lambda _seconds: None)
    assert client.deleted_droplets == [23]
    assert not (tmp_path / ".toolchain/cloud-images.json").exists()
    jobs = list((tmp_path / "runs/cloud").iterdir())
    assert json.loads((jobs[0] / "cleanup.json").read_text())["builder"]["droplet"] == "deleted"


def test_init_refuses_a_missing_or_stale_image_before_droplet_creation(monkeypatch, tmp_path):
    called = []
    monkeypatch.setattr(cloud, "run", lambda *args, **kwargs: called.append("run"))
    with pytest.raises(RuntimeError, match="no verified toolchain image"):
        cloud.init("sqlparse", root=tmp_path)
    assert called == []
    from scripts.bootstrap_linux import stamp_identity
    identity = stamp_identity(tmp_path)
    cloud.promote_registered_image("nyc3", image_id="777", minimum_disk_gb=10, size="s-4vcpu-8gb",
                                   fingerprint={**identity, "python": "stale"}, snapshot_name="old", root=tmp_path)
    with pytest.raises(RuntimeError, match="fingerprint"):
        cloud.require_verified_image("nyc3", root=tmp_path)
    cloud.promote_registered_image("nyc3", image_id="777", minimum_disk_gb=10, size="s-4vcpu-8gb",
                                   fingerprint=identity, snapshot_name="current", root=tmp_path)
    assert cloud.require_verified_image("nyc3", root=tmp_path) == "777"
    with pytest.raises(RuntimeError, match="configured image"):
        cloud.require_verified_image("nyc3", "4242", root=tmp_path)

    class Client:
        def image(self, image_id):
            return {"id": int(image_id), "regions": ["tor1"]}

    with pytest.raises(RuntimeError, match="unavailable"):
        cloud.ensure_image_available(Client(), "777", "nyc3")


def test_bake_transfers_verified_image_without_creating_droplets(tmp_path):
    client = FakeCloud()
    regions = ["nyc3"]
    actions = []
    client.image = lambda image_id: {"id": int(image_id), "regions": list(regions)}

    def transfer(image_id, action_type, **extra):
        actions.append((image_id, action_type, extra))
        return {"id": 91, "status": "in-progress"}

    def action(action_id):
        assert action_id == 91
        regions.append("nyc1")
        return {"id": 91, "status": "completed"}

    client.image_action = transfer
    client.get_action = action
    cloud.promote_registered_image("nyc3", image_id="777", minimum_disk_gb=160,
        size="s-4vcpu-8gb", fingerprint=cloud.toolchain_fingerprint(tmp_path),
        snapshot_name="existing", root=tmp_path)
    assert cloud.require_verified_image("nyc1", root=tmp_path) == "777"
    result = cloud.bake(region="nyc1", client=client, root=tmp_path, sleep=lambda _: None)
    assert result["reused"] is True
    assert result["source_region"] == "nyc3"
    assert actions == [("777", "transfer", {"region": "nyc1"})]
    assert client.droplets == [] and client.keys == []
    assert cloud.load_image_registry(tmp_path)["regions"]["nyc1"]["image_id"] == "777"
    # Repeated calls use the regional copy without transferring or building again.
    cloud.bake(region="nyc1", client=client, root=tmp_path)
    assert len(actions) == 1
    assert client.droplets == []


def test_init_transfers_matching_image_before_provisioning(monkeypatch, tmp_path):
    client = FakeCloud()
    regions = ["nyc3"]
    client.image = lambda _: {"regions": list(regions)}

    def transfer(*args, **kwargs):
        regions.append(kwargs["region"])
        return {"id": 91, "status": "completed"}

    client.image_action = transfer
    cloud.promote_registered_image("nyc3", image_id="777", minimum_disk_gb=160,
        size="s-4vcpu-8gb-intel", fingerprint=cloud.toolchain_fingerprint(tmp_path),
        snapshot_name="existing", root=tmp_path)
    monkeypatch.setattr(cloud, "resolve_test_profile", lambda *a, **kw: "test")
    monkeypatch.setattr(cloud, "_preflight_intake", lambda *a, **kw: {})

    def provision(job, provider, root, **kwargs):
        assert "nyc1" in regions
        record = cloud.load_job(job.name, root)
        assert record["image"] == "777"
        assert record["size"] == "s-4vcpu-8gb-intel"
        return dict(record, status="controller_started")

    monkeypatch.setattr(cloud, "_provision", provision)
    monkeypatch.setattr(cloud, "follow", lambda *a, **kw: {"status": "destroyed"})
    result = cloud.init("sqlparse", client=client, root=tmp_path,
        settings={"region": "nyc1", "size": "s-4vcpu-8gb-intel"})
    assert result["status"] == "destroyed"


def test_failed_image_transfer_does_not_register_destination(tmp_path):
    client = FakeCloud()
    client.image = lambda _: {"regions": ["nyc3"]}
    client.image_action = lambda *args, **kwargs: {"id": 91, "status": "errored"}
    cloud.promote_registered_image("nyc3", image_id="777", minimum_disk_gb=160,
        size="s-4vcpu-8gb", fingerprint=cloud.toolchain_fingerprint(tmp_path),
        snapshot_name="existing", root=tmp_path)
    with pytest.raises(RuntimeError, match="action failed"):
        cloud.bake(region="nyc1", client=client, root=tmp_path)
    assert "nyc1" not in cloud.load_image_registry(tmp_path)["regions"]
    assert client.droplets == [] and client.keys == []


def test_transfer_requires_confirmed_image_availability():
    client = FakeCloud()
    client.image = lambda _: {"regions": ["nyc3"]}
    client.image_action = lambda *args, **kwargs: {"id": 91, "status": "completed"}
    with pytest.raises(RuntimeError, match="transfer completed but"):
        cloud.ensure_image_available(client, "777", "nyc1", transfer=True)


def test_size_alias_uses_size_metadata_when_region_sizes_are_empty():
    client = FakeCloud()
    client.region = lambda slug: {"slug": slug, "available": True, "sizes": []}
    client.size = lambda slug: {"available": True,
        "regions": ["nyc1"] if slug == "s-4vcpu-8gb-intel" else ["nyc3"]}
    assert cloud._resolve_droplet_size(client, "nyc1", "s-4vcpu-8gb") == "s-4vcpu-8gb-intel"


def test_image_transfer_uses_image_action_endpoint():
    captured = {}

    class Client(cloud.DigitalOcean):
        def __init__(self):
            pass

        def request(self, method, path, body=None):
            captured.update(method=method, path=path, body=body)
            return {"action": {"id": 91}}

    assert Client().image_action("777", "transfer", region="nyc1") == {"id": 91}
    assert captured == {"method": "POST", "path": "/images/777/actions",
                        "body": {"type": "transfer", "region": "nyc1"}}


def test_explicit_intel_size_never_tries_another_hardware_type():
    client = FakeCloud()
    seen = []
    client.region = lambda slug: {"slug": slug, "available": True, "sizes": []}

    def size(slug):
        seen.append(slug)
        return {"available": True, "regions": ["nyc3"]}

    client.size = size
    with pytest.raises(RuntimeError, match="not available together"):
        cloud._resolve_droplet_size(client, "nyc1", "s-4vcpu-8gb-intel")
    assert seen == ["s-4vcpu-8gb-intel"]


def test_numeric_image_ids_are_sent_as_integers():
    captured = {}

    class Capture(cloud.DigitalOcean):
        def __init__(self):
            self.token = "test"

        def request(self, method, path, body=None, timeout=60):
            captured["body"] = body
            return {"droplet": {"id": 1}}

    Capture().droplet_create(name="portlab-job", region="nyc3", size="s-4vcpu-8gb",
                             image="777", key_id="17", user_data="#cloud-config\n")
    assert captured["body"]["image"] == 777


def test_fresh_source_install_removes_stale_files_and_keeps_runtime_trees(tmp_path):
    import hashlib
    import io
    from scripts.portlab_cloud_init import install
    destination = tmp_path / "opt"
    (destination / "harness").mkdir(parents=True)
    (destination / "harness/old.py").write_text("stale")
    (destination / ".venv").mkdir()
    (destination / ".venv/pyvenv.cfg").write_text("keep")
    (destination / ".toolchain").mkdir()
    (destination / ".toolchain/portlab-ready.json").write_text("{}\n")
    payload = b"print('cli')\n"
    files = {"harness/cli.py": hashlib.sha256(payload).hexdigest()}
    job = tmp_path / "jobs" / "abcdef012345"
    job.mkdir(parents=True)
    archive_path = job / "source.tar.gz"
    with tarfile.open(archive_path, "w:gz") as archive:
        info = tarfile.TarInfo("portlab/harness/cli.py")
        info.size = len(payload)
        archive.addfile(info, io.BytesIO(payload))
    (job / "source-manifest.json").write_text(json.dumps({"files": files}))
    digest = hashlib.sha256(archive_path.read_bytes()).hexdigest()
    install("abcdef012345", digest, jobs_root=tmp_path / "jobs", destination=destination)
    assert (destination / "harness/cli.py").read_bytes() == payload
    assert not (destination / "harness/old.py").exists()
    assert (destination / ".venv/pyvenv.cfg").read_text() == "keep"
    assert (destination / ".toolchain/portlab-ready.json").is_file()


def test_controller_installs_source_and_only_checks_a_baked_runtime():
    from scripts.portlab_controller import install_plan
    assert install_plan(True) == {"source": True, "check": True, "bootstrap": False, "chown_opt": False}
    assert install_plan(False)["bootstrap"] is True
    assert install_plan(False)["chown_opt"] is False


@pytest.mark.parametrize('stable', [True, False])
def test_pickup_hash_verifies_full_vm_activity_before_acknowledging(tmp_path, monkeypatch, stable):
    job_id = 'abcdef012345'
    job = cloud._job_root(job_id, tmp_path)
    job.mkdir(parents=True)
    record = {'schema_version': 1, 'job_id': job_id, 'status': 'controller_started'}
    cloud._atomic_json(job / 'job.json', record)
    activity = b'complete worker and benchmark activity\n'
    digest = hashlib.sha256(activity).hexdigest()
    manifest = {'archive_sha256': 'a' * 64, 'state': 'accepted'}
    calls = []
    def download(_record, remote, local, **_kwargs):
        name = Path(remote).name
        calls.append(name)
        if name == 'remote-job.json': local.write_text('{}')
        elif name == 'artifacts.json': local.write_text(json.dumps(manifest))
        elif name == 'activity.log': local.write_bytes(activity)
        else: local.write_bytes(b'package')
    def ssh(_record, argv, **_kwargs):
        if argv[0] == '/usr/bin/sha256sum':
            return subprocess.CompletedProcess(argv, 0, ((digest if stable else '0' * 64) + ' activity.log\n').encode(), b'')
        assert argv[0] == '/usr/bin/touch'
        assert (job / 'full-vm-activity.log').read_bytes() == activity
        calls.append('ack')
        return subprocess.CompletedProcess(argv, 0, b'', b'')
    monkeypatch.setattr(cloud, '_download', download)
    monkeypatch.setattr(cloud, '_ssh', ssh)
    monkeypatch.setattr(cloud, '_verify_artifact_identity', lambda *_args: None)
    monkeypatch.setattr(cloud, '_verify_and_extract', lambda *_args, **_kwargs: None)
    if stable:
        result = cloud._pickup_artifacts(record, root=tmp_path)
        assert calls[-2:] == ['activity.log', 'ack']
        assert result['activity_pickup']['sha256'] == digest
        assert result['activity_pickup']['bytes'] == len(activity)
    else:
        with pytest.raises(ValueError, match='VM activity changed'):
            cloud._pickup_artifacts(record, root=tmp_path)
        assert 'ack' not in calls
        assert cloud.load_job(job_id, tmp_path).get('collection_status') is None


def test_source_bundle_pins_a_per_run_config_without_changing_the_workspace(tmp_path):
    source = tmp_path / 'source'
    (source / 'harness').mkdir(parents=True)
    (source / 'harness/cli.py').write_text('# fixture')
    (source / 'harness/config.toml').write_text('[cumulative]\nrepair_attempts = 2\n')
    override = '[cumulative]\nrepair_attempts = 3\n'
    path = tmp_path / 'bundle.tar.gz'
    manifest = cloud.create_source_bundle(path, source, config_text=override)
    with tarfile.open(path) as archive:
        assert archive.extractfile('portlab/harness/config.toml').read() == override.encode()
    assert manifest['files']['harness/config.toml'] == hashlib.sha256(override.encode()).hexdigest()
    assert (source / 'harness/config.toml').read_text().endswith('repair_attempts = 2\n')
