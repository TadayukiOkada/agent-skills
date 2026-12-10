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

- Before giving a file or folder to a cloud agent or model, run
  `site confidential check --for agents <path>...`; before publishing it (a remote or
  public repository, a paste, an upload), run `site confidential check <path>...`. Exit 1
  means do not send it there.
- `site backup` (work repositories), `site tmp-ledger` (temporary files on any host),
  `site hosts lookup <name>` (documented host facts) and `site gpu-lease` (shared GPUs;
  exit 3 prints the interim rule to follow).
- Never send secrets (credentials, `.env` files, keys, tokens) to any service.
