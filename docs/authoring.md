# Authoring Skills

## Skill Kinds

Every bundled skill lives under `skills/<name>/` and declares a `skill.json` manifest.
[Registered local sources](local-sources.md) can also provide a standalone `SKILL.md`.

```json
{
  "name": "my-skill",
  "kind": "shared",
  "targets": ["claude", "codex", "agy"]
}
```

### Required `skill.json` Fields

- `name` (string): Lowercase hyphenated identifier matching the directory name (`^[a-z0-9]+(?:-[a-z0-9]+)*$`).
- `kind` (string): Either `"shared"` or `"per-agent"`.
- `targets` (array of strings): Non-empty subset of `["claude", "codex", "agy", "pi"]`.
- `host_overlay` (string, optional): Subdirectory under `~/.config/agent-skills/` whose `host.md` is symlinked to `references/host.md` during `copy` installation.

## Trying Changes While You Develop

`make build` and `make check` write to `dist/` only; installed skills never change until you run `make install` again. With `MODE=symlink`, the installed skill is a link to a snapshot in `dist-linked/<hash>/` instead of a copy. A later install adds a new snapshot and moves the link, so sessions that are using the old one are not disturbed. Edit skills in `skills/`, not through the link: an edited snapshot stops the next install, and `FORCE=1` replaces it after copying it to `~/.local/state/agent-skills/backups/<time>/`, below the full path of the snapshot. Delete `dist-linked/` only after nothing links to it. Use the default `MODE=copy` for normal installations.

## Adding a `shared` Skill

Use `kind: "shared"` whenever the exact same `SKILL.md` works across all target agents:

```text
skills/my-skill/
├── skill.json
├── SKILL.md
├── references/
└── scripts/
```

`tools/skills_cli.py build` copies everything except `skill.json` into `dist/<agent>/my-skill/`.

## Adding a `per-agent` Skill

Use `kind: "per-agent"` when the main workflow and helper scripts are shared, but the frontmatter or tool-calling wrapper differs slightly per agent:

```text
skills/my-skill/
├── skill.json
├── common/
│   ├── SKILL.common.md
│   ├── references/
│   └── scripts/
└── targets/
    ├── claude.md
    ├── codex.md
    └── agy.md
```

Available template placeholders in `targets/<agent>.md` and `common/SKILL.common.md`:

- `{{COMMON}}`: Contents of `common/SKILL.common.md`.
- `{{AGENT}}`: Target agent (`claude`, `codex`, `agy`, or `pi`).
- `{{SKILL_DIR}}`: Installed skill directory (`~/.claude/skills/<name>`, `~/.codex/skills/<name>`, `~/.gemini/config/skills/<name>`, or `~/.pi/agent/skills/<name>`).
- `{{HOST_OVERLAY_DIR}}`: Host-local overlay path (`~/.config/agent-skills/<host_overlay or name>`).

Keep `targets/<agent>.md` minimal—put shared procedures, safety rules, references, and scripts in `common/`.

## Public Hygiene Rules

This repository is designed to be safe for public hosting:

- Never commit hostnames, usernames, home-directory literals (`/home/<user>`, `/Users/<user>`), private/overlay IP addresses, credentials, API tokens, or internal project names. Use `~/` or `/path/to/...` in examples.
- Store machine-specific model lists, cluster workflows, and confidential file boundaries under `~/.config/agent-skills/<skill>/`.
- Optionally maintain a line-delimited denylist at `~/.config/agent-skills/private-literals.txt` (or `AGENT_SKILLS_DENYLIST_FILE`); `tests/test_public_hygiene.py` checks every tracked file against it during `make check`.
