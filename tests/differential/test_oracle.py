import pytest
from harness.differential import Oracle, assert_parity
from harness.runtime import ROOT


def test_native_provenance_and_reference_isolation():
    with Oracle(ROOT / "upstream") as original, Oracle(ROOT / "work") as candidate:
        result = assert_parity(original, candidate, "netaddr.strategy", "int_to_words", [2**128-1, 16, 8])
        assert result["provenance"]["native_loaded"]
        assert "_netaddr_rs" in result["provenance"]["function_module"]


def test_differential_catches_an_incorrect_result():
    class Wrong:
        def call(self, *args, **kwargs):
            return {"outcome": {"value": {"type": "builtins.tuple", "value": []}}, "provenance": {"native_loaded": True}}
    with Oracle(ROOT / "upstream") as original:
        with pytest.raises(AssertionError):
            assert_parity(original, Wrong(), "netaddr.strategy", "int_to_words", [1, 8, 1])
