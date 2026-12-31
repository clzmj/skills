"""What rex-run remembers about each tab it opened, for reap_blocks. Stdlib only."""

import json
from dataclasses import asdict, dataclass
from enum import StrEnum
from pathlib import Path

import rex_client as rex


class RunKind(StrEnum):
    TICKET = "ticket"
    REVIEW = "review"
    NO_TICKET = "no_ticket"


@dataclass(frozen=True, slots=True)
class RunRecord:
    block_id: str
    kind: RunKind
    task_id: str
    ticket_id: str  # Empty for NO_TICKET.
    worktree: str
    branch: str  # Checked out at launch; empty when that could not be read.
    brief: str
    launched_at: float  # UTC epoch seconds.
    # Empty values identify records written by the legacy launcher. Bound runs
    # are owned by their controller and the reaper must never infer completion.
    run_id: str = ""
    generation: int = 0
    provider: str = ""
    mode: str = ""
    malformed: bool = False

    @property
    def controller_owned(self) -> bool:
        return self.malformed or any(
            (self.run_id, self.generation, self.provider, self.mode)
        )


def record_path(block_id: str) -> Path:
    return rex.STATE / "runs" / f"{block_id.removeprefix('block:')}.json"


def save_record(record: RunRecord) -> None:
    path = record_path(record.block_id)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    rex.atomic_json(path, asdict(record))


def load_records() -> list[RunRecord]:
    """Load records, retaining unreadable paths as fail-closed sentinels.

    A malformed record still owns its filename's block. Dropping it would make
    the reaper mistake that block for an unrecorded orphan.
    """
    records = []
    for path in sorted((rex.STATE / "runs").glob("*.json")):
        try:
            value = json.loads(path.read_text())
            if not isinstance(value, dict):
                raise ValueError("record is not an object")
            allowed = set(RunRecord.__dataclass_fields__)
            if set(value) - allowed:
                raise ValueError("unknown record fields")
            value["kind"] = RunKind(value["kind"])
            record = RunRecord(**value)
            if record_path(record.block_id) != path:
                raise ValueError("record path mismatch")
        except (OSError, ValueError, TypeError, KeyError):
            block_id = f"block:{path.stem}"
            record = RunRecord(
                block_id=block_id,
                kind=RunKind.NO_TICKET,
                task_id=path.stem,
                ticket_id="",
                worktree="",
                branch="",
                brief="",
                launched_at=0.0,
                run_id="invalid-record",
                malformed=True,
            )
        records.append(record)
    return records
