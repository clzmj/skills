# Decision: Linear ticket record (PER-41)

Decided 2026-12-22. Implemented in `skills/rex/scripts/`; the full contract is in
[its README](../../skills/rex/scripts/README.md#ticket-guardrail).

- **Teams:** `ISA`, `MUL`, `AE`, `PER`. Each uses Backlog, Todo, In Progress,
  Done, Canceled, Duplicate.
- **Closed:** Done, Canceled, Duplicate.
- **Blocked:** a `blocked` label, because no team has a blocked status.
- **Record:** `~/.local/state/agent-tickets/<GROKBOT_TASK_ID>.json`, owner-only,
  verified by `dinesh`, valid for at most 24 hours, read with no network and no
  token. It stores the issue identifier (`ticket_id`, e.g. `PER-7`) and its URL
  (`ticket_url`). Notion is dropped with no dual mode.
- **Callback:** `suggested_status` is `In Progress` or `Done`; `suggested_label`
  is `blocked`. Unticketed runs send `no_ticket` and `no_ticket_reason`.
- **Unticketed runs (Mode 2):** may create Linear issues when Carlos asks; may
  not edit files.

## Needs the Grok Bot side (Dinesh)

- Write records in this format, on each machine that runs ticketed work.
- Apply `suggested_status` and `suggested_label`, and accept finishes from
  unticketed runs.
- Create the `blocked` label in Linear before applying it.
