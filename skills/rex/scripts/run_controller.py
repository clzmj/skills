#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Lifecycle persistence behind native admission; NOT a native transport.

Trusted adapters must prove provenance/containment before invoking these APIs.
Hook JSON, uid, env and transcripts cannot establish authority. No route is
activated here. Offline transports test the contract without passing that gate.
"""

from __future__ import annotations

import hashlib
import json
import threading
import time
from collections.abc import Callable, Mapping
from contextlib import closing
from dataclasses import dataclass, replace
from typing import Protocol

from guard_binding import (
    BindingError,
    BindingRegistry,
    BoundRun,
    NativeIdentity,
    RunSpec,
    _dump,
    _spec_from_json,
)
from provider_events import Event, Kind, UsageEvidence
from sqlite_retry import retry_busy, retry_write, is_busy

LEASE_SECONDS = 300
HEARTBEAT_SECONDS = 60
SCHEMA = "rex.run.v1"


@dataclass(frozen=True)
class LaunchPlan:
    """An immutable proposal, never an admission token."""

    spec: RunSpec
    route: str
    client_build: str | None
    server_build: str | None
    server_connection: str | None
    capability_digest: str


class Provider(Protocol):
    """Trusted control boundary, implemented only by qualified adapters."""

    def open_idle(self, plan: LaunchPlan) -> NativeIdentity: ...

    def reserve_turn(self, identity: NativeIdentity) -> str:
        """Return correlation while EVERY guarded effect remains held."""
        ...

    def release_turn(self, identity: NativeIdentity, turn_id: str) -> None: ...

    def halt(self, identity: NativeIdentity) -> None: ...

    def reconnect(self, identity: NativeIdentity) -> NativeIdentity:
        """Re-establish the proven connection without admitting model effects."""
        ...


class ControllerStore(BindingRegistry):
    """One binding DB, atomic lifecycle/output/outbox and replay receipts."""

    def _initialize(self) -> None:
        super()._initialize()
        with closing(self._connect()) as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS runtime_evidence (
                  run_id TEXT PRIMARY KEY REFERENCES runs(run_id), payload TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS block_owners (
                  block_id TEXT PRIMARY KEY, run_id TEXT NOT NULL, generation INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS runtime_dependencies (
                  run_id TEXT NOT NULL, generation INTEGER NOT NULL,
                  dependency_id TEXT NOT NULL, kind TEXT NOT NULL, live INTEGER NOT NULL,
                  PRIMARY KEY(run_id,generation,dependency_id)
                );
                CREATE TABLE IF NOT EXISTS runtime_observations (
                  seq INTEGER PRIMARY KEY, run_id TEXT NOT NULL,
                  generation INTEGER NOT NULL, turn_id TEXT NOT NULL, payload TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS runtime_results (
                  run_id TEXT NOT NULL, generation INTEGER NOT NULL,
                  turn_id TEXT NOT NULL, event_key TEXT NOT NULL UNIQUE,
                  output TEXT NOT NULL, payload TEXT NOT NULL,
                  PRIMARY KEY(run_id,generation,turn_id)
                );
                CREATE TABLE IF NOT EXISTS runtime_inbox (
                  event_key TEXT PRIMARY KEY, payload TEXT NOT NULL, notify INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS runtime_bootstraps (
                  run_id TEXT PRIMARY KEY, generation INTEGER NOT NULL,
                  release_started INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS runtime_usage (
                  run_id TEXT NOT NULL, generation INTEGER NOT NULL,
                  turn_id TEXT NOT NULL, payload TEXT NOT NULL,
                  PRIMARY KEY(run_id,generation,turn_id)
                );
                CREATE TABLE IF NOT EXISTS runtime_answers (
                  run_id TEXT NOT NULL, generation INTEGER NOT NULL,
                  turn_id TEXT NOT NULL, request_id TEXT NOT NULL,
                  payload TEXT NOT NULL, state TEXT NOT NULL,
                  PRIMARY KEY(run_id,generation,turn_id,request_id)
                );
                CREATE TABLE IF NOT EXISTS runtime_serving (
                  run_id TEXT PRIMARY KEY, payload TEXT NOT NULL
                );
            """)
            columns = {
                row[1] for row in db.execute("PRAGMA table_info(runtime_bootstraps)")
            }
            if "release_started" not in columns:
                db.execute(
                    "ALTER TABLE runtime_bootstraps ADD COLUMN release_started INTEGER NOT NULL DEFAULT 0"
                )

    @retry_write
    def attach(self, plan: LaunchPlan) -> None:
        """Reserve exact block before bootstrap; conflicting owners refuse."""
        self.prepare(plan.spec)
        spec = plan.spec
        evidence = _dump(
            {
                "route": plan.route,
                "client_build": plan.client_build,
                "server_build": plan.server_build,
                "server_connection": plan.server_connection,
                "capability_digest": plan.capability_digest,
            }
        )
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            owner = db.execute(
                "SELECT * FROM block_owners WHERE block_id=?", (spec.rex_block,)
            ).fetchone()
            if owner and (owner["run_id"], owner["generation"]) != (
                spec.run_id,
                spec.generation,
            ):
                raise BindingError("Rex block belongs to another generation")
            existing = db.execute(
                "SELECT payload FROM runtime_evidence WHERE run_id=?", (spec.run_id,)
            ).fetchone()
            if existing and existing["payload"] != evidence:
                raise BindingError("launch evidence changed for immutable run")
            db.execute(
                "INSERT OR IGNORE INTO block_owners VALUES (?,?,?)",
                (spec.rex_block, spec.run_id, spec.generation),
            )
            db.execute(
                "INSERT OR IGNORE INTO runtime_evidence VALUES (?,?)",
                (spec.run_id, evidence),
            )
            db.execute("COMMIT")

    def claim_bootstrap(self, plan: LaunchPlan) -> None:
        """Only one controller invocation may open a native session per run."""
        self.attach(plan)
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute(
                "SELECT 1 FROM runtime_bootstraps WHERE run_id=?", (plan.spec.run_id,)
            ).fetchone():
                raise BindingError("bootstrap already claimed; use exact recovery")
            db.execute(
                "INSERT INTO runtime_bootstraps(run_id,generation,release_started) VALUES (?,?,0)",
                (plan.spec.run_id, plan.spec.generation),
            )
            db.execute("COMMIT")

    @retry_write
    def mark_release_started(self, spec: RunSpec, turn: str) -> None:
        """Durably mark the point after which native release may be uncertain."""
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT state,current_turn,spec_json FROM runs WHERE run_id=? AND generation=?",
                (spec.run_id, spec.generation),
            ).fetchone()
            if (
                not row
                or row["state"] != "admitted"
                or row["current_turn"] != turn
                or _spec_from_json(row["spec_json"]) != spec
            ):
                raise BindingError("native release lacks the admitted bootstrap turn")
            changed = db.execute(
                "UPDATE runtime_bootstraps SET release_started=1 WHERE run_id=? AND generation=? AND release_started=0",
                (spec.run_id, spec.generation),
            ).rowcount
            if changed != 1:
                raise BindingError(
                    "bootstrap release boundary is missing or already crossed"
                )
            db.execute("COMMIT")

    @retry_write
    def abort_bootstrap(self, spec: RunSpec, reason: str) -> None:
        """Persist rejection before release; cleanup waits for this outbox."""
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT state,spec_json FROM runs WHERE run_id=? AND generation=?",
                (spec.run_id, spec.generation),
            ).fetchone()
            bootstrap = db.execute(
                "SELECT release_started FROM runtime_bootstraps WHERE run_id=? AND generation=?",
                (spec.run_id, spec.generation),
            ).fetchone()
            if (
                not row
                or row["state"]
                not in ("prepared", "bound", "admitted", "waiting", "suspended")
                or _spec_from_json(row["spec_json"]) != spec
                or (bootstrap and bootstrap["release_started"])
            ):
                raise BindingError("bootstrap no longer has pre-release ownership")
            key = hashlib.sha256(
                _dump([spec.run_id, spec.generation, "bootstrap-rejected"]).encode()
            ).hexdigest()
            payload = _dump(
                {
                    "schema": SCHEMA,
                    "event": "run_rejected",
                    "delivery_key": key,
                    "run_id": spec.run_id,
                    "generation": spec.generation,
                    "ticket_id": spec.ticket_id,
                    "task_id": spec.task_id,
                    "requester": spec.requester,
                    "callback_ref": spec.callback_ref,
                    "provider": spec.provider,
                    "agent": spec.provider,
                    "mode": spec.mode,
                    "rex_session": spec.rex_session,
                    "rex_window": spec.rex_window,
                    "rex_block": spec.rex_block,
                    "status": "failed",
                    "status_reason": reason,
                }
            )
            db.execute(
                "INSERT OR IGNORE INTO outbox VALUES (?,?,?,'run_rejected',?,NULL)",
                (key, spec.run_id, spec.generation, payload),
            )
            db.execute(
                "UPDATE runs SET state='bootstrap_failed',current_turn=NULL WHERE run_id=?",
                (spec.run_id,),
            )
            db.execute("COMMIT")

    def cleanup_bootstrap(
        self, spec: RunSpec, *, close: Callable[[RunSpec], bool]
    ) -> bool:
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT state,spec_json FROM runs WHERE run_id=? AND generation=?",
                (spec.run_id, spec.generation),
            ).fetchone()
            owner = db.execute(
                "SELECT run_id,generation FROM block_owners WHERE block_id=?",
                (spec.rex_block,),
            ).fetchone()
            output = db.execute(
                "SELECT 1 FROM outbox WHERE run_id=? AND generation=? AND event_kind='run_rejected'",
                (spec.run_id, spec.generation),
            ).fetchone()
            if (
                not row
                or row["state"] != "bootstrap_failed"
                or _spec_from_json(row["spec_json"]) != spec
                or not owner
                or tuple(owner) != (spec.run_id, spec.generation)
                or not output
            ):
                return False
            if not close(spec):
                return False
            db.execute("UPDATE runs SET state='retired' WHERE run_id=?", (spec.run_id,))
            db.execute(
                "DELETE FROM block_owners WHERE block_id=? AND run_id=? AND generation=?",
                (spec.rex_block, spec.run_id, spec.generation),
            )
            db.execute(
                "DELETE FROM bindings WHERE run_id=? AND generation=?",
                (spec.run_id, spec.generation),
            )
            db.execute("COMMIT")
            return True

    @retry_write
    def controller_failure(self, spec: RunSpec, turn: str, reason: str) -> None:
        """Owned wrapper failure observation, never inferred native success."""
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT * FROM runs WHERE run_id=? AND generation=?",
                (spec.run_id, spec.generation),
            ).fetchone()
            if not row or _spec_from_json(row["spec_json"]) != spec:
                raise BindingError("controller diagnostic lacks immutable ownership")
            if (
                row["state"] in ("retired", "cleanup_ready")
                or db.execute(
                    "SELECT 1 FROM runtime_results WHERE run_id=? AND generation=? AND turn_id=?",
                    (spec.run_id, spec.generation, turn),
                ).fetchone()
            ):
                return
            pending = self._pending(db, spec.run_id, spec.generation)
            key = hashlib.sha256(
                _dump(
                    [spec.run_id, spec.generation, turn, "controller-failure"]
                ).encode()
            ).hexdigest()
            payload = _dump(
                {
                    "schema": SCHEMA,
                    "event": "run_rejected",
                    "delivery_key": key,
                    "run_id": spec.run_id,
                    "generation": spec.generation,
                    "turn_id": turn,
                    "ticket_id": spec.ticket_id,
                    "task_id": spec.task_id,
                    "requester": spec.requester,
                    "callback_ref": spec.callback_ref,
                    "provider": spec.provider,
                    "agent": spec.provider,
                    "mode": spec.mode,
                    "rex_session": spec.rex_session,
                    "rex_window": spec.rex_window,
                    "rex_block": spec.rex_block,
                    "head_sha": spec.reviewed_head,
                    "status": "waiting" if pending else "failed",
                    "status_reason": reason,
                    "usage_limit": None,
                    "suggested_status": "In Progress",
                }
            )
            db.execute(
                "INSERT OR IGNORE INTO outbox VALUES (?,?,?,'run_rejected',?,NULL)",
                (key, spec.run_id, spec.generation, payload),
            )
            db.execute("COMMIT")

    @retry_write
    def record_serving(
        self, identity: NativeIdentity, turn: str, evidence: dict[str, object]
    ) -> None:
        """Freeze observed connection metadata, never inferred backend authority."""
        allowed = {
            "client_build",
            "server_build",
            "server_instance",
            "transport_instance",
            "serving_reason",
        }
        if set(evidence) != allowed or any(
            v is not None and not isinstance(v, str) for v in evidence.values()
        ):
            raise BindingError("invalid serving observations")
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            row = self._lookup(db, identity)
            if row["current_turn"] != turn:
                raise BindingError("serving observations require current admitted turn")
            payload = _dump(evidence)
            existing = db.execute(
                "SELECT payload FROM runtime_serving WHERE run_id=?", (row["run_id"],)
            ).fetchone()
            if existing and existing["payload"] != payload:
                raise BindingError("serving evidence changed; fresh admission required")
            db.execute(
                "INSERT OR IGNORE INTO runtime_serving VALUES (?,?)",
                (row["run_id"], payload),
            )
            db.execute("COMMIT")

    def _question_metadata(self, db, bound):
        result = super()._question_metadata(db, bound)
        for table in ("runtime_evidence", "runtime_serving"):
            row = db.execute(
                f"SELECT payload FROM {table} WHERE run_id=?", (bound.spec.run_id,)
            ).fetchone()
            if row:
                result.update(json.loads(row["payload"]))
        return result

    @retry_write
    def ticket_needs_reverification(self, spec: RunSpec, verified_at: str) -> None:
        """Notify the bot once per stale record, without cancelling the native ask."""
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT spec_json,current_turn FROM runs WHERE run_id=? AND generation=?",
                (spec.run_id, spec.generation),
            ).fetchone()
            if not row or _spec_from_json(row["spec_json"]) != spec:
                raise BindingError("ticket refresh lacks current run ownership")
            key = hashlib.sha256(
                _dump(
                    [spec.run_id, spec.generation, "ticket-reverify", verified_at]
                ).encode()
            ).hexdigest()
            body = _dump(
                {
                    "schema": SCHEMA,
                    "event": "needs_input",
                    "kind": "ticket_verification",
                    "delivery_key": key,
                    "run_id": spec.run_id,
                    "generation": spec.generation,
                    "turn_id": row["current_turn"],
                    "ticket_id": spec.ticket_id,
                    "task_id": spec.task_id,
                    "requester": spec.requester,
                    "callback_ref": spec.callback_ref,
                    "rex_session": spec.rex_session,
                    "rex_window": spec.rex_window,
                    "rex_block": spec.rex_block,
                    "provider": spec.provider,
                    "agent": spec.provider,
                    "mode": spec.mode,
                    "status": "waiting",
                    "ticket_record_stale": True,
                    "verified_at": verified_at,
                    "request": {
                        "kind": "ticket_verification",
                        "message": "Re-verify the issue in Linear and refresh its private ticket record. The native question remains pending.",
                    },
                    "untrusted": [],
                }
            )
            db.execute(
                "INSERT OR IGNORE INTO outbox VALUES (?,?,?,'needs_input',?,NULL)",
                (key, spec.run_id, spec.generation, body),
            )
            db.execute("COMMIT")

    @retry_write
    def dependency(
        self, identity: NativeIdentity, turn_id: str, key: str, kind: str, *, live: bool
    ) -> None:
        if kind not in ("child", "scheduled") or not key:
            raise BindingError(
                "dependency must be an identified child or scheduled task"
            )
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            row = self._lookup(db, identity)
            if (
                row["state"] not in ("admitted", "waiting")
                or row["current_turn"] != turn_id
            ):
                raise BindingError("dependency is not for the current turn")
            db.execute(
                "INSERT INTO runtime_dependencies VALUES (?,?,?,?,?) ON CONFLICT(run_id,generation,dependency_id) DO UPDATE SET live=excluded.live",
                (row["run_id"], row["generation"], key, kind, int(live)),
            )
            db.execute("COMMIT")

    @staticmethod
    def _pending(db, run_id: str, generation: int) -> bool:
        return bool(
            db.execute(
                "SELECT 1 FROM questions WHERE run_id=? AND generation=? AND delivery_state='pending' LIMIT 1",
                (run_id, generation),
            ).fetchone()
            or db.execute(
                "SELECT 1 FROM runtime_dependencies WHERE run_id=? AND generation=? AND live=1 LIMIT 1",
                (run_id, generation),
            ).fetchone()
            or db.execute(
                "SELECT 1 FROM runtime_answers WHERE run_id=? AND generation=? AND state!='delivered' LIMIT 1",
                (run_id, generation),
            ).fetchone()
        )

    def queue_native_answer(
        self, identity: NativeIdentity, turn: str, request: str, answer: object
    ) -> None:
        """Commit authorization and native delivery intent in one transaction."""

        def record(db, bound):
            db.execute(
                "INSERT INTO runtime_answers VALUES (?,?,?,?,?,'pending')",
                (
                    bound.spec.run_id,
                    bound.spec.generation,
                    turn,
                    request,
                    _dump(answer),
                ),
            )

        def replay(db, bound):
            previous = db.execute(
                "SELECT payload FROM runtime_answers WHERE run_id=? AND generation=? AND turn_id=? AND request_id=?",
                (bound.spec.run_id, bound.spec.generation, turn, request),
            ).fetchone()
            if previous and previous["payload"] != _dump(answer):
                raise BindingError(
                    "native answer identity was reused with different content"
                )
            return previous is not None

        self.answer_question(
            identity,
            turn,
            request,
            answer,
            resume_turn=True,
            before_commit=record,
            replay=replay,
        )

    def _resume_dependency_turn(self, db, spec):
        pending = db.execute(
            "SELECT turn_id FROM runtime_answers WHERE run_id=? AND generation=? AND state!='delivered' ORDER BY rowid LIMIT 1",
            (spec.run_id, spec.generation),
        ).fetchone()
        return pending["turn_id"] if pending else None

    @retry_write
    def claim_native_answers(
        self, identity: NativeIdentity, turn: str
    ) -> tuple[tuple[str, object], ...]:
        """Claim once before sending. Restart never blindly retries attempted input."""
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            row = self._lookup(db, identity)
            if (
                row["state"] not in ("admitted", "waiting")
                or row["current_turn"] != turn
            ):
                raise BindingError("answer delivery requires its admitted turn")
            answers = db.execute(
                "SELECT request_id,payload FROM runtime_answers WHERE run_id=? AND generation=? AND turn_id=? AND state='pending' ORDER BY rowid LIMIT 1",
                (row["run_id"], row["generation"], turn),
            ).fetchall()
            for answer in answers:
                db.execute(
                    "UPDATE runtime_answers SET state='attempted' WHERE run_id=? AND generation=? AND turn_id=? AND request_id=? AND state='pending'",
                    (row["run_id"], row["generation"], turn, answer["request_id"]),
                )
            db.execute("COMMIT")
            return tuple((a["request_id"], json.loads(a["payload"])) for a in answers)

    @retry_write
    def native_answer_receipt(
        self, identity: NativeIdentity, turn: str, request: str, *, delivered: bool
    ) -> None:
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            row = self._lookup(db, identity)
            if row["current_turn"] != turn:
                raise BindingError("native answer receipt is for another turn")
            changed = db.execute(
                "UPDATE runtime_answers SET state=? WHERE run_id=? AND generation=? AND turn_id=? AND request_id=? AND state='attempted'",
                (
                    "written" if delivered else "uncertain",
                    row["run_id"],
                    row["generation"],
                    turn,
                    request,
                ),
            ).rowcount
            if changed != 1:
                raise BindingError(
                    "native answer was not claimed or was already receipted"
                )
            controls = (
                db.execute(
                    "SELECT 1 FROM questions WHERE run_id=? AND generation=? AND delivery_state='pending' LIMIT 1",
                    (row["run_id"], row["generation"]),
                ).fetchone()
                or db.execute(
                    "SELECT 1 FROM runtime_answers WHERE run_id=? AND generation=? AND state NOT IN ('written','delivered') LIMIT 1",
                    (row["run_id"], row["generation"]),
                ).fetchone()
            )
            db.execute(
                "UPDATE runs SET state=? WHERE run_id=?",
                ("waiting" if controls else "admitted", row["run_id"]),
            )
            db.execute("COMMIT")

    @retry_write
    def event(self, identity: NativeIdentity, event: Event) -> str | None:
        """Native Stop and wrapper result share binding/state/output/outbox.

        Pending work outranks terminal evidence. Stop/exit alone records an
        observation; a qualified result or verified limit produces run_finished.
        Native output cannot supply recipient, ticket or ownership.
        """
        if not event.turn_id:
            raise BindingError("event lacks proven turn correlation")
        if event.kind in (Kind.QUESTION, Kind.APPROVAL):
            if not event.request_id:
                raise BindingError("question lacks native request identity")
            if event.phase == "ack":
                self.resolve(identity, event.turn_id, allow_waiting=True)
                return None
            if event.phase == "answer":
                self.answer_question(
                    identity, event.turn_id, event.request_id, dict(event.payload or {})
                )
                return None
            return self.enqueue_question(
                identity, event.turn_id, event.request_id, dict(event.payload or {})
            )
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            native = db.execute(
                "SELECT run_id FROM bindings WHERE provider=? AND server_id=? AND connection_id=? AND session_id=? AND agent_id=? AND generation=?",
                self._identity_tuple(identity),
            ).fetchone()
            if native:
                prior = db.execute(
                    "SELECT event_key FROM runtime_results WHERE run_id=? AND generation=? AND turn_id=?",
                    (native["run_id"], identity.generation, event.turn_id),
                ).fetchone()
                if prior:
                    return prior["event_key"]
            row = self._lookup(db, identity)
            if row["current_turn"] != event.turn_id or row["state"] not in (
                "admitted",
                "waiting",
            ):
                raise BindingError("event is not for the current admitted turn")
            spec = _spec_from_json(row["spec_json"])
            usage_row = db.execute(
                "SELECT payload FROM runtime_usage WHERE run_id=? AND generation=? AND turn_id=?",
                (spec.run_id, spec.generation, event.turn_id),
            ).fetchone()
            if usage_row:
                observed_usage = json.loads(usage_row["payload"])
                if observed_usage["value"] is True:
                    event = replace(event, usage=UsageEvidence(**observed_usage))
            db.execute(
                "INSERT INTO runtime_observations(run_id,generation,turn_id,payload) VALUES (?,?,?,?)",
                (
                    spec.run_id,
                    spec.generation,
                    event.turn_id,
                    _dump(
                        {
                            "kind": event.kind,
                            "completed": event.completed,
                            "success": event.success,
                            "usage_limit": event.usage.value,
                            "reason": event.usage.reason,
                            "result": event.result,
                        }
                    ),
                ),
            )
            terminal = (
                event.kind is Kind.RESULT
                and event.completed
                and event.success is not None
            )
            if terminal:
                # A qualified terminal observation settles pipe writes even
                # when the turn failed. Uncertain/never-sent answers remain.
                db.execute(
                    "UPDATE runtime_answers SET state='delivered' WHERE run_id=? AND generation=? AND turn_id=? AND state='written'",
                    (spec.run_id, spec.generation, event.turn_id),
                )
            if event.usage.value is True:
                db.execute(
                    "INSERT OR REPLACE INTO runtime_usage VALUES (?,?,?,?)",
                    (
                        spec.run_id,
                        spec.generation,
                        event.turn_id,
                        _dump(
                            {
                                "value": True,
                                "reason": event.usage.reason,
                                "evidence": event.usage.evidence,
                            }
                        ),
                    ),
                )
            pending = self._pending(db, spec.run_id, spec.generation)
            if (pending and (not terminal or event.success is True)) or not terminal:
                if event.usage.value is True:
                    # Limit evidence blocks further effects, but is not a final
                    # result. Later native/wrapper output must still survive.
                    db.execute(
                        "UPDATE runs SET state='waiting' WHERE run_id=?", (spec.run_id,)
                    )
                db.execute("COMMIT")
                return None
            if event.result is None:
                outputs = db.execute(
                    "SELECT payload FROM runtime_observations WHERE run_id=? AND generation=? AND turn_id=? ORDER BY seq DESC",
                    (spec.run_id, spec.generation, event.turn_id),
                ).fetchall()
                for output in outputs:
                    text = json.loads(output["payload"]).get("result")
                    if text is not None:
                        event = replace(event, result=text)
                        break
            key = hashlib.sha256(
                _dump(
                    [spec.run_id, spec.generation, event.turn_id, "run_finished"]
                ).encode()
            ).hexdigest()
            evidence_row = db.execute(
                "SELECT payload FROM runtime_evidence WHERE run_id=?", (spec.run_id,)
            ).fetchone()
            if evidence_row is None:
                raise BindingError("immutable launch evidence missing")
            evidence = json.loads(evidence_row["payload"])
            observed = db.execute(
                "SELECT payload FROM runtime_serving WHERE run_id=?", (spec.run_id,)
            ).fetchone()
            serving = json.loads(observed["payload"]) if observed else {}
            status = (
                "blocked"
                if event.usage.value is True
                else "completed"
                if event.success
                else "failed"
            )
            body = {
                "schema": SCHEMA,
                "event": "run_finished",
                "delivery_key": key,
                "run_id": spec.run_id,
                "generation": spec.generation,
                "turn_id": event.turn_id,
                "task_id": spec.task_id,
                "ticket_id": spec.ticket_id,
                "requester": spec.requester,
                "callback_ref": spec.callback_ref,
                "label": spec.label,
                "mode": spec.mode,
                "provider": spec.provider,
                "agent": spec.provider,
                "model": spec.model_request,
                "requested_model": spec.model_request,
                "requested_effort": spec.model_effort,
                "tier": spec.tier,
                "model_is_alias": spec.model_is_alias,
                "mapping_digest": spec.mapping_digest,
                "selection_reason": spec.selection_reason,
                "effective_effort": None,
                "effort_reason": "not exposed by serving provider",
                "resolved_backend": event.effective_backend,
                "backend_reason": "provider event"
                if event.effective_backend
                else "not exposed by serving provider",
                "head": spec.reviewed_head,
                "head_sha": spec.reviewed_head,
                "config_digest": spec.config_digest,
                **evidence,
                "server_instance": identity.server_id,
                **serving,
                "connection": identity.connection_id,
                "agent_session_id": identity.session_id,
                "native_agent_id": identity.agent_id,
                "status": status,
                "usage_limit": event.usage.value,
                "usage_reason": event.usage.reason,
                "usage_evidence": event.usage.evidence,
                "rex_session": spec.rex_session,
                "rex_window": spec.rex_window,
                "rex_block": spec.rex_block,
                "last_message": (event.result or "")[:2000],
                "suggested_status": "In Progress",
                "untrusted": ["last_message"],
            }
            if status == "blocked":
                body["suggested_label"] = "Blocked"
            encoded = _dump(body)
            db.execute(
                "INSERT INTO runtime_results VALUES (?,?,?,?,?,?)",
                (
                    spec.run_id,
                    spec.generation,
                    event.turn_id,
                    key,
                    event.result or "",
                    encoded,
                ),
            )
            db.execute(
                "INSERT INTO outbox VALUES (?,?,?,'run_finished',?,NULL)",
                (key, spec.run_id, spec.generation, encoded),
            )
            self._renew_rows(
                db, spec.run_id, spec.generation, self.clock() + LEASE_SECONDS
            )
            db.execute(
                "UPDATE runs SET state=?,current_turn=? WHERE run_id=?",
                (
                    "waiting" if pending else "bound",
                    event.turn_id if pending else None,
                    spec.run_id,
                ),
            )
            db.execute("COMMIT")
            return key

    def _terminal_row(self, db, identity: NativeIdentity):
        row = db.execute(
            "SELECT r.* FROM bindings b JOIN runs r ON r.run_id=b.run_id WHERE b.provider=? AND b.server_id=? AND b.connection_id=? AND b.session_id=? AND b.agent_id=? AND b.generation=?",
            self._identity_tuple(identity),
        ).fetchone()
        if not row or row["state"] in ("retired", "suspended", "bootstrap_failed"):
            raise BindingError("no current terminal binding")
        return row

    @retry_write
    def close_model_authority(self, identity: NativeIdentity) -> None:
        """Preserve cleanup receipts without retaining live model authority."""
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            row = self._terminal_row(db, identity)
            result = db.execute(
                "SELECT payload FROM runtime_results WHERE run_id=? AND generation=? ORDER BY rowid DESC LIMIT 1",
                (row["run_id"], row["generation"]),
            ).fetchone()
            if (
                row["state"] not in ("bound", "cleanup_ready")
                or row["current_turn"] is not None
                or self._pending(db, row["run_id"], row["generation"])
                or not result
                or json.loads(result["payload"])["status"] != "completed"
            ):
                raise BindingError("model authority cannot close with pending work")
            db.execute(
                "UPDATE runs SET state='cleanup_ready' WHERE run_id=?", (row["run_id"],)
            )
            db.execute("COMMIT")

    def cleanup(
        self, identity: NativeIdentity, *, close: Callable[[RunSpec], bool]
    ) -> bool:
        """Serialize ownership and cleanup; close must recheck Rex protections.

        close must preserve focus/Home/caller and scrollback immediately before
        closing. Unknown protection or preservation failure keeps the block.
        """
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            row = self._terminal_row(db, identity)
            spec = _spec_from_json(row["spec_json"])
            owner = db.execute(
                "SELECT * FROM block_owners WHERE block_id=?", (spec.rex_block,)
            ).fetchone()
            result = db.execute(
                "SELECT r.payload FROM runtime_results r JOIN outbox o ON o.event_key=r.event_key WHERE r.run_id=? AND r.generation=? ORDER BY r.rowid DESC LIMIT 1",
                (spec.run_id, spec.generation),
            ).fetchone()
            if (
                row["state"] not in ("bound", "cleanup_ready")
                or row["current_turn"] is not None
                or not result
                or json.loads(result["payload"])["status"] != "completed"
                or self._pending(db, spec.run_id, spec.generation)
                or not owner
                or (owner["run_id"], owner["generation"])
                != (spec.run_id, spec.generation)
            ):
                return False
            if not close(spec):
                return False
            db.execute("UPDATE runs SET state='retired' WHERE run_id=?", (spec.run_id,))
            db.execute(
                "DELETE FROM block_owners WHERE block_id=? AND run_id=? AND generation=?",
                (spec.rex_block, spec.run_id, spec.generation),
            )
            db.execute("COMMIT")
            return True

    def completed(self, identity: NativeIdentity) -> bool:
        """Whether graceful process shutdown may retain cleanup authority."""
        with closing(self._connect()) as db:
            row = self._terminal_row(db, identity)
            if row["state"] not in ("bound", "cleanup_ready") or self._pending(
                db, row["run_id"], row["generation"]
            ):
                return False
            result = db.execute(
                "SELECT payload FROM runtime_results WHERE run_id=? AND generation=? ORDER BY rowid DESC LIMIT 1",
                (row["run_id"], row["generation"]),
            ).fetchone()
            return bool(
                result and json.loads(result["payload"])["status"] == "completed"
            )

    @retry_write
    def receive(self, key: str, payload: Mapping[str, object]) -> bool:
        """Receiver contract: durable dedup/state BEFORE notification filtering.

        External callback receivers need the same rule; sender markers alone
        cannot prove one logical network delivery. This is the offline oracle.
        """
        if payload.get("delivery_key") != key:
            raise BindingError("receiver key does not match callback")
        encoded = _dump(dict(payload))
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            old = db.execute(
                "SELECT payload FROM runtime_inbox WHERE event_key=?", (key,)
            ).fetchone()
            if old:
                if old["payload"] != encoded:
                    raise BindingError("delivery key reused with conflicting payload")
                return False
            notify = not (
                payload.get("usage_limit") is True and not payload.get("last_message")
            )
            db.execute(
                "INSERT INTO runtime_inbox VALUES (?,?,?)", (key, encoded, int(notify))
            )
            db.execute("COMMIT")
            return notify

    def dispatch(
        self,
        send: Callable[[str, dict[str, object]], bool],
        *,
        run_id: str | None = None,
    ) -> int:
        """Retry same keys; true means receiver durably accepted, not answered."""
        count = 0
        for key, _kind, payload in retry_busy(self.pending_outbox):
            body = json.loads(payload)
            if run_id is not None and body.get("run_id") != run_id:
                continue
            body["delivery_key"] = key
            if send(key, body):
                self.acknowledge_question_delivery(key)
                count += 1
        return count


class LeaseHeartbeat:
    """Controller-owned renewal for active, idle AND waiting runs."""

    def __init__(
        self,
        store: BindingRegistry,
        identity: NativeIdentity,
        *,
        validate_ticket: Callable[[RunSpec], bool],
        validate_config: Callable[[RunSpec], bool],
        on_failure: Callable[[], None],
        interval: float = HEARTBEAT_SECONDS,
        lease_until: float | None = None,
        retry_sleep: Callable[[float], object] = time.sleep,
    ):
        if interval <= 0 or interval > LEASE_SECONDS / 3:
            raise ValueError("heartbeat must run well inside the 300 second lease")
        self.store, self.identity = store, identity
        self.validate_ticket, self.validate_config = validate_ticket, validate_config
        self.on_failure, self.interval = on_failure, interval
        self.stopped = threading.Event()
        self.thread: threading.Thread | None = None
        self.error: Exception | None = None
        self.lease_until = lease_until
        self.retry_sleep = retry_sleep

    def tick(self) -> bool:
        if self.stopped.is_set():
            return False
        try:
            if self.lease_until is None:
                self.lease_until = retry_busy(
                    lambda: self.store.lease_deadline(self.identity),
                    sleep=self.retry_sleep,
                )
            # A clock gap may be host sleep. The still-running controller renews
            # first; the store permits only its exact waiting binding to revive.
            # Expired active work and fenced/replaced owners still fail there.
            bound = retry_busy(
                lambda: self.store.renew(
                    self.identity,
                    validate_ticket=self.validate_ticket,
                    validate_config=self.validate_config,
                    lease_seconds=LEASE_SECONDS,
                ),
                sleep=self.retry_sleep,
            )
            self.lease_until = bound.lease_until
            self.error = None
        except Exception as error:
            self.error = error
            if (
                is_busy(error)
                and self.lease_until is not None
                and self.store.clock() < self.lease_until
            ):
                return True  # Retry shortly; an unexpired lease is still live.
            self.stopped.set()
            self.on_failure()
            return False
        return True

    def start(self) -> None:
        if self.thread is not None:
            raise RuntimeError("heartbeat already started")
        if not self.tick():
            raise BindingError("initial lease validation failed") from self.error

        def loop() -> None:
            while True:
                remaining = (
                    self.lease_until - self.store.clock()
                    if self.lease_until is not None
                    else self.interval
                )
                delay = min(
                    self.interval,
                    1.0 if is_busy(self.error) else self.interval,
                    max(0, remaining),
                )
                if self.stopped.wait(delay):
                    return
                if not self.tick():
                    return

        self.thread = threading.Thread(
            target=loop, name="rex-lease-heartbeat", daemon=True
        )
        self.thread.start()

    def stop(self) -> None:
        self.stopped.set()
        if self.thread is not None and self.thread is not threading.current_thread():
            self.thread.join(timeout=self.interval + 1)


class RunController:
    """Model work starts after native identity and turn commit, never before."""

    def __init__(
        self,
        store: ControllerStore,
        provider: Provider,
        *,
        validate_ticket: Callable[[RunSpec], bool],
        validate_config: Callable[[RunSpec], bool],
        before_release: Callable[[BoundRun], None] | None = None,
        renew_ticket: Callable[[RunSpec], bool] | None = None,
    ):
        self.store, self.provider = store, provider
        self.validate_ticket, self.validate_config = validate_ticket, validate_config
        self.before_release = before_release
        self.renew_ticket = renew_ticket or validate_ticket
        self.heartbeats: dict[NativeIdentity, LeaseHeartbeat] = {}
        self.run_ids: dict[NativeIdentity, str] = {}
        self.halted: set[NativeIdentity] = set()
        self.halt_lock = threading.Lock()

    def start(self, plan: LaunchPlan) -> BoundRun:
        retry_busy(lambda: self.store.claim_bootstrap(plan), attempts=8)
        try:
            native = self.provider.open_idle(plan)
        except Exception:
            abort = getattr(self.provider, "abort_bootstrap", None)
            if callable(abort):
                abort()
            self.store.abort_bootstrap(plan.spec, "native idle bootstrap failed")
            raise
        try:
            if (
                native.provider != plan.spec.provider
                or native.generation != plan.spec.generation
                or native.connection_id != plan.server_connection
            ):
                raise BindingError("control connection identity conflicts with plan")
            retry_busy(lambda: self.store.bind(plan.spec.run_id, native), attempts=8)
            self.run_ids[native] = plan.spec.run_id
            turn = self.provider.reserve_turn(native)
            bound = retry_busy(
                lambda: self.store.admit_turn(
                    native,
                    turn,
                    validate_ticket=self.validate_ticket,
                    validate_config=self.validate_config,
                ),
                attempts=8,
            )
            heartbeat = LeaseHeartbeat(
                self.store,
                native,
                validate_ticket=self.renew_ticket,
                validate_config=self.validate_config,
                on_failure=lambda: self._halt(native, plan.spec.run_id),
                lease_until=bound.lease_until,
            )
            heartbeat.start()
            self.heartbeats[native] = heartbeat
            if self.before_release is not None:
                self.before_release(bound)
            retry_busy(
                lambda: self.store.mark_release_started(plan.spec, turn), attempts=8
            )
            self.provider.release_turn(native, turn)
            return bound
        except Exception:
            heartbeat = self.heartbeats.pop(native, None)
            if heartbeat:
                heartbeat.stop()
            try:
                self.store.abort_bootstrap(
                    plan.spec, "native bootstrap failed before release"
                )
            except BindingError:
                self._halt(native, plan.spec.run_id)
            else:
                if native not in self.halted:
                    self.provider.halt(native)
            raise

    def _halt(self, native: NativeIdentity, run_id: str) -> None:
        with self.halt_lock:
            if native in self.halted:
                return
            self.halted.add(native)
        try:
            self.store.suspend(run_id)
        except BindingError:
            # Failed binding can still be PREPARED; failed heartbeat may have
            # already fenced it. Preserve the original failure in either case.
            pass
        finally:
            self.provider.halt(native)

    def recover(self, identity: NativeIdentity) -> BoundRun:
        """After startup fence_all, revalidate exact identity and restart renewal.

        A serving epoch change requires fresh admission. Pending questions stay
        waiting; reconnect never guesses a session from cwd or --last.
        """
        if identity in self.heartbeats:
            raise BindingError("identity is already supervised")
        proven = self.provider.reconnect(identity)
        if proven != identity:
            raise BindingError("serving identity changed; fresh admission required")
        bound = self.store.resume(
            identity,
            validate_ticket=self.renew_ticket,
            validate_config=self.validate_config,
        )
        with self.halt_lock:
            self.halted.discard(identity)
        heartbeat = LeaseHeartbeat(
            self.store,
            identity,
            validate_ticket=self.renew_ticket,
            validate_config=self.validate_config,
            on_failure=lambda: self._halt(identity, bound.spec.run_id),
            lease_until=bound.lease_until,
        )
        heartbeat.start()
        self.heartbeats[identity] = heartbeat
        self.run_ids[identity] = bound.spec.run_id
        if self.before_release is not None:
            try:
                self.before_release(bound)
            except Exception:
                heartbeat.stop()
                self.heartbeats.pop(identity, None)
                self._halt(identity, bound.spec.run_id)
                raise
        return bound

    def stop(self, *, preserve_completed: bool = False) -> None:
        for native, heartbeat in self.heartbeats.items():
            heartbeat.stop()
            if preserve_completed and self.store.completed(native):
                self.provider.halt(native)
                self.store.close_model_authority(native)
            else:
                self._halt(native, self.run_ids[native])
        self.heartbeats.clear()
