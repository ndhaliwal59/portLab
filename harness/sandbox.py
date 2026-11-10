"""Platform-selected execution sandboxes; unavailable isolation always fails closed."""
from __future__ import annotations
from dataclasses import asdict
import json
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
from .runtime import ROOT, clean_env, execute


class Jail:
    def __init__(self, root: Path, readable: list[str], writable: list[str], max_bytes=262144):
        self.root = root.resolve()
        self.readable = [self.root / p for p in readable]
        self.writable = {self.root / p for p in writable}
        self.max_bytes = max_bytes

    def resolve(self, name: str, write=False) -> Path:
        if not isinstance(name, str) or not name or "\\" in name or "\x00" in name:
            raise ValueError("invalid path")
        relative = Path(name)
        if relative.is_absolute() or ".." in relative.parts or ".git" in relative.parts:
            raise PermissionError("path escapes task jail")
        path = self.root / relative
        for ancestor in [path, *path.parents]:
            if ancestor == self.root:
                break
            if ancestor.is_symlink():
                raise PermissionError("symlinks are not allowed")
        if not path.resolve().is_relative_to(self.root):
            raise PermissionError("path escapes task jail")
        allowed = path in self.writable if write else any(path == p or path.is_relative_to(p) for p in self.readable)
        if not allowed:
            raise PermissionError("path is outside this tool's permitted files")
        return path

    def read(self, name):
        path = self.resolve(name)
        if path.is_dir():
            return {"entries": sorted(p.name for p in path.iterdir() if p.name != ".git")}
        if path.stat().st_size > self.max_bytes:
            raise ValueError("file exceeds read limit")
        return {"content": path.read_text()}

    def write(self, name, content):
        path = self.resolve(name, write=True)
        data = content.encode()
        if len(data) > self.max_bytes:
            raise ValueError("file exceeds write limit")
        with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600), "wb") as target:
            target.write(data)
        return {"path": name, "bytes": len(data)}

    def replace(self, name, old_text, new_text):
        path = self.resolve(name, write=True)
        if not old_text:
            raise ValueError("old_text must not be empty")
        original = path.read_text()
        occurrences = original.count(old_text)
        if occurrences != 1:
            raise ValueError(f"old_text must occur exactly once (found {occurrences})")
        updated = original.replace(old_text, new_text, 1)
        data = updated.encode()
        if len(data) > self.max_bytes:
            raise ValueError("patched file exceeds write limit")
        with os.fdopen(os.open(path, os.O_WRONLY | os.O_TRUNC | os.O_NOFOLLOW, 0o600), "wb") as target:
            target.write(data)
        return {"path": name, "bytes": len(data), "replacements": 1}


def _literal(path):
    # JSON string escaping is also valid for the quoted strings in this profile.
    return json.dumps(str(Path(path).resolve()))


class MacSandbox:
    def __init__(self, root: Path, readable: list[Path], writable_files: list[Path], scratch: Path):
        if platform.system() != "Darwin":
            raise RuntimeError("only the macOS sandbox is implemented in Phase 1")
        self.root, self.scratch = root.resolve(), scratch.resolve()
        self.scratch.mkdir(parents=True, exist_ok=True)
        cargo_home = self.scratch / "cargo"
        cargo_home.mkdir(exist_ok=True)
        registry = cargo_home / "registry"
        if not registry.exists():
            registry.symlink_to(ROOT / ".toolchain/cargo/registry", target_is_directory=True)
        self.env = clean_env(root)
        # rustup maintains update hashes even for offline Cargo builds. Keep
        # that mutable state inside the task sandbox while reusing the pinned
        # installed toolchain read-only.
        rustup_home = self.scratch / "rustup"
        rustup_home.mkdir(exist_ok=True)
        settings = ROOT / ".toolchain/rustup/settings.toml"
        if settings.is_file() and not (rustup_home / "settings.toml").exists():
            shutil.copyfile(settings, rustup_home / "settings.toml")
        toolchains = rustup_home / "toolchains"
        if not toolchains.exists():
            toolchains.symlink_to(ROOT / ".toolchain/rustup/toolchains", target_is_directory=True)
        downloads = rustup_home / "downloads"
        if not downloads.exists():
            downloads.symlink_to(ROOT / ".toolchain/rustup/downloads", target_is_directory=True)
        self.env.update({"HOME": str(self.scratch / "home"), "TMPDIR": str(self.scratch),
                         "RUSTUP_HOME": str(rustup_home),
                         "CARGO_HOME": str(cargo_home), "CARGO_TARGET_DIR": str(self.scratch / "target")})
        (self.scratch / "home").mkdir(exist_ok=True)
        system = ["/System", "/usr", "/bin", "/sbin", "/Library/Developer", "/Library/Frameworks/Python.framework",
                  "/private/etc", "/private/var/db", "/dev", ROOT / ".toolchain", ROOT / ".venv"]
        developer = subprocess.check_output(["/usr/bin/xcode-select", "-p"], env=clean_env(), text=True).strip()
        system.append(developer)
        system.append(Path(developer).parent / "SharedFrameworks")
        sdk = subprocess.check_output(["/usr/bin/xcrun", "--sdk", "macosx", "--show-sdk-path"], env=clean_env(), text=True).strip()
        clang = subprocess.check_output(["/usr/bin/xcrun", "--find", "clang"], env=clean_env(), text=True).strip()
        target = "AARCH64" if platform.machine() == "arm64" else "X86_64"
        self.env.update({"SDKROOT": sdk, "DEVELOPER_DIR": developer, "CC": clang,
                         f"CARGO_TARGET_{target}_APPLE_DARWIN_LINKER": clang})
        traversal_dirs = set()
        for allowed_path in readable:
            path = Path(allowed_path).resolve()
            parent = path if path.is_dir() else path.parent
            while parent.is_relative_to(self.root) and parent != self.root:
                traversal_dirs.add(parent)
                parent = parent.parent
        self.profile = "\n".join([
            "(version 1)", "(deny default)", '(import "dyld-support.sb")',
            "(allow syscall*)", "(allow mach-bootstrap)", "(allow process*)", "(allow sysctl-read)", "(allow mach-lookup)",
            '(allow ipc-posix-sem-create ipc-posix-sem-open ipc-posix-sem-wait ipc-posix-sem-post ipc-posix-sem-unlink (ipc-posix-name-prefix "/mp-"))',
            "(allow signal (target self))",
            "(allow signal (target same-sandbox))",
            "(deny process-info* (require-not (target same-sandbox)))",
            "(allow file-read-metadata)",
            f"(allow file-read* (literal {_literal(self.root)}))",
            f"(allow file-read* (literal {_literal(ROOT)}))",
            *[f"(allow file-read* (literal {_literal(p)}))" for p in sorted(traversal_dirs)],
            *[f"(allow file-read* (subpath {_literal(p)}))" for p in [*system, *readable, self.scratch] if Path(p).exists()],
            *[f"(allow file-map-executable (subpath {_literal(p)}))" for p in [*system, *readable, self.scratch] if Path(p).exists()],
            f"(allow file-write* (subpath {_literal(self.scratch)}))",
            *[f"(allow file-write* (literal {_literal(p)}))" for p in writable_files],
            '(allow file-write* (literal "/dev/null"))',
            "(deny network*)",
        ])

    @property
    def prefix(self):
        return ["/usr/bin/sandbox-exec", "-p", self.profile]

    def run(self, argv, cwd=None, timeout=300, output_limit=24000, log=None, extra_env=None):
        env = {key: value for key, value in dict(self.env, **(extra_env or {})).items() if value is not None}
        # Fixed environment additions only; callers never pass model-supplied env.
        return execute([*self.prefix, *argv], cwd or self.root, env, timeout, output_limit, log)

    def preflight(self):
        result = self.run(["/usr/bin/true"], timeout=10)
        if result.returncode:
            raise RuntimeError(f"macOS sandbox could not be applied (exit {result.returncode}): " + result.output)


class LinuxSandbox:
    """Unprivileged Bubblewrap sandbox; absent isolation is a hard error."""

    def __init__(self, root: Path, readable: list[Path], writable_files: list[Path], scratch: Path):
        if platform.system() != "Linux" or platform.machine() != "x86_64":
            raise RuntimeError("the Linux sandbox currently supports x86_64 only")
        self.root, self.scratch = root.resolve(), scratch.resolve()
        self.scratch.mkdir(parents=True, exist_ok=True)
        self.home = self.scratch / "home"
        self.home.mkdir(exist_ok=True)
        cargo_home = self.scratch / "cargo"
        cargo_home.mkdir(exist_ok=True)
        registry = cargo_home / "registry"
        if not registry.exists():
            registry.symlink_to(ROOT / ".toolchain/cargo/registry", target_is_directory=True)
        rustup_home = self.scratch / "rustup"
        rustup_home.mkdir(exist_ok=True)
        settings = ROOT / ".toolchain/rustup/settings.toml"
        if settings.is_file() and not (rustup_home / "settings.toml").exists():
            shutil.copyfile(settings, rustup_home / "settings.toml")
        for name in ("toolchains", "downloads"):
            target = rustup_home / name
            if not target.exists():
                target.symlink_to(ROOT / ".toolchain/rustup" / name, target_is_directory=True)
        self.env = clean_env(root)
        self.env.update({"HOME": str(self.home), "TMPDIR": "/tmp",
                         "CARGO_HOME": str(cargo_home), "RUSTUP_HOME": str(rustup_home),
                         "CARGO_TARGET_DIR": str(self.scratch / "target")})
        self.bwrap = shutil.which("bwrap")
        if not self.bwrap:
            raise RuntimeError("Bubblewrap is required for Linux execution")
        self.mounts = []
        # Only the task tree, declared read roots, shared toolchains, and
        # private scratch are visible. In particular /run and controller HOME
        # (where credentials are staged) are not mounted.
        paths = [self.root, *[Path(path).resolve() for path in readable],
                 ROOT / ".venv", ROOT / ".toolchain"]
        unique = []
        for path in paths:
            if not path.exists():
                raise RuntimeError(f"required sandbox input is missing: {path}")
            path = path.resolve()
            if not any(path == existing or path.is_relative_to(existing) for existing in unique):
                unique.append(path)
        self.mounts = unique
        self.writable_files = [Path(path).resolve() for path in writable_files]
        for path in self.writable_files:
            if not path.exists() or not path.is_file() or path.is_symlink():
                raise ValueError("sandbox writable files must be existing regular files")

    def _argv(self, command, cwd=None):
        argv = [self.bwrap, "--die-with-parent", "--new-session", "--unshare-user",
                "--unshare-pid", "--unshare-net", "--unshare-ipc", "--unshare-uts",
                "--disable-userns", "--cap-drop", "ALL", "--clearenv"]
        for path in self.mounts:
            argv.extend(["--ro-bind", str(path), str(path)])
        # Debian/Ubuntu expose `cc` through /etc/alternatives symlinks. The
        # compiler itself is mounted from /usr, but its public linker name
        # resolves through this directory, so expose that directory read-only.
        for path in ("/usr", "/bin", "/sbin", "/lib", "/lib64", "/etc/ssl/certs",
                     "/etc/alternatives"):
            if Path(path).exists():
                argv.extend(["--ro-bind", path, path])
        for path in self.writable_files:
            argv.extend(["--bind", str(path), str(path)])
        argv.extend(["--dev", "/dev", "--proc", "/proc", "--tmpfs", "/tmp",
                     "--bind", str(self.scratch), str(self.scratch)])
        env = {"PATH": f"{ROOT / '.toolchain/cargo/bin'}:{ROOT / '.venv/bin'}:/usr/local/bin:/usr/bin:/bin",
               "HOME": str(self.home), "TMPDIR": "/tmp", "CARGO_HOME": str(self.scratch / "cargo"),
               "RUSTUP_HOME": str(self.scratch / "rustup"), "VIRTUAL_ENV": str(ROOT / ".venv"),
               "CARGO_TARGET_DIR": str(self.scratch / "target"), "CARGO_NET_OFFLINE": "true",
               "PYTHONDONTWRITEBYTECODE": "1", "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
               "PYO3_PYTHON": str(ROOT / ".venv/bin/python")}
        if self.env.get("PYTHONPATH"):
            env["PYTHONPATH"] = self.env["PYTHONPATH"]
        env.update(self.env_overrides)
        for name, value in env.items():
            if value is not None:
                argv.extend(["--setenv", name, value])
        argv.extend(["--chdir", str(Path(cwd or self.root).resolve()), "--", *command])
        return argv

    def run(self, argv, cwd=None, timeout=300, output_limit=24000, log=None, extra_env=None):
        # Callers may set only fixed harness variables. Controller secrets are
        # never copied to this sandbox environment.
        self.env_overrides = dict(extra_env or {})
        return execute(self._argv(argv, cwd), cwd or self.root, clean_env(self.root),
                       timeout, output_limit, log)

    def preflight(self):
        self.env_overrides = {}
        result = execute(self._argv(["/usr/bin/true"], self.root), self.root, clean_env(self.root),
                         timeout=10, output_limit=2000)
        if result.returncode:
            raise RuntimeError(f"Linux sandbox could not be applied (exit {result.returncode}): {result.output}")
        linker = self.run(["/usr/bin/cc", "--version"], timeout=10, output_limit=2000)
        if linker.returncode:
            raise RuntimeError(f"Linux sandbox cannot access the C linker: {linker.output}")
        marker = self.root / (".portlab-sandbox-write-" + os.urandom(8).hex())
        probe = self.run([str(ROOT / ".venv/bin/python"), "-c",
            "import pathlib,sys\np=pathlib.Path(sys.argv[1])\n"
            "try:\n p.write_text('escape')\n"
            "except OSError: pass\n"
            "else: raise AssertionError('read-only task files are writable')\n"
            "assert not pathlib.Path('/run/portlab').exists()\n", str(marker)])
        if probe.returncode != 0:
            raise RuntimeError("Linux sandbox preflight could not prove file and credential isolation")
        if marker.exists():
            marker.unlink()
        probe = self.run([str(ROOT / ".venv/bin/python"), "-c",
            "import errno,os,socket\n"
            "assert 'DEEPSEEK_API_KEY' not in os.environ\n"
            "s=socket.socket(); s.settimeout(1)\n"
            "try:\n s.connect(('1.1.1.1',53))\n"
            "except OSError as e:\n assert e.errno in (errno.EPERM, errno.ENETUNREACH)\n"
            "else:\n raise AssertionError('network reachable')"])
        if probe.returncode != 0:
            raise RuntimeError("Linux sandbox preflight could not prove network isolation")


def sandbox_for(root: Path, readable: list[Path], writable_files: list[Path], scratch: Path):
    if platform.system() == "Darwin":
        return MacSandbox(root, readable, writable_files, scratch)
    if platform.system() == "Linux":
        return LinuxSandbox(root, readable, writable_files, scratch)
    raise RuntimeError(f"unsupported sandbox platform: {platform.system()}")


class Checks:
    """The allowlist is command IDs and exact templates, not command prefixes."""
    def __init__(self, root, sandbox, mapped_tests, timeout=300, output_chars=24000):
        self.root, self.sandbox = Path(root), sandbox
        self.mapped = set(mapped_tests)
        self.timeout, self.output_chars = timeout, output_chars
        self.release = False

    def run(self, command_id, selector=None):
        cargo = str(ROOT / ".toolchain/cargo/bin/cargo")
        python = str(ROOT / ".venv/bin/python")
        extra = {}
        if command_id in {"check", "clippy"}:
            if selector is not None:
                raise ValueError("this command has no selector")
            argv = [cargo, "check" if command_id == "check" else "clippy", "--manifest-path", "rust/Cargo.toml", "--locked", "--offline", "--message-format=json"]
            if command_id == "clippy":
                argv += ["--", "-D", "warnings"]
        elif command_id == "build":
            if selector is not None:
                raise ValueError("this command has no selector")
            # Installing wheels into a shared interpreter would cross task
            # boundaries. Build then extract the extension into this worktree.
            argv = [str(ROOT / ".venv/bin/maturin"), "build", "--locked", "--offline", "--out", str(self.sandbox.scratch / "wheels")]
            if self.release:
                argv.append("--release")
        elif command_id == "mapped_tests":
            chosen = sorted(self.mapped) if selector is None else [selector]
            if not chosen or any(s not in self.mapped for s in chosen):
                raise ValueError("selector is not a mapped test file")
            argv = [python, "-m", "pytest", "--import-mode=importlib", "-c", str(self.root / "pyproject.toml"), "-q", "-p", "hypothesis.extra.pytestplugin",
                    "-o", f"cache_dir={self.sandbox.scratch / 'pytest_cache'}", *chosen]
            extra["PYTHONPATH"] = f"{self.root / 'work'}:{ROOT}"
        else:
            raise ValueError("unknown command ID")
        result = self.sandbox.run(argv, timeout=self.timeout, output_limit=self.output_chars,
                                  log=self.root / "runs/controller" / f"{command_id}.log", extra_env=extra)
        payload = asdict(result)
        if command_id in {"check", "clippy"}:
            grouped = {}
            for line in result.output.splitlines():
                try:
                    message = json.loads(line)
                except ValueError:
                    continue
                if message.get("reason") == "compiler-message":
                    detail = message["message"]
                    primary = next((s["file_name"] for s in detail.get("spans", []) if s.get("is_primary")), "crate")
                    grouped.setdefault(primary, []).append(detail.get("rendered", detail["message"]))
            payload["diagnostics"] = grouped
        if command_id == "build" and result.returncode == 0:
            self.install_extension()
        return payload

    def install_extension(self):
        import zipfile
        wheels = sorted((self.sandbox.scratch / "wheels").glob("*.whl"))
        if not wheels:
            raise RuntimeError("build produced no wheel")
        with zipfile.ZipFile(wheels[-1]) as wheel:
            names = [n for n in wheel.namelist() if n.startswith("netaddr/_netaddr_rs") and n.endswith(".so") and "/" not in n.removeprefix("netaddr/")]
            if len(names) != 1:
                raise RuntimeError("wheel must contain exactly one expected extension")
            destination = self.root / "work" / names[0]
            if destination.is_symlink():
                raise PermissionError("extension destination is a symlink")
            destination.write_bytes(wheel.read(names[0]))
