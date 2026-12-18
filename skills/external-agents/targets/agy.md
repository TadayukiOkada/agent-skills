---
name: external-agents
description: >-
  Delegate bounded work from Antigravity (agy) to agentiac (local private
  cluster), codex (OpenAI Codex CLI), or claude (Anthropic Claude Code CLI) on
  this host. Read before the first external delegation in a session; use for
  cross-vendor second-opinion reviews, parallel independent subtasks, research,
  local-only work (customer data, credentials), and scoped worktree edits.
---

# External agents

Call external CLIs directly via `run_command` using [scripts/delegate.py](scripts/delegate.py)
instead of wrapping them in `invoke_subagent` (which pays for two models; use
`invoke_subagent` only when intentionally spawning another Antigravity worker).
Prefer `codex` or `claude` for cross-vendor second opinions. You remain
responsible for verifying claims against code, reviewing every diff, and running
tests before landing changes.

| Worker | Choose for |
| --- | --- |
| `agentiac` | Easy/routine jobs, local-only work (customer data, credentials), and bounded medium coding/review tasks with zero cloud quota usage. |
| `codex` | OpenAI cross-vendor second opinions, code review, debugging, and scoped worktree edits. |
| `claude` | Anthropic cross-vendor second opinions, research, code review, and scoped implementation. |

Check host-local rules in `references/host.md` (or `{{HOST_OVERLAY_DIR}}/host.md`)
before your first delegation in a session, including any local cluster claim or
task-logging workflow.

## Launcher commands

```sh
python3 {{SKILL_DIR}}/scripts/delegate.py agentiac --caller "Antigravity" --cwd /path/to/repo --brief /tmp/task.md
python3 {{SKILL_DIR}}/scripts/delegate.py codex --tier hard --caller "Antigravity" --cwd /path/to/shareable-copy --brief /tmp/review.md
python3 {{SKILL_DIR}}/scripts/delegate.py claude --caller "Antigravity" --cwd /path/to/shareable-copy --brief /tmp/review.md
python3 {{SKILL_DIR}}/scripts/delegate.py codex --mode write --caller "Antigravity" --cwd /path/to/linked-worktree --brief /tmp/edit.md
```

Name cloud models by `--tier` (see "Vendors change the models they offer" below).

- **Sandbox note**: Try `run_command` sandboxed first. Because `agentiac`,
  `codex`, and `claude` access host profiles, local gateways, or external APIs,
  re-run with `BypassSandbox: true` (keeping `toolSummary` identical) if the
  sandbox blocks them.

{{COMMON}}
