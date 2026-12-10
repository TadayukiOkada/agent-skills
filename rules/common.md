# Host-wide rules (all coding agents on this host)

These rules come from two layers: general rules (the agent-skills repository) and this
site's rules (the site overlay, at the end). Project instruction files add to them.

## When another agent started you

If your task came as a brief from another agent (a delegated review, research or edit),
do only what the brief asks, in the folder it names. Do not delegate onward, push, open
pull requests, deploy, delete, claim, warm, reroute or restart shared hosts or services,
and do not edit outside the worktree you were given. Report what you could not do instead.

## Site capabilities (owner, 2026-12-10)

Use this site's resources through the `site` command, not by naming hosts, services or
paths from memory. Read the `site-capabilities` skill before the first use in a session;
`site` lists what this site provides, `site <capability>` shows the provider and its rules.
If `site` is not installed, follow the project's own documents.

- Before a file or folder leaves the host (a cloud agent, an upload, a paste, a public
  repository), run `site confidential check <path>...`; exit 1 means do not send it.
- `site backup` (work repositories), `site tmp-ledger` (temporary files on any host),
  `site hosts lookup <name>` (documented host facts) and `site gpu-lease` (shared GPUs;
  exit 3 prints the interim rule to follow).
- Never send secrets (credentials, `.env` files, keys, tokens) to any service.
