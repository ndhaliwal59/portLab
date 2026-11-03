#![forbid(unsafe_code)]
#![deny(clippy::unwrap_used, clippy::expect_used, clippy::panic)]
use pyo3::prelude::*;
mod sanity;

#[pymodule]
fn _netaddr_rs(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(sanity::int_to_words, m)?)?;
    Ok(())
}
