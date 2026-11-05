import pytest
from netaddr.core import AddrFormatError
from netaddr.strategy import eui48 as e


@pytest.mark.parametrize("text", ["", "zz-00-00-00-00-00", "00:01", "00112233445566"])
def test_bad_mac_strings(text):
    assert not e.valid_str(text)
    with pytest.raises(AddrFormatError):
        e.str_to_int(text)


def test_custom_dialect_and_boundaries():
    class Custom(e.mac_unix):
        word_sep = "~"
        word_fmt = "%.2x"
    assert e.int_to_str(1, Custom) == "00~00~00~00~00~01"
    assert e.int_to_str(e.max_int, e.mac_bare) == "FFFFFFFFFFFF"
    assert e.packed_to_int(e.int_to_packed(0)) == 0
    assert e.packed_to_int(e.int_to_packed(e.max_int)) == e.max_int
    assert e.str_to_int("00:01:02") == 65538  # Three 16-bit groups are accepted.
    with pytest.raises(IndexError):
        e.int_to_words(-1)


@pytest.mark.parametrize("value", [None, 1, True, [], b"00-11-22-33-44-55"])
def test_non_string_types(value):
    assert e.valid_str(value) is False


def test_valid_str_typeerror_handler_includes_match_length(monkeypatch):
    class BadLength:
        def __len__(self):
            raise TypeError("length failed")
    class Pattern:
        def findall(self, addr):
            return BadLength()
    monkeypatch.setattr(e, "RE_MAC_FORMATS", [Pattern()])
    assert e.valid_str("anything") is False
    with pytest.raises(TypeError, match="length failed"):
        e.str_to_int("anything")


def test_partial_format_results_release_in_python_list_order(monkeypatch):
    trace = []
    class Token:
        def __init__(self, word):
            self.word = word
        def __del__(self):
            trace.append(self.word)
    class Format:
        def __mod__(self, word):
            return Token(word)
    class Dialect(e.mac_eui48):
        word_fmt = Format()
    def words(*args):
        yield 1
        yield 2
        raise RuntimeError("iterator failed")
    monkeypatch.setattr(e, "int_to_words", words)
    with pytest.raises(RuntimeError, match="iterator failed"):
        e.int_to_str(0, Dialect)
    assert trace == [2, 1]
