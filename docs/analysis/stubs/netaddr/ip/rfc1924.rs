use pyo3::prelude::*;
use pyo3::types::{PyDict, PyTuple};

// Python: chr_range(low, high)
#[pyfunction(name = "chr_range", signature = (*args, **kwargs))]
fn py_chr_range(_py: Python<'_>, args: &Bound<'_, PyTuple>, kwargs: Option<&Bound<'_, PyDict>>) -> PyResult<Py<PyAny>> {
    let _ = (args, kwargs);
    Err(pyo3::exceptions::PyNotImplementedError::new_err("port chr_range"))
}

// Python: ipv6_to_base85(addr)
#[pyfunction(name = "ipv6_to_base85", signature = (*args, **kwargs))]
fn py_ipv6_to_base85(_py: Python<'_>, args: &Bound<'_, PyTuple>, kwargs: Option<&Bound<'_, PyDict>>) -> PyResult<Py<PyAny>> {
    let _ = (args, kwargs);
    Err(pyo3::exceptions::PyNotImplementedError::new_err("port ipv6_to_base85"))
}

// Python: base85_to_ipv6(addr)
#[pyfunction(name = "base85_to_ipv6", signature = (*args, **kwargs))]
fn py_base85_to_ipv6(_py: Python<'_>, args: &Bound<'_, PyTuple>, kwargs: Option<&Bound<'_, PyDict>>) -> PyResult<Py<PyAny>> {
    let _ = (args, kwargs);
    Err(pyo3::exceptions::PyNotImplementedError::new_err("port base85_to_ipv6"))
}

// Binding required: reexport AddrFormatError
// Binding required: reexport IPAddress
// Binding required: constant BASE_85
// Binding required: constant BASE_85_DICT

pub fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(py_chr_range, m)?)?;
    m.add_function(wrap_pyfunction!(py_ipv6_to_base85, m)?)?;
    m.add_function(wrap_pyfunction!(py_base85_to_ipv6, m)?)?;
    Ok(())
}
