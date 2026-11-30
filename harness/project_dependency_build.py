"""Explicitly reviewed PyPI source dependencies, built in the offline jail."""
from __future__ import annotations

import hashlib
from pathlib import Path
import re
import shutil

from packaging.utils import canonicalize_name
from packaging.version import Version


def validate_source_builds(pins):
    if not isinstance(pins, list) or len(pins) > 8:
        raise ValueError("source_builds must contain at most eight pinned PyPI releases")
    seen = set()
    for pin in pins:
        if not isinstance(pin, dict) or set(pin) != {"name", "version", "sha256"}:
            raise ValueError("source_builds entries require name, version, and sha256")
        if not isinstance(pin["name"], str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}", pin["name"]):
            raise ValueError("source_builds requires a PyPI distribution name")
        if not isinstance(pin["version"], str) or not pin["version"] or str(Version(pin["version"])) != pin["version"]:
            raise ValueError("source_builds requires an exact normalized version")
        if not isinstance(pin["sha256"], str) or not re.fullmatch(r"[0-9a-f]{64}", pin["sha256"]):
            raise ValueError("source_builds requires the source archive SHA-256")
        name = canonicalize_name(pin["name"])
        if name in seen:
            raise ValueError("source_builds must not repeat a distribution")
        seen.add(name)
    return pins


def build_source_dependencies(project_root, pins, destination):
    from . import project_build as build
    from .project_adapter import PROJECT_BUILD_BACKENDS
    from .project_discovery import metadata_files
    from .projects import _extract_archive, _pypi_source
    from .sandbox import sandbox_for

    validate_source_builds(pins)
    destination.mkdir(parents=True)
    receipts, wheels = [], []
    for pin in pins:
        name, version, blob, digest, url = _pypi_source(pin["name"], pin["version"])
        if digest != pin["sha256"]:
            raise build.BuildBlocker("resolve", "dependency-source-hash-mismatch", name,
                                     "review and pin the exact PyPI source archive")
        work = destination / name
        source = _extract_archive(blob, name, work)
        data, _ini = metadata_files(source)
        config = data.get("build-system", {})
        backend = config.get("build-backend", "setuptools.build_meta:__legacy__")
        if config.get("backend-path") or backend not in PROJECT_BUILD_BACKENDS:
            raise build.BuildBlocker("resolve", "unsupported-dependency-backend", backend,
                                     "review a supported PEP 517 backend without backend-path")
        requirements = config.get("requires", ["setuptools", "wheel"])
        group = build._download_group(project_root, requirements, [], work / "build", None)
        scratch = work / "sandbox"
        sandbox = sandbox_for(project_root, [work, build.ROOT / "harness", build.ROOT / ".venv"], [], scratch)
        sandbox.preflight()
        writable_source = scratch / "source"
        shutil.copytree(source, writable_source)
        python, installer = build.isolated_environment(scratch, list((work / "build").glob("*.whl")), sandbox)
        additional = build._hook(sandbox, writable_source, backend, python, installer, "requirements")
        if not isinstance(additional, list) or any(not isinstance(item, str) for item in additional):
            raise build.BuildBlocker("metadata", "invalid-build-requirements", name,
                                     "return PEP 508 build requirements")
        if additional:
            requirements = [*requirements, *additional]
            shutil.rmtree(work / "build")
            group = build._download_group(project_root, requirements, [], work / "build", None)
            python, installer = build.isolated_environment(scratch, list((work / "build").glob("*.whl")), sandbox)
        output = scratch / "wheels"
        output.mkdir()
        command = [str(build.uv_executable()), "build", "--wheel", "--no-build-isolation", "--offline",
                   "--python", str(python), "--out-dir", str(output), str(writable_source)]
        result = sandbox.run(command, cwd=writable_source, timeout=1800, output_limit=40_000,
                             log=scratch / "dependency-build.log", extra_env=build.project_env(python))
        built = list(output.glob("*.whl"))
        if result.returncode or result.timed_out or len(built) != 1:
            raise build.BuildBlocker("build", "dependency-wheel-build-failed", result.output[-3000:],
                                     "review the pinned dependency's offline build requirements")
        wheel_name, wheel_version, _, _ = build.parse_wheel_filename(built[0].name)
        if canonicalize_name(wheel_name) != canonicalize_name(name) or wheel_version != Version(version):
            raise build.BuildBlocker("build", "dependency-identity-changed", built[0].name,
                                     "build the exact reviewed dependency release")
        target = destination / built[0].name
        shutil.copyfile(built[0], target)
        wheels.append(target)
        receipts.append({**pin, "source_url": url, "build": group,
                         "filename": target.name, "wheel_sha256": hashlib.sha256(target.read_bytes()).hexdigest()})
    return wheels, receipts
