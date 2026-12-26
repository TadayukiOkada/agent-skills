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

### `agentiac code` (`<SITE_ROOT>/artifacts/agents/pi-daily/mcp.json`)

`agentiac code` copies `artifacts/agents/pi-daily/mcp.json` into each run's
`PI_CODING_AGENT_DIR/mcp.json` (`0600`) at startup. Because `artifacts/` is
local-only on sites that store private traces there, apply the exact same
`"agent-hub"` entry locally (for example with `jq` on the host) rather than
letting a cloud agent read or edit `artifacts/`.

> **Confidentiality reminder**: Even when running `pi`/`agentiac` on a local
> model, `agent-hub` is shared with cloud agents. Never write secrets or
> `agents: local` data into `agent-hub`.
