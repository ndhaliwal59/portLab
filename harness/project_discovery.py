"""Bounded, declarative project discovery. This module never executes source code."""
from __future__ import annotations

import configparser
import fnmatch
from pathlib import Path
import re
import shlex
import tomllib

from packaging.requirements import Requirement
from packaging.utils import canonicalize_name


class DiscoveryError(ValueError):
    def __init__(self, code, reason, evidence=None, remedy="provide a declarative contract override"):
        self.blocker = {"stage": "discovery", "code": code, "reason": reason,
                        "evidence": evidence, "remedy": remedy}
        super().__init__(f"{code}: {reason}; {remedy}")


def safe_path(root, relative):
    path = Path(relative)
    if path.is_absolute() or ".." in path.parts or "\\" in str(relative):
        raise DiscoveryError("unsafe-source-path", str(relative))
    target = root / path
    if not target.resolve().is_relative_to(root.resolve()) or any(
            p.is_symlink() for p in [target, *target.parents] if p != root and p.is_relative_to(root)):
        raise DiscoveryError("unsafe-source-path", str(relative))
    return target


def requirement(value, evidence=None):
    try:
        parsed = Requirement(value)
    except Exception as error:
        raise DiscoveryError("invalid-requirement", str(value), evidence) from error
    if parsed.url is not None:
        raise DiscoveryError("unsupported-dependency-source", str(value), evidence,
                             "use an index-published wheel requirement")
    return str(value)


def requirements_file(root, relative, stack=(), *, constraint=False, budget=None):
    """Read local -r/-c graphs without forwarding pip directives to the resolver."""
    budget = budget if budget is not None else [0, 0]
    raw = Path(relative)
    target = root / raw
    if raw.is_absolute() or "\\" in str(relative) or not target.resolve().is_relative_to(root.resolve()) or any(
            item.is_symlink() for item in [target, *target.parents] if item.is_relative_to(root)):
        raise DiscoveryError("unsafe-source-path", str(relative))
    # Parent includes are common (requirements/test.in -> ../base.in), but
    # normalization must happen only after checking the source-tree boundary.
    path = safe_path(root, target.resolve().relative_to(root.resolve()))
    name = path.relative_to(root).as_posix()
    if name in stack:
        raise DiscoveryError("requirements-cycle", " -> ".join((*stack, name)))
    if not path.is_file():
        raise DiscoveryError("requirements-file-missing", name)
    budget[0] += 1
    budget[1] += path.stat().st_size
    if budget[0] > 64 or budget[1] > 1024 * 1024:
        raise DiscoveryError("requirements-limit", name)
    dependencies, constraints = [], []
    text = re.sub(r"\\\r?\n", "", path.read_text())
    for number, raw in enumerate(text.splitlines(), 1):
        line = re.split(r"\s+#", raw, maxsplit=1)[0].strip()
        if not line or line.startswith("#"):
            continue
        evidence = f"{name}:{number}"
        match = re.fullmatch(r"(?:-r\s*|--requirement(?:=|\s+))(.+)", line)
        constraint_match = re.fullmatch(r"(?:-c\s*|--constraint(?:=|\s+))(.+)", line)
        if match or constraint_match:
            child = (match or constraint_match).group(1).strip()
            child = Path(name).parent / child
            deps, cons = requirements_file(root, child, (*stack, name),
                constraint=constraint or bool(constraint_match), budget=budget)
            dependencies.extend(deps)
            constraints.extend(cons)
        else:
            value = requirement(line, evidence)
            (constraints if constraint else dependencies).append(value)
    return dependencies, constraints


def metadata_files(root):
    data = {}
    path = root / "pyproject.toml"
    if path.is_file():
        try:
            data = tomllib.loads(path.read_text())
        except (ValueError, UnicodeError) as error:
            raise DiscoveryError("invalid-project-metadata", str(error), "pyproject.toml") from error
    for key in ("project", "build-system", "tool", "dependency-groups"):
        if key in data and not isinstance(data[key], dict):
            raise DiscoveryError("invalid-project-metadata", f"{key} must be a table", "pyproject.toml")
    ini = configparser.ConfigParser(interpolation=None)
    if (root / "setup.cfg").is_file():
        try:
            ini.read(root / "setup.cfg")
        except configparser.Error as error:
            raise DiscoveryError("invalid-project-metadata", str(error), "setup.cfg") from error
    return data, ini


def dependency_groups(groups):
    if not isinstance(groups, dict):
        raise DiscoveryError("invalid-dependency-groups", "expected a table")
    names = {}
    for name in groups:
        normalized = canonicalize_name(name)
        if normalized in names:
            raise DiscoveryError("duplicate-dependency-group", name)
        names[normalized] = name

    def expand(name, stack=()):
        normalized = canonicalize_name(name)
        if len(stack) > 64:
            raise DiscoveryError("dependency-group-limit", name)
        if normalized in stack:
            raise DiscoveryError("dependency-group-cycle", " -> ".join((*stack, normalized)))
        if normalized not in names:
            raise DiscoveryError("dependency-group-missing", name)
        values = groups[names[normalized]]
        if not isinstance(values, list):
            raise DiscoveryError("invalid-dependency-group", name)
        result = []
        for item in values:
            if isinstance(item, str):
                result.append(requirement(item, name))
            elif isinstance(item, dict) and set(item) == {"include-group"} and isinstance(item["include-group"], str):
                result.extend(expand(item["include-group"], (*stack, normalized)))
            else:
                raise DiscoveryError("invalid-dependency-group", name)
        return result
    return {name: expand(name) for name in groups}


def _lines(value):
    return [line.strip() for line in value.splitlines() if line.strip() and not line.strip().startswith("#")]


def tox_profiles(root):
    """Only translate literal dependencies and a single named runner invocation."""
    path = root / "tox.ini"
    if not path.is_file():
        return {}
    ini = configparser.ConfigParser(interpolation=None)
    try:
        ini.read(path)
    except configparser.Error as error:
        raise DiscoveryError("invalid-tox-configuration", str(error), "tox.ini") from error
    result = {}
    sections = [s for s in ini.sections() if s == "testenv" or s.startswith("testenv:")]
    for section in sections:
        base = dict(ini.items("testenv")) if ini.has_section("testenv") else {}
        own = dict(ini.items(section))
        values = {**base, **own}
        if section != "testenv" and values.get("basepython") not in (None, "python", "python3", "python3.12"):
            continue
        name = section.split(":", 1)[-1]
        if section != "testenv" and re.match(r"py\d", name) and not name.startswith("py312"):
            continue
        profile = {"requirements": [], "constraints": [], "runner": None, "paths": [], "unsupported": None}
        try:
            if any(values.get(key, "").strip() for key in
                   ("commands_pre", "commands_post", "setenv", "passenv", "changedir", "allowlist_externals", "extras", "dependency_groups")):
                raise ValueError("environment setup requires explicit configuration")
            deps = values.get("deps", "").replace("{[testenv]deps}", base.get("deps", ""))
            for line in _lines(deps):
                if "{" in line or "}" in line:
                    raise ValueError("nonliteral dependency substitution")
                if line.startswith("-r") or line.startswith("-c"):
                    match = re.fullmatch(r"(-[rc])\s*(.+)", line)
                    if not match:
                        raise ValueError("unsupported dependency directive")
                    dependencies, constraints = requirements_file(root, match[2], constraint=match[1] == "-c")
                    profile["requirements"].extend(dependencies)
                    profile["constraints"].extend(constraints)
                else:
                    profile["requirements"].append(requirement(line, section))
            commands = _lines(values.get("commands", ""))
            if len(commands) != 1:
                raise ValueError("select one literal supported test invocation")
            command = re.sub(r"\{posargs(?::([^{}]*))?\}", lambda m: m[1] or "", commands[0])
            tokens = shlex.split(command)
            # `py.test` is pytest's long-standing executable alias. Ignore
            # common coverage and basetemp options: PortLab runs the same
            # selected suite in its own isolated environment and temp root.
            if tokens[:1] == ["py.test"]:
                tokens[0] = "pytest"
            if tokens[:1] in (["python"], ["python3"]) and tokens[1:2] == ["-m"]:
                tokens = tokens[2:]
            if not tokens or tokens[0] not in {"pytest", "unittest", "doctest"}:
                raise ValueError("unsupported test runner")
            profile["runner"] = tokens[0]
            arguments = tokens[1:]
            index = 0
            while index < len(arguments):
                token = arguments[index]
                if token in {"-q", "-v", "-vv", "-ra"}:
                    index += 1
                    continue
                if token == "--cov-branch" or token.startswith("--cov="):
                    index += 1
                    continue
                if token.startswith("--basetemp="):
                    if token != "--basetemp={envtmpdir}":
                        raise ValueError("nonliteral pytest basetemp")
                    index += 1
                    continue
                if token == "--cov-report":
                    if index + 1 >= len(arguments):
                        raise ValueError("missing pytest coverage report format")
                    index += 2
                    continue
                if token.startswith("--cov-report="):
                    index += 1
                    continue
                if token == "discover" and tokens[0] == "unittest":
                    index += 1
                    continue
                if token.startswith("-") or any(c in token for c in "{};&|$`"):
                    raise ValueError("unsupported test argument or substitution")
                if not safe_path(root, token).exists():
                    raise ValueError(f"missing suite path {token}")
                profile["paths"].append(token)
                index += 1
        except (ValueError, DiscoveryError) as error:
            profile["unsupported"] = str(error)
        result[f"tox:{section}"] = profile
    # A plain inherited testenv is a template only when a concrete named
    # environment provides a usable replacement. Keep it when tox's `py`
    # environment inherits the base testenv and all named sections are docs or
    # lint environments that PortLab does not run as tests.
    if len(result) > 1 and any(
            name != "tox:testenv" and value["runner"] and not value["unsupported"]
            for name, value in result.items()):
        result.pop("tox:testenv", None)
    return result


def discover_dependencies(root, data, ini):
    profiles, constraints, unavailable = {}, {}, {}
    def add(key, values, cons=()):
        try:
            if not isinstance(values, list) or not all(isinstance(x, str) for x in values):
                raise DiscoveryError("invalid-test-profile", key)
            profiles[key] = [requirement(x, key) for x in values]
            constraints[key] = list(cons)
        except DiscoveryError as error:
            unavailable[key] = error.blocker
    for name, values in data.get("project", {}).get("optional-dependencies", {}).items():
        add(f"optional-dependencies:{name}", values)
    for name, values in dependency_groups(data.get("dependency-groups", {})).items():
        add(f"dependency-groups:{name}", values)
    if ini.has_section("options.extras_require"):
        for name, value in ini.items("options.extras_require"):
            add(f"setuptools-extra:{name}", _lines(value))
    tool = data.get("tool", {})
    for name, values in tool.get("pdm", {}).get("dev-dependencies", {}).items():
        add(f"pdm-group:{name}", values)
    poetry = tool.get("poetry", {})
    poetry_groups = dict(poetry.get("group", {}))
    if poetry.get("dev-dependencies"):
        poetry_groups["dev"] = {"dependencies": poetry["dev-dependencies"]}
    for name, group in poetry_groups.items():
        try:
            values = []
            for package, spec in group.get("dependencies", {}).items():
                if isinstance(spec, dict):
                    if set(spec) - {"version", "extras", "markers", "optional"}:
                        raise DiscoveryError("unsupported-poetry-requirement", f"{package}: {spec!r}")
                    details = spec
                    spec = spec.get("version", "*")
                else:
                    details = {}
                if not isinstance(spec, str) or "||" in spec:
                    raise DiscoveryError("unsupported-poetry-requirement", f"{package}: {spec!r}")
                if spec.startswith(("^", "~")) and not spec.startswith("~="):
                    operator, version = spec[0], spec[1:]
                    if not re.fullmatch(r"[0-9]+(?:\.[0-9]+){0,2}", version):
                        raise DiscoveryError("unsupported-poetry-requirement", spec)
                    parts = list(map(int, version.split(".")))
                    if operator == "^":
                        index = next((i for i, value in enumerate(parts) if value), len(parts) - 1)
                    else:
                        index = min(1, len(parts) - 1)
                    upper = parts[:index + 1]
                    upper[index] += 1
                    spec = ">=" + version + ",<" + ".".join(map(str, upper))
                elif spec == "*":
                    spec = ""
                elif spec and not spec.startswith(("<", ">", "=", "!", "~=")):
                    spec = "==" + spec
                extras = details.get("extras", [])
                if not isinstance(extras, list) or not all(isinstance(item, str) for item in extras):
                    raise DiscoveryError("unsupported-poetry-requirement", str(details))
                value = package + ("[" + ",".join(extras) + "]" if extras else "") + spec
                if details.get("markers"):
                    value += "; " + details["markers"]
                values.append(value)
            add(f"poetry-group:{name}", values)
        except DiscoveryError as error:
            unavailable[f"poetry-group:{name}"] = error.blocker
    filenames = {"requirements-test.txt", "requirements-dev.txt", "test-requirements.txt",
                 "tests/requirements.txt", "test/requirements.txt"}
    for folder in ("requirements", "requirements.d"):
        directory = root / folder
        if directory.is_dir():
            filenames.update(p.relative_to(root).as_posix() for p in directory.iterdir()
                             if p.stem in {"test", "tests", "testing", "dev"} and p.suffix in {".txt", ".in"})
    for filename in sorted(filenames):
        if (root / filename).is_file():
            try:
                deps, cons = requirements_file(root, filename)
                add(f"requirements:{filename}", deps, cons)
            except DiscoveryError as error:
                unavailable[f"requirements:{filename}"] = error.blocker
    tox = tox_profiles(root)
    for key, value in tox.items():
        if not value["unsupported"]:
            add(key, value["requirements"], value["constraints"])
    candidates = [name for name in [*profiles, *unavailable] if name.startswith(("requirements:", "tox:")) or
                  name.rsplit(":", 1)[-1].lower() in {"test", "tests", "testing", "dev"}]
    # tox binds runner and dependencies together, so prefer its complete profiles.
    if tox:
        candidates = list(tox)
    selected = candidates[0] if len(candidates) == 1 and candidates[0] in profiles else None
    return profiles, constraints, selected, candidates, tox, unavailable


def discover_tests(root, data, ini, roots, *, paths_override=None, runner="pytest"):
    config, paths = None, []
    patterns = ["test_*.py", "*_test.py"]
    pytest_data = data.get("tool", {}).get("pytest", {}).get("ini_options", {})
    for filename, section in (("pytest.ini", "pytest"), ("tox.ini", "pytest"), ("setup.cfg", "tool:pytest")):
        parser = configparser.ConfigParser(interpolation=None)
        if (root / filename).is_file():
            parser.read(root / filename)
            if parser.has_section(section):
                config = filename
                paths = shlex.split(parser.get(section, "testpaths", fallback=""))
                patterns = shlex.split(parser.get(section, "python_files", fallback="test_*.py *_test.py"))
                break
    if not config and pytest_data:
        config = "pyproject.toml"
        paths = pytest_data.get("testpaths", [])
        patterns = pytest_data.get("python_files", patterns)
        if isinstance(patterns, str):
            patterns = shlex.split(patterns)
        if isinstance(paths, str):
            paths = shlex.split(paths)
    if runner == "unittest":
        patterns = ["test*.py"]
    if paths_override is not None:
        paths = paths_override
    if not isinstance(patterns, list) or not all(isinstance(item, str) for item in patterns):
        raise DiscoveryError("invalid-test-patterns", str(patterns), config)
    if not isinstance(paths, list) or not all(isinstance(item, str) for item in paths):
        raise DiscoveryError("invalid-test-paths", str(paths), config)
    if not paths:
        paths = list(roots)
    files, selected_roots = [], []
    for relative in paths:
        path = safe_path(root, relative)
        if path.is_dir():
            if Path(relative) != Path("."):
                selected_roots.append(relative)
            files.extend(p.relative_to(root).as_posix() for p in path.rglob("*.py")
                         if any(fnmatch.fnmatch(p.name, pattern) for pattern in patterns))
        elif path.is_file():
            files.append(relative)
        else:
            raise DiscoveryError("test-path-missing", relative, config)
    if not paths:
        files.extend(p.name for p in root.glob("*.py") if any(fnmatch.fnmatch(p.name, pattern) for pattern in patterns))
    return {"runner": "pytest" if files else None, "profile": None, "files": sorted(set(files)),
            "roots": sorted(set(selected_roots)), "config": config, "support_paths": []}


def declared_mapping(root):
    """Return explicit literal (source root, import names), or defer to inference."""
    data, ini = metadata_files(root)
    tool = data.get("tool", {})
    setuptools = tool.get("setuptools", {})
    directories = setuptools.get("package-dir", {})
    packages = setuptools.get("packages")
    modules = setuptools.get("py-modules")
    source_root = directories.get("")
    if source_root is None and isinstance(packages, dict):
        where = packages.get("find", {}).get("where", [])
        if len(where) > 1:
            raise DiscoveryError("ambiguous-import-roots", str(where))
        if where:
            source_root = where[0]
    if source_root is None and ini.has_option("options.packages.find", "where"):
        where = _lines(ini.get("options.packages.find", "where"))
        if len(where) != 1:
            raise DiscoveryError("ambiguous-import-roots", str(where))
        source_root = where[0]
    names = packages if isinstance(packages, list) else modules
    if ini.has_option("options", "package_dir"):
        lines = _lines(ini.get("options", "package_dir"))
        mappings = [line.split("=", 1) for line in lines if "=" in line]
        if any(not key.strip() for key, _ in mappings):
            source_root = next(value.strip() for key, value in mappings if not key.strip())
    if ini.has_option("options", "py_modules"):
        names = _lines(ini.get("options", "py_modules"))
    if ini.has_option("options", "packages") and not ini.get("options", "packages").strip().startswith("find:"):
        names = _lines(ini.get("options", "packages"))
    uv = tool.get("uv", {}).get("build-backend", {})
    if uv:
        source_root = uv.get("module-root", "src") or "."
        names = uv.get("module-name", [data.get("project", {}).get("name", "").replace("-", "_")])
        names = [names] if isinstance(names, str) else names
    flit = tool.get("flit", {}).get("module", {})
    if flit.get("name"):
        names = [flit["name"]]
    poetry_packages = tool.get("poetry", {}).get("packages", [])
    hatch_packages = tool.get("hatch", {}).get("build", {}).get("targets", {}).get("wheel", {}).get("packages", [])
    pdm = tool.get("pdm", {}).get("build", {})
    if pdm.get("package-dir"):
        source_root = pdm["package-dir"]
    if poetry_packages:
        froms = {item.get("from", ".") for item in poetry_packages}
        if len(froms) != 1:
            raise DiscoveryError("ambiguous-import-roots", str(sorted(froms)))
        source_root = froms.pop()
        names = [item["include"].replace("/", ".").removesuffix(".py") for item in poetry_packages]
    elif hatch_packages:
        parents = {str(Path(item).parent) for item in hatch_packages}
        if len(parents) != 1:
            raise DiscoveryError("ambiguous-import-roots", str(sorted(parents)))
        source_root = parents.pop()
        names = [Path(item).stem for item in hatch_packages]
    if source_root is None and names:
        possible = [base for base in ("src", ".") if all(
            (root / base / name.split(".")[0]).is_dir() or (root / base / (name + ".py")).is_file() for name in names)]
        if len(possible) != 1:
            raise DiscoveryError("ambiguous-import-roots", str(names))
        source_root = possible[0]
    if source_root is None:
        return None
    base = safe_path(root, source_root)
    if not base.is_dir():
        raise DiscoveryError("import-root-missing", str(source_root))
    if not names:
        names = sorted(p.name for p in base.iterdir() if p.is_dir() and p.name.isidentifier() and
                       not p.name.startswith(("test", "docs", "build")) and any(p.rglob("*.py")))
    names = list(dict.fromkeys(name.split(".")[0] for name in names))
    return source_root, names
