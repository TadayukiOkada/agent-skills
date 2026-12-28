# Getting started

Try a working hub and two skills in a temporary folder. It takes about five minutes. Your usual settings, installed skills and hub data stay in place. At the end you can choose whether to install them for your agents.

Run the commands in order, in one Bash terminal, from the root of the clone. In the output below, `$demo_home` stands for your temporary folder and `...` shortens long IDs.

## 1. Check what you have

You need Linux, Git and Python 3.10 or later. The hub also needs SQLite 3.34 or later, which comes with Python:

```sh
python3 -c 'import sqlite3, sys; print("Python", sys.version.split()[0], "SQLite", sqlite3.sqlite_version)'
```

Then run the demo. It installs nothing, and the last line should be `Demo passed. The temporary database has been removed.`

```sh
python3 -B examples/hub-demo/demo.py
```

## 2. Install a temporary hub

Make a private folder for this trial. Without `--apply`, the installer only shows what it would do:

```sh
demo_home=$(mktemp -d "${TMPDIR:-/tmp}/agent-skills.XXXXXXXXXX")
python3 tools/install_hub.py --home "${demo_home:?}"
```

```text
new        hub     agent_hub 0.1.1              $demo_home/.local/lib/agent-hub/v0.1.1
new        hub     agent-hub                    $demo_home/.local/bin/agent-hub
new        hub     agent-hub-mcp                $demo_home/.local/bin/agent-hub-mcp
new        hub     current                      $demo_home/.local/lib/agent-hub/current
$demo_home/.local/bin is not on PATH; add it, or start agent-hub by its full path.
Preview: 4 new, 0 to update, 0 unchanged. Nothing was changed.
```

Use the full path for the trial. The function below keeps both the command and its database inside the temporary folder. Setting `HOME` alone would still use your login user's hub.

```sh
python3 tools/install_hub.py --home "${demo_home:?}" --apply
demo_hub() {
  AGENT_HUB_STATE_DIR="${demo_home:?}/state" "$demo_home/.local/bin/agent-hub" "$@"
}
```

Create the database and let the hub check itself. `"healthy": true` is what you want to see; a warning that there is no backup yet is normal.

```sh
demo_hub init
demo_hub doctor
```

## 3. Let two sessions compete

Here you play both sessions yourself, in this one terminal. `--agent` and `--session` tell the hub who is speaking; `claude` and `codex` are only names, and no agent is started. Each session creates its own task and claims it together with what it is going to change. `resource:shared-notes` is just a name that your sessions agree on. Commands answer in JSON, so a small helper picks out the task's ID:

```sh
demo_task_id() { python3 -c 'import json, sys; print(json.load(sys.stdin)["data"]["task_id"])'; }
TASK_A=$(demo_hub task create --project notes --title "Update the notes" --actor claude | demo_task_id)
TASK_B=$(demo_hub task create --project notes --title "Sort the notes" --actor codex | demo_task_id)
demo_hub task claim "$TASK_A" --agent claude --session s1 --scope resource:shared-notes > /dev/null
```

`claude` now holds the notes, for 30 minutes unless it finishes sooner or renews. (The last command's output contains a token that proves this, which is why it is hidden here.) When `codex` asks for the same resource, it is refused with exit status 11:

```sh
demo_hub --text task claim "$TASK_B" --agent codex --session s2 --scope resource:shared-notes
```

```text
ERROR [E_LOCK_CONFLICT]: scope (local:resource:shared-notes) conflicts with active lock lck_... held by claude; ask the holder or wait until it expires
```

`claude` finishes, `codex` tries again, and gets it:

```sh
demo_hub task transition "$TASK_A" --to done --actor claude --session s1 > /dev/null
demo_hub task claim "$TASK_B" --agent codex --session s2 --scope resource:shared-notes > /dev/null && echo "codex has the notes"
```

```text
codex has the notes
```

```sh
demo_hub task transition "$TASK_B" --to done --actor codex --session s2 > /dev/null
```

## 4. Try installing the skills

The `hub-coord` and `hub-knowledge` skills explain this workflow to an agent. For this trial, ask for Codex explicitly so you can see what would go into its settings folder even without Codex installed.

```sh
python3 tools/skills_cli.py install --home "${demo_home:?}" --agents codex --skills hub-coord,hub-knowledge --dry-run
```

```text
new        codex   hub-coord                    $demo_home/.codex/skills/hub-coord
new        codex   hub-knowledge                $demo_home/.codex/skills/hub-knowledge
Preview: 2 new, 0 to update, 0 unchanged. Nothing was changed.
```

Install them in the trial folder:

```sh
python3 tools/skills_cli.py install --home "${demo_home:?}" --agents codex --skills hub-coord,hub-knowledge
```

## 5. Clean up the trial

If you added anything you want to keep, copy it out first. Remove only the temporary folder you created in step 2. Leave your own skills, profile links and hub directories alone.

```sh
case "${demo_home:?}" in
  "${TMPDIR:-/tmp}"/agent-skills.??????????) rm -r -- "$demo_home" ;;
esac
unset -f demo_hub demo_task_id
unset demo_home TASK_A TASK_B
```

## 6. Optional installation for your agents

For a permanent setup, follow [Install the Runtime](agent-hub.md#1-install-the-runtime) through **Install the Skills**. Use the launcher's directory printed by the installer on your `PATH`. In an isolated profile, this may differ from `$HOME/.local/bin`. The installer chooses agents with existing settings folders unless you [name them explicitly](installation.md#choosing-agents-and-skills).

Start new agent sessions after installation. Give two sessions an instruction such as:

> Before you change the shared notes, use the hub-coord skill to claim `resource:shared-notes`. If somebody else holds it, tell me who and wait. Complete the task when you are done.

Agents may ask to lock a `path:` or `worktree:` instead, as the skill describes. The hub refuses that with exit 15 until you set up a [confidentiality checker](agent-hub.md#security--confidentiality-guardrails). Until then, agree on `resource:` names.

## Where to go next

- [Installation](installation.md): other agents and skills, updates, and what happens to your own changes.
- [`agent-hub` guide](agent-hub.md): handoffs between agents, shared findings, MCP, backups.
