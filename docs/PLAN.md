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
The following ranked-search limits describe the legacy direct acceleration
workflow. `init` uses the cumulative policy documented below.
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

Native-call accounting keeps the initial smoke invocation and two subsequent
fresh-input warm invocations as separate `cold-warm-v1` receipts. The initial
receipt preserves lazy setup calls, outputs, fallback checks and export
provenance. The two warm receipts must agree with the reference behavior and
the same recurring native-call contract; that contract governs timed batches.
Startup-only helpers remain declared and reviewed, but their one-time calls
are not required on every warmed invocation. Every phase retains route proof;
missing native execution, fallback violations and unstable warm counts fail.
Final acceptance still verifies all 405 pairs against the frozen warm contract.
Warm call counts cover execution and configured result consumption, matching
timed batches; fixture setup, projections and observation hooks are excluded.
The legacy timed baseline also retains separately measured reference smoke
phases, bound to the same source, wheel, workload and runner fingerprints.

Failed cumulative runs retain the complete workspace snapshot as well as logs:
candidate files, Git checkpoints, session counters and the SQLite billing/tool
ledger. Their original terminal outcome remains intact; they require a
diagnosed controller continuation rather than automatic retry. Paused-run
recovery retains its existing exact-bundle checks. Collection also exports a
separate usage summary and minimal billing ledger so costs survive independently
of verbose logs. Keep the latest failed attempt available until successful
acceptance or an explicit request to discard its resumable work.

Cumulative budgets are configured under `[cumulative]`: `repair_attempts = 2`
for non-review repairs and `review_repair_attempts = 2` for independent review.
Legacy ranked-search limits do not control this workflow.

Porting, repair, and review use reasoning-enabled DeepSeek Flash through
the Anthropic SDK. Native dispatch must preserve subclass and public-method
overrides and guard the actual argument representation. Independent offline
review witnesses can define restricted builtin subclasses with public method
overrides, so reviewers can reproduce narrowed-native-type failures and send
their concrete receipts to repair.

Writers retain the archived required save_progress gate. Newly covered source
bytes, changed edits, checkpoints, and distinct validation inputs count as progress;
overlapping or differently paginated copies of the same file version do not reset
the 12-turn inactivity allowance. After 24 turns without a new edit, checkpoint,
or validation, reads pause until implementation or validation advances. Compaction
retains a source coverage ledger, the latest progress and diagnostic receipts.
Both allowances and the session cap survive restart and compaction.
Writer failures remain implementation failures, and unmeasured
skips are exploration outcomes, never measured no-speedup conclusions.

Repairs use the same native routing protocol as initial implementations. Their
smoke/diagnose tools inspect the combined frozen workload, rather than the last
packet. A completed repair must declare its current native entry points and pass
output and route verification before promotion and broad timing. Failed or invalid
repairs remain historical checkpoints; the controller restores only their granted
outputs through new commits before another bounded attempt. Interrupted sessions
remain paused with their tool ledger intact. No failed attempt silently updates
the candidate while leaving an older boundary contract active.

Validated witness source is retained inside each hash-bound witness receipt.
Behavioral findings become controller-owned regression probes for the remainder
of the run. Repair workers use the named `replay_review_witnesses` command;
they cannot replace the probes or expected reference outcomes. Repair promotion
and subsequent independent review require fresh matching replays on the current
wheel, including after performance edits. Stale historical receipts remain
provenance and never serve as proof that the new wheel is fixed. Full structured
review findings reach the fixer without dropping the beginning of long reports.

Unanswered API timeouts may restart the same worker run up to
`api.timeout_restarts` times (default 2, validated range 0–5). The SQLite tool
ledger, progress counters, checkpoints and uncertain cost reservations survive;
pending tool mutations prevent automatic recovery. Output truncation, budget
pauses and provider HTTP errors do not trigger this timeout policy.

Paused cumulative jobs archive a hashed recovery snapshot before the normal
pickup/upload/delete lifecycle. `cloud resume JOB --live` can restore that
snapshot to one replacement VM using the exact pinned harness, configuration,
dependency state and install path. It retains the run ID, Git history, dirty
outputs and session limits. Parent/child job links prevent duplicate restores.
Old-machine timing caches and approval are invalidated, prior evidence is kept,
and correctness, review and final measurement run again. An unfinished review
keeps only its remaining turn allowance. Legacy archives without a full recovery
snapshot cannot be reconstructed into a resumable workspace automatically.

Stopped cumulative candidates can also be continued after a diagnosed harness
fix with `cloud resume JOB --live --repair-reason "diagnosis"`. This pins the
current harness bundle and attests the previous/new runtime identities. Project,
workload, configuration and dependency identities cannot change. The original
failure remains in history; a new continuation event reopens the same saved
candidate. Repair counts, session limits and uncertain billing remain charged.
All old-machine timing and approvals are invalidated before verification resumes.
Recovery prepares the private build-hook interpreter in the trusted controller
before starting the read-only worker unit. Worker CLI exceptions propagate to
the worker wrapper so their diagnostics and terminal SQLite state are retained
and a failed snapshot can still be captured.
An explicitly selected `--candidate-checkpoint` may reapply an ancestor's
granted outputs through new controller commits. It preserves the rejected
attempt, spent repair counts and turn limits, and reruns verification and review.
Writer compaction retains validation verdicts, wheel hashes and actual changed
paths before large raw receipts so a completed repair is not mistaken for an
untouched candidate.

Recovery excludes Cargo target caches under controller-owned run directories;
installed dependencies, source, checkpoints and evidence remain recoverable.
If pickup is interrupted, a complete transcript with a recorded whole-file hash
can extend a prior canonical SQLite backup. Reconstruction requires an identical
canonical event prefix, paired tool inputs/receipts and a stopped terminal state;
pending tools, changed receipts and reordered or corrupt history are rejected.
The reconstruction is recorded explicitly and invalidates acceptance evidence.

An explicit `--repair-attempts N` on a diagnosed default-config continuation can
add one to three non-review attempts. It pins a per-run configuration inside the
new source bundle; repository defaults and spent counts remain unchanged. Other
models, session caps, review limits, timing and confidence gates cannot change.
Performance repair may return a regressing micro-boundary to its original Python
path while preserving exports, explaining the deferral and verifying the current
native contract. Retained useful accelerations remain in the same candidate.

Warm smoke probes compare the extension's fast counter with independently
profiled C entries over the same execution region, excluding setup and output
observation. A missing or overlapping counter is a correctness repair diagnostic
before independent review and final sampling. Packet counters must be disjoint;
adding cumulative packet totals can otherwise count an earlier entry repeatedly.

Archive progress and failure have a separately committed Postgres status record,
independent of the large artifact transaction. Upload deadlines remain bounded;
late completion cannot overwrite a recorded timeout. Failed or incomplete
archives are explicit, and deletion does not imply successful archival. If the
database is unreachable, status stays unverified rather than claiming success.
Deleted-VM snapshots clear stale active/running fields while retaining the
detailed workflow outcome. Three-pair diagnostics show percentage improvement
and per-case nanosecond timings without changing the gates.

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
