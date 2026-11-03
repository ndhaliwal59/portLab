# Milestone results

## M0

- Python 3.12.6, Rust 1.99.1, PyO3 0.29.0; dependencies locked.
- Pinned netaddr 1.3.0 source and work snapshot; original data files preserved.
- Empty `netaddr._netaddr_rs` imports from `work/netaddr/`.
- Baseline: 351 passed, 1 existing non-macOS skip; 352 collected, 5.51s pytest
  time and 7.57s including process startup and reporting.
- Reproduce: `python3 scripts/bootstrap.py`, then
  `.venv/bin/python -m harness.cli baseline`.
- Full logs, coverage JSON and JUnit XML: `runs/baseline/`.
- Assumption: use current Python-compatible test dependencies rather than the
  upstream development lock, whose older coverage release predates Python 3.12.
- Local storage was limited; the bootstrap reuses the installed stable Rust
  binaries under their exact version and disables debug/incremental build data.

## M1

- Analysis covers 20 modules in 19 dependency units. The explicit cycle is
  `netaddr.ip` / `netaddr.ip.iana`; it is grouped rather than silently flattened.
- Produced import graph, API map, test map, coverage summaries, dependency order,
  proof ranking, and per-module Rust binding skeletons in `docs/analysis/`.
- Added separate edge-case tests for shared strategy and EUI-48 functions.
  Original behavior includes accepting three short colon-separated MAC groups,
  returning false for non-string EUI validators, and rejecting negative word
  counts before iteration. These are recorded as compatibility requirements.
- Validation: 22 analysis/characterization tests pass; supplemental coverage
  contexts are in `runs/characterization/coverage.json`.
- Reproduce: `.venv/bin/python -m harness.cli analyze`; then
  `.venv/bin/python -m pytest tests/test_analysis.py tests/characterization -q`.
- Proof selection is a provisional dependency-first ranking of strategy units;
  it does not claim any full modules have been ported.

## M2

- Handwritten Rust `netaddr.strategy.int_to_words` is installed behind the live
  Python module. It preserves arbitrary Python arithmetic and validation order.
- Archived the original source. The actual reference oracle runs pristine
  upstream in a separate interpreter and asserts that no native extension loads.
- Added an explicit Hypothesis domain registry, test generator, typed JSON-lines
  oracle, native-provenance check and deliberate wrong-result detection test.
- Validation: 373 passed, 1 existing platform skip across upstream tests,
  doctests, characterization and differential tests; Clippy -D warnings passes.
- Reproduce: `python3 scripts/sanity_port.py`, then
  `.venv/bin/python scripts/local_check.py build`,
  `.venv/bin/python scripts/local_check.py clippy`, and
  `.venv/bin/python -m pytest tests/differential tests/characterization work --doctest-modules --doctest-glob='*.rst' --ignore=work/netaddr/_orig --import-mode=importlib -q`.
- This is one function-level port, not a complete module or an LLM proof run.

## M3

- Drafted the root PORTING.md and separate porter, fixer and reviewer prompts.
- Guide review remains pending. It gates live calls, while offline M4 work
  continues as authorized. No Anthropic calls have been made.
