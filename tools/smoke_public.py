#!/usr/bin/env python3
"""Run all checks on a clean export of a commit, as somebody would who downloads the source.

The checks see the committed files only: no Git history, an empty home, a minimal PATH, and no
network if the system lets us block it. Exit status: 0 passed, 1 failed, 2 invalid arguments.
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import time

REPO_ROOT = Path(__file__).resolve().parent.parent
NO_NETWORK = ["unshare", "--map-current-user", "--net"]
VERSIONS = """
import platform, sqlite3
try:
    import yaml; pyyaml = yaml.__version__
except ImportError:
    pyyaml = "missing"
print(f"Python {platform.python_version()}, SQLite {sqlite3.sqlite_version}, PyYAML {pyyaml}")
"""


def can_block_network() -> bool:
    return bool(shutil.which("unshare")) and subprocess.run([*NO_NETWORK, "true"], capture_output=True).returncode == 0


def check(python: str, commit: str, prefix: list[str]) -> tuple[bool, str]:
    """Export the commit and run its checks with one Python. Returns whether they passed, and a report."""
    with tempfile.TemporaryDirectory(prefix="smoke-public-") as tmp:
        repo, home, state = (Path(tmp).resolve() / name for name in ("repo", "home", "default-hub"))
        repo.mkdir()
        home.mkdir()
        archive = subprocess.run(["git", "-C", str(REPO_ROOT), "archive", commit], check=True, capture_output=True).stdout
        subprocess.run(["tar", "-x", "-C", str(repo)], input=archive, check=True)
        # Tests set their own hub folder. Whatever ends up in this one came from a test that forgot to.
        env = {"HOME": str(home), "PATH": "/usr/bin:/bin", "PYTHONDONTWRITEBYTECODE": "1", "AGENT_HUB_STATE_DIR": str(state)}
        versions = subprocess.run([python, "-c", VERSIONS], env=env, capture_output=True, text=True)
        if versions.returncode != 0:
            return False, f"{python}: does not run\n{versions.stderr}"
        problems, output, result = [], "", []
        started = time.monotonic()
        for target in ("check", "demo"):
            proc = subprocess.run(
                [*prefix, "make", target, f"PYTHON={python}"],
                cwd=repo, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
            )
            output += proc.stdout
            if proc.returncode != 0:
                problems.append(f"make {target} failed")
        result = re.findall(r"^(?:Ran \d+ tests?|OK.*|FAILED.*)", output, re.M)
        if any(home.iterdir()):
            problems.append(f"left files in the home: {sorted(p.name for p in home.iterdir())}")
        if state.exists():
            problems.append("a test used the default hub")
        report = f"{versions.stdout.strip()}: {', '.join(result) or 'no tests ran'}, {time.monotonic() - started:.0f} s"
        if problems:
            report += "\n" + output[-6000:] + "\n" + "\n".join(f"PROBLEM: {p}" for p in problems)
        return not problems, report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--ref", default="HEAD", help="The commit to check (default: HEAD)")
    parser.add_argument("--python", action="append", help="A Python to check with; repeat it for several (default: this one)")
    args = parser.parse_args(argv)

    git = ["git", "-C", str(REPO_ROOT)]
    commit = subprocess.run([*git, "rev-parse", "--verify", f"{args.ref}^{{commit}}"], capture_output=True, text=True).stdout.strip()
    if not commit:
        parser.error(f"not a commit in {REPO_ROOT}: {args.ref}")
    pythons = []
    for name in args.python or [sys.executable]:
        found = shutil.which(name)
        if not found:
            parser.error(f"no such Python: {name}")
        pythons.append(os.path.abspath(found))

    blocked = can_block_network()
    print(f"Commit {commit} on {platform.system()} {platform.release()}, network {'blocked' if blocked else 'NOT blocked'}")
    if subprocess.run([*git, "status", "--porcelain"], capture_output=True, text=True).stdout:
        print("Uncommitted changes are not part of this check.")
    sys.stdout.flush()
    with ThreadPoolExecutor() as pool:
        results = list(pool.map(lambda python: check(python, commit, NO_NETWORK if blocked else []), pythons))
    for ok, report in results:
        print("passed " if ok else "FAILED ", report)
    return 0 if all(ok for ok, _ in results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
