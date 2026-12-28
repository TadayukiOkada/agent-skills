# Getting started

This page takes you from a clone to two sessions that share a lock, then to agents that use it on their own. It takes about five minutes, and the last step removes everything again.

Run the commands in order, in one terminal, from the root of the clone. In the output shown here, your home folder is shortened to `~` and long IDs to `...`.

## 1. Check what you have

You need Linux, Git and Python 3.10 or later. The hub also needs SQLite 3.34 or later, which comes with Python:

```sh
python3 -c 'import sqlite3, sys; print("Python", sys.version.split()[0], "SQLite", sqlite3.sqlite_version)'
```

Then run the demo. It installs nothing, and the last line should be `Demo passed. The temporary database has been removed.`

```sh
python3 -B examples/hub-demo/demo.py
```

## 2. Install the hub

Without `--apply`, the installer only shows what it would do:

```sh
python3 tools/install_hub.py
```

```text
new        hub     agent_hub 0.1.1              ~/.local/lib/agent-hub/v0.1.1
new        hub     agent-hub                    ~/.local/bin/agent-hub
new        hub     agent-hub-mcp                ~/.local/bin/agent-hub-mcp
new        hub     current                      ~/.local/lib/agent-hub/current
~/.local/bin is not on PATH; add it, or start agent-hub by its full path.
Preview: 4 new, 0 to update, 0 unchanged. Nothing was changed.
```

You see the line about `PATH` only if it applies to you. In that case, the last command here fixes it for this terminal; add it to your shell's startup file to keep it, because your agents need it too.

```sh
python3 tools/install_hub.py --apply
export PATH="$HOME/.local/bin:$PATH"
```

If the preview said `unchanged` or `update` instead of `new`, you already have a hub. This page then adds two finished tasks to it, and you should skip the removal at the end.

Create the database and let the hub check itself. `"healthy": true` is what you want to see; a warning that there is no backup yet is normal.

```sh
agent-hub init
agent-hub doctor
```

## 3. Let two sessions compete

Here you play both sessions yourself, in this one terminal. `--agent` and `--session` tell the hub who is speaking; `claude` and `codex` are only names, and no agent is started. Each session creates its own task and claims it together with what it is going to change. `resource:shared-notes` is just a name that your sessions agree on. Commands answer in JSON, so a small helper picks out the task's ID:

```sh
task_id() { python3 -c 'import json, sys; print(json.load(sys.stdin)["data"]["task_id"])'; }
TASK_A=$(agent-hub task create --project notes --title "Update the notes" --actor claude | task_id)
TASK_B=$(agent-hub task create --project notes --title "Sort the notes" --actor codex | task_id)
agent-hub task claim $TASK_A --agent claude --session s1 --scope resource:shared-notes > /dev/null
```

`claude` now holds the notes, for 30 minutes unless it finishes sooner or renews. (The last command's output contains a token that proves this, which is why it is hidden here.) When `codex` asks for the same resource, it is refused with exit status 11:

```sh
agent-hub --text task claim $TASK_B --agent codex --session s2 --scope resource:shared-notes
```

```text
ERROR [E_LOCK_CONFLICT]: scope (local:resource:shared-notes) conflicts with active lock lck_... held by claude; ask the holder or wait until it expires
```

`claude` finishes, `codex` tries again, and gets it:

```sh
agent-hub task transition $TASK_A --to done --actor claude --session s1 > /dev/null
agent-hub task claim $TASK_B --agent codex --session s2 --scope resource:shared-notes > /dev/null && echo "codex has the notes"
```

```text
codex has the notes
```

```sh
agent-hub task transition $TASK_B --to done --actor codex --session s2 > /dev/null
```

## 4. Teach your agents

Now for real agents. The `hub-coord` and `hub-knowledge` skills explain all this to an agent. The installer picks the agents that already have a settings folder in your home. This is the preview if you use only Codex:

```sh
python3 tools/skills_cli.py install --skills hub-coord,hub-knowledge --dry-run
```

```text
new        codex   hub-coord                    ~/.codex/skills/hub-coord
new        codex   hub-knowledge                ~/.codex/skills/hub-knowledge
No folder for claude, agy, pi in ~; name them with --agents to set them up.
Preview: 2 new, 0 to update, 0 unchanged. Nothing was changed.
```

Install them, then start a new session of your agent so that it finds them:

```sh
python3 tools/skills_cli.py install --skills hub-coord,hub-knowledge
```

Now give two sessions an instruction such as:

> Before you change the shared notes, use the hub-coord skill to claim `resource:shared-notes`. If somebody else holds it, tell me who and wait. Complete the task when you are done.

Agents may ask to lock a `path:` or `worktree:` instead, as the skill describes. The hub refuses that with exit 15 until you set up a [confidentiality checker](agent-hub.md#security--confidentiality-guardrails). Until then, agree on `resource:` names.

## 5. Remove everything again

This removes the two skills for every agent, but only folders that were installed from here. Changes that you made inside them are lost.

```sh
for skills in ~/.claude/skills ~/.codex/skills ~/.gemini/config/skills ~/.pi/agent/skills; do
  for name in hub-coord hub-knowledge; do
    if [ -f "$skills/$name/.managed-by-agent-skills" ]; then rm -r "$skills/$name"; fi
  done
done
```

Then the hub itself:

```sh
rm ~/.local/bin/agent-hub ~/.local/bin/agent-hub-mcp
rm -r ~/.local/lib/agent-hub
```

Your tasks, messages and findings are still there. **Delete them only if you had no hub before you started this page.** This cannot be undone:

```sh
rm -r ~/.local/state/agent-hub
```

## Where to go next

- [Installation](installation.md): other agents and skills, updates, and what happens to your own changes.
- [`agent-hub` guide](agent-hub.md): handoffs between agents, shared findings, MCP, backups.
