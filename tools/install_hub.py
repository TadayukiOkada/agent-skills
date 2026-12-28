#!/usr/bin/env python3
"""Install a versioned, immutable copy of agent_hub and bin launchers.

Defaults to a preview. Never touches the hub's data, git checkouts or agent configurations. The
version that `current` points to is switched last, after the new one has been copied and tried.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(REPO_ROOT), str(REPO_ROOT / "tools")]
sys.dont_write_bytecode = True  # a preview changes nothing, not even this checkout
from agent_hub import __version__  # noqa: E402
from agent_hub.security import login_home  # noqa: E402
from install_common import (  # noqa: E402
    BACKUPS_REL,
    UNCHANGED,
    UPDATE,
    Item,
    finish_plan,
    is_folder,
    link_target,
    location,
    replace_path,
    tree_entries,
)

CLI_WRAPPER = """#!/usr/bin/env python3
import sys
sys.path.insert(0, {lib_current})
from agent_hub.cli import main
raise SystemExit(main())
"""

MCP_WRAPPER = """#!/usr/bin/env python3
import sys
sys.path.insert(0, {lib_current})
from agent_hub.cli import main
raise SystemExit(main(["mcp-serve", *sys.argv[1:]]))
"""


def try_package(folder: Path) -> None:
    """Start the copied package on its own, so that a broken one is never switched to."""
    code = (
        "import sys; sys.path.insert(0, sys.argv.pop()); import agent_hub, agent_hub.mcp_stdio; "
        "from agent_hub.cli import main; print(agent_hub.__version__, flush=True); main(['--help'])"
    )
    proc = subprocess.run([sys.executable, "-I", "-B", "-c", code, str(folder)], capture_output=True, text=True, timeout=60)
    version = proc.stdout.partition("\n")[0]
    if proc.returncode != 0 or version != __version__:
        reason = (proc.stderr.strip().splitlines() or [f"exit status {proc.returncode}, version {version!r}"])[-1]
        raise ValueError(f"the agent_hub package does not work: {reason}")


def plan_runtime(staged: Path, version_dir: Path, force: bool) -> Item:
    item = Item("hub", f"agent_hub {__version__}", "runtime", version_dir)
    if is_folder(version_dir) and tree_entries(version_dir) == tree_entries(staged):
        item.status = UNCHANGED
    elif os.path.lexists(version_dir):
        item.blocked_by(f"holds a different agent_hub {__version__}, which running sessions may be using", force)
    item.apply = lambda: replace_path(version_dir, lambda new: shutil.copytree(staged, new))
    return item


def plan_launcher(path: Path, template: str, current: Path, force: bool) -> Item:
    item = Item("hub", path.name, "launcher", path)
    text = template.format(lib_current=json.dumps(str(current), ensure_ascii=False))
    # If a template ever changes, keep accepting the launchers that earlier versions wrote.
    before, after = template.split("{lib_current}")
    ours = re.compile(re.escape(before) + r'"[^\n]*"' + re.escape(after))

    def write(new: Path) -> None:
        new.write_text(text, encoding="utf-8")
        new.chmod(0o755)

    if path.is_file() and not path.is_symlink():
        present = path.read_text(encoding="utf-8", errors="replace")
        if present == text and os.access(path, os.X_OK):
            item.status = UNCHANGED
        elif ours.fullmatch(present):
            item.status = UPDATE
        else:
            item.blocked_by("is not a launcher of agent-hub", force)
    elif os.path.lexists(path):
        item.blocked_by("is not a launcher of agent-hub", force)
    item.apply = lambda: replace_path(path, write)
    return item


def plan_current(link: Path, version_dir: Path, force: bool) -> Item:
    item = Item("hub", "current", "link", link)
    if link.is_symlink():
        target = link_target(link)
        if target == location(version_dir):
            item.status = UNCHANGED
        elif target.parent == location(version_dir).parent and re.match(r"v\d", target.name):
            item.status, item.reason = UPDATE, f"switches from {target.name}, which is kept, to {version_dir.name}"
        else:
            item.blocked_by(f"links to {target}", force)
    elif link.exists():
        item.blocked_by("is not a link", force)
    item.apply = lambda: replace_path(link, lambda new: new.symlink_to(version_dir))
    return item


def install_hub(*, home_dir: Path | None = None, apply: bool = False, force: bool = False, as_json: bool = False) -> int:
    home = (home_dir or login_home()).resolve()
    lib_root = home / ".local" / "lib" / "agent-hub"
    bin_dir = home / ".local" / "bin"
    version_dir = lib_root / f"v{__version__}"
    current = lib_root / "current"
    notes = {}
    if home_dir is None and Path.home().resolve() != home:
        notes["home"] = f"This is the home of your login user; HOME is {Path.home()}. Choose another one with --home."
    if str(bin_dir) not in os.environ.get("PATH", "").split(os.pathsep):
        notes["path"] = f"{bin_dir} is not on PATH; add it, or start agent-hub by its full path."
    with tempfile.TemporaryDirectory(prefix="agent-hub-") as tmp:
        staged = Path(tmp) / version_dir.name
        shutil.copytree(REPO_ROOT / "agent_hub", staged / "agent_hub", ignore=shutil.ignore_patterns("__pycache__", "*.py[co]"))
        try_package(staged)
        items = [
            plan_runtime(staged, version_dir, force),
            plan_launcher(bin_dir / "agent-hub", CLI_WRAPPER, current, force),
            plan_launcher(bin_dir / "agent-hub-mcp", MCP_WRAPPER, current, force),
            plan_current(current, version_dir, force),  # last: from here on, the new version is in use
        ]
        return finish_plan(items, home_dir=home, dry_run=not apply, as_json=as_json, notes=notes)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, epilog="Exit status: 0 installed or installable, 1 a conflict or a failed write, 2 invalid arguments."
    )
    parser.add_argument("--home", type=Path, help="Override target home directory (testing)")
    parser.add_argument("--apply", action="store_true", help="Install (default: show what would happen and change nothing)")
    parser.add_argument("--force", action="store_true", help=f"Replace what would be a conflict, after copying it to ~/{BACKUPS_REL}")
    parser.add_argument("--json", dest="as_json", action="store_true", help="Report as JSON")
    args = parser.parse_args(argv)
    try:
        return install_hub(home_dir=args.home, apply=args.apply, force=args.force, as_json=args.as_json)
    except (OSError, ValueError) as err:
        if args.as_json:
            print(json.dumps({"ok": False, "error": str(err)}, ensure_ascii=False))
        else:
            print(f"error: {err}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
