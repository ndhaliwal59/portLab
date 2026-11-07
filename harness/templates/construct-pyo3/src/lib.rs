use pyo3::prelude::*;

#[pymodule]
fn _construct_rs(_module: &Bound<'_, PyModule>) -> PyResult<()> {
    Ok(())
}
