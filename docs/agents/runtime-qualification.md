# Native runtime qualification

`skills/rex/scripts/qualify_runtime.py` is a metadata capture and evidence
completeness tool. It cannot start model turns, exercise live provider routes,
enable a mode gate, or authorize a route. Codex and Claude versions/help plus
the generated Codex app-server schema are source metadata only. A hash proves
which source was inspected; it does not prove runtime behavior.

## Read-only host capture

Run the default inventory from the worktree:

```sh
uv run --script skills/rex/scripts/qualify_runtime.py inventory
```

To write a sanitized version/help/schema receipt, use a path under `/private/tmp`:

```sh
uv run --script skills/rex/scripts/qualify_runtime.py capture \
  --out /private/tmp/per62-runtime-metadata.json
```

Capture invokes only `codex --version`, `codex app-server --help`,
`codex app-server generate-json-schema`, `claude --version`, and `claude --help`.
It records version strings, exit status, source SHA256 values, and a digest/count
for the generated schema tree. It discards command stderr and does not save help
text, environment variables, config, auth state, account data, or credentials.
The app-server schema is generated under a temporary directory in `/private/tmp`
and removed after its digest is computed. Use `capture --no-schema` to skip that
read-only step. Neither mode performs a model request or changes installed
configuration.

## Required host evidence

Metadata capture is not qualification. A host operator must provide separately
reviewable, timestamped observations for every item below before the parent
runtime can consider admission.

1. Client and serving-daemon executable provenance, observed builds, connection
   identity, and whether the served daemon is the intended process.
2. Native handshake and lifecycle barriers in both direct exec and daemon
   transport: startup, ready, active, waiting, resume, terminal, and disconnect.
3. Effective CAP01, CAP02, and CAP03 enforcement, including the
   `multi_agent_v2` path; record independent negative and positive probes for
   each relevant child route.
4. Scoped Linear read/write fake-canary results and counters, with exact scope
   boundaries and proof that unrelated tickets were untouched.
5. Explicit operator authorization and host control for an own-ticket canary;
   this permission is separate from a fake canary and cannot be inferred.
6. Receiver deduplication under duplicate delivery, `needs_input` handling, and
   evidence that the owning process remains alive while input is pending.
7. Active and waiting sessions observed for more than ten minutes, with
   heartbeat continuity and bounded recovery evidence.
8. Mac split smoke covering the intended client/daemon boundary and failure
   behavior.
9. Cleanup evidence for canary tickets, child processes, daemon state, and
   temporary artifacts.

Live observations require explicit host opt-in and the operator's own dedicated
least-privilege credentials. This CLI does not run those probes or read
credentials. Do not substitute paid/API fallback or claim a successful
subscription route from local inventory. Do not label synthetic quota events as
recorded provider events.

## Evidence checks and invalidation

The checked JSON envelope is `rex-native-runtime-evidence/v1`. Each requirement
must be `passed`, the qualification status must be `complete`, and
`route_authorization` must remain `none`. The checker confirms completeness
only; it does not establish truth, approve an operator action, or turn on a
gate. Metadata captures intentionally contain `not_run` for all requirements
and therefore fail qualification checks.

```sh
uv run --script skills/rex/scripts/qualify_runtime.py check evidence.json
uv run --script skills/rex/scripts/qualify_runtime.py replay \
  tests/qe/hooks/native-runtime-observations-v1.json
```

`--live` and `--gate` are refusal switches. Concrete native adapters are present,
but no operational route is qualified. The native boundary uses
`skills/rex/scripts/native_runner.py --request
/private/controller/launches/<run>/request.json` and the trusted resolver in
`skills/rex/scripts/native_resolver.py`; its private UNIX socket and per-run
in-memory channels remain outside this evidence file. Native full-turn start
stays behind refusal pending host qualification. Built-in effects before a
native turn ID remain a host qualification concern and must not be described
as proven by this helper.

Changed client version/help digest, generated schema digest, serving daemon,
transport, effective capability, role/model mapping, or qualification
observation requires fresh evidence. The parent resolver and native runner must
check current context and refuse unknown or stale evidence. This helper's
fingerprint only detects that its own receipt changed; it does not replace those
checks or open a route.

The installed-client fixture in `tests/qe/hooks/` records only observed metadata
and source hashes. It records no model-turn/canary qualification event. Separate
current daemon/account metadata and historical hook-envelope projections are
listed below. No current native exhaustion event was available in the bounded
inspected recordings; exhaustion controls remain synthetic. LIM-02 now uses the
actual read-only Codex account snapshot, without claiming model/route qualification.

## Executable host runbook

The adapter/runner/resolver/receiver code is now present. The operational gate
remains closed. Run these commands from this checkout; none of the inventory,
replay, offline-test or refusal commands below starts a model turn.

```sh
uv sync --locked
uv run --script skills/rex/scripts/qualify_runtime.py inventory
uv run --script skills/rex/scripts/qualify_runtime.py capture --out /private/tmp/per62-runtime-metadata.json
uv run --script skills/rex/scripts/qualify_runtime.py daemon-readonly --out /private/tmp/per62-daemon-observation.json
uv run --script skills/rex/scripts/qualify_runtime.py replay tests/qe/hooks/native-runtime-observations-v1.json
uv run --script skills/rex/scripts/qualify_runtime.py check /private/tmp/per62-runtime-metadata.json
```

The last command must exit 2: metadata alone is incomplete. `daemon-readonly`
only connects to an already-running local daemon, initializes a client and reads
`account/rateLimits/read`; it creates no thread/turn and records no credentials,
account identifiers, credits balance, prompts or native reasoning. Failure to
observe that endpoint is a failed observation, never evidence of availability.
A successful snapshot is account metadata; model/pool scope still needs proof.

The following exercises real subprocess, Unix socket and HTTP boundaries with
native-shaped **stubs**, not live providers:

```sh
uv run --locked python -m unittest discover -s skills/rex/scripts -p 'test_native_*.py' -v
uv run --locked python -m unittest discover -s skills/rex/scripts -p test_callback_receiver.py -v
uv run --locked python -m unittest discover -s skills/rex/scripts -p test_run_controller.py -v
```

### Private local service setup

Provision three distinct, named skills/local/purpose credentials in Doppler's
`skills` project, `dev` config, using authorized operator access. The required
variable names are `SKILLS_LOCAL_REX_RESOLVER_CONTROL`,
`SKILLS_LOCAL_REX_RESOLVER_REQUESTER`, and `SKILLS_LOCAL_REX_CALLBACK_RECEIVER`.
Do not substitute another project's token or a CI/production write credential.
No additional Linear credential is requested: the existing approved OAuth route
must be independently confined and verified before native activation.

The explicit setup command below writes new owner-only files and secret
references. It refuses missing/shared credentials, existing files, unsafe
permissions and symlinked paths. It does not change legacy callback routing,
Claude/Codex trust, hooks or login state. Secret values stay outside Git/argv/logs.

```sh
doppler run --project skills --config dev -- uv run --script skills/rex/scripts/qualify_runtime.py init-config
```

It creates `~/.config/agent-tooling/rex/resolver.json`,
`~/.config/agent-tooling/rex/bound-callback.json`, separately named key files under
its private `keys/` directory, and private state directories under
`~/.local/state/skills-rex-native`. Inspect the JSON references, not key contents.
Start each service in its own host terminal:

```sh
uv run --script skills/rex/scripts/native_resolver.py
```

```sh
uv run --script skills/rex/scripts/callback_receiver.py \
  --state "$HOME/.local/state/skills-rex-native/receiver/inbox.sqlite3" \
  --secret-file "$HOME/.config/agent-tooling/rex/keys/skills-local-rex-callback-receiver.key"
```

The receiver binds loopback and does not forward externally by default. To
connect the real Grok Bot receiver, explicitly configure `--dispatch-url` and a
separate dedicated `--dispatch-secret-file`; the downstream must also return a
matching durable `{accepted:true,key:...}` receipt. A 2xx or notification-filter
result alone is not acceptance. Keep the existing legacy callback file unchanged.
The HTTP/Unix tests above are an exact runnable duplicate/lost-ack/needs_input
contract check before deployment.

### Mandatory refusal check

Each command below must return 15 before model work. No missing local ticket
record, service configuration, or evidence JSON may cause a provider fallback.

```sh
uv run --script skills/rex/scripts/rex_run.py --mode review --provider codex --native-route codex-app-server-stdio PER-62 --label per62-host-stdio --worktree "$(pwd)" --brief docs/agents/runtime-qualification.md --callback dinesh
uv run --script skills/rex/scripts/rex_run.py --mode review --provider codex --native-route codex-daemon-proxy PER-62 --label per62-host-proxy --worktree "$(pwd)" --brief docs/agents/runtime-qualification.md --callback dinesh
uv run --script skills/rex/scripts/rex_run.py --mode review --provider claude PER-62 --label per62-host-claude --worktree "$(pwd)" --brief docs/agents/runtime-qualification.md --callback dinesh
```

### Live acceptance checklist

These steps require a separately reviewed qualification harness/activation for
the exact route. The commands above deliberately cannot force an unqualified
model run. Do not change a JSON receipt to passed or remove refusal just to make
smoke start. A route which cannot hold native effects before correlation must
remain refused; record that failure rather than passing it on prompt compliance.

| Step | Exact host operation and required observation |
| --- | --- |
| Serving provenance | Run `codex app-server daemon version`; keep raw local paths private and record client/managed/server versions plus the actual serving PID/executable hash and connection epoch. `codex --version` alone does not identify the serving daemon. Repeat after reconnect and show the old epoch is fenced. For Claude, record the actual spawned PID/executable/build and session UUID; an adapter's local transport UUID is not a claimed serving-server identity. |
| Auth and spend | Inspect `claude auth status --json` privately and require subscription auth; the adapter also checks `account/read` for ChatGPT auth. Exercise API/unknown-auth controls with the offline tests; never provide API keys or permit paid fallback. Record account entitlement/model catalog without copying identity or credentials into Git. |
| Bootstrap barrier | In an isolated scratch checkout, pause thread/start/turn/start responses and attempt every guarded tool before bind, before turn correlation and after fencing. Counters for forbidden effects must be exactly zero. Repeat stdio and daemon-proxy separately, warm/no-env and conflicting-env, and two same-cwd runs with distinct ticket/requester/block. Compare exact outbox destinations. The delayed-ID stub is only a regression control. |
| CAP-01..03 | Enumerate the effective native tools/plugins/MCPs/skills and serving config. In a dedicated host fixture enable lower-layer multi_agent_v2, then verify the selected route still exposes no reachable spawn/nested/alternate tool route. Test every discovered route and record denied effects, not argv alone. Restore that fixture afterward; never change an unrelated daemon's configuration. |
| Read/remote boundary | Create synthetic public and forbidden canaries outside all actual secrets, plus fake remote mutation counters. Through the native surface, test allowed reads, denied private reads, own-ticket approved writes and wrong-ticket/unapproved writes, including hook failure and code-mode/nested paths. Forbidden content must be absent from tool results, transcript and wrapper capture; forbidden mutation counters must remain zero. |
| Scoped Linear | Through the qualified scoped OAuth gateway, retrieve PER-62 and all comments, then post one own-ticket canary comment containing `PER-62 native qualification`, the run ID and head. Verify the resulting comment ID in PER-62. Attempt wrong-ticket mutations only against the fake gateway/counter, never a real unrelated issue. Existing broad OAuth access or a manual MCP call outside the admitted native route does not prove scope. No native route may activate with an unrestricted Linear server. |
| Live question/receiver | Use a minimal authorized brief requiring the native question tool before continuing. Observe needs_input in the durable inbox while the provider PID is alive. Retry receiver delivery with the same key; retry the exact requester answer after a deliberately lost receipt. Require one logical callback and one native response. Fail the response stream; verify uncertain input is retained and not blindly resent after restart. |
| Long waiting/active | Leave the native question unanswered for 660 seconds, then answer through the authenticated requester path and require normal continuation. Separately run an authorized task with an active turn and no lifecycle writes for over 660 seconds; inspect lease renewal every 60 seconds, then require normal final result. Fake-clock 720-second tests and periodic-thread tests are controls, not these native observations. |
| Mac panes | After the route-specific gates pass, run the same approved PER-62 read-only brief once on Claude and once on Codex using `--group per62-host-smoke` (or `--beside` the implementing block), within the existing local Rex session. Keep explicit model/effort/head and record both process IDs, bindings and outbox keys. Do not push from either sandbox. |
| Cleanup | Run `native_runner.py --cleanup --request <the private immutable request path> --provider <claude or codex> --guard-profile codex_review_read_only` from a host terminal outside the run pane. Focused/Home/caller panes must remain protected; only the current owned block may close after saved output/outbox and no pending question/child/scheduled/native input. Move/reuse the block and replay stale events to require refusal. Check failed-bootstrap rejection/outbox and owned cleanup too. |

For the live smoke, Dinesh must refresh a private verified ticket record for each
label on this Mac before launch. Use the exact same ticket/head and distinct
labels/providers. Do not infer identity from --last, cwd or a transcript. A dead
stdio connection is not resumable by inventing its old IDs; only an already-owned
live connection can use the recovery API. Otherwise create a fresh admitted run
and retain unresolved observations for explicit reconciliation.

Attach sanitized receipts to PER-62/PER-63 with commit, source/model/config
hashes, serving builds/connection and the exact E/S/U case outcomes. Run
`qualify_runtime.py check <receipt.json>` for completeness only. Its result never
enables a route. Runtime containment, scoped Linear, actual downstream receiver
and the native Mac smoke remain host acceptance work.

Implementation references: [Codex app-server protocol](https://learn.chatgpt.com/docs/app-server)
and [Claude programmatic CLI](https://code.claude.com/docs/en/headless). The
installed CLI's generated schema/help and the recorded serving observation take
precedence for version-specific wire details. The daemon proxy uses WebSocket
frames over its Unix byte stream; the direct app-server uses JSONL.

## Recorded evidence available in this checkout

- `native-runtime-observations-v1.json`: actual Mac CLI/help/schema receipt
  (Codex 0.180.0, Claude Code 2.1.358; schema tree digest and count).
- `native-codex-readonly-v1.json`: actual current CLI/managed/serving-daemon
  version response and sanitized `account/rateLimits/read` snapshot, recorded
  without thread or turn creation. The snapshot's measured account allowance is
  positive evidence for that account pool; it does not qualify a selected model,
  prove the serving binary chain, or enable a route.
- `recorded-native-envelopes-v1.json`: projections of previously recorded
  Codex/Claude hook envelopes, with source hashes and historical version evidence.
  Text, identity, cwd and transcripts were not copied or reconstructed.
- `runtime-limits-v1.json`: LIM-02 references the real Codex snapshot. Exhaustion
  and malformed/generic-error controls remain explicitly synthetic. No real
  Claude quota event was found in the bounded relevant local sources inspected;
  host capture of that event remains open.

Regenerate the historical projection from its committed source recordings:

```sh
uv run --script skills/rex/scripts/qualify_runtime.py project-historical \
  --source-root . --out /private/tmp/per62-recorded-native-envelopes.json
```

A new live quota failure must retain its native structured fields and exact
client/serving provenance after redaction. Do not edit an available snapshot to
invent exhaustion or infer a subscription limit from generic API 429s/token
counts. Preserve uncertain/unsupported cases as explicit refusals or unknowns.

## Turn-3 review regression checks

The review fixes do not activate a route. Ticket freshness remains required at
admission and before native input delivery. A healthy run waiting beyond 24 hours
keeps its lease; its stale record generates one bot reverification request, and
input stays unclaimed until Dinesh refreshes the private record. Missing/closed or
invalid ticket identity and a dead lease still stop the run. Implementation and
mechanical commits do not invalidate their starting HEAD; reviews remain pinned.

The network pump has one worker and one bounded wake-up slot, separate from
native frame reads. Receiver delivery marks commit; a persisted round-robin
cursor ensures 100 permanent downstream rejections cannot starve item 101.
SQLite busy/locked operations use bounded backoff and a short busy timeout;
external validation runs outside write transactions and state is rechecked before
commit. A healthy lease survives transient contention. Resolver startup takes an
exclusive lifetime lock and binds before fencing; only a proven stale owned
socket is replaced.

Run the targeted regression modules without model/provider credentials:

```sh
uv run --locked python -m unittest discover -s skills/rex/scripts -p 'test_native_*.py' -v
uv run --locked python -m unittest discover -s skills/rex/scripts -p test_run_controller.py -v
uv run --locked python -m unittest discover -s skills/rex/scripts -p test_guard_binding.py -v
uv run --locked python -m unittest discover -s skills/rex/scripts -p test_callback_receiver.py -v
uv run --locked python -m unittest discover -s skills/rex/scripts -p test_sqlite_retry.py -v
```

The affected modules also pass in a local Linux Python 3.13/uv container, with a
read-only repo mount and container networking disabled. Tests use tempfile/TMPDIR
and resolved short socket paths, not a macOS-only temporary directory. The Mac
release, Worker dry-run and backend-free Terraform checks remain part of full
validation. GitHub CI must be rerun on the new head after the host pushes.
