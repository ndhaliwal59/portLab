use pyo3::prelude::*;
use pyo3::types::{PyDict, PyTuple};

// Python: main()
#[pyfunction(name = "main", signature = (*args, **kwargs))]
fn py_main(_py: Python<'_>, args: &Bound<'_, PyTuple>, kwargs: Option<&Bound<'_, PyDict>>) -> PyResult<Py<PyAny>> {
    let _ = (args, kwargs);
    Err(pyo3::exceptions::PyNotImplementedError::new_err("port main"))
}

// Python: shell()
#[pyfunction(name = "shell", signature = (*args, **kwargs))]
fn py_shell(_py: Python<'_>, args: &Bound<'_, PyTuple>, kwargs: Option<&Bound<'_, PyDict>>) -> PyResult<Py<PyAny>> {
    let _ = (args, kwargs);
    Err(pyo3::exceptions::PyNotImplementedError::new_err("port shell"))
}

// Python: info(network_input: str)
#[pyfunction(name = "info", signature = (*args, **kwargs))]
fn py_info(_py: Python<'_>, args: &Bound<'_, PyTuple>, kwargs: Option<&Bound<'_, PyDict>>) -> PyResult<Py<PyAny>> {
    let _ = (args, kwargs);
    Err(pyo3::exceptions::PyNotImplementedError::new_err("port info"))
}

// Binding required: reexport AddrFormatError
// Binding required: reexport IPAddress
// Binding required: reexport IPNetwork
// Binding required: constant SHELL_NAMESPACE
// Binding required: constant ASCII_ART_LOGO

pub fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(py_main, m)?)?;
    m.add_function(wrap_pyfunction!(py_shell, m)?)?;
    m.add_function(wrap_pyfunction!(py_info, m)?)?;
    Ok(())
}
