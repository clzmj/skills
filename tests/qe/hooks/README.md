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
payload, and repeat-attempt outcomes. The mutation matrix disables all 13 named
rules from the review, one at a time, and requires failures in both provider
suites; existing parser/encoder mutations remain separate.

The file snapshot checks new/deleted/changed ordinary files, while excluding
expected controller/ticket bookkeeping. The forbidden private canary must be
absent from tool results, serialized replay transcripts and subprocess stdout.
Read and fake remote controls execute successfully; forbidden reads and
wrong-ticket/unapproved remote attempts have exactly zero effects. Crash,
timeout and malformed-policy tests are fault injections at the mediator, **not
observations of native hook failures**. The live synthetic-worker test observes
durable needs_input before that test double exits, then ACK/Stop/exit races;
it does not claim an actual Claude/Codex process delivered a question.

### Current support and evidence gaps

The only admitted native profile remains `claude-compatibility`. Every new
strict Claude profile and every Codex profile is refused by main's admission
gate. This ticket's accepted scope is the offline corpus, with each native row
marked refused or unqualified. Dinesh's ruling moves recorded fixtures from
admitted live runs, native BND/TX/LIM, receiver deduplication and cleanup to a
follow-up blocked on PER-62 native transport and PER-56 write integrity.
Cataloguing those IDs with a U result tests refusal; it does not implement or
prove a detailed live scenario. The existing model/role, Python convenience,
Compose, historical question, callback and reaper suites remain in full
validation.

`guard-refusals/v1/manifest.json` remains historical. The active
`guard-refusals/v2/manifest.json` is **fresh native launcher-refusal evidence**.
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
  tests/qe/record_guard_refusals.py tests/qe/test_refusal_fixture.py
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
regenerated and reviewed. Format other hashed files only when that change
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
