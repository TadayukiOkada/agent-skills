"""Tests for the host-wide rules files (build-rules / install-rules)."""

import importlib.util
import io
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
import tempfile
import unittest

REPO_ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("skills_cli", REPO_ROOT / "tools" / "skills_cli.py")
cli = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cli)


class RulesTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.home = root / "home"
        self.overlay = root / "overlay"
        (self.overlay / "rules").mkdir(parents=True)
        (self.overlay / "rules" / "common.md").write_text("## Site\n\nsite common\n", encoding="utf-8")
        (self.overlay / "rules" / "claude.md").write_text("## Site claude\n\nsite claude only\n", encoding="utf-8")
        for acct in ("primary", "secondary"):
            (self.home / ".local/share/agy-profiles" / acct / ".gemini").mkdir(parents=True)

    def tearDown(self):
        self.tmp.cleanup()

    def install(self, agents, force=False, dry_run=False):
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            return cli.install_rules(REPO_ROOT, self.home, self.overlay, agents, force, dry_run)

    def test_layers_and_order(self):
        text = cli.render_rules(REPO_ROOT, self.overlay, "claude")
        self.assertTrue(text.startswith(cli.RULES_MARKER_PREFIX))
        general = text.index("## External agents as subagents")
        self.assertLess(text.index("## Site capabilities"), general)
        self.assertLess(general, text.index("site common"))
        self.assertLess(text.index("site common"), text.index("site claude only"))
        self.assertNotIn("site claude only", cli.render_rules(REPO_ROOT, self.overlay, "codex"))
        self.assertIn("## Project instructions", cli.render_rules(REPO_ROOT, self.overlay, "codex"))
        self.assertNotIn("\n\n\n", text)

    def test_every_agent_renders_worker_and_capability_rules(self):
        for agent in cli.SUPPORTED_AGENTS:
            text = cli.render_rules(REPO_ROOT, self.overlay, agent)
            self.assertIn("## When another agent started you", text, agent)
            self.assertIn("site confidential check", text, agent)
            self.assertLess(len(text.encode()), cli.RULES_MAX_BYTES)

    def test_install_writes_links_and_is_idempotent(self):
        self.assertEqual(self.install(list(cli.SUPPORTED_AGENTS)), 0)
        for agent, rel in cli.RULES_INSTALL_REL.items():
            self.assertEqual(cli.rules_state(self.home / rel), "managed", agent)
        for acct in ("primary", "secondary"):
            link = self.home / ".local/share/agy-profiles" / acct / ".gemini/config/AGENTS.md"
            self.assertTrue(link.is_symlink())
            self.assertEqual(link.resolve(), (self.home / ".gemini/config/AGENTS.md").resolve())
        before = (self.home / ".claude/CLAUDE.md").stat().st_mtime_ns
        self.assertEqual(self.install(["claude"]), 0)
        self.assertEqual((self.home / ".claude/CLAUDE.md").stat().st_mtime_ns, before)

    def test_refuses_unmanaged_and_edited_files_unless_forced(self):
        dest = self.home / ".claude/CLAUDE.md"
        dest.parent.mkdir(parents=True)
        dest.write_text("# hand written\n", encoding="utf-8")
        self.assertEqual(self.install(["claude"]), 1)
        self.assertEqual(dest.read_text(encoding="utf-8"), "# hand written\n")
        self.assertEqual(self.install(["claude"], dry_run=True), 0)
        self.assertEqual(self.install(["claude"], force=True), 0)
        self.assertEqual(cli.rules_state(dest), "managed")
        copies = list(dest.parent.glob("CLAUDE.md.before-agent-skills-*"))
        self.assertEqual([c.read_text(encoding="utf-8") for c in copies], ["# hand written\n"])

        dest.write_text(dest.read_text(encoding="utf-8") + "\nedited by hand\n", encoding="utf-8")
        self.assertEqual(cli.rules_state(dest), "edited")
        self.assertEqual(self.install(["claude"]), 1)
        self.assertIn("edited by hand", dest.read_text(encoding="utf-8"))

    def test_refuses_private_literals_for_cloud_agents(self):
        (self.overlay / "private-literals.txt").write_text("# comment\nsecrethost\n", encoding="utf-8")
        (self.overlay / "rules" / "common.md").write_text("## Site\n\nuse SecretHost for builds\n", encoding="utf-8")
        self.assertEqual(self.install(["codex"]), 1)
        self.assertFalse((self.home / ".codex/AGENTS.md").exists())
        self.assertEqual(self.install(["pi"]), 1)
        self.assertFalse((self.home / ".pi/agent/AGENTS.md").exists())
        (self.overlay / "rules" / "common.md").write_text("## Site\n\nsite common\n", encoding="utf-8")
        (self.overlay / "rules" / "claude.md").write_text("## Site claude\n\nuse secrethost\n", encoding="utf-8")
        self.assertEqual(self.install(["codex", "pi", "claude"]), 0)
        self.assertIn("Local-worker hub confidentiality", (self.home / ".pi/agent/AGENTS.md").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
