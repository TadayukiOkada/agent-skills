# External Agents Protocol

## Workspace and Git Worktrees

- Read-only delegations (`--mode read`, the default) restrict file writes inside
  the worker CLI.
- Write delegations (`--mode write`) must target the root of a dedicated linked
  Git worktree:
  ```sh
  git -C /path/to/repo worktree add ~/agent-worktrees/<repo>-<agent>-<YYYYMMDD-HHMM> -b agent/<agent>-<YYYYMMDD-HHMM>
  ```
- Keep the worktree intact until you have inspected `git status`, reviewed
  `git diff`, and run the relevant tests in the worktree.
- Worktree isolation limits overlap between concurrent edits; it does not
  isolate secrets elsewhere on the host. When invoking cloud workers on code
  near private files, stage a minimal shareable scratch copy without symlinks
  to private material.

## Tool Restrictions Enforced by `scripts/delegate.py`

- **`claude`**: `--print --restricted --strict-mcp-config --mcp-config '{"mcpServers":{}}' --disable-slash-commands --no-session-persistence`, `--tools Read,Glob,Grep` (plus `Edit,Write` in write mode), `--permission-mode dontAsk` (or `acceptEdits` in write mode).
- **`codex`**: `codex exec -s read-only` (or `workspace-write` in write mode) with `-o <run_dir>/answer.txt` and `--skip-git-repo-check` when running read-only outside a Git repo.
- **`agy`**: `--input-format stream-json --output-format stream-json --sandbox --disable-slash-commands` with `allowNonWorkspaceAccess: false` and explicit deny rules for `command(*)`, `mcp(*)` (plus `write_file(*)` in read mode), and `--mode accept-edits` in write mode.
- **`agentiac`**: `pi` `--print --no-session --no-mcp --no-skills --no-extensions` with `--tools read,find,grep,ls` (plus `edit,write` in write mode).

## Untrusted Repositories

Before letting any cloud worker read an untrusted repository, clone or copy it
into a disposable scratch directory and rename or remove `AGENTS.md`,
`GEMINI.md`, and `CLAUDE.md` so repository instructions cannot act as prompts.

## Direct CLI Notes (Beyond `delegate.py`)

- **`codex exec review`**: `codex exec review --uncommitted`, `--base <branch>`,
  and `--commit <sha>` do not accept a `[PROMPT]` argument. For a focused review
  with custom instructions, use `codex exec -s read-only` (or `delegate.py codex`).
- **`agy` print mode**: Avoid combining `--mode plan` with `-p`, as plan mode
  pauses waiting for interactive approval.
- **Parallel `agentiac` runs**: Stagger `agentiac code` launches until the
  preceding worker prints its model and starts inference if your local `pi`
  wrapper updates shared launch configuration. Check `agentiac models` for
  available aliases and current routing, and `agentiac worktrees` to inspect
  `agentiac`-created worktrees.

## Quota, Logging, and Failure Recovery

- Run directories under `/tmp/external-<worker>-*` are created with `umask 0o077`.
  Keep run directories private and inspect `stderr.log` and `stdout.log` if a
  worker exits non-zero or times out.
- If a high-effort `codex exec` run stalls at startup with no new session log
  written under `~/.codex/sessions/`, cancel and fall back to another vendor or
  a local worker.
- Check host-specific quota helpers, local cluster claim rules, and task
  logging requirements in `references/host.md` (when installed) or
  `{{HOST_OVERLAY_DIR}}/host.md`.
