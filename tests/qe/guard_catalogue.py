"""Source-level completeness anchors for the effect authorization checks.

This is independent of the mutation factories. Adding/removing a refusal
predicate or a grant comparison requires an explicit catalog decision.
"""

import ast
import inspect
import textwrap
import json
from pathlib import Path

import guard_broker
import guard_policy
import guard_binding
import ticket_guard
import run_sandbox

SURFACE_PATH = Path(__file__).with_name("guard_inventory_surface.json")
SURFACE_GROUPS = {
    "policy.": (guard_policy.evaluate,),
    "remote-": (
        guard_policy.matching_remote_grants,
        guard_policy._linear_method,
        guard_policy._remote_operation,
        ticket_guard.creates_issue,
    ),
    "review.": (
        ticket_guard.review_refusal,
        ticket_guard.unsafe_write_root,
        ticket_guard._written_path,
        ticket_guard._is_inside,
        ticket_guard.overlaps,
        ticket_guard._folded,
    ),
    "compose.": (
        ticket_guard._without_redirects,
        ticket_guard.shell_commands,
        ticket_guard._compose_projects,
        ticket_guard._quoted_commands,
        ticket_guard._sudo_keeps,
        ticket_guard._drops_environment,
        ticket_guard._segments,
        ticket_guard._compose_start,
        ticket_guard._declares,
        ticket_guard._overrides,
        ticket_guard.leaves_compose_project,
    ),
    "binding.": (
        guard_binding.BindingRegistry._lookup,
        guard_binding.BindingRegistry.resolve,
        guard_binding.BindingRegistry.renew,
        guard_binding.BindingRegistry.guarded_effect,
    ),
    "ticket.": (
        ticket_guard.load,
        ticket_guard.issue_id,
        ticket_guard.read_private,
        guard_broker.validate_ticket,
    ),
    "broker.": (
        guard_broker.GuardBroker.call,
        guard_broker._parts,
        guard_broker.read_approved,
    ),
    "write.": (
        ticket_guard.write_roots,
        ticket_guard.root_refusal,
        ticket_guard.is_protected,
        ticket_guard._changes_protected,
        ticket_guard.is_review,
        ticket_guard._written_path,
        ticket_guard._is_inside,
    ),
    "sandbox.": (
        run_sandbox._run_settings,
        run_sandbox.settings,
        run_sandbox.find_imports,
        run_sandbox._import_target,
        run_sandbox.write_integrity_spec,
        run_sandbox.pending_restore,
        run_sandbox.restore_protected,
        run_sandbox._quarantine,
        run_sandbox.quarantined,
    ),
}


def current_surface(names: set[str]) -> dict[str, object]:
    """Normalized structural catalog; comments/formatting do not change it."""
    result = {}
    for prefix, functions in SURFACE_GROUPS.items():
        checks = sorted(name for name in names if name.startswith(prefix))
        for function in functions:
            tree = ast.parse(textwrap.dedent(inspect.getsource(function)))
            result[function.__module__ + "." + function.__qualname__] = {
                "checks": checks,
                "conditions": sorted(
                    {
                        ast.unparse(node.test)
                        for node in ast.walk(tree)
                        if isinstance(node, ast.If)
                    }
                ),
                "comprehension_conditions": sorted(
                    {
                        ast.unparse(test)
                        for node in ast.walk(tree)
                        if isinstance(node, ast.comprehension)
                        for test in node.ifs
                    }
                ),
                "match_guards": sorted(
                    {
                        ast.unparse(node.guard)
                        for node in ast.walk(tree)
                        if isinstance(node, ast.match_case) and node.guard is not None
                    }
                ),
                "returns": sorted(
                    {
                        ast.unparse(node.value)
                        for node in ast.walk(tree)
                        if isinstance(node, ast.Return) and node.value is not None
                    }
                ),
            }
    return result


def canonical(expression: str) -> str:
    return ast.unparse(ast.parse(expression, mode="eval").body)


SOURCES = (
    (
        guard_policy.matching_remote_grants,
        {
            "parsed is None or not context.ticket_id": {
                "remote-grant.method-parser",
                "remote-grant.context-ticket-present",
            },
            "operation not in {'read', 'create_issue'}": {
                "remote-grant.operation-allowlist"
            },
        },
    ),
    (
        guard_broker._parts,
        {
            "path.is_absolute()": {"broker.read.absolute-path"},
            "any(part in ('', '.', '..') for part in raw)": {
                "broker.read.path-components"
            },
            "any(part.casefold() in _PROTECTED or part.casefold().startswith('.env.') for part in raw)": {
                "broker.read.protected.env-prefix",
                "broker.read.protected.casefold",
            },
        },
    ),
    (
        guard_broker.read_approved,
        {
            "name not in approved": {"broker.read.allowlist"},
            "not stat.S_ISREG(info.st_mode) or info.st_nlink != 1": {
                "broker.read.regular-file",
                "broker.read.single-link",
            },
            "len(data) > 1048576": {"broker.read.size-bound"},
        },
    ),
    (
        guard_broker.GuardBroker.call,
        {
            "(spec.run_id, spec.generation) != (self.scope.run_id, self.scope.generation)": {
                "broker.scope.run",
                "broker.scope.generation",
            },
            "PolicyContext(spec.mode).profile != self.scope.profile": {
                "broker.scope.profile"
            },
            "current != spec": {"broker.renew.authority-snapshot"},
            "not isinstance(decision, GuardDecision)": {"broker.policy.response-type"},
            "decision.kind is DecisionKind.PENDING": {
                "broker.pending.persistence",
                "broker.pending.secret-redaction",
            },
            "redact(json.dumps(normalized['arguments'], sort_keys=True)).secret_present": {
                "broker.pending.secret-redaction"
            },
            "decision.kind is not DecisionKind.ALLOW": {"broker.policy.initial-deny"},
            "current.spec != spec": {"broker.effect.authority-snapshot"},
            "not isinstance(checked, GuardDecision) or checked.kind is not DecisionKind.ALLOW": {
                "broker.policy.recheck-type",
                "broker.policy.recheck-allow",
            },
            "set(intent.arguments) != {'file_path'}": {"broker.read.exact-arguments"},
            "not isinstance(name, str)": {"broker.read.path-type"},
            "not grants": {"broker.remote.grants-present"},
        },
    ),
)

GRANT_COMPARISONS = {
    "grant.ticket_id == context.ticket_id": "remote-grant.ticket",
    "grant.server == server": "remote-grant.server",
    "grant.method == method": "remote-grant.method",
    "grant.operation == operation": "remote-grant.operation",
    "grant.arguments_digest == digest": "remote-grant.arguments",
}

CALL_CHECKS = {
    "self.config_check": {"broker.config.preflight", "broker.config.effect"},
    "self.ticket_check": {"broker.ticket-current"},
    "self.policy": {
        "broker.policy.response-type",
        "broker.policy.initial-deny",
        "broker.policy.recheck-type",
        "broker.policy.recheck-allow",
    },
    "self.registry.resolve": {
        "binding.state",
        "binding.current-turn",
        "binding.known-turn",
    },
    "self.registry.renew": {"binding.lease.run", "binding.lease.native"},
    "self.registry.enqueue_question": {
        "broker.pending.persistence",
        "broker.pending.exact-payload",
    },
    "self.registry.consume_approval": {"broker.single-use-create-consume"},
    "self.registry.guarded_effect": {"broker.effect.authority-snapshot"},
    "self.remote_gateway": {"broker.remote.gateway"},
}

FIXED_CHECKS = {
    "policy.strict-shell-pending",
    "policy.legacy-ask",
    "review.shell-tool.Bash",
    "review.shell-tool.Monitor",
    "broker.read.utf8",
    "broker.read.protected.env-casefold",
    "broker.effect-handler",
    "policy.tool-name-syntax",
    "policy.file-write",
    "policy.isolation",
    "policy.role-read-only",
    "policy.role-review-output",
    "policy.unknown-and-child-tools",
    "policy.shell-options",
    "policy.bypass",
    "policy.read-only-shell",
    "policy.legacy-mode2",
    "policy.native-admission",
    "compose.overrides",
    "compose.quoted-scripts",
    "compose.redirects",
    "compose.environment-drop",
    "compose.project-membership",
    "compose.parse-failure",
    "compose.joined-project-flag",
    "compose.assignment-value",
    "compose.assignment-append",
    "review.write.no-output",
    "review.write.output-safe",
    "review.write.absolute",
    "review.write.realpath",
    "review.write.normalized-path",
    "review.output.casefold",
    *(
        "binding.identity." + field
        for field in (
            "provider",
            "server_id",
            "connection_id",
            "session_id",
            "agent_id",
            "generation",
        )
    ),
    *(
        "ticket." + field
        for field in (
            "record-task",
            "verifier",
            "closed-status",
            "stale-time",
            "future-time",
            "regular-file",
            "owner",
            "private-mode",
            "bound-issue",
            "timezone",
            "url-host",
            "url-workspace",
            "url-identity",
            "url-scheme",
            "task-id-format",
            "issue-id-format",
            "status-type",
        )
    ),
    *("ticket.open-flag." + flag for flag in ("O_RDONLY", "O_NOFOLLOW", "O_NONBLOCK")),
    "review.output.overlap.child",
    "review.output.overlap.parent",
}


def validate_source_catalogue(names: set[str]) -> None:
    for function, predicates in SOURCES:
        tree = ast.parse(textwrap.dedent(inspect.getsource(function)))
        actual = {
            ast.unparse(node.test)
            for node in ast.walk(tree)
            if isinstance(node, ast.If)
            and (
                any(isinstance(child, ast.Raise) for child in node.body)
                or (
                    function is guard_policy.matching_remote_grants
                    and any(isinstance(child, ast.Return) for child in node.body)
                )
            )
        }
        expected = {canonical(expr) for expr in predicates}
        if actual != expected:
            raise AssertionError(
                f"uncatalogued guard predicates in {function.__qualname__}: added={actual - expected}, removed={expected - actual}"
            )
        required = set().union(*predicates.values())
        if not required <= names:
            raise AssertionError(
                f"guard source has no inventoried mutation: {required - names}"
            )
    tree = ast.parse(
        textwrap.dedent(inspect.getsource(guard_policy.matching_remote_grants))
    )
    actual = {
        ast.unparse(node)
        for node in ast.walk(tree)
        if isinstance(node, ast.Compare)
        and isinstance(node.left, ast.Attribute)
        and isinstance(node.left.value, ast.Name)
        and node.left.value.id == "grant"
    }
    if actual != {canonical(expr) for expr in GRANT_COMPARISONS}:
        raise AssertionError(
            "remote grant field inventory differs from the production conjunction"
        )
    if not set(GRANT_COMPARISONS.values()) <= names:
        raise AssertionError("a remote field has no mutation")
    tree = ast.parse(textwrap.dedent(inspect.getsource(guard_broker.GuardBroker.call)))
    calls = {
        ast.unparse(node.func)
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and ast.unparse(node.func).startswith("self.")
    }
    if calls != set(CALL_CHECKS):
        raise AssertionError(
            f"uncatalogued broker authority/effect calls: {calls ^ set(CALL_CHECKS)}"
        )
    required = FIXED_CHECKS | set().union(*CALL_CHECKS.values())
    if not required <= names:
        raise AssertionError(
            f"guard catalog lacks executable inventory entries: {required - names}"
        )
    if current_surface(names) != json.loads(SURFACE_PATH.read_text()):
        raise AssertionError(
            "guard source surface changed: review predicates, inventory and independent witnesses before updating guard_inventory_surface.json"
        )
