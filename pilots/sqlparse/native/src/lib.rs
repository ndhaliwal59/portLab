//! ASCII fast path for `sqlparse.keywords.find_delimited_spans`.
//!
//! This module reproduces the sqlparse 0.6.0 span prepass exactly, but only
//! for pure-ASCII `str` objects. Every other input -- non-ASCII text, a
//! `str` subclass that overrides its own methods, a non-`str` object, or an
//! unloadable extension -- is handled by
//! `sqlparse.keywords._find_delimited_spans_python`, which stays the only
//! oracle for the `re.UNICODE` semantics of the upstream patterns.
//!
//! Upstream reference (`vendor/sqlparse-0.6.0`, `sqlparse/keywords.py`):
//!
//! ```text
//! has_dollar = '$' in text
//! has_comment_open = '/*' in text
//! if not has_dollar and not has_comment_open:
//!     return _NO_SPANS
//!
//! openers = {}
//! closers = defaultdict(lambda: ([], []))
//! if has_dollar:
//!     for m in _DOLLAR_QUOTE_DELIM.finditer(text):   # pass 1
//!         ...
//! if has_comment_open:
//!     for m in _COMMENT_HINT_OPEN.finditer(text):    # pass 2
//!         ...
//!     for m in _COMMENT_OPEN.finditer(text):         # pass 3
//!         ...
//!     starts, ends = closers[_COMMENT_TAG]           # pass 4 (bucket)
//!     for m in _COMMENT_CLOSE.finditer(text):        # pass 5
//!         ...
//! return DelimitedSpans(openers, closers)
//! ```
//!
//! Everything those passes observe is collected in one forward scan:
//!
//! * Dollar delimiters `$tag$` at every start offset, overlaps included.
//!   `_DOLLAR_QUOTE_DELIM` is wrapped in a zero-width lookahead, so
//!   `re.finditer` reports a match at *every* offset where the lookahead
//!   succeeds: `$$$$` yields the delimiters `[0, 2)`, `[1, 3)` and
//!   `[2, 4)`, i.e. starts 0, 1 and 2. The scan therefore advances by one
//!   byte after each `$`. On ASCII the `[_\w]` tag grammar under
//!   `re.IGNORECASE` reduces to "empty tag, or `[A-Za-z_]` followed by
//!   `[A-Za-z0-9_]*`".
//! * Each delimiter is also a closer candidate for its own tag; only a
//!   delimiter not preceded by `[A-Za-z0-9_]`, `"` or `$`
//!   (`_DOLLAR_QUOTE_OPENER_OK`) becomes an opener.
//! * `/*+` opens a `Comment.Multiline.Hint`, `/*` not followed by `+`
//!   opens a `Comment.Multiline`; both use the tag `/*`.
//! * `*/` closes the `/*` bucket, which upstream creates unconditionally
//!   whenever `/*` occurs -- even if every `/*` turned out to be a `/*+`.
//!
//! Cost model: upstream runs one `re.finditer` pass per enabled kind over
//! the whole text. Here one pass collects the delimiter positions and
//! replaying them into buckets is linear, so adversarial input with many
//! unclosed openers (the GHSA-prg7-hcfm-mfcr shape) stays O(n) instead of
//! re-scanning the remaining text per opener.
//!
//! Object shapes: this module never materialises Python containers itself.
//! It returns plain tuples -- `(start, end, tag, kind)` for openers and
//! `(tag, closer_starts, closer_ends)` for buckets -- and the shim feeds
//! them to the real `sqlparse.keywords.DelimitedSpans`, so `openers` stays a
//! `dict` in insertion order, `_closers` stays a `defaultdict` whose values
//! are `(list, list)` pairs, and every token type is the live
//! `sqlparse.tokens` object rather than a copy.
//!
//! Bucket keys: the middle element of every opener tuple and the first
//! element of every closer bucket are the *same string value*, and that
//! value is what `DelimitedSpans.resolve` passes to `self._closers[tag]`.
//! For comments it is the constant `/*` (`COMMENT_TAG`), for dollar-quoted
//! literals it is the delimiter text `$tag$` of the opener. Both happen to
//! coincide with the matched text here, but the invariant that matters is
//! key equality, not provenance; `test_native.py` asserts it directly.

use std::collections::HashMap;

use pyo3::exceptions::PyUnicodeDecodeError;
use pyo3::prelude::*;
use pyo3::types::{PyList, PyModule, PyString, PyTuple};

/// Tag used for every multiline comment bucket (upstream `_COMMENT_TAG`).
pub const COMMENT_TAG: &str = "/*";

/// Opener kind tags, mapped by the shim onto live `sqlparse.tokens` objects.
pub const KIND_LITERAL: u8 = 0;
pub const KIND_COMMENT_HINT: u8 = 1;
pub const KIND_COMMENT_MULTILINE: u8 = 2;

/// Sentinel used internally for `*/` events in the merged comment pass.
const KIND_CLOSER: u8 = u8::MAX;

/// `True` when `ch` participates in a `\w` run. Only ever called on ASCII
/// input, where Python's `\w` is exactly `[A-Za-z0-9_]`.
#[inline]
fn is_word(ch: u8) -> bool {
    ch.is_ascii_alphanumeric() || ch == b'_'
}

/// True when `bytes` contains the two-byte sequence `needle`.
#[inline]
fn contains_pair(bytes: &[u8], needle: [u8; 2]) -> bool {
    bytes.windows(2).any(|window| window == needle)
}

/// One opener: `start -> (end, tag, kind)`.
struct Opener {
    /// Offset directly behind the opener delimiter (first tuple member).
    end: usize,
    /// Byte range of the delimiter that keys `_closers`: `$tag$` / `$$` for
    /// a dollar-quoted literal, `/*` for a multiline comment. Always a byte
    /// range of the scanned input, so it can be turned into a Python `str`
    /// by `tag_str` without ever splitting a code point.
    tag: (usize, usize),
    kind: u8,
}

/// `tag -> ([closer start, ...], [closer end, ...])`, both ascending.
#[derive(Default)]
struct CloserBucket<'a> {
    tag: &'a [u8],
    starts: Vec<usize>,
    ends: Vec<usize>,
}

/// Everything the upstream prepass would observe for one input.
struct Scan<'a> {
    /// Opener records in ascending `dict` insertion order.
    openers: Vec<(usize, Opener)>,
    /// Closer buckets in `defaultdict` first-access order.
    closers: Vec<CloserBucket<'a>>,
}

/// Try to match a `$tag$` delimiter starting at `start`; returns the offset
/// behind its closing `$`.
///
/// Mirrors `\$(?:[_A-Za-z]\w*)?\$` under `re.IGNORECASE` on ASCII text.
#[inline]
fn match_dollar_delimiter(bytes: &[u8], start: usize) -> Option<usize> {
    let next = start + 1;
    if next >= bytes.len() {
        return None;
    }
    let first = bytes[next];
    if first == b'$' {
        // `$$`: empty tag.
        return Some(next + 1);
    }
    if !(first.is_ascii_alphabetic() || first == b'_') {
        return None;
    }
    let mut idx = next + 1;
    while idx < bytes.len() && is_word(bytes[idx]) {
        idx += 1;
    }
    if idx < bytes.len() && bytes[idx] == b'$' {
        Some(idx + 1)
    } else {
        None
    }
}

/// `True` when a `$` at `start` may open a literal, i.e. it is not preceded
/// by `[\w"$]` (`_DOLLAR_QUOTE_OPENER_OK`).
#[inline]
fn is_opener_position(bytes: &[u8], start: usize) -> bool {
    if start == 0 {
        return true;
    }
    let prev = bytes[start - 1];
    !(is_word(prev) || prev == b'"' || prev == b'$')
}

/// Append `(start, end)` to the bucket for `tag`, creating the bucket on
/// first access so `defaultdict` first-access order is preserved.
fn push_closer<'a>(
    closers: &mut Vec<CloserBucket<'a>>,
    indices: &mut HashMap<&'a [u8], usize>,
    tag: &'a [u8],
    start: usize,
    end: usize,
) {
    if let Some(&index) = indices.get(tag) {
        let bucket = &mut closers[index];
        bucket.starts.push(start);
        bucket.ends.push(end);
        return;
    }
    let index = closers.len();
    closers.push(CloserBucket {
        tag,
        starts: vec![start],
        ends: vec![end],
    });
    indices.insert(tag, index);
}

/// `closers[_COMMENT_TAG]`: create the bucket if absent and return its index.
fn comment_bucket<'a>(
    closers: &mut Vec<CloserBucket<'a>>,
    indices: &mut HashMap<&'a [u8], usize>,
) -> usize {
    let tag = COMMENT_TAG.as_bytes();
    if let Some(&index) = indices.get(tag) {
        return index;
    }
    let index = closers.len();
    closers.push(CloserBucket {
        tag,
        ..CloserBucket::default()
    });
    indices.insert(tag, index);
    index
}

/// Convert a byte range of the scanned text into a Python `str`.
///
/// The bytes always come from an input that already passed the `is_ascii`
/// guard, so this cannot fail; the checked conversion keeps that a
/// `PyResult` rather than a panic if the guard is ever relaxed, and it also
/// guarantees the range boundaries are never inside a multi-byte sequence.
fn tag_str<'py>(py: Python<'py>, bytes: &[u8]) -> PyResult<Bound<'py, PyString>> {
    let tag = std::str::from_utf8(bytes)
        .map_err(|err| PyUnicodeDecodeError::new_err(err.to_string()))?;
    Ok(PyString::new(py, tag))
}

/// Single-pass port of the upstream `finditer` passes, restricted to ASCII.
///
/// Returns `None` exactly when upstream would return `_NO_SPANS`, i.e. when
/// the text contains neither `$` nor `/*`.
fn scan(bytes: &[u8]) -> Option<Scan<'_>> {
    let len = bytes.len();
    let has_dollar = bytes.contains(&b'$');
    // A comment can only ever open on "/*"; without it "*/" alone can never
    // pair with anything, so this gate covers all three comment passes.
    let has_comment_open = contains_pair(bytes, *b"/*");
    if !has_dollar && !has_comment_open {
        return None;
    }

    // Pass 1 output in ascending start order: `(start, end)` of `$tag$`.
    let mut delimiters: Vec<(usize, usize)> = Vec::new();
    // Merged output of comment passes 2, 3 and 5 in ascending start order.
    // Different regex passes may overlap (`*/` and `/*` can share `/`), so
    // the scan advances one byte after a comment match.
    let mut comments: Vec<(usize, u8, usize)> = Vec::new();

    let mut idx = 0;
    while idx < len {
        match bytes[idx] {
            b'$' => {
                if let Some(end) = match_dollar_delimiter(bytes, idx) {
                    delimiters.push((idx, end));
                }
                // Zero-width lookahead: `re.finditer` reports a match at
                // every position where the lookahead succeeds, so `$$$$`
                // yields starts 0, 1 and 2 (delimiters `[0,2)`, `[1,3)`,
                // `[2,4)`). Advance by exactly one byte to reproduce that.
                idx += 1;
            }
            b'/' if idx + 1 < len && bytes[idx + 1] == b'*' => {
                if idx + 2 < len && bytes[idx + 2] == b'+' {
                    comments.push((idx, KIND_COMMENT_HINT, idx + 3));
                } else {
                    comments.push((idx, KIND_COMMENT_MULTILINE, idx + 2));
                }
                // `_COMMENT_HINT_OPEN` and `_COMMENT_OPEN` are separate
                // passes; a `/` that opens `/*+` may also close a preceding
                // `*/`, so advance one byte.
                idx += 1;
            }
            b'*' if idx + 1 < len && bytes[idx + 1] == b'/' => {
                comments.push((idx, KIND_CLOSER, idx + 2));
                idx += 1;
            }
            _ => idx += 1,
        }
    }

    let mut openers: Vec<(usize, Opener)> =
        Vec::with_capacity(delimiters.len() + comments.len());
    let mut closers: Vec<CloserBucket<'_>> = Vec::new();
    let mut closer_indices: HashMap<&[u8], usize> = HashMap::new();

    // Pass 1 replay.
    for &(start, end) in &delimiters {
        push_closer(
            &mut closers,
            &mut closer_indices,
            &bytes[start..end],
            start,
            end,
        );
        if is_opener_position(bytes, start) {
            openers.push((
                start,
                Opener {
                    end,
                    tag: (start, end),
                    kind: KIND_LITERAL,
                },
            ));
        }
    }

    if has_comment_open {
        // Pass 2 then pass 3, matching Python dict insertion order after all
        // dollar openers have already been inserted above.
        for &(start, kind, end) in &comments {
            if kind == KIND_COMMENT_HINT {
                openers.push((
                    start,
                    Opener {
                        end,
                        // Comments key `_closers` by the literal `/*`
                        // constant, not by `/*+`; only the first two bytes
                        // of a hint opener are part of the bucket key.
                        tag: (start, start + COMMENT_TAG.len()),
                        kind,
                    },
                ));
            }
        }
        for &(start, kind, end) in &comments {
            if kind == KIND_COMMENT_MULTILINE {
                openers.push((
                    start,
                    Opener {
                        end,
                        tag: (start, start + COMMENT_TAG.len()),
                        kind,
                    },
                ));
            }
        }

        // Pass 4 creates the bucket whenever `/*` occurs, even if there are
        // no closers. Pass 5 then appends closers in source order.
        let comment_index = comment_bucket(&mut closers, &mut closer_indices);
        let bucket = &mut closers[comment_index];
        for &(start, kind, end) in &comments {
            if kind == KIND_CLOSER {
                bucket.starts.push(start);
                bucket.ends.push(end);
            }
        }
    }

    Some(Scan { openers, closers })
}

/// Token type path for an opener kind, resolved by the shim onto the live
/// `sqlparse.tokens` objects.
pub fn kind_path(kind: u8) -> &'static str {
    match kind {
        KIND_COMMENT_HINT => "Comment.Multiline.Hint",
        KIND_COMMENT_MULTILINE => "Comment.Multiline",
        _ => "Literal",
    }
}

/// `find_delimited_spans(text)` for ASCII text.
///
/// Returns `None` when the Python reference must handle the input (not a
/// plain `str`, a `str` subclass, or non-ASCII text), `("no_spans",)` when
/// upstream would return the shared `_NO_SPANS` singleton, and
/// `(openers, closers)` otherwise, where
///
/// * `openers` is a list of `(start, end, tag, kind)` tuples in `dict`
///   insertion order, and
/// * `closers` is a list of `(tag, [start, ...], [end, ...])` tuples in
///   `defaultdict` first-access order.
///
/// Every `start`/`end` offset is a code point index, which coincides with
/// the byte index for ASCII input; the shim is responsible for slicing the
/// original `str` with them.
#[pyfunction]
fn find_delimited_spans(py: Python<'_>, text: &Bound<'_, PyAny>) -> PyResult<Py<PyAny>> {
    let Ok(py_text) = text.cast::<PyString>() else {
        return Ok(py.None());
    };
    // A subclass may override `isascii`, `__contains__`, `__str__`, ...; the
    // reference implementation stays the oracle for those.
    if !py_text.get_type().is(py.get_type::<PyString>()) {
        return Ok(py.None());
    }
    let value = py_text.to_str()?;
    if !value.is_ascii() {
        return Ok(py.None());
    }
    let bytes = value.as_bytes();
    let Some(scan) = scan(bytes) else {
        return Ok(PyTuple::new(py, ["no_spans"])?.into_any().unbind());
    };
    let openers = PyList::empty(py);
    for (start, opener) in &scan.openers {
        let (tag_start, tag_end) = opener.tag;
        // Slicing the byte buffer, not the `str`: `tag_str` performs the
        // checked conversion, so a stray boundary yields a `PyErr` rather
        // than a panic.
        openers.append((
            *start,
            opener.end,
            tag_str(py, &bytes[tag_start..tag_end])?,
            opener.kind,
        ))?;
    }
    let closers = PyList::empty(py);
    for bucket in &scan.closers {
        let starts = PyList::new(py, bucket.starts.iter())?;
        let ends = PyList::new(py, bucket.ends.iter())?;
        closers.append((tag_str(py, bucket.tag)?, starts, ends))?;
    }
    Ok(PyTuple::new(py, [openers, closers])?.into_any().unbind())
}

/// Resolve an opener kind byte to its `sqlparse.tokens` dotted path.
#[pyfunction]
fn kind_to_path(py: Python<'_>, kind: u8) -> PyResult<Py<PyAny>> {
    Ok(PyString::new(py, kind_path(kind)).into_any().unbind())
}

#[pymodule]
fn _sqlparse_rs(module: &Bound<'_, PyModule>) -> PyResult<()> {
    module.add("COMMENT_TAG", COMMENT_TAG)?;
    module.add("KIND_LITERAL", KIND_LITERAL)?;
    module.add("KIND_COMMENT_HINT", KIND_COMMENT_HINT)?;
    module.add("KIND_COMMENT_MULTILINE", KIND_COMMENT_MULTILINE)?;
    module.add_function(wrap_pyfunction!(find_delimited_spans, module)?)?;
    module.add_function(wrap_pyfunction!(kind_to_path, module)?)?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    type Fields = (
        Vec<(usize, usize, String, u8)>,
        Vec<(String, Vec<usize>, Vec<usize>)>,
    );

    fn fields(bytes: &[u8]) -> Option<Fields> {
        scan(bytes).map(|scan| {
            let openers = scan
                .openers
                .iter()
                .map(|(start, opener)| {
                    let (a, b) = opener.tag;
                    (
                        *start,
                        opener.end,
                        String::from_utf8(bytes[a..b].to_vec()).unwrap(),
                        opener.kind,
                    )
                })
                .collect();
            let closers = scan
                .closers
                .iter()
                .map(|bucket| {
                    (
                        String::from_utf8(bucket.tag.to_vec()).unwrap(),
                        bucket.starts.clone(),
                        bucket.ends.clone(),
                    )
                })
                .collect();
            (openers, closers)
        })
    }

    #[test]
    fn no_spans() {
        assert!(fields(b"").is_none());
        assert!(fields(b"select 1").is_none());
        assert!(fields(b"*/ unmatched").is_none());
    }

    #[test]
    fn overlapping_dollars() {
        // `_DOLLAR_QUOTE_DELIM` is a zero-width lookahead, so `re.finditer`
        // reports a delimiter at offsets 0, 1 and 2 in `$$$$` (spans
        // `[0,2)`, `[1,3)`, `[2,4)`), not just the two non-overlapping ones.
        // Only offset 0 may open a literal: 1 and 2 follow a `$`.
        let (openers, closers) = fields(b"$$$$").unwrap();
        assert_eq!(openers, vec![(0, 2, "$$".to_string(), KIND_LITERAL)]);
        assert_eq!(
            closers,
            vec![("$$".to_string(), vec![0, 1, 2], vec![2, 3, 4])]
        );
    }

    #[test]
    fn hint_before_open() {
        let (openers, closers) = fields(b"/*+ h */").unwrap();
        assert_eq!(openers, vec![(0, 3, "/*".to_string(), KIND_COMMENT_HINT)]);
        assert_eq!(closers, vec![(COMMENT_TAG.to_string(), vec![6], vec![8])]);
    }

    #[test]
    fn opener_without_closer_still_has_bucket() {
        let (openers, closers) = fields(b"/*+ unclosed").unwrap();
        assert_eq!(openers.len(), 1);
        assert_eq!(closers, vec![(COMMENT_TAG.to_string(), vec![], vec![])]);
    }

    #[test]
    fn dollar_after_word_is_closer_only() {
        let (openers, closers) = fields(b"x$$a$$").unwrap();
        assert_eq!(openers, vec![(2, 3, "$$".to_string(), KIND_LITERAL)]);
        assert_eq!(closers, vec![("$$".to_string(), vec![1, 3], vec![3, 5])]);
    }

    #[test]
    fn dollar_after_quote_or_dollar_is_closer_only() {
        let (openers, _) = fields(b"\"$$x$$").unwrap();
        assert_eq!(openers, vec![(3, 5, "$$".to_string(), KIND_LITERAL)]);
        let (openers, _) = fields(b"x$$$$y$$").unwrap();
        // `$` at 3 follows a `$`, so it is not an opener; 5 is.
        assert_eq!(openers, vec![(5, 7, "$$".to_string(), KIND_LITERAL)]);
    }

    #[test]
    fn tag_grammar_rejects_digit_lead() {
        let (openers, closers) = fields(b"$1$x$1$").unwrap();
        assert!(openers.is_empty());
        assert!(closers.is_empty());
    }

    #[test]
    fn tag_grammar_accepts_underscore_and_digits_after() {
        let (openers, closers) = fields(b"$_1$x$_1$").unwrap();
        assert_eq!(openers, vec![(0, 4, "$_1$".to_string(), KIND_LITERAL)]);
        assert_eq!(
            closers,
            vec![("$_1$".to_string(), vec![0, 5], vec![4, 9])]
        );
    }

    #[test]
    fn bucket_first_access_order() {
        let (_, closers) = fields(b"$t$$t$/*x*/").unwrap();
        assert_eq!(closers[0].0, "$t$");
        assert_eq!(closers[1].0, COMMENT_TAG);
    }

    #[test]
    fn tagged_literal() {
        let (openers, closers) = fields(b"$tag$payload$tag$").unwrap();
        assert_eq!(openers, vec![(0, 5, "$tag$".to_string(), KIND_LITERAL)]);
        assert_eq!(
            closers,
            vec![("$tag$".to_string(), vec![0, 12], vec![5, 17])]
        );
    }

    #[test]
    fn comment_inside_dollars() {
        let (openers, _) = fields(b"$$/****/$$").unwrap();
        assert_eq!(
            openers,
            vec![
                (0, 2, "$$".to_string(), KIND_LITERAL),
                (2, 4, "/*".to_string(), KIND_COMMENT_MULTILINE),
            ]
        );
    }

    #[test]
    fn hint_openers_precede_plain_openers() {
        // Pass 2 (`/*+`) runs before pass 3 (`/*`), even when the plain
        // opener appears earlier in the text.
        let (openers, _) = fields(b"/* a *//*+ b */").unwrap();
        assert_eq!(
            openers,
            vec![
                (7, 10, "/*".to_string(), KIND_COMMENT_HINT),
                (0, 2, "/*".to_string(), KIND_COMMENT_MULTILINE),
            ]
        );
    }

    #[test]
    fn shared_slash_between_closer_and_opener() {
        // `*//*`: the `*/` closes the first comment, the `/*` opens the
        // second; both live in the single `/*` bucket.
        let (openers, closers) = fields(b"/* a *//* b */").unwrap();
        assert_eq!(
            closers,
            vec![(COMMENT_TAG.to_string(), vec![5, 12], vec![7, 14])]
        );
        assert_eq!(openers.len(), 2);
    }

    #[test]
    fn overlapping_tag_is_a_closer_bucket_only() {
        // `$tag$x$tag$` also contains `$x$`, which upstream records as a
        // closer bucket although it never opens a literal.
        let (openers, closers) = fields(b"$tag$x$tag$").unwrap();
        assert_eq!(openers, vec![(0, 5, "$tag$".to_string(), KIND_LITERAL)]);
        assert_eq!(
            closers,
            vec![
                ("$tag$".to_string(), vec![0, 6], vec![5, 11]),
                ("$x$".to_string(), vec![4], vec![7]),
            ]
        );
    }

    /// The middle element of every opener tuple must be a key of the
    /// `_closers` mapping, because `DelimitedSpans.resolve` indexes with it.
    #[test]
    fn every_opener_tag_keys_a_closer_bucket() {
        for input in [
            &b"/* a *//*+ b */"[..],
            b"$tag$x$tag$",
            b"$$/****/$$",
            b"x$$a$$ $t$$t$/*h*/",
        ] {
            let (openers, closers) = fields(input).unwrap();
            let keys: Vec<&String> = closers.iter().map(|(tag, _, _)| tag).collect();
            for (start, _, tag, _) in &openers {
                assert!(
                    keys.contains(&tag),
                    "opener at {start} in {input:?} uses tag {tag:?} which is \
                     not a closer bucket key {keys:?}",
                );
            }
        }
    }

    /// Cross-checks the span tuples above against the Python oracle: the
    /// tests are the Rust mirror of `test_native.py`'s overlapping-delimiter
    /// check, so a drift between the two would be caught here too.
    #[test]
    fn single_dollar_delimiter_reports_one_span() {
        let (openers, closers) = fields(b"SELECT $$x$$").unwrap();
        assert_eq!(openers, vec![(7, 9, "$$".to_string(), KIND_LITERAL)]);
        assert_eq!(closers, vec![("$$".to_string(), vec![7, 10], vec![9, 12])]);
    }
}
