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
from .project_adapter import ProjectAdapter, execution_config_hash, infer_adapter, validate_adapter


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
    configuration_hash: str | None = None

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


def _hash_tree(root: Path) -> str:
    digest = hashlib.sha256()
    for path in sorted(p for p in root.rglob("*") if p.is_file()):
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


def _project_info(source: Path, requested_name: str, requested_version: str | None):
    pyproject = source / "pyproject.toml"
    if pyproject.is_file():
        try:
            project = tomllib.loads(pyproject.read_text()).get("project", {})
        except (tomllib.TOMLDecodeError, UnicodeDecodeError):
            project = {}
        name = project.get("name", requested_name)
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
                if p.is_dir() and (p / "__init__.py").is_file() and not p.name.startswith(".")]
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
    return sorted(str(path.relative_to(reference)) for root in roots
                  for path in (reference / root).rglob("test*.py"))


def _default_guide(name: str, version: str, source_hash: str) -> str:
    return f"""# PortLab optimization guide: {name} {version}

Source SHA-256: `{source_hash}`

## Goal and fixed policy

Find CPU and allocation hotspots from the unchanged tests and representative public-API workloads. Optimize one opportunity at a time in decreasing estimated end-to-end return. A candidate is accepted only when at least one frozen workload shows a confidence-supported 5% or greater runtime improvement, and no frozen workload has a confidence-supported runtime regression greater than 5%. Process peak RSS remains diagnostic because its baseline includes interpreter and import memory that cannot be attributed to one function call. Use allocation profiling to rank memory opportunities; do not claim a memory win from process peak RSS. Stop when the best remaining conservative CPU or allocation-site estimate is below 5%.

## Compatibility and boundaries

The untouched Python package and complete upstream test suite are the oracle. Keep the public Python API and unsupported-input behavior. A fast path must prove eligible inputs execute compiled Rust; other inputs retain the existing Python path. Do not change upstream files, tests, workloads, measurement policy, dependency locks, or controller code. Keep Rust safe, offline, and restricted to the locked PyO3 dependency.

## Reproducibility and review

The source hash, test outcomes, workload definitions, baselines, candidate samples, confidence intervals, and reviewer decision are recorded for every accepted opportunity. Workloads and their expected outputs are frozen before implementation. The independent reviewer receives the final diff and harness evidence, not the writer conversation. Only the harness accepts changes on an isolated project branch.
"""


def prepare_project(target: str, *, version: str | None = None,
                    workload: Path | None = None, adapter: Path | None = None,
                    root: Path = ROOT) -> ProjectSpec:
    """Resolve one source, copy it immutably, and initialize its isolated Git repo."""
    if not target or not target.strip():
        raise ValueError("provide a library name, HTTPS source archive URL, or local source directory")
    target = target.strip()
    temp_parent = Path(tempfile.mkdtemp(prefix="portlab-intake-"))
    intake_root = root / "runs/projects"
    intake_root.mkdir(parents=True, exist_ok=True)
    source_url = None
    requested_name = Path(target).expanduser().name if Path(target).expanduser().exists() else target
    if Path(target).expanduser().exists():
        requested_name = re.sub(r"(?:[_-](?:upstream|source|src))$", "", requested_name, flags=re.I)
    resolved_version = version or "0+unknown"
    expected_hash = None
    try:
        if Path(target).expanduser().exists():
            source = Path(target).expanduser().resolve()
            name, resolved_version = _project_info(source, requested_name, version)
        elif target.startswith("https://"):
            blob, source_url = _download(target)
            expected_hash = hashlib.sha256(blob).hexdigest()
            guessed = Path(urlparse(target).path).name.split("-")[0] or "python-project"
            name, resolved_version = _safe_name(guessed), version or "0+unknown"
            source = _extract_archive(blob, name, temp_parent)
            name, resolved_version = _project_info(source, guessed, version)
        else:
            name, resolved_version, blob, expected_hash, source_url = _pypi_source(target, version)
            source = _extract_archive(blob, name, temp_parent)
            name, resolved_version = _project_info(source, name, resolved_version)
        if not source.is_dir():
            raise ValueError("resolved project source is not a directory")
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
            return ProjectSpec.restore(existing)
        project_root.mkdir()
        reference = project_root / "reference"
        _copy_source(normalized, reference)
        candidate = project_root / "candidate"
        shutil.copytree(reference, candidate)
        tests = _tests(reference)
        if adapter is not None:
            raw_adapter = json.loads(adapter.read_text())
            if isinstance(raw_adapter, dict) and "adapter" in raw_adapter:
                raw_adapter = raw_adapter["adapter"]
            project_adapter = validate_adapter(raw_adapter, reference, name, resolved_version)
        else:
            project_adapter = infer_adapter(reference, name, resolved_version)
        if project_adapter.package:
            import_root = reference / project_adapter.import_root
            package = project_adapter.package
        else:
            module_path = Path(project_adapter.module_file)
            import_root, package = reference / module_path.parent, module_path.stem
        selected_workload = None
        if workload is not None:
            workload = workload.expanduser().resolve()
            if not workload.is_file() or workload.stat().st_size > 4 * 1024 * 1024:
                raise ValueError("workload must be a file no larger than 4 MiB")
            import json as _json
            try:
                from .project_analysis import validate_workloads
                value = validate_workloads(_json.loads(workload.read_text()))
            except (ValueError, UnicodeDecodeError) as error:
                raise ValueError("workload file must be valid PortLab workload JSON") from error
            destination = project_root / "workloads" / "user.json"
            destination.parent.mkdir(parents=True)
            dump(destination, value)
            selected_workload = "workloads/user.json"
        guide = _default_guide(name, resolved_version, source_hash)
        guide_path = project_root / "OPTIMIZING.md"
        guide_path.write_text(guide)
        spec = ProjectSpec(project_id, name, resolved_version, target, source_hash,
                           str(project_root), "reference", "candidate",
                           str(import_root.relative_to(reference)), package, tests,
                           "OPTIMIZING.md", hashlib.sha256(guide.encode()).hexdigest(),
                           selected_workload, source_url, project_adapter.as_dict(),
                           execution_config_hash(project_adapter))
        dump(project_root / "project.json", spec.metadata())
        dump(project_root / "source-lock.json", {"name": name, "version": resolved_version,
            "source_hash": source_hash, "archive_hash": archive_hash, "source_url": source_url})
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
        return spec
    except Exception:
        raise
    finally:
        shutil.rmtree(temp_parent, ignore_errors=True)


def load_project(project_id: str, root: Path = ROOT, *, validate_config: bool = True) -> ProjectSpec:
    if not PACKAGE_ID.fullmatch(project_id):
        raise ValueError("invalid project ID")
    path = root / "runs/projects" / project_id / "project.json"
    if not path.is_file():
        raise ValueError(f"unknown project: {project_id}")
    spec = ProjectSpec.restore(json.loads(path.read_text()))
    project_root = Path(spec.root).resolve()
    if not project_root.is_relative_to((root / "runs/projects").resolve()):
        raise ValueError("project metadata escapes the project storage root")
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
    if _hash_tree(project_root / spec.reference) != spec.source_hash:
        raise ValueError("pinned reference source changed after intake")
    if validate_config and spec.adapter is not None:
        adapter = validate_adapter(spec.adapter, project_root / spec.reference,
                                   spec.name, spec.version)
        actual_hash = execution_config_hash(adapter)
        if spec.configuration_hash != actual_hash:
            raise ValueError("project execution configuration changed after preparation")
    guide_path = project_root / spec.guide
    if not guide_path.is_file() or hashlib.sha256(guide_path.read_bytes()).hexdigest() != spec.guide_hash:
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
    return spec


def configure_project(project_id: str, adapter_file: Path | None = None, root: Path = ROOT):
    """Infer or validate an adapter for an existing immutable project snapshot."""
    spec = load_project(project_id, root, validate_config=False)
    reference = Path(spec.root) / spec.reference
    if adapter_file:
        raw = json.loads(adapter_file.read_text())
        if isinstance(raw, dict) and "adapter" in raw:
            raw = raw["adapter"]
        adapter = validate_adapter(raw, reference, spec.name, spec.version)
    else:
        adapter = infer_adapter(reference, spec.name, spec.version)
    updated = ProjectSpec(**{**spec.__dict__, "adapter": adapter.as_dict(),
                             "configuration_hash": execution_config_hash(adapter)})
    dump(Path(spec.root) / "project.json", updated.metadata())
    return updated
