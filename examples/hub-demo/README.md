# Demo: two sessions, one shared resource

Two coding agents want to edit the same shared notes. The hub gives the notes to the first one,
refuses the second one while the first is working, and lets it in as soon as the first is done.

From the root of the checkout, with Python 3.10 or later on Linux:

```sh
python3 -B examples/hub-demo/demo.py    # or: make demo
```

Nothing has to be installed or configured. The demo runs the real CLI against a temporary
database, calls no agent or model, uses no network, and removes the database when it ends.
It exits with 0 only if every step behaved as shown here:

```text
Two sessions, one shared resource. The names claude and codex are only labels here.

1. Each session creates its own task.
   $ agent-hub task create --project demo --title 'Update the notes' --actor claude
   -> created TASK_A
   $ agent-hub task create --project demo --title 'Sort the notes' --actor codex
   -> created TASK_B

2. claude claims its task together with the shared resource.
   $ agent-hub task claim $TASK_A --agent claude --session s1 --scope resource:shared-notes
   -> OK: claude holds resource:shared-notes

3. codex wants the same resource while claude is still working.
   $ agent-hub task claim $TASK_B --agent codex --session s2 --scope resource:shared-notes
   -> refused with exit 11, E_LOCK_CONFLICT: held by claude

4. claude finishes its task, which releases the resource.
   $ agent-hub task transition $TASK_A --to done --actor claude --session s1
   -> OK: released

5. codex tries again and gets it, long before claude's lease would have expired.
   $ agent-hub task claim $TASK_B --agent codex --session s2 --scope resource:shared-notes
   -> OK: codex holds resource:shared-notes

6. codex finishes too. Nothing stays locked.
   $ agent-hub task transition $TASK_B --to done --actor codex --session s2
   $ agent-hub lock list
   -> OK: 0 locks held

Demo passed. The temporary database has been removed.
```

## What to take from it

- **Each session claims its own task.** Claiming a task that somebody else already holds is refused
  with `E_ALREADY_CLAIMED`, before its resources are looked at.
- **On `E_LOCK_CONFLICT`, ask the holder or wait.** The lock ends when the holder completes or
  releases its task, or when its lease expires (30 minutes unless `--ttl` or a renewal changes that).
- **The holder identifies itself with `--session`.** Any other session needs the lease token, which
  `task claim` prints. The demo hides that output; keep it out of logs and chats too.

## What needs more setup

`resource:<name>` is a name that your sessions agree on, so it works right away. Locking a `path`,
`worktree` or `branch`, and storing files, also needs a confidentiality checker. Without one, the hub
refuses these operations with exit 15 (`E_CONFIDENTIALITY_BLOCKED`).

To do the same with the installed command and your own agents, continue with
[Getting started](../../docs/getting-started.md).
