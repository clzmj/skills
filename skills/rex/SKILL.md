---
name: rex
description: Manage Rex sessions, tabs, panes and commands, start delegated Claude Code runs in Rex tabs with rex-run, and coordinate Claude agents.
---

Run `rex __internal skill` first and follow the guide printed by the installed
Rex CLI. If unavailable, start with `rex whoami --json`, `rex --help`, and
`rex COMMAND --help`.

For remote machine access and run tabs, read
[scripts/POLICY.md](scripts/POLICY.md). Use configured Rex connections directly
for other machines; never access them through SSH. For agent delegation, model
roles and the session registry, read
[scripts/COORDINATION.md](scripts/COORDINATION.md). Preserve normal permissions
and explicitly requested machines.

Pick every Claude model by role: spawn `rex-mechanical-worker`, `rex-worker`,
`rex-deep-worker` or `rex-reviewer`, or pass the model from
[scripts/claude_models.toml](scripts/claude_models.toml). The hook installer
installs those definitions for `claude-code`;
`uv run --script scripts/install_claude_agents.py` installs them alone.

Start every delegated Claude Code run with `rex-run`, in one of two modes:

- Mode 1, ticketed execution (coding and implementation):
  `rex-run --ticket PER-7` (or the `linear.app/clzmj` issue URL). It refuses
  without a verified Linear ticket record.
- Mode 2, unticketed planning or diagnosis:
  `rex-run --no-ticket --reason "..."`. It may read, and create Linear issues
  when Carlos asks; it may not edit files. It still fires `GROKBOT_CALLBACK`.

A Mode 1 run without `--review` may write only in its worktree, its `--add-dir`
directories, its run directory (`~/.local/state/egm/<label>`, for `DONE.md` and
`QUESTION.md`) and its scratch directory, which also holds its caches. `--review
--sandbox` limits a review's Bash to `--review-output` and a scratch directory. Bash runs in Claude Code's sandbox, which on Linux needs
`bubblewrap` and `socat`; without them `rex-run` refuses the run. It also refuses
(exit 17, `needs_input` on stdout) while the `HEAD` or the disk of the worktree or an
`--add-dir` differs from `origin/main` in protected files such as `.claude/settings.json`;
only a person decides to pass `--accept-protected <sha>`. A run cannot change any
`.claude`, `.codex` or `.agents` directory, instruction file, or file that the
instructions name with `@path`, even in code; an import of a file outside the checkout,
or one that cannot be read, refuses the launch. A file that an `@path` names but that is
not there is removed if the run creates it without committing it. `git push`,
`git fetch`, `docker compose` and, on macOS, some `gh` and `glab` subcommands run
outside the sandbox. See [scripts/README.md](scripts/README.md#write-limits-of-a-ticketed-run)
for the allowed paths, the reasons and the gaps.

Related runs share a window of panes: `--group <repo>-w<wave>` for wave runs, and
`--beside <block_id>` to put a review or fix next to its implementing run.
Panes are kept even; after closing one by hand, run `rex-run --rebalance`. See
[scripts/README.md](scripts/README.md#panes---group-and---beside).

The installed hooks block other ticketless bot and Rex sessions. See
[scripts/README.md](scripts/README.md#ticket-guardrail).

A finished run's own tab closes on `DONE.md` plus a clean Stop, never on a plain
Stop. See [scripts/README.md](scripts/README.md#closing-a-finished-runs-tab).

Install the independent hooks from this skill's directory:

```sh
uv run --script scripts/install_hooks.py
```

Pass `--agents claude-code`. The installer
copies this skill's runtime to `~/.local/share/agent-tooling/rex`, preserves
unrelated hooks and settings, removes the job-tab and retired lifecycle hooks that
older installs added, and leaves Python tooling hooks unchanged. Review
changed hooks in the host's `/hooks` menu. See [scripts/README.md](scripts/README.md)
for runtime state and verification details.
