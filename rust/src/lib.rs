#![forbid(unsafe_code)]
#![deny(clippy::unwrap_used, clippy::expect_used, clippy::panic)]
use pyo3::prelude::*;

#[pymodule]
fn _netaddr_rs(_m: &Bound<'_, PyModule>) -> PyResult<()> {
    Ok(())
}
