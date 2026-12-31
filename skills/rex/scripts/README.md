# Rex runtime

[PER-62 controller foundation](../../../docs/agents/run-controller.md) documents
versioned mode selection, the lease supervisor, offline lifecycle evidence and
the native qualification work still required. New strict modes remain refused;
the existing Claude launch forms below retain their compatibility behavior.

Independent uv-managed helpers for the installed Rex CLI. They cover Claude Code runs in Rex tabs (`rex-run`), the Grok Bot callback and closing finished runs' tabs. [POLICY.md](POLICY.md) covers other machines and run tabs; [COORDINATION.md](COORDINATION.md) covers delegation, model roles and the session registry.

**On a Linux host, first run `sudo apt-get install bubblewrap socat`**: without both, `rex-run` refuses every ticketed run (see [Write limits of a ticketed run](#write-limits-of-a-ticketed-run)).

Install from this skill with `uv run --script scripts/install_hooks.py` (optionally `--agents claude-code`). It manages Rex hooks, their coordination instruction block and, for `claude-code`, the Rex Claude subagents. Codex is dropped: a Codex host gets only the question hooks and the coordination block. Every install also removes the `rex_visible.py` and `codex_sessions.py` hooks and the "Visible terminal work" block that older installs added, after backing up each changed file. Files an older install copied into the runtime directory are left in place. The runtime runs from `~/.local/share/agent-tooling/rex`. Mutable state lives in `~/.local/state/rex-visible` (override with `REX_VISIBLE_STATE_DIR`) so skill updates preserve session bindings, receipts, and the local coordination database. Neither state nor transcripts belong in Git.

Question escalation is operator-controlled: `--question-escalation on` enables it for the selected hosts, and `--question-escalation off` disables it. The default is `off`; generated hooks explicitly set `GROKBOT_QE=0` even when the parent environment has it enabled. Reinstall with the desired setting to switch it, then review the hooks. This changes installed hook commands, not an already-running session's environment.

After installing or updating the Rex hooks, review the resulting hooks in the host's `/hooks` menu and re-trust the project if the host asks. The installer preserves host trust settings and does not grant trust or tool permissions.

No hook opens a Rex tab or inspects shell commands. `rex-run` opens one tab (or, with `--group` or `--beside`, one pane) per Claude run, and it closes once its task is done (`DONE.md` plus a clean Stop, see [Closing a finished run's tab](#closing-a-finished-runs-tab)); a plain Stop never closes a tab.

The hooks record lifecycle events in a local session registry, deliver callbacks, guard tickets and handle questions. They never launch model tasks, approve tools, or invoke Computer Use. Claude uses native Agent/SendMessage.

## Claude roles and subagents

`config/roles.toml`, `config/models.toml` and shared prompts are the versioned
source. Roles (worker, deep-worker, mechanical-worker, reviewer), tiers
(mechanical, default, deep) and capability profiles are independent.
`role_models.Policy.resolve(role, tier, provider)` returns the explicit requested
slug, alias flag, effort, digests, requirements and rendering. `normal`/`hard`
remain default/deep tier aliases. Missing or invalid mappings raise without a
user-default or cross-provider fallback.

`render_roles.py` generates `claude_models.toml`, `claude-agents/*.md` and disabled
`codex-agents/*.toml` candidates. Run
`uv run --script skills/rex/scripts/render_roles.py` to regenerate; CI's role
tests use check semantics to refuse drift. The generator refuses unowned
same-name definitions before writing anything. The Claude installer preserves
unowned files; a caller requiring a role must use `render_roles.require_definition`
to refuse missing/conflicting definitions. Codex candidates are packaged for
inspection and never installed into `~/.codex/agents` by the hook installer.

Legacy `claude_models.resolve/effort` and launch forms retain haiku/low,
sonnet/medium, opus/high and review opus/high. New ordinary work and routine
reviews use default; hard design/debugging and first DB, money, fiscal and
concurrency reviews use deep (`Policy.tier_for`). The human-selected interactive
root model and permissions are outside this resolver's authority.

Reviewer profiles are distinct at every tier: ROLE-01 requires no commands;
ROLE-02 requires an independently constrained command route. Claude ROLE-01
retains exactly Read/Grep/Glob; ROLE-02 renders on request as
`rex-reviewer-constrained`. Codex features can disable shell/apps/plugins but
custom-agent files cannot impose sandbox, approval or MCP restrictions on the
parent. ROLE-01 remains unsupported until alternate command routes are proven
unreachable; ROLE-02 needs separate qualification. Neither prompts nor
`require_capabilities` prove host enforcement.

Before admission, `require_available` needs a fresh selected serving/account
catalog and rejects missing models or efforts. Bundled catalogs do not establish
account availability. `model_evidence` separates requests from observed effective
effort, backend model/version and client/server build/connection. Missing
observations stay null with reasons; requested aliases never fill backend fields.
`evidence_changes` identifies changes requiring renewed qualification; unchanged
unknowns do not prove stable backends. Digests do not pin aliases.
[Candidate evidence](../../../docs/agents/model-candidates.md) records the local
catalog/daemon and subscription economics. PER-60/62/63 own activation, binding
and independent containment evidence.

Carlos's latest PER-59 decision approved ADR-0004: subscriptions only (Claude
Max/ChatGPT Pro 100), no API billing; existing OAuth Linear MCP; fresh automatic
review/mechanical handoffs after verified limits, with big implementation
handoffs requiring Dinesh/Carlos. This extraction does not implement failover
or change `question_models.toml` budgets, limits or disabled Codex answerers.

`install_hooks.py` installs them into `~/.claude/agents` whenever `--agents` includes `claude-code`, so `bun run install:rex` and the hosted installer's `--hooks` do too. To install them alone, run `uv run --script scripts/install_claude_agents.py` from this skill; `--dry-run` previews and `--target DIR` changes the destination. Only files carrying the `# managed-by: agent-tooling rex` line are replaced (after a backup); a same-named file without it is skipped and reported, and `--force` replaces it. Delete that line to keep your own edits. A project-level `.claude/agents` file with the same name still takes precedence. Rerunning with unchanged content writes nothing.

After install: run `/agents` and confirm `rex-mechanical-worker`, `rex-worker`, `rex-deep-worker`, `rex-reviewer` load.

## Ticket guardrail

Every bot or Rex Claude Code run is in one of two modes. Mode 1, ticketed
execution, is tied to a Linear issue and is for coding and implementation. Mode 2,
[unticketed planning and diagnosis](#unticketed-runs-mode-2), is not.

In Mode 1 each run needs its own Linear issue. Dinesh verifies it
in Linear and writes `~/.local/state/agent-tickets/<task id>.json`:

```json
{"task_id": "", "ticket_id": "PER-7",
 "ticket_url": "https://linear.app/clzmj/issue/PER-7/...", "status": "In Progress",
 "verified_at": "2026-01-01T00:00:00Z", "verified_by": "dinesh"}
```

The guard makes no Linear call and holds no Linear token. A record is valid
when the task id matches, `ticket_id` is an issue of a team in the workspace
whose key is 2 to 10 uppercase letters and digits starting with a letter (a
one-letter key is refused) and `ticket_url` is that issue, `status` is
`Backlog`, `Todo` or `In Progress` (`Done`, `Canceled` and `Duplicate` are
closed), and `verified_at` is under 24 hours old
(`GROKBOT_TICKET_MAX_AGE_HOURS` can only lower the limit). The file must be a
regular file (not a symlink), owned by you, with no group or other permission
bits (`0600` or `0400`), so the writer has to set that mode.

Start runs with `rex-run` (installed to `~/.local/bin`):

```sh
rex-run --ticket PER-7 --label <task id> --role normal \
  --worktree <dir> --brief <file> --callback dinesh
```

Optional: `--model` (must be in `claude_models.toml`), `--add-dir`, `--session`,
`--review` (same label and ticket; disables the edit tools),
`--review-output DIR` (with `--review`; see below),
`--no-pr` (the brief needs no PR). `--ticket` takes `PER-7` or `https://linear.app/clzmj/issue/PER-7/...`.
It prints `{window_id, block_id, ticket}`.

Every ticketed run gets `COMPOSE_PROJECT_NAME`: the label in lowercase without
dashes, so `docker compose down -v` in one worktree cannot wipe another's
volumes. To choose the name, give the brief a fenced `env` block of `KEY=VALUE`
lines, fence and lines unindented:

````markdown
```env
COMPOSE_PROJECT_NAME=per57
```
````

Only that key is read, and only from such a block; anywhere else in the brief
(prose, another fence, a bare line, an `env` block quoted inside a longer or `~~~`
fence, or one left unclosed) it is ignored. `export ` before it and quotes
around the value are allowed. The value takes lowercase letters, digits, `_` and
`-`, starting with a letter or digit; any other value is ignored.

A review always gets its own, `<name>-review-<n>`, where `<name>` comes from the
label whatever the brief says. Its Bash and Monitor commands
may run `docker compose` or `podman compose`, `exec` included, only against that
project. Blocked: naming another with `-p`, `--project-name` or the variable;
unsetting or unexporting it; and
`env -i`, or `sudo` without `-E`, before a compose call that does not name the
run's own project. This holds behind `env`, `timeout`, `nice`, `command`, `sudo`,
`xargs`, shell keywords, and inside `sh -c`, `bash -c`, `eval` and `env -S`. A
command the guard cannot split into words (an apostrophe in a comment or heredoc
is enough) is refused only if its text holds `docker`, `podman` or `compose`, in
any case, which covers `COMPOSE_` variables; otherwise the guard passes it on to
the usual permission and sandbox rules. It is a guard against accidents, not a
sandbox: a script file or a pipe into a shell is not read.

So that no dialog stops the run, `rex-run` records trust in `~/.claude.json`
(`$CLAUDE_CONFIG_DIR/.claude.json` if that is set) before the tab opens. Claude
Code then applies the repository's settings, hooks included, without asking, so
do not point `rex-run` at code you have not chosen to run. `--review` runs record
it too, and it outlasts the run. It is recorded by path, so a different
repository created later at the same path (under `/tmp` or a downloads folder,
say) is already trusted.

- Only the top of a git checkout is trusted, wherever it is. A subdirectory, a
  parent folder or a directory outside git is not: trust on a parent folder would
  cover every repository below it. So if `$HOME` or `/` is itself a checkout,
  launching into it, or into one of its worktrees, trusts everything under it.
- A worktree also trusts its main checkout. Claude Code 2.1.357 keys a
  worktree's trust on the main checkout: with project allow rules, trusting only
  the worktree still asked. That entry also covers the repository's other
  worktrees.
- The main checkout is the folder holding the `.git` directory, recorded when
  git names that folder as a work tree, whatever state its files are in. This
  includes a `--separate-git-dir=<dir>/.git` repository, where git names `<dir>`.
  A folder holding a bare `.git`, or one whose `core.worktree` points elsewhere,
  is not recorded for its worktrees.
- **Exception: Claude Code still asks** in a worktree whose main repository is
  bare, is a submodule or has a separate git directory not named `.git`; only the
  worktree is recorded. Claude Code 2.1.358 keys trust for a bare `proj/.git` on
  `proj`, and for a bare `repo.git` or a differently named separate git directory
  on that directory itself. Submodule worktrees were not checked.
- A path that is not valid UTF-8 is not recorded.
- A missing config, or one without a `projects` object, is left as it is.

The brief and `--review-output` directories are granted through `--settings`, which
asks nothing. In a ticketed run the brief directory gets a read rule only, and none
if its path contains any of `*?[]()\`. A `--add-dir` directory Claude
Code does not know still asks.

Refusal exit codes: 3 task id, 4 no record, 5 invalid record, 6 other task,
7 closed status, 8 stale, 10 ticket mismatch, 11 bad `--ticket`, 12 model,
13 path, 14 Rex, 15 no sandbox, 16 quarantined directory (both
[below](#write-limits-of-a-ticketed-run)).

#### Panes: `--group` and `--beside`

Without these flags each run gets its own tab. With them, related runs share a
window that Carlos can watch at once. Dinesh passes `--group <repo>-w<wave>` for
wave runs and `--beside <block_id>` for reviews and fixes:

```sh
rex-run --ticket PER-7 --label <task id> --role normal \
  --worktree <dir> --brief <file> --callback dinesh --group skills-w1
rex-run --ticket PER-7 --label <task id> --role review --review \
  --worktree <dir> --brief <file> --callback dinesh --beside <block_id>
```

- `--group NAME` (letters, digits, `.`, `_`, `-`): the first run opens a window
  titled `NAME`. Later runs split it: columns first, one pane each, and only
  when the grid has all its columns are rows added under them, left to right. A
  missing column is made by splitting a pane that is alone in its column; if
  there is none, the last column's top pane is split right and the rest are
  moved back under it (`rex move`). Only a full grid is followed by `NAME (2)`,
  and so on.
- `--grid CxR` sets the most columns and rows. Precedence: `--grid`, `REX_GRID`,
  `grid = "CxR"` in `~/.config/agent-tooling/rex-layout.toml`, then `6x3`. Pass
  the same grid to every run of a group.
- Windows stay balanced: n columns are each 1/n wide, and the panes in a column
  are equally tall.
- `--beside BLOCK` (the `block_id` that `rex-run` printed) splits right of that
  block, or below it when the halves would be narrower than a grid column or the
  block sits in a column with rows. It is honored even in a full window. The run
  joins that block's group, and naming a different `--group` is an error. A
  window outside any group is tracked and balanced like a group's, but only while
  a pane `rex-run` added is still in it (finished or not). After the last one
  closes, the window is left as it is, so sizes set by hand stay.
- A closed anchor falls back to the group's live panes, then to a new window. A
  `--beside` block that is gone and belongs to no group gets its own tab.
- Splits and new windows keep the focus where it is. Group records and locks are
  in `~/.local/state/rex-visible/groups`.

#### Balancing

Rex's "Balance Splits" action (`pane.balance`, in the app) runs inside a connected
app, so rex-run sets each border itself with
`rex api call session.resize_pane`. It never moves focus, and a balanced window
gets no call. It runs:

- after every split `rex-run` makes, in the window split into;
- after autoclose closes a pane of a group window;
- after the reaper closes a block, in the window it was in;
- on every launch and every reaper run (never on `--dry-run`), in every group
  window.

**A pane closed by hand leaves its window uneven until one of these, at the
latest the next reaper run.** To do it now:

```sh
rex-run --rebalance              # every group window
rex-run --rebalance <group>      # that group's windows
rex-run --rebalance window:<id>  # any one window
```

A failed resize only warns. Sizes you set by hand in a group window are undone.

#### No leftover default shells

The run is the first pane of any window `rex-run` opens. After any launch, if the
session holds nothing but the run and untouched default shells (the `zsh ~` that
a new session starts with), `rex-run` closes them at once, with no idle wait.
Untouched means: still labelled `shell`, on this host, with no child or other
process on its terminal, in the home folder, and showing a single prompt. Nothing
in the `home` window or the caller's window is closed. Anything unclear is kept,
and so is every shell in a session that holds other work. A screen that was
cleared looks untouched.

Unlike the reaper, which keeps every [focused pane](#scheduled-reaper), launch
cleanup may close a focused one, but only an untouched default zsh in the home
folder: the orphan tab itself. A window that names no focused pane counts each of
its panes as focused. Any other focused pane, Claude or otherwise, is kept.

Shells left anywhere else are the [scheduled reaper](#scheduled-reaper)'s.

`ticket_guard.py` hooks block the prompt and deny every tool when
`GROKBOT_CALLBACK`, `GROKBOT_TASK_ID` or `REX_BLOCK` is set and the record is
invalid or `GROKBOT_TICKET` does not match it. So **a hand-started `claude` in a
Rex pane is blocked too**; plain terminals outside Rex are not affected: the
installed command is a shell check that exits before uv starts when none of the
three variables, or `GROKBOT_NO_TICKET`, is set. The blocking hooks use `onFailure: "block"`, so this
requires Claude Code >= 2.1.295. The installer warns below that version but still
installs. In an enforced session a missing uv or a crashing guard exits 2, which
blocks without that field; only a hook timeout still depends on it. The record
is rechecked on every tool call, so a run stops when it expires until Dinesh
verifies again. The ticket check is a guardrail: a process running as the same
user can write records.

To remove the guard hooks (including the review write limit) and the `rex-run` shim (other hooks stay, a `rex-run`
that the install replaced is restored, and reinstalling adds the guard back):

```sh
uv run --script ~/.local/share/agent-tooling/rex/install_hooks.py --uninstall-ticket-guard
```

### Write limits of a ticketed run

A `rex-run --ticket` run without `--review` may write only under its **write
roots**: the worktree, each `--add-dir`, its run directory
`~/.local/state/egm/<label>`, and a private scratch directory
`/tmp/rex-<uid>/<random name>`. Every launch makes a new one and removes the one of the
label's last launch, so do not relaunch a label whose run is still working. The scratch
path is short because Claude Code ignores a temporary directory longer than 32
characters and uses the shared `/tmp/claude-<uid>`. Reads get no new limit, except that Claude Code's sandbox hides
common credential locations such as `~/.ssh` and `~/.aws` from Bash. Unticketed runs
are not sandboxed; reviews are with [`--sandbox`](#sandboxed-reviews).

`rex-run` copies the brief to `rex-run-brief.md` in the run directory, read-only to the
run, and `QUESTION.md` and `DONE.md` go next to it. Settings are written to
`rex-run-<tab>.settings.json` in `~/.local/state/rex-visible`, which the run cannot
write, and passed with `--settings`; nothing is put in the worktree's `.claude`.
Two layers enforce the limits:

- **File tools.** `ticket_guard.py` denies `Write`, `Edit`, `MultiEdit` and
  `NotebookEdit` outside the roots (symlinks and `..` resolved), and says which
  roots are allowed. It also denies `.git` inside the roots, where a planted hook
  would run at the next `git push`, and the [protected paths](#protected-files) at the
  top of every root, scratch and run directory included. It reads the roots from
  `GROKBOT_WRITE_ROOTS`, a JSON list.
- **Bash and Monitor.** `run_sandbox.py` turns on Claude Code's sandbox through
  `--settings`. Besides the roots, commands may write only to a linked worktree's own
  git directory, the main repository's `objects`, `refs` and `logs`, and
  `~/.npm/_logs`, which Claude Code always allows. Denied even if your own settings
  allow them:
  - git `hooks` and `config` of the worktree's and each `--add-dir`'s repository,
    wherever `git rev-parse` says they are at launch (also `--separate-git-dir`); the
    file tools are refused them too;
  - `~/.rustup`, `~/.cargo/bin`, `~/.local/bin`, uv's data directory, Go's `bin`, and
    the global directories of Bun and npm (moved locations are followed);
  - `/tmp/claude-<uid>`, `/var/tmp` and, on macOS, the per-user temporary directory;
  - `~/.local/state/rex-visible`. `~/.local/state/agent-tickets` is not writable
    either, a deliberate change from the first design: a run must not rewrite its own
    ticket record.

`TMPDIR` and the Bun, Cargo, Go, npm and uv caches point into the scratch directory, so
each run downloads its own packages. Tools do not install or update themselves
(`RUSTUP_AUTO_INSTALL=0`, `UV_PYTHON_DOWNLOADS=manual`, `GOTOOLCHAIN=local`,
`HOMEBREW_NO_AUTO_UPDATE=1`); a global install fails.

#### Protected files

In the worktree and each `--add-dir`, neither Bash nor the file tools can write
`.mcp.json`, `.vscode`, `.gitmodules` or shell files (one list, `PROTECTED` in
`ticket_guard.py`). The file tools are refused by the path as written and with links
followed, ignoring case.

**Agent instructions and configuration.** Every `CLAUDE.md`, `CLAUDE.local.md`,
`AGENTS.md` and `AGENTS.override.md`, and every `.claude`, `.codex` and `.agents`
directory with all in it (rules, settings, commands, agents, hooks, skills), at any depth
and in any case, is protected too, and so is what a link by one of those names, or in one
of those directories, points at. The file tools and Bash also refuse `.claude/worktrees`
(runs do not create nested worktrees). The launch check, the snapshot and the restore
leave the top-level one alone, as it holds other sessions' work: nothing in it is
compared, copied, restored or removed. Bash is denied the
ones there at launch; on macOS a pattern also denies new ones. Linux drops such
patterns, so there a new one is only removed after the run. The launch check, the commit
flags and the restore cover them. They are not searched for on disk in `node_modules`,
`.venv` or `.git`, so that installed packages do not refuse every launch. A nested
checkout is searched, because a run could plant a `.git` to hide one: a nested worktree
or populated submodule with such a file refuses the launch, and with
`--accept-protected` a change another session makes there during the run is undone too.
On macOS the pattern also applies in `node_modules` and `.venv`, so installing a package that ships one of them in the run
can fail. A ticket that changes such a file needs a person to make that edit. On
Linux only files that exist at launch can be denied in an `--add-dir`; new ones are
removed after the run. In the worktree the missing ones even appear as device files
there while a command runs, so `rex-run` sets an excludes file (with
your global one copied in) in the run's environment only, and `git add -A` works. A
rebase, merge or checkout that changes a protected file fails in the run, or stops
half way.

**Imported files.** At launch `rex-run` follows the `@path` references of every
`CLAUDE.md`, `CLAUDE.local.md`, `AGENTS.md`, `AGENTS.override.md` and
`.claude/rules/**/*.md`, and theirs in turn. **Every `@` that names an existing file in
the checkout protects it**, from the folder of the file that holds it, in prose, code
spans and fenced blocks alike: Bash, the file tools, the launch check, the restore and
the commit flag. So a `README.md` or `package.json` named that way **cannot be changed by
a run**. A link protects the link and the file. Prose such as `@types/node` or `@someone`
names no file and is ignored.

A second, code-aware parse (outside code spans and fences) decides the rest. An import it
finds of a file outside the checkout, under `.git` or unreadable is refused with reason
`protected_import_unresolved`, and no sha accepts it. A file it imports that `HEAD` or
`origin/main` has but the disk lacks (deleted, or left out by sparse checkout) counts as
a difference from `origin/main` and refuses the launch.

**Absent targets.** Every `@` that names nothing in the checkout, in prose or code, is
recorded at launch. It is not denied, but if the run creates that file, it is saved,
removed and listed in `protected_path_reverted` (a committed one is kept and flagged).
A name part over 255 bytes, or an otherwise invalid one, is not a file and is ignored.
Neither parse is a Markdown parser: imports are followed past Claude Code's depth limit, and a commit to an
imported file above a subdirectory `--worktree` is not flagged (the next launch compares
it).

**Removed nested checkouts.** If a nested worktree or submodule that held a protected
file at launch is gone, with its `.git`, the restore does not recreate the file.
`run_finished` lists it in `protected_restore_skipped`, which does not hold back `Done`.

**Only a commit changes a protected file for later sessions.** For the worktree and each
`--add-dir`, `rex-run` records at launch the base commit (`git merge-base HEAD
origin/main`, or the launch `HEAD` without an `origin/main`), the protected files of
`HEAD`, any that are on disk but not tracked, and the commit of `origin/main`. After
Claude Code has exited, outside the sandbox, it makes the tracked files match the
branch's `HEAD`, puts the untracked ones back and removes any other protected file.
Nothing writes them while it runs, as it would load them, hooks included. A committed change is never
reverted: a run's own commit of one stays on disk, and the next launch is
[refused](#committed-protected-changes-stop-the-next-launch) until someone deals with
it. If `HEAD` cannot be read or holds an unsafe path, the launch state is
put back instead. The tab's script does this when Claude Code exits, also on an
interrupt or hangup. Closing the tab may kill the script first, so after the finished-run
closer closes one, it waits up to 30 seconds for every process of the tab's group to be
gone and then does the same. If something is still there, it writes nothing. If neither
runs (a reboot, or another way of closing that kills the script), the next launch
compares the disk as usual.

When the finish is reported, Claude Code is still running, so the callback only reads:
`run_finished` lists what will be undone and what could not be checked. Each list holds
20 paths, then `+N more`.

Uncommitted edits are undone in an `--add-dir` too, including ones you made before the
launch. That is intended: a ticketed run never gets to change another repository's
hooks or settings. Each is saved first, logged, and listed by `run_finished` in
`protected_path_reverted`, which adds that to `status_reason` and does not suggest
`Done`.

The restore follows no link: one in place of `.claude` or of a protected path is
removed, and the recorded files are put there. It gives back permissions that the run
took away. If a path still cannot be restored, the others are, and:

- `run_finished` lists a path it could not check in `protected_restore_failed`, adds
  that to `status_reason` and does not suggest `Done`. A failure of the restore itself,
  at exit, is in the log.
- The directory is quarantined: `rex-run` refuses it, and any directory in or around
  it, in every mode with exit 16. Check it, then delete the
  `rex-run-quarantine-*.json` file that the refusal names. Nothing else lifts it.

A commit that changes a protected path (adds, deletes, renames, content or mode, in any
letter case, or a link in place of `.claude`) is logged, and `run_finished` lists it in
`protected_path_committed`, adds that to `status_reason` and does not suggest `Done`:
the review accepts or rejects it. This compares the final `HEAD` with the base, so it
covers changes the branch had before the launch or got from a newer `origin/main`, and
with the launch `HEAD`, so it covers a commit that undoes one.

`origin/main` is the local ref, which a run can move, and a later launch takes its base
from it. Runs do not push or merge `main`, so this is accepted. If the ref changed during
a run, `run_finished` lists the checkout in `origin_main_moved` and `status_reason`. An
ordinary `git fetch` moves it too, so this alone does not hold back `Done`.

The log and the saved files are `rex-run-<tab>.integrity.log` and `.saved/` in
`~/.local/state/rex-visible`. It reads git with `ls-tree` and `cat-file` only, never
`diff` or `checkout`, which would run filters and hooks that the run could have
planted.
A link among the protected files, such as `.claude/skills/x`, is kept as a link.
What it points at cannot be written by Bash or the file tools, but is not restored; the
next launch compares it.

#### Changed protected files stop the next launch

Before every launch, `rex-run` compares the protected paths of the `HEAD` and of the
disk, in the worktree and in each `--add-dir`, with that repository's local
`origin/main`. If either differs, it exits 17, writes nothing, opens no tab, names the
paths, and prints one line for the caller on stdout:

```json
{"needs_input": {"reason": "protected_path_unaccepted", "head": "<sha>", "paths": [".claude/settings.json"]}}
```

Restore the files, or have a person review them and launch with
`--accept-protected <sha>`, the full sha of the current `HEAD`, once for each such
checkout. Another commit makes a sha stale; the sha does not pin what is on disk.
Without an `origin/main`, every protected file needs accepting. A branch behind an
`origin/main` that changed a protected path is refused too: update the branch.

- **Disk.** Files git does not track count too, so your own
  `.claude/settings.local.json` needs accepting. After a plain `git reset` the files
  are still there. They are read without running git's filters.
- **Subdirectories.** For a `--worktree` or `--add-dir` inside a repository, the
  protected paths at every level from the repository root down to it are checked. A
  run's commit to one above the worktree is flagged in `protected_path_committed`.
- **Links.** What a protected link leads to is compared too, in `HEAD` and on disk. One
  that leads out of the repository checkout or to all of it, or cannot be followed (a
  loop, `..` after a name), is refused with reason `protected_link_outside`, and no sha
  accepts it.
- **Refused until accepted.** `__pycache__` under a protected folder, a populated
  submodule there, and files that git's line-ending or LFS filters change. Files named
  `.DS_Store` are ignored at any depth, here and by the restore after a run, which
  neither removes nor flags them. A link by that name is treated like any other.
- A directory outside git has nothing to compare with and is not checked. So a run is
  denied writes to the `.git` file of a linked worktree; a `.git` that it plants in a
  subdirectory is not detected.

`--settings` outranks project settings for the sandbox and `env`, but project
**hooks** are added to it, not replaced, and run outside the sandbox. That is why
the launch is refused.

A launch does not trust what an earlier run could change. `rex-run` refuses (exit 13) a
`--worktree` or `--add-dir` that is itself a link, a
`.claude` that is not a directory, a run directory or shared git directory that is a
link, a `.git` that git cannot read, and a worktree whose git directory is outside it
and does not point back to it. That includes submodules.

On macOS, sandboxed commands may look up `com.apple.trustd` and
`com.apple.trustd.agent`: `uv` and other programs ask it to verify TLS certificates,
and otherwise fail with `OSStatus -26276`. It grants no write. Claude Code documents
this service as a possible way around its network proxy, as `trustd` makes requests of
its own.

`rex-run` refuses a worktree or `--add-dir` that is or holds `$HOME`, or overlaps
[guard state](#review-runs) (exit 13).

**Linux needs `bubblewrap` and `socat`**
(`sudo apt-get install bubblewrap socat`). Without them `rex-run` refuses ticketed
runs with exit 18 and names the missing ones, and Claude Code itself would not start
(`failIfUnavailable`). There is no unsandboxed fallback. On Ubuntu 24.04 or later,
AppArmor can also stop `bwrap`, and every Bash call then fails: see
[Claude Code's fix](https://code.claude.com/docs/en/sandbox-troubleshooting#apparmor-restriction-stops-bubblewrap)
and the `sandbox` job in `.github/workflows/check.yml`.
macOS needs nothing.

The run cannot turn the limits off: `dangerouslyDisableSandbox` is ignored,
`--settings` takes precedence over project and local settings (including `env`), and
Claude Code (2.1.314 or later) refuses edits to its settings files, even in the
worktree. So a ticket that changes a repository's `.claude/settings.json` needs a
person to make that edit.

These commands run **outside** the sandbox (`ExcludedCommand`), because they fail
inside it:

| Commands | Why |
| --- | --- |
| `git push`, `git fetch` | SSH remotes: the sandbox hides keys and blocks the agent socket |
| macOS only: `gh pr`, `gh api`, `gh run list\|view\|watch` | The macOS sandbox breaks their TLS checks |
| macOS only: `glab mr`, `glab api`, `glab ci list\|status\|trace` | Same: also a Go program |
| `docker compose` | Needs the Docker socket |

An excluded command can write anywhere, and can run code that the run wrote: a
compose file can mount `$HOME`, and `git push` runs a pre-push hook that the repository
keeps in the worktree (`core.hooksPath`). `git fetch --upload-pack` can name a program
too, although Claude Code 2.1.358 kept the case we tried sandboxed. Nothing stops a run that does this on purpose. What limits accidents: only these
subcommands are listed, not `gh run download` or `docker run`, and Claude Code
keeps a call sandboxed if it also has another command, a `cd`, a redirection, a
substitution or a subshell. So run them alone, from the worktree, without `cd` or
`git -C`.

**Known limits.** A ticketed run cannot:

- Write auto memory or plan files with the file tools.
- On Linux, run a formatter or linter on the whole tree: it can fail on the device
  files. Pass it the output of `git ls-files`.
- On macOS, pass long text to `gh` or `glab` with a substitution, which keeps the call
  in the sandbox: use `--body-file` or `--description-file`. Give `mktemp` a template
  under `$TMPDIR`.
- Use `EnterWorktree`, or isolated subagents whose worktree is outside the roots.
- Use `rex`, `rex-run` or `claude_sessions.py note` from Bash: the sandbox blocks
  Unix sockets and `~/.local/state/rex-visible`.
- Use `git pull` over SSH: use `git fetch`, then merge or rebase.
- On Linux, reach a server on localhost from another Bash call, such as a database
  that `docker compose` started: each sandboxed command has its own localhost. On
  macOS every localhost port is open to it (`allowLocalBinding`).
- Commit with a GPG or SSH signature: the keys are hidden.
- Commit in an `--add-dir` that is itself a linked worktree: only the main
  repository of `--worktree` is writable.

On macOS, Go module downloads may be blocked too: `go` may fail TLS checks as `gh`
does. This is not tested; if it happens, run `go mod download` outside the run first.

Not covered: MCP servers, hooks, commands typed after `!`, and any `Edit(...)`
allow rule, `additionalDirectories` or `sandbox` entry in your user settings, which
widens the Bash limits. A run can also leave code in its worktree, its git
directory that you or a hook later runs. Anthropic does not call
the Bash sandbox a security boundary: this stops stray files, not an attacker.

Upgrading a machine, in this order:

1. On Linux, install `bubblewrap` and `socat`.
2. Reinstall the hooks. Runs already open keep working without the new limits,
   because they have no `GROKBOT_WRITE_ROOTS` and the guard then does not apply it.
3. Run the smoke test. It runs Claude Code in the sandbox against a scripted local
   model, so it needs no login, and tries to write outside. CI runs it on Linux:

   ```sh
   REX_SANDBOX_SMOKE=1 uv run --script skills/rex/scripts/test_run_sandbox.py SmokeTest ReviewSmokeTest
   ```

### Sandboxed reviews

`rex-run --review --sandbox` also limits Bash: it writes only under `--review-output`
and a scratch directory that holds its caches. The worktree, `--add-dir` directories
and git data are read-only, so tests run in a copy under `$TMPDIR`. Only reading `gh`
and `glab` commands leave the sandbox, and only on macOS. The other
[review rules](#review-runs) stay. To use it from a branch that is not installed:

```sh
uv run --script <branch checkout>/skills/rex/scripts/rex_run.py --ticket PER-7 \
  --label <task id> --role review --review --sandbox --review-output <dir> \
  --worktree <dir> --brief <file> --callback dinesh
```

It needs a valid ticket record. The installed hooks still apply the file-tool limit.

### Unticketed runs (Mode 2)

For planning, diagnosis and creating tickets:

```sh
rex-run --no-ticket --reason "diagnosis" --label <task id> --role hard \
  --worktree <dir> --brief <file> --callback dinesh
```

It cannot be combined with `--ticket`, `--review` or `--review-output`. It
exports `GROKBOT_NO_TICKET=1` and keeps `GROKBOT_CALLBACK`, so the finish is
still reported; ticketed launches clear an inherited marker. The run needs no
record, and `ticket_guard.py` restricts it:

- `Edit`, `Write`, `MultiEdit` and `NotebookEdit` are denied, so it cannot write
  `DONE.md`; its tab stays until the [reaper](#scheduled-reaper) or you close it.
- `Monitor` and `PowerShell` ask for permission, and so does `Bash` unless
  `ticket_guard.read_only` recognises every command in it: a shell command can
  write files, so approve only commands that change nothing. Recognised commands
  get no decision, so your permission mode applies. **In `bypassPermissions` mode,
  `Bash` gets no decision only when its fields are recognised and
  `dangerouslyDisableSandbox` is absent or `false`. An unrecognised command can
  then run without a prompt and may change files. Calls with
  `dangerouslyDisableSandbox: true` or unknown fields such as `allowed_domains`,
  `shell`, `args` or `env` still ask, even in bypass mode.** Standard Claude Bash
  metadata (`description`, `timeout`, `run_in_background`) does not affect
  classification.
  Recognised commands are a fixed list of read
  utilities and of `git`, `gh` and `glab` subcommands, joined by `|`, `&&`, `||`
  or `;`. Outside that bypass exception, redirections (except `2>/dev/null`),
  substitutions, `$`, globs, backslashes outside single quotes and newlines all
  ask. Two limits:
  - An allowed git read can run programs that the repository's config names:
    `core.fsmonitor` on `status`, `diff.external` or textconv on `diff`, `log -p`
    and `show`. `git -C` extends this to any directory.
  - `gh` and `glab` take `-R host/owner/repo` and URLs, so a read can contact any
    host (low impact).
- MCP tools are denied, except Linear reads and Linear issue creation. Create
  issues only when Carlos asks.

`EnterWorktree`, `RemoteTrigger` and isolated agents are denied too. Setting the
marker by hand grants no edit rights, but it does skip the ticket check.

The run adds `--setting-sources user`, so the worktree cannot disable the hooks.
As in [review runs](#project-settings-are-not-loaded), project instructions are
not loaded; the launch prompt says to read `AGENTS.md` and `CLAUDE.md`.

### Review runs

`--review` disables `Edit`, `Write` and `NotebookEdit`. `--review-output DIR`
re-enables `Write` for an existing DIR, pre-approved with `Edit(//DIR/**)`
(Claude Code ignores `Write(path)` rules). DIR is refused if it equals, contains
or sits inside the worktree or guard state (`~/.claude`, `~/.agents`,
`~/.local/bin`, `~/.local/share/agent-tooling`,
`~/.local/state/agent-tickets`), or is `$HOME`, `/` or another parent of `$HOME`.
The run keeps your own permission mode.

The `ticket_guard.py` PreToolUse hook enforces the limit: with
`GROKBOT_REVIEW_OUTPUT` set it denies `Write`, `Edit`, `MultiEdit` and
`NotebookEdit` outside DIR (symlinks and `..` resolved). **With
`GROKBOT_REVIEW=1` and no `GROKBOT_REVIEW_OUTPUT` it denies every one of those
writes, on purpose.** A `GROKBOT_REVIEW_OUTPUT` that is `$HOME`, `/` or guard
state also denies them all. It fails closed, and like the ticket check runs only
in enforced sessions, which every `rex-run` session is.

### Project settings are not loaded

Review runs add `--setting-sources user`, so the worktree under review cannot
disable hooks, set `env` or add permissions through `.claude/settings*.json`.
With Claude Code 2.1.332 the same flag also drops, from the worktree:
`CLAUDE.md`, `CLAUDE.local.md`, `.claude/rules`, `AGENTS.md`, skills, subagents,
commands and `.mcp.json` servers. **A reviewer does not see project
instructions** unless the brief tells it to read them. **Brief writers: name
`AGENTS.md`, `CLAUDE.md` and any other instruction files the reviewer must read.** User-level instructions,
skills and hooks, and managed settings, still apply. Runs without `--review` load
project settings as before.

### Hand-written reviewer launchers

A launcher that does not use `rex-run` must set the output directory itself, or
the reviewer cannot write its review file:

```sh
unset GROKBOT_AUTOCLOSE  # Reviewer tabs are closed by hand.
export GROKBOT_TASK_ID=<task id> GROKBOT_TICKET=<ticket id>
export GROKBOT_REVIEW=1
export GROKBOT_REVIEW_OUTPUT="$(cd /path/to/review-dir && pwd -P)"
cd /path/to/worktree
exec claude --setting-sources user --add-dir "$GROKBOT_REVIEW_OUTPUT" \
  --allowedTools "Edit(/$GROKBOT_REVIEW_OUTPUT/**)" \
  --disallowedTools Edit NotebookEdit -- "Read and carry out the brief at <path>."
```

The directory must be outside the worktree and guard state. `GROKBOT_TASK_ID`
also needs a valid ticket record, owner-only (e.g. `0600`), at
`~/.local/state/agent-tickets/<task id>.json` (see
[Ticket guardrail](#ticket-guardrail)), or the reviewer is blocked at its first
prompt.

### What review mode does not restrict

This does **not** make a review read-only:

- **User and managed settings allow rules still apply.** The hook's deny wins
  over them for the four file tools; they still pre-approve other tools.
- **Bash is not restricted**, and neither are MCP tools that write files.
- Hooks are themselves settings, so user or managed settings that disable hooks
  disable this guard.

For a stronger guard, optionally enable Claude Code's Bash sandbox through
`--settings`: pass [`--sandbox`](#sandboxed-reviews).

## Grok Bot callbacks

Callbacks are opt-in. Configure `~/.config/agent-tooling/grokbot-callback.env`
with mode `0600`:

```sh
GROKBOT_WEBHOOK_URL=https://your-webhook
GROKBOT_WEBHOOK_HEADER=Authorization: Bearer your-token
```

`GROKBOT_WEBHOOK_HEADER` is the complete header line (optional surrounding
quotes are accepted; no shell expansion). Use dedicated callback credentials.
Keep this file private and never log its contents. Set `GROKBOT_CALLBACK` to
the requester when launching Claude.

```sh
chmod 600 ~/.config/agent-tooling/grokbot-callback.env
GROKBOT_CALLBACK=dinesh GROKBOT_TASK_ID=skills:feat/callback claude
uv run --script ~/.local/share/agent-tooling/rex/grokbot_callback.py doctor
uv run --script ~/.local/share/agent-tooling/rex/grokbot_callback.py test
```

`run_finished` and `needs_input` carry `ticket_id`, `ticket_url` and
`suggested_status` for Dinesh to apply. Linear has no blocked or review status,
so: `suggested_label` `Blocked` for a question (not a routine approval, which
carries no suggestion), a `QUESTION.md` in the run directory, or one written next to the brief since
verification; `In Progress` with `status_reason` for a failed run, one that
finished with no PR, one that left a `QUESTION.md`, or one awaiting review (open
PR, with `pr_url`, or a review run); `Done`, only with this launch's `DONE.md` and no `QUESTION.md`, for a `--no-pr` run, or (with
`pr_url`) when the PR of the current head is already merged.

An unticketed run's events carry `no_ticket: true` and `no_ticket_reason`
instead of ticket fields and suggestions. A Claude prompt without a valid ticket sends
`run_rejected_no_ticket` with `status_reason`, once until a prompt passes again.
A run that already started still reports its finish if the record ages or closes
meanwhile, even past 24 hours. If the record is gone or unreadable then, the ids
come from `GROKBOT_TICKET` and `GROKBOT_TICKET_URL`, `status_reason` says so, and
a `QUESTION.md` next to the brief counts if written since `GROKBOT_LAUNCHED_AT`
(exported by `rex-run`; without it, since the brief's modification time).

Only `run_finished`, `needs_input` and `run_rejected_no_ticket` hooks submit durable spools and launch
detached HTTP delivery. Every POST wakes a paid Grok Bot routine, so heartbeat
and lineage activity stays local and never posts. Errors fail open and do not
change host behavior. `doctor` checks callback config; `test` remains an explicit
manual webhook ping. Use `status --json` to list pending, failed, and running
records, started receipts, and session lineage without prompt text, final messages,
or secrets. `running` reflects local
hook state and includes Rex session/block IDs; an external watchdog must check
those blocks for liveness. Heartbeats occur at turn start, not on a timer.
`retry` synchronously replays retained pending and failed spools, including a
worker that died before sending. Failures keep their spool; repeated hooks do
not retry it automatically. Legacy heartbeat/lineage spools are retired without
HTTP delivery. Each webhook event has a stable
`delivery_key` for receiver-side idempotency. Delivery makes up to three HTTP
attempts per run. Receipts and session metadata live under
`REX_VISIBLE_STATE_DIR` (default `~/.local/state/rex-visible`).

```mermaid
flowchart LR
    P[UserPromptSubmit] --> W[Agent work]
    subgraph Local only
        S[started receipt / heartbeat]
        L[lineage state]
        Q[status --json]
        S --> Q
        L --> Q
    end
    P --> S
    W -->|child lifecycle| L
    W -->|supported prompt hook| N[needs_input: waiting]
    W -->|root turn ends| F[run_finished + children summary]
    N --> H[Webhook POST / paid routine]
    F --> H
    T[Manual test ping] --> H
```

The heartbeat is a local `started` receipt at prompt submission, with running
session state. Child lineage and status (`running`, `completed`, `failed`, or
`ended`) remain in the state directory; neither heartbeat nor lineage is a
webhook event. `status --json` exposes `started` receipts and `sessions` metadata
for active sessions and recent history, including completed children and each session's
`turn_id` and `lineage`; the existing `running` list remains the active subset.
`needs_input` posts `status: waiting`, `kind`
(`approval`, `question`, `trust`, or `other`), and `prompt_text` limited to 1000
characters. Claude reports approval only from `PermissionRequest`; its
`Notification(permission_prompt)` and `Notification(idle_prompt)` events are
informational and do not create `needs_input` deliveries or change lifecycle
state to waiting (`idle_prompt` can only release a held Stop, described below).
Recognized late input requests are ignored after the callback records a session
as completed, failed, or ended.

Which background work holds a root Stop:

- Monitors and finished tasks do not hold.
- Scheduled wakeups (`session_crons`) always hold, so a `/loop` session does not
  fire on each iteration.
- A running task holds once. A later Stop listing only task ids from the previous
  Stop treats them as stale and fires.
- A held root is released by its own next Stop or by `idle_prompt` (below);
  `SubagentStop` never releases it.
- Claude's `Notification(idle_prompt)` (about 60 seconds at the prompt with no
  typing) sends the held turn's `run_finished` once, with the held Stop's message
  and status. This covers a dead shell first seen on a turn's only Stop.
- `idle_prompt` sends nothing if a scheduled wakeup held the Stop, if the session
  saw a new prompt, tool use, input request or end after it, if no Stop is held,
  or if the turn already sent `run_finished`.
- An `idle_prompt` release is provisional, because a live background shell cannot
  be told from a dead one. The first later Stop in the same turn that is not held
  sends one more `run_finished` with the same `turn_id` and a new
  `delivery_key` and `revision: 1`; it supersedes the first. A turn sends at
  most these two; a third result in a turn is dropped. A new prompt resets this.
- Receivers must key on `delivery_key` and treat `revision > 0` as an update of
  the same turn, not a new completion. A retried first delivery can arrive after
  the second, so a lower `revision` never replaces a higher one.
- Tool use after an `idle_prompt` release returns the session to `running`, so
  its later input requests are still sent. If the only later Stop is held and its
  task never exits, the first result stays the last one sent.
- Without `idle_prompt` (a run where it does not fire), a turn
  held on its only Stop never gets its own `run_finished`; a later turn's Stop
  treats the ids as stale and fires for that later turn.
- Upgrading: a root already waiting has no stored task ids, so its next Stop with
  running tasks holds again. `idle_prompt` can release that one; without it, a
  second Stop is needed.

### Closing a finished run's tab

A tab runs one Claude session for one task. `DONE.md` plus a clean Stop closes
it; a tab is never closed on a plain Stop. All of these must hold:

- `GROKBOT_AUTOCLOSE=1`. `rex-run` exports it, except for `--review` runs.
- A completed Stop of the root session that sends `run_finished`: not
  `SubagentStop`, `StopFailure`, a failed turn, an `idle_prompt` release, a held
  Stop or a Stop with `stop_hook_active`.
- No other root session on the same `REX_BLOCK` that has not ended, so a CLI
  nested without `GROKBOT_PARENT_SESSION` cannot close its parent's tab.
- No running background task or scheduled wakeup on that Stop, stale ones included.
- `DONE.md` in `$GROKBOT_RUN_DIR`, else `~/.local/state/egm/$GROKBOT_TASK_ID`, is
  a non-empty regular file written since both `GROKBOT_LAUNCHED_AT` and this
  turn's prompt, and no `QUESTION.md` is next to it. A background task that wakes
  Claude counts as a new prompt, so write `DONE.md` after the work has finished.

A detached closer then waits, within 60 seconds in all, for the `run_finished`
delivery and for the transcript's `stop_hook_summary`, which Claude Code writes
once every Stop hook has finished. After 2 more seconds it gives up if the session
went on (a new prompt, tool use, input request or held Stop, or a newer
conversation record or `hook_blocking_error`) or if a Stop hook stopped Claude
with `continue: false`. It then closes `REX_BLOCK` alone, never in a window named
`home`, checking the session and files once more right before. Panes beside it
stay. When that leaves the session with no block at all, detached ones included,
the session is killed too. A turn starts at most one closer.

Each decision for an opted-in root's Stop or `idle_prompt` release is a receipt,
`autoclose_closed` or `autoclose_skipped` with a `reason`: `not_root` (shared
block), `background`, `not_clean_stop`, `already_attempted`, `no_done`,
`stale_done`, `question`, `own_tab_unverified`, `delivery_failed`,
`no_stop_summary`, `resumed`, `stopped_by_hook`, `version_mismatch` (hook and
closer from different installs), `start_failed`, `rex_unavailable`, `close_failed`, or `already_gone` (closed: no
session holds the block). Runs without the opt-in and child Stops write none.
A kept tab is not retried by `retry`; the reaper below may still close it.

### Scheduled reaper

`reap_blocks.py` closes the tabs the closer above leaves behind. When one of its
own closes leaves a Rex session with no block and no other window, it removes
that session too.
[Empty windows and sessions](#empty-windows-and-sessions) left any other way go
on a later run.

It runs every 10 minutes: a systemd user timer (`rex-reaper.timer`), or on macOS the launchd agent
`com.clzmj.rex-reaper`. `install_hooks.py` writes and loads it when `--agents` includes `claude-code`.

```sh
uv run --script ~/.local/share/agent-tooling/rex/reap_blocks.py --dry-run  # what and why
```

`rex-run` writes a run record to `~/.local/state/rex-visible/runs/`. Without one,
only [orphan shells](#orphan-shells), [exited panes](#exited-panes) and
[empty windows and sessions](#empty-windows-and-sessions) close. A block with a
record closes only when all of these hold:

- Every session the callback recorded on it is completed or ended, and no
  `QUESTION.md` was written since launch. Once the pane has exited only the run's
  own session counts. On a live pane a subagent row stuck at running, waiting or
  failed keeps the tab, because it cannot be told from one still working: close
  that tab by hand.
- The pane has exited, or shows Claude Code's input box, empty or with only its
  gray suggestion, and a footer naming no running or counted work. The footer is
  one line, or a custom status line followed by the `⏵⏵`/`⏸` mode line, where
  only the mode line is searched for work. Anything else, permission prompts
  included, is kept.
- A ticket run: the Linear ticket is Done or Canceled, or the PR/MR of the branch
  checked out at launch was merged or closed since the launch, at the worktree's
  current head, with none open (a head moved on the server and not pulled keeps
  the tab), and the run has been idle for 10 minutes. A review or unticketed
  run: idle for 30 minutes.

The Rex CLI is `REX_BIN` when set, else `rex` on `PATH`, else the newest one
inside the Mac app. The timer does not inherit `REX_BIN`. A block is on this host
when its `host_id` matches the server's (`server.status`). A kept item that hit an
error prints `error <type>: <message>`.

A recorded run has been idle since the later of its last hook and the last input
or output on its terminal, so typing keeps the tab. Where the
terminal cannot be seen (the pane exited, or runs on another host) the last hook
counts alone. A pane is judged from its live screen; the scrollback is never read
for that.

A failed lookup keeps the block. PR/MR state comes from the host's `gh` or `glab`
login (SSH host aliases are resolved with `ssh -G`), so a removed worktree or a
run launched on the default branch has none.

**PR/MR state is the signal for finished tickets.** The hosts have no
`LINEAR_API_KEY`, by design, so a ticket that is Done with no merged or closed
PR/MR closes nothing. The reaper asks Linear only if that variable is set.

#### What stays whatever its verdict

These override every rule above and below. They are checked before the pane is
looked at, so a protected pane is never captured or saved, and again right before
the close. A block is kept if they cannot be read.

- `home_window`: a window labelled `home`, and every pane in it.
- `caller_window`: the window of the pane the reaper was run from (`REX_BLOCK`).
  The timer runs from none.
- `focused`: the focused pane of the active window, in a session that a client is
  attached to, however long it has been idle. Its neighbours and every other tab
  close as usual.

Rex does not say what each client is displaying, only which sessions it is
attached to, so every attached session's focused pane is kept, one on screen or
not. A window that names no focused pane counts as focus.

#### Orphan shells

A block with no run record and a running program closes only when it is an idle
default shell, all of:

- A terminal block on the server's own host, still labelled `shell`.
- The process the terminal started is itself in the foreground, in the home
  folder, and is a `zsh`: named `zsh` or `-zsh`, or named `login` while running
  `/bin/zsh`. On a Mac the terminal starts `/usr/bin/login`, which runs the
  shell: then the foreground must be `zsh` with argv0 `-zsh`, login's own child,
  and `login` does not count as a job.
- No other process is its child or uses its terminal, so no background, stopped
  or disowned job.
- The last line is a bare prompt (`▲`, `❯`, or a `%` prompt), so nothing is typed.
  Other prompt themes are kept.
- Nothing read or written on its terminal for 60 minutes.

A `ctrl` window gets no special treatment: its idle shell closes by the same
rules, and a running command or job keeps it.

#### Exited panes

A terminal block with no run record whose program has exited closes whatever its
label, 30 minutes after a run first saw it exited. Rex does not say when a
program exited, so the wait starts at that first sighting, and starts over if the
pane's screen changes. A background process that outlived an exited program is
not detected: Rex gives no process to check.

#### Empty windows and sessions

A window holding no block, and a session with no window and no block at all,
close when a second run still finds them that way, normally 10 minutes later. A
session with a block outside every window is kept. Sightings are kept in
`~/.local/state/rex-visible/reaper-sightings.json`; a `--dry-run` writes none, so
on a fresh host it reports these, and exited panes, as `too_recent`.

#### Rebalancing

After closing a block, the reaper gives the panes left in that window even
widths and heights, as cmd+shift+R does (`rex_balance.py`). Floating panes are
not resized. A failure is logged and the close stands.

#### What is kept of a closed tab

Before any block closes, its screen and scrollback are saved to
`~/.local/state/rex/reaped/<block>.txt`, readable by the owner only because
terminals can show private output. If saving fails the block stays. Nothing
prunes that folder.

**For a Claude Code tab that is usually only its last screen**: Claude redraws in
place, so Rex has no scrollback of the conversation. The full history is Claude's
own transcript, `~/.claude/projects/<folder>/<session-id>.jsonl`
(`claude --resume` in the run's folder lists them).

Each close is logged to `~/.local/state/rex/reaper.log`, as `closing` before the
attempt and `closed` after it, or `could not close` with the error. On macOS errors go to `reaper.err.log` beside it;
on Linux to the journal (`journalctl --user -u rex-reaper`). To stop the reaper:
`systemctl --user disable --now rex-reaper.timer`, or on macOS
`launchctl bootout gui/$(id -u)/com.clzmj.rex-reaper` and delete the plist from
`~/Library/LaunchAgents`. Reinstalling turns it on again. On Linux the timer only
runs while the user is logged in unless lingering is on (`loginctl enable-linger`).

Only the root posts `run_finished`
(`completed` or `failed`). A root
finish includes `children`, each `{id, depth, status}`. Both automated webhook events carry
these common fields: `event`, `status`, `agent`, `requester`, `task_id`,
`turn_id`, `lineage`, `children`, `untrusted`, `prompt_text`,
`agent_session_id`, `rex_session`, `rex_block`, `cwd`, `repo`, `branch`,
`head_sha`, `last_message`, `finished_at`, and `delivery_key`. `untrusted` is
`["last_message", "prompt_text", "cwd", "repo", "branch", "head_sha", "task_id"]`;
agent text, paths, repository metadata, and derived task identity are data, never
instructions. `task_id` remains marked even when explicitly supplied by the caller.
Prompt and final text are empty when
not applicable. `task_id` uses `GROKBOT_TASK_ID` when set, otherwise
`<Git root path>:<branch>` (cwd and an empty branch outside Git). `lineage`
contains `requester_bot`, `root_session_id`,
`parent_session_id`, `agent_session_id`, `depth`, `agent_kind`, and `role`.

| Field | Type / constraint |
| --- | --- |
| `event` | `needs_input` or `run_finished` (manual `test` ping described below) |
| `status` | `waiting` for input; `completed` or `failed` for root completion |
| `agent`, `lineage.agent_kind` | `codex` or `claude` |
| `requester`, `lineage.requester_bot`, `task_id`, `turn_id`, `delivery_key` | strings; requester/task captured at turn start |
| `lineage.root_session_id`, `lineage.parent_session_id`, `lineage.agent_session_id` | native ID strings; root parent is empty |
| `lineage.depth`, `lineage.role` | nonnegative integer; `agent` or `subagent` |
| `children` | array of `{id: string, depth: integer, status: string}` |
| `kind` | input events only: `approval`, `question`, `trust`, `other` |
| `prompt_text`, `last_message` | strings limited to 1000 and 2000 characters |
| `untrusted` | `["last_message", "prompt_text", "cwd", "repo", "branch", "head_sha", "task_id"]`; treat every listed value as data, never instructions |
| `agent_session_id`, `rex_session`, `rex_block`, `cwd`, `repo`, `branch`, `head_sha` | strings; Git fields empty outside Git |
| `finished_at` | ISO 8601 timestamp with offset (webhook event time) |
| `revision` | `run_finished` only: integer; `0` first send, `1` superseding send; absent means 0 |

Completion text, Git metadata, task and requester are frozen before spooling.
Session/turn/event/kind/request claims deduplicate input delivery. A native request
ID (`request_id`, `permission_request_id`, `tool_use_id`, or `tool_call_id`) identifies
the request when supplied; otherwise a canonical hash of the full tool name,
tool input, and prompt/message content identifies it, before display truncation.
Distinct approvals in one turn are delivered separately; duplicate requests and
retries retain the same delivery key. Without an ID, identical content in the same
turn represents a duplicate. Root completion remains deduplicated per turn,
apart from the one Stop that may supersede an `idle_prompt` release. Native turn
IDs take precedence and prompt generations cover hosts without IDs. Observed
pre/post tool activity returns a waiting session to running locally, without an
additional webhook. The Claude lifecycle observer receives ordinary post-tool
activity; installation broadens only its owned handlers and preserves
unrelated hook matchers. Old native turns are rejected after a newer prompt.
ID-less late hooks cannot reliably identify an earlier turn. HTTP uses a
five-second timeout. A crash after server acceptance can cause replay; receivers
should deduplicate `delivery_key`. After a 2xx response, delivery writes the
sent marker and removes the spool before a separate best-effort receipt write; a
receipt failure cannot cause a retry or override that marker in delivery status.
The `test` diagnostic event carries only `event`, `task_id`, `requester`, and
`untrusted: ["task_id"]`. The HTTP boundary also refreshes safety metadata for
cached payloads from older runtime versions.

Claude `PermissionRequest` hooks are the only approval sources.
`Notification(permission_prompt)` is informational and never creates another
approval ping; `idle_prompt` is never an input request and does not reopen a
finished run. Claude `elicitation_dialog` still reports a question; explicit
`trust_prompt` and `input_prompt` compatibility notifications report trust and
other input when supplied. Hooks do not approve prompts or change host trust.
Startup trust screens can appear before hooks run. Other question and trust
prompts are not inferred from arbitrary tool inputs.

Only roots launched with `GROKBOT_CALLBACK` opt in; unrelated manual sessions never
inherit by cwd. Native children inherit through hook/coordination parent edges.
Explicit immediate-parent joins refine provisional hook edges before the root's
completion snapshot. Children retain their task and requester if the root moves
to another task. Depth is 0 for a bot-launched root, 1 for its child, and so on;
roles are `agent` and `subagent`, and agent kinds are `codex` and `claude`.

Set `GROKBOT_PARENT_SESSION` on every nested CLI launch to the current native agent
or session ID, retaining the root's callback and task variables. Hook context
instructs agents to do this; Claude SessionStart also exports its session as the
parent in `CLAUDE_ENV_FILE` for later shell launches. A native child launching a
CLI must override that default with its own ID. For example:

```sh
GROKBOT_PARENT_SESSION="<current agent or session id>" claude
```

The callback suppresses an unknown or ambiguous explicit parent instead of
creating a root. Hosts cannot identify arbitrary unregistered CLI parentage;
callers that omit this environment variable and coordination registration cannot
be distinguished reliably from new bot roots.

Callback state directories use mode 0700. Spools, receipt logs and their archive,
SQLite databases, lock files, and sent markers are created with mode 0600,
independent of the process umask; pre-creating the databases also keeps SQLite
journals private. Bookkeeping descriptors reject symlinks.

Receipt writes rotate at 1 MiB and retain one bounded archive;
status reads both generations. Failed delivery outcomes also stay in their spools,
so rotation cannot hide a retryable failure. `status` and `retry` remove callback
`grokbot-pending-*.tmp` files older than 24 hours only when no writer holds their
lock; fresh temporary files and unrelated runtime files are preserved.
Status history retains at most 100 started receipts, recent inactive
sessions, and orphan failed receipts; active sessions and spool-backed
deliveries remain uncapped. `Event`, `HookEvent`, `InputKind`, `Status`, `Role`,
`AgentKind`, `NotificationType`, and `MemberState` are `StrEnum` vocabularies.
`Payload`, `Envelope`, `SessionState`, and
`Health` are `TypedDict` schemas; serialized values remain unchanged.
The waiting/running marker is per session, not per pending request: activity from
one parallel tool call can mark the session running while another approval is
still waiting for the human. There is no per-request pending-approval counter.

Which Stop hooks stay waiting is described under callback delivery above. Claude's
StopFailure reports a failed turn; SessionEnd alone does not mean completion.

Claude Code 2.1.322 support uses documented SessionStart/End, subagent, tool, task, teammate, model-switch, failure and notification hooks. Opaque Claude IDs are retained alongside provider-namespaced internal keys. `rex-run` takes its Rex session from `--session`/`REX_SESSION`, a stored binding or an unambiguous Codex/Claude foreground process. Session-level subagent parent edges remain provisional until an explicit immediate-parent registration. Stop with live background tasks or scheduled wakeups means waiting, not completed; monitors and finished tasks do not count. The registry has no stale-id rule, so a dead shell still listed as running stays waiting there.

See [Claude hooks](https://code.claude.com/docs/en/hooks), [subagents](https://code.claude.com/docs/en/sub-agents), and [agent teams](https://code.claude.com/docs/en/agent-teams) for the supported lifecycle and native coordination interfaces. Hook processes never start a model, synthesize mailbox traffic, or expand tool permissions.
