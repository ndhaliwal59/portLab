#![forbid(unsafe_code)]
#![deny(clippy::unwrap_used, clippy::expect_used, clippy::panic)]
use pyo3::prelude::*;
mod sanity;
#[path = "ports/netaddr_ip_cidr_merge.rs"]
mod netaddr_ip_cidr_merge;
#[path = "ports/netaddr_strategy_eui48.rs"]
mod netaddr_strategy_eui48;
#[pymodule]
fn _netaddr_rs(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(sanity::int_to_words, m)?)?;
    let sub = PyModule::new(m.py(), "netaddr_ip_cidr_merge")?;
    netaddr_ip_cidr_merge::register(&sub)?;
    m.add_submodule(&sub)?;
    let sub = PyModule::new(m.py(), "netaddr_strategy_eui48")?;
    netaddr_strategy_eui48::register(&sub)?;
    m.add_submodule(&sub)?;
    Ok(())
}
