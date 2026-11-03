use pyo3::prelude::*;
use pyo3::types::{PyDict, PyTuple};

// Python: load_info()
#[pyfunction(name = "load_info", signature = (*args, **kwargs))]
fn py_load_info(_py: Python<'_>, args: &Bound<'_, PyTuple>, kwargs: Option<&Bound<'_, PyDict>>) -> PyResult<Py<PyAny>> {
    let _ = (args, kwargs);
    Err(pyo3::exceptions::PyNotImplementedError::new_err("port load_info"))
}

// Python: pprint_info(fh=None)
#[pyfunction(name = "pprint_info", signature = (*args, **kwargs))]
fn py_pprint_info(_py: Python<'_>, args: &Bound<'_, PyTuple>, kwargs: Option<&Bound<'_, PyDict>>) -> PyResult<Py<PyAny>> {
    let _ = (args, kwargs);
    Err(pyo3::exceptions::PyNotImplementedError::new_err("port pprint_info"))
}

// Python: query(ip_addr)
#[pyfunction(name = "query", signature = (*args, **kwargs))]
fn py_query(_py: Python<'_>, args: &Bound<'_, PyTuple>, kwargs: Option<&Bound<'_, PyDict>>) -> PyResult<Py<PyAny>> {
    let _ = (args, kwargs);
    Err(pyo3::exceptions::PyNotImplementedError::new_err("port query"))
}

// Binding required: reexport make_parser
// Binding required: reexport handler
// Binding required: reexport Publisher
// Binding required: reexport Subscriber
// Binding required: reexport IPAddress
// Binding required: reexport IPNetwork
// Binding required: reexport IPRange
// Binding required: reexport cidr_abbrev_to_verbose
// Binding required: constant IANA_INFO
// Binding required: class SaxRecordParser
// Binding required: class XMLRecordParser
// Binding required: class IPv4Parser
// Binding required: class IPv6Parser
// Binding required: class IPv6UnicastParser
// Binding required: class MulticastParser
// Binding required: class DictUpdater

pub fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(py_load_info, m)?)?;
    m.add_function(wrap_pyfunction!(py_pprint_info, m)?)?;
    m.add_function(wrap_pyfunction!(py_query, m)?)?;
    Ok(())
}
