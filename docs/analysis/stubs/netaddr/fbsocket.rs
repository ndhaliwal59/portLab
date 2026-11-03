use pyo3::prelude::*;
use pyo3::types::{PyDict, PyTuple};

// Python: inet_ntoa(packed_ip)
#[pyfunction(name = "inet_ntoa", signature = (*args, **kwargs))]
fn py_inet_ntoa(_py: Python<'_>, args: &Bound<'_, PyTuple>, kwargs: Option<&Bound<'_, PyDict>>) -> PyResult<Py<PyAny>> {
    let _ = (args, kwargs);
    Err(pyo3::exceptions::PyNotImplementedError::new_err("port inet_ntoa"))
}

// Python: inet_ntop(af, packed_ip)
#[pyfunction(name = "inet_ntop", signature = (*args, **kwargs))]
fn py_inet_ntop(_py: Python<'_>, args: &Bound<'_, PyTuple>, kwargs: Option<&Bound<'_, PyDict>>) -> PyResult<Py<PyAny>> {
    let _ = (args, kwargs);
    Err(pyo3::exceptions::PyNotImplementedError::new_err("port inet_ntop"))
}

// Python: inet_pton(af, ip_string)
#[pyfunction(name = "inet_pton", signature = (*args, **kwargs))]
fn py_inet_pton(_py: Python<'_>, args: &Bound<'_, PyTuple>, kwargs: Option<&Bound<'_, PyDict>>) -> PyResult<Py<PyAny>> {
    let _ = (args, kwargs);
    Err(pyo3::exceptions::PyNotImplementedError::new_err("port inet_pton"))
}

// Binding required: constant AF_INET
// Binding required: constant AF_INET6

pub fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(py_inet_ntoa, m)?)?;
    m.add_function(wrap_pyfunction!(py_inet_ntop, m)?)?;
    m.add_function(wrap_pyfunction!(py_inet_pton, m)?)?;
    Ok(())
}
