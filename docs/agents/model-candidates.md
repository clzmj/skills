# Codex role model candidates

Research snapshot taken 2026-12-30. The provisional role mapping below mirrors the ADR-backed `skills/rex/scripts/config/models.toml`. It is candidate-disabled pending PER-60, PER-62, and PER-63. Model and role names do not grant tool, filesystem, approval, or network permissions.

## Evidence and scope

- Installed Codex CLI reports `codex-cli 0.180.0`. Read-only `codex debug models --bundled` lists GPT-6 Luna, GPT-6.1 Sol, GPT-6.2 Sol, and GPT-6.3 Astra. Its catalog reports `low, medium, high, xhigh, max` for these models, `ultra` for Sol and Astra, and `persistent` for GPT-6.3 Astra. Catalog defaults are Luna `medium` and the listed Sol/Astra candidates `low`.
- A read-only refreshed `codex debug models` catalog showed GPT-6.1 Sol, GPT-6.2 Sol, and GPT-6.3 Astra, but no GPT-6 Luna. Luna is therefore unavailable in the refreshed catalog observed on this client. The bundled catalog only establishes that the CLI knows Luna's metadata. It does not establish current account entitlement or serving availability. Do not activate Luna while the refreshed catalog omits it.
- `codex app-server daemon version` later succeeded through the local Unix app-server control socket. It reported CLI, managed Codex, and app-server versions as `0.180.0`, with daemon status running. The socket path and process identifier are omitted. This confirms the local serving daemon build, but the model-serving backend/version remains unexposed and unverified. No model turn was launched and no authentication data was inspected.
- Carlos's constraint is ChatGPT Pro 100 and Claude Max subscriptions only, with no API billing. OpenAI says ChatGPT-authenticated Codex usage draws on plan allowance and API-key sessions are billed separately ([Codex with a ChatGPT plan](https://help.openai.com/en/articles/11369540-using-codex-with-your-chatgpt-plan)). The [Pro tiers page](https://help.openai.com/en/articles/9793128-about-chatgpt-pro-tiers) describes a shared weekly allowance for ChatGPT and Codex. Actual task consumption varies with task, model, reasoning, context, and tools. These references describe plan mechanics, not a measured marginal cost.

## Provisional mapping

| Role tier | Model and effort | Status and rationale |
| --- | --- | --- |
| Mechanical | `gpt-6-luna` / low | Structural candidate from the ADR mapping. The [official model selection guide](https://developers.openai.com/api/docs/guides/model-selection) recommends Luna for small, repeatable tasks. The refreshed local catalog omits it, so activation must be refused until a later read-only catalog check shows it and PER-60 qualifies it. |
| Default | `gpt-6.1-sol` / medium | ADR mapping. Model and effort appear in the bundled and refreshed local catalogs. The catalog's default effort is low, so medium remains a proposed role setting requiring PER-62 qualification. |
| Deep | `gpt-6.1-sol` / high | ADR mapping. Model and effort appear in both local catalogs. High is a proposed role setting requiring PER-63 qualification. |

GPT-6.2 Sol and GPT-6.3 Astra are visible alternatives in the local catalogs. The [official model selection guide](https://developers.openai.com/api/docs/guides/model-selection) recommends 6.2 Sol for most Codex work and 6.3 Astra for complex coding and reasoning. They are not replacements or automatic fallbacks for the ADR mapping. Any change requires explicit qualification under the relevant PER issue.

## Usage economics

The Pro 100 plan is documented as a weekly shared allowance across ChatGPT and Codex, rather than a fixed task count ([About ChatGPT Pro tiers](https://help.openai.com/en/articles/9793128-about-chatgpt-pro-tiers)). Exact allowance and reset state are account-specific and were not inspected. Official [subagent guidance](https://learn.chatgpt.com/docs/agent-configuration/subagents) says subagent workflows consume additional model and tool work. Higher reasoning and larger tasks may use more of the shared allowance, according to [OpenAI's usage guidance](https://help.openai.com/en/articles/20001516-managing-usage-with-gpt-6-astra-in-chatgpt-and-codex).

API standard text rates per million tokens are separate from subscription allowance. The [official API model catalog](https://developers.openai.com/api/docs/models) lists GPT-6 Luna at `$0.10` input / `$0.50` output, GPT-6.2 Sol at `$2` / `$10`, and GPT-6.3 Astra at `$8` / `$40`. These rates are reference only and do not price a ChatGPT-authenticated Pro session. No API key or API billing route is in scope.

## Provenance and limitations

- Local client and daemon evidence was gathered 2026-12-30 with `codex --version`, `codex debug models --bundled`, `codex debug models`, and `codex app-server daemon version`. CLI and app-server daemon builds are both `0.180.0`. No model turns were sent. The model-serving backend/version remains unknown.
- Official availability information is described in the [GPT-6.3 Astra announcement](https://openai.com/index/introducing-gpt-6-3-astra/). Product rollout statements do not prove this account's access.
- Refreshed model-catalog presence is not a proof of account entitlement, successful serving, or usage allowance. No account-specific allowance, account model picker, provider identity, or backend response was checked.
