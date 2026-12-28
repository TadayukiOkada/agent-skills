"""Exercise registered sources with a fresh home and local fixtures only."""

from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import skills_cli as cli
from install_common import describe
from skill_sources import REGISTRY, STATE


def plain(root, name):
    folder = root / "skills" / name
    folder.mkdir(parents=True)
    (folder / "SKILL.md").write_text(f"---\nname: {name}\ndescription: Example\n---\n\n# Local only\n")
    return folder


class LocalSources(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.home = self.base / "home"
        self.registry = self.home / REGISTRY
        self.registry.parent.mkdir(parents=True)
        self.one = self.home / "first"
        self.two = self.base / "second"
        self.plain = plain(self.one, "sample")
        self.shared = plain(self.two, "another")
        (self.shared / "skill.json").write_text(json.dumps({
            "name": "another", "kind": "shared", "targets": ["agy", "pi"],
        }))
        self.sources = [
            {"id": "first", "root": "~/first", "agents": ["codex", "claude"],
             "targets": {"sample": ["codex"]}},
            {"id": "second", "root": str(self.two), "agents": ["agy"], "mode": "symlink"},
        ]
        self.save()
        for agent in cli.AGENT_INSTALL_REL.values():
            (self.home / agent.parent).mkdir(parents=True)
        self.dest = self.home / ".codex/skills/sample"
        self.link = self.home / ".gemini/config/skills/another"

    def save(self):
        self.registry.write_text(json.dumps({"version": 1, "sources": self.sources}))

    def invoke(self, *args, rc=0):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            result = cli.main(list(args))
        self.assertEqual(result, rc, out.getvalue() + err.getvalue())
        return out.getvalue() if result == 0 else err.getvalue() + out.getvalue()

    def install(self, *options, source=None, rc=0):
        selection = ["--source", source, "install"] if source else ["install", "--all-sources"]
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            result = cli.main([*selection, "--json", "--home", str(self.home), *options])
        self.assertEqual(result, rc, out.getvalue() + err.getvalue())
        return json.loads(out.getvalue())

    def test_combined_plan_and_repeat(self):
        for profile in ("primary", "secondary"):
            (self.home / ".local/share/agy-profiles" / profile / ".gemini").mkdir(parents=True)
        before = describe(self.home, caches=True)
        preview = self.install("--dry-run")
        self.assertEqual(describe(self.home, caches=True), before)
        self.assertEqual(preview["written"], 0)
        external = [(i["source"], i["agent"], i["kind"]) for i in preview["items"] if i["source"] != "builtin"]
        self.assertEqual(external, [("first", "codex", "skill"), ("second", "agy", "skill"),
                                    ("second", "agy", "profile-link"), ("second", "agy", "profile-link")])
        self.assertEqual(self.install()["written"], len(preview["items"]))
        self.assertEqual(self.install()["written"], 0)
        self.assertTrue(self.dest.is_dir() and not self.dest.is_symlink())
        self.assertTrue(self.link.is_symlink())
        self.assertTrue(self.link.resolve().is_relative_to(self.home / STATE / "second/linked"))
        self.assertEqual(self.link.stat().st_mode & 0o777, 0o700)
        self.assertEqual(cli.marker(self.dest)["source"]["id"], "first")
        self.assertFalse((self.two / "dist").exists())

    def test_commands_use_selected_home_and_standard_build_ignores_registry(self):
        home = str(self.home)
        self.assertIn("first\tsample", self.invoke("list", "--all-sources", "--home", home))
        self.assertIn("VALIDATED 1 ", self.invoke("--source", "first", "validate", "--home", home))
        self.assertNotIn("sample", self.invoke("list"))
        built = self.base / "built"
        with patch.dict(os.environ, HOME=home):
            self.invoke("build", "--dist", str(built))
            old = describe(built)
            self.registry.write_text("{")
            self.invoke("build", "--dist", str(built))
            self.assertEqual(describe(built), old)
            self.invoke("validate", "--dist", str(built))
            self.invoke("install", "--agents", "pi", "--dry-run")
            self.invoke("list", "--all-sources", rc=2)

    def test_make_entry_points(self):
        env = dict(os.environ, HOME=str(self.home))
        def run(target):
            return subprocess.check_output(["make", target, f"PYTHON={sys.executable}", "SKILLS=sample"],
                                           env=env, cwd=ROOT, text=True)
        self.assertIn("first\tsample", run("list"))
        self.assertIn("Preview: 1 new", run("plan"))
        self.assertFalse(self.dest.exists())
        self.assertIn("Done: 1 new", run("install-all"))
        self.assertIn("1 unchanged", run("install-all"))

    def test_filter_and_target_policy(self):
        self.install("--skills", "sample", "--agents", "claude", rc=2)
        self.install("--agents", "pi", source="second", rc=2)
        self.install(source="unknown", rc=2)
        self.assertEqual(self.install("--skills", "sample")["written"], 1)
        self.assertFalse(self.link.exists())
        self.assertFalse((self.home / ".codex/skills/hub-coord").exists())

    def test_bad_registry_and_overlaps(self):
        for fields in ({"id": "builtin"}, {"id": "second"}, {"agents": ["other"]}, {"agents": []},
                       {"agents": ["pi", "pi"]}, {"root": "https://example.invalid"},
                       {"root": str(ROOT)}, {"root": str(ROOT.parent)}, {"root": str(self.two)},
                       {"root": str(self.home / ".codex")}, {"targets": {"sample": ["pi"]}},
                       {"targets": {"missing": ["claude"]}}, {"command": "ignored"}):
            with self.subTest(fields=fields):
                orig = self.sources[0]
                self.sources[0] = {**orig, **fields}
                self.save()
                self.install(rc=2)
                self.sources[0] = orig
        for data in ('{"version":2,"sources":[]}', '{"version":1,"version":1,"sources":[]}', '[]'):
            self.registry.write_text(data)
            self.install(rc=2)
        self.assertFalse(self.dest.exists())

    def test_filename_and_owner_collisions_stop_all_writes(self):
        for root, name in ((self.two, "sample"), (self.one, "hub-coord")):
            folder = plain(root, name)
            result = self.install("--force", rc=1)
            self.assertIn(name, result["error"])
            self.assertFalse(self.dest.exists())
            shutil.rmtree(folder)
        self.install(source="first")
        original = describe(self.dest)
        self.sources[0]["id"] = "renamed"
        self.save()
        self.install("--force", "--adopt", rc=1)
        self.assertFalse(self.link.exists())
        self.sources[0]["id"] = "first"
        moved = self.base / "moved"
        shutil.copytree(self.one, moved)
        self.sources[0]["root"] = str(moved)
        self.save()
        self.install("--force", source="first", rc=1)
        self.assertEqual(describe(self.dest), original)

    def test_regular_installer_respects_external_owner(self):
        self.install(source="first")
        (self.plain / "skill.json").write_text(json.dumps({
            "name": "sample", "kind": "shared", "targets": ["codex"],
        }))
        self.invoke("--repo-root", str(self.one), "install", "--home", str(self.home), "--force", rc=1)
        self.assertEqual(cli.marker(self.dest)["source"]["id"], "first")

    def test_legacy_copy_and_link_adoption(self):
        for mode in ("copy", "symlink"):
            with self.subTest(mode=mode):
                self.invoke("--repo-root", str(self.two), "install", "--home", str(self.home),
                            "--agents", "agy", "--mode", mode)
                self.install("--force", source="second", rc=1)
                original = (self.link / "SKILL.md").read_bytes()
                (self.link / "SKILL.md").write_text("local edits")
                self.install("--force", "--adopt", source="second", rc=1)
                (self.link / "SKILL.md").write_bytes(original)
                self.assertEqual(self.install("--adopt", source="second")["written"], 1)
                self.assertEqual(self.install(source="second")["written"], 0)
                self.link.unlink()

    def test_external_edits_and_snapshot_updates(self):
        self.install(source="second")
        old = self.link.resolve()
        (old / "notes").write_text("mine")
        (self.shared / "SKILL.md").write_text((self.shared / "SKILL.md").read_text() + "update")
        self.install(rc=1)
        self.assertFalse(self.dest.exists())
        report = self.install("--force", source="second")
        self.assertEqual(Path(f"{report['backup']}{old}/notes").read_text(), "mine")
        self.assertNotEqual(self.link.resolve(), old)
        self.assertIn("update", (self.link / "SKILL.md").read_text())

    def test_no_dist_or_unsafe_entries(self):
        self.install("--dist", str(self.base / "public"), rc=2)
        self.install("--no-build", rc=2)
        self.invoke("--source", "first", "build", rc=2)
        self.invoke("--source", "first", "install-rules", rc=2)
        extra = self.plain / "extra"
        for make in (lambda: extra.symlink_to(self.two), lambda: os.link(self.registry, extra), lambda: os.mkfifo(extra)):
            make()
            self.install("--force", rc=2)
            extra.unlink()
        self.assertFalse((self.base / "public").exists())

    def test_bad_bundle_does_not_print_its_text_or_publish_partial_results(self):
        (self.shared / "SKILL.md").write_text("---\nname: private-example-token\n---\n")
        report = self.install(rc=2)
        self.assertNotIn("private-example-token", str(report))
        self.assertFalse(self.dest.exists())

    def test_source_edited_during_build(self):
        render = cli.render_skills
        def changed(*args):
            result = render(*args)
            (self.plain / "SKILL.md").write_text("new content")
            return result
        with patch.object(cli, "render_skills", changed):
            self.install(source="first", rc=1)
        self.assertFalse(self.dest.exists())

    def test_target_permission_removed_during_build(self):
        render = cli.render_skills

        def changed(*args):
            self.sources[0]["targets"]["sample"] = ["claude"]
            self.save()
            return render(*args)

        with patch.object(cli, "render_skills", changed):
            self.install(source="first", rc=1)
        self.assertFalse(self.dest.exists())

    def test_manifest_and_plain_skill_in_one_source(self):
        template = self.one / "skills/notes"
        (template / "common").mkdir(parents=True)
        (template / "targets").mkdir()
        (template / "skill.json").write_text(json.dumps({
            "name": "notes", "kind": "per-agent", "targets": ["claude", "pi"],
        }))
        (template / "common/SKILL.common.md").write_text("For {{AGENT}}")
        (template / "targets/claude.md").write_text("---\nname: notes\ndescription: Notes\n---\n{{COMMON}}\n")
        self.assertEqual(self.install("--agents", "claude", source="first")["written"], 1)
        self.assertIn("For claude", (self.home / ".claude/skills/notes/SKILL.md").read_text())
        self.assertFalse((self.home / ".pi/agent/skills/notes").exists())
        self.assertFalse(self.dest.exists())

    def test_profile_conflict_blocks_other_sources(self):
        profile = self.home / ".local/share/agy-profiles/primary/.gemini/config/skills/another"
        profile.mkdir(parents=True)
        self.install(rc=1)
        self.assertFalse(self.dest.exists())
        self.assertFalse(self.link.exists())

    def test_snapshot_redirection_is_rejected(self):
        state = self.home / STATE
        state.mkdir(parents=True)
        (state / "second").symlink_to(self.base)
        self.install("--force", rc=1)
        self.assertFalse((self.base / "linked").exists())
        self.assertFalse(self.dest.exists())
