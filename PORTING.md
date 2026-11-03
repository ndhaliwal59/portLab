# Python netaddr → Rust: Phase 1 contract

Status: draft, awaiting human review. Offline development and fake-client tests
may continue. Live porting requires a recorded approval of this exact guide.

## Oracle and scope

The target is netaddr 1.3.0, commit
85a7b25304732785ddee31be3a644a77a243a978, on Python 3.12.6 and macOS.
Tests and observed Python behavior are the oracle. Preserve quirks. Do not edit
upstream, test copies, doctests, fixtures, dependency locks, or the harness.
IEEE/IANA data and lookups remain the original Python implementation. Phase 1
ports small pure-function modules; the whole library is not yet Rust.

## Python semantics before Rust convenience

- IPv4 storage: u32; IPv6: u128; EUI-48/EUI-64: u64. These are storage choices,
  not permission to change what the Python boundary accepts or raises.
- Generic strategy helpers accept arbitrary Python integers. Use safe PyO3
  Python-native arithmetic where necessary; never truncate to u128 or turn a
  Python IndexError into a conversion OverflowError.
- Preserve booleans, floats, __index__, duck-typed sequences, argument defaults,
  keyword names, container types, and validation order where the source does.
- Import existing `netaddr.core` exception classes through PyO3. Do not create
  replacement exception classes. Preserve exception messages, especially when
  tests assert them, and compare exact messages in differential tests.
- Keep ZEROFILL, NOHOST, INET_ATON, INET_PTON and option combinations faithful.
  `std::net` parsers are not substitutes without demonstrated behavioral parity.
- Dialect classes are public and subclassable. Keep class attributes, custom
  subclasses, inheritance, and formatting semantics. Do not hardcode only the
  built-in dialects or replace public classes with opaque immutable objects.
- Match macOS socket-formatting behavior. Linux validation is a later phase.
- Python builtins and safe PyO3 object protocols may implement boundary
  semantics. Do not call `_orig`, load upstream source, invoke the old function,
  or use Python eval/exec as a hidden implementation of a ported function.

## File and binding contract

The task bundle contains the original source, API entry, allowed outputs, mapped
tests and generated differential tests. You may write only the declared Rust
module, shim and notes. A module implements:

```rust
pub fn register(m: &Bound<'_, PyModule>) -> PyResult<()> { /* bindings */ Ok(()) }
```

The harness registers it under `netaddr._netaddr_rs.<task_symbol>`. Keep names
aligned with Python. Export all required public functions, constants, classes,
and re-exported exception objects. Private Rust helpers may stay private.

Replace the live module with a thin binding shim, for example:

```python
from netaddr._netaddr_rs import netaddr_strategy_eui48 as _native
globals().update({k: v for k, v in vars(_native).items()
                  if k not in {'__name__', '__loader__', '__package__', '__spec__'}})
```

Archive files are created by the harness and are read-only. Differential
references execute pristine upstream in a different interpreter, since archived
modules can contain absolute imports that would contaminate an in-process oracle.
The handwritten int_to_words override is only a function-level sanity port.

## Rust rules

- Only pyo3 is an approved direct crate; its locked transitive dependencies are
  allowed. No dependency or build-script changes by workers.
- No unsafe, unwrap(), expect(), panic!, todo!, unimplemented!, assertions or
  unreachable! in library paths. Return PyResult and preserve the Python error.
- No Rust async, worker threads, processes, network, filesystem source loading,
  or dynamic source inclusion. Harness asyncio is separate from library code.
- Mark every deliberate deviation `// PORT NOTE:` and list it in the structured
  submission. A comment does not make a behavioral discrepancy acceptable.

## Worker/reviewer protocol

Use read_file, write_file, named run_cmd templates, commit_file, submit_result.
There is no arbitrary shell or Git tool. commit_file asks the harness to make a
local, file-scoped checkpoint on the task branch. No push or history rewriting.
Accepted tasks become a new squash-merge commit; checkpoint history remains.

Run checks frequently and fix errors grouped by file. Do not modify tests to
make them pass, suppress warnings globally, add blanket exception handlers, or
weaken verification. If a dependency or domain is missing, report a blocker.

submit_result must contain status (done/blocked/failed), files_changed,
deviations, blockers ({needs, reason}), and notes. Completion is a claim for the
harness to verify, not permission to skip tests. Test commands have fixed paths,
timeouts, and truncated model-visible output. Budgets span writing, fixes, and
review; do not try to evade them with additional sessions or background jobs.

The harness runs check, Clippy -D warnings, an isolated maturin wheel build and
extension installation, mapped tests, native provenance, differential tests,
and all upstream tests/doctests, followed by source-integrity checks. Installing
only the task wheel's extension avoids changing the controller's interpreter.

The reviewer receives a fresh conversation with source, final output/diff and
test evidence, never writer conversation history. Check semantic gaps, exception
identity, integer bounds, invalid inputs, subclassing and hidden fallbacks.
Use submit_review with approve/changes_required and located, actionable issues.
At most two fix rounds follow. Approval is impossible with unresolved issues.

## Reproducibility and evidence

Record failures and limitations honestly. Fake-client sessions prove harness
control flow, not model quality. Only three real independently reviewed module
runs on this Mac can establish the M5 cost/time and reliability baseline.
Linux, Docker, VMs, DigitalOcean, queues and parallel orchestration are deferred.
