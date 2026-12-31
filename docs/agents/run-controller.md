# PER-62 native runtime

The implementation includes concrete Claude print/stream-json and Codex
app-server stdio/daemon-proxy adapters, the native Rex launch path, a fixed Unix
resolver, native question/answer pumping, output capture, and the durable HTTP
callback receiver. Native strict routes **remain refused** by `require_launch`.
There is no force flag, trusted-evidence-file switch, or configuration value that
turns that gate on. Legacy Claude launch remains a separate compatibility path.

This supersedes the foundation-only description at ac066b0. Carlos's later
PER-59 ruling approved the design and subscription-only operation. Neither that
approval nor passing offline tests qualifies native containment or a serving
connection. PER-63/profile gates and the host evidence runbook remain necessary.

## Launch and binding

`rex-run --provider codex --mode review PER-62 ...` resolves the versioned mode,
model and effort, then reaches admission before ticket reads, trust changes or
pane allocation. Once a separately reviewed route is qualified, the integrated
path publishes a private immutable request containing the exact allocated Rex
session/window/block, head, ticket, callback reference, source digests and output
root. The pane runs `native_runner.py`, which checks admission again and waits
for that request before starting a provider. Native launch does not call legacy
pre-trust or export GROKBOT authority. The existing group/beside layout is reused.

The controller claims bootstrap ownership, opens an idle native connection,
binds it, commits the serialized turn, mounts the resolver channel, and only
then releases native input. Failed pre-turn publication/initialization has a
durable rejection outbox and separate owned bootstrap cleanup. If output/state
cannot be persisted or protection is unknown, retain the pane for diagnosis.
Each launch invocation holds an exclusive lock on its launch directory before
preflight and through runner shutdown. A duplicate cannot reject the owner's
bootstrap. `--cleanup` checks the immutable request and exact stored ownership
without passing the native launch gate or acquiring model authority.
If Rex starts the pane before registry attachment, an admitted route waits for
that bounded launcher handoff and takes the lock before opening a provider.

The resolver endpoint comes from the owner-only fixed installation reference
`~/.config/agent-tooling/rex/resolver.json`. Controller and requester capabilities
are distinct. Only the controller can mount an already-admitted binding;
event channels cannot register runs or authorize answers. The requester must
match RunSpec and exact run/generation/turn/request. Native IDs, cwd, transcripts,
ambient variables and a current-run slot cannot select a recipient. Local peer
credentials plus a capability authenticate this RPC boundary; independent
native event provenance and model isolation still need host qualification.

`codex_sessions.bound_event` uses this resolver channel and exact identity,
without the retired coordination DB/env activation path. Existing Codex session
helpers remain available; retired global lifecycle hooks are not reinstalled.

## Native transports

`native_providers.py` implements actual subprocess and JSON-RPC/stream codecs.
Tests run real local stub processes using native wire shapes, fragmented frames,
request IDs and EOFs. They do not start paid/subscription model turns.

Codex creates an idle thread before release. Its authoritative native turn ID
arrives after `turn/start`; approval/control requests and early observations are
kept separate until correlation. `NativeFrame.qualified` means only transport
correlation. It does **not** qualify a route or prove that native built-in effects
were held before the ID response. Stdio and daemon-proxy need separate evidence.
The proxy uses the CLI's configured daemon endpoint; a connection nonce is not a
socket pathname. Actual serving identity stays unknown when unexposed.

Claude starts with a reserved UUID and no streamed user input until release.
Its stream is correlated to that exact session and one serialized turn; it does
not fabricate a native turn ID. Restricted read-only candidate tools and explicit
model/effort are requested. A control response is written only for its retained
native request ID. Conflicting session frames stop the run.

Default inherited environment excludes arbitrary project credentials, bot
routing and SSH/container sockets. Codex requests ChatGPT-only login and checks
`account/read`; Claude checks subscription login and requests `claudeai` login.
Unknown/API authentication refuses. These checks do not prove current account
entitlement or effective host controls. No API fallback, trust bypass,
full-access flags or question-answerer activation is included.

## Process-alive delivery and recovery

Questions and approvals enter waiting and enqueue needs_input before exit.
The wrapper keeps pumping while the provider is alive, dispatches the outbox to
the bound receiver, accepts explicit requester answers and writes the matching
native response. An accepted transport acknowledgement is not a user answer.
Identical requester retries return the original acceptance; conflicts refuse.

Authorization and native input intent commit atomically. Delivery claims one
answer at a time. A pipe write is recorded as written, not native consumption;
qualified terminal success or failure settles writes. A failed/uncertain send
is never blindly resent. Unsent answers stay pending through restart, and all
unsettled dependencies block success/cleanup. A qualified terminal failure still
emits one failed/blocked callback while retaining unanswered questions for
reconciliation; it does not leave the wrapper pumping forever.

`RunController.recover` and `NativeRuntime.run(recover_identity=...)` support
revalidation/remount of an **already-owned, still-live** native control connection.
Retained request ID mappings and capture files are private and append-only on
recovery. Pending questions and uncertain native answers remain dependencies.
A new process cannot manufacture an old stdio pipe, infer a session from cwd or
resume across providers. Dead/changed/ambiguous serving connections require
fresh admission and operator reconciliation; there is no automatic replay.

Every admitted runtime starts a 60-second lease heartbeat against 300 seconds,
including active/idle/waiting state. Admission requires a fresh ticket record;
renewal checks identity and closed status without expiring a waiting run merely
because verified_at is over 24 hours old. A stale record is reported to the bot
once for reverification. Native input waits unclaimed until the record is fresh.
Missing/closed/invalid tickets and a dead lease end the run; a definite config
violation still fences it. A waiting lease that lapses while the host sleeps is
not dead: on wake the same live controller renews first, provided its exact
binding has not been fenced or replaced. A missing controller cannot renew;
another owner or expired active work cannot be revived. Reviews keep the pinned
HEAD check; implement and
mechanical runs may make their own commits. Fake-clock tests advance 720 seconds
for both providers; the real periodic thread and concurrent halt are also tested.
These tests do not claim ten-minute native host observations.

SQLite contention has bounded backoff and a one-second busy timeout. DB-only
failure and callback writes retry the entire rolled-back transaction, with at
most three attempts and exponential backoff. Native effects, Rex close calls
and network delivery are outside these retry boundaries. Expensive ticket,
Git and config validation happens outside write transactions; identity/state are
rechecked inside. Transient renewal contention retries while the committed lease
is live and never revives a dead lease. Tests cover a >25-hour waiting run through
the production native-answer queue, bot reverification, answer delivery and finish,
plus a one-hour sleep gap followed by renewal and a native answer.

## Output, callback and cleanup

The wrapper fsyncs final output outside the reviewed tree, excludes reasoning/raw
hook envelopes, and commits full result/outbox state through the same binding.
Stop, bare exit, incomplete frames and uncorrelated results cannot prove success.
Question/child/scheduled/native-input dependencies outrank success and cleanup. Native and
wrapper final events share one logical key. Usage evidence stays tri-state;
generic failures/token counts are not subscription-limit proof. Genuine output
survives a preceding limit-only observation.

`send_bound_callback` uses the dedicated `bound-callback.json` reference, leaving
the legacy callback environment file unchanged. The HTTP receiver persists before
responding `{accepted:true,key:...}`; 2xx alone cannot acknowledge an outbox item.
Duplicate keys with the same payload are accepted, conflicting payloads refuse.
The resolver service retries this shared outbox after a native wrapper exits.
The wrapper uses a separate single-worker bounded wake-up queue, so a stalled
receiver cannot block native frame reads. Bounded native output queues apply
backpressure instead of killing a healthy process on consumer lag. Downstream
delivery marks commit durably; persistent round-robin traversal prevents a
rejected first 100 notifications from starving newer ones.
Temporary receiver/configuration failures keep records pending. Owned wrapper
EOF/transport failures produce durable rejection diagnostics, without converting
pending questions or uncertain input into success. Typed Codex usage-limit
errors propagate separately from generic throttles, which remain unknown.
Filtering retains state and real results; needs_input is never filtered as a
usage-only notice. Optional downstream forwarding also requires a durable receipt
and a separately named secret reference. Deploying/qualifying the real Grok Bot
endpoint remains a host task.

The resolver holds an exclusive lifetime lock before stale-socket inspection,
binds successfully before fencing old generations, and removes only a proven
stale owned socket. A second start or failed bind cannot fence a live run. Before
release, every registered launch failure (including preflight and missing plan)
records a rejection eligible for owned cleanup. The release-start marker fences
uncertain native release; cleanup cannot treat it as an unused bootstrap.

Host-side `native_runner.py --cleanup --request ... --provider ...
--guard-profile ...` uses persisted exact identity and ownership, durable output/
outbox and no pending work, then the existing Rex protection/scrollback/close/
rebalance path. It runs outside the pane being closed. Failed bootstrap cleanup
uses its pre-turn rejection record. Bound/malformed reaper records remain under
controller authority. Existing legacy reaper/layout behavior remains tested.

## Host evidence

Use [runtime-qualification.md](runtime-qualification.md) for exact setup, capture,
refusal, offline transport and live acceptance commands/checks. Current recorded
Mac CLI metadata and historical sanitized native hook envelopes are separate from
synthetic quota contracts. No current native quota event was available read-only;
no fresh model turn was fabricated to create one. The remaining work is host
qualification, effective tool/hook/read/remote scope proof (including scoped
OAuth Linear), serving provenance, real receiver deployment and Mac smoke.
