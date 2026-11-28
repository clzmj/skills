# Visible terminal work

Run important local commands in the existing main agent Rex session without waiting for a reminder. Reuse its Checks, Services, and Operations tabs; never create task or team Rex sessions for command visibility. This applies to servers, log followers, infrastructure plans and changes, deployments, builds, test suites, installs, migrations, and other substantial jobs. Keep quick searches, file reads, status checks, and edits in the ordinary agent tools.

Before the first important command, read the installed Rex skill. Resolve the main session from `REX_SESSION`, a stored provider/session binding, or the unique Rex session with a foreground Codex or Claude process. If resolution is ambiguous, stop and report the ambiguity. Choose a stable, descriptive task slug and run:

```sh
uv run --script ~/.local/share/agent-tooling/rex/rex_visible.py run --task project-task --kind test --quiet --cwd /absolute/project --command 'cargo test'
```

Use `--detach` for servers and log followers. Supported kinds are `server`, `logs`, `infra`, `deploy`, `test`, `build`, `install`, and `job`. The runner returns the session, pane, and status-file IDs, streams finite command output unless `--quiet`, and returns the actual exit code. A detached launch confirms creation only: capture the returned pane and check readiness separately. Read a detached job's status file for its exit code when it finishes.

Use `--quiet` for routine finite checks: the agent receives receipts while full output stays visible in Rex. Save a log artifact when it must outlive pane retention; read a short result summary or relevant warning/failure excerpt once. Omit `--quiet` when live command output is needed for a decision.

The runner uses the main session's Services/Checks/Operations tabs and splits a related owned tab into at most two panes. Preserve focus and unrelated sessions. Use the Rex CLI directly when the work needs a different layout, an interactive program, explicitly supplied environment values, or another specific existing session. Save IDs and verify the resulting layout. Commands run in the Rex server's local login-shell environment and supplied working directory; pass required environment settings explicitly, avoiding secrets in labels or unnecessary output.

Completed owned panes close automatically: successful finite checks after 30 seconds; failures and infrastructure/deployment commands after 120 seconds. Running servers and log followers remain until they exit, then close after the same respective delay. Use `--close-after SECONDS` to override; `--close-after -1` pins the pane open. Cleanup closes only explicitly owned panes and preserves unrelated work. The runner leaves failures visible during their retention window even if the agent finishes its turn.

The default destination is the local Unix-socket Rex server, even if an inherited Rex destination is remote. When the user explicitly requests another machine, use its configured Rex connection directly and verify its identity and working directory. Never use SSH, SSH tunnels, or SSH-based file transfer to access or control other machines; this rule does not restrict Git SSH authentication. The local runner does not support remote execution. Explicit machine requests take precedence.

If the requested machine has no Rex sessions, create one persistent primary machine workspace for execution and reuse it. This initial workspace is not a task or team visibility session; do not create additional sessions per task or team.

Keep the ordinary sandbox and approval flow. If Rex socket access is denied, request the appropriate tool escalation for the concrete command; report a blocked important command instead of silently running it elsewhere. Hooks only inspect and reject direct important shell calls; they never launch a command or grant approval. Treat them as a guardrail: custom scripts and specialized tool paths still require agent judgment. If creation times out, inspect sessions and returned IDs before retrying, especially for mutations.

## Run tabs

A `rex-run` tab runs one Claude session for one task. When the task is truly done, write `DONE.md` in the run directory and stop: `DONE.md` plus a clean Stop closes that run's own tab. A tab is never closed on a plain Stop, with background work or a scheduled wakeup still live, or with a `QUESTION.md` next to `DONE.md`. Review tabs are closed by hand. See "Closing a finished run's tab" in [README.md](README.md).

## Reviewer runs

With `GROKBOT_REVIEW=1` and no `GROKBOT_REVIEW_OUTPUT`, the guard hook denies every file write, on purpose. Start reviewers with `rex-run --review --review-output DIR`. A hand-written reviewer launcher must export both before starting `claude`, and pass `--setting-sources user` so the worktree under review cannot disable the hooks:

```sh
unset GROKBOT_AUTOCLOSE  # Reviewer tabs are closed by hand.
export GROKBOT_REVIEW=1
export GROKBOT_REVIEW_OUTPUT="$(cd /path/to/review-dir && pwd -P)"
```

Review runs use `--setting-sources user`, so they do not load the worktree's `AGENTS.md`, `CLAUDE.md` or skills: when you write a reviewer's brief, name `AGENTS.md`, `CLAUDE.md` and any other instruction files it must read.

See "Review runs" in [README.md](README.md) for the full launcher, the refused directories and the project instructions a reviewer does not load.
