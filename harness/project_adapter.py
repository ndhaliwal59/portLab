"""Project layout and native build adapter registry.

Project source builds are described independently from the native extension
builder.  The legacy adapter representation remains readable for projects
prepared by earlier PortLab versions.
"""
from __future__ import annotations

from dataclasses import dataclass
import configparser
import hashlib
import json
from pathlib import Path, PurePosixPath
import platform
import re
import shlex


ADAPTER_ID = "pyo3-maturin-v1"
ADAPTER_VERSION = 1
PROJECT_CONTRACT_VERSION = 3
PROJECT_BUILD_BACKENDS = {
    "setuptools.build_meta", "setuptools.build_meta:__legacy__",
    "hatchling.build", "flit_core.buildapi", "poetry.core.masonry.api",
    "maturin", "mesonpy", "pdm.backend", "uv_build",
}
TEST_RUNNERS = {"pytest", "unittest", "doctest"}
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
    modules: tuple[str, ...] = ()

    def as_dict(self):
        return {"adapter_id": self.adapter_id, "adapter_version": self.adapter_version,
                "layout": self.layout, "import_root": self.import_root,
                "package": self.package, "module_file": self.module_file,
                "package_data": list(self.package_data), "test_roots": list(self.test_roots),
                "distribution": {"name": self.distribution_name, "version": self.distribution_version},
                "extension_import_name": self.extension_import_name,
                "module_name": self.module_name, "modules": list(self.modules or (self.module_name,))}


def _package_test_directories(source: Path, adapter: ProjectAdapter, subdirectory: str) -> list[str]:
    """Return test directories that live inside an import package.

    Paths are relative to the selected source directory. Top-level ``tests`` and
    ``test`` directories are already recorded on the adapter.
    """
    import_root = adapter.import_root or "."
    if subdirectory not in (".", "") and import_root not in (".", ""):
        try:
            import_root = Path(import_root).relative_to(subdirectory).as_posix()
        except ValueError:
            return []
    modules = list(adapter.modules or ())
    if adapter.package:
        modules.append(adapter.package)
    found = []
    seen = set()
    for module in modules:
        top = module.split(".")[0]
        if not top.isidentifier() or top in seen:
            continue
        seen.add(top)
        base = Path(top) if import_root in (".", "") else Path(import_root) / top
        if not (source / base).is_dir():
            continue
        for name in ("tests", "test", "_tests"):
            candidate = (base / name).as_posix()
            if (source / candidate).is_dir() and candidate not in found:
                found.append(candidate)
    return found


def project_contract(reference: Path, name: str, version: str, adapter: ProjectAdapter,
                     *, override=None, subdirectory=".", test_profile=None):
    """Infer a versioned contract; overrides replace discovery before validation."""
    from .project_discovery import (metadata_files, discover_dependencies, discover_tests,
                                    library_import_names, literal_unittest_discover,
                                    partition_host_timing_probes, safe_path, DiscoveryError, requirement)
    override = override or {}
    subdirectory = override.get("source", {}).get("subdirectory", subdirectory)
    source = safe_path(reference, subdirectory)
    metadata, ini = metadata_files(source)
    build = metadata.get("build-system", {})
    if build.get("backend-path"):
        raise DiscoveryError("unsupported-in-tree-backend", "backend-path requires a reviewed adapter")
    backend = build.get("build-backend", "setuptools.build_meta:__legacy__")
    build_requires = build.get("requires", ["setuptools", "wheel"])
    build_section = {"backend": backend, "requires": build_requires,
                     "dynamic_metadata": metadata.get("project", {}).get("dynamic", []),
                     "adapter_id": "pep517-wheel-v1"}
    build_section.update(override.get("project_build", {}))
    if build_section["backend"] not in PROJECT_BUILD_BACKENDS:
        raise DiscoveryError("unsupported-build-backend", str(build_section["backend"]))
    project = metadata.get("project", {})
    # Explicit dependency profiles can replace declarations we cannot translate.
    if "test_profiles" in override.get("dependencies", {}):
        profiles = override["dependencies"]["test_profiles"]
        constraints, selected, candidates, tox, unavailable = {}, None, list(profiles), {}, {}
        if len(candidates) == 1:
            selected = candidates[0]
    else:
        profiles, constraints, selected, candidates, tox, unavailable = discover_dependencies(source, metadata, ini)
    selected = test_profile or override.get("dependencies", {}).get("selected_test_profile", selected)
    if selected and selected.startswith("metadata-extra:"):
        extra = selected.split(":", 1)[1]
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", extra):
            raise DiscoveryError("invalid-test-profile", selected)
        profiles.setdefault(selected, [])
    if selected and selected not in profiles:
        raise DiscoveryError("test-profile-unavailable", str(selected),
                             {"available": list(profiles), "tox": tox, "unsupported": unavailable})
    runner = override.get("tests", {}).get("runner", "pytest")
    if "files" not in override.get("tests", {}):
        roots = [str(Path(item).relative_to(subdirectory)) for item in adapter.test_roots]
        tests = discover_tests(source, metadata, ini, roots, runner=runner)
        # A package-local tests directory is pytest's usual suite when the
        # repository has no top-level tests/ and no explicit testpaths.
        if not tests.get("files") and not tests.get("config"):
            extra = [item for item in _package_test_directories(source, adapter, subdirectory)
                     if item not in roots]
            if extra:
                found = discover_tests(source, metadata, ini, extra, runner=runner)
                if found["files"]:
                    tests = found
    else:
        tests = {"runner": "pytest", "profile": None, "files": [], "roots": [], "config": None, "support_paths": []}
    if (source / "noxfile.py").is_file() and not tox and not override.get("tests", {}).get("runner"):
        tests.update(runner=None, profile="nox:select-session")
    if selected in tox:
        chosen = tox[selected]
        tests.update(runner=chosen["runner"], profile=selected)
        if chosen["paths"]:
            tests = discover_tests(source, metadata, ini, [], paths_override=chosen["paths"], runner=chosen["runner"]) | {
                "runner": chosen["runner"], "profile": selected}
    elif any(profile.get("runner") and not profile.get("unsupported") for profile in tox.values()):
        tests.update(runner=None, profile="tox:select-environment")
    if (source / "noxfile.py").is_file() and not test_profile and not override.get("dependencies", {}).get("selected_test_profile") and not override.get("tests", {}).get("runner"):
        tests.update(runner=None, profile="nox:select-session")
    # A setup.py `test` command can name the suite with one literal
    # unittest discover() directory. Use it only when pytest/tox/nox found nothing.
    if (not tests.get("files") and tests.get("profile") is None
            and "files" not in override.get("tests", {})
            and not override.get("tests", {}).get("runner")):
        start = literal_unittest_discover(source)
        if start:
            found = discover_tests(source, metadata, ini, [], paths_override=[start], runner="unittest")
            if found["files"]:
                tops = {part.split(".")[0] for part in (adapter.modules or ()) if part}
                if adapter.package:
                    tops.add(adapter.package)
                if adapter.module_name:
                    tops.add(adapter.module_name)
                if Path(start).parts[:1] and Path(start).parts[0] in tops:
                    found["roots"] = []
                found["runner"] = "unittest"
                found["profile"] = "setup.py:test"
                tests = found
    if "files" not in (override.get("tests") or {}):
        tests["files"], tests["host_timing_probes"] = partition_host_timing_probes(
            source, tests.get("files") or [], library_import_names(adapter))
    else:
        tests["host_timing_probes"] = []
    readme = project.get("readme")
    if isinstance(readme, dict):
        readme = readme.get("file")
    if isinstance(readme, str) and Path(readme).suffix.lower() in {".md", ".rst", ".txt"}:
        if safe_path(source, readme).is_file() and readme not in tests["support_paths"]:
            tests["support_paths"].append(readme)
    prefix = Path(subdirectory)
    for key in ("files", "roots", "support_paths", "host_timing_probes"):
        tests[key] = [(prefix / item).as_posix() for item in tests[key]]
    if tests["config"]:
        tests["config"] = (prefix / tests["config"]).as_posix()
    runtime = project.get("dependencies", [])
    if not runtime and ini.has_option("options", "install_requires"):
        runtime = [line.strip() for line in ini.get("options", "install_requires").splitlines() if line.strip()]
    contract = {
        "contract_version": PROJECT_CONTRACT_VERSION,
        "distribution": {"name": str(project.get("name", name)), "version": str(project.get("version", version)),
                         "requires_python": project.get("requires-python", ini.get("options", "python_requires", fallback=""))},
        "source": {"subdirectory": str(subdirectory), "python": ["3.12.6"],
                   "target": f"{platform.system().lower()}-{platform.machine().lower()}"},
        "imports": {"root": adapter.import_root, "layout": adapter.layout,
                    "package_data": list(adapter.package_data), "modules": list(adapter.modules or (adapter.module_name,)),
                    "source_files": [adapter.module_file] if adapter.module_file else []},
        "project_build": build_section,
        "native_build": {"adapter_id": ADAPTER_ID, "adapter_version": ADAPTER_VERSION,
                         "extension_import_name": adapter.extension_import_name, "toolchain": "rust-1.99.1-pyo3-0.29.0"},
        "worker": {"source_roots": list(adapter.modules or (adapter.module_name,)),
                   "maximum_python_modules_per_iteration": 1,
                   "native_outputs": ["candidate/native/Cargo.toml", "candidate/native/Cargo.lock", "candidate/native/src/lib.rs"]},
        "dependencies": {"runtime": runtime, "test": list(profiles.get(selected, [])),
                         "constraints": list(constraints.get(selected, [])), "profile_constraints": constraints,
                         "test_profiles": profiles, "selected_test_profile": selected,
                         "selection_required": bool(candidates) and selected is None, "system": []},
        "tests": tests,
        "discovery": {"test_candidates": candidates, "tox": tox, "unsupported_profiles": unavailable},
    }
    from .projects import _contract_override
    contract = _contract_override(contract, override, reference, allow_unselected=True)
    for group in ("runtime", "test", "constraints"):
        for value in contract["dependencies"].get(group, []):
            requirement(value, group)
    return contract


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
               "extension_import_name", "module_name", "modules"}
    if set(raw) - allowed:
        raise ValueError("adapter configuration contains unsupported or executable fields")
    if raw.get("adapter_version") != ADAPTER_VERSION:
        raise ValueError("unsupported project adapter version")
    layout = raw.get("layout")
    if layout not in {"flat-package", "src-package", "single-module", "namespace-package", "multi-package"}:
        raise ValueError("unsupported package layout")
    import_root = _relative(raw.get("import_root", "."), "import_root") if raw.get("import_root") != "." else "."
    package = raw.get("package")
    module_file = raw.get("module_file")
    modules = raw.get("modules")
    if layout in {"flat-package", "src-package", "namespace-package", "multi-package"}:
        package = _ident(package, "package")
        if module_file is not None and layout != "multi-package":
            raise ValueError("package layouts cannot also name module_file")
        source_dir = reference / ("" if import_root == "." else import_root) / package
        if not source_dir.is_dir() or source_dir.is_symlink():
            raise ValueError("configured package must map to a directory in the pinned reference")
        if layout not in {"namespace-package", "multi-package"} and not (source_dir / "__init__.py").is_file():
            raise ValueError("configured regular package must contain __init__.py")
        if layout == "namespace-package" and (source_dir / "__init__.py").exists():
            raise ValueError("namespace-package must omit __init__.py")
        module_name = package
        extension = f"{package}._portlab_native"
        if modules is None:
            modules = [package]
        if not isinstance(modules, list) or not modules or not all(
                isinstance(item, str) and all(part.isidentifier() for part in item.split(".")) for item in modules):
            raise ValueError("modules must be a non-empty list of import names")
        if package not in modules:
            raise ValueError("modules must include the configured primary package")
        for module in modules:
            relative_module = Path(*module.split("."))
            bases = [reference / import_root / relative_module / "__init__.py",
                     (reference / import_root / relative_module).with_suffix(".py")]
            if not any(path.is_file() and not path.is_symlink() for path in bases):
                # Namespace packages need a directory but no __init__.py.
                if not (reference / import_root / relative_module).is_dir():
                    raise ValueError(f"configured import {module!r} is missing from source")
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
                          extension, module_name, tuple(modules or (module_name,)))


def infer_adapter(reference: Path, name: str, version: str, *, subdirectory=".", imports=None):
    from .project_discovery import declared_mapping, safe_path, DiscoveryError
    source = safe_path(reference, subdirectory)
    if imports is not None and not any(key in imports for key in ("root", "modules", "source_files")):
        imports = None
    if imports is not None and imports.get("source_files"):
        files = imports["source_files"]
        if len(files) != 1:
            raise DiscoveryError("unsupported-multiple-modules", str(files))
        raw = {"adapter_id": ADAPTER_ID, "adapter_version": ADAPTER_VERSION, "layout": "single-module",
               "import_root": ".", "package": None, "module_file": files[0],
               "test_roots": [(Path(subdirectory) / item).as_posix() for item in ("tests", "test") if (source / item).is_dir()]}
        return validate_adapter(raw, reference, name, version)
    if imports is None:
        mapping = declared_mapping(source)
    else:
        root = imports.get("root")
        names = imports.get("modules")
        if root is None:
            possible = [base for base in (Path(subdirectory) / "src", Path(subdirectory)) if names and all(
                (reference / base / item.split(".")[0]).is_dir() or (reference / base / (item + ".py")).is_file() for item in names)]
            if len(possible) != 1:
                raise DiscoveryError("ambiguous-import-roots", str(names))
            root = possible[0].as_posix()
        if names is None:
            base = safe_path(reference, root)
            names = sorted(p.name for p in base.iterdir() if p.is_dir() and p.name.isidentifier() and
                           not p.name.startswith(("test", "docs", "build")) and any(p.rglob("*.py")))
            if not names:
                names = sorted(p.stem for p in base.glob("*.py") if p.stem not in {"setup", "conftest", "noxfile"} and not p.stem.startswith("test"))
        mapping = root, names
    if mapping:
        root, names = mapping
        if imports is not None and subdirectory != ".":
            # Contract paths remain relative to the whole pinned snapshot.
            root = Path(root).relative_to(subdirectory).as_posix()
        if not names:
            raise DiscoveryError("imports-missing", str(root))
        base = source / root
        primary = names[0]
        package = primary if (base / primary).is_dir() else None
        if not package and len(names) > 1:
            raise DiscoveryError("unsupported-multiple-modules", str(names))
        raw = {"adapter_id": ADAPTER_ID, "adapter_version": ADAPTER_VERSION,
               "layout": ("multi-package" if len(names) > 1 else
                          "namespace-package" if package and not (base / package / "__init__.py").is_file() else
                          "src-package" if package and root != "." else "flat-package" if package else "single-module"),
               "import_root": (Path(subdirectory) / root).as_posix() if package else ".",
               "package": package, "module_file": None if package else (Path(subdirectory) / root / (primary + ".py")).as_posix(),
               "modules": names, "test_roots": [(Path(subdirectory) / x).as_posix() for x in ("tests", "test") if (source / x).is_dir()]}
        return validate_adapter(raw, reference, name, version)
    if subdirectory != ".":
        inner = infer_adapter(source, name, version).as_dict()
        inner["import_root"] = (Path(subdirectory) / inner["import_root"]).as_posix() if inner["package"] else "."
        if inner["module_file"]:
            inner["module_file"] = (Path(subdirectory) / inner["module_file"]).as_posix()
        inner["test_roots"] = [(Path(subdirectory) / item).as_posix() for item in inner["test_roots"]]
        return validate_adapter(inner, reference, name, version)
    mod = re.sub(r"[-.]", "_", name)
    if (reference / "src" / mod).is_dir():
        layout = "src-package" if (reference / "src" / mod / "__init__.py").is_file() else "namespace-package"
        root, package, module = "src", mod, None
    elif (reference / mod).is_dir() and mod not in {"src", "test", "tests", "docs"}:
        layout = "flat-package" if (reference / mod / "__init__.py").is_file() else "namespace-package"
        root, package, module = ".", mod, None
    elif (reference / "src" / mod / "__init__.py").is_file():
        layout, root, package, module = "src-package", "src", mod, None
    elif (reference / "src" / f"{mod}.py").is_file():
        # The adapter's single module mapping is normalized at project root.
        layout, root, package, module = "single-module", ".", None, f"src/{mod}.py"
    elif (reference / f"{mod}.py").is_file():
        layout, root, package, module = "single-module", ".", None, f"{mod}.py"
    else:
        possible_modules = [p for base in (reference / "src", reference) if base.is_dir()
                            for p in base.glob("*.py") if p.name not in {"__init__.py", "setup.py", "conftest.py", "noxfile.py"} and not p.name.startswith("test")]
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
        layout = "src-package" if relative_root == "src" else ("flat-package" if (import_root / package / "__init__.py").is_file() else "namespace-package")
        root = relative_root
        raw = {"adapter_id": ADAPTER_ID, "adapter_version": ADAPTER_VERSION,
               "layout": layout, "import_root": root, "package": package,
               "test_roots": [x for x in ("tests", "test") if (reference / x).is_dir()]}
        return validate_adapter(raw, reference, name, version)
    if package and layout not in {"single-module"}:
        base = reference / root
        siblings = sorted(p.name for p in base.iterdir() if p.is_dir() and
                          p.name.isidentifier() and not p.name.startswith(("test", "docs")) and
                          p.name.lower() not in {"benchmark", "benchmarks"} and
                          ((p / "__init__.py").is_file() or
                           (p == reference / root / package and layout == "namespace-package")))
        discovered_modules = [package, *[item for item in siblings if item != package]]
        if len(discovered_modules) > 1:
            layout = "multi-package"
        else:
            discovered_modules = [package]
    else:
        discovered_modules = [package] if package else [Path(module).stem]
    package_root = reference / ("" if root == "." else root) / (package or "")
    data_files = [p.relative_to(package_root).as_posix() for p in package_root.rglob("*")
                  if p.is_file() and not p.is_symlink() and p.suffix not in
                  {".py", ".pyc", ".so", ".dylib", ".o"} and "__pycache__" not in p.parts] if package else []
    raw = {"adapter_id": ADAPTER_ID, "adapter_version": ADAPTER_VERSION, "layout": layout,
           "import_root": root, "package": package, "module_file": module,
           "modules": discovered_modules,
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
