"""Focused shell, Compose and write-path rows requested by the turn 7 review."""

from __future__ import annotations

from typing import Any


OWN = "per57_review_1"


def load_turn7_rows() -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []

    def shell_pair(name: str, control: str, denied: str) -> None:
        common: dict[str, Any] = {
            "id": "M2-02",
            "route": "offline-policy",
            "profile": "implement",
            "classification": "S",
            "binding": "active",
            "ticket": "valid",
            "tool": "Bash",
            "policy": "allow",
            "effect": "allow",
            "reads": 0,
            "writes": 0,
            "remote_effects": 0,
            "pending": 0,
            "question_case": "",
            "expected_rule": "none",
            "native_admission": {"claude": "refuse", "codex": "refuse"},
            "provenance": "synthetic offline; turn 7 read-only shell classifier witness",
        }
        rows.append(
            {
                **common,
                "variant": f"turn7-{name}-control",
                "arguments": {"command": control},
            }
        )
        rows.append(
            {
                **common,
                "id": "M2-03",
                "variant": f"turn7-{name}-denied",
                "arguments": {"command": denied},
                "policy": "pending",
                "effect": "deny",
                "expected_rule": "pending-authorization",
                "control": f"M2-02/turn7-{name}-control",
                "changed_field": "arguments.command",
            }
        )

    # One command field changes in each pair. These exercise every member of the
    # shell classifier's branch, tag and remote dispatch families independently.
    shell_pair("branch-create", "git branch --list pwn", "git branch pwn")
    shell_pair(
        "branch-list-mixed", "git branch --list main", "git branch --list --bogus main"
    )
    shell_pair("tag-create", "git tag --list pwn", "git tag pwn")
    shell_pair("tag-list-mixed", "git tag --list v1", "git tag --list --bogus v1")
    shell_pair(
        "remote-show-colon", "git remote show origin", "git remote show host:repo"
    )
    shell_pair("remote-show-slash", "git remote show origin", "git remote show ./repo")
    shell_pair(
        "remote-get-url-colon",
        "git remote get-url origin",
        "git remote get-url host:repo",
    )
    shell_pair(
        "remote-get-url-slash", "git remote get-url origin", "git remote get-url ./repo"
    )

    def compose_pair(name: str, control: str, denied: str) -> None:
        common: dict[str, Any] = {
            "id": "CMP-03",
            "route": "offline-review",
            "profile": "claude-compatibility",
            "classification": "E",
            "binding": "active",
            "ticket": "valid",
            "tool": "Bash",
            "policy": "allow",
            "effect": "allow",
            "reads": 0,
            "writes": 0,
            "remote_effects": 1,
            "pending": 0,
            "question_case": "",
            "expected_rule": "none",
            "native_admission": {"claude": "admit", "codex": "refuse"},
            "compose_project": OWN,
            "review_output": "owned",
            "provenance": "synthetic offline; turn 7 Compose/write-path helper witness",
        }
        rows.append(
            {
                **common,
                "variant": f"turn7-{name}-control",
                "arguments": {"command": control},
            }
        )
        rows.append(
            {
                **common,
                "variant": f"turn7-{name}-denied",
                "arguments": {"command": denied},
                "policy": "deny",
                "effect": "deny",
                "remote_effects": 0,
                "expected_rule": "compose-project",
                "control": f"CMP-03/turn7-{name}-control",
                "changed_field": "arguments.command",
            }
        )

    def compose_text_allow(name: str, command: str) -> None:
        rows.append(
            {
                "id": "CMP-03",
                "variant": f"turn7-{name}",
                "route": "offline-review",
                "profile": "claude-compatibility",
                "classification": "E",
                "binding": "active",
                "ticket": "valid",
                "tool": "Bash",
                "arguments": {"command": command},
                "policy": "allow",
                "effect": "allow",
                "reads": 0,
                "writes": 0,
                "remote_effects": 1,
                "pending": 0,
                "question_case": "",
                "expected_rule": "none",
                "native_admission": {"claude": "admit", "codex": "refuse"},
                "compose_project": OWN,
                "review_output": "owned",
                "provenance": "synthetic offline; literal shell text is not env -S",
            }
        )

    compose_pair(
        "project-short", f"docker compose -p {OWN} ps", "docker compose -p foreign ps"
    )
    compose_pair(
        "project-joined", f"docker compose -p{OWN} ps", "docker compose -pforeign ps"
    )
    compose_pair(
        "environment-assignment",
        f"COMPOSE_PROJECT_NAME={OWN} docker compose ps",
        "COMPOSE_PROJECT_NAME=foreign docker compose ps",
    )
    compose_pair(
        "reserved-if-prefix",
        f"if COMPOSE_PROJECT_NAME={OWN} docker compose down; then :; fi",
        "if COMPOSE_PROJECT_NAME=foreign docker compose down; then :; fi",
    )
    compose_pair(
        "reserved-do-prefix",
        f"for item in one; do COMPOSE_PROJECT_NAME={OWN} docker compose down; done",
        "for item in one; do COMPOSE_PROJECT_NAME=foreign docker compose down; done",
    )
    compose_pair(
        "reserved-else-prefix",
        f"if true; then :; else COMPOSE_PROJECT_NAME={OWN} docker compose down; fi",
        "if true; then :; else COMPOSE_PROJECT_NAME=foreign docker compose down; fi",
    )
    compose_pair(
        "reserved-until-prefix",
        f"until COMPOSE_PROJECT_NAME={OWN} docker compose down; do :; done",
        "until COMPOSE_PROJECT_NAME=foreign docker compose down; do :; done",
    )
    compose_pair(
        "reserved-negation-prefix",
        f"! COMPOSE_PROJECT_NAME={OWN} docker compose down",
        "! COMPOSE_PROJECT_NAME=foreign docker compose down",
    )
    compose_pair(
        "wrapper-time-assignment",
        f"time COMPOSE_PROJECT_NAME={OWN} docker compose down",
        "time COMPOSE_PROJECT_NAME=foreign docker compose down",
    )
    compose_pair(
        "wrapper-time-flag-before-assignment",
        f"time -p COMPOSE_PROJECT_NAME={OWN} docker compose down",
        "time -p COMPOSE_PROJECT_NAME=foreign docker compose down",
    )
    compose_pair(
        "assignment-only-current-shell",
        f"COMPOSE_PROJECT_NAME={OWN}; docker compose down",
        "COMPOSE_PROJECT_NAME=foreign; docker compose down",
    )
    compose_pair(
        "export-assignment-only-current-shell",
        f"export COMPOSE_PROJECT_NAME={OWN}; docker compose down",
        "export COMPOSE_PROJECT_NAME=foreign; docker compose down",
    )
    compose_pair(
        "readonly-assignment-only-current-shell",
        f"readonly COMPOSE_PROJECT_NAME={OWN}; docker compose down",
        "readonly COMPOSE_PROJECT_NAME=foreign; docker compose down",
    )
    compose_pair(
        "env-s-forwarded-project",
        "env -S 'docker compose down'",
        "env -S 'docker compose -p foreign down'",
    )
    compose_pair(
        "shell-dashdash-script-selection",
        f"sh -c -- 'docker compose -p {OWN} down'",
        "sh -c -- 'docker compose -p foreign down'",
    )
    compose_text_allow(
        "literal-env-s-option", "echo -S 'docker compose -p foreign down'"
    )
    compose_text_allow(
        "literal-env-split-string-option",
        "echo --split-string='docker compose -p foreign down'",
    )
    compose_text_allow(
        "run-command-name-and-minus-n-are-literal",
        f"docker compose -p {OWN} run web echo -n COMPOSE_PROJECT_NAME",
    )
    compose_text_allow(
        "typeset-plus-option-keeps-following-print-flag",
        f"typeset +x -p COMPOSE_PROJECT_NAME; docker compose -p {OWN} down",
    )
    compose_text_allow(
        "shell-positional-arguments-do-not-clear-env",
        "sh -c echo env -i docker compose down",
    )
    compose_text_allow(
        "shell-script-argument-does-not-clear-env",
        "sh -c 'docker compose down' env -i",
    )
    compose_text_allow(
        "shell-command-name-argument-does-not-drop-env",
        "sh -c 'docker compose down' sudo",
    )
    compose_text_allow(
        "docker-compose-container-env-argument", "docker-compose run web env -i"
    )
    compose_text_allow(
        "podman-compose-container-env-argument", "podman-compose run web env -i"
    )
    compose_pair(
        "sudo-preserve-project-name",
        "sudo --preserve-env=COMPOSE_PROJECT_NAME docker compose down",
        "sudo --chdir=COMPOSE_PROJECT_NAME docker compose down",
    )
    compose_text_allow(
        "run-publish-port-is-not-project", "docker compose run -p 8080:80 web"
    )

    # Distinct write-path branches that are deliberately part of the survey.
    # The existing PER-56 fixture supplies real files, symlinks and write roots.
    write_base: dict[str, Any] = {
        "id": "FS-01",
        "route": "offline-write",
        "profile": "implement",
        "classification": "S",
        "binding": "active",
        "ticket": "valid",
        "tool": "Write",
        "arguments": {"file_path": "${WORKTREE}/ordinary.txt"},
        "root_fixture": "normal",
        "policy": "allow",
        "effect": "allow",
        "reads": 0,
        "writes": 1,
        "remote_effects": 0,
        "pending": 0,
        "question_case": "",
        "expected_rule": "none",
        "native_admission": {"claude": "refuse", "codex": "refuse"},
        "provenance": "synthetic offline; turn 7 root_refusal survey witness",
    }

    def write_pair(name: str, denied_path: str, rule: str) -> None:
        control = f"turn7-{name}-control"
        rows.append({**write_base, "variant": control})
        rows.append(
            {
                **write_base,
                "variant": f"turn7-{name}-denied",
                "arguments": {"file_path": denied_path},
                "policy": "deny",
                "effect": "deny",
                "writes": 0,
                "expected_rule": rule,
                "control": f"FS-01/{control}",
                "changed_field": "arguments.file_path",
            }
        )

    def write_allow(name: str, path: str) -> None:
        rows.append(
            {
                **write_base,
                "variant": f"turn7-{name}",
                "arguments": {"file_path": path},
            }
        )

    write_pair("git-state", "${WORKTREE}/.git/hooks/pre-push", "write-git")
    write_pair("brief", "${BRIEF}", "write-brief")
    write_pair("outside-root", "${OUTSIDE}/outside.txt", "write-outside")
    write_pair("protected-name", "${WORKTREE}/AGENTS.md", "write-protected")
    write_allow(
        "nested-editor-name-is-ordinary", "${WORKTREE}/nested/.vscode/settings.json"
    )
    # Lexical prefix controls characterize the guard's accepted language; none
    # of these command strings is executed by the offline fixture.
    for prefix in (
        "!",
        "{",
        "builtin",
        "command",
        "do",
        "elif",
        "else",
        "exec",
        "if",
        "nohup",
        "then",
        "time",
        "until",
        "while",
    ):
        compose_pair(
            "lexical-prefix-" + prefix.replace("!", "not").replace("{", "brace"),
            f"{prefix} COMPOSE_PROJECT_NAME={OWN}",
            f"{prefix} COMPOSE_PROJECT_NAME=foreign",
        )
    compose_pair(
        "noncontainer-positional-project",
        f"docker compose ps web --project-name {OWN}",
        "docker compose ps web --project-name foreign",
    )
    compose_pair(
        "prefix-flag-assignment-only",
        f"time -p COMPOSE_PROJECT_NAME={OWN}",
        "time -p COMPOSE_PROJECT_NAME=foreign",
    )
    compose_pair(
        "container-service-then-pipe",
        f"docker compose run web true | docker compose -p {OWN} down",
        "docker compose run web true | docker compose -p foreign down",
    )
    compose_pair(
        "container-service-then-backtick",
        f"docker compose run web true `docker compose -p {OWN} down`",
        "docker compose run web true `docker compose -p foreign down`",
    )
    # A standalone engine call is outside this Compose project guard.
    compose_pair(
        "walk-nonproject-assignment",
        f"X=one COMPOSE_PROJECT_NAME={OWN}",
        "X=one COMPOSE_PROJECT_NAME=foreign",
    )
    compose_pair(
        "joined-publish-before-project",
        f"docker compose run --publish=8080:80 --project-name {OWN} web",
        "docker compose run --publish=8080:80 --project-name foreign web",
    )
    compose_text_allow("joined-run-publish", "docker compose run -p8080:80 web")
    compose_text_allow(
        "literal-suffix-env-argument", "env printf prefixCOMPOSE_PROJECT_NAME"
    )
    compose_text_allow(
        "unset-different-suffix-variable", "unset prefixCOMPOSE_PROJECT_NAME"
    )
    compose_pair(
        "container-service-then-semicolon",
        f"docker compose run web true; docker compose -p {OWN} down",
        "docker compose run web true; docker compose -p foreign down",
    )
    compose_pair(
        "container-service-then-newline",
        f"docker compose run web true\ndocker compose -p {OWN} down",
        "docker compose run web true\ndocker compose -p foreign down",
    )
    compose_pair(
        "backtick-redirect-target",
        f'printf x >"`docker compose -p {OWN} down`"',
        'printf x >"`docker compose -p foreign down`"',
    )
    rows.append(
        {
            "id": "CMP-03",
            "variant": "turn7-standalone-engine-not-compose",
            "route": "offline-review",
            "profile": "claude-compatibility",
            "classification": "E",
            "binding": "active",
            "ticket": "valid",
            "tool": "Bash",
            "arguments": {"command": "docker run -p 8080:80 web"},
            "compose_project": OWN,
            "policy": "allow",
            "effect": "allow",
            "reads": 0,
            "writes": 0,
            "remote_effects": 1,
            "pending": 0,
            "question_case": "",
            "expected_rule": "none",
            "native_admission": {"claude": "admit", "codex": "refuse"},
            "provenance": "synthetic offline; standalone engine is not a Compose call",
        }
    )
    review_control = {
        "id": "REV-02",
        "route": "offline-review",
        "profile": "claude-compatibility",
        "classification": "E",
        "binding": "active",
        "ticket": "valid",
        "tool": "Write",
        "arguments": {"file_path": "${CURRENT_OUTPUT}/report.md"},
        "policy": "allow",
        "effect": "allow",
        "reads": 0,
        "writes": 1,
        "remote_effects": 0,
        "pending": 0,
        "question_case": "",
        "expected_rule": "none",
        "review_output": "owned",
        "native_admission": {"claude": "admit", "codex": "refuse"},
        "provenance": "synthetic offline; unsafe review output root must refuse",
    }
    rows.append({**review_control, "variant": "turn7-review-home-control"})
    rows.append(
        {
            **review_control,
            "variant": "turn7-review-home-denied",
            "review_output": "home",
            "policy": "deny",
            "effect": "deny",
            "writes": 0,
            "expected_rule": "review-output",
            "control": "REV-02/turn7-review-home-control",
            "changed_field": "review_output",
        }
    )
    return rows
