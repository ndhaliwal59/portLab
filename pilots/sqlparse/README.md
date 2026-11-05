# SQLParse Rust pilot

This pilot tests whether moving the dollar-quoted-span discovery in
`sqlparse.keywords.find_delimited_spans` to Rust improves parsing. The reference
release is vendored unmodified and pinned by archive hash in
`PORTING_SQLPARSE.md`.

The current result is deliberately narrow: the span prepass improves on a
large dollar-quote-dense input, while full parse gains remain small. See
`results/REPORT.md` and the retained raw JSON measurements.

To reproduce from the PortLab root, build the extension with:

```sh
RUSTUP_HOME="$PWD/.toolchain/rustup" CARGO_HOME="$PWD/.toolchain/cargo" \
  PATH="$PWD/.toolchain/cargo/bin:$PATH" \
  .venv/bin/maturin build --manifest-path pilots/sqlparse/native/Cargo.toml \
  --release --offline --interpreter .venv/bin/python --out pilots/sqlparse/wheels
```

Extract the wheel into `pilots/sqlparse/candidate`, then run:

```sh
PYTHONPATH=pilots/sqlparse/candidate .venv/bin/python -m pytest \
  --import-mode=importlib pilots/sqlparse/test_native.py \
  pilots/sqlparse/reference/tests -q
PYTHONPATH=pilots/sqlparse/reference .venv/bin/python \
  pilots/sqlparse/bench.py reference
PYTHONPATH=pilots/sqlparse/candidate .venv/bin/python \
  pilots/sqlparse/bench.py candidate
```

The recorded results exclude build and import time. Benchmark scripts warm up
before timing and retain raw samples in `results/`.
