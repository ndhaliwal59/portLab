# Phase 1 implementation scope

M0: pin netaddr 1.3.0 and Python 3.12.6, establish the untouched baseline and
empty extension. M1: source graph, API map, test map, dependency order, coverage,
characterization tests and Rust stubs. M2: isolated differential testing and
one hand-written `strategy.int_to_words` sanity port. M3: draft PORTING.md.
M4: direct Anthropic SDK worker, constrained tools, budgets, persistence,
verification and separate reviewer sessions, tested with fake clients.

The user authorized implementation through M4 without intermediate pauses.
Guide review gates live porting, not offline implementation. Paid three-module
proof runs are deferred. Linux, Docker, VMs, DigitalOcean and orchestration
remain deferred until the Mac proof succeeds.

Workers have no shell or git access. `commit_file` requests are executed by the
harness as local checkpoints on an isolated task branch. Acceptance creates a
new squash-merge commit and preserves all checkpoint history. Never push,
reset, rebase, amend or force.
