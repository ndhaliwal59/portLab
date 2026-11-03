use pyo3::prelude::*;
use pyo3::types::{PyDict, PyTuple};

// Python: parse_ip_network(module, addr, flags=0, *, expand_partial=False)
#[pyfunction(name = "parse_ip_network", signature = (*args, **kwargs))]
fn py_parse_ip_network(_py: Python<'_>, args: &Bound<'_, PyTuple>, kwargs: Option<&Bound<'_, PyDict>>) -> PyResult<Py<PyAny>> {
    let _ = (args, kwargs);
    Err(pyo3::exceptions::PyNotImplementedError::new_err("port parse_ip_network"))
}

// Python: iter_unique_ips(*args)
#[pyfunction(name = "iter_unique_ips", signature = (*args, **kwargs))]
fn py_iter_unique_ips(_py: Python<'_>, args: &Bound<'_, PyTuple>, kwargs: Option<&Bound<'_, PyDict>>) -> PyResult<Py<PyAny>> {
    let _ = (args, kwargs);
    Err(pyo3::exceptions::PyNotImplementedError::new_err("port iter_unique_ips"))
}

// Python: cidr_abbrev_to_verbose(abbrev_cidr)
#[pyfunction(name = "cidr_abbrev_to_verbose", signature = (*args, **kwargs))]
fn py_cidr_abbrev_to_verbose(_py: Python<'_>, args: &Bound<'_, PyTuple>, kwargs: Option<&Bound<'_, PyDict>>) -> PyResult<Py<PyAny>> {
    let _ = (args, kwargs);
    Err(pyo3::exceptions::PyNotImplementedError::new_err("port cidr_abbrev_to_verbose"))
}

// Python: cidr_merge(ip_addrs)
#[pyfunction(name = "cidr_merge", signature = (*args, **kwargs))]
fn py_cidr_merge(_py: Python<'_>, args: &Bound<'_, PyTuple>, kwargs: Option<&Bound<'_, PyDict>>) -> PyResult<Py<PyAny>> {
    let _ = (args, kwargs);
    Err(pyo3::exceptions::PyNotImplementedError::new_err("port cidr_merge"))
}

// Python: cidr_exclude(target, exclude)
#[pyfunction(name = "cidr_exclude", signature = (*args, **kwargs))]
fn py_cidr_exclude(_py: Python<'_>, args: &Bound<'_, PyTuple>, kwargs: Option<&Bound<'_, PyDict>>) -> PyResult<Py<PyAny>> {
    let _ = (args, kwargs);
    Err(pyo3::exceptions::PyNotImplementedError::new_err("port cidr_exclude"))
}

// Python: cidr_partition(target, exclude)
#[pyfunction(name = "cidr_partition", signature = (*args, **kwargs))]
fn py_cidr_partition(_py: Python<'_>, args: &Bound<'_, PyTuple>, kwargs: Option<&Bound<'_, PyDict>>) -> PyResult<Py<PyAny>> {
    let _ = (args, kwargs);
    Err(pyo3::exceptions::PyNotImplementedError::new_err("port cidr_partition"))
}

// Python: spanning_cidr(ip_addrs)
#[pyfunction(name = "spanning_cidr", signature = (*args, **kwargs))]
fn py_spanning_cidr(_py: Python<'_>, args: &Bound<'_, PyTuple>, kwargs: Option<&Bound<'_, PyDict>>) -> PyResult<Py<PyAny>> {
    let _ = (args, kwargs);
    Err(pyo3::exceptions::PyNotImplementedError::new_err("port spanning_cidr"))
}

// Python: iter_iprange(start, end, step=1)
#[pyfunction(name = "iter_iprange", signature = (*args, **kwargs))]
fn py_iter_iprange(_py: Python<'_>, args: &Bound<'_, PyTuple>, kwargs: Option<&Bound<'_, PyDict>>) -> PyResult<Py<PyAny>> {
    let _ = (args, kwargs);
    Err(pyo3::exceptions::PyNotImplementedError::new_err("port iter_iprange"))
}

// Python: iprange_to_cidrs(start, end)
#[pyfunction(name = "iprange_to_cidrs", signature = (*args, **kwargs))]
fn py_iprange_to_cidrs(_py: Python<'_>, args: &Bound<'_, PyTuple>, kwargs: Option<&Bound<'_, PyDict>>) -> PyResult<Py<PyAny>> {
    let _ = (args, kwargs);
    Err(pyo3::exceptions::PyNotImplementedError::new_err("port iprange_to_cidrs"))
}

// Python: smallest_matching_cidr(ip, cidrs)
#[pyfunction(name = "smallest_matching_cidr", signature = (*args, **kwargs))]
fn py_smallest_matching_cidr(_py: Python<'_>, args: &Bound<'_, PyTuple>, kwargs: Option<&Bound<'_, PyDict>>) -> PyResult<Py<PyAny>> {
    let _ = (args, kwargs);
    Err(pyo3::exceptions::PyNotImplementedError::new_err("port smallest_matching_cidr"))
}

// Python: largest_matching_cidr(ip, cidrs)
#[pyfunction(name = "largest_matching_cidr", signature = (*args, **kwargs))]
fn py_largest_matching_cidr(_py: Python<'_>, args: &Bound<'_, PyTuple>, kwargs: Option<&Bound<'_, PyDict>>) -> PyResult<Py<PyAny>> {
    let _ = (args, kwargs);
    Err(pyo3::exceptions::PyNotImplementedError::new_err("port largest_matching_cidr"))
}

// Python: all_matching_cidrs(ip, cidrs)
#[pyfunction(name = "all_matching_cidrs", signature = (*args, **kwargs))]
fn py_all_matching_cidrs(_py: Python<'_>, args: &Bound<'_, PyTuple>, kwargs: Option<&Bound<'_, PyDict>>) -> PyResult<Py<PyAny>> {
    let _ = (args, kwargs);
    Err(pyo3::exceptions::PyNotImplementedError::new_err("port all_matching_cidrs"))
}

// Binding required: reexport AddrFormatError
// Binding required: reexport AddrConversionError
// Binding required: reexport DictDotLookup
// Binding required: reexport NOHOST
// Binding required: reexport INET_ATON
// Binding required: reexport INET_PTON
// Binding required: reexport ZEROFILL
// Binding required: class BaseIP
// Binding required: class IPAddress
// Binding required: class IPListMixin
// Binding required: class IPNetwork
// Binding required: class IPRange
// Binding required: constant IPV4_LOOPBACK
// Binding required: constant IPV4_PRIVATE_USE
// Binding required: constant IPV4_LINK_LOCAL
// Binding required: constant IPV4_MULTICAST
// Binding required: constant IPV4_6TO4
// Binding required: constant IPV4_RESERVED
// Binding required: constant IPV4_NOT_GLOBALLY_REACHABLE
// Binding required: constant IPV4_NOT_GLOBALLY_REACHABLE_EXCEPTIONS
// Binding required: constant IPV6_LOOPBACK
// Binding required: constant IPV6_UNIQUE_LOCAL
// Binding required: constant IPV6_LINK_LOCAL
// Binding required: constant IPV6_MULTICAST
// Binding required: constant IPV6_RESERVED
// Binding required: constant IPV6_NOT_GLOBALLY_REACHABLE
// Binding required: constant IPV6_NOT_GLOBALLY_REACHABLE_EXCEPTIONS

pub fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(py_parse_ip_network, m)?)?;
    m.add_function(wrap_pyfunction!(py_iter_unique_ips, m)?)?;
    m.add_function(wrap_pyfunction!(py_cidr_abbrev_to_verbose, m)?)?;
    m.add_function(wrap_pyfunction!(py_cidr_merge, m)?)?;
    m.add_function(wrap_pyfunction!(py_cidr_exclude, m)?)?;
    m.add_function(wrap_pyfunction!(py_cidr_partition, m)?)?;
    m.add_function(wrap_pyfunction!(py_spanning_cidr, m)?)?;
    m.add_function(wrap_pyfunction!(py_iter_iprange, m)?)?;
    m.add_function(wrap_pyfunction!(py_iprange_to_cidrs, m)?)?;
    m.add_function(wrap_pyfunction!(py_smallest_matching_cidr, m)?)?;
    m.add_function(wrap_pyfunction!(py_largest_matching_cidr, m)?)?;
    m.add_function(wrap_pyfunction!(py_all_matching_cidrs, m)?)?;
    Ok(())
}
