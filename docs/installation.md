# Installation

If this is your first time, start with [Getting started](getting-started.md). This page is the reference: what is written where, what happens to your own files, and how to go back.

## What goes where

There are three independent parts. Install only what you need.

| Part | Command | Written to |
| --- | --- | --- |
| Skills | `python3 tools/skills_cli.py install` | `~/.claude/skills/`, `~/.codex/skills/`, `~/.gemini/config/skills/`, `~/.pi/agent/skills/` |
| Hub | `python3 tools/install_hub.py --apply`, then [set up the launcher and initialize the database](agent-hub.md#1-install-the-runtime) | `~/.local/lib/agent-hub/`, `~/.local/bin/agent-hub`, `~/.local/bin/agent-hub-mcp` |
| Host-wide rules | `python3 tools/skills_cli.py install-rules` | `~/.claude/CLAUDE.md`, `~/.codex/AGENTS.md`, `~/.gemini/config/AGENTS.md`, `~/.pi/agent/AGENTS.md` |

`agy` can have several account profiles, each with its own home in `~/.local/share/agy-profiles/`. They get links to the skills and rules in `~/.gemini/config/`. Only profiles named `primary` and `secondary` are supported: others get no links, hub locks do not match paths in them to the same paths in your login home, and `external-agents` looks for its settings there.

The hub keeps its data in `~/.local/state/agent-hub/`, which the installer never touches. Copies of anything that `--force` replaces go to `~/.local/state/agent-skills/backups/`. The installers do not change an agent's own settings, start services, or use the network.

The skills go to the home in `$HOME`. The hub goes to the home of your login user even if `$HOME` says something else, so that agents with a separate `$HOME` share one hub. Both take `--home` to choose another folder, and the skills then also take [your own settings](#your-own-settings) from there. To try the hub in isolation, also set `AGENT_HUB_STATE_DIR`, or it still uses your real data.

## Choosing agents and skills

To include skills from other folders, see [Local sources](local-sources.md). The commands here work with the bundled skills.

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

Finish editing an installed skill before updating it. The installer checks again after copying and when it moves the old folder aside. If it detects a concurrent save, it stops. If the original location is already in use, the error tells you where the old folder was kept. Compare both copies before retrying. Earlier items in the same run may already have been installed.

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

Below that folder, the copies have their full original path. To put a skill back, first stop any agents editing it. This Linux example restores a **copy** of Codex's `hub-coord`. Replace the sample timestamp with the one printed by the installer.

```sh
(
  set -e
  BACKUP=~/.local/state/agent-skills/backups/20270101T120000
  skill="$HOME/.codex/skills/hub-coord"
  saved="$BACKUP$skill"
  test -d "$saved" && test ! -L "$saved" || exit 1
  work=$(mktemp -d "$HOME/.local/state/agent-skills/backups/restore.XXXXXXXX")
  cp -aT -- "$saved" "$work/restored"
  diff -qr --no-dereference -- "$saved" "$work/restored"
  printf '%s\n' "$work/previous"
  mv -T -- "$skill" "$work/previous"
  if ! mv -T -- "$work/restored" "$skill"; then
    if [ ! -e "$skill" ] && [ ! -L "$skill" ]; then
      mv -T -- "$work/previous" "$skill"
    fi
    exit 1
  fi
)
```

The commands verify a fresh copy before moving the installed skill to the printed `previous` path. Check the restored skill before you discard that previous version. The original backup and any existing `hub-coord.old` stay in place.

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

The list includes earlier installations. Check your installation report and keep anything you already used or edited. For `agy`, remove only profile links pointing to the skills you are retiring. Remove the corresponding skill folders last. For the hub, see [its guide](agent-hub.md#upgrade-rollback-and-removal). Rules files are single files. You can restore an earlier copy from the backup folder.
