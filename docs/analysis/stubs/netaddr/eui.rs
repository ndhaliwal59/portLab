use pyo3::prelude::*;
use pyo3::types::{PyDict, PyTuple};

// Binding required: reexport NotRegisteredError
// Binding required: reexport AddrFormatError
// Binding required: reexport DictDotLookup
// Binding required: reexport mac_eui48
// Binding required: reexport eui64_base
// Binding required: reexport IPAddress
// Binding required: class BaseIdentifier
// Binding required: class OUI
// Binding required: class IAB
// Binding required: class EUI

pub fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    Ok(())
}
