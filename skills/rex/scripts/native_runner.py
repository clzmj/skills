#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Native provider runner behind strict admission; no force/evidence switch."""

from __future__ import annotations

import argparse
import fcntl
import hashlib
from dataclasses import asdict, replace
import json
import os
from pathlib import Path
import re
import subprocess
import sqlite3
import threading
import queue
import time
from datetime import UTC
from typing import Any, Callable

import codex_sessions
import grokbot_callback
import guard_profiles
from guard_binding import BindingError, NativeIdentity, RunSpec
from native_resolver import ResolverClient, ResolverConfig, private_read
from provider_events import Event, Kind
from question_redact import redact
from run_controller import ControllerStore, LaunchPlan, RunController
from sqlite_retry import retry_busy, is_busy
import runtime_policy
import role_models
import ticket_guard

REQUEST_SCHEMA = "rex.native-launch.v1"
MAX_CAPTURE = 16 * 1024 * 1024


def redacted_payload(value, key=""):
    if isinstance(value, str):
        return (
            value
            if key in {"id", "threadId", "turnId", "request_id", "tool_use_id"}
            else redact(value).text
        )
    if isinstance(value, dict):
        return {k: redacted_payload(v, k) for k, v in value.items()}
    if isinstance(value, list):
        return [redacted_payload(v) for v in value]
    return value


def write_request(path: Path, plan: LaunchPlan, profile: str) -> None:
    """Publish controller-owned plan only after exact Rex allocation."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if path.parent.is_symlink() or path.parent.resolve() != path.parent.absolute():
        raise PermissionError("launch request parent cannot be a symlink")
    temporary = path.with_name(path.name + ".pending")
    with os.fdopen(
        os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600),
        "w",
    ) as stream:
        json.dump(
            {"schema": REQUEST_SCHEMA, "plan": asdict(plan), "profile": profile}, stream
        )
        stream.flush()
        os.fsync(stream.fileno())
    try:
        os.link(temporary, path)  # An immutable launch request cannot be replaced.
    finally:
        temporary.unlink(missing_ok=True)


def read_request(path: Path) -> tuple[LaunchPlan, str]:
    value = json.loads(private_read(path))
    if set(value) != {"schema", "plan", "profile"} or value["schema"] != REQUEST_SCHEMA:
        raise ValueError("unsupported launch request")
    data = value["plan"].copy()
    data["spec"] = RunSpec(**data["spec"])
    return LaunchPlan(**data), value["profile"]


def registered_request(path: Path, config: ResolverConfig) -> LaunchPlan | None:
    """Recover an exact controller-registered reference for rejection/cleanup only."""
    if (
        path.name != "request.json"
        or path.parent.resolve() != path.parent.absolute()
        or not config.registry.is_file()
    ):
        return None
    from contextlib import closing

    store = ControllerStore(config.registry)
    with closing(store._connect()) as db:
        rows = db.execute(
            "SELECT r.spec_json,e.payload FROM runs r JOIN runtime_evidence e ON e.run_id=r.run_id"
        ).fetchall()
    matches = []
    for row in rows:
        spec = RunSpec(**json.loads(row["spec_json"]))
        if (
            spec.artifact_roots
            and Path(spec.artifact_roots[0]) / "request.json" == path.absolute()
        ):
            matches.append(LaunchPlan(spec=spec, **json.loads(row["payload"])))
    return matches[0] if len(matches) == 1 else None


def reject_early_launch(args, reason: str) -> None:
    config = ResolverConfig.load()
    plan = registered_request(args.request, config)
    if plan is None or plan.spec.provider.value != args.provider:
        return  # No registered authority: no guessed recipient or block.
    store = ControllerStore(config.registry)
    try:
        store.abort_bootstrap(plan.spec, reason)
    except BindingError:
        pass  # Released/finished/already rejected state cannot be overwritten.


def claim_launch(request: Path) -> int | None:
    """Exclusively own this launch directory until the runner exits.

    A duplicate process must not turn a transient local failure into a rejection
    of the process that already owns startup. The controller-created directory
    and request filename are also checked before placing the lock there.
    """
    if request.name != "request.json":
        return None
    try:
        plan = registered_request(request, ResolverConfig.load())
    except (OSError, ValueError, sqlite3.Error):
        return None
    if plan is None:
        return None
    parent = request.parent.absolute()
    if parent.is_symlink() or parent.resolve() != parent:
        raise PermissionError("launch request parent cannot be a symlink")
    lock_path = parent / ".native-runner.lock"
    descriptor = os.open(
        lock_path,
        os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW,
        0o600,
    )
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(descriptor)
        return -1
    except BaseException:
        os.close(descriptor)
        raise
    return descriptor


def ticket_observation(spec: RunSpec, *, fresh: bool = True):
    """Admission needs freshness; a live waiting run only needs valid identity/status."""
    ticket = ticket_guard.load(spec.task_id, {}, current=fresh)
    now = ticket_guard.datetime.now(UTC)
    age = now - ticket.verified_at
    if (
        ticket.id != spec.ticket_id
        or ticket.status in ticket_guard.CLOSED
        or age < -ticket_guard.CLOCK_SKEW
    ):
        raise BindingError("ticket is missing, closed or invalid for this run")
    return ticket, age >= ticket_guard.max_age({})


def _review_head_matches(spec: RunSpec) -> bool:
    try:
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        head = subprocess.run(
            [
                "git",
                "-C",
                spec.worktree,
                "-c",
                "core.fsmonitor=false",
                "rev-parse",
                "HEAD",
            ],
            env=env,
            capture_output=True,
            text=True,
            timeout=10,
            check=True,
        ).stdout.strip()
        return head == spec.reviewed_head
    except (
        OSError,
        subprocess.SubprocessError,
        ticket_guard.TicketError,
        BindingError,
    ):
        return False


def validate_ticket(spec: RunSpec) -> bool:
    try:
        ticket_observation(spec)
        return spec.mode != "review" or _review_head_matches(spec)
    except (OSError, ValueError, ticket_guard.TicketError, BindingError):
        return False


def validate_live_ticket(spec: RunSpec) -> bool:
    try:
        ticket_observation(spec, fresh=False)
        return True
    except (OSError, ValueError, ticket_guard.TicketError, BindingError):
        return False


def validate_config(spec: RunSpec) -> bool:
    try:
        selected = runtime_policy.resolve(
            spec.mode, provider=spec.provider.value, tier=spec.tier
        )
        return (
            (spec.mode != "review" or _review_head_matches(spec))
            and spec.policy_digest == policy_digest(selected)
            and (
                selected.runtime_digest,
                selected.mapping_digest,
                selected.requested_model,
                selected.effort,
            )
            == (
                spec.config_digest,
                spec.mapping_digest,
                spec.model_request,
                spec.model_effort,
            )
        )
    except (OSError, ValueError):
        return False


def policy_digest(selected) -> str:
    role = role_models.Policy().resolve(
        selected.role, selected.tier, selected.provider, profile=selected.profile
    )
    root = Path(__file__).parent
    sources = b"".join(
        (root / name).read_bytes()
        for name in (
            "guard_policy.py",
            "native_answers.py",
            "native_websocket.py",
            "native_providers.py",
            "native_resolver.py",
            "native_runner.py",
        )
    )
    return hashlib.sha256(sources + role.role_digest.encode()).hexdigest()


class OutputCapture:
    """Controller-only final output; no native reasoning/raw hook bodies."""

    def __init__(self, plan: LaunchPlan, *, resume: bool = False):
        spec = plan.spec
        if not spec.artifact_roots or not re.fullmatch(
            r"[A-Za-z0-9_.-]{1,128}", spec.run_id
        ):
            raise ValueError("owned artifact root and safe run identity required")
        root = Path(spec.artifact_roots[0])
        worktree = Path(spec.worktree).resolve()
        if not root.is_absolute() or ticket_guard.overlaps(root, worktree):
            raise ValueError("native capture must be outside reviewed worktree")
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        if (
            root.resolve() != root.absolute()
            or root.stat().st_uid != os.getuid()
            or root.stat().st_mode & 0o077
        ):
            raise PermissionError("native artifact root must be private and owned")
        self.path = root / f"{spec.run_id}-native-output.jsonl"
        if resume:
            private_read(self.path)
        flags = (
            os.O_WRONLY
            | os.O_NOFOLLOW
            | (os.O_APPEND if resume else os.O_CREAT | os.O_EXCL)
        )
        self.stream = os.fdopen(
            os.open(self.path, flags, 0o600), "a" if resume else "w"
        )
        self.size = self.path.stat().st_size

    def append(self, event: Event) -> None:
        if event.result is None:
            return
        encoded = (
            json.dumps(
                {
                    "kind": event.kind,
                    "turn": event.turn_id,
                    "output": redact(event.result).text,
                },
                ensure_ascii=False,
            )
            + "\n"
        )
        self.size += len(encoded.encode())
        if self.size > MAX_CAPTURE:
            raise ValueError("native output exceeds capture limit")
        self.stream.write(encoded)
        self.stream.flush()
        os.fsync(self.stream.fileno())

    def close(self) -> None:
        self.stream.close()


class CallbackPump:
    """One bounded wake-up queue; network delivery never runs on native I/O."""

    def __init__(self, store: ControllerStore, send, run_id: str):
        self.store, self.send, self.run_id = store, send, run_id
        self.queue: queue.Queue[bool] = queue.Queue(maxsize=1)
        self.stopped = threading.Event()
        self.thread = threading.Thread(
            target=self._run, name="rex-callback-pump", daemon=True
        )

    def wake(self):
        try:
            self.queue.put_nowait(True)
        except queue.Full:
            pass

    def start(self):
        self.thread.start()
        self.wake()

    def _run(self):
        while not self.stopped.is_set():
            try:
                self.queue.get(timeout=0.1)
            except queue.Empty:
                continue
            try:
                self.store.dispatch(self.send, run_id=self.run_id)
            except (OSError, ValueError, RuntimeError, sqlite3.Error):
                pass  # Resolver retries from the durable DB after wrapper exit.
            finally:
                self.queue.task_done()
            self.stopped.wait(0.1)

    def flush(self, timeout=1.0):
        self.wake()
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                pending = [
                    row
                    for row in self.store.pending_outbox()
                    if json.loads(row[2]).get("run_id") == self.run_id
                ]
            except sqlite3.Error:
                return
            if not pending:
                return
            self.stopped.wait(0.01)

    def stop(self):
        self.stopped.set()
        self.thread.join(timeout=0.2)


class NativeRuntime:
    """Admitted process -> fixed resolver -> durable outbox -> receipt receiver."""

    def __init__(
        self,
        plan: LaunchPlan,
        adapter: Any,
        resolver: ResolverClient,
        *,
        ticket_check: Callable[[RunSpec], bool] = validate_ticket,
        config_check: Callable[[RunSpec], bool] = validate_config,
        send: Callable[
            [str, dict[str, object]], bool
        ] = grokbot_callback.send_bound_callback,
        resume: bool = False,
        renew_ticket_check: Callable[[RunSpec], bool] | None = None,
    ):
        self.plan, self.adapter, self.resolver, self.send = (
            plan,
            adapter,
            resolver,
            send,
        )
        self.store = ControllerStore(resolver.config.registry)
        self.delivery = CallbackPump(self.store, send, plan.spec.run_id)
        self.live_ticket_check = renew_ticket_check or (
            validate_live_ticket if ticket_check is validate_ticket else ticket_check
        )
        self.channel: str | None = None
        self.identity: NativeIdentity | None = None
        self.turn: str | None = None
        self.native_requests: dict[str, str | int] = {}
        self.capture = OutputCapture(plan, resume=resume)
        self.request_map = (
            Path(plan.spec.artifact_roots[0])
            / f"{plan.spec.run_id}-native-requests.json"
        )
        if resume and self.request_map.exists():
            data = json.loads(private_read(self.request_map))
            if not isinstance(data, dict) or any(
                not isinstance(k, str) or type(v) not in (str, int)
                for k, v in data.items()
            ):
                raise BindingError("invalid retained native request map")
            self.native_requests = data
        self.controller = RunController(
            self.store,
            adapter,
            validate_ticket=ticket_check,
            validate_config=config_check,
            before_release=self._mount,
            renew_ticket=self._renew_ticket,
        )

    def _renew_ticket(self, spec):
        if not self.live_ticket_check(spec):
            return False
        if self.live_ticket_check is validate_live_ticket:
            ticket, stale = ticket_observation(spec, fresh=False)
            if stale:
                retry_busy(
                    lambda: self.store.ticket_needs_reverification(
                        spec, ticket.verified_at.isoformat()
                    )
                )
        return True

    def _mount(self, bound) -> None:
        self.identity, self.turn = bound.identity, bound.current_turn
        unverified = bound.identity.server_id.startswith("unverified:")
        self.store.record_serving(
            bound.identity,
            bound.current_turn,
            {
                "client_build": getattr(self.adapter, "_client_build", None),
                "server_build": getattr(self.adapter, "_server_build", None),
                "server_instance": None if unverified else bound.identity.server_id,
                "transport_instance": bound.identity.server_id,
                "serving_reason": "serving instance unexposed; local transport epoch only"
                if unverified
                else "controller connection observation",
            },
        )
        self.channel = self.resolver.mount(bound.identity, bound.current_turn)
        path = (
            Path(bound.spec.artifact_roots[0])
            / f"{bound.spec.run_id}-native-binding.json"
        )
        if path.exists():
            if json.loads(private_read(path)) != asdict(bound.identity):
                raise BindingError("retained native binding is a different identity")
            return
        with os.fdopen(
            os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600),
            "w",
        ) as stream:
            json.dump(asdict(bound.identity), stream)
            stream.flush()
            os.fsync(stream.fileno())

    def _dispatch(self) -> None:
        self.delivery.wake()

    def _database(self, operation):
        while True:
            try:
                return retry_busy(operation)
            except sqlite3.Error as error:
                heartbeat = self.controller.heartbeats.get(self.identity)
                if (
                    not is_busy(error)
                    or heartbeat is None
                    or heartbeat.stopped.is_set()
                    or heartbeat.lease_until is None
                    or self.store.clock() >= heartbeat.lease_until
                ):
                    raise
                time.sleep(0.05)

    def _answers(self) -> None:
        assert self.channel is not None
        channel = self.channel
        if not self.controller.validate_ticket(self.plan.spec):
            if self._renew_ticket(self.plan.spec):
                return  # Await bot reverification, keep native input unclaimed.
            raise BindingError("native ticket is missing, closed or invalid")
        try:
            answers = self._database(lambda: self.resolver.call(channel, op="answers"))[
                "answers"
            ]
        except BindingError:
            return  # WAITING is not native input authorization.
        for request, answer in answers:
            try:
                if not self.controller.validate_ticket(
                    self.plan.spec
                ) or not self.controller.validate_config(self.plan.spec):
                    raise BindingError(
                        "native answer ticket/head/config no longer valid"
                    )
                if request not in self.native_requests:
                    raise BindingError(
                        "native request route unavailable; reconcile without resend"
                    )
                self.adapter.answer(self.native_requests[request], answer)
            except Exception:
                self.resolver.call(
                    self.channel,
                    op="answer_receipt",
                    request_id=request,
                    delivered=False,
                )
                raise
            self.resolver.call(
                self.channel, op="answer_receipt", request_id=request, delivered=True
            )

    def run(
        self,
        *,
        timeout: float | None = None,
        recover_identity: NativeIdentity | None = None,
    ) -> str | None:
        started = time.monotonic()
        completion = None
        self.delivery.start()
        try:
            if recover_identity is None:
                self.controller.start(self.plan)
            else:
                self.controller.recover(recover_identity)
            assert (
                self.channel is not None
                and self.identity is not None
                and self.turn is not None
            )
            channel = self.channel
            while timeout is None or time.monotonic() - started < timeout:
                self._dispatch()
                self._answers()
                frame = self.adapter.poll(0.1)
                if frame is None:
                    continue
                if frame.kind in ("transport_error", "identity_mismatch"):
                    raise BindingError("native control transport failed")
                event = frame.event
                if event is None or (
                    event.kind is Kind.UNKNOWN and event.usage.value is None
                ):
                    continue
                if not frame.qualified or event.turn_id != self.turn:
                    raise BindingError("native event lacks exact turn correlation")
                event = replace(
                    event,
                    result=redact(event.result).text
                    if event.result is not None
                    else None,
                    payload=redacted_payload(dict(event.payload))
                    if event.payload is not None
                    else None,
                )
                if (
                    event.kind in (Kind.QUESTION, Kind.APPROVAL)
                    and event.request_id
                    and frame.request_id is not None
                ):
                    if str(frame.request_id) != event.request_id:
                        raise BindingError("native request correlation changed")
                    self.native_requests[event.request_id] = frame.request_id
                    temporary = self.request_map.with_suffix(".pending")
                    with os.fdopen(
                        os.open(
                            temporary,
                            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                            0o600,
                        ),
                        "w",
                    ) as stream:
                        json.dump(self.native_requests, stream)
                        stream.flush()
                        os.fsync(stream.fileno())
                    os.replace(temporary, self.request_map)
                self.capture.append(event)
                if self.identity.provider.value == "codex":
                    key = self._database(
                        lambda: codex_sessions.bound_event(
                            self.resolver, self.channel, self.identity, event
                        )
                    )
                else:
                    key = self._database(lambda: self.resolver.event(channel, event))
                self._dispatch()
                if key and event.kind is Kind.RESULT and event.completed:
                    completion = key
                    return completion
            raise TimeoutError("native runtime observation deadline expired")
        except Exception as error:
            if self.identity is not None and self.turn is not None:
                try:
                    self.store.controller_failure(
                        self.plan.spec, self.turn, type(error).__name__
                    )
                    self._dispatch()
                except (OSError, ValueError, RuntimeError, sqlite3.Error):
                    pass  # Never fabricate a completion if authority/storage failed.
            raise
        finally:
            try:
                try:
                    self.delivery.flush()
                finally:
                    self.delivery.stop()
            finally:
                try:
                    self.capture.close()
                finally:
                    try:
                        self.controller.stop(preserve_completed=completion is not None)
                    finally:
                        process = getattr(self.adapter, "process", None)
                        if process is not None:
                            process.close()


def close_owned_rex(spec: RunSpec) -> bool:
    """Host-side cleanup, invoked outside the run pane after wrapper exit."""
    import reap_blocks

    if reap_blocks.window_of(spec.rex_session, spec.rex_block) != spec.rex_window:
        return False
    return reap_blocks.settle(
        f"{spec.rex_block} {spec.run_id}",
        lambda: reap_blocks.Verdict(True, reap_blocks.Reason.WORK_DONE),
        lambda: reap_blocks.Verdict(True, reap_blocks.Reason.WORK_DONE),
        ("block", "close", "-s", spec.rex_session, spec.rex_block),
        spec.rex_session,
        False,
        spec.rex_block,
    )


def discard_owned_record(spec: RunSpec) -> None:
    import run_records

    records = [r for r in run_records.load_records() if r.block_id == spec.rex_block]
    if (
        len(records) == 1
        and records[0].run_id == spec.run_id
        and records[0].generation == spec.generation
    ):
        run_records.record_path(spec.rex_block).unlink(missing_ok=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--request", required=True, type=Path)
    parser.add_argument("--provider", required=True, choices=("claude", "codex"))
    parser.add_argument(
        "--cleanup",
        action="store_true",
        help="host-side owned cleanup after runner exit",
    )
    parser.add_argument(
        "--guard-profile",
        required=True,
        choices=[
            p.value
            for p in guard_profiles.Profile
            if p is not guard_profiles.Profile.LEGACY
        ],
    )
    args = parser.parse_args(argv)
    launch_lock = None
    if not args.cleanup:
        try:
            launch_lock = claim_launch(args.request)
        except OSError:
            print("native-runner stopped: launch ownership unavailable")
            return 1
        if launch_lock == -1:
            print("native-runner stopped: launch is already owned")
            return 1
    try:
        if not args.cleanup:
            guard_profiles.require_launch(args.provider, args.guard_profile)
            # Rex can start this pane before the launcher has attached the
            # allocated block to the registry. Wait for that handoff, then take
            # exclusive ownership before reading the plan or opening a provider.
            if launch_lock is None:
                ownership_deadline = time.monotonic() + 10
                while launch_lock is None and time.monotonic() < ownership_deadline:
                    time.sleep(0.05)
                    launch_lock = claim_launch(args.request)
                    if launch_lock == -1:
                        launch_lock = None
                        raise BindingError("native launch is already owned")
            if launch_lock is None:
                raise BindingError("native launch lacks registered Rex ownership")
        # Rex allocates the pane before the immutable plan can name it. The
        # process holds here; no native process or model starts during bootstrap.
        deadline = time.monotonic() + 10
        while (
            not args.cleanup
            and not args.request.exists()
            and time.monotonic() < deadline
        ):
            time.sleep(0.05)
        if args.cleanup and not args.request.exists():
            config = ResolverConfig.load()
            plan = registered_request(args.request, config)
            if plan is None:
                raise BindingError("unknown immutable cleanup reference")
            profile = runtime_policy.resolve(
                plan.spec.mode, provider=plan.spec.provider.value, tier=plan.spec.tier
            ).admission_profile
        else:
            plan, profile = read_request(args.request)
        if plan.spec.provider.value != args.provider or profile != args.guard_profile:
            raise BindingError("launcher and immutable request disagree")
        if args.cleanup:
            config = ResolverConfig.load()
            identity_path = (
                Path(plan.spec.artifact_roots[0])
                / f"{plan.spec.run_id}-native-binding.json"
            )
            if not identity_path.exists():
                closed = ControllerStore(config.registry).cleanup_bootstrap(
                    plan.spec, close=close_owned_rex
                )
                if closed:
                    discard_owned_record(plan.spec)
                return 0 if closed else 1
            identity = NativeIdentity(**json.loads(private_read(identity_path)))
            closed = ControllerStore(config.registry).cleanup(
                identity, close=close_owned_rex
            )
            if closed:
                discard_owned_record(plan.spec)
            return 0 if closed else 1
        if not validate_ticket(plan.spec) or not validate_config(plan.spec):
            raise BindingError("launch ticket/head/config changed")
        selected = runtime_policy.resolve(
            plan.spec.mode, provider=args.provider, tier=plan.spec.tier
        )
        if selected.admission_profile != profile:
            raise BindingError("native profile does not match requested mode")
        from native_providers import CodexAppServerAdapter, ClaudePrintAdapter

        brief = private_read(Path(plan.spec.brief_ref)).decode()
        adapter = (
            CodexAppServerAdapter if args.provider == "codex" else ClaudePrintAdapter
        )(prompt=brief)
        runtime = NativeRuntime(plan, adapter, ResolverClient(ResolverConfig.load()))
        runtime.run()
        return 0
    except guard_profiles.AdmissionRefused as error:
        if launch_lock is not None:
            try:
                reject_early_launch(args, "native route refused before release")
            except (OSError, ValueError, RuntimeError, sqlite3.Error):
                pass
        print(f"native-runner refused: {error}")
        return ticket_guard.Refusal.UNSUPPORTED_PROFILE
    except (OSError, ValueError, RuntimeError, TimeoutError, sqlite3.Error):
        if launch_lock is not None:
            try:
                reject_early_launch(args, "runner preflight/bootstrap failed")
            except (OSError, ValueError, RuntimeError, sqlite3.Error):
                pass
        print(
            "native-runner stopped: native binding, transport or configuration failure"
        )
        return 1
    finally:
        if launch_lock is not None:
            os.close(launch_lock)


if __name__ == "__main__":
    raise SystemExit(main())
