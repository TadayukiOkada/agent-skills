# agent-skills

When several coding agents work on one machine, they overwrite each other's files, repeat the same investigation, and lose the thread when one hands over to another. This repository gives **Claude Code**, **OpenAI Codex**, **Antigravity** (`agy`) and **`pi`** a common way to avoid that:

- **`agent-hub`**, a small local tool where sessions claim a task together with what they are about to change, hand work over, and share findings along with the evidence for them.
- **Skills** that teach each agent when and how to use it, and a few more for handoffs and delegation.
- **An installer** that puts them where each agent looks, without replacing anything of yours.

Everything runs as you, on your machine. There is no server or background process, and neither the hub nor the installer uses the network.

## Try it first

Watch two sessions compete for one shared resource. This needs Linux and Python 3.10 or later, and takes a few seconds. Nothing is installed, no agent or model is called, and the temporary database is removed at the end. From the root of a clone:

```sh
python3 -B examples/hub-demo/demo.py
```

The important part of the output:

```text
3. codex wants the same resource while claude is still working.
   $ agent-hub task claim $TASK_B --agent codex --session s2 --scope resource:shared-notes
   -> refused with exit 11, E_LOCK_CONFLICT: held by claude
```

As soon as the first session is done, the second one gets the resource. [The demo's page](examples/hub-demo/README.md) shows and explains the whole output.

## Set it up

[Getting started](docs/getting-started.md) lets you try the hub and two skills in a temporary folder. For a permanent installation, check the [SQLite requirements](docs/agent-hub.md#prerequisites) and run the following blocks from the root of the clone.

The skills go to agents with settings folders in `$HOME`. To [choose agents](docs/installation.md#choosing-agents-and-skills), add the same option (such as `--agents codex`) to both `tools/skills_cli.py` commands.

Preview the destinations without changing your files or database.

```sh
python3 tools/install_hub.py &&
  python3 tools/skills_cli.py install --skills hub-coord,hub-knowledge --dry-run
```

If the preview succeeds and the paths look right, run this block together. It stops at the first failure.

```sh
python3 tools/install_hub.py --apply &&
  python3 -B -m agent_hub init &&
  python3 tools/skills_cli.py install --skills hub-coord,hub-knowledge
```

`init` runs from the checkout and creates the database if needed. The hub uses your login home even when a profile changes `$HOME`. Put the absolute directory shown for the `agent-hub` launcher first on your agents' `PATH`, then [verify the hub](docs/agent-hub.md#2-initialize-and-verify-the-database) with `agent-hub doctor`.

Each installer checks its own destinations before writing. A skill conflict leaves the hub installed. See [Installation](docs/installation.md) for updates and recovery.

## What works, and what it needs

| Part | For | Needs |
| --- | --- | --- |
| Hub: tasks, `resource:` locks, messages, unverified findings | any agent that can run a command | Python 3.10+ with SQLite 3.34+ |
| Hub: `path:`, `worktree:` and `branch:` locks, storing files, findings with verified evidence | the same | **extra setup**: a [confidentiality checker](docs/agent-hub.md#security--confidentiality-guardrails) of your own. Without one, the hub refuses these with exit 15 |
| `hub-coord`, `hub-knowledge` skills | Claude Code, Codex, `agy`, `pi` | the hub |
| `external-agents` skill: give a bounded task to another agent's CLI | Claude Code, Codex, `agy` | **extra setup**: those CLIs, logged in, and your [model settings](skills/external-agents/common/config.example.json). Your prompt and the files it names go to that CLI's vendor |
| `project-handoff` skill: check, resume or close a project's handoff | Claude Code, Codex, `agy` | **extra setup**: a `site project` command. Without it, the skill only tells the agent to follow the project's own instructions |
| `site-capabilities` skill | Claude Code, Codex, `agy` | **extra setup**: a `site` command of your own that provides backups, host facts, GPU leases and so on |
| Host-wide rules for each agent | Claude Code, Codex, `agy`, `pi` | read them first: they [assume a `site` command](docs/installation.md#host-wide-rules) |

It is developed and tested on Linux with Python 3.10 and 3.12. Other systems are untested. The parts marked **extra setup** come from the author's own environment, and their setup is not fully documented yet.

## What it does not do

- **Locks are agreements.** The hub refuses a second claim, but it cannot stop a program that never asks. For edits in parallel, also give each session its own Git worktree.
- **It is not a security boundary.** Every process of your user can read the hub's data. Do not store secrets in it.
- **It never acts for you.** A message in the hub is information for an agent, not permission to push, deploy or delete.

## Documentation

- [Getting started](docs/getting-started.md): from a clone to two sessions that share a lock.
- [Installation](docs/installation.md): destinations, choosing agents and skills, updates, backups, removal.
- [Local sources](docs/local-sources.md) explains how to install your own skills alongside the bundled ones and limit which agents receive them.
- [`agent-hub` guide](docs/agent-hub.md): all commands, MCP, backup and recovery, exit codes.
- [Authoring skills](docs/authoring.md) and [Contributing](CONTRIBUTING.md): how to change something and check it.
- [Changelog](CHANGELOG.md)

## Repository layout

```text
agent_hub/    the hub: Python standard library and SQLite only
skills/       one folder per skill; agent-specific parts are in targets/<agent>.md
rules/        general host-wide rules: common.md and one file per agent
tools/        the installers
examples/     the runnable demo
docs/, tests/
```

Settings that belong to your machine never go into Git. The skills and rules read them from `~/.config/agent-skills/`; see [Your own settings](docs/installation.md#your-own-settings).

Licensed under the [Apache License 2.0](LICENSE).
