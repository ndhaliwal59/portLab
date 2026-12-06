"""Single-job DigitalOcean provisioning. The VM controller owns the run."""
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
import selectors
import sys
import shlex
import shutil
import subprocess
import tarfile
import tempfile
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from .database_url import valid_database_url
from .runtime import ROOT, StreamingRedactor, redact_bytes
from .vm_feed import feed_stamp, format_feed_line


DEFAULTS = {"region": "nyc3", "size": "s-4vcpu-8gb", "image": "ubuntu-24-04-x64"}
API = "https://api.digitalocean.com/v2"
JOB_RE = re.compile(r"^[a-f0-9]{12}$")
_JOURNAL_CURSOR = re.compile(r"^[A-Za-z0-9_=;:+./-]{1,1024}$")
_VM_LOG_POLL_SECONDS = 5
MAX_USER_DATA = 64 * 1024
CONTROLLED_ROOTS = ("harness", "scripts", "tests", "docs")
CONTROLLED_FILES = ("pyproject.toml", "requirements.in", "requirements.lock", "rust-toolchain.toml",
                    "AGENTS.md", ".python-version")


class DigitalOcean:
    """Small standard-library API client. The token is never put in arguments."""

    def __init__(self, token=None, *, opener=urlopen, base_url=API):
        self.token = token if token is not None else (
            os.environ.get("DIGITALOCEAN_TOKEN") or os.environ.get("DIGITAL_OCEAN_TOKEN"))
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
            raise ValueError("DIGITAL_OCEAN_TOKEN, DIGITALOCEAN_TOKEN, or ~/.config/portlab/digitalocean_token is required locally")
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
        image_value = int(image) if str(image).isdigit() else image
        return self.request("POST", "/droplets", {"name": name, "region": region,
            "size": size, "image": image_value, "ssh_keys": [int(key_id)],
            "user_data": user_data, "tags": ["portlab", "portlab-job:" + name]})["droplet"]

    def droplet_delete(self, droplet_id):
        return self.request("DELETE", f"/droplets/{int(droplet_id)}")

    def droplet_action(self, droplet_id, action_type, **extra):
        body = {"type": action_type, **extra}
        return self.request("POST", f"/droplets/{int(droplet_id)}/actions", body).get("action", {})

    def image_delete(self, image_id):
        return self.request("DELETE", f"/images/{int(image_id)}")

    def image_action(self, image_id, action_type, **extra):
        return self.request("POST", f"/images/{int(image_id)}/actions",
                            {"type": action_type, **extra}).get("action", {})

    def list_droplet_snapshots(self, droplet_id):
        """Image ids come from the droplet snapshot list, not the action resource id."""
        query = urlencode({"per_page": 200})
        return self.request("GET", f"/droplets/{int(droplet_id)}/snapshots?{query}").get("snapshots", [])

    def get_action(self, action_id):
        return self.request("GET", f"/actions/{int(action_id)}").get("action", {})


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
    """Publish one complete JSON document.

    Each writer uses its own temporary file. A shared ``name.tmp`` lets one
    writer truncate the other's bytes and then rename them, which is how a
    status poll replaced an approved job record with a stale snapshot.
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(f".{path.name}.{os.getpid()}.{os.urandom(8).hex()}.tmp")
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, "w") as target:
            json.dump(value, target, indent=2, sort_keys=True)
            target.write("\n")
        os.replace(temp, path)
    except Exception:
        try:
            os.unlink(temp)
        except FileNotFoundError:
            pass
        raise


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
        # Other PortLab backends also persist run records under runs/cloud.
        # Only reserve the single-worker VM slot for records carrying the
        # cloud resource configuration written by cloud.run().
        if not all(isinstance(record.get(field), str) and record[field]
                   for field in ("region", "size", "image")):
            continue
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
        extra_test_support = name in {
            "harness/test_support/construct-2.10.70-tests.tar.gz",
            "harness/test_support/toml-0.10.2-corpus.tar.gz",
            "harness/test_support/jmespath-1.1.0-tests.tar.gz",
        }
        if name != ".python-version" and path.suffix not in {".py", ".rs", ".toml", ".lock", ".md", ".json", ".txt", ".rst", ".yml", ".yaml", ".sh", ".xml", ".idx", ".ini", ".in"} and not extra_test_support:
            continue
        paths.append((name, path))
    if not any(name == "harness/cli.py" for name, _ in paths):
        raise RuntimeError("harness/cli.py is required in the cloud source bundle")
    return paths


def create_source_bundle(destination, root=ROOT, *, config_text=None):
    destination = Path(destination)
    files = _source_files(root)
    hashes = {}
    with tarfile.open(destination, "w:gz", format=tarfile.PAX_FORMAT) as bundle:
        for name, path in files:
            content = (config_text.encode() if name == 'harness/config.toml' and config_text is not None
                       else path.read_bytes())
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


def droplet_boot_ready(*, marker_exists, cloud_init_status):
    """A marker baked into the image is not this boot's ready signal."""
    return bool(marker_exists) and str(cloud_init_status).strip() == "status: done"


def _cloud_init_status_line(status):
    for line in str(status or "").splitlines():
        if line.strip().startswith("status:"):
            return line.strip()
    return str(status or "").strip()


def readiness_log_reason(previous_status, status, seconds_since_log):
    """Log cloud-init when its status changes, otherwise at most once a minute."""
    previous_status = _cloud_init_status_line(previous_status)
    status = _cloud_init_status_line(status)
    if status != previous_status:
        return "status"
    if seconds_since_log >= 60:
        return "heartbeat"
    return None


def bake_cleanup_commands():
    """Scrub through the sudo-limited helper. The helper's file list is fixed."""
    return [["/usr/bin/sudo", "-n", "/usr/local/sbin/portlab-cloud-init", "scrub"]]


def image_registry_path(root=ROOT):
    return Path(root) / ".toolchain" / "cloud-images.json"


def load_image_registry(root=ROOT):
    path = image_registry_path(root)
    if not path.exists():
        return {"schema_version": 1, "regions": {}}
    if path.is_symlink() or not path.is_file():
        raise ValueError("toolchain image registry is unsafe")
    data = json.loads(path.read_text())
    if data.get("schema_version") != 1 or not isinstance(data.get("regions"), dict):
        raise ValueError("toolchain image registry is invalid")
    return data


def toolchain_fingerprint(root=ROOT):
    from scripts.bootstrap_linux import stamp_identity
    return stamp_identity(Path(root))


def promote_registered_image(region, *, image_id, minimum_disk_gb, size, fingerprint,
                             snapshot_name, root=ROOT):
    """Publish one verified image. The previous snapshot id is kept and not deleted."""
    registry = load_image_registry(root)
    current = registry["regions"].get(region) or {}
    image_id = str(image_id)
    entry = {"image_id": image_id, "snapshot_name": snapshot_name,
             "minimum_disk_gb": int(minimum_disk_gb), "size": size,
             "fingerprint": fingerprint, "verified_at": _utc_stamp()}
    if current.get("image_id") and current["image_id"] != image_id:
        entry["previous_image_id"] = current["image_id"]
    elif current.get("previous_image_id"):
        entry["previous_image_id"] = current["previous_image_id"]
    registry["regions"][region] = entry
    path = image_registry_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    _atomic_json(path, registry)
    return entry


def _matching_registered_image(region, configured=None, *, root=ROOT):
    """Verification belongs to the image contents; regions are deployment locations."""
    entries = load_image_registry(root)["regions"]
    fingerprint = toolchain_fingerprint(root)
    candidates = sorted(entries.items(), key=lambda item: (item[0] != region, item[0]))
    return next(((origin, entry) for origin, entry in candidates
                 if isinstance(entry, dict) and entry.get("image_id")
                 and entry.get("fingerprint") == fingerprint
                 and (not configured or str(entry["image_id"]) == str(configured))), None)


def require_verified_image(region, configured=None, *, root=ROOT):
    """Select a matching verified image, including one baked in another region."""
    if not isinstance(region, str) or not region:
        raise RuntimeError("a DigitalOcean region is required before creating a droplet")
    match = _matching_registered_image(region, configured, root=root)
    if match:
        return str(match[1]["image_id"])
    entries = load_image_registry(root)["regions"].values()
    if not any(isinstance(entry, dict) and entry.get("image_id") for entry in entries):
        raise RuntimeError(f"no verified toolchain image is registered for {region}")
    if configured and _matching_registered_image(region, root=root):
        raise RuntimeError("configured image does not match the verified toolchain image")
    raise RuntimeError("registered toolchain image does not match the current toolchain fingerprint")


def ensure_image_available(client, image_id, region, *, transfer=False, sleep=time.sleep):
    image = client.image(str(image_id))
    if region not in (image.get("regions") or []):
        if not transfer:
            raise RuntimeError("the verified toolchain image is unavailable in the selected region")
        print(f"portlab: adding verified image {image_id} to {region}", file=sys.stderr, flush=True)
        action = client.image_action(image_id, "transfer", region=region)
        if not action.get("id"):
            raise RuntimeError("image transfer returned no action ID")
        _wait_action(client, action, sleep=sleep)
        image = client.image(str(image_id))
        if region not in (image.get("regions") or []):
            raise RuntimeError("image transfer completed but the image is unavailable in the selected region")
    return image


def cloud_config(public_key, root=ROOT, *, prebaked=False):
    """Generate secret-free, bounded cloud-init user-data."""
    if not isinstance(public_key, str) or not public_key.startswith("ssh-ed25519 ") or "\n" in public_key:
        raise ValueError("a single OpenSSH Ed25519 public key is required")
    helper = (Path(root) / "scripts/portlab_cloud_init.py").read_text()
    starter = (Path(root) / "scripts/portlab_start.py").read_text()
    controller = (Path(root) / "scripts/portlab_controller.py").read_text()
    config = """#cloud-config
users:
  - name: portlab
    gecos: PortLab controller
    groups: [adm]
    shell: /bin/bash
    sudo: ["ALL=(root) NOPASSWD: /usr/local/sbin/portlab-start, /usr/local/sbin/portlab-cloud-init, /usr/local/sbin/portlab-controller"]
    lock_passwd: true
    ssh_authorized_keys:
      - %s
%s
bootcmd:
  - [systemctl, mask, --now, apt-daily.timer]
  - [systemctl, mask, --now, apt-daily-upgrade.timer]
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
      portlab ALL=(root) NOPASSWD: /usr/local/sbin/portlab-start, /usr/local/sbin/portlab-cloud-init, /usr/local/sbin/portlab-controller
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
  - path: /usr/local/sbin/portlab-controller
    owner: root:root
    permissions: '0755'
    content: |
%s
runcmd:
  - [systemctl, daemon-reload]
  - [systemctl, enable, --now, portlab-bootstrap.service]
  - [apparmor_parser, -r, -W, /etc/apparmor.d/portlab-bwrap]
  - [systemctl, reload, ssh]
""" % (json.dumps(public_key),
       "" if prebaked else """package_update: true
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
""",
       "\n".join("      " + row for row in helper.rstrip().splitlines()),
       "\n".join("      " + row for row in starter.rstrip().splitlines()),
       "\n".join("      " + row for row in controller.rstrip().splitlines()))
    if len(config.encode()) > MAX_USER_DATA:
        raise ValueError("generated cloud-init data exceeds DigitalOcean's 64 KiB limit")
    return config


def _utc_stamp():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _vm_log_path(job_id, root=ROOT):
    return _job_root(job_id, root) / "vm.log"


def _append_vm_log(job_id, root, data):
    """Append already-bounded VM activity. Credentials are redacted first."""
    if isinstance(data, str):
        data = data.encode()
    data = redact_bytes(data)
    if not data:
        return
    job = _job_root(job_id, root)
    if not job.is_dir() or job.is_symlink():
        return
    path = job / "vm.log"
    if path.is_symlink():
        raise RuntimeError("VM log must not be a symbolic link")
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600)
    try:
        os.fchmod(fd, 0o600)
        view = memoryview(data)
        while view:
            written = os.write(fd, view)
            if written <= 0:
                raise OSError("could not append the VM log")
            view = view[written:]
    finally:
        os.close(fd)


def _append_vm_detail_log(job_id, root, data):
    """Append raw worker output and evidence for offline inspection."""
    if isinstance(data, str):
        data = data.encode()
    data = redact_bytes(data)
    if not data:
        return
    job = _job_root(job_id, root)
    if not job.is_dir() or job.is_symlink():
        return
    path = job / "vm-detail.log"
    if path.is_symlink():
        raise RuntimeError("VM detail log must not be a symbolic link")
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600)
    try:
        os.fchmod(fd, 0o600)
        view = memoryview(data)
        while view:
            written = os.write(fd, view)
            if written <= 0:
                raise OSError("could not append the VM detail log")
            view = view[written:]
    finally:
        os.close(fd)


def _note_vm_log(job_id, root, message):
    _append_vm_log(job_id, root, f"{_utc_stamp()} # {message}\n")


def _ensure_vm_log(job_id, root=ROOT):
    """Create the local stream file once and print its path for tail -f."""
    job = _job_root(job_id, root)
    if not job.is_dir() or job.is_symlink():
        return None
    marker = job / "stream-vm-log"
    if marker.is_symlink():
        raise RuntimeError("VM log marker must not be a symbolic link")
    if not marker.exists():
        fd = os.open(marker, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        os.fchmod(fd, 0o600)
        os.close(fd)
        _note_vm_log(job_id, root, f"streaming VM activity for {job_id}")
        detail = job / "vm-detail.log"
        print(f"portlab: VM feed {job / 'vm.log'} (detail: {detail})", file=sys.stderr, flush=True)
    return job / "vm.log"


def _ssh_should_stream(record, remote_args, root, capture):
    if not capture or not isinstance(remote_args, list):
        return False
    job = _job_root(record["job_id"], root)
    if not (job / "stream-vm-log").is_file() or (job / "stream-vm-log").is_symlink():
        return False
    if "portlab-controller" in remote_args and "activity" in remote_args:
        return False
    if "harness.portlab_remote" in remote_args and ({"status", "logs"} & set(remote_args)):
        return False
    return True


def _ssh_argv(record, root=ROOT):
    job = _job_root(record["job_id"], root)
    return ["ssh", "-i", str(job / "id_ed25519"), "-o", "BatchMode=yes",
            "-o", "IdentitiesOnly=yes", "-o", "StrictHostKeyChecking=yes",
            "-o", f"UserKnownHostsFile={job / 'known_hosts'}",
            "-o", "ConnectTimeout=15", f"portlab@{record['ip_address']}"]


def _ssh_env():
    return {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "HOME": str(Path.home()), "LANG": "C.UTF-8"}


def _ssh(record, remote_args, *, root=ROOT, input_data=None, timeout=120, capture=True, check=True,
         note=True):
    argv = [*_ssh_argv(record, root), shlex.join(remote_args)]
    if note and _ssh_should_stream(record, remote_args, root, capture):
        return _ssh_stream(record, remote_args, argv, input_data=input_data, timeout=timeout,
                           check=check, root=root)
    try:
        return subprocess.run(argv, input=input_data, stdout=subprocess.PIPE if capture else None,
            stderr=subprocess.PIPE if capture else None, timeout=timeout,
            env=_ssh_env(), check=check)
    except subprocess.TimeoutExpired as error:
        raise RuntimeError("SSH operation timed out; the cloud job can be resumed") from error
    except subprocess.CalledProcessError as error:
        output = redact_bytes((error.stderr or b"")[-1500:]).decode(errors="replace")
        raise RuntimeError("SSH operation failed: " + output) from None


def _ssh_stream(record, remote_args, argv, *, input_data, timeout, check, root):
    """Run one SSH command and append its output to the local VM log as it arrives."""
    _note_vm_log(record["job_id"], root, "ssh " + shlex.join(remote_args))
    proc = subprocess.Popen(argv, stdin=subprocess.PIPE if input_data is not None else subprocess.DEVNULL,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=_ssh_env())
    writer = StreamingRedactor(lambda data: _append_vm_detail_log(record["job_id"], root, data))
    stdout, stderr = bytearray(), bytearray()
    selector = selectors.DefaultSelector()
    selector.register(proc.stdout, selectors.EVENT_READ, "stdout")
    selector.register(proc.stderr, selectors.EVENT_READ, "stderr")
    deadline = time.monotonic() + timeout
    timed_out = False
    try:
        if input_data is not None:
            try:
                proc.stdin.write(input_data)
                proc.stdin.close()
            except BrokenPipeError:
                pass
        while selector.get_map():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                timed_out = True
                break
            for key, _ in selector.select(timeout=min(0.2, remaining)):
                chunk = key.fileobj.read1(65536)
                if not chunk:
                    selector.unregister(key.fileobj)
                    continue
                writer.write(chunk)
                if key.data == "stdout":
                    stdout.extend(chunk)
                elif len(stderr) < 2_000_000:
                    stderr.extend(chunk[:2_000_000 - len(stderr)])
        if timed_out:
            raise RuntimeError("SSH operation timed out; the cloud job can be resumed")
        returncode = proc.wait(timeout=5)
    finally:
        writer.flush()
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)
        selector.close()
        proc.stdout.close()
        proc.stderr.close()
        if proc.stdin and not proc.stdin.closed:
            proc.stdin.close()
    if check and returncode != 0:
        output = redact_bytes(bytes(stderr or stdout)[-1500:]).decode(errors="replace")
        raise RuntimeError("SSH operation failed: " + output)
    return subprocess.CompletedProcess(argv, returncode, bytes(stdout), bytes(stderr))


def _vm_log_state(job_id, root=ROOT):
    path = _job_root(job_id, root) / "vm-log.state.json"
    empty = {"after_seq": 0, "after_cursor": "", "activity_offset": 0, "boot_copied": False,
             "last_state": "", "last_error": "", "journal_noted": False, "package_ready": False}
    if not path.is_file() or path.is_symlink():
        return empty
    try:
        value = json.loads(path.read_text())
    except (OSError, ValueError):
        return empty
    if not isinstance(value, dict):
        return empty
    after_seq = value.get("after_seq", 0)
    activity_offset = value.get("activity_offset", 0)
    cursor = value.get("after_cursor", "")
    if not isinstance(after_seq, int) or after_seq < 0:
        after_seq = 0
    if not isinstance(activity_offset, int) or activity_offset < 0:
        activity_offset = 0
    if not isinstance(cursor, str) or (cursor and not _JOURNAL_CURSOR.fullmatch(cursor)):
        cursor = ""
    return {"after_seq": after_seq, "after_cursor": cursor, "activity_offset": activity_offset,
            "boot_copied": value.get("boot_copied") is True,
            "last_state": value.get("last_state") if isinstance(value.get("last_state"), str) else "",
            "last_error": value.get("last_error") if isinstance(value.get("last_error"), str) else "",
            "journal_noted": value.get("journal_noted") is True,
            "package_ready": value.get("package_ready") is True}


def _save_vm_log_state(job_id, root, state):
    _atomic_json(_job_root(job_id, root) / "vm-log.state.json", state)


def _pull_remote_store_events(record, after_seq, *, root=ROOT):
    """Fetch a batch of run events from the droplet store without remote log formatting."""
    run_id = record.get("run_id")
    if not isinstance(run_id, str) or not re.fullmatch(r"[a-f0-9]{12}", run_id):
        return []
    if not isinstance(after_seq, int) or after_seq < 0:
        raise ValueError("invalid event cursor")
    script = (
        "from pathlib import Path\n"
        "from harness.store import Store\n"
        "import json\n"
        f"run_id={json.dumps(run_id)}\n"
        f"after_seq={after_seq}\n"
        "store=Store(Path('/opt/portlab/runs'))\n"
        "try:\n"
        "  fresh=[e for e in store.events(run_id) if e['seq']>after_seq][:50]\n"
        "finally:\n"
        "  store.close()\n"
        "print(json.dumps(fresh, separators=(',', ':')))\n"
    )
    result = _ssh(record, ["/usr/bin/env", "PYTHONPATH=/opt/portlab",
                           "/opt/portlab/.venv/bin/python", "-c", script],
                  root=root, timeout=60)
    events = json.loads(result.stdout)
    if not isinstance(events, list):
        raise ValueError("remote event batch is malformed")
    return events


def _append_remote_events_feed(record, state, events, *, root=ROOT):
    """Format controller-owned store events into the local VM log streams."""
    if not events:
        return 0
    job_id = record["job_id"]
    feed_parts = []
    detail_parts = []
    for event in events:
        if not isinstance(event, dict):
            continue
        stamp = feed_stamp(event.get("at"))
        text = json.dumps(event, sort_keys=True, separators=(",", ":"))
        if len(text) > 64_000:
            text = text[:64_000] + "...[truncated]"
        detail_parts.append(f"{stamp} event {text}\n")
        try:
            line = format_feed_line(event)
        except (AttributeError, TypeError, ValueError):
            line = None
        if line:
            feed_parts.append(f"{stamp} {line}\n")
    if feed_parts:
        _append_vm_log(job_id, root, "".join(feed_parts))
    if detail_parts:
        _append_vm_detail_log(job_id, root, "".join(detail_parts))
    next_seq = max(event["seq"] for event in events if isinstance(event.get("seq"), int))
    if next_seq > state["after_seq"]:
        state["after_seq"] = next_seq
    state["last_error"] = ""
    _save_vm_log_state(job_id, root, state)
    return len(events)


def _sync_vm_activity(record, root=ROOT):
    """Pull new remote events, journal lines, and the boot log into the local stream."""
    if not record.get("ip_address") or not record.get("job_id"):
        return
    job_id = record["job_id"]
    state = _vm_log_state(job_id, root)
    args = ["/usr/bin/env", "PYTHONPATH=/opt/portlab",
            "/opt/portlab/.venv/bin/python", "-m", "harness.portlab_remote",
            "logs", job_id, "--after-seq", str(state["after_seq"])]
    if state["after_cursor"]:
        args.extend(["--after-cursor", state["after_cursor"]])
    args.extend(["--activity-offset", str(state.get("activity_offset", 0))])
    if not state["boot_copied"]:
        args.append("--boot")
    try:
        result = _ssh(record, args, root=root, timeout=60)
        payload = json.loads(result.stdout)
    except (RuntimeError, OSError, ValueError) as error:
        message = redact_bytes(str(error).encode())[:300].decode(errors="replace")
        try:
            if _pull_controller_activity(record, root=root):
                return
        except (RuntimeError, OSError, ValueError):
            pass
        try:
            events = _pull_remote_store_events(record, state["after_seq"], root=root)
            if _append_remote_events_feed(record, state, events, root=root):
                return
        except (RuntimeError, OSError, ValueError):
            pass
        if message != state.get("last_error"):
            state["last_error"] = message
            _save_vm_log_state(job_id, root, state)
            _note_vm_log(job_id, root, "log sync failed: " + message)
        return
    if not isinstance(payload, dict):
        return
    archive = payload.get('archive_status')
    if isinstance(archive, dict) and archive.get('status') in {'uploading', 'complete', 'incomplete', 'failed', 'timed_out', 'skipped'}:
        with _local_lock(root, blocking=True):
            current = load_job(job_id, root)
            if not current.get('archive_verified'):
                current['archive_status'] = archive['status']
            current['archive_attempt_status'] = archive['status']
            current['archive_detail'] = archive
            _atomic_json(_job_root(job_id, root) / 'job.json', current)
    feed = payload.get("feed") if isinstance(payload.get("feed"), list) else []
    feed_text = "".join(line for line in feed if isinstance(line, str) and line.endswith("\n"))
    detail = payload.get("detail") if isinstance(payload.get("detail"), str) else ""
    lines = payload.get("lines") if isinstance(payload.get("lines"), list) else []
    if not feed_text and lines:
        for line in lines:
            if not isinstance(line, str) or " event " not in line:
                continue
            stamp, _, body = line.partition(" event ")
            try:
                event = json.loads(body)
            except json.JSONDecodeError:
                continue
            formatted = format_feed_line(event)
            if formatted:
                feed_text += f"{stamp.strip()} {formatted}\n"
    if not detail:
        activity = payload.get("activity") if isinstance(payload.get("activity"), str) else ""
        parts = []
        parts.extend(line if str(line).endswith("\n") else str(line) + "\n"
                     for line in lines if isinstance(line, str))
        if activity:
            parts.append(activity if activity.endswith("\n") else activity + "\n")
        detail = "".join(parts)
    boot = payload.get("boot") if isinstance(payload.get("boot"), str) else ""
    if boot and not state["boot_copied"]:
        detail = "".join(f"{_utc_stamp()} boot {line}\n" for line in boot.splitlines()) + detail
        state["boot_copied"] = True
    elif payload.get("boot_read") is True:
        state["boot_copied"] = True
    remote_state = payload.get("state")
    if isinstance(remote_state, str) and remote_state and remote_state != state.get("last_state"):
        feed_text += f"{_utc_stamp()} state remote {remote_state}\n"
        state["last_state"] = remote_state
    journal_error = payload.get("journal_error")
    if isinstance(journal_error, str) and journal_error and not state.get("journal_noted"):
        feed_text += f"{_utc_stamp()} # journal unavailable: {journal_error[:200]}\n"
        state["journal_noted"] = True
    if feed_text:
        _append_vm_log(job_id, root, feed_text)
    if detail:
        _append_vm_detail_log(job_id, root, detail)
    next_seq = payload.get("next_seq", state["after_seq"])
    cursor = payload.get("cursor", state["after_cursor"])
    if isinstance(next_seq, int) and next_seq >= state["after_seq"]:
        state["after_seq"] = next_seq
    if isinstance(cursor, str) and (cursor == "" or _JOURNAL_CURSOR.fullmatch(cursor)):
        state["after_cursor"] = cursor
    activity_offset = payload.get("activity_offset", state.get("activity_offset", 0))
    if isinstance(activity_offset, int) and activity_offset >= state.get("activity_offset", 0):
        state["activity_offset"] = activity_offset
    if "controller package-ready" in feed_text or "controller package-ready" in detail:
        state["package_ready"] = True
    state["last_error"] = ""
    _save_vm_log_state(job_id, root, state)


def _pull_controller_activity(record, root=ROOT):
    """Read activity.log before the virtualenv exists and the logs command can run."""
    job_id = record["job_id"]
    state = _vm_log_state(job_id, root)
    offset = state.get("activity_offset", 0)
    result = _ssh(record, ["/usr/bin/sudo", "-n", "/usr/local/sbin/portlab-controller",
                           "activity", job_id, str(offset)], root=root, timeout=30)
    data = result.stdout or b""
    if not data:
        return False
    text = data.decode(errors="replace")
    _append_vm_log(job_id, root, text if text.endswith("\n") else text + "\n")
    _append_vm_detail_log(job_id, root, text if text.endswith("\n") else text + "\n")
    state["activity_offset"] = offset + len(data)
    if "controller package-ready" in text:
        state["package_ready"] = True
    state["last_error"] = ""
    _save_vm_log_state(job_id, root, state)
    return True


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


def _read_database_url():
    """External Render Postgres URL. Empty until the operator sets DATABASE_URL."""
    value = os.environ.get("DATABASE_URL", "").strip()
    if not value:
        return ""
    if not valid_database_url(value):
        raise ValueError("DATABASE_URL has an unexpected format")
    return value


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


def _resolve_droplet_size(client, region_slug, size_slug):
    """Map a logical size slug to one DigitalOcean accepts in region_slug."""
    region = client.region(region_slug)
    if not region.get("slug"):
        raise RuntimeError(f"unknown DigitalOcean region: {region_slug}")
    if not region.get("available"):
        raise RuntimeError(f"DigitalOcean region is not available: {region_slug}")
    region_sizes = region.get("sizes") or []
    size = client.size(size_slug)
    if size.get("available") and region_slug in (size.get("regions") or []):
        return size_slug
    if size_slug in region_sizes:
        return size_slug
    candidates = [] if size_slug.endswith(("-amd", "-intel")) else [size_slug + "-intel"]
    for candidate in candidates:
        candidate_size = client.size(candidate)
        if (candidate in region_sizes or (candidate_size.get("available") and
                region_slug in (candidate_size.get("regions") or []))):
            return candidate
    if region_sizes:
        needle = size_slug.removeprefix("s-")
        examples = [slug for slug in region_sizes if needle in slug][:6]
        hint = ", ".join(examples or region_sizes[:6])
        raise RuntimeError(
            "configured DigitalOcean region and size are not available together "
            f"({region_slug}, {size_slug}); in {region_slug} try: {hint}"
        )
    raise RuntimeError("configured DigitalOcean region and size are not available together")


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
            resolved = _resolve_droplet_size(client, record["region"], record["size"])
            if resolved != record["size"]:
                record["size"] = resolved
                _atomic_json(job / "job.json", record)
            image = client.image(record["image"])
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
                image=record["image"], key_id=record["ssh_key_id"],
                user_data=cloud_config(public, root, prebaked=record["image"] != DEFAULTS["image"]))
        record["droplet_id"] = droplet["id"]
        record["status"] = "droplet_created"
        _atomic_json(job / "job.json", record)
    _wait_active(client, record, root)
    _atomic_json(job / "job.json", record)


def _upload_source_bundle(record, root=ROOT):
    job = _job_root(record["job_id"], root)
    bundle = job / "source.tar.gz"
    if not bundle.exists():
        record["source_manifest"] = create_source_bundle(bundle, root)
        _atomic_json(job / "job.json", record)
    manifest = record["source_manifest"]
    if hashlib.sha256(bundle.read_bytes()).hexdigest() != manifest["bundle_sha256"]:
        raise ValueError("local cloud source bundle changed after creation")
    manifest_file = job / "source-manifest.json"
    _atomic_json(manifest_file, manifest)
    remote = "/var/lib/portlab/jobs/" + record["job_id"]
    _transfer(record, manifest_file, remote + "/source-manifest.json", root=root)
    _transfer(record, bundle, remote + "/source.tar.gz", root=root)
    return manifest


def _source_transfer(record, root=ROOT):
    job = _job_root(record["job_id"], root)
    if record.get("status") != "source_installed":
        manifest = _upload_source_bundle(record, root)
        _ssh(record, ["/usr/bin/sudo", "-n", "/usr/local/sbin/portlab-cloud-init", "install",
                      record["job_id"], manifest["bundle_sha256"]], root=root, timeout=1800)
        record["status"] = "source_installed"
        _atomic_json(job / "job.json", record)
    if record.get("status") != "bootstrapped":
        _ssh(record, ["/usr/bin/sudo", "-n", "/usr/local/sbin/portlab-cloud-init", "bootstrap"],
             root=root, timeout=3600)
    record["status"] = "bootstrapped"
    _atomic_json(job / "job.json", record)


def _upload_job_request(record, root=ROOT):
    job = _job_root(record["job_id"], root)
    request = {"target": record["target"], "version": record.get("version"),
               "test_profile": record.get("test_profile"),
               "workload_file": None, "adapter_file": None, "worker_config_file": None,
               "worker_config_hash": record.get("worker_config_hash")}
    if record.get("stop_after_discovery"):
        request["stop_after_discovery"] = True
    if record.get("recovery_parent_job_id"):
        recovery_path = job / "recovery-input.json"
        digest = hashlib.sha256(recovery_path.read_bytes()).hexdigest()
        if digest != record.get("recovery_sha256"):
            raise ValueError("pinned recovery snapshot changed after provisioning")
        remote = "/var/lib/portlab/jobs/" + record["job_id"] + "/recovery-input.json"
        _transfer(record, recovery_path, remote, root=root)
        request.update(recovery_file=remote, recovery_sha256=digest)
        if record.get('continuation'):
            request['continuation'] = record['continuation']
    if record.get("workflow"):
        request["workflow"] = record["workflow"]
    if record.get("target_workload_hash"):
        local = job / "target-workload.json"
        from .cumulative import read_targets
        _, digest = read_targets(local)
        if digest != record["target_workload_hash"]:
            raise ValueError("pinned target workload changed after provisioning")
        remote = "/var/lib/portlab/jobs/" + record["job_id"] + "/target-workload.json"
        _transfer(record, local, remote, root=root)
        request.update(target_workload_file=remote, target_workload_hash=digest)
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
        if source.resolve() != local.resolve():
            shutil.copyfile(source, local)
        os.chmod(local, 0o600)
        remote = "/var/lib/portlab/jobs/" + record["job_id"] + "/worker-config.toml"
        _transfer(record, local, remote, root=root)
        request["worker_config_file"] = remote
    path = job / "request.json"
    _atomic_json(path, request)
    _transfer(record, path, "/var/lib/portlab/jobs/" + record["job_id"] + "/request.json", root=root)
    return request


def _remote_prepare(record, root=ROOT):
    job = _job_root(record["job_id"], root)
    _upload_job_request(record, root)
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


def _controller_is_active(record, root=ROOT):
    result = _ssh(record, ["/usr/bin/systemctl", "is-active",
                           "portlab-controller-" + record["job_id"]],
                  root=root, timeout=20, check=False, note=False)
    return (result.stdout or b"").strip() in {b"active", b"activating"}


def _controller_token(client):
    token = getattr(client, "token", None)
    if isinstance(token, str) and token.strip() and "\n" not in token:
        return token.strip()
    return DigitalOcean().token


def _start_remote_controller(record, client, root=ROOT):
    """Upload the secret-free controller record and start its systemd unit."""
    job = _job_root(record["job_id"], root)
    droplet_id, key_id = record.get("droplet_id"), record.get("ssh_key_id")
    if isinstance(droplet_id, bool) or not isinstance(droplet_id, int):
        raise ValueError("cloud job has no droplet to hand to the controller")
    if isinstance(key_id, bool) or not isinstance(key_id, int):
        raise ValueError("cloud job has no SSH key to hand to the controller")
    path = job / "controller.json"
    _atomic_json(path, {"job_id": record["job_id"], "droplet_id": droplet_id, "ssh_key_id": key_id})
    remote = "/var/lib/portlab/jobs/" + record["job_id"] + "/controller.json"
    _transfer(record, path, remote, root=root)
    deepseek = _read_deepseek_key(root)
    token = _controller_token(client)
    database = _read_database_url()
    payload = deepseek + "\n" + token + "\n"
    if database:
        payload += database + "\n"
    _ssh(record, ["/usr/bin/sudo", "-n", "/usr/local/sbin/portlab-controller", "start",
                  record["job_id"]], root=root,
         input_data=payload.encode(), timeout=60)
    record["status"] = "controller_started"
    record["controller_started_at"] = time.time()
    _atomic_json(job / "job.json", record)
    return record


def _resume_controller(job_id, *, client, root, live=False, repair_reason=None, candidate_checkpoint=None,
                       repair_attempts=None, candidate_edits=None, fork_failed_checkpoint=False):
    """Finish a handoff, or leave an active VM controller alone."""
    record = load_job(job_id, root)
    if record.get("status") == "destroyed":
        if record.get('workflow_status') in {None, 'unknown', 'running', 'preparing', 'activating'}:
            record = _archive_snapshot(_terminal_snapshot(record))
            _atomic_json(_job_root(job_id, root) / 'job.json', record)
        return _recover_destroyed_controller(record, live=live, client=client, root=root, repair_reason=repair_reason,
                                             candidate_checkpoint=candidate_checkpoint, repair_attempts=repair_attempts,
                                             candidate_edits=candidate_edits, fork_failed_checkpoint=fork_failed_checkpoint)
    if repair_reason:
        raise ValueError('repair continuation requires a stopped, archived and deleted controller VM')
    if record.get("ip_address"):
        try:
            if _controller_is_active(record, root):
                return record
        except (RuntimeError, OSError):
            pass
    if record.get('droplet_id'):
        provider = client or DigitalOcean()
        if _droplet_missing(provider, record['droplet_id']):
            record = _note_remote_destroyed(record, provider, root)
            return _recover_destroyed_controller(record, live=live, client=provider, root=root)
    return _provision(_job_root(job_id, root), client or DigitalOcean(), root, handoff=True)


def _recover_destroyed_controller(parent, *, live, client, root, repair_reason=None, candidate_checkpoint=None,
                                  repair_attempts=None, candidate_edits=None, fork_failed_checkpoint=False):
    """An explicit resume provisions one child job with the same run and history."""
    if not live:
        raise ValueError("resuming a deleted VM requires --live; no resources were created")
    from .recovery import SNAPSHOT_STATES
    if repair_reason is not None and (not isinstance(repair_reason, str) or not repair_reason.strip() or len(repair_reason) > 2000):
        raise ValueError('repair continuation requires a concise diagnosis')
    eligible = SNAPSHOT_STATES if repair_reason else {'paused'}
    if parent.get("workflow_status") not in eligible or parent.get("workflow") != "cumulative-v1":
        raise ValueError("only a paused cumulative run can be restored; finished searches stay finished")
    if parent.get('recovery_child_job_id'):
        child = load_job(parent['recovery_child_job_id'], root)
        if child.get('recovery_parent_job_id') != parent['job_id'] or child['job_id'] == parent['job_id']:
            raise ValueError('invalid recovery job linkage')
        if not fork_failed_checkpoint:
            return resume(child['job_id'], live=live, client=client, root=root)
        # A new explicit repair may branch from the preserved failed ancestor.
        # Existing accepted records remain immutable and linked in history.
        for identifier in parent.get('recovery_child_job_ids', [child['job_id']]):
            prior = load_job(identifier, root)
            if prior.get('continuation', {}).get('candidate_edits') == candidate_edits:
                if prior.get('status') == 'destroyed' and prior.get('workflow_status') == 'accepted':
                    return prior
                if prior.get('status') != 'destroyed':
                    return resume(identifier, live=live, client=client, root=root)
                # The explicit fork flag authorizes retrying the same repair
                # from this ancestor after a terminal child failure. Keep that
                # child's logs and metadata; never rewrite it as a new attempt.
        if child.get('status') != 'destroyed':
            raise ValueError('forking a failed checkpoint requires its previous child VM to be deleted')
    from .recovery import validate, stage_inputs
    parent_job = _job_root(parent['job_id'], root)
    candidates = [parent_job / 'collected/recovery.json', parent_job / 'database-logs/recovery.json']
    snapshot = next((p for p in candidates if p.is_file()), None)
    if snapshot is None:
        from .logstore import download_finished_run
        download_finished_run(parent['job_id'], parent_job / 'database-logs')
        snapshot = parent_job / 'database-logs/recovery.json'
    if not snapshot.is_file():
        raise ValueError('this legacy run has no resumable workspace archive')
    recovered = validate(snapshot, source_digest=parent['source_manifest']['bundle_sha256'])
    if recovered['origin_job_id'] != parent['job_id']:
        raise ValueError('recovery snapshot belongs to a different cloud job')
    if recovered['prepared']['state'] != parent['workflow_status']:
        raise ValueError('recovery snapshot outcome differs from its parent')
    if candidate_edits is not None:
        from .recovery import validate_candidate_edits
        candidate_edits = validate_candidate_edits(recovered, candidate_edits)
    provider = client or DigitalOcean()
    job_id = secrets.token_hex(6)
    job = _job_root(job_id, root)
    with _local_lock(root):
        active = _active_jobs(root)
        if active:
            raise RuntimeError('a cloud job is already active: ' + active[0]['job_id'])
        job.mkdir(parents=True, mode=0o700)
        try:
            stage_inputs(recovered, job)
            shutil.copyfile(snapshot, job / 'recovery-input.json')
            record = {key: parent[key] for key in ('schema_version', 'target', 'version', 'test_profile',
                'region', 'size', 'image', 'live_requested', 'controller_requested', 'workflow',
                'worker_config_hash', 'source_manifest', 'target_workload_hash', 'stop_after_discovery') if key in parent}
            record.update(job_id=job_id, status='created', created_at=time.time(),
                ssh_key_id=None, droplet_id=None, recovery_parent_job_id=parent['job_id'],
                run_id=recovered['run_id'], project_id=recovered['project_id'],
                recovery_run_id=recovered['run_id'], recovery_sha256=hashlib.sha256(snapshot.read_bytes()).hexdigest(),
                vm_log=f'runs/cloud/{job_id}/vm.log', vm_detail_log=f'runs/cloud/{job_id}/vm-detail.log')
            if repair_reason:
                # Parent inputs remain in its immutable snapshot. Only the
                # explicitly requested harness is upgraded; project/config/
                # workload/dependency inputs and all paid work stay pinned.
                config_override = {}
                if repair_attempts is not None or not recovered['prepared'].get('worker_config_hash'):
                    from .recovery import repair_configuration
                    config_override['config_text'] = repair_configuration(recovered,
                        (Path(root) / 'harness/config.toml').read_text(), repair_attempts)
                manifest = create_source_bundle(job / 'source.tar.gz', root, **config_override)
                _atomic_json(job / 'source-manifest.json', manifest)
                record['source_manifest'] = manifest
                record['continuation'] = {'reason': repair_reason.strip(),
                    'parent_bundle_sha256': recovered['source_bundle_sha256'],
                    'bundle_sha256': manifest['bundle_sha256']}
                if candidate_checkpoint:
                    record['continuation']['candidate_checkpoint'] = candidate_checkpoint
                if candidate_edits is not None:
                    record['continuation']['candidate_edits'] = candidate_edits
                if fork_failed_checkpoint:
                    record['continuation']['forked_from_previous_child'] = parent.get('recovery_child_job_id')
                if repair_attempts is not None:
                    record['continuation']['repair_attempts'] = repair_attempts
            for key in ('adapter', 'workload', 'worker_config'):
                path = job / ('worker-config.toml' if key == 'worker_config' else key + '.json')
                record[key] = str(path) if path.is_file() else None
            _atomic_json(job / 'job.json', record)
            _ensure_vm_log(job_id, root)
            saved_parent = load_job(parent['job_id'], root)
            children = saved_parent.get('recovery_child_job_ids', [])
            if saved_parent.get('recovery_child_job_id'):
                children = [*children, saved_parent['recovery_child_job_id']]
            saved_parent['recovery_child_job_ids'] = list(dict.fromkeys([*children, job_id]))
            saved_parent['recovery_child_job_id'] = job_id
            _atomic_json(parent_job / 'job.json', saved_parent)
        except Exception:
            shutil.rmtree(job)
            raise
    try:
        return _provision(job, provider, root, handoff=True)
    except BaseException:
        current = load_job(job_id, root)
        owned = current.get('status') == 'controller_started'
        if not owned and current.get('ip_address'):
            try:
                owned = _controller_is_active(current, root)
            except (RuntimeError, OSError):
                owned = False
        if owned:
            current['status'] = 'controller_started'
            _atomic_json(job / 'job.json', current)
            _note_vm_log(job_id, root, 'resume disconnected; VM controller still owns the recovered run')
        else:
            destroy(job_id, client=provider, root=root)
            with _local_lock(root):
                saved_parent = load_job(parent['job_id'], root)
                if saved_parent.get('recovery_child_job_id') == job_id:
                    saved_parent.pop('recovery_child_job_id')
                failed = saved_parent.setdefault('recovery_failed_child_job_ids', [])
                if job_id not in failed:
                    failed.append(job_id)
                _atomic_json(parent_job / 'job.json', saved_parent)
        raise


def _provision(job, client, root=ROOT, *, handoff=False):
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
        last_status = None
        last_log = time.monotonic()
        while time.monotonic() < deadline:
            status_text = ""
            try:
                status = _ssh(record, ["/usr/bin/cloud-init", "status"], root=root, timeout=20,
                              check=False, note=False)
                status_text = ((status.stdout or b"") + (status.stderr or b"")).decode(errors="replace").strip()
            except RuntimeError:
                status_text = ""
            reason = readiness_log_reason(last_status, status_text, time.monotonic() - last_log)
            if reason and status_text:
                _note_vm_log(record["job_id"], root, "cloud-init " + reason + ": " + status_text.splitlines()[-1][:200])
                last_status = status_text
                last_log = time.monotonic()
            marker = False
            try:
                _ssh(record, ["/usr/bin/test", "-f", "/var/lib/portlab/bootstrap-ready"],
                     root=root, timeout=20, note=False)
                marker = True
            except RuntimeError:
                marker = False
            status_line = next((line.strip() for line in status_text.splitlines() if line.strip().startswith("status:")), "")
            if droplet_boot_ready(marker_exists=marker, cloud_init_status=status_line):
                ready = True
                break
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
        if handoff:
            if record.get("status") == "controller_started" and _controller_is_active(record, root):
                return load_job(record["job_id"], root)
            _upload_source_bundle(record, root)
            _upload_job_request(record, root)
            _start_remote_controller(record, client, root)
            return load_job(record["job_id"], root)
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
            "live_model_calls": bool(live), "requires_guide_approval": False,
            "resources_created": False}


def _preflight_intake(target, *, version=None, workload=None, adapter=None,
                     test_profile=None, targets=None):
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
        if targets:
            from .cumulative import validate_target_imports
            validate_target_imports(targets, contract.get("imports", {}).get("modules") or
                                    [spec.adapter["module_name"]])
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
        test_profile=None, stop_after_discovery=False,
        live=False, dry_run=False, controller=False, workflow=None, target_workload=None,
        settings=None, client=None, root=ROOT):
    if dry_run:
        return {"dry_run": plan(target, version=version, test_profile=test_profile,
                                live=live, settings=settings)}
    targets = None
    if target_workload is not None:
        from .cumulative import read_targets
        targets, target_digest = read_targets(Path(target_workload).expanduser())
    description = plan(target, version=version, test_profile=test_profile,
                       live=live, settings=settings)
    if settings:
        description.update(settings)
    if controller:
        explicit = settings.get("image") if settings else None
        description["image"] = require_verified_image(description["region"], explicit, root=root)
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
                               adapter=adapter, test_profile=test_profile,
                               **({"targets": targets} if targets else {}))
    cloud = client or DigitalOcean()
    if controller:
        ensure_image_available(cloud, description["image"], description["region"], transfer=True)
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
        "controller_requested": bool(controller),
        "stop_after_discovery": bool(stop_after_discovery),
        "vm_log": f"runs/cloud/{job_id}/vm.log",
        "vm_detail_log": f"runs/cloud/{job_id}/vm-detail.log",
        "created_at": time.time(), "ssh_key_id": None, "droplet_id": None}
    record["intake_preflight"] = intake
    if workflow:
        record["workflow"] = workflow
    if targets is not None:
        record["target_workload_hash"] = target_digest
    with _local_lock(root):
        active = _active_jobs(root)
        if active:
            raise RuntimeError("a cloud job is already active: " + active[0]["job_id"])
        job.mkdir(parents=True, mode=0o700)
        if targets is not None:
            _atomic_json(job / "target-workload.json", targets)
        _atomic_json(job / "job.json", record)
        _ensure_vm_log(job_id, root)
    try:
        return _provision(job, cloud, root, handoff=bool(controller))
    except KeyboardInterrupt as error:
        error.job_id = job_id
        raise
    except Exception as error:
        # The job record and any generated per-job key must remain discoverable
        # after provider, bootstrap, or SSH failures so a caller can resume it.
        failure = RuntimeError(f"cloud job {job_id} is saved and can be resumed: {error}")
        failure.job_id = job_id
        raise failure from None


def sync_vm_log(job_id, *, root=ROOT, max_rounds=500):
    """Catch up local vm.log from the droplet (store fallback when remote logs fails)."""
    if not JOB_RE.fullmatch(job_id):
        raise ValueError("invalid cloud job ID")
    record = load_job(job_id, root)
    if not record.get("ip_address"):
        raise ValueError("cloud job has no ready droplet")
    rounds = 0
    moved = 0
    while rounds < max_rounds:
        before = _vm_log_state(job_id, root)["after_seq"]
        _sync_vm_activity(record, root=root)
        after = _vm_log_state(job_id, root)["after_seq"]
        rounds += 1
        if after <= before:
            break
        moved += after - before
        record = load_job(job_id, root)
    state = _vm_log_state(job_id, root)
    return {"job_id": job_id, "after_seq": state["after_seq"], "rounds": rounds, "events_synced": moved}


def status(job_id, *, client=None, root=ROOT, refresh=False):
    record = load_job(job_id, root)
    if record.get("status") == "destroyed":
        with _local_lock(root, blocking=True):
            record = _terminal_snapshot(load_job(job_id, root))
            if refresh:
                record = _archive_snapshot(record)
            _atomic_json(_job_root(job_id, root) / "job.json", record)
        return record
    remote = None
    remote_error = None
    if record.get("ip_address") and record.get("status") not in {"destroyed", "collected"}:
        try:
            response = _ssh(record, ["/usr/bin/env", "PYTHONPATH=/opt/portlab",
                "/opt/portlab/.venv/bin/python", "-m", "harness.portlab_remote",
                "status", job_id], root=root, timeout=30)
            remote = json.loads(response.stdout)
        except (RuntimeError, OSError, ValueError) as error:
            remote_error = str(error)
            if len(remote_error) > 500:
                remote_error = remote_error[-500:]
    droplet_status = None
    droplet_missing = False
    provider = client
    if refresh and record.get("droplet_id") and record.get("status") != "destroyed":
        provider = client or DigitalOcean()
        try:
            droplet_status = provider.get_droplet(record["droplet_id"]).get("status")
        except RuntimeError as error:
            if "HTTP 404" not in str(error):
                raise
            droplet_missing = True
    if droplet_missing:
        return _note_remote_destroyed(record, provider, root)
    if refresh and record.get("ip_address") and record.get("status") not in {"destroyed", "collected"}:
        try:
            _sync_vm_activity(record, root=root)
        except (RuntimeError, OSError, ValueError):
            pass
        record = load_job(job_id, root)
    if remote is not None or remote_error is not None or (refresh and record.get("droplet_id")):
        # Provisioning, approval, and collection update the same record. Read
        # the latest version under the local lock before storing status so a
        # concurrent poll cannot overwrite newly persisted project/run IDs.
        with _local_lock(root, blocking=True):
            record = load_job(job_id, root)
            if record.get("status") in {"destroyed", "collected"}:
                if record["status"] == "destroyed":
                    record = _terminal_snapshot(record)
                    _atomic_json(_job_root(job_id, root) / "job.json", record)
                return record
            if remote is not None:
                record["remote_status"] = remote
                record.pop("remote_status_error", None)
                remote_state = remote.get("state")
                if remote_state in {"running", "activating"}:
                    record["status"] = "running"
                elif remote_state in {"accepted", "completed", "no_worthwhile_hotspot",
                                      "ranked_search_exhausted", "search_exhausted", "discovery_complete",
                                      "blocked", "interrupted"}:
                    record["status"] = remote_state
                    record["workflow_status"] = remote_state
                elif remote_state in {"failed", "writer_failed", "checks_failed",
                                      "cumulative_repair_limit", "cumulative_repair_stalled",
                                      "performance_gate_failed", "performance_failed", "implementation_review_rejected",
                                      "implementation_review_incomplete", "final_performance_confirmation_failed",
                                      "acceptance_stale", "paused"}:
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
    # Status polls rewrite job.json under this same lock. Reloading inside the
    # lock keeps guide_approved from being replaced by a snapshot taken while
    # the job was still awaiting review.
    with _local_lock(root, blocking=True):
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


def resume(job_id, *, live=False, client=None, root=ROOT, repair_reason=None, candidate_checkpoint=None,
           repair_attempts=None, candidate_edits=None, fork_failed_checkpoint=False):
    if candidate_checkpoint is not None and (not repair_reason or not isinstance(candidate_checkpoint, str) or
                                            not re.fullmatch(r'[a-f0-9]{40}', candidate_checkpoint)):
        raise ValueError('a saved candidate checkpoint requires its full commit ID and --repair-reason')
    if repair_attempts is not None and (not repair_reason or type(repair_attempts) is not int or repair_attempts < 1):
        raise ValueError('repair attempt extension requires a positive integer and --repair-reason')
    if candidate_edits is not None and (not repair_reason or candidate_checkpoint is not None):
        raise ValueError('candidate edits require --repair-reason and cannot combine with a saved checkpoint')
    if fork_failed_checkpoint and (not repair_reason or candidate_edits is None):
        raise ValueError('forking a failed checkpoint requires explicit diagnosed candidate edits')
    record = load_job(job_id, root)
    if record.get("controller_requested"):
        return _resume_controller(job_id, client=client, root=root, live=live, repair_reason=repair_reason,
                                  candidate_checkpoint=candidate_checkpoint, repair_attempts=repair_attempts,
                                  candidate_edits=candidate_edits, fork_failed_checkpoint=fork_failed_checkpoint)
    if repair_reason:
        raise ValueError('repair continuation requires a cumulative VM controller snapshot')
    job = _job_root(job_id, root)
    incomplete_guide = (record.get("status") in {"awaiting_guide", "blocked"} and
                        record.get("project_id") and not _guide_file_matches(record, root))
    if (record.get("status") in {"created", "key_registered", "droplet_created",
                                   "source_installed", "bootstrapped"} or not record.get("ip_address") or
            incomplete_guide):
        return _provision(job, client or DigitalOcean(), root)
    with _local_lock(root):
        record = load_job(job_id, root)
        if record.get("status") in {"accepted", "no_worthwhile_hotspot", "ranked_search_exhausted", "search_exhausted",
                                    "discovery_complete", "completed"}:
            raise ValueError("cloud job already finished; resume will not start another search")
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
    if remote_status.get("state") in {"blocked", "failed", "interrupted"}:
        record["status"] = remote_status["state"]
    elif manifest.get("state") in {"accepted", "no_worthwhile_hotspot", "ranked_search_exhausted", "search_exhausted",
                                   "discovery_complete", "completed"}:
        record["status"] = manifest["state"]
    else:
        record["status"] = "failed"
    record["collected_at"] = time.time()
    _atomic_json(job / "job.json", record)
    if delete_success and manifest.get("state") in {"accepted", "no_worthwhile_hotspot",
                                                       "ranked_search_exhausted", "search_exhausted", "discovery_complete",
                                                       "completed",
                                                       "interrupted"}:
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


_TEST_PROFILE_PREFERENCE = (
    "metadata-extra:test", "metadata-extra:tests", "metadata-extra:dev",
    "dependency-groups:test", "dependency-groups:tests", "dependency-groups:testing",
    "optional-dependencies:test", "optional-dependencies:tests", "optional-dependencies:dev",
    "optional-dependencies:testing", "dependency-groups:dev",
)
_TERMINAL_CLOUD_STATES = {"accepted", "completed", "no_worthwhile_hotspot",
                          "ranked_search_exhausted", "search_exhausted", "discovery_complete",
                          "blocked", "failed", "interrupted",
                          "collected", "destroyed"}


def _prefer_test_profile(names):
    available = set(names)
    for name in _TEST_PROFILE_PREFERENCE:
        if name in available:
            return name
    return sorted(names)[0]


def resolve_test_profile(target, *, version=None, workload=None, adapter=None, root=ROOT):
    """Pick one inferred test profile. An unambiguous package keeps its own selection."""
    from .projects import prepare_project
    with tempfile.TemporaryDirectory(prefix="portlab-init-") as directory:
        spec = prepare_project(target, version=version, workload=workload, adapter=adapter,
                               root=Path(directory))
        dependencies = (spec.contract or {}).get("dependencies", {})
        if not dependencies.get("selection_required"):
            return dependencies.get("selected_test_profile")
        names = sorted(dependencies.get("test_profiles", {}))
        if not names:
            raise ValueError("the library has no selectable test profile")
        return _prefer_test_profile(names)


def _wait_for_cloud_job(job_id, *, client=None, root=ROOT, sleep=time.sleep):
    while True:
        record = status(job_id, client=client, root=root)
        try:
            _sync_vm_activity(record, root=root)
        except (RuntimeError, OSError, ValueError) as error:
            _note_vm_log(job_id, root, "log sync failed: " + str(error)[:300])
        remote = record.get("remote_status") or {}
        # status() normalizes detailed outcomes such as writer_failed to the
        # failed lifecycle state. It also overrides stale outcomes on resume.
        state = record.get("status") or record.get("workflow_status") or remote.get("state")
        if state in _TERMINAL_CLOUD_STATES:
            return record
        sleep(_VM_LOG_POLL_SECONDS)


def _wait_action(client, action, timeout=900, sleep=time.sleep):
    action_id = action.get("id")
    deadline = time.monotonic() + timeout
    current = action
    while time.monotonic() < deadline:
        if current.get("status") == "completed":
            return current
        if current.get("status") == "errored":
            raise RuntimeError("DigitalOcean action failed")
        sleep(5)
        current = client.get_action(action_id)
    raise RuntimeError("DigitalOcean action did not finish")


def _command_output(result):
    if result is None:
        return "", 0
    stdout = getattr(result, "stdout", b"") or b""
    if isinstance(stdout, str):
        text = stdout
    else:
        text = stdout.decode(errors="replace")
    return text, getattr(result, "returncode", 0)


def _wait_cloud_init(record, root=ROOT, *, ssh=_ssh, sleep=time.sleep, timeout=1800):
    """Block until this boot's cloud-init reports done and the ready marker exists."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            status = ssh(record, ["/usr/bin/cloud-init", "status"], root=root, timeout=20,
                         check=False, note=False)
            status_text, _code = _command_output(status)
            probe = ssh(record, ["/usr/bin/test", "-f", "/var/lib/portlab/bootstrap-ready"],
                        root=root, timeout=20, check=False, note=False)
            _text, marker_code = _command_output(probe)
        except (RuntimeError, OSError):
            sleep(5)
            continue
        status_line = next((line.strip() for line in status_text.splitlines()
                            if line.strip().startswith("status:")), "")
        if droplet_boot_ready(marker_exists=marker_code == 0, cloud_init_status=status_line):
            return
        sleep(5)
    raise RuntimeError("cloud-init did not finish installing the droplet prerequisites")


def _remote_text(record, command, ssh, root):
    result = ssh(record, command, root=root, timeout=60, check=False, note=False)
    text, code = _command_output(result)
    if code:
        detail = text.strip()
        stderr = getattr(result, "stderr", b"") or b""
        if isinstance(stderr, bytes):
            stderr = stderr.decode(errors="replace")
        extra = " ".join(part for part in (detail, stderr.strip()) if part)[:300]
        raise RuntimeError("remote command failed: " + " ".join(command) + (": " + extra if extra else ""))
    return text.strip()


_HOST_KEY_PATHS = ("/etc/ssh/ssh_host_ed25519_key.pub",
                   "/etc/ssh/ssh_host_ecdsa_key.pub",
                   "/etc/ssh/ssh_host_rsa_key.pub")


def _host_key_fingerprint(record, ssh, root, sleep, timeout=90):
    """Return one public host-key fingerprint. A fresh boot may create it slightly later."""
    deadline = time.monotonic() + timeout
    last = "host key was not readable"
    while True:
        for path in _HOST_KEY_PATHS:
            result = ssh(record, ["/usr/bin/ssh-keygen", "-lf", path], root=root,
                         timeout=30, check=False, note=False)
            text, code = _command_output(result)
            if code == 0 and text.strip():
                return text.strip()
            last = text.strip() or f"{path} exit {code}"
        if time.monotonic() >= deadline:
            listing = ssh(record, ["/usr/bin/ls", "-l", "/etc/ssh"], root=root,
                          timeout=30, check=False, note=False)
            listed, _listed_code = _command_output(listing)
            raise RuntimeError("droplet did not publish an SSH host key: " + last[:200]
                               + " " + listed.strip()[:300])
        sleep(5)


def _release_cloud_resources(client, record):
    """Delete one job's droplet and key, recording each outcome."""
    outcome = {}
    if record.get("droplet_id"):
        try:
            client.droplet_delete(record["droplet_id"])
            outcome["droplet"] = "deleted"
        except Exception as error:
            outcome["droplet"] = "error: " + str(error)[:200]
        record["droplet_id"] = None
    if record.get("ssh_key_id"):
        try:
            client.key_delete(record["ssh_key_id"])
            outcome["ssh_key"] = "deleted"
        except Exception as error:
            outcome["ssh_key"] = "error: " + str(error)[:200]
        record["ssh_key_id"] = None
    return outcome


def _snapshot_image(client, droplet_id, name):
    matches = [item for item in client.list_droplet_snapshots(droplet_id) if item.get("name") == name]
    if len(matches) != 1 or not matches[0].get("id"):
        raise RuntimeError("droplet snapshot listing did not include the toolchain image")
    return matches[0]


def _call_with_ssh_retry(operation, sleep, attempts=6):
    """Retry a transient SSH drop. Command failures still surface immediately."""
    error = None
    for _attempt in range(attempts):
        try:
            return operation()
        except RuntimeError as caught:
            error = caught
            text = str(caught)
            if ("Connection closed" not in text and "Connection reset" not in text
                    and "timed out" not in text.lower()):
                raise
            sleep(5)
    raise error


def _boot_verification_droplet(client, *, image, region, size, root, ssh, sleep):
    job_id = hashlib.sha256(os.urandom(16)).hexdigest()[:12]
    description = plan("portlab-verify", settings={"region": region, "size": size, "image": str(image)})
    record = {"schema_version": 1, "job_id": job_id, "status": "planned",
              "target": "portlab-verify", **description, "image": str(image)}
    job = _job_root(job_id, root)
    job.mkdir(parents=True, exist_ok=False)
    _atomic_json(job / "job.json", record)
    _ensure_resources(client, record, root)
    _pin_host_key(record, root)
    _wait_cloud_init(record, root, ssh=ssh, sleep=sleep)
    return record


def bake(*, region="nyc3", size=None, rebuild=False, client=None, root=ROOT, ssh=None, sleep=time.sleep):
    """Reuse a matching image across regions, or build and verify a fresh image.

    A region change adds the existing verified snapshot to that region. Fresh
    builds take the image id from the droplet snapshot list and publish it only
    after a second droplet boots without installing packages.
    """
    client = client or DigitalOcean()
    ssh = ssh or _ssh
    size = size or DEFAULTS["size"]
    description = plan("portlab-toolchain", settings={"region": region, "size": size,
                                                      "image": DEFAULTS["image"]})
    match = None if rebuild else _matching_registered_image(region, root=root)
    if match:
        origin, entry = match
        image_id = str(entry["image_id"])
        ensure_image_available(client, image_id, region, transfer=True, sleep=sleep)
        registered = promote_registered_image(region, image_id=image_id,
            minimum_disk_gb=entry["minimum_disk_gb"], size=size,
            fingerprint=entry["fingerprint"], snapshot_name=entry.get("snapshot_name"), root=root)
        return {"image": image_id, "region": region, "size": size, "verified": True,
                "reused": True, "source_region": origin,
                "minimum_disk_gb": entry["minimum_disk_gb"],
                "fingerprint": entry["fingerprint"],
                "previous_image_id": registered.get("previous_image_id")}
    job_id = hashlib.sha256(os.urandom(16)).hexdigest()[:12]
    record = {"schema_version": 1, "job_id": job_id, "status": "planned",
              "target": "portlab-toolchain", **description}
    job = _job_root(job_id, root)
    job.mkdir(parents=True, exist_ok=False)
    _atomic_json(job / "job.json", record)
    cleanup = {}
    verify_record = None
    image_id = None
    promoted = False
    snapshot_name = "portlab-toolchain-" + job_id
    try:
        _ensure_resources(client, record, root)
        _pin_host_key(record, root)
        _atomic_json(job / "job.json", record)
        _wait_cloud_init(record, root, ssh=ssh, sleep=sleep)
        _call_with_ssh_retry(lambda: _source_transfer(record, root), sleep)
        builder_key = _host_key_fingerprint(record, ssh, root, sleep)
        for command in bake_cleanup_commands():
            _call_with_ssh_retry(lambda command=command: ssh(record, command, root=root, timeout=180), sleep)
        shutdown = client.droplet_action(record["droplet_id"], "shutdown")
        _wait_action(client, shutdown, sleep=sleep)
        snapshot = client.droplet_action(record["droplet_id"], "snapshot", name=snapshot_name)
        _wait_action(client, snapshot, sleep=sleep)
        image = _snapshot_image(client, record["droplet_id"], snapshot_name)
        image_id = str(image["id"])
        minimum_disk = int(image.get("min_disk_size") or 0)
        if minimum_disk <= 0:
            raise RuntimeError("toolchain snapshot did not report a minimum disk size")
        cleanup["builder"] = _release_cloud_resources(client, record)
        record["status"] = "destroyed"
        _atomic_json(job / "job.json", record)
        verify_record = _boot_verification_droplet(client, image=image_id, region=region, size=size,
                                                   root=root, ssh=ssh, sleep=sleep)
        verify_key = _host_key_fingerprint(verify_record, ssh, root, sleep)
        if not builder_key or verify_key == builder_key:
            raise RuntimeError("verification droplet did not receive a fresh SSH host key")
        _call_with_ssh_retry(lambda: ssh(
            verify_record, ["/usr/bin/sudo", "-n", "/usr/local/sbin/portlab-cloud-init", "verify"],
            root=root, timeout=600), sleep)
        cleanup["verification"] = _release_cloud_resources(client, verify_record)
        verify_record["status"] = "destroyed"
        _atomic_json(_job_root(verify_record["job_id"], root) / "job.json", verify_record)
        verify_record = None
        fingerprint = toolchain_fingerprint(root)
        registered = promote_registered_image(region, image_id=image_id, minimum_disk_gb=minimum_disk,
                                              size=size, fingerprint=fingerprint, snapshot_name=snapshot_name,
                                              root=root)
        promoted = True
        result = {"image": image_id, "region": region, "size": size, "powered_off": True,
                  "job_id": job_id, "minimum_disk_gb": minimum_disk, "verified": True,
                  "fingerprint": fingerprint, "previous_image_id": registered.get("previous_image_id"),
                  "cleanup": cleanup}
        _atomic_json(job / "bake-result.json", result)
        return result
    finally:
        if record.get("droplet_id") or record.get("ssh_key_id"):
            cleanup["builder"] = _release_cloud_resources(client, record)
        if record.get("status") != "destroyed":
            record["status"] = "destroyed"
            _atomic_json(job / "job.json", record)
        if verify_record and (verify_record.get("droplet_id") or verify_record.get("ssh_key_id")):
            cleanup["verification"] = _release_cloud_resources(client, verify_record)
        if verify_record is not None and verify_record.get("status") != "destroyed":
            verify_record["status"] = "destroyed"
            _atomic_json(_job_root(verify_record["job_id"], root) / "job.json", verify_record)
        if image_id and not promoted:
            try:
                client.image_delete(image_id)
                cleanup["snapshot"] = "deleted"
            except Exception as error:
                cleanup["snapshot"] = "error: " + str(error)[:200]
        try:
            _atomic_json(job / "cleanup.json", cleanup)
        except Exception:
            pass


def _download(record, remote_path, local_path, *, root=ROOT, timeout=600):
    job = _job_root(record["job_id"], root)
    local_path = Path(local_path)
    if local_path.is_symlink():
        raise ValueError("cloud download target must not be a symlink")
    argv = ["scp", "-i", str(job / "id_ed25519"), "-o", "BatchMode=yes",
            "-o", "IdentitiesOnly=yes", "-o", "StrictHostKeyChecking=yes",
            "-o", f"UserKnownHostsFile={job / 'known_hosts'}",
            f"portlab@{record['ip_address']}:{remote_path}", str(local_path)]
    subprocess.run(argv, check=True, timeout=timeout, env=_ssh_env(),
                   stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)


def _droplet_missing(client, droplet_id):
    try:
        client.get_droplet(droplet_id)
    except RuntimeError as error:
        return "HTTP 404" in str(error)
    return False


def _note_remote_destroyed(record, client, root=ROOT):
    """The VM controller deleted the droplet. Record that locally."""
    job_id = record["job_id"]
    if record.get("ssh_key_id") and client is not None:
        try:
            client.key_delete(record["ssh_key_id"])
        except Exception:
            pass
    job = _job_root(job_id, root)
    for name in ("id_ed25519", "id_ed25519.pub", "known_hosts"):
        (job / name).unlink(missing_ok=True)
    record = load_job(job_id, root)
    record["status"] = "destroyed"
    record["destroyed_at"] = time.time()
    record = _archive_snapshot(_terminal_snapshot(record))
    _atomic_json(job / "job.json", record)
    _note_vm_log(job_id, root, "droplet deleted by the VM controller")
    return record


def _terminal_snapshot(record):
    """A deleted droplet cannot retain a live provider or progress snapshot."""
    record = dict(record)
    record["droplet_status"] = "deleted"
    remote = dict(record.get("remote_status") or {})
    workflow = record.get("workflow_status") or (record.get("artifact_manifest") or {}).get("state")
    if not workflow and remote.get("state") not in {None, "running", "activating", "preparing"}:
        workflow = remote["state"]
    if workflow:
        record["workflow_status"] = workflow
    remote["state"] = workflow or "unknown"
    remote["progress"] = {"phase": workflow or "unknown", "terminal": True}
    record["remote_status"] = remote
    record.pop("remote_status_error", None)
    record.setdefault("archive_status", "unverified")
    if record['archive_status'] == 'uploading':
        record['archive_status'] = 'unverified'
    return record


def _archive_snapshot(record):
    """Small external metadata remains readable after the VM is gone."""
    from .logstore import read_archive_status
    try:
        detail = read_archive_status(record['job_id'])
    except Exception as error:
        record['archive_metadata_error'] = type(error).__name__
        return record
    if detail:
        record['archive_detail'] = detail
        record['archive_attempt_status'] = detail['status']
        if not record.get('archive_verified'):
            record['archive_status'] = detail['status'] if detail['status'] != 'uploading' else 'unverified'
        record.pop('archive_metadata_error', None)
        workflow = detail.get('workflow_status')
        if isinstance(workflow, str) and workflow and workflow not in {'running', 'activating', 'preparing', 'unknown'}:
            record['workflow_status'] = workflow
            if record.get('status') == 'destroyed':
                record = _terminal_snapshot(record)
    return record


def _pickup_artifacts(record, *, root=ROOT):
    """Copy a packaged archive while the VM is still waiting to delete itself."""
    job_id = record["job_id"]
    job = _job_root(job_id, root)
    remote = "/var/lib/portlab/jobs/" + job_id
    _download(record, remote + "/remote-job.json", job / "remote-job.json", root=root, timeout=120)
    _download(record, remote + "/artifacts.json", job / "artifacts.json", root=root, timeout=120)
    manifest = json.loads((job / "artifacts.json").read_text())
    if not isinstance(manifest.get("archive_sha256"), str):
        raise ValueError("remote artifact package is not complete yet")
    archive = job / "collected.tar.gz"
    _download(record, remote + "/artifacts.tar.gz", archive, root=root, timeout=600)
    remote_job = json.loads((job / "remote-job.json").read_text())
    for field in ("project_id", "run_id", "source_hash", "guide_hash", "worker_config_hash"):
        if field in remote_job:
            record[field] = remote_job[field]
    if isinstance(remote_job.get("project"), dict):
        record["project"] = remote_job["project"]
    _verify_artifact_identity(manifest, record)
    _verify_and_extract(archive, manifest, job / "collected", expected=record)
    # Keep authoritative worker/benchmark output before acknowledging pickup.
    # The database upload can fail independently (for example, storage quota).
    activity = job / 'full-vm-activity.log'
    for _ in range(2):
        _download(record, remote + '/activity.log', activity, root=root, timeout=120)
        result = _ssh(record, ['/usr/bin/sha256sum', remote + '/activity.log'], root=root,
                      timeout=30, note=False)
        fields = result.stdout.decode().split()
        digest = fields[0] if fields else ''
        if re.fullmatch(r'[a-f0-9]{64}', digest) and hashlib.sha256(activity.read_bytes()).hexdigest() == digest:
            break
    else:
        raise ValueError('VM activity changed during pickup; retry before acknowledging collection')
    record['activity_pickup'] = {'path': str(activity), 'bytes': activity.stat().st_size,
        'sha256': digest, 'scope': 'authoritative VM activity through artifact pickup; teardown may append later'}
    record["artifact_manifest"] = manifest
    record["collection_status"] = "collected"
    record["workflow_status"] = manifest.get("state")
    record["collected_at"] = time.time()
    _atomic_json(job / "job.json", record)
    _ssh(record, ["/usr/bin/touch", remote + "/pickup-acknowledged"], root=root, timeout=30)
    _note_vm_log(job_id, root, "picked up cloud artifacts")
    return record


def _teardown_disconnect(record, error):
    """An expected SSH close after pickup is lifecycle completion."""
    text = str(error)
    return bool(record.get("collection_status") == "collected" and record.get("artifact_manifest") and
                any(token in text for token in ("Connection closed", "Connection reset", "closed by remote")))


def follow(job_id, *, client=None, root=ROOT, sleep=time.sleep):
    """Store VM logs until the controller deletes the droplet. Safe to interrupt."""
    if not isinstance(job_id, str) or not JOB_RE.fullmatch(job_id):
        raise ValueError("invalid cloud job ID")
    record = load_job(job_id, root)
    if record.get("status") == "destroyed":
        return status(job_id, root=root)
    if not record.get("ip_address"):
        raise ValueError("cloud job has no ready droplet")
    provider = client if client is not None else DigitalOcean()
    try:
        while True:
            record = load_job(job_id, root)
            if record.get("status") == "destroyed":
                return status(job_id, root=root)
            if record.get("collection_status") != "collected":
                try:
                    ready = _ssh(record, ["/usr/bin/test", "-f",
                        "/var/lib/portlab/jobs/" + job_id + "/package-ready"],
                        root=root, timeout=10, check=False, note=False)
                    if ready.returncode == 0:
                        record = _pickup_artifacts(record, root=root)
                except (RuntimeError, OSError, ValueError) as error:
                    _note_vm_log(job_id, root, "artifact readiness check failed: " + str(error)[:300])
            try:
                _sync_vm_activity(record, root=root)
            except (RuntimeError, OSError, ValueError) as error:
                text = str(error)
                record = load_job(job_id, root)
                if _teardown_disconnect(record, error):
                    _note_vm_log(job_id, root, "controller teardown disconnected after artifact pickup")
                _note_vm_log(job_id, root, "log sync failed: " + text[:300])
            record = load_job(job_id, root)
            if (_vm_log_state(job_id, root).get("package_ready") and
                    record.get("collection_status") != "collected"):
                try:
                    record = _pickup_artifacts(record, root=root)
                except (RuntimeError, OSError, ValueError) as error:
                    _note_vm_log(job_id, root, "artifact pickup failed: " + str(error)[:300])
                    record = load_job(job_id, root)
            missing = False
            if record.get("droplet_id"):
                try:
                    missing = _droplet_missing(provider, record["droplet_id"])
                except RuntimeError as error:
                    _note_vm_log(job_id, root, "droplet lookup failed: " + str(error)[:300])
            if missing:
                return _note_remote_destroyed(record, provider, root)
            sleep(_VM_LOG_POLL_SECONDS)
    except KeyboardInterrupt:
        _note_vm_log(job_id, root, "log follow stopped; VM controller still owns the job")
        print(f"portlab: log follow stopped; droplet job {job_id} still belongs to the VM controller",
              file=sys.stderr, flush=True)
        return load_job(job_id, root)


def init(library, *, version=None, workload=None, adapter=None, worker_config=None,
         stop_after_discovery=False, settings=None, client=None, root=ROOT, sleep=time.sleep,
         target_workload=None, test_profile=None):
    """Start one library on a droplet. The VM controller deletes that droplet."""
    if not isinstance(library, str) or not library.strip():
        raise ValueError("provide a PyPI library name")
    settings = dict(settings or {})
    region = settings.get("region") or DEFAULTS["region"]
    image_id = require_verified_image(region, settings.get("image"), root=root)
    settings["region"] = region
    settings["image"] = image_id
    if test_profile is None:
        test_profile = resolve_test_profile(library, version=version, workload=workload,
                                            adapter=adapter, root=root)
    job_id = None
    started = False
    result = None
    try:
        record = run(library, version=version, workload=workload, adapter=adapter,
                     worker_config=worker_config, test_profile=test_profile,
                     stop_after_discovery=stop_after_discovery, live=True,
                     controller=True, settings=settings, client=client, root=root,
                     workflow="cumulative-v1", target_workload=target_workload)
        job_id = record["job_id"]
        if record.get("status") != "controller_started":
            result = record
            return result
        started = True
        print(f"portlab: controller {job_id} is running {record.get('target', library)}; "
              f"VM log: {_vm_log_path(job_id, root)}", file=sys.stderr, flush=True)
        print("portlab: stopping this command leaves the VM controller running",
              file=sys.stderr, flush=True)
        result = follow(job_id, client=client, root=root, sleep=sleep)
        return result
    except KeyboardInterrupt as error:
        if started and job_id:
            _note_vm_log(job_id, root, "log follow stopped; VM controller still owns the job")
            return load_job(job_id, root)
        job_id = job_id or getattr(error, "job_id", None)
        raise
    except Exception as error:
        job_id = job_id or getattr(error, "job_id", None)
        raise
    finally:
        if job_id and not started:
            try:
                destroyed = destroy(job_id, client=client, root=root)
                if isinstance(result, dict):
                    result.setdefault("workflow_status", result.get("status"))
                    result["status"] = "destroyed"
                    result["destroyed_at"] = destroyed.get("destroyed_at")
                    result.setdefault("vm_log", f"runs/cloud/{job_id}/vm.log")
                _note_vm_log(job_id, root, "droplet deleted")
                print(f"portlab: deleted droplet job {job_id}", file=sys.stderr, flush=True)
            except Exception as error:
                print(f"portlab: droplet cleanup failed for {job_id}: {error}",
                      file=sys.stderr, flush=True)
                if isinstance(result, dict):
                    result["cleanup_error"] = str(error)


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
    record = _terminal_snapshot(record)
    _atomic_json(job / "job.json", record)
    return record
