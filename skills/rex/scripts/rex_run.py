#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Open a Claude Code run in a Rex tab or pane, with a verified Linear ticket.

--rebalance [window|group] only makes panes even again.

--no-ticket --reason "..." opens a planning or diagnosis run that may not edit files.

Exit codes: 2 usage, otherwise ticket_guard.Refusal.
"""

import argparse
import contextlib
import itertools
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import uuid
from collections.abc import Generator, Sequence
from enum import StrEnum
from pathlib import Path
from typing import TypedDict

import claude_models
import guard_profiles
import idle_shell
import rex_autoclose
import rex_client as rex
import rex_layout
import run_records
import run_sandbox
import runtime_policy
import ticket_guard
from run_sandbox import write_private
from ticket_guard import Refusal, TicketError

WRITE_TOOLS = ("Edit", "Write", "NotebookEdit")
CONFIG_NAME = ".claude.json"
PROJECTS_KEY = "projects"
TRUST_KEY = "hasTrustDialogAccepted"
CONFIG_DIR_ENV = "CLAUDE_CONFIG_DIR"
LOCK_WAIT_SECONDS = 3.0
REBALANCE_FLAG = "--rebalance"
# A markdown code fence; the brief's env block is a top-level ```env one.
FENCE = re.compile(r" {0,3}(`{3,}|~{3,})(.*)")
ENV_FENCE = "```env"
BRIEF_COMPOSE_LINE = re.compile(
    rf"^(?:export )?{ticket_guard.COMPOSE_ENV}=([\"']?)([a-z0-9][a-z0-9_-]*)\1[ \t]*$",
    re.MULTILINE,
)


class NeedsInputReason(StrEnum):
    """Why a launch waits for a person."""

    PROTECTED_UNACCEPTED = "protected_path_unaccepted"
    # No sha accepts it.
    PROTECTED_LINK_OUTSIDE = "protected_link_outside"
    PROTECTED_IMPORT_UNRESOLVED = "protected_import_unresolved"


class NeedsInput(TypedDict):
    reason: NeedsInputReason
    head: str
    paths: list[str]


class LaunchRefusal(TypedDict):
    """The line on stdout for the caller."""

    needs_input: NeedsInput


class NeedsInputError(TicketError):
    def __init__(self, refusal: Refusal, message: str, needs: NeedsInput):
        super().__init__(refusal, message)
        self.needs = needs


def require_accepted(directories: Sequence[Path], accepted: Sequence[str]) -> None:
    """Refuse a launch over protected files that differ from origin/main.

    Each such checkout, the worktree listed first, needs its HEAD accepted. A
    protected link that leads out of one is refused whatever was accepted, and so is
    an @path import of an instruction file that cannot be protected.
    """
    for index, path in enumerate(directories):
        git = git_dirs(path)
        found = run_sandbox.protected_differences(git, path) if git else None
        head, outside = (found.head, found.outside) if found else ("", [])
        imports = []
        # An unsafe directory is refused as a write root, and may be all of $HOME.
        if not (outside or unsafe_root(path)):
            imports = run_sandbox.find_imports(path).unresolved
        paths = outside or imports or (found.changed if found else [])
        if not paths or (not (outside or imports) and head and head in accepted):
            continue
        if index:
            paths = [f"{path}/{name}" for name in paths]
        named = ", ".join(map(repr, paths))
        if outside:
            reason = NeedsInputReason.PROTECTED_LINK_OUTSIDE
            message = (
                f"protected links in {path} lead outside the repository checkout or "
                f"to all of it, or cannot be followed: {named}. Remove them"
            )
        elif imports:
            reason = NeedsInputReason.PROTECTED_IMPORT_UNRESOLVED
            message = (
                f"instruction files of {path} have @path imports that cannot be "
                f"protected: {named}. An import must name a readable file in the "
                "checkout, outside .git. Fix or remove it, or put it in backticks"
            )
        else:
            reason = NeedsInputReason.PROTECTED_UNACCEPTED
            message = (
                f"protected paths of {path} differ from origin/main, in HEAD {head} "
                f"or on disk: {named}. To proceed, restore a tracked file in both "
                "(git reset alone leaves it on disk) and move an untracked one out of "
                "the checkout, or have a person review them and relaunch with "
                f"--accept-protected {head}"
            )
        raise NeedsInputError(
            Refusal.PROTECTED_UNACCEPTED,
            message,
            {"reason": reason, "head": head, "paths": paths},
        )


def model_for(role: str, override: str | None) -> claude_models.ClaudeModel:
    if override is None:
        return claude_models.resolve(role)
    allowed = {entry.model for entry in claude_models.load().values()}
    if override not in allowed:
        raise TicketError(
            Refusal.BAD_MODEL,
            f"model {override!r} is not in the policy: {', '.join(sorted(allowed))}",
        )
    return claude_models.ClaudeModel(override)


def directory(value: str, name: str, *, links: bool = True) -> Path:
    given = Path(value).expanduser()
    # An earlier run could have put it there, and what it points at would be granted.
    if not links and given.is_symlink():
        raise TicketError(Refusal.BAD_PATH, f"{name} is a link: {given}")
    path = given.resolve()
    if not path.is_dir():
        raise TicketError(Refusal.BAD_PATH, f"{name} is not a directory: {path}")
    return path


def git(path: Path, *arguments: str) -> bytes:
    """Read from the repository that path is in, whatever GIT_* variables say."""
    environment = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    return subprocess.run(
        ["git", "-C", str(path), "-c", "core.fsmonitor=false", *arguments],
        env=environment,
        capture_output=True,
        check=True,
        timeout=10,
    ).stdout


def rev_parse_paths(path: Path, *flags: str) -> list[Path]:
    output = git(path, "rev-parse", "--path-format=absolute", *flags)
    return [Path(os.fsdecode(line)).resolve() for line in output.splitlines()]


def checkout(path: Path) -> tuple[Path, Path | None]:
    """The top of path's checkout, and the folder of its common .git directory.

    That folder need not be a checkout: see is_main_checkout.
    """
    top, common = rev_parse_paths(path, "--show-toplevel", "--git-common-dir")
    return top, common.parent if common.name == ".git" else None


def git_dirs(path: Path) -> run_sandbox.GitDirs | None:
    """The git directories of path's checkout, or None outside git."""
    try:
        own, common = rev_parse_paths(path, "--git-dir", "--git-common-dir")
        prefix = git(path, "rev-parse", "--show-prefix").rstrip(b"\n")
    except (OSError, subprocess.SubprocessError):
        # An earlier run may have broken it so that its files are not checked.
        if any(os.path.lexists(d / ".git") for d in (path, *path.parents)):
            raise TicketError(
                Refusal.BAD_PATH, f"git cannot read the checkout {path}"
            ) from None
        return None
    if excludes := git_config(path, "path", "core.excludesFile"):
        ignore = path / excludes
    else:
        config = os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config"
        ignore = Path(config) / "git/ignore"
    return run_sandbox.GitDirs(own, common, ignore, os.fsdecode(prefix))


def git_config(path: Path, kind: str, key: str) -> str:
    """The value of a git setting for path, empty if not set."""
    try:
        value = git(path, "config", f"--type={kind}", "--get", key)
    except subprocess.CalledProcessError:
        return ""
    return os.fsdecode(value.rstrip(b"\n"))


def is_main_checkout(path: Path) -> bool:
    """Whether git names path, the folder of a .git directory, as a work tree.

    Not so beside a bare repository, or where core.worktree points elsewhere.
    The state of the files does not matter.
    """
    try:
        top = os.fsdecode(git(path, "rev-parse", "--show-toplevel").rstrip(b"\n"))
        return Path(top).resolve() == path
    except (OSError, subprocess.SubprocessError):
        return False


def is_utf8(path: Path) -> bool:
    """Whether path can be written to the config, which is UTF-8."""
    try:
        str(path).encode()
    except UnicodeEncodeError:
        return False
    return True


def config_dir() -> Path | None:
    """CLAUDE_CONFIG_DIR, absolute, if set."""
    value = os.environ.get(CONFIG_DIR_ENV)
    return Path(value).expanduser().absolute() if value else None


@contextlib.contextmanager
def config_lock(*configs: Path) -> Generator[None]:
    """The directory locks Claude Code takes to write its config."""
    deadline = time.monotonic() + LOCK_WAIT_SECONDS
    held: list[Path] = []
    try:
        # By real parent: one lock reached through two spellings would wait on itself.
        for lock in dict.fromkeys(
            path.parent.resolve() / (path.name + ".lock") for path in configs
        ):
            while True:
                try:
                    lock.mkdir()
                    break
                except FileExistsError:
                    if time.monotonic() >= deadline:
                        raise
                    time.sleep(0.05)
            held.append(lock)
        yield
    finally:
        for lock in reversed(held):
            with contextlib.suppress(OSError):
                lock.rmdir()


def pre_trust(worktree: Path) -> None:
    """Record Claude Code's trust for a checkout, so no dialog stops the run.

    Only the top of a checkout: trust on a parent folder would cover every
    repository under it. Best effort: the run starts whatever happens here.
    """
    try:
        worktree = worktree.resolve()
        top, main = checkout(worktree)
        if top != worktree:
            return
        paths = [worktree]
        if main and main != worktree and is_main_checkout(main):
            paths.append(main)
        # One path the config cannot hold must not lose the other its trust.
        paths = [path for path in paths if is_utf8(path)]
        link = (config_dir() or Path.home()) / CONFIG_NAME
        # Resolved, so a symlinked config is written through rather than replaced.
        config = link.resolve()
        # Claude Code locks beside the link; the target's lock is taken too.
        with config_lock(link, config):
            _record_trust(config, paths)
    except Exception as error:  # noqa: BLE001 - trust must never stop a launch.
        print(f"rex-run: not pre-trusted: {type(error).__name__}", file=sys.stderr)


def _record_trust(config: Path, paths: list[Path]) -> None:
    # A missing config or projects key raises: neither is ours to create.
    data = json.loads(config.read_text(encoding="utf-8"))
    mode = stat.S_IMODE(config.stat().st_mode)
    projects = data.get(PROJECTS_KEY) if isinstance(data, dict) else None
    if not isinstance(projects, dict):
        raise ValueError(PROJECTS_KEY)
    changed = False
    for path in paths:
        entry = projects.setdefault(str(path), {})
        if not isinstance(entry, dict):
            raise ValueError(TRUST_KEY)
        if entry.get(TRUST_KEY) is not True:
            entry[TRUST_KEY] = changed = True
    if not changed:
        return
    descriptor, temporary = tempfile.mkstemp(dir=config.parent, prefix=config.name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            os.fchmod(stream.fileno(), mode)
            json.dump(data, stream, indent=2, ensure_ascii=False)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, config)
    finally:
        Path(temporary).unlink(missing_ok=True)


def unsafe_root(path: Path) -> bool:
    """Whether a run that writes there could change its own limits."""
    return ticket_guard.unsafe_write_root(path) or ticket_guard.overlaps(
        path, rex.STATE.resolve()
    )


def require_sandbox() -> None:
    if missing := run_sandbox.missing_tools():
        raise TicketError(
            Refusal.NO_SANDBOX,
            f"this run needs Claude Code's sandbox; install {' and '.join(missing)} "
            "(Debian: sudo apt-get install bubblewrap socat)",
        )


def prepare_write_roots(
    label: str, worktree: Path, add_dirs: list[Path], settings_file: Path
) -> run_sandbox.WriteRoots:
    """Where a ticketed run may write, refused if that cannot be enforced."""
    require_sandbox()
    run_dir = rex_autoclose.default_run_dir(Path.home(), label)
    run_dir.mkdir(parents=True, exist_ok=True)
    if run_dir.is_symlink():
        # The label's last run may have put it there, to write where it points.
        raise TicketError(Refusal.BAD_PATH, f"the run directory is a link: {run_dir}")
    run_dir = run_dir.resolve()
    for path in (worktree, *add_dirs, run_dir):
        if unsafe_root(path):
            raise TicketError(
                Refusal.BAD_PATH,
                f"a ticketed run may not write to $HOME, / or guard state: {path}",
            )
    return run_sandbox.WriteRoots(
        worktree, tuple(add_dirs), run_dir, run_sandbox.scratch_dir(settings_file)
    )


def tab_label(args: argparse.Namespace) -> str:
    return f"{args.label}-review" if args.review else args.label


def review_number(project: str) -> int:
    """The first number no earlier review of the project has taken."""
    folder = rex.state_dir() / "reviews"
    folder.mkdir(mode=0o700, exist_ok=True)
    for number in itertools.count(1):
        try:
            flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY
            os.close(os.open(folder / f"{project}-{number}", flags, 0o600))
        except FileExistsError:
            continue
        break
    return number


def env_blocks(brief: str) -> list[str]:
    """Each closed ```env block; one quoted inside another fence is not read."""
    blocks: list[str] = []
    lines: list[str] = []
    fence, wanted = "", False
    for line in brief.splitlines():
        found = FENCE.fullmatch(line)
        if not fence:
            if found:
                fence, wanted, lines = found[1], line.rstrip() == ENV_FENCE, []
        elif found and found[1].startswith(fence) and not found[2].strip():
            if wanted:
                blocks.append("\n".join(lines))
            fence = ""
        else:
            lines.append(line)
    return blocks


def compose_project(label: str, brief: Path, review: bool) -> str | None:
    """The run's Compose project: the brief's env block's, else one of its own.

    Worktrees of a repo otherwise share the compose file's name, and one run's
    `down -v` wipes another's volumes. A review always gets its own, whatever the
    brief says; no run's derived name holds a "-", so it is never a reviewed one.
    """
    # Compose takes lowercase letters, digits and "_", starting with no "_".
    project = re.sub(r"[^a-z0-9_]", "", label.lower()).lstrip("_")
    if review:
        project = project or "run"
        return f"{project}-review-{review_number(project)}"
    for block in env_blocks(brief.read_text(errors="replace")):
        if named := BRIEF_COMPOSE_LINE.search(block):
            return named[2]
    return project or None


def launch_script(args: argparse.Namespace, ticket: ticket_guard.Ticket | None) -> str:
    """A None ticket is an unticketed run."""
    model = model_for(args.role, args.model)
    worktree = directory(args.worktree, "worktree", links=False)
    brief = Path(args.brief).expanduser().resolve()
    if not brief.is_file():
        raise TicketError(Refusal.BAD_PATH, f"brief is not a file: {brief}")
    add_dirs = [directory(value, "add-dir", links=False) for value in args.add_dir]
    output = None
    if args.review_output is not None:
        output = directory(args.review_output, "review-output")
        if run_sandbox.RULE_CHARACTERS & set(str(output)):
            raise TicketError(
                Refusal.BAD_PATH,
                f"review-output has permission-rule characters: {output}",
            )
        # Case is ignored here too: on APFS another spelling is the same directory.
        apart = [worktree, *(add_dirs if args.sandbox else [])]
        if unsafe_root(output) or any(
            ticket_guard.overlaps(output, path) for path in apart
        ):
            raise TicketError(
                Refusal.BAD_PATH,
                "review-output must be apart from the worktree, a sandboxed review's "
                f"add-dirs, $HOME, / and guard state: {output}",
            )
    claude = shutil.which("claude")
    if not claude:
        raise TicketError(Refusal.BAD_PATH, "claude is not on PATH")
    roots = None
    integrity = None
    task = brief
    tab = tab_label(args)
    # In Rex's state directory, which no sandboxed run can write.
    state = rex.state_dir().resolve()
    settings_file = state / f"rex-run-{tab}.settings.json"
    if marker := run_sandbox.quarantined(state, [worktree, *add_dirs]):
        raise TicketError(
            Refusal.QUARANTINED,
            "a run left protected files here that could not be restored; check the "
            f"directory named in {marker}, then delete that file",
        )
    try:
        # Before anything is written.
        checkouts = list(dict.fromkeys([worktree, *add_dirs]))
        require_accepted(checkouts, args.accept_protected)
        if ticket and not args.review:
            roots = prepare_write_roots(args.label, worktree, add_dirs, settings_file)
            # So QUESTION.md, looked for next to the brief, is where the run can write.
            task = write_private(
                roots.run_dir / run_sandbox.BRIEF_COPY, brief.read_bytes()
            )
            found = git_dirs(worktree)
            added = [(path, git_dirs(path)) for path in dict.fromkeys(add_dirs)]
            settings = run_sandbox.settings(
                roots, brief.parent, found, [dirs for _, dirs in added if dirs]
            )
            # In the state directory, so the run cannot redirect the check.
            integrity = run_sandbox.write_integrity_spec(
                state / f"rex-run-{tab}.integrity.json", [(worktree, found), *added]
            )
            # A repository's settings could otherwise point the closer elsewhere.
            settings["env"][run_sandbox.INTEGRITY_ENV] = str(integrity)
        elif args.sandbox:
            require_sandbox()
            settings = run_sandbox.review_settings(
                run_sandbox.ReviewRoots(
                    worktree,
                    tuple(add_dirs),
                    output,
                    run_sandbox.scratch_dir(settings_file),
                ),
                brief.parent,
                git_dirs(worktree),
            )
        else:
            # --add-dir asks about a directory Claude has not seen; settings do not.
            granted = [str(path) for path in (brief.parent, output) if path]
            settings = {"permissions": {"additionalDirectories": granted}}
        write_private(settings_file, json.dumps(settings, indent=2).encode())
    except (OSError, subprocess.SubprocessError) as error:
        raise TicketError(
            Refusal.BAD_PATH, f"cannot prepare the writable directories: {error}"
        ) from None
    if ticket:
        identity = {
            ticket_guard.TICKET_ENV: ticket.id,
            ticket_guard.TICKET_URL_ENV: ticket.url,
            "GROKBOT_TASK_ID": ticket.task_id,
        }
    else:
        identity = {
            ticket_guard.NO_TICKET_ENV: "1",
            ticket_guard.NO_TICKET_REASON_ENV: args.reason,
            "GROKBOT_TASK_ID": args.label,
        }
    environment = {
        "PATH": os.environ.get("PATH", ""),
        **identity,
        "GROKBOT_CALLBACK": args.callback,
        ticket_guard.BRIEF_ENV: str(task),
        "GROKBOT_LAUNCHED_AT": str(int(time.time())),  # UTC epoch seconds
    }
    if ticket and (project := compose_project(args.label, brief, args.review)):
        environment[ticket_guard.COMPOSE_ENV] = project
    if parent := os.environ.get("GROKBOT_PARENT_SESSION"):
        environment["GROKBOT_PARENT_SESSION"] = parent
    # pre_trust writes the config found here, so the tab must read the same one.
    if moved := config_dir():
        environment[CONFIG_DIR_ENV] = str(moved)
    if args.review:
        environment[ticket_guard.REVIEW_ENV] = "1"
    if output:
        environment[ticket_guard.REVIEW_OUTPUT_ENV] = str(output)
    if roots:
        environment[ticket_guard.WRITE_ROOTS_ENV] = roots.exported()
        environment[ticket_guard.RUN_DIR_ENV] = str(roots.run_dir)
    if integrity:
        environment[run_sandbox.INTEGRITY_ENV] = str(integrity)
    if args.no_pr:
        environment["GROKBOT_NO_PR"] = "1"
    # Reviewer tabs are left to reap_blocks; unticketed runs cannot write DONE.md.
    if ticket and not args.review:
        environment[rex_autoclose.OPT_IN_ENV] = "1"
    command = [
        claude,
        "--model",
        model.value,
        "--effort",
        claude_models.effort(args.role).value,
        "--settings",
        str(settings_file),  # Absolute: the tab starts in the worktree.
    ]
    for path in add_dirs:
        command += ["--add-dir", str(path)]
    if args.review:
        # Removes the edit tools only: Bash is limited just with --sandbox.
        # The worktree under review must not configure its own reviewer: project and local
        # settings can disable hooks or set env. This also drops project instructions and skills.
        command += ["--setting-sources", "user"]
        denied = WRITE_TOOLS
        if output:
            # So writes in DIR do not prompt; ticket_guard denies the rest. Claude Code
            # matches file writes against Edit(path) rules only, and "//" is absolute.
            command += ["--allowedTools", f"Edit(/{output}/**)"]
            denied = tuple(tool for tool in WRITE_TOOLS if tool != "Write")
        command += ["--disallowedTools", *denied]
    elif not ticket:
        # As for reviews: project settings could disable the guard hooks.
        command += ["--setting-sources", "user", "--disallowedTools", *WRITE_TOOLS]
    prompt = f"Read and carry out the brief at {task}."
    if task != brief:
        prompt += f" It is a copy: files it names may be in {brief.parent}."
    if not ticket:
        prompt = f"Read AGENTS.md and CLAUDE.md in the worktree if present. {prompt}"
    if args.sandbox:
        prompt += (
            " Bash is sandboxed: the worktree is read-only and you can write only under "
            f"{f'{output} and ' if output else ''}$TMPDIR. To run tests or anything "
            "else that writes, copy the worktree into $TMPDIR first."
        )
    command += ["--", prompt]
    run = ["exec " + shlex.join(command)]
    if integrity:
        # Not exec: the check follows Claude Code, also when the tab is interrupted.
        check = shlex.join([sys.executable, run_sandbox.__file__, str(integrity)])
        run = [
            f"export {run_sandbox.TAB_PID_ENV}=$$",
            f"trap {shlex.quote(check)} EXIT",
            "trap : INT",
            "trap 'exit 129' HUP",
            "trap 'exit 143' TERM",
            shlex.join(command),
        ]
    return "\n".join(
        [
            "#!/bin/sh",
            "unset GROKBOT_REVIEW GROKBOT_REVIEW_OUTPUT GROKBOT_NO_PR GROKBOT_PARENT_SESSION "
            f"{ticket_guard.TICKET_ENV} {ticket_guard.TICKET_URL_ENV} "
            f"{ticket_guard.NO_TICKET_ENV} {ticket_guard.NO_TICKET_REASON_ENV} "
            f"{rex_autoclose.OPT_IN_ENV} {ticket_guard.WRITE_ROOTS_ENV} "
            f"{ticket_guard.RUN_DIR_ENV} {run_sandbox.INTEGRITY_ENV} "
            f"{ticket_guard.GUARDED_ENV} {run_sandbox.TAB_PID_ENV}",
            *(
                f"export {key}={shlex.quote(value)}"
                for key, value in environment.items()
            ),
            f"cd {shlex.quote(str(worktree))} || exit 1",
            *run,
            "",
        ]
    )


def open_tab(args: argparse.Namespace, script_text: str) -> tuple[str, str]:
    tab = tab_label(args)
    try:
        script = write_private(
            rex.state_dir().resolve() / f"rex-run-{tab}.sh",
            script_text.encode(),
            0o700,
        )
        cwd = str(Path(args.worktree).expanduser().resolve())
        command = ["/bin/sh", str(script)]
        if args.group or args.beside:
            placed = rex_layout.place(
                rex_layout.Request(
                    args.session,
                    tab,
                    cwd,
                    command,
                    args.group,
                    args.beside,
                    args.grid,
                )
            )
        else:
            placed = rex_layout.new_window(args.session, tab, cwd, command)
    except (
        OSError,
        RuntimeError,
        ValueError,
        KeyError,
        IndexError,
        TypeError,
    ) as error:
        raise TicketError(
            Refusal.REX_FAILED, f"Rex could not open the tab: {error}"
        ) from None
    try:
        idle_shell.close_after_run(placed.session_id, placed.block_id)
    except idle_shell.ERRORS as error:  # The run is open; cleanup never fails it.
        print(
            f"rex-run: default shell not closed: {type(error).__name__}",
            file=sys.stderr,
        )
    try:
        rex_layout.rebalance()  # Panes closed by hand since the last launch.
    except (OSError, RuntimeError, ValueError, KeyError, TypeError) as error:
        print(f"rex-run: not balanced: {type(error).__name__}", file=sys.stderr)
    args.placed_session = placed.session_id
    return placed.window_id, placed.block_id


def launch_native(
    args: argparse.Namespace, ticket: ticket_guard.Ticket
) -> tuple[str, str]:
    """Strict launcher path, reached only after require_launch admission.

    A bootstrap pane waits for its private immutable plan. Native runner checks
    admission again, then binds/mounts before releasing the first model input.
    No project trust or legacy environment authority is transferred.
    """
    import native_runner
    from native_resolver import ResolverConfig
    from guard_binding import RunSpec
    from run_controller import LaunchPlan, ControllerStore
    import role_models

    selected = args.mode_selection
    if not getattr(args, "group", None) and not getattr(args, "beside", None):
        args.group = "ticket-" + ticket.id.lower()
        args.grid = rex_layout.resolve_grid(getattr(args, "grid", None))
    worktree = directory(args.worktree, "worktree")
    brief = Path(args.brief).expanduser().resolve()
    if not brief.is_file():
        raise TicketError(Refusal.BAD_PATH, "native brief is not a file")
    config = ResolverConfig.load()
    # Inspect references before allocating anything. Scope/keys and native
    # serving evidence are independent qualification gates, not this file.
    if config.requester != args.callback:
        raise TicketError(
            Refusal.BAD_PATH, "callback requester does not match fixed resolver"
        )
    if ticket_guard.overlaps(config.registry.parent, worktree):
        raise TicketError(Refusal.BAD_PATH, "native controller state overlaps worktree")
    store = ControllerStore(config.registry)
    role = role_models.Policy().resolve(
        selected.role, selected.tier, selected.provider, profile=selected.profile
    )
    branch = git(worktree, "rev-parse", "--abbrev-ref", "HEAD").decode().strip()
    source_digest = native_runner.policy_digest(selected)
    head = git(worktree, "rev-parse", "HEAD").decode().strip()
    run_id = str(uuid.uuid4())
    root = config.registry.parent / "launches" / run_id
    root.mkdir(mode=0o700, parents=True, exist_ok=False)
    request = root / "request.json"
    owned_brief = root / "brief.md"
    with os.fdopen(
        os.open(owned_brief, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w"
    ) as stream:
        stream.write(brief.read_text())
    runner = Path(__file__).with_name("native_runner.py")
    command = [
        shutil.which("uv") or "uv",
        "run",
        "--script",
        str(runner),
        "--request",
        str(request),
        "--provider",
        args.provider.value,
        "--guard-profile",
        args.guard_profile.value,
    ]
    script = "#!/bin/sh\nexec " + shlex.join(command) + "\n"
    window, block = open_tab(args, script)
    spec = RunSpec(
        run_id,
        1,
        args.provider,
        ticket.task_id,
        ticket.id,
        args.callback,
        args.callback,
        args.label,
        selected.mode,
        str(worktree),
        head,
        str(owned_brief),
        (str(root),),
        None,
        args.placed_session,
        window,
        block,
        selected.runtime_digest,
        source_digest,
        read_roots=(str(worktree),),
        role=selected.role,
        tier=selected.tier,
        model_request=selected.requested_model,
        ticket_verified_at=ticket.verified_at.isoformat(),
        model_effort=selected.effort,
        model_is_alias=role.is_alias,
        mapping_digest=selected.mapping_digest,
        selection_reason=selected.reason,
    )
    route = args.native_route or (
        "codex-app-server-stdio"
        if args.provider is guard_profiles.Provider.CODEX
        else "claude-print-stdio"
    )
    plan = LaunchPlan(
        spec, route, None, None, str(uuid.uuid4()), "unqualified-native-route"
    )
    record = run_records.RunRecord(
        block,
        run_records.RunKind.REVIEW
        if selected.mode == "review"
        else run_records.RunKind.TICKET,
        ticket.task_id,
        ticket.id,
        str(worktree),
        branch,
        str(owned_brief),
        time.time(),
        run_id,
        1,
        args.provider.value,
        selected.mode,
    )
    store.attach(plan)
    try:
        run_records.save_record(record)
        native_runner.write_request(request, plan, args.guard_profile.value)
    except (OSError, ValueError) as error:
        store.abort_bootstrap(
            spec, f"bootstrap publication failed: {type(error).__name__}"
        )
        if store.cleanup_bootstrap(spec, close=native_runner.close_owned_rex):
            native_runner.discard_owned_record(spec)
        raise TicketError(
            Refusal.REX_FAILED, "native bootstrap rejected; diagnostic/outbox retained"
        ) from None
    return window, block


def record_run(
    args: argparse.Namespace, ticket: ticket_guard.Ticket | None, block: str
) -> None:
    """What reap_blocks needs. Best effort."""
    worktree = Path(args.worktree).expanduser().resolve()
    try:
        branch = git(worktree, "rev-parse", "--abbrev-ref", "HEAD").decode().strip()
    except (OSError, ValueError, subprocess.SubprocessError):
        branch = ""
    kind = run_records.RunKind.NO_TICKET
    if ticket:
        kind = run_records.RunKind.REVIEW if args.review else run_records.RunKind.TICKET
    try:
        run_records.save_record(
            run_records.RunRecord(
                block_id=block,
                kind=kind,
                task_id=ticket.task_id if ticket else args.label,
                ticket_id=ticket.id if ticket else "",
                worktree=str(worktree),
                branch=branch,
                brief=str(Path(args.brief).expanduser().resolve()),
                launched_at=time.time(),
            )
        )
    except OSError as error:
        print(f"rex-run: no run record: {type(error).__name__}", file=sys.stderr)


def rebalance(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="rex-run --rebalance", description="Make panes even again."
    )
    parser.add_argument(
        "target", nargs="?", help="a window id or group name (default: every group)"
    )
    target = parser.parse_args(argv).target
    if target and not (
        target.startswith(rex_layout.WINDOW_PREFIX)
        or rex_layout.GROUP_NAME.fullmatch(target)
    ):
        parser.error("not a window id or group name")
    try:
        moved = rex_layout.rebalance(target)
    except (OSError, RuntimeError, ValueError, KeyError, TypeError) as error:
        print(f"rex-run refused: Rex could not rebalance: {error}", file=sys.stderr)
        return Refusal.REX_FAILED
    print(json.dumps({"rebalanced": moved}))
    return 0


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == [REBALANCE_FLAG]:  # Takes none of a launch's arguments.
        return rebalance(argv[1:])
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--provider",
        type=guard_profiles.Provider.parse,
        choices=list(guard_profiles.Provider),
        default=None,
        help="Codex routes refuse until their native guard transport is qualified",
    )
    parser.add_argument(
        "--guard-profile",
        type=guard_profiles.Profile.parse,
        choices=list(guard_profiles.Profile),
        default=None,
        help="strict profiles require qualified binding and independent containment",
    )
    parser.add_argument("--mode", choices=sorted(runtime_policy.MODES))
    parser.add_argument(
        "--native-route",
        choices=("codex-app-server-stdio", "codex-daemon-proxy", "claude-print-stdio"),
    )
    parser.add_argument("--tier", choices=("mechanical", "default", "deep"))
    parser.add_argument(
        "--effort",
        choices=("low", "medium", "high", "xhigh", "max", "ultra", "persistent"),
    )
    parser.add_argument("ticket_arg", nargs="?", help="Linear identifier or issue URL")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--ticket", help="Linear identifier or issue URL")
    mode.add_argument(
        "--no-ticket",
        action="store_true",
        help="planning or diagnosis run that may not edit files",
    )
    parser.add_argument("--reason", default="", help="with --no-ticket: why")
    parser.add_argument("--label", required=True, help="tab label and GROKBOT_TASK_ID")
    parser.add_argument(
        "--role",
        required=False,
        choices=[role.value for role in claude_models.ClaudeRole],
    )
    parser.add_argument("--worktree", required=True)
    parser.add_argument("--brief", required=True)
    parser.add_argument("--callback", required=True, help="bot to notify")
    parser.add_argument(
        "--model", help="override the role's model; must be in claude_models.toml"
    )
    parser.add_argument("--add-dir", action="append", default=[])
    parser.add_argument("--session", default=os.environ.get("REX_SESSION", ""))
    parser.add_argument(
        "--group", help="share a window of panes with this group's runs"
    )
    parser.add_argument("--beside", metavar="BLOCK", help="split next to this block")
    parser.add_argument(
        "--grid",
        metavar="CxR",
        help="with --group or --beside: most panes per window (default: REX_GRID, "
        "~/.config/agent-tooling/rex-layout.toml, then 6x3)",
    )
    parser.add_argument(
        "--review",
        action="store_true",
        help="read-only reviewer run on the same ticket",
    )
    parser.add_argument(
        "--no-pr",
        action="store_true",
        help="the brief needs no PR, so finishing means Done",
    )
    parser.add_argument(
        "--review-output",
        metavar="DIR",
        help="with --review: let Write create files under DIR only. User and managed "
        "settings allow rules still apply, and Bash is limited only with --sandbox",
    )
    parser.add_argument(
        "--sandbox",
        action="store_true",
        help="with --review: Bash also writes only under --review-output and a "
        "scratch directory. Other ticketed runs are always sandboxed",
    )
    parser.add_argument(
        "--accept-protected",
        metavar="SHA",
        action="append",
        default=[],
        help="a person accepts how the protected files of a HEAD, at this full sha, "
        "differ from origin/main; once for the worktree and each such --add-dir",
    )
    args = parser.parse_args(argv)
    if args.ticket_arg and args.ticket:
        parser.error("positional ticket and --ticket cannot both be supplied")
    if args.ticket_arg:
        args.ticket = args.ticket_arg
    if args.mode:
        if args.add_dir or args.no_pr:
            parser.error(
                "--add-dir and --no-pr require separately qualified native semantics; use legacy CLI only"
            )
        if args.role or args.review or args.no_ticket:
            parser.error(
                "--mode cannot be combined with legacy --role, --review or --no-ticket"
            )
        try:
            selected = runtime_policy.resolve(
                args.mode,
                provider=args.provider.value if args.provider else None,
                tier=args.tier,
                effort=args.effort,
                model=args.model,
            )
        except runtime_policy.RuntimePolicyError as error:
            parser.error(str(error))
        args.provider = guard_profiles.Provider.parse(selected.provider)
        if (
            args.guard_profile is not None
            and args.guard_profile
            != guard_profiles.Profile.parse(selected.admission_profile)
        ):
            parser.error("--guard-profile conflicts with the selected --mode")
        args.guard_profile = guard_profiles.Profile.parse(selected.admission_profile)
        args.role = selected.role
        args.model = selected.requested_model
        args.effort = selected.effort
        args.tier = selected.tier
        args.mode_selection = selected
        if args.native_route is not None and not args.native_route.startswith(
            args.provider.value + "-"
        ):
            parser.error("--native-route belongs to a different provider")
        if not args.ticket and not args.no_ticket:
            parser.error("--mode requires a positional ticket or --ticket")
    else:
        if args.native_route is not None:
            parser.error("--native-route requires --mode")
        if args.tier is not None or args.effort is not None:
            parser.error("--tier and --effort require --mode")
        if args.role is None:
            parser.error("--role is required without --mode")
        args.provider = args.provider or guard_profiles.Provider.CLAUDE
        args.guard_profile = args.guard_profile or guard_profiles.Profile.LEGACY
        if bool(args.ticket) == bool(args.no_ticket):
            parser.error("provide exactly one ticket or --no-ticket")
    if args.review_output is not None and not args.review:
        parser.error("--review-output requires --review")
    if args.sandbox and not args.review:
        parser.error("--sandbox requires --review")
    if args.no_ticket and not args.reason.strip():
        parser.error("--no-ticket requires --reason")
    if args.no_ticket and args.review:
        parser.error("--no-ticket cannot be combined with --review")
    if args.reason and not args.no_ticket:
        parser.error("--reason requires --no-ticket")
    if args.group is not None and not rex_layout.GROUP_NAME.fullmatch(args.group):
        parser.error("--group takes letters, digits, '.', '_' and '-', up to 64")
    if args.beside == "":  # An unset shell variable.
        parser.error("--beside needs a block id")
    if args.group or args.beside:
        try:
            args.grid = rex_layout.resolve_grid(args.grid)
        except (OSError, ValueError) as error:
            parser.error(str(error))
    elif args.grid is not None and not args.mode:
        parser.error("--grid requires --group or --beside")
    if args.group and args.beside:
        owner = rex_layout.group_of(args.beside)
        if owner not in (None, args.group):
            parser.error(f"--beside block is in group {owner}, not {args.group}")
    try:
        guard_profiles.require_launch(args.provider, args.guard_profile)
        ticket = None
        if args.no_ticket:
            if not ticket_guard.TASK_ID.fullmatch(args.label):
                raise TicketError(
                    Refusal.BAD_TASK_ID, "--label is not a usable task id"
                )
        else:
            requested = ticket_guard.issue_id(args.ticket)
            if not requested:
                raise TicketError(
                    Refusal.BAD_TICKET, "--ticket is not a Linear issue id or URL"
                )
            ticket = ticket_guard.load(args.label)
            if requested != ticket.id:
                raise TicketError(
                    Refusal.TICKET_MISMATCH, "--ticket does not match the ticket record"
                )
        if args.mode:
            if ticket is None:
                raise TicketError(Refusal.BAD_TICKET, "native runs require a ticket")
            window, block = launch_native(args, ticket)
        else:
            script = launch_script(args, ticket)
            pre_trust(Path(args.worktree).expanduser())
            window, block = open_tab(args, script)
            record_run(args, ticket, block)
    except guard_profiles.AdmissionRefused as error:
        selected = getattr(args, "mode_selection", None)
        if selected:
            print(
                "rex-run selection: "
                + json.dumps(
                    {
                        "mode": selected.mode,
                        "provider": selected.provider,
                        "model": selected.requested_model,
                        "effort": selected.effort,
                        "reason": selected.reason,
                        "runtime_digest": selected.runtime_digest,
                        "mapping_digest": selected.mapping_digest,
                    },
                    sort_keys=True,
                ),
                file=sys.stderr,
            )
        print(f"rex-run refused: {error}", file=sys.stderr)
        return Refusal.UNSUPPORTED_PROFILE
    except TicketError as error:
        print(f"rex-run refused: {error}", file=sys.stderr)
        if isinstance(error, NeedsInputError):
            print(json.dumps(LaunchRefusal(needs_input=error.needs)))
        return error.refusal
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        print(
            f"rex-run refused: native setup failed ({type(error).__name__})",
            file=sys.stderr,
        )
        return Refusal.BAD_PATH
    print(
        json.dumps(
            {
                "window_id": window,
                "block_id": block,
                **(
                    {"ticket": {"id": ticket.id, "url": ticket.url}}
                    if ticket
                    else {"no_ticket": True, "no_ticket_reason": args.reason}
                ),
            }
        )
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
