Optimize the already ported module using the attached measured performance
evidence. Continue the existing task branch; do not port it again. Find the
largest measured costs (especially unnecessary Python/Rust boundary crossings),
form a specific hypothesis, change only the allowed outputs, run the fixed
benchmark template, and inspect its evidence. It rebuilds in release mode and
reruns every behavior gate before measuring. The controller compares against the
original accepted port and will feed back regressions for another iteration.

Preserve all upstream behavior, including bool/float coercions, exact exception
types/messages, custom dialect classes, arbitrary-sized integers, subclass and
duck-typed protocols, and observable module-global rebinding. Safe exact-type
fast paths may use the existing semantics-preserving fallback for other inputs.
Do not cache mutable globals, regex lists, or dialect attributes in a way that
ignores rebinding. Never call the archived original or upstream implementation.
Keep fallbacks in this same Rust implementation. Do not change workloads,
thresholds, upstream tests, dependencies, harness code, or benchmark artifacts.

Use read_file, write_file, run_cmd, commit_file, submit_result. run_cmd accepts
check/clippy/build/benchmark without selector; mapped_tests may take an exact
mapped test file. Profile evidence measures Python calls, not Rust internals;
do not claim it resolves Rust-internal instruction costs. Submit concrete
bottleneck, intervention and observed before/after evidence in notes. A done
submission still requires fresh controller measurements and independent review.
