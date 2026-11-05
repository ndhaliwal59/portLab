use pyo3::prelude::*;
use pyo3::types::{PyDict, PyList, PyTuple};
use std::collections::BTreeMap;

type SpanOutput = (Py<PyDict>, Py<PyDict>);

fn word_ascii(byte: u8) -> bool {
    byte.is_ascii_alphanumeric() || byte == b'_'
}

fn dollar_tag_end(bytes: &[u8], start: usize) -> Option<usize> {
    if bytes.get(start) != Some(&b'$') {
        return None;
    }
    let mut cursor = start + 1;
    if let Some(first) = bytes.get(cursor).copied() {
        if first.is_ascii_alphabetic() || first == b'_' {
            cursor += 1;
            while bytes.get(cursor).is_some_and(|byte| word_ascii(*byte)) {
                cursor += 1;
            }
        }
    }
    (bytes.get(cursor) == Some(&b'$')).then_some(cursor + 1)
}

#[pyfunction]
fn find_delimited_spans(py: Python<'_>, text: &str) -> PyResult<Option<SpanOutput>> {
    let bytes = text.as_bytes();
    if !bytes.contains(&b'$') && !text.contains("/*") {
        return Ok(None);
    }

    let tokens = PyModule::import(py, "sqlparse.tokens")?;
    let literal = tokens.getattr("Literal")?;
    let multiline = tokens.getattr("Comment")?.getattr("Multiline")?;
    let hint = multiline.getattr("Hint")?;
    let openers = PyDict::new(py);
    let mut closers: BTreeMap<&str, (Vec<usize>, Vec<usize>)> = BTreeMap::new();

    for start in 0..bytes.len() {
        if bytes[start] == b'$' {
            if let Some(end) = dollar_tag_end(bytes, start) {
                let tag = &text[start..end];
                let pair = closers.entry(tag).or_default();
                pair.0.push(start);
                pair.1.push(end);
                let can_open = start == 0
                    || (!word_ascii(bytes[start - 1])
                        && bytes[start - 1] != b'"'
                        && bytes[start - 1] != b'$');
                if can_open {
                    let value = PyTuple::new(
                        py,
                        [
                            end.into_pyobject(py)?.into_any(),
                            tag.into_pyobject(py)?.into_any(),
                            literal.clone(),
                        ],
                    )?;
                    openers.set_item(start, value)?;
                }
            }
        }
        if bytes[start] == b'/' && bytes.get(start + 1) == Some(&b'*') {
            let is_hint = bytes.get(start + 2) == Some(&b'+');
            let end = start + if is_hint { 3 } else { 2 };
            let token_type = if is_hint { &hint } else { &multiline };
            let value = PyTuple::new(
                py,
                [
                    end.into_pyobject(py)?.into_any(),
                    "/*".into_pyobject(py)?.into_any(),
                    token_type.clone(),
                ],
            )?;
            openers.set_item(start, value)?;
        }
    }

    if text.contains("/*") {
        let pair = closers.entry("/*").or_default();
        let mut position = 0;
        while let Some(offset) = text[position..].find("*/") {
            let start = position + offset;
            pair.0.push(start);
            pair.1.push(start + 2);
            position = start + 1;
        }
    }

    let closer_map = PyDict::new(py);
    for (tag, (starts, ends)) in closers {
        let starts = PyList::new(py, starts)?;
        let ends = PyList::new(py, ends)?;
        closer_map.set_item(tag, PyTuple::new(py, [starts.into_any(), ends.into_any()])?)?;
    }
    Ok(Some((openers.unbind(), closer_map.unbind())))
}

#[pymodule]
fn _sqlparse_rs(module: &Bound<'_, PyModule>) -> PyResult<()> {
    module.add_function(wrap_pyfunction!(find_delimited_spans, module)?)?;
    Ok(())
}
