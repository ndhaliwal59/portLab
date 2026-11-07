#!/usr/bin/python3
"""Minimal cloud-init helper; verifies and safely installs the source bundle."""
import argparse
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import pwd
import shutil
import tarfile
import tempfile


def set_runtime_ownership(destination, uid, gid):
    for name in (".venv", ".toolchain", "runs"):
        path = destination / name
        path.mkdir(parents=True, exist_ok=True)
        for child in path.rglob("*"):
            os.chown(child, uid, gid, follow_symlinks=False)
        os.chown(path, uid, gid)
        path.chmod(0o700)


def install(job_id, expected_sha):
    if len(job_id) != 12 or any(char not in "0123456789abcdef" for char in job_id):
        raise SystemExit("invalid job ID")
    if len(expected_sha) != 64 or any(char not in "0123456789abcdef" for char in expected_sha):
        raise SystemExit("invalid bundle digest")
    source = Path("/var/lib/portlab/jobs") / job_id / "source.tar.gz"
    manifest_path = source.with_name("source-manifest.json")
    manifest = json.loads(manifest_path.read_text())
    expected_files = manifest.get("files")
    if not isinstance(expected_files, dict) or not expected_files:
        raise SystemExit("source manifest is invalid")
    actual = hashlib.sha256(source.read_bytes()).hexdigest()
    if actual != expected_sha:
        raise SystemExit("source bundle digest mismatch")
    destination = Path("/opt/portlab")
    destination.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="portlab-bundle-") as staging:
        stage = Path(staging)
        with tarfile.open(source, "r:gz") as archive:
            members = archive.getmembers()
            seen = set()
            observed = {}
            for member in members:
                path = PurePosixPath(member.name)
                if (path.is_absolute() or ".." in path.parts or not path.parts or
                        not member.isfile() or member.issym() or member.islnk() or member.isdev()):
                    raise SystemExit("source bundle has an unsafe entry")
                if member.size > 64 * 1024 * 1024 or member.name in seen:
                    raise SystemExit("source bundle entry is oversized or duplicated")
                if path.parts[0] != "portlab":
                    raise SystemExit("source bundle entry is outside the harness root")
                seen.add(member.name)
                relative = PurePosixPath(*path.parts[1:]).as_posix()
                stream = archive.extractfile(member)
                if stream is None:
                    raise SystemExit("source bundle entry could not be read")
                observed[relative] = hashlib.sha256(stream.read()).hexdigest()
            if observed != expected_files:
                raise SystemExit("source files do not match their manifest")
            archive.extractall(stage, members=members, filter="data")
        extracted = stage / "portlab"
        if not (extracted / "harness/cli.py").is_file():
            raise SystemExit("source bundle is missing harness/cli.py")
        for path in extracted.rglob("*"):
            if path.is_symlink():
                raise SystemExit("source bundle contains a symlink")
        for path in sorted(extracted.rglob("*"), key=lambda item: len(item.parts)):
            relative = path.relative_to(extracted)
            target = destination / relative
            if path.is_dir():
                target.mkdir(parents=True, exist_ok=True)
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(path, target)
                target.chmod(0o644)
    os.chown(destination, 0, 0)
    for path in destination.rglob("*"):
        if path.is_dir():
            path.chmod(0o755)
            os.chown(path, 0, 0)
        else:
            os.chown(path, 0, 0)
    account = pwd.getpwnam("portlab")
    set_runtime_ownership(destination, account.pw_uid, account.pw_gid)
    print(json.dumps({"installed": True, "bundle_sha256": actual}))


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=["install"])
    parser.add_argument("job_id")
    parser.add_argument("bundle_sha256")
    args = parser.parse_args(argv)
    install(args.job_id, args.bundle_sha256)


if __name__ == "__main__":
    main()
