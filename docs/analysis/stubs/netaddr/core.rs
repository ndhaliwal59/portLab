use pyo3::prelude::*;
use pyo3::types::{PyDict, PyTuple};

// Binding required: constant BIG_ENDIAN_PLATFORM
// Binding required: constant INET_PTON
// Binding required: constant ZEROFILL
// Binding required: constant NOHOST
// Binding required: constant INET_ATON
// Binding required: class AddrFormatError
// Binding required: class AddrConversionError
// Binding required: class NotRegisteredError
// Binding required: class Subscriber
// Binding required: class PrettyPrinter
// Binding required: class Publisher
// Binding required: class DictDotLookup

pub fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    Ok(())
}
