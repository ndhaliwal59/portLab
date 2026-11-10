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

## Speedup reporting

Project results, `benchmark`, `report`, and collected VM reports expose a
`speedup_summary` with both `overall` and `targeted_workloads`. Targeted results
include every primary workload, alongside the complete per-workload comparison.
Both reference and candidate times measure calls through the library's public
API against the installed wheels, including Python/native dispatch overhead.

The overall result is the sum of reference median runtimes divided by the sum
of candidate median runtimes, with one invocation of every frozen workload.
It includes fallback, invalid-input, and regression cases. It is not an average
of speedup ratios, and it is not a universal library/application speedup.
Reported totals and workload IDs state the benchmark mix explicitly. A 95%
interval bootstraps timing samples independently within each workload and sums
the resampled medians. Targeted workloads retain their individual intervals.

This adds reporting without changing the acceptance gate or the frozen workload
contract. Historical results containing only ratios report the aggregate as
unavailable; deriving it requires the original reference and candidate timing
samples. Historical acceptance evidence is preserved unchanged.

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
behavior is also covered by fake-backend regression tests on Mac.

CPython remains 3.12.6. Live Linux proof remains behind the documented Mac proof
gate. New compiler ecosystems, source-built dependencies, system-package
installation, arbitrary environment commands, and a large PyPI audit remain
outside this increment.
