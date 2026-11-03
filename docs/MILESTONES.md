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
