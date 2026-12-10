---
name: site-capabilities
description: >-
  Use this site's own resources through the `site` command instead of naming
  hosts, services or paths: check whether a path is confidential before it
  leaves the host (cloud agents, uploads, public repositories), back up or
  restore work repositories, register temporary files on any host, look up
  hosts and devices, and take GPU leases on shared hosts. Read before the first
  such action in a session.
---

# Site capabilities

General rules say *what* must happen; each site decides *how*. The site's
`site` command maps a capability to the tool that provides it here. The
contract (capability names, operations, exit codes) is in
[references/contract.yaml](references/contract.yaml).

```sh
site                          # capabilities and whether this site provides them
site <capability>             # provider, documents and rules on this site
site <capability> <op> ...    # run an operation
```

If `site` is not installed, the site has no capability layer: follow the
project's own documents and tell the user which rule below you could not apply.
Exit code 3 means the site does not provide that capability or operation:
`site` prints the site's interim rule; follow it and tell the user.

## Rules

1. **Before anything leaves the host, check it for that purpose.** Before
   giving a file or directory to a cloud agent or model, run
   `site confidential check --for agents <path>...`; exit 1 means it is
   local-only (use a local worker or do the work yourself). Before uploading it,
   pasting it, or committing it to a repository with a remote, run
   `site confidential check <path>...`; exit 1 means it must not be published.
   A directory that *contains* a blocked path counts as blocked, so check the
   folder you pass as a working directory too.
2. **Work repositories are backed up.** When you start a long-lived repository
   or working directory, run `site backup list`. If it is not covered, tell the
   user; adding a backup target sends data off the host and needs their
   approval, naming the target and destination. Run `site backup status`
   before risky operations (history rewrites, mass deletes, restores).
3. **Temporary files are registered.** Before placing temporary files on a
   shared or remote host (or right after), register the directory with
   `site tmp-ledger add ...`, including when it may be deleted. Review with
   `site tmp-ledger status` at the end of a task. Follow `site tmp-ledger` for
   who may run `clean --apply`.
4. **Shared GPUs are leased.** Before starting GPU work on a shared host, run
   `site gpu-lease acquire <host> --purpose ...`, and release it when done. Do
   not use a host someone else holds. If the site has no lease tool yet, follow
   the interim rule it prints.
5. **Host facts come from the site.** Use `site hosts lookup <name>` instead of
   remembered or guessed host names, addresses or routes; treat the result as
   documented, not live, state.

Report which capability and provider you used when it matters to the user
(a backup, a lease, a deletion, a confidentiality decision).
