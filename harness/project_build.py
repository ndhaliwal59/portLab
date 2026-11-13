"""PEP 517 project-wheel builds kept separate from PortLab's Rust build."""
from __future__ import annotations

import hashlib
import json
import platform
from pathlib import Path
import shutil
import subprocess
import sysconfig
import re

from packaging.utils import parse_wheel_filename

from .project_adapter import PROJECT_BUILD_BACKENDS
from .runtime import ROOT, clean_env, dump

PINNED_PIP_VERSION = "24.2"


def controller_installer_root():
    """Keep trusted installer environments separate across worker platforms."""
    return ROOT / f".toolchain/project-installer-{PINNED_PIP_VERSION}-{platform.system().lower()}-{platform.machine().lower()}"


class BuildBlocker(RuntimeError):
    def __init__(self, stage, code, reason, remedy, evidence=None):
        self.blocker = {"stage": stage, "code": code, "reason": reason, "remedy": remedy,
                        "evidence": evidence if evidence is not None else reason}
        super().__init__(f"{code}: {reason}; {remedy}")


def check_system_requirements(contract):
    found = {}
    for requirement in contract.get("dependencies", {}).get("system", []):
        if not isinstance(requirement, str) or not re.fullmatch(r"[A-Za-z0-9_.+-]+", requirement):
            raise BuildBlocker("discovery", "invalid-system-requirement",
                               "system requirements must be executable names",
                               "configure system dependencies as individual tool names")
        executable = shutil.which(requirement, path=clean_env()["PATH"])
        if executable is None:
            raise BuildBlocker("environment", "system-tool-unavailable",
                               f"required system tool {requirement!r} is not available",
                               "install the named tool in the supported environment or remove the requirement")
        path = Path(executable).resolve()
        found[requirement] = {"path": str(path), "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
    return found


def _installer_python(location: Path, python: Path):
    """Create a project-local standard installer from CPython's bundled pip."""
    location = Path(location)
    executable = location / "bin/python"
    if not executable.is_file():
        location.parent.mkdir(parents=True, exist_ok=True)
        result = subprocess.run([str(python), "-P", "-m", "venv", str(location)],
            cwd=location.parent, env=clean_env(location.parent), stdin=subprocess.DEVNULL,
            capture_output=True, text=True, timeout=300)
        if result.returncode:
            raise BuildBlocker("environment", "installer-unavailable",
                result.stderr[-1500:], "use a CPython build that includes the standard venv installer")
    probe = subprocess.run([str(executable), "-P", "-m", "pip", "--version"],
        cwd=location.parent, env=clean_env(location.parent), stdin=subprocess.DEVNULL,
        capture_output=True, text=True, timeout=30)
    match = re.search(r"\bpip\s+(\S+)", probe.stdout)
    if probe.returncode or not match or match.group(1) != PINNED_PIP_VERSION:
        raise BuildBlocker("environment", "installer-version-mismatch",
            (probe.stdout + probe.stderr)[-1000:].strip() or "the private installer is not the pinned version",
            f"provide the bundled pip {PINNED_PIP_VERSION} installer for CPython 3.12.6")
    return executable


def _project_root(project_root: Path, contract: dict, tree: str) -> Path:
    source = project_root / tree
    relative = Path(contract.get("source", {}).get("subdirectory", "."))
    if relative.is_absolute() or ".." in relative.parts:
        raise ValueError("project source subdirectory must stay inside the pinned tree")
    root = source / relative
    if not root.is_dir() or root.is_symlink():
        raise BuildBlocker("discovery", "project-subdirectory-missing",
                           f"configured source directory {relative} is missing",
                           "select an existing project subdirectory")
    return root


def registered_backend(contract):
    backend = contract.get("project_build", {}).get("backend")
    if backend not in PROJECT_BUILD_BACKENDS:
        raise BuildBlocker("build", "unsupported-build-backend",
                           f"backend {backend!r} is not registered",
                           "select a supported PEP 517 backend or add a reviewed adapter")
    return backend


def project_env(python, *, plugins=False):
    """Only project executables and system tools, never the controller SDK path."""
    return {"PATH": f"{Path(python).parent}:{ROOT / '.toolchain/cargo/bin'}:/usr/bin:/bin:/usr/sbin:/sbin",
            "VIRTUAL_ENV": str(Path(python).parent.parent), "PYTHONPATH": None,
            "PYTHONNOUSERSITE": "1", "PYTEST_DISABLE_PLUGIN_AUTOLOAD": None if plugins else "1",
            "PYO3_PYTHON": str(python), "PIP_CONFIG_FILE": "/dev/null", "PIP_NO_INDEX": "1", "PIP_DISABLE_PIP_VERSION_CHECK": "1"}


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _wheel_metadata_paths(archive):
    """Return root-level dist-info metadata only; vendored distributions may nest their own."""
    return [name for name in archive.namelist()
            if len(name.split("/")) == 2 and name.endswith(".dist-info/METADATA")]


def _download_group(project_root, requirements, constraints, destination, installer):
    """Binary-only resolver; never imports a backend or runs an sdist."""
    from .project_discovery import requirement
    from email.parser import BytesParser
    import zipfile
    destination.mkdir(parents=True, exist_ok=True)
    for value in [*requirements, *constraints]:
        requirement(value, "dependency resolution")
    if requirements:
        argv = [str(installer), "-I", str(ROOT / "harness/project_resolver.py"), "pip", "download", "--disable-pip-version-check",
                "--no-input", "--only-binary=:all:", "--dest", str(destination)]
        if constraints:
            constraint_file = destination.parent / (destination.name + "-constraints.txt")
            constraint_file.write_text("\n".join(constraints) + "\n")
            argv += ["--constraint", str(constraint_file)]
        env = clean_env(project_root)
        env.update({"PIP_CONFIG_FILE": "/dev/null", "VIRTUAL_ENV": str(Path(installer).parent.parent)})
        result = subprocess.run([*argv, *requirements], cwd=project_root, env=env,
            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=1800)
        if result.returncode:
            raise BuildBlocker("resolve", "dependency-artifact-unavailable", (result.stdout + result.stderr)[-2000:],
                               "select compatible index-published wheel dependencies for this environment")
    artifacts = []
    for wheel in sorted(destination.glob("*.whl")):
        parse_wheel_filename(wheel.name)
        with zipfile.ZipFile(wheel) as archive:
            names = _wheel_metadata_paths(archive)
            if len(names) != 1:
                raise BuildBlocker("resolve", "invalid-dependency-wheel", wheel.name, "provide a valid wheel")
            metadata = BytesParser().parsebytes(archive.read(names[0]))
            for dependency in metadata.get_all("Requires-Dist", []):
                requirement(dependency, wheel.name)
        artifacts.append({"filename": wheel.name, "sha256": hashlib.sha256(wheel.read_bytes()).hexdigest(),
                          "name": metadata["Name"], "version": metadata["Version"]})
    return {"requirements": requirements, "constraints": constraints, "artifacts": artifacts}


def isolated_environment(scratch, wheels, sandbox, *, name="environment"):
    """Install verified wheels into a venv using a separate, pinned installer."""
    env_root = scratch / name
    shutil.rmtree(env_root, ignore_errors=True)
    env_root.parent.mkdir(parents=True, exist_ok=True)
    result = subprocess.run([str(ROOT / ".venv/bin/python"), "-I", "-m", "venv", "--without-pip", str(env_root)],
        cwd=scratch, env=clean_env(scratch), stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=120)
    if result.returncode:
        raise BuildBlocker("environment", "venv-creation-failed", result.stderr[-2000:], "provide CPython 3.12.6 with venv")
    python = env_root / "bin/python"
    # Build hooks can write scratch. Trusted installer code must live outside it.
    installer = _installer_python(controller_installer_root(), ROOT / ".venv/bin/python")
    if wheels:
        argv = [str(installer), "-I", "-m", "pip", "--python", str(python), "install", "--no-input",
                "--no-index", "--no-deps", "--no-compile", *map(str, wheels)]
        installed = sandbox.run(argv, cwd=scratch, timeout=600, output_limit=20_000,
            log=scratch / (name + "-install.log"), extra_env=project_env(python))
        if installed.returncode or installed.timed_out:
            raise BuildBlocker("environment", "dependency-install-failed", installed.output[-2000:],
                               "refresh the local artifact lock with compatible wheels")
    return python, installer


def _hook(sandbox, source, backend, python, installer, hook):
    output = sandbox.scratch / ("hook-" + hook + ".json")
    output.unlink(missing_ok=True)
    argv = [str(installer), "-I", str(ROOT / "harness/project_hooks.py"),
            str(source), backend, str(python), hook, str(output)]
    result = sandbox.run(argv, cwd=source, timeout=1800, output_limit=40_000,
        log=sandbox.scratch / ("hook-" + hook + ".log"), extra_env=project_env(python))
    if result.returncode or result.timed_out or not output.is_file() or output.is_symlink():
        raise BuildBlocker("metadata", "project-hook-failed", result.output[-3000:],
                           "review the build requirements and system tooling; hooks must work offline")
    if output.stat().st_size > 4 * 1024 * 1024:
        raise BuildBlocker("metadata", "metadata-limit", hook, "reduce backend metadata output")
    return json.loads(output.read_text())


def _check_python(specifier):
    from packaging.specifiers import SpecifierSet
    if specifier and not SpecifierSet(specifier).contains(platform.python_version(), prereleases=True):
        raise BuildBlocker("metadata", "unsupported-python-version", f"Requires-Python {specifier}",
                           "select a project release compatible with CPython 3.12.6")


def _read_metadata(value, contract):
    from email.parser import Parser
    from packaging.utils import canonicalize_name
    from packaging.version import Version
    from .project_discovery import requirement
    metadata = Parser().parsestr(value)
    expected = contract["distribution"]
    if canonicalize_name(metadata.get("Name", "")) != canonicalize_name(expected["name"]):
        raise BuildBlocker("metadata", "distribution-identity-changed", str(metadata["Name"]), "review the pinned distribution identity")
    actual_version = metadata.get("Version", "")
    Version(actual_version)
    if expected["version"] != "0+unknown" and Version(actual_version) != Version(expected["version"]):
        raise BuildBlocker("metadata", "distribution-identity-changed", actual_version, "review the pinned distribution version")
    _check_python(metadata.get("Requires-Python", ""))
    from packaging.requirements import Requirement
    runtime = metadata.get_all("Requires-Dist", [])
    for item in runtime:
        Requirement(item)
    return {"name": metadata["Name"], "version": actual_version,
            "requires_python": metadata.get("Requires-Python", ""), "requires_dist": runtime,
            "extras": metadata.get_all("Provides-Extra", []), "sha256": hashlib.sha256(value.encode()).hexdigest()}


def resolve_project_artifacts(project_root: Path, contract: dict, destination: Path,
                              *, python: Path | None = None):
    """Prepare immutable build/execution wheel sets; only the resolver has network."""
    import tempfile
    from .sandbox import sandbox_for
    from .project_discovery import requirement
    python = python or ROOT / ".venv/bin/python"
    system_tools = check_system_requirements(contract)
    if platform.python_implementation() != "CPython" or platform.python_version() != "3.12.6":
        raise BuildBlocker("environment", "unsupported-python-version", platform.python_version(), "use CPython 3.12.6")
    actual_target = f"{platform.system().lower()}-{platform.machine().lower()}"
    if contract.get("source", {}).get("target", actual_target) != actual_target:
        raise BuildBlocker("environment", "environment-target-mismatch", actual_target,
                           "prepare dependencies in the contract's declared target environment")
    _check_python(contract.get("distribution", {}).get("requires_python", ""))
    if platform.python_version() not in contract.get("source", {}).get("python", ["3.12.6"]):
        raise BuildBlocker("environment", "unsupported-python-version", "contract excludes CPython 3.12.6", "select a compatible project profile")
    deps = contract.get("dependencies", {})
    if not contract.get("tests", {}).get("files"):
        raise BuildBlocker("tests", "test-suite-missing", "no selected test files", "supply the project's unchanged suite in the pinned source")
    if deps.get("selection_required"):
        raise BuildBlocker("discovery", "test-profile-ambiguous", "multiple test profiles are available",
                           "select configure-project --test-profile ID before resolving artifacts")
    if contract.get("tests", {}).get("runner") not in {"pytest", "unittest", "doctest"}:
        raise BuildBlocker("discovery", "unsupported-test-profile", str(contract.get("tests", {}).get("profile")),
                           "configure an explicit supported runner and unchanged suite")
    destination.mkdir(parents=True, exist_ok=True)
    stage = Path(tempfile.mkdtemp(prefix=".prepare-", dir=destination))
    try:
        installer = _installer_python(stage / "resolver-tools", Path(python))
        build_requirements = list(contract["project_build"]["requires"])
        build = _download_group(project_root, build_requirements, [], stage / "build", installer)
        scratch = stage / "sandbox"
        sandbox = sandbox_for(project_root, [project_root / "reference", stage, ROOT / "harness", ROOT / ".venv"], [], scratch)
        sandbox.preflight()
        source = scratch / "source"
        shutil.copytree(_project_root(project_root, contract, "reference"), source)
        backend_python, tool_python = isolated_environment(scratch, list((stage / "build").glob("*.whl")), sandbox, name="build-venv")
        backend = registered_backend(contract)
        additional = _hook(sandbox, source, backend, backend_python, tool_python, "requirements")
        if not isinstance(additional, list) or not all(isinstance(item, str) for item in additional):
            raise BuildBlocker("metadata", "invalid-build-requirements", str(additional), "return PEP 508 build requirements")
        for item in additional:
            requirement(item, "get_requires_for_build_wheel")
        if additional:
            shutil.rmtree(stage / "build")
            build_requirements += additional
            build = _download_group(project_root, build_requirements, [], stage / "build", installer)
            backend_python, tool_python = isolated_environment(scratch, list((stage / "build").glob("*.whl")), sandbox, name="build-venv")
        metadata = _read_metadata(_hook(sandbox, source, backend, backend_python, tool_python, "metadata")["metadata"], contract)
        # Keep extras' markers: pip resolves them through the distribution extra,
        # while ordinary runtime markers are evaluated for this target.
        from packaging.requirements import Requirement
        runtime = [value for value in metadata["requires_dist"] if not Requirement(value).marker or
                   Requirement(value).marker.evaluate({"extra": ""})]
        selected = deps.get("selected_test_profile") or ""
        if not selected:
            extras = [extra for extra in metadata["extras"] if extra.lower() in {"test", "tests", "testing", "dev"}]
            if len(extras) > 1:
                raise BuildBlocker("discovery", "test-profile-ambiguous", str(["metadata-extra:" + extra for extra in extras]),
                                   "select configure-project --test-profile metadata-extra:NAME")
            if extras:
                selected = "metadata-extra:" + extras[0]
        if selected.startswith(("optional-dependencies:", "setuptools-extra:", "metadata-extra:")):
            extra = selected.split(":", 1)[1]
            if extra not in metadata["extras"]:
                raise BuildBlocker("metadata", "test-extra-unavailable", extra, "select an extra from the built metadata")
            for value in metadata["requires_dist"]:
                parsed = Requirement(value)
                if parsed.marker and parsed.marker.evaluate({"extra": extra}):
                    parsed.marker = None  # the target and selected extra have been evaluated
                    runtime.append(str(parsed))
        execution_requirements = list(dict.fromkeys([*runtime, *deps.get("runtime", []), *deps.get("test", [])]))
        if contract["tests"]["runner"] == "pytest":
            execution_requirements.append("pytest")
        execution = _download_group(project_root, execution_requirements, deps.get("constraints", []), stage / "execution", installer)
        lock = {"schema_version": 2, "build": build, "execution": execution, "metadata": metadata,
                "python": platform.python_version(), "platform": sysconfig.get_platform(),
                "installer": f"pip-{PINNED_PIP_VERSION}", "hook_frontend": f"pip-{PINNED_PIP_VERSION}:vendored-pyproject-hooks",
                "system_tools": system_tools, "selected_test_profile": selected or None}
        lock["sha256"] = _digest(lock)
        revision = destination / lock["sha256"]
        # Publish immutable input sets only. Scratch, logs and resolver tools
        # never become executable dependency inputs.
        if not revision.exists():
            published = stage / "published"
            published.mkdir()
            for group in ("build", "execution"):
                shutil.move(str(stage / group), published / group)
            published.rename(revision)
        for group in ("build", "execution"):
            for record in lock[group]["artifacts"]:
                artifact = revision / group / record["filename"]
                if artifact.is_symlink() or not artifact.is_file() or hashlib.sha256(artifact.read_bytes()).hexdigest() != record["sha256"]:
                    raise BuildBlocker("environment", "dependency-artifact-changed", str(artifact), "restore the immutable artifact revision")
        return lock
    finally:
        shutil.rmtree(stage, ignore_errors=True)


def locked_wheels(project_root: Path, artifact_dir: Path, *, group="execution"):
    if group not in {"build", "execution"}:
        raise ValueError("unknown environment group")
    metadata_path = project_root / "project.json"
    metadata = json.loads(metadata_path.read_text()) if metadata_path.is_file() else {}
    lock = metadata.get("environment_lock")
    if not lock:
        if metadata.get("contract"):
            raise BuildBlocker("environment", "dependency-lock-missing", "project artifacts are not locked", "resolve project dependencies")
        return sorted(artifact_dir.glob("*.whl"))
    records = lock.get("artifacts", [])
    if lock.get("schema_version") == 2:
        if lock.get("python") != platform.python_version() or lock.get("platform") != sysconfig.get_platform():
            raise BuildBlocker("environment", "environment-target-mismatch", "locked interpreter or platform differs from this environment",
                               "prepare a fresh dependency lock on the declared target")
        actual = _digest({key: value for key, value in lock.items() if key != "sha256"})
        if actual != lock.get("sha256"):
            raise BuildBlocker("environment", "invalid-artifact-lock", "lock digest mismatch", "prepare the environment again")
        artifact_dir = artifact_dir / actual / group
        records = lock[group]["artifacts"]
    if artifact_dir.is_symlink() or any(parent.is_symlink() for parent in artifact_dir.parents if parent.is_relative_to(project_root)):
        raise BuildBlocker("environment", "invalid-artifact-lock", "artifact directory is a symlink", "restore the original artifact directory")
    wheels = []
    for record in records:
        name = record.get("filename")
        if not isinstance(name, str) or Path(name).name != name:
            raise BuildBlocker("environment", "invalid-artifact-lock", "unsafe wheel name", "resolve the environment again")
        wheel = artifact_dir / name
        if (not wheel.is_file() or wheel.is_symlink() or not wheel.resolve().is_relative_to(artifact_dir.resolve()) or
                hashlib.sha256(wheel.read_bytes()).hexdigest() != record.get("sha256")):
            raise BuildBlocker("environment", "dependency-artifact-changed", f"locked wheel {name!r} is missing or changed", "restore the original locked artifact or resolve again")
        wheels.append(wheel)
    return wheels


def build_source_wheel(project_root: Path, contract: dict, artifact_dir: Path,
                       sandbox, *, tree="reference", output_dir: Path | None = None):
    registered_backend(contract)
    wheels = locked_wheels(project_root, artifact_dir, group="build")
    python, installer = isolated_environment(sandbox.scratch, wheels, sandbox, name=f"{tree}-build-venv")
    source = sandbox.scratch / f"{tree}-build-source"
    shutil.rmtree(source, ignore_errors=True)
    selected_source = _project_root(project_root, contract, tree)
    excluded = {"native"} if tree == "candidate" and not (_project_root(project_root, contract, "reference") / "native").exists() else set()
    shutil.copytree(selected_source, source, ignore=lambda folder, names: excluded.intersection(names) if Path(folder) == selected_source else [])
    output_dir = output_dir or sandbox.scratch / f"{tree}-project-wheel"
    shutil.rmtree(output_dir, ignore_errors=True)
    output_dir.mkdir(parents=True)
    argv = [str(installer), "-I", "-m", "pip", "--python", str(python), "wheel", "--disable-pip-version-check",
            "--no-input", "--no-deps", "--no-build-isolation", "--no-index", "--wheel-dir", str(output_dir), str(source)]
    result = sandbox.run(argv, cwd=source, timeout=1800, output_limit=100_000,
        log=sandbox.scratch / f"{tree}-project-build.log", extra_env=project_env(python))
    if result.returncode or result.timed_out:
        raise BuildBlocker("build", "project-wheel-build-failed", result.output[-3000:], "review the locked build dependencies and system tools")
    result_wheels = sorted(output_dir.glob("*.whl"))
    if len(result_wheels) != 1:
        raise BuildBlocker("build", "project-wheel-count", str(len(result_wheels)), "select one distribution subdirectory")
    import zipfile
    with zipfile.ZipFile(result_wheels[0]) as archive:
        names = [name for name in archive.namelist() if name.endswith(".dist-info/METADATA")]
        if len(names) != 1:
            raise BuildBlocker("build", "invalid-project-wheel", str(names), "return one distribution metadata directory")
        metadata = _read_metadata(archive.read(names[0]).decode(), contract)
    record = json.loads((project_root / "project.json").read_text()).get("environment_lock") or {}
    if record.get("schema_version") == 2 and metadata != record["metadata"]:
        raise BuildBlocker("build", "project-metadata-changed", metadata["sha256"], "reconfigure and prepare the changed metadata")
    return result_wheels[0]
