use pyo3::prelude::*;
use pyo3::types::{PyDict, PyTuple};

// Python: bytes_to_bits()
#[pyfunction(name = "bytes_to_bits", signature = (*args, **kwargs))]
fn py_bytes_to_bits(_py: Python<'_>, args: &Bound<'_, PyTuple>, kwargs: Option<&Bound<'_, PyDict>>) -> PyResult<Py<PyAny>> {
    let _ = (args, kwargs);
    Err(pyo3::exceptions::PyNotImplementedError::new_err("port bytes_to_bits"))
}

// Python: valid_words(words, word_size, num_words)
#[pyfunction(name = "valid_words", signature = (*args, **kwargs))]
fn py_valid_words(_py: Python<'_>, args: &Bound<'_, PyTuple>, kwargs: Option<&Bound<'_, PyDict>>) -> PyResult<Py<PyAny>> {
    let _ = (args, kwargs);
    Err(pyo3::exceptions::PyNotImplementedError::new_err("port valid_words"))
}

// Python: int_to_words(int_val, word_size, num_words)
#[pyfunction(name = "int_to_words", signature = (*args, **kwargs))]
fn py_int_to_words(_py: Python<'_>, args: &Bound<'_, PyTuple>, kwargs: Option<&Bound<'_, PyDict>>) -> PyResult<Py<PyAny>> {
    let _ = (args, kwargs);
    Err(pyo3::exceptions::PyNotImplementedError::new_err("port int_to_words"))
}

// Python: words_to_int(words, word_size, num_words)
#[pyfunction(name = "words_to_int", signature = (*args, **kwargs))]
fn py_words_to_int(_py: Python<'_>, args: &Bound<'_, PyTuple>, kwargs: Option<&Bound<'_, PyDict>>) -> PyResult<Py<PyAny>> {
    let _ = (args, kwargs);
    Err(pyo3::exceptions::PyNotImplementedError::new_err("port words_to_int"))
}

// Python: valid_bits(bits, width, word_sep='')
#[pyfunction(name = "valid_bits", signature = (*args, **kwargs))]
fn py_valid_bits(_py: Python<'_>, args: &Bound<'_, PyTuple>, kwargs: Option<&Bound<'_, PyDict>>) -> PyResult<Py<PyAny>> {
    let _ = (args, kwargs);
    Err(pyo3::exceptions::PyNotImplementedError::new_err("port valid_bits"))
}

// Python: bits_to_int(bits, width, word_sep='')
#[pyfunction(name = "bits_to_int", signature = (*args, **kwargs))]
fn py_bits_to_int(_py: Python<'_>, args: &Bound<'_, PyTuple>, kwargs: Option<&Bound<'_, PyDict>>) -> PyResult<Py<PyAny>> {
    let _ = (args, kwargs);
    Err(pyo3::exceptions::PyNotImplementedError::new_err("port bits_to_int"))
}

// Python: int_to_bits(int_val, word_size, num_words, word_sep='')
#[pyfunction(name = "int_to_bits", signature = (*args, **kwargs))]
fn py_int_to_bits(_py: Python<'_>, args: &Bound<'_, PyTuple>, kwargs: Option<&Bound<'_, PyDict>>) -> PyResult<Py<PyAny>> {
    let _ = (args, kwargs);
    Err(pyo3::exceptions::PyNotImplementedError::new_err("port int_to_bits"))
}

// Python: valid_bin(bin_val, width)
#[pyfunction(name = "valid_bin", signature = (*args, **kwargs))]
fn py_valid_bin(_py: Python<'_>, args: &Bound<'_, PyTuple>, kwargs: Option<&Bound<'_, PyDict>>) -> PyResult<Py<PyAny>> {
    let _ = (args, kwargs);
    Err(pyo3::exceptions::PyNotImplementedError::new_err("port valid_bin"))
}

// Python: int_to_bin(int_val, width)
#[pyfunction(name = "int_to_bin", signature = (*args, **kwargs))]
fn py_int_to_bin(_py: Python<'_>, args: &Bound<'_, PyTuple>, kwargs: Option<&Bound<'_, PyDict>>) -> PyResult<Py<PyAny>> {
    let _ = (args, kwargs);
    Err(pyo3::exceptions::PyNotImplementedError::new_err("port int_to_bin"))
}

// Python: bin_to_int(bin_val, width)
#[pyfunction(name = "bin_to_int", signature = (*args, **kwargs))]
fn py_bin_to_int(_py: Python<'_>, args: &Bound<'_, PyTuple>, kwargs: Option<&Bound<'_, PyDict>>) -> PyResult<Py<PyAny>> {
    let _ = (args, kwargs);
    Err(pyo3::exceptions::PyNotImplementedError::new_err("port bin_to_int"))
}

// Binding required: constant BYTES_TO_BITS

pub fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(py_bytes_to_bits, m)?)?;
    m.add_function(wrap_pyfunction!(py_valid_words, m)?)?;
    m.add_function(wrap_pyfunction!(py_int_to_words, m)?)?;
    m.add_function(wrap_pyfunction!(py_words_to_int, m)?)?;
    m.add_function(wrap_pyfunction!(py_valid_bits, m)?)?;
    m.add_function(wrap_pyfunction!(py_bits_to_int, m)?)?;
    m.add_function(wrap_pyfunction!(py_int_to_bits, m)?)?;
    m.add_function(wrap_pyfunction!(py_valid_bin, m)?)?;
    m.add_function(wrap_pyfunction!(py_int_to_bin, m)?)?;
    m.add_function(wrap_pyfunction!(py_bin_to_int, m)?)?;
    Ok(())
}
