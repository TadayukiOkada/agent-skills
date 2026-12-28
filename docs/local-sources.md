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
  The installer checks the top-level `name` and `description` with a small standard-library
  parser. It accepts indented continuations of plain or quoted descriptions and folded
  and literal blocks. A quoted description may start on the next indented line. Doubled
  single quotes and backslash-escaped double quotes can end a continuation line. Quote
  a wrapped description containing `: ` or use a block scalar.
  Comments may follow plain values or block headers. A description containing only a
  comment is empty. Quote the value to include a literal hash after a space, or use
  a block scalar. Hashes inside words such as `C#` are preserved.
  Other fields can include nested metadata and lists with the dash at the same indentation
  as the field name. The installer preserves the file and leaves full YAML validation to
  the consuming agent.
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

If the registry is missing or empty, combined commands report the path they checked and
continue with the bundled skills. In installation JSON this message appears in `notes.sources`.
If you expected more sources, check the selected home and its configuration links before applying.
If a skill is renamed or removed, update any corresponding `targets` entry and check for leftover
folders in `skills/`. Errors identify the source and skill without printing private file contents.
The validator skips embedded `data:` links and suppresses Python compiler warnings for registered
skills because warnings can include source lines. Compilation errors still stop installation.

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

If two agents share a skills directory through a symlink, both see everything in it, even
when you select only one agent. In symlink mode, built-in and registered shared skills
reuse the existing snapshot link, even after narrowing the target list. The snapshot path
can still contain the original agent's name. For per-agent templates, include both eligible
agents in the plan so the installer can compare their rendered files. A combined plan stops if
the agents need different files at the same destination. Give them separate directories
if they need different contents or access.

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

## Recovery

- **Link to another agent's snapshot.** If the agents still share a directory, separate
  them or include both in the plan to compare their outputs. Both must be eligible in
  the manifest and the registry. Restore eligibility only if both should receive the
  skill. Selecting an agent on the command line cannot override these limits.
  After separating the directories, check for local
  edits, keep the snapshot, and move the mismatched link outside all skills directories.
  Preview again to check that each agent will have its own installation.
- **Missing snapshot.** Run the same installation with `--dry-run`. If the missing target
  matches the current source ID, resolved root, rendered contents, agent and skill name,
  the plan shows an update. Applying the plan rebuilds that snapshot and keeps the link.
  If the source has changed, restore the original revision and symlink mode first.
  A symlink in the snapshot storage path itself also stops installation. Check that path
  and its parents, including `~/.local/state`.
- **Different owner or moved repository.** Restore the original registration and directory
  if possible. For an intentional switch, inspect the old skill, save any edits and move the
  installed entry out of the skills directory. For a link, keep its old target as well.
  Preview the new installation and check the source and destinations.
- **Unmanaged destination or conflicting profile link.** Inspect the existing entry and
  move it aside if you intend to replace it. For registered sources these conflicts and
  changes of owner stay blocked with `--force`. The flag still backs up local edits when
  updating an installation with a matching owner.
