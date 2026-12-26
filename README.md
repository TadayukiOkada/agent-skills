# agent-skills

Shared custom skills repository for **Claude Code** (`claude`), **OpenAI Codex** (`codex`), **Antigravity** (`agy`), and **`pi` / `agentiac`** (`pi`).

The repository keeps common instructions, scripts, and references in one place, applies thin per-agent wrappers only where CLI tools or conventions differ, and stores host-specific configuration outside Git under `~/.config/agent-skills/`.

## Repository Layout

```text
.
├── docs/authoring.md           # Skill structure, metadata, and hygiene guide
├── skills/
│   └── external-agents/        # Delegate bounded work across external CLIs
│       ├── skill.json
│       ├── common/             # Shared body, references, config example, scripts
│       └── targets/            # Thin per-agent SKILL.md wrappers
├── tests/                      # Build, launcher, and public-hygiene tests
└── tools/skills_cli.py         # Pure-stdlib build, validate, and install CLI
```

## Skill Kinds

1. **`shared`**: Agent-agnostic skills where the same `SKILL.md`, `references/`, and `scripts/` apply verbatim to every target agent.
2. **`per-agent`**: Skills that share `common/` assets (`SKILL.common.md`, `scripts/`, `references/`) while rendering thin agent-specific `targets/<agent>.md` wrappers into `dist/<agent>/<skill>/`.

## Host-Local Overlays (`~/.config/agent-skills/`)

Private or machine-specific settings never enter Git. Instead, each host can keep overlays under `~/.config/agent-skills/<skill>/`:

- `config.json`: runtime defaults (e.g., allowed local gateway aliases, per-model thinking defaults, profile wrapper command).
- `host.md`: host-local model tiers, cluster claim rules, confidential repository boundaries, and calibration notes (symlinked into `<installed-skill>/references/host.md` in `copy` install mode).

## Quickstart

```sh
make check             # build dist/, validate links/frontmatter/syntax, run unit & hygiene tests
make build             # render per-agent skill bundles into dist/
make install-dry-run   # preview installation targets without modifying ~/.claude, ~/.codex, or ~/.gemini
make install           # install managed skill copies (pass FORCE=1 to replace unmanaged directories)
```

See [docs/authoring.md](docs/authoring.md) before adding a new skill or opening a pull request.

## Host-wide Rules Files

`rules/` holds the general host-wide rules: `common.md` for every agent, then
`<agent>.md`. `make install-rules` renders them, followed by the site overlay's
`~/.config/agent-skills/rules/common.md` and `<agent>.md`, into:

| Agent | File |
| --- | --- |
| claude | `~/.claude/CLAUDE.md` |
| codex | `~/.codex/AGENTS.md` |
| agy | `~/.gemini/config/AGENTS.md` (each agy profile links to it) |
| pi | `~/.pi/agent/AGENTS.md` (standalone `pi` and inherited by `agentiac code`) |

Each generated file starts with a marker carrying the hash of its body. Install refuses
to replace a file it did not generate, or one edited by hand since, unless `FORCE=1`
(which keeps a `*.before-agent-skills-<time>` copy). The codex and agy files are sent to
their vendors with every session, so install refuses them if they contain a literal from
`private-literals.txt`; put site details meant for Claude only in the overlay's `claude.md`.
Edit the sources, never the generated files, then run `make install-rules-dry-run` and
`make install-rules`.

