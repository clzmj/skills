# PER-62 controller foundation

This change adds offline controller contracts and mode selection. It does not
complete PER-62 or activate native strict Claude/Codex routes. `require_launch`
continues to refuse them before ticket reads, trust changes, model startup or
pane allocation. The existing Claude CLI remains a separate compatibility path.
No installed hooks, trust state, provider sessions or external receiver were
changed by this implementation.

The later Carlos approval in PER-59 supersedes the ADR page's stale Proposed
heading. Subscription-only probes and existing OAuth Linear are the recorded
choices. They do not qualify a transport or establish task-scoped remote
permissions. PER-63 remains Backlog at implementation time.

## Selection

`config/runtime.toml` versions proposed defaults: implement/design on Claude,
review/mechanical on Codex. New `--mode` calls accept a positional ticket or
`--ticket`, explicit `--provider`, and approved `--tier`/`--effort` requests.
Conflicting legacy switches, model/effort/profile overrides and missing mappings
refuse. Routine review uses the default tier. A deliberate deep tier selects the
existing PER-61 mapping. Selection output records reason and configuration/model
digests. A mapping is not account availability or permission to launch.

For example, this command currently resolves the request and returns refusal
15, before any model, ticket lookup, trust write or pane creation:

```sh
uv run --script skills/rex/scripts/rex_run.py --provider codex --mode review PER-62 \
  --label per-62-review --worktree . --brief /path/to/brief.md --callback dinesh
```

## Controller boundary

`run_controller.Provider` is a control-connection protocol, not a native adapter.
`LaunchPlan` contains an immutable PER-60 RunSpec and serving evidence. A single
bootstrap claim precedes opening an idle session. Exact binding and turn
admission commit before `release_turn`. Duplicate starts cannot halt an existing
owner. A mismatched serving connection refuses. On recovery, startup first
fences old work; reconnect proves the same identity; ticket/config revalidation
and heartbeat resume without admitting a new turn or answering pending questions.
A new server epoch requires fresh admission.

The host must independently keep effects behind admission and the expiring
lease. SQLite ownership and a heartbeat thread are not a model sandbox. A native
adapter must prove a fixed trusted resolver, authenticated/restricted event
channel, all pre-effect barriers, effective no-child controls and independent
read/remote confinement. This patch provides none of those native transports,
and a capability report or injected Python object cannot enable one in rex-run.
Exec and daemon routes remain separately refused. Existing codex_sessions
lifecycle hooks remain retired; their ambient-environment registration is not
reactivated. Question parsing reuses codex_questions and claude_questions.

## Persistence and delivery

`ControllerStore` extends the PER-60 binding database with immutable launch
metadata, exclusive block ownership, bootstrap claims, dependencies, full output,
subscription evidence, logical completion records and receiver receipts. The
controller database belongs outside all model-readable/writable roots.

Native Stop and wrapper results share the reducer. Stop, screen silence, a bare
exit code and incomplete messages cannot establish success. Full final output
arriving before the terminal result is preserved. Pending questions, approvals,
children and scheduled work block completion and cleanup. A subscription limit
without a final result durably blocks further effects and retains its evidence;
it cannot consume the later real result. No automatic provider switching or paid
fallback is implemented.

Questions durably enter waiting and enqueue `needs_input`. Delivery acceptance
never answers a question. Outbox retries use the same logical key; native and
wrapper completion races commit one completion. Receiver dedup/filter tests use
the local `receive` oracle, which retains the payload before suppressing a
usage-only notice. The real Grok Bot receiver is outside this checkout: its
deduplication, filtering and transport acknowledgement must be verified before
activation. `dispatch` requires durable receiver acceptance, not a notification
filter's boolean or a user answer.

Cleanup requires the current exact owner, successful output and durable outbox,
no pending work, plus a host close callback that preserves Rex focus/Home/caller
protection and scrollback. No native close callback is installed. Bound and
malformed reaper records are retained; legacy layout/reaper behavior and the
6x3 column-first tests remain intact. Retired generations cannot close a reused
block. Bootstrap claims remain durable for diagnosis; no unqualified bootstrap
pane is opened by the launcher.

## Heartbeat evidence

Every controller-admitted run starts a 60-second heartbeat against the default
300-second lease, including active, idle and waiting runs. Each renewal
revalidates the ticket and effective configuration. A validation/renewal failure
fences and halts the adapter. Exact reconnect restores supervision. Heartbeat
scheduling does not depend on provider events or state writes.

`test_run_controller` advances a fake clock by 720 seconds, in 60-second steps,
for both providers. The active-turn case has no intervening lifecycle writes;
the waiting case then accepts the exact answer and admits the next turn. A
separate test exercises the real periodic thread, with a shortened interval.
These are deterministic offline controller tests, not ten-minute native smoke
runs. Legacy Claude launches do not use this supervisor yet.

## Remaining acceptance work

| PER-62 criterion | Evidence in this change | Still required |
| --- | --- | --- |
| 1 | Mode/default/override contracts, RunSpec additions, LaunchPlan/Provider, legacy CLI tests | Concrete native adapters and complete launch integration |
| 2 | Controller bootstrap/binding/admission ordering, exclusive ownership | Fixed resolver and proven native provenance for both providers |
| 3 | Concurrent same-cwd exact ticket/recipient/block, replay/restart/reconnect tests; existing BND-01..06 registry cases | Live per-route barrier qualification and complete native fork/restart corpus |
| 4 | Strict preflight refusal and no new trust/bypass flags | Effective CAP-01..03, scoped OAuth Linear and read containment proof |
| 5 | Existing question adapters, durable live-controller waiting/outbox, acknowledgement and restart tests | Native process-alive needs_input integration and codex_sessions binding adapter |
| 6 | Atomic full output/completion/outbox, metadata, stable keys and local receiver lost-ack dedup test | External receiver and native Stop/exit transport integration |
| 7 | Versioned synthetic usage fixtures; unknown stays unknown; real output retained after limit | Recorded current-serving fixtures for both providers |
| 8 | Bound/malformed record retention; owned cleanup contract; existing layout/reaper regressions | Native cleanup callback, failed-bootstrap pane/output integration |
| 9 | No native activation or model spend | PER-63 review gates, then real Mac Claude/Codex side-by-side smoke |
| Dinesh heartbeat comments | Active/idle/waiting scheduler and 720-second tests for both providers | Attach supervisor to each qualified native launch |

The criterion report must retain these gaps. Passing offline tests does not make
PER-62 Done or authorize an unguarded smoke run. Host alone pushes.
