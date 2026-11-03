use pyo3::prelude::*;
use pyo3::types::{PyDict, PyTuple};

// Python: valid_nmap_range(target_spec)
#[pyfunction(name = "valid_nmap_range", signature = (*args, **kwargs))]
fn py_valid_nmap_range(_py: Python<'_>, args: &Bound<'_, PyTuple>, kwargs: Option<&Bound<'_, PyDict>>) -> PyResult<Py<PyAny>> {
    let _ = (args, kwargs);
    Err(pyo3::exceptions::PyNotImplementedError::new_err("port valid_nmap_range"))
}

// Python: iter_nmap_range(*nmap_target_spec)
#[pyfunction(name = "iter_nmap_range", signature = (*args, **kwargs))]
fn py_iter_nmap_range(_py: Python<'_>, args: &Bound<'_, PyTuple>, kwargs: Option<&Bound<'_, PyDict>>) -> PyResult<Py<PyAny>> {
    let _ = (args, kwargs);
    Err(pyo3::exceptions::PyNotImplementedError::new_err("port iter_nmap_range"))
}

// Binding required: reexport AddrFormatError
// Binding required: reexport IPAddress
// Binding required: reexport IPNetwork

pub fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(py_valid_nmap_range, m)?)?;
    m.add_function(wrap_pyfunction!(py_iter_nmap_range, m)?)?;
    Ok(())
}
