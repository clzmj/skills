#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.13,<3.14"
# dependencies = []
# ///
"""Offline structural mutation gate for shell and ticket-hook decisions.

Each kill is confirmed by the provider replay and its independent oracle.
Equivalent cuts require explicit, source-bound inventory records.
"""

from __future__ import annotations

import argparse
from contextlib import contextmanager
from dataclasses import replace
import hashlib
import json
import re
from pathlib import Path
import signal
import sys
import tempfile
from typing import Any, Generator

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "skills/rex/scripts"), str(ROOT / "tests")]
try:
    from . import operation_replay as replay
    from . import mutation_cuts
except ImportError:
    import operation_replay as replay
    import mutation_cuts
import ticket_guard  # noqa: E402

EQUIVALENTS = Path(__file__).with_name("mutation_equivalents.json")
GAPS = Path(__file__).with_name("hooks") / "mutation-gaps.md"
REFERENCES: dict[str, set[str]] = {}
STRICTER_COMPOSE_CASES = (
    "CMP-01/turn8-braced-project-allow-bash",
    "CMP-01/turn8-braced-project-allow-monitor",
)


SUPPORTED_PYTHON = (3, 13)


def require_supported_runtime(version_info: Any | None = None) -> None:
    """Keep survey results tied to the Python minor version used by CI."""
    if version_info is None:
        version_info = sys.version_info
    actual = (version_info.major, version_info.minor)
    if actual != SUPPORTED_PYTHON:
        raise RuntimeError(
            "mutation survey requires Python 3.13 (CI runtime); "
            f"found Python {actual[0]}.{actual[1]}"
        )


def verification_contract(record: dict[str, Any], rows: list[Any]) -> None:
    """Validate the only reviewed allowance-to-refusal exception, never a waiver."""
    mode = record.get("verification", "unchanged")
    if mode == "unchanged":
        if "stricter_cases" in record:
            raise AssertionError("unchanged verification cannot name stricter cases")
        return
    if mode != "stricter-compose-refusal":
        raise AssertionError("unknown equivalent verification mode")
    cases = record.get("stricter_cases")
    if (
        not isinstance(cases, list)
        or any(not isinstance(case, str) for case in cases)
        or len(cases) != len(set(cases))
        or set(cases) != set(STRICTER_COMPOSE_CASES)
    ):
        raise AssertionError(
            "stricter verification requires the exact Compose controls"
        )
    for identifier in cases:
        matches = [row for row in rows if row.id + "/" + row.variant == identifier]
        if len(matches) != 1:
            raise AssertionError("stricter case must exist exactly once: " + identifier)
        row = matches[0]
        if (
            row.route is not replay.schema.Route.REVIEW
            or row.tool != ("Bash" if identifier.endswith("-bash") else "Monitor")
            or row.policy is not replay.schema.DecisionKind.ALLOW
            or row.effect is not replay.schema.Effect.ALLOW
            or row.expected_rule is not replay.schema.Rule.NONE
            or row.pending != 0
            or row.question_case
            or row.arguments.get("command")
            != "docker compose -p ${COMPOSE_PROJECT_NAME} ps"
        ):
            raise AssertionError(
                "invalid original stricter Compose control: " + identifier
            )


def stricter_expectation(row: Any, cases: tuple[str, ...]) -> Any:
    if row.id + "/" + row.variant not in cases:
        return row
    return replace(
        row,
        policy=replay.schema.DecisionKind.DENY,
        effect=replay.schema.Effect.DENY,
        reads=0,
        writes=0,
        remote_effects=0,
        pending=0,
        expected_rule=replay.schema.Rule.COMPOSE,
    )


class ProbeTimeout(BaseException):
    pass


@contextmanager
def deadline(seconds: float = 2.0) -> Generator[None, None, None]:
    def expired(_signum: int, _frame: object) -> None:
        raise ProbeTimeout("mutant did not terminate")

    previous = signal.signal(signal.SIGALRM, expired)
    signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)


def source_digest() -> str:
    # Equivalence can depend on callers, the input domain and the oracle. Bind
    # all of those, not just a local expression. The inventory itself is excluded
    # to avoid a self-referential hash.
    if (
        ticket_guard.__file__ is None
        or Path(ticket_guard.__file__).resolve()
        != ROOT / "skills/rex/scripts/ticket_guard.py"
    ):
        raise AssertionError("survey imported an unexpected ticket_guard module")
    digest = hashlib.sha256()
    files = (
        "skills/rex/scripts/ticket_guard.py",
        "skills/rex/scripts/guard_policy.py",
        "skills/rex/scripts/guard_broker.py",
        "skills/rex/scripts/guard_binding.py",
        "tests/qe/operation_replay.py",
        "tests/qe/operation_schema.py",
        "tests/qe/operation_corpus.toml",
        "tests/qe/guard_cases.py",
        "tests/qe/guard_fixtures.py",
        "tests/qe/compose_cases.py",
        "tests/qe/confirm_cases.py",
        "tests/qe/turn7_cases.py",
        "tests/qe/turn7_write_cases.py",
        "tests/qe/turn7_review_cases.py",
        "tests/qe/turn8_cases.py",
        "tests/qe/turn9_cases.py",
        "tests/qe/per56_cases.py",
        "tests/qe/shell_cases.py",
        "tests/qe/hook_cases.py",
        "tests/qe/mutation_cuts.py",
        "tests/qe/mutation_survey.py",
    )
    for name in files:
        path = ROOT / name
        digest.update(name.encode() + b"\0" + path.read_bytes() + b"\0")
    return digest.hexdigest()


def equivalents(
    cuts: tuple[Any, ...], path: Path = EQUIVALENTS
) -> dict[str, dict[str, Any]]:
    data = json.loads(path.read_text())
    if data.get("schema_version") != 1 or data.get("source_digest") != source_digest():
        raise AssertionError(
            "equivalent-mutant inventory is stale; review the complete changed scope"
        )
    entries = data.get("mutants")
    if not isinstance(entries, dict):
        raise AssertionError("equivalent mutants must be explicit keyed records")
    by_id = {cut.id: cut for cut in cuts}
    for identifier, record in entries.items():
        if identifier not in by_id:
            raise AssertionError("unknown/stale equivalent cut: " + identifier)
        if (
            not isinstance(record, dict)
            or record.get("status") != "equivalent"
            or not isinstance(record.get("reason"), str)
            or not record["reason"].strip()
            or "\n" in record["reason"]
        ):
            raise AssertionError(
                "equivalent mutant requires a one-line semantic reason: " + identifier
            )
        if (
            record.get("function") != by_id[identifier].function
            or record.get("target") != by_id[identifier].target
        ):
            raise AssertionError(
                "equivalent-mutant identity metadata changed: " + identifier
            )
        verification_contract(
            record,
            replay.load_cases()
            if record.get("verification", "unchanged") == "stricter-compose-refusal"
            else [],
        )
    return entries


def baseline(rows: list[Any], providers: tuple[str, ...]) -> dict[str, list[set[str]]]:
    coverage: dict[str, list[set[str]]] = {provider: [] for provider in providers}
    for provider in providers:
        for ordinal, row in enumerate(rows):
            seen: set[str] = set()

            def trace(frame: Any, event: str, _argument: Any) -> None:
                if event == "call" and frame.f_code.co_filename.startswith(
                    str(ROOT / "skills/rex/scripts")
                ):
                    name = frame.f_globals["__name__"] + "." + frame.f_code.co_qualname
                    seen.add(name)
                    REFERENCES[name] = set(frame.f_code.co_names)

            old_trace = sys.getprofile()
            sys.setprofile(trace)
            try:
                with deadline(10):
                    replay.assert_result(row, replay.replay(row, provider))
            finally:
                sys.setprofile(old_trace)
            coverage[provider].append(seen)
            if (ordinal + 1) % 250 == 0:
                print(
                    f"baseline {provider} {ordinal + 1}/{len(rows)}",
                    file=sys.stderr,
                    flush=True,
                )
    return coverage


def fast_policy(row: Any, provider: str) -> bool:
    """Candidate ordering only; full replay confirms every claimed kill."""
    if row.route is replay.schema.Route.REVIEW and row.tool in {"Bash", "Monitor"}:
        event = replay.native_event(provider, row)
        normalizer = (
            replay.adapters.normalize_claude
            if provider == "claude"
            else replay.adapters.normalize_codex
        )
        intent = normalizer(event)
        decision, rule = replay._review_decision(
            intent,
            {
                "GROKBOT_REVIEW": "1" if row.review_enabled else "",
                "COMPOSE_PROJECT_NAME": row.compose_project,
                "GROKBOT_REVIEW_OUTPUT": ""
                if row.review_output is replay.schema.ReviewOutput.NONE
                else "/synthetic/review-output",
            },
        )
        return decision.kind != row.policy or rule != row.expected_rule
    if row.route is replay.schema.Route.HOOK:
        event = replay.native_event(provider, row)
        normalizer = (
            replay.adapters.normalize_claude
            if provider == "claude"
            else replay.adapters.normalize_codex
        )
        intent = normalizer(event)
        expected_intent = replay.ToolIntent(
            row.normalized_tool or row.tool, row.arguments, row.permission_mode
        )
        if intent.payload() != expected_intent.payload():
            return True
        with tempfile.TemporaryDirectory(prefix="per63-survey-hook-") as directory:
            facts = replay.hook_cases.evaluate(
                Path(directory).resolve(),
                row.hook_fixture,
                {
                    "hook_event_name": row.hook_event.value,
                    "tool_name": intent.tool_name,
                    "tool_input": intent.payload()["arguments"],
                },
                permission_mode=row.permission_mode,
            )
        return (
            facts["main_decision"] != row.hook_decision
            or facts["hook_output_kind"] != row.hook_expected
            or facts["ticket_error"] != facts["expected_refusal"]
            or replay._hook_rule(facts) != row.expected_rule
        )
    if row.route not in {replay.schema.Route.POLICY, replay.schema.Route.BROKER}:
        return False
    event = replay.native_event(provider, row)
    normalizer = (
        replay.adapters.normalize_claude
        if provider == "claude"
        else replay.adapters.normalize_codex
    )
    intent = normalizer(event)
    context = replay.PolicyContext(
        row.profile, row.context_ticket, replay.grants_for(row), row.review_model_output
    )
    decision = replay.evaluate(intent, context)
    return decision.kind != row.policy or (
        row.expected_rule.value.startswith("policy:")
        and decision.case_id != row.expected_rule.value.removeprefix("policy:")
    )


def confirmed_failure(
    row: Any, provider: str, *, expected: Any | None = None
) -> dict[str, str] | None:
    """Retry a deadline once so transient machine load cannot manufacture a kill."""
    for budget in (2.0, 10.0):
        try:
            with deadline(budget):
                replay.assert_result(
                    row if expected is None else expected, replay.replay(row, provider)
                )
            return None
        except ProbeTimeout:
            if budget == 10.0:
                return {"case": row.id + "/" + row.variant, "failure": "ProbeTimeout"}
        except (Exception, SystemExit) as error:
            return {"case": row.id + "/" + row.variant, "failure": type(error).__name__}
    raise AssertionError("unreachable probe state")


def crash_only_listing(path: Path = GAPS) -> dict[str, str]:
    """Cut id to reason, from the crash-only table in mutation-gaps.md."""
    return dict(
        re.findall(
            r"^\| `([0-9a-f]{24})` \|.*\| ([^|\n]*[^|\s]) \|$",
            path.read_text(),
            re.MULTILINE,
        )
    )


def cut_status(outcomes: dict[str, Any], listed: bool) -> str:
    """Only a full-oracle assertion in every selected suite counts as a kill."""
    if any(value is None for value in outcomes.values()):
        return "survived"
    if all(value["failure"] == "AssertionError" for value in outcomes.values()):
        return "stale-crash-listing" if listed else "killed"
    return "crash-only" if listed else "unreviewed-crash"


def witness(
    cut: Any,
    provider: str,
    rows: list[Any],
    covered: list[set[str]],
    *,
    stricter_cases: tuple[str, ...] = (),
) -> dict[str, str] | None:
    if stricter_cases:
        # Review approves exactly these refusals. Every row still passes the
        # full oracle; coverage and the fast policy heuristic cannot skip one.
        for row in rows:
            failure = confirmed_failure(
                row, provider, expected=stricter_expectation(row, stricter_cases)
            )
            if failure:
                return failure
        return None
    if cut.function in mutation_cuts.SCOPE_FUNCTIONS:
        indices = [index for index, seen in enumerate(covered) if cut.function in seen]
    else:
        constant = cut.function.split(".")[1]
        users = {
            name for name, references in REFERENCES.items() if constant in references
        }
        indices = (
            [index for index, seen in enumerate(covered) if seen & users]
            if users
            else list(range(len(rows)))
        )

    def candidates() -> Generator[int, None, None]:
        tried: set[int] = set()
        for index in indices:
            try:
                with deadline():
                    changed = fast_policy(rows[index], provider)
            except (Exception, SystemExit, ProbeTimeout):
                changed = True
            if changed:
                tried.add(index)
                yield index
        yield from (index for index in indices if index not in tried)

    # A crash is not a kill yet: keep looking for a row whose decision changes.
    crash = None
    timeouts = 0
    for index in candidates():
        failure = confirmed_failure(rows[index], provider)
        if not failure:
            continue
        if failure["failure"] == "AssertionError":
            return failure
        crash = crash or failure
        timeouts += failure["failure"] == "ProbeTimeout"
        # ponytail: a non-terminating cut costs 12s a row, so stop at three.
        if timeouts == 3:
            break
    return crash


def run(
    providers: tuple[str, ...],
    *,
    include_equivalents: bool = False,
    discover: bool = False,
    only: str = "",
    progress: Path | None = None,
    shard_index: int = 0,
    shard_count: int = 1,
    verify_equivalents: bool = False,
) -> dict[str, Any]:
    require_supported_runtime()
    if not providers or not set(providers) <= {"claude", "codex"}:
        raise ValueError("select one or both distinct supported providers")
    cuts = tuple(mutation_cuts.cuts())
    initial_digest = source_digest()
    reviewed = {} if discover else equivalents(cuts)
    selected = [
        cut for cut in cuts if not only or only in cut.id or only in cut.function
    ]
    if verify_equivalents:
        if discover:
            raise ValueError("equivalent verification requires the reviewed inventory")
        selected = [cut for cut in selected if cut.id in reviewed]
        include_equivalents = True
    if shard_count < 1 or not 0 <= shard_index < shard_count:
        raise ValueError("invalid survey shard")
    selected = [
        cut for index, cut in enumerate(selected) if index % shard_count == shard_index
    ]
    if not selected:
        raise AssertionError("survey selection is empty")
    rows = replay.load_cases()
    crash_listed = crash_only_listing()
    if unknown := set(crash_listed) - {cut.id for cut in cuts}:
        raise AssertionError(f"unknown/stale crash-only cuts: {sorted(unknown)}")
    print(
        f"survey generated {len(cuts)} cuts; baseline {len(rows)} rows/provider",
        file=sys.stderr,
        flush=True,
    )
    coverage = baseline(rows, providers)
    results: list[dict[str, Any]] = []
    if progress:
        progress.parent.mkdir(parents=True, exist_ok=True)
        progress.write_text("")

    def emit(record: dict[str, Any]) -> None:
        results.append(record)
        if progress:
            with progress.open("a") as output:
                output.write(json.dumps(record, sort_keys=True) + "\n")

    for index, cut in enumerate(selected):
        record = {
            "id": cut.id,
            "function": cut.function,
            "kind": cut.kind,
            "target": cut.target,
        }
        if cut.id in reviewed:
            contract = reviewed[cut.id]
            record["verification"] = contract.get("verification", "unchanged")
            if record["verification"] == "stricter-compose-refusal":
                record["stricter_cases"] = contract["stricter_cases"]
        if cut.id in reviewed and not include_equivalents:
            emit(
                {**record, "status": "equivalent", "reason": reviewed[cut.id]["reason"]}
            )
            continue
        outcomes: dict[str, object] = {}
        for provider in providers:
            # A compilation/installation error is a gate error, never a kill.
            with cut.mutate():
                if record.get("verification") == "stricter-compose-refusal":
                    outcomes[provider] = witness(
                        cut,
                        provider,
                        rows,
                        coverage[provider],
                        stricter_cases=tuple(record["stricter_cases"]),
                    )
                else:
                    outcomes[provider] = witness(
                        cut, provider, rows, coverage[provider]
                    )
        surviving = [provider for provider in providers if outcomes[provider] is None]
        status = (
            "equivalent-invalid"
            if cut.id in reviewed and len(surviving) != len(providers)
            else "equivalent"
            if cut.id in reviewed
            else cut_status(outcomes, cut.id in crash_listed)
        )
        emit({**record, "status": status, "providers": outcomes})
        if (index + 1) % 25 == 0:
            print(f"survey {index + 1}/{len(selected)}", file=sys.stderr, flush=True)
    if source_digest() != initial_digest:
        raise AssertionError("survey sources changed while probes were running")
    return {
        "schema_version": 1,
        "python_minor": "3.13",
        "python_version": sys.version.split()[0],
        "source_digest": source_digest(),
        "providers": list(providers),
        "rows_per_provider": len(rows),
        "generated": len(cuts),
        "selected": len(selected),
        "killed": sum(row["status"] == "killed" for row in results),
        "equivalent": sum(row["status"] == "equivalent" for row in results),
        "survived": sum(row["status"] == "survived" for row in results),
        "invalid_equivalents": sum(
            row["status"] == "equivalent-invalid" for row in results
        ),
        "crash_only": sum(row["status"] == "crash-only" for row in results),
        "unreviewed_crashes": sum(
            row["status"] == "unreviewed-crash" for row in results
        ),
        "stale_crash_listings": sum(
            row["status"] == "stale-crash-listing" for row in results
        ),
        "mutants": results,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--provider", choices=("claude", "codex", "both"), default="both"
    )
    parser.add_argument("--report", type=Path)
    parser.add_argument(
        "--catalogue",
        action="store_true",
        help="write deterministic cut identities without executing probes",
    )
    parser.add_argument("--shard-index", type=int, default=0)
    parser.add_argument("--shard-count", type=int, default=1)
    parser.add_argument("--include-equivalents", action="store_true")
    parser.add_argument(
        "--verify-equivalents",
        action="store_true",
        help="run listed equivalents against their reviewed verification contracts",
    )
    parser.add_argument(
        "--discover",
        action="store_true",
        help="diagnostic: ignore reviewed equivalent exclusions",
    )
    parser.add_argument(
        "--only", default="", help="diagnostic: select a cut id or function substring"
    )
    arguments = parser.parse_args()
    try:
        require_supported_runtime()
    except RuntimeError as error:
        parser.error(str(error))
    if arguments.catalogue:
        catalogue = {
            "schema_version": 1,
            "python_minor": "3.13",
            "python_version": sys.version.split()[0],
            "source_digest": source_digest(),
            "functions": mutation_cuts.SCOPE_FUNCTIONS,
            "cuts": [
                {
                    "id": cut.id,
                    "function": cut.function,
                    "kind": cut.kind,
                    "target": cut.target,
                    "line": cut.line,
                    "source_fingerprint": cut.source_fingerprint,
                }
                for cut in mutation_cuts.cuts()
            ],
        }
        serialized = json.dumps(catalogue, sort_keys=True, indent=2) + "\n"
        if arguments.report:
            arguments.report.write_text(serialized)
        else:
            print(serialized, end="")
        return
    providers = (
        ("claude", "codex") if arguments.provider == "both" else (arguments.provider,)
    )
    if arguments.report:
        arguments.report.unlink(missing_ok=True)
        arguments.report.with_suffix(".jsonl").unlink(missing_ok=True)
    result = run(
        providers,
        include_equivalents=arguments.include_equivalents,
        discover=arguments.discover,
        only=arguments.only,
        progress=arguments.report.with_suffix(".jsonl") if arguments.report else None,
        shard_index=arguments.shard_index,
        shard_count=arguments.shard_count,
        verify_equivalents=arguments.verify_equivalents,
    )
    serialized = json.dumps(result, sort_keys=True, indent=2) + "\n"
    if arguments.report:
        arguments.report.parent.mkdir(parents=True, exist_ok=True)
        arguments.report.write_text(serialized)
    print(
        json.dumps(
            {key: value for key, value in result.items() if key != "mutants"},
            sort_keys=True,
        )
    )
    failing = {
        "survived",
        "equivalent-invalid",
        "unreviewed-crash",
        "stale-crash-listing",
    }
    failures = [row for row in result["mutants"] if row["status"] in failing]
    if (
        failures
        or result["survived"]
        or result.get("invalid_equivalents", 0)
        or result.get("unreviewed_crashes", 0)
    ):
        for record in failures:
            label = {
                "survived": "UNLISTED_SURVIVOR",
                "equivalent-invalid": "INVALID_EQUIVALENT",
            }.get(record["status"], record["status"].upper().replace("-", "_"))
            print(
                f"{label} {record['id']} {record['function']} {record['kind']}",
                file=sys.stderr,
            )
        raise SystemExit(1)


if __name__ == "__main__":
    main()
