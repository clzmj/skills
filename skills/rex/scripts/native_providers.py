#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Offline-testable stdio adapters for Codex app-server and Claude Code.

These codecs make no claim that native effects are held or that a route is
qualified. In particular Codex returns its authoritative turn ID only after
`turn/start` has been dispatched. Frames seen before that response are retained
as unqualified evidence, and policy must refuse activation until an independent
host-side qualification exists.
"""

from __future__ import annotations

import json
import os
import queue
import shutil
import subprocess
import threading
import time
import uuid
from collections import deque
from dataclasses import dataclass, replace
from typing import Any, Mapping, Sequence, cast

from guard_binding import NativeIdentity
from provider_events import Event, Kind, parse_event, usage_evidence
from run_controller import LaunchPlan

MAX_FRAME = 1_048_576
MAX_STDERR = 65_536


def object_mapping(value: object) -> Mapping[str, Any]:
    """Narrow JSON object values to string-keyed mappings."""
    if isinstance(value, Mapping) and all(isinstance(key, str) for key in value):
        return cast(Mapping[str, Any], value)
    return {}


class NativeAdapterError(RuntimeError):
    """The native process or protocol cannot safely continue."""


@dataclass(frozen=True, slots=True)
class NativeFrame:
    """One observed native frame and its adapter-side correlation evidence."""

    kind: str
    event: Event | None
    raw: Mapping[str, Any] | str
    native_turn_id: str | None = None
    request_id: str | int | None = None
    qualified: bool = False
    observed_before_correlation: bool = False


def subscription_environment(source: Mapping[str, str] | None = None) -> dict[str, str]:
    """Preserve login/session discovery while dropping common API credentials."""
    inherited = {
        "PATH",
        "HOME",
        "USER",
        "LOGNAME",
        "LANG",
        "LC_ALL",
        "LC_CTYPE",
        "TERM",
        "TMPDIR",
        "XDG_CONFIG_HOME",
        "CODEX_HOME",
        "CLAUDE_CONFIG_DIR",
    }
    # The production path never forwards arbitrary parent credentials, bot
    # authority or SSH/container sockets. An explicit mapping is controller
    # test/integration input, still subject to the API-auth exclusions below.
    result = (
        {k: v for k, v in os.environ.items() if k in inherited}
        if source is None
        else dict(source)
    )
    denied = (
        "OPENAI_API_KEY",
        "ANTHROPIC_API_KEY",
        "CLAUDE_CODE_OAUTH_TOKEN",
        "CODEX_API_KEY",
        "AWS_ACCESS_KEY_ID",
        "AWS_SECRET_ACCESS_KEY",
        "AWS_SESSION_TOKEN",
        "GOOGLE_APPLICATION_CREDENTIALS",
        "ANTHROPIC_BEDROCK_BASE_URL",
        "CLAUDE_CODE_USE_BEDROCK",
        "CLAUDE_CODE_USE_VERTEX",
        "CLAUDE_CODE_USE_FOUNDRY",
    )
    for key in denied:
        result.pop(key, None)
    for key in tuple(result):
        provider_variable = key.startswith(
            ("ANTHROPIC_", "OPENAI_", "CLAUDE_", "CODEX_")
        )
        credential_named = any(part in key for part in ("_TOKEN", "_KEY", "CREDENTIAL"))
        if (
            provider_variable
            and credential_named
            and key not in ("OPENAI_ORG_ID", "OPENAI_PROJECT_ID")
        ):
            result.pop(key, None)
    return result


class StdioProcess:
    """Line framed JSON subprocess with bounded stderr and no shell."""

    def __init__(self, argv: Sequence[str], *, cwd: str, env: Mapping[str, str]):
        if (
            not argv
            or not isinstance(argv[0], str)
            or not argv[0]
            or any(not isinstance(part, str) for part in argv)
        ):
            raise ValueError("native command must be a nonempty argv")
        self.argv = list(argv)
        self.process = subprocess.Popen(
            self.argv,
            cwd=cwd,
            env=dict(env),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            bufsize=0,
        )
        self.frames: queue.Queue[tuple[str, object]] = queue.Queue(maxsize=128)
        self.stderr_tail: deque[bytes] = deque()
        self.stderr_size = 0
        self.write_lock = threading.Lock()
        self.closed = False
        self._stdout_thread = threading.Thread(target=self._read_stdout, daemon=True)
        self._stderr_thread = threading.Thread(target=self._read_stderr, daemon=True)
        self._stdout_thread.start()
        self._stderr_thread.start()

    def _put(self, item: tuple[str, object]) -> None:
        while not self.closed:
            try:
                self.frames.put(item, timeout=0.1)
                return
            except queue.Full:
                continue  # Bounded backpressure, not process termination.

    def _read_stdout(self) -> None:
        assert self.process.stdout
        while not self.closed:
            line = self.process.stdout.readline(MAX_FRAME + 2)
            if not line:
                self._put(("exit", self.process.poll()))
                return
            if len(line) > MAX_FRAME or not line.endswith(b"\n"):
                self._put(("error", "native frame exceeds size limit"))
                return
            try:
                value = json.loads(line)
            except (UnicodeDecodeError, json.JSONDecodeError):
                self._put(("error", "invalid JSON frame from native process"))
                return
            if not isinstance(value, dict):
                self._put(("error", "native JSON frame is not an object"))
                return
            self._put(("frame", value))

    def _read_stderr(self) -> None:
        assert self.process.stderr
        while chunk := self.process.stderr.read(4096):
            self.stderr_tail.append(chunk)
            self.stderr_size += len(chunk)
            while self.stderr_size > MAX_STDERR and self.stderr_tail:
                removed = self.stderr_tail.popleft()
                self.stderr_size -= len(removed)

    def send(self, value: Mapping[str, Any]) -> None:
        if self.closed or self.process.poll() is not None:
            raise NativeAdapterError("native process is not alive")
        data = (json.dumps(value, separators=(",", ":")) + "\n").encode()
        with self.write_lock:
            assert self.process.stdin
            try:
                self.process.stdin.write(data)
                self.process.stdin.flush()
            except (BrokenPipeError, OSError) as exc:
                raise NativeAdapterError("native process input closed") from exc

    def read(self, timeout: float | None = None) -> tuple[str, dict[str, Any]] | None:
        try:
            kind, value = self.frames.get(timeout=timeout)
        except queue.Empty:
            if self.process.poll() is not None:
                raise NativeAdapterError(
                    f"native process exited ({self.process.returncode})"
                )
            return None
        if kind == "error":
            raise NativeAdapterError(str(value))
        if kind == "exit":
            raise NativeAdapterError(f"native process exited ({value})")
        if not isinstance(value, dict) or not all(
            isinstance(key, str) for key in value
        ):
            raise NativeAdapterError("native JSON frame is not an object")
        return kind, cast(dict[str, Any], value)

    def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        if self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait()
        for stream in (self.process.stdin, self.process.stdout, self.process.stderr):
            if stream:
                stream.close()


class NativeAdapter:
    provider = ""

    def __init__(
        self,
        *,
        executable: str | None = None,
        env: Mapping[str, str] | None = None,
        prompt: str | None = None,
    ):
        self.executable = executable or self.provider
        self.env_source = env
        self.prompt = prompt
        self.process: StdioProcess | None = None
        self.plan: LaunchPlan | None = None
        self.identity: NativeIdentity | None = None
        self._pending: dict[str, str] = {}
        self._events: queue.Queue[NativeFrame] = queue.Queue(maxsize=128)
        self._request_seq = 0
        self._thread_id: str | None = None
        self._server_id: str | None = None
        self._client_build: str | None = None
        self._server_build: str | None = None
        self.effective_model: str | None = None
        self._early: list[Mapping[str, Any]] = []
        self._released = False
        self._session_confirmed = False
        self._rpc_waiter: threading.Event | None = None
        self._outputs_by_native_turn: dict[str, str] = {}
        self._native_requests: dict[str | int, Mapping[str, Any]] = {}
        self._native_request_lock = threading.Lock()

    @property
    def client_build(self) -> str | None:
        return self._client_build

    @property
    def server_build(self) -> str | None:
        return self._server_build

    def _start(self, argv: Sequence[str], plan: LaunchPlan) -> None:
        self._connection_id(plan)
        self.plan = plan
        self.process = StdioProcess(
            argv, cwd=plan.spec.worktree, env=subscription_environment(self.env_source)
        )

    @staticmethod
    def _connection_id(plan: LaunchPlan) -> str:
        connection_id = plan.server_connection
        if not isinstance(connection_id, str) or not connection_id:
            raise NativeAdapterError("controller must supply a connection ID")
        return connection_id

    def _rpc(self, method: str, params: Mapping[str, Any]) -> Mapping[str, Any]:
        assert self.process
        self._request_seq += 1
        ident = f"rex-{self._request_seq}"
        self.process.send(
            {"jsonrpc": "2.0", "id": ident, "method": method, "params": dict(params)}
        )
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            item = self.process.read(max(0, deadline - time.monotonic()))
            if item is None:
                continue
            _, frame = item
            if frame.get("id") == ident:
                if "error" in frame:
                    raise NativeAdapterError(
                        f"{method} returned a native protocol error"
                    )
                result = frame.get("result")
                if not isinstance(result, dict):
                    raise NativeAdapterError(f"{method} returned no object result")
                return object_mapping(result)
            self._early.append(frame)
        raise NativeAdapterError(f"timeout waiting for {method}")

    def open_idle(self, plan: LaunchPlan) -> NativeIdentity:
        raise NotImplementedError

    def reserve_turn(self, identity: NativeIdentity) -> str:
        self._check_identity(identity)
        if self._pending:
            raise NativeAdapterError("only one serialized turn may be reserved")
        token = str(uuid.uuid4())
        self._pending[token] = "reserved"
        self._released = False
        return token

    def release_turn(self, identity: NativeIdentity, turn_id: str) -> None:
        self._check_identity(identity)
        if self._pending.get(turn_id) != "reserved":
            raise NativeAdapterError("turn is not reserved")
        self._pending[turn_id] = "released"
        self._released = True
        self._release_native(turn_id)

    def _release_native(self, turn_id: str) -> None:
        raise NotImplementedError

    def _check_identity(self, identity: NativeIdentity) -> None:
        if self.identity != identity or not self.process:
            raise NativeAdapterError("native identity is not this live process")
        if self.process.process.poll() is not None:
            raise NativeAdapterError("native process is not alive")

    def poll(self, timeout: float | None = None) -> NativeFrame | None:
        if self.process is None:
            raise NativeAdapterError("native process has not been opened")
        try:
            return self._events.get_nowait()
        except queue.Empty:
            pass
        waiter = self._rpc_waiter
        if waiter is not None and not waiter.is_set():
            try:
                return self._events.get(timeout=timeout)
            except queue.Empty:
                if not waiter.is_set():
                    return None
        item = self.process.read(timeout)
        if item is None:
            return None
        _, raw = item
        return self._frame(raw)

    def _frame(self, raw: Mapping[str, Any]) -> NativeFrame:
        event = parse_event(
            raw, self.provider, route="exec" if self.provider == "claude" else "daemon"
        )
        turn = event.turn_id
        request = event.request_id
        qualified = bool(turn and self._released and turn in self._pending)
        return NativeFrame(
            "event" if event.kind != Kind.UNKNOWN else "native",
            event,
            raw,
            turn,
            request,
            qualified,
        )

    def answer(self, request_id: str | int, response: Mapping[str, Any]) -> None:
        if request_id is None or request_id == "" or not self.process:
            raise NativeAdapterError("answer requires a live native request")
        self._answer_native(request_id, response)

    def _register_native_request(
        self, request_id: str | int | None, raw: Mapping[str, Any]
    ) -> None:
        if request_id is None:
            raise NativeAdapterError("native control request has no request ID")
        with self._native_request_lock:
            if request_id in self._native_requests:
                raise NativeAdapterError("native request ID is already pending")
            self._native_requests[request_id] = dict(raw)

    def _prepare_native_reply(
        self, request_id: str | int, response: Mapping[str, Any]
    ) -> Mapping[str, Any]:
        with self._native_request_lock:
            raw = self._native_requests.get(request_id)
            if raw is None:
                raise NativeAdapterError("native request is not pending")
            from native_answers import prepare_reply

            reply = prepare_reply(self.provider, raw, response)
            del self._native_requests[request_id]
            return reply

    def _answer_native(
        self, request_id: str | int, response: Mapping[str, Any]
    ) -> None:
        raise NativeAdapterError("native answer transport is unavailable")

    def halt(self, identity: NativeIdentity) -> None:
        if self.identity != identity or not self.process:
            raise NativeAdapterError("native identity is not this process")
        self.process.close()

    def abort_bootstrap(self) -> None:
        if self.process is not None:
            self.process.close()

    def reconnect(self, identity: NativeIdentity) -> NativeIdentity:
        self._check_identity(identity)
        return identity


class CodexAppServerAdapter(NativeAdapter):
    provider = "codex"

    def __init__(
        self,
        *,
        transport: str | None = None,
        executable: str | None = None,
        env: Mapping[str, str] | None = None,
        prompt: str | None = None,
    ):
        super().__init__(executable=executable, env=env, prompt=prompt)
        if transport not in (None, "stdio", "daemon-proxy"):
            raise ValueError("Codex transport must be stdio or daemon-proxy")
        self.transport = transport

    def open_idle(self, plan: LaunchPlan) -> NativeIdentity:
        binary = shutil.which(self.executable) or self.executable
        self._client_build = None
        try:
            version = subprocess.run(
                [binary, "--version"],
                capture_output=True,
                text=True,
                timeout=5,
                env=subscription_environment(self.env_source),
                check=False,
                stdin=subprocess.DEVNULL,
            )
            self._client_build = (version.stdout.strip() or version.stderr.strip())[
                :256
            ] or None
        except (OSError, subprocess.SubprocessError):
            pass
        transport = self.transport or (
            "daemon-proxy" if plan.route == "codex-daemon-proxy" else "stdio"
        )
        self.transport = transport
        argv = [binary, "app-server"]
        if transport == "daemon-proxy":
            daemon = subprocess.run(
                [binary, "app-server", "daemon", "version"],
                capture_output=True,
                text=True,
                timeout=5,
                env=subscription_environment(self.env_source),
                check=False,
            )
            try:
                daemon_info = json.loads(daemon.stdout)
            except json.JSONDecodeError as exc:
                raise NativeAdapterError(
                    "Codex daemon version output was not JSON"
                ) from exc
            if (
                daemon.returncode
                or not isinstance(daemon_info, dict)
                or daemon_info.get("status") != "running"
                or not isinstance(daemon_info.get("socketPath"), str)
                or not daemon_info["socketPath"]
            ):
                raise NativeAdapterError("Codex app-server daemon is not available")
            socket_path = daemon_info["socketPath"]
            observed_version = daemon_info.get("appServerVersion")
            self._server_build = (
                observed_version if isinstance(observed_version, str) else None
            )
            argv += ["proxy", "--sock", socket_path]
        else:
            argv += ["--stdio", "--forced-login-method", "chatgpt"]
        argv += ["--disable", "multi_agent", "--disable", "multi_agent_v2"]
        if transport == "daemon-proxy":
            from native_websocket import WebSocketStdioProcess

            self._connection_id(plan)
            self.plan = plan
            self.process = WebSocketStdioProcess(
                argv,
                cwd=plan.spec.worktree,
                env=subscription_environment(self.env_source),
            )
        else:
            self._start(argv, plan)
        assert self.process
        result = self._rpc(
            "initialize",
            {
                "clientInfo": {
                    "name": "rex-controller",
                    "version": self._client_build or "unknown",
                }
            },
        )
        if transport != "daemon-proxy":
            self._server_build = None
        info = result.get("serverInfo")
        if isinstance(info, Mapping):
            name, version = info.get("name"), info.get("version")
            if isinstance(name, str) and isinstance(version, str):
                self._server_build = f"{name} {version}"
        self.process.send({"jsonrpc": "2.0", "method": "initialized", "params": {}})
        account = self._rpc("account/read", {"refreshToken": False}).get("account")
        if not isinstance(account, Mapping) or account.get("type") != "chatgpt":
            self.process.close()
            raise NativeAdapterError(
                "native Codex account is not a verified subscription login"
            )
        spec = plan.spec
        if spec.model_request:
            cursor = None
            available = False
            for _ in range(10):
                catalog = self._rpc("model/list", {"limit": 100, "cursor": cursor})
                data = catalog.get("data")
                if not isinstance(data, list):
                    raise NativeAdapterError("serving model catalog is unavailable")
                for item in data:
                    if (
                        not isinstance(item, Mapping)
                        or item.get("model") != spec.model_request
                    ):
                        continue
                    efforts = item.get("supportedReasoningEfforts")
                    available = isinstance(efforts, list) and any(
                        isinstance(e, Mapping)
                        and e.get("reasoningEffort") == spec.model_effort
                        for e in efforts
                    )
                cursor = catalog.get("nextCursor")
                if available or not cursor:
                    break
            if not available:
                raise NativeAdapterError(
                    "requested model/effort unavailable on selected serving catalog"
                )
        params: dict[str, Any] = {
            "cwd": spec.worktree,
            "approvalPolicy": "never",
            "sandbox": "read-only",
            "multiAgentMode": "explicitRequestOnly",
        }
        if spec.model_request:
            params["model"] = spec.model_request
        thread = self._rpc("thread/start", params)
        if (
            isinstance(thread.get("model"), str)
            and thread["model"] != spec.model_request
        ):
            raise NativeAdapterError("native thread silently changed requested model")
        thread_obj = thread.get("thread")
        thread_id = thread_obj.get("id") if isinstance(thread_obj, Mapping) else None
        thread_id = thread_id or thread.get("threadId")
        if not isinstance(thread_id, str) or not thread_id:
            raise NativeAdapterError("thread/start returned no threadId")
        self._thread_id = thread_id
        self._server_id = f"unverified:codex-transport:{uuid.uuid4()}"
        self.identity = NativeIdentity(
            spec.provider,
            self._server_id,
            self._connection_id(plan),
            thread_id,
            "",
            spec.generation,
        )
        for raw in self._early:
            self._events.put(NativeFrame("native", None, raw, None, None, False))
        self._early.clear()
        return self.identity

    def _release_native(self, turn_id: str) -> None:
        assert self.process and self._thread_id and self.plan
        if not self.prompt:
            raise NativeAdapterError(
                "turn prompt must come from trusted controller input"
            )
        spec = self.plan.spec
        if spec.model_effort.lower() == "ultra":
            raise NativeAdapterError("ultra effort can activate multi-agent behavior")
        params: dict[str, Any] = {
            "threadId": self._thread_id,
            "input": [{"type": "text", "text": self.prompt}],
            "cwd": spec.worktree,
            "approvalPolicy": "never",
            "sandboxPolicy": {"type": "readOnly", "networkAccess": False},
            "multiAgentMode": "explicitRequestOnly",
        }
        if spec.model_request:
            params["model"] = spec.model_request
        if spec.model_effort:
            params["effort"] = spec.model_effort
        self._request_seq += 1
        ident = f"rex-{self._request_seq}"
        waiter = threading.Event()
        self._rpc_waiter = waiter
        self._pending[turn_id] = "released-pending"
        self.process.send(
            {"jsonrpc": "2.0", "id": ident, "method": "turn/start", "params": params}
        )

        def correlate() -> None:
            assert self.process
            pending_frames: list[NativeFrame] = []
            try:
                while True:
                    item = self.process.read()
                    if item is None:
                        continue
                    _, raw = item
                    if raw.get("id") == ident:
                        if "error" in raw:
                            self._events.put(
                                NativeFrame(
                                    "transport_error",
                                    None,
                                    raw,
                                    request_id=ident,
                                    qualified=False,
                                )
                            )
                            return
                        result = raw.get("result")
                        turn_obj = (
                            result.get("turn") if isinstance(result, Mapping) else None
                        )
                        native_turn = (
                            turn_obj.get("id")
                            if isinstance(turn_obj, Mapping)
                            else None
                        )
                        native_turn = native_turn or (
                            result.get("turnId")
                            if isinstance(result, Mapping)
                            else None
                        )
                        if not isinstance(native_turn, str) or not native_turn:
                            self._events.put(
                                NativeFrame(
                                    "transport_error",
                                    None,
                                    raw,
                                    request_id=ident,
                                    qualified=False,
                                )
                            )
                            return
                        self._pending[turn_id] = f"released:{native_turn}"
                        for frame in pending_frames:
                            matched = frame.native_turn_id == native_turn
                            event = frame.event
                            if matched and event is not None:
                                event = replace(event, turn_id=turn_id)
                            self._events.put(
                                NativeFrame(
                                    frame.kind,
                                    event,
                                    frame.raw,
                                    frame.native_turn_id,
                                    frame.request_id,
                                    matched,
                                    True,
                                )
                            )
                        return
                    frame = self._frame(raw)
                    if frame.kind == "control_request":
                        self._events.put(frame)
                    else:
                        pending_frames.append(frame)
            except NativeAdapterError as exc:
                self._events.put(
                    NativeFrame(
                        "transport_error",
                        None,
                        str(exc),
                        request_id=ident,
                        qualified=False,
                    )
                )
            finally:
                waiter.set()

        threading.Thread(
            target=correlate, name="rex-codex-turn-correlator", daemon=True
        ).start()

    def _frame(self, raw: Mapping[str, Any]) -> NativeFrame:
        method = raw.get("method")
        params = object_mapping(raw.get("params"))
        native_turn = (
            params.get("turnId") if isinstance(params.get("turnId"), str) else None
        )
        params_thread = params.get("threadId")
        thread_mismatch = bool(
            self._thread_id
            and isinstance(params_thread, str)
            and params_thread != self._thread_id
        )
        if thread_mismatch:
            native_turn = None
        if method == "turn/started":
            event = Event(Kind.UNKNOWN, native_turn, payload=dict(params))
            return self._correlated_frame(raw, event, native_turn)
        if method == "error":
            return self._correlated_frame(
                raw,
                Event(
                    Kind.UNKNOWN,
                    native_turn,
                    usage=usage_evidence(params),
                    payload=dict(params),
                ),
                native_turn,
            )
        if method == "turn/completed":
            turn = object_mapping(params.get("turn"))
            if not thread_mismatch:
                native_turn = (
                    turn.get("id") if isinstance(turn.get("id"), str) else native_turn
                )
            status = turn.get("status")
            output = (
                self._outputs_by_native_turn.get(native_turn) if native_turn else None
            )
            items = turn.get("items")
            if isinstance(items, list):
                output = next(
                    (
                        item.get("text")
                        for item in reversed(items)
                        if isinstance(item, Mapping)
                        and item.get("type") == "agentMessage"
                        and item.get("phase") == "final_answer"
                        and isinstance(item.get("text"), str)
                    ),
                    output,
                )
            if native_turn and isinstance(output, str):
                self._outputs_by_native_turn[native_turn] = output
            success = (
                True
                if status == "completed"
                else (False if status in ("failed", "interrupted") else None)
            )
            event = Event(
                Kind.RESULT,
                native_turn,
                result=output,
                usage=usage_evidence({"error": turn.get("error")}),
                completed=True,
                success=success,
                payload=dict(params),
            )
            return self._correlated_frame(raw, event, native_turn)
        if method == "item/agentMessage/delta":
            event = Event(
                Kind.UNKNOWN,
                native_turn,
                result=params.get("delta")
                if isinstance(params.get("delta"), str)
                else None,
                payload=dict(params),
            )
            return self._correlated_frame(raw, event, native_turn)
        if method == "item/completed":
            item = object_mapping(params.get("item"))
            result = item.get("text") if item.get("type") == "agentMessage" else None
            final = item.get("phase") == "final_answer" and isinstance(result, str)
            if final and native_turn:
                self._outputs_by_native_turn[native_turn] = result
            event = Event(
                Kind.RESULT if final else Kind.UNKNOWN,
                native_turn,
                result=result if final else None,
                completed=False,
                payload=dict(params),
            )
            return self._correlated_frame(raw, event, native_turn)
        request_id = raw.get("id") if isinstance(raw.get("id"), (str, int)) else None
        if method == "item/tool/requestUserInput":
            self._register_native_request(request_id, raw)
            event = Event(
                Kind.QUESTION,
                native_turn,
                request_id=str(request_id) if request_id is not None else None,
                payload=dict(params),
                phase="request",
            )
            matched = self._matches_turn(native_turn)
            token = self._controller_token(native_turn)
            if token is not None:
                event = replace(event, turn_id=token)
            return NativeFrame(
                "control_request",
                event,
                raw,
                native_turn,
                request_id,
                matched,
                not matched,
            )
        if isinstance(method, str) and (
            method.endswith("requestApproval") or method.endswith("requestPermissions")
        ):
            self._register_native_request(request_id, raw)
            event = Event(
                Kind.APPROVAL,
                native_turn,
                request_id=str(request_id) if request_id is not None else None,
                payload=dict(params),
                phase="request",
            )
            matched = self._matches_turn(native_turn)
            token = self._controller_token(native_turn)
            if token is not None:
                event = replace(event, turn_id=token)
            return NativeFrame(
                "control_request",
                event,
                raw,
                native_turn,
                request_id,
                matched,
                not matched,
            )
        normalized = dict(raw)
        payload = raw.get("payload")
        if isinstance(payload, Mapping):
            for key in ("turn_id", "request_id", "event_id"):
                if key not in normalized and isinstance(payload.get(key), str):
                    normalized[key] = payload[key]
        event = parse_event(normalized, "codex", route="daemon")
        native_turn = event.turn_id
        return self._correlated_frame(raw, event, native_turn)

    def _matches_turn(self, native_turn: str | None) -> bool:
        return self._controller_token(native_turn) is not None

    def _controller_token(self, native_turn: str | None) -> str | None:
        if native_turn is None:
            return None
        return next(
            (
                key
                for key, value in self._pending.items()
                if value == f"released:{native_turn}"
            ),
            None,
        )

    def _correlated_frame(
        self, raw: Mapping[str, Any], event: Event, native_turn: str | None
    ) -> NativeFrame:
        token = self._controller_token(native_turn)
        if token is not None:
            event = replace(event, turn_id=token)
        return NativeFrame(
            "event" if event.kind != Kind.UNKNOWN else "native",
            event,
            raw,
            native_turn,
            event.request_id,
            self._matches_turn(native_turn),
        )

    def _answer_native(
        self, request_id: str | int, response: Mapping[str, Any]
    ) -> None:
        assert self.process
        native_reply = self._prepare_native_reply(request_id, response)
        self.process.send(
            {"jsonrpc": "2.0", "id": request_id, "result": dict(native_reply)}
        )


class ClaudePrintAdapter(NativeAdapter):
    provider = "claude"

    def open_idle(self, plan: LaunchPlan) -> NativeIdentity:
        binary = shutil.which(self.executable) or self.executable
        version = subprocess.run(
            [binary, "--version"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
            stdin=subprocess.DEVNULL,
            env=subscription_environment(self.env_source),
        )
        self._client_build = (
            version.stdout.strip()[:256]
            if version.returncode == 0 and version.stdout.strip()
            else None
        )
        auth = subprocess.run(
            [binary, "auth", "status", "--json"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
            env=subscription_environment(self.env_source),
            stdin=subprocess.DEVNULL,
        )
        try:
            status = json.loads(auth.stdout)
        except ValueError:
            status = None
        if (
            auth.returncode
            or not isinstance(status, dict)
            or status.get("loggedIn") is not True
            or status.get("authMethod") != "claude.ai"
        ):
            raise NativeAdapterError(
                "native Claude account is not a verified subscription login"
            )
        session_id = str(uuid.uuid4())
        argv = [
            binary,
            "--print",
            "--input-format",
            "stream-json",
            "--output-format",
            "stream-json",
            "--session-id",
            session_id,
            "--verbose",
            "--restricted",
            "--tools",
            "Read,Glob,Grep,AskUserQuestion",
            "--strict-mcp-config",
            "--mcp-config",
            '{"mcpServers":{}}',
            "--setting-sources",
            "",
            "--permission-mode",
            "manual",
            "--permission-prompts",
            "host",
            "--settings",
            '{"forceLoginMethod":"claudeai"}',
        ]
        if plan.spec.model_request:
            argv += ["--model", plan.spec.model_request]
        if plan.spec.model_effort:
            argv += ["--effort", plan.spec.model_effort]
        self._start(argv, plan)
        self._server_id = f"unverified:claude-transport:{uuid.uuid4()}"
        self.identity = NativeIdentity(
            plan.spec.provider,
            self._server_id,
            self._connection_id(plan),
            session_id,
            "",
            plan.spec.generation,
        )
        return self.identity

    def _release_native(self, turn_id: str) -> None:
        assert self.process and self.plan
        if not self.prompt:
            raise NativeAdapterError(
                "turn prompt must come from trusted controller input"
            )
        self.process.send(
            {
                "type": "user",
                "message": {"role": "user", "content": self.prompt},
                "session_id": self.identity.session_id if self.identity else "",
            }
        )

    def _frame(self, raw: Mapping[str, Any]) -> NativeFrame:
        event = parse_event(raw, "claude", route="exec")
        message = object_mapping(raw.get("message"))
        observed_model = raw.get("model", message.get("model"))
        if isinstance(observed_model, str) and observed_model:
            self.effective_model = observed_model
        raw_session = raw.get("session_id")
        if (
            isinstance(raw_session, str)
            and self.identity
            and raw_session != self.identity.session_id
        ):
            request_id = (
                raw.get("request_id")
                if isinstance(raw.get("request_id"), (str, int))
                else None
            )
            return NativeFrame("identity_mismatch", None, raw, None, request_id, False)
        owned = bool(self.identity and raw_session == self.identity.session_id)
        if owned and raw.get("type") == "system" and raw.get("subtype") == "init":
            self._session_confirmed = True
        if (
            raw_session is None
            and raw.get("type") == "control_request"
            and self._session_confirmed
        ):
            owned = True  # Actual SDK control frames may omit session_id.
        token = (
            next(iter(self._pending), None)
            if owned and self._released and len(self._pending) == 1
            else None
        )
        native_turn = event.turn_id
        request_id = (
            raw.get("request_id")
            if isinstance(raw.get("request_id"), (str, int))
            else event.request_id
        )
        kind = (
            "control_request"
            if raw.get("type") == "control_request"
            else ("event" if event.kind != Kind.UNKNOWN else "native")
        )
        if kind == "control_request":
            self._register_native_request(request_id, raw)
            request = object_mapping(raw.get("request"))
            question = request.get("tool_name") == "AskUserQuestion"
            event = Event(
                Kind.QUESTION if question else Kind.APPROVAL,
                token,
                request_id=str(request_id) if request_id is not None else None,
                payload=request.get("input")
                if isinstance(request.get("input"), Mapping)
                else dict(request),
                phase="request",
            )
        elif token is not None:
            event = replace(event, turn_id=token)
        return NativeFrame(kind, event, raw, native_turn, request_id, token is not None)

    def _answer_native(
        self, request_id: str | int, response: Mapping[str, Any]
    ) -> None:
        assert self.process
        native_reply = self._prepare_native_reply(request_id, response)
        self.process.send(
            {
                "type": "control_response",
                "response": {
                    "subtype": "success",
                    "request_id": request_id,
                    "response": dict(native_reply),
                },
            }
        )
