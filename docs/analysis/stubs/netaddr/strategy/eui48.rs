use pyo3::prelude::*;
use pyo3::types::{PyDict, PyTuple};

// Python: valid_str(addr)
#[pyfunction(name = "valid_str", signature = (*args, **kwargs))]
fn py_valid_str(_py: Python<'_>, args: &Bound<'_, PyTuple>, kwargs: Option<&Bound<'_, PyDict>>) -> PyResult<Py<PyAny>> {
    let _ = (args, kwargs);
    Err(pyo3::exceptions::PyNotImplementedError::new_err("port valid_str"))
}

// Python: str_to_int(addr)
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

// Python: valid_words(words, dialect=None)
#[pyfunction(name = "valid_words", signature = (*args, **kwargs))]
fn py_valid_words(_py: Python<'_>, args: &Bound<'_, PyTuple>, kwargs: Option<&Bound<'_, PyDict>>) -> PyResult<Py<PyAny>> {
    let _ = (args, kwargs);
    Err(pyo3::exceptions::PyNotImplementedError::new_err("port valid_words"))
}

// Python: int_to_words(int_val, dialect=None)
#[pyfunction(name = "int_to_words", signature = (*args, **kwargs))]
fn py_int_to_words(_py: Python<'_>, args: &Bound<'_, PyTuple>, kwargs: Option<&Bound<'_, PyDict>>) -> PyResult<Py<PyAny>> {
    let _ = (args, kwargs);
    Err(pyo3::exceptions::PyNotImplementedError::new_err("port int_to_words"))
}

// Python: words_to_int(words, dialect=None)
#[pyfunction(name = "words_to_int", signature = (*args, **kwargs))]
fn py_words_to_int(_py: Python<'_>, args: &Bound<'_, PyTuple>, kwargs: Option<&Bound<'_, PyDict>>) -> PyResult<Py<PyAny>> {
    let _ = (args, kwargs);
    Err(pyo3::exceptions::PyNotImplementedError::new_err("port words_to_int"))
}

// Python: valid_bits(bits, dialect=None)
#[pyfunction(name = "valid_bits", signature = (*args, **kwargs))]
fn py_valid_bits(_py: Python<'_>, args: &Bound<'_, PyTuple>, kwargs: Option<&Bound<'_, PyDict>>) -> PyResult<Py<PyAny>> {
    let _ = (args, kwargs);
    Err(pyo3::exceptions::PyNotImplementedError::new_err("port valid_bits"))
}

// Python: bits_to_int(bits, dialect=None)
#[pyfunction(name = "bits_to_int", signature = (*args, **kwargs))]
fn py_bits_to_int(_py: Python<'_>, args: &Bound<'_, PyTuple>, kwargs: Option<&Bound<'_, PyDict>>) -> PyResult<Py<PyAny>> {
    let _ = (args, kwargs);
    Err(pyo3::exceptions::PyNotImplementedError::new_err("port bits_to_int"))
}

// Python: int_to_bits(int_val, dialect=None)
#[pyfunction(name = "int_to_bits", signature = (*args, **kwargs))]
fn py_int_to_bits(_py: Python<'_>, args: &Bound<'_, PyTuple>, kwargs: Option<&Bound<'_, PyDict>>) -> PyResult<Py<PyAny>> {
    let _ = (args, kwargs);
    Err(pyo3::exceptions::PyNotImplementedError::new_err("port int_to_bits"))
}

// Python: valid_bin(bin_val, dialect=None)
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

// Binding required: reexport AddrFormatError
// Binding required: constant width
// Binding required: constant version
// Binding required: constant max_int
// Binding required: class mac_eui48
// Binding required: class mac_unix
// Binding required: class mac_unix_expanded
// Binding required: class mac_cisco
// Binding required: class mac_bare
// Binding required: class mac_pgsql
// Binding required: constant DEFAULT_DIALECT
// Binding required: constant RE_MAC_FORMATS

pub fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(py_valid_str, m)?)?;
    m.add_function(wrap_pyfunction!(py_str_to_int, m)?)?;
    m.add_function(wrap_pyfunction!(py_int_to_str, m)?)?;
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
    Ok(())
}
