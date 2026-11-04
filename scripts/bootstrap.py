#!/usr/bin/env python3
"""Reproduce the Mac development environment. Never starts an agent."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import ssl
import subprocess
import tarfile
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
REV = "85a7b25304732785ddee31be3a644a77a243a978"


def run(*args, env=None):
    print("+", *args, flush=True)
    subprocess.run(args, cwd=ROOT, env=env, check=True)


def download(url, dest):
    print("fetch", url, flush=True)
    context = ssl.create_default_context()
    try:
        import certifi
        context.load_verify_locations(certifi.where())
    except ImportError:
        pass
    with urllib.request.urlopen(url, context=context, timeout=90) as response:
        dest.write_bytes(response.read())


def main():
    if os.uname().sysname != "Darwin":
        raise SystemExit("Phase 1 currently supports macOS only.")
    cache = ROOT / ".toolchain"
    cache.mkdir(exist_ok=True)
    upstream = ROOT / "upstream"
    if not upstream.exists():
        archive = cache / "netaddr.tar.gz"
        download(f"https://codeload.github.com/netaddr/netaddr/tar.gz/{REV}", archive)
        extraction = cache / "source"
        extraction.mkdir(exist_ok=True)
        with tarfile.open(archive) as bundle:
            bundle.extractall(extraction, filter="data")
        shutil.move(str(extraction / f"netaddr-{REV}"), upstream)
    if not (ROOT / "work").exists():
        shutil.copytree(upstream, ROOT / "work")
    manifest = {
        "repository": "https://github.com/netaddr/netaddr", "tag": "1.3.0", "commit": REV,
        "python": "3.12.6",
        "files": {str(p.relative_to(upstream)): hashlib.sha256(p.read_bytes()).hexdigest()
                  for p in sorted(upstream.rglob("*")) if p.is_file()},
    }
    lock = ROOT / "docs/upstream-lock.json"
    if lock.exists() and json.loads(lock.read_text()) != manifest:
        raise RuntimeError("upstream differs from the recorded immutable snapshot")
    lock.write_text(json.dumps(manifest, indent=2) + "\n")
    env = dict(os.environ, CARGO_HOME=str(cache / "cargo"), RUSTUP_HOME=str(cache / "rustup"))
    cargo_bin = cache / "cargo/bin"
    env["PATH"] = str(cargo_bin) + os.pathsep + env["PATH"]
    if not (cargo_bin / "rustup").exists():
        installer = cache / "rustup-init.sh"
        download("https://sh.rustup.rs", installer)
        run("/bin/sh", str(installer), "-y", "--no-modify-path", "--profile", "minimal", env=env)
    toolchain = ROOT / "rust-toolchain.toml"
    if not toolchain.exists():
        version = subprocess.check_output([str(cargo_bin / "rustc"), "+stable", "--version"], env=env, text=True).split()[1]
        toolchain.write_text(f'[toolchain]\nchannel = "{version}"\ncomponents = ["clippy", "rustfmt"]\nprofile = "minimal"\n')
    # Stable and its exact version are the same binaries. Rename our own newly
    # installed toolchain instead of downloading a second complete copy.
    import tomllib
    version = tomllib.loads(toolchain.read_text())["toolchain"]["channel"]
    exact = cache / f"rustup/toolchains/{version}-x86_64-apple-darwin"
    stable = cache / "rustup/toolchains/stable-x86_64-apple-darwin"
    if stable.exists() and not exact.exists():
        stable.rename(exact)
    downloads = cache / "rustup/downloads"
    if downloads.exists():
        shutil.rmtree(downloads)
        downloads.mkdir()
    run(str(cargo_bin / "rustup"), "component", "add", "clippy", "rustfmt", env=env)
    if not (ROOT / ".venv").exists():
        run("uv", "venv", "--python", "3.12.6", ".venv")
    if not (ROOT / "requirements.lock").exists():
        run("uv", "pip", "compile", "requirements.in", "-o", "requirements.lock")
    run("uv", "pip", "sync", "--python", ".venv/bin/python", "requirements.lock")
    run(str(cargo_bin / "cargo"), "fetch", "--manifest-path", "rust/Cargo.toml", env=env)
    run(".venv/bin/maturin", "develop", env=dict(env, VIRTUAL_ENV=str(ROOT / ".venv")))
    if not (ROOT / ".git").exists():
        run("git", "init", "-b", "main")
    print("Ready. No live API calls were made.", flush=True)


if __name__ == "__main__":
    main()
