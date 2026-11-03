//! One function-level sanity port; not a completed strategy module.
use pyo3::exceptions::PyIndexError;
use pyo3::prelude::*;
use pyo3::types::PyTuple;

#[pyfunction]
pub fn int_to_words<'py>(
    py: Python<'py>,
    int_val: &Bound<'py, PyAny>,
    word_size: &Bound<'py, PyAny>,
    num_words: &Bound<'py, PyAny>,
) -> PyResult<Bound<'py, PyTuple>> {
    // PORT NOTE: generic strategy helpers accept unbounded integers and Python
    // numeric protocols. Keep those boundary semantics through safe PyO3 ops.
    let builtins = py.import("builtins")?;
    let two = 2i32.into_pyobject(py)?;
    let zero = 0i32.into_pyobject(py)?;
    let exponent = num_words.mul(word_size)?;
    let max_int = two.pow(&exponent, py.None())?.sub(1)?;
    if !zero.le(int_val)? || !int_val.le(&max_int)? {
        let hexadecimal = builtins.getattr("hex")?.call1((int_val,))?.repr()?;
        return Err(PyIndexError::new_err(format!("integer out of bounds: {}!", hexadecimal.to_str()?)));
    }
    let max_word = two.pow(word_size, py.None())?.sub(1)?;
    let mut value = int_val.clone();
    let mut words = Vec::new();
    for item in builtins.getattr("range")?.call1((num_words,))?.try_iter()? {
        let _ = item?;
        let word = value.bitand(&max_word)?;
        words.push(builtins.getattr("int")?.call1((word,))?);
        value = value.rshift(word_size)?;
    }
    words.reverse();
    PyTuple::new(py, words)
}
