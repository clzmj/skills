# Infrastructure boundary

- **Grok Bot owns all infrastructure**, under Gilfoyle (Platform Engineer).
- **Claude Code gets no infrastructure MCP servers** (Cloudflare, PlanetScale or
  similar).
- For Terraform files, plans and validations, Claude Code uses the CLIs directly,
  with Doppler-scoped keys created together with Gilfoyle. Key rules are in
  [AGENTS.md](../../AGENTS.md#credential-isolation).

The only MCP server Claude Code keeps is Linear, plus any that a `clzmj/skills`
project ships.
