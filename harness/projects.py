"""Controller-owned library intake and immutable project snapshots."""
from __future__ import annotations

from dataclasses import asdict, dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tarfile
import tempfile
import tomllib
from urllib.parse import urlparse
from urllib.request import Request, urlopen
import zipfile

from .runtime import ROOT, clean_env, dump
from .project_adapter import (ProjectAdapter, execution_config_hash, infer_adapter,
                              project_contract, validate_adapter)


MAX_SOURCE_BYTES = 256 * 1024 * 1024
PACKAGE_ID = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,99}$")


@dataclass(frozen=True)
class ProjectSpec:
    id: str
    name: str
    version: str
    target: str
    source_hash: str
    root: str
    reference: str
    candidate: str
    import_root: str
    package: str
    tests: list[str]
    guide: str
    guide_hash: str
    workload: str | None = None
    source_url: str | None = None
    adapter: dict | None = None
    contract: dict | None = None
    configuration_hash: str | None = None
    environment_lock: dict | None = None
    contract_overrides: dict | None = None
    workload_hash: str | None = None

    def metadata(self):
        return asdict(self)

    @classmethod
    def restore(cls, value):
        fields = cls.__dataclass_fields__
        return cls(**{key: val for key, val in value.items() if key in fields})


def _safe_name(value: str) -> str:
    canonical = re.sub(r"[-_.]+", "-", value).lower()
    if not PACKAGE_ID.fullmatch(canonical):
        raise ValueError("library name must contain only letters, digits, dots, underscores, or hyphens")
    return canonical


def _configuration_hash(contract, environment_lock, adapter=None, workload_hash=None):
    payload = {"contract": contract, "adapter": adapter, "environment_lock": environment_lock}
    if workload_hash is not None:
        payload["workload_hash"] = workload_hash
    return hashlib.sha256(json.dumps(payload, sort_keys=True,
                                     separators=(",", ":")).encode()).hexdigest()


def _load_workload(path: Path):
    if path.is_symlink() or not path.is_file() or path.stat().st_size > 4 * 1024 * 1024:
        raise ValueError("workload must be a regular file no larger than 4 MiB")
    try:
        from .project_analysis import validate_workloads, workload_hash
        value = validate_workloads(json.loads(path.read_text()))
    except (ValueError, UnicodeDecodeError) as error:
        raise ValueError("workload file must be valid PortLab workload JSON") from error
    return value, workload_hash(value)


def _contract_override(base, override, reference, *, allow_unselected=False):
    """Merge reviewed declarative overrides after rejecting commands and unsafe paths."""
    if not isinstance(override, dict) or set(override) - {
            "source", "imports", "project_build", "tests", "dependencies"}:
        raise ValueError("contract override contains unsupported fields")
    result = json.loads(json.dumps(base))
    for section, value in override.items():
        if isinstance(value, dict) and isinstance(base.get(section), dict):
            result[section] = {**result[section], **value}
        else:
            result[section] = value
    source = result.get("source", {})
    if not isinstance(source, dict) or set(source) - {"subdirectory", "python", "target"}:
        raise ValueError("contract source contains unsupported fields")
    subdir = Path(source.get("subdirectory", "."))
    if subdir.is_absolute() or ".." in subdir.parts or not (reference / subdir).is_dir():
        raise ValueError("contract source subdirectory is unsafe or missing")
    python_versions = source.get("python", ["3.12.6"])
    if not isinstance(python_versions, list) or not python_versions or not all(
            isinstance(value, str) and re.fullmatch(r"\d+\.\d+(?:\.\d+)?", value)
            for value in python_versions):
        raise ValueError("contract source.python must be a list of Python version identifiers")
    if not isinstance(source.get("target", ""), str) or not source.get("target", ""):
        raise ValueError("contract source.target must name a target environment")
    imports = result.get("imports", {})
    if not isinstance(imports, dict) or set(imports) - {"root", "layout", "package_data", "modules", "source_files"}:
        raise ValueError("contract imports contain unsupported fields")
    import_root = Path(imports.get("root", "."))
    if import_root.is_absolute() or ".." in import_root.parts or not (reference / import_root).is_dir():
        raise ValueError("contract import root is unsafe or missing")
    if imports.get("layout") not in {"flat-package", "src-package", "single-module", "namespace-package", "multi-package"}:
        raise ValueError("contract imports.layout is unsupported")
    modules = imports.get("modules", [])
    if not isinstance(modules, list) or not modules or not all(
            isinstance(item, str) and all(part.isidentifier() for part in item.split(".")) for item in modules):
        raise ValueError("contract imports.modules must be a non-empty list of import names")
    source_files = imports.get("source_files", [])
    package_data = imports.get("package_data", [])
    if not isinstance(source_files, list) or not all(isinstance(x, str) for x in source_files):
        raise ValueError("contract imports.source_files must be a string list")
    if not isinstance(package_data, list) or not all(isinstance(x, str) for x in package_data):
        raise ValueError("contract imports.package_data must be a string list")
    for relative in source_files:
        path = Path(relative)
        if path.is_absolute() or ".." in path.parts or not (reference / path).is_file():
            raise ValueError("contract import source file is unsafe or missing")
    package_root = reference / import_root
    primary = modules[0].split(".")
    data_root = package_root.joinpath(*primary)
    for pattern in package_data:
        path = Path(pattern)
        if path.is_absolute() or ".." in path.parts or not any(
                item.is_file() and not item.is_symlink() for item in data_root.glob(pattern)):
            raise ValueError("contract imports.package_data contains an unsafe or unmatched pattern")
    build = result.get("project_build", {})
    from .project_adapter import PROJECT_BUILD_BACKENDS, TEST_RUNNERS
    if not isinstance(build, dict) or set(build) - {"backend", "requires", "dynamic_metadata", "adapter_id"}:
        raise ValueError("contract project_build contains unsupported fields")
    if build.get("backend") not in PROJECT_BUILD_BACKENDS or build.get("adapter_id") != "pep517-wheel-v1":
        raise ValueError("contract project build adapter is not registered")
    build_requires = build.get("requires", [])
    if not isinstance(build_requires, list) or not all(
            isinstance(x, str) and x.strip() and not x.startswith("-") for x in build_requires):
        raise ValueError("contract project_build.requires must be a string list")
    dynamic_metadata = build.get("dynamic_metadata", [])
    if not isinstance(dynamic_metadata, list) or not all(isinstance(x, str) for x in dynamic_metadata):
        raise ValueError("contract project_build.dynamic_metadata must be a string list")
    tests = result.get("tests", {})
    if not isinstance(tests, dict) or set(tests) - {
            "runner", "profile", "files", "roots", "config", "support_paths", "host_timing_probes", "import_mode"}:
        raise ValueError("contract tests contain unsupported fields")
    if tests.get("runner") not in TEST_RUNNERS and not (allow_unselected and tests.get("runner") is None):
        raise ValueError("contract tests.runner must select a supported test runner")
    if "import_mode" in tests and (tests.get("runner") != "pytest" or
                                   tests["import_mode"] not in ("importlib", "prepend", "append")):
        raise ValueError("contract tests.import_mode must select a supported pytest import mode")
    for field in ("files", "roots", "support_paths", "host_timing_probes"):
        values = tests.get(field, [])
        if not isinstance(values, list) or not all(isinstance(x, str) for x in values):
            raise ValueError(f"contract tests.{field} must be a string list")
        for item in values:
            path = Path(item)
            if path.is_absolute() or ".." in path.parts or not (reference / path).exists():
                raise ValueError(f"contract tests.{field} contains a missing or unsafe path")
    profile = tests.get("profile")
    if profile is not None and (not isinstance(profile, str) or not re.fullmatch(r"[A-Za-z0-9_./:-]{1,200}", profile)):
        raise ValueError("contract tests.profile must be a safe profile identifier")
    config_file = tests.get("config")
    if config_file is not None:
        path = Path(config_file)
        if path.is_absolute() or ".." in path.parts or not (reference / path).is_file():
            raise ValueError("contract tests.config is unsafe or missing")
    dependencies = result.get("dependencies", {})
    if not isinstance(dependencies, dict) or set(dependencies) - {
            "runtime", "test", "test_profiles", "selected_test_profile", "selection_required", "system",
            "constraints", "profile_constraints", "execution_wheel_hashes", "source_builds"}:
        raise ValueError("contract dependencies contain unsupported fields")
    from .project_dependency_build import validate_source_builds
    validate_source_builds(dependencies.get("source_builds", []))
    wheel_hashes = dependencies.get("execution_wheel_hashes", {})
    if not isinstance(wheel_hashes, dict) or any(
            not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9_.+-]+\.whl", name)
            or not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest)
            for name, digest in wheel_hashes.items()):
        raise ValueError("contract dependencies.execution_wheel_hashes must map wheel filenames to SHA-256 digests")
    profiles = dependencies.get("test_profiles", {})
    if not isinstance(profiles, dict) or any(not isinstance(name, str) or not isinstance(values, list) or
            not all(isinstance(value, str) for value in values) for name, values in profiles.items()):
        raise ValueError("contract dependencies.test_profiles must map names to requirement lists")
    selected_profile = dependencies.get("selected_test_profile")
    if selected_profile is not None and selected_profile not in profiles:
        raise ValueError("contract dependencies.selected_test_profile does not name an inferred test profile")
    if selected_profile:
        dependencies["test"] = list(profiles[selected_profile]) + list(override.get("dependencies", {}).get("test", []))
        dependencies["constraints"] = list(dependencies.get("profile_constraints", {}).get(selected_profile, [])) + list(override.get("dependencies", {}).get("constraints", []))
        dependencies["selection_required"] = False
    elif len(result.get("discovery", {}).get("test_candidates", profiles)) > 1:
        dependencies["selection_required"] = True
    for group in ("runtime", "test", "constraints", "system"):
        values = dependencies.get(group, [])
        if not isinstance(values, list) or not all(isinstance(value, str) and value.strip() for value in values):
            raise ValueError(f"contract dependencies.{group} must be a string list")
        if group == "system" and any(not re.fullmatch(r"[A-Za-z0-9_.+-]+", value) for value in values):
            raise ValueError("system requirements must be tool names, not commands")
        if group != "system":
            from packaging.requirements import Requirement
            for value in values:
                if value.startswith("-"):
                    raise ValueError("dependency requirements cannot be installer options")
                try:
                    from .project_discovery import requirement
                    requirement(value, group)
                except Exception as error:
                    raise ValueError(f"invalid dependency requirement: {value}") from error
    from .project_discovery import requirement, safe_path
    for value in build_requires:
        requirement(value, "project_build.requires")
    for values in profiles.values():
        for value in values:
            requirement(value, "test_profiles")
    if not isinstance(dependencies.get("profile_constraints", {}), dict):
        raise ValueError("profile_constraints must be a mapping")
    for values in dependencies.get("profile_constraints", {}).values():
        if not isinstance(values, list):
            raise ValueError("profile_constraints must contain requirement lists")
        for value in values:
            requirement(value, "profile_constraints")
    for field in ("files", "roots", "support_paths", "host_timing_probes"):
        for item in tests.get(field, []):
            safe_path(reference, item)
            if field != "files" and item == ".":
                raise ValueError("suite directories cannot be the source checkout root")
    return result


def _hash_tree(root: Path) -> str:
    digest = hashlib.sha256()
    ignored_directories = {".git", ".hg", ".svn", "__pycache__", ".pytest_cache",
                           ".mypy_cache", ".ruff_cache", "target", "build", "dist"}
    def included(path):
        relative = path.relative_to(root)
        return (not ignored_directories.intersection(relative.parts) and
                not any(part.endswith(".egg-info") for part in relative.parts) and
                not path.name.endswith((".pyc", ".pyo")))

    for path in sorted(p for p in root.rglob("*") if p.is_file() and included(p)):
        if path.is_symlink():
            raise ValueError(f"source contains a symlink: {path.relative_to(root)}")
        relative = path.relative_to(root).as_posix().encode()
        digest.update(len(relative).to_bytes(4, "big"))
        digest.update(relative)
        content = path.read_bytes()
        digest.update(len(content).to_bytes(8, "big"))
        digest.update(content)
    return digest.hexdigest()


def _copy_source(source: Path, destination: Path) -> None:
    if not source.is_dir():
        raise ValueError("source path must name an extracted Python project directory")
    source = source.resolve()
    total = 0
    for path in source.rglob("*"):
        if path.is_symlink():
            raise ValueError(f"source contains a symlink: {path.relative_to(source)}")
        if path.is_file():
            total += path.stat().st_size
            if total > MAX_SOURCE_BYTES:
                raise ValueError("source exceeds the 256 MiB intake limit")
    shutil.copytree(source, destination, ignore=shutil.ignore_patterns(
        ".git", ".hg", ".svn", "__pycache__", "*.pyc", ".pytest_cache", ".mypy_cache",
        ".ruff_cache", "target", "build", "dist", "*.egg-info"))


def _download(url: str) -> tuple[bytes, str]:
    parsed = urlparse(url)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
        raise ValueError("source URLs must use HTTPS and cannot embed credentials")
    request = Request(url, headers={"User-Agent": "PortLab/1.0"})
    with urlopen(request, timeout=30) as response:
        data = response.read(MAX_SOURCE_BYTES + 1)
        if len(data) > MAX_SOURCE_BYTES:
            raise ValueError("downloaded source exceeds the 256 MiB intake limit")
        final = urlparse(response.geturl())
        if final.scheme != "https":
            raise ValueError("source download redirected away from HTTPS")
        return data, response.geturl()


def _pypi_source(target: str, version: str | None):
    name = _safe_name(target)
    request = Request(f"https://pypi.org/pypi/{name}/json", headers={"User-Agent": "PortLab/1.0"})
    with urlopen(request, timeout=30) as response:
        metadata = json.load(response)
    selected = version or metadata["info"].get("version")
    release = metadata.get("releases", {}).get(selected, [])
    archives = [item for item in release if item.get("packagetype") == "sdist"]
    if len(archives) != 1:
        raise ValueError("the pinned PyPI release must contain exactly one source archive")
    record = archives[0]
    blob, final_url = _download(record["url"])
    actual = hashlib.sha256(blob).hexdigest()
    if actual != record.get("digests", {}).get("sha256"):
        raise ValueError("PyPI source archive hash did not match its release metadata")
    return name, selected, blob, actual, final_url


def _extract_archive(blob: bytes, name: str, destination: Path) -> Path:
    staging = destination / "_extract"
    staging.mkdir(parents=True)
    import io
    source = io.BytesIO(blob)
    if zipfile.is_zipfile(source):
        source.seek(0)
        with zipfile.ZipFile(source) as archive:
            for info in archive.infolist():
                path = Path(info.filename)
                mode = info.external_attr >> 16
                if path.is_absolute() or ".." in path.parts or (mode & 0o170000) == 0o120000:
                    raise ValueError("source archive contains an unsafe path or symlink")
                if info.file_size > MAX_SOURCE_BYTES:
                    raise ValueError("archive member exceeds the source size limit")
                archive.extract(info, staging)
    else:
        source.seek(0)
        try:
            with tarfile.open(fileobj=source, mode="r:*") as archive:
                members = archive.getmembers()
                for member in members:
                    path = Path(member.name)
                    if path.is_absolute() or ".." in path.parts or member.issym() or member.islnk() or member.isdev():
                        raise ValueError("source archive contains an unsafe path or link")
                    if member.size > MAX_SOURCE_BYTES:
                        raise ValueError("archive member exceeds the source size limit")
                archive.extractall(staging, members=members, filter="data")
        except tarfile.TarError as error:
            raise ValueError("source URL must point to a .zip, .tar.gz, .tgz, or PyPI source archive") from error
    roots = [path for path in staging.iterdir() if path.is_dir()]
    if len(roots) == 1:
        return roots[0]
    if any(path.suffix == ".py" for path in staging.iterdir()):
        return staging
    raise ValueError("archive must contain one project root")


def _project_info(source: Path, requested_name: str, requested_version: str | None, *, strict_identity=False):
    pyproject = source / "pyproject.toml"
    if pyproject.is_file():
        try:
            project = tomllib.loads(pyproject.read_text()).get("project", {})
        except (tomllib.TOMLDecodeError, UnicodeDecodeError):
            project = {}
        name = project.get("name", requested_name)
        if strict_identity and _safe_name(str(name)) != _safe_name(requested_name):
            raise ValueError("source distribution identity differs from the pinned PyPI project")
        if requested_version and project.get("version"):
            from packaging.version import Version
            if Version(str(project["version"])) != Version(requested_version):
                raise ValueError("source version differs from the requested pinned version")
        version = requested_version or project.get("version", "0+unknown")
    else:
        name, version = requested_name, requested_version or "0+unknown"
    return _safe_name(str(name)), str(version)


def _package_root(reference: Path, name: str) -> tuple[Path, str]:
    candidate_roots = [reference / "src", reference]
    module = name.replace("-", "_")
    for root in candidate_roots:
        if (root / module / "__init__.py").is_file():
            return root, module
    for root in candidate_roots:
        if (root / f"{module}.py").is_file():
            return root, module
    packages = [p for root in candidate_roots if root.is_dir() for p in root.iterdir()
                if p.is_dir() and (p / "__init__.py").is_file() and not p.name.startswith((".", "test", "docs", "build"))]
    aliases = {name.replace("-", "_"), name.replace("-", "_").removesuffix("_upstream"),
               name.replace("-", "_").removesuffix("_src")}
    matches = [p for p in packages if p.name.lower() in aliases]
    if len(matches) == 1:
        return matches[0].parent, matches[0].name
    if len(packages) == 1:
        return packages[0].parent, packages[0].name
    raise ValueError("cannot identify one importable Python package from the project metadata")


def _tests(reference: Path) -> list[str]:
    roots = [p for p in ("tests", "test") if (reference / p).is_dir()]
    return sorted({str(path.relative_to(reference)) for root in roots
                   for pattern in ("test*.py", "*_test.py")
                   for path in (reference / root).rglob(pattern) if path.is_file()})


def _default_guide(name: str, version: str, source_hash: str) -> str:
    return f"""# PortLab optimization guide: {name} {version}

Source SHA-256: `{source_hash}`

## Goal and fixed policy

Discovery ranks public-call roots and their reachable hot helpers using a source-resolved inventory. Nested hot functions contribute to the time of their enclosing operation. For cumulative runs, the controller freezes the selected workload mix and orders non-overlapping work packets before editing. Work in one checkout and preserve earlier ports and their exports. Each packet identifies the measured objective, source paths, exact file grants, and mapped tests. Checkpoint every change and record the members implemented. The controller owns combined correctness, independent review, and the final paired benchmark. Final acceptance requires aggregate runtime to improve by at least 5% and rules out a slowdown greater than 5% for every timed workload, using 95% confidence intervals. Process peak RSS remains diagnostic.

## Planning the native boundary

- Check which implementation the installed reference uses. Some public Python APIs already dispatch to optimized native code. Estimate what work your proposed path saves end to end, including dispatch, input conversion, and building equivalent Python results.
- Choose a boundary that handles a meaningful unit of work in one call. Prefer borrowing read-only input when the PyO3 API and lifetime allow it. Count copies of strings and buffers, intermediate allocations, Python object construction, and crossings back into Python.
- Keep eligibility checks cheap and preserve the upstream path for unsupported arguments, subclasses, callbacks, and options. Follow the library's existing validation order. Preserve exception types, messages, and attributes as well as successful results, mutation, ordering, and observable object identity.
- Keep prior exports and avoid repeating work shared by packets. If the extension exposes a call counter, name it `fast_call_count` and increment it at each eligible entry across all ports. Use the compile template while editing. The controller observes the native entry points and fallback behavior on frozen cases using the installed wheel.

## Compatibility and boundaries

The untouched Python package and complete upstream test suite are the oracle. Keep the public Python API and unsupported-input behavior. A fast path must prove eligible inputs execute compiled Rust; other inputs retain the existing Python path. Do not change upstream files, tests, workloads, measurement policy, dependency locks, or controller code. Keep Rust safe, offline, and restricted to the locked PyO3 dependency.

## Reproducibility and review

The source hash, test outcomes, workload definitions, baselines, candidate samples, confidence intervals, and reviewer decision are recorded for every accepted opportunity. Workloads and their expected outputs are frozen before implementation. The independent reviewer receives the final diff and harness evidence, not the writer conversation. Only the harness accepts changes on an isolated project branch.

## Legacy search runs

Runs recorded with the search workflow retain a candidate when the broad mix supports at least 1% improvement. Deferred members stay pending. One repair is allowed for a promising search result on the same task. Handoff and infrastructure failures are not performance evidence.
"""


def _read_configuration(path):
    if path is None:
        return None, {}
    raw = json.loads(path.read_text())
    if not isinstance(raw, dict):
        raise ValueError("project configuration must be a JSON object")
    if "contract" in raw or "adapter" in raw:
        if set(raw) - {"adapter", "contract"} or not isinstance(raw.get("contract", {}), dict):
            raise ValueError("project configuration contains unsupported fields")
        override = raw.get("contract", {})
        if set(override) - {"source", "imports", "project_build", "tests", "dependencies"} or any(not isinstance(value, dict) for value in override.values()):
            raise ValueError("contract override must contain declarative section objects")
        return raw.get("adapter"), override
    return raw, {}


def prepare_project(target: str, *, version: str | None = None,
                    workload: Path | None = None, adapter: Path | None = None,
                    root: Path = ROOT, subdirectory=None, test_profile=None,
                    discovery_only=False) -> ProjectSpec:
    """Pin source, initializing a candidate and Git history for optimization projects."""
    if not target or not target.strip():
        raise ValueError("provide a library name, HTTPS source archive URL, or local source directory")
    target = target.strip()
    raw_adapter, contract_override = _read_configuration(adapter)
    subdirectory = subdirectory if subdirectory is not None else contract_override.get("source", {}).get("subdirectory", ".")
    if "source" in contract_override:
        contract_override["source"]["subdirectory"] = subdirectory
    temp_parent = Path(tempfile.mkdtemp(prefix="portlab-intake-"))
    intake_root = root / "runs/projects"
    intake_root.mkdir(parents=True, exist_ok=True)
    staging_project = None
    source_url = None
    requested_name = Path(target).expanduser().name if Path(target).expanduser().exists() else target
    if Path(target).expanduser().exists():
        requested_name = re.sub(r"(?:[_-](?:upstream|source|src))$", "", requested_name, flags=re.I)
    resolved_version = version or "0+unknown"
    expected_hash = None
    try:
        if Path(target).expanduser().exists():
            source = Path(target).expanduser().resolve()
            name = _safe_name(requested_name)
        elif target.startswith("https://"):
            blob, source_url = _download(target)
            expected_hash = hashlib.sha256(blob).hexdigest()
            guessed = Path(urlparse(target).path).name.split("-")[0] or "python-project"
            name, resolved_version = _safe_name(guessed), version or "0+unknown"
            source = _extract_archive(blob, name, temp_parent)
        else:
            name, resolved_version, blob, expected_hash, source_url = _pypi_source(target, version)
            source = _extract_archive(blob, name, temp_parent)
        if not source.is_dir():
            raise ValueError("resolved project source is not a directory")
        from .project_discovery import safe_path
        selected_source = safe_path(source, subdirectory)
        if not selected_source.is_dir():
            raise ValueError("project subdirectory is missing")
        pypi_identity = not Path(target).expanduser().exists() and not target.startswith("https://")
        name, resolved_version = _project_info(selected_source, name,
            version or (resolved_version if pypi_identity else None), strict_identity=pypi_identity)
        normalized = temp_parent / "normalized"
        _copy_source(source, normalized)
        source_hash = _hash_tree(normalized)
        if expected_hash and source_url and not Path(target).exists():
            # The archive digest is pinned in addition to the extracted tree digest.
            archive_hash = expected_hash
        else:
            archive_hash = None
        project_id = f"{name[:70]}-{hashlib.sha256((resolved_version + source_hash).encode()).hexdigest()[:10]}"
        if not PACKAGE_ID.fullmatch(project_id):
            raise ValueError("could not create a safe project identifier")
        project_root = intake_root / project_id
        if project_root.exists():
            existing = json.loads((project_root / "project.json").read_text())
            if existing.get("source_hash") != source_hash:
                raise RuntimeError("project identifier collision with different source")
            if adapter or test_profile or subdirectory != "." or workload is not None:
                return configure_project(project_id, adapter, root, subdirectory=subdirectory,
                                        test_profile=test_profile, workload=workload)
            return load_project(project_id, root)
        final_project_root = project_root
        staging_project = Path(tempfile.mkdtemp(prefix=".prepare-", dir=intake_root))
        project_root = staging_project
        reference = project_root / "reference"
        _copy_source(normalized, reference)
        candidate = project_root / "candidate"
        if not discovery_only:
            shutil.copytree(reference, candidate)
        else:
            # Linux discovery sandboxes mount both trees even though discovery
            # only executes the untouched reference package. Keep the candidate
            # mount present without duplicating the checkout.
            candidate.mkdir()
        tests = _tests(reference)
        project_adapter = (validate_adapter(raw_adapter, reference, name, resolved_version) if raw_adapter else
                           infer_adapter(reference, name, resolved_version, subdirectory=subdirectory,
                                         imports=contract_override.get("imports")))
        if project_adapter.package:
            import_root = reference / project_adapter.import_root
            package = project_adapter.package
        else:
            module_path = Path(project_adapter.module_file)
            import_root, package = reference / module_path.parent, module_path.stem
        selected_workload = None
        selected_workload_hash = None
        if workload is not None:
            workload = workload.expanduser().resolve()
            value, selected_workload_hash = _load_workload(workload)
            destination = project_root / "workloads" / "user.json"
            destination.parent.mkdir(parents=True)
            dump(destination, value)
            selected_workload = "workloads/user.json"
        guide = _default_guide(name, resolved_version, source_hash)
        guide_path = project_root / "OPTIMIZING.md"
        guide_path.write_text(guide)
        contract = project_contract(reference, name, resolved_version, project_adapter,
            override=contract_override, subdirectory=subdirectory, test_profile=test_profile)
        contract_digest = _configuration_hash(contract, None, project_adapter.as_dict(),
                                              selected_workload_hash)
        selected_tests = contract.get("tests", {}).get("files", tests)
        spec = ProjectSpec(project_id, name, resolved_version, target, source_hash,
                           str(final_project_root), "reference", "candidate",
                           str(import_root.relative_to(reference)), package, selected_tests,
                           "OPTIMIZING.md", hashlib.sha256(guide.encode()).hexdigest(),
                           selected_workload, source_url, project_adapter.as_dict(),
                           contract, contract_digest, contract_overrides=contract_override,
                           workload_hash=selected_workload_hash)
        dump(project_root / "project.json", spec.metadata())
        dump(project_root / "source-lock.json", {"name": name, "version": resolved_version,
            "source_hash": source_hash, "archive_hash": archive_hash, "source_url": source_url})
        if not discovery_only:
            (project_root / ".gitignore").write_text("runs/\n.venv/\n.tasks/\n*.so\n*.dylib\nnative/target/\n")
            subprocess.run(["git", "init", "-b", "main"], cwd=project_root,
                           env=clean_env(project_root), check=True, capture_output=True)
            subprocess.run(["git", "-c", "core.hooksPath=/dev/null", "-c", "credential.helper=",
                            "add", "-A"], cwd=project_root, env=clean_env(project_root), check=True,
                           capture_output=True)
            subprocess.run(["git", "-c", "core.hooksPath=/dev/null", "-c", "credential.helper=",
                            "-c", "user.name=PortLab Harness", "-c", "user.email=portlab@localhost",
                            "commit", "-m", "Pin pristine project source"], cwd=project_root,
                           env=clean_env(project_root), check=True, capture_output=True)
        project_root.rename(final_project_root)
        staging_project = None
        return spec
    except Exception:
        raise
    finally:
        if staging_project is not None:
            shutil.rmtree(staging_project, ignore_errors=True)
        shutil.rmtree(temp_parent, ignore_errors=True)


def load_project(project_id: str, root: Path = ROOT, *, validate_config: bool = True) -> ProjectSpec:
    if not PACKAGE_ID.fullmatch(project_id):
        raise ValueError("invalid project ID")
    path = root / "runs/projects" / project_id / "project.json"
    if not path.is_file():
        raise ValueError(f"unknown project: {project_id}")
    spec = ProjectSpec.restore(json.loads(path.read_text()))
    # Absolute roots are recorded for convenient metadata, but a prepared
    # workspace may be relocated (for example, from a laptop to the Linux VM).
    # Resolve the project from the caller's trusted storage root and validated
    # project ID instead of trusting the stale path serialized on the old host.
    project_root = (root / "runs/projects" / project_id).resolve()
    if not project_root.is_relative_to((root / "runs/projects").resolve()):
        raise ValueError("project metadata escapes the project storage root")
    spec = ProjectSpec(**{**spec.__dict__, "root": str(project_root)})
    if (spec.reference, spec.candidate, spec.guide) != ("reference", "candidate", "OPTIMIZING.md"):
        raise ValueError("project metadata contains an unexpected managed path")
    import_root = Path(spec.import_root)
    if import_root.is_absolute() or ".." in import_root.parts or not spec.package.isidentifier():
        raise ValueError("project metadata contains an unsafe package path")
    if not (project_root / spec.reference / import_root).is_dir():
        raise ValueError("project package path is missing")
    for test in spec.tests:
        relative = Path(test)
        if relative.is_absolute() or ".." in relative.parts or not (project_root / spec.reference / relative).is_file():
            raise ValueError("project metadata contains an unsafe or missing test path")
    if spec.workload:
        workload_path = Path(spec.workload)
        if workload_path.is_absolute() or ".." in workload_path.parts:
            raise ValueError("project metadata contains an unsafe workload path")
        workload_file = project_root / workload_path
        if not workload_file.resolve().is_relative_to(project_root):
            raise ValueError("project workload path escapes the project storage root")
        _, actual_workload_hash = _load_workload(workload_file)
        if spec.workload_hash is not None and spec.workload_hash != actual_workload_hash:
            raise ValueError("frozen project workload changed after configuration")
    if _hash_tree(project_root / spec.reference) != spec.source_hash:
        raise ValueError("pinned reference source changed after intake")
    if validate_config and spec.adapter is not None:
        adapter = validate_adapter(spec.adapter, project_root / spec.reference,
                                   spec.name, spec.version)
        actual_hash = (_configuration_hash(spec.contract, spec.environment_lock, spec.adapter,
                                          spec.workload_hash) if spec.contract else
                       execution_config_hash(adapter))
        if spec.configuration_hash != actual_hash:
            raise ValueError("project execution configuration changed after preparation")
        if spec.environment_lock:
            artifact_dir = project_root / "runs/controller/project-artifacts"
            from .project_build import locked_wheels
            for group in ("build", "execution"):
                locked_wheels(project_root, artifact_dir, group=group)
            for name, record in spec.environment_lock.get("system_tools", {}).items():
                executable = Path(record.get("path", ""))
                if (not re.fullmatch(r"[A-Za-z0-9_.+-]+", name) or not executable.is_absolute() or
                        not executable.is_file() or executable.is_symlink() or
                        hashlib.sha256(executable.read_bytes()).hexdigest() != record.get("sha256")):
                    raise ValueError("locked project system tool is missing or changed")
    guide_path = project_root / spec.guide
    if not guide_path.is_file() or (validate_config and
            hashlib.sha256(guide_path.read_bytes()).hexdigest() != spec.guide_hash):
        raise ValueError("optimization guide changed after project preparation")
    return spec


def approve_project_guide(project_id: str, reviewer: str, root: Path = ROOT):
    if not reviewer.strip():
        raise ValueError("reviewer name is required")
    spec = load_project(project_id, root)
    approval = {"reviewer": reviewer, "project_id": project_id,
                "source_hash": spec.source_hash, "guide_hash": spec.guide_hash,
                "configuration_hash": spec.configuration_hash}
    dump(Path(spec.root) / "guide-approval.json", approval)
    return approval


def live_preflight_project(project_id: str, root: Path = ROOT):
    import os
    if not os.environ.get("DEEPSEEK_API_KEY"):
        raise ValueError("DEEPSEEK_API_KEY is not configured in the controller environment")
    spec = load_project(project_id, root)
    if spec.adapter is None or spec.configuration_hash is None:
        raise ValueError("this historical project needs configure-project and renewed guide approval")
    approval_path = Path(spec.root) / "guide-approval.json"
    approval = json.loads(approval_path.read_text()) if approval_path.is_file() else {}
    if (approval.get("source_hash") != spec.source_hash or
            approval.get("guide_hash") != spec.guide_hash or
            approval.get("configuration_hash") != spec.configuration_hash):
        raise ValueError("review this project's exact pinned source and guide before live calls")
    if spec.contract is not None and spec.environment_lock is None:
        raise ValueError("resolve the project's build and test dependencies before live optimization")
    return spec


def configure_project(project_id: str, adapter_file: Path | None = None, root: Path = ROOT,
                      *, subdirectory=None, test_profile=None, resolve_dependencies=False,
                      workload: Path | None = None):
    """Explicitly upgrade a snapshot, preserving its historical configuration."""
    spec = load_project(project_id, root, validate_config=False)
    reference = Path(spec.root) / spec.reference
    raw_adapter, new_override = _read_configuration(adapter_file)
    override = json.loads(json.dumps(spec.contract_overrides or {}))
    for section, value in new_override.items():
        override[section] = {**override.get(section, {}), **value} if isinstance(value, dict) else value
    test_profile = test_profile or override.get("dependencies", {}).get("selected_test_profile") or (spec.contract or {}).get("dependencies", {}).get("selected_test_profile")
    if raw_adapter is None and not new_override.get("imports") and subdirectory is None:
        raw_adapter = spec.adapter
    if subdirectory is not None:
        override.setdefault("source", {})["subdirectory"] = subdirectory
    subdirectory = subdirectory or override.get("source", {}).get("subdirectory", (spec.contract or {}).get("source", {}).get("subdirectory", "."))
    adapter = (validate_adapter(raw_adapter, reference, spec.name, spec.version) if raw_adapter else
               infer_adapter(reference, spec.name, spec.version, subdirectory=subdirectory, imports=override.get("imports")))
    contract = project_contract(reference, spec.name, spec.version, adapter, override=override,
                                subdirectory=subdirectory, test_profile=test_profile)
    # A workload change does not alter the project's build or execution
    # dependencies. Keep the immutable lock in that case so offline workload
    # updates do not unnecessarily resolve the same artifacts again. Any
    # contract change still invalidates the lock and requires preparation.
    comparable_contract = json.loads(json.dumps(contract))
    previous_contract = spec.contract or {}
    # A prepared contract can contain backend-discovered metadata which is not
    # visible to static rediscovery (for example Requires-Python). Fill only
    # missing discovery fields from that same locked metadata before deciding
    # whether a workload-only update can reuse the lock.
    for field in ("name", "version", "requires_python"):
        if not comparable_contract.get("distribution", {}).get(field):
            comparable_contract.setdefault("distribution", {})[field] = (
                previous_contract.get("distribution", {}).get(field, ""))
    reusable_lock = (spec.environment_lock
                     if comparable_contract == previous_contract else None)
    if reusable_lock is not None:
        contract = comparable_contract
    digest = _configuration_hash(contract, reusable_lock, adapter.as_dict())
    updated = ProjectSpec(**{**spec.__dict__, "adapter": adapter.as_dict(), "contract": contract,
        "import_root": adapter.import_root if adapter.package else str(Path(adapter.module_file).parent),
        "package": adapter.package or Path(adapter.module_file).stem,
        "guide_hash": hashlib.sha256((Path(spec.root) / spec.guide).read_bytes()).hexdigest(),
        "environment_lock": reusable_lock,
        "configuration_hash": digest, "tests": contract["tests"]["files"], "contract_overrides": override})
    selected_workload, selected_workload_hash = spec.workload, spec.workload_hash
    if workload is not None:
        source = workload.expanduser().resolve()
        value, selected_workload_hash = _load_workload(source)
        selected_workload = f"runs/controller/workloads/{selected_workload_hash}.json"
        project_root = Path(spec.root).resolve()
        destination = project_root / selected_workload
        if not destination.parent.resolve().is_relative_to(project_root):
            raise ValueError("workload artifact path escapes the project storage root")
        if any(path.is_symlink() for path in (project_root / "runs", project_root / "runs/controller",
                                               project_root / "runs/controller/workloads")):
            raise ValueError("workload artifact directory cannot contain symlinks")
        if destination.exists():
            existing, existing_hash = _load_workload(destination)
            if existing_hash != selected_workload_hash:
                raise ValueError("workload digest path contains different content")
        else:
            destination.parent.mkdir(parents=True, exist_ok=True)
            dump(destination, value)
    elif spec.workload and selected_workload_hash is None:
        _, selected_workload_hash = _load_workload(Path(spec.root) / spec.workload)
    updated = ProjectSpec(**{**updated.__dict__, "workload": selected_workload,
        "workload_hash": selected_workload_hash,
        "configuration_hash": _configuration_hash(contract, reusable_lock, adapter.as_dict(), selected_workload_hash)})
    if resolve_dependencies:
        updated = _resolve_environment(updated)
    _publish_configuration(spec, updated)
    return updated


def _publish_configuration(previous, updated):
    root = Path(previous.root)
    history = root / "runs/controller/configurations"
    history.mkdir(parents=True, exist_ok=True)
    dump(history / f"{previous.configuration_hash or 'legacy'}.json", previous.metadata())
    temporary = root / "project.json.tmp"
    dump(temporary, updated.metadata())
    os.replace(temporary, root / "project.json")


def _resolve_environment(spec):
    from .project_build import resolve_project_artifacts
    project_root = Path(spec.root)
    lock = resolve_project_artifacts(project_root, spec.contract or {}, project_root / "runs/controller/project-artifacts")
    contract = json.loads(json.dumps(spec.contract))
    adapter = json.loads(json.dumps(spec.adapter))
    if lock.get("metadata"):
        resolved = lock["metadata"]
        contract["distribution"].update(name=resolved["name"], version=resolved["version"], requires_python=resolved["requires_python"])
        adapter["distribution"].update(name=resolved["name"], version=resolved["version"])
        selected = lock.get("selected_test_profile")
        if selected:
            contract["dependencies"]["selected_test_profile"] = selected
            contract["dependencies"]["test_profiles"].setdefault(selected, [])
            contract["dependencies"]["selection_required"] = False
    return ProjectSpec(**{**spec.__dict__, "contract": contract, "adapter": adapter, "environment_lock": lock,
        "version": contract["distribution"]["version"],
        "configuration_hash": _configuration_hash(contract, lock, adapter, spec.workload_hash)})


def freeze_derived_workload(spec: ProjectSpec) -> ProjectSpec:
    """Attach a workload built from the pinned tests when init did not supply one."""
    if spec.workload:
        return spec
    from .project_analysis import workload_hash
    from .project_workloads import (derive_workload_candidates, select_workloads,
                                    screen_workload_candidates)
    candidates = derive_workload_candidates(spec)
    if spec.environment_lock:
        from .config import load_config
        from .project_checks import _reference_baseline_for_attribution
        _, reference_site, _ = _reference_baseline_for_attribution(spec, load_config())
        candidates = screen_workload_candidates(spec, candidates, reference_site,
            evidence_path=Path(spec.root) / "runs/bundle/workload-selection.json")
    manifest = select_workloads(candidates)
    digest = workload_hash(manifest)
    relative = f"runs/controller/workloads/{digest}.json"
    project_root = Path(spec.root).resolve()
    destination = project_root / relative
    if not destination.parent.resolve().is_relative_to(project_root):
        raise ValueError("workload artifact path escapes the project storage root")
    if any(path.is_symlink() for path in (project_root / "runs", project_root / "runs/controller",
                                           project_root / "runs/controller/workloads") if path.exists()):
        raise ValueError("workload artifact directory cannot contain symlinks")
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.exists():
        _, existing_hash = _load_workload(destination)
        if existing_hash != digest:
            raise ValueError("workload digest path contains different content")
    else:
        dump(destination, manifest)
    updated = ProjectSpec(**{**spec.__dict__, "workload": relative, "workload_hash": digest,
        "configuration_hash": _configuration_hash(
            spec.contract, spec.environment_lock, spec.adapter, digest)})
    _publish_configuration(spec, updated)
    return updated


def resolve_project_environment(project_id: str, root: Path = ROOT):
    """Pin project build and test wheels in a controller-owned artifact cache."""
    spec = load_project(project_id, root)
    updated = _resolve_environment(spec)
    _publish_configuration(spec, updated)
    dump(Path(spec.root) / "runs/controller/project-environment.lock.json", updated.environment_lock)
    return updated


def export_test_profile(collected: Path) -> dict:
    """Reproduce an accepted run's test selection and exact execution wheels."""
    report = json.loads((collected / "report.json").read_text())
    project = json.loads((collected / "project.json").read_text())
    lock = project.get("environment_lock") or {}
    if (report.get("state") != "accepted" or not project.get("configuration_hash") or
            report.get("project", {}).get("configuration_hash") != project["configuration_hash"] or
            lock.get("schema_version") != 2 or
            (report["project"].get("environment_lock") or {}).get("sha256") != lock.get("sha256")):
        raise ValueError("provide a collected accepted run with a matching execution lock")
    contract = project["contract"]
    artifacts = lock["execution"]["artifacts"]
    profile = "portlab:accepted-tests"
    return {"adapter": project["adapter"], "contract": {
        "source": contract["source"], "imports": contract["imports"], "tests": contract["tests"],
        "dependencies": {
            "test_profiles": {profile: [f"{row['name']}=={row['version']}" for row in artifacts]},
            "selected_test_profile": profile,
            "system": contract["dependencies"].get("system", []),
            "execution_wheel_hashes": {row["filename"]: row["sha256"] for row in artifacts}}}}


def intake_summary(spec):
    contract = spec.contract or {}
    dependencies = contract.get("dependencies", {})
    return {"backend": contract.get("project_build", {}).get("backend"),
            "imports": contract.get("imports", {}).get("modules", []),
            "available_test_profiles": list(dependencies.get("test_profiles", {})),
            "selected_test_profile": dependencies.get("selected_test_profile"),
            "unsupported_profiles": contract.get("discovery", {}).get("unsupported_profiles", {}),
            "metadata_status": "resolved" if (spec.environment_lock or {}).get("metadata") else "pending",
            "environment_status": "locked" if spec.environment_lock else "pending",
            "blockers": ([{"stage": "discovery", "code": "test-profile-ambiguous",
                "reason": "select a supported test profile", "evidence": contract.get("discovery"),
                "remedy": "configure-project --test-profile ID"}] if dependencies.get("selection_required") else [])}
