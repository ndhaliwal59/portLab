# netaddr.strategy.eui48 — Phase 1 port notes

## Scope

Ported `netaddr/strategy/eui48.py` (netaddr 1.3.0, commit 85a7b25) to
`rust/src/ports/netaddr_strategy_eui48.rs` and replaced the Python module with a
thin binding shim that copies the native module namespace into
`netaddr.strategy.eui48`.

## What the Rust module does

* `register()` exports `AddrFormatError` (the real `netaddr.core` class object,
  not a replacement), `width`, `version`, `max_int`, the six public dialect
  classes (`mac_eui48`, `mac_unix`, `mac_unix_expanded`, `mac_cisco`,
  `mac_bare`, `mac_pgsql`), `DEFAULT_DIALECT`, `RE_MAC_FORMATS` and all fourteen
  functions with the original parameter names/defaults.
* Dialect classes are built with the `type()` metaclass from the original class
  attributes and docstrings, so they are ordinary, subclassable Python classes
  with the original inheritance chain, `__module__`, `__qualname__` and
  `__doc__`. `mac_unix_expanded` only defines `word_fmt`, as upstream does
  (`word_size`/`num_words`/`max_word`/`word_base` are inherited from `mac_unix`).
* `RE_MAC_FORMATS` is the original list of nine `re.IGNORECASE` compiled
  patterns, built with Python's `re` from the same pattern text (including the
  two-character `\.` escape for the Cisco/dotted form).
* `valid_str` runs `regexp.findall(addr)` over `RE_MAC_FORMATS` and returns
  `True` on the first non-empty result. The `TypeError` that `findall` raises
  for a non-string argument is caught per pattern and ignored, exactly like the
  original `try/except TypeError: pass`; any other error propagates unchanged.
* `str_to_int` checks `isinstance(addr, str)` first (raising
  `TypeError('%r is not str() or unicode()!' % (addr,))` otherwise), then takes
  the first non-empty `findall` result, wrapping a non-tuple match into a
  1-tuple, and uses the original word-count branches (6/3/2/1, else
  `AddrFormatError('unexpected word count in MAC address %r!' % (addr,))`).
  Group → integer conversion reproduces
  `int(''.join(['%.2x' % int(w, 16) …]), 16)` by formatting each group with
  `'%0Nx' % int(word, 16)` and converting the concatenation with `int(..., 16)`
  (the 1-word/bare branch uses width 12, the 3-word Cisco branch width 4, the
  2-word PostgreSQL branch width 6). Error messages are built from the same
  `%r` text and the exceptions are instances of the genuine
  `netaddr.core.AddrFormatError`.
* `int_to_str` resolves the default dialect from the live module's `mac_eui48`,
  obtains the words by calling the module-level `int_to_words(int_val, dialect)`
  (so rebinding that global is observed, as in CPython), then applies
  `dialect.word_fmt % word` (via `operator.mod`) and `dialect.word_sep.join()`.
  Custom dialects/subclasses with custom `word_fmt`/`word_sep` therefore work.
* `int_to_packed` reproduces `int_val >> 32` / `int_val & 0xFFFFFFFF` with Python
  operators and then calls `struct.pack('>HI', …)`, so `struct.error` ranges and
  messages are unchanged. `packed_to_int` calls `struct.unpack('>6B', …)` and
  folds the six bytes in Rust (48-bit result, no truncation).
* The generic strategy helpers (`valid_words`, `int_to_words`, `words_to_int`,
  `valid_bits`, `bits_to_int`, `int_to_bits`, `valid_bin`, `int_to_bin`,
  `bin_to_int`) live in `netaddr/strategy/__init__.py`, a different module that
  is outside this task's Phase 1 scope. The port keeps the original call shape
  and attribute-access order (`dialect.word_size`, `dialect.num_words`,
  `dialect.word_sep`, `width`) and delegates the call, so arbitrary Python
  integers, duck-typed word sequences and the original exception types are
  preserved (no u128 truncation, no OverflowError from Rust conversions).

## Module-global semantics

The original functions read module globals at call time. The port reads
`netaddr.strategy.eui48.<name>` at call time for `mac_eui48`,
`DEFAULT_DIALECT`, `RE_MAC_FORMATS` and `int_to_words`, so rebinding/replacing
those module attributes is still honoured.

## Verification evidence

From the harness verification attached to this task (before this fix round):

* `cargo check --locked --offline` — clean.
* `cargo clippy -- -D warnings` — clean.
* isolated `maturin build --locked --offline` — wheel built for CPython 3.12,
  macOS x86_64.
* mapped tests — `328 passed, 1 skipped`.
* native provenance — all fourteen functions in `netaddr.strategy.eui48` are the
  native objects from `netaddr._netaddr_rs.netaddr_strategy_eui48`.

In this writer session only the `mapped_tests` template is callable; the
`check`/`clippy`/`build` templates reject a selector ("this command has no
selector") and cannot be invoked, so the post-fix Rust source could not be
recompiled here. Between the two rounds the edits are: `valid_str`/
`str_to_int` now share the upstream `findall`/`TypeError` loop shape (one shared
`str_is_valid`/`match_words` helper pair instead of an `isinstance` short-cut)
and `int_to_str` now goes through the module-level `int_to_words` global. The
`tests/characterization/test_eui48.py` selector was re-run through the harness
template and still reports `10 passed`.

## Deviations (`// PORT NOTE:` in the Rust source)

1. `int_to_packed`, `packed_to_int` and the `%`-formatting/`int()` conversions
   use Python's `struct`, `operator` and `builtins` through PyO3. This is
   deliberate boundary-semantics delegation (identical `struct.error` messages
   and formatting rules for custom dialects) and is not a call into the ported
   module's original Python code.

No other behavioral deviations are known: the earlier `valid_str`
non-string short-cut and the `int_to_str` direct dispatch to
`netaddr.strategy.int_to_words` were removed in this round.

## Blocker: harness differential step

The differential step fails before any test executes:

```
ERROR: found no collectors for .../runs/bundle/differential_test.py
ERROR collecting .
E   PermissionError: [Errno 1] Operation not permitted: '/Users/nishan/portLab'
```

The differential command runs `pytest -c /Users/nishan/portLab/pyproject.toml …
runs/bundle/differential_test.py`, which makes the controller directory
`/Users/nishan/portLab` the rootdir; pytest then tries to collect that directory
and the sandbox profile denies `file-read` of it (the profile only permits the
task tree, `harness` and `upstream` subpaths). Nothing in the declared outputs
participates in that failure — collection errors occur before the module under
test is imported, and the mapped tests, provenance and build steps all pass.
Needs a harness-side change (collect the differential with a rootdir inside the
task tree, e.g. `-c <task>/pyproject.toml` as `mapped_tests` does, or grant
read access to the controller directory). The differential parity itself
therefore could not be observed for this round.

## Limitations

* Pure-Python subclasses of the dialect classes keep working (attribute lookup
  goes through the class), but instances of the dialect classes are not used by
  the library itself, matching upstream.
* Runtime behaviour beyond the listed mapped tests was not executed locally;
  see the harness evidence and the blocker above.
