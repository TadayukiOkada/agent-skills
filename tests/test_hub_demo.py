"""The demo for new users must work from a bare checkout, clean up, and match its documentation."""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
DEMO_DIR = REPO_ROOT / "examples" / "hub-demo"

spec = importlib.util.spec_from_file_location("hub_demo", DEMO_DIR / "demo.py")
hub_demo = importlib.util.module_from_spec(spec)
spec.loader.exec_module(hub_demo)


class HubDemoTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        for name in ("home", "tmp", "bin", "elsewhere"):
            (self.root / name).mkdir()
        # A new user: empty home, and neither `site` nor any agent CLI on PATH.
        self.env = {
            "HOME": str(self.root / "home"),
            "TMPDIR": str(self.root / "tmp"),
            "PATH": str(self.root / "bin"),
            "PYTHONDONTWRITEBYTECODE": "1",
        }

    def run_python(self, *args: str, cwd: Path | None = None, **env: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, "-B", *args], env={**self.env, **env}, cwd=cwd or self.root / "elsewhere",
            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60,
        )

    def test_runs_from_a_bare_checkout_as_documented_and_leaves_nothing(self) -> None:
        own_hub = self.root / "own-hub"  # The user's real hub settings must not leak into the demo.
        proc = self.run_python(str(DEMO_DIR / "demo.py"), AGENT_HUB_STATE_DIR=str(own_hub))
        self.assertEqual((proc.returncode, proc.stderr), (0, ""), proc.stdout)
        documented = re.search(r"```text\n(.*?)```", (DEMO_DIR / "README.md").read_text(encoding="utf-8"), re.S)
        self.assertEqual(proc.stdout, documented.group(1), "update the output in examples/hub-demo/README.md")
        left = [str(p.relative_to(self.root)) for p in self.root.rglob("*")]
        self.assertEqual(sorted(left), ["bin", "elsewhere", "home", "tmp"])

    def test_never_prints_lease_tokens_or_ids(self) -> None:
        state = self.root / "state"
        out = io.StringIO()
        with mock.patch.dict(os.environ, self.env, clear=True), contextlib.redirect_stdout(out):
            demo = hub_demo.Demo(state)
            demo.run()
        tokens = json.loads((state / "tokens.json").read_text(encoding="utf-8"))
        self.assertEqual(set(tokens), set(demo.ids.values()))
        for secret in [*tokens.values(), *tokens]:
            self.assertNotIn(secret, out.getvalue())

    def test_reports_a_step_that_misbehaves_without_the_token(self) -> None:
        # Two different resources never conflict, so step 3 succeeds although it must be refused.
        real_hub = hub_demo.Demo.hub

        def other_resource(demo, *args, **kwargs):
            args = ["resource:other" if a == hub_demo.SCOPE and "codex" in args else a for a in args]
            return real_hub(demo, *args, **kwargs)

        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, self.env, clear=True), mock.patch.object(hub_demo.Demo, "hub", other_resource):
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                self.assertEqual(hub_demo.main(), 1)
        self.assertIn("ended with exit 0, expected 11", err.getvalue())
        self.assertNotIn("passed", out.getvalue())
        self.assertNotIn("tok_", out.getvalue() + err.getvalue())

    def test_same_environment_refuses_paths_and_files_with_a_reason(self) -> None:
        hub = {"AGENT_HUB_STATE_DIR": str(self.root / "state"), "AGENT_HUB_DISABLE_AUTO_BACKUP": "1"}
        excerpt = self.root / "excerpt.txt"
        excerpt.write_text("x\n", encoding="utf-8")

        def run(*args: str) -> tuple[int, dict]:
            proc = self.run_python("-m", "agent_hub", *args, cwd=REPO_ROOT, **hub)
            return proc.returncode, json.loads(proc.stdout)

        self.assertEqual(run("init")[0], 0)
        task = run("task", "create", "--project", "demo", "--title", "t", "--actor", "claude")[1]["data"]["task_id"]
        for args in (
            ("task", "claim", task, "--agent", "claude", "--session", "s1", "--scope", f"path:{self.root}"),
            ("task", "claim", task, "--agent", "claude", "--session", "s1", "--scope", f"worktree:{self.root}"),
            ("artifact", "put", "--project", "demo", "--kind", "log_excerpt", "--file", str(excerpt),
             "--summary", "s", "--actor", "claude"),
        ):
            with self.subTest(op=args[:2], scope=args[-1]):
                code, out = run(*args)
                self.assertEqual((code, out["code"]), (15, "E_CONFIDENTIALITY_BLOCKED"))
                self.assertIn("checker unavailable", out["error"])
        self.assertEqual(run("lock", "list")[1]["data"], [])


if __name__ == "__main__":
    unittest.main()
