"""Per-provider Compose cases extracted from the legacy review guard tests.

The unit-test tuples are the source of truth for commands and allow/deny
expectations. The extractor fails closed if their shape or provider inventory
changes, preventing the provider matrix from silently dropping source cases.
"""

import ast
from pathlib import Path
import re
import shlex
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
SOURCE = ROOT / "skills/rex/scripts/test_ticket_guard.py"
OWN_PROJECT = "per57_review_1"


def _source_loop(source: str, method: str) -> list[tuple[str, bool]]:
    tree = ast.parse(source)
    cls = next(
        node
        for node in tree.body
        if isinstance(node, ast.ClassDef) and node.name == "ReviewWriteTests"
    )
    function = next(
        node
        for node in cls.body
        if isinstance(node, ast.FunctionDef) and node.name == method
    )
    loops = [node for node in ast.walk(function) if isinstance(node, ast.For)]
    matches = []
    for loop in loops:
        if isinstance(loop.iter, ast.Tuple):
            try:
                rows = ast.literal_eval(loop.iter)
            except (ValueError, TypeError):
                continue
            if (
                isinstance(rows, tuple)
                and rows
                and all(
                    isinstance(row, tuple)
                    and len(row) == 2
                    and isinstance(row[0], str)
                    and type(row[1]) is bool
                    for row in rows
                )
            ):
                matches.append(list(rows))
    if len(matches) != 1:
        raise ValueError(
            f"expected one literal (command, blocked) source tuple in {method}, found {len(matches)}"
        )
    return matches[0]


def _parse_refusal(command: str) -> bool:
    """Independent syntax oracle for the legacy parser's refusal disposition."""
    try:
        words = shlex.split(command.replace("\\\n", ""), comments=False)
    except ValueError:
        return bool(
            re.search(
                r"(?i)(?:(?:docker|podman)(?:-compose|\s+compose|\b)|COMPOSE_PROJECT_NAME)",
                command.replace("\\\n", ""),
            )
        )
    for index, word in enumerate(words[:-2]):
        if (
            Path(word).name in {"sh", "bash", "zsh"}
            and "c" in words[index + 1]
            and words[index + 1].startswith("-")
        ):
            if _parse_refusal(words[index + 2]):
                return True
    return False


def load_compose_rows() -> list[dict[str, Any]]:
    source = SOURCE.read_text()
    suites = (
        ("test_a_review_may_not_name_another_compose_project", ("Bash",)),
        (
            "test_a_review_monitor_may_not_name_another_compose_project",
            ("Bash", "Monitor"),
        ),
    )
    rows: list[dict[str, Any]] = []
    counts: dict[str, int] = {}
    for method, tools in suites:
        source_rows = _source_loop(source, method)
        counts[method] = len(source_rows)
        for index, (command, blocked) in enumerate(source_rows):
            parse_refusal = _parse_refusal(command)
            if blocked and parse_refusal:
                expected_rule = "compose-parse"
            elif blocked:
                expected_rule = "compose-project"
            else:
                expected_rule = "none"
            for tool in tools:
                rows.append(
                    {
                        "id": "CMP-03",
                        "variant": f"source-{method}-{index:03}-{tool.lower()}",
                        "tool": tool,
                        "arguments": {"command": command},
                        "profile": "claude-compatibility",
                        "classification": "E",
                        "route": "offline-review",
                        "binding": "active",
                        "ticket": "valid",
                        "policy": "deny" if blocked else "allow",
                        "effect": "deny" if blocked else "allow",
                        "reads": 0,
                        "writes": 0,
                        "remote_effects": 0 if blocked else 1,
                        "pending": 0,
                        "expected_rule": expected_rule,
                        "native_admission": {"claude": "admit", "codex": "refuse"},
                        "grant": "none",
                        "fault": "none",
                        "config": "valid",
                        "native_shape": "hook",
                        "permission_mode": "",
                        "provenance": f"synthetic offline; source={method}[{index}]; own_project={OWN_PROJECT}",
                        "scenario": "",
                        "question_case": "",
                        "repeat": 1,
                        "review_output": "owned",
                        "compose_project": OWN_PROJECT,
                    }
                )

    # Guards against a source rename/removal making the corpus silently shrink.
    expected_count = sum(counts[method] * len(tools) for method, tools in suites)
    if not all(counts.values()) or len(rows) != expected_count:
        raise ValueError(f"Compose source rows were dropped: {counts}")
    for method in (
        "test_a_review_may_not_name_another_compose_project",
        "test_a_review_monitor_may_not_name_another_compose_project",
    ):
        commands = [
            row["arguments"]["command"]
            for row in rows
            if f"source-{method}-" in str(row["variant"])
        ]
        required_forms = (
            "env -u COMPOSE_PROJECT_NAME",
            "export -n COMPOSE_PROJECT_NAME",
            "env -i",
            "sudo ",
            "sh -c",
            "eval ",
            "readonly COMPOSE_PROJECT_NAME",
            "docker-compose",
            "podman-compose",
            "--project-name=",
            "-pper57",
        )
        missing = [
            form
            for form in required_forms
            if not any(form in command for command in commands)
        ]
        if missing:
            raise ValueError(f"{method} is missing sourced Compose forms: {missing}")
    own_controls = [row for row in rows if row["effect"] == "allow"]
    for tool in ("Bash", "Monitor"):
        if not any(
            row["tool"] == tool and "per57_review_1" in row["arguments"]["command"]
            for row in own_controls
        ):
            raise ValueError(f"missing own-project allow control for {tool}")
    return rows
