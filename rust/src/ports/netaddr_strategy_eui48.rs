//! Rust port of ``netaddr.strategy.eui48`` (IEEE 48-bit EUI / MAC logic).
use pyo3::exceptions::PyTypeError;
use pyo3::prelude::*;
use pyo3::types::{PyDict, PyList, PyString, PyTuple};

const MODULE: &str = "netaddr.strategy.eui48";
const WIDTH: u32 = 48;
const VERSION: u32 = 48;
const MAX_INT: u64 = (1u64 << WIDTH) - 1;

type Row = (
    &'static str,
    Option<&'static str>,
    &'static str,
    i64,
    Option<&'static str>,
    Option<&'static str>,
);
// (name, base, doc, word_size (0 = inherited), word_sep, word_fmt)
const CLASSES: [Row; 6] = [
    ("mac_eui48", None, "A standard IEEE EUI-48 dialect class.", 8, Some("-"), Some("%.2X")),
    ("mac_unix", Some("mac_eui48"), "A UNIX-style MAC address dialect class.", 8, Some(":"), Some("%x")),
    (
        "mac_unix_expanded",
        Some("mac_unix"),
        "A UNIX-style MAC address dialect class with leading zeroes.",
        0,
        None,
        Some("%.2x"),
    ),
    ("mac_cisco", Some("mac_eui48"), "A Cisco 'triple hextet' MAC address dialect class.", 16, Some("."), Some("%.4x")),
    ("mac_bare", Some("mac_eui48"), "A bare (no delimiters) MAC address dialect class.", 48, Some(""), Some("%.12X")),
    ("mac_pgsql", Some("mac_eui48"), "A PostgreSQL style (2 x 24-bit words) MAC address dialect class.", 24, Some(":"), Some("%.6x")),
];

type Sep = (&'static str, &'static str, usize);
const PATTERNS: [Sep; 7] = [
    ("([0-9A-F]{1,2})", ":", 6),
    ("([0-9A-F]{1,2})", "-", 6),
    ("([0-9A-F]{1,4})", ":", 3),
    ("([0-9A-F]{1,4})", "-", 3),
    ("([0-9A-F]{1,4})", "\\.", 3),
    ("([0-9A-F]{5,6})", "-", 2),
    ("([0-9A-F]{5,6})", ":", 2),
];

// PORT NOTE: the original reads these names from its module globals at call
// time; the live shim module is read here so rebinding is still honoured.
fn global<'py>(py: Python<'py>, name: &str) -> PyResult<Bound<'py, PyAny>> {
    py.import(MODULE)?.getattr(name)
}

fn helper<'py>(py: Python<'py>, name: &str) -> PyResult<Bound<'py, PyAny>> {
    py.import("netaddr.strategy")?.getattr(name)
}

fn chosen<'py>(
    py: Python<'py>,
    dialect: Option<&Bound<'py, PyAny>>,
    fallback: &str,
) -> PyResult<Bound<'py, PyAny>> {
    match dialect {
        Some(dialect) if !dialect.is_none() => Ok(dialect.clone()),
        _ => global(py, fallback),
    }
}

fn setup(py: Python<'_>, m: &Bound<'_, PyModule>) -> PyResult<()> {
    let builtins = py.import("builtins")?;
    let object = builtins.getattr("object")?;
    let type_factory = builtins.getattr("type")?;
    for (name, base, doc, size, sep, fmt) in CLASSES {
        let ns = PyDict::new(py);
        ns.set_item("__module__", MODULE)?;
        ns.set_item("__qualname__", name)?;
        ns.set_item("__doc__", doc)?;
        if size > 0 {
            ns.set_item("word_size", size)?;
            ns.set_item("num_words", i64::from(WIDTH) / size)?;
            ns.set_item("max_word", (1i64 << size) - 1)?;
            ns.set_item("word_base", 16)?;
        }
        if let Some(sep) = sep {
            ns.set_item("word_sep", sep)?;
        }
        if let Some(fmt) = fmt {
            ns.set_item("word_fmt", fmt)?;
        }
        let bases = match base {
            Some(base) => PyTuple::new(py, [m.getattr(base)?])?,
            None => PyTuple::new(py, [object.clone()])?,
        };
        let class = type_factory.call1((name, bases, ns))?;
        if name == "mac_eui48" {
            m.add("DEFAULT_DIALECT", class.clone())?;
        }
        m.add(name, class)?;
    }
    let re = py.import("re")?;
    let flags = re.getattr("IGNORECASE")?;
    let compile = re.getattr("compile")?;
    let formats = PyList::empty(py);
    for (text, sep, count) in PATTERNS {
        formats.append(compile.call1((
            format!("^{}$", vec![text; count].join(sep)),
            flags.clone(),
        ))?)?;
    }
    formats.append(compile.call1((
        format!("^({})$", "[0-9A-F]".repeat(12)),
        flags.clone(),
    ))?)?;
    formats.append(compile.call1((format!("^({})$", "[0-9A-F]".repeat(11)), flags))?)?;
    m.add("RE_MAC_FORMATS", formats)?;
    Ok(())
}

fn dispatch<'py>(
    py: Python<'py>,
    name: &str,
    arg: &Bound<'py, PyAny>,
    d: &Bound<'py, PyAny>,
    kind: char,
) -> PyResult<Bound<'py, PyAny>> {
    let tuple = match kind {
        'w' => PyTuple::new(
            py,
            [arg.clone(), d.getattr("word_size")?, d.getattr("num_words")?],
        )?,
        's' => PyTuple::new(
            py,
            [
                arg.clone(),
                d.getattr("word_size")?,
                d.getattr("num_words")?,
                d.getattr("word_sep")?,
            ],
        )?,
        'b' => PyTuple::new(
            py,
            [
                arg.clone(),
                WIDTH.into_pyobject(py)?.into_any(),
                d.getattr("word_sep")?,
            ],
        )?,
        _ => PyTuple::new(py, [arg.clone(), WIDTH.into_pyobject(py)?.into_any()])?,
    };
    helper(py, name)?.call1(tuple)
}

macro_rules! dialect_fn {
    ($f:ident, $n:literal, $a:ident, $k:literal) => {
        #[pyfunction(name = $n)]
        #[pyo3(signature = ($a, dialect=None))]
        fn $f(
            py: Python<'_>,
            $a: &Bound<'_, PyAny>,
            dialect: Option<&Bound<'_, PyAny>>,
        ) -> PyResult<Py<PyAny>> {
            let d = chosen(py, dialect, "DEFAULT_DIALECT")?;
            dispatch(py, $n, $a, &d, $k).map(|value| value.unbind())
        }
    };
}

macro_rules! width_fn {
    ($f:ident, $n:literal, $a:ident) => {
        #[pyfunction(name = $n)]
        fn $f(py: Python<'_>, $a: &Bound<'_, PyAny>) -> PyResult<Py<PyAny>> {
            helper(py, $n)?
                .call1(($a, WIDTH))
                .map(|value| value.unbind())
        }
    };
}

dialect_fn!(py_valid_words, "valid_words", words, 'w');
dialect_fn!(py_int_to_words, "int_to_words", int_val, 'w');
dialect_fn!(py_words_to_int, "words_to_int", words, 'w');
dialect_fn!(py_valid_bits, "valid_bits", bits, 'b');
dialect_fn!(py_bits_to_int, "bits_to_int", bits, 'b');
dialect_fn!(py_int_to_bits, "int_to_bits", int_val, 's');
dialect_fn!(py_valid_bin, "valid_bin", bin_val, 'x');
width_fn!(py_int_to_bin, "int_to_bin", int_val);
width_fn!(py_bin_to_int, "bin_to_int", bin_val);

/// ``regexp.findall(addr)`` over ``RE_MAC_FORMATS``; a ``TypeError`` raised by a
/// non-string ``addr`` is swallowed per pattern, exactly as upstream does.
fn str_is_valid<'py>(py: Python<'py>, addr: &Bound<'py, PyAny>) -> PyResult<bool> {
    for regexp in global(py, "RE_MAC_FORMATS")?.try_iter()? {
        // PORT NOTE: upstream's TypeError handler covers both findall and len.
        let length = regexp?
            .call_method1("findall", (addr.clone(),))
            .and_then(|found| found.len());
        match length {
            Ok(0) => {}
            Ok(_) => return Ok(true),
            Err(err) if err.is_instance_of::<PyTypeError>(py) => continue,
            Err(err) => return Err(err),
        }
    }
    Ok(false)
}

/// The ``str_to_int`` match loop: the first non-empty ``findall`` result wins and
/// non-tuple results are wrapped in a 1-tuple.
fn match_words<'py>(
    py: Python<'py>,
    addr: &Bound<'py, PyAny>,
) -> PyResult<Option<Bound<'py, PyTuple>>> {
    for regexp in global(py, "RE_MAC_FORMATS")?.try_iter()? {
        let found = regexp?.call_method1("findall", (addr.clone(),))?;
        if found.len()? != 0 {
            let first = found.get_item(0)?;
            let words = match first.cast::<PyTuple>() {
                Ok(tuple) => (*tuple).clone(),
                Err(_) => PyTuple::new(py, [first])?,
            };
            return Ok(Some(words));
        }
    }
    Ok(None)
}

#[pyfunction(name = "valid_str")]
fn py_valid_str(py: Python<'_>, addr: &Bound<'_, PyAny>) -> PyResult<bool> {
    str_is_valid(py, addr)
}

#[pyfunction(name = "str_to_int")]
fn py_str_to_int(py: Python<'_>, addr: &Bound<'_, PyAny>) -> PyResult<Py<PyAny>> {
    let core = py.import("netaddr.core")?.getattr("AddrFormatError")?;
    if !addr.is_instance_of::<PyString>() {
        let message = format!(
            "{} is not str() or unicode()!",
            addr.repr()?.to_string_lossy()
        );
        return Err(PyTypeError::new_err(message));
    }
    let words = match match_words(py, addr)? {
        Some(words) => words,
        None => {
            let message = format!(
                "{} is not a supported MAC format!",
                addr.repr()?.to_string_lossy()
            );
            return Err(PyErr::from_value(core.call1((message,))?));
        }
    };
    let digits = match words.len() {
        6 => 2,
        3 => 4,
        2 => 6,
        1 => 12,
        _ => 0,
    };
    if digits == 0 {
        let message = format!(
            "unexpected word count in MAC address {}!",
            addr.repr()?.to_string_lossy()
        );
        return Err(PyErr::from_value(core.call1((message,))?));
    }
    // PORT NOTE: the per-word ``int(w, 16)`` and ``'%0Nx' %`` steps stay on the
    // Python object protocol (``builtins.int`` plus the ``%`` operator of the
    // template string) so subclass hooks and a patched/rebound stdlib remain
    // observable; only the repeated imports and template construction are
    // hoisted out of the loop.
    let int_fn = py.import("builtins")?.getattr("int")?;
    let template = PyString::new(py, &format!("%0{digits}x"));
    let mut joined = String::new();
    for word in words.iter() {
        let parsed = int_fn.call1((word, 16))?;
        joined.push_str(&template.rem(parsed)?.extract::<String>()?);
    }
    int_fn.call1((joined, 16)).map(|value| value.unbind())
}

#[pyfunction(name = "int_to_str")]
#[pyo3(signature = (int_val, dialect=None))]
fn py_int_to_str(
    py: Python<'_>,
    int_val: &Bound<'_, PyAny>,
    dialect: Option<&Bound<'_, PyAny>>,
) -> PyResult<Py<PyAny>> {
    let d = chosen(py, dialect, "mac_eui48")?;
    // PORT NOTE: upstream calls the module-level ``int_to_words``; the live
    // module global is resolved once here so rebinding it is still observed,
    // as in CPython.
    let module = py.import(MODULE)?;
    let words = module
        .getattr("int_to_words")?
        .call1((int_val.clone(), d.clone()))?;
    let fmt = d.getattr("word_fmt")?;
    // PORT NOTE: ``dialect.word_fmt % i`` uses the format string's own ``%``
    // operator (the same dispatch ``operator.mod`` performs) instead of an
    // ``operator`` import plus attribute lookup per call.
    // Keep a Python list: on iterator failure its reverse destruction order
    // is observable through formatting results' __del__ hooks.
    let tokens = PyList::empty(py);
    for word in words.try_iter()? {
        tokens.append(fmt.rem(word?)?)?;
    }
    d.getattr("word_sep")?
        .call_method1("join", (tokens,))
        .map(|addr| addr.unbind())
}

#[pyfunction(name = "int_to_packed")]
fn py_int_to_packed(py: Python<'_>, int_val: &Bound<'_, PyAny>) -> PyResult<Py<PyAny>> {
    // PORT NOTE: ``int_val >> 32`` and ``int_val & 0xFFFFFFFF`` go through the
    // object's own numeric protocol, the same dispatch ``operator.rshift`` /
    // ``operator.and_`` perform, without the per-call ``operator`` import and
    // attribute lookups.
    let high = int_val.rshift(32)?;
    let low = int_val.bitand(0xFFFF_FFFFu32)?;
    py.import("struct")?
        .getattr("pack")?
        .call1((">HI", high, low))
        .map(|packed| packed.unbind())
}

#[pyfunction(name = "packed_to_int")]
fn py_packed_to_int(py: Python<'_>, packed_int: &Bound<'_, PyAny>) -> PyResult<Py<PyAny>> {
    let unpacked = py
        .import("struct")?
        .getattr("unpack")?
        .call1((">6B", packed_int.clone()))?;
    let mut int_val: u64 = 0;
    for byte in unpacked.try_iter()? {
        int_val = (int_val << 8) | byte?.extract::<u64>()?;
    }
    Ok(int_val.into_pyobject(py)?.into_any().unbind())
}

macro_rules! add_all {
    ($m:expr, $($f:ident),* $(,)?) => { $( $m.add_function(wrap_pyfunction!($f, $m)?)?; )* };
}

pub fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    let py = m.py();
    m.add(
        "AddrFormatError",
        py.import("netaddr.core")?.getattr("AddrFormatError")?,
    )?;
    m.add("width", WIDTH)?;
    m.add("version", VERSION)?;
    m.add("max_int", MAX_INT)?;
    setup(py, m)?;
    add_all!(
        m,
        py_valid_str,
        py_str_to_int,
        py_int_to_str,
        py_int_to_packed,
        py_packed_to_int,
        py_valid_words,
        py_int_to_words,
        py_words_to_int,
        py_valid_bits,
        py_bits_to_int,
        py_int_to_bits,
        py_valid_bin,
        py_int_to_bin,
        py_bin_to_int
    );
    Ok(())
}
