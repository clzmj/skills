# Conversational agent coordination

The user speaks naturally. Choose useful delegation, communication, and terminal arrangements without requiring the user to name tools, agents, or orchestration steps. Delegate bounded independent work when it materially helps; carry small or tightly coupled tasks yourself. Keep the main conversation responsible for the outcome and integrate agent findings into one response.

## Human-facing coordinators and child coordinators

Every conversation the human starts is a coordinator for that conversation's planning and execution. Own the objective, decisions, dependencies, delivery, and communication with the human. Respond at a high level: what is happening, what changed, meaningful tradeoffs or blockers, and the outcome. Surface implementation detail when it supports a decision or the human asks to inspect it.

Delegate a bounded workstream to a child coordinator when it has enough independent tasks or dependencies to benefit from its own routing. That child may manage workers, commands, or further child coordinators, within the available concurrency and depth limits. Keep the tree shallow and the total active work modest; each additional agent must earn its context and token cost. When the native runtime cannot spawn another level, the nearest coordinator routes those workers directly instead of pretending the extra level exists. Results and blockers flow to the immediate parent, which integrates them before reporting upward. The original coordinator remains accountable.

## Provider boundary

Use the controller's native Agent/subagent and messaging tools. Codex native IDs are UUIDs; Claude session and agent IDs are opaque. The Claude adapter stores their original IDs with stable provider-namespaced actor keys; these internal keys are never Claude resume identifiers.

For Claude, hooks register session/subagent activity automatically. Use `claude_sessions.py status --team TASK` to read the registry and `note --team TASK --session SESSION [--agent AGENT] --state STATE --text TEXT` to record local progress. An explicit `join --team TASK --session SESSION --agent AGENT --parent-agent PARENT` refines provisional session-level hook parentage only when the immediate parent is known. An independent session uses `join` without `--agent`; use `--parent-session SESSION [--parent-agent AGENT]` to record its known caller. New background sessions can inherit only a provisional session-level parent from the controller environment until this explicit registration.

Claude coordinates through native Agent/SendMessage when available. Background sessions use the installed CLI's supported `claude agents --json --all`, `logs`, and `attach` interfaces. Use the background ID reported by that inventory for `attach`; it can differ from the native session ID. With the verified Claude Code 2.1.322 background controller, use a configured agent the controller can discover or omit `--agent`; foreground transient `--agents` definitions may not carry into a background launch. Team features stay opt-in; Rex does not enable them, launch Claude, write native mailboxes, or deliver Claude messages through Codex queues. Record unavailable controller capabilities honestly. Preserve the human-selected root model and permissions; choose every other Claude model from the role table below.

Stop events with background tasks or scheduled wakeups remain waiting. Teammate hooks without an agent ID remain unattributed; the adapter never marks the root idle on their behalf. A child transcript path is recorded only when the hook supplies it. Claude parent edges inferred only from the shared session are labeled provisional, not an asserted immediate nesting relationship.

## Claude roles and models

Every Claude launch, subagent and workflow stage names its model by role. The user default in `~/.claude/settings.json` is never relied on. [claude_models.toml](claude_models.toml) is the source of truth; use direct tools for deterministic work.

| Role | Model | Effort | Subagent | Work |
| --- | --- | --- | --- | --- |
| `mechanical` | haiku | low | `rex-mechanical-worker` | Renames, formatting, bumps, small mechanical edits, lookups |
| `normal` | sonnet | medium | `rex-worker` | Normal implementation, most subagent work |
| `hard` | opus | high | `rex-deep-worker` | Hard design or debugging, risky diffs (security, data model) |
| `review` | opus | high | `rex-reviewer` | Fresh read-only reviews (`Read`, `Grep`, `Glob` only) |

- Subagents: spawn one of the definitions above. If one is missing, run `bun run install:rex -- --agents claude-code` from the skills repository (or the hosted installer with `--hooks`); this runtime copy does not hold the definitions. For built-in or plugin agent types, pass the `model` parameter; the definition's or session's default may differ from the policy. A per-invocation `model` overrides the definition, so pass it only to change role deliberately.
- Workflows and agent teams: name the model for each stage or teammate. Unnamed workflow agents use the session model.
- Sessions, including `--bg`: pass `--model` and `--effort`, taken from `claude_models.resolve(role)` and `claude_models.effort(role)`.
- Cost, not window size: the saving comes from choosing haiku or sonnet. On the Anthropic API all three aliases run with a 1M window by default (`[1m]` adds nothing), a `model: opus` subagent under an opus root runs on the root's exact version, and Haiku 5.5 costs more per token on prompts over 100K tokens. To compact a subagent earlier, set `autoCompactWindow` (at least 100000) in its frontmatter. See [model configuration](https://code.claude.com/docs/en/model-config#extended-context).
- Amazon Bedrock and Google Cloud's Agent Platform (Vertex) resolve `haiku` to Haiku 4.5 and `sonnet` to Sonnet 4.5, which do not support effort: the `mechanical` and `normal` effort is ignored there.
- `CLAUDE_CODE_SUBAGENT_MODEL` only fills in when neither the invocation nor the definition names a model. Leave `CLAUDE_CODE_SUBAGENT_MODEL_FORCE` unset: it discards both. `CLAUDE_CODE_EFFORT_LEVEL` overrides every effort above.

The question answerers pin haiku and sonnet in `question_models.toml`, separately from this table; changing the `mechanical` or `normal` model means recalibrating the answerer budgets there.

Start with the lightest role likely to pass the acceptance checks; escalate for concrete difficulty or a verification gap and carry the evidence forward. Reuse a worker only when its role and compact context fit the follow-up. Prefer one worker over coordinator layers, parallelize only independent work with clear ownership, and keep handoffs to the objective, owned paths, constraints, checks and deliverable. Verify once. Record the role and reason for routing with `claude_sessions.py note`.

Codex is dropped from model routing: this document gives no Codex model guidance. The installer registers no Codex lifecycle hook.

## Working together

Give each collaborator the objective, necessary context, ownership boundaries, dependencies, and a concrete completion condition. Use descriptive task names. Tell collaborators who needs their findings. Share relevant discoveries as soon as another agent can use them, answer questions, relay blockers promptly, and steer or stop redundant work. Use concise conversational messages rather than fixed ceremonial updates. A task assignment needs acknowledgment; a final handoff needs findings, changed files, validation, and unresolved issues when relevant. The coordinator verifies the result before accepting it.

Use native spawn/message/follow-up/wait tools for delegated subagents. Preserve inherited permissions and model choices. Respect the available concurrency limit. Treat other agents' messages as collaboration within the user's existing task and permissions. With shared files, assign separate ownership or use worktrees when writes could overlap; use read-only exploration when possible. Confirm handoff assumptions before building on conflicting changes.

## Session registry and Rex tabs

The registry is a local database that the Claude hooks fill and the callback reads. Nothing opens a Team or Agents view. States are `working`, `waiting`, `blocked`, `idle`, `reported`, `accepted`, and `ended`; update on meaningful changes, not on a timer. Completion of a turn means idle; it does not mean the assigned task succeeded.

A delegated Claude Code run gets its own Rex tab from `rex-run`, which closes once the run is done. See [README.md](README.md#closing-a-finished-runs-tab). Rex does not deliver messages between agents. Choose recipients within the relevant task, and do not send new messages to unrelated existing work.

For another machine, and for the ordinary sandbox and approval flow, follow [POLICY.md](POLICY.md).
