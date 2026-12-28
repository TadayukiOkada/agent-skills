# Local skill sources

Keep skills for a particular team or machine in their own folders. Register each folder once,
then run `make plan` and `make install-all` whenever you want to pick up changes. The installer
reads files already on your machine. You control when to fetch or update each repository.

## Register a folder

For example, put this file at `~/work/team/skills/build-report/SKILL.md`.

```markdown
---
name: build-report
description: Use when asked for a summary of the most recent local build.
---

Read the build log the user identifies and summarize the first failure.
```

Create `~/.config/agent-skills/sources.json` outside this checkout. The root is the directory
**containing** `skills/`. The following example assumes both roots exist. Omit the second
entry if you only have the first folder.

```json
{
  "version": 1,
  "sources": [
    {
      "id": "team",
      "root": "~/work/team",
      "agents": ["claude", "codex"],
      "targets": {"build-report": ["codex"]}
    },
    {
      "id": "personal",
      "root": "~/work/personal",
      "agents": ["agy", "pi"],
      "mode": "symlink"
    }
  ]
}
```

- Use a unique lowercase ID made of letters, digits and single hyphens. `builtin` is reserved.
  A root is an absolute path or starts with `~/`. With `--home DIR`, the registry, `~/` and
  installation paths all use that home. `--overlay-dir` only selects supplementary files.
- Each entry under `skills/` is a directory named after the skill. Use the simple frontmatter
  above or a [manifest](authoring.md) for shared files and per-agent templates. Keep the files
  self-contained. Links, multiply linked files and special files under `skills/` are refused.
- `agents` is required. It limits all skills in the folder, including newly added skills.
  The optional `targets` map can narrow this list per skill. A manifest can also limit agents.
  If an agent already loads the folder directly, omit it from the list to avoid duplicate skills.
  The installer cannot detect arbitrary loaders or links in other directories.
- Review each source before enabling it. Names and descriptions can reach a model at startup,
  and skill contents can reach it during use. Keep secrets out of these folders. Only register
  sources you trust and allow for the agents you select.

## Inspect and install

```sh
make list
make plan
make install-all
```

The list shows the source, skill, format and eligible agents. The plan previews every destination,
including profile links. A conflict anywhere stops the entire plan before writing. An I/O failure
during application can leave earlier items installed. See [recovery](installation.md).
Rerun the plan after an update to confirm the result. Restart the agent session to refresh its list.

To limit a combined run, use `make plan SKILLS=build-report AGENTS=codex` and pass the same
filters to `make install-all`. To work with one source, use its ID.

```sh
python3 tools/skills_cli.py --source team list
python3 tools/skills_cli.py --source team validate
python3 tools/skills_cli.py --source team install --agents codex --dry-run --json
python3 tools/skills_cli.py --source team install --agents codex
```

For a combined CLI run, append `--all-sources` to `list`, `validate` or `install`. The registry
is optional for combined runs. All registered sources must be readable even when selecting one,
so the installer can reject duplicate skill names across sources. A selected skill must support
the agents you explicitly request. Without an agent filter only agents with settings folders
receive skills.

## Storage and migration

The ordinary `make install`, public builds, rules and hub setup ignore the registry. Registered
sources render in temporary storage. They cannot use `--repo-root`, `--dist` or `--no-build` in
the same command. The default mode copies the rendered skill. With `"mode": "symlink"`, links
point to snapshots in `~/.local/state/agent-skills/sources/<id>/linked/`. An explicit
`--mode` or `MODE=` overrides the mode for every selected skill.

The installation record identifies the source and its resolved root. Changing either stops an
update, even with `--force`. Removing a registration or narrowing a target list leaves earlier
installations in place. Review and remove those separately.

For a skill installed with the older `--repo-root` command, first restore the same source revision
and check the existing installation. Use `--adopt` once to record ownership. The recorded contents,
current files and new build must match. A legacy snapshot must also belong to the registered root.
An old copy has no recorded origin, so check its provenance yourself before adoption.

```sh
python3 tools/skills_cli.py --source team install --skills build-report --adopt --dry-run
python3 tools/skills_cli.py --source team install --skills build-report --adopt
```

For a combined migration, use `make plan ADOPT=1` followed by `make install-all ADOPT=1`.
An unmanaged directory or a direct link to the original skill cannot be adopted this way.
