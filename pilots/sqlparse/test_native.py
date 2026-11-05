"""Differential tests for the native ASCII fast path of
``sqlparse.keywords.find_delimited_spans``.

Every case is checked against ``_find_delimited_spans_python``, the
unmodified sqlparse 0.6.0 algorithm, which stays the oracle. The native
scan may only ever *skip* work, never change an observable result.
"""

import random
import time

import pytest

import sqlparse.lexer
from sqlparse import tokens
from sqlparse.keywords import (
    _NO_SPANS,
    _sqlparse_rs,
    _find_delimited_spans_python,
    DelimitedSpans,
    find_delimited_spans,
)


def _fields(spans):
    """Observable shape of a DelimitedSpans, insertion order included.

    ``dict`` equality ignores insertion order, which is observable in this
    API (``resolve`` does not care, but callers that iterate ``openers``
    and ``_closers`` do), so both maps are materialised as lists.
    """
    openers = list(spans.openers.items())
    closers = [(tag, list(starts), list(ends))
               for tag, (starts, ends) in spans._closers.items()]
    return openers, closers


def _assert_matches_reference(text):
    actual = find_delimited_spans(text)
    expected = _find_delimited_spans_python(text)
    assert isinstance(actual, DelimitedSpans)
    assert _fields(actual) == _fields(expected), repr(text)
    # Token types must be the live `sqlparse.tokens` objects, not copies,
    # because the lexer compares them with `is` / `in`.
    for pos, (end, tag, ttype) in actual.openers.items():
        assert ttype is expected.openers[pos][2], repr(text)
        assert (end, tag) == expected.openers[pos][:2], repr(text)
    return actual


# --------------------------------------------------------------------------
# Fixed edge cases
# --------------------------------------------------------------------------

ASCII_EDGE_CASES = [
    "",
    "select 1",
    "*/ unmatched closer",
    "/* unclosed",
    "/*+ hint only */",
    "$$$$",
    "$$$$$",
    "$tag$payload$tag$",
    "$_1$x$_1$",
    "$1$x$1$",
    "x$tag$not-an-opener$tag$",
    '"$tag$inside identifier$tag$"',
    "$$/****/$$",
    "/* a *//* b */",
    "/* a *//*+ b */",
    "/*/*+ overlapping opener */",
    "$tag$x$tag$",
    "SELECT $x$x$ /* first */ $y$y$ /*+ hint */",
    "SELECT '$tag$ not a real literal' /* real */",
    "CREATE FUNCTION f() RETURNS int AS $$ SELECT 1; $$ LANGUAGE sql;",
    "UPDATE SET foo =$$bar;SELECT bar$$",
    "a$b$c$b$",
    "$$a$$$$\u0000$$",
]


@pytest.mark.parametrize("text", ASCII_EDGE_CASES)
def test_ascii_edge_cases_match_reference(text):
    _assert_matches_reference(text)


def test_no_spans_singleton_is_preserved():
    """Text with no delimiter candidate must return the shared singleton."""
    for text in ["", "select 1", "*/ unmatched closer", "no delimiters"]:
        assert find_delimited_spans(text) is _NO_SPANS


def test_empty_maps_use_reference_container_types():
    from collections import defaultdict

    spans = find_delimited_spans("/* unclosed")
    assert isinstance(spans, DelimitedSpans)
    assert isinstance(spans._closers, defaultdict)
    # `/*` occurs, so the bucket exists even with no closers.
    assert spans._closers['/*'] == ([], [])


def test_resolve_pairs_lazily_and_reports_missing_closers():
    spans = find_delimited_spans("$$a$$ $b$ unclosed")
    assert spans.resolve(0) == (5, tokens.Literal)
    assert spans.resolve(6) is None  # `$b$` never closes
    assert find_delimited_spans("/* unclosed").resolve(0) is None


def test_overlapping_delimiters_are_all_reported():
    """The `(?=...)` lookahead makes `$` pairs overlap.

    `$$$$` scans as three overlapping delimiters at 0, 1 and 2 -- this is
    exactly why a non-overlapping scan is not a valid implementation.
    """
    spans = _assert_matches_reference("$$$$")
    assert spans._closers['$$'] == ([0, 1, 2], [2, 3, 4])
    # Only offset 0 is a valid opener position (1 and 2 follow a `$`).
    assert list(spans.openers) == [0]
    # `resolve` takes the first closer starting at or after the opener end
    # (2), i.e. the delimiter at offset 2 ending at 4.
    assert spans.resolve(0) == (4, tokens.Literal)


# --------------------------------------------------------------------------
# Shape invariants the reference satisfies and the port must keep
# --------------------------------------------------------------------------

SHAPE_SAMPLES = ASCII_EDGE_CASES + [
    "/*+ hint *//* plain */",
    "x$$y$$$t$z$t$/*c*/",
    "$a$$b$$c$",
    "/*/*/ */",
    "SELECT 1; -- trailing\n$$x$$",
]

# Shapes that must produce at least one `/*+` hint opener, so the
# hint-specific assertions below cannot pass vacuously.
HINT_SHAPES = [
    "/*+ hint only */",
    "/* a *//*+ b */",
    "/*/*+ overlapping opener */",
    "SELECT $x$x$ /* first */ $y$y$ /*+ hint */",
    "/*+ hint *//* plain */",
]


@pytest.mark.parametrize("text", SHAPE_SAMPLES)
def test_every_opener_tag_keys_a_closer_bucket(text):
    """`DelimitedSpans.resolve` indexes `_closers` with the opener's tag.

    That only works if every opener tag is a key of the closer mapping, so
    the invariant is asserted here instead of being assumed. It is also
    what makes the native scan's choice to slice `/*` off a `/*+` hint
    opener (rather than reporting the matched `/*+`) correct.
    """
    spans = find_delimited_spans(text)
    for pos, (_end, tag, _ttype) in spans.openers.items():
        assert tag in spans._closers, (
            f"opener at {pos} in {text!r} uses tag {tag!r} "
            f"which is not a closer bucket key {list(spans._closers)!r}"
        )
        # And resolving must not raise.
        spans.resolve(pos)


@pytest.mark.parametrize("text", SHAPE_SAMPLES)
def test_hint_openers_key_the_shared_comment_bucket(text):
    """A `/*+` hint opener stores `/*`, never `/*+`, as its tag."""
    spans = find_delimited_spans(text)
    for pos, opener in spans.openers.items():
        if opener[2] is tokens.Comment.Multiline.Hint:
            assert opener[1] == '/*', text
            assert opener[1] in spans._closers, text
            assert text.startswith('/*+', pos), text


@pytest.mark.parametrize("text", HINT_SHAPES)
def test_hint_opener_assertions_are_not_vacuous(text):
    """These shapes really do contain a hint opener on the fast path."""
    spans = _assert_matches_reference(text)
    hints = [
        pos for pos, opener in spans.openers.items()
        if opener[2] is tokens.Comment.Multiline.Hint
    ]
    assert hints, text
    # The opener's tag must be the shared constant, and the matched text
    # is three characters long even though the tag is only two.
    for pos in hints:
        end, tag, _ttype = spans.openers[pos]
        assert tag == '/*'
        assert end == pos + 3
        assert spans.resolve(pos) is not None or '/*' in spans._closers


@pytest.mark.parametrize("text", SHAPE_SAMPLES)
def test_closer_lists_are_ascending(text):
    spans = find_delimited_spans(text)
    for tag, (starts, ends) in spans._closers.items():
        assert starts == sorted(starts), (text, tag)
        assert ends == sorted(ends), (text, tag)
        assert len(starts) == len(ends), (text, tag)


# --------------------------------------------------------------------------
# ASCII fast path is actually exercised
# --------------------------------------------------------------------------

def test_native_extension_is_loaded():
    """The fast path must be active, otherwise these tests prove nothing."""
    assert _sqlparse_rs is not None, (
        "the native extension is not loaded; build it with maturin"
    )


def test_native_declines_non_ascii_input():
    """Non-ASCII must be declined by the extension, not mangled by it.

    The extension slices its input by byte offset, which is only valid for
    ASCII; a decline keeps the Python `re.UNICODE` oracle authoritative.
    """
    module = _sqlparse_rs.module
    for text in ["$é$literal$é$", "İ$tag$x$tag$", "/* комментарий */",
                 "SELECT café, '☃'"]:
        assert module.find_delimited_spans(text) is None, text


def test_native_reports_no_spans_sentinel():
    module = _sqlparse_rs.module
    assert module.find_delimited_spans("select 1") == ('no_spans',)


def test_native_declines_non_str_and_str_subclasses():
    module = _sqlparse_rs.module
    assert module.find_delimited_spans(b"select $$x$$") is None
    assert module.find_delimited_spans(42) is None

    class MyStr(str):
        pass

    assert module.find_delimited_spans(MyStr("select $$x$$")) is None
    # The public wrapper still returns the reference answer for both.
    _assert_matches_reference(b"select $$x$$".decode())
    assert find_delimited_spans(MyStr("select $$x$$")).openers


def test_ascii_fast_path_agrees_with_reference_for_every_prefix():
    """Every prefix of a delimiter-dense string, fast path vs. oracle."""
    text = "/*+ h */ $$a$$ $t$b$t$ */ /* c */ $$$$"
    for i in range(len(text) + 1):
        _assert_matches_reference(text[:i])


# --------------------------------------------------------------------------
# Deterministic randomized differential testing
# --------------------------------------------------------------------------

_RNG_SEED = 983174
_ALPHABET = "abcXYZ012_$*/+ -'\"\n\t\\[]"


def _random_cases(count, alphabet=_ALPHABET, seed=_RNG_SEED):
    rng = random.Random(seed)
    return [
        "".join(rng.choice(alphabet) for _ in range(rng.randrange(1, 512)))
        for _ in range(count)
    ]


@pytest.mark.parametrize("text", _random_cases(1000))
def test_randomized_ascii_matches_reference(text):
    _assert_matches_reference(text)


@pytest.mark.parametrize(
    "text",
    [
        "".join(
            random.Random(seed).choice("$*/+ ab_")
            for _ in range(300)
        )
        for seed in range(40)
    ],
)
def test_randomized_delimiter_dense_matches_reference(text):
    """Delimiter-only alphabet maximises overlapping openers."""
    _assert_matches_reference(text)


def test_adversarial_unclosed_openers_are_linear():
    """The GHSA-prg7-hcfm-mfcr shape must not blow up on the fast path.

    Many openers that never find a partner used to re-scan the remaining
    text per position. Both sides must agree and the scan must terminate
    promptly; the whole point is that it stays linear.
    """
    units = 4000
    # `$$` never re-forms inside the digits, and `/*` never forms `*/`
    # inside the letters, so nothing ever closes.
    text = "$$12345678" * units + "/*abcdefgh" * units
    started = time.perf_counter()
    spans = _assert_matches_reference(text)
    elapsed = time.perf_counter() - started
    assert len(spans.openers) >= units
    assert elapsed < 2.0, elapsed


# --------------------------------------------------------------------------
# Non-ASCII must use the reference path and stay exact
# --------------------------------------------------------------------------

NON_ASCII_CASES = [
    "SELECT café, '☃'",
    "$é$literal$é$",
    "İ$tag$x$tag$",
    "/* комментарий */",
    "/* коммент */ /*+ hint */",
    "日本語 $tag$ 本文 $tag$",
    "µ$µ$x$µ$",
    "$$ünïcödé$$",
    "ᛗ$a$b$a$",
]


@pytest.mark.parametrize("text", NON_ASCII_CASES)
def test_non_ascii_uses_reference_semantics(text):
    assert not text.isascii(), text
    _assert_matches_reference(text)


# --------------------------------------------------------------------------
# Integration: the lexer consumes the spans and must still round-trip
# --------------------------------------------------------------------------

def test_lexer_token_stream_agrees_on_dollar_and_comment_spans():
    samples = [
        "CREATE FUNCTION f() RETURNS int AS $$ SELECT 1; $$ LANGUAGE sql;",
        "SELECT /* a */ 1 /*+ hint */",
        "UPDATE SET foo =$$bar;SELECT bar$$",
        "UPDATE SET foo TO$$bar;SELECT bar$$",
        "/* unclosed $x$ literal",
        "SELECT 'x' /* c */ , $$y$$",
        "SELECT 1",
    ]
    for text in samples:
        _assert_matches_reference(text)
        # The lexer consumes `find_delimited_spans`; the resulting token
        # stream must still flatten back to the original text.
        assert "".join(
            value for _, value in sqlparse.lexer.tokenize(text)
        ) == text, text


def test_lexer_round_trips_random_delimiter_input():
    for text in _random_cases(50, alphabet="a$*/+ '\n"):
        tokens_out = list(sqlparse.lexer.tokenize(text))
        assert "".join(value for _, value in tokens_out) == text, text


def test_dollar_literal_is_a_single_token():
    tokenized = list(sqlparse.lexer.tokenize("SELECT $$body; body$$"))
    literals = [value for ttype, value in tokenized
                if ttype in tokens.Literal]
    assert "$$body; body$$" in literals


def test_multiline_comment_is_a_single_token():
    tokenized = list(sqlparse.lexer.tokenize("SELECT /* a; b */ 1"))
    comments = [value for ttype, value in tokenized
                if ttype in tokens.Comment.Multiline]
    assert "/* a; b */" in comments
