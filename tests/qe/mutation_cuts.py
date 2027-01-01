"""Deterministic structural mutation cuts for shell and ticket-hook guards."""

from __future__ import annotations

import ast
from contextlib import contextmanager
from dataclasses import dataclass
import hashlib
import inspect
import json
import textwrap
import sys
from pathlib import Path
from enum import Enum
from types import CodeType
from collections.abc import Callable, Generator, Iterator
from types import FunctionType
from typing import Any, TypeGuard
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "skills/rex/scripts"))
import ticket_guard  # noqa: E402

try:
    from .guard_scope import _normalized
except ImportError:
    from guard_scope import _normalized


@dataclass(frozen=True, slots=True)
class MutationCut:
    id: str
    function: str
    line: int
    kind: str
    target: str
    globals: tuple[str, ...]
    source_fingerprint: str
    mutate: Callable[[], Any]


# Follow local helper references from the entry points. A new helper called by
# the classifier/hook is automatically surveyed, rather than inheriting coverage
# from a manually linked function name. Only `_write_limits` is an explicit
# boundary because it formats explanatory context; Compose policy helpers run
# through the normal reachable-function survey.
ROOT_FUNCTIONS = (
    "main",
    "hook",
    "session_ticket",
    "read_only",
    "_read_only_call",
    "safe_shell_options",
)
BOUNDARIES = {
    "_write_limits": "Explanatory context formatting; its callers and config validation are surveyed.",
}


def code_references(code: CodeType) -> set[str]:
    """Comprehensions/nested helpers also contain references to finite rules."""
    result = set(code.co_names)
    for value in code.co_consts:
        if isinstance(value, CodeType):
            result.update(code_references(value))
    return result


def discover_functions(
    module: Any = ticket_guard, roots: tuple[str, ...] = ROOT_FUNCTIONS
) -> tuple[tuple[str, FunctionType], ...]:
    available: dict[str, FunctionType] = {}
    methods: dict[str, list[str]] = {}
    for name, value in sorted(vars(module).items()):
        if isinstance(value, FunctionType) and value.__module__ == module.__name__:
            available[name] = value
        elif isinstance(value, type) and value.__module__ == module.__name__:
            for short, method in sorted(vars(value).items()):
                function = getattr(method, "__func__", method)
                if (
                    isinstance(function, FunctionType)
                    and function.__module__ == module.__name__
                ):
                    qualified = name + "." + short
                    available[qualified] = function
                    methods.setdefault(short, []).append(qualified)
    pending = list(roots)
    found: set[str] = set()
    while pending:
        name = pending.pop()
        if name in found or name in BOUNDARIES:
            continue
        if name not in available:
            raise AssertionError("survey root/helper is unavailable: " + name)
        found.add(name)
        for reference in code_references(available[name].__code__):
            if reference in available and reference not in BOUNDARIES:
                pending.append(reference)
            pending.extend(methods.get(reference, ()))
    return tuple((name, available[name]) for name in sorted(found))


FUNCTIONS = discover_functions()
SCOPE_FUNCTIONS = tuple("ticket_guard." + name for name, _ in FUNCTIONS)


def _dump(node: ast.AST) -> str:
    # ast.dump's empty-field defaults changed in 3.13. The normalized source
    # representation is stable across the supported Python versions.
    return json.dumps(_normalized(node), sort_keys=True, separators=(",", ":"))


def _annotation_node_ids(tree: ast.AST) -> set[int]:
    """Return AST identities in annotations, which do not affect guard logic."""
    roots: list[ast.AST] = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if node.returns is not None:
                roots.append(node.returns)
            roots.extend(
                arg.annotation for arg in node.args.posonlyargs if arg.annotation
            )
            roots.extend(arg.annotation for arg in node.args.args if arg.annotation)
            roots.extend(
                arg.annotation for arg in node.args.kwonlyargs if arg.annotation
            )
            if node.args.vararg and node.args.vararg.annotation:
                roots.append(node.args.vararg.annotation)
            if node.args.kwarg and node.args.kwarg.annotation:
                roots.append(node.args.kwarg.annotation)
        elif isinstance(node, ast.AnnAssign):
            roots.append(node.annotation)
    return {id(child) for root in roots for child in ast.walk(root)}


def _collection_member_candidate(
    node: ast.AST,
) -> TypeGuard[ast.Set | ast.Tuple | ast.List]:
    return (
        isinstance(node, (ast.Set, ast.Tuple, ast.List))
        and bool(node.elts)
        and (isinstance(node, ast.Set) or isinstance(node.ctx, ast.Load))
    )


def _stable_value(value: Any) -> Any:
    if hasattr(value, "value") and type(value).__module__ != "builtins":
        return [type(value).__name__, _stable_value(value.value)]
    if isinstance(value, dict):
        return [
            [_stable_value(k), _stable_value(v)]
            for k, v in sorted(value.items(), key=lambda item: repr(item[0]))
        ]
    if isinstance(value, (set, frozenset)):
        return sorted((_stable_value(item) for item in value), key=repr)
    if isinstance(value, (tuple, list)):
        return [_stable_value(item) for item in value]
    if hasattr(value, "long") and hasattr(value, "short"):
        return {"long": list(value.long), "short": value.short}
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    return repr(value)


def _source(function: FunctionType) -> str:
    return textwrap.dedent(inspect.getsource(function))


def _boolean_expression(node: ast.AST | None) -> bool:
    return (
        (isinstance(node, ast.Constant) and isinstance(node.value, bool))
        or isinstance(node, (ast.Compare, ast.BoolOp))
        or (isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not))
        or (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id in {"all", "any"}
        )
    )


def _locate(tree: ast.AST, index: int) -> ast.AST:
    return list(ast.walk(tree))[index]


def _slot(root: ast.AST, child: ast.AST) -> tuple[list[Any], int]:
    for parent in ast.walk(root):
        for _, value in ast.iter_fields(parent):
            if isinstance(value, list):
                for index, item in enumerate(value):
                    if item is child:
                        return value, index
    raise AssertionError("could not locate statement parent")


def _replace_child(root: ast.AST, child: ast.AST, replacement: ast.AST) -> None:
    for parent in ast.walk(root):
        for field, value in ast.iter_fields(parent):
            if value is child:
                setattr(parent, field, replacement)
                return
            if isinstance(value, list):
                for index, item in enumerate(value):
                    if item is child:
                        value[index] = replacement
                        return
    raise AssertionError("could not locate AST replacement target")


def _return_value(node: ast.Return) -> ast.expr:
    value = node.value
    if isinstance(value, ast.Constant):
        if isinstance(value.value, bool):
            return ast.Constant(value=not value.value)
        if isinstance(value.value, int):
            return ast.Constant(value=0 if value.value else 2)
        if value.value is None:
            return ast.Constant(value=True)
        return ast.Constant(value=None)
    if isinstance(value, (ast.Dict, ast.List, ast.Tuple, ast.Set)) or value is None:
        return ast.Constant(value=None if value is not None else True)
    return ast.Constant(value=None)


def _install_code(function: FunctionType, tree: ast.Module) -> Callable[[], None]:
    definition = tree.body[0]
    if not isinstance(definition, (ast.FunctionDef, ast.AsyncFunctionDef)):
        raise TypeError("source is not a function")
    definition.decorator_list = []
    module = ast.Module(
        [ast.parse("from __future__ import annotations").body[0], definition], []
    )
    code = compile(
        ast.fix_missing_locations(module), function.__code__.co_filename, "exec"
    )
    replacement = next(
        c
        for c in code.co_consts
        if isinstance(c, type(function.__code__)) and c.co_name == function.__name__
    )
    old = function.__code__
    function.__code__ = replacement
    return lambda: setattr(function, "__code__", old)


def _ast_mutation(
    function: FunctionType, ast_index: int, kind: str, operand: int = -1
) -> Any:
    @contextmanager
    def active() -> Generator[None, None, None]:
        tree = ast.parse(_source(function))
        node = _locate(tree, ast_index)
        if kind.startswith(("if-", "ifexp-", "while-", "match-", "comprehension-")):
            truth = kind.endswith("true")
            field = "guard" if kind.startswith("match-") else "test"
            if kind.startswith("comprehension-"):
                assert isinstance(node, ast.comprehension)
                node.ifs[operand] = ast.Constant(value=truth)
            else:
                setattr(node, field, ast.Constant(value=truth))
        elif kind == "boolean-neutral":
            assert isinstance(node, ast.BoolOp)
            node.values[operand] = ast.Constant(value=isinstance(node.op, ast.And))
        elif kind.startswith("compare-return-"):
            assert isinstance(node, ast.Return)
            node.value = ast.Constant(value=kind.endswith("true"))
        elif kind in {"compare-false", "compare-true"}:
            _replace_child(tree, node, ast.Constant(value=kind.endswith("true")))
        elif kind == "swap-all-any":
            assert isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
            node.func.id = "any" if node.func.id == "all" else "all"
        elif kind == "return-replacement":
            assert isinstance(node, ast.Return)
            node.value = _return_value(node)
        elif kind == "drop-dict-entry":
            assert isinstance(node, ast.Dict)
            del node.keys[operand]
            del node.values[operand]
        elif kind == "drop-literal-member":
            assert isinstance(node, (ast.Set, ast.Tuple, ast.List))
            del node.elts[operand]
            # Python's AST has no empty-set literal (``set()`` is the syntax
            # for it). Replace the emptied node so the mutation stays valid.
            if isinstance(node, ast.Set) and not node.elts:
                _replace_child(
                    tree,
                    node,
                    ast.Call(
                        func=ast.Name(id="set", ctx=ast.Load()), args=[], keywords=[]
                    ),
                )
        elif kind == "drop-constructor-member":
            assert isinstance(node, ast.Call) and len(node.args) == 1
            collection = node.args[0]
            assert isinstance(collection, (ast.Set, ast.Tuple, ast.List))
            del collection.elts[operand]
            if isinstance(collection, ast.Set) and not collection.elts:
                node.args[0] = ast.Call(
                    func=ast.Name(id="set", ctx=ast.Load()), args=[], keywords=[]
                )
        elif kind == "drop-membership-character":
            assert isinstance(node, ast.Compare)
            value = node.comparators[0]
            assert isinstance(value, ast.Constant) and isinstance(value.value, str)
            value.value = value.value[:operand] + value.value[operand + 1 :]
        elif kind in {"assign-false", "assign-true"}:
            assert isinstance(node, (ast.Assign, ast.AnnAssign))
            node.value = ast.Constant(value=kind.endswith("true"))
        elif kind == "drop-enum-member":
            assert isinstance(node, ast.Call) and len(node.args) == 1
            enum_expr = node.args[0]
            assert isinstance(enum_expr, ast.Name)
            enum_class = function.__globals__[enum_expr.id]
            member = list(enum_class)[operand]
            node.args[0] = ast.GeneratorExp(
                elt=ast.Name(id="__guard_enum_item", ctx=ast.Load()),
                generators=[
                    ast.comprehension(
                        target=ast.Name(id="__guard_enum_item", ctx=ast.Store()),
                        iter=ast.Name(id=enum_expr.id, ctx=ast.Load()),
                        ifs=[
                            ast.Compare(
                                left=ast.Name(id="__guard_enum_item", ctx=ast.Load()),
                                ops=[ast.IsNot()],
                                comparators=[
                                    ast.Attribute(
                                        value=ast.Name(id=enum_expr.id, ctx=ast.Load()),
                                        attr=member.name,
                                        ctx=ast.Load(),
                                    )
                                ],
                            )
                        ],
                        is_async=0,
                    )
                ],
            )
        elif kind == "drop-set-string-character":
            assert isinstance(node, ast.Call) and node.args
            value = node.args[0]
            assert isinstance(value, ast.Constant) and isinstance(value.value, str)
            value.value = value.value[:operand] + value.value[operand + 1 :]
        elif kind.startswith("drop-"):
            values, position = _slot(tree, node)
            if len(values) == 1 and isinstance(
                node, (ast.Raise, ast.AugAssign, ast.Expr)
            ):
                values[position] = ast.Pass()
            else:
                del values[position]
        else:
            raise ValueError(kind)
        restore = _install_code(function, tree)
        try:
            yield
        finally:
            restore()

    return active()


def _constant_cuts() -> Iterator[tuple[str, str, str, Callable[[], Any], str]]:
    """Freeze top-level tuples/sets, nested frozensets/dicts and BadFlags."""
    referenced = set().union(
        *(code_references(function.__code__) for _, function in FUNCTIONS)
    )
    membership_names = {
        comparator.id
        for _, function in FUNCTIONS
        for node in ast.walk(ast.parse(_source(function)))
        if isinstance(node, ast.Compare)
        for operator, comparator in zip(node.ops, node.comparators)
        if isinstance(operator, (ast.In, ast.NotIn))
        and isinstance(comparator, ast.Name)
    }
    for name, value in sorted(vars(ticket_guard).items()):
        if (
            name not in referenced
            or name.startswith("__")
            or not name.lstrip("_").isupper()
        ):
            continue
        if isinstance(value, str) and name in membership_names:
            for index, member in enumerate(value):
                changed = value[:index] + value[index + 1 :]
                yield (
                    name,
                    f"{name}[{index}]={member!r}",
                    "finite-character",
                    lambda n=name, v=changed: patch.object(ticket_guard, n, v),
                    json.dumps(value),
                )
        elif isinstance(value, (tuple, frozenset)) and value:
            members = (
                list(value)
                if isinstance(value, tuple)
                else sorted(value, key=lambda item: repr(_stable_value(item)))
            )
            for index, member in enumerate(members):
                replacement = type(value)(
                    item for i, item in enumerate(members) if i != index
                )
                target = f"{name}[{index}]={getattr(member, 'value', member)!r}"
                yield (
                    name,
                    target,
                    "finite-member",
                    lambda n=name, v=replacement: patch.object(ticket_guard, n, v),
                    json.dumps(_stable_value(value), sort_keys=True),
                )
        elif isinstance(value, dict):
            for key, nested in sorted(value.items(), key=lambda item: repr(item[0])):
                if isinstance(nested, (tuple, frozenset)):
                    members = (
                        list(nested)
                        if isinstance(nested, tuple)
                        else sorted(nested, key=lambda item: repr(_stable_value(item)))
                    )
                    for index, member in enumerate(members):
                        new = dict(value)
                        new[key] = type(nested)(
                            item for i, item in enumerate(members) if i != index
                        )
                        target = f"{name}[{getattr(key, 'value', key)!r}][{index}]={member!r}"
                        yield (
                            name,
                            target,
                            "finite-nested-member",
                            lambda n=name, v=new: patch.object(ticket_guard, n, v),
                            json.dumps(_stable_value(value), sort_keys=True),
                        )
                elif hasattr(nested, "long") and hasattr(nested, "short"):
                    for kind, members in (
                        ("long", nested.long),
                        ("short", nested.short),
                    ):
                        for index, member in enumerate(members):
                            new = dict(value)
                            if kind == "long":
                                changed = type(nested)(
                                    tuple(
                                        x for i, x in enumerate(members) if i != index
                                    ),
                                    nested.short,
                                )
                            else:
                                changed = type(nested)(
                                    nested.long,
                                    "".join(
                                        x for i, x in enumerate(members) if i != index
                                    ),
                                )
                            new[key] = changed
                            target = f"{name}[{getattr(key, 'value', key)!r}].{kind}[{index}]={member!r}"
                            yield (
                                name,
                                target,
                                "finite-flag-member",
                                lambda n=name, v=new: patch.object(ticket_guard, n, v),
                                json.dumps(_stable_value(value), sort_keys=True),
                            )
                else:
                    new = {k: v for k, v in value.items() if k != key}
                    yield (
                        name,
                        f"{name}[{key!r}]",
                        "finite-dict-member",
                        lambda n=name, v=new: patch.object(ticket_guard, n, v),
                        json.dumps(_stable_value(value), sort_keys=True),
                    )
        elif hasattr(value, "long") and hasattr(value, "short"):
            for kind, members in (("long", value.long), ("short", value.short)):
                for index, member in enumerate(members):
                    if kind == "long":
                        changed = type(value)(
                            tuple(x for i, x in enumerate(members) if i != index),
                            value.short,
                        )
                    else:
                        changed = type(value)(
                            value.long,
                            "".join(x for i, x in enumerate(members) if i != index),
                        )
                    yield (
                        name,
                        f"{name}.{kind}[{index}]={member!r}",
                        "finite-flag-member",
                        lambda n=name, v=changed: patch.object(ticket_guard, n, v),
                        json.dumps(_stable_value(value), sort_keys=True),
                    )


def cuts() -> tuple[MutationCut, ...]:
    """Generate content-addressed, deterministic AST and finite-list cuts."""
    result: list[MutationCut] = []
    ids: set[str] = set()

    def append(
        function: str,
        line: int,
        kind: str,
        target: str,
        occurrence: int,
        globals_: tuple[str, ...],
        fingerprint: str,
        factory: Callable[[], Any],
    ) -> None:
        identity = f"ticket_guard.{function}\0{kind}\0{target}\0{occurrence}"
        cut_id = hashlib.sha256(identity.encode()).hexdigest()[:24]
        if cut_id in ids:
            raise AssertionError(f"duplicate cut id {cut_id}")
        ids.add(cut_id)
        result.append(
            MutationCut(
                cut_id,
                f"ticket_guard.{function}",
                line,
                kind,
                target,
                globals_,
                fingerprint,
                factory,
            )
        )

    for name, function in FUNCTIONS:
        tree = ast.parse(_source(function))
        normalized = json.dumps(_normalized(tree), sort_keys=True)
        fingerprint = hashlib.sha256(normalized.encode()).hexdigest()
        globals_ = tuple(
            sorted(set(function.__code__.co_names) & set(function.__globals__))
        )
        occurrence: dict[tuple[str, str], int] = {}
        annotation_ids = _annotation_node_ids(tree)
        for index, node in enumerate(ast.walk(tree)):
            in_annotation = id(node) in annotation_ids
            edits: list[tuple[str, str, int]] = []
            if isinstance(node, ast.If):
                edits += [
                    ("if-false", _dump(node.test), -1),
                    ("if-true", _dump(node.test), -1),
                ]
            elif isinstance(node, ast.IfExp):
                edits += [
                    ("ifexp-false", _dump(node.test), -1),
                    ("ifexp-true", _dump(node.test), -1),
                ]
            elif isinstance(node, ast.While):
                edits.append(("while-false", _dump(node.test), -1))
            elif isinstance(node, ast.match_case) and node.guard is not None:
                edits += [
                    ("match-false", _dump(node.guard), -1),
                    ("match-true", _dump(node.guard), -1),
                ]
            elif isinstance(node, ast.comprehension):
                for j, condition in enumerate(node.ifs):
                    edits += [
                        ("comprehension-false", _dump(condition), j),
                        ("comprehension-true", _dump(condition), j),
                    ]
            elif isinstance(node, ast.BoolOp):
                edits += [
                    ("boolean-neutral", _dump(child), j)
                    for j, child in enumerate(node.values)
                ]
            elif isinstance(node, ast.Compare):
                edits += [
                    ("compare-false", _dump(node), -1),
                    ("compare-true", _dump(node), -1),
                ]
                if (
                    len(node.ops) == 1
                    and isinstance(node.ops[0], (ast.In, ast.NotIn))
                    and isinstance(node.comparators[0], ast.Constant)
                    and isinstance(node.comparators[0].value, str)
                ):
                    edits += [
                        (
                            "drop-membership-character",
                            _dump(node) + f" character[{j}]",
                            j,
                        )
                        for j in range(len(node.comparators[0].value))
                    ]
            elif isinstance(node, ast.Return) and isinstance(node.value, ast.Compare):
                edits += [
                    ("compare-return-false", _dump(node.value), -1),
                    ("compare-return-true", _dump(node.value), -1),
                ]
            elif isinstance(node, ast.Return):
                edits.append(("return-replacement", _dump(node), -1))
            elif isinstance(node, (ast.Assign, ast.AnnAssign)) and _boolean_expression(
                node.value
            ):
                edits += [
                    ("assign-true" if truth else "assign-false", _dump(node), -1)
                    for truth in (False, True)
                    if not (
                        isinstance(node.value, ast.Constant)
                        and node.value.value is truth
                    )
                ]
            elif (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "tuple"
                and len(node.args) == 1
                and isinstance(node.args[0], ast.Name)
                and isinstance(function.__globals__.get(node.args[0].id), type)
                and issubclass(function.__globals__[node.args[0].id], Enum)
            ):
                enum_class = function.__globals__[node.args[0].id]
                edits += [
                    (
                        "drop-enum-member",
                        f"{_dump(node)} member[{member.name}]",
                        index,
                    )
                    for index, member in enumerate(enum_class)
                ]
            elif (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "set"
                and node.args
                and isinstance(node.args[0], ast.Constant)
                and isinstance(node.args[0].value, str)
            ):
                value = node.args[0].value
                edits += [
                    (
                        "drop-set-string-character",
                        f"{_dump(node)} character[{j}]={character!r}",
                        j,
                    )
                    for j, character in enumerate(value)
                ]
            elif (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id in {"all", "any"}
            ):
                edits.append(("swap-all-any", _dump(node), -1))
            elif isinstance(node, ast.Dict):
                edits += [
                    ("drop-dict-entry", _dump(node), j) for j in range(len(node.keys))
                ]
            elif _collection_member_candidate(node):
                edits += [
                    ("drop-literal-member", _dump(node) + f" member[{j}]", j)
                    for j in range(len(node.elts))
                ]
            elif (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id in {"list", "tuple", "set", "frozenset"}
                and len(node.args) == 1
                and isinstance(node.args[0], (ast.Set, ast.Tuple, ast.List))
                and node.args[0].elts
            ):
                edits += [
                    ("drop-constructor-member", _dump(node) + f" member[{j}]", j)
                    for j in range(len(node.args[0].elts))
                ]
            elif isinstance(node, ast.Raise):
                edits.append(("drop-raise", _dump(node), -1))
            elif isinstance(node, ast.AugAssign):
                edits.append(("drop-augassign", _dump(node), -1))
            elif isinstance(node, ast.Expr) and isinstance(node.value, ast.Call):
                action = (
                    node.value.func.attr
                    if isinstance(node.value.func, ast.Attribute)
                    else ""
                )
                edits.append(
                    (
                        "drop-append"
                        if action in {"append", "extend", "update", "add"}
                        else "drop-call",
                        _dump(node),
                        -1,
                    )
                )
            for kind, target, operand in edits:
                key = kind, target
                count = occurrence.get(key, 0)
                occurrence[key] = count + 1
                if in_annotation:
                    continue
                append(
                    name,
                    getattr(node, "lineno", function.__code__.co_firstlineno),
                    kind,
                    target,
                    count,
                    globals_,
                    fingerprint,
                    lambda f=function, i=index, k=kind, o=operand: _ast_mutation(
                        f, i, k, o
                    ),
                )
    for constant, target, kind, factory, fingerprint in _constant_cuts():
        append(constant, 0, kind, target, 0, (constant,), fingerprint, factory)
    return tuple(sorted(result, key=lambda cut: cut.id))
