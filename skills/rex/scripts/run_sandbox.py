"""Write limits of a ticketed run or a sandboxed review, as Claude Code settings.

Run with the path of a write_integrity_spec file, it restores the protected files.

Bash runs in Claude Code's sandbox (Seatbelt on macOS, bubblewrap on Linux) and
writes only under the paths listed here. The file tools are limited by ticket_guard,
which gets the same WriteRoots from the environment. No read limit is added here, but
the sandbox itself hides common credential locations.
"""

import contextlib
import hashlib
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from enum import StrEnum
from pathlib import Path
from typing import NotRequired, TypedDict

import rex_client as rex
from ticket_guard import (
    NO_TICKET_ENV,
    REVIEW_ENV,
    REVIEW_OUTPUT_ENV,
    RUN_DIR_ENV,
    WRITE_ROOTS_ENV,
    Refusal,
    TicketError,
)

MACOS = "darwin"
# Not $TMPDIR, which is too long on macOS.
TEMP = Path("/tmp")
# With a longer one, Claude Code 2.1.358 gives commands the shared claude-<uid> instead.
MAX_TEMP_LENGTH = 32
# What Claude Code's sandbox protects in the worktree. On Linux it also puts a device file
# at each missing one while a command runs, which makes git add -A and a rebase fail.
PROTECTED = tuple(
    """
    .bash_profile .bashrc .gitconfig .gitmodules .idea .mcp.json .profile .ripgreprc
    .vscode .zprofile .zshrc .claude/agents .claude/commands .claude/hooks
    .claude/launch.json .claude/loop.md .claude/output-styles .claude/routines
    .claude/scheduled_tasks.json .claude/settings.json .claude/settings.local.json
    .claude/skills .claude/workflows
    """.split()
)
# Where rex-run tells the auto-closer which checkout to check.
INTEGRITY_ENV = "GROKBOT_INTEGRITY"
# In the run directory; the run reads it but may not change it.
BRIEF_COPY = "rex-run-brief.md"
# In a permission rule these are syntax.
RULE_CHARACTERS = frozenset("*?[]()\\")


class LinuxTool(StrEnum):
    """What Claude Code's sandbox needs on Linux; macOS ships its own."""

    BWRAP = "bwrap"
    SOCAT = "socat"


class CacheVariable(StrEnum):
    """Where each tool keeps downloads and builds."""

    BUN = "BUN_INSTALL_CACHE_DIR"
    CARGO = "CARGO_HOME"
    UV = "UV_CACHE_DIR"
    GO_BUILD = "GOCACHE"
    GO_MODULES = "GOMODCACHE"
    GO_PATH = "GOPATH"  # Also holds the checksum database.
    NPM = "npm_config_cache"


class ExcludedCommand(StrEnum):
    """Commands that fail in the sandbox, so they run outside it and can write anywhere.

    List the narrowest subcommand that works. Reasons are in README.md.
    """

    DOCKER_COMPOSE = "docker compose *"
    GIT_FETCH = "git fetch *"
    GIT_PUSH = "git push *"


class MacExcludedCommand(StrEnum):
    """Also excluded on macOS, whose sandbox breaks the TLS checks of these programs."""

    GH_API = "gh api *"
    GH_PR = "gh pr *"
    GH_RUN_LIST = "gh run list *"
    GH_RUN_VIEW = "gh run view *"
    GH_RUN_WATCH = "gh run watch *"
    GLAB_API = "glab api *"
    GLAB_CI_LIST = "glab ci list *"
    GLAB_CI_STATUS = "glab ci status *"
    GLAB_CI_TRACE = "glab ci trace *"
    GLAB_MR = "glab mr *"


class MacReviewCommand(StrEnum):
    """What a sandboxed review runs outside it on macOS, for the same reason. Reads only."""

    GH_PR_CHECKS = "gh pr checks *"
    GH_PR_DIFF = "gh pr diff *"
    GH_PR_VIEW = "gh pr view *"
    GH_RUN_LIST = MacExcludedCommand.GH_RUN_LIST
    GH_RUN_VIEW = MacExcludedCommand.GH_RUN_VIEW
    GH_RUN_WATCH = MacExcludedCommand.GH_RUN_WATCH
    GLAB_CI_LIST = MacExcludedCommand.GLAB_CI_LIST
    GLAB_CI_STATUS = MacExcludedCommand.GLAB_CI_STATUS
    GLAB_CI_TRACE = MacExcludedCommand.GLAB_CI_TRACE
    GLAB_MR_DIFF = "glab mr diff *"
    GLAB_MR_VIEW = "glab mr view *"


@dataclass(frozen=True, slots=True)
class WriteRoots:
    """Where a run may write with any tool. Resolved paths."""

    worktree: Path
    add_dirs: tuple[Path, ...]
    run_dir: Path  # For DONE.md and QUESTION.md.
    scratch: Path

    def paths(self) -> list[Path]:
        return [self.worktree, *self.add_dirs, self.run_dir, self.scratch]

    def exported(self) -> str:
        """The value of ticket_guard.WRITE_ROOTS_ENV. JSON, as a path may hold a colon."""
        return json.dumps([str(path) for path in self.paths()])


@dataclass(frozen=True, slots=True)
class ReviewRoots:
    """What a sandboxed review reads, and where it may write. Resolved paths."""

    worktree: Path
    add_dirs: tuple[Path, ...]
    output: Path | None
    scratch: Path


@dataclass(frozen=True, slots=True)
class GitDirs:
    """A checkout's own git directory, and the one its repository shares."""

    own: Path
    common: Path
    excludes: Path | None  # The user's global ignore file; it may not exist.


class Permissions(TypedDict):
    additionalDirectories: list[str]
    allow: list[str]
    blockWritesOutsideWorkingDirectories: bool


class Filesystem(TypedDict):
    allowWrite: list[str]
    denyWrite: list[str]


class MachService(StrEnum):
    """macOS services a sandboxed command may look up. A lookup grants no write."""

    # uv (rustls-platform-verifier), and others that verify TLS with Security.framework,
    # ask trustd. Without it every download fails with OSStatus -26276.
    TRUSTD = "com.apple.trustd"
    TRUSTD_AGENT = "com.apple.trustd.agent"


class Network(TypedDict):
    allowLocalBinding: bool
    allowMachLookup: NotRequired[list[str]]


class Sandbox(TypedDict):
    enabled: bool
    failIfUnavailable: bool
    autoAllowBashIfSandboxed: bool
    allowUnsandboxedCommands: bool
    excludedCommands: list[str]
    filesystem: Filesystem
    network: Network


class RunSettings(TypedDict):
    """The part of Claude Code's settings that rex-run passes to a ticketed run."""

    disableAllHooks: bool
    env: dict[str, str]
    permissions: Permissions
    sandbox: Sandbox


def missing_tools() -> list[str]:
    """Programs the sandbox needs that are not on PATH."""
    if sys.platform == MACOS:
        return []
    return [tool.value for tool in LinuxTool if not shutil.which(tool)]


def scratch_dir(label: str) -> Path:
    """This run's own temporary directory, created private to the user."""
    parent = TEMP.resolve() / f"rex-{os.getuid()}"
    path = parent / hashlib.sha256(label.encode()).hexdigest()[:8]
    if len(str(path)) > MAX_TEMP_LENGTH:
        raise TicketError(Refusal.BAD_PATH, f"scratch directory is too long: {path}")
    # The parent's name is predictable and /tmp is shared, so do not trust what is there.
    for directory in (parent, path):
        directory.mkdir(mode=0o700, exist_ok=True)
        info = directory.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
            raise TicketError(
                Refusal.BAD_PATH, f"scratch directory is not yours: {directory}"
            )
    return path


def _from_environment(name: str, default: Path) -> Path:
    return Path(os.environ.get(name) or default)


def _installed_tool_dirs() -> list[Path]:
    """Where global installs and self-updates go, which no run may change.

    Denied by name because your own settings can allow more than this module does.
    """
    home = Path.home()
    bun = _from_environment("BUN_INSTALL", home / ".bun")
    go_path = os.environ.get("GOPATH", "").split(os.pathsep)[0] or home / "go"
    directories = [
        home / ".local/bin",
        _from_environment("XDG_DATA_HOME", home / ".local/share") / "uv",
        _from_environment("RUSTUP_HOME", home / ".rustup"),
        _from_environment(CacheVariable.CARGO, home / ".cargo") / "bin",
        bun / "bin",
        bun / "install/global",
        _from_environment("GOBIN", Path(go_path) / "bin"),
    ]
    if npm := shutil.which("npm"):
        # shortcut: npm's default prefix. One set in ~/.npmrc is only not allowed; ask
        # `npm prefix -g` if it has to be denied too.
        prefix = Path(npm).parent.parent
        directories += [prefix / "bin", prefix / "lib/node_modules"]
    return directories


def _shared_temp_dirs() -> list[Path]:
    """Claude Code lets Bash write to the claude ones by default."""
    return [
        Path(tempfile.gettempdir()),
        Path("/var/tmp"),
        TEMP / "claude",
        TEMP / f"claude-{os.getuid()}",
    ]


def _denied(denied: Sequence[Path], writable: Sequence[Path]) -> list[Path]:
    """`denied` and what no run may change. These win over any allowed path."""
    # state_dir creates it, so it is denied on a machine's first launch too.
    own = (*denied, rex.state_dir(), *_installed_tool_dirs())
    paths = [path.resolve() for path in own]
    for shared in _shared_temp_dirs():
        directory = shared.resolve()
        # On Linux /tmp itself may hold the scratch directory. It is not allowed anyway.
        if not any(path.is_relative_to(directory) for path in writable):
            paths.append(directory)
    # On Linux, denying a missing path can leave an empty file there.
    return [path for path in paths if sys.platform == MACOS or path.exists()]


def _tool_environment(scratch: Path) -> dict[str, str]:
    """Temporary files, caches and tool installs of its own, and no self-updates."""
    caches = scratch / "cache"
    return {
        **{
            variable.value: str(caches / variable.name.lower())
            for variable in CacheVariable
        },
        # Claude Code needs all three to stop using the shared claude-<uid>.
        "TMPDIR": str(scratch),
        "CLAUDE_CODE_TMPDIR": str(scratch),
        "CLAUDE_TMPDIR": str(scratch),
        "UV_TOOL_DIR": str(scratch / "uv-tools"),
        "UV_TOOL_BIN_DIR": str(scratch / "bin"),
        "UV_PYTHON_DOWNLOADS": "manual",
        "RUSTUP_AUTO_INSTALL": "0",
        "GOTOOLCHAIN": "local",
        "HOMEBREW_NO_AUTO_UPDATE": "1",
    }


def _git_environment(git: GitDirs, scratch: Path) -> dict[str, str]:
    """For this run's commands only: ignore the device files Linux puts at PROTECTED."""
    excludes = scratch / "git-excludes"
    # It replaces the user's ignore file, so copy that.
    kept = git.excludes.read_bytes() if git.excludes and git.excludes.is_file() else b""
    hidden = "".join(f"/{name}\n" for name in PROTECTED)
    excludes.write_bytes(kept + b"\n" + hidden.encode())
    return {
        "GIT_CONFIG_COUNT": "1",
        "GIT_CONFIG_KEY_0": "core.excludesFile",
        "GIT_CONFIG_VALUE_0": str(excludes),
    }


def _git_writes(git: GitDirs, worktree: Path) -> list[Path]:
    """What a commit in a linked worktree writes in its main repository."""
    if git.own.is_relative_to(worktree):
        return []
    shared = [git.common / name for name in ("objects", "refs", "logs")]
    for directory in shared:
        directory.mkdir(exist_ok=True)
    return [git.own, *shared]


def _git_code(git: GitDirs) -> list[Path]:
    """Code written there would run outside the sandbox at the next git command."""
    hooks = git.common / "hooks"
    hooks.mkdir(exist_ok=True)  # Or the run could make it.
    return [hooks, git.common / "config"]


def excluded_commands() -> list[str]:
    commands: list[StrEnum] = list(ExcludedCommand)
    if sys.platform == MACOS:
        commands += MacExcludedCommand
    return [command.value for command in commands]


def _run_settings(
    *,
    environment: dict[str, str],
    directories: Sequence[Path],
    brief_dir: Path,
    excluded: list[str],
    writes: Sequence[Path],
    denied: Sequence[Path],
) -> RunSettings:
    """Settings for --settings, which project and local settings cannot override."""
    writes = [path.resolve() for path in writes]
    # macOS: tests and dev servers listen on localhost.
    network: Network = {"allowLocalBinding": True}
    if sys.platform == MACOS:
        network["allowMachLookup"] = [service.value for service in MachService]
    readable = not RULE_CHARACTERS & set(str(brief_dir))
    return {
        "disableAllHooks": False,
        "env": environment,
        "permissions": {
            "additionalDirectories": [str(path) for path in directories],
            # Not an additional directory: the sandbox would let Bash write there.
            "allow": [f"Read(/{brief_dir}/**)"] if readable else [],
            # Also refuses edits to Claude Code settings files inside the roots.
            "blockWritesOutsideWorkingDirectories": True,
        },
        "sandbox": {
            "enabled": True,
            "failIfUnavailable": True,
            "autoAllowBashIfSandboxed": True,
            # Ignores dangerouslyDisableSandbox and what repository settings loosen.
            "allowUnsandboxedCommands": False,
            "excludedCommands": excluded,
            "filesystem": {
                "allowWrite": [str(path) for path in writes],
                "denyWrite": [str(path) for path in _denied(denied, writes)],
            },
            "network": network,
        },
    }


def settings(
    roots: WriteRoots,
    brief_dir: Path,
    git: GitDirs | None,
    added: Sequence[GitDirs] = (),
) -> RunSettings:
    """For a ticketed run. `added` are the repositories of its --add-dir directories."""
    writes = roots.paths()
    # A repository's settings could otherwise set these over the exported values.
    environment = {
        WRITE_ROOTS_ENV: roots.exported(),
        RUN_DIR_ENV: str(roots.run_dir),
        NO_TICKET_ENV: "",
        REVIEW_ENV: "",
        REVIEW_OUTPUT_ENV: "",
        **_tool_environment(roots.scratch),
    }
    denied = [roots.run_dir / BRIEF_COPY]
    denied += [roots.worktree / name for name in PROTECTED]
    denied += [path for repository in added for path in _git_code(repository)]
    if git:
        writes += _git_writes(git, roots.worktree)
        denied += _git_code(git)
        environment |= _git_environment(git, roots.scratch)
    return _run_settings(
        environment=environment,
        directories=[roots.run_dir, roots.scratch],
        brief_dir=brief_dir,
        excluded=excluded_commands(),
        writes=writes,
        denied=denied,
    )


def review_settings(
    roots: ReviewRoots, brief_dir: Path, git: GitDirs | None
) -> RunSettings:
    """For a sandboxed review."""
    writes = [path for path in (roots.output, roots.scratch) if path]
    # Working directories, and a linked worktree's repository, are writable by default.
    denied = [roots.worktree, *roots.add_dirs]
    if git:
        denied.append(git.common)
    return _run_settings(
        environment={
            WRITE_ROOTS_ENV: "",
            RUN_DIR_ENV: "",
            NO_TICKET_ENV: "",
            REVIEW_ENV: "1",
            REVIEW_OUTPUT_ENV: str(roots.output or ""),
            INTEGRITY_ENV: "",
            **_tool_environment(roots.scratch),
        },
        directories=writes,
        brief_dir=brief_dir,
        excluded=[command.value for command in MacReviewCommand]
        if sys.platform == MACOS
        else [],
        writes=writes,
        denied=denied,
    )


class GitMode(StrEnum):
    """What a tree entry can be."""

    FILE = "100644"
    EXECUTABLE = "100755"
    LINK = "120000"
    SUBMODULE = "160000"


class Outcome(StrEnum):
    RESTORED = "restored"
    FAILED = "failed"


@dataclass(frozen=True, slots=True)
class IntegritySpec:
    """A checkout as it was at launch, before the run could redirect it."""

    worktree: str
    git_dir: str
    common_dir: str


@dataclass(frozen=True, slots=True)
class Entry:
    mode: GitMode
    content: bytes  # A link's target for GitMode.LINK.


def write_integrity_spec(path: Path, worktree: Path, git: GitDirs) -> Path:
    """`path` must be where the run cannot write."""
    spec = IntegritySpec(str(worktree), str(git.own), str(git.common))
    path.write_text(json.dumps(asdict(spec)))
    return path


def _read_git(spec: IntegritySpec, *arguments: str) -> bytes:
    # Not git diff or git checkout: the run can write its git directory and worktree, and
    # filters or hooks planted there would run here, outside the sandbox. ls-tree and
    # cat-file run none.
    environment = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    environment |= {
        "GIT_DIR": spec.git_dir,
        "GIT_COMMON_DIR": spec.common_dir,
        "GIT_NO_LAZY_FETCH": "1",
    }
    return subprocess.run(
        ["git", "--no-replace-objects", "-c", "core.fsmonitor=false", *arguments],
        cwd=spec.common_dir,
        env=environment,
        capture_output=True,
        check=True,
        timeout=30,
    ).stdout


def _open_parent(worktree: str, name: Path) -> int:
    """The directory holding `name`, made if missing, never reached through a link."""
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    descriptor = os.open(worktree, flags)
    try:
        for part in name.parent.parts:
            with contextlib.suppress(FileExistsError):
                os.mkdir(part, dir_fd=descriptor)
            inner = os.open(part, flags, dir_fd=descriptor)
            os.close(descriptor)
            descriptor = inner
    except OSError:
        os.close(descriptor)
        raise
    return descriptor


def _on_disk(parent: int, name: str) -> Entry | None:
    """None when missing, or neither a file nor a link."""
    try:
        mode = os.stat(name, dir_fd=parent, follow_symlinks=False).st_mode
    except FileNotFoundError:
        return None
    if stat.S_ISLNK(mode):
        return Entry(GitMode.LINK, os.fsencode(os.readlink(name, dir_fd=parent)))
    if not stat.S_ISREG(mode):
        return None
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    with os.fdopen(os.open(name, flags, dir_fd=parent), "rb") as stream:
        kind = GitMode.EXECUTABLE if mode & stat.S_IXUSR else GitMode.FILE
        return Entry(kind, stream.read())


def _replace(parent: int, name: str, entry: Entry) -> None:
    with contextlib.suppress(FileNotFoundError):
        os.unlink(name, dir_fd=parent)
    if entry.mode == GitMode.LINK:
        os.symlink(os.fsdecode(entry.content), name, dir_fd=parent)
        return
    permissions = 0o777 if entry.mode == GitMode.EXECUTABLE else 0o666
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    with os.fdopen(os.open(name, flags, permissions, dir_fd=parent), "wb") as stream:
        stream.write(entry.content)


def _restore(spec: IntegritySpec, name: Path, wanted: Entry, saved: Path) -> str | None:
    """What to log, or None when the file already matches."""
    parent = _open_parent(spec.worktree, name)
    try:
        found = _on_disk(parent, name.name)
        if found == wanted:
            return None
        note = ""
        if found:
            # It may be an edit nobody committed.
            copy = saved / name
            copy.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            copy.write_bytes(found.content)
            note = f" (saved {copy})"
        _replace(parent, name.name, wanted)
        return f"{Outcome.RESTORED} {name}{note}"
    finally:
        os.close(parent)


def restore_protected(path: Path) -> None:
    """After a run, outside the sandbox: PROTECTED files tracked at HEAD must match it.

    Logs beside `path`, the spec, what it restored or could not.
    """
    saved = path.with_suffix(".saved") / str(time.time_ns())
    lines: list[str] = []
    try:
        spec = IntegritySpec(**json.loads(path.read_text()))
        listing = _read_git(
            spec, "ls-tree", "-r", "-z", "--full-tree", "HEAD", "--", *PROTECTED
        )
        for record in filter(None, listing.split(b"\0")):
            details, _, raw = record.partition(b"\t")
            mode, _, sha = details.decode().split()
            if GitMode(mode) == GitMode.SUBMODULE:
                continue
            name = Path(os.fsdecode(raw))
            try:
                # git checkout refuses these names, ls-tree lists them: the run can
                # commit a tree whose ".." leads out of the worktree.
                if name.is_absolute() or {"..", ".git"} & {
                    p.lower() for p in name.parts
                }:
                    raise ValueError("unsafe path in HEAD")
                wanted = Entry(GitMode(mode), _read_git(spec, "cat-file", "blob", sha))
                if line := _restore(spec, name, wanted, saved):
                    lines.append(line)
            except (OSError, ValueError, subprocess.SubprocessError) as error:
                lines.append(f"{Outcome.FAILED} {name}: {error}")
    except (OSError, ValueError, TypeError, subprocess.SubprocessError) as error:
        lines.append(f"{Outcome.FAILED} to check the protected files: {error}")
    if not lines:
        return
    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    text = "".join(f"{now} {line}\n" for line in lines)
    with path.with_suffix(".log").open("a") as log:
        log.write(text)
    print(f"rex-run: protected files:\n{text}", end="", file=sys.stderr)


if __name__ == "__main__":
    restore_protected(Path(sys.argv[1]))
