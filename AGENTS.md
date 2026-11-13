# PortLab

Build a single-worker library acceleration harness. The live workflow is one
command: `.venv/bin/python -m harness.cli init LIBRARY`. It pins the current
release, chooses a test profile, starts one DigitalOcean droplet, and deletes
that droplet when the command finishes or is interrupted.

- Keep model tools path jailed. Commands are named templates, never shell text.
- Keep API keys in the controller environment, outside subprocesses and logs.
- Agent libraries: Anthropic SDK only; no agent frameworks or Claude Code.
- Worker checkpoints are harness-owned commits on isolated branches. No push,
  reset, rebase, amend, or force operations. Acceptance uses a squash merge and
  preserves checkpoint history.
- Build and test offline with fake clients where practical. A live run is
  `init LIBRARY`. DigitalOcean is the primary single-worker runtime, and the
  droplet is deleted when that command ends.
