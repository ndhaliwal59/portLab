use pyo3::prelude::*;
use pyo3::types::{PyDict, PyTuple};

// Python: valid_glob(ipglob)
#[pyfunction(name = "valid_glob", signature = (*args, **kwargs))]
fn py_valid_glob(_py: Python<'_>, args: &Bound<'_, PyTuple>, kwargs: Option<&Bound<'_, PyDict>>) -> PyResult<Py<PyAny>> {
    let _ = (args, kwargs);
    Err(pyo3::exceptions::PyNotImplementedError::new_err("port valid_glob"))
}

// Python: glob_to_iptuple(ipglob)
#[pyfunction(name = "glob_to_iptuple", signature = (*args, **kwargs))]
fn py_glob_to_iptuple(_py: Python<'_>, args: &Bound<'_, PyTuple>, kwargs: Option<&Bound<'_, PyDict>>) -> PyResult<Py<PyAny>> {
    let _ = (args, kwargs);
    Err(pyo3::exceptions::PyNotImplementedError::new_err("port glob_to_iptuple"))
}

// Python: glob_to_iprange(ipglob)
#[pyfunction(name = "glob_to_iprange", signature = (*args, **kwargs))]
fn py_glob_to_iprange(_py: Python<'_>, args: &Bound<'_, PyTuple>, kwargs: Option<&Bound<'_, PyDict>>) -> PyResult<Py<PyAny>> {
    let _ = (args, kwargs);
    Err(pyo3::exceptions::PyNotImplementedError::new_err("port glob_to_iprange"))
}

// Python: iprange_to_globs(start, end)
#[pyfunction(name = "iprange_to_globs", signature = (*args, **kwargs))]
fn py_iprange_to_globs(_py: Python<'_>, args: &Bound<'_, PyTuple>, kwargs: Option<&Bound<'_, PyDict>>) -> PyResult<Py<PyAny>> {
    let _ = (args, kwargs);
    Err(pyo3::exceptions::PyNotImplementedError::new_err("port iprange_to_globs"))
}

// Python: glob_to_cidrs(ipglob)
#[pyfunction(name = "glob_to_cidrs", signature = (*args, **kwargs))]
fn py_glob_to_cidrs(_py: Python<'_>, args: &Bound<'_, PyTuple>, kwargs: Option<&Bound<'_, PyDict>>) -> PyResult<Py<PyAny>> {
    let _ = (args, kwargs);
    Err(pyo3::exceptions::PyNotImplementedError::new_err("port glob_to_cidrs"))
}

// Python: cidr_to_glob(cidr)
#[pyfunction(name = "cidr_to_glob", signature = (*args, **kwargs))]
fn py_cidr_to_glob(_py: Python<'_>, args: &Bound<'_, PyTuple>, kwargs: Option<&Bound<'_, PyDict>>) -> PyResult<Py<PyAny>> {
    let _ = (args, kwargs);
    Err(pyo3::exceptions::PyNotImplementedError::new_err("port cidr_to_glob"))
}

// Binding required: reexport AddrFormatError
// Binding required: reexport AddrConversionError
// Binding required: reexport IPRange
// Binding required: reexport IPAddress
// Binding required: reexport IPNetwork
// Binding required: reexport iprange_to_cidrs
// Binding required: class IPGlob

pub fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(py_valid_glob, m)?)?;
    m.add_function(wrap_pyfunction!(py_glob_to_iptuple, m)?)?;
    m.add_function(wrap_pyfunction!(py_glob_to_iprange, m)?)?;
    m.add_function(wrap_pyfunction!(py_iprange_to_globs, m)?)?;
    m.add_function(wrap_pyfunction!(py_glob_to_cidrs, m)?)?;
    m.add_function(wrap_pyfunction!(py_cidr_to_glob, m)?)?;
    Ok(())
}
