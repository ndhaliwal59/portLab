"""Generate safe, deliberately incomplete Rust binding skeletons."""


def rust_stub(entries):
    lines = ["use pyo3::prelude::*;", "use pyo3::types::{PyDict, PyTuple};", ""]
    functions = [e for e in entries if e["kind"] == "function"]
    for e in functions:
        name = e["name"]
        lines.extend([f'// Python: {name}({e["signature"]})',
                      f'#[pyfunction(name = "{name}", signature = (*args, **kwargs))]',
                      f"fn py_{name}(_py: Python<'_>, args: &Bound<'_, PyTuple>, kwargs: Option<&Bound<'_, PyDict>>) -> PyResult<Py<PyAny>> {{",
                      "    let _ = (args, kwargs);",
                      f'    Err(pyo3::exceptions::PyNotImplementedError::new_err("port {name}"))', "}", ""])
    for e in entries:
        if e["kind"] in {"class", "constant", "reexport"}:
            lines.append(f'// Binding required: {e["kind"]} {e["name"]}')
    lines.extend(["", "pub fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {"])
    lines.extend(f"    m.add_function(wrap_pyfunction!(py_{e['name']}, m)?)?;" for e in functions)
    lines.extend(["    Ok(())", "}", ""])
    return "\n".join(lines)
