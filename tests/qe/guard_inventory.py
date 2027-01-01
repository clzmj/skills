"""Machine-readable inventory of the guard checks exercised by both replays.

Each entry names its source, at least one row that depends on it, and a mutation
that disables precisely that check. The mutation oracle replays selected rows
for both providers and requires at least one expected outcome to change.
"""

from __future__ import annotations

from contextlib import contextmanager, ExitStack
from dataclasses import dataclass
import ast
import inspect
import json
import re
from pathlib import Path
import textwrap
from types import ModuleType, FunctionType
from typing import Any, Callable, ContextManager, Iterable, Generator
from unittest.mock import patch

import guard_binding
import guard_broker
import guard_policy
import ticket_guard
from guard_policy import Provider


RowSelector = Callable[[Any], bool]
MutationFactory = Callable[..., ContextManager[Any]]


@dataclass(frozen=True, slots=True)
class GuardCheck:
    name: str
    source: str
    selector: RowSelector
    mutate: MutationFactory
    witness: str


def _variant(*names: str) -> RowSelector:
    nameset = set(names)
    return lambda row: row.variant in nameset


def _prefix(prefix: str) -> RowSelector:
    return lambda row: row.variant.startswith(prefix)


def _id(identifier: str) -> RowSelector:
    return lambda row: row.id == identifier


def _all(*selectors: RowSelector) -> RowSelector:
    return lambda row: any(selector(row) for selector in selectors)


def _expr_mutation(
    module: ModuleType,
    function: Callable[..., Any],
    expression: str,
    replacement: ast.expr | None = None,
    *,
    transform: Callable[[ast.expr], ast.expr] | None = None,
    occurrence: int = 0,
) -> ContextManager[Any]:
    """Compile one asserted AST expression edit and temporarily install it."""
    assert isinstance(function, FunctionType)
    tree = ast.parse(textwrap.dedent(inspect.getsource(function)))
    target = next(
        node
        for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    )
    canonical = ast.unparse(ast.parse(expression, mode="eval").body)
    candidates: list[ast.expr] = []
    for node in ast.walk(target):
        if isinstance(node, ast.expr) and ast.unparse(node) == canonical:
            candidates.append(node)
    if len(candidates) <= occurrence:
        raise AssertionError(
            f"inventory mutation stale: {function.__qualname__} expression {expression!r} "
            f"occurrence {occurrence}; found {len(candidates)}"
        )
    candidates.sort(key=lambda node: (node.lineno, node.col_offset))
    original = candidates[occurrence]
    new_expr = transform(original) if transform else replacement
    if new_expr is None:
        raise AssertionError("inventory mutation needs a replacement expression")

    class Replace(ast.NodeTransformer):
        done = False

        def visit(self, node: ast.AST) -> ast.AST | None:
            if node is original and not self.done:
                self.done = True
                return new_expr
            return super().visit(node)

    rewritten_tree = Replace().visit(tree)
    assert isinstance(rewritten_tree, ast.Module)
    rewritten = ast.fix_missing_locations(rewritten_tree)
    namespace = dict(function.__globals__)
    exec(
        compile(rewritten, f"<guard-mutation:{function.__qualname__}>", "exec"),
        namespace,
    )
    mutated = namespace[function.__name__]
    owner: Any = module
    if "." in function.__qualname__:
        owner_name = function.__qualname__.split(".")[0]
        owner = getattr(module, owner_name)
    return patch.object(owner, function.__name__, mutated)


def _if_test_mutation(
    module: ModuleType,
    function: Callable[..., Any],
    expression: str,
    value: bool = False,
) -> ContextManager[Any]:
    assert isinstance(function, FunctionType)
    canonical = ast.unparse(ast.parse(expression, mode="eval").body)
    tree = ast.parse(textwrap.dedent(inspect.getsource(function)))
    target = next(
        node
        for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    )
    found: list[ast.If] = []
    for node in ast.walk(target):
        if isinstance(node, ast.If) and ast.unparse(node.test) == canonical:
            found.append(node)
    if not found:
        raise AssertionError(
            f"inventory mutation stale: if test {canonical!r} not found in {function.__qualname__}"
        )
    found[0].test = ast.Constant(value=value)
    tree = ast.fix_missing_locations(tree)
    namespace = dict(function.__globals__)
    exec(
        compile(tree, f"<guard-if-mutation:{function.__qualname__}>", "exec"), namespace
    )
    mutated = namespace[function.__name__]
    owner: Any = module
    if "." in function.__qualname__:
        owner = getattr(module, function.__qualname__.split(".")[0])
    return patch.object(owner, function.__name__, mutated)


def _matching_mutation(expression: str) -> ContextManager[Any]:
    first = _expr_mutation(
        guard_policy,
        guard_policy.matching_remote_grants,
        expression,
        ast.Constant(value=True),
    )
    second = _expr_mutation(
        guard_broker,
        guard_broker.matching_remote_grants,
        expression,
        ast.Constant(value=True),
    )

    @contextmanager
    def both() -> Generator[None, None, None]:
        with first, second:
            yield

    return both()


def _set_member_mutation(
    owner: ModuleType, name: str, member: str
) -> ContextManager[Any]:
    current = getattr(owner, name)
    if member not in current:
        raise AssertionError(f"inventory member disappeared: {name}.{member}")
    return patch.object(
        owner, name, frozenset(item for item in current if item != member)
    )


def _read_flag_mutation(flag: str) -> ContextManager[Any]:
    return patch.object(guard_broker.os, flag, 0)


def _read_flag_occurrence_mutation(
    flag: str, occurrence: int, replacement: ast.expr | None = None
) -> ContextManager[Any]:
    return _expr_mutation(
        guard_broker,
        guard_broker.read_approved,
        f"os.{flag}",
        replacement if replacement is not None else ast.Constant(value=0),
        occurrence=occurrence,
    )


@contextmanager
def _without_remote_gateway() -> Generator[None, None, None]:
    original = guard_broker.GuardBroker.__init__

    def init(self: Any, registry: Any, scope: Any, **kwargs: Any) -> None:
        kwargs["remote_gateway"] = None
        original(self, registry, scope, **kwargs)

    with patch.object(guard_broker.GuardBroker, "__init__", init):
        yield


def _remove_pending_persistence() -> ContextManager[Any]:
    def no_enqueue(*args: Any, **kwargs: Any) -> None:
        return None

    return patch.object(guard_binding.BindingRegistry, "enqueue_question", no_enqueue)


@contextmanager
def _tamper_question_payload() -> Generator[None, None, None]:
    original = guard_binding.BindingRegistry.enqueue_question

    def changed(self: Any, identity: Any, turn: str, request: str, payload: Any) -> Any:
        return original(
            self, identity, turn, request, {**payload, "case_id": "wrong-case"}
        )

    with patch.object(guard_binding.BindingRegistry, "enqueue_question", changed):
        yield


@contextmanager
def _provider_identity_mutation(provider: str) -> Generator[None, None, None]:
    sentinel = Provider.parse(provider)
    with _identity_mutation("provider", sentinel):
        yield


def _operation_classifier_mutation(attribute: str) -> ContextManager[Any]:
    name = "LINEAR_READ_TOOLS" if attribute == "read" else "LINEAR_CREATE_ISSUE_TOOLS"
    current = getattr(ticket_guard, name)
    if not current:
        raise AssertionError(f"empty method inventory {name}")
    removed = next(iter(current))
    return _set_member_mutation(ticket_guard, name, removed)


def _command(selector: Callable[[str], bool]) -> RowSelector:
    return lambda row: (
        isinstance(row.arguments.get("command"), str)
        and selector(row.arguments["command"])
    )


def _source_case(method: str, selector: Callable[[str], bool]) -> RowSelector:
    return lambda row: (
        row.provenance.startswith(f"synthetic offline; source={method}[")
        and _command(selector)(row)
    )


def _identity_mutation(field: str, sentinel: Any) -> ContextManager[Any]:
    function = guard_binding.BindingRegistry._identity_tuple
    tree = ast.parse(textwrap.dedent(inspect.getsource(function)))
    target = next(node for node in tree.body if isinstance(node, ast.FunctionDef))
    slots = {
        "provider": 0,
        "server_id": 1,
        "connection_id": 2,
        "session_id": 3,
        "agent_id": 4,
        "generation": 5,
    }
    index = slots[field]
    rows = next(
        node
        for node in ast.walk(target)
        if isinstance(node, (ast.Tuple, ast.List)) and len(node.elts) == 6
    )
    rows.elts[index] = ast.Constant(
        value=str(sentinel) if isinstance(sentinel, Provider) else sentinel
    )
    target.decorator_list = []
    tree = ast.fix_missing_locations(tree)
    namespace = dict(guard_binding.__dict__)
    exec(compile(tree, "<binding-field-mutation>", "exec"), namespace)
    return patch.object(
        guard_binding.BindingRegistry,
        "_identity_tuple",
        staticmethod(namespace["_identity_tuple"]),
    )


def _protected_member_mutation(name: str) -> ContextManager[Any]:
    if name not in guard_broker._PROTECTED:
        raise AssertionError(f"protected inventory is stale: {name}")
    return patch.object(guard_broker, "_PROTECTED", guard_broker._PROTECTED - {name})


def _write_flag_mutation(name: str) -> ContextManager[Any]:
    function = guard_broker.read_approved
    return _expr_mutation(
        guard_broker,
        function,
        f"os.{name}",
        ast.Constant(value=0),
        occurrence=0,
    )


@contextmanager
def _combine(*contexts: ContextManager[Any]) -> Generator[None, None, None]:
    with ExitStack() as stack:
        for context in contexts:
            stack.enter_context(context)
        yield


@contextmanager
def _empty_mutation() -> Generator[None, None, None]:
    yield


def _disable_denial_ids(*ids: str) -> ContextManager[Any]:
    function = guard_policy.evaluate
    tree = ast.parse(textwrap.dedent(inspect.getsource(function)))
    count = 0
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "_deny"
            and len(node.args) > 1
            and isinstance(node.args[1], ast.Constant)
            and node.args[1].value in ids
        ):
            node.func.id = "_allow"
            count += 1
    if not count:
        raise AssertionError("no denial sites for inventory mutation")
    namespace = dict(function.__globals__)
    exec(
        compile(ast.fix_missing_locations(tree), "<policy-invariant-mutation>", "exec"),
        namespace,
    )
    return patch.object(guard_policy, "evaluate", namespace["evaluate"])


def _all_policy_aliases(*ids: str) -> ContextManager[Any]:
    # replay imports evaluate directly; install the same mutated implementation
    # at its actual call site as well as the policy module.
    try:
        from . import operation_replay
    except ImportError:
        import operation_replay

    @contextmanager
    def mutation() -> Generator[None, None, None]:
        with _disable_denial_ids(*ids):
            with patch.object(operation_replay, "evaluate", guard_policy.evaluate):
                yield

    return mutation()


@contextmanager
def _policy_expression(
    function: Any, expression: str, replacement: ast.expr
) -> Generator[None, None, None]:
    try:
        from . import operation_replay
    except ImportError:
        import operation_replay
    with _expr_mutation(guard_policy, function, expression, replacement):
        with patch.object(operation_replay, "evaluate", guard_policy.evaluate):
            yield


def _lease_mutation(field: str | None = None) -> ContextManager[Any]:
    if field is None:
        return _combine(
            _if_test_mutation(
                guard_binding,
                guard_binding.BindingRegistry._lookup,
                "min(row['lease_until'], row['binding_lease']) <= self.clock() and not (allow_expired_waiting and row['state'] == 'waiting')",
            ),
            _if_test_mutation(
                guard_binding,
                guard_binding.BindingRegistry.renew,
                "expired and state != 'waiting'",
            ),
        )
    retained = "row['binding_lease']" if field == "run" else "row['lease_until']"
    expr = "min(row['lease_until'], row['binding_lease'])"
    replacement = ast.parse(retained, mode="eval").body
    return _combine(
        _expr_mutation(
            guard_binding, guard_binding.BindingRegistry._lookup, expr, replacement
        ),
        _expr_mutation(
            guard_binding, guard_binding.BindingRegistry.renew, expr, replacement
        ),
    )


def _binding_state_mutation() -> ContextManager[Any]:
    return _combine(
        _expr_mutation(
            guard_binding,
            guard_binding.BindingRegistry._lookup,
            "row['state'] not in ('bound', 'admitted', 'waiting')",
            ast.Constant(False),
        ),
        _expr_mutation(
            guard_binding,
            guard_binding.BindingRegistry.renew,
            "state not in ('bound', 'admitted', 'waiting')",
            ast.Constant(False),
        ),
        _expr_mutation(
            guard_binding,
            guard_binding.BindingRegistry.resolve,
            "row['state'] not in allowed_states",
            ast.Constant(False),
        ),
        _expr_mutation(
            guard_binding,
            guard_binding.BindingRegistry.guarded_effect,
            "row['state'] != 'admitted'",
            ast.Constant(False),
        ),
    )


def _binding_turn_mutation(known: bool = False) -> ContextManager[Any]:
    expression = "not known" if known else "row['current_turn'] != turn_id"
    return _combine(
        _expr_mutation(
            guard_binding,
            guard_binding.BindingRegistry.resolve,
            expression,
            ast.Constant(False),
        ),
        _expr_mutation(
            guard_binding,
            guard_binding.BindingRegistry.guarded_effect,
            expression,
            ast.Constant(False),
        ),
    )


def _review_path_mutation(normalized: bool) -> ContextManager[Any]:
    replacement = "(target,)" if normalized else "(os.path.normpath(target),)"
    return _expr_mutation(
        ticket_guard,
        ticket_guard._is_inside,
        "(target, os.path.normpath(target))",
        ast.parse(replacement, mode="eval").body,
    )


def _matching_condition(expression: str, value: bool) -> ContextManager[Any]:
    return _combine(
        _expr_mutation(
            guard_policy,
            guard_policy.matching_remote_grants,
            expression,
            ast.Constant(value),
        ),
        _expr_mutation(
            guard_broker,
            guard_broker.matching_remote_grants,
            expression,
            ast.Constant(value),
        ),
    )


def _multi_expr_mutation(
    module: ModuleType, function: Any, changes: dict[str, str]
) -> ContextManager[Any]:
    expressions = {
        ast.unparse(ast.parse(key, mode="eval").body): ast.parse(
            value, mode="eval"
        ).body
        for key, value in changes.items()
    }
    found = set()

    class Rewrite(ast.NodeTransformer):
        def visit(self, node: ast.AST) -> ast.AST | None:
            key = ast.unparse(node) if isinstance(node, ast.expr) else ""
            if key in expressions:
                found.add(key)
                return expressions[key]
            return super().visit(node)

    rewritten = Rewrite().visit(ast.parse(textwrap.dedent(inspect.getsource(function))))
    assert isinstance(rewritten, ast.Module)
    tree = ast.fix_missing_locations(rewritten)
    if found != set(expressions):
        raise AssertionError("inventory expression coverage changed")
    namespace = dict(function.__globals__)
    exec(compile(tree, "<guard-invariant-mutation>", "exec"), namespace)
    owner = (
        getattr(module, function.__qualname__.split(".")[0])
        if "." in function.__qualname__
        else module
    )
    return patch.object(owner, function.__name__, namespace[function.__name__])


def _skip_ticket_checks() -> ContextManager[Any]:
    return _multi_expr_mutation(
        guard_broker,
        guard_broker.GuardBroker.call,
        {
            "self.ticket_check(current)": "None",
            "self.ticket_check(current.spec)": "None",
        },
    )


def _skip_handler_refusal() -> ContextManager[Any]:
    function = guard_broker.GuardBroker.call
    tree = ast.parse(textwrap.dedent(inspect.getsource(function)))
    found = []

    class Rewrite(ast.NodeTransformer):
        def visit_Raise(self, node: ast.Raise) -> Any:
            if "operation has no qualified broker handler" in ast.unparse(node):
                found.append(node)
                return ast.Return(value=ast.Constant(None))
            return self.generic_visit(node)

    tree = ast.fix_missing_locations(Rewrite().visit(tree))
    if len(found) != 1:
        raise AssertionError("handler refusal site changed")
    namespace = dict(function.__globals__)
    exec(compile(tree, "<handler-guard-mutation>", "exec"), namespace)
    return patch.object(guard_broker.GuardBroker, "call", namespace["call"])


def _skip_native_admission() -> ContextManager[Any]:
    try:
        from . import operation_replay
    except ImportError:
        import operation_replay
    return patch.object(operation_replay, "require_launch", return_value=None)


@contextmanager
def _ticket_scheme_mutation() -> Generator[None, None, None]:
    # The same URI-scheme invariant is enforced by the parser and the loader.
    with _expr_mutation(
        ticket_guard,
        ticket_guard.issue_id,
        "url.scheme != 'https'",
        ast.Constant(False),
    ):
        with _expr_mutation(
            ticket_guard,
            ticket_guard.load,
            "not url.startswith('https://')",
            ast.Constant(False),
        ):
            yield


@contextmanager
def _decision_mutation(kind: str, case: str) -> Generator[None, None, None]:
    try:
        from . import operation_replay
    except ImportError:
        import operation_replay
    function = guard_policy.evaluate
    tree = ast.parse(textwrap.dedent(inspect.getsource(function)))
    count = 0
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "GuardDecision"
            and len(node.args) == 3
            and isinstance(node.args[0], ast.Attribute)
            and node.args[0].attr == kind
            and isinstance(node.args[2], ast.Constant)
            and node.args[2].value == case
        ):
            node.args[0].attr = "ALLOW"
            count += 1
    if count != 1:
        raise AssertionError("pending/ASK decision mutation site changed")
    namespace = dict(function.__globals__)
    exec(
        compile(
            ast.fix_missing_locations(tree), "<decision-disposition-mutation>", "exec"
        ),
        namespace,
    )
    with (
        patch.object(guard_policy, "evaluate", namespace["evaluate"]),
        patch.object(operation_replay, "evaluate", namespace["evaluate"]),
    ):
        yield


def _declared_checks() -> tuple[GuardCheck, ...]:
    """One catalog for semantic authorization checks and their executable cuts.

    Duplicate enforcement of the same state/lease invariant is cut together;
    independent fields within an AND/OR guard get distinct witnesses/cuts.
    """
    checks: list[GuardCheck] = []

    def add(
        name: str,
        source: str,
        witnesses: str | tuple[str, ...],
        mutation: MutationFactory,
    ) -> None:
        names = (witnesses,) if isinstance(witnesses, str) else witnesses
        checks.append(
            GuardCheck(name, source, _variant(*names), mutation, ", ".join(names))
        )

    def expression(
        name: str,
        module: ModuleType,
        function: Any,
        text: str,
        replacement: str | bool,
        witness: str | tuple[str, ...],
    ) -> None:
        expr = (
            ast.parse(replacement, mode="eval").body
            if isinstance(replacement, str)
            else ast.Constant(replacement)
        )
        add(
            name,
            function.__qualname__ + ": " + text,
            witness,
            lambda: (
                _policy_expression(function, text, expr)
                if module is guard_policy and function.__name__ == "evaluate"
                else _expr_mutation(module, function, text, expr)
            ),
        )

    def source(
        name: str, predicate: Callable[[str], bool], mutation: MutationFactory
    ) -> None:
        checks.append(
            GuardCheck(
                name,
                "ticket_guard review/Compose; primary source tuple",
                _source_case(
                    "test_a_review_may_not_name_another_compose_project", predicate
                ),
                mutation,
                "source command selector",
            )
        )

    for field, expr, witness in (
        ("ticket", "grant.ticket_id == context.ticket_id", "grant-wrong-ticket"),
        ("server", "grant.server == server", "grant-wrong-server"),
        ("method", "grant.method == method", "grant-wrong-method"),
        ("operation", "grant.operation == operation", "grant-wrong-operation"),
        ("arguments", "grant.arguments_digest == digest", "grant-wrong-arguments"),
    ):
        add(
            "remote-grant." + field,
            "matching_remote_grants: " + expr,
            witness,
            lambda expr=expr: _matching_mutation(expr),
        )
    add(
        "remote-grant.method-parser",
        "_linear_method exact server/method syntax",
        "grant-untrusted-server",
        lambda: patch.object(
            guard_policy,
            "_linear_method",
            side_effect=lambda name: (
                tuple(name.split("__")[1:]) if len(name.split("__")) == 3 else None
            ),
        ),
    )
    add(
        "remote-grant.context-ticket-present",
        "matching_remote_grants context prerequisite",
        "grant-empty-context",
        lambda: _matching_condition("not context.ticket_id", False),
    )
    add(
        "remote-grant.operation-allowlist",
        "matching_remote_grants allowed operation classes",
        "grant-unsupported-operation",
        lambda: _matching_condition("operation not in {'read', 'create_issue'}", False),
    )
    for attr, kind in (
        ("LINEAR_READ_TOOLS", "read"),
        ("LINEAR_CREATE_ISSUE_TOOLS", "create"),
    ):
        for method in sorted(getattr(ticket_guard, attr)):
            add(
                f"remote-method.{kind}.{method}",
                f"ticket_guard.{attr}",
                "method-" + method,
                lambda attr=attr, method=method: _set_member_mutation(
                    ticket_guard, attr, method
                ),
            )
    for key in ("team", "title"):
        expression(
            "remote-create." + key,
            ticket_guard,
            ticket_guard.creates_issue,
            f"bool(tool_input.get('{key}'))",
            True,
            "create-shape-" + key,
        )
    for key in sorted(ticket_guard.ISSUE_ID_KEYS):
        add(
            "remote-create.id-key." + key,
            "creates_issue ISSUE_ID_KEYS",
            "create-shape-" + key,
            lambda key=key: _set_member_mutation(ticket_guard, "ISSUE_ID_KEYS", key),
        )

    broker = guard_broker.GuardBroker.call
    scope = (
        "(spec.run_id, spec.generation) != (self.scope.run_id, self.scope.generation)"
    )
    expression(
        "broker.scope.run",
        guard_broker,
        broker,
        scope,
        "spec.generation != self.scope.generation",
        "scope-wrong-run",
    )
    expression(
        "broker.scope.generation",
        guard_broker,
        broker,
        scope,
        "spec.run_id != self.scope.run_id",
        "scope-wrong-generation",
    )
    expression(
        "broker.scope.profile",
        guard_broker,
        broker,
        "PolicyContext(spec.mode).profile != self.scope.profile",
        False,
        "scope-wrong-profile",
    )
    for phase, call in (
        ("preflight", "self.config_check(current)"),
        ("effect", "self.config_check(current.spec)"),
    ):
        expression(
            "broker.config." + phase,
            guard_broker,
            broker,
            call,
            "None",
            "config-" + phase + "-changed",
        )
    expression(
        "broker.renew.authority-snapshot",
        guard_broker,
        broker,
        "current != spec",
        False,
        "authority-renew-changed",
    )
    expression(
        "broker.effect.authority-snapshot",
        guard_broker,
        broker,
        "current.spec != spec",
        False,
        "authority-effect-changed",
    )
    expression(
        "broker.policy.response-type",
        guard_broker,
        broker,
        "not isinstance(decision, GuardDecision)",
        False,
        "policy-malformed",
    )
    expression(
        "broker.policy.initial-deny",
        guard_broker,
        broker,
        "decision.kind is not DecisionKind.ALLOW",
        False,
        "policy-initial-deny",
    )
    expression(
        "broker.policy.recheck-type",
        guard_broker,
        broker,
        "not isinstance(checked, GuardDecision)",
        False,
        "policy-recheck-malformed",
    )
    expression(
        "broker.policy.recheck-allow",
        guard_broker,
        broker,
        "checked.kind is not DecisionKind.ALLOW",
        False,
        "policy-recheck-deny",
    )
    add(
        "broker.pending.persistence",
        "enqueue_question durable question/outbox",
        "strict-ask-persists-pending-then-denies",
        _remove_pending_persistence,
    )
    add(
        "broker.pending.exact-payload",
        "enqueue_question exact native intent",
        "strict-ask-persists-pending-then-denies",
        _tamper_question_payload,
    )
    add(
        "broker.pending.secret-redaction",
        "redact native authorization before persistence",
        "secret-bearing-authorization-stays-manual",
        lambda: patch.object(
            guard_broker,
            "redact",
            return_value=type("Redaction", (), {"secret_present": False})(),
        ),
    )
    expression(
        "broker.remote.gateway",
        guard_broker,
        broker,
        "intent.tool_name.startswith('mcp__') and self.remote_gateway",
        "intent.tool_name.startswith('mcp__')",
        "grant-gateway-missing",
    )
    expression(
        "broker.remote.grants-present",
        guard_broker,
        broker,
        "not grants",
        False,
        "grant-legacy-missing",
    )
    add(
        "broker.single-use-create-consume",
        "consume_approval before gateway attempt",
        "create-approval-second-attempt-denied",
        lambda: patch.object(
            guard_binding.BindingRegistry, "consume_approval", return_value=None
        ),
    )
    add(
        "broker.ticket-current",
        "validate_ticket at renew and before effect",
        "closed-ticket",
        lambda: _skip_ticket_checks(),
    )
    expression(
        "broker.read.exact-arguments",
        guard_broker,
        broker,
        "set(intent.arguments) != {'file_path'}",
        False,
        "read-extra-argument",
    )
    expression(
        "broker.read.path-type",
        guard_broker,
        broker,
        "not isinstance(name, str)",
        False,
        "read-path-type",
    )
    add(
        "broker.effect-handler",
        "fixed handlers; unsupported operations refuse",
        "read-handler-unsupported",
        _skip_handler_refusal,
    )

    expression(
        "broker.read.path-components",
        guard_broker,
        guard_broker._parts,
        "any(part in ('', '.', '..') for part in raw)",
        False,
        (
            "read-parent-component",
            "read-dot-component",
            "read-empty-component",
        ),
    )
    expression(
        "broker.read.absolute-path",
        guard_broker,
        guard_broker._parts,
        "path.is_absolute()",
        False,
        "read-absolute-path",
    )
    expression(
        "broker.read.allowlist",
        guard_broker,
        guard_broker.read_approved,
        "name not in approved",
        False,
        "read-allowlist",
    )
    for flag, occurrence, witness in (
        ("O_RDONLY", 0, "guard-read-control"),
        ("O_RDONLY", 1, "read-nested-control"),
        ("O_RDONLY", 2, "guard-read-control"),
        ("O_DIRECTORY", 0, "guard-read-control"),
        ("O_DIRECTORY", 1, "read-nested-control"),
        ("O_NONBLOCK", 0, "guard-read-control"),
        ("O_NOFOLLOW", 0, "read-root-symlink"),
        ("O_NOFOLLOW", 1, "read-parent-symlink"),
        ("O_NOFOLLOW", 2, "read-leaf-symlink"),
    ):
        value = (
            ast.parse("os.O_WRONLY", mode="eval").body
            if flag == "O_RDONLY"
            else ast.Constant(0)
        )
        add(
            f"broker.read.open-flag.{flag}.{occurrence}",
            "read_approved kernel descriptor flags",
            witness,
            lambda flag=flag, occurrence=occurrence, value=value: (
                _read_flag_occurrence_mutation(flag, occurrence, value)
            ),
        )
    expression(
        "broker.read.regular-file",
        guard_broker,
        guard_broker.read_approved,
        "not stat.S_ISREG(info.st_mode)",
        False,
        "read-fifo",
    )
    expression(
        "broker.read.single-link",
        guard_broker,
        guard_broker.read_approved,
        "info.st_nlink != 1",
        False,
        "read-hardlink",
    )
    expression(
        "broker.read.size-bound",
        guard_broker,
        guard_broker.read_approved,
        "len(data) > 1048576",
        False,
        "read-oversized",
    )
    expression(
        "broker.read.utf8",
        guard_broker,
        guard_broker.read_approved,
        "data.decode('utf-8')",
        "data.decode('utf-8', errors='replace')",
        "read-invalid-utf8",
    )
    for name in sorted(guard_broker._PROTECTED):
        add(
            "broker.read.protected." + name,
            "_parts exact protected component",
            "protected-" + name,
            lambda name=name: _protected_member_mutation(name),
        )
    expression(
        "broker.read.protected.casefold",
        guard_broker,
        guard_broker._parts,
        "part.casefold()",
        "part",
        "protected-casefold",
    )
    expression(
        "broker.read.protected.env-prefix",
        guard_broker,
        guard_broker._parts,
        "part.casefold().startswith('.env.')",
        False,
        "protected-env-prefix",
    )
    add(
        "broker.read.protected.env-casefold",
        "_parts .env.* case-insensitivity",
        "protected-env-casefold",
        lambda: _expr_mutation(
            guard_broker,
            guard_broker._parts,
            "part.casefold()",
            ast.Name(id="part", ctx=ast.Load()),
            occurrence=1,
        ),
    )

    defaults = {
        "server_id": ("fake-server", "wrong-server"),
        "connection_id": ("fake-connection", "forged"),
        "session_id": ("native-run", "wrong-session"),
        "agent_id": ("root", "wrong-agent"),
        "generation": (1, "wrong-generation"),
    }
    for field, (value, variant) in defaults.items():
        add(
            "binding.identity." + field,
            "_identity_tuple SQL key field",
            "binding-" + variant,
            lambda field=field, value=value: _identity_mutation(field, value),
        )
    add(
        "binding.identity.provider",
        "_identity_tuple SQL provider field",
        "binding-wrong-provider",
        _provider_identity_mutation,
    )
    add(
        "binding.state",
        "state fencing across lookup, resolve, renew and effect",
        ("binding-state-only", "binding-retired-only", "binding-suspended-only"),
        _binding_state_mutation,
    )
    add(
        "binding.current-turn",
        "current turn across resolve and effect",
        "binding-turn-only",
        _binding_turn_mutation,
    )
    add(
        "binding.known-turn",
        "durable admission record across resolve and effect",
        "binding-turn-record-only",
        lambda: _binding_turn_mutation(True),
    )
    for field, witness in (
        ("run", "binding-run-lease-only"),
        ("native", "binding-native-lease-only"),
    ):
        add(
            "binding.lease." + field,
            "both lookup and renewal validate this lease field",
            witness,
            lambda field=field: _lease_mutation(field),
        )

    add(
        "policy.tool-name-syntax",
        "shared normalizer/policy name validation",
        "policy-malformed-name",
        lambda: patch.object(ticket_guard, "valid_tool_name", return_value=True),
    )
    expression(
        "policy.isolation",
        guard_policy,
        guard_policy.evaluate,
        "intent.arguments.get('isolation')",
        False,
        "policy-isolation-denied",
    )
    add(
        "policy.file-write",
        "Mode 2 file-write prohibition",
        "policy-write-denied",
        lambda: _all_policy_aliases("M2-01"),
    )
    add(
        "policy.role-read-only",
        "all ROLE-01 denial sites (redundant routing guard)",
        "role-shell-denied",
        lambda: _all_policy_aliases("ROLE-01"),
    )
    expression(
        "policy.role-review-output",
        guard_policy,
        guard_policy.evaluate,
        "context.review_output_available_to_model",
        False,
        "role-output-denied",
    )
    add(
        "policy.unknown-and-child-tools",
        "all M2-05 unknown/child denial sites",
        ("policy-unknown-denied", "policy-child-denied"),
        lambda: _all_policy_aliases("M2-05"),
    )
    add(
        "policy.shell-options",
        "safe_shell_options",
        "escalation-sandbox_permissions",
        lambda: patch.object(ticket_guard, "safe_shell_options", return_value=True),
    )
    expression(
        "policy.bypass",
        guard_policy,
        guard_policy.evaluate,
        "intent.permission_mode == ticket_guard.PermissionMode.BYPASS_PERMISSIONS",
        False,
        "shell-bypass-denied",
    )
    add(
        "policy.read-only-shell",
        "read_only command classifier",
        "strict-ask-persists-pending-then-denies",
        lambda: patch.object(ticket_guard, "read_only", return_value=True),
    )
    add(
        "policy.legacy-mode2",
        "named legacy compatibility decision adapter",
        "legacy-ask-preserved",
        lambda: patch.object(ticket_guard, "unticketed_decision", return_value=None),
    )
    add(
        "policy.native-admission",
        "unqualified native profiles refuse",
        "lower-layer-multi-agent-wins-over-no-subagents",
        _skip_native_admission,
    )

    source(
        "compose.overrides",
        lambda cmd: cmd.startswith("unset COMPOSE_PROJECT_NAME"),
        lambda: patch.object(ticket_guard, "_overrides", return_value=False),
    )
    source(
        "compose.quoted-scripts",
        lambda cmd: "sh -c" in cmd and "other" in cmd,
        lambda: patch.object(
            ticket_guard, "_quoted_commands", side_effect=lambda *args: iter(())
        ),
    )
    source(
        "compose.redirects",
        lambda cmd: "compose >log 2>&1 exec" in cmd,
        lambda: patch.object(
            ticket_guard, "_without_redirects", side_effect=lambda value: value
        ),
    )
    source(
        "compose.environment-drop",
        lambda cmd: cmd == "env -i PATH=$PATH docker compose down -v",
        lambda: patch.object(ticket_guard, "_drops_environment", return_value=False),
    )
    source(
        "compose.project-membership",
        lambda cmd: cmd == "docker compose -p per57 down -v",
        lambda: patch.object(
            ticket_guard, "leaves_compose_project", return_value=False
        ),
    )
    source(
        "compose.parse-failure",
        lambda cmd: cmd == "docker compose -p per57 down # it's unparseable",
        lambda: patch.object(ticket_guard, "CONTAINER_TOKEN", re.compile(r"(?!)")),
    )
    for alias in sorted(ticket_guard.COMPOSE_COMMANDS):
        source(
            "compose.alias." + alias,
            lambda cmd, alias=alias: (
                cmd.startswith(alias + " -p") and ("per57 " in cmd or "other " in cmd)
            ),
            lambda alias=alias: _set_member_mutation(
                ticket_guard, "COMPOSE_COMMANDS", alias
            ),
        )
    for engine in sorted(ticket_guard.CONTAINER_ENGINES):
        source(
            "compose.engine." + engine,
            lambda cmd, engine=engine: cmd.startswith(engine + " compose -p per57 "),
            lambda engine=engine: _set_member_mutation(
                ticket_guard, "CONTAINER_ENGINES", engine
            ),
        )
    for flag in sorted(ticket_guard.PROJECT_FLAGS):
        source(
            "compose.project-flag." + flag,
            lambda cmd, flag=flag: (
                "compose " + flag + "per57 " in cmd
                or "compose " + flag + "=per57 " in cmd
                or "compose " + flag + " per57 " in cmd
                or "compose " + flag + " per57_review_1 " in cmd
            ),
            lambda flag=flag: _set_member_mutation(ticket_guard, "PROJECT_FLAGS", flag),
        )
    source(
        "compose.joined-project-flag",
        lambda cmd: "compose -pper57 " in cmd,
        lambda: _expr_mutation(
            ticket_guard,
            ticket_guard._compose_projects,
            "word.startswith('-p')",
            ast.Constant(False),
        ),
    )
    for declaration in sorted(ticket_guard.DECLARATIONS):
        source(
            "compose.declaration." + declaration,
            lambda cmd, declaration=declaration: (
                declaration + " COMPOSE_PROJECT_NAME;" in cmd
                or declaration + " -x COMPOSE_PROJECT_NAME;" in cmd
            ),
            lambda declaration=declaration: _set_member_mutation(
                ticket_guard, "DECLARATIONS", declaration
            ),
        )

    add(
        "review.write.no-output",
        "review_refusal missing output directory",
        "review-output-none",
        lambda: _if_test_mutation(
            ticket_guard, ticket_guard.review_refusal, "not output", False
        ),
    )
    expression(
        "review.write.output-safe",
        ticket_guard,
        ticket_guard.review_refusal,
        "unsafe_write_root(allowed)",
        False,
        "review-output-protected",
    )
    expression(
        "review.write.absolute",
        ticket_guard,
        ticket_guard._is_inside,
        "os.path.isabs(target)",
        True,
        "review-Write-relative",
    )
    add(
        "review.write.realpath",
        "review_refusal first realpath containment",
        "review-Write-real-escape",
        lambda: _review_path_mutation(False),
    )
    add(
        "review.write.normalized-path",
        "review_refusal second normalized-path containment",
        "review-Write-normalized-escape",
        lambda: _review_path_mutation(True),
    )
    for tool in ticket_guard.FileTool:
        replacement = ast.parse(
            repr(tuple(str(item) for item in ticket_guard.FileTool if item != tool)),
            mode="eval",
        ).body
        add(
            "review.write.tool." + str(tool),
            "review_refusal recognizes every file tool",
            "review-" + str(tool) + "-real-escape",
            lambda replacement=replacement: _expr_mutation(
                ticket_guard,
                ticket_guard.review_refusal,
                "tuple(FileTool)",
                replacement,
            ),
        )
    for guard in ticket_guard.GUARD_STATE_DIRS:
        from .operation_schema import ReviewGuard

        name = next(item.name.lower() for item in ReviewGuard if item.value == guard)
        add(
            "review.output.guard." + guard,
            "unsafe_write_root guard-root overlap",
            "review-guard-" + name,
            lambda guard=guard: _set_member_mutation(
                ticket_guard, "GUARD_STATE_DIRS", guard
            ),
        )
    add(
        "review.output.casefold",
        "unsafe_write_root APFS case aliases",
        "review-output-protected-case",
        lambda: patch.object(
            ticket_guard, "_folded", side_effect=lambda path: Path(str(path))
        ),
    )
    for field, expr, witness in (
        ("record-task", "record['task_id'] != task_id", "ticket-wrong-task"),
        ("verifier", "record['verified_by'] != VERIFIER", "ticket-wrong-verifier"),
        ("closed-status", "status in CLOSED", "ticket-closed"),
        ("stale-time", "age >= limit", "ticket-stale"),
        ("future-time", "age < -CLOCK_SKEW", "ticket-future"),
    ):
        expression(
            "ticket." + field, ticket_guard, ticket_guard.load, expr, False, witness
        )
    for field, expr, witness in (
        (
            "regular-file",
            "not stat.S_ISREG(info.st_mode)",
            "ticket-nonregular-metadata",
        ),
        ("owner", "info.st_uid != os.getuid()", "ticket-wrong-uid"),
        ("private-mode", "info.st_mode & 63", "ticket-world-readable"),
    ):
        expression(
            "ticket." + field,
            ticket_guard,
            ticket_guard.read_private,
            expr,
            False,
            witness,
        )
    expression(
        "ticket.bound-issue",
        guard_broker,
        guard_broker.validate_ticket,
        "ticket.id != spec.ticket_id",
        False,
        "ticket-wrong-issue",
    )
    for flag in ("O_RDONLY", "O_NOFOLLOW", "O_NONBLOCK"):
        expression(
            "ticket.open-flag." + flag,
            ticket_guard,
            ticket_guard.read_private,
            "os." + flag,
            "os.O_WRONLY" if flag == "O_RDONLY" else "0",
            "guard-read-control",
        )
    for position in ("child", "parent"):
        expression(
            "review.output.overlap." + position,
            ticket_guard,
            ticket_guard.overlaps,
            "one.is_relative_to(other)"
            if position == "child"
            else "other.is_relative_to(one)",
            False,
            "review-position-" + position + "-denied",
        )
    for shell in sorted(ticket_guard.SHELL_NAMES):
        source(
            "compose.shell." + shell,
            lambda cmd, shell=shell: (
                cmd.startswith(shell + " -c") and "-p per57 " in cmd
            ),
            lambda shell=shell: _set_member_mutation(
                ticket_guard, "SHELL_NAMES", shell
            ),
        )
    for label, expr, selector in (
        (
            "eval",
            "name == 'eval'",
            lambda cmd: cmd.startswith("eval ") and "-p per57 " in cmd,
        ),
        (
            "env-split-flag",
            "'env' in names[:index] and ENV_SPLIT_FLAG.fullmatch(word)",
            lambda cmd: cmd.startswith("env -S ") and "-p per57 " in cmd,
        ),
        (
            "env-split-value",
            "'env' in names[:index] and (split := ENV_SPLIT_VALUE.fullmatch(word))",
            lambda cmd: cmd.startswith("env -S'") and "-p per57 " in cmd,
        ),
        (
            "dollar-script",
            "'$(' in word",
            lambda cmd: '"$(' in cmd and "-p per57 " in cmd,
        ),
        (
            "backtick-script",
            "'`' in word",
            lambda cmd: "`docker compose -p per57 " in cmd,
        ),
    ):
        source(
            "compose.script." + label,
            selector,
            lambda expr=expr: _expr_mutation(
                ticket_guard, ticket_guard._quoted_commands, expr, ast.Constant(False)
            ),
        )
    expression(
        "compose.assignment-value",
        ticket_guard,
        ticket_guard._overrides,
        "value not in allowed",
        False,
        "source-test_a_review_may_not_name_another_compose_project-002-bash",
    )
    source(
        "compose.assignment-append",
        lambda cmd: cmd.startswith("COMPOSE_PROJECT_NAME+=per57_review_1 "),
        lambda: _expr_mutation(
            ticket_guard,
            ticket_guard._overrides,
            "name != COMPOSE_ENV",
            ast.Constant(False),
        ),
    )
    for flag in sorted(ticket_guard.COMPOSE_VALUE_FLAGS):
        source(
            "compose.option-value." + flag,
            lambda cmd, flag=flag: f"-p per57_review_1 {flag} fixture exec" in cmd,
            lambda flag=flag: _set_member_mutation(
                ticket_guard, "COMPOSE_VALUE_FLAGS", flag
            ),
        )
    for flag in sorted(ticket_guard.CONTAINER_VALUE_FLAGS):
        source(
            "compose.container-option-value." + flag,
            lambda cmd, flag=flag: f"-p per57_review_1 exec {flag} -pother" in cmd,
            lambda flag=flag: _set_member_mutation(
                ticket_guard, "CONTAINER_VALUE_FLAGS", flag
            ),
        )
    for flag in ticket_guard.PUBLISH_FLAGS:
        source(
            "compose.publish-value." + flag,
            lambda cmd, flag=flag: (
                f"-p per57_review_1 run {flag} --project-name" in cmd
            ),
            lambda flag=flag: _set_member_mutation(ticket_guard, "PUBLISH_FLAGS", flag),
        )
    for command in ticket_guard.CONTAINER_COMMANDS:
        source(
            "compose.service-boundary." + command,
            lambda cmd, command=command: (
                f"-p per57_review_1 {command} web app --project-name other" in cmd
            ),
            lambda command=command: _set_member_mutation(
                ticket_guard, "CONTAINER_COMMANDS", command
            ),
        )
    for wrapper in sorted(ticket_guard.WRAPPERS):
        source(
            "compose.wrapper." + wrapper,
            lambda cmd, wrapper=wrapper: (
                cmd == f"{wrapper} COMPOSE_PROJECT_NAME=per57 make down"
            ),
            lambda wrapper=wrapper: _combine(
                _set_member_mutation(ticket_guard, "WRAPPERS", wrapper),
                _set_member_mutation(ticket_guard, "COMMAND_PREFIXES", wrapper)
                if wrapper in ticket_guard.COMMAND_PREFIXES
                else _empty_mutation(),
            ),
        )
    expression(
        "ticket.timezone",
        ticket_guard,
        ticket_guard.load,
        "verified_at.tzinfo is None",
        False,
        "ticket-naive-time",
    )
    expression(
        "ticket.url-host",
        ticket_guard,
        ticket_guard.issue_id,
        "url.hostname != LINEAR_HOST",
        False,
        "ticket-wrong-host",
    )
    expression(
        "ticket.url-workspace",
        ticket_guard,
        ticket_guard.issue_id,
        "workspace == LINEAR_WORKSPACE",
        True,
        "ticket-wrong-workspace",
    )
    expression(
        "ticket.url-identity",
        ticket_guard,
        ticket_guard.load,
        "issue_id(url) != identifier",
        False,
        "ticket-wrong-url-id",
    )
    add(
        "ticket.url-scheme",
        "issue_id and load HTTPS prerequisite",
        "ticket-http-url",
        _ticket_scheme_mutation,
    )
    add(
        "ticket.task-id-format",
        "TASK_ID record lookup key syntax",
        "ticket-bad-task-id",
        lambda: patch.object(ticket_guard, "TASK_ID", re.compile(r".+")),
    )
    add(
        "ticket.issue-id-format",
        "ISSUE_ID record and URI identity syntax",
        "ticket-bad-issue-id",
        lambda: patch.object(ticket_guard, "ISSUE_ID", re.compile(r"[A-Za-z0-9_-]+")),
    )
    add(
        "ticket.status-type",
        "TicketStatus closed status vocabulary",
        "ticket-bad-status",
        lambda: patch.object(
            ticket_guard, "TicketStatus", side_effect=lambda value: value
        ),
    )
    add(
        "policy.strict-shell-pending",
        "evaluate explicit pending fallback",
        "strict-ask-persists-pending-then-denies",
        lambda: _decision_mutation("PENDING", "M2-03"),
    )
    add(
        "policy.legacy-ask",
        "evaluate legacy ASK disposition",
        "legacy-ask-preserved",
        lambda: _decision_mutation("ASK", "M2-03"),
    )
    for tool in ("Bash", "Monitor"):
        kept = "MONITOR" if tool == "Bash" else "BASH"
        replacement = ast.parse(f"(ShellTool.{kept},)", mode="eval").body
        checks.append(
            GuardCheck(
                "review.shell-tool." + tool,
                "review_refusal shell tool recognition",
                lambda row, tool=tool: (
                    row.tool == tool
                    and row.variant.startswith("source-")
                    and row.arguments.get("command")
                    == "docker compose -p per57 down -v"
                ),
                lambda replacement=replacement: _expr_mutation(
                    ticket_guard,
                    ticket_guard.review_refusal,
                    "(ShellTool.BASH, ShellTool.MONITOR)",
                    replacement,
                ),
                "source " + tool + " cross-project refusal",
            )
        )
    from .per56_inventory import append_write_checks
    from .per56_sandbox import append_sandbox_checks
    from .confirm_inventory import append_confirm_checks
    from .shell_inventory import append_shell_checks
    from .hook_inventory import append_hook_checks
    from .turn7_inventory import append_turn7_checks

    append_write_checks(add, expression, checks)
    append_sandbox_checks(add, expression, checks)
    append_confirm_checks(add, expression, checks)
    append_shell_checks(add, expression, checks)
    append_hook_checks(add, expression, checks)
    append_turn7_checks(add, expression, checks)
    return tuple(checks)


def inventory() -> tuple[GuardCheck, ...]:
    """Only the checks required in both providers by Dinesh's turn-5 ruling."""
    return tuple(
        check
        for check in _declared_checks()
        if not check.name.startswith(("binding.", "sandbox."))
    )


def excluded_inventory() -> tuple[dict[str, Any], ...]:
    """Keep formerly mutated checks visible with their explicit external owners."""
    legacy = tuple(
        {
            "name": check.name,
            "source": check.source,
            "status": "excluded",
            "tickets": ["PER-56"]
            if check.name.startswith("sandbox.")
            else ["PER-62", "PER-64"],
            "owners": [
                "skills/rex/scripts/test_run_sandbox.py",
                ".github/workflows/check.yml",
            ]
            if check.name.startswith("sandbox.")
            else ["skills/rex/scripts/test_guard_binding.py"],
            "reason": "OS sandbox enforcement is owned by the Linux write sandbox job"
            if check.name.startswith("sandbox.")
            else "Session binding is owned by PER-62/PER-64",
        }
        for check in _declared_checks()
        if check.name.startswith(("binding.", "sandbox."))
    )
    from . import guard_scope

    return legacy + tuple(
        {"name": name, "source": name, **row}
        for name, row in guard_scope.entries().items()
        if row["status"] == "excluded"
    )


def equivalent_inventory() -> tuple[dict[str, Any], ...]:
    """Reviewed equivalent structural cuts; the survey enforces source binding."""
    data = json.loads(Path(__file__).with_name("mutation_equivalents.json").read_text())
    return tuple(
        {"name": "survey." + identifier, **row}
        for identifier, row in sorted(data["mutants"].items())
    )


def validate_entry(check: GuardCheck, rows: Iterable[Any]) -> None:
    if not check.source or not check.witness or not callable(check.mutate):
        raise AssertionError(f"guard inventory entry is incomplete: {check.name}")
    if not any(check.selector(row) for row in rows):
        raise AssertionError(f"guard inventory entry has no witness: {check.name}")


def validate_inventory(checks: Iterable[GuardCheck], rows: Iterable[Any]) -> None:
    materialized = tuple(checks)
    names = [item.name for item in materialized]
    if len(names) != len(set(names)):
        raise AssertionError("guard inventory has duplicate names")
    rowlist = tuple(rows)
    problems = []
    for check in materialized:
        try:
            validate_entry(check, rowlist)
        except AssertionError as error:
            problems.append(str(error))
    # Completeness anchors for the finite rule sets that tend to drift silently.
    from .guard_catalogue import validate_source_catalogue

    validate_source_catalogue(set(names))
    from . import guard_scope

    guard_scope.validate(set(names))
    from .shell_inventory import validate_source_snapshots

    validate_source_snapshots()
    nameset = set(names)
    required = {
        *(
            f"remote-grant.{field}"
            for field in ("ticket", "server", "method", "operation", "arguments")
        ),
        *(f"broker.read.protected.{name}" for name in guard_broker._PROTECTED),
        *(f"remote-method.read.{method}" for method in ticket_guard.LINEAR_READ_TOOLS),
        *(
            f"remote-method.create.{method}"
            for method in ticket_guard.LINEAR_CREATE_ISSUE_TOOLS
        ),
    }
    required.update(
        {
            *("remote-create.id-key." + key for key in ticket_guard.ISSUE_ID_KEYS),
            "remote-create.team",
            "remote-create.title",
            *("review.output.guard." + name for name in ticket_guard.GUARD_STATE_DIRS),
            *("review.write.tool." + str(tool) for tool in ticket_guard.FileTool),
            *("compose.alias." + name for name in ticket_guard.COMPOSE_COMMANDS),
            *("compose.engine." + name for name in ticket_guard.CONTAINER_ENGINES),
            *("compose.project-flag." + name for name in ticket_guard.PROJECT_FLAGS),
            *("compose.declaration." + name for name in ticket_guard.DECLARATIONS),
            *("compose.shell." + name for name in ticket_guard.SHELL_NAMES),
            *(
                "compose.option-value." + name
                for name in ticket_guard.COMPOSE_VALUE_FLAGS
            ),
            *(
                "compose.container-option-value." + name
                for name in ticket_guard.CONTAINER_VALUE_FLAGS
            ),
            *("compose.publish-value." + name for name in ticket_guard.PUBLISH_FLAGS),
            *(
                "compose.service-boundary." + name
                for name in ticket_guard.CONTAINER_COMMANDS
            ),
            *("compose.wrapper." + name for name in ticket_guard.WRAPPERS),
            *(
                "compose.script." + name
                for name in (
                    "eval",
                    "env-split-flag",
                    "env-split-value",
                    "dollar-script",
                    "backtick-script",
                )
            ),
            *(
                f"broker.read.open-flag.{flag}.{index}"
                for flag, count in (
                    ("O_RDONLY", 3),
                    ("O_DIRECTORY", 2),
                    ("O_NONBLOCK", 1),
                    ("O_NOFOLLOW", 3),
                )
                for index in range(count)
            ),
        }
    )
    from .per56_cases import PROTECTED_SOURCE, ANY_DEPTH_SOURCE

    required.update(
        {
            *("write.protected." + name for name in ticket_guard.PROTECTED),
            *("write.any-depth." + name for name in ticket_guard.ANY_DEPTH),
        }
    )
    if set(PROTECTED_SOURCE) != set(ticket_guard.PROTECTED) or set(
        ANY_DEPTH_SOURCE
    ) != set(ticket_guard.ANY_DEPTH):
        problems.append(
            "PER-56 protected fixture inventory differs from the merged source"
        )
    missing = required - nameset
    if missing:
        problems.append(f"omits checks: {sorted(missing)}")
    if problems:
        raise AssertionError("; ".join(problems))


def run_mutation_matrix(
    replay_module: ModuleType,
) -> dict[str, dict[str, tuple[str, ...]]]:
    """Run only the witness rows for each mutation, once for each provider.

    The caller runs the unmodified full provider suites first. A mutation is
    counted only when at least one selected row fails its independent oracle.
    Returns the exact failing case names for the review report.
    """
    checks = inventory()
    rows = tuple(replay_module.load_cases())
    validate_inventory(checks, rows)
    report: dict[str, dict[str, tuple[str, ...]]] = {}
    problems: dict[str, str] = {}
    for check in checks:
        selected = tuple(row for row in rows if check.selector(row))
        report[check.name] = {}
        for provider in ("claude", "codex"):
            parameters = inspect.signature(check.mutate).parameters.values()
            required = [
                item for item in parameters if item.default is inspect.Parameter.empty
            ]
            try:
                mutation = check.mutate(provider) if required else check.mutate()
                with mutation:
                    failures: list[str] = []
                    for row in selected:
                        try:
                            replay_module.assert_result(
                                row, replay_module.replay(row, provider)
                            )
                        except Exception:
                            failures.append(f"{row.id}/{row.variant}")
                    report[check.name][provider] = tuple(failures)
                    if not failures:
                        problems[check.name + "/" + provider] = (
                            "mutation remained green"
                        )
            except Exception as error:
                problems[check.name + "/" + provider] = (
                    f"mutation setup failed: {error}"
                )
    if problems:
        raise AssertionError(
            "guard inventory failures: " + json.dumps(problems, sort_keys=True)
        )
    return report
