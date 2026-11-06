# sqlparse 0.6.0 — `find_delimited_spans` pilot notes

Status: one live DeepSeek Flash pilot run was accepted on 2026-11-05
(`40eacf9063fc`). The harness acceptance gate passed and an independent review
approved the result. This is evidence about this single function and benchmark
set, not about a broader SQLParse port or model quality generally.

## What was ported

`sqlparse.keywords.find_delimited_spans(text)` — the ASCII dollar-quoted /
multiline-comment span prepass from sqlparse 0.6.0 (GHSA-prg7-hcfm-mfcr fix).

* `candidate/sqlparse/keywords.py` — the upstream module with
  `find_delimited_spans` split into:
  * `_find_delimited_spans_python(text)` — the *unmodified* upstream body, the
    oracle for every input.
  * `find_delimited_spans(text)` — dispatches plain ASCII `str` objects to the
    Rust extension and everything else (non-ASCII, `str` subclasses, non-`str`
    objects, extension missing/unloadable) to the reference. Any exception
    raised by the extension also falls back to the reference.
* `native/src/lib.rs` — PyO3 (`_sqlparse_rs`) single-pass scanner that mirrors
  the five upstream `re.finditer` passes on ASCII input.
* `test_native.py` — differential tests against the Python oracle.

## Design

* **Object shapes are preserved.** The extension returns plain tuples — no
  Python containers of its own — and the shim builds the real
  `sqlparse.keywords.DelimitedSpans` with the reference's own `openers` `dict`
  and `_closers` `defaultdict(lambda: ([], []))`. `tokens.Literal`,
  `tokens.Comment.Multiline` and `tokens.Comment.Multiline.Hint` are the live
  `sqlparse.tokens` objects, so identity comparisons downstream keep working.
* **`_NO_SPANS` identity.** Input with neither `$` nor `/*` returns the shared
  `_NO_SPANS` singleton (the extension reports a `no_spans` marker for it).
  The candidate also maps an empty-shapes result to `_NO_SPANS`; with an empty
  opener map and an empty closer map that is observationally equivalent for
  the only case in which the reference would return the singleton.
* **Pass order is preserved.** Dollar openers first (pass 1), then `/*+` hints
  (pass 2), then plain `/*` (pass 3), then the `/*` closer bucket (pass 4,
  created whenever `/*` occurs) and its `*/` closers (pass 5). Python `dict`
  insertion order and `defaultdict` first-access order are therefore matched,
  which is observable through `.openers` and `._closers`.
* **Bucket-key invariant.** An opener's `tag` must equal a `_closers` key
  because `DelimitedSpans.resolve` does `self._closers[tag]`. For dollar
  literals the key is the delimiter `$tag$`; for comments it is the constant
  `_COMMENT_TAG` = `'/*'`, *not* the matched `/*+` of a hint. The Rust scan
  slices exactly those two bytes off a comment opener.
* **Overlapping delimiters.** `_DOLLAR_QUOTE_DELIM` is wrapped in a zero-width
  lookahead, so `re.finditer` reports a match at **every** offset where the
  lookahead succeeds. `$$$$` therefore yields three delimiters — `[0,2)`,
  `[1,3)`, `[2,4)` — i.e. starts 0, 1 and 2, not two. The scan advances one
  byte after each `$` to reproduce that, and only offset 0 becomes an opener
  (`_DOLLAR_QUOTE_OPENER_OK` rejects a `$` preceded by `[A-Za-z0-9_"$]`).
  The Rust unit test `overlapping_dollars`, the module doc comment and
  `test_native.py::test_overlapping_delimiters_are_all_reported` now all state
  the same three-position result; they disagreed in an earlier revision of
  this pilot and were reconciled.
* **Non-ASCII stays in Python.** The Rust entry point bails out (`None`) for
  anything that is not exactly `str`, or whose text is not ASCII, so the
  `re.UNICODE` semantics of `[_A-ZÀ-Ü]\w*` remain the reference's business.

## Verification

Named checks, all green after the fix described below:

| check | result |
| --- | --- |
| `cargo check --locked --offline` | pass |
| `cargo clippy -- -D warnings` | pass |
| extension wheel build | pass |
| `pytest pilots/sqlparse/test_native.py` | 1175 passed |
| `pytest pilots/sqlparse/reference/tests` (full upstream suite) | 506 passed, 2 xfailed, 1 xpassed |
| release benchmark and provenance | pass |

The Rust `#[cfg(test)]` module was not run: no `cargo test` template exists in
this harness. The differential Python test exercises the compiled extension,
but it does not execute the Rust-only unit tests.

Differential coverage: fixed ASCII edge cases plus 1000 deterministic
randomised ASCII strings (seeded `random.Random(983174)`, alphabet
`abcXYZ012_$*/+ -'"\n`) compared field-by-field against
`_find_delimited_spans_python`, and explicit non-ASCII cases.

## Timing

Measured with the fixed release benchmark template; warm imports, build time
excluded. The accepted run's raw samples are retained in
`.tasks/40eacf9063fc/runs/bundle/sqlparse-benchmark.json` (candidate / reference,
median seconds per op):

| workload | candidate | reference | speedup |
| --- | --- | --- | --- |
| `find_plain_256k` | 0.000181 | 0.000228 | 1.26× |
| `find_comment_dense_256k` | 0.005075 | 0.006616 | 1.30× |
| `find_dollar_dense_256k` | 0.003853 | 0.011432 | 2.97× |
| `parse_dollar_100` | 0.015536 | 0.018101 | 1.17× |
| `parse_dollar_1000` | 0.162917 | 0.159426 | 0.98× |
| `parse_comment_1000` | 0.256101 | 0.251197 | 0.98× |
| `parse_ordinary_1000` | 0.655608 | 0.650605 | 0.99× |
| `parse_complex_100` | 0.237622 | 0.263816 | 1.11× |
| `tokenize_ordinary_256k` | 0.911513 | 0.856421 | 0.94× |

The isolated prepass is 1.26×–2.97× faster in this run, but end-to-end
`parse()` / `tokenize()` results range from 0.94× to 1.17×, with several cases
slightly slower. The isolated helper win is **not** evidence of a reliable
end-to-end gain, and on its own does not justify a wider port.

## Fixes applied

* `native/src/lib.rs` — `overlapping_dollars` asserted starts `vec![0, 2]` /
  ends `vec![2, 4]` for `$$$$`, i.e. two *non-overlapping* delimiters, which is
  the opposite of what the zero-width lookahead produces. Corrected to starts
  `vec![0, 1, 2]`, ends `vec![2, 3, 4]`, matching the oracle and
  `test_native.py`. The module-level `//!` bullet that described `$$$$` as
  “`[0, 2)` and `[2, 4)`” was corrected the same way, and the in-scan comment
  now names all three offsets. A further small test,
  `single_dollar_delimiter_reports_one_span`, pins the ordinary
  `SELECT $$x$$` case so the mirror of the Python test is obvious.
* `notes.md` — this section; the worked example now agrees with the Rust doc
  (three positions: 0, 1, 2).
* `candidate/sqlparse/keywords.py` and `test_native.py` needed no change: the
  scanner and the shim were already correct, and the Python differential test
  already asserted the three-position behaviour.

## Limitations

* Only the span prepass is ported. The regex lexer, grouping and formatting
  remain pure Python and dominate `parse()`/`tokenize()` time, which is why the
  end-to-end numbers are flat.
* The extension is optional by construction: `SQLPARSE_DISABLE_NATIVE=1`, a
  missing wheel, a non-ASCII input or a `str` subclass all take the reference
  path. Behaviour is therefore never worse than upstream, but the fast path is
  simply not taken in those cases.
* The Rust unit tests are not gated by any harness command; a CI job that runs
  `cargo test` on this crate would be a useful addition.
