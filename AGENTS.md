# PortLab

Build a single-worker library acceleration harness. The live workflow is one
command: `.venv/bin/python -m harness.cli init LIBRARY`. It pins the current
release, chooses a test profile, starts one DigitalOcean droplet, and starts
the controller on that droplet. The laptop then only stores logs. The VM
controller deletes the droplet when the job finishes. If the laptop stops
before that controller is active, the laptop deletes the droplet. After the
controller is active, stopping the laptop does not stop the job.

- Keep model tools path jailed. Commands are named templates, never shell text.
- Keep API keys in the controller environment, outside subprocesses and logs.
- Agent libraries: Anthropic SDK only; no agent frameworks or Claude Code.
- Worker checkpoints are harness-owned commits on isolated branches. No push,
  reset, rebase, amend, or force operations. Acceptance uses a squash merge and
  preserves checkpoint history.
- Build and test offline with fake clients where practical. A live run is
  `init LIBRARY`. DigitalOcean is the primary single-worker runtime. The VM
  controller deletes the droplet when the job finishes.
