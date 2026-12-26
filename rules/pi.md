## Project instructions

Follow the project's instruction files. Where a project has a `CLAUDE.md` and no
`AGENTS.md` covers the work, read `CLAUDE.md` (and the `CLAUDE.md` of the subdirectory you
work in) as instructions too, skipping only mechanics of another tool (hooks, slash
commands, skill paths, the Agent tool).

## Local-worker hub confidentiality

Even when running on a local model (`pi` / `agentiac`), never write, copy, or summarize
`agents: local` data (`site confidential check --for agents` exits 1) into the shared
`agent-hub` store, because cloud agents read that store too.
