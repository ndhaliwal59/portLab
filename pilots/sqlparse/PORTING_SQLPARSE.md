# SQLParse 0.6.0 pilot contract

Status: draft. It authorizes offline work only. Any live model run needs a
review of this exact file and an explicit `--live` invocation.

## Target and boundary

The reference is the unmodified `sqlparse` 0.6.0 source distribution stored in
`vendor/sqlparse-0.6.0.tar.gz` (SHA-256
`113c35c75365ab9cc9c7231d68c6428fb11c085fc8e9eb1ad659b7ddbf6cd2b9`). The
pilot output is a Rust/PyO3 implementation of the ASCII dollar-quoted/comment
span prepass used by `sqlparse.keywords.find_delimited_spans`. The Python
implementation remains the reference for non-ASCII text, and the Python
lexer/grouping/formatting code remains unchanged.

Never modify `reference/` or its tests. Changes belong in `candidate/`,
`native/`, and `test_native.py`. The Rust extension may use only the pinned
PyO3 dependency already available to this workspace; do not alter the main
project crate or dependency lock to make this pilot work.

## Behavior and verification

The Python API remains the oracle. Preserve opener positions, token types,
tags, closer ordering, and the on-demand delimiter matching behavior. Test
ASCII edge cases and deterministic randomized inputs against the original
function; non-ASCII inputs must use the reference path. Run the complete pinned
upstream test suite unchanged against the candidate.

Build offline with the workspace's pinned Rust toolchain. Record both isolated
prepass timings and full `parse()`/`tokenize()` timings. Warm imports before
measurement, keep build time out of timed sections, and retain every raw sample.
An isolated helper speedup is not evidence of an end-to-end win. Report full
parse results and limitations before recommending a wider port.

## Live-run gate

An M4/LLM proof is separate from this manual offline prototype. Before it runs,
the user must approve this exact guide and explicitly invoke the live task. Use
DeepSeek Flash through the configured Anthropic-compatible API endpoint only;
the key stays in the controller environment and never enters prompts, worker
subprocesses, transcripts, or logs. The current netaddr harness does not yet
accept SQLParse tasks, so do not claim a harness or model-quality proof from
this standalone pilot.
