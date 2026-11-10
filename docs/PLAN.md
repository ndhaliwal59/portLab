# Phase 1 implementation scope

M0: pin netaddr 1.3.0 and Python 3.12.6, establish the untouched baseline and
empty extension. M1: source graph, API map, test map, dependency order, coverage,
characterization tests and Rust stubs. M2: isolated differential testing and
one hand-written `strategy.int_to_words` sanity port. M3: draft PORTING.md.
M4: direct Anthropic SDK worker, constrained tools, budgets, persistence,
verification and separate reviewer sessions, tested with fake clients.

The user authorized implementation through M4 without intermediate pauses.
Guide review gates live porting, not offline implementation. Paid three-module
proof runs remain outstanding. The single-worker DigitalOcean backend and its
Linux sandbox may be implemented and tested offline with fake clients before the
Mac proof. A live droplet proof and production use remain gated on the Mac proof
below; no live droplet is created by offline validation.

Workers have no shell or git access. `commit_file` requests are executed by the
harness as local checkpoints on an isolated task branch. Acceptance creates a
new squash-merge commit and preserves all checkpoint history. Never push,
reset, rebase, amend or force.

## General library workflow and scale-out gate

The intake coverage increment adds contract v3, PDM/uv backend registration,
declarative dependency profiles and source mappings, sandboxed metadata hooks,
and independently locked build/execution environments. See [INTAKE.md](INTAKE.md)
for preparation, explicit configuration upgrades, blockers, and offline fixtures.

The generic project interface is `prepare TARGET [--version VERSION]
[--workload PATH] [--resolve-dependencies]`, followed by human review,
`baseline-project PROJECT_ID`, `profile-project PROJECT_ID`, and
`accelerate PROJECT_ID --live`. Intake pins the normalized source tree, copies
reference and candidate trees into an isolated project repository, records a
versioned project contract, and hashes its configuration and dependency lock.
The project wheel is built through a PEP 517 frontend; the PortLab PyO3 wheel is
built separately and merged into one installed wheel. The initial contract
supports flat, `src`, namespace, multiple-package, and single-module layouts,
with setuptools, Hatchling, Flit Core, Poetry Core, maturin, and mesonpy declared
as accepted build backends. Dependency resolution is an explicit preparation
step; later builds and test runs use local locked wheel artifacts. Baseline
tests run against the installed reference wheel in an isolated interpreter.
Profiling and research remain offline and Mac-sandboxed. A separately reviewed
workload manifest must be frozen before performance baselines are measured.

SQLParse and Construct remain validation pilots for the shared workflow.
Existing pilot worktrees, guides, decisions, and reports remain historical
evidence; they do not automatically establish generic-harness readiness. The
project contract and PEP 517 project-wheel path are generic, while the initial
native-port adapter is still PyO3/maturin. Missing tests, unsupported backends,
and unavailable locked artifacts stop with a specific blocker instead of
starting an unsafe edit loop.

The Mac proof gate remains: both pilots pass their full reference suites,
differential behavior and native-path proof, source integrity and fresh
independent reviews, and installed-wheel validation; three live independently
reviewed Mac optimization runs include both pilots; at least one frozen workload
has a confidence-supported runtime or peak-memory gain of 5% or more; and every
frozen workload remains within 5% regression in both metrics. The ordered search
must also stop below the same conservative 5% threshold. Until then, DigitalOcean
is limited to implementation and offline/fake-client validation. Its first
permitted live proof is one explicitly invoked, guide-approved droplet and one
worker. The controller creates a per-job SSH key, keeps credentials local until
an explicitly approved live run, and collects hash-verified evidence before
deleting a successful droplet. Parallel workers, queues, leases and distributed
acceptance remain deferred; they require separate fake-client concurrency,
timeout-recovery, duplicate-launch, artifact-integrity, checkpoint-preservation
and safe-acceptance validation.
