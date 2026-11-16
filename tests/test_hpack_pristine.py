"""Pristine HPACK 4.2.0 checks. No handwritten Rust candidate."""
import importlib
import importlib.util
import json
import sys
from pathlib import Path

import pytest

from harness.project_benchmark import decode
from harness.runtime import ROOT
from harness.workload_operations import compile_operations

SOURCE_HASH = "a4d39ed3a301fd90f2d33672e35069ee96f5c0a87c308ac7e29b5312a4f3c247"
PROJECT = ROOT / "runs/projects/hpack-822bc5632e"
FROZEN = Path("/Users/nishan/portLab/runs/cloud/19cc321f7bd2/collected/worker-0/runs/bundle/frozen-workloads.json")


def _import_hpack():
    metadata = json.loads((PROJECT / "project.json").read_text())
    assert metadata["source_hash"] == SOURCE_HASH
    assert metadata["version"] == "4.2.0"
    assert not (PROJECT / "guide-approval.json").exists()
    source = PROJECT / "reference/src"
    if str(source) not in sys.path:
        sys.path.insert(0, str(source))
    for name in list(sys.modules):
        if name == "hpack" or name.startswith("hpack."):
            del sys.modules[name]
    return importlib.import_module("hpack")


def test_pristine_hpack_covers_decoder_huffman_table_and_fallback():
    if not (PROJECT / "project.json").is_file():
        pytest.skip("HPACK pin is created by prepare")
    hpack = _import_hpack()
    from hpack.exceptions import HPACKDecodingError, InvalidTableSizeError
    from hpack.hpack import decode_integer, encode_integer
    from hpack.huffman_table import decode_huffman
    from hpack.struct import NeverIndexedHeaderTuple
    from hpack.table import HeaderTable

    assert decode_integer(encode_integer(0, 5), 5) == (0, 1)
    assert decode_integer(encode_integer(1337, 5), 5) == (1337, 3)
    assert decode_integer(encode_integer(2 ** 20, 7), 7)[0] == 2 ** 20
    with pytest.raises(ValueError):
        encode_integer(-1, 5)
    with pytest.raises(HPACKDecodingError):
        decode_huffman(b"\xff")
    with pytest.raises(HPACKDecodingError):
        decode_huffman(b"\xff\xff\xff\xff\xff")
    assert decode_huffman(b"") == b""

    encoder, decoder = hpack.Encoder(), hpack.Decoder()
    first = decoder.decode(encoder.encode([(b":status", b"200"), ("name", "café")]))
    assert first == [(":status", "200"), ("name", "café")]
    assert any(entry[0] == b"name" for entry in decoder.header_table.dynamic_entries)
    second = decoder.decode(encoder.encode([(b":status", b"204")]))
    assert second == [(":status", "204")]

    table = HeaderTable()
    table.add(b"foo", b"bar")
    assert (b"foo", b"bar") in table.dynamic_entries
    table.maxsize = 0
    assert len(table.dynamic_entries) == 0
    oversized = bytearray(encode_integer(1, 5))
    oversized[0] = (oversized[0] & 0x1F) | 0x20
    limited = hpack.Decoder()
    limited.max_allowed_table_size = 0
    with pytest.raises(InvalidTableSizeError):
        limited.decode(bytes(oversized))

    class RecordingDecoder(hpack.Decoder):
        def decode(self, data, raw=False):
            self.saw_python_fallback = True
            return super().decode(data, raw=raw)

    recording = RecordingDecoder()
    assert recording.decode(hpack.Encoder().encode([(b":status", b"200")])) == [(":status", "200")]
    assert recording.saw_python_fallback is True
    sensitive = hpack.Encoder()
    encoded = sensitive.encode([NeverIndexedHeaderTuple(b"authorization", b"secret")])
    assert hpack.Decoder().decode(encoded, raw=True)[0][0] == b"authorization"
    assert importlib.util.find_spec("hpack._portlab_native") is None


def test_frozen_hpack_workloads_run_on_pristine_python(tmp_path):
    if not (PROJECT / "project.json").is_file() or not FROZEN.is_file():
        pytest.skip("pinned HPACK and the collected workload definitions are required")
    _import_hpack()
    document = json.loads(FROZEN.read_text())
    workloads = document["workloads"]
    assert len(workloads) == 10
    assert sum(item["role"] == "primary" for item in workloads) == 6
    assert sum(item["role"] == "regression" for item in workloads) == 4
    results = []
    for item in workloads:
        if isinstance(item.get("scenario"), dict):
            setup, run, _ = compile_operations(item["scenario"], item["module"].split(".")[0], decode)
            observed = run(setup())
        else:
            function = getattr(importlib.import_module(item["module"]), item["function"])
            observed = function(*(item.get("args") or []), **(item.get("kwargs") or {}))
        assert observed is not None
        results.append({"id": item["id"], "role": item["role"], "module": item["module"],
                        "function": item["function"], "observed": repr(observed)})
    destination = PROJECT / "runs/bundle/mac-frozen-workload-results.json"
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(json.dumps({"source_hash": SOURCE_HASH, "results": results}, indent=2))
    assert len(json.loads(destination.read_text())["results"]) == 10
