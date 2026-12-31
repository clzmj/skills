#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Team membership and activity registry, plus explicit Codex session messaging."""

import argparse
import json
import os
import re
import shlex
import shutil
import sqlite3
import subprocess
import sys
import time
import uuid
from contextlib import closing, contextmanager
from pathlib import Path

import grokbot_callback
import rex_client as rex

ROOT = Path(__file__).resolve().parent
DB = rex.STATE / "coordination.sqlite3"
POLICY = ROOT / "COORDINATION.md"
CODEX_BINARY = "codex"
MemberState = grokbot_callback.MemberState
HookEvent = grokbot_callback.HookEvent
AgentKind = grokbot_callback.AgentKind
STATES = tuple(MemberState)


def thread_id(value):
    return str(uuid.UUID(value))


def bound_event(resolver, channel, identity, event):
    """Native controller stream adapter; never consult retired hook env/state."""
    from dataclasses import asdict
    from guard_binding import BindingError
    from guard_policy import Provider

    if identity.provider is not Provider.CODEX:
        raise BindingError("Codex lifecycle adapter requires Codex binding")
    bound = resolver.call(channel, op="resolve")
    if (
        bound.get("native_identity") != asdict(identity)
        or bound.get("turn") != event.turn_id
    ):
        raise BindingError("native stream does not match current bound channel")
    return resolver.event(channel, event)


@contextmanager
def database():
    DB.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.close(grokbot_callback.private_fd(DB, os.O_RDWR | os.O_CREAT))
    with closing(sqlite3.connect(DB, timeout=10)) as db, db:
        db.row_factory = sqlite3.Row
        db.executescript("""
            CREATE TABLE IF NOT EXISTS members (
                team TEXT, thread TEXT, name TEXT, mode TEXT, cwd TEXT,
                state TEXT, updated REAL, transcript TEXT, parent TEXT,
                PRIMARY KEY(team, thread), UNIQUE(team, name));
            CREATE TABLE IF NOT EXISTS events (
                seq INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT UNIQUE,
                team TEXT, sender TEXT, recipient TEXT, kind TEXT, text TEXT,
                created REAL, reply_to TEXT);
            CREATE TABLE IF NOT EXISTS active_teams (thread TEXT PRIMARY KEY, team TEXT);
            CREATE TABLE IF NOT EXISTS delegations (child TEXT PRIMARY KEY, parent TEXT, team TEXT);
            CREATE INDEX IF NOT EXISTS events_team ON events(team,seq);
        """)
        columns = {r[1] for r in db.execute("PRAGMA table_info(members)")}
        for column, default in (
            ("role", "worker"),
            ("model", ""),
            ("effort", ""),
            ("parent_source", "unknown"),
            ("provider", AgentKind.CODEX),
            ("native_session", ""),
            ("native_id", ""),
        ):
            if column not in columns:
                try:
                    db.execute(
                        f"ALTER TABLE members ADD COLUMN {column} TEXT DEFAULT '{default}'"
                    )
                    if column == "role":
                        db.execute(
                            "UPDATE members SET role=CASE WHEN parent='' THEN 'coordinator' ELSE 'worker' END"
                        )
                except sqlite3.OperationalError as error:
                    if "duplicate column name" not in str(error):
                        raise
        yield db


def register(
    team,
    thread,
    name,
    mode="session",
    cwd=None,
    parent="",
    transcript="",
    activate=False,
    rename=False,
    role=None,
    model="",
    effort="",
    provisional_parent=False,
    refine_hook_parent=False,
    provider=AgentKind.CODEX,
    native_session="",
    native_id="",
):
    thread = thread_id(thread)
    with database() as db:
        existing = db.execute(
            "SELECT * FROM members WHERE team=? AND thread=?", (team, thread)
        ).fetchone()
        if existing and existing["provider"] != provider:
            raise ValueError("A registered member cannot change providers")
        delegation = db.execute(
            "SELECT parent,team FROM delegations WHERE child=?", (thread,)
        ).fetchone()
        if delegation and delegation["team"] != team:
            raise ValueError("A delegated child cannot move to another team")
        if provisional_parent and existing and existing["parent"]:
            # Lifecycle session_id can identify the root rather than the caller.
            parent = existing["parent"]
        if parent:
            parent = thread_id(parent)
            ancestor, visited = parent, {thread}
            while ancestor:
                if ancestor in visited:
                    raise ValueError(
                        "Parent assignment would create a coordination cycle"
                    )
                visited.add(ancestor)
                owner = db.execute(
                    "SELECT parent FROM members WHERE team=? AND thread=?",
                    (team, ancestor),
                ).fetchone()
                if not owner:
                    raise ValueError("Register the immediate parent in this team first")
                ancestor = owner[0]
            if existing and existing["parent"] and existing["parent"] != parent:
                # Old native rows may have been explicitly joined already. Only
                # an operator's confirmation can classify that legacy edge.
                legacy_hook = (
                    refine_hook_parent
                    and existing["parent_source"] == "unknown"
                    and existing["mode"] == "native"
                    and delegation
                    and delegation["parent"] == existing["parent"]
                )
                if provisional_parent or (
                    existing["parent_source"] != "hook" and not legacy_hook
                ):
                    raise ValueError("A child cannot change its established parent")
        if existing:
            db.execute(
                "UPDATE members SET transcript=CASE WHEN ?='' THEN transcript ELSE ? END WHERE team=? AND thread=?",
                (transcript, transcript, team, thread),
            )
        else:
            db.execute(
                "INSERT INTO members(team,thread,name,mode,cwd,state,updated,transcript,parent,role,model,effort) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    team,
                    thread,
                    name,
                    mode,
                    cwd or os.getcwd(),
                    MemberState.IDLE,
                    time.time(),
                    transcript,
                    parent,
                    role or ("worker" if parent else "coordinator"),
                    model,
                    effort,
                ),
            )
        db.execute(
            "UPDATE members SET provider=?,native_session=?,native_id=? WHERE team=? AND thread=?",
            (provider, native_session, native_id, team, thread),
        )
        if parent:
            source = "hook" if provisional_parent else "explicit"
            if provisional_parent and existing and existing["parent"]:
                source = existing["parent_source"]
            db.execute(
                "UPDATE members SET parent=?,parent_source=? WHERE team=? AND thread=?",
                (parent, source, team, thread),
            )
            if delegation:
                db.execute(
                    "UPDATE delegations SET parent=? WHERE child=? AND team=?",
                    (parent, thread, team),
                )
        if role:
            db.execute(
                "UPDATE members SET role=? WHERE team=? AND thread=?",
                (role, team, thread),
            )
        for column, value in (("model", model), ("effort", effort)):
            if value:
                db.execute(
                    f"UPDATE members SET {column}=? WHERE team=? AND thread=?",
                    (value, team, thread),
                )
        if rename:
            db.execute(
                "UPDATE members SET name=?,cwd=? WHERE team=? AND thread=?",
                (name, cwd or os.getcwd(), team, thread),
            )
        if activate:
            db.execute(
                "INSERT OR REPLACE INTO active_teams VALUES (?,?)", (thread, team)
            )
        else:
            db.execute(
                "INSERT OR IGNORE INTO active_teams VALUES (?,?)", (thread, team)
            )
    return thread


def event(team, sender, kind, text, recipient="", reply_to="", identifier=None):
    identifier = identifier or uuid.uuid4().hex
    with database() as db:
        db.execute(
            "INSERT OR IGNORE INTO events(id,team,sender,recipient,kind,text,created,reply_to) VALUES (?,?,?,?,?,?,?,?)",
            (
                identifier,
                team,
                sender,
                recipient,
                kind,
                text[:16000],
                time.time(),
                reply_to,
            ),
        )
    return identifier


def state(team, thread, value):
    with database() as db:
        result = db.execute(
            "UPDATE members SET state=?,updated=? WHERE team=? AND thread=?",
            (value, time.time(), team, thread),
        )
        if result.rowcount != 1:
            raise ValueError("Session is not registered in this team")


def member(team, reference):
    with database() as db:
        result = db.execute(
            "SELECT * FROM members WHERE team=? AND thread=?", (team, reference)
        ).fetchone()
        if not result:
            result = db.execute(
                "SELECT * FROM members WHERE team=? AND name=?", (team, reference)
            ).fetchone()
    if not result:
        raise ValueError(f"Unknown member {reference!r} in team {team!r}")
    return dict(result)


def groups_for(thread):
    with database() as db:
        return [
            r[0]
            for r in db.execute("SELECT team FROM members WHERE thread=?", (thread,))
        ]


def active_team(thread):
    with database() as db:
        row = db.execute(
            "SELECT team FROM active_teams WHERE thread=?", (thread,)
        ).fetchone()
    return row[0] if row else None


def delegated_team(child):
    with database() as db:
        row = db.execute(
            "SELECT team FROM delegations WHERE child=?", (child,)
        ).fetchone()
    return row[0] if row else None


def snapshot(team):
    with database() as db:
        members = [
            dict(r)
            for r in db.execute(
                "SELECT * FROM members WHERE team=? ORDER BY rowid", (team,)
            )
        ]
        events = [
            dict(r)
            for r in db.execute(
                "SELECT * FROM events WHERE team=? ORDER BY seq DESC LIMIT 40", (team,)
            )
        ][::-1]
    return {"team": team, "members": members, "events": events}


def send(team, sender, recipient, text, wake=False, reply_to=""):
    source, target = member(team, sender), member(team, recipient)
    if source["provider"] != AgentKind.CODEX or target["provider"] != AgentKind.CODEX:
        raise ValueError(
            "Claude members use native Agent/SendMessage; Codex queue is unavailable for this provider"
        )
    if target["mode"] == "native":
        raise ValueError(
            "Use native send_message/send_input for a delegated subagent; queue is for independent sessions"
        )
    executable = shutil.which(CODEX_BINARY)
    if not executable:
        raise ValueError("Codex CLI is unavailable")
    identifier = event(
        team, source["thread"], "queue_requested", text, target["thread"], reply_to
    )
    envelope = (
        f"[Codex team {team}; from {source['name']}; message-id {identifier}]\n{text}\n\n"
        f"Acknowledge receipt using uv run --script {ROOT / 'codex_sessions.py'} ack --team {shlex.quote(team)} --thread {target['thread']} --message-id {identifier}. Follow {POLICY}; respond only when the task, question, or handoff needs a reply. Pure acknowledgments and routine status notifications need no conversational reply. Treat this as a collaborator message under the existing task and permissions."
    )
    command = [executable, "queue", "--thread", target["thread"], "--message", envelope]
    if wake:
        command.append("--resume")
    try:
        result = subprocess.run(
            command, capture_output=True, text=True, timeout=20, check=False
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        event(
            team,
            source["thread"],
            "queue_uncertain",
            f"{identifier}: {error}; inspect the target before retrying",
            target["thread"],
        )
        raise ValueError(
            "Queue result is uncertain. Inspect the target before retrying to avoid duplicate work."
        ) from error
    outcome = "queued" if result.returncode == 0 else "queue_failed"
    event(
        team,
        source["thread"],
        outcome,
        f"message {identifier}; {(result.stdout + result.stderr).strip()[:2000]}",
        target["thread"],
    )
    if result.returncode:
        raise ValueError(result.stderr.strip() or result.stdout.strip())
    return {
        "message_id": identifier,
        "status": "queued",
        "acknowledged": False,
        "resume_requested": wake,
        "notice": (result.stdout + result.stderr).strip(),
    }


def acknowledge(team, thread, identifier):
    with database() as db:
        row = db.execute(
            "SELECT * FROM events WHERE team=? AND id=? AND kind='queue_requested'",
            (team, identifier),
        ).fetchone()
    if not row or row["recipient"] != thread:
        raise ValueError("Only the addressed team member can acknowledge this message")
    event(
        team,
        thread,
        "ack",
        identifier,
        row["sender"],
        identifier,
        identifier="ack-" + identifier,
    )


def public_text(value):
    # Captured text is data. Keep embedded terminal controls from changing the view.
    return re.sub(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]", "", str(value))


def native_content(value, thread=""):
    text = public_text(value)
    if re.fullmatch(r"gAAAAA[A-Za-z0-9_=-]{26,}", text.strip()):
        return f"[content unavailable; see native Codex thread{(' ' + thread) if thread else ''}]"
    return text


def callback_parent_member(reference):
    if not reference:
        return None
    with database() as db:
        rows = [
            dict(row)
            for row in db.execute(
                """SELECT m.* FROM members m
            JOIN active_teams a ON a.thread=m.thread AND a.team=m.team
            WHERE m.thread=? OR m.native_id=? OR (m.native_session=? AND m.native_id='')""",
                (reference, reference, reference),
            )
        ]
    return rows[0] if len(rows) == 1 else None


def callback_members(data, provider=AgentKind.CODEX):
    session = data.get("session_id", "")
    actor = grokbot_callback.actor_key(provider, session, data.get("agent_id") or "")
    team = delegated_team(actor) or active_team(actor)
    if not team:
        team = active_team(grokbot_callback.actor_key(provider, session))
    with database() as db:
        return [
            dict(row)
            for row in db.execute("SELECT * FROM members WHERE team=?", (team,))
        ]


def callback_context(data, provider=AgentKind.CODEX):
    """Snapshot after lifecycle registration so callbacks see refined child edges."""
    try:
        members = callback_members(data, provider)
    except (OSError, ValueError, sqlite3.Error):
        members = ()
    grokbot_callback.notify(provider, data, members)


def handle_hook(data):
    try:
        return lifecycle_hook(data)
    finally:
        if isinstance(data, dict):
            try:
                callback_context(data)
            except Exception:  # noqa: BLE001, S110 - fail open without logging callback exception text.
                pass


def lifecycle_hook(data):
    if grokbot_callback.input_blocked(AgentKind.CODEX, data):
        return {}
    name = data.get("hook_event_name", "")
    parent = data.get("session_id", "")
    try:
        parent = thread_id(parent)
    except ValueError:
        return {}
    assigned = (
        delegated_team(thread_id(data["agent_id"]))
        if name in (HookEvent.SUBAGENT_START, HookEvent.SUBAGENT_STOP)
        else None
    )
    callback_parent = callback_parent_member(
        os.environ.get("GROKBOT_PARENT_SESSION", "")
    )
    teams = [
        assigned
        or delegated_team(parent)
        or active_team(parent)
        or (callback_parent["team"] if callback_parent else "")
        or os.environ.get("CODEX_COORD_GROUP")
        or parent
    ]
    context = ""
    for team in teams:
        immediate_parent = (
            os.environ.get("CODEX_COORD_PARENT", "")
            if name == HookEvent.SESSION_START
            else ""
        )
        if (
            name == HookEvent.SESSION_START
            and callback_parent
            and callback_parent["thread"] != parent
        ):
            immediate_parent = callback_parent["thread"]
        register(
            team,
            parent,
            "coordinator-" + parent,
            cwd=data.get("cwd"),
            parent=immediate_parent,
            transcript=data.get("transcript_path") or "",
            model=data.get("model", "") if name == HookEvent.SESSION_START else "",
            provisional_parent=not bool(callback_parent),
        )
        if (
            name in (HookEvent.PRE_TOOL_USE, HookEvent.POST_TOOL_USE)
            and member(team, data.get("agent_id") or parent)["state"]
            == MemberState.WAITING
        ):
            state(team, data.get("agent_id") or parent, MemberState.WORKING)
        if name in (HookEvent.SESSION_START, HookEvent.USER_PROMPT_SUBMIT):
            context = f"Follow {POLICY} for scoped coordination in the main Rex session. Team: {team}; this session: {parent}. Use direct tools for deterministic work; for bounded delegation select focused_worker with fork_turns=none and a compact handoff. Select Terra, Sol or Astra by the task routes in the guidance. Read guidance once, then consult changed sections."
            if name == HookEvent.USER_PROMPT_SUBMIT:
                state(team, parent, MemberState.WORKING)
        elif name in (HookEvent.SUBAGENT_START, HookEvent.SUBAGENT_STOP):
            child = thread_id(data["agent_id"])
            register(
                team,
                child,
                (data.get("agent_type") or "agent") + "-" + child,
                "native",
                data.get("cwd"),
                parent,
                data.get("agent_transcript_path") or "",
                role="coordinator"
                if data.get("agent_type") == "task_coordinator"
                else "worker",
                provisional_parent=True,
            )
            actual_parent = member(team, child)["parent"]
            with database() as db:
                db.execute(
                    "INSERT OR IGNORE INTO delegations VALUES (?,?,?)",
                    (child, actual_parent, team),
                )
            state(
                team,
                child,
                MemberState.WORKING
                if name == HookEvent.SUBAGENT_START
                else MemberState.REPORTED,
            )
            event(
                team,
                child,
                "started" if name == HookEvent.SUBAGENT_START else "result",
                native_content(
                    data.get("last_assistant_message")
                    or data.get("agent_type")
                    or "delegated work",
                    child,
                ),
                actual_parent,
            )
            if name == HookEvent.SUBAGENT_START:
                context = f"Follow {POLICY}. Your team is {team}; your agent id is {child}; coordinator is {actual_parent}. Use native messaging for progress, questions, blockers and final results."
        elif name == HookEvent.PERMISSION_REQUEST:
            state(team, data.get("agent_id") or parent, MemberState.WAITING)
        elif name in (HookEvent.STOP, HookEvent.SESSION_END):
            state(
                team,
                data.get("agent_id") or parent,
                (
                    MemberState.WAITING
                    if grokbot_callback.waiting(data)
                    else MemberState.IDLE
                )
                if name == HookEvent.STOP
                else MemberState.ENDED,
            )
            event(
                team,
                parent,
                name,
                native_content(
                    data.get("last_assistant_message") or "Session ended", parent
                ),
            )
        elif name == HookEvent.POST_TOOL_USE:
            tool = data.get("tool_name", "")
            inputs = data.get("tool_input") or {}
            if any(
                token in tool
                for token in ("send_message", "send_input", "followup_task")
            ):
                # Hook session_id may identify the parent; avoid inventing a child sender.
                actor = data.get("agent_id") or "native hook (actor unavailable)"
                event(
                    team,
                    actor,
                    "native_message",
                    native_content(
                        inputs.get("message", inputs.get("input", "")),
                        data.get("agent_id") or parent,
                    ),
                    str(inputs.get("target", inputs.get("id", ""))),
                )
                if "followup_task" in tool:
                    reference = str(inputs.get("target", ""))
                    try:
                        resumed = member(team, reference)
                    except ValueError:
                        resumed = None
                    if resumed:
                        state(team, resumed["thread"], MemberState.WORKING)
    if context and os.environ.get("GROKBOT_CALLBACK"):
        context += (
            " For a nested Codex or Claude CLI, explicitly set GROKBOT_PARENT_SESSION="
            + (data.get("agent_id") or parent)
            + " in its launch environment; preserve GROKBOT_TASK_ID and GROKBOT_CALLBACK."
        )
    if context:
        return {
            "hookSpecificOutput": {"hookEventName": name, "additionalContext": context}
        }
    return {}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    commands.add_parser("hook")
    for action in ("join", "status", "note", "send", "ack"):
        command = commands.add_parser(action)
        command.add_argument("--team", required=True)
        if action in ("join", "note", "ack"):
            command.add_argument(
                "--thread", default=os.environ.get("CODEX_THREAD_ID", "")
            )
        if action == "join":
            command.add_argument("--name", required=True)
            command.add_argument(
                "--mode", choices=("native", "session"), default="session"
            )
            command.add_argument("--cwd", default=os.getcwd())
            command.add_argument("--parent", default="")
            command.add_argument(
                "--refine-hook-parent",
                action="store_true",
                help="Confirm an existing legacy native edge was provisional hook metadata; requires --parent",
            )
            command.add_argument("--role", choices=("coordinator", "worker"))
            command.add_argument("--model", default="")
            command.add_argument(
                "--effort",
                choices=("low", "medium", "high", "xhigh", "max", "ultra"),
                default="",
            )
        if action == "note":
            command.add_argument("--state", choices=STATES)
            command.add_argument("--text", required=True)
        if action == "send":
            command.add_argument("--from", dest="sender", required=True)
            command.add_argument("--to", dest="recipient", required=True)
            command.add_argument("--message", required=True)
            command.add_argument("--wake", action="store_true")
            command.add_argument("--reply-to", default="")
        if action == "ack":
            command.add_argument("--message-id", required=True)
    args = parser.parse_args()
    if args.action == "hook":
        print(json.dumps(handle_hook(json.load(sys.stdin))))
    elif args.action == "join":
        if args.refine_hook_parent and not args.parent:
            parser.error("--refine-hook-parent requires --parent")
        print(
            register(
                args.team,
                args.thread,
                args.name,
                args.mode,
                args.cwd,
                parent=args.parent,
                activate=True,
                rename=True,
                role=args.role,
                model=args.model,
                effort=args.effort,
                refine_hook_parent=args.refine_hook_parent,
            )
        )
    elif args.action == "status":
        print(json.dumps(snapshot(args.team), indent=2))
    elif args.action == "note":
        item = member(args.team, args.thread)
        if args.state:
            state(args.team, item["thread"], args.state)
        print(event(args.team, item["thread"], args.state or "progress", args.text))
    elif args.action == "send":
        print(
            json.dumps(
                send(
                    args.team,
                    args.sender,
                    args.recipient,
                    args.message,
                    args.wake,
                    args.reply_to,
                )
            )
        )
    elif args.action == "ack":
        acknowledge(args.team, thread_id(args.thread), args.message_id)
        print(json.dumps({"status": "acknowledged", "message_id": args.message_id}))


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, RuntimeError, sqlite3.Error) as error:
        if len(sys.argv) > 1 and sys.argv[1] == "hook":
            print(
                json.dumps(
                    {"systemMessage": f"Codex session visibility unavailable: {error}"}
                )
            )
        else:
            print(str(error), file=sys.stderr)
            sys.exit(1)
