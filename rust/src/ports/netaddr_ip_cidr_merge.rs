//! Rust port of ``netaddr.ip.cidr_merge``.
//!
//! The summary algorithm itself (range extraction per entry, the stable sort on
//! ``(version, last, first)``, the adjacent/overlapping merge sweep and the
//! re-splitting of merged spans back into CIDRs) is implemented here in Rust.
//!
//! Everything the Python original resolves through module globals at call time
//! (``IPNetwork``, ``IPRange``, ``IPAddress``, ``IPNetwork.cidrs`` and
//! ``iprange_to_cidrs``) is looked up on the live ``netaddr.ip`` module, so
//! monkeypatching, rebinding and netaddr's own lazy ``__getattr__`` keep
//! working exactly as they do in CPython.  Those callees remain the original
//! Python implementation (Phase 1 scope: one function per task).
//!
//! The ``ranges`` list and its ``sort()`` are real Python objects: upstream
//! builds 4-tuples ``(version, last, first, net)`` (and 3-tuples for merged
//! spans) and calls ``list.sort()``.  Using the genuine ``list`` keeps
//! stability, element-wise tuple comparison, the ``NotImplemented`` fall-through
//! to the reflected comparison, the resulting ``TypeError`` message and the
//! ``len(range_tuple) == 4`` distinction inherited from CPython rather than
//! reimplemented.
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use pyo3::types::{PyDict, PyList, PyTuple};

const MODULE: &str = "netaddr.ip";

/// ``iprange_to_cidrs(IPAddress(start, version=), IPAddress(stop, version=))``.
fn split_span<'py>(
    module: &Bound<'py, PyModule>,
    version: &Bound<'py, PyAny>,
    start: &Bound<'py, PyAny>,
    stop: &Bound<'py, PyAny>,
) -> PyResult<Vec<Bound<'py, PyAny>>> {
    let ip_address = module.getattr("IPAddress")?;
    let to_address = |value: &Bound<'py, PyAny>| -> PyResult<Bound<'py, PyAny>> {
        let kwargs = PyDict::new(module.py());
        kwargs.set_item("version", version)?;
        ip_address.call((value.clone(),), Some(&kwargs))
    };
    let range_start = to_address(start)?;
    let range_stop = to_address(stop)?;
    let cidrs = module
        .getattr("iprange_to_cidrs")?
        .call1((range_start, range_stop))?;
    let mut out = Vec::new();
    for cidr in cidrs.try_iter()? {
        out.push(cidr?);
    }
    Ok(out)
}

/// Read ``ranges[i][index]`` out of the live Python list.
fn item_at<'py>(
    ranges: &Bound<'py, PyList>,
    index: usize,
    item: usize,
) -> PyResult<Bound<'py, PyAny>> {
    ranges.get_item(index)?.get_item(item)
}

/// ``cidr_merge(ip_addrs)``
#[pyfunction(name = "cidr_merge")]
fn py_cidr_merge(py: Python<'_>, ip_addrs: &Bound<'_, PyAny>) -> PyResult<Py<PyAny>> {
    let module = py.import(MODULE)?;

    // ``if not hasattr(ip_addrs, '__iter__'): raise ValueError(...)``
    if !ip_addrs.hasattr("__iter__")? {
        return Err(PyValueError::new_err("A sequence or iterator is expected!"));
    }

    let ip_network = module.getattr("IPNetwork")?;
    let ip_range = module.getattr("IPRange")?;

    // ranges.append((net.version, net.last, net.first, net))
    let ranges = PyList::empty(py);

    for entry in ip_addrs.try_iter()? {
        let ip = entry?;
        let net = if ip.is_instance(&ip_network)? || ip.is_instance(&ip_range)? {
            ip
        } else {
            ip_network.call1((ip,))?
        };
        let version = net.getattr("version")?;
        let last = net.getattr("last")?;
        let first = net.getattr("first")?;
        ranges.append(PyTuple::new(py, [version, last, first, net])?)?;
    }

    // ``ranges.sort()`` -- the genuine CPython list sort on plain Python tuples.
    ranges.call_method0("sort")?;

    // ``ranges[i - 1] = (ranges[i][0], ranges[i][1], min(...)); del ranges[i]``
    let min_builtin = py.import("builtins")?.getattr("min")?;
    let mut i = ranges.len().saturating_sub(1);
    while i > 0 {
        let mut collapsed = false;
        // ranges[i][0] == ranges[i - 1][0]
        if item_at(&ranges, i, 0)?.eq(item_at(&ranges, i - 1, 0)?)? {
            // ranges[i][2] - 1 <= ranges[i - 1][1]
            let gap = item_at(&ranges, i, 2)?.sub(1i64)?;
            if gap.le(item_at(&ranges, i - 1, 1)?)? {
                let lowest = min_builtin.call1((item_at(&ranges, i - 1, 2)?, item_at(&ranges, i, 2)?))?;
                let replacement = PyTuple::new(
                    py,
                    [item_at(&ranges, i, 0)?, item_at(&ranges, i, 1)?, lowest],
                )?;
                ranges.set_item(i - 1, replacement)?;
                collapsed = true;
            }
        }
        if collapsed {
            ranges.del_item(i)?;
        }
        i -= 1;
    }

    let merged_items = PyList::empty(py);
    for range_tuple in ranges.try_iter()? {
        let range_tuple = range_tuple?;
        // If this range wasn't merged we can simply use the old cidr.
        if range_tuple.len()? == 4 {
            let original = range_tuple.get_item(3)?;
            if original.is_instance(&ip_range)? {
                for cidr in original.call_method0("cidrs")?.try_iter()? {
                    merged_items.append(cidr?)?;
                }
            } else {
                merged_items.append(original)?;
            }
        } else {
            let version = range_tuple.get_item(0)?;
            let start = range_tuple.get_item(2)?;
            let stop = range_tuple.get_item(1)?;
            for cidr in split_span(&module, &version, &start, &stop)? {
                merged_items.append(cidr)?;
            }
        }
    }

    Ok(merged_items.into_any().unbind())
}

pub fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(py_cidr_merge, m)?)?;
    Ok(())
}
