# PortLab

Build a Mac-only, single-worker Python-to-Rust porting harness. Read PORTING.md
before changing a port. Run `.venv/bin/python -m harness.cli --help` for commands.

- Upstream is netaddr 1.3.0; never modify `upstream/` or upstream tests.
- Keep model tools path jailed. Commands are named templates, never shell text.
- Keep API keys in the controller environment, outside subprocesses and logs.
- Agent libraries: Anthropic SDK only; no agent frameworks or Claude Code.
- Worker checkpoints are harness-owned commits on isolated branches. No push,
  reset, rebase, amend, or force operations. Acceptance uses a squash merge and
  preserves checkpoint history.
- Build and test offline with fake clients. Live proof runs require an explicit
  invocation and guide approval. The single-worker DigitalOcean backend may be
  implemented and tested offline before the Mac proof; live droplet proof and
  production use remain behind the documented Mac proof gate.
