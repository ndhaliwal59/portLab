# EUI-48 performance continuation

This continues accepted task c0d2384c567f on its original checkpoint branch.
The original port was not restarted. Performance-agent experiments and their
checkpoints remain in history; acceptance uses only the final verified delta.

## Measured bottlenecks and retained changes

The release baseline covers 30 fixed workloads and all 14 functions. It exposed
Python/Rust dispatch overhead, especially packing and string conversion.

- int_to_packed uses PyO3 rshift/bitand protocol operations instead of importing
  operator and calling its wrappers. It still calls struct.pack and preserves
  subclass hooks, range errors and patched struct behavior.
- str_to_int constructs one Python format template per call and uses its rem
  protocol. builtins.int calls and live regex globals remain observable.
- int_to_str uses fmt.rem per token, retaining live int_to_words and dialect
  reads. Results stay in a Python list, preserving reverse object destruction
  if a custom iterator fails.
- valid_str now includes both findall and len in its per-pattern TypeError
  handler, as upstream does. str_to_int continues to propagate that TypeError.

No hardcoded parser, builtin-dialect formatter, mutable-global cache, exact-type
helper shortcut, or original-source fallback is part of this candidate. Generic
strategy helpers remain delegated outside this module's porting scope.

## Evidence and limitations

The controller retains raw samples, source/workload hashes, build/provenance
checks and profile data under runs/bundle/performance. The immutable SQLite
performance_baseline, performance_candidate and performance_comparison events
are the quantitative authority; timing values vary between measurements.
Acceptance requires both raw and upstream-normalized improvement, behavior
verification, protocol probes, and a fresh independent review. Equal-weight
microbenchmarks do not establish application throughput or a whole-library gain.

This was a controller-assisted continuation: the performance agent proposed and
measured the dispatch changes; controller review reproduced a destructor-order
regression and retained Python-list construction, and independent review found
the valid_str exception-scope issue. This is not an autonomous M5 reliability run.

## Boundary semantics

Python numeric/string protocols, builtins and struct are used deliberately to
preserve the original Python boundary. PORT NOTE comments document these calls.
Upstream source, upstream tests, dependencies, shim and registration are unchanged
by this performance delta.
