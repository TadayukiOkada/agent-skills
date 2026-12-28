# Installation

If this is your first time, start with [Getting started](getting-started.md). This page is the reference: what is written where, what happens to your own files, and how to go back.

## What goes where

There are three independent parts. Install only what you need.

| Part | Command | Written to |
| --- | --- | --- |
| Skills | `python3 tools/skills_cli.py install` | `~/.claude/skills/`, `~/.codex/skills/`, `~/.gemini/config/skills/`, `~/.pi/agent/skills/` |
| Hub | `python3 tools/install_hub.py --apply` | `~/.local/lib/agent-hub/`, `~/.local/bin/agent-hub`, `~/.local/bin/agent-hub-mcp` |
| Host-wide rules | `python3 tools/skills_cli.py install-rules` | `~/.claude/CLAUDE.md`, `~/.codex/AGENTS.md`, `~/.gemini/config/AGENTS.md`, `~/.pi/agent/AGENTS.md` |

`agy` can have several account profiles, each with its own home in `~/.local/share/agy-profiles/`. They get links to the skills and rules in `~/.gemini/config/`.

The hub keeps its data in `~/.local/state/agent-hub/`, which the installer never touches. Copies of anything that `--force` replaces go to `~/.local/state/agent-skills/backups/`. The installers do not change an agent's own settings, start services, or use the network.

The skills go to the home in `$HOME`. The hub goes to the home of your login user even if `$HOME` says something else, so that agents with a separate `$HOME` share one hub. Both take `--home` to choose another folder, and the skills then also take [your own settings](#your-own-settings) from there. To try the hub in isolation, also set `AGENT_HUB_STATE_DIR`, or it still uses your real data.

## Choosing agents and skills

By default you get every skill, for the agents that already have a settings folder (`~/.claude`, `~/.codex`, `~/.gemini/config`, `~/.pi/agent`). An agent that you name is set up even without one:

```sh
python3 tools/skills_cli.py install --agents claude,codex --skills hub-coord,hub-knowledge --dry-run
```

`--dry-run` shows the same report as the real run and changes nothing. Each destination is one of these:

| Status | Meaning |
| --- | --- |
| `new` | nothing is there yet |
| `unchanged` | already up to date |
| `update` | an earlier installation from here, which is replaced |
| `conflict` | something of yours, or a place that cannot be written |

With `make`, the same is `make install-dry-run` and `make install`, with `AGENTS=`, `SKILLS=` and `FORCE=1`. For the rules, it is `make install-rules-dry-run` and `make install-rules`.

**One conflict stops everything**, and nothing is changed. The report says what is in the way. It can be a file, folder or link that was not installed from here, or a skill that you edited or added files to. (A file that you deleted from a skill is simply put back.) Move it away, or let `--force` replace it after keeping a copy.

The exit status is 0 if everything is or could be installed, 1 for a conflict or a failed write, and 2 for invalid arguments. `--json` prints the report for scripts.

## Updating

Get the new version, look at the preview, then install. Name the same `--agents` and `--skills` as the first time; without `--skills`, you get all of them:

```sh
git pull
python3 tools/skills_cli.py install --skills hub-coord,hub-knowledge --dry-run
python3 tools/skills_cli.py install --skills hub-coord,hub-knowledge
```

Each skill's folder records what was installed in `.managed-by-agent-skills`, which is how the installer notices your changes. Installations from before this record existed stop once if their content differs from the new version. Look at the difference, then use `--force`.

For the hub, see [Upgrade, Rollback and Removal](agent-hub.md#upgrade-rollback-and-removal). Earlier versions stay installed, so going back means changing one link.

## Getting something back

`--force` first copies everything that was a conflict to a new folder in `~/.local/state/agent-skills/backups/`, readable only by you. If that fails, it changes nothing. Skills without changes of yours are updated without a copy.

Below that folder, the copies have their full original path. To put a skill back, use the folder that was printed:

```sh
BACKUP=~/.local/state/agent-skills/backups/20270101T120000
cp -a "$BACKUP$HOME/.codex/skills/hub-coord" ~/.codex/skills/hub-coord.old &&
  rm -r ~/.codex/skills/hub-coord &&
  mv ~/.codex/skills/hub-coord.old ~/.codex/skills/hub-coord
```

The installed skill is removed only after the copy is complete.

Backups are never deleted for you.

## Host-wide rules

`install-rules` writes one file with instructions that each agent reads in every session. It joins `rules/common.md`, `rules/<agent>.md` and your own additions.

**Read `rules/` before you install them.** They were written for the author's machines: they refer to a `site` command for confidentiality checks, backups and GPU leases, and ask Claude Code to delegate work to other agents. The skills and the hub work without them.

If you already have such a file, it is a conflict and stays as it is. To combine both, put your text into your own additions (see below), then use `--force`, which keeps a copy of the old file. Later, edit the sources and install again. A generated file that you edited by hand is a conflict too.

## Your own settings

These files are yours. The installers read them and never write them:

| File in `~/.config/agent-skills/` | Purpose |
| --- | --- |
| `rules/common.md`, `rules/<agent>.md` | added to the end of the host-wide rules |
| `external-agents/config.json` | models and defaults for delegation; start from [the example](../skills/external-agents/common/config.example.json) |
| `external-agents/host.md` | notes about your machine for the `external-agents` skill, which gets a link to them |
| `private-literals.txt` | one word per line that must not appear in the rules for Codex, `agy` and `pi`, or in this repository |

## Removing

There is no uninstall command yet. This lists the skills that were installed from here:

```sh
find -L ~/.claude/skills ~/.codex/skills ~/.gemini/config/skills ~/.pi/agent/skills \
  -maxdepth 2 -name .managed-by-agent-skills 2>/dev/null || true
```

Delete the folders that contain these files, after a look at whether you changed anything in them, and for `agy` also the links to them in its profiles. For the hub, see [its guide](agent-hub.md#upgrade-rollback-and-removal). Rules files are single files; delete them, or put your old one back from the backup folder.
