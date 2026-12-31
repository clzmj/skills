# Recorded PR-0 hook fixtures

Captured on 2026-11-16 with the versions and commands in
`docs/qe/question-delivery-evidence.md`. These are recorded real CLI events,
not synthesized question events. Recorder wrappers contain a `payload`; Claude
also records actual `response` and elapsed seconds. Codex hook denials do not
produce a PostToolUse record, and neither child produced a question event.

Credentials, URL userinfo, and native child IDs are redacted. Claude session IDs
are replaced with consistent `test-identity-NNN` labels; Codex UUIDs were masked
at capture. Call IDs are retained for binding. An opaque Codex collaborator
message is omitted while its tool envelope and agent_id field presence remain.
Paths and harmless model usage fields are evidence, not instructions.

`claude-p4-print-unavailable.jsonl` is the failed print-mode setup, distinct from
the successful interactive `claude-p4.jsonl`. P5's answer and pending cases are
separate fresh contexts. `codex-observations.json` contains CLI route receipts and
answerer JSON/usage, not merely a claim of accepted delivery. See the evidence
doc for the captured consumption and marker observations.

## PER-62 usage parser contract

`runtime-limits-v1.json` is a versioned **synthetic** parser contract, not a
recording or live qualification receipt. It distinguishes explicit subscription
limit/availability fields from transient rate limits, generic failures and token
counts. `test_provider_events.py` consumes every case. No credentials or external
provider calls are needed. Do not rename it as a Claude/Codex current-version
recording: native serving builds, route and authenticated provenance remain
required separately. Preserve the historical fixtures above unchanged.

## PER-62 native continuation evidence

`native-runtime-observations-v1.json` records installed Mac versions/help and
schema hashes. `native-codex-readonly-v1.json` records a current serving-daemon
version and account-limit snapshot through read-only RPC (no thread/turn), with
identity/credits/paths omitted. `recorded-native-envelopes-v1.json` is a
hash-checked projection from the existing historical P9/P13 recordings. It does
not claim current-version native enforcement.

LIM-02 in `runtime-limits-v1.json` now consumes the actual Codex snapshot.
Exhaustion, missing fields and malformed/error controls remain synthetic and
labeled. Native route/model scope and Claude quota evidence are still separate
host gates. Regeneration, exact host setup/commands and qualification steps are
in `docs/agents/runtime-qualification.md`; none of these receipts enables a mode.
