"""Offline native-crate catalog owned by the controller.

Workers name exact catalog entries. The controller edits the manifest and lock.
A name outside the catalog, or a crate missing from the image cache, is a
capability limitation rather than a download.
"""
from __future__ import annotations

import hashlib
import re
from pathlib import Path


CATALOG_SCHEMA = "native-catalog-v1"
CATALOG = {
    "memchr": {"version": "2.7.4", "description": "byte search"},
    "aho-corasick": {"version": "1.1.3", "description": "multi-pattern search"},
    "regex": {"version": "1.11.1", "description": "regular expressions"},
}
_NAME = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_DEPENDENCY = re.compile(r'(?m)^(?P<name>[A-Za-z0-9_-]+)\s*=\s*"[^"]*"\s*$')


def catalog_entries():
    return {name: {"name": name, **row} for name, row in sorted(CATALOG.items())}


def resolve_requests(names, *, cache_root=None):
    """Return granted entries and capability limitations. Never fetches."""
    granted, limitations = [], []
    for name in names or []:
        if not isinstance(name, str) or not _NAME.fullmatch(name) or name not in CATALOG:
            limitations.append({"crate": name, "code": "catalog-miss",
                                "reason": "crate is not in the controller catalog"})
            continue
        version = CATALOG[name]["version"]
        if cache_root is not None and not _cached(Path(cache_root), name, version):
            limitations.append({"crate": name, "version": version, "code": "cache-miss",
                                "reason": "crate is not packaged in the offline toolchain image"})
            continue
        granted.append({"name": name, "version": version})
    return {"schema": CATALOG_SCHEMA, "granted": granted, "limitations": limitations}


def _cached(root, name, version):
    needle = f"{name}-{version}"
    if not root.exists():
        return False
    for path in root.rglob(needle):
        if path.is_dir() and not path.is_symlink():
            return True
    stamp = root / "VENDOR_STAMP"
    if stamp.is_file() and not stamp.is_symlink() and needle in stamp.read_text():
        return True
    return False


def render_manifest(text, granted):
    """Insert exact catalog versions into a Cargo manifest's dependencies."""
    if "[dependencies]" not in text:
        raise ValueError("native manifest has no dependencies table")
    lines = text.splitlines()
    start = lines.index("[dependencies]") + 1
    end = start
    while end < len(lines) and not lines[end].startswith("["):
        end += 1
    body = lines[start:end]
    present = {match.group("name") for line in body if (match := _DEPENDENCY.match(line.strip()))}
    for entry in granted:
        declaration = f'{entry["name"]} = "={entry["version"]}"'
        if entry["name"] in present:
            body = [declaration if line.strip().startswith(entry["name"] + " ") or
                    line.strip().startswith(entry["name"] + "=") else line for line in body]
        else:
            body.append(declaration)
    return "\n".join([*lines[:start], *body, *lines[end:]]) + ("\n" if text.endswith("\n") else "")


def lock_fingerprint(path):
    file_path = Path(path)
    if file_path.is_symlink() or not file_path.is_file():
        raise ValueError("dependency lock is missing")
    return hashlib.sha256(file_path.read_bytes()).hexdigest()
