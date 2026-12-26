"""Tests for tools/skills_cli.py."""

import importlib.util
from pathlib import Path
import tempfile
import unittest


REPO_ROOT = Path(__file__).resolve().parent.parent
CLI_PATH = REPO_ROOT / "tools" / "skills_cli.py"

spec = importlib.util.spec_from_file_location("skills_cli", CLI_PATH)
skills_cli = importlib.util.module_from_spec(spec)
spec.loader.exec_module(skills_cli)


class SkillsCliTests(unittest.TestCase):
    def test_build_and_validate_external_agents(self):
        with tempfile.TemporaryDirectory() as tmp:
            dist = Path(tmp) / "dist"
            built = skills_cli.build_skills(REPO_ROOT, dist, skill_filter=["external-agents"])
            self.assertEqual(len(built), 3)

            delegate_bytes = []
            for agent in ("claude", "codex", "agy"):
                skill_dir = dist / agent / "external-agents"
                skill_md = (skill_dir / "SKILL.md").read_text(encoding="utf-8")
                self.assertNotIn("{{", skill_md)
                self.assertIn("## Model Tiers and Worker Choice", skill_md)
                self.assertTrue((skill_dir / "references" / "protocol.md").is_file())
                self.assertTrue((skill_dir / "references" / "host.example.md").is_file())
                delegate_path = skill_dir / "scripts" / "delegate.py"
                self.assertTrue(delegate_path.is_file())
                delegate_bytes.append(delegate_path.read_bytes())

            self.assertEqual(delegate_bytes[0], delegate_bytes[1])
            self.assertEqual(delegate_bytes[1], delegate_bytes[2])
            self.assertEqual(skills_cli.validate_dist(dist), 3)

    def test_build_shared_skill(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            shared_dir = root / "skills" / "demo-shared"
            (shared_dir / "scripts").mkdir(parents=True)
            (shared_dir / "skill.json").write_text(
                '{"name": "demo-shared", "kind": "shared", "targets": ["claude", "agy"]}\n',
                encoding="utf-8",
            )
            (shared_dir / "SKILL.md").write_text(
                "---\nname: demo-shared\ndescription: Shared demo skill.\n---\n\n# Demo\n",
                encoding="utf-8",
            )
            (shared_dir / "scripts" / "helper.sh").write_text("#!/bin/sh\necho ok\n", encoding="utf-8")

            dist = Path(tmp) / "dist"
            skills_cli.build_skills(root, dist)
            self.assertEqual(skills_cli.validate_dist(dist), 2)
            for agent in ("claude", "agy"):
                target = dist / agent / "demo-shared"
                self.assertFalse((target / "skill.json").exists())
                self.assertTrue((target / "scripts" / "helper.sh").is_file())
            self.assertFalse((dist / "codex" / "demo-shared").exists())

    def test_install_copy_dry_run_force_and_overlays(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            dist = base / "dist"
            home = base / "home"
            overlay = base / "overlay"
            (overlay / "external-agents").mkdir(parents=True)
            host_md = overlay / "external-agents" / "host.md"
            host_md.write_text("# Private host notes\n", encoding="utf-8")

            # Existing agy profiles
            for acct in ("primary", "secondary"):
                (home / ".local" / "share" / "agy-profiles" / acct / ".gemini").mkdir(parents=True)

            # Create an unmanaged directory under claude skills
            unmanaged = home / ".claude" / "skills" / "external-agents"
            unmanaged.mkdir(parents=True)
            (unmanaged / "custom.txt").write_text("keep me", encoding="utf-8")

            # Dry run reports unmanaged path cleanly
            rc = skills_cli.install_skills(
                REPO_ROOT, dist, home, overlay, mode="copy", dry_run=True
            )
            self.assertEqual(rc, 0)
            self.assertTrue((unmanaged / "custom.txt").is_file())
            self.assertFalse((home / ".codex" / "skills" / "external-agents").exists())

            # Real install without --force refuses unmanaged path and leaves it intact
            rc = skills_cli.install_skills(
                REPO_ROOT, dist, home, overlay, mode="copy", force=False, dry_run=False
            )
            self.assertEqual(rc, 1)
            self.assertTrue((unmanaged / "custom.txt").is_file())

            # Install with --force replaces unmanaged dir and links overlay + profiles
            rc = skills_cli.install_skills(
                REPO_ROOT, dist, home, overlay, mode="copy", force=True, dry_run=False
            )
            self.assertEqual(rc, 0)
            self.assertFalse((unmanaged / "custom.txt").exists())
            self.assertTrue((unmanaged / ".managed-by-agent-skills").is_file())

            for dest in (
                home / ".claude" / "skills" / "external-agents",
                home / ".codex" / "skills" / "external-agents",
                home / ".gemini" / "config" / "skills" / "external-agents",
            ):
                link = dest / "references" / "host.md"
                self.assertTrue(link.is_symlink())
                self.assertEqual(link.resolve(), host_md.resolve())

            for acct in ("primary", "secondary"):
                p_link = home / ".local" / "share" / "agy-profiles" / acct / ".gemini" / "config" / "skills" / "external-agents"
                self.assertTrue(p_link.is_symlink())
                self.assertEqual(
                    p_link.resolve(),
                    (home / ".gemini" / "config" / "skills" / "external-agents").resolve(),
                )

            # Re-install without --force succeeds because .managed-by-agent-skills is present
            rc = skills_cli.install_skills(
                REPO_ROOT, dist, home, overlay, mode="copy", force=False, dry_run=False
            )
            self.assertEqual(rc, 0)

    def test_install_symlink_mode(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            dist = base / "dist"
            home = base / "home"
            overlay = base / "overlay"
            rc = skills_cli.install_skills(
                REPO_ROOT, dist, home, overlay, mode="symlink"
            )
            self.assertEqual(rc, 0)
            codex_dest = home / ".codex" / "skills" / "external-agents"
            self.assertTrue(codex_dest.is_symlink())
            self.assertEqual(codex_dest.resolve(), (dist / "codex" / "external-agents").resolve())
            pi_hub = home / ".pi" / "agent" / "skills" / "hub-coord"
            self.assertTrue(pi_hub.is_symlink())
            self.assertEqual(pi_hub.resolve(), (dist / "pi" / "hub-coord").resolve())


if __name__ == "__main__":
    unittest.main()
