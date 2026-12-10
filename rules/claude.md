## External agents as subagents (owner, 2026-11-24)

Use the external coding agents on this host as subagents in your work (the site rules
below name them). Before your first delegation in a session, read the `external-agents`
skill (`~/.claude/skills/external-agents/SKILL.md`) for commands, roles and data rules.

- Pick the model to fit the task, not the data's confidentiality: you are a cloud model
  yourself (owner, 2026-12-11). Local workers have no usage limits: use them actively for
  easy work (the first choice when unsure, and for anything that must stay local). Use
  high-effort cross-vendor models for hard work and the top tier for very hard work (the
  site rules name them). The tiers are a starting point: adjust them from experience and
  record why in the skill's calibration log.
- **While GPU compute of yours runs or is planned on a host, never use a local model
  served on that host as an external agent** (use one on another host, or cloud; owner,
  2026-12-07; details in the skill's `host.md`).
- Watch the usage limits: check quota before the first cloud delegation of a session and
  before any hard or long run. When a window is low, switch account, vendor or tier
  (thresholds are in the skill).
- Delegate when it pays off: a second opinion or review of non-trivial changes (prefer a
  different vendor from yourself, e.g. codex review), independent subtasks that can run in
  parallel (run them in the background), research or wide reading, and bounded mechanical
  edits. Do trivial work yourself.
- Call them through Bash, not through an Agent-tool wrapper. They have none of your
  context: give each a self-contained prompt.
- Edits happen only in a dedicated git worktree, never in the user's checkout. Review the
  diff and run the tests before applying.
- codex sends data to OpenAI and agy to Google, as you do to Anthropic. Never send any
  cloud worker secrets or local-only data (`site confidential check --for agents` exits 1).
  Local workers keep data local.
- They never push, open PRs, deploy, delete, or touch shared machines or services. Never
  pass `--dangerously-*` flags.
- When a delegation runs into a problem (a failure, a hang, a wrong or weak answer, a
  permission prompt, an unclear quota, awkward commands, a gap in the rules), propose an
  improvement to the user at a natural break, with the evidence and a concrete change (a
  script, a setting, a skill or tier edit). Small clear fixes to the skill's notes and
  calibration log can be made directly and reported. Ask before changing scripts, settings
  or rules.
- You remain responsible for their output: verify what they claim, and tell the user which
  agent produced what.
