"""Regression for the canonical bytearray input tag."""
from harness.project_benchmark import decode


def test_bytearray_tag_decodes_its_base64_payload():
    result = decode({"$portlab": "bytearray", "base64": "AA=="})
    assert type(result) is bytearray
    assert result == bytearray(b"\x00")
