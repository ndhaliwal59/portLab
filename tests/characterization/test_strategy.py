"""Extra edge cases live outside the immutable upstream test suite."""
import pytest
from netaddr import strategy as s


@pytest.mark.parametrize("value,width,count", [(0, 8, 4), (2**128-1, 16, 8), (255, 8, 1), (0, 0, 0)])
def test_integer_words_roundtrip(value, width, count):
    words = s.int_to_words(value, width, count)
    assert type(words) is tuple
    assert s.words_to_int(words, width, count) == value


@pytest.mark.parametrize("value", [-1, 256, 2**256])
def test_word_bounds(value):
    with pytest.raises(IndexError, match="integer out of bounds"):
        s.int_to_words(value, 8, 1)


def test_generic_python_numeric_behavior():
    assert s.valid_words([True, 2.5], 8, 2) is True
    assert s.int_to_words(True, 8, 1) == (1,)
    with pytest.raises(IndexError):
        s.int_to_words(0, 8, -1)
    with pytest.raises(TypeError):
        s.valid_words(iter([1]), 8, 1)
    with pytest.raises(TypeError):
        s.int_to_words(1.0, 8, 1)


def test_binary_quirks():
    assert s.valid_bin("0b0b1", 1)
    assert s.bin_to_int("0b0b1", 1) == 1
    assert s.int_to_bin(-1, 2) == "-0b1"
    assert s.valid_bits(" 1", 2)
    assert not s.valid_bits(b"01", 2)
    with pytest.raises(ValueError, match="word separator"):
        s.int_to_bits(1, 8, 1, 42)
