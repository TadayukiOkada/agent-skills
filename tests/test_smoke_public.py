"""tools/smoke_public.py checks the committed files, in isolation, and reports what goes wrong."""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

SCRIPT = Path(__file__).resolve().parent.parent / "tools" / "smoke_public.py"
MAKEFILE = """
check:
	@test ! -e .git && test -z "$$(ls -A "$$HOME")" && test -z "$$SECRET" && test ! -e uncommitted
	@{extra}
	@echo "Ran 1 test in 0s"; echo OK
demo:
	@true
"""


class SmokePublicTests(unittest.TestCase):
    def run_smoke(self, extra: str) -> subprocess.CompletedProcess:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            (repo / "tools").mkdir(parents=True)
            shutil.copy2(SCRIPT, repo / "tools")
            (repo / "Makefile").write_text(MAKEFILE.format(extra=extra), encoding="utf-8")
            env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
            git = ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=test@example.invalid"]
            for args in (["init", "-q"], ["add", "."], ["commit", "-q", "-m", "c"]):
                subprocess.run([*git, *args], check=True, capture_output=True, env=env)
            (repo / "uncommitted").write_text("x", encoding="utf-8")
            return subprocess.run(
                [sys.executable, "-B", str(repo / "tools/smoke_public.py")],
                env={**env, "SECRET": "x"}, capture_output=True, text=True, timeout=60,
            )

    def test_passes_in_isolation(self) -> None:
        proc = self.run_smoke("true")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("Ran 1 test, OK", proc.stdout)
        self.assertIn("Uncommitted changes are not part of this check.", proc.stdout)

    def test_reports_failures_and_leaks(self) -> None:
        for extra, problem in (
            ("echo the reason; false", "make check failed"),
            ("touch $$HOME/left-behind", "left-behind"),
            ("mkdir $$AGENT_HUB_STATE_DIR", "default hub"),
        ):
            with self.subTest(problem=problem):
                proc = self.run_smoke(extra)
                self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
                self.assertIn(problem, proc.stdout)


if __name__ == "__main__":
    unittest.main()
