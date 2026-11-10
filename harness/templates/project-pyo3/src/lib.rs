use pyo3::prelude::*;

#[pymodule]
fn _portlab_native(_module: &Bound<'_, PyModule>) -> PyResult<()> {
    Ok(())
}
