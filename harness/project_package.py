"""Controller-owned Maturin wheel assembly and constrained wheel installation."""
from __future__ import annotations

import base64
import csv
import hashlib
import io
import json
from pathlib import Path, PurePosixPath
import shutil
import stat
import tempfile
import sysconfig
import zipfile
from packaging.tags import sys_tags
from packaging.utils import parse_wheel_filename
from packaging.tags import sys_tags
from packaging.utils import canonicalize_name, parse_wheel_filename


INSTALLER_ID = "portlab-wheel-installer-v1"
_CANONICAL_WHEEL_TIME = (1980, 1, 1, 0, 0, 0)


def canonicalize_wheel_archive(wheel: Path) -> Path:
    """Make generated wheel bytes reproducible without changing installed files.

    Wheel builders stamp every ZIP member with the build time. PortLab retains
    wheels across search rounds and rebuilds the winning source before review,
    so those timestamps otherwise make identical artifacts fail the exact-wheel
    integrity check. Normalize ZIP metadata before installation and hashing.
    """
    wheel = Path(wheel)
    temporary = None
    try:
        with zipfile.ZipFile(wheel, "r") as source:
            infos = source.infolist()
            if len({info.filename for info in infos}) != len(infos):
                raise ValueError("wheel contains duplicate member names")
            with tempfile.NamedTemporaryFile(prefix=".portlab-wheel-", suffix=".tmp",
                                              dir=wheel.parent, delete=False) as stream:
                temporary = Path(stream.name)
            with zipfile.ZipFile(temporary, "w", allowZip64=True) as output:
                output.comment = source.comment
                for original in sorted(infos, key=lambda info: info.filename):
                    normalized = zipfile.ZipInfo(original.filename,
                                                 date_time=_CANONICAL_WHEEL_TIME)
                    normalized.compress_type = original.compress_type
                    normalized.create_system = original.create_system
                    normalized.create_version = original.create_version
                    normalized.extract_version = original.extract_version
                    normalized.external_attr = original.external_attr
                    normalized.internal_attr = original.internal_attr
                    normalized.comment = original.comment
                    # ZIP extra fields can carry another build-time stamp.
                    normalized.extra = b""
                    content = source.read(original)
                    output.writestr(normalized, content,
                                    compress_type=original.compress_type,
                                    compresslevel=9 if original.compress_type == zipfile.ZIP_DEFLATED else None)
        mode = stat.S_IMODE(wheel.stat().st_mode)
        temporary.chmod(mode)
        temporary.replace(wheel)
        temporary = None
        return wheel
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def wheel_content_sha256(wheel: Path) -> str:
    """Hash installed wheel member names and bytes, excluding ZIP metadata."""
    digest = hashlib.sha256()
    with zipfile.ZipFile(wheel, "r") as archive:
        infos = archive.infolist()
        if len({info.filename for info in infos}) != len(infos):
            raise ValueError("wheel contains duplicate member names")
        for info in sorted(infos, key=lambda item: item.filename):
            name = info.filename.encode("utf-8")
            content = archive.read(info)
            digest.update(len(name).to_bytes(4, "big"))
            digest.update(name)
            digest.update(len(content).to_bytes(8, "big"))
            digest.update(content)
    return digest.hexdigest()


def _copy_tree(source: Path, destination: Path):
    if source.is_symlink() or not source.is_dir():
        raise ValueError("wheel source mapping must be a regular directory")
    for path in source.rglob("*"):
        if path.is_symlink():
            raise ValueError("wheel source contains a symlink")
    def ignore(directory, names):
        return {name for name in names if name in {"__pycache__", "target"} or
                name.endswith((".pyc", ".so", ".dylib"))}
    shutil.copytree(source, destination, ignore=ignore)


def prepare_workspace(task: Path, adapter: dict, scratch: Path):
    workspace = scratch / "wheel-work"
    shutil.rmtree(workspace, ignore_errors=True)
    workspace.mkdir(parents=True)
    _copy_tree(task / "candidate/native", workspace / "native")
    python_root = workspace / "python"
    python_root.mkdir()
    candidate = task / "candidate"
    import_root = Path(adapter["import_root"])
    if adapter.get("package"):
        _copy_tree(candidate / import_root / adapter["package"],
                   python_root / adapter["package"])
        python_packages = f'python-packages = ["{adapter["package"]}"]\n'
        python_source = 'python-source = "python"\n'
        data_layout = ""
    else:
        module = Path(adapter["module_file"])
        source = candidate / module
        if source.is_symlink() or not source.is_file():
            raise ValueError("single-module wheel mapping must be a regular file")
        data_name = adapter["module_name"] + ".data"
        data_root = workspace / data_name / "purelib"
        data_root.mkdir(parents=True)
        shutil.copyfile(source, data_root / module.name)
        python_packages = ""
        python_source = ""
        data_layout = f'data = "{data_name}"\n'
    include_lines = []
    for relative in adapter.get("package_data", []):
        source = candidate / import_root / (adapter["package"] if adapter.get("package") else "") / relative
        if source.is_symlink() or not source.is_file():
            raise ValueError("approved package data is missing from candidate")
        prefix = adapter["package"] + "/" if adapter.get("package") else ""
        include_lines.append(f'  {{ path = "python/{prefix}{relative}", format = "wheel" }}')
    include = "include = [" + ", ".join(include_lines) + "]\n" if include_lines else ""
    extension = adapter["extension_import_name"]
    metadata = adapter["distribution"]
    pyproject = ("[build-system]\nrequires = [\"maturin==1.16.0\"]\nbuild-backend = \"maturin\"\n\n"
                 "[project]\nname = " + json.dumps(metadata["name"]) + "\nversion = " +
                 json.dumps(metadata["version"]) + "\nrequires-python = \">=3.12\"\n\n"
                 "[tool.maturin]\nmanifest-path = \"native/Cargo.toml\"\n"
                 + python_source + python_packages + data_layout +
                 f'module-name = "{extension}"\n' + include)
    (workspace / "pyproject.toml").write_text(pyproject)
    return workspace


def install_wheel(wheel: Path, site: Path, adapter: dict):
    """Install only a validated wheel file using PortLab's versioned safe installer."""
    if site.exists():
        shutil.rmtree(site)
    site.mkdir(parents=True)
    try:
        _, _, _, wheel_tags = parse_wheel_filename(wheel.name)
    except Exception as error:
        raise ValueError("Maturin returned a malformed wheel filename") from error
    if wheel_tags.isdisjoint(set(sys_tags())):
        raise ValueError("candidate wheel is incompatible with the pinned controller interpreter")
    with zipfile.ZipFile(wheel) as archive:
        entries = {}
        for info in archive.infolist():
            path = PurePosixPath(info.filename)
            mode = info.external_attr >> 16
            if "\\" in info.filename or path.is_absolute() or ".." in path.parts or not path.parts or (mode & 0o170000) == 0o120000:
                raise ValueError("wheel contains an unsafe path or symlink")
            if info.file_size > 256 * 1024 * 1024:
                raise ValueError("wheel member exceeds the source size limit")
            if info.is_dir():
                continue
            entries[info.filename] = archive.read(info)
        records = [name for name in entries if name.endswith(".dist-info/RECORD")]
        if len(records) != 1:
            raise ValueError("wheel must contain exactly one RECORD")
        record_name = records[0]
        reader = csv.reader(io.StringIO(entries[record_name].decode("utf-8")))
        recorded = {}
        for name, digest, size in reader:
            if name in recorded:
                raise ValueError("wheel RECORD contains duplicate paths")
            recorded[name] = (digest, size)
        for name, data in entries.items():
            if name == record_name:
                continue
            digest, size = recorded.get(name, (None, None))
            actual = "sha256=" + base64.urlsafe_b64encode(hashlib.sha256(data).digest()).decode().rstrip("=")
            if digest != actual or size != str(len(data)):
                raise ValueError(f"wheel RECORD verification failed for {name}")
        expected_extension = adapter["extension_import_name"].replace(".", "/")
        ext_suffix = sysconfig.get_config_var("EXT_SUFFIX") or ".so"
        extension_files = [name for name in entries if name.startswith(expected_extension + ".")
                           and name.endswith(ext_suffix)]
        if len(extension_files) != 1:
            raise ValueError("wheel does not contain exactly the configured interpreter extension")
        if not any(name.endswith(".dist-info/WHEEL") for name in entries):
            raise ValueError("wheel metadata is incomplete")
        installed_names = set()
        for name in entries:
            path = PurePosixPath(name)
            data_markers = [index for index, part in enumerate(path.parts) if part.endswith(".data")]
            if data_markers:
                marker = data_markers[0]
                if len(path.parts) > marker + 2 and path.parts[marker + 1] == "purelib":
                    installed_names.add(PurePosixPath(*path.parts[marker + 2:]).as_posix())
            else:
                installed_names.add(name)
        public_module = (f"{adapter['package']}/__init__.py" if adapter.get("package")
                         else Path(adapter["module_file"]).name)
        if public_module not in installed_names:
            raise ValueError("wheel is missing the configured public Python module")
        metadata_files = [content.decode("utf-8", errors="strict") for name, content in entries.items()
                         if name.endswith(".dist-info/METADATA")]
        distribution = adapter["distribution"]
        if len(metadata_files) != 1 or f"Name: {distribution['name']}\n" not in metadata_files[0] or \
                f"Version: {distribution['version']}\n" not in metadata_files[0]:
            raise ValueError("wheel distribution metadata does not match project configuration")
        for name, content in entries.items():
            path = PurePosixPath(name)
            data_markers = [index for index, part in enumerate(path.parts) if part.endswith(".data")]
            if data_markers:
                marker = data_markers[0]
                if len(path.parts) <= marker + 2 or path.parts[marker + 1] != "purelib":
                    raise ValueError("wheel contains unsupported data/scripts/headers layouts")
                relative = PurePosixPath(*path.parts[marker + 2:])
            else:
                relative = path
            destination = site.joinpath(*relative.parts)
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(content)
    return {"wheel": str(wheel), "site": str(site), "wheel_sha256": hashlib.sha256(wheel.read_bytes()).hexdigest(),
            "extension": extension_files[0],
            "extension_sha256": hashlib.sha256(entries[extension_files[0]]).hexdigest(),
            "installer": INSTALLER_ID}


def merge_native_wheel(project_wheel: Path, native_wheel: Path, extension_import_name: str,
                       output_dir: Path):
    """Add PortLab's extension to an upstream wheel while preserving its metadata."""
    try:
        dist, version, _, public_tags = parse_wheel_filename(project_wheel.name)
        _, _, _, native_tags = parse_wheel_filename(native_wheel.name)
    except Exception as error:
        raise ValueError("project or native builder returned an invalid wheel filename") from error
    compatible = set(sys_tags())
    native_compatible = set(native_tags) & compatible
    if not native_compatible or not (set(public_tags) & compatible):
        raise ValueError("project and PortLab wheels do not target the current interpreter")
    rank = {tag: index for index, tag in enumerate(sys_tags())}
    selected_tags = [min(native_compatible, key=lambda tag: rank.get(tag, 10**9))]
    extension_prefix = extension_import_name.replace(".", "/") + "."
    output_dir.mkdir(parents=True, exist_ok=True)

    def verified_entries(archive):
        content = {}
        for info in archive.infolist():
            if info.is_dir():
                continue
            name = info.filename
            path = PurePosixPath(name)
            mode = info.external_attr >> 16
            if "\\" in name or path.is_absolute() or ".." in path.parts or (mode & 0o170000) == 0o120000:
                raise ValueError("wheel contains an unsafe path or symlink")
            if name in content:
                raise ValueError("wheel contains duplicate member names")
            content[name] = archive.read(info)
        records = [name for name in content if name.endswith(".dist-info/RECORD")]
        if len(records) != 1:
            raise ValueError("wheel must contain exactly one RECORD")
        record_name = records[0]
        parsed = {}
        try:
            for name, digest, size in csv.reader(io.StringIO(content[record_name].decode("utf-8"))):
                if name in parsed:
                    raise ValueError("wheel RECORD contains duplicate paths")
                parsed[name] = (digest, size)
        except (UnicodeDecodeError, csv.Error, ValueError) as error:
            raise ValueError("wheel RECORD is invalid") from error
        for name, data in content.items():
            if name == record_name or name.endswith(("RECORD.jws", "RECORD.p7s")):
                continue
            digest, size = parsed.get(name, (None, None))
            expected = "sha256=" + base64.urlsafe_b64encode(hashlib.sha256(data).digest()).decode().rstrip("=")
            if digest != expected or size != str(len(data)):
                raise ValueError(f"wheel RECORD verification failed for {name}")
        if parsed.get(record_name) != ("", ""):
            raise ValueError("wheel RECORD must not hash itself")
        return content

    with zipfile.ZipFile(project_wheel) as public, zipfile.ZipFile(native_wheel) as native:
        public_entries = verified_entries(public)
        native_entries = verified_entries(native)
        entries = {}
        record_names = []
        wheel_metadata = []
        for archive_entries, is_native in ((public_entries, False), (native_entries, True)):
            for name, data in archive_entries.items():
                if name.endswith((".dist-info/RECORD", "RECORD.jws", "RECORD.p7s")):
                    record_names.append(name)
                    continue
                if is_native and (name.endswith(".dist-info/WHEEL") or name.endswith(".dist-info/METADATA") or
                                  name.endswith(".dist-info/RECORD") or ".data/" in name):
                    continue
                if not is_native and (name.endswith(".dist-info/WHEEL") or name.endswith(".dist-info/METADATA")):
                    if name.endswith(".dist-info/WHEEL"):
                        wheel_metadata.append((name, data))
                    entries[name] = data
                    continue
                if is_native and not name.startswith(extension_prefix):
                    continue
                if name in entries:
                    raise ValueError(f"native wheel collides with existing project file: {name}")
                entries[name] = data
        if len(record_names) < 2 or len(wheel_metadata) != 1:
            raise ValueError("wheels must contain standard WHEEL and RECORD metadata")
        native_files = [name for name in entries if name.startswith(extension_prefix) and
                        any(name.endswith(suffix) for suffix in __import__("importlib.machinery").machinery.EXTENSION_SUFFIXES)]
        if len(native_files) != 1:
            raise ValueError("native wheel does not contain exactly one configured PortLab extension")
        wheel_name, wheel_bytes = wheel_metadata[0]
        lines = [line for line in wheel_bytes.decode("utf-8").splitlines()
                 if not line.lower().startswith("tag:") and not line.lower().startswith("root-is-purelib:")]
        lines.extend(["Root-Is-Purelib: false", *[f"Tag: {tag}" for tag in selected_tags]])
        entries[wheel_name] = ("\n".join(lines) + "\n").encode()
        record_name = record_names[0]
        rows = []
        for name, data in sorted(entries.items()):
            digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).decode().rstrip("=")
            rows.append((name, "sha256=" + digest, str(len(data))))
        rows.append((record_name, "", ""))
        stream = io.StringIO(newline="")
        csv.writer(stream, lineterminator="\n").writerows(rows)
        entries[record_name] = stream.getvalue().encode()
        tag_string = "-".join((selected_tags[0].interpreter, selected_tags[0].abi,
                               selected_tags[0].platform))
        wheel_dist = str(canonicalize_name(dist)).replace("-", "_")
        filename = f"{wheel_dist}-{version}-{tag_string}.whl"
        destination = output_dir / filename
        with zipfile.ZipFile(destination, "w", compression=zipfile.ZIP_DEFLATED) as output:
            for name, data in entries.items():
                output.writestr(name, data)
    return destination


def install_public_wheel(wheel: Path, site: Path, *, python: Path, sandbox,
                         dependency_wheels=()):
    """Use pip's standard wheel installer inside the platform sandbox."""
    from .project_build import isolated_environment, without_project_wheel
    requested = site
    requested.parent.mkdir(parents=True, exist_ok=True)
    dependencies = without_project_wheel(dependency_wheels, wheel)
    runtime_python, _ = isolated_environment(sandbox.scratch, [*dependencies, wheel], sandbox,
                                             name=requested.name + "-runtime")
    site = runtime_python.parent.parent / "lib/python3.12/site-packages"
    site_hash = installed_site_hash(site)
    return {"wheel": str(wheel), "sha256": hashlib.sha256(wheel.read_bytes()).hexdigest(),
            "site": str(site), "site_sha256": site_hash, "python": str(runtime_python),
            "installer": "uv-0.9.5", "native_files": [name for name in
                zipfile.ZipFile(wheel).namelist() if name.endswith((".so", ".dylib", ".pyd"))]}


def installed_site_hash(site: Path):
    digest = hashlib.sha256()
    for path in sorted(item for item in site.rglob("*") if item.is_file()):
        if path.is_symlink():
            raise ValueError("standard wheel installer created a symlink in the installed site")
        relative = path.relative_to(site).as_posix().encode()
        content = path.read_bytes()
        digest.update(len(relative).to_bytes(4, "big")); digest.update(relative)
        digest.update(len(content).to_bytes(8, "big")); digest.update(content)
    return digest.hexdigest()
