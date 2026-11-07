"""Validated configuration for the intentionally small generic project adapter."""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
from pathlib import Path, PurePosixPath
import platform
import re


ADAPTER_ID = "pyo3-maturin-v1"
ADAPTER_VERSION = 1
TEMPLATE = Path(__file__).parent / "templates" / "project-pyo3"


@dataclass(frozen=True)
class Toolchain:
    python: str
    cargo: str
    maturin: str
    installer: str
    rust_toolchain: str
    target: str
    scratch_root: str


@dataclass(frozen=True)
class WriterScope:
    source_target: str
    writable: tuple[str, ...]
    readable: tuple[str, ...]
    mapped_tests: tuple[str, ...]
    native_observation_module: str


@dataclass(frozen=True)
class ProjectAdapter:
    """The normalized supported-layout description stored in project.json."""
    adapter_id: str
    adapter_version: int
    layout: str
    import_root: str
    package: str | None
    module_file: str | None
    package_data: tuple[str, ...]
    test_roots: tuple[str, ...]
    distribution_name: str
    distribution_version: str
    extension_import_name: str
    module_name: str

    def as_dict(self):
        return {"adapter_id": self.adapter_id, "adapter_version": self.adapter_version,
                "layout": self.layout, "import_root": self.import_root,
                "package": self.package, "module_file": self.module_file,
                "package_data": list(self.package_data), "test_roots": list(self.test_roots),
                "distribution": {"name": self.distribution_name, "version": self.distribution_version},
                "extension_import_name": self.extension_import_name,
                "module_name": self.module_name}


def toolchain_for(root: Path, scratch: Path) -> Toolchain:
    machine = platform.machine()
    system = platform.system()
    targets = {
        ("Darwin", "arm64"): "aarch64-apple-darwin",
        ("Darwin", "x86_64"): "x86_64-apple-darwin",
        ("Linux", "x86_64"): "x86_64-unknown-linux-gnu",
    }
    rust_target = targets.get((system, machine))
    if rust_target is None:
        raise RuntimeError(f"the pyo3-maturin-v1 toolchain does not support {system} {machine}")
    return Toolchain(str(root / ".venv/bin/python"), str(root / ".toolchain/cargo/bin/cargo"),
        str(root / ".venv/bin/maturin"), "portlab-wheel-installer-v1",
        f"1.99.1-{rust_target}", rust_target, str(scratch))


def _relative(value, label):
    path = PurePosixPath(str(value))
    if path.is_absolute() or not path.parts or any(part in ("", ".", "..") for part in path.parts):
        raise ValueError(f"{label} must be a safe project-relative path")
    return path.as_posix()


def _ident(value, label):
    if not isinstance(value, str) or not value.isidentifier():
        raise ValueError(f"{label} must be a Python identifier")
    return value


def template_digest():
    digest = hashlib.sha256()
    for file in sorted(TEMPLATE.rglob("*")):
        if file.is_file() and file.name != "__pycache__":
            rel = file.relative_to(TEMPLATE).as_posix().encode()
            data = file.read_bytes()
            digest.update(len(rel).to_bytes(4, "big")); digest.update(rel)
            digest.update(len(data).to_bytes(8, "big")); digest.update(data)
    return digest.hexdigest()


def validate_adapter(raw, reference: Path, name: str, version: str) -> ProjectAdapter:
    if not isinstance(raw, dict) or raw.get("adapter_id") != ADAPTER_ID:
        raise ValueError(f"adapter_id must be the registered {ADAPTER_ID!r} adapter")
    allowed = {"adapter_id", "adapter_version", "layout", "import_root", "package",
               "module_file", "package_data", "test_roots", "distribution",
               "extension_import_name", "module_name"}
    if set(raw) - allowed:
        raise ValueError("adapter configuration contains unsupported or executable fields")
    if raw.get("adapter_version") != ADAPTER_VERSION:
        raise ValueError("unsupported project adapter version")
    layout = raw.get("layout")
    if layout not in {"flat-package", "src-package", "single-module"}:
        raise ValueError("layout must be flat-package, src-package, or single-module")
    import_root = _relative(raw.get("import_root", "."), "import_root") if raw.get("import_root") != "." else "."
    package = raw.get("package")
    module_file = raw.get("module_file")
    if layout.endswith("package"):
        package = _ident(package, "package")
        if module_file is not None:
            raise ValueError("package layouts cannot also name module_file")
        expected_root = "src" if layout == "src-package" else "."
        if import_root != expected_root:
            raise ValueError("package import_root conflicts with the selected layout")
        source_dir = reference / ("" if import_root == "." else import_root) / package
        if not (source_dir / "__init__.py").is_file():
            raise ValueError("configured package must map to an __init__.py in the pinned reference")
        if (source_dir / "__init__.py").is_symlink():
            raise ValueError("configured package cannot contain symlinks")
        module_name = package
        extension = f"{package}._portlab_native"
    else:
        module_file = _relative(module_file, "module_file")
        if not module_file.endswith(".py") or import_root != ".":
            raise ValueError("single-module layout needs a project-relative .py module_file at root")
        if not (reference / module_file).is_file() or (reference / module_file).is_symlink():
            raise ValueError("configured module_file must map to a regular file in the pinned reference")
        package = None
        module_name = Path(module_file).stem
        _ident(module_name, "module filename stem")
        extension = f"_{module_name}_portlab_native._{module_name}_portlab_native"
    data = raw.get("package_data", [])
    roots = raw.get("test_roots", [])
    if not isinstance(data, list) or not all(isinstance(x, str) for x in data):
        raise ValueError("package_data must be a list of relative glob patterns")
    if not isinstance(roots, list) or not all(isinstance(x, str) for x in roots):
        raise ValueError("test_roots must be a list of relative directories")
    data = tuple(_relative(x, "package_data pattern") for x in data)
    if any(Path(pattern).suffix in {".so", ".dylib", ".pyc", ".o"} for pattern in data):
        raise ValueError("package_data cannot include compiled or cache artifacts")
    roots = tuple(_relative(x, "test root") for x in roots)
    for pattern in data:
        data_root = reference / ("" if import_root == "." else import_root)
        if package:
            data_root = data_root / package
        matches = list(data_root.glob(pattern))
        if not matches or any(path.is_symlink() or not path.is_file() for path in matches):
            raise ValueError("package_data patterns must match regular files in the pinned reference")
    for item in roots:
        if PurePosixPath(item).is_absolute() or ".." in PurePosixPath(item).parts or not (reference / item).is_dir():
            raise ValueError("test root does not exist in pinned reference")
    extension = raw.get("extension_import_name", extension)
    if extension != (f"{package}._portlab_native" if package else
                    f"_{module_name}_portlab_native._{module_name}_portlab_native"):
        raise ValueError("extension import name conflicts with the generated native module")
    distribution = raw.get("distribution", {})
    if not isinstance(distribution, dict) or set(distribution) - {"name", "version"}:
        raise ValueError("distribution must contain name and version")
    dist_name = str(distribution.get("name", name))
    dist_version = str(distribution.get("version", version))
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}", dist_name) or not dist_version:
        raise ValueError("invalid distribution metadata")
    if raw.get("module_name", module_name) != module_name:
        raise ValueError("configured module_name conflicts with the validated source mapping")
    return ProjectAdapter(ADAPTER_ID, ADAPTER_VERSION, layout, import_root, package,
                          module_file, data, roots, dist_name, dist_version,
                          extension, module_name)


def infer_adapter(reference: Path, name: str, version: str):
    mod = re.sub(r"[-.]", "_", name)
    if (reference / "src" / mod / "__init__.py").is_file():
        layout, root, package, module = "src-package", "src", mod, None
    elif (reference / mod / "__init__.py").is_file():
        layout, root, package, module = "flat-package", ".", mod, None
    elif (reference / "src" / f"{mod}.py").is_file():
        # The adapter's single module mapping is normalized at project root.
        layout, root, package, module = "single-module", ".", None, f"src/{mod}.py"
    elif (reference / f"{mod}.py").is_file():
        layout, root, package, module = "single-module", ".", None, f"{mod}.py"
    else:
        possible_modules = [p for base in (reference / "src", reference) if base.is_dir()
                            for p in base.glob("*.py") if p.name != "__init__.py" and not p.name.startswith("test")]
        if len(possible_modules) == 1:
            module_path = possible_modules[0].relative_to(reference).as_posix()
            layout, root, package, module = "single-module", ".", None, module_path
            raw = {"adapter_id": ADAPTER_ID, "adapter_version": ADAPTER_VERSION,
                   "layout": layout, "import_root": root, "package": package,
                   "module_file": module,
                   "test_roots": [x for x in ("tests", "test") if (reference / x).is_dir()]}
            return validate_adapter(raw, reference, name, version)
        # Respect existing package discovery aliases, including *_upstream.
        from .projects import _package_root
        import_root, package = _package_root(reference, name)
        relative_root = import_root.relative_to(reference).as_posix() or "."
        layout = "src-package" if relative_root == "src" else "flat-package"
        root = relative_root
        raw = {"adapter_id": ADAPTER_ID, "adapter_version": ADAPTER_VERSION,
               "layout": layout, "import_root": root, "package": package,
               "test_roots": [x for x in ("tests", "test") if (reference / x).is_dir()]}
        return validate_adapter(raw, reference, name, version)
    package_root = reference / ("" if root == "." else root) / (package or "")
    data_files = [p.relative_to(package_root).as_posix() for p in package_root.rglob("*")
                  if p.is_file() and not p.is_symlink() and p.suffix not in
                  {".py", ".pyc", ".so", ".dylib", ".o"} and "__pycache__" not in p.parts] if package else []
    raw = {"adapter_id": ADAPTER_ID, "adapter_version": ADAPTER_VERSION, "layout": layout,
           "import_root": root, "package": package, "module_file": module,
           "package_data": data_files,
           "test_roots": [x for x in ("tests", "test") if (reference / x).is_dir()]}
    return validate_adapter(raw, reference, name, version)


def execution_config_hash(adapter):
    target = toolchain_for(Path("/"), Path("/tmp")).target
    payload = {"adapter": adapter.as_dict(), "template_sha256": template_digest(),
        "toolchain": {"python": platform.python_version(), "cargo_rustup": "1.99.1",
                      "maturin": "1.16.0", "installer": "portlab-wheel-installer-v1",
                      "target": target}}
    return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
