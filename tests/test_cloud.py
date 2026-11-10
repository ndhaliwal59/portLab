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
        return {"available": True, "slug": slug}

    def size(self, slug):
        return {"available": True, "slug": slug, "regions": ["tor1"]}

    def image(self, slug):
        return {"slug": slug, "regions": ["tor1"]}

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

    def key_delete(self, key_id):
        self.deleted_keys.append(key_id)


def test_dry_run_has_defaults_and_creates_nothing(tmp_path):
    result = cloud.run("demo", live=True, dry_run=True, root=tmp_path)
    assert result["dry_run"]["region"] == "tor1"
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
    config.write_text((Path(__file__).parents[1] / "runs/controller/deepseek-unbudgeted.toml").read_text())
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


def test_digitalocean_reads_a_private_local_token_file(tmp_path, monkeypatch):
    monkeypatch.delenv("DIGITALOCEAN_TOKEN", raising=False)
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
    (source / "runs/cloud").mkdir(parents=True)
    (source / "runs/cloud/private.py").write_text("secret")
    (source / ".env").write_text("DEEPSEEK_API_KEY=do-not-copy")
    archive = tmp_path / "source.tar.gz"
    manifest = cloud.create_source_bundle(archive, source)
    assert hashlib.sha256(archive.read_bytes()).hexdigest() == manifest["bundle_sha256"]
    with __import__("tarfile").open(archive, "r:gz") as bundle:
        names = bundle.getnames()
    assert "portlab/harness/cli.py" in names
    assert "portlab/scripts/bootstrap_linux.py" in names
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
    assert sum("portlab-cloud-init" in " ".join(command) for command in commands) == 1
    assert sum("bootstrap_linux.py" in " ".join(command) for command in commands) == 1


def test_local_run_rejects_an_existing_active_job(tmp_path):
    job_id = "abcdef012345"
    job = cloud._job_root(job_id, tmp_path)
    job.mkdir(parents=True)
    cloud._atomic_json(job / "job.json", {"schema_version": 1, "job_id": job_id, "status": "running"})
    with pytest.raises(RuntimeError, match="already active"):
        cloud.run("demo", client=FakeCloud(), root=tmp_path)


def test_cloud_intake_rejects_ambiguous_test_profiles_before_provision(monkeypatch, tmp_path):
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


@pytest.mark.parametrize("outcome", ["completed", "accepted", "accepted-wrong-wheel"])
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
    state = "completed" if outcome == "completed" else "accepted"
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
        "status": "blocked", "collection_status": "collected", "droplet_id": 23})

    assert [item["job_id"] for item in cloud._active_jobs(tmp_path)] == [job_id]

    cloud._atomic_json(job / "job.json", {"schema_version": 1, "job_id": job_id,
        "status": "destroyed", "collection_status": "collected", "droplet_id": 23})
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
