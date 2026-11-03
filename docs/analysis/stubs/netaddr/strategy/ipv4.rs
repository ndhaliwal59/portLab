use pyo3::prelude::*;
use pyo3::types::{PyDict, PyTuple};

// Python: valid_str(addr, flags=0)
#[pyfunction(name = "valid_str", signature = (*args, **kwargs))]
fn py_valid_str(_py: Python<'_>, args: &Bound<'_, PyTuple>, kwargs: Option<&Bound<'_, PyDict>>) -> PyResult<Py<PyAny>> {
    let _ = (args, kwargs);
    Err(pyo3::exceptions::PyNotImplementedError::new_err("port valid_str"))
}

// Python: str_to_int(addr, flags=0)
#[pyfunction(name = "str_to_int", signature = (*args, **kwargs))]
fn py_str_to_int(_py: Python<'_>, args: &Bound<'_, PyTuple>, kwargs: Option<&Bound<'_, PyDict>>) -> PyResult<Py<PyAny>> {
    let _ = (args, kwargs);
    Err(pyo3::exceptions::PyNotImplementedError::new_err("port str_to_int"))
}

// Python: int_to_str(int_val, dialect=None)
#[pyfunction(name = "int_to_str", signature = (*args, **kwargs))]
fn py_int_to_str(_py: Python<'_>, args: &Bound<'_, PyTuple>, kwargs: Option<&Bound<'_, PyDict>>) -> PyResult<Py<PyAny>> {
    let _ = (args, kwargs);
    Err(pyo3::exceptions::PyNotImplementedError::new_err("port int_to_str"))
}

// Python: int_to_arpa(int_val)
#[pyfunction(name = "int_to_arpa", signature = (*args, **kwargs))]
fn py_int_to_arpa(_py: Python<'_>, args: &Bound<'_, PyTuple>, kwargs: Option<&Bound<'_, PyDict>>) -> PyResult<Py<PyAny>> {
    let _ = (args, kwargs);
    Err(pyo3::exceptions::PyNotImplementedError::new_err("port int_to_arpa"))
}

// Python: int_to_packed(int_val)
#[pyfunction(name = "int_to_packed", signature = (*args, **kwargs))]
fn py_int_to_packed(_py: Python<'_>, args: &Bound<'_, PyTuple>, kwargs: Option<&Bound<'_, PyDict>>) -> PyResult<Py<PyAny>> {
    let _ = (args, kwargs);
    Err(pyo3::exceptions::PyNotImplementedError::new_err("port int_to_packed"))
}

// Python: packed_to_int(packed_int)
#[pyfunction(name = "packed_to_int", signature = (*args, **kwargs))]
fn py_packed_to_int(_py: Python<'_>, args: &Bound<'_, PyTuple>, kwargs: Option<&Bound<'_, PyDict>>) -> PyResult<Py<PyAny>> {
    let _ = (args, kwargs);
    Err(pyo3::exceptions::PyNotImplementedError::new_err("port packed_to_int"))
}

// Python: valid_words(words)
#[pyfunction(name = "valid_words", signature = (*args, **kwargs))]
fn py_valid_words(_py: Python<'_>, args: &Bound<'_, PyTuple>, kwargs: Option<&Bound<'_, PyDict>>) -> PyResult<Py<PyAny>> {
    let _ = (args, kwargs);
    Err(pyo3::exceptions::PyNotImplementedError::new_err("port valid_words"))
}

// Python: int_to_words(int_val)
#[pyfunction(name = "int_to_words", signature = (*args, **kwargs))]
fn py_int_to_words(_py: Python<'_>, args: &Bound<'_, PyTuple>, kwargs: Option<&Bound<'_, PyDict>>) -> PyResult<Py<PyAny>> {
    let _ = (args, kwargs);
    Err(pyo3::exceptions::PyNotImplementedError::new_err("port int_to_words"))
}

// Python: words_to_int(words)
#[pyfunction(name = "words_to_int", signature = (*args, **kwargs))]
fn py_words_to_int(_py: Python<'_>, args: &Bound<'_, PyTuple>, kwargs: Option<&Bound<'_, PyDict>>) -> PyResult<Py<PyAny>> {
    let _ = (args, kwargs);
    Err(pyo3::exceptions::PyNotImplementedError::new_err("port words_to_int"))
}

// Python: valid_bits(bits)
#[pyfunction(name = "valid_bits", signature = (*args, **kwargs))]
fn py_valid_bits(_py: Python<'_>, args: &Bound<'_, PyTuple>, kwargs: Option<&Bound<'_, PyDict>>) -> PyResult<Py<PyAny>> {
    let _ = (args, kwargs);
    Err(pyo3::exceptions::PyNotImplementedError::new_err("port valid_bits"))
}

// Python: bits_to_int(bits)
#[pyfunction(name = "bits_to_int", signature = (*args, **kwargs))]
fn py_bits_to_int(_py: Python<'_>, args: &Bound<'_, PyTuple>, kwargs: Option<&Bound<'_, PyDict>>) -> PyResult<Py<PyAny>> {
    let _ = (args, kwargs);
    Err(pyo3::exceptions::PyNotImplementedError::new_err("port bits_to_int"))
}

// Python: int_to_bits(int_val, word_sep=None)
#[pyfunction(name = "int_to_bits", signature = (*args, **kwargs))]
fn py_int_to_bits(_py: Python<'_>, args: &Bound<'_, PyTuple>, kwargs: Option<&Bound<'_, PyDict>>) -> PyResult<Py<PyAny>> {
    let _ = (args, kwargs);
    Err(pyo3::exceptions::PyNotImplementedError::new_err("port int_to_bits"))
}

// Python: valid_bin(bin_val)
#[pyfunction(name = "valid_bin", signature = (*args, **kwargs))]
fn py_valid_bin(_py: Python<'_>, args: &Bound<'_, PyTuple>, kwargs: Option<&Bound<'_, PyDict>>) -> PyResult<Py<PyAny>> {
    let _ = (args, kwargs);
    Err(pyo3::exceptions::PyNotImplementedError::new_err("port valid_bin"))
}

// Python: int_to_bin(int_val)
#[pyfunction(name = "int_to_bin", signature = (*args, **kwargs))]
fn py_int_to_bin(_py: Python<'_>, args: &Bound<'_, PyTuple>, kwargs: Option<&Bound<'_, PyDict>>) -> PyResult<Py<PyAny>> {
    let _ = (args, kwargs);
    Err(pyo3::exceptions::PyNotImplementedError::new_err("port int_to_bin"))
}

// Python: bin_to_int(bin_val)
#[pyfunction(name = "bin_to_int", signature = (*args, **kwargs))]
fn py_bin_to_int(_py: Python<'_>, args: &Bound<'_, PyTuple>, kwargs: Option<&Bound<'_, PyDict>>) -> PyResult<Py<PyAny>> {
    let _ = (args, kwargs);
    Err(pyo3::exceptions::PyNotImplementedError::new_err("port bin_to_int"))
}

// Python: expand_partial_address(addr)
#[pyfunction(name = "expand_partial_address", signature = (*args, **kwargs))]
fn py_expand_partial_address(_py: Python<'_>, args: &Bound<'_, PyTuple>, kwargs: Option<&Bound<'_, PyDict>>) -> PyResult<Py<PyAny>> {
    let _ = (args, kwargs);
    Err(pyo3::exceptions::PyNotImplementedError::new_err("port expand_partial_address"))
}

// Binding required: reexport AddrFormatError
// Binding required: reexport ZEROFILL
// Binding required: reexport INET_ATON
// Binding required: reexport INET_PTON
// Binding required: constant width
// Binding required: constant word_size
// Binding required: constant word_fmt
// Binding required: constant word_sep
// Binding required: constant family
// Binding required: constant family_name
// Binding required: constant version
// Binding required: constant word_base
// Binding required: constant max_int
// Binding required: constant num_words
// Binding required: constant max_word
// Binding required: constant prefix_to_netmask
// Binding required: constant netmask_to_prefix
// Binding required: constant prefix_to_hostmask
// Binding required: constant hostmask_to_prefix

pub fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(py_valid_str, m)?)?;
    m.add_function(wrap_pyfunction!(py_str_to_int, m)?)?;
    m.add_function(wrap_pyfunction!(py_int_to_str, m)?)?;
    m.add_function(wrap_pyfunction!(py_int_to_arpa, m)?)?;
    m.add_function(wrap_pyfunction!(py_int_to_packed, m)?)?;
    m.add_function(wrap_pyfunction!(py_packed_to_int, m)?)?;
    m.add_function(wrap_pyfunction!(py_valid_words, m)?)?;
    m.add_function(wrap_pyfunction!(py_int_to_words, m)?)?;
    m.add_function(wrap_pyfunction!(py_words_to_int, m)?)?;
    m.add_function(wrap_pyfunction!(py_valid_bits, m)?)?;
    m.add_function(wrap_pyfunction!(py_bits_to_int, m)?)?;
    m.add_function(wrap_pyfunction!(py_int_to_bits, m)?)?;
    m.add_function(wrap_pyfunction!(py_valid_bin, m)?)?;
    m.add_function(wrap_pyfunction!(py_int_to_bin, m)?)?;
    m.add_function(wrap_pyfunction!(py_bin_to_int, m)?)?;
    m.add_function(wrap_pyfunction!(py_expand_partial_address, m)?)?;
    Ok(())
}
