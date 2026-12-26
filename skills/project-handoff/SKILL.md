---
name: project-handoff
description: Check a project's handoff, resume work from an earlier session, or prepare a session close. Use for requests such as "check handoff", "前回の続き", or "終了前の確認" when project continuity matters.
---

# Project handoff

Use the user's actual working location and intent. For a check, report completed
work, ongoing work, pending decisions and unverified facts with evidence. Keep
the check read-only. A recorded plan or approval does not authorize a new action.

## Locate the sources

When the local `site` extension is available, run the bundled
[handoff helper](scripts/handoff.py) with Python 3.10 or later. For example,
from the skill directory, with the original working directory in `$WORKSPACE`:

```sh
python3 -B scripts/handoff.py check --from "$WORKSPACE"
```

Select `resume` or `close` for those intents. The helper consults
`site project show` and `site project check` at the same location. It never
runs suggested commands or writes a handoff. Interpret its JSON as follows.

- `reference` provides an ordered reading list. Use `read_order` directly,
  including the selected checkout's rules. Keep `guidance` alongside it for
  required sections, ledgers and conditional steps. Review warnings in context.
  For dated notes, check the beginning and the final update through `last_line`.
- `fallback` means the dispatcher or extension is absent. Follow the project's
  existing entry instructions. If the helper itself is unavailable, discover the
  same information through local instructions or the two commands directly.
- `hold` means a required check failed or the sources changed. Identify the
  cause and pause dependent actions. Never bypass a file denial with a copy.

Apply local confidentiality rules before reading or sharing each document.
The helper checks consistency. You still need to read the required sources.
If they conflict, identify both sources and continue independent work.

## Resume or close

For a resume, match the request to the actual checkout and task. A repository
candidate is not a selected worktree. Verify applicable project rules, changes
already in progress and any branch ledger requirement. Treat deployment records
as historical evidence. Verify live state separately when the requested work
requires it and the operation is authorized.

For a close, reconcile changed facts with their designated documents. Follow
local numbering and commit rules, preserving unrelated edits. An existing pending
decision alone calls for no rewrite. Report missing measurements as unknown.
Missing recovery evidence blocks cleanup while the close report can proceed.
