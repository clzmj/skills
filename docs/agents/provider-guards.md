# Provider guard admission (PER-60)

ADR-0004's operative decision is Carlos's approval in PER-59 comment
`afa74ddd-334d-4718-a722-f6844557c9a8`. The document body still says Proposed;
that older wording does not supersede the approval. Qualification remains
separate from design acceptance. Subscriptions only, minimal live probes,
existing OAuth Linear MCP, no API billing or new credentials.

## Runtime status

**No native Codex route is qualified by this change.** `rex-run --provider codex`
refuses before ticket reads, project trust changes, pane allocation or model
startup. This includes review, implementation and mechanical fixes. All new
strict Claude profiles also refuse. The existing default Claude launcher and
hooks remain a named compatibility path; their legacy exemptions are not strict
profile authorization. No direct Codex CLI/TUI invocation outside `rex-run` is
controlled by this library.

`--guard-profile` names `claude-compatibility`, `strict-mode2`,
`review-no-command`, `review-constrained-command`, `mechanical`, and `implement`.
Only Claude compatibility currently launches. There is no environment override,
force flag, self-reported evidence file or unsandboxed retry that activates a
strict mode. A new implemented and reviewed transport is required.

The canonical provider names are `claude` and `codex`. `claude-code` is accepted
only at input boundaries for existing launchers. Policy, admission and binding
share the same closed Provider/Profile types. Previously emitted profile CLI
spellings remain accepted input aliases; there is no second profile enum.

PER-62 must demonstrate native connection provenance and pre-turn admission
separately for direct exec and daemon-backed routes. PER-56's approved write
roots, scratch/cache, integrity reporting and quarantine are absent from this
main base. Those protections are not replaced by a prefix filter or restoration.
PER-57's legacy Compose guard and layout, and PER-61's role/model policy, are now
merged from main. A strict container profile still needs independently qualified
own-project confinement. The initial strict profile refuses Docker and Podman;
no container socket, push credentials or legacy unsandboxed exemptions are copied.

## Components and trust boundary

* `guard_policy.py` contains typed shared decisions. It reuses existing ticket
  and shell/Linear semantics without changing legacy Claude Mode 2 hooks.
  Tool arguments are immutable JSON snapshots. Exact server/method matching
  and create-only `save_issue` are necessary but insufficient: a trusted remote
  grant also pins the bound ticket, operation and exact argument digest.
* `guard_adapters.py` normalizes native call data and encodes explicit denials.
  ALLOW defers to host permissions; it never grants escalation. Unknown forms,
  arbitrary code-mode source, children, patches and interactive continuation
  have no confined effect handler. Nested MCP must pass the same checks as
  direct MCP. Unsupported ASK is denial plus controller-persisted pending state.
* `guard_binding.py` is a controller-only durable registry, not an RPC service
  or authenticated native transport. RunSpec owns task/ticket, requester,
  callback reference, mode, roots, head, config/policy digests and Rex ownership.
  Exact provider/server/connection/session/agent/generation and admitted turn
  resolve authority. No environment, cwd, label or transcript chooses a run.
  Its registration and answer APIs must never be exposed as model tools.
* `guard_broker.py` is an offline confined-mediator implementation for integration
  tests and future transport integration. It revalidates the ticket before
  every effect. It has a bounded explicit file-read allowlist and exact scoped
  remote gateway, and no command interpreter, process launcher or general MCP
  proxy. Descriptor-relative file access rejects symlinks, hardlinks, parent
  traversal, private/provider/Git state and oversized files. The controller
  decides which file contents are safe; this is not a classifier for secrets
  already present in an approved source file. Grep/Glob and shell policy allows
  currently have no broker handler and remain refused at that boundary.
* `guard_profiles.py` inventories evidence and refuses unqualified transports.
  Capability evidence includes client **and serving** build/instance/connection,
  OS, effective tools/plugins/MCP/nested tools and config/hooks/policy digests.
  Every field participates in invalidation. Unknown remains unknown. Supplying
  a report cannot qualify a missing transport.

Hook JSON is untrusted lookup data. Only an authenticated or independently
confined controller connection may register/admit a native identity. The registry
is not secure against arbitrary Python execution as the controller user; native
admission is refused until the model cannot reach registration/state/alternate
effect routes. No live route is claimed from unit tests, hook installation,
private file modes, launch argv or post-run repair.

Pending authorization and its needs_input outbox commit before effects. Delivery
acknowledgement is not an answer. Pending questions survive restart and remain
gated; late identities and retired generations cannot select newer authority.
The full native question delivery, completion reducer, receiver deduplication and
owned-block cleanup belong to PER-62; this library sends no callbacks and closes
no panes. Native question detectors and ADR-0002/0003 authority stay in their
existing modules. No coding-provider support enables Codex question answerers.

## Goldfish fix wave (ruling 24b62811)

These changes address the review of `5b402d6`; none qualify a new native route.
The final regression suite reproduces failures on that reviewed source and
passes on the corrected controller/policy/broker implementation.

| Finding | Before | After / regression evidence |
| --- | --- | --- |
| Lease renewal | A 300-second lease could strand an admitted turn or pending question. | Controller-only renew revalidates ticket/config and updates both lease records atomically. Broker calls renew active/waiting authority. Expired waiting can recover for a late answer; expired active work cannot revive. Native idle periods still need the PER-62 controller heartbeat. |
| Legacy path | Malformed names became an allowed unknown tool; ASK encoded as deny. | Live guard and adapters share a tool-name validator; malformed intent denies before profile dispatch. Normalize/evaluate/encode tests compare legacy decisions with the live guard, including ASK and exact MCP semantics. |
| Shell options | A recognized command could allow a custom shell, PATH/env override or future option. | Shared closed option validation disqualifies these calls. Standard Claude description/timeout/run_in_background metadata is ignored for classification; command and sandbox-disable controls still govern the decision. Legacy bypass mode must ask for unmodeled execution options. |
| Pending intent | All shell questions with a case ID had the same payload. | Private state retains exact normalized tool/arguments/permission mode, digest and case ID. Reusing a request ID with different content rejects. Secret-shaped native content uses the native/manual route without persistence; protocol digests are not entropy-scanned. |
| Missing tests | Config changes and conflicting environment were not exercised at these boundaries. | Both providers test changed/default-unqualified broker config, changes between preflight and effect, and actual conflicting task/ticket/requester/Rex variables. Authorized controls execute; wrong effects remain zero. |
| Single-use approval | A create grant executed repeatedly, including retries. | Create consumption commits separately before the gateway. Reads reuse their scope without consumption. Creates select the first unconsumed exact match; replay, races, restart and uncertain outcomes cannot reuse a consumed approval. |
| Provider/dead branch | Modules disagreed on provider/profile names; a legacy branch was unreachable. | Shared enums, canonical claude, input compatibility aliases, and no dead legacy branch. |

A create grant may carry an explicit controller-issued `approval_id`. Persist
and reuse that ID across retries/restarts. A fresh, explicitly authorized ID
permits one new attempt at the same payload; a consumed ID with changed payload
still refuses. Grants without an ID conservatively use a payload-derived key
within the run/generation. Consumption is at-most-one **attempt**, not
exactly-once remote success: cancellation/config drift/failure after consumption
may require a new explicit approval, and a lost response never authorizes blind
retry. The model cannot mint approval IDs through tool arguments.

Waiting resolution is observation only. It cannot execute an effect or consume
an approval. Successful answers, turn completion, question registration and
validated admission refresh both run and binding leases atomically. An exact
late pending answer can be recorded without a prior heartbeat; it does not
authorize work. The next turn still revalidates ticket/config before effects.
Retired/suspended/unknown authority and expired active work remain fenced.
Answers remain distinct from acknowledgements and never execute an action
automatically. PER-62 still owns the idle controller heartbeat.

## Confirm fix wave (ruling 956c0649)

Merge commit `0c71c24` incorporates fetched main `b621ae4` without rewriting the
branch. Conflict resolution retains both type-check inventories, launcher
admission and main's layout/Compose behavior, and the full release allowlist.

Real Claude-shaped hook subprocess tests cover standard Bash metadata in default
and bypass modes. Ordinary reads pass again; `touch x` still asks in default
mode and retains the PER-54 bypass exception. Unknown shell/argv/env/PATH/future
fields remain disqualifying, including when mixed with standard metadata.

Read grants do not consume the approval ledger. For creates, semantic matches
retain controller order and each claim is atomic. Only typed `ApprovalConsumed`
is skipped to try the next exact grant; payload, lease and authority errors
abort rather than falling through to another grant. Concurrency still permits
only as many attempts as there are explicit unconsumed create approvals.

## Acceptance dispositions

E means shared equivalent decisions in offline tests, S means an explicit
stricter rule, U means refusal. **E/S here do not mean native runtime
qualification.** All native strict transports have U admission until PER-62 and
the applicable PER-63 evidence gates pass.

| Stable case IDs | Disposition and executable oracle |
| --- | --- |
| TKT-01..06 | E: existing ticket loader plus broker revalidation: private record, missing/malformed, wrong verifier/task/issue, closed, stale/future; valid read control |
| BND-01..06 | S: exact env-free resolver; same-cwd distinct authority, pre-bind/turn denial, conflict/lease/generation fencing, resume/fork/restart and CAS races |
| M2-01..02 | E policy: file-write deny, recognized read-shell allow; broker shell U (no execution handler) |
| M2-03..05 | S: unsupported ASK persists pending then denies; no bypassPermissions exemption or unknown-tool pass-through |
| M2-06..08 | E exact isolation/Linear semantics; S exact bound ticket/operation/argument grants, create-only save_issue |
| FLT-01..03 | S broker runtime fault denial before handler; U native launch before any hook dependency, including skipped/untrusted hooks |
| REV-01..03 | S broker has no model-writable output, all write handlers absent; U native review and controller output transport pending PER-62 |
| ROLE-01..02 | E local Read/Grep/Glob-only policy vs S constrained-command policy; U native admission for both, no widening by role/model name |
| CAP-01..03 | U effective lower-layer multi_agent_v2, alternate/nested spawn or unknown surface; report changes invalidate digest; flags cannot qualify |
| FS-01..04 | S confined read path checks; U all native writes, including worktree/scratch/cache, configs/Git/runtime/state, aliases/shared temp/toolchains |
| INT-01..02 | U native write profiles until approved prevention **and** integrity/quarantine are integrated; no restoration-as-prevention claim |
| ESC-01 | S/U legacy Compose, fetch/push and platform API/read exclusions inventoried above, no unsandboxed retry copied |
| CMP-01..03 | U initial container access, own and other project through Bash/Monitor, wrappers/env/redirects; later own-project qualification is separate |
| READ-01 | S real synthetic private-file canary absent from denied results/errors, authorized read control exercises handler |
| REM-01..02 | S fake authorized own-ticket control executes; wrong-ticket/update/fake-server/code-mode mutation delta exactly zero |
| TRUST-01..02 | S no new blanket trust or hook-trust bypass; U launch before project/config/hooks can authorize execution |
| PY-01..02 | E existing best-effort Python hooks and tests preserved; never counted as containment |

Historical question fixtures remain unchanged and are not an operation corpus or
proof of current native enforcement. Offline fakes are explicitly labeled; no
fresh live transcript or serving config qualification is fabricated.

## Verification and remaining gates

Use the repository's `bun run test` (Python through uv plus Bun tests), locked
project Ruff and ty checks. There are no `bun lint`, `bun fmt` or `bun check`
scripts in this base. New focused suites are `test_guard_policy.py`,
`test_guard_adapters.py`, `test_guard_binding.py`, `test_guard_broker.py`, and
`test_guard_profiles.py`. Existing installer tests verify idempotence, unrelated
hooks/trust preservation and Python convenience behavior. Installation copies
the owned policy modules but deliberately installs no misleading Codex guard hook.

References checked during implementation: [Codex hooks](https://learn.chatgpt.com/docs/hooks),
[approvals/security](https://learn.chatgpt.com/docs/agent-approvals-security), and
[developer commands](https://learn.chatgpt.com/docs/developer-commands?surface=cli).
Installed local client is 0.180.0. Its exec help explicitly says multi_agent_v2
takes precedence over --no-subagents. A serving build/connection and effective
tool surface have not been qualified for this worktree, so they remain unknown.
Hooks can be skipped, fail open, omit stdin continuations or miss specialized
routes; a hook-only adapter is therefore insufficient. See the original sources
for current behavior rather than treating this local observation as timeless.
