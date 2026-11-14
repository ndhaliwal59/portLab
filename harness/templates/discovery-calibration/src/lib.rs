use pyo3::prelude::*;

#[pyfunction]
fn noop(value: &Bound<'_, PyAny>) -> Py<PyAny> {
    value.clone().unbind()
}

#[pyfunction]
fn sum_ints(values: Vec<i64>) -> i64 {
    values.iter().sum()
}

#[pyfunction]
fn echo_int(value: i64) -> i64 {
    value
}

#[pyfunction]
fn echo_string(value: String) -> String {
    value
}

#[pymodule]
fn _portlab_native(module: &Bound<'_, PyModule>) -> PyResult<()> {
    module.add_function(wrap_pyfunction!(noop, module)?)?;
    module.add_function(wrap_pyfunction!(sum_ints, module)?)?;
    module.add_function(wrap_pyfunction!(echo_int, module)?)?;
    module.add_function(wrap_pyfunction!(echo_string, module)?)?;
    Ok(())
}
