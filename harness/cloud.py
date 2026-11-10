"""Single-job DigitalOcean provisioning and reconnectable SSH control."""
from __future__ import annotations

from contextlib import contextmanager
import fcntl
import hashlib
import ipaddress
import json
import os
from pathlib import Path, PurePosixPath
import platform
import re
import secrets
import shlex
import shutil
import subprocess
import tarfile
import tempfile
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from .runtime import ROOT


DEFAULTS = {"region": "tor1", "size": "s-4vcpu-8gb", "image": "ubuntu-24-04-x64"}
API = "https://api.digitalocean.com/v2"
JOB_RE = re.compile(r"^[a-f0-9]{12}$")
MAX_USER_DATA = 64 * 1024
CONTROLLED_ROOTS = ("harness", "scripts", "tests", "rust", "work", "upstream", "docs")
CONTROLLED_FILES = ("pyproject.toml", "requirements.in", "requirements.lock", "rust-toolchain.toml",
                    "PORTING.md", "AGENTS.md", ".python-version")


class DigitalOcean:
    """Small standard-library API client. The token is never put in arguments."""

    def __init__(self, token=None, *, opener=urlopen, base_url=API):
        self.token = token if token is not None else os.environ.get("DIGITALOCEAN_TOKEN")
        if not self.token:
            path = Path.home() / ".config" / "portlab" / "digitalocean_token"
            if path.is_symlink():
                raise ValueError("DigitalOcean token file must not be a symbolic link")
            if path.exists():
                try:
                    mode = path.stat().st_mode & 0o777
                    if mode & 0o077 or mode & 0o111 or not mode & 0o400:
                        raise ValueError("DigitalOcean token file permissions must be private (0400 or 0600)")
                    self.token = path.read_text(encoding="utf-8").strip()
                except OSError as error:
                    raise ValueError("could not read the local DigitalOcean token file") from None
        if not self.token:
            raise ValueError("DIGITALOCEAN_TOKEN or ~/.config/portlab/digitalocean_token is required locally")
        self.opener, self.base_url = opener, base_url.rstrip("/")

    def request(self, method, path, payload=None):
        data = None if payload is None else json.dumps(payload).encode()
        request = Request(self.base_url + path, data=data, method=method,
                          headers={"Authorization": "Bearer " + self.token,
                                   "Accept": "application/json",
                                   "Content-Type": "application/json"})
        try:
            with self.opener(request, timeout=30) as response:
                return json.loads(response.read()) if response.status != 204 else {}
        except HTTPError as error:
            if method == "DELETE" and error.code == 404:
                return {}
            # Provider response bodies can echo request metadata; keep errors
            # useful without risking credential disclosure in a local log.
            raise RuntimeError(f"DigitalOcean API {method} {path} failed with HTTP {error.code}") from None
        except (URLError, TimeoutError, OSError) as error:
            raise RuntimeError(f"DigitalOcean API {method} {path} failed: {type(error).__name__}") from None

    def key_create(self, name, public_key):
        return self.request("POST", "/account/keys", {"name": name, "public_key": public_key})["ssh_key"]

    def find_key(self, name):
        query = urlencode({"per_page": 200})
        return [item for item in self.request("GET", "/account/keys?" + query).get("ssh_keys", [])
                if item.get("name") == name]

    def region(self, slug):
        # DigitalOcean exposes regions as a collection, not /regions/{slug}.
        regions = self.request("GET", "/regions?" + urlencode({"per_page": 200})).get("regions", [])
        return next((region for region in regions if region.get("slug") == slug), {})

    def size(self, slug):
        # Sizes are also a collection endpoint; availability is region-specific.
        sizes = self.request("GET", "/sizes?" + urlencode({"per_page": 200})).get("sizes", [])
        return next((size for size in sizes if size.get("slug") == slug), {})

    def image(self, slug):
        return self.request("GET", "/images/" + slug).get("image", {})

    def key_delete(self, key_id):
        return self.request("DELETE", f"/account/keys/{int(key_id)}")

    def list_droplets(self, name):
        query = urlencode({"name": name, "per_page": 200})
        return self.request("GET", "/droplets?" + query).get("droplets", [])

    def get_droplet(self, droplet_id):
        return self.request("GET", f"/droplets/{int(droplet_id)}").get("droplet", {})

    def droplet_create(self, *, name, region, size, image, key_id, user_data):
        return self.request("POST", "/droplets", {"name": name, "region": region,
            "size": size, "image": image, "ssh_keys": [int(key_id)],
            "user_data": user_data, "tags": ["portlab", "portlab-job:" + name]})["droplet"]

    def droplet_delete(self, droplet_id):
        return self.request("DELETE", f"/droplets/{int(droplet_id)}")


def _job_root(job_id, root=ROOT):
    if not isinstance(job_id, str) or not JOB_RE.fullmatch(job_id):
        raise ValueError("invalid cloud job ID")
    return Path(root) / "runs/cloud" / job_id


def _guide_file_matches(record, root=ROOT):
    guide = _job_root(record.get("job_id"), root) / "OPTIMIZING.md"
    expected = record.get("guide_hash")
    return (isinstance(expected, str) and re.fullmatch(r"[a-f0-9]{64}", expected) is not None and
            guide.is_file() and not guide.is_symlink() and
            hashlib.sha256(guide.read_bytes()).hexdigest() == expected)


def _atomic_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + ".tmp")
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w") as target:
        json.dump(value, target, indent=2, sort_keys=True)
        target.write("\n")
    os.replace(temp, path)


def load_job(job_id, root=ROOT):
    path = _job_root(job_id, root) / "job.json"
    if not path.is_file() or path.is_symlink():
        raise ValueError(f"unknown cloud job: {job_id}")
    record = json.loads(path.read_text())
    if record.get("job_id") != job_id or record.get("schema_version") != 1:
        raise ValueError("cloud job record is invalid")
    return record


def _active_jobs(root=ROOT):
    active = []
    for path in (Path(root) / "runs/cloud").glob("*/job.json"):
        record = load_job(path.parent.name, root)
        # Failed or blocked jobs keep their slot even after artifact collection.
        # Only a terminal collection or provider-confirmed destruction frees it.
        if record.get("status") not in {"collected", "destroyed"}:
            active.append(record)
    return active


@contextmanager
def _local_lock(root=ROOT, *, blocking=False):
    path = Path(root) / "runs/cloud/active.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        try:
            flags = fcntl.LOCK_EX if blocking else fcntl.LOCK_EX | fcntl.LOCK_NB
            fcntl.flock(fd, flags)
        except BlockingIOError as error:
            raise RuntimeError("another cloud operation is active") from error
        yield
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def _source_files(root=ROOT):
    """Pick source-controlled inputs; never include prior runs, venvs, or keys."""
    root = Path(root).resolve()
    ignored = {"runs", ".git", ".venv", ".toolchain", ".tasks", "__pycache__",
               ".pytest_cache", ".hypothesis", "target", "node_modules"}
    names = []
    for controlled in CONTROLLED_ROOTS:
        base = root / controlled
        if not base.exists():
            continue
        for path in base.rglob("*"):
            relative = path.relative_to(root)
            if any(part in ignored for part in relative.parts):
                continue
            if path.is_file():
                names.append(relative.as_posix())
    chosen = set(CONTROLLED_FILES)
    chosen.update(names)
    paths = []
    for name in sorted(chosen):
        path = root / name
        if not path.exists():
            continue
        if path.is_symlink() or not path.is_file() or not path.resolve().is_relative_to(root):
            raise ValueError(f"unsafe harness source path: {name}")
        if name != ".python-version" and path.suffix not in {".py", ".rs", ".toml", ".lock", ".md", ".json", ".txt", ".rst", ".yml", ".yaml", ".sh", ".xml", ".idx", ".ini", ".in"}:
            continue
        paths.append((name, path))
    if not any(name == "harness/cli.py" for name, _ in paths):
        raise RuntimeError("harness/cli.py is required in the cloud source bundle")
    return paths


def create_source_bundle(destination, root=ROOT):
    destination = Path(destination)
    files = _source_files(root)
    hashes = {}
    with tarfile.open(destination, "w:gz", format=tarfile.PAX_FORMAT) as bundle:
        for name, path in files:
            content = path.read_bytes()
            digest = hashlib.sha256(content).hexdigest()
            hashes[name] = digest
            info = tarfile.TarInfo("portlab/" + name)
            info.size, info.mode, info.mtime = len(content), 0o644, 0
            import io
            bundle.addfile(info, io.BytesIO(content))
    manifest = {"schema_version": 1, "files": hashes,
                "bundle_sha256": hashlib.sha256(destination.read_bytes()).hexdigest(),
                "git_revision": subprocess.run(["git", "rev-parse", "HEAD"], cwd=root,
                    text=True, capture_output=True, env={"PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
                    "HOME": str(Path.home()), "LANG": "C.UTF-8"}).stdout.strip() or None}
    return manifest


def cloud_config(public_key, root=ROOT):
    """Generate secret-free, bounded cloud-init user-data."""
    if not isinstance(public_key, str) or not public_key.startswith("ssh-ed25519 ") or "\n" in public_key:
        raise ValueError("a single OpenSSH Ed25519 public key is required")
    helper = (Path(root) / "scripts/portlab_cloud_init.py").read_text()
    starter = (Path(root) / "scripts/portlab_start.py").read_text()
    config = """#cloud-config
users:
  - name: portlab
    gecos: PortLab controller
    groups: [adm]
    shell: /bin/bash
    sudo: ["ALL=(root) NOPASSWD: /usr/local/sbin/portlab-start, /usr/local/sbin/portlab-cloud-init"]
    lock_passwd: true
    ssh_authorized_keys:
      - %s
package_update: true
packages:
  - bubblewrap
  - apparmor
  - build-essential
  - ca-certificates
  - clang
  - curl
  - git
  - libssl-dev
  - libbz2-dev
  - libffi-dev
  - libgdbm-dev
  - liblzma-dev
  - libncurses-dev
  - pkg-config
  - libreadline-dev
  - libsqlite3-dev
  - python3.12
  - rustup
  - tk-dev
  - uuid-dev
  - xz-utils
  - zlib1g-dev
write_files:
  - path: /etc/ssh/sshd_config.d/99-portlab.conf
    owner: root:root
    permissions: '0644'
    content: |
      PasswordAuthentication no
      PermitRootLogin no
  - path: /etc/systemd/system/portlab-bootstrap.service
    owner: root:root
    permissions: '0644'
    content: |
      [Unit]
      Description=PortLab cloud initialization marker
      After=network-online.target
      [Service]
      Type=oneshot
      ExecStart=/usr/bin/install -d -o portlab -g portlab -m 0700 /var/lib/portlab/jobs
      ExecStartPost=/usr/bin/touch /var/lib/portlab/bootstrap-ready
      [Install]
      WantedBy=multi-user.target
  - path: /etc/apparmor.d/portlab-bwrap
    owner: root:root
    permissions: '0644'
    content: |
      abi <abi/4.0>,
      include <tunables/global>
      /usr/bin/bwrap flags=(unconfined) {
        userns,
      }
  - path: /etc/sudoers.d/portlab
    owner: root:root
    permissions: '0440'
    content: |
      portlab ALL=(root) NOPASSWD: /usr/local/sbin/portlab-start, /usr/local/sbin/portlab-cloud-init
  - path: /usr/local/sbin/portlab-cloud-init
    owner: root:root
    permissions: '0755'
    content: |
%s
  - path: /usr/local/sbin/portlab-start
    owner: root:root
    permissions: '0755'
    content: |
%s
runcmd:
  - [systemctl, daemon-reload]
  - [systemctl, enable, --now, portlab-bootstrap.service]
  - [apparmor_parser, -r, -W, /etc/apparmor.d/portlab-bwrap]
  - [systemctl, reload, ssh]
""" % (json.dumps(public_key), "\n".join("      " + row for row in helper.rstrip().splitlines()),
       "\n".join("      " + row for row in starter.rstrip().splitlines()))
    if len(config.encode()) > MAX_USER_DATA:
        raise ValueError("generated cloud-init data exceeds DigitalOcean's 64 KiB limit")
    return config


def _ssh_argv(record, root=ROOT):
    job = _job_root(record["job_id"], root)
    return ["ssh", "-i", str(job / "id_ed25519"), "-o", "BatchMode=yes",
            "-o", "IdentitiesOnly=yes", "-o", "StrictHostKeyChecking=yes",
            "-o", f"UserKnownHostsFile={job / 'known_hosts'}",
            "-o", "ConnectTimeout=15", f"portlab@{record['ip_address']}"]


def _ssh(record, remote_args, *, root=ROOT, input_data=None, timeout=120, capture=True, check=True):
    argv = [*_ssh_argv(record, root), shlex.join(remote_args)]
    try:
        return subprocess.run(argv, input=input_data, stdout=subprocess.PIPE if capture else None,
            stderr=subprocess.PIPE if capture else None, timeout=timeout,
            env={"PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "HOME": str(Path.home()),
                 "LANG": "C.UTF-8"}, check=check)
    except subprocess.TimeoutExpired as error:
        raise RuntimeError("SSH operation timed out; the cloud job can be resumed") from error
    except subprocess.CalledProcessError as error:
        output = (error.stderr or b"").decode(errors="replace")[-1500:]
        raise RuntimeError("SSH operation failed: " + output) from None


def _pin_host_key(record, root=ROOT, timeout=120):
    job = _job_root(record["job_id"], root)
    known = job / "known_hosts"
    if known.exists() and known.stat().st_size:
        return
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        scan = subprocess.run(["ssh-keyscan", "-T", "5", "-t", "ed25519", record["ip_address"]],
                              capture_output=True, text=True,
                              env={"PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "HOME": str(Path.home())})
        rows = [line for line in scan.stdout.splitlines() if line and not line.startswith("#")]
        if rows:
            fd = os.open(known, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, "w") as output:
                output.write("\n".join(rows) + "\n")
            return
        time.sleep(3)
    raise RuntimeError("droplet SSH host key did not become available")


def _transfer(record, local_path, remote_path, *, root=ROOT):
    _ssh(record, ["mkdir", "-p", str(PurePosixPath(remote_path).parent)], root=root)
    argv = ["scp", "-i", str(_job_root(record["job_id"], root) / "id_ed25519"),
            "-o", "BatchMode=yes", "-o", "IdentitiesOnly=yes", "-o", "StrictHostKeyChecking=yes",
            "-o", f"UserKnownHostsFile={_job_root(record['job_id'], root) / 'known_hosts'}",
            str(local_path), f"portlab@{record['ip_address']}:{remote_path}"]
    subprocess.run(argv, check=True, timeout=300,
                   env={"PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "HOME": str(Path.home()), "LANG": "C.UTF-8"},
                   stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)


def _new_key(job, prefix):
    private = job / "id_ed25519"
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", prefix,
                    "-f", str(private)], check=True, capture_output=True, timeout=20,
                   env={"PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "HOME": str(Path.home()), "LANG": "C.UTF-8"})
    os.chmod(private, 0o600)
    public = private.with_suffix(".pub").read_text().strip()
    if not public.startswith("ssh-ed25519 "):
        raise RuntimeError("ssh-keygen did not produce an Ed25519 public key")
    return private, public


def _public_ip(droplet):
    for network in (droplet.get("networks") or {}).get("v4", []):
        if network and network.get("type") == "public" and network.get("ip_address"):
            try:
                address = ipaddress.ip_address(network["ip_address"])
            except ValueError:
                continue
            if address.version == 4 and not address.is_unspecified:
                return str(address)
    return None


def _wait_active(client, record, root, timeout=900):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        droplet = client.get_droplet(record["droplet_id"])
        ip = _public_ip(droplet)
        if droplet.get("status") == "active" and ip:
            record["ip_address"] = ip
            return
        time.sleep(5)
    raise RuntimeError("droplet did not become active; resume can continue polling")


def _read_deepseek_key(root=ROOT):
    value = os.environ.get("DEEPSEEK_API_KEY")
    if value:
        value = value.strip()
        if not value.startswith("sk-") or "\n" in value:
            raise ValueError("DEEPSEEK_API_KEY has an unexpected format")
        return value
    path = Path.home() / ".config/portlab/deepseek_api_key"
    if path.is_file() and not path.is_symlink() and path.stat().st_mode & 0o777 == 0o600:
        return path.read_text().strip()
    raise ValueError("DEEPSEEK_API_KEY is missing from the controller environment and mode-600 key file")


def _ensure_resources(client, record, root=ROOT):
    job = _job_root(record["job_id"], root)
    if not record.get("ssh_key_id"):
        private = job / "id_ed25519"
        if not private.exists():
            private, public = _new_key(job, "portlab-" + record["job_id"])
        else:
            public = private.with_suffix(".pub").read_text().strip()
        name = "portlab-" + record["job_id"]
        existing_keys = client.find_key(name) if hasattr(client, "find_key") else []
        if len(existing_keys) > 1:
            raise RuntimeError("multiple SSH keys match this cloud job; manual inspection is required")
        key = existing_keys[0] if existing_keys else client.key_create(name, public)
        if key.get("public_key") and key["public_key"].strip() != public:
            raise RuntimeError("existing cloud SSH key does not match this job's local key")
        record["ssh_key_id"] = key["id"]
        record["ssh_fingerprint"] = key.get("fingerprint")
        record["status"] = "key_registered"
        _atomic_json(job / "job.json", record)
    if not record.get("droplet_id"):
        if all(hasattr(client, name) for name in ("region", "size", "image")):
            region, size, image = (client.region(record["region"]), client.size(record["size"]),
                                   client.image(record["image"]))
            if not region.get("available") or not size.get("available") or record["region"] not in size.get("regions", []):
                raise RuntimeError("configured DigitalOcean region and size are not available together")
            if record["region"] not in image.get("regions", []):
                raise RuntimeError("the configured Ubuntu image is unavailable in the selected region")
        name = "portlab-" + record["job_id"]
        existing = client.list_droplets(name)
        exact = [item for item in existing if item.get("name") == name]
        if len(exact) > 1:
            raise RuntimeError("multiple droplets match this cloud job; manual inspection is required")
        if exact:
            droplet = exact[0]
        else:
            public = (job / "id_ed25519.pub").read_text().strip()
            droplet = client.droplet_create(name=name, region=record["region"], size=record["size"],
                image=record["image"], key_id=record["ssh_key_id"], user_data=cloud_config(public, root))
        record["droplet_id"] = droplet["id"]
        record["status"] = "droplet_created"
        _atomic_json(job / "job.json", record)
    _wait_active(client, record, root)
    _atomic_json(job / "job.json", record)


def _source_transfer(record, root=ROOT):
    job = _job_root(record["job_id"], root)
    if record.get("status") != "source_installed":
        bundle = job / "source.tar.gz"
        if not bundle.exists():
            record["source_manifest"] = create_source_bundle(bundle, root)
            _atomic_json(job / "job.json", record)
        manifest = record["source_manifest"]
        if hashlib.sha256(bundle.read_bytes()).hexdigest() != manifest["bundle_sha256"]:
            raise ValueError("local cloud source bundle changed after creation")
        manifest_file = job / "source-manifest.json"
        _atomic_json(manifest_file, manifest)
        _transfer(record, manifest_file,
                  "/var/lib/portlab/jobs/" + record["job_id"] + "/source-manifest.json", root=root)
        _transfer(record, bundle, "/var/lib/portlab/jobs/" + record["job_id"] + "/source.tar.gz", root=root)
        _ssh(record, ["/usr/bin/sudo", "-n", "/usr/local/sbin/portlab-cloud-init", "install",
                      record["job_id"], manifest["bundle_sha256"]], root=root, timeout=1800)
        record["status"] = "source_installed"
        _atomic_json(job / "job.json", record)
    if record.get("status") != "bootstrapped":
        _ssh(record, ["/usr/bin/python3.12", "/opt/portlab/scripts/bootstrap_linux.py",
                      "--root", "/opt/portlab"], root=root, timeout=3600)
    record["status"] = "bootstrapped"
    _atomic_json(job / "job.json", record)


def _remote_prepare(record, root=ROOT):
    job = _job_root(record["job_id"], root)
    request = {"target": record["target"], "version": record.get("version"),
               "test_profile": record.get("test_profile"),
               "workload_file": None, "adapter_file": None, "worker_config_file": None,
               "worker_config_hash": record.get("worker_config_hash")}
    for field in ("workload", "adapter"):
        value = record.get(field)
        if value:
            source = Path(value).expanduser()
            if source.is_symlink() or not source.is_file():
                raise ValueError(f"cloud {field} input must be a regular file")
            local = job / (field + ".json")
            _atomic_json(local, json.loads(source.read_text()))
            remote = "/var/lib/portlab/jobs/" + record["job_id"] + "/" + field + ".json"
            _transfer(record, local, remote, root=root)
            request[field + "_file"] = remote
    if record.get("worker_config"):
        source = Path(record["worker_config"]).expanduser()
        if source.is_symlink() or not source.is_file():
            raise ValueError("cloud worker config must be a regular non-symlink file")
        from .config import load_config
        load_config(source)
        local = job / "worker-config.toml"
        shutil.copyfile(source, local)
        os.chmod(local, 0o600)
        remote = "/var/lib/portlab/jobs/" + record["job_id"] + "/worker-config.toml"
        _transfer(record, local, remote, root=root)
        request["worker_config_file"] = remote
    path = job / "request.json"
    _atomic_json(path, request)
    _transfer(record, path, "/var/lib/portlab/jobs/" + record["job_id"] + "/request.json", root=root)
    result = _ssh(record, ["/usr/bin/env", "PYTHONPATH=/opt/portlab",
                           "/opt/portlab/.venv/bin/python", "-m", "harness.portlab_remote",
                           "prepare", record["job_id"]], root=root, timeout=3600)
    response = json.loads(result.stdout)
    if response.get("worker_config_hash") != record.get("worker_config_hash"):
        raise ValueError("remote worker config hash does not match the approved local config")
    record.update({"project_id": response["project_id"], "project": response["project"],
                   "guide_hash": response["guide_hash"], "source_hash": response["source_hash"],
                   "run_id": response.get("run_id"), "remote_profile": response.get("profile"),
                   "worker_config_hash": response.get("worker_config_hash"),
                   "status": response.get("state", "awaiting_guide")})
    _atomic_json(job / "job.json", record)
    guide_remote = "/var/lib/portlab/jobs/" + record["job_id"] + "/OPTIMIZING.md"
    local_guide = job / "OPTIMIZING.md"
    argv = ["scp", "-i", str(job / "id_ed25519"), "-o", "BatchMode=yes", "-o", "IdentitiesOnly=yes",
            "-o", "StrictHostKeyChecking=yes", "-o", f"UserKnownHostsFile={job / 'known_hosts'}",
            f"portlab@{record['ip_address']}:{guide_remote}", str(local_guide)]
    subprocess.run(argv, check=True, timeout=120,
        env={"PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "HOME": str(Path.home()), "LANG": "C.UTF-8"},
        stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    if hashlib.sha256(local_guide.read_bytes()).hexdigest() != record["guide_hash"]:
        raise ValueError("downloaded project guide does not match the remote source hash")


def _provision(job, client, root=ROOT):
    record = load_job(job.name, root)
    with _local_lock(root):
        other_jobs = [item for item in _active_jobs(root) if item["job_id"] != record["job_id"]]
        if other_jobs:
            raise RuntimeError("a cloud job is already active: " + other_jobs[0]["job_id"])
        _ensure_resources(client, record, root)
        _pin_host_key(record, root)
        _atomic_json(job / "job.json", record)
        deadline = time.monotonic() + 1800
        ready = False
        while time.monotonic() < deadline:
            try:
                _ssh(record, ["/usr/bin/test", "-f", "/var/lib/portlab/bootstrap-ready"],
                     root=root, timeout=20)
                ready = True
                break
            except RuntimeError:
                time.sleep(5)
        if not ready:
            raise RuntimeError("cloud-init did not finish installing the droplet prerequisites")
        _check_cloud_init(record, root=root)
        # Keep remote data under a private, job-scoped directory.
        _ssh(record, ["install", "-d", "-m", "0700", "/var/lib/portlab/jobs/" + record["job_id"]], root=root)
        bootstrap = _ssh(record, ["/usr/bin/python3", "-c", "print('ssh-ready')"], root=root,
                         timeout=30).stdout.decode(errors="replace")
        if "ssh-ready" not in bootstrap:
            raise RuntimeError("droplet SSH readiness check failed")
        if record.get("status") not in {"bootstrapped", "awaiting_guide", "guide_approved",
                                         "running", "completed", "accepted", "blocked", "failed"}:
            _source_transfer(record, root)
        local_guide = _job_root(record["job_id"], root) / "OPTIMIZING.md"
        if record.get("remote_profile") and not record["remote_profile"].get("passed"):
            record["status"] = "blocked"
            _atomic_json(job / "job.json", record)
        if not record.get("project_id") or not _guide_file_matches(record, root):
            if local_guide.is_symlink():
                local_guide.unlink()
            _remote_prepare(record, root)
        return load_job(record["job_id"], root)


def _check_cloud_init(record, *, root=ROOT):
    result = _ssh(record, ["/usr/bin/cloud-init", "status", "--wait", "--long"],
                  root=root, timeout=900, check=False)
    if result.returncode == 0:
        return
    override = record.get("cloud_init_override")
    if not isinstance(override, dict) or override.get("approved") is not True:
        raise RuntimeError("cloud-init did not finish successfully")
    output = (result.stdout or b"").decode(errors="replace") + (result.stderr or b"").decode(errors="replace")
    if "libncursesw5-dev" not in output:
        raise RuntimeError("approved cloud-init exception does not match the observed package failure")
    _ssh(record, ["/usr/bin/test", "-f", "/var/lib/portlab/bootstrap-ready"], root=root)
    package = _ssh(record, ["/usr/bin/dpkg-query", "-W", "-f=${Status}", "libncurses-dev"],
                   root=root)
    if b"install ok installed" not in package.stdout:
        raise RuntimeError("approved cloud-init exception is missing the replacement package")
    override["verified"] = "obsolete libncursesw5-dev failure; libncurses-dev and bootstrap marker confirmed"
    override["verified_at"] = time.time()
    _atomic_json(_job_root(record["job_id"], root) / "job.json", record)


def plan(target, *, version=None, test_profile=None, live=False, settings=None):
    if not isinstance(target, str) or not target.strip():
        raise ValueError("provide a library name, HTTPS source archive URL, or local source directory")
    if settings is not None:
        settings = {**DEFAULTS, **settings}
    else:
        settings = dict(DEFAULTS)
    for name in ("region", "size", "image"):
        if not isinstance(settings.get(name), str) or not re.fullmatch(r"[a-z0-9_-]{1,64}", settings[name]):
            raise ValueError(f"{name} must be a DigitalOcean slug")
    return {"target": target.strip(), "version": version,
            "test_profile": test_profile, **settings,
            "live_model_calls": bool(live), "requires_guide_approval": True,
            "resources_created": False}


def _preflight_intake(target, *, version=None, workload=None, adapter=None,
                     test_profile=None):
    """Discover declarative intake blockers before creating a paid VM.

    This intentionally stops before dependency resolution or project builds.
    It catches static contract issues such as ambiguous test profiles while
    still running only on the controller and without model calls.
    """
    from .projects import prepare_project

    with tempfile.TemporaryDirectory(prefix="portlab-cloud-intake-") as directory:
        scratch = Path(directory)
        spec = prepare_project(target, version=version, workload=workload,
                               adapter=adapter, root=scratch,
                               test_profile=test_profile)
        contract = spec.contract or {}
        dependencies = contract.get("dependencies", {})
        if dependencies.get("selection_required"):
            profiles = sorted(dependencies.get("test_profiles", {}))
            raise ValueError(
                "cloud intake preflight found ambiguous test profiles before provisioning: "
                f"{profiles}; rerun with --test-profile PROFILE_ID")
        if not contract.get("tests", {}).get("files"):
            raise ValueError(
                "cloud intake preflight found no selected upstream tests before provisioning; "
                "configure an explicit supported test suite")
        return {"distribution": spec.name, "version": spec.version,
                "selected_test_profile": dependencies.get("selected_test_profile"),
                "test_count": len(contract["tests"]["files"])}


def run(target, *, version=None, workload=None, adapter=None, worker_config=None,
        test_profile=None,
        live=False, dry_run=False,
        settings=None, client=None, root=ROOT):
    if dry_run:
        return {"dry_run": plan(target, version=version, test_profile=test_profile,
                                live=live, settings=settings)}
    if platform.system() != "Darwin":
        raise RuntimeError("cloud orchestration is supported from macOS only")
    description = plan(target, version=version, test_profile=test_profile,
                       live=live, settings=settings)
    if settings:
        description.update(settings)
    if worker_config is not None:
        worker_config = Path(worker_config).expanduser()
        if worker_config.is_symlink() or not worker_config.is_file():
            raise ValueError("cloud worker config must be a regular non-symlink file")
        from .config import load_config
        load_config(worker_config)
        worker_config_hash = hashlib.sha256(worker_config.read_bytes()).hexdigest()
    else:
        worker_config_hash = None
    # Fail quickly if another job already owns the single-worker slot, before
    # downloading sources for an intake preflight.
    with _local_lock(root):
        active = _active_jobs(root)
        if active:
            raise RuntimeError("a cloud job is already active: " + active[0]["job_id"])
    # Discover static package/test contract blockers on the controller before
    # paying to boot a VM. Dynamic build metadata and artifact resolution still
    # run in the target environment during remote preparation.
    intake = _preflight_intake(target, version=version, workload=workload,
                               adapter=adapter, test_profile=test_profile)
    cloud = client or DigitalOcean()
    job_id = secrets.token_hex(6)
    job = _job_root(job_id, root)
    record = {"schema_version": 1, "job_id": job_id, "target": target.strip(),
        "version": version, "workload": str(workload) if workload else None,
        "adapter": str(adapter) if adapter else None,
        "test_profile": test_profile,
        "worker_config": str(worker_config) if worker_config else None,
        "worker_config_hash": worker_config_hash,
        "status": "created", "region": description["region"], "size": description["size"],
        "image": description["image"], "live_requested": bool(live),
        "created_at": time.time(), "ssh_key_id": None, "droplet_id": None}
    record["intake_preflight"] = intake
    with _local_lock(root):
        active = _active_jobs(root)
        if active:
            raise RuntimeError("a cloud job is already active: " + active[0]["job_id"])
        job.mkdir(parents=True, mode=0o700)
        _atomic_json(job / "job.json", record)
    try:
        return _provision(job, cloud, root)
    except Exception as error:
        # The job record and any generated per-job key must remain discoverable
        # after provider, bootstrap, or SSH failures so a caller can resume it.
        raise RuntimeError(f"cloud job {job_id} is saved and can be resumed: {error}") from None


def status(job_id, *, client=None, root=ROOT, refresh=False):
    record = load_job(job_id, root)
    remote = None
    remote_error = None
    if record.get("ip_address") and record.get("status") not in {"destroyed", "collected"}:
        try:
            response = _ssh(record, ["/usr/bin/env", "PYTHONPATH=/opt/portlab",
                "/opt/portlab/.venv/bin/python", "-m", "harness.portlab_remote",
                "status", job_id], root=root, timeout=30)
            remote = json.loads(response.stdout)
        except (RuntimeError, OSError, ValueError) as error:
            remote_error = str(error)[:500]
    droplet_status = None
    if refresh and record.get("droplet_id"):
        droplet_status = (client or DigitalOcean()).get_droplet(record["droplet_id"]).get("status")
    if remote is not None or remote_error is not None or (refresh and record.get("droplet_id")):
        # Provisioning, approval, and collection update the same record. Read
        # the latest version under the local lock before storing status so a
        # concurrent poll cannot overwrite newly persisted project/run IDs.
        with _local_lock(root, blocking=True):
            record = load_job(job_id, root)
            if record.get("status") in {"destroyed", "collected"}:
                return record
            if remote is not None:
                record["remote_status"] = remote
                record.pop("remote_status_error", None)
                remote_state = remote.get("state")
                if remote_state in {"running", "activating"}:
                    record["status"] = "running"
                elif remote_state in {"accepted", "completed", "no_worthwhile_hotspot", "blocked"}:
                    record["status"] = remote_state
                    record["workflow_status"] = remote_state
                elif remote_state in {"failed", "writer_failed", "checks_failed",
                                      "performance_gate_failed", "implementation_review_rejected",
                                      "acceptance_stale"}:
                    # Keep detailed workflow outcomes while normalizing the cloud
                    # job lifecycle to failed so collect/resume can proceed.
                    record["status"] = "failed"
                    record["workflow_status"] = remote_state
            elif remote_error is not None:
                record["remote_status_error"] = remote_error
            if refresh and record.get("droplet_id"):
                record["droplet_status"] = droplet_status
            _atomic_json(_job_root(job_id, root) / "job.json", record)
    return record


def approve_guide(job_id, reviewer, *, root=ROOT):
    if not isinstance(reviewer, str) or not reviewer.strip():
        raise ValueError("reviewer name is required")
    record = load_job(job_id, root)
    guide = _job_root(job_id, root) / "OPTIMIZING.md"
    if (record.get("status") != "awaiting_guide" or not guide.is_file() or
            guide.is_symlink()):
        raise ValueError("cloud job has no guide awaiting review")
    digest = hashlib.sha256(guide.read_bytes()).hexdigest()
    if digest != record.get("guide_hash"):
        raise ValueError("cloud optimization guide changed after download")
    project = record.get("project") or {}
    lock = project.get("environment_lock") or {}
    approval = {"reviewer": reviewer.strip(), "guide_hash": digest,
                "source_hash": record["source_hash"], "project_id": record["project_id"],
                "configuration_hash": project.get("configuration_hash"),
                "environment_lock_hash": lock.get("sha256"),
                "workload_hash": project.get("workload_hash"),
                "worker_config_hash": record.get("worker_config_hash")}
    _atomic_json(_job_root(job_id, root) / "guide-approval.json", approval)
    record["approval"] = approval
    record["status"] = "guide_approved"
    _atomic_json(_job_root(job_id, root) / "job.json", record)
    return record


def resume(job_id, *, live=False, client=None, root=ROOT):
    record = load_job(job_id, root)
    job = _job_root(job_id, root)
    incomplete_guide = (record.get("status") in {"awaiting_guide", "blocked"} and
                        record.get("project_id") and not _guide_file_matches(record, root))
    if (record.get("status") in {"created", "key_registered", "droplet_created",
                                   "source_installed", "bootstrapped"} or not record.get("ip_address") or
            incomplete_guide):
        return _provision(job, client or DigitalOcean(), root)
    with _local_lock(root):
        record = load_job(job_id, root)
        if record.get("status") not in {"guide_approved", "running", "failed", "blocked"}:
            raise ValueError("cloud job is not approved for execution")
        approval_path = job / "guide-approval.json"
        approval = json.loads(approval_path.read_text()) if approval_path.is_file() else {}
        if approval.get("guide_hash") != record.get("guide_hash") or approval.get("source_hash") != record.get("source_hash"):
            raise ValueError("approve this exact cloud guide before resuming")
        if approval.get("worker_config_hash") != record.get("worker_config_hash"):
            raise ValueError("cloud approval does not match the pinned worker config")
        if not live:
            raise ValueError("cloud resume requires --live to start the model worker")
        if not record.get("live_requested"):
            raise ValueError("this cloud job was created without --live; start a new job to enable API calls")
        _pin_host_key(record, root)
        deepseek = _read_deepseek_key(root) if live else ""
        approval_remote = "/var/lib/portlab/jobs/" + job_id + "/guide-approval.json"
        _transfer(record, approval_path, approval_remote, root=root)
        args = ["/usr/bin/sudo", "-n", "/usr/local/sbin/portlab-start", job_id,
                record.get("run_id", ""), "live"]
        if not re.fullmatch(r"[a-f0-9]{12}", record.get("run_id", "")):
            raise ValueError("remote job has no prepared workflow run")
        _ssh(record, args, root=root, input_data=(deepseek + "\n").encode(), timeout=30)
        record["status"] = "running"
        if record.get("collection_status") == "collected":
            record["collection_status"] = "stale"
        _atomic_json(job / "job.json", record)
        return record


def collect(job_id, *, client=None, root=ROOT, delete_success=True):
    with _local_lock(root):
        return _collect_locked(job_id, client=client, root=root, delete_success=delete_success)


def _collect_locked(job_id, *, client=None, root=ROOT, delete_success=True):
    record = load_job(job_id, root)
    if not record.get("ip_address"):
        raise ValueError("cloud job has no ready droplet")
    job = _job_root(job_id, root)
    _pin_host_key(record, root)
    remote_dir = "/var/lib/portlab/jobs/" + job_id
    remote_status = json.loads(_ssh(record, ["/usr/bin/env", "PYTHONPATH=/opt/portlab",
        "/opt/portlab/.venv/bin/python", "-m", "harness.portlab_remote", "status", job_id],
        root=root, timeout=30).stdout)
    if remote_status.get("state") in {"running", "activating"}:
        raise RuntimeError("cloud worker is still running; collect after it exits")
    result = _ssh(record, ["/usr/bin/env", "PYTHONPATH=/opt/portlab",
                           "/opt/portlab/.venv/bin/python", "-m", "harness.portlab_remote",
                           "collect", job_id], root=root, timeout=600)
    manifest = json.loads(result.stdout)
    if not isinstance(manifest.get("files"), dict) or not manifest["files"]:
        raise ValueError("remote collection manifest is empty")
    _verify_artifact_identity(manifest, record)
    local_archive = job / "collected.tar.gz"
    argv = ["scp", "-i", str(job / "id_ed25519"), "-o", "BatchMode=yes", "-o", "IdentitiesOnly=yes",
            "-o", "StrictHostKeyChecking=yes", "-o", f"UserKnownHostsFile={job / 'known_hosts'}",
            f"portlab@{record['ip_address']}:{remote_dir}/artifacts.tar.gz", str(local_archive)]
    subprocess.run(argv, check=True, timeout=600, env={"PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
        "HOME": str(Path.home()), "LANG": "C.UTF-8"}, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    extraction = job / "collected"
    _verify_and_extract(local_archive, manifest, extraction, expected=record)
    record["artifact_manifest"] = manifest
    record["collection_status"] = "collected"
    record["workflow_status"] = remote_status.get("state", manifest.get("state"))
    if remote_status.get("state") in {"blocked", "failed"}:
        record["status"] = remote_status["state"]
    elif manifest.get("state") in {"accepted", "no_worthwhile_hotspot", "completed"}:
        record["status"] = manifest["state"]
    else:
        record["status"] = "failed"
    record["collected_at"] = time.time()
    _atomic_json(job / "job.json", record)
    if delete_success and manifest.get("state") in {"accepted", "no_worthwhile_hotspot", "completed"}:
        _destroy_locked(job_id, client=client, root=root)
        return load_job(job_id, root)
    return record


def _verify_artifact_identity(manifest, record):
    expected = {"schema_version": 1, "job_id": record.get("job_id"),
                "project_id": record.get("project_id"), "run_id": record.get("run_id"),
                "worker_config_hash": record.get("worker_config_hash")}
    for field, value in expected.items():
        if manifest.get(field) != value:
            raise ValueError(f"cloud collection {field} does not match the local job record")


def _verify_and_extract(local_archive, manifest, extraction, *, expected=None):
    local_archive, extraction = Path(local_archive), Path(extraction)
    if hashlib.sha256(local_archive.read_bytes()).hexdigest() != manifest.get("archive_sha256"):
        raise ValueError("collected cloud artifact archive failed its SHA-256 check")
    if extraction.is_symlink():
        raise ValueError("cloud collection directory cannot be a symlink")
    shutil.rmtree(extraction, ignore_errors=True)
    extraction.mkdir(mode=0o700)
    with tarfile.open(local_archive, "r:gz") as archive:
        members = archive.getmembers()
        names = [member.name for member in members]
        if len(names) != len(set(names)) or set(names) != set(manifest["files"]):
            raise ValueError("cloud artifact archive does not match its manifest")
        for member in members:
            path = PurePosixPath(member.name)
            if path.is_absolute() or ".." in path.parts or not member.isfile() or member.issym() or member.islnk():
                raise ValueError("cloud artifacts contain an unsafe archive entry")
            if member.size > 512 * 1024 * 1024:
                raise ValueError("cloud artifact file exceeds the 512 MiB limit")
        if sum(member.size for member in members) > 2 * 1024 * 1024 * 1024:
            raise ValueError("cloud artifact archive exceeds the 2 GiB extraction limit")
        archive.extractall(extraction, filter="data")
    for name, digest in manifest["files"].items():
        path = extraction.joinpath(*PurePosixPath(name).parts)
        if not path.is_file() or path.is_symlink() or hashlib.sha256(path.read_bytes()).hexdigest() != digest:
            raise ValueError(f"collected artifact failed its file hash: {name}")
    _verify_git_history(extraction, manifest, expected=expected)
    _verify_accepted_wheel(extraction, manifest)


def _verify_accepted_wheel(extraction, manifest):
    """Do not delete an accepted VM after collecting an intermediate build."""
    if manifest.get("state") != "accepted":
        return
    report = json.loads((Path(extraction) / "report.json").read_text())
    accepted = next((event.get("payload", {}) for event in reversed(report.get("project_results", []))
                     if event.get("payload", {}).get("accepted_commit")), None)
    if accepted is None:
        return  # Legacy module runs have a different, independently checked report.
    verification = accepted.get("verification", {}).get("wheel", {})
    value, digest = verification.get("final_wheel"), verification.get("final_wheel_sha256")
    if not isinstance(value, str) or not isinstance(digest, str):
        raise ValueError("accepted project report is missing its final wheel identity")
    name = "wheels/" + PurePosixPath(value).name
    wheel = Path(extraction) / name
    if (manifest.get("files", {}).get(name) != digest or not wheel.is_file() or
            wheel.is_symlink() or hashlib.sha256(wheel.read_bytes()).hexdigest() != digest):
        raise ValueError("collected wheel differs from the accepted final wheel")


def _verify_git_history(extraction, manifest, *, expected=None):
    """Verify the collected bundle and, on acceptance, the squash/checkpoint refs."""
    bundle = Path(extraction) / "project.bundle"
    report_path = Path(extraction) / "report.json"
    if not bundle.is_file() or bundle.is_symlink() or not report_path.is_file():
        raise ValueError("cloud collection is missing the project bundle or run report")
    report = json.loads(report_path.read_text())
    state = manifest.get("state")
    if report.get("state") != state:
        raise ValueError("cloud collection state differs from its signed artifact manifest")
    if expected is not None:
        project = report.get("project", {})
        if (project.get("id") != expected.get("project_id") or
                project.get("source_hash") != expected.get("source_hash") or
                project.get("guide_hash") != expected.get("guide_hash")):
            raise ValueError("collected report does not match the pinned project, source, and guide")
    with tempfile.TemporaryDirectory(prefix="portlab-bundle-verify-") as directory:
        home = Path(directory) / "home"
        home.mkdir()
        bare = Path(directory) / "project.git"
        env = {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "HOME": str(home),
               "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null",
               "GIT_TERMINAL_PROMPT": "0"}

        def git(*args, timeout=120):
            return subprocess.run(["git", "-c", "core.hooksPath=/dev/null",
                "-c", "credential.helper=", *args], env=env, cwd=directory,
                capture_output=True, text=True, timeout=timeout)

        try:
            if git("init", "--bare", "--quiet", str(bare)).returncode:
                raise ValueError("could not initialize a temporary repository to verify cloud history")
            fetched = git("-C", str(bare), "fetch", "--quiet", "--no-tags",
                          str(bundle), "+refs/*:refs/*")
            if fetched.returncode:
                raise ValueError("collected project bundle could not be fetched")
            if git("-C", str(bare), "fsck", "--full", "--strict").returncode:
                raise ValueError("collected project bundle failed Git object integrity checks")
            refs_result = git("-C", str(bare), "for-each-ref", "--format=%(refname) %(objectname)")
            if refs_result.returncode:
                raise ValueError("could not enumerate collected project refs")
            refs = {}
            for line in refs_result.stdout.splitlines():
                ref, object_id = line.split(" ", 1)
                refs[ref] = object_id
            if not refs:
                raise ValueError("collected project bundle contains no refs")
            if state != "accepted":
                return

            accepted = [event.get("payload", {}) for event in report.get("project_results", [])
                        if isinstance(event, dict) and event.get("payload", {}).get("accepted_commit")]
            run_id = manifest.get("run_id")
            run = report.get("run")
            if (not isinstance(run_id, str) or not re.fullmatch(r"[a-f0-9]{12}", run_id) or
                    not isinstance(run, dict) or run.get("id") != run_id or run.get("state") != "accepted"):
                raise ValueError("accepted cloud run has no matching persisted workflow receipt")
            if accepted:
                if len(accepted) != 1:
                    raise ValueError("accepted cloud run must contain exactly one acceptance receipt")
                receipt = accepted[0]
                commit, base = receipt.get("accepted_commit"), receipt.get("integration_base")
                task = receipt.get("task")
                if not isinstance(task, str):
                    raise ValueError("accepted cloud run has an invalid Git acceptance receipt")
                task_name = PurePosixPath(task).name
            else:
                # Older remote collectors persisted run.state and the Git bundle
                # but omitted the project_result event. Bind the expected squash
                # message and checkpoint ref to the run ID, then derive its base
                # from the accepted main commit's sole parent.
                task_name = "project-worker-" + run_id
                checkpoint_ref = "refs/heads/port/" + task_name
                main_ref = refs.get("refs/heads/main")
                if not main_ref or checkpoint_ref not in refs:
                    raise ValueError("accepted squash commit or checkpoint branch is missing from the bundle")
                subject = git("-C", str(bare), "log", "-1", "--format=%s", main_ref)
                parents = git("-C", str(bare), "rev-list", "--parents", "-n", "1", main_ref)
                parent_ids = parents.stdout.strip().split()[1:] if not parents.returncode else []
                if subject.returncode or subject.stdout.strip() != "PortLab accept " + task_name or len(parent_ids) != 1:
                    raise ValueError("accepted main commit does not match the persisted workflow receipt")
                commit, base = main_ref, parent_ids[0]
            if (not isinstance(commit, str) or not re.fullmatch(r"(?:[a-f0-9]{40}|[a-f0-9]{64})", commit) or
                    not isinstance(base, str) or not re.fullmatch(r"(?:[a-f0-9]{40}|[a-f0-9]{64})", base) or
                    not re.fullmatch(r"project-worker-[a-f0-9]{12}", task_name)):
                raise ValueError("accepted cloud run has an invalid Git acceptance receipt")
            checkpoint_ref = "refs/heads/port/" + task_name
            if refs.get("refs/heads/main") != commit or checkpoint_ref not in refs:
                raise ValueError("accepted squash commit or checkpoint branch is missing from the bundle")
            for oid in (commit, base):
                if git("-C", str(bare), "cat-file", "-e", oid + "^{commit}", timeout=30).returncode:
                    raise ValueError("accepted cloud run references a commit missing from the bundle")
            for ref in ("refs/heads/main", checkpoint_ref):
                ancestor = git("-C", str(bare), "merge-base", "--is-ancestor", base, ref, timeout=30)
                if ancestor.returncode:
                    raise ValueError("accepted integration base is not preserved in the bundle history")
        except subprocess.TimeoutExpired as error:
            raise ValueError("Git history verification timed out") from error


def destroy(job_id, *, client=None, root=ROOT):
    with _local_lock(root):
        return _destroy_locked(job_id, client=client, root=root)


def _destroy_locked(job_id, *, client=None, root=ROOT):
    record = load_job(job_id, root)
    provider = client or (DigitalOcean() if record.get("droplet_id") or record.get("ssh_key_id") else None)
    if record.get("droplet_id"):
        provider.droplet_delete(record["droplet_id"])
    if record.get("ssh_key_id"):
        provider.key_delete(record["ssh_key_id"])
    job = _job_root(job_id, root)
    for name in ("id_ed25519", "id_ed25519.pub", "known_hosts"):
        (job / name).unlink(missing_ok=True)
    record["status"] = "destroyed"
    record["destroyed_at"] = time.time()
    _atomic_json(job / "job.json", record)
    return record
