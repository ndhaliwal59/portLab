# Project intake

Intake supports the existing setuptools, Hatchling, Flit, Poetry Core, maturin,
and meson-python backends, plus `pdm.backend` and `uv_build`. All use the same
PEP 517 frontend. Backend registration does not establish a percentage of PyPI
coverage or guarantee an acceleration opportunity.

Prepare source without model calls:

```console
.venv/bin/python -m harness.cli prepare PACKAGE --version VERSION
.venv/bin/python -m harness.cli configure-project PROJECT_ID --test-profile dependency-groups:test --resolve-dependencies
.venv/bin/python -m harness.cli configure-project PROJECT_ID --workload workloads.json
.venv/bin/python -m harness.cli baseline-project PROJECT_ID
```

`prepare --resolve-dependencies` combines source intake and environment
preparation when a test profile is unambiguous. Preparation explicitly downloads
binary dependency artifacts. Backend hooks run in the platform sandbox without
network access or controller credentials. Later builds, tests, profiling, and
workloads use the hashed local inputs offline.

`--subdirectory packages/example` selects one distribution in a source tree.
Contract and adapter file paths remain relative to the entire pinned tree.
Explicit mappings in packaging metadata take priority over import-name guesses.
`--adapter PATH` also accepts a partial contract override, for example:

```json
{
  "contract": {
    "tests": {
      "runner": "pytest",
      "roots": ["tests"],
      "files": ["tests/test_example.py"],
      "support_paths": ["test_helpers.py", "fixtures"]
    },
    "dependencies": {
      "test_profiles": {"manual:test": ["pytest>=8", "hypothesis"]},
      "selected_test_profile": "manual:test"
    }
  }
}
```

Supported declarations include local requirements-file `-r` includes and `-c`
constraints, standard dependency-group includes, test extras, setuptools extras,
PDM development groups, and literal Poetry development requirements. Profiles
remain separate. Tox profiles are translated only when dependencies and the
runner invocation are literal and require no extra environment setup. Nox code
is never evaluated: supply an explicit runner and dependencies instead.

Preparation discovers dynamic metadata and extra build requirements through
PEP 517 hooks, with wheel metadata as the fallback. If dynamic metadata exposes
multiple test extras, select `--test-profile metadata-extra:EXTRA` explicitly.
Required Python versions and pinned distribution identity are checked.

Build and execution dependencies have independent locks and virtual
environments; different versions of a dependency can coexist between them.
Pytest plugins come only from the execution environment. Suites run against
installed wheels with helpers and resources staged separately. Missing tests,
empty suites, source shadowing, unavailable artifacts, and unsupported setup
produce failures rather than a successful baseline.

Running `configure-project` explicitly upgrades the contract to version 3. Old
records remain readable, and previous configurations and artifact revisions are
retained. Configuration and lock changes invalidate existing approvals and
cached evidence. `--workload` freezes a replacement public-API manifest as a
hash-named artifact and includes its hash in the configuration hash, preserving
the prior manifest for historical runs. Review and approve the final
configuration after preparation.
Failed or interrupted preparation leaves the previous published configuration
and artifacts intact.

## Cumulative optimization

```console
.venv/bin/python -m harness.cli init LIBRARY --target-workload target.json
```

`--target-workload` is optional. It accepts a schema-version 1 workload manifest
with direct primary API calls into the selected project. PortLab validates the
manifest and pins its hash before provisioning. Discovery still selects the
broad acceptance mix. A direct case that matches an existing case shares its
measurement. The report shows the direct target and broad mix separately. New
direct cases also participate in the per-case slowdown guard.

New `init` runs follow one frozen queue in one checkout. The controller puts
target-linked work first and combines tasks that share implementation members.
It omits unlinked groups when their covered calls account for less than 0.5% of
the measured broad runtime, and applies the same cutoff to the measured work
of isolated functions. The writer checkpoints each packet before moving
on. After all packets, the controller runs the upstream suite and differential
checks on the installed candidate wheel, repairs failures in the same checkout,
and obtains independent review. The controller keeps repairing and rechecking
the candidate until correctness passes. If a session ends without an edit, the
controller rechecks the same checkpoint and gives any remaining failure to a
fresh session. A review requesting changes repeats correctness on the rebuilt
wheel. Once approved, the wheel is pinned by SHA-256 for the 405
paired process rounds. A candidate that misses the final gate is archived with
its evidence. Existing runs keep their recorded workflow when resumed.

## Speedup reporting

Project results, `benchmark`, `report`, and collected VM reports expose a
`speedup_summary` with both `overall` and `targeted_workloads`. For new `init`
runs, the target list corresponds to the supplied manifest. Historical reports
may list every primary workload. The complete comparison includes all timed cases.
Both reference and candidate times measure calls through the library's public
API against the installed wheels, including Python/native dispatch overhead.

The JSON call form remains shorthand for one module function. It can set
`consume_result: true` to include lazy iterator consumption in correctness and
timing. A frozen workload may instead declare a small scenario module with
`setup`, `run`, and `observe` functions. `setup(*args, **kwargs)` creates fresh
state outside the timed region, `run(state)` performs the operation, and
`observe(result, state)` returns the stable value to compare outside timing.
These functions are synchronous; async workloads are outside the initial
contract.
The module must be importable from the installed project in both reference and
candidate environments. Scenario source and inputs are part of the frozen
workload hash; the worker cannot alter them. Setup or observer failures stop the
run as fixture failures, separately from exceptions raised by the library.

The overall result is the sum of reference median runtimes divided by the sum
of candidate median runtimes for the named primary performance mix, with one
invocation of every frozen primary workload. Invalid-input, fallback, and
regression correctness witnesses remain in behavior checks but do not distort
the performance aggregate. It is not an average of speedup ratios, and it is
not a universal library/application speedup. A 95% interval bootstraps aligned
reference/candidate process rounds and sums the resampled medians across the
mix.
Final acceptance requires the aggregate lower confidence bound to support at
least 5% improvement and every timed workload's lower confidence bound to rule
out a slowdown greater than 5%; a confidence interval that crosses that limit
is inconclusive. This per-case guard also covers correctness witnesses even
though they do not enter the aggregate. The report names the mix and retains
each workload interval.

Historical results containing only ratios report the aggregate as unavailable;
deriving it requires the original reference and candidate timing samples.
Historical acceptance evidence is preserved unchanged.

## Offline validation

Prepare the small binary test corpus once, separately from running tests:

```console
.venv/bin/python scripts/prepare_intake_fixtures.py
.venv/bin/python -m pytest -q tests/test_intake.py
```

The preparation script downloads pinned PDM, uv, setuptools, wheel, and pytest
fixtures and records artifact hashes under `.toolchain/intake-fixtures/`.
Integration tests force resolution to those local wheels and execute actual
backend builds in the sandbox. They skip with a preparation instruction if the
corpus has not been prepared. They never download dependencies themselves.
The same script prepares platform-specific wheels on Linux; Linux sandbox
behavior is also covered by fake-backend regression tests.

CPython remains 3.12.6. DigitalOcean Linux wheel proof is `init LIBRARY`.
New compiler ecosystems, source-built dependencies,
system-package installation, arbitrary environment commands, and a large PyPI
audit remain outside this increment.

## Automatic workload selection

When `init` has no supplied workload, intake extracts a bounded set of public
calls and stateful operation sequences from the pinned tests. It understands
pytest parameter cases, unittest default function aliases and error contexts,
literal bytes and tuples, and package or single-module import layouts. Stateful
sequences describe constructors, public methods and attributes, indexing,
collection mutation, and observations as JSON operations. They do not execute
test source as generated Python or accept shell commands.

Before selecting the primary mix, the controller builds and tests the reference
wheel, then observes each candidate twice in separate sandboxed processes using
that installed wheel. Only successful, stable, observable results are eligible.
Rejected calls and their reasons are retained in
`runs/bundle/workload-selection.json`. Discovery cases receive the same screen,
with evidence in `discovery-workload-selection.json`. Screening can be reused
only when the source, dependency lock, installed files, inputs and runners match.

For operation scenarios (`scenario.kind = "operations"`), `setup` creates fresh
state outside timing and `run` performs the ordered operations. Values captured
by the sequence are serialized and compared after execution. Setup receives no
native call credit. The sampler also recreates consumed state between batches.
Scenario data is part of the frozen workload hash and cannot be edited by the
worker. Existing module-based `setup/run/observe` scenarios remain supported.

Automatic extraction uses supported straight-line test prefixes. A call
through a bound method or an imported attribute is timed work, and a custom
`assert*` records the same observation as `assertEqual`. A literal `for`
over `range` or a sequence of literals contributes its first value as its
own straight-line sequence. Extraction does not infer arbitrary fixtures,
callbacks, or asynchronous workflows, and it does not replay a whole loop.
A library without a successful observable case stops with a recorded
workload blocker; provide an explicit scenario manifest for such APIs.
Successful intake proves the selected workload is executable, not that it
represents every application or will produce a speedup.
