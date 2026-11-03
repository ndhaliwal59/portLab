use pyo3::prelude::*;
use pyo3::types::{PyDict, PyTuple};

// Python: create_index_from_registry(registry_fh, index_path, parser)
#[pyfunction(name = "create_index_from_registry", signature = (*args, **kwargs))]
fn py_create_index_from_registry(_py: Python<'_>, args: &Bound<'_, PyTuple>, kwargs: Option<&Bound<'_, PyDict>>) -> PyResult<Py<PyAny>> {
    let _ = (args, kwargs);
    Err(pyo3::exceptions::PyNotImplementedError::new_err("port create_index_from_registry"))
}

// Python: create_indices()
#[pyfunction(name = "create_indices", signature = (*args, **kwargs))]
fn py_create_indices(_py: Python<'_>, args: &Bound<'_, PyTuple>, kwargs: Option<&Bound<'_, PyDict>>) -> PyResult<Py<PyAny>> {
    let _ = (args, kwargs);
    Err(pyo3::exceptions::PyNotImplementedError::new_err("port create_indices"))
}

// Python: load_index(index, fp)
#[pyfunction(name = "load_index", signature = (*args, **kwargs))]
fn py_load_index(_py: Python<'_>, args: &Bound<'_, PyTuple>, kwargs: Option<&Bound<'_, PyDict>>) -> PyResult<Py<PyAny>> {
    let _ = (args, kwargs);
    Err(pyo3::exceptions::PyNotImplementedError::new_err("port load_index"))
}

// Python: load_indices()
#[pyfunction(name = "load_indices", signature = (*args, **kwargs))]
fn py_load_indices(_py: Python<'_>, args: &Bound<'_, PyTuple>, kwargs: Option<&Bound<'_, PyDict>>) -> PyResult<Py<PyAny>> {
    let _ = (args, kwargs);
    Err(pyo3::exceptions::PyNotImplementedError::new_err("port load_indices"))
}

// Binding required: reexport Subscriber
// Binding required: reexport Publisher
// Binding required: constant OUI_INDEX
// Binding required: constant IAB_INDEX
// Binding required: class FileIndexer
// Binding required: class OUIIndexParser
// Binding required: class IABIndexParser

pub fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(py_create_index_from_registry, m)?)?;
    m.add_function(wrap_pyfunction!(py_create_indices, m)?)?;
    m.add_function(wrap_pyfunction!(py_load_index, m)?)?;
    m.add_function(wrap_pyfunction!(py_load_indices, m)?)?;
    Ok(())
}
