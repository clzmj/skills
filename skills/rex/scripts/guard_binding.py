#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Durable controller-owned run bindings for provider guard adapters.

This module is a persistence and policy boundary, not a provider transport.
Callers of registration methods must be the trusted Rex controller after it has
authenticated the provider control connection. Native IDs supplied by hooks,
environment variables, cwd, or transcript content are never registration
authority. Until an adapter proves that transport, its mode must refuse launch.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import stat
import time
from contextlib import closing
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Callable, TypeVar

from guard_policy import Provider
from sqlite_retry import BUSY_TIMEOUT_MS, retry_busy, retry_write

EffectResult = TypeVar("EffectResult")


def _provider_name(value: object) -> Provider:
    """Normalize the compatibility alias into the shared closed provider enum."""
    name = getattr(value, "value", value)
    if not isinstance(name, str):
        raise ValueError("unsupported provider")
    return Provider.parse(name)


class BindingError(RuntimeError):
    """A run binding is absent, stale, conflicting, or not admitted."""


class ApprovalConsumed(BindingError):
    """One exact controller-issued approval has already been attempted."""


@dataclass(frozen=True, slots=True)
class RunSpec:
    run_id: str
    generation: int
    provider: Provider
    task_id: str
    ticket_id: str
    requester: str
    callback_ref: str
    label: str
    mode: str
    worktree: str
    reviewed_head: str
    brief_ref: str
    artifact_roots: tuple[str, ...]
    parent_run_id: str | None
    rex_session: str
    rex_window: str
    rex_block: str
    config_digest: str
    policy_digest: str
    read_roots: tuple[str, ...] = ()
    write_roots: tuple[str, ...] = ()
    scratch_roots: tuple[str, ...] = ()
    role: str = "worker"
    tier: str = "default"
    model_request: str = ""
    subagent_policy: str = "disabled"
    ticket_verified_at: str = ""
    model_effort: str = ""
    model_is_alias: bool = False
    mapping_digest: str = ""
    selection_reason: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "provider", _provider_name(self.provider))
        required = (
            self.run_id,
            self.task_id,
            self.ticket_id,
            self.requester,
            self.callback_ref,
            self.label,
            self.mode,
            self.worktree,
            self.reviewed_head,
            self.ticket_verified_at,
            self.rex_session,
            self.rex_window,
            self.rex_block,
            self.config_digest,
            self.policy_digest,
        )
        if not all(isinstance(value, str) and value for value in required):
            raise ValueError(
                "RunSpec requires complete controller-owned identity and scope"
            )
        if self.generation < 1:
            raise ValueError("generation must be positive")
        if self.parent_run_id == self.run_id:
            raise ValueError("run cannot parent itself")
        for field in ("artifact_roots", "read_roots", "write_roots", "scratch_roots"):
            value = getattr(self, field)
            if not isinstance(value, tuple):
                object.__setattr__(self, field, tuple(value))


@dataclass(frozen=True, slots=True)
class NativeIdentity:
    provider: Provider
    server_id: str
    connection_id: str
    session_id: str
    agent_id: str
    generation: int

    def __post_init__(self) -> None:
        object.__setattr__(self, "provider", _provider_name(self.provider))
        if not all((self.server_id, self.connection_id, self.session_id)):
            raise ValueError("native identity must be complete")
        if self.generation < 1:
            raise ValueError("generation must be positive")


@dataclass(frozen=True, slots=True)
class BoundRun:
    spec: RunSpec
    identity: NativeIdentity
    state: str
    lease_until: float
    current_turn: str | None


def _dump(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def _spec_from_json(value: str) -> RunSpec:
    data = json.loads(value)
    for key in ("artifact_roots", "read_roots", "write_roots", "scratch_roots"):
        data[key] = tuple(data.get(key, ()))
    return RunSpec(**data)


class BindingRegistry:
    """SQLite binding registry. Store under controller-owned private state."""

    def __init__(self, path: Path, *, clock: Callable[[], float] = time.time):
        self.path = Path(path)
        self.clock = clock
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        parent_stat = self.path.parent.lstat()
        if (
            not stat.S_ISDIR(parent_stat.st_mode)
            or parent_stat.st_uid != os.getuid()
            or parent_stat.st_mode & 0o077
        ):
            raise PermissionError(
                "binding registry directory must be private and owned by this user"
            )
        if self.path.is_symlink():
            raise PermissionError("binding registry database cannot be a symlink")
        if self.path.exists():
            db_stat = self.path.stat()
            if (
                not stat.S_ISREG(db_stat.st_mode)
                or db_stat.st_uid != os.getuid()
                or db_stat.st_mode & 0o077
            ):
                raise PermissionError(
                    "binding registry database must be a private regular file"
                )
        retry_busy(self._initialize, attempts=8)
        self.path.chmod(0o600)

    def _connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(
            self.path, timeout=BUSY_TIMEOUT_MS / 1000, isolation_level=None
        )
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys = ON")
        db.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
        return db

    def _initialize(self) -> None:
        with closing(self._connect()) as db:
            db.execute("PRAGMA journal_mode = WAL")
            db.executescript(
                """
                CREATE TABLE IF NOT EXISTS runs (
                  run_id TEXT PRIMARY KEY, generation INTEGER NOT NULL,
                  spec_json TEXT NOT NULL, state TEXT NOT NULL,
                  created_at REAL NOT NULL, lease_until REAL NOT NULL,
                  current_turn TEXT
                );
                CREATE TABLE IF NOT EXISTS bindings (
                  run_id TEXT NOT NULL REFERENCES runs(run_id), generation INTEGER NOT NULL,
                  provider TEXT NOT NULL, server_id TEXT NOT NULL,
                  connection_id TEXT NOT NULL, session_id TEXT NOT NULL,
                  agent_id TEXT NOT NULL, lease_until REAL NOT NULL,
                  PRIMARY KEY(run_id, generation),
                  UNIQUE(provider, server_id, connection_id, session_id, agent_id, generation)
                );
                CREATE TABLE IF NOT EXISTS turns (
                  run_id TEXT NOT NULL REFERENCES runs(run_id), generation INTEGER NOT NULL,
                  turn_id TEXT NOT NULL, admitted_at REAL NOT NULL,
                  PRIMARY KEY(run_id, generation, turn_id)
                );
                CREATE TABLE IF NOT EXISTS questions (
                  run_id TEXT NOT NULL, generation INTEGER NOT NULL, turn_id TEXT NOT NULL,
                  request_id TEXT NOT NULL, payload_json TEXT NOT NULL,
                  delivery_state TEXT NOT NULL, answer_json TEXT,
                  PRIMARY KEY(run_id, generation, turn_id, request_id)
                );
                CREATE TABLE IF NOT EXISTS outbox (
                  event_key TEXT PRIMARY KEY, run_id TEXT NOT NULL,
                  generation INTEGER NOT NULL, event_kind TEXT NOT NULL,
                  payload_json TEXT NOT NULL, delivered_at REAL
                );
                CREATE TABLE IF NOT EXISTS consumed_approvals (
                  run_id TEXT NOT NULL REFERENCES runs(run_id),
                  generation INTEGER NOT NULL,
                  approval_id TEXT NOT NULL,
                  payload_digest TEXT NOT NULL,
                  consumed_at REAL NOT NULL,
                  PRIMARY KEY(run_id, generation, approval_id)
                );
                """
            )

    @staticmethod
    def _identity_tuple(identity: NativeIdentity) -> tuple[object, ...]:
        return (
            identity.provider,
            identity.server_id,
            identity.connection_id,
            identity.session_id,
            identity.agent_id,
            identity.generation,
        )

    def prepare(self, spec: RunSpec, *, lease_seconds: float = 300) -> None:
        """Persist PREPARED before provider work; identical retries are idempotent."""
        if lease_seconds <= 0:
            raise ValueError("lease_seconds must be positive")
        now = self.clock()
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT * FROM runs WHERE run_id=?", (spec.run_id,)
            ).fetchone()
            serialized = _dump(asdict(spec))
            if row:
                if (
                    row["generation"] != spec.generation
                    or row["spec_json"] != serialized
                ):
                    raise BindingError(
                        "run id already belongs to a different immutable RunSpec"
                    )
                if row["state"] not in ("prepared", "bound"):
                    raise BindingError(
                        "run generation is fenced and cannot be prepared again"
                    )
                db.execute("COMMIT")
                return
            if spec.parent_run_id:
                parent = db.execute(
                    "SELECT state FROM runs WHERE run_id=?", (spec.parent_run_id,)
                ).fetchone()
                if parent is None:
                    raise BindingError("fork/child requires an existing parent run")
            db.execute(
                "INSERT INTO runs VALUES (?, ?, ?, 'prepared', ?, ?, NULL)",
                (spec.run_id, spec.generation, serialized, now, now + lease_seconds),
            )
            db.execute("COMMIT")

    def bind(
        self, run_id: str, identity: NativeIdentity, *, lease_seconds: float = 300
    ) -> BoundRun:
        """CAS an exact provider identity to a prepared run from trusted controller."""
        if lease_seconds <= 0:
            raise ValueError("lease_seconds must be positive")
        now = self.clock()
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM runs WHERE run_id=?", (run_id,)).fetchone()
            if not row or row["state"] not in ("prepared", "bound"):
                raise BindingError("run is absent, stale, or no longer bindable")
            if row["lease_until"] <= now:
                raise BindingError("prepared run lease expired before native bind")
            spec = _spec_from_json(row["spec_json"])
            if (
                identity.provider != spec.provider
                or identity.generation != spec.generation
            ):
                raise BindingError("provider or generation conflicts with RunSpec")
            previous = db.execute(
                "SELECT * FROM bindings WHERE run_id=? AND generation=?",
                (run_id, spec.generation),
            ).fetchone()
            if previous:
                if min(row["lease_until"], previous["lease_until"]) <= now:
                    raise BindingError("existing native binding lease expired")
                if tuple(
                    previous[k]
                    for k in (
                        "provider",
                        "server_id",
                        "connection_id",
                        "session_id",
                        "agent_id",
                        "generation",
                    )
                ) != self._identity_tuple(identity):
                    raise BindingError(
                        "run is already bound to another native identity"
                    )
                lease = now + lease_seconds
                db.execute(
                    "UPDATE bindings SET lease_until=? WHERE run_id=? AND generation=?",
                    (lease, run_id, spec.generation),
                )
                db.execute(
                    "UPDATE runs SET lease_until=? WHERE run_id=?", (lease, run_id)
                )
                db.execute("COMMIT")
                return BoundRun(spec, identity, "bound", lease, row["current_turn"])
            active = db.execute(
                """SELECT r.run_id FROM bindings b JOIN runs r ON r.run_id=b.run_id
                   WHERE b.provider=? AND b.server_id=? AND b.connection_id=?
                     AND b.session_id=? AND b.agent_id=?
                     AND r.state IN ('prepared','bound','admitted','waiting','suspended')
                   LIMIT 1""",
                self._identity_tuple(identity)[:-1],
            ).fetchone()
            if active:
                raise BindingError(
                    "native session is already owned by an active generation"
                )
            lease = now + lease_seconds
            try:
                db.execute(
                    "INSERT INTO bindings VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        run_id,
                        identity.generation,
                        identity.provider,
                        identity.server_id,
                        identity.connection_id,
                        identity.session_id,
                        identity.agent_id,
                        lease,
                    ),
                )
            except sqlite3.IntegrityError as exc:
                raise BindingError(
                    "native identity is already bound to another run"
                ) from exc
            db.execute(
                "UPDATE runs SET state='bound', lease_until=? WHERE run_id=?",
                (lease, run_id),
            )
            db.execute("COMMIT")
            return BoundRun(spec, identity, "bound", lease, None)

    def _lookup(
        self,
        db: sqlite3.Connection,
        identity: NativeIdentity,
        *,
        allow_expired_waiting: bool = False,
    ) -> sqlite3.Row:
        row = db.execute(
            """SELECT r.*, b.server_id, b.connection_id, b.session_id, b.agent_id,
                      b.provider AS bound_provider, b.lease_until AS binding_lease
               FROM bindings b JOIN runs r ON r.run_id=b.run_id
               WHERE b.provider=? AND b.server_id=? AND b.connection_id=?
                 AND b.session_id=? AND b.agent_id=? AND b.generation=?""",
            self._identity_tuple(identity),
        ).fetchone()
        if row is None or row["state"] not in ("bound", "admitted", "waiting"):
            raise BindingError("unknown, retired, or suspended native binding")
        if min(row["lease_until"], row["binding_lease"]) <= self.clock() and not (
            allow_expired_waiting and row["state"] == "waiting"
        ):
            raise BindingError("native binding lease expired")
        return row

    def admit_turn(
        self,
        identity: NativeIdentity,
        turn_id: str,
        *,
        validate_ticket: Callable[[RunSpec], bool],
        validate_config: Callable[[RunSpec], bool],
    ) -> BoundRun:
        """Commit ticket/config revalidation and exact turn before any guarded effect."""
        if not turn_id:
            raise BindingError("provider turn identity is required")
        with closing(self._connect()) as snapshot_db:
            snapshot = self._lookup(snapshot_db, identity)
            expected = snapshot["spec_json"]
            validated = _spec_from_json(expected)
        if not validate_ticket(validated):
            raise BindingError("ticket is stale or no longer valid")
        if not validate_config(validated):
            raise BindingError("effective provider configuration changed")
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            row = self._lookup(db, identity)
            spec = _spec_from_json(row["spec_json"])
            if row["spec_json"] != expected:
                raise BindingError("binding changed during admission validation")
            lease = self.clock() + 300
            if row["state"] == "admitted" and row["current_turn"] == turn_id:
                self._renew_rows(db, spec.run_id, spec.generation, lease)
                db.execute("COMMIT")
                return BoundRun(spec, identity, "admitted", lease, turn_id)
            if row["state"] != "bound" or row["current_turn"] is not None:
                raise BindingError(
                    "a prior turn or pending question must finish before admission"
                )
            if db.execute(
                "SELECT 1 FROM turns WHERE run_id=? AND generation=? AND turn_id=?",
                (spec.run_id, spec.generation, turn_id),
            ).fetchone():
                raise BindingError("native turn id was already used by this run")
            db.execute(
                "INSERT INTO turns VALUES (?, ?, ?, ?)",
                (spec.run_id, spec.generation, turn_id, self.clock()),
            )
            db.execute(
                "UPDATE runs SET state='admitted', current_turn=?, lease_until=? WHERE run_id=?",
                (turn_id, lease, spec.run_id),
            )
            db.execute(
                "UPDATE bindings SET lease_until=? WHERE run_id=? AND generation=?",
                (lease, spec.run_id, spec.generation),
            )
            db.execute("COMMIT")
        return BoundRun(spec, identity, "admitted", lease, turn_id)

    @staticmethod
    def _renew_rows(
        db: sqlite3.Connection, run_id: str, generation: int, lease: float
    ) -> None:
        """Refresh run and binding expiry in the caller's transaction."""
        db.execute(
            "UPDATE bindings SET lease_until=? WHERE run_id=? AND generation=?",
            (lease, run_id, generation),
        )
        db.execute("UPDATE runs SET lease_until=? WHERE run_id=?", (lease, run_id))

    def resolve(
        self, identity: NativeIdentity, turn_id: str, *, allow_waiting: bool = False
    ) -> BoundRun:
        """Resolve an exact current admitted turn; caller must map failures to denial."""
        with closing(self._connect()) as db:
            db.execute("BEGIN")
            row = self._lookup(db, identity, allow_expired_waiting=allow_waiting)
            allowed_states = ("admitted", "waiting") if allow_waiting else ("admitted",)
            if row["state"] not in allowed_states or row["current_turn"] != turn_id:
                raise BindingError("turn is not the current admitted turn")
            known = db.execute(
                "SELECT 1 FROM turns WHERE run_id=? AND generation=? AND turn_id=?",
                (row["run_id"], row["generation"], turn_id),
            ).fetchone()
            if not known:
                raise BindingError("turn was not admitted by the controller")
            return BoundRun(
                _spec_from_json(row["spec_json"]),
                identity,
                row["state"],
                row["binding_lease"],
                turn_id,
            )

    def renew(
        self,
        identity: NativeIdentity,
        *,
        validate_ticket: Callable[[RunSpec], bool],
        validate_config: Callable[[RunSpec], bool],
        lease_seconds: float = 300,
    ) -> BoundRun:
        """Revalidate and renew a live run, including expired waiting runs.

        Expired active work cannot be revived. A pending question is recoverable
        because its exact native identity, turn and requester are durable.
        """
        if lease_seconds <= 0:
            raise ValueError("lease_seconds must be positive")
        with closing(self._connect()) as snapshot_db:
            snapshot = self._lookup(snapshot_db, identity, allow_expired_waiting=True)
            expected = snapshot["spec_json"]
            validated = _spec_from_json(expected)
        if not validate_ticket(validated):
            raise BindingError("ticket is stale or no longer valid")
        if not validate_config(validated):
            raise BindingError("effective provider configuration changed")
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            row = self._lookup(db, identity, allow_expired_waiting=True)
            now = self.clock()
            if row["spec_json"] != expected:
                raise BindingError("binding changed during lease validation")
            state = row["state"]
            if state not in ("bound", "admitted", "waiting"):
                raise BindingError("only an active or waiting run can renew")
            expired = min(row["lease_until"], row["binding_lease"]) <= now
            if expired and state != "waiting":
                raise BindingError("expired active work cannot be renewed")
            spec = _spec_from_json(row["spec_json"])
            lease = now + lease_seconds
            db.execute(
                "UPDATE bindings SET lease_until=? WHERE run_id=? AND generation=?",
                (lease, spec.run_id, spec.generation),
            )
            db.execute(
                "UPDATE runs SET lease_until=? WHERE run_id=?", (lease, spec.run_id)
            )
            db.execute("COMMIT")
            return BoundRun(spec, identity, state, lease, row["current_turn"])

    def lease_deadline(self, identity: NativeIdentity) -> float:
        """Read committed lease without invoking external validators."""
        with closing(self._connect()) as db:
            row = self._lookup(db, identity, allow_expired_waiting=True)
            return min(row["lease_until"], row["binding_lease"])

    def consume_approval(
        self,
        identity: NativeIdentity,
        turn_id: str,
        approval_id: str,
        authorized_digest: str,
        payload_digest: str,
    ) -> None:
        """Commit a single-use payload-bound approval before any remote effect.

        Call this as a separate transaction before entering the remote gateway.
        An uncertain outcome stays consumed and requires a new explicit grant.
        """
        if not approval_id or not authorized_digest or not payload_digest:
            raise BindingError("approval identity and payload digest are required")
        if payload_digest != authorized_digest:
            raise BindingError("approval payload does not match its authorized intent")
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            row = self._lookup(db, identity)
            if row["state"] != "admitted" or row["current_turn"] != turn_id:
                raise BindingError("approval requires the current admitted turn")
            known = db.execute(
                "SELECT 1 FROM turns WHERE run_id=? AND generation=? AND turn_id=?",
                (row["run_id"], row["generation"], turn_id),
            ).fetchone()
            if not known:
                raise BindingError("approval turn was not admitted by the controller")
            prior = db.execute(
                "SELECT payload_digest FROM consumed_approvals "
                "WHERE run_id=? AND generation=? AND approval_id=?",
                (row["run_id"], row["generation"], approval_id),
            ).fetchone()
            if prior is not None:
                if prior["payload_digest"] != payload_digest:
                    raise BindingError(
                        "approval id was consumed for a different payload"
                    )
                raise ApprovalConsumed("approval was already consumed")
            try:
                db.execute(
                    "INSERT INTO consumed_approvals VALUES (?, ?, ?, ?, ?)",
                    (
                        row["run_id"],
                        row["generation"],
                        approval_id,
                        payload_digest,
                        self.clock(),
                    ),
                )
            except sqlite3.IntegrityError as exc:
                raise BindingError("approval could not be recorded") from exc
            db.execute("COMMIT")

    def guarded_effect(
        self,
        identity: NativeIdentity,
        turn_id: str,
        effect: Callable[[BoundRun], EffectResult],
    ) -> EffectResult:
        """Run one fixed effect while retirement/fencing is serialized behind it.

        The callback must be a short, fixed controller handler. It must not call
        this registry or enqueue questions. This closes the resolve→effect race:
        a concurrent retire/fence either precedes this check and denies it, or
        waits until the authorized effect returns.
        """
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            row = self._lookup(db, identity)
            if row["state"] != "admitted" or row["current_turn"] != turn_id:
                raise BindingError("effect requires the current admitted turn")
            known = db.execute(
                "SELECT 1 FROM turns WHERE run_id=? AND generation=? AND turn_id=?",
                (row["run_id"], row["generation"], turn_id),
            ).fetchone()
            if not known:
                raise BindingError("effect turn was not admitted by the controller")
            bound = BoundRun(
                _spec_from_json(row["spec_json"]),
                identity,
                row["state"],
                row["binding_lease"],
                turn_id,
            )
            result = effect(bound)
            db.execute("COMMIT")
            return result

    @retry_write
    def suspend(self, run_id: str) -> None:
        """Fence a run at controller/server restart until explicit revalidation."""
        with closing(self._connect()) as db:
            changed = db.execute(
                "UPDATE runs SET state='suspended', current_turn=NULL WHERE run_id=? "
                "AND state IN ('bound','admitted','waiting')",
                (run_id,),
            ).rowcount
            if changed != 1:
                raise BindingError("run cannot be suspended from its current state")

    def resume(
        self,
        identity: NativeIdentity,
        *,
        validate_ticket: Callable[[RunSpec], bool],
        validate_config: Callable[[RunSpec], bool],
    ) -> BoundRun:
        """Revalidate a suspended exact identity before permitting a new turn."""
        with closing(self._connect()) as snapshot_db:
            snapshot = snapshot_db.execute(
                "SELECT r.spec_json,r.state FROM bindings b JOIN runs r ON r.run_id=b.run_id WHERE b.provider=? AND b.server_id=? AND b.connection_id=? AND b.session_id=? AND b.agent_id=? AND b.generation=?",
                self._identity_tuple(identity),
            ).fetchone()
            if not snapshot or snapshot["state"] != "suspended":
                raise BindingError("resume requires the exact suspended native binding")
            expected = snapshot["spec_json"]
            validated = _spec_from_json(expected)
        if not validate_ticket(validated) or not validate_config(validated):
            raise BindingError("resume ticket or effective configuration is invalid")
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                """SELECT r.*, b.server_id, b.connection_id, b.session_id, b.agent_id,
                          b.provider AS bound_provider, b.lease_until AS binding_lease
                   FROM bindings b JOIN runs r ON r.run_id=b.run_id
                   WHERE b.provider=? AND b.server_id=? AND b.connection_id=?
                     AND b.session_id=? AND b.agent_id=? AND b.generation=?""",
                self._identity_tuple(identity),
            ).fetchone()
            if not row or row["state"] != "suspended":
                raise BindingError("resume requires the exact suspended native binding")
            if row["spec_json"] != expected:
                raise BindingError("binding changed during resume validation")
            spec = _spec_from_json(row["spec_json"])
            pending = db.execute(
                "SELECT turn_id FROM questions WHERE run_id=? AND generation=? "
                "AND delivery_state='pending' ORDER BY rowid LIMIT 1",
                (spec.run_id, spec.generation),
            ).fetchone()
            if pending is None:
                dependency_turn = self._resume_dependency_turn(db, spec)
                if dependency_turn is not None:
                    pending = {"turn_id": dependency_turn}
            expired = min(row["lease_until"], row["binding_lease"]) <= self.clock()
            if expired and pending is None:
                raise BindingError(
                    "cannot resume an expired binding without pending work"
                )
            state = "waiting" if pending else "bound"
            current_turn = pending["turn_id"] if pending else None
            # Successful resume follows exact native identity plus fresh ticket
            # and config checks, then starts a new controller lease. This also
            # recovers expired WAITING state without admitting model effects.
            lease = self.clock() + 300
            db.execute(
                "UPDATE bindings SET lease_until=? WHERE run_id=? AND generation=?",
                (lease, spec.run_id, spec.generation),
            )
            db.execute(
                "UPDATE runs SET state=?, current_turn=?, lease_until=? WHERE run_id=?",
                (state, current_turn, lease, spec.run_id),
            )
            db.execute("COMMIT")
            return BoundRun(spec, identity, state, lease, current_turn)

    def _resume_dependency_turn(
        self, db: sqlite3.Connection, spec: RunSpec
    ) -> str | None:
        """Subclass ledgers may retain native delivery dependencies on resume."""
        return None

    @retry_write
    def enqueue_question(
        self, identity: NativeIdentity, turn_id: str, request_id: str, payload: object
    ) -> str:
        """Durably retain pending authorization and needs_input before process exit."""
        if not request_id:
            raise BindingError("native question request id is required")
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            row = self._lookup(db, identity)
            if (
                row["state"] not in ("admitted", "waiting")
                or row["current_turn"] != turn_id
            ):
                raise BindingError(
                    "question does not belong to the current admitted turn"
                )
            known = db.execute(
                "SELECT 1 FROM turns WHERE run_id=? AND generation=? AND turn_id=?",
                (row["run_id"], row["generation"], turn_id),
            ).fetchone()
            if not known:
                raise BindingError("question turn was not admitted by the controller")
            bound = BoundRun(
                _spec_from_json(row["spec_json"]),
                identity,
                row["state"],
                row["binding_lease"],
                turn_id,
            )
            key_material = _dump(
                [
                    bound.spec.run_id,
                    bound.spec.generation,
                    turn_id,
                    "needs_input",
                    request_id,
                ]
            ).encode()
            key = "needs_input:" + hashlib.sha256(key_material).hexdigest()
            encoded = _dump(
                {
                    "schema": "rex.run.v1",
                    "event": "needs_input",
                    "delivery_key": key,
                    "run_id": bound.spec.run_id,
                    "generation": bound.spec.generation,
                    "task_id": bound.spec.task_id,
                    "requester": bound.spec.requester,
                    "callback_ref": bound.spec.callback_ref,
                    "ticket_id": bound.spec.ticket_id,
                    "label": bound.spec.label,
                    "turn_id": turn_id,
                    "request_id": request_id,
                    "provider": bound.spec.provider,
                    "agent": bound.spec.provider,
                    "mode": bound.spec.mode,
                    "status": "waiting",
                    "suggested_label": "Blocked",
                    "usage_limit": None,
                    "untrusted": ["request"],
                    "rex_session": bound.spec.rex_session,
                    "rex_window": bound.spec.rex_window,
                    "rex_block": bound.spec.rex_block,
                    "request": payload,
                    **self._question_metadata(db, bound),
                }
            )
            existing = db.execute(
                "SELECT payload_json, delivery_state FROM questions WHERE run_id=? AND generation=? "
                "AND turn_id=? AND request_id=?",
                (bound.spec.run_id, bound.spec.generation, turn_id, request_id),
            ).fetchone()
            if existing and existing["payload_json"] != encoded:
                raise BindingError(
                    "native question id was reused with different content"
                )
            if existing and existing["delivery_state"] != "pending":
                db.execute("COMMIT")
                return key
            # Persisting/replaying the exact pending question is a waiting-state
            # write, so refresh both leases only after its payload is validated.
            lease = self.clock() + 300
            self._renew_rows(db, bound.spec.run_id, bound.spec.generation, lease)
            db.execute(
                "INSERT OR IGNORE INTO questions VALUES (?, ?, ?, ?, ?, 'pending', NULL)",
                (
                    bound.spec.run_id,
                    bound.spec.generation,
                    turn_id,
                    request_id,
                    encoded,
                ),
            )
            db.execute(
                "INSERT OR IGNORE INTO outbox VALUES (?, ?, ?, 'needs_input', ?, NULL)",
                (key, bound.spec.run_id, bound.spec.generation, encoded),
            )
            db.execute(
                "UPDATE runs SET state='waiting', lease_until=? WHERE run_id=?",
                (lease, bound.spec.run_id),
            )
            db.execute("COMMIT")
        return key

    def _question_metadata(
        self, db: sqlite3.Connection, bound: BoundRun
    ) -> dict[str, object]:
        spec = bound.spec
        return {
            "model": spec.model_request,
            "requested_model": spec.model_request,
            "requested_effort": spec.model_effort,
            "tier": spec.tier,
            "model_is_alias": spec.model_is_alias,
            "mapping_digest": spec.mapping_digest,
            "head": spec.reviewed_head,
            "head_sha": spec.reviewed_head,
            "config_digest": spec.config_digest,
            "client_build": None,
            "server_build": None,
            "resolved_backend": None,
            "backend_reason": "not exposed by provider",
            "effective_effort": None,
            "effort_reason": "not exposed by provider",
            "connection": bound.identity.connection_id,
            "agent_session_id": bound.identity.session_id,
        }

    @retry_write
    def acknowledge_question_delivery(self, event_key: str) -> None:
        """Record transport acknowledgement while retaining pending authorization."""
        with closing(self._connect()) as db:
            db.execute(
                "UPDATE outbox SET delivered_at=COALESCE(delivered_at, ?) WHERE event_key=?",
                (self.clock(), event_key),
            )

    def answer_question(
        self,
        identity: NativeIdentity,
        turn_id: str,
        request_id: str,
        answer: object,
        *,
        resume_turn: bool = False,
        before_commit: Callable[[sqlite3.Connection, BoundRun], None] | None = None,
        replay: Callable[[sqlite3.Connection, BoundRun], bool] | None = None,
    ) -> None:
        """Consume an answer only when exact binding and pending native request match."""
        if isinstance(answer, dict) and answer.get("accepted") is True:
            raise BindingError("delivery acknowledgement is not a user answer")
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            # An exact pending human answer can recover an expired waiting
            # lease. Other expired state still fails in _lookup.
            row = self._lookup(db, identity, allow_expired_waiting=True)
            if replay is not None and replay(
                db,
                BoundRun(
                    _spec_from_json(row["spec_json"]),
                    identity,
                    row["state"],
                    row["binding_lease"],
                    row["current_turn"],
                ),
            ):
                db.execute("COMMIT")
                return
            if row["state"] != "waiting" or row["current_turn"] != turn_id:
                raise BindingError("no pending question on this current turn")
            changed = db.execute(
                "UPDATE questions SET delivery_state='answered', answer_json=? "
                "WHERE run_id=? AND generation=? AND turn_id=? AND request_id=? "
                "AND delivery_state='pending'",
                (_dump(answer), row["run_id"], row["generation"], turn_id, request_id),
            ).rowcount
            if changed != 1:
                raise BindingError("question is absent or already consumed")
            pending = db.execute(
                "SELECT 1 FROM questions WHERE run_id=? AND generation=? "
                "AND delivery_state='pending' LIMIT 1",
                (row["run_id"], row["generation"]),
            ).fetchone()
            lease = self.clock() + 300
            self._renew_rows(db, row["run_id"], row["generation"], lease)
            db.execute(
                "UPDATE runs SET state=?, current_turn=? WHERE run_id=?",
                (
                    "waiting" if pending else "admitted" if resume_turn else "bound",
                    turn_id if pending or resume_turn else None,
                    row["run_id"],
                ),
            )
            if before_commit is not None:
                before_commit(
                    db,
                    BoundRun(
                        _spec_from_json(row["spec_json"]),
                        identity,
                        "waiting"
                        if pending
                        else "admitted"
                        if resume_turn
                        else "bound",
                        lease,
                        turn_id if pending or resume_turn else None,
                    ),
                )
            db.execute("COMMIT")

    def pending_questions(self, run_id: str) -> tuple[tuple[str, str, str], ...]:
        """List pending native request IDs with their turn and stored payload."""
        with closing(self._connect()) as db:
            rows = db.execute(
                "SELECT turn_id, request_id, payload_json FROM questions "
                "WHERE run_id=? AND delivery_state='pending' ORDER BY rowid",
                (run_id,),
            ).fetchall()
            return tuple(
                (r["turn_id"], r["request_id"], r["payload_json"]) for r in rows
            )

    def retire(self, run_id: str, generation: int) -> None:
        """Fence a generation so late events cannot affect this or a newer run."""
        with closing(self._connect()) as db:
            changed = db.execute(
                "UPDATE runs SET state='retired', current_turn=NULL WHERE run_id=? "
                "AND generation=? AND state!='retired'",
                (run_id, generation),
            ).rowcount
            if changed != 1:
                raise BindingError("run generation is absent or already retired")

    def fence_all(self) -> int:
        """Suspend all active generations during explicit controller startup recovery."""
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            changed = db.execute(
                "UPDATE runs SET state='suspended', current_turn=NULL "
                "WHERE state IN ('bound','admitted','waiting')"
            ).rowcount
            db.execute("COMMIT")
            return changed

    def finish_turn(self, identity: NativeIdentity, turn_id: str) -> None:
        """Release the current turn after its lifecycle reducer commits completion."""
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            row = self._lookup(db, identity)
            if row["state"] != "admitted" or row["current_turn"] != turn_id:
                raise BindingError("only the current admitted turn can be finished")
            pending = db.execute(
                "SELECT 1 FROM questions WHERE run_id=? AND generation=? "
                "AND turn_id=? AND delivery_state='pending' LIMIT 1",
                (row["run_id"], row["generation"], turn_id),
            ).fetchone()
            if pending:
                raise BindingError("pending question prevents turn completion")
            lease = self.clock() + 300
            self._renew_rows(db, row["run_id"], row["generation"], lease)
            db.execute(
                "UPDATE runs SET state='bound', current_turn=NULL WHERE run_id=?",
                (row["run_id"],),
            )
            db.execute("COMMIT")

    def pending_outbox(self) -> tuple[tuple[str, str, str], ...]:
        """Return durable undelivered events for a trusted dispatcher."""
        with closing(self._connect()) as db:
            rows = db.execute(
                "SELECT event_key, event_kind, payload_json FROM outbox "
                "WHERE delivered_at IS NULL ORDER BY rowid"
            ).fetchall()
            return tuple(
                (r["event_key"], r["event_kind"], r["payload_json"]) for r in rows
            )
