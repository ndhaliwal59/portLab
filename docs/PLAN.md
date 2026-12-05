# Implementation scope

The product is a single-worker library acceleration harness. It prepares a
pinned Python library, profiles it, and speeds up reviewed hotspots. The earlier
netaddr module-port track is retired.

DigitalOcean is the primary execution runtime. Offline implementation and
fake-client validation do not create a live droplet. `init LIBRARY` is the live
command: the laptop starts one droplet and the VM controller, then only stores
logs. The VM controller deletes that droplet when the job finishes. Stopping
the laptop after the controller is active leaves the job running. Stopping it
before the controller is active deletes the droplet.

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
Profiling and research remain offline and sandboxed. A separately reviewed
workload manifest must be frozen before performance baselines are measured.

SQLParse and Construct remain validation pilots for the shared workflow.
Existing pilot worktrees, guides, decisions, and reports remain historical
evidence; they do not automatically establish generic-harness readiness. The
project contract and PEP 517 project-wheel path are generic, while the initial
native-port adapter is still PyO3/maturin. Missing tests, unsupported backends,
and unavailable locked artifacts stop with a specific blocker instead of
starting an unsafe edit loop.

Live DigitalOcean proof uses one explicitly invoked, guide-approved droplet
and one worker. A completed library run requires matching behavior, native
source review, source integrity,
installed-wheel validation and a fresh final benchmark of the exact reviewed
wheel. The named primary performance mix must improve at least 5% at 95%
confidence, and every timed workload must rule out a slowdown greater than 5%.
Correctness witnesses are checked separately and do not distort the aggregate.
Discovery keeps every positive source-backed library function. Rank follows
wall-weighted primary workload share. The writer attempts the file prefix covering
90% of that share, up to the file cap. Tags do not remove candidates. The run
stops early when wall-weighted library code is below the search-gate share of
primary time. Determinism holds for a recorded profile. Discovery does not
predict a speedup. The ordered search measures the whole batch, then
stops below the documented 1% measurable-work threshold.
Two measured search rounds without a supported 1% gain finish the session.
That session is not searched again for the same source, guide, configuration,
and workload fingerprints. A changed guide or workload is a new session.
A region that keeps gaining stops after three rounds; another hotspot is
opened only because a gain was retained. Before that plateau, a region that
fails verification is repaired up to three times and then skipped, and a
retained candidate still goes to review. A missed final confirmation gets one
repair and one fresh confirmation. A second miss stays unaccepted.
Parallel workers, queues, renewable leases, and distributed acceptance remain
deferred; the product uses one controller and one execution worker.

The cumulative early performance screen uses the archived accepted-run policy:
three paired process samples, a 1.03 packet median speedup threshold, and
per-pair packet regression limits. The broad primary mix uses three pairs;
three gains below 3% or a repeated per-case slowdown above 5% requests repair.
These are screening receipts, never final acceptance evidence. Final acceptance
still requires the unchanged 405-pair confidence gates.

Cumulative budgets are configured under `[cumulative]`: `repair_attempts = 2`
for non-review repairs and `review_repair_attempts = 1` for independent review.
Legacy ranked-search limits do not control this workflow.

Porting, repair, and review use reasoning-enabled DeepSeek Flash through
the Anthropic SDK. Native dispatch must preserve subclass and public-method
overrides and guard the actual argument representation. Independent offline
review witnesses can define restricted builtin subclasses with public method
overrides, so reviewers can reproduce narrowed-native-type failures and send
their concrete receipts to repair.

Writers retain the archived required save_progress gate. Distinct source-page
reads, edits, checkpoints, and validation inputs count as progress; repeats do
not reset the 12-turn inactivity allowance. Limits survive restart and context
compaction. Writer failures remain implementation failures, and unmeasured
skips are exploration outcomes, never measured no-speedup conclusions.

Discovery introspection accepts real functions and code objects, not dynamic
library attributes. Missing target call graphs block implementation. Explicit
packet supersession requires verified affected outputs, preserved exports and
observed replacement routes. Abandoned edits are restored by controller commits.

Database evidence includes an inventory with full hashes and chunk counts,
activity, transcript, report, witness receipts, final samples and provenance.
Download verifies the inventory before publishing files and reports missing
accepted-run evidence explicitly. Historical truncated rows remain legacy data.

Independent reviews retain a compact source-coverage and witness ledger across
context compaction. Invalid witness syntax is an inconclusive tool failure,
never evidence of equivalent library behavior. The last six review turns are
reserved for a structured verdict. A reviewer can explicitly report missing
evidence as inconclusive; that cannot approve a candidate or start acceptance
timing. Exhausting the review budget never implies approval.

## Paired benchmark runtime note

The 2026-11-11 DigitalOcean slugify trial spent a mean of 386 seconds in each
of eight paired `benchmark` commands. Each command measured five workloads in
27 fresh reference/candidate process pairs, launching an isolated interpreter
per workload and process sample (270 benchmark subprocesses per command, with
nine timed batches inside each subprocess). The eight candidate wheel hashes
were all different, so reusing a prior result would not have been valid. No
low-risk runtime shortcut was identified: combining workloads in one process
would change their isolation and cache state, while lowering repetitions would
change measurement precision. Keep the confidence and regression gates intact;
defer benchmark restructuring until a design preserves independent per-case
evidence and is validated against the current runner.
