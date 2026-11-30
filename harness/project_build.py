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
import tomllib
from urllib.parse import urlparse
from urllib.request import urlopen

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
    return {"PATH": f"{Path(python).parent}:{ROOT / '.toolchain/cargo/bin'}:{ROOT / '.toolchain/uv'}:/usr/bin:/bin:/usr/sbin:/sbin",
            "VIRTUAL_ENV": str(Path(python).parent.parent), "PYTHONPATH": None,
            "PYTHONNOUSERSITE": "1", "PYTEST_DISABLE_PLUGIN_AUTOLOAD": None if plugins else "1",
            "PYO3_PYTHON": str(python), "PIP_CONFIG_FILE": "/dev/null", "PIP_NO_INDEX": "1",
            "PIP_DISABLE_PIP_VERSION_CHECK": "1", "UV_NO_CONFIG": "1", "UV_OFFLINE": "1",
            "UV_PYTHON_DOWNLOADS": "never", "UV_NO_MANAGED_PYTHON": "1"}


def uv_platform():
    machine = platform.machine().lower()
    if platform.system() == "Darwin":
        return "aarch64-apple-darwin" if machine in {"arm64", "aarch64"} else "x86_64-apple-darwin"
    return "aarch64-manylinux2014" if machine in {"arm64", "aarch64"} else "x86_64-manylinux2014"


def _uv_version(path):
    probe = subprocess.run([str(path), "--version"], cwd=ROOT, env={"PATH": "/usr/bin:/bin"},
                           stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30)
    text = (probe.stdout or "").strip()
    return text.split()[1] if probe.returncode == 0 and text.startswith("uv ") else ""


def uv_executable():
    """Pinned uv 0.9.5. A matching binary on PATH is copied into the toolchain the sandbox can read."""
    from scripts.bootstrap_linux import UV_VERSION
    path = ROOT / ".toolchain" / "uv" / "uv"
    if path.is_file() and _uv_version(path) == UV_VERSION:
        return path
    found = shutil.which("uv")
    if found and _uv_version(found) == UV_VERSION:
        path.parent.mkdir(parents=True, exist_ok=True)
        if not path.exists():
            shutil.copy2(found, path)
            path.chmod(0o755)
        if _uv_version(path) == UV_VERSION:
            return path
    raise BuildBlocker("environment", "uv-unavailable", "uv 0.9.5 is not installed",
                       "install the pinned uv binary before resolving or building")


def hook_wheel_path():
    from scripts.bootstrap_linux import PYPROJECT_HOOKS_SHA256, PYPROJECT_HOOKS_URL, hook_wheel
    cached = ROOT / ".toolchain/wheels/pyproject_hooks-1.2.0-py3-none-any.whl"
    if cached.is_file() and hashlib.sha256(cached.read_bytes()).hexdigest() == PYPROJECT_HOOKS_SHA256:
        return cached
    downloaded = hook_wheel(ROOT)
    if downloaded.resolve() != cached.resolve():
        cached.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(downloaded, cached)
    return cached


def hook_python():
    """Interpreter that imports standalone pyproject_hooks 1.2.0 and not pip's vendor copy."""
    from scripts.bootstrap_linux import PYPROJECT_HOOKS_VERSION
    location = ROOT / f".toolchain/hook-tools-{platform.system().lower()}-{platform.machine().lower()}"
    python = location / "bin/python"
    uv = uv_executable()
    env = {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "UV_NO_CONFIG": "1", "UV_PYTHON_DOWNLOADS": "never",
           "UV_OFFLINE": "1", "UV_CACHE_DIR": str(ROOT / ".toolchain/uv-cache")}
    if not python.is_file():
        location.parent.mkdir(parents=True, exist_ok=True)
        created = subprocess.run([str(uv), "venv", "--python", str(ROOT / ".venv/bin/python"), str(location)],
                                 cwd=ROOT, env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=120)
        if created.returncode:
            raise BuildBlocker("environment", "hook-tools-unavailable", created.stderr[-1000:],
                               "create the private pyproject-hooks interpreter with uv")
    probe = subprocess.run([str(python), "-I", "-c", "import pyproject_hooks; print(pyproject_hooks.__version__)"],
                           cwd=ROOT, env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30)
    if probe.returncode or probe.stdout.strip() != PYPROJECT_HOOKS_VERSION:
        installed = subprocess.run([str(uv), "pip", "install", "--offline", "--no-deps", "--no-index",
                                    "--link-mode", "copy", "--python", str(python), str(hook_wheel_path())],
                                   cwd=ROOT, env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=120)
        if installed.returncode:
            raise BuildBlocker("environment", "hook-tools-unavailable", installed.stderr[-1000:],
                               "install pyproject-hooks 1.2.0 into the private hook interpreter")
    return python


def environment_cache_dir(scratch, name):
    path = Path(scratch) / f"{name}-cache"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _wheel_filename(url):
    name = Path(urlparse(url).path).name
    if not name.endswith(".whl"):
        raise BuildBlocker("resolve", "invalid-dependency-wheel", url, "provide a wheel artifact")
    return name


def _compatible_wheel(package):
    from packaging.tags import sys_tags
    from packaging.utils import parse_wheel_filename
    if package.get("vcs") or package.get("directory") or package.get("path") or package.get("url"):
        raise BuildBlocker("resolve", "source-dependency-forbidden", str(package.get("name")),
                           "depend on published wheels, not source checkouts")
    wheels = package.get("wheels") or []
    if not wheels:
        raise BuildBlocker("resolve", "source-dependency-forbidden", str(package.get("name")),
                           "publish a wheel; source distributions are not installed")
    supported = set(sys_tags())
    chosen = None
    for wheel in sorted(wheels, key=lambda item: _wheel_filename(item.get("url") or "")):
        filename = _wheel_filename(wheel.get("url") or "")
        try:
            _parsed = parse_wheel_filename(filename)
        except Exception as error:
            raise BuildBlocker("resolve", "incompatible-wheel", filename, "provide a wheel this interpreter can install") from error
        if _parsed[3].isdisjoint(supported):
            continue
        chosen = wheel
        break
    if chosen is None:
        raise BuildBlocker("resolve", "incompatible-wheel", str(package.get("name")),
                           "resolve a wheel whose tags match this platform")
    digest = ((chosen.get("hashes") or {}).get("sha256") or "")
    if not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise BuildBlocker("resolve", "dependency-hash-mismatch", str(package.get("name")),
                           "require a sha256 hash on every wheel")
    return chosen, digest


def _read_url(url):
    if url.startswith("file:"):
        path = Path(urlparse(url).path)
        return path.read_bytes()
    request = urlopen(url, timeout=120)
    try:
        return request.read()
    finally:
        request.close()


def _materialize_pylock(pylock, destination, *, local_wheels=()):
    from email.parser import BytesParser
    import zipfile
    from .project_discovery import requirement
    data = tomllib.loads(Path(pylock).read_text())
    packages = data.get("packages")
    if not isinstance(packages, list):
        raise BuildBlocker("resolve", "invalid-pylock", "packages", "compile a PEP 751 lock")
    destination.mkdir(parents=True, exist_ok=True)
    artifacts = []
    allowed = {Path(path).resolve() for path in local_wheels}
    for package in packages:
        if not isinstance(package, dict):
            raise BuildBlocker("resolve", "invalid-pylock", str(package), "compile one package record per dependency")
        package = dict(package)
        local = package.get("archive")
        if local:
            location = local.get("url") or local.get("path", "")
            path = Path(urlparse(location).path) if location.startswith("file:") else Path(pylock).parent / location
            if path.resolve() not in allowed:
                raise BuildBlocker("resolve", "source-dependency-forbidden", location,
                                   "use only explicitly pinned, sandbox-built dependency wheels")
            package.pop("archive")
            package["wheels"] = [{"url": path.resolve().as_uri(), "hashes": local.get("hashes")}]
        for wheel in package.get("wheels") or []:
            if "path" in wheel:
                path = (Path(pylock).parent / wheel["path"]).resolve()
                if path not in allowed:
                    raise BuildBlocker("resolve", "source-dependency-forbidden", str(path),
                                       "use only explicitly pinned, sandbox-built dependency wheels")
                wheel["url"] = path.as_uri()
            location = wheel.get("url", "")
            if location.startswith("file:"):
                path = Path(urlparse(location).path).resolve()
                if path in allowed and not (wheel.get("hashes") or {}).get("sha256"):
                    # uv omits hashes for local find-links artifacts. Only
                    # the exact wheels built by our pinned offline recipe may
                    # acquire a controller-computed digest here.
                    wheel["hashes"] = {"sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
        chosen, digest = _compatible_wheel(package)
        payload = _read_url(chosen["url"])
        if hashlib.sha256(payload).hexdigest() != digest:
            raise BuildBlocker("resolve", "dependency-hash-mismatch", str(package.get("name")),
                               "download the wheel whose bytes match the lock")
        filename = _wheel_filename(chosen["url"])
        target = destination / filename
        target.write_bytes(payload)
        parse_wheel_filename(filename)
        with zipfile.ZipFile(target) as archive:
            names = _wheel_metadata_paths(archive)
            if len(names) != 1:
                raise BuildBlocker("resolve", "invalid-dependency-wheel", filename, "provide a valid wheel")
            metadata = BytesParser().parsebytes(archive.read(names[0]))
            for dependency in metadata.get_all("Requires-Dist", []):
                requirement(dependency, filename)
        artifacts.append({"filename": filename, "sha256": digest, "name": metadata["Name"],
                          "version": metadata["Version"]})
    return artifacts


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _wheel_metadata_paths(archive):
    """Return root-level dist-info metadata only; vendored distributions may nest their own."""
    return [name for name in archive.namelist()
            if len(name.split("/")) == 2 and name.endswith(".dist-info/METADATA")]


def _download_group(project_root, requirements, constraints, destination, installer, *, local_wheels=()):
    """Wheel-only uv compile. Hooks and builds stay in the offline sandbox."""
    from .project_discovery import requirement
    destination.mkdir(parents=True, exist_ok=True)
    for value in [*requirements, *constraints]:
        requirement(value, "dependency resolution")
    if not requirements:
        return {"requirements": requirements, "constraints": constraints, "artifacts": []}
    requirements_file = destination.parent / (destination.name + "-requirements.txt")
    requirements_file.write_text("\n".join(requirements) + "\n")
    pylock = destination.parent / ("pylock." + destination.name + ".toml")
    uv = uv_executable()
    argv = [str(uv), "pip", "compile", str(requirements_file), "--format", "pylock.toml",
            "-o", str(pylock), "--python", str(ROOT / ".venv/bin/python"),
            "--python-version", "3.12", "--python-platform", uv_platform(),
            "--only-binary", ":all:", "--generate-hashes", "--no-header",
            "--keyring-provider", "disabled"]
    if constraints:
        constraint_file = destination.parent / (destination.name + "-constraints.txt")
        constraint_file.write_text("\n".join(constraints) + "\n")
        argv += ["--constraints", str(constraint_file)]
    if local_wheels:
        argv += ["--find-links", str(Path(local_wheels[0]).parent)]
    env = clean_env(project_root)
    env.update({"UV_NO_CONFIG": "1", "UV_KEYRING_PROVIDER": "disabled",
                "UV_PYTHON_DOWNLOADS": "never", "UV_NO_MANAGED_PYTHON": "1"})
    result = subprocess.run(argv, cwd=project_root, env=env, stdin=subprocess.DEVNULL,
                            capture_output=True, text=True, timeout=1800)
    if result.returncode or not pylock.is_file():
        raise BuildBlocker("resolve", "dependency-artifact-unavailable", (result.stdout + result.stderr)[-2000:],
                           "select compatible index-published wheel dependencies for this environment")
    artifacts = (_materialize_pylock(pylock, destination, local_wheels=local_wheels) if local_wheels else
                 _materialize_pylock(pylock, destination))
    if local_wheels:
        actual = {row["filename"]: row["sha256"] for row in artifacts}
        for wheel in local_wheels:
            if actual.get(wheel.name) != hashlib.sha256(wheel.read_bytes()).hexdigest():
                raise BuildBlocker("resolve", "dependency-source-wheel-not-selected", wheel.name,
                                   "resolve the exact sandbox-built wheel for each reviewed source dependency")
    return {"requirements": requirements, "constraints": constraints, "artifacts": artifacts}


def without_project_wheel(wheels, project_wheel):
    """Keep the explicit reference/candidate wheel over a locked self-dependency."""
    from packaging.utils import canonicalize_name, parse_wheel_filename

    name, version, _build, _tags = parse_wheel_filename(Path(project_wheel).name)
    identity = canonicalize_name(name), version
    filtered = []
    for wheel in wheels:
        try:
            name, version, _build, _tags = parse_wheel_filename(Path(wheel).name)
        except Exception:
            filtered.append(wheel)
            continue
        if (canonicalize_name(name), version) != identity:
            filtered.append(wheel)
    return filtered


def isolated_environment(scratch, wheels, sandbox, *, name="environment"):
    """Install verified wheels with uv. Each writable environment gets its own cache."""
    env_root = scratch / name
    shutil.rmtree(env_root, ignore_errors=True)
    env_root.parent.mkdir(parents=True, exist_ok=True)
    python = env_root / "bin/python"
    uv = uv_executable()
    created = subprocess.run([str(uv), "venv", "--python", str(ROOT / ".venv/bin/python"), str(env_root)],
        cwd=scratch, env={**clean_env(scratch), "UV_NO_CONFIG": "1", "UV_PYTHON_DOWNLOADS": "never"},
        stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=120)
    if created.returncode:
        raise BuildBlocker("environment", "venv-creation-failed", created.stderr[-2000:],
                           "provide CPython 3.12.6 and uv 0.9.5")
    installer = hook_python()
    if wheels:
        extra = project_env(python)
        extra["UV_CACHE_DIR"] = str(environment_cache_dir(scratch, name))
        argv = [str(uv), "pip", "install", "--offline", "--no-deps", "--no-index", "--link-mode", "copy",
                "--python", str(python), *map(str, wheels)]
        installed = sandbox.run(argv, cwd=scratch, timeout=600, output_limit=20_000,
            log=scratch / (name + "-install.log"), extra_env=extra)
        if installed.returncode or installed.timed_out:
            raise BuildBlocker("environment", "dependency-install-failed", installed.output[-2000:],
                               "refresh the local artifact lock with compatible wheels")
    return python, installer


def _hook(sandbox, source, backend, python, installer, hook):
    output = sandbox.scratch / ("hook-" + hook + ".json")
    output.unlink(missing_ok=True)
    argv = [str(hook_python()), "-I", str(ROOT / "harness/project_hooks.py"),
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
        installer = None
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
        if deps.get("source_builds"):
            from .project_dependency_build import build_source_dependencies
            local_wheels, source_receipts = build_source_dependencies(project_root, deps["source_builds"], stage / "source-wheels")
            constraints = [*deps.get("constraints", []),
                           *(f"{pin['name']}=={pin['version']}" for pin in deps["source_builds"])]
            execution = _download_group(project_root, execution_requirements, constraints,
                                        stage / "execution", installer, local_wheels=local_wheels)
            execution["source_builds"] = source_receipts
        else:
            execution = _download_group(project_root, execution_requirements, deps.get("constraints", []), stage / "execution", installer)
        expected_wheels = deps.get("execution_wheel_hashes")
        actual_wheels = {row["filename"]: row["sha256"] for row in execution["artifacts"]}
        if expected_wheels is not None and expected_wheels != actual_wheels:
            raise BuildBlocker("environment", "accepted-test-lock-mismatch",
                               "resolved execution wheels differ from the accepted test profile",
                               "use the accepted target and restore its exact execution wheels",
                               {"missing": sorted(expected_wheels.keys() - actual_wheels.keys()),
                                "unexpected": sorted(actual_wheels.keys() - expected_wheels.keys()),
                                "changed": sorted(name for name in expected_wheels.keys() & actual_wheels.keys()
                                                  if expected_wheels[name] != actual_wheels[name])})
        lock = {"schema_version": 2, "build": build, "execution": execution, "metadata": metadata,
                "python": platform.python_version(), "platform": sysconfig.get_platform(),
                "installer": "uv-0.9.5", "hook_frontend": "pyproject-hooks-1.2.0",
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
    argv = [str(uv_executable()), "build", "--wheel", "--no-build-isolation", "--offline",
            "--python", str(python), "--out-dir", str(output_dir), str(source)]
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
