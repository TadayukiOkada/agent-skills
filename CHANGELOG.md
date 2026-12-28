# Changelog

## Unreleased

- Register local skill folders in `~/.config/agent-skills/sources.json`. Use `make list`, `make plan`
  and `make install-all` to work with the combined set. The existing build and install commands
  keep their original scope. See [Local sources](docs/local-sources.md) for migration from
  `--repo-root` and direct loading by an agent.
- Restore missing local snapshots when the source and build still match. Combined commands
  report an empty registry and identify invalid skills. Standalone skills may use nested
  metadata, unindented lists and wrapped descriptions.
- Keep private code and link text out of validation diagnostics. Reuse snapshot links for
  built-in and registered shared skills when agents use the same skills directory, including
  after narrowing the target list.
- Validation now rejects unterminated quoted frontmatter values and unexpected text
  after the closing quote. Escape embedded quotes or use a block description. A comment
  alone leaves the description empty. Validation errors identify the affected bundle,
  and invalid Python files produce a normal CLI error, including in installation JSON.

## 0.2.0 (2026-12-27)

The first public version. It contains hub 0.1.1, which has its own version number. If you installed from an earlier checkout, note what changed:

### Hub 0.1.1

- `task renew`, `transition`, `release` and `handoff`, and `lock renew` and `release`, need the lease token (`--token`) or the holder's own `--session`. Before, any session could end somebody else's lease.
- `--role admin` needs the token too while a lease is live.
- `--body-file`, `--payload-file`, `--evidence-file` and `branch:` locks go through the confidentiality checker like other files and paths.

The database format is the same as in 0.1.0.

### Installers

- Without `--agents`, only agents that have a settings folder in your home are set up. Before, all four were.
- Every destination is checked first. One conflict stops the whole run, and the exit status is then 1, also for a preview.
- A skill that you edited or added files to is a conflict, also if it is installed as a link. `--force` keeps a copy of everything it replaces in `~/.local/state/agent-skills/backups/`.
- The installer rechecks folders during replacement. If a concurrent save prevents a clean swap, it stops and keeps the previous contents.
- Installations from before this version have no record of their content. They stop once if they differ from the new version; look at the difference, then use `--force`.
- `--home` also selects where your own settings come from, unless you pass `--overlay-dir`.
- `install_hub.py` can be repeated, and no longer needs `--force` for an upgrade.
- `MODE=symlink` links to a snapshot in `dist-linked/` instead of `dist/`, so building never changes an installed skill.

### Documentation

- The README separates preview from installation. Setup stops on failure and initializes the hub from the checkout even when a profile changes `HOME`.
- `make smoke-public` checks a clean export of the last commit.
- A runnable demo, a guide for the first steps, and a reference for the installation.
- The walkthrough now uses a temporary home and database. The recovery example verifies a fresh copy and keeps the version it replaces.

### Known limitations

- Developed and tested on Linux only. Some skills need [extra setup](README.md#what-works-and-what-it-needs) that is not fully documented yet.
- Account profiles of `agy` are supported only under the names `primary` and `secondary`.
- `install-rules` replaces single files. A save to one of them in the last moment before it is replaced can be lost, so finish editing first.
