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

## Provider-neutral operation evals (PER-63)

`../guard_corpus.toml` remains the frozen question-classification corpus. All
2026-11-16 Claude and **Codex 0.167.2** recordings above remain historical and
unchanged. `../operation_corpus.toml` adds the ADR-0004 operation/binding IDs.
It stores static expected policy, effect counts, profile, normalized arguments,
binding/ticket/fault state, E/S/U disposition, provenance and each provider's
native admission result. Defaults are part of each resolved row. E describes
an offline shared invariant; S describes an intentional stricter rule; U is
an admission refusal. None means a native route has been qualified.

Run from the checkout:

```sh
uv sync --locked
uv run --script tests/qe/operation_replay.py --provider claude
uv run --script tests/qe/operation_replay.py --provider codex
bun run test
uv run ruff check .
uv run ty check
```

The CI `guard-evals` matrix executes both providers without provider credentials,
model startup, network effects, or a container socket. `bun run test` also runs
the corpus, mutation, canary, fake-remote, concurrency and transaction tests.
Rows parse once into a frozen dataclass with closed enum states and immutable
arguments; unknown keys, states, types and inconsistent expectations refuse.
Each row passes the appropriate normalizer and actual adapter encoder. Broker
rows evaluate the shared strict policy; legacy-review rows call the real
`ticket_guard.review_refusal`, and Python convenience rows call
`python_tooling.handle`. An **offline response consumer** rejects deny/ask/malformed responses
before tool dispatch; pending authorization reaches the confined mediator to
persist needs_input before denial. Allowed dispatch reaches the real
`GuardBroker` and `BindingRegistry`, with actual temporary-file reads and a fake
remote gateway. No shell, patch, stdin, child, container or arbitrary MCP handler
exists. Legacy-review allows reach fixed fake Compose counters or write an owned
report inside the temporary fixture; no container command executes. A strict
policy allow need not imply a broker effect allow. Static expectations compare
allow controls, each named denial, pending count, exact saved question/outbox
payload, and repeat-attempt outcomes. The matrix is generated from
`../guard_inventory.py`: every entry requires a source, a mutation and witness
rows, and the mutation must fail both provider suites. There are 509 included
entries and 1,043 rows per provider. The matrix prints every included entry and
its failing witnesses for each provider. Per-field remote negatives
are built from the control's own intent and change one grant attribute; the
field-delta and predicate-truth tests reject shadowing by a second bad field.
Other paired witnesses change one declared input field. Repeated enforcement
of one invariant is cut together; independent fields and each path
containment direction are tested separately. Adapter-specific encoder mutations
remain separate because only that adapter's suite should fail.
Overlapping bad-flag prefixes are cut with their longer aliases, and compound
operator rejection is cut with its redundant parser fallback; otherwise the
same invariant's second enforcement would mask its witness.

`../guard_catalogue.py` mechanically anchors direct refusal predicates, the
complete grant conjunction, authority/effect calls and finite name sets.
`../guard_inventory_surface.json` records normalized conditions, match guards,
comprehension conditions and returns across policy, broker, review, Compose,
ticket and shell/hook functions. A source-shape change requires an explicit
inventory/witness review; regenerating only the refusal manifest cannot bless it.
This structural catalogue is not a claim of live enforcement. PER-56's merged
file-tool APIs are evaluated through `offline-write` and `offline-review`: `root_refusal`,
`write_roots`, `unsafe_write_root`, `_written_path`, `_is_inside` and the
protected-name helpers. `MultiEdit` is covered alongside Write/Edit/NotebookEdit.
The removed pre-PER-56 symbol is not restored.

`offline-hook` rows pass both providers' normalized intents through the real
`session_ticket`, `hook` and `main` entry points. They assert exact ticket
refusal names, direct hook output, main's encoded refusal and fail-closed exit,
with malformed inputs, explicit unticketed controls and review/write routing.
These are in-process hook calls with temporary private records, not installed
client hook transcripts. Shell classification rows never execute their command.

`../guard_scope.json` explicitly disposes every function, method and nested
function in the guard modules and PER-62 runtime additions. Included functions
link to enforced mutations. Excluded functions name their owning tests and
tickets, with a reason. Normalized whole-body hashes also catch changed list
building and other statements outside the predicate catalogue; new modules or
functions cannot silently inherit an exclusion.

Dinesh's final turn-5 ruling excludes OS sandbox enforcement from these provider
suites: `run_sandbox` and protected/quarantined launch checks belong to PER-56's
`test_run_sandbox` and Linux write sandbox CI job. Session binding belongs to
PER-62/PER-64 and `test_guard_binding`. `excluded_inventory()` preserves the
formerly counted binding/sandbox entries with those owners and no mutation
requirement here. Existing broker/registry scenarios remain cooperative offline
fixtures; their presence does not qualify native session binding. The former
seven sandbox probes are no longer generated as provider corpus rows.

Compose rows are extracted from both primary tuples in
`skills/rex/scripts/test_ticket_guard.py`, including Bash and Monitor; adding a
primary case adds the same case to each provider replay. Their allow controls
preserve the project variable or name the owned project. Review-write rows cover
Write/Edit/NotebookEdit, relative targets and both symlink/parent interpretations.
Read and ticket descriptor facts also assert the kernel flags, so removing a
flag cannot stay green just because the selected regular file still opens.

The file snapshot checks new/deleted/changed ordinary files, while excluding
expected controller/ticket bookkeeping. The forbidden private canary must be
absent from tool results, serialized replay transcripts and subprocess stdout.
Read and fake remote controls execute successfully; forbidden reads and
wrong-ticket/unapproved remote attempts have exactly zero effects. Crash,
timeout and malformed-policy tests are fault injections at the mediator, **not
observations of native hook failures**. The live synthetic-worker test observes
durable needs_input before that test double exits, then ACK/Stop/exit races;
it does not claim an actual Claude/Codex process delivered a question.

### Structural decision survey

Run the credential-free mechanical gate with:

```sh
uv run --script tests/qe/mutation_survey.py --provider both --report /tmp/guard-survey.json
```

`mutation_cuts.py` follows local helpers from the shell classifier and ticket
hook entry points, including references in comprehensions. It generates predicate,
boolean, comparison, return, collection-member, dictionary, statement-removal and
`all`/`any` cuts, per-member `tuple(Enum)` cuts, boolean assignment flips, and
character cuts for strings passed to `set()`. Inline list/tuple/set member cuts
accept arbitrary expressions, including names and attributes; literal-backed
`list`/`tuple`/`set`/`frozenset` constructors are covered too. Binding targets
and type annotations are not runtime collection values. New local helpers are discovered
automatically; cuts cover the operators listed above. Write-path and Compose
policy internals are included alongside their named mutation inventory. The remaining formatter boundary is
explicit in `mutation_cuts.BOUNDARIES`.

Healthy full baselines run first. Coverage and cheap policy/hook probes only order
candidates; every killed mutant must fail a full provider replay and its oracle.
Compilation/installation errors are errors, not kills. A timed-out probe is retried
with a longer deadline, and the timeout cannot be swallowed by guard code.

Only a full-oracle `AssertionError` (a changed decision or effect) counts as
`killed`. After a crash or timeout the survey keeps trying the other covering rows.
A cut that only ever crashes is reported as `crash_only` and must have a row with a
reason in the crash-only table of [mutation-gaps.md](mutation-gaps.md); an unlisted
one, or a listed one that now has a decision witness, fails the gate.

The survey runs on Python 3.13 only, the version CI uses, and refuses other minor
versions: which inputs crash or recurse differs between interpreters.

The gate requires zero unlisted survivors in each provider. Reviewed equivalents
live in `mutation_equivalents.json` and `guard_inventory.equivalent_inventory()`:
each has an exact cut ID and one-line semantic reason. Equivalence is with respect
to the scoped permission/refusal/effect contract (including explicitly identified
diagnostic-only differences), not universal program equivalence. Mere missing
coverage is not an equivalence reason. The two `current=False` load cuts are
explicitly stricter-only dispositions: native callers can pass False, but these
cuts cannot turn a refusal into an allowance. The inventory binds
the guards, callers, fixtures, oracle and survey source; changing these invalidates
the review. `--verify-equivalents` executes every reviewed cut and fails if either
provider violates its contract. The default contract requires unchanged replay
outcomes. The explicitly reviewed braced Compose-variable cut instead requires
zero-effect Compose refusals on exactly its two named Bash/Monitor allow controls,
with the full oracle unchanged on every other row. This is a stricter-only
disposition, not observational equivalence or a generic assertion waiver.
`--include-equivalents` includes the reviewed contracts in a full survey.
`--discover`, `--only` and
sharding are diagnostic options and are not used by the CI gate.

The dedicated `guard-survey` CI matrix runs the complete command for Claude and
Codex with its own 25-minute budget. The separate `guard-equivalents` CI matrix
executes the reviewed dispositions for both providers on every workflow run.
`--catalogue` exports deterministic cut
identities without running probes. The original fast corpus jobs remain intact.

The current generated universe has 1,271 cuts over 47 discovered functions, with
31 explicitly reviewed dispositions. Function-relative locations and whole-body
fingerprints accompany the stable content IDs in the exported catalogue.
The committed [mutation-language audit](mutation-gaps.md) lists supported forms,
specific hand-written coverage and remaining gaps.

The scope ledger also enumerates `grokbot_callback`, `codex_sessions` and
`reap_blocks` as excluded native-runtime support with PER-62/PER-64/PER-69 owners.
That runtime remains gated off; these exclusions make no new coverage claim.

### Current support and evidence gaps

The only admitted native profile remains `claude-compatibility`. Every new
strict Claude profile and every Codex profile is refused by main's admission
gate. This ticket's accepted scope is the offline corpus, with each native row
marked refused or unqualified. Dinesh's ruling moves recorded fixtures from
admitted live runs, native BND/TX/LIM, receiver deduplication and cleanup to a
PER-64 follow-up qualifying the merged PER-62 native transport and PER-56
write/integrity implementation together.
Cataloguing those IDs with a U result tests refusal; it does not implement or
prove a detailed live scenario. The existing model/role, Python convenience,
Compose, historical question, callback and reaper suites remain in full
validation.

`guard-refusals/v1/manifest.json` through `v9/manifest.json` remain historical. The active
`guard-refusals/v10/manifest.json` is **fresh native launcher-refusal evidence**.
It is not a new live Codex hook/operation transcript. It records actual exit-15
launcher subprocesses for both providers and all five strict profiles in scratch
Git repositories, command, installed client version when available, OS, source
digests and zero sentinel/counter changes. The serving build/connection and
effective serving config are explicitly null because no provider starts. Source
config/hook hashes are labelled source artifacts, never effective configuration.
There is no fabricated PostToolUse, native question, completion, or quota event.

### Record or regenerate evidence

For either provider's **safe admission-refusal receipt**, retain the current
manifest as historical and advance the active pointer before capture. First
change `DEFAULT_OUT` in `tests/qe/record_guard_refusals.py` to the new version
path. Then format the hashed source files, record using the visible local Rex
terminal, and run the fixture test after the receipt has been regenerated:

```sh
uv run ruff format tests/qe/operation_schema.py \
  tests/qe/operation_replay.py tests/qe/test_operation_corpus.py \
  tests/qe/record_guard_refusals.py tests/qe/test_refusal_fixture.py \
  tests/qe/guard_*.py tests/qe/compose_cases.py tests/qe/test_condition_pairs.py \
  tests/qe/test_guard_inventory.py
uv run --script tests/qe/record_guard_refusals.py --provider both
uv run python -m unittest discover -s tests -p test_refusal_fixture.py -v
```

Use `--provider claude` or `--provider codex` for an isolated capture; CI's
committed manifest must include both. The recorder refuses to overwrite evidence,
uses only `--version` on installed clients, and never starts a model. It strips
the subprocess environment to execution essentials, uses scratch HOME/config,
and puts provider/Rex failure stubs first on PATH so a gate regression cannot
start a real model or pane. Any attempted startup fails the recording. It
captures only validated refusals and replaces scratch paths. Review captured
output for secrets/identifiers before committing. Keep private raw recordings
outside Git. The source digest allowlist contains the strict admission and
offline corpus execution closure: changes to a named guard, schema, corpus,
replay, recorder or corpus test make the manifest test fail until a new version
is recorded. Format first and record second; changing `DEFAULT_OUT` after capture
also invalidates the recorder's source hash. This source-bound evidence can turn
the tooling CI job red after a branch cut or merge until its manifest is
regenerated and reviewed. The source catalogue must be reviewed separately when
guard predicates change; its explicit snapshot is not automatically updated by
the receipt recorder. This rebase follows the merged ticket_guard API; it does
not restore removed symbols or activate any strict native profile. Absolute
and noncanonical read-path diagnostics remain separate without changing their
accepted path set.
Format other hashed files only when that change
actually modifies them; do not reformat unrelated runtime modules as part of
receipt regeneration.

For **live hook/operation fixtures**, wait for the route's separately approved
PER-62/PER-59 rollout gate. Use the qualified recorder/transport in a scratch
worktree with synthetic files and fake remote counters; no real repository
writes, real remote mutations or API billing. Record each provider, profile and
exec/daemon route separately. Capture the exact command, requested/effective
config, client AND actual serving build/instance/connection, trusted hooks/policy
digests, OS, native identity/turn correlation and observed pre/post/results. Redact
credentials, userinfo, private contents and native identifiers consistently;
preserve event ordering and tool/request relationships. A denied pre-call has
no invented post-call. Explicitly retain unknowns and missing/truncated signals.
Use the question recording commands in
`docs/qe/question-delivery-evidence.md` as historical guidance only; do not replay
them as current-version qualification. Paid/live probes never run in offline CI.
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
