# agent-skills

Shared custom skills, host-wide agent rules, and the cross-project `agent-hub` coordination/knowledge runtime for **Claude Code** (`claude`), **OpenAI Codex** (`codex`), **Antigravity** (`agy`), and **`pi` / `agentiac`** (`pi`).

The repository keeps common instructions, scripts, and references in one place, applies thin per-agent wrappers only where CLI tools or conventions differ, and stores host-specific configuration outside Git under `~/.config/agent-skills/`.

## Repository Layout

```text
.
├── agent_hub/                  # Pure-stdlib SQLite coordination, knowledge, drift & MCP stdio runtime
├── docs/
│   ├── agent-hub.md            # agent-hub setup, daily usage, MCP, backup & recovery guide
│   └── authoring.md            # Skill structure, metadata, and public-hygiene guide
├── examples/
│   └── hub-demo/               # Runnable demo: two sessions, one shared resource
├── rules/                      # General host-wide rules (common.md + per-agent claude/codex/agy/pi.md)
├── skills/
│   ├── external-agents/        # Delegate bounded work across claude, codex, agy, and agentiac
│   ├── hub-coord/              # Multi-agent task leases, scope locks, handoffs & artifacts
│   ├── hub-knowledge/          # Shared evidence-backed knowledge search, drift & maintenance
│   ├── project-handoff/        # Check, resume, or close project handoffs via ordered references
│   └── site-capabilities/      # Site resource contract (confidential, backup, tmp-ledger, hosts, gpu-lease)
├── tests/                      # Build, launcher, rules, handoff, agent-hub, and public-hygiene tests
└── tools/
    ├── install_common.py       # Shared by the installers: check every destination, keep copies, then write
    ├── install_hub.py          # Versioned installer for agent-hub and agent-hub-mcp launchers
    └── skills_cli.py           # Pure-stdlib build, validate, and install CLI for skills & rules
```

## Included Skills & Components

| Component | Kind | Targets | Purpose |
| --- | --- | --- | --- |
| `external-agents` | `per-agent` | `claude`, `codex`, `agy` | Bounded delegation (`delegate.py`) with model tiers, `--effort`/`@effort`, catalog checks (`models --check`), and isolated worktree edits. |
| `site-capabilities` | `shared` | `claude`, `codex`, `agy` | Contract for using site-provided `site` commands (`confidential`, `backup`, `tmp-ledger`, `hosts`, `gpu-lease`). |
| `project-handoff` | `shared` | `claude`, `codex`, `agy` | Read-only check, resume, and close helper (`scripts/handoff.py`) backed by `site project show/check`. |
| `hub-coord` | `shared` | `claude`, `codex`, `agy`, `pi` | Multi-agent task claiming with coupled scope locks, atomic handoffs, structured messages, and artifacts. |
| `hub-knowledge` | `shared` | `claude`, `codex`, `agy`, `pi` | Cross-project knowledge search, Hub-verified evidence, `supersede`, conflict resolution, drift scans, and recovery. |
| `agent_hub` | runtime | CLI + MCP stdio | Zero-daemon local SQLite store (`~/.local/state/agent-hub/hub.sqlite3`) exposed via `agent-hub`, `site hub`, and `agent-hub-mcp` (26 tools). |

## Try It First

See how two sessions share one resource through `agent-hub`. This needs only Python 3.10+ on Linux: nothing is installed, no agent or model is called, and the temporary database is removed at the end.

```sh
python3 -B examples/hub-demo/demo.py
```

[examples/hub-demo](examples/hub-demo/README.md) shows the expected output and explains it.

## Setup & Quickstart

### Prerequisites

- Python 3.10+
- `PyYAML` (required for `make check` to validate `site-capabilities` contract YAML; runtime tools use the Python standard library only)

### 1. Validate and Install Skills

```sh
make check             # build dist/, validate links/frontmatter/syntax, run unit & hygiene tests
make build             # render skill bundles into dist/
make install-dry-run   # show what would be new, updated, unchanged, or in conflict; changes nothing
make install           # install the skills, unless anything is in conflict
```

By default this installs every skill for the agents that already have a configuration folder in your home (`~/.claude`, `~/.codex`, `~/.gemini/config`, `~/.pi/agent`). Choose for yourself with `AGENTS` and `SKILLS`; an agent named here is set up even without a folder:

```sh
make install-dry-run AGENTS=codex SKILLS=hub-coord,hub-knowledge
make install AGENTS=codex SKILLS=hub-coord,hub-knowledge
```

Every destination is checked before the first one is written. If a folder, file, or link that was not installed from here is in the way, nothing at all is changed: move it away, or pass `FORCE=1` to replace it. The same goes for a skill that you edited or added files to: each installation records what it wrote, so an update stops instead of discarding your changes.

`FORCE=1` first copies everything that was a conflict to a new folder in `~/.local/state/agent-skills/backups/`, readable only by you, and changes nothing if that fails. (Skills without changes of yours are updated without a copy.) Below that folder, the copies have their full original path. To put a skill back, use the folder that was printed:

```sh
BACKUP=~/.local/state/agent-skills/backups/20270101T120000
ls "$BACKUP$HOME/.codex/skills/hub-coord" &&
  rm -r ~/.codex/skills/hub-coord &&
  cp -a "$BACKUP$HOME/.codex/skills/hub-coord" ~/.codex/skills/
```

Backups are never deleted for you. The exit status of `tools/skills_cli.py` is 0 if everything is or could be installed, 1 for a conflict or a failed write, and 2 for invalid arguments; `--json` prints the same report for scripts.

### 2. Install Host-Wide Rules

```sh
make install-rules-dry-run
make install-rules
```

`rules/` holds the general host-wide rules (`common.md` followed by `<agent>.md`). `make install-rules` combines them with optional site overlays under `~/.config/agent-skills/rules/` and writes:

| Agent | Generated Rules File |
| --- | --- |
| `claude` | `~/.claude/CLAUDE.md` |
| `codex` | `~/.codex/AGENTS.md` |
| `agy` | `~/.gemini/config/AGENTS.md` (linked by each `agy` profile) |
| `pi` | `~/.pi/agent/AGENTS.md` (standalone `pi`, and inherited by `agentiac code` when configured) |

Without `AGENTS`, only agents that already have a configuration folder get a rules file. Each generated file carries a SHA-256 header marker; install refuses to overwrite unmanaged or hand-edited files unless `FORCE=1` (which keeps a copy in the same backup folder). Codex, `agy`, and `pi` outputs are checked against `~/.config/agent-skills/private-literals.txt`; keep Claude-only host details in the overlay's `claude.md`. Always edit sources rather than generated files.

### 3. Install and Initialize `agent-hub` (Optional)

```sh
python3 tools/install_hub.py          # dry-run preview
python3 tools/install_hub.py --apply  # install ~/.local/lib/agent-hub/v<ver> and ~/.local/bin/agent-hub{,-mcp}; safe to repeat
agent-hub init                        # initialize ~/.local/state/agent-hub/hub.sqlite3 (0700/0600)
agent-hub doctor                      # verify permissions, SQLite integrity, and FTS5 sync
agent-hub status                      # check counts and backup health
```

For full setup (optional `site hub` wiring, MCP stdio registration for `agy`/`claude`/`codex`/`pi`/`agentiac`, daily workflows, backup/compaction/restore, and rollback), see [docs/agent-hub.md](docs/agent-hub.md) and [skills/hub-knowledge/references/mcp-templates.md](skills/hub-knowledge/references/mcp-templates.md).

## Common Usage Examples

### Delegate to External Agents (`external-agents`)

```sh
# Check offered cloud models and tier resolution
python3 ~/.claude/skills/external-agents/scripts/delegate.py models --check

# Delegate a read-only review to Codex or Claude (or local agentiac)
python3 ~/.claude/skills/external-agents/scripts/delegate.py codex --tier hard --cwd /path/to/repo --brief /tmp/review.md
python3 ~/.claude/skills/external-agents/scripts/delegate.py claude --tier hard --effort high --cwd /path/to/repo --brief /tmp/review.md
python3 ~/.claude/skills/external-agents/scripts/delegate.py agentiac --cwd /path/to/repo --brief /tmp/task.md

# Scoped edit inside a dedicated linked Git worktree
python3 ~/.claude/skills/external-agents/scripts/delegate.py codex --mode write --cwd /path/to/linked-worktree --brief /tmp/edit.md
```

### Check, Resume, or Close Project Handoffs (`project-handoff`)

```sh
python3 -B ~/.claude/skills/project-handoff/scripts/handoff.py check --from "$PWD"
python3 -B ~/.claude/skills/project-handoff/scripts/handoff.py resume --from /path/to/worktree
python3 -B ~/.claude/skills/project-handoff/scripts/handoff.py close --from /path/to/worktree
```

### Coordinate Parallel Sessions & Share Knowledge (`agent-hub`)

```sh
# Claim a task and lock its worktree before editing
agent-hub task create --project <PROJECT> --title "Implement feature" --actor claude
agent-hub task claim <TASK_ID> --agent claude --session s1 --ttl 1800 --scope worktree:/path/to/worktree

# Search prior findings before investigating
agent-hub knowledge search "timeout" --project <PROJECT>

# Atomically hand off to another agent
agent-hub task handoff <TASK_ID> --from claude --to codex --subject "Ready for review" \
  --next-status in_review --token <TOKEN> \
  --payload-json '{"completed":["..."],"next_steps":["review diff"],"open_decisions":[],"unverified":[],"changed_paths":["src/a.py"]}'
```

See [docs/agent-hub.md](docs/agent-hub.md) for the complete command reference and guardrails.

## Skill Kinds & Host-Local Overlays

1. **`shared`**: Agent-agnostic skills where the same `SKILL.md`, `references/`, and `scripts/` apply verbatim to every target agent.
2. **`per-agent`**: Skills that share `common/` assets (`SKILL.common.md`, `scripts/`, `references/`) while rendering thin agent-specific `targets/<agent>.md` wrappers into `dist/<agent>/<skill>/`.

Private or machine-specific settings never enter Git. Instead, each host keeps overlays under `~/.config/agent-skills/`:

- `<skill>/config.json`: runtime defaults (e.g., `model_tiers`, local aliases, default thinking levels, `agy` profile launcher).
- `<skill>/host.md`: host-local rules, cluster claim instructions, confidential boundaries, and calibration notes (symlinked into `<installed-skill>/references/host.md` in `copy` mode).
- `rules/{common,claude,codex,agy,pi}.md`: site-specific rule additions appended by `make install-rules`.
- `private-literals.txt`: optional line-delimited denylist verified by `tests/test_public_hygiene.py` and `make install-rules`.

See [docs/authoring.md](docs/authoring.md) before adding a new skill or opening a pull request.

