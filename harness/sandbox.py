"""Platform-selected execution sandboxes; unavailable isolation always fails closed."""
from __future__ import annotations
import json
import hashlib
import os
from pathlib import Path
import platform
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

    def read(self, name, start_line=1, max_lines=400, start_byte=None):
        path = self.resolve(name)
        if path.is_dir():
            if start_byte not in (None, 0):
                raise ValueError("byte offset does not apply to a directory")
            return {"entries": sorted(p.name for p in path.iterdir() if p.name != ".git")}
        if type(start_line) is not int or start_line < 1 or type(max_lines) is not int or not 1 <= max_lines <= 2000:
            raise ValueError("start_line must be positive and max_lines must be between 1 and 2000")
        if start_byte is not None and (type(start_byte) is not int or start_byte < 0):
            raise ValueError("start_byte must be a non-negative integer")
        try:
            data = path.read_bytes()
        except FileNotFoundError:
            if path not in self.writable:
                raise
            return {"path": path.relative_to(self.root).as_posix(), "exists": False,
                    "new_output": True, "content": "", "next_line": None, "next_byte": None,
                    "detail": "This approved new output has not been created. Save the boundary plan "
                              "with save_progress, then create it with write_file; there is no source to read yet."}
        digest = hashlib.sha256(data).hexdigest()
        total_file_lines = _line_count(data)
        if start_byte is not None:
            return self._read_from_byte(data, start_byte, digest, total_file_lines)
        return self._read_lines(data, start_line, max_lines, digest, total_file_lines)

    def _read_from_byte(self, data, start_byte, digest, total_file_lines):
        if start_byte > len(data):
            raise ValueError("start_byte is past the end of the file")
        if start_byte == len(data):
            return {"content": "", "start_line": total_file_lines or 1, "next_line": None,
                    "start_byte": start_byte, "next_byte": None, "total_lines": total_file_lines,
                    "truncated": False, "sha256": digest}
        chunk = _utf8_prefix(data[start_byte:], self.max_bytes)
        if not chunk:
            raise ValueError("byte read produced an empty page while unread bytes remain")
        next_offset = start_byte + len(chunk)
        truncated = next_offset < len(data)
        return {"content": chunk.decode("utf-8"), "start_line": _line_number_at(data, start_byte),
                "next_line": _line_number_at(data, next_offset) if truncated else None,
                "start_byte": start_byte, "next_byte": next_offset if truncated else None,
                "total_lines": total_file_lines, "truncated": truncated, "sha256": digest}

    def _read_lines(self, data, start_line, max_lines, digest, total_file_lines):
        spans = _line_spans(data)
        if start_line > len(spans):
            return {"content": "", "start_line": start_line, "next_line": None,
                    "start_byte": len(data), "next_byte": None, "total_lines": total_file_lines,
                    "truncated": False, "sha256": digest}
        selected = bytearray()
        next_line = None
        next_byte = None
        for line_number in range(start_line, len(spans) + 1):
            if line_number >= start_line + max_lines:
                next_line = line_number
                next_byte = spans[line_number - 1][0]
                break
            begin, end = spans[line_number - 1]
            piece = data[begin:end]
            if len(selected) + len(piece) > self.max_bytes:
                if selected:
                    next_line = line_number
                    next_byte = begin
                    break
                chunk = _utf8_prefix(piece, self.max_bytes)
                if not chunk:
                    raise ValueError("line read produced an empty page while unread bytes remain")
                selected.extend(chunk)
                consumed = begin + len(chunk)
                if consumed < len(data):
                    next_byte = consumed
                    next_line = line_number if consumed < end else line_number + 1
                break
            selected.extend(piece)
        truncated = next_byte is not None
        if truncated and not selected:
            raise ValueError("line read produced an empty page while unread bytes remain")
        return {"content": bytes(selected).decode("utf-8"), "start_line": start_line,
                "next_line": next_line, "start_byte": spans[start_line - 1][0],
                "next_byte": next_byte, "total_lines": total_file_lines,
                "truncated": truncated, "sha256": digest}

    def write(self, name, content):
        path = self.resolve(name, write=True)
        data = content.encode()
        if len(data) > self.max_bytes:
            raise ValueError("file exceeds write limit")
        with os.fdopen(os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600), "r+b") as target:
            changed = target.read(len(data) + 1) != data
            if changed:
                target.seek(0)
                target.write(data)
                target.truncate()
        return {"path": path.relative_to(self.root).as_posix(), "bytes": len(data),
                "changed": changed, "sha256": hashlib.sha256(data).hexdigest()}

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
        changed = updated != original
        if changed:
            with os.fdopen(os.open(path, os.O_WRONLY | os.O_TRUNC | os.O_NOFOLLOW, 0o600), "wb") as target:
                target.write(data)
        return {"path": path.relative_to(self.root).as_posix(), "bytes": len(data), "replacements": 1,
                "changed": changed, "sha256": hashlib.sha256(data).hexdigest()}


def _line_spans(data):
    spans = []
    start = 0
    for index, byte in enumerate(data):
        if byte == 0x0A:
            spans.append((start, index + 1))
            start = index + 1
    if start < len(data):
        spans.append((start, len(data)))
    return spans


def _line_count(data):
    if not data:
        return 0
    return data.count(b"\n") + (0 if data.endswith(b"\n") else 1)


def _line_number_at(data, offset):
    if offset <= 0:
        return 1
    return data[:offset].count(b"\n") + 1


def _utf8_prefix(data, limit):
    """Return a nonempty valid UTF-8 prefix, advancing at least one code point."""
    if not data:
        return b""
    if limit < 1:
        limit = 1
    end = min(len(data), limit)
    while end > 0 and (data[end - 1] & 0xC0) == 0x80:
        end -= 1
    if end > 0 and data[end - 1] >= 0xC0:
        lead = data[end - 1]
        size = 4 if lead >= 0xF0 else 3 if lead >= 0xE0 else 2
        if end - 1 + size <= min(limit, len(data)):
            end = end - 1 + size
        else:
            end -= 1
    if end <= 0:
        lead = data[0]
        if lead < 0x80:
            size = 1
        elif lead >= 0xF0:
            size = 4
        elif lead >= 0xE0:
            size = 3
        elif lead >= 0xC0:
            size = 2
        else:
            size = 1
        end = min(len(data), size)
    return data[:end]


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
        if registry.is_symlink():
            registry.unlink()
        elif registry.exists():
            shutil.rmtree(registry)
        registry.symlink_to(ROOT / ".toolchain/cargo/registry", target_is_directory=True)
        self.env = clean_env(root)
        # rustup maintains update hashes even for offline Cargo builds. Keep
        # that mutable state inside the task sandbox while reusing the pinned
        # installed toolchain read-only.
        rustup_home = self.scratch / "rustup"
        rustup_home.mkdir(exist_ok=True)
        rustup_home.chmod(0o700)
        installed_rustup = ROOT / ".toolchain/rustup-linux-x86_64"
        settings = installed_rustup / "settings.toml"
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
        developer_env = {**clean_env(), "DEVELOPER_DIR": developer}
        sdk = subprocess.check_output(["/usr/bin/xcrun", "--sdk", "macosx", "--show-sdk-path"], env=developer_env, text=True).strip()
        clang = subprocess.check_output(["/usr/bin/xcrun", "--find", "clang"], env=developer_env, text=True).strip()
        developer_bin = Path(developer) / "usr/bin"
        self.developer_git_dir = developer_bin if (developer_bin / "git").is_file() else None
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
            '(deny process-exec (literal "/usr/bin/git"))',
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
        # The system Git shim can launch the macOS installer. Use the already
        # selected developer tools for build backends that look up Git.
        if self.developer_git_dir:
            env["PATH"] = f"{self.developer_git_dir}:{env['PATH']}"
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
        self.scratch.chmod(0o700)
        self.home = self.scratch / "home"
        self.home.mkdir(exist_ok=True)
        self.home.chmod(0o700)
        cargo_home = self.scratch / "cargo"
        cargo_home.mkdir(exist_ok=True)
        cargo_home.chmod(0o700)
        registry = cargo_home / "registry"
        if registry.is_symlink():
            registry.unlink()
        elif registry.exists():
            shutil.rmtree(registry)
        registry.symlink_to(ROOT / ".toolchain/cargo/registry", target_is_directory=True)
        rustup_home = self.scratch / "rustup"
        rustup_home.mkdir(exist_ok=True)
        rustup_home.chmod(0o700)
        installed_rustup = ROOT / ".toolchain/rustup-linux-x86_64"
        settings = installed_rustup / "settings.toml"
        if settings.is_file():
            shutil.copyfile(settings, rustup_home / "settings.toml")
        for name in ("toolchains", "downloads"):
            target = rustup_home / name
            if target.exists() and not target.is_symlink():
                shutil.rmtree(target)
            if target.is_symlink():
                target.unlink()
            target.symlink_to(installed_rustup / name, target_is_directory=True)
        self.env = clean_env(root)
        self.env.update({"HOME": str(self.home), "TMPDIR": "/tmp",
                         "CARGO_HOME": str(cargo_home), "RUSTUP_HOME": str(rustup_home),
                         "CARGO_TARGET_DIR": str(self.scratch / "target")})
        self.env_overrides = {}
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

    def _argv(self, command, cwd=None, extra_env=None):
        # runtime.execute starts Bubblewrap in its own process group and kills
        # that group on timeout. Do not create a second session here: doing so
        # would let sandbox children outlive the controller's timeout signal.
        argv = [self.bwrap, "--die-with-parent", "--unshare-user",
                "--unshare-pid", "--unshare-net", "--unshare-ipc", "--unshare-uts",
                "--disable-userns", "--cap-drop", "ALL", "--clearenv",
                "--tmpfs", "/tmp", "--dev", "/dev", "--proc", "/proc"]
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
        argv.extend(["--bind", str(self.scratch), str(self.scratch)])
        env = {"PATH": f"{ROOT / '.toolchain/cargo/bin'}:{ROOT / '.venv/bin'}:/usr/local/bin:/usr/bin:/bin",
               "HOME": str(self.home), "TMPDIR": "/tmp", "CARGO_HOME": str(self.scratch / "cargo"),
               "RUSTUP_HOME": str(self.scratch / "rustup"), "VIRTUAL_ENV": str(ROOT / ".venv"),
               "CARGO_TARGET_DIR": str(self.scratch / "target"), "CARGO_NET_OFFLINE": "true",
               "PYTHONDONTWRITEBYTECODE": "1", "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
               "PYO3_PYTHON": str(ROOT / ".venv/bin/python")}
        if self.env.get("PYTHONPATH"):
            env["PYTHONPATH"] = self.env["PYTHONPATH"]
        env.update(self.env_overrides)
        env.update(extra_env or {})
        for name, value in env.items():
            if value is not None:
                argv.extend(["--setenv", name, value])
        argv.extend(["--chdir", str(Path(cwd or self.root).resolve()), "--", *command])
        return argv

    def run(self, argv, cwd=None, timeout=300, output_limit=24000, log=None, extra_env=None):
        # Callers may set only fixed harness variables. Controller secrets are
        # never copied to this sandbox environment.
        return execute(self._argv(argv, cwd, extra_env), cwd or self.root, clean_env(self.root),
                       timeout, output_limit, log)

    def preflight(self):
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
