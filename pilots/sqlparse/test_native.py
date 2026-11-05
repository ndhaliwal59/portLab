import random

from sqlparse.keywords import _find_delimited_spans_python, find_delimited_spans


def _fields(spans):
    # Dict equality ignores insertion order, which is observable in this API.
    openers = list(spans.openers.items())
    closers = [(tag, list(starts), list(ends))
               for tag, (starts, ends) in spans._closers.items()]
    return openers, closers


def test_adversarial_ascii_spans_match_python():
    cases = [
        "",
        "$$$$",
        "$$$$$",
        "$tag$payload$tag$",
        "x$tag$not-an-opener$tag$",
        '"$tag$inside identifier$tag$"',
        "/* ordinary */ /*+ hint */",
        "SELECT $x$x$ /* first */ $y$y$ /*+ hint */",
        "/*/*+ overlapping opener */",
        "/* unclosed",
        "*/ unmatched closer",
        "$$/****/$$",
        "SELECT '$tag$ not a real literal' /* real */",
    ]
    rng = random.Random(983174)
    alphabet = "abcXYZ012_$*/+ -'\"\n"
    cases.extend(
        "".join(rng.choice(alphabet) for _ in range(rng.randrange(1, 512)))
        for _ in range(1000)
    )
    for text in cases:
        assert _fields(find_delimited_spans(text)) == _fields(
            _find_delimited_spans_python(text)
        ), repr(text)


def test_non_ascii_uses_reference_semantics():
    cases = ["SELECT café, '☃'", "$é$literal$é$", "İ$tag$x$tag$", "/* комментарий */"]
    for text in cases:
        assert _fields(find_delimited_spans(text)) == _fields(
            _find_delimited_spans_python(text)
        )
