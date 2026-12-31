"""Independent mutations for the read-only shell classifier and policy boundary."""

from __future__ import annotations

import ast
from contextlib import contextmanager, ExitStack
import inspect
import sys
import textwrap
from types import FunctionType, ModuleType
from typing import Any, Callable, ContextManager, Generator
from unittest.mock import patch

import guard_policy
import ticket_guard

try:
    from . import shell_cases as source
except ImportError:
    import shell_cases as source


def _replace_expression(
    module: ModuleType,
    function: Callable[..., Any],
    expression: str,
    replacement: ast.expr,
    *,
    occurrence: int = 0,
) -> ContextManager[Any]:
    assert isinstance(function, FunctionType)
    tree = ast.parse(textwrap.dedent(inspect.getsource(function)))
    target = next(
        node
        for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    )
    canonical = ast.unparse(ast.parse(expression, mode="eval").body)
    candidates = [
        node
        for node in ast.walk(target)
        if isinstance(node, ast.expr) and ast.unparse(node) == canonical
    ]
    candidates.sort(key=lambda node: (node.lineno, node.col_offset))
    if len(candidates) <= occurrence:
        raise AssertionError(
            f"stale shell inventory expression {canonical!r} in {function.__qualname__}"
        )
    original = candidates[occurrence]

    class Replace(ast.NodeTransformer):
        done = False

        def visit(self, node: ast.AST) -> ast.AST | None:
            if node is original and not self.done:
                self.done = True
                return replacement
            return super().visit(node)

    rewritten = Replace().visit(tree)
    assert isinstance(rewritten, ast.Module)
    namespace = dict(function.__globals__)
    exec(
        compile(ast.fix_missing_locations(rewritten), "<shell-rule-mutation>", "exec"),
        namespace,
    )
    mutated = namespace[function.__name__]
    owner: Any = module
    if "." in function.__qualname__:
        owner = getattr(module, function.__qualname__.split(".")[0])
    if module is guard_policy and function.__name__ == "evaluate":

        @contextmanager
        def aliases() -> Generator[None, None, None]:
            try:
                from . import operation_replay
            except ImportError:
                import operation_replay
            with ExitStack() as stack:
                stack.enter_context(patch.object(owner, function.__name__, mutated))
                stack.enter_context(patch.object(operation_replay, "evaluate", mutated))
                yield

        return aliases()
    return patch.object(owner, function.__name__, mutated)


def _drop_statement(
    function: Callable[..., Any], statement: str
) -> ContextManager[Any]:
    """Remove one side-effect statement from a guard function's parsed body."""
    assert isinstance(function, FunctionType)
    tree = ast.parse(textwrap.dedent(inspect.getsource(function)))
    matches = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.stmt) and ast.unparse(node) == statement
    ]
    if len(matches) != 1:
        raise AssertionError(
            f"stale shell inventory statement {statement!r}: found {len(matches)}"
        )
    target = matches[0]

    class Drop(ast.NodeTransformer):
        def visit_Expr(self, node: ast.Expr) -> ast.stmt | None:
            if node is target:
                return ast.Pass()
            self.generic_visit(node)
            return node

    rewritten = Drop().visit(tree)
    assert isinstance(rewritten, ast.Module)
    namespace = dict(function.__globals__)
    exec(
        compile(ast.fix_missing_locations(rewritten), "<shell-statement-cut>", "exec"),
        namespace,
    )
    module = sys.modules[function.__module__]
    return patch.object(module, function.__name__, namespace[function.__name__])


def _replace_if_test(
    function: Callable[..., Any],
    expression: str,
    replacement: ast.expr,
) -> ContextManager[Any]:
    """Replace a specific if/elif test without matching assignment names."""
    assert isinstance(function, FunctionType)
    tree = ast.parse(textwrap.dedent(inspect.getsource(function)))
    canonical = ast.unparse(ast.parse(expression, mode="eval").body)
    matches = [
        node.test
        for node in ast.walk(tree)
        if isinstance(node, ast.If) and ast.unparse(node.test) == canonical
    ]
    if len(matches) != 1:
        raise AssertionError(
            f"stale shell inventory if test {canonical!r}: found {len(matches)}"
        )
    target = matches[0]

    class Replace(ast.NodeTransformer):
        def visit_If(self, node: ast.If) -> ast.AST:
            if node.test is target:
                node.test = replacement
                return node
            return self.generic_visit(node)

    rewritten = Replace().visit(tree)
    assert isinstance(rewritten, ast.Module)
    namespace = dict(function.__globals__)
    exec(
        compile(ast.fix_missing_locations(rewritten), "<shell-if-cut>", "exec"),
        namespace,
    )
    module = sys.modules[function.__module__]
    return patch.object(module, function.__name__, namespace[function.__name__])


def _member_removed(
    owner: ModuleType, attribute: str, member: str, *, as_tuple: bool = False
) -> ContextManager[Any]:
    current = getattr(owner, attribute)
    if member not in current:
        raise AssertionError(
            f"shell inventory member disappeared: {attribute}.{member}"
        )
    values = [item for item in current if item != member]
    return patch.object(
        owner, attribute, tuple(values) if as_tuple else frozenset(values)
    )


def _bad_flag_removed(
    utility: ticket_guard.Utility, *, long: str = "", short: str = ""
) -> ContextManager[Any]:
    current = ticket_guard.UTILITY_BAD_FLAGS[utility]
    if long and long not in current.long:
        raise AssertionError(f"shell inventory flag disappeared: {utility}.{long}")
    if short and short not in current.short:
        raise AssertionError(f"shell inventory flag disappeared: {utility}.-{short}")
    replacement = ticket_guard.BadFlags(
        tuple(flag for flag in current.long if flag != long),
        "".join(flag for flag in current.short if flag != short),
    )
    mapping = dict(ticket_guard.UTILITY_BAD_FLAGS)
    mapping[utility] = replacement
    return patch.object(ticket_guard, "UTILITY_BAD_FLAGS", mapping)


@contextmanager
def _forge_action_added() -> Generator[None, None, None]:
    current: dict[ticket_guard.Program, frozenset[tuple[str, ...]]] = dict(
        ticket_guard.FORGE_READS
    )
    current[ticket_guard.Program.GH] = current[ticket_guard.Program.GH] | {
        ("pr", "merge")
    }
    with patch.object(ticket_guard, "FORGE_READS", current):
        yield


@contextmanager
def _simple_name_denied(name: str) -> Generator[None, None, None]:
    original = ticket_guard._simple_read

    def changed(words: list[str]) -> bool:
        return False if words and words[0] == name else original(words)

    with patch.object(ticket_guard, "_simple_read", changed):
        yield


@contextmanager
def _git_read_denied(name: str) -> Generator[None, None, None]:
    original = ticket_guard._git_reads

    def changed(words: list[str]) -> bool:
        return False if words and words[0] == name else original(words)

    with patch.object(ticket_guard, "_git_reads", changed):
        yield


@contextmanager
def _git_prefix_denied(name: str) -> Generator[None, None, None]:
    original = ticket_guard._git_reads

    def changed(words: list[str]) -> bool:
        return False if words and words[0] == name else original(words)

    with patch.object(ticket_guard, "_git_reads", changed):
        yield


@contextmanager
def _forge_action_removed(
    program: ticket_guard.Program, action: tuple[str, ...]
) -> Generator[None, None, None]:
    current: dict[ticket_guard.Program, frozenset[tuple[str, ...]]] = dict(
        ticket_guard.FORGE_READS
    )
    current[program] = frozenset(item for item in current[program] if item != action)
    with patch.object(ticket_guard, "FORGE_READS", current):
        yield


def _bad_flags_without(
    value: ticket_guard.BadFlags,
    *,
    long: str = "",
    short: str = "",
    aliases: tuple[str, ...] = (),
) -> ticket_guard.BadFlags:
    removed = {long, *aliases} if long else set(aliases)
    return ticket_guard.BadFlags(
        tuple(item for item in value.long if item not in removed),
        "".join(item for item in value.short if item != short),
    )


@contextmanager
def _alternate_operators_disabled() -> Generator[None, None, None]:
    """Cut compound rejection and the same invariant's token-splitting fallback.

    Removing the early refusal alone still rejects via an empty segment or lone
    ampersand. Treat a recognized compound as one separator to expose this cut.
    """
    function = ticket_guard.simple_commands
    tree = ast.parse(textwrap.dedent(inspect.getsource(function)))
    found = 0
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Compare)
            and ast.unparse(node) == "operator in ('|&', ';;', ';&', ';|')"
        ):
            node.left = ast.Constant(value="disabled")
            found += 1
        if (
            isinstance(node, ast.Assign)
            and len(node.targets) == 1
            and isinstance(node.targets[0], ast.Name)
            and node.targets[0].id == "operator"
            and isinstance(node.value, ast.Name)
            and node.value.id == "char"
        ):
            node.value = ast.parse(
                "operator if operator in ('|&', ';;', ';&', ';|') else char",
                mode="eval",
            ).body
            found += 1
    if found != 2:
        raise AssertionError("compound operator rejection/fallback source changed")
    namespace = dict(function.__globals__)
    exec(
        compile(ast.fix_missing_locations(tree), "<compound-operator-cut>", "exec"),
        namespace,
    )
    with patch.object(ticket_guard, "simple_commands", namespace[function.__name__]):
        yield


def _utility_flag_removed(
    utility: ticket_guard.Utility,
    *,
    long: str = "",
    short: str = "",
    aliases: tuple[str, ...] = (),
) -> ContextManager[Any]:
    values = dict(ticket_guard.UTILITY_BAD_FLAGS)
    values[utility] = _bad_flags_without(
        values[utility], long=long, short=short, aliases=aliases
    )
    return patch.object(ticket_guard, "UTILITY_BAD_FLAGS", values)


@contextmanager
def _unknown_program_allowed() -> Generator[None, None, None]:
    original = ticket_guard._simple_read

    def changed(words: list[str]) -> bool:
        return True if words and words[0] == "curl" else original(words)

    with patch.object(ticket_guard, "_simple_read", changed):
        yield


def append_shell_checks(
    add: Callable[..., None], expression: Callable[..., None], checks: list[Any]
) -> None:
    """Add each classifier cut with a policy row that depends on that exact rule."""
    del expression, checks
    validate_source_snapshots()

    def cut(
        name: str,
        source: str,
        witness: str | tuple[str, ...],
        mutation: Callable[[], ContextManager[Any]],
    ) -> None:
        add("shell." + name, source, witness, mutation)

    # The exact unsafe-character and quoting gates. Each row uses just the
    # character under test, so one removed character makes that command read-only.
    character_rows = {
        "\\": "backslash",
        "$": "dollar-expansion",
        "`": "backtick",
        "<": "less-than",
        ">": "write-redirection",
        "(": "open-parenthesis",
        ")": "close-parenthesis",
        "{": "open-brace",
        "}": "close-brace",
        "*": "asterisk",
        "?": "question-glob",
        "[": "open-square",
        "#": "comment",
    }
    for character in source.UNSAFE_UNQUOTED_SOURCE:
        label = character_rows[character]
        cut(
            "simple.unquoted." + label,
            "ticket_guard.simple_commands UNSAFE_UNQUOTED membership "
            + repr(character),
            "shell-" + label,
            lambda character=character: _member_removed(
                ticket_guard, "UNSAFE_UNQUOTED", character
            ),
        )
    double_rows = {
        "\\": "double-quoted-backslash",
        "$": "double-quoted-expansion",
        "`": "double-quoted-backtick",
    }
    for character in source.UNSAFE_DOUBLE_QUOTED_SOURCE:
        cut(
            "simple.double-quoted." + repr(character),
            "ticket_guard.simple_commands UNSAFE_DOUBLE_QUOTED membership "
            + repr(character),
            "shell-" + double_rows[character],
            lambda character=character: _member_removed(
                ticket_guard, "UNSAFE_DOUBLE_QUOTED", character
            ),
        )
    cut(
        "simple.multiline-control",
        "ticket_guard.simple_commands printable-command gate",
        "shell-newline",
        lambda: _replace_expression(
            ticket_guard,
            ticket_guard.simple_commands,
            "not command.replace('\\t', ' ').isprintable()",
            ast.Constant(value=False),
        ),
    )
    cut(
        "simple.quote-closure",
        "ticket_guard.simple_commands closes a quoted segment only at its matching quote",
        "shell-closed-empty-quote-redirection",
        lambda: _replace_expression(
            ticket_guard,
            ticket_guard.simple_commands,
            "char == quote",
            ast.Constant(value=False),
        ),
    )
    cut(
        "simple.quote-context",
        "ticket_guard.simple_commands applies quote-context handling only inside a quote",
        (
            "shell-single-quoted-backslash",
            "shell-single-quoted-dollar",
            "shell-single-quoted-less-than",
            "shell-double-quoted-less-than",
        ),
        lambda: _replace_if_test(
            ticket_guard.simple_commands,
            "quote",
            ast.Constant(value=False),
        ),
    )
    cut(
        "simple.quote-opener",
        "ticket_guard.simple_commands recognizes quote openers before shell metacharacters",
        (
            "shell-single-quoted-dollar",
            "shell-single-quoted-less-than",
            "shell-double-quoted-less-than",
        ),
        lambda: _replace_if_test(
            ticket_guard.simple_commands,
            'char in "\'\\""',
            ast.Constant(value=False),
        ),
    )
    cut(
        "simple.nonempty-segments",
        "ticket_guard.simple_commands rejects empty leading/trailing/middle operator segments",
        tuple(
            "shell-empty-" + position + "-" + operator
            for position in ("leading", "trailing", "middle")
            for operator in ("pipe", "semicolon", "and", "or")
        ),
        lambda: _replace_expression(
            ticket_guard,
            ticket_guard.simple_commands,
            "all(words)",
            ast.Call(
                func=ast.Name(id="any", ctx=ast.Load()),
                args=[ast.Name(id="words", ctx=ast.Load())],
                keywords=[],
            ),
        ),
    )
    cut(
        "simple.check-every-segment",
        "ticket_guard.simple_commands retains each segment before classifying all commands",
        "shell-branch-delete-before-read",
        lambda: _drop_statement(
            ticket_guard.simple_commands,
            "segments.append(current)",
        ),
    )
    cut(
        "simple.background-operator",
        "ticket_guard.simple_commands rejects lone background ampersand",
        "shell-background-operator",
        lambda: _replace_expression(
            ticket_guard,
            ticket_guard.simple_commands,
            "char == '&'",
            ast.Constant(value=False),
        ),
    )
    cut(
        "simple.alternate-operators",
        "ticket_guard.simple_commands compound rejection and redundant split fallback",
        ("shell-case-terminator", "shell-case-fallthrough"),
        _alternate_operators_disabled,
    )
    cut(
        "simple.logical-operator-splitting",
        "ticket_guard.simple_commands preserves && and || as two-character operators",
        ("shell-compound-and", "shell-compound-or"),
        lambda: _replace_expression(
            ticket_guard,
            ticket_guard.simple_commands,
            "operator not in ('&&', '||')",
            ast.Constant(value=True),
        ),
    )
    cut(
        "simple.stderr-redirection",
        "ticket_guard.simple_commands DISCARD_STDERR handling",
        "shell-read-discard-stderr",
        lambda: patch.object(
            ticket_guard, "DISCARD_STDERR", "2>/devnull-never-matches"
        ),
    )
    cut(
        "simple.stderr-redirection-boundary",
        "ticket_guard.simple_commands recognizes stderr redirection only with a token boundary",
        "shell-stderr-redirection-joined-suffix",
        lambda: _replace_expression(
            ticket_guard,
            ticket_guard.simple_commands,
            "command[index + len(DISCARD_STDERR):][:1] in ('', *WORD_BREAKS)",
            ast.Constant(value=True),
        ),
    )
    cut(
        "simple.stderr-redirection-prefix-boundary",
        "ticket_guard.simple_commands recognizes stderr redirection only at a token boundary",
        "shell-stderr-redirection-joined-prefix",
        lambda: _replace_expression(
            ticket_guard,
            ticket_guard.simple_commands,
            "not index or command[index - 1] in WORD_BREAKS",
            ast.Constant(value=True),
        ),
    )

    # Program and per-utility command classifications.
    for utility in source.UTILITY_SOURCE:
        cut(
            "utility.member." + utility,
            "ticket_guard._simple_read Utility member " + utility,
            "shell-utility-" + utility,
            lambda utility=utility: _simple_name_denied(utility),
        )
    for program in source.PROGRAM_SOURCE:
        if program == "git":
            witness = "shell-git-status"
        else:
            action = next(
                action for name, action in source.FORGE_READS_SOURCE if name == program
            )
            witness = "shell-forge-" + program + "-" + action.replace(" ", "-")
        cut(
            "program.member." + program,
            "ticket_guard._simple_read Program member " + program,
            witness,
            lambda program=program: _simple_name_denied(program),
        )
    for command in source.GIT_READ_SOURCE:
        cut(
            "git.subcommand." + command,
            "ticket_guard.GitRead member " + command,
            "shell-git-" + command,
            lambda command=command: _git_read_denied(command),
        )
    cut(
        "git.prefix.no-pager",
        "ticket_guard._git_reads --no-pager prefix",
        "shell-git-prefix-no-pager",
        lambda: _git_prefix_denied("--no-pager"),
    )
    cut(
        "git.prefix.directory",
        "ticket_guard._git_reads -C directory prefix",
        "shell-git-prefix-directory",
        lambda: _git_prefix_denied("-C"),
    )
    for program, action in source.FORGE_READS_SOURCE:
        action_pair = tuple(action.split())
        cut(
            "forge.action." + program + "." + action.replace(" ", "."),
            "ticket_guard.FORGE_READS member " + program + ":" + action,
            "shell-forge-" + program + "-" + action.replace(" ", "-"),
            lambda program=program, action_pair=action_pair: _forge_action_removed(
                ticket_guard.Program(program), action_pair
            ),
        )
    for utility, flag, command in source.UTILITY_BAD_FLAGS_SOURCE:
        aliases = tuple(
            other
            for name, other, _ in source.UTILITY_BAD_FLAGS_SOURCE
            if name == utility and other.startswith(flag) and other != flag
        )
        suffix = flag.lstrip("-").replace("=", "value")
        cut(
            "utility.badflag." + utility + "." + suffix,
            "ticket_guard.UTILITY_BAD_FLAGS[" + utility + "] member " + flag,
            "shell-badflag-" + utility + "-" + suffix,
            lambda utility=utility, flag=flag, aliases=aliases: _utility_flag_removed(
                ticket_guard.Utility(utility), long=flag, aliases=aliases
            ),
        )
    for utility, flag, command in source.UTILITY_BAD_SHORT_FLAGS_SOURCE:
        cut(
            "utility.badflag." + utility + ".short." + flag,
            "ticket_guard.UTILITY_BAD_FLAGS[" + utility + "] short member -" + flag,
            "shell-badflag-" + utility + "-" + flag,
            lambda utility=utility, flag=flag: _utility_flag_removed(
                ticket_guard.Utility(utility), short=flag
            ),
        )
    cut(
        "badflag.long-name-minimum",
        "ticket_guard.BadFlags.found_in requires a long option name longer than --",
        ("shell-rg-end-of-options", "shell-git-end-of-options"),
        lambda: _replace_expression(
            ticket_guard,
            ticket_guard.BadFlags.found_in,
            "len(name) > 2",
            ast.Constant(value=True),
        ),
    )
    for flag, command in source.GIT_BAD_FLAGS_SOURCE:
        aliases = tuple(
            other
            for other, _ in source.GIT_BAD_FLAGS_SOURCE
            if other.startswith(flag) and other != flag
        )
        suffix = flag.lstrip("-")
        cut(
            "git.badflag." + suffix,
            "ticket_guard.GIT_BAD_FLAGS member " + flag,
            "shell-git-badflag-" + suffix,
            lambda flag=flag, aliases=aliases: patch.object(
                ticket_guard,
                "GIT_BAD_FLAGS",
                _bad_flags_without(
                    ticket_guard.GIT_BAD_FLAGS, long=flag, aliases=aliases
                ),
            ),
        )
    cut(
        "utility.printf-variable",
        "ticket_guard._utility_reads printf assignment guard",
        "shell-printf-variable",
        lambda: _replace_expression(
            ticket_guard,
            ticket_guard._utility_reads,
            "not words[0].startswith('-')",
            ast.Constant(value=True),
        ),
    )
    cut(
        "utility.cat-cache",
        "ticket_guard._utility_reads BAT_SUBCOMMAND guard",
        "shell-cat-cache",
        lambda: patch.object(ticket_guard, "BAT_SUBCOMMAND", "never-a-real-subcommand"),
    )
    cut(
        "utility.cat-flag",
        "ticket_guard._utility_reads CAT_FLAGS guard",
        "shell-cat-unknown-flag",
        lambda: patch.object(ticket_guard, "CAT_FLAGS", ticket_guard.re.compile(".*")),
    )
    cut(
        "utility.printf-conversion",
        "ticket_guard._utility_reads rejects %n and nonliteral printf formats",
        "shell-printf-percent-n",
        lambda: _replace_expression(
            ticket_guard,
            ticket_guard._utility_reads,
            "'%' not in PLAIN_CONVERSION.sub('', words[0])",
            ast.Constant(value=True),
        ),
    )
    cut(
        "utility.printf-backslash",
        "ticket_guard._utility_reads rejects backslash printf formats",
        "shell-printf-backslash",
        lambda: _replace_expression(
            ticket_guard,
            ticket_guard._utility_reads,
            "'\\\\' not in words[0]",
            ast.Constant(value=True),
        ),
    )
    cut(
        "utility.date-operand",
        "ticket_guard._utility_reads date option-only operands",
        "shell-date-operand",
        lambda: _replace_expression(
            ticket_guard,
            ticket_guard._utility_reads,
            "all(word.startswith(('-', '+')) for word in words)",
            ast.Constant(value=True),
        ),
    )
    cut(
        "utility.date-all-operands",
        "ticket_guard._utility_reads requires every date operand to be option-only",
        "shell-date-option-plus-operand",
        lambda: _replace_expression(
            ticket_guard,
            ticket_guard._utility_reads,
            "all(word.startswith(('-', '+')) for word in words)",
            ast.parse(
                "any(word.startswith(('-', '+')) for word in words)", mode="eval"
            ).body,
        ),
    )
    cut(
        "utility.hostname-option",
        "ticket_guard._utility_reads hostname accepted options",
        "shell-hostname-operand",
        lambda: _replace_expression(
            ticket_guard,
            ticket_guard._utility_reads,
            "all(word in ('-f', '-s') for word in words)",
            ast.Constant(value=True),
        ),
    )
    cut(
        "utility.hostname-all-options",
        "ticket_guard._utility_reads requires every hostname operand to be an allowed option",
        "shell-hostname-option-plus-operand",
        lambda: _replace_expression(
            ticket_guard,
            ticket_guard._utility_reads,
            "all(word in ('-f', '-s') for word in words)",
            ast.parse("any(word in ('-f', '-s') for word in words)", mode="eval").body,
        ),
    )
    for attribute, members, prefix in (
        ("BRANCH_FLAGS", source.BRANCH_FLAGS_SOURCE, "branch-flag-"),
        ("TAG_FLAGS", source.TAG_FLAGS_SOURCE, "tag-flag-"),
        ("LIST_FLAGS", source.LIST_FLAGS_SOURCE, "list-flag-"),
        ("LIST_VALUE_FLAGS", source.LIST_VALUE_FLAGS_SOURCE, "list-value-"),
        ("REMOTE_FLAGS", source.REMOTE_FLAGS_SOURCE, "remote-flag-"),
    ):
        for member in members:
            suffix = (
                member[2:-1]
                if attribute == "LIST_VALUE_FLAGS"
                else member.lstrip("-").replace("=", "value")
            )
            if attribute == "LIST_FLAGS":
                witness = (
                    "shell-git-branch-list"
                    if member == "-l"
                    else "shell-branch-flag-list"
                )
            else:
                witness = "shell-" + prefix + suffix
            cut(
                "git." + attribute.lower() + "." + suffix,
                "ticket_guard." + attribute + " member " + member,
                witness,
                lambda attribute=attribute, member=member: _member_removed(
                    ticket_guard,
                    attribute,
                    member,
                    as_tuple=attribute == "LIST_VALUE_FLAGS",
                ),
            )
    for flag, command in source.FORGE_BAD_FLAGS_SOURCE:
        suffix = flag.lstrip("-")
        cut(
            "forge.badflag." + suffix,
            "ticket_guard.FORGE_BAD_FLAGS member " + flag,
            "shell-forge-badflag-" + suffix,
            lambda flag=flag: patch.object(
                ticket_guard,
                "FORGE_BAD_FLAGS",
                _bad_flags_without(
                    ticket_guard.FORGE_BAD_FLAGS,
                    short=flag.lstrip("-") if not flag.startswith("--") else "",
                    long="" if not flag.startswith("--") else flag,
                ),
            ),
        )
    for flag, command in source.TOKEN_FLAGS_SOURCE:
        suffix = flag.lstrip("-")
        cut(
            "forge.tokenflag." + suffix,
            "ticket_guard.TOKEN_FLAGS member " + flag,
            "shell-forge-token-flag-" + suffix,
            lambda flag=flag: patch.object(
                ticket_guard,
                "TOKEN_FLAGS",
                _bad_flags_without(
                    ticket_guard.TOKEN_FLAGS,
                    short=flag.lstrip("-") if not flag.startswith("--") else "",
                    long="" if not flag.startswith("--") else flag,
                ),
            ),
        )
    cut(
        "branch-tag.list-only",
        "ticket_guard._lists_only branch/tag subcommand argument restriction",
        ("shell-branch-delete", "shell-tag-delete"),
        lambda: patch.object(ticket_guard, "_lists_only", lambda words, flags: True),
    )
    cut(
        "branch-tag.known-option-flags",
        "ticket_guard._lists_only requires each option to occur in its source flag set",
        ("shell-branch-invalid-list-flag", "shell-tag-invalid-list-flag"),
        lambda: _replace_expression(
            ticket_guard,
            ticket_guard._lists_only,
            "word in flags",
            ast.Constant(value=True),
        ),
    )
    cut(
        "branch-tag.all-options",
        "ticket_guard._lists_only requires every option and argument to be list-only",
        ("shell-branch-invalid-list-flag", "shell-tag-invalid-list-flag"),
        lambda: _replace_expression(
            ticket_guard,
            ticket_guard._lists_only,
            "all(word in flags or word.startswith(LIST_VALUE_FLAGS) if word.startswith('-') else listing for word in words)",
            ast.parse(
                "any(word in flags or word.startswith(LIST_VALUE_FLAGS) if word.startswith('-') else listing for word in words)",
                mode="eval",
            ).body,
        ),
    )
    cut(
        "tag.signature-format",
        "ticket_guard._verifies signature-format check",
        "shell-tag-signature-format",
        lambda: patch.object(ticket_guard, "_verifies", lambda words: False),
    )
    cut(
        "branch.signature-format",
        "ticket_guard._git_reads rejects signature-checking branch format",
        "shell-branch-signature-format",
        lambda: _replace_expression(
            ticket_guard,
            ticket_guard._git_reads,
            "not _verifies(rest)",
            ast.Constant(value=True),
            occurrence=0,
        ),
    )
    cut(
        "git.signature-placeholder",
        "ticket_guard._git_reads blocks signature extraction by log placeholder",
        "shell-git-signature-placeholder",
        lambda: _replace_expression(
            ticket_guard,
            ticket_guard._git_reads,
            "any(map(SIGNATURE_PLACEHOLDER.search, rest))",
            ast.Constant(value=False),
        ),
    )
    cut(
        "remote.non-read-subcommands",
        "ticket_guard._remote_reads operation allowlist",
        "shell-remote-remove",
        lambda: patch.object(ticket_guard, "_remote_reads", lambda words: True),
    )
    cut(
        "remote.url-contact",
        "ticket_guard._remote_reads remote-name URL/transport validation",
        "shell-remote-url-contact",
        lambda: _replace_expression(
            ticket_guard,
            ticket_guard._remote_reads,
            "not set(':/') & set(word)",
            ast.Constant(value=True),
        ),
    )
    cut(
        "remote.show-option-allowlist",
        "ticket_guard._remote_reads accepts only the finite remote show/get-url flags",
        ("shell-remote-show-unknown-option", "shell-remote-get-url-unknown-option"),
        lambda: _replace_expression(
            ticket_guard,
            ticket_guard._remote_reads,
            "word in REMOTE_FLAGS",
            ast.Constant(value=True),
        ),
    )
    cut(
        "remote.verbose-options",
        "ticket_guard._remote_reads -v and --verbose prefixes",
        ("shell-git-remote-verbose", "shell-git-remote-verbose-short"),
        lambda: _replace_expression(
            ticket_guard,
            ticket_guard._remote_reads,
            "words[:1] in ([ '-v' ], [ '--verbose' ])",
            ast.Constant(value=False),
        ),
    )
    cut(
        "forge.subcommand-allowlist",
        "ticket_guard._simple_read FORGE_READS exact action allowlist",
        "shell-forge-merge",
        _forge_action_added,
    )
    cut(
        "forge.write-flag",
        "ticket_guard._simple_read FORGE_BAD_FLAGS",
        "shell-forge-badflag-web",
        lambda: patch.object(ticket_guard, "FORGE_BAD_FLAGS", ticket_guard.BadFlags()),
    )
    cut(
        "forge.token-flag",
        "ticket_guard._simple_read TOKEN_FLAGS on auth status",
        "shell-forge-token-flag-show-token",
        lambda: patch.object(ticket_guard, "TOKEN_FLAGS", ticket_guard.BadFlags()),
    )
    cut(
        "simple.unknown-program",
        "ticket_guard._simple_read unknown command refusal",
        "shell-unknown-program",
        _unknown_program_allowed,
    )
    cut(
        "read-only.all-commands",
        "ticket_guard.read_only requires every simple command to be read-only",
        "shell-multicommand-unknown",
        lambda: _replace_expression(
            ticket_guard,
            ticket_guard.read_only,
            "all(map(_simple_read, commands))",
            ast.Call(
                func=ast.Name(id="any", ctx=ast.Load()),
                args=[
                    ast.Call(
                        func=ast.Name(id="map", ctx=ast.Load()),
                        args=[
                            ast.Name(id="_simple_read", ctx=ast.Load()),
                            ast.Name(id="commands", ctx=ast.Load()),
                        ],
                        keywords=[],
                    )
                ],
                keywords=[],
            ),
        ),
    )
    cut(
        "policy.bash-only",
        "guard_policy.evaluate Bash-only read-only allow condition",
        "shell-monitor-read-still-pending",
        lambda: _replace_expression(
            guard_policy,
            guard_policy.evaluate,
            "intent.tool_name == ticket_guard.ShellTool.BASH",
            ast.Constant(value=True),
        ),
    )
    cut(
        "policy.legacy-ask-versus-deny",
        "guard_policy.evaluate legacy ASK discrimination",
        "shell-legacy-file-write-deny",
        lambda: _replace_expression(
            guard_policy,
            guard_policy.evaluate,
            "decision == ticket_guard.Decision.ASK",
            ast.Constant(value=True),
        ),
    )


def source_snapshots() -> dict[str, tuple[str, ...]]:
    """Expected finite sources copied into fixtures, never read from live guard state."""
    return {
        "unsafe_unquoted": tuple(sorted(source.UNSAFE_UNQUOTED_SOURCE)),
        "unsafe_double_quoted": tuple(sorted(source.UNSAFE_DOUBLE_QUOTED_SOURCE)),
        "utilities": tuple(sorted(source.UTILITY_SOURCE)),
        "programs": tuple(sorted(source.PROGRAM_SOURCE)),
        "git_reads": tuple(sorted(source.GIT_READ_SOURCE)),
        "branch_flags": tuple(sorted(source.BRANCH_FLAGS_SOURCE)),
        "tag_flags": tuple(sorted(source.TAG_FLAGS_SOURCE)),
        "list_flags": tuple(sorted(source.LIST_FLAGS_SOURCE)),
        "list_value_flags": tuple(sorted(source.LIST_VALUE_FLAGS_SOURCE)),
        "remote_flags": tuple(sorted(source.REMOTE_FLAGS_SOURCE)),
        "forge_reads": tuple(
            sorted(
                f"{program} {action}" for program, action in source.FORGE_READS_SOURCE
            )
        ),
        "utility_bad_flags": tuple(
            sorted(
                (
                    *(
                        f"{utility}:{flag}"
                        for utility, flag, _ in source.UTILITY_BAD_FLAGS_SOURCE
                    ),
                    *(
                        f"{utility}:-{flag}"
                        for utility, flag, _ in source.UTILITY_BAD_SHORT_FLAGS_SOURCE
                    ),
                )
            )
        ),
        "git_bad_flags": tuple(sorted(flag for flag, _ in source.GIT_BAD_FLAGS_SOURCE)),
        "forge_bad_flags": tuple(
            sorted(flag for flag, _ in source.FORGE_BAD_FLAGS_SOURCE)
        ),
        "token_flags": tuple(sorted(flag for flag, _ in source.TOKEN_FLAGS_SOURCE)),
    }


def actual_source_snapshots() -> dict[str, tuple[str, ...]]:
    """Project the live guard lists into the same finite inventory shape."""
    return {
        "unsafe_unquoted": tuple(sorted(ticket_guard.UNSAFE_UNQUOTED)),
        "unsafe_double_quoted": tuple(sorted(ticket_guard.UNSAFE_DOUBLE_QUOTED)),
        "utilities": tuple(sorted(item.value for item in ticket_guard.Utility)),
        "programs": tuple(sorted(item.value for item in ticket_guard.Program)),
        "git_reads": tuple(sorted(item.value for item in ticket_guard.GitRead)),
        "branch_flags": tuple(sorted(ticket_guard.BRANCH_FLAGS)),
        "tag_flags": tuple(sorted(ticket_guard.TAG_FLAGS)),
        "list_flags": tuple(sorted(ticket_guard.LIST_FLAGS)),
        "list_value_flags": tuple(sorted(ticket_guard.LIST_VALUE_FLAGS)),
        "remote_flags": tuple(sorted(ticket_guard.REMOTE_FLAGS)),
        "forge_reads": tuple(
            sorted(
                f"{program.value} {' '.join(action)}"
                for program, actions in ticket_guard.FORGE_READS.items()
                for action in actions
            )
        ),
        "utility_bad_flags": tuple(
            sorted(
                f"{utility.value}:{flag}"
                for utility, flags in ticket_guard.UTILITY_BAD_FLAGS.items()
                for flag in (*flags.long, *("-" + char for char in flags.short))
            )
        ),
        "git_bad_flags": tuple(
            sorted(
                (
                    *ticket_guard.GIT_BAD_FLAGS.long,
                    *("-" + char for char in ticket_guard.GIT_BAD_FLAGS.short),
                )
            )
        ),
        "forge_bad_flags": tuple(
            sorted(
                (
                    *ticket_guard.FORGE_BAD_FLAGS.long,
                    *("-" + char for char in ticket_guard.FORGE_BAD_FLAGS.short),
                )
            )
        ),
        "token_flags": tuple(
            sorted(
                (
                    *ticket_guard.TOKEN_FLAGS.long,
                    *("-" + char for char in ticket_guard.TOKEN_FLAGS.short),
                )
            )
        ),
    }


def validate_source_snapshots() -> None:
    expected, actual = source_snapshots(), actual_source_snapshots()
    if expected != actual:
        raise AssertionError(
            "read-only shell finite inventory differs from guard source"
        )
