"""Test-only wheel-published backend exercising the real PEP 517 frontend."""
import base64
import csv
import hashlib
import importlib.util
import io
import os
from pathlib import Path
import sys
import zipfile

import conflict

assert conflict.value == 1
assert importlib.util.find_spec("anthropic") is None
assert importlib.util.find_spec("pytest") is None
assert not os.environ.get("ANTHROPIC_API_KEY")
assert not os.environ.get("DEEPSEEK_API_KEY")
assert all(not path.endswith("portLab/.venv/bin") for path in os.environ["PATH"].split(os.pathsep))


def get_requires_for_build_wheel(config_settings=None):
    return ["build-helper==1"]


def prepare_metadata_for_build_wheel(metadata_directory, config_settings=None):
    import build_helper
    assert build_helper.value == 1
    folder = Path(metadata_directory) / "demo-1.2.3.dist-info"
    folder.mkdir(exist_ok=True)
    (folder / "METADATA").write_text(Path("fixture-metadata.txt").read_text())
    Path("backend-wrote-only-to-copy.txt").write_text("scratch only\n")
    return folder.name


def build_wheel(wheel_directory, config_settings=None, metadata_directory=None):
    import build_helper
    assert build_helper.value == 1
    info = "demo-1.2.3.dist-info"
    entries = {path.as_posix(): path.read_bytes() for path in Path("demo").rglob("*") if path.is_file()}
    entries[f"{info}/METADATA"] = Path("fixture-metadata.txt").read_bytes()
    entries[f"{info}/WHEEL"] = b"Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n"
    output = io.StringIO()
    writer = csv.writer(output)
    for name, data in entries.items():
        digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).decode().rstrip("=")
        writer.writerow([name, "sha256=" + digest, str(len(data))])
    writer.writerow([f"{info}/RECORD", "", ""])
    entries[f"{info}/RECORD"] = output.getvalue().encode()
    filename = "demo-1.2.3-py3-none-any.whl"
    with zipfile.ZipFile(Path(wheel_directory) / filename, "w") as archive:
        for name, data in entries.items():
            archive.writestr(name, data)
    return filename
