#!/usr/bin/env python3
"""Install a versioned, immutable copy of agent_hub and bin launchers.

Defaults to --dry-run. Never modifies running git checkouts or global agent configs.
"""

from __future__ import annotations

import argparse
import os
from pathlib import Path
import shutil
import sys

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))
from agent_hub import __version__  # noqa: E402
from agent_hub.security import login_home  # noqa: E402

CLI_WRAPPER = """#!/usr/bin/env python3
import sys
sys.path.insert(0, "{lib_current}")
from agent_hub.cli import main
raise SystemExit(main())
"""

MCP_WRAPPER = """#!/usr/bin/env python3
import sys
sys.path.insert(0, "{lib_current}")
from agent_hub.cli import main
raise SystemExit(main(["mcp-serve", *sys.argv[1:]]))
"""


def install_hub(
    *,
    home_dir: Path | None = None,
    apply: bool = False,
    force: bool = False,
) -> dict[str, object]:
    home = (home_dir or login_home()).resolve()
    src_pkg = REPO_ROOT / "agent_hub"
    if not src_pkg.is_dir():
        raise FileNotFoundError(f"missing package directory: {src_pkg}")

    lib_root = home / ".local" / "lib" / "agent-hub"
    version_dir = lib_root / f"v{__version__}"
    current_link = lib_root / "current"
    bin_dir = home / ".local" / "bin"
    cli_path = bin_dir / "agent-hub"
    mcp_path = bin_dir / "agent-hub-mcp"

    plan = {
        "apply": apply,
        "version": __version__,
        "source": str(src_pkg),
        "version_dir": str(version_dir),
        "current_link": str(current_link),
        "cli_launcher": str(cli_path),
        "mcp_launcher": str(mcp_path),
    }

    if not apply:
        print(f"WOULD INSTALL agent_hub v{__version__} -> {version_dir / 'agent_hub'}")
        print(f"WOULD LINK    {current_link} -> {version_dir}")
        print(f"WOULD WRITE   {cli_path} (0755)")
        print(f"WOULD WRITE   {mcp_path} (0755)")
        return plan

    lib_root.mkdir(mode=0o700, parents=True, exist_ok=True)
    bin_dir.mkdir(parents=True, exist_ok=True)

    target_pkg = version_dir / "agent_hub"
    if version_dir.exists():
        if not force:
            raise FileExistsError(f"version directory already exists (pass --force): {version_dir}")
        shutil.rmtree(version_dir)
    version_dir.mkdir(mode=0o755, parents=True)
    shutil.copytree(
        src_pkg,
        target_pkg,
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo"),
    )

    tmp_link = lib_root / ".current.tmp"
    if tmp_link.exists() or tmp_link.is_symlink():
        tmp_link.unlink()
    tmp_link.symlink_to(version_dir)
    os.replace(tmp_link, current_link)

    for dest, template in ((cli_path, CLI_WRAPPER), (mcp_path, MCP_WRAPPER)):
        tmp = bin_dir / f".{dest.name}.tmp"
        tmp.write_text(template.format(lib_current=str(current_link)), encoding="utf-8")
        os.chmod(tmp, 0o755)
        os.replace(tmp, dest)

    print(f"INSTALLED agent_hub v{__version__} -> {target_pkg}")
    print(f"LINKED    {current_link} -> {version_dir}")
    print(f"WROTE     {cli_path}")
    print(f"WROTE     {mcp_path}")
    return plan


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--home", type=Path, help="Override target home directory (testing)")
    parser.add_argument("--apply", action="store_true", help="Perform installation (default is dry-run)")
    parser.add_argument("--force", action="store_true", help="Replace existing version directory")
    args = parser.parse_args(argv)
    install_hub(home_dir=args.home, apply=args.apply, force=args.force)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
