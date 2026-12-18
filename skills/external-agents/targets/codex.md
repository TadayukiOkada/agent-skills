---
name: external-agents
description: >-
  Delegate bounded work from Codex to agentiac (local private cluster), claude
  (Anthropic Claude Code CLI), or agy (Antigravity CLI) on this host. Read
  before the first external delegation in a session; use when asked to call an
  external subagent, get a cross-vendor review, or run parallel research or
  scoped worktree edits.
---

# External agents

Call external CLIs directly from a shell tool using [scripts/delegate.py](scripts/delegate.py).
Prefer `claude` or `agy` (Gemini models) for cross-vendor second opinions. You
remain responsible for verifying claims against code, reviewing every diff, and
running tests before landing changes.

| Worker | Choose for |
| --- | --- |
| `agentiac` | Easy/routine jobs, local-only work (customer data, credentials), and bounded medium coding/review tasks with zero cloud quota usage. |
| `claude` | Anthropic cross-vendor second opinions, code review, and bounded implementation. |
| `agy` | Google cross-vendor second opinions, research, wide reading, and alternative designs. |

Check host-local rules in `references/host.md` (or `{{HOST_OVERLAY_DIR}}/host.md`)
before your first delegation in a session, including any local cluster claim or
task-logging workflow.

## Launcher commands

```sh
python3 {{SKILL_DIR}}/scripts/delegate.py agentiac --caller "Codex" --cwd /path/to/repo --brief /tmp/task.md
python3 {{SKILL_DIR}}/scripts/delegate.py claude --tier hard --caller "Codex" --cwd /path/to/shareable-copy --brief /tmp/review.md
python3 {{SKILL_DIR}}/scripts/delegate.py agy --caller "Codex" --cwd /path/to/shareable-copy --brief /tmp/review.md
python3 {{SKILL_DIR}}/scripts/delegate.py claude --mode write --caller "Codex" --cwd /path/to/linked-worktree --brief /tmp/edit.md
```

Pass `--account <profile>` to `agy` when a multi-profile wrapper is configured
in `{{HOST_OVERLAY_DIR}}/config.json`, `--thinking` for `agentiac`, and
`--timeout` for long runs.
Name cloud models by `--tier` (see "Vendors change the models they offer" below).

{{COMMON}}
