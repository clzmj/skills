---
name: rex
description: Manage Rex sessions, tabs, panes and commands, and keep substantial terminal work and Codex or Claude coordination visible in the existing main Rex session.
---

Run `rex __internal skill` first and follow the guide printed by the installed
Rex CLI. If unavailable, start with `rex whoami --json`, `rex --help`, and
`rex COMMAND --help`.

For visible command routing and remote machine access, read
[scripts/POLICY.md](scripts/POLICY.md). Use configured Rex connections directly
for other machines; never access them through SSH. For
agent delegation, session ownership, and scoped messaging, read
[scripts/COORDINATION.md](scripts/COORDINATION.md). Reuse the existing main Codex
Rex session; never create task or team sessions for visibility. Preserve normal
permissions and explicitly requested machines.

Pick every Claude model by role: spawn `rex-mechanical-worker`, `rex-worker`,
`rex-deep-worker` or `rex-reviewer`, or pass the model from
[scripts/claude_models.toml](scripts/claude_models.toml). The hook installer
installs those definitions for `claude-code`;
`uv run --script scripts/install_claude_agents.py` installs them alone.

Start every delegated Claude Code run with `rex-run`; it refuses without a
verified Notion ticket record, and the installed hooks block ticketless bot and
Rex sessions. See [scripts/README.md](scripts/README.md#ticket-guardrail).

A finished run's own tab closes on `DONE.md` plus a clean Stop, never on a plain
Stop. See [scripts/README.md](scripts/README.md#closing-a-finished-runs-tab).

Install the independent hooks from this skill's directory:

```sh
uv run --script scripts/install_hooks.py
```

Use `--agents codex` or `--agents claude-code` to select one host. The installer
copies this skill's runtime to `~/.local/share/agent-tooling/rex`, preserves
unrelated hooks and settings, and leaves Python tooling hooks unchanged. Review
changed hooks in the host's `/hooks` menu. See [scripts/README.md](scripts/README.md)
for runtime state, retention, and verification details.
