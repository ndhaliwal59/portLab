"""Controller-owned Maturin wheel assembly and constrained wheel installation."""
from __future__ import annotations

import base64
import csv
import hashlib
import io
import json
from pathlib import Path, PurePosixPath
import shutil
import sysconfig
import zipfile
from packaging.tags import sys_tags
from packaging.utils import parse_wheel_filename


INSTALLER_ID = "portlab-wheel-installer-v1"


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
