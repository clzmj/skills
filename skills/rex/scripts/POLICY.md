# Rex runs and machines

## Other machines

The default destination is the local Unix-socket Rex server, even if an inherited Rex destination is remote. When the user explicitly requests another machine, use its configured Rex connection directly and verify its identity and working directory. Never use SSH, SSH tunnels, or SSH-based file transfer to access or control other machines; this rule does not restrict Git SSH authentication. Explicit machine requests take precedence.

Which machine runs the work:

- **Mac (default).** GUI or Apple tooling (Chrome, Pencil, computer use, Xcode) and anything that depends on local files.
- **VPS (`vps-dev`).** Only when Carlos asks, or for long unattended runs that need only a pushed repository.
- **Access** is always a Rex connection, never SSH.

Open decision for Carlos: whether Actual Engineering work may run in a container on his personal tailnet. Until he decides, run it on the Mac.

Ticket records are per machine: a ticketed run on `vps-dev` needs its record written on `vps-dev`.

If the requested machine has no Rex sessions, create one persistent primary machine workspace for execution and reuse it. Do not create additional sessions per task or team.

Keep the ordinary sandbox and approval flow. If Rex socket access is denied, request the appropriate tool escalation for the concrete command. If creation times out, inspect sessions and returned IDs before retrying, especially for mutations.

## Run tabs

A `rex-run` tab runs one Claude session for one task. When the task is truly done, write `DONE.md` in the run directory and stop: `DONE.md` plus a clean Stop closes that run's own block, leaving any panes beside it. A tab is never closed on a plain Stop, with background work or a scheduled wakeup still live, or with a `QUESTION.md` next to `DONE.md`. A scheduled reaper closes the rest, review tabs included, and shells left idle in the home folder. See "Closing a finished run's tab" and "Scheduled reaper" in [README.md](README.md).

## Reviewer runs

With `GROKBOT_REVIEW=1` and no `GROKBOT_REVIEW_OUTPUT`, the guard hook denies every file write, on purpose. Start reviewers with `rex-run --review --review-output DIR`. A hand-written reviewer launcher must export both before starting `claude`, and pass `--setting-sources user` so the worktree under review cannot disable the hooks:

```sh
unset GROKBOT_AUTOCLOSE  # Reviewer tabs are closed by hand.
export GROKBOT_REVIEW=1
export GROKBOT_REVIEW_OUTPUT="$(cd /path/to/review-dir && pwd -P)"
```

Review runs use `--setting-sources user`, so they do not load the worktree's `AGENTS.md`, `CLAUDE.md` or skills: when you write a reviewer's brief, name `AGENTS.md`, `CLAUDE.md` and any other instruction files it must read.

See "Review runs" in [README.md](README.md) for the full launcher, the refused directories and the project instructions a reviewer does not load.
