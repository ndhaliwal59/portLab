# `netaddr.ip.cidr_merge` — Rust port notes

Task bundle: `runs/bundle` (`symbol = netaddr_ip_cidr_merge`). Declared outputs:
`rust/src/ports/netaddr_ip_cidr_merge.rs`, `work/netaddr/ip/__init__.py`, this
file.

## What was ported

Only `cidr_merge(ip_addrs)` — the single entry in `api.json`. The Rust function
implements the algorithm from the original source:

1. `if not hasattr(ip_addrs, '__iter__'): raise ValueError('A sequence or
   iterator is expected!')` — checked with `PyAny::hasattr`, so a duck-typed
   `__getattr__` is honoured and a raising one propagates.
2. Iterate with `PyAny::try_iter` (so `iter()` semantics: `TypeError` for
   non-iterables, generator return values work).
3. Per entry: `isinstance(ip, (IPNetwork, IPRange))` against the classes fetched
   from the live `netaddr.ip` module (subclasses of the live classes behave as
   in CPython) else `IPNetwork(ip)`; then read `net.version`, `net.last`,
   `net.first` in that order, attribute errors propagating untouched.
4. Append `(version, last, first, net)` to a real Python `list` and call
   `list.sort()` on it.
5. The backwards sweep
   `if ranges[i][0] == ranges[i-1][0] and ranges[i][2] - 1 <= ranges[i-1][1]:`
   `ranges[i-1] = (ranges[i][0], ranges[i][1], min(ranges[i-1][2], ranges[i][2]))`
   `del ranges[i]` — performed on the live Python list with `set_item` /
   `del_item`, so the replacement tuple really has three elements and `del`
   really shrinks the list.
6. Rebuild loop keyed on upstream's `len(range_tuple) == 4` test (read back from
   the live tuple): an untouched `IPRange` expands via `original.cidrs()`, an
   untouched `IPNetwork` is appended as-is, and a merged span becomes
   `iprange_to_cidrs(IPAddress(first, version=v), IPAddress(last, version=v))`.
   Result is a `list`.

## Why the sort is a real `list.sort()`

An earlier draft sorted a Rust `Vec` with a hand-rolled comparator that compared
`(version, last, first)` key tuples via `a < b` then `b < a`. That is **not**
CPython's tuple comparison: for the first non-equal element CPython tries
`op1 < op2` and, on `NotImplemented`, the *reflected* `op2 > op1`; if that is
also `NotImplemented` it raises `TypeError: '<' not supported between instances
of ...`. The `b < a` fallback resolved as `t2.__lt__(t1)` → reflected
`t1.__gt__(t2)`, which is a different verdict whenever `<` is only half-defined
(reachable through `IPNetwork`/`IPRange` subclasses overriding `first`/`last`,
or a monkeypatched `netaddr.ip.IPNetwork`, which this port explicitly supports).
`list.sort()` also has a different comparison direction/stability contract than
a symmetric two-sided comparator.

Building the genuine Python 4-tuples and calling `list.sort()` inherits, rather
than reimplements, stability, element-wise `==`-then-`<` fall-through, the
`NotImplemented` → reflected-operator rule, the exact `TypeError` message, and
the `len(...) == 4` distinction. The comparison surface is therefore gone from
this port.

### The `len(range_tuple) == 4` distinction

Upstream's replacement tuple has **three** elements, so a merged span loses its
`net` and takes the `iprange_to_cidrs` branch. Because the list holds real
tuples, `len(range_tuple) == 4` is read straight off the Python object. (An
earlier draft tracked a separate boolean and never set it, which made merged
spans fall into the "use the original object" branch — caught by
`test_cidr_merge_v4`.)

## Semantics preserved deliberately

- **No truncation.** All numeric work goes through Python object protocols
  (`eq`, `le`, `sub`, `getattr`), so arbitrary-precision ints, custom
  `__sub__`/`__eq__`/`__le__`, `__index__`, bools and floats behave as CPython
  does. The literal `1` in `ranges[i][2] - 1` is passed to `PyAny::sub`, i.e. the
  left operand's `__sub__` gets a Python int — the same dispatch as `x - 1`.
- **Sorting.** See above: the ordering, stability and `TypeError` behavior come
  from CPython's `list.sort()` on real tuples.
- **`min(...)`** is the real `builtins.min`.
- **Exception identity.** `ValueError` is the built-in class (upstream raises
  the built-in too) and the message is byte-identical.
- **Ordering.** The surviving entries keep CPython's order for equal keys.

## Callees intentionally left in Python

`IPNetwork`, `IPRange`, `IPAddress`, `IPNetwork.cidrs` and `iprange_to_cidrs`
are resolved on the live `netaddr.ip` module at call time (like CPython's
`LOAD_GLOBAL`), not captured at import, so monkeypatching them still works.
Phase 1 ports one function per task, so these remain the original Python
implementation.

## Shim (`work/netaddr/ip/__init__.py`)

Source order is preserved. The Rust `cidr_merge` is installed with the
documented `globals().update({k: v ...})` shim at the point in the file where
upstream defines `cidr_merge` (after `cidr_abbrev_to_verbose`, before
`cidr_exclude`); `__name__`, `__loader__`, `__package__`, `__spec__`, `__doc__`
and `__file__` are filtered out and every other object in the file is
untouched. Nothing imports `_orig`, and no upstream source is executed.

## Verification run in this session

`check` and `clippy -D warnings` clean. Mapped tests re-run after the sort
rewrite: `test_cidr_v4.py` (9), `test_cidr_v6.py` (4), `test_ip_sets.py` (29),
`test_ip_v4.py` (55) and `test_ip_ranges.py` (16) all pass. The harness also
runs `maturin build`, the remaining mapped test files, the native-provenance
check, the generated differential test (`runs/bundle/differential_test.py`) and
the full upstream suite/doctests.

## Deviations

None known for the mapped domains. The Rust module exports only `cidr_merge`,
the one name declared in `api.json`; every other name stays as the Python
definition in the shim.
