"""Tests for the host-wide rules files (build-rules / install-rules)."""

import importlib.util
import io
import os
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("skills_cli", REPO_ROOT / "tools" / "skills_cli.py")
cli = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cli)


def remove(path: Path) -> None:
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path)
    else:
        path.unlink()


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

    def copies_of(self, path):
        return [Path(f"{backup}{path}") for backup in sorted((self.home / cli.BACKUPS_REL).iterdir())]

    def home_state(self):
        return {str(p): os.readlink(p) if p.is_symlink() else p.read_bytes() if p.is_file() else None
                for p in self.home.rglob("*")}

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
        self.assertEqual(self.install(["claude"], dry_run=True), 1)
        self.assertEqual(self.install(["claude"], force=True), 0)
        self.assertEqual(cli.rules_state(dest), "managed")
        self.assertEqual([c.read_text(encoding="utf-8") for c in self.copies_of(dest)], ["# hand written\n"])
        self.assertEqual([p.name for p in dest.parent.iterdir()], ["CLAUDE.md"])

        dest.write_text(dest.read_text(encoding="utf-8") + "\nedited by hand\n", encoding="utf-8")
        self.assertEqual(cli.rules_state(dest), "edited")
        self.assertEqual(self.install(["claude"]), 1)
        self.assertIn("edited by hand", dest.read_text(encoding="utf-8"))

    def test_default_covers_only_agents_with_a_folder(self):
        with self.assertRaisesRegex(ValueError, "--agents"):
            self.install(None)
        (self.home / ".codex").mkdir()
        self.assertEqual(self.install(None), 0)
        self.assertTrue((self.home / ".codex/AGENTS.md").is_file())
        self.assertEqual(sorted(p.name for p in self.home.iterdir()), [".codex", ".local"])

    def test_one_conflict_stops_every_agent(self):
        profile = self.home / ".local/share/agy-profiles/secondary/.gemini/config/AGENTS.md"
        elsewhere = Path(self.tmp.name) / "elsewhere.md"
        elsewhere.write_text("mine", encoding="utf-8")

        def write(path):
            path.write_text("mine", encoding="utf-8")

        for name, path, make in (
            ("own file", self.home / ".pi/agent/AGENTS.md", write),
            ("own link", self.home / ".pi/agent/AGENTS.md", lambda p: p.symlink_to(elsewhere)),
            ("broken link", self.home / ".pi/agent/AGENTS.md", lambda p: p.symlink_to(elsewhere.with_name("gone"))),
            ("folder", self.home / ".pi/agent/AGENTS.md", lambda p: p.mkdir()),
            ("profile file", profile, write),
            ("profile link to something else", profile, lambda p: p.symlink_to(elsewhere)),
        ):
            with self.subTest(case=name):
                path.parent.mkdir(parents=True, exist_ok=True)
                make(path)
                before = self.home_state()
                for dry_run in (True, False):
                    self.assertEqual(self.install(list(cli.SUPPORTED_AGENTS), dry_run=dry_run), 1)
                    self.assertEqual(self.home_state(), before)
                remove(path)

        # --force keeps copies: of a folder,
        folder = self.home / ".pi/agent/AGENTS.md"
        folder.mkdir()
        (folder / "notes.txt").write_text("mine", encoding="utf-8")
        self.assertEqual(self.install(["pi"], force=True), 0)
        self.assertEqual([(p / "notes.txt").read_text(encoding="utf-8") for p in self.copies_of(folder)], ["mine"])
        shutil.rmtree(self.home / cli.BACKUPS_REL)

        # of a link, even to a file that cannot be read,
        secret = self.home / "secret"
        secret.write_text("x", encoding="utf-8")
        secret.chmod(0)
        shutil.rmtree(folder) if folder.is_dir() else folder.unlink()
        folder.symlink_to(secret)
        self.assertEqual(self.install(["pi"]), 1)
        self.assertEqual(self.install(["pi"], force=True), 0)
        self.assertEqual([os.readlink(p) for p in self.copies_of(folder)], [str(secret)])
        shutil.rmtree(self.home / cli.BACKUPS_REL)

        # and of a profile's own file.
        write(profile)
        self.assertEqual(self.install(["agy"], force=True), 0)
        self.assertEqual(profile.resolve(), (self.home / ".gemini/config/AGENTS.md").resolve())
        self.assertEqual([p.read_text(encoding="utf-8") for p in self.copies_of(profile)], ["mine"])

    def test_agents_never_share_a_rules_file_through_links(self):
        # With equal content the link would look fine, until a claude-only rule arrives through it.
        self.assertEqual(self.install(["claude"]), 0)
        codex = self.home / ".codex/AGENTS.md"
        codex.parent.mkdir()
        codex.symlink_to(self.home / ".claude/CLAUDE.md")
        with mock.patch.object(cli, "render_rules", return_value=(self.home / ".claude/CLAUDE.md").read_text(encoding="utf-8")):
            self.assertEqual(self.install(["claude", "codex"]), 1)
            self.assertEqual(self.install(["claude", "codex"], force=True), 0)
        self.assertFalse(codex.is_symlink())

        # A profile whose folder is codex's folder would replace codex's rules by a link to agy's.
        profile = self.home / ".local/share/agy-profiles/primary/.gemini/config"
        profile.symlink_to(codex.parent)
        before = self.home_state()
        for force in (False, True):
            self.assertEqual(self.install(["codex", "agy"], force=force), 1)
            self.assertEqual(self.home_state(), before)

    def test_force_replaces_a_broken_link_and_never_overwrites_a_copy(self):
        dest = self.home / ".claude/CLAUDE.md"
        dest.parent.mkdir()
        dest.symlink_to(dest.with_name("gone"))
        self.assertEqual(self.install(["claude"], force=True), 0)
        self.assertEqual(cli.rules_state(dest), "managed")
        shutil.rmtree(self.home / cli.BACKUPS_REL)
        with mock.patch("time.strftime", return_value="NOW"):
            for text in ("first", "second"):
                dest.write_text(text, encoding="utf-8")
                self.assertEqual(self.install(["claude"], force=True), 0)
        self.assertEqual([p.read_text(encoding="utf-8") for p in self.copies_of(dest)], ["first", "second"])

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
