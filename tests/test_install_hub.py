"""Installing, reinstalling, upgrading and rolling back the hub's runtime."""

from __future__ import annotations

import contextlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent


class InstallHubTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.repo = self.root / "repo"
        for name in ("agent_hub", "tools"):
            shutil.copytree(REPO_ROOT / name, self.repo / name, ignore=shutil.ignore_patterns("__pycache__"))
        self.home = self.root / "home"
        self.home.mkdir()
        self.lib = self.home / ".local/lib/agent-hub"
        self.bin = self.home / ".local/bin"
        self.env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": str(self.home),
            "PYTHONDONTWRITEBYTECODE": "1",
            "AGENT_HUB_STATE_DIR": str(self.root / "state"),
            "AGENT_HUB_DISABLE_AUTO_BACKUP": "1",
        }

    def install(self, *args: str, rc: int = 0) -> dict:
        proc = subprocess.run(
            [sys.executable, "-B", str(self.repo / "tools/install_hub.py"), "--home", str(self.home), "--json", *args],
            env=self.env, capture_output=True, text=True, timeout=60,
        )
        self.assertEqual(proc.returncode, rc, proc.stdout + proc.stderr)
        return json.loads(proc.stdout)

    def hub(self, *args: str) -> dict:
        proc = subprocess.run([str(self.bin / "agent-hub"), *args], env=self.env, capture_output=True, text=True, timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        return json.loads(proc.stdout)

    def set_version(self, version: str) -> None:
        init = self.repo / "agent_hub/__init__.py"
        lines = [f'__version__ = "{version}"' if ln.startswith("__version__") else ln for ln in init.read_text().splitlines()]
        init.write_text("\n".join(lines) + "\n", encoding="utf-8")

    def state(self) -> dict[str, object]:
        return {
            str(p.relative_to(self.home)): (p.lstat().st_ino, p.lstat().st_mode, os.readlink(p) if p.is_symlink() else p.read_bytes() if p.is_file() else None)
            for p in self.home.rglob("*")
        }

    def test_install_twice_then_upgrade_and_roll_back(self) -> None:
        self.set_version("1.0.0")
        self.install()
        self.assertEqual(self.state(), {})  # a preview is the default
        report = self.install("--apply")
        self.assertEqual(report["items"][-1]["name"], "current")  # switched last
        self.assertIn("not on PATH", report["notes"]["path"])
        self.hub("init")
        task = self.hub("task", "create", "--project", "demo", "--title", "t", "--actor", "claude")["data"]["task_id"]

        before = self.state()
        self.assertEqual(self.install("--apply")["counts"], {"new": 0, "update": 0, "unchanged": 4, "conflict": 0})
        self.assertEqual(self.state(), before)

        self.set_version("1.1.0")
        report = self.install("--apply")
        self.assertIn("switches from v1.0.0", report["items"][-1]["reason"])
        self.assertEqual((self.lib / "current").resolve().name, "v1.1.0")
        self.assertEqual(self.hub("task", "show", task)["data"]["title"], "t")

        # The documented way back.
        guide = (REPO_ROOT / "docs/agent-hub.md").read_text(encoding="utf-8")
        command = re.search(r"^ *(ln -sfn .*)$", guide, re.M).group(1).replace("v0.1.0", "v1.0.0")
        subprocess.run(["bash", "-c", command], env=self.env, check=True, timeout=30)
        self.assertEqual((self.lib / "current").resolve().name, "v1.0.0")
        self.assertEqual(self.hub("task", "show", task)["data"]["title"], "t")
        self.assertEqual({k: v for k, v in self.state().items() if "v1.0.0/" in k}, {k: v for k, v in before.items() if "v1.0.0/" in k})

    def test_same_version_with_other_content_stops(self) -> None:
        self.install("--apply")
        (self.repo / "agent_hub/extra.py").write_text("x = 1\n", encoding="utf-8")
        before = self.state()
        self.assertIn("different", self.install("--apply", rc=1)["items"][0]["reason"])
        self.assertEqual(self.state(), before)

        report = self.install("--apply", "--force")
        version_dir = (self.lib / "current").resolve()
        self.assertTrue((version_dir / "agent_hub/extra.py").is_file())
        kept = Path(f"{report['backup']}{version_dir}")
        self.assertTrue((kept / "agent_hub/cli.py").is_file())
        self.assertFalse((kept / "agent_hub/extra.py").exists())
        self.hub("init")

    def test_broken_package_is_never_installed(self) -> None:
        self.install("--apply")
        before = self.state()
        self.set_version("2.0.0")
        cli = self.repo / "agent_hub/cli.py"
        good = cli.read_text(encoding="utf-8")
        for text, reason in (("def main(:\n", "SyntaxError"), (good + "\ndel main\n", "ImportError"), (good + "\ndef main(a):\n    raise SystemExit(4)\n", "exit status 4")):
            cli.write_text(text, encoding="utf-8")
            for args in ([], ["--apply"], ["--apply", "--force"]):
                self.assertIn(reason, self.install(*args, rc=1)["error"])
                self.assertEqual(self.state(), before)

    def test_says_so_if_home_is_not_the_login_home(self) -> None:
        sys.path.insert(0, str(REPO_ROOT / "tools"))
        self.addCleanup(sys.path.remove, str(REPO_ROOT / "tools"))
        import install_hub

        for home, noted in ((self.root, True), (self.home, False)):
            out = io.StringIO()
            with (
                mock.patch.object(install_hub, "login_home", return_value=self.home),
                mock.patch.dict(os.environ, HOME=str(home)),
                contextlib.redirect_stdout(out),
            ):
                self.assertEqual(install_hub.main(["--json"]), 0)
            self.assertEqual("home" in json.loads(out.getvalue())["notes"], noted)

    def test_unusual_home_path(self) -> None:
        self.home = self.root / 'a "quoted" \\ höme'
        self.home.mkdir()
        self.lib, self.bin = self.home / ".local/lib/agent-hub", self.home / ".local/bin"
        self.install("--apply")
        self.hub("init")
        self.assertEqual(self.install("--apply")["counts"]["unchanged"], 4)

    def test_launcher_for_another_folder_is_updated(self) -> None:
        self.install("--apply")
        launcher = self.bin / "agent-hub"
        text = launcher.read_text(encoding="utf-8")
        launcher.write_text(text.replace(str(self.lib), "/old/place"), encoding="utf-8")
        report = self.install("--apply")
        self.assertEqual((report["items"][1]["status"], report["backup"]), ("update", None))
        self.assertEqual(launcher.read_text(encoding="utf-8"), text)

    def test_other_programs_and_folders_in_the_way(self) -> None:
        self.bin.mkdir(parents=True)
        self.lib.mkdir(parents=True)
        other = self.root / "other-tool"
        other.write_text("#!/bin/sh\n", encoding="utf-8")
        for path, make in (
            (self.bin / "agent-hub", lambda p: p.write_text("#!/bin/sh\n# from agent_hub.cli import main\n", encoding="utf-8")),
            (self.bin / "agent-hub-mcp", lambda p: p.symlink_to(other)),
            (self.lib / "current", lambda p: p.mkdir()),
            (self.lib / "current", lambda p: p.symlink_to(self.root)),
            (self.lib / "current", lambda p: p.symlink_to("manual")),
        ):
            with self.subTest(path=path.name):
                make(path)
                before = self.state()
                self.assertEqual(self.install("--apply", rc=1)["counts"]["conflict"], 1)
                self.assertEqual(self.state(), before)
                backup = self.install("--apply", "--force")["backup"]
                self.assertTrue(os.path.lexists(f"{backup}{path}"))
                self.hub("init")
                self.assertEqual(other.read_text(encoding="utf-8"), "#!/bin/sh\n")
                for name in (".local/lib/agent-hub", ".local/bin"):
                    shutil.rmtree(self.home / name)
                    (self.home / name).mkdir()


if __name__ == "__main__":
    unittest.main()
