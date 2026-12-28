# Contributing

## Check your change

The checks need Linux, Git, `make`, Python 3.10 or later, and PyYAML (`python3 -m pip install pyyaml`). The tools themselves use only the standard library; please keep it that way.

```sh
make check
```

This builds the skills into `dist/`, validates them, and runs all tests in temporary folders. It does not touch your installation or your hub. To try a change with a real agent, see [Trying changes while you develop](docs/authoring.md#trying-changes-while-you-develop).

After you commit, `make smoke-public` repeats the checks as a newcomer would see them: on the committed files only, with an empty home and, where possible, without a network. Pass `PYTHONS="python3.10 python3.12"` to use more than one Python.

- **Behaviour**: add a test that fails without your change.
- **Documentation**: the commands in [Getting started](docs/getting-started.md) and the demo's output are run by the tests. If the output changes, update the page.
- **Compatibility**: describe anything that users have to do differently in [CHANGELOG.md](CHANGELOG.md).
- **The hub**: raise `__version__` in `agent_hub/__init__.py` when its code changes. The installer refuses to replace a version by different code with the same number.

[Authoring skills](docs/authoring.md) describes how a skill is built up.

## Keep private things out

Commits and issues are public. Leave out host names, user names, home folder paths, addresses, credentials and internal project names; write `~/` or `/path/to/...` instead. `make check` looks for common patterns, but it does not find everything.

When you report a problem, include the command, its exit status, the `code` and `error` fields, your Python version, and `sqlite_version` from `agent-hub doctor`. Do not attach `hub.sqlite3`, `tokens.json`, a backup, or the output of `task claim`, which contains a lease token.

## License

Contributions are accepted under the [Apache License 2.0](LICENSE), like the rest of the repository.
