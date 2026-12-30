"""Write limits of a ticketed run, as Claude Code settings.

Bash runs in Claude Code's sandbox (Seatbelt on macOS, bubblewrap on Linux) and
writes only under the paths listed here. The file tools are limited by ticket_guard,
which gets the same WriteRoots from the environment. No read limit is added here, but
the sandbox itself hides common credential locations.
"""

import json
import os
import shutil
import stat
import sys
import tempfile
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import TypedDict

from ticket_guard import (
    NO_TICKET_ENV,
    REVIEW_ENV,
    REVIEW_OUTPUT_ENV,
    WRITE_ROOTS_ENV,
    Refusal,
    TicketError,
)

MACOS = "darwin"
# Briefs, and run directories with DONE.md. Never agent-tickets: only hooks and
# rex-run, outside the sandbox, may write a run's ticket record.
STATE_DIRS = ("rex", "egm")
# In a permission rule these are syntax.
RULE_CHARACTERS = frozenset("*?[]()\\")


class LinuxTool(StrEnum):
    """What Claude Code's sandbox needs on Linux; macOS ships its own."""

    BWRAP = "bwrap"
    SOCAT = "socat"


class BuildTool(StrEnum):
    BUN = "bun"
    CARGO = "cargo"
    UV = "uv"
    GO = "go"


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


@dataclass(frozen=True, slots=True)
class WriteRoots:
    """Where a run may write with any tool. Resolved paths."""

    worktree: Path
    add_dirs: tuple[Path, ...]
    scratch: Path

    def paths(self) -> list[Path]:
        return [self.worktree, *self.add_dirs, self.scratch]

    def exported(self) -> str:
        """The value of ticket_guard.WRITE_ROOTS_ENV. JSON, as a path may hold a colon."""
        return json.dumps([str(path) for path in self.paths()])


@dataclass(frozen=True, slots=True)
class GitDirs:
    """A checkout's own git directory, and the one its repository shares."""

    own: Path
    common: Path


class Permissions(TypedDict):
    additionalDirectories: list[str]
    allow: list[str]
    blockWritesOutsideWorkingDirectories: bool


class Filesystem(TypedDict):
    allowWrite: list[str]
    denyWrite: list[str]


class Network(TypedDict):
    allowLocalBinding: bool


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
    parent = Path(tempfile.gettempdir()).resolve() / f"rex-{os.getuid()}"
    path = parent / label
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


def _cargo_home() -> Path:
    return _from_environment("CARGO_HOME", Path.home() / ".cargo")


def _cache_dirs() -> dict[BuildTool, list[Path]]:
    """Download and build caches only: never a tool's bin directory or its config."""
    home = Path.home()
    xdg = _from_environment("XDG_CACHE_HOME", home / ".cache")
    bun = _from_environment("BUN_INSTALL", home / ".bun")
    go_path = Path(os.environ.get("GOPATH", "").split(os.pathsep)[0] or home / "go")
    go_cache = home / "Library/Caches" if sys.platform == MACOS else xdg
    return {
        BuildTool.BUN: [
            _from_environment("BUN_INSTALL_CACHE_DIR", bun / "install/cache")
        ],
        BuildTool.CARGO: [_cargo_home() / "registry", _cargo_home() / "git"],
        BuildTool.UV: [_from_environment("UV_CACHE_DIR", xdg / "uv")],
        BuildTool.GO: [
            _from_environment("GOCACHE", go_cache / "go-build"),
            go_path / "pkg",
            _from_environment("GOMODCACHE", go_path / "pkg/mod"),
        ],
    }


def _shared_dirs() -> list[Path]:
    """State directories and the caches of installed tools, created if missing."""
    directories = [Path.home() / ".local/state" / name for name in STATE_DIRS]
    for tool, paths in _cache_dirs().items():
        if shutil.which(tool):
            directories += paths
    # On Linux the sandbox ignores an allowed path that does not exist.
    for directory in directories:
        directory.mkdir(parents=True, exist_ok=True)
    if shutil.which(BuildTool.CARGO):
        # Lock files, so that runs sharing the registry still wait for each other.
        directories += [
            _cargo_home() / name for name in (".package-cache", ".package-cache-mutate")
        ]
    return directories


def _git_writes(git: GitDirs, worktree: Path) -> list[Path]:
    """What a commit in a linked worktree writes in its main repository."""
    if git.own.is_relative_to(worktree):
        return []
    shared = [git.common / name for name in ("objects", "refs", "logs")]
    for directory in shared:
        directory.mkdir(exist_ok=True)
    return [git.own, *shared]


def excluded_commands() -> list[str]:
    commands: list[StrEnum] = list(ExcludedCommand)
    if sys.platform == MACOS:
        commands += MacExcludedCommand
    return [command.value for command in commands]


def settings(roots: WriteRoots, brief_dir: Path, git: GitDirs | None) -> RunSettings:
    """Settings for --settings, which project and local settings cannot override."""
    writes = roots.paths() + _shared_dirs()
    denied: list[Path] = []
    if git:
        writes += _git_writes(git, roots.worktree)
        # Code written there would run outside the sandbox at the next git command.
        # On Linux, denying a missing path can leave an empty file there.
        denied = [
            path
            for path in (git.common / "hooks", git.common / "config")
            if path.exists()
        ]
    readable = not RULE_CHARACTERS & set(str(brief_dir))
    return {
        "disableAllHooks": False,
        # A repository's settings could otherwise set these over the exported values.
        "env": {
            WRITE_ROOTS_ENV: roots.exported(),
            NO_TICKET_ENV: "",
            REVIEW_ENV: "",
            REVIEW_OUTPUT_ENV: "",
        },
        "permissions": {
            "additionalDirectories": [str(roots.scratch)],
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
            "excludedCommands": excluded_commands(),
            "filesystem": {
                "allowWrite": [str(path.resolve()) for path in writes],
                "denyWrite": [str(path) for path in denied],
            },
            # macOS: tests and dev servers listen on localhost.
            "network": {"allowLocalBinding": True},
        },
    }
