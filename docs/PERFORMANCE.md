# Performance continuation

Behavior remains the acceptance gate in PORTING.md. Performance is an additional
controller-owned measurement and optimization phase; it does not restart a port
or relax its semantic contract. The original PORTING.md and its exact approval
remain unchanged.

For an existing accepted run:

```
.venv/bin/python -m harness.cli benchmark RUN_ID
.venv/bin/python -m harness.cli optimize RUN_ID --live
```

Set `PORTLAB_STATE_DB` in the controller environment to use the existing USB
database. Load the API credential only in the controller environment. `benchmark`
is offline; `optimize` requires explicit live invocation and the exact recorded
porting-guide approval. Models use the Anthropic SDK directly; the default
performance role uses DeepSeek Flash through its compatible endpoint.
Thinking mode is explicitly disabled by default. Truncated responses pause
without executing partial tool batches; adjust the response settings and resume
the same session rather than repeatedly spending responses on truncated output.

The fixed suites cover all 14 functions in netaddr.strategy.eui48 and a focused
function task for netaddr.ip:cidr_merge. The latter includes mixed IPv4/IPv6,
adjacent, sparse and duplicate-heavy batches at several sizes. Function-scoped
tasks retain the rest of the original Python module and override only the
selected function with the compiled binding. Unsupported targets fail
explicitly. Workers cannot edit cases, gates or evidence.

Each measurement rebuilds a release extension, runs all existing behavior,
provenance, source-integrity and dependency gates, and then benchmarks pristine
upstream and the candidate in separate sandboxed interpreters. Python call
protocols are also compared in 40 adversarial probes, including numeric
subclasses, buffers, custom formatting, rebound globals/builtins and struct calls.
These checks are outside the timed regions. Python call
overhead is included; build/import/profile time is excluded. Workloads are warmed
up, loops calibrated to 15ms, and nine samples collected with alternating
interpreter order and shuffled case order. GC is disabled only inside timed
regions. Raw samples, medians, bootstrap 95% intervals, environment, workload
hashes, source fingerprint and Python call profiles are retained in
`runs/bundle/performance/` within the existing task worktree. Python profiles do
not resolve Rust-internal costs. These equal-weight microbenchmarks are not an
application throughput claim; thermal/load effects can still influence results.

The performance agent receives the baseline and bottlenecks, can edit only the
existing task outputs, and may invoke the fixed `benchmark` command template.
That command verifies and rebuilds before timing, so a stale extension cannot
serve as evidence for changed source. The controller independently remeasures
each submission. The default gate requires at least 3% geometric-mean improvement
over the accepted Rust baseline, with the overall 95% interval above 1x, and no
case slower by over 10% whose 95% interval supports a regression. Sampling noise
is reported; no absolute wall-clock assertion enters unit tests. Both raw
latency improvement and improvement normalized to the concurrently measured
upstream reference must pass, to reduce machine-wide load/thermal drift effects.
Worker parity failures become structured feedback for another round. Permanent
EUI-48 characterization tests also cover TypeError from regex-result length and
reverse destruction of partial formatting results when an iterator fails.

At most three optimization rounds receive measured failures or reviewer
findings. Behavior, performance, and a fresh independent review must all pass.
An unsuccessful candidate remains on the task branch and is never integrated.
The performance subworkflow uses the same run ID, budget ledger and checkpoint
branch; the original accepted port receipt remains immutable. Checkpoints are
preserved. Only the delta since that receipt is squash-accepted onto the unchanged
integration base. A completed continuation is idempotent; interrupted phases
resume without replaying completed model sessions or starting the porter again.
