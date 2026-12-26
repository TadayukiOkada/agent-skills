# Optional MCP Stdio Registration Templates (`agent-hub-mcp`)

Registering the thin pure-stdlib MCP stdio adapter (`agent-hub-mcp`) exposes the
safe operational `hub_*` tools directly to MCP-capable agents without shell
escaping or command-sandbox friction. Destructive admin operations (`restore
--apply`, `compact --apply`, `backup`) remain CLI-only.

Replace `<HOME>` with the login user's absolute home directory. Always
inspect existing config files and back them up before editing.

## Antigravity (`agy`)

Add under `"mcpServers"` in `~/.gemini/config/mcp_config.json` (and any active
profile `mcp_config.json`):

```json
{
  "mcpServers": {
    "agent-hub": {
      "command": "<HOME>/.local/bin/agent-hub-mcp",
      "args": []
    }
  }
}
```

## Claude Code (`claude`)

```sh
claude mcp add --scope user agent-hub -- <HOME>/.local/bin/agent-hub-mcp
```

Rollback:

```sh
claude mcp remove --scope user agent-hub
```

## Codex (`codex`)

Add to `~/.codex/config.toml`:

```toml
[mcp_servers.agent_hub]
command = "<HOME>/.local/bin/agent-hub-mcp"
args = []
```

## `pi` (Standalone) & `agentiac code`

### Standalone `pi` (`~/.pi/agent/mcp.json`)

Add under `"mcpServers"` in `~/.pi/agent/mcp.json`:

```json
{
  "mcpServers": {
    "agent-hub": {
      "command": "<HOME>/.local/bin/agent-hub-mcp",
      "args": [],
      "description": "Cross-project multi-agent coordination and shared knowledge hub"
    }
  }
}
```

### `agentiac code` (`agents/pi/daily.json` + optional site-local override)

Sites that opt into generic daily `pi` resource inheritance declare
`agents/pi/daily.json`:

```json
{
  "schema_version": 1,
  "context_files": ["~/.pi/agent/AGENTS.md"],
  "skills": ["~/.pi/agent/skills"],
  "mcp_configs": ["~/.pi/agent/mcp.json"]
}
```

At startup, `agentiac code` merges `~/.pi/agent/mcp.json` under any site-local
`<SITE_ROOT>/artifacts/agents/pi-daily/mcp.json` (the site-local entry takes
precedence per server name) into each run's `PI_CODING_AGENT_DIR/mcp.json`
(`0600`). Benchmark suites and runs with `--no-skills` / `--no-context-files`
remain isolated.

If a site does not declare `agents/pi/daily.json` (or needs a site-local
override in `artifacts/agents/pi-daily/mcp.json`), apply the `"agent-hub"`
entry locally on the host rather than letting a cloud agent read or edit
`artifacts/`, because `artifacts/` is local-only on sites that store private
traces there.

If `agentiac code` is invoked from an isolated profile with its own `HOME`
(such as an `agy` account profile), symlink `~/.pi/agent/{AGENTS.md,skills,mcp.json}`
into that profile (keeping profile-local `auth.json` separate) so `~/...`
resolves to the shared host resources.

> **Confidentiality reminder**: Even when running `pi`/`agentiac` on a local
> model, `agent-hub` is shared with cloud agents. Never write secrets or
> `agents: local` data into `agent-hub`.
