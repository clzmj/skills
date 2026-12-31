"""Write limits of a ticketed run or a sandboxed review, as Claude Code settings.

Run with the path of a write_integrity_spec file, it restores the protected files.

Bash runs in Claude Code's sandbox (Seatbelt on macOS, bubblewrap on Linux) and
writes only under the paths listed here. The file tools are limited by ticket_guard,
which gets the same WriteRoots from the environment. No read limit is added here, but
the sandbox itself hides common credential locations.
"""

import contextlib
import fcntl
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from base64 import b64decode, b64encode
from collections.abc import Generator, Iterator, Sequence
from dataclasses import asdict, dataclass, replace
from enum import StrEnum
from pathlib import Path, PurePath
from typing import NotRequired, TypedDict

import rex_client as rex
from ticket_guard import (
    ANY_DEPTH,
    ANY_DEPTH_NAMES,
    CONFIG_DIRS,
    GUARDED_ENV,
    INSTRUCTION_FILES,
    INSTRUCTION_NAMES,
    NO_TICKET_ENV,
    PROTECTED,
    REVIEW_ENV,
    REVIEW_OUTPUT_ENV,
    RUN_DIR_ENV,
    UNSEARCHED_DIRS,
    WRITE_ROOTS_ENV,
    Refusal,
    TicketError,
    is_protected,
    overlaps,
)

MACOS = "darwin"
# Not $TMPDIR, which is too long on macOS.
TEMP = Path("/tmp")
# With a longer one, Claude Code 2.1.358 gives commands the shared claude-<uid> instead.
MAX_TEMP_LENGTH = 32
MAX_NAME = 255  # Bytes in one file name, on APFS and ext4.
# To open a directory, but not through a link.
DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
QUARANTINE = "rex-run-quarantine-"
# Where rex-run tells the callback and the auto-closer which checkouts to check.
INTEGRITY_ENV = "GROKBOT_INTEGRITY"
# The rest of PROTECTED; instruction files are found by name.
PROTECTED_BY_PATH = tuple(name for name in PROTECTED if name not in INSTRUCTION_FILES)
# The tab script's process id, for the closer to see when the tab is gone.
TAB_PID_ENV = "GROKBOT_TAB_PID"
# How long the closer waits for that after closing the tab.
EXIT_WAIT_SECONDS = 30.0
CHECK_FAILED = "(check failed)"
# In the run directory; the run reads it but may not change it.
BRIEF_COPY = "rex-run-brief.md"
# In a permission rule these are syntax.
RULE_CHARACTERS = frozenset("*?[]()\\")
# An @path import as Claude Code reads one: at the start of a line, or after a space or
# the Markdown that can open a piece of text. A backslash keeps a space in the path.
IMPORT = re.compile(r"(?:^|[\s*_~\[|>])@((?:\\ |[^\s\\])+)")
IMPORT_START = re.compile(r"\./|~/|/.|[A-Za-z0-9._-]")
# Where Markdown can end the text that an import is in.
MARKDOWN = re.compile(r"[*_~`<|\[\]]")
# What protection reads: every @, whatever surrounds it. A lookahead, to try each one.
REFERENCE = re.compile(r"@(?=((?:\\ |[^\s\\])+))")
# Markdown and punctuation that can follow a path.
TRAILING = "*_~`<>|[](){}\"'.,;:!?"
# Claude Code's worktrees, other sessions' work: the restore leaves all in it alone.
WORKTREES = ".claude/worktrees"
# What a code-aware parse does not read: a code span and a fenced code block.
CODE_SPAN = re.compile(r"(?<!`)(`+)(?!`).+?(?<!`)\1(?!`)")
FENCE = re.compile(r" {0,3}(`{3,}(?=[^`]*$)|~{3,})")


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
    prefix: str = ""  # Of the directory below the checkout's top, with a final slash.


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


def write_private(path: Path, content: bytes, mode: int = 0o600) -> Path:
    """Replace path with a new file, never writing through a link a run may have left.

    Raises if the directory itself is a link.
    """
    parent = os.open(path.parent, DIRECTORY)
    try:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(path.name, dir_fd=parent)
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
        descriptor = os.open(path.name, flags, mode, dir_fd=parent)
    finally:
        os.close(parent)
    with os.fdopen(descriptor, "wb") as stream:
        os.fchmod(stream.fileno(), mode)
        stream.write(content)
    return path


def _discard_scratch(settings_file: Path, parent: Path) -> None:
    """Remove the scratch directory of the launch that wrote settings_file, if any."""
    try:
        old = Path(json.loads(settings_file.read_text())["env"]["TMPDIR"])
    except (OSError, ValueError, KeyError, TypeError):
        return
    if old.parent != parent or old.name == "..":
        return
    try:
        # Go's module cache is read-only. Neither call follows a link.
        for *_, descriptor in os.fwalk(old):
            os.fchmod(descriptor, 0o700)
        shutil.rmtree(old)
    except FileNotFoundError:
        pass
    except (OSError, RecursionError) as error:
        # It is not used again, so this only costs disk space.
        print(f"rex-run: could not remove {old}: {error}", file=sys.stderr)


def scratch_dir(settings_file: Path) -> Path:
    """A new temporary directory for this launch, private to the user.

    Never one that a run could write before: it may have left links there. Replaces
    the one of the launch that wrote settings_file, which no run can change.
    """
    parent = TEMP.resolve() / f"rex-{os.getuid()}"
    parent.mkdir(mode=0o700, exist_ok=True)
    # Its name is predictable and /tmp is shared, so do not trust what is there.
    info = parent.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
        raise TicketError(Refusal.BAD_PATH, f"scratch directory is not yours: {parent}")
    _discard_scratch(settings_file, parent)
    path = Path(tempfile.mkdtemp(prefix="", dir=parent))
    if len(str(path)) > MAX_TEMP_LENGTH:
        path.rmdir()
        raise TicketError(Refusal.BAD_PATH, f"scratch directory is too long: {path}")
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
    hidden = "".join(
        f"/{name}\n" for name in PROTECTED if name not in INSTRUCTION_FILES
    )
    write_private(excludes, kept + b"\n" + hidden.encode())
    return {
        "GIT_CONFIG_COUNT": "1",
        "GIT_CONFIG_KEY_0": "core.excludesFile",
        "GIT_CONFIG_VALUE_0": str(excludes),
    }


def _git_writes(git: GitDirs, worktree: Path) -> list[Path]:
    """What a commit in a linked worktree writes in its main repository."""
    if git.own.is_relative_to(worktree):
        return []
    # An earlier run could write the files that name these directories, and could put a
    # link in place of a shared one. Allowing what they name would let it out.
    if not _is_linked(git, worktree):
        raise TicketError(
            Refusal.BAD_PATH,
            f"{worktree} is not a linked worktree of {git.common}: check its .git file",
        )
    shared = [git.common / name for name in ("objects", "refs", "logs")]
    for directory in shared:
        directory.mkdir(exist_ok=True)
        if directory.is_symlink():
            raise TicketError(Refusal.BAD_PATH, f"{directory} is a link")
    return [git.own, *shared]


def _is_linked(git: GitDirs, worktree: Path) -> bool:
    """Whether the repository also names this worktree as the owner of git.own."""
    if git.own.parent != git.common / "worktrees":
        return False
    try:
        named = (git.own / "gitdir").read_text().rstrip("\n")
    except (OSError, ValueError):
        return False
    pointer = (git.own / named).resolve()  # The worktree's .git file.
    return pointer.name == ".git" and overlaps(pointer.parent, worktree)


def _git_code(git: GitDirs) -> list[Path]:
    """Code written there would run outside the sandbox at the next git command."""
    hooks = git.common / "hooks"
    hooks.mkdir(exist_ok=True)  # Or the run could make it.
    # config.worktree can name other hooks, and commondir another repository's.
    return [
        hooks,
        git.common / "config",
        git.own / "config.worktree",
        git.own / "commondir",
    ]


def _instruction_globs(directory: Path) -> list[Path]:
    """macOS only: ANY_DEPTH paths not there at launch, at any depth, in any case."""
    if set("*?[]") & set(str(directory)):
        raise TicketError(Refusal.BAD_PATH, f"{directory} holds *, ?, [ or ]")
    globs = []
    for name in ANY_DEPTH:
        folded = "".join(
            f"[{c.upper()}{c.lower()}]" if c.isalpha() else c for c in name
        )
        globs.append(directory / "**" / folded)
        if name in CONFIG_DIRS:
            globs.append(directory / "**" / folded / "**")
    return globs


def _config_dirs(names: Sequence[str]) -> set[str]:
    """The agent configuration directories that hold any of these paths."""
    return {
        "/".join(parts[: end + 1])
        for parts in (name.split("/") for name in names)
        for end, part in enumerate(parts[:-1])
        if part.casefold() in CONFIG_DIRS
    }


@dataclass(frozen=True, slots=True)
class Imports:
    """What the @path imports of a checkout's instruction files lead to."""

    files: list[Path]
    unresolved: list[str]  # "<file>: @<path>", from the top of the checkout.
    missing: list[Path]  # Named in the checkout but not there: a run could write one.
    broken: list[Path]  # Those of missing that the code-aware parse finds.


def _import_paths(text: str) -> Iterator[str]:
    fence, comment = "", False
    for line in text.splitlines():
        if fence:
            closing = line.strip()
            if closing.startswith(fence) and set(closing) == {fence[0]}:
                fence = ""
            continue
        # A fence inside an HTML comment is none.
        if not comment and (opened := FENCE.match(line)):
            fence = opened[1]
            continue
        line = CODE_SPAN.sub(" ", line)
        if "<!--" in line or "-->" in line:
            comment = line.rfind("<!--") > line.rfind("-->")
        yield from IMPORT.findall(line)


def _is_instructions(path: PurePath) -> bool:
    """Whether Claude Code or Codex loads this file, imports and all."""
    parts = [part.casefold() for part in path.parts]
    rule = (".claude", "rules") in zip(parts, parts[1:])
    return parts[-1] in INSTRUCTION_NAMES or (rule and parts[-1].endswith(".md"))


def _spelled(folder: Path, part: str) -> str:
    """The name that `part` has in `folder`: on APFS, readme.md finds README.md."""
    names = os.listdir(folder)
    if part in names:
        return part
    wanted = os.lstat(folder / part)
    return next(n for n in names if os.path.samestat(os.lstat(folder / n), wanted))


def _follow(top: Path, path: Path) -> tuple[list[Path], Path]:
    """The links on the way from `top` to `path`, and where it ends, spelled as on disk.

    Stops at a link that leaves `top`.
    """
    links: list[Path] = []
    at, parts = top, list(path.relative_to(top).parts)
    while parts:
        at /= _spelled(at, parts.pop(0))
        if at.is_symlink():
            links.append(at)
            end = Path(os.path.normpath(at.parent / os.readlink(at)))
            if len(links) > MAX_LINKS or not end.is_relative_to(top):
                break
            at, parts = top, [*end.relative_to(top).parts, *parts]
    return links, at


def _import_target(top: Path, target: Path) -> list[Path] | None:
    """What to protect for an import of `target`: the links to it, then the file.

    Empty when there is no file, so Claude Code loads nothing. None for one that cannot
    be protected: outside the checkout, under .git, or unreadable.
    """
    try:
        mode = os.stat(target).st_mode
    except PermissionError:
        return None
    except (OSError, ValueError):
        return []
    if not stat.S_ISREG(mode):
        return []
    real = Path(os.path.realpath(target))
    if not real.is_relative_to(top) or not os.access(real, os.R_OK):
        return None
    try:
        end = _follow(top, real)[1]
        links = _follow(top, target)[0] if target.is_relative_to(top) else []
    except (OSError, StopIteration):
        return None
    found = [*links, end]
    for path in found:
        if ".git" in (part.casefold() for part in path.relative_to(top).parts):
            return None
    return found


def _is_absent(top: Path, path: Path) -> bool:
    """Whether a run could create a file at `path`: nothing there, and a valid name."""
    parts = path.relative_to(top).parts
    # lstat reports a missing folder before it looks at the names below it.
    if any(len(os.fsencode(part)) > MAX_NAME for part in parts):
        return False
    try:
        os.lstat(path)
    except (FileNotFoundError, NotADirectoryError):
        return ".git" not in (part.casefold() for part in parts)
    except OSError:
        return False
    return False


def find_imports(directory: Path) -> Imports:
    """Follows the @path imports of the instruction files a run in `directory` loads.

    Those are the files at every level from the top of its checkout down to it, and all
    below it.

    Read twice, as no regex parses Markdown as Claude Code does. Every file that any @
    names is protected, or recorded as missing. Only what the code-aware parse finds,
    along a chain of such, can be unresolved or broken.
    """
    directory = directory.resolve()
    top = next(
        (p for p in (directory, *directory.parents) if (p / ".git").exists()), directory
    )
    # (path, whether imported, whether Claude Code surely loads it)
    queue = [
        (above / name, False, True)
        for above in directory.parents
        if above.is_relative_to(top)
        for name in os.listdir(above)
        if name.casefold() in ANY_DEPTH_NAMES
    ]
    with _directory(None, str(directory)) as here:
        queue += [(directory / name, False, True) for name in _instructions(here)]
    files: set[Path] = set()
    unresolved: set[str] = set()
    missing: set[Path] = set()
    broken: set[Path] = set()
    seen: set[tuple[Path, bool, bool]] = set()
    listed: set[Path] = set()
    while queue:
        path, imported, loaded = queue.pop()
        if (path, imported, loaded) in seen:
            continue
        seen.add((path, imported, loaded))
        real = Path(os.path.realpath(path))
        # A link out of the checkout is refused as a protected link.
        if not real.is_relative_to(top) or real == top:
            continue
        if real.is_dir():
            # A linked directory, such as of rules; once, as links can loop.
            if real not in listed:
                listed.add(real)
                queue += [(path / name, False, loaded) for name in os.listdir(real)]
            continue
        if not real.is_file() or not (
            imported or _is_instructions(path.relative_to(top))
        ):
            continue
        content = real.read_text("utf-8-sig", errors="replace")
        imports = set(_import_paths(content)) if loaded else set()
        for found in imports.union(REFERENCE.findall(content)):
            sure = found in imports
            name = found.replace("\\ ", " ").partition("#")[0]
            if "\0" in name:
                continue
            # Markdown may close around the path: try it without that too.
            trimmed = name.rstrip(TRAILING)
            cuts = (name[: m.start()] for m in MARKDOWN.finditer(name))
            names = {name, trimmed, *cuts}
            # A linked file may be read from either place.
            for base in {path.parent, real.parent}:
                for text in filter(IMPORT_START.match, names):
                    raw = os.path.join(base, os.path.expanduser(text))
                    target = Path(os.path.normpath(raw))
                    protect = _import_target(top, target)
                    if protect is None:
                        if sure:
                            unresolved.add(f"{path.relative_to(top)}: @{found}")
                    elif protect:
                        files.update(protect)
                        inside = target.is_relative_to(top)
                        queue.append((target if inside else protect[-1], True, sure))
                    else:
                        absent = Path(os.path.realpath(target))
                        if absent.is_relative_to(top) and _is_absent(top, absent):
                            missing.add(absent)
                            if sure:
                                broken.add(absent)
    return Imports(*(sorted(found) for found in (files, unresolved, missing, broken)))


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
    checkouts = (roots.worktree, *roots.add_dirs)
    denied += [directory / name for directory in checkouts for name in PROTECTED]
    linked: list[Path] = []  # What instruction links point at.
    for directory in checkouts:
        if directory.is_dir():
            with _directory(None, str(directory)) as top:
                names = list(_instructions(top))
            found = [directory / name for name in names]
            denied += found
            denied += [directory / name for name in sorted(_config_dirs(names))]
            linked += [path.resolve() for path in found if path.is_symlink()]
            imported = find_imports(directory).files
            denied += imported
            linked += imported
        if sys.platform == MACOS:
            denied += _instruction_globs(directory.resolve())
    code = [path for repository in added for path in _git_code(repository)]
    # A linked worktree's .git file: removed or redirected, the next launch would not
    # check this repository. Only one that exists: Linux would create it otherwise.
    denied += [path for d in checkouts if (path := d / ".git").is_file()]
    if git:
        writes += _git_writes(git, roots.worktree)
        code += _git_code(git)
        environment |= _git_environment(git, roots.scratch)
    denied += code
    environment[GUARDED_ENV] = json.dumps([str(path) for path in (*code, *linked)])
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
            GUARDED_ENV: "",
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
    REMOVED = "removed"
    FAILED = "protected_restore_failed"
    COMMITTED = "protected_path_committed"
    REVERTED = "protected_path_reverted"
    SKIPPED = "protected_restore_skipped"
    ORIGIN_MOVED = "origin_main_moved"


@dataclass(frozen=True, slots=True)
class Recorded:
    """A protected file as it was at launch: HEAD's, or one git does not track."""

    mode: str  # A GitMode.
    content: str  # Base64, copied at launch: the run can write the object store.


# "<mode> <object id>" by path in the directory.
Tree = dict[str, str]


@dataclass(frozen=True, slots=True)
class Checkout:
    """The worktree or an added directory, before the run could change anything."""

    root: str
    git_dir: str  # Empty outside git, as is common_dir.
    common_dir: str
    prefix: str  # See GitDirs.
    base: str  # The commit; empty without one.
    tree: Tree  # What the base commit has at protected paths.
    head: Tree  # And what HEAD had.
    above: Tree  # And had over a subdirectory checkout; see _above.
    origin: str  # The commit of origin/main; empty without one.
    files: dict[str, Recorded]  # By path in the directory.
    # What the instructions import from the directory: protected like PROTECTED.
    imports: list[str]
    nested: dict[str, str]  # The nested checkout that held each file of files in one.
    missing: list[str]  # Import targets that were not there, in HEAD or on disk.

    def folded_imports(self) -> frozenset[str]:
        return frozenset(name.casefold() for name in (*self.imports, *self.missing))

    def git(self) -> GitDirs | None:
        if not self.git_dir:
            return None
        return GitDirs(
            Path(self.git_dir), Path(self.common_dir), None, prefix=self.prefix
        )


@dataclass(frozen=True, slots=True)
class Entry:
    mode: GitMode
    content: bytes  # A link's target for GitMode.LINK.


# Reading or changing files that a run left can raise any of these.
FILE_ERRORS = (OSError, ValueError, RecursionError)
SPEC_ERRORS = (*FILE_ERRORS, TypeError, KeyError, AttributeError)


def _read_git(git: GitDirs, *arguments: str) -> bytes:
    # Not git diff or git checkout: the run can write its git directory and worktree, and
    # filters or hooks planted there would run here, outside the sandbox. These run none.
    environment = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    environment |= {
        "GIT_DIR": str(git.own),
        "GIT_COMMON_DIR": str(git.common),
        "GIT_NO_LAZY_FETCH": "1",
    }
    return subprocess.run(
        ["git", "--no-replace-objects", "-c", "core.fsmonitor=false", *arguments],
        cwd=git.common,
        env=environment,
        capture_output=True,
        check=True,
        timeout=30,
    ).stdout


def _tree(git: GitDirs, commit: str, imports: frozenset[str] = frozenset()) -> Tree:
    """What a commit has at protected paths, `imports` among them.

    Case is ignored: on APFS .Claude is .claude.
    """
    found: Tree = {}
    for path, entry in _listing(git, commit).items():
        top, name = path[: len(git.prefix)], path[len(git.prefix) :]
        folded = name.casefold()
        if top.casefold() == git.prefix.casefold() and (
            is_protected(folded) or folded in imports
        ):
            found[name] = entry
    return found


def _listing(git: GitDirs, commit: str) -> Tree:
    """Everything a commit has, by path from the top of the checkout."""
    listing = _read_git(git, "ls-tree", "-r", "-z", "--full-tree", commit)
    found: Tree = {}
    for record in filter(None, listing.split(b"\0")):
        details, _, path = record.partition(b"\t")
        mode, _, sha = details.decode().split()
        found[os.fsdecode(path)] = f"{mode} {sha}"
    return found


def _above(git: GitDirs, commit: str) -> Tree:
    """_tree at each level over a checkout that is a subdirectory, by path from it."""
    parts = git.prefix.split("/")[:-1]
    found: Tree = {}
    for depth in range(len(parts)):
        prefix = "".join(f"{part}/" for part in parts[:depth])
        for name, entry in _tree(replace(git, prefix=prefix), commit).items():
            found[os.path.relpath(prefix + name, git.prefix)] = entry
    return found


ORIGIN_MAIN = "refs/remotes/origin/main"
# Casefolded; neither the launch check nor the restore minds files of this name.
FINDER_FILE = ".ds_store"
# More in a row than this cannot be followed.
MAX_LINKS = 40


def _commit(git: GitDirs, name: str) -> str:
    """The commit that `name` is, empty without one."""
    try:
        commit = _read_git(git, "rev-parse", "--verify", "-q", f"{name}^{{commit}}")
    except subprocess.CalledProcessError:
        return ""
    return commit.decode().strip()


def _base_commit(git: GitDirs) -> str:
    """Where the branch left origin/main; the launch HEAD without one."""
    try:
        base = _read_git(git, "merge-base", "HEAD", ORIGIN_MAIN)
    except subprocess.CalledProcessError:
        return _commit(git, "HEAD")
    return base.decode().strip()


def _is_finder_file(path: str, *kinds: str | None) -> bool:
    """Whether to leave `path` alone: Finder writes such files anywhere.

    `kinds` are the modes or tree entries it has; a link by the name is still one.
    """
    return os.path.basename(path).casefold() == FINDER_FILE and not any(
        kind and _is_link(kind) for kind in kinds
    )


def _differing(first: Tree, second: Tree) -> set[str]:
    return {
        name
        for name in first.keys() | second.keys()
        if first.get(name) != second.get(name)
        and not _is_finder_file(name, first.get(name), second.get(name))
    }


@dataclass(frozen=True, slots=True)
class Differences:
    """What a launch finds at protected paths, by path from its directory."""

    head: str  # Empty without a commit.
    changed: list[str]  # HEAD or the disk differs from origin/main.
    outside: list[str]  # Links, in HEAD or on disk, that lead out of the checkout.


def _within(tree: Tree, scope: str) -> Tree:
    """The entries at or below `scope`, and any file or link in place of its parents.

    Case is ignored, as in _tree.
    """
    folded = scope.casefold()
    parts = folded.split("/")
    parents = {"/".join(parts[:end]) for end in range(1, len(parts))}
    return {
        path: entry
        for path, entry in tree.items()
        if (name := path.casefold()) == folded
        or name.startswith(f"{folded}/")
        or name in parents
    }


def _changed(first: Tree, second: Tree) -> set[str]:
    """The paths where two sides differ, case ignored."""
    names: dict[str, str] = {}
    sides: list[dict[str, list[str]]] = [{}, {}]
    for side, tree in zip(sides, (first, second), strict=True):
        for path, entry in sorted(tree.items()):
            if _is_finder_file(path, entry):
                continue
            names[path.casefold()] = path
            side.setdefault(path.casefold(), []).append(entry)
    return {
        path
        for name, path in names.items()
        if sorted(sides[0].get(name, [])) != sorted(sides[1].get(name, []))
    }


@dataclass(frozen=True, slots=True)
class Link:
    path: str  # From the top of the checkout.
    text: str
    loaded: bool  # In HEAD or on disk, not only in origin/main.


def _disk_entry(top: int, path: str, length: int) -> str:
    """What is on disk as a tree entry, hashed here: git would run the run's filters."""
    found = _on_disk(top, path)
    if not found:
        return "special"
    algorithm = "sha1" if length == 40 else "sha256"
    blob = b"blob %d\0" % len(found.content) + found.content
    return f"{found.mode} {hashlib.new(algorithm, blob).hexdigest()}"


def _is_link(entry: str) -> bool:
    return entry.partition(" ")[0] == GitMode.LINK


def _target(root: Path, path: str, text: str) -> str | None:
    """Where the link at `path`, saying `text`, leads, from `root`.

    None out of it, to all of it, or where the text alone cannot tell: ".." after a
    name depends on what that name is. A link among the names is found at the next step.
    """
    names = [name for name in text.split("/") if name not in ("", ".")]
    while names[:1] == [".."]:
        del names[0]
    if ".." in names or "\0" in text:
        return None
    # `path` has no link above it, so ".." at the start of the text is exact.
    target = Path(os.path.normpath(root / os.path.dirname(path) / text))
    if target == root or not target.is_relative_to(root):
        return None
    return str(target.relative_to(root))


def protected_differences(git: GitDirs, directory: Path) -> Differences:
    """How HEAD and the disk differ from origin/main on protected paths.

    Before a launch: the run would load what an earlier one left. Protected paths are
    those at every level from the top of the checkout down to `directory`, and what
    the links among them lead to. Without an origin/main every one of them counts.
    """
    head, origin = _commit(git, "HEAD"), _commit(git, ORIGIN_MAIN)
    ours = _listing(git, head) if head else Tree()
    theirs = _listing(git, origin) if origin else Tree()
    length = len(head or origin) or 40
    parts = git.prefix.split("/")[:-1]
    root = directory.parents[len(parts) - 1] if parts else directory
    # With the number of links followed to get there.
    queue = [
        ("".join(f"{part}/" for part in parts[:depth]) + name, 0)
        for depth in range(len(parts) + 1)
        for name in PROTECTED_BY_PATH
    ]
    # ANY_DEPTH paths are taken as spelled: at each level above the directory, and
    # anywhere below it.
    for path in ours.keys() | theirs.keys():
        names = path.split("/")
        end = next(
            (i for i, n in enumerate(names) if n.casefold() in ANY_DEPTH_NAMES), None
        )
        if end is None:
            continue
        # A configuration directory is compared with all it holds.
        scope = "/".join(names[: end + 1])
        parent = scope[: scope.rfind("/") + 1]
        if scope.startswith(git.prefix) or git.prefix.startswith(parent):
            queue.append((scope, 0))
    for depth in range(len(parts)):
        prefix = "".join(f"{part}/" for part in parts[:depth])
        queue += [
            (prefix + name, 0)
            for name in os.listdir(root / prefix)
            if name.casefold() in ANY_DEPTH_NAMES
        ]
    top_path = root.resolve()
    imports = find_imports(directory)
    # A broken one too: HEAD or origin/main may have what the disk lacks.
    queue += [
        (str(path.relative_to(top_path)), 0)
        for path in (*imports.files, *imports.broken)
        if path.is_relative_to(top_path)
    ]
    with _directory(None, str(directory)) as here:
        queue += [(git.prefix + path, 0) for path in _instructions(here)]
    seen: set[str] = set()
    changed: set[str] = set()
    outside: set[str] = set()
    with _directory(None, str(root)) as top:
        while queue:
            scope, hops = queue.pop()
            if scope in seen:
                continue
            seen.add(scope)
            disk = {
                path: _disk_entry(top, path, length) for path in _leaves(top, scope)
            }
            committed, expected = _within(ours, scope), _within(theirs, scope)
            # A submodule's folder is not a file on disk.
            files = {
                path: entry
                for path, entry in expected.items()
                if entry.partition(" ")[0] != GitMode.SUBMODULE
                and not path.casefold().startswith(f"{WORKTREES}/")
            }
            changed |= _changed(committed, expected) | _changed(disk, files)
            links = [
                Link(path, os.readlink(root / path), loaded=True)
                for path, entry in disk.items()
                if _is_link(entry)
            ]
            links += [
                Link(
                    path,
                    os.fsdecode(_read_git(git, "cat-file", "blob", entry.split()[1])),
                    loaded=loaded,
                )
                for side, loaded in ((committed, True), (expected, False))
                for path, entry in side.items()
                if _is_link(entry)
            ]
            for link in links:
                path, loaded = link.path, link.loaded
                target = _target(root, path, link.text)
                if target is None or hops == MAX_LINKS:
                    # What only origin/main has is not loaded; it shows as changed.
                    if loaded:
                        outside.add(path)
                    continue
                # The link may stand for a parent: the rest of the scope is behind it.
                rest = scope[len(path) + 1 :]
                queue.append((f"{target}/{rest}" if rest else target, hops + 1))

    def shown(paths: set[str]) -> list[str]:
        return sorted(os.path.relpath(path, git.prefix or ".") for path in paths)

    return Differences(head, shown(changed), shown(outside))


def _blob(git: GitDirs, entry: str) -> Recorded:
    mode, sha = entry.split()
    content = _read_git(git, "cat-file", "blob", sha)
    return Recorded(mode, b64encode(content).decode())


def _is_materialized(name: str, entry: str, imports: frozenset[str]) -> bool:
    """Whether a tree entry is a file to write. Raises for one that leads elsewhere."""
    # git checkout refuses these names, but a run can commit them.
    if {"", ".", "..", ".git"} & set(name.casefold().split("/")):
        raise OSError(f"unsafe path in a commit: {name}")
    protected = is_protected(name) or name.casefold() in imports
    other = name.casefold().startswith(f"{WORKTREES}/")
    return entry.split()[0] != GitMode.SUBMODULE and protected and not other


def _mode(parent: int | None, name: str) -> int | None:
    """The type and permissions of `name` itself, None when missing."""
    try:
        return os.stat(name, dir_fd=parent, follow_symlinks=False).st_mode
    except FileNotFoundError:
        return None


def _allow_owner(parent: int | None, name: str, mode: int, needed: int) -> None:
    """Give the owner permissions that the run took away, never through a link."""
    if mode & needed == needed:
        return
    permissions = stat.S_IMODE(mode) | needed
    if sys.platform == "darwin":
        os.chmod(name, permissions, dir_fd=parent, follow_symlinks=False)
        return
    # Linux cannot do that, but can open a path without permission to read it.
    descriptor = os.open(name, os.O_PATH | os.O_NOFOLLOW, dir_fd=parent)
    try:
        if stat.S_ISLNK(os.fstat(descriptor).st_mode):
            raise OSError(f"{name} became a link")
        os.chmod(f"/proc/self/fd/{descriptor}", permissions)
    finally:
        os.close(descriptor)


def _open_directory(parent: int | None, name: str, needed: int = 0o700) -> int:
    mode = _mode(parent, name)
    if mode is not None and stat.S_ISDIR(mode):
        _allow_owner(parent, name, mode, needed)
    return os.open(name, DIRECTORY, dir_fd=parent)


@contextlib.contextmanager
def _directory(parent: int | None, name: str, needed: int = 0o700) -> Generator[int]:
    descriptor = _open_directory(parent, name, needed)
    try:
        yield descriptor
    finally:
        os.close(descriptor)


def _walk(parent: int, name: str, path: str) -> Generator[str]:
    """Everything that is not a directory at or below `name`, as `path`/...

    But nothing in WORKTREES.
    """
    mode = _mode(parent, name)
    if mode is None:
        return
    if not stat.S_ISDIR(mode):
        yield path
        return
    if path.casefold() == WORKTREES:
        return
    with _directory(parent, name) as inner:
        for entry in os.listdir(inner):
            yield from _walk(inner, entry, f"{path}/{entry}")


def _leaves(parent: int, name: str, at: str = "") -> Generator[str]:
    """What is on disk at the path `name`, or in place of one of its directories.

    Goes through no link. Raises rather than leave out what it cannot read.
    """
    first, _, rest = name.partition("/")
    if not rest:
        yield from _walk(parent, first, at + first)
        return
    mode = _mode(parent, first)
    if mode is None:
        return
    if not stat.S_ISDIR(mode):
        yield at + first
        return
    with _directory(parent, first) as inner:
        yield from _leaves(inner, rest, f"{at}{first}/")


def _instructions(parent: int, at: str = "") -> Generator[str]:
    """What is on disk at or under any path named like one of ANY_DEPTH.

    Goes through no link and into no UNSEARCHED_DIRS. A nested checkout is searched: a
    run can plant a .git to hide one. Raises as _leaves does, but passes over a directory
    that is gone, or is another user's and closed to us: no run can write in one.
    """
    for name in os.listdir(parent):
        mode = _mode(parent, name)
        if mode is None:
            continue
        if name.casefold() in ANY_DEPTH_NAMES:
            yield from _walk(parent, name, at + name)
        elif stat.S_ISDIR(mode) and name.casefold() not in UNSEARCHED_DIRS:
            try:
                # Only to read it: some trees are read-only on purpose.
                inner = _open_directory(parent, name, 0o500)
            except FileNotFoundError:
                continue
            except PermissionError:
                if os.stat(name, dir_fd=parent).st_uid == os.getuid():
                    raise
                continue
            try:
                yield from _instructions(inner, f"{at}{name}/")
            finally:
                os.close(inner)


def _on_disk(parent: int, name: str) -> Entry | None:
    """None when missing, or neither a file nor a link."""
    first, _, rest = name.partition("/")
    if rest:
        with _directory(parent, first) as inner:
            return _on_disk(inner, rest)
    mode = _mode(parent, name)
    if mode is None:
        return None
    if stat.S_ISLNK(mode):
        return Entry(GitMode.LINK, os.fsencode(os.readlink(name, dir_fd=parent)))
    if not stat.S_ISREG(mode):
        return None
    _allow_owner(parent, name, mode, stat.S_IRUSR)
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    with os.fdopen(os.open(name, flags, dir_fd=parent), "rb") as stream:
        kind = GitMode.EXECUTABLE if mode & stat.S_IXUSR else GitMode.FILE
        return Entry(kind, stream.read())


def _create(parent: int, name: str, entry: Entry) -> None:
    if entry.mode == GitMode.LINK:
        os.symlink(os.fsdecode(entry.content), name, dir_fd=parent)
        return
    permissions = 0o777 if entry.mode == GitMode.EXECUTABLE else 0o666
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    with os.fdopen(os.open(name, flags, permissions, dir_fd=parent), "wb") as stream:
        stream.write(entry.content)


def _remove_empty(parent: int, name: str) -> None:
    """Remove a tree of empty directories and Finder files. Raises for anything else."""
    for _, directories, files, inside in os.fwalk(name, topdown=False, dir_fd=parent):
        for file in files:
            if file.casefold() == FINDER_FILE:
                os.unlink(file, dir_fd=inside)
        for directory in directories:
            os.rmdir(directory, dir_fd=inside)
    os.rmdir(name, dir_fd=parent)


class _Restore:
    """Puts one checkout back as recorded, and notes what it did and what failed."""

    def __init__(self, checkout: Checkout, saved: Path, *, main: bool) -> None:
        self.checkout = checkout
        self.saved = saved
        # Paths in an added directory are reported in full.
        self.shown = "" if main else f"{checkout.root}/"
        self.lines: list[str] = []
        self.failed: list[str] = []
        self.reverted: list[str] = []
        self.skipped: list[str] = []

    def _wanted(self) -> dict[str, Recorded]:
        """What the branch's HEAD has now, and your files that git did not track.

        The launch state when HEAD cannot be read or is unsafe to write out.
        """
        checkout = self.checkout
        git = checkout.git()
        if not git:
            return checkout.files
        own = {n: f for n, f in checkout.files.items() if n not in checkout.head}
        try:
            # Only a repository that had no commit at launch may still have none.
            born = checkout.base or _commit(git, "HEAD")
            imports = checkout.folded_imports()
            head = _tree(git, "HEAD", imports) if born else {}
            committed = {}
            for name, entry in head.items():
                if name in own or not _is_materialized(name, entry, imports):
                    continue
                # Unchanged ones come from the launch: the run can write the objects.
                unchanged = checkout.head.get(name) == entry
                # Not on disk at launch, and not to be brought back.
                if unchanged and name not in checkout.files:
                    continue
                committed[name] = (
                    checkout.files[name] if unchanged else _blob(git, entry)
                )
        except (*SPEC_ERRORS, subprocess.SubprocessError) as error:
            self.lines.append(f"{self.shown}HEAD not applied: {error}")
            return checkout.files
        return committed | own

    def run(self, *, apply: bool = True) -> None:
        """Restores, or with apply=False only notes in reverted what a restore would."""
        try:
            top = _open_directory(None, self.checkout.root)
        except FILE_ERRORS as error:
            self.lines.append(f"{Outcome.FAILED} {self.checkout.root}: {error}")
            self.failed.append(self.checkout.root)
            return
        try:
            (self._put_all if apply else self._note_pending)(top)
        finally:
            os.close(top)

    def _compared(self, top: int) -> tuple[dict[str, Entry], set[str]]:
        """What is wanted at protected paths, and the paths that are on disk."""
        recorded = {
            name: Entry(GitMode(file.mode), b64decode(file.content))
            for name, file in self._wanted().items()
        }
        present: set[str] = set()
        # What is tracked where _instructions does not look.
        unsearched = [
            name
            for name in recorded
            if UNSEARCHED_DIRS.intersection(name.casefold().split("/")[:-1])
        ]
        for name in (*PROTECTED_BY_PATH, *unsearched, *self.checkout.imports):
            with self._noting(name):
                present |= set(_leaves(top, name))
        with self._noting(" and ".join(ANY_DEPTH)):
            present |= set(_instructions(top))
        # Only that very file, or a link in place of a directory above it, which would
        # lead to one: a mention such as @app must not remove a directory or its files.
        for name in self.checkout.missing:
            with self._noting(name):
                present |= {
                    path
                    for path in _leaves(top, name)
                    if path == name
                    or (
                        name.startswith(f"{path}/")
                        and os.path.islink(os.path.join(self.checkout.root, path))
                    )
                }
        return recorded, present

    def _note_pending(self, top: int) -> None:
        recorded, present = self._compared(top)
        for name in sorted(present | recorded.keys()):
            with self._noting(name):
                if self._gone(name, present):
                    self.skipped.append(self.shown + name)
                    continue
                found = _on_disk(top, name) if name in present else None
                wanted = recorded.get(name)
                file = self.checkout.files.get(name)
                launched = file and Entry(GitMode(file.mode), b64decode(file.content))
                # As at launch: not an edit, only HEAD moved.
                if found in (wanted, launched):
                    continue
                if not self._left_alone(top, name, present, wanted):
                    self.reverted.append(self.shown + name)

    def _put_all(self, top: int) -> None:
        recorded, present = self._compared(top)
        # First, so that a link or file is gone where a directory has to be.
        for name in sorted(present - recorded.keys()):
            with self._noting(name):
                if not self._left_alone(top, name, present, None):
                    self._put(top, name, None)
        for name, entry in sorted(recorded.items()):
            with self._noting(name):
                if self._gone(name, present):
                    self.skipped.append(self.shown + name)
                    self.lines.append(
                        f"{Outcome.SKIPPED} {self.shown}{name}: its checkout is gone"
                    )
                elif not self._left_alone(top, name, present, entry):
                    self._put(top, name, entry)

    def _gone(self, name: str, present: set[str]) -> bool:
        """Whether a file and the nested checkout that held it were both removed."""
        holder = self.checkout.nested.get(name)
        if not holder or name in present:
            return False
        return not os.path.lexists(os.path.join(self.checkout.root, holder, ".git"))

    def _left_alone(
        self, top: int, name: str, present: set[str], wanted: Entry | None
    ) -> bool:
        found = _on_disk(top, name) if name in present else None
        modes = (entry.mode for entry in (found, wanted) if entry)
        return _is_finder_file(name, *modes)

    @contextlib.contextmanager
    def _noting(self, name: str) -> Generator[None]:
        """One path's error must not keep the others from being restored."""
        try:
            yield
        except FILE_ERRORS as error:
            self.lines.append(f"{Outcome.FAILED} {self.shown}{name}: {error}")
            if self.shown + name not in self.failed:
                self.failed.append(self.shown + name)

    def _log(self, outcome: Outcome, path: str, note: str) -> None:
        self.lines.append(f"{outcome} {self.shown}{path}{note}")
        self.reverted.append(self.shown + path)

    def _take(self, parent: int, name: str, path: str) -> str:
        """Remove what is not a directory, saving it: it may be an uncommitted edit."""
        note = ""
        if found := _on_disk(parent, name):
            copy = self.saved / path
            copy.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            copy.write_bytes(found.content)
            note = f" (saved {copy})"
        os.unlink(name, dir_fd=parent)
        return note

    def _put(self, parent: int, path: str, wanted: Entry | None, at: str = "") -> None:
        """Make `path`, in the directory `at`, what was recorded; absent for None."""
        first, _, rest = path.partition("/")
        here = at + first
        mode = _mode(parent, first)
        is_directory = mode is not None and stat.S_ISDIR(mode)
        if rest:
            if mode is not None and not is_directory:
                self._log(Outcome.REMOVED, here, self._take(parent, first, here))
                mode = None
            if mode is None:
                if wanted is None:
                    return
                os.mkdir(first, dir_fd=parent)
            with _directory(parent, first) as inner:
                self._put(inner, rest, wanted, f"{here}/")
            return
        if mode is None and wanted is None:
            return
        note = ""
        if is_directory:
            # The files in it were saved and removed before. What is left is not ours.
            _remove_empty(parent, first)
        elif mode is not None:
            if wanted and _on_disk(parent, first) == wanted:
                return
            note = self._take(parent, first, here)
        if wanted is None:
            self._log(Outcome.REMOVED, here, note)
            return
        _create(parent, first, wanted)
        self._log(Outcome.RESTORED, here, note)


def _record(root: Path, git: GitDirs | None) -> Checkout:
    """A checkout as it is now. Refuses one whose files could not be protected."""
    base, origin, tree, head, above = "", "", Tree(), Tree(), Tree()
    inside = root.resolve()
    found_imports = find_imports(root)
    imports, missing = (
        [str(p.relative_to(inside)) for p in paths if p.is_relative_to(inside)]
        for paths in (found_imports.files, found_imports.missing)
    )
    # Other sessions' checkouts are theirs.
    missing = [n for n in missing if not n.casefold().startswith(f"{WORKTREES}/")]
    folded = frozenset(name.casefold() for name in imports)
    if git:
        origin = _commit(git, ORIGIN_MAIN)
        if base := _base_commit(git):
            known = folded | {name.casefold() for name in missing}
            tree, head = _tree(git, base, known), _tree(git, "HEAD", known)
            above = _above(git, "HEAD")
    files: dict[str, Recorded] = {}
    nested: dict[str, str] = {}
    with _directory(None, str(root)) as top:
        searched = (*PROTECTED_BY_PATH, *imports)
        present = {path for name in searched for path in _leaves(top, name)}
        # As spelled on disk: by path, claude.md would be found as CLAUDE.md too.
        present |= set(_instructions(top))
        # What a link or file in place of a configuration directory points at would
        # stay writable.
        for name in tree.keys() | head.keys() | present:
            if name.casefold() in CONFIG_DIRS:
                raise TicketError(Refusal.BAD_PATH, f"{root / name} is not a directory")
        for name, entry in head.items():
            if _is_materialized(name, entry, folded):
                assert git
                files[name] = _blob(git, entry)
        # Files git does not track, such as your settings.local.json, stay as they are.
        for name in present - head.keys():
            if found := _on_disk(top, name):
                files[name] = Recorded(found.mode, b64encode(found.content).decode())
                for holder in PurePath(name).parents:
                    if holder.parts and os.path.lexists(root / holder / ".git"):
                        nested[name] = str(holder)
                        break
    return Checkout(
        str(root),
        str(git.own) if git else "",
        str(git.common) if git else "",
        git.prefix if git else "",
        base,
        tree,
        head,
        above,
        origin,
        files,
        imports,
        nested,
        missing,
    )


def write_integrity_spec(
    path: Path, directories: Sequence[tuple[Path, GitDirs | None]]
) -> Path:
    """Records what to restore in the worktree, listed first, and the added directories.

    Call at launch; `path` must be out of the run's reach.
    """
    checkouts = [asdict(_record(root, git)) for root, git in directories]
    # Those of the last launch with this tab label.
    _reverted_file(path).unlink(missing_ok=True)
    return write_private(path, json.dumps(checkouts).encode())


def _reverted_file(spec: Path) -> Path:
    return spec.with_suffix(".reverted.json")


def reverted_protected_paths(path: Path) -> list[str]:
    """For the callback: everything any restore of this launch put back or removed."""
    try:
        return [str(name) for name in json.loads(_reverted_file(path).read_text())]
    except FileNotFoundError:
        return []
    except SPEC_ERRORS:
        return [CHECK_FAILED]


def moved_origin_main(path: Path) -> list[str]:
    """For the callback: the checkouts whose origin/main changed since launch."""
    try:
        checkouts = _load_spec(path)
    except SPEC_ERRORS:
        return [CHECK_FAILED]
    moved = []
    for checkout in checkouts:
        try:
            git = checkout.git()
            if git and _commit(git, ORIGIN_MAIN) != checkout.origin:
                moved.append(checkout.root)
        except (OSError, ValueError, subprocess.SubprocessError):
            moved.append(checkout.root)
    return moved


def _load_spec(path: Path) -> list[Checkout]:
    checkouts = []
    for data in json.loads(path.read_text()):
        files = {name: Recorded(**value) for name, value in data.pop("files").items()}
        checkouts.append(Checkout(**data, files=files))
    return checkouts


def _committed(checkout: Checkout) -> list[str]:
    """The protected paths where HEAD differs from the base commit or the launch HEAD.

    Adds, deletes, renames, and changes of content or mode, as git diff would list. The
    other sides are copies from launch, as the run can rewrite the objects.
    """
    git = checkout.git()
    if not git:
        return []
    head, above = Tree(), Tree()
    try:
        # A repository may still have no commit.
        if checkout.base or _commit(git, "HEAD"):
            head = _tree(git, "HEAD", checkout.folded_imports())
            above = _above(git, "HEAD")
    except (OSError, ValueError, subprocess.SubprocessError):
        return [CHECK_FAILED]
    return sorted(
        _differing(checkout.tree, head)
        | _differing(checkout.head, head)
        | _differing(checkout.above, above)
    )


def committed_protected_paths(path: Path) -> list[str]:
    """For the callback. A failed check is reported too, not taken as no change."""
    try:
        main, *added = _load_spec(path)
    except SPEC_ERRORS:
        return [CHECK_FAILED]
    return _committed(main) + [
        f"{checkout.root}/{name}" for checkout in added for name in _committed(checkout)
    ]


def _quarantine(state: Path, root: str, failed: Sequence[str]) -> None:
    key = hashlib.sha256(root.encode(errors="surrogateescape")).hexdigest()[:16]
    write_private(
        state / f"{QUARANTINE}{key}.json",
        json.dumps({"root": root, "failed": failed}, indent=2).encode(),
    )


def quarantined(state: Path, directories: Sequence[Path]) -> Path | None:
    """The marker that keeps one of these directories from being used, if any.

    A person deletes it. One that cannot be read counts for every directory.
    """
    for marker in sorted(state.glob(f"{QUARANTINE}*.json")):
        try:
            root = json.loads(marker.read_text())["root"]
            if any(overlaps(root, directory) for directory in directories):
                return marker
        except SPEC_ERRORS:
            return marker
    return None


def _restores(path: Path, saved: Path) -> list[_Restore]:
    return [
        _Restore(checkout, saved / str(index), main=index == 0)
        for index, checkout in enumerate(_load_spec(path))
    ]


def pending_restore(path: Path) -> tuple[list[str], list[str]]:
    """For the callback, while Claude Code is alive: writes no file and changes no content.

    Like every check here, it gives the owner back read permissions that the run took.

    Returns what restore_protected will undo, and what could not be checked.
    """
    try:
        restores = _restores(path, path.with_suffix(".saved"))
        for restore in restores:
            restore.run(apply=False)
    except SPEC_ERRORS:
        return [], [CHECK_FAILED]
    return (
        [name for r in restores for name in r.reverted],
        [name for r in restores for name in r.failed],
    )


def skipped_protected_paths(path: Path) -> list[str]:
    """For the callback: what a restore leaves out, its nested checkout being gone."""
    try:
        restores = _restores(path, path.with_suffix(".saved"))
        for restore in restores:
            restore.run(apply=False)
    except SPEC_ERRORS:
        return [CHECK_FAILED]
    return [name for r in restores for name in r.skipped]


def restore_protected(path: Path) -> list[str]:
    """PROTECTED files are made to match HEAD, outside the sandbox.

    Only once Claude Code has exited: it would load what this writes, hooks included.

    A committed change stays; what was not committed is saved and undone, and kept for
    reverted_protected_paths. Returns the paths that could not be restored; their
    checkout is then quarantined. Logs beside `path`, the spec.
    """
    saved = path.with_suffix(".saved") / str(time.time_ns())
    lines = [
        f"{Outcome.COMMITTED} {name}: the review must accept or reject it"
        for name in committed_protected_paths(path)
    ]
    failed: list[str] = []
    try:
        # Tabs that share a checkout may exit together.
        with path.with_name("rex-run-restore.lock").open("w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            restores = _restores(path, saved)
            for restore in restores:
                restore.run()
                lines += restore.lines
                failed += restore.failed
            if reverted := [name for r in restores for name in r.reverted]:
                before = reverted_protected_paths(path)
                write_private(
                    _reverted_file(path),
                    json.dumps(sorted({*before, *reverted})).encode(),
                )
            for restore in restores:
                if restore.failed:
                    _quarantine(path.parent, restore.checkout.root, restore.failed)
    except SPEC_ERRORS as error:
        lines.append(f"{Outcome.FAILED}: {error}")
        failed.append(CHECK_FAILED)
    if lines:
        now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        text = "".join(f"{now} {line}\n" for line in lines)
        print(f"rex-run: PROTECTED FILES:\n{text}", end="", file=sys.stderr)
        # A full disk must not keep the callback from reporting a failure.
        with contextlib.suppress(OSError), path.with_suffix(".log").open("a") as log:
            log.write(text)
    return failed


def tab_group(pid: str | None) -> int | None:
    """The process group of the tab whose script has this pid; ask while it runs."""
    if not pid or not pid.isdecimal() or int(pid) <= 1:
        return None
    try:
        return os.getpgid(int(pid))
    except OSError:
        return None


def restore_after_exit(
    path: Path, group: int | None, *, wait: float = EXIT_WAIT_SECONDS
) -> bool:
    """restore_protected once nothing of the closed tab runs; else writes nothing.

    For a tab whose script was killed before its own restore. A second restore
    changes nothing.
    """
    if group is None:
        return False
    deadline = time.monotonic() + wait
    while True:
        try:
            os.killpg(group, 0)
        except ProcessLookupError:
            restore_protected(path)
            return True
        except PermissionError:
            pass  # Something is there.
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.1)


if __name__ == "__main__":
    restore_protected(Path(sys.argv[1]))
