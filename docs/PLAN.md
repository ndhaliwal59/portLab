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

The generic project interface is `prepare TARGET [--version VERSION]
[--workload PATH]`, followed by human review of its generated project guide,
`profile-project PROJECT_ID`, and `accelerate PROJECT_ID --live`. Intake pins
the normalized source tree, copies reference and candidate trees into an
isolated project repository, discovers the package and tests, and records
source and guide hashes. Profiling is offline and Mac-sandboxed. Research
inventories CPU functions and allocation sites; a separately reviewed workload
manifest must be frozen before its baseline is measured. A performance
acceptance uses nine paired whole-public-API runtime and peak-RSS process
samples, a confidence interval, at least a 5% gain, and no greater than a 5%
regression on any frozen workload. Ordered search stops below 5% conservative
end-to-end expected gain.

SQLParse and Construct are validation pilots for the shared workflow. Existing
pilot worktrees, guides, decisions, and reports remain historical evidence;
they do not automatically establish generic-harness readiness. Current code
does not yet have a validated native-binding and wheel adapter for arbitrary
build backends. Such projects stop with a recorded blocker instead of starting
an unsafe edit loop.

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
