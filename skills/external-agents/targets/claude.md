---
name: external-agents
description: >-
  Delegate bounded work from Claude Code to agentiac (local private cluster),
  codex (OpenAI Codex CLI), or agy (Antigravity CLI) on this host. Read before
  the first external delegation in a session; use for cross-vendor
  second-opinion reviews, parallel independent subtasks, research, local-only
  work (customer data, credentials), and scoped worktree edits.
---

# External agents

Call external CLIs directly through Bash using [scripts/delegate.py](scripts/delegate.py).
Do not wrap them in a Claude `Agent`-tool subagent, which pays for two models.
You remain responsible for verifying claims against code, reviewing every diff,
and running tests before landing changes.

| Worker | Choose for |
| --- | --- |
| `agentiac` | Easy/routine jobs, local-only work (customer data, credentials), and bounded medium coding/review tasks with zero cloud quota usage. |
| `codex` | OpenAI cross-vendor second opinions, code review, debugging, and scoped worktree edits. |
| `agy` | Google cross-vendor second opinions (use Gemini models, not `claude-*`), research, wide reading, and alternative designs. |

Check host-local rules in `references/host.md` (or `{{HOST_OVERLAY_DIR}}/host.md`)
before your first delegation in a session, including any local cluster claim or
task-logging workflow.

## Launcher commands

```sh
python3 {{SKILL_DIR}}/scripts/delegate.py agentiac --caller "Claude Code" --cwd /path/to/repo --brief /tmp/task.md
python3 {{SKILL_DIR}}/scripts/delegate.py codex --tier hard --caller "Claude Code" --cwd /path/to/shareable-copy --brief /tmp/review.md
python3 {{SKILL_DIR}}/scripts/delegate.py agy --caller "Claude Code" --cwd /path/to/shareable-copy --brief /tmp/review.md
python3 {{SKILL_DIR}}/scripts/delegate.py codex --mode write --caller "Claude Code" --cwd /path/to/linked-worktree --brief /tmp/edit.md
```

Name cloud models by tier (`--tier light|medium|hard|very-hard`): the launcher picks the
first candidate of `model_tiers` in `{{HOST_OVERLAY_DIR}}/config.json` that the worker offers
now, and moves to the next one if the worker refuses it as not offered. `--model` still takes
an exact id, refused before launch when the worker does not list it. Pass `--account <profile>`
to `agy` when a multi-profile wrapper is configured, `--thinking` for `agentiac`, `--effort`
for `codex` (overrides a tier's `@effort`), and `--timeout` for long runs.

{{COMMON}}
