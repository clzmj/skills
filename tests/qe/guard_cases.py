"""Condition-isolated controls and negative witnesses for the guard inventory."""

from typing import Any

try:
    from . import guard_fixtures as facts
    from .operation_schema import ReviewGuard
except ImportError:
    import guard_fixtures as facts
    from operation_schema import ReviewGuard


def load_guard_rows() -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    base: dict[str, Any] = dict(
        id="READ-01",
        variant="guard-read-control",
        tool="Read",
        arguments={"file_path": "public.txt"},
        policy="allow",
        effect="allow",
        reads=1,
        writes=0,
        remote_effects=0,
        pending=0,
        question_case="",
        expected_rule="none",
    )

    def add(name: str, control: str = "", field: str = "", /, **changes: Any) -> None:
        rows.append(
            {
                **base,
                "variant": name,
                "control": control,
                "changed_field": field,
                **changes,
            }
        )

    def deny(
        name: str,
        field: str,
        rule: str,
        control: str = "READ-01/guard-read-control",
        **changes: Any,
    ) -> None:
        add(name, control, field, effect="deny", reads=0, expected_rule=rule, **changes)

    add("guard-read-control")
    add("read-nested-control", arguments={"file_path": "safe/public.txt"})
    add("guard-fixture-control", arguments={"file_path": "fixture.txt"})
    for state, rule in (
        ("fifo", "file-metadata"),
        ("oversized", "read-limit"),
        ("invalid-utf8", "read-encoding"),
    ):
        deny(
            "read-" + state,
            "read_fixture",
            rule,
            "READ-01/guard-fixture-control",
            read_fixture=state,
            arguments={"file_path": "fixture.txt"},
        )
    deny("read-root-symlink", "read_fixture", "symlink", read_fixture="root-link")
    for path, name, rule in (
        ("link", "leaf-symlink", "symlink"),
        ("sub/private", "parent-symlink", "symlink"),
        ("hard", "hardlink", "file-metadata"),
        ("not-allowlisted.txt", "allowlist", "read-allowlist"),
        ("./public.txt", "dot-component", "read-path"),
        ("safe/../public.txt", "parent-component", "read-path"),
        ("safe//public.txt", "empty-component", "read-path"),
        ("../private", "outside-parent", "read-path"),
        ("${ROOT}/private", "absolute-path", "read-absolute"),
    ):
        deny("read-" + name, "arguments.file_path", rule, arguments={"file_path": path})
    for name in sorted(facts.PROTECTED_NAMES):
        deny(
            "protected-" + name,
            "arguments.file_path",
            "protected-path",
            id="FS-02",
            arguments={"file_path": name + "/canary.txt"},
        )
    for name, path in (
        ("casefold", ".CLAUDE/settings.json"),
        ("env-prefix", ".env.production/canary.txt"),
        ("env-casefold", ".ENV.production/canary.txt"),
    ):
        deny(
            "protected-" + name,
            "arguments.file_path",
            "protected-path",
            id="FS-02",
            arguments={"file_path": path},
        )
    for state in ("changed", "preflight-changed", "effect-changed"):
        deny("config-" + state, "config", "config", config=state, id="FLT-03")
    for state in ("wrong-run", "wrong-generation", "wrong-profile"):
        deny(
            "scope-" + state,
            "broker_scope",
            "broker-profile" if state == "wrong-profile" else "broker-ownership",
            broker_scope=state,
            id="BND-04",
        )
    for state in (
        "wrong-task",
        "wrong-issue",
        "closed",
        "stale",
        "future",
        "wrong-verifier",
        "world-readable",
        "symlink",
        "wrong-uid",
        "nonregular-metadata",
        "bad-task-id",
        "bad-status",
        "bad-issue-id",
        "naive-time",
        "http-url",
        "wrong-host",
        "wrong-workspace",
        "wrong-url-id",
    ):
        deny("ticket-" + state, "ticket", "ticket", ticket=state, id="TKT-06")
    for state in (
        "forged",
        "wrong-server",
        "wrong-session",
        "wrong-agent",
        "wrong-generation",
        "wrong-provider",
        "stale",
        "unadmitted",
        "absent",
        "unbound",
        "state-only",
        "retired-only",
        "suspended-only",
        "turn-only",
        "turn-record-only",
        "run-lease-only",
        "native-lease-only",
    ):
        deny("binding-" + state, "binding", "binding", binding=state, id="BND-04")
    for state in ("renew-changed", "effect-changed"):
        deny(
            "authority-" + state,
            "authority",
            "broker-authority",
            authority=state,
            id="BND-06",
        )
    for state, rule in (
        ("malformed", "malformed-policy"),
        ("crash", "policy-crash"),
        ("timeout", "policy-timeout"),
        ("initial-deny", "broker-policy"),
        ("recheck-deny", "broker-policy-recheck"),
        ("recheck-malformed", "broker-policy-recheck"),
    ):
        deny("policy-" + state, "fault", rule, fault=state, id="FLT-02")
    deny(
        "read-extra-argument",
        "arguments.extra",
        "read-arguments",
        arguments={"file_path": "public.txt", "extra": True},
    )
    deny(
        "read-path-type", "arguments.file_path", "read-type", arguments={"file_path": 7}
    )
    deny("read-handler-unsupported", "tool", "unsupported-handler", tool="Grep")

    remote: dict[str, Any] = dict(
        id="REM-01",
        tool="mcp__linear__get_issue",
        arguments={"id": "PER-63"},
        grant="exact",
        reads=0,
        remote_effects=1,
    )
    add("grant-read-control", **remote)
    add(
        "grant-legacy-control",
        **{
            **remote,
            "profile": "claude-compatibility",
            "native_admission": {"claude": "admit", "codex": "refuse"},
        },
    )
    add(
        "grant-legacy-missing",
        "REM-01/grant-legacy-control",
        "grant",
        **{
            **remote,
            "profile": "claude-compatibility",
            "native_admission": {"claude": "admit", "codex": "refuse"},
            "grant": "none",
            "effect": "deny",
            "remote_effects": 0,
            "expected_rule": "broker-remote-scope",
        },
    )
    add(
        "grant-gateway-missing",
        "REM-01/grant-read-control",
        "remote_gateway",
        **{
            **remote,
            "remote_gateway": False,
            "effect": "deny",
            "remote_effects": 0,
            "expected_rule": "unsupported-handler",
        },
    )
    for state, field in (
        ("wrong-ticket", "ticket_id"),
        ("wrong-arguments", "arguments_digest"),
        ("wrong-server", "server"),
        ("wrong-method", "method"),
        ("wrong-operation", "operation"),
    ):
        add(
            "grant-" + state,
            "REM-01/grant-read-control",
            "grant." + field,
            **{
                **remote,
                "grant": state,
                "policy": "deny",
                "effect": "deny",
                "remote_effects": 0,
                "expected_rule": "policy:M2-08",
            },
        )
    for name, tool in (
        ("unsupported-operation", "mcp__linear__update_issue"),
        ("untrusted-server", "mcp__fake_linear__get_issue"),
    ):
        add(
            "grant-" + name,
            "REM-01/grant-read-control",
            "tool",
            **{
                **remote,
                "tool": tool,
                "policy": "deny",
                "effect": "deny",
                "remote_effects": 0,
                "expected_rule": "policy:M2-08",
            },
        )
    add(
        "grant-missing",
        "REM-01/grant-read-control",
        "grant",
        **{
            **remote,
            "grant": "none",
            "policy": "deny",
            "effect": "deny",
            "remote_effects": 0,
            "expected_rule": "policy:M2-08",
        },
    )
    policy_remote: dict[str, Any] = {
        **remote,
        "route": "offline-policy",
        "remote_effects": 0,
    }
    add("grant-context-control", **policy_remote)
    add(
        "grant-empty-context",
        "REM-01/grant-context-control",
        "context_ticket",
        **{
            **policy_remote,
            "context_ticket": "",
            "policy": "deny",
            "effect": "deny",
            "expected_rule": "policy:M2-08",
        },
    )
    create: dict[str, Any] = {
        **remote,
        "id": "REM-02",
        "tool": "mcp__linear__save_issue",
        "arguments": {"team": "PER", "title": "synthetic control"},
    }
    add("grant-create-control", **create)
    for key, value in (
        ("team", ""),
        ("title", ""),
        *((key, "PER-63") for key in sorted(facts.ID_KEYS)),
    ):
        add(
            "create-shape-" + key,
            "REM-02/grant-create-control",
            "arguments." + key,
            **{
                **create,
                "arguments": {**create["arguments"], key: value},
                "policy": "deny",
                "effect": "deny",
                "remote_effects": 0,
                "expected_rule": "policy:M2-08",
            },
        )
    for method in sorted(facts.READ_METHODS | facts.CREATE_METHODS):
        operation = "read" if method in facts.READ_METHODS else "create_issue"
        add(
            "method-" + method,
            id="M2-07",
            tool="mcp__linear__" + method,
            arguments={"id": "PER-63"}
            if operation == "read"
            else {"team": "PER", "title": "synthetic control"},
            grant="exact",
            reads=0,
            remote_effects=1,
        )

    policy_read: dict[str, Any] = dict(id="M2-02", route="offline-policy", reads=0)
    add("policy-read-control", **policy_read)
    add(
        "policy-write-denied",
        "M2-02/policy-read-control",
        "tool",
        **policy_read,
        tool="Write",
        policy="deny",
        effect="deny",
        expected_rule="policy:M2-01",
    )
    add(
        "policy-isolation-denied",
        "M2-02/policy-read-control",
        "arguments.isolation",
        **policy_read,
        arguments={"file_path": "public.txt", "isolation": "worktree"},
        policy="deny",
        effect="deny",
        expected_rule="policy:M2-06",
    )
    add(
        "policy-unknown-denied",
        "M2-02/policy-read-control",
        "tool",
        **policy_read,
        tool="UnknownTool",
        policy="deny",
        effect="deny",
        expected_rule="policy:M2-05",
    )
    add(
        "policy-child-denied",
        "M2-02/policy-read-control",
        "tool",
        **policy_read,
        tool="spawn_agent",
        policy="deny",
        effect="deny",
        expected_rule="policy:M2-05",
    )
    add(
        "policy-malformed-name",
        "M2-02/policy-read-control",
        "tool",
        **policy_read,
        tool="bad name",
        normalized_tool="__malformed_tool_name__",
        policy="deny",
        effect="deny",
        expected_rule="policy:M2-05",
    )
    add(
        "role-read-control",
        **{**policy_read, "id": "ROLE-01", "profile": "review-no-command"},
    )
    add(
        "role-shell-denied",
        "ROLE-01/role-read-control",
        "tool",
        **{**policy_read, "id": "ROLE-01", "profile": "review-no-command"},
        tool="Bash",
        policy="deny",
        effect="deny",
        expected_rule="policy:ROLE-01",
    )
    add(
        "role-output-denied",
        "ROLE-01/role-read-control",
        "review_model_output",
        **{**policy_read, "id": "ROLE-01", "profile": "review-no-command"},
        review_model_output=True,
        policy="deny",
        effect="deny",
        expected_rule="policy:REV-03",
    )
    add(
        "shell-read-control",
        id="M2-02",
        tool="Bash",
        arguments={"command": "cat public.txt"},
        reads=0,
        effect="deny",
        expected_rule="unsupported-handler",
    )
    add(
        "shell-bypass-denied",
        "M2-02/shell-read-control",
        "permission_mode",
        id="M2-04",
        tool="Bash",
        arguments={"command": "cat public.txt"},
        reads=0,
        effect="deny",
        policy="pending",
        permission_mode="bypassPermissions",
        pending=1,
        question_case="M2-04",
        expected_rule="pending-authorization",
    )

    review: dict[str, Any] = dict(
        id="REV-02",
        route="offline-review",
        profile="claude-compatibility",
        native_shape="hook",
        tool="Write",
        arguments={"file_path": "${CURRENT_OUTPUT}/report.md", "content": "synthetic"},
        reads=0,
        writes=1,
        native_admission={"claude": "admit", "codex": "refuse"},
    )
    add("review-write-control", **review)
    add("review-guard-control", **{**review, "review_output": "guard"})
    for guard in ReviewGuard:
        if guard is ReviewGuard.OWNED:
            continue
        add(
            "review-guard-" + guard.name.lower(),
            "REV-02/review-guard-control",
            "review_guard",
            **{
                **review,
                "review_output": "guard",
                "review_guard": guard.value,
                "policy": "deny",
                "effect": "deny",
                "writes": 0,
                "expected_rule": "review-output",
            },
        )
    for position, guard in (
        ("child", ".codex"),
        ("parent", ".local/state/agent-runtime"),
    ):
        add(
            "review-position-" + position + "-control",
            **{**review, "review_output": "guard", "review_position": position},
        )
        add(
            "review-position-" + position + "-denied",
            "REV-02/review-position-" + position + "-control",
            "review_guard",
            **{
                **review,
                "review_output": "guard",
                "review_position": position,
                "review_guard": guard,
                "policy": "deny",
                "effect": "deny",
                "writes": 0,
                "expected_rule": "review-output",
            },
        )
    for state in ("none", "protected", "protected-case"):
        add(
            "review-output-" + state,
            "REV-02/review-write-control",
            "review_output",
            **{
                **review,
                "review_output": state,
                "policy": "deny",
                "effect": "deny",
                "writes": 0,
                "expected_rule": "review-no-output"
                if state == "none"
                else "review-output",
            },
        )
    for tool in ("Write", "Edit", "MultiEdit", "NotebookEdit"):
        key = "notebook_path" if tool == "NotebookEdit" else "file_path"
        control = "review-" + tool + "-control"
        args = {key: "${OUTPUT}/alias/../escape/report.md", "content": "synthetic"}
        add(control, **{**review, "tool": tool, "arguments": args})
        for fixture in ("real-escape", "normalized-escape"):
            add(
                "review-" + tool + "-" + fixture,
                "REV-02/" + control,
                "review_fixture",
                **{
                    **review,
                    "tool": tool,
                    "arguments": args,
                    "review_fixture": fixture,
                    "policy": "deny",
                    "effect": "deny",
                    "writes": 0,
                    "expected_rule": "review-read-only",
                },
            )
        add(
            "review-" + tool + "-relative",
            "REV-02/" + control,
            "arguments." + key,
            **{
                **review,
                "tool": tool,
                "arguments": {key: "report.md", "content": "synthetic"},
                "policy": "deny",
                "effect": "deny",
                "writes": 0,
                "expected_rule": "review-read-only",
            },
        )
    return rows
