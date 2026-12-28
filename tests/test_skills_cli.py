"""Tests for tools/skills_cli.py."""

import importlib.util
import io
import json
import os
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest import mock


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


def snapshot(root: Path) -> dict[str, tuple]:
    """Everything below root, including link targets, content, modes and modification times."""
    found = {}
    for path in sorted(root.rglob("*")):
        rel, info = str(path.relative_to(root)), path.lstat()
        if path.is_symlink():
            found[rel] = ("link", os.readlink(path))
        elif path.is_dir():
            found[rel] = ("dir", info.st_mode)
        else:
            found[rel] = ("file", info.st_mode, info.st_mtime_ns, path.read_bytes())
    return found


def remove(path: Path) -> None:
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path)
    else:
        path.unlink()


class InstallTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.repo = self.root / "repo"
        shutil.copytree(REPO_ROOT / "skills", self.repo / "skills", ignore=shutil.ignore_patterns("__pycache__"))
        self.dist = self.repo / "dist"
        self.linked = self.repo / "dist-linked"
        self.home = self.root / "home"
        self.home.mkdir()
        self.overlay = self.root / "overlay"

    def run_cli(self, command, *args):
        """Return (exit status, JSON report or None, stderr)."""
        argv = ["--repo-root", str(self.repo), command, *args]
        if command == "install":
            argv += ["--home", str(self.home), "--overlay-dir", str(self.overlay), "--json"]
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            rc = skills_cli.main(argv)
        return rc, json.loads(out.getvalue()) if command == "install" else None, err.getvalue()

    def install(self, *args, rc=0):
        code, report, err = self.run_cli("install", *args)
        self.assertEqual(code, rc, report or err)
        self.assertEqual(report["ok"], rc == 0)
        return report

    def agent_folders(self, *names):
        for name in names:
            (self.home / name).mkdir(parents=True, exist_ok=True)

    def agy_profiles(self):
        self.agent_folders(*(f".local/share/agy-profiles/{acct}/.gemini" for acct in ("primary", "secondary")))
        return [self.home / f".local/share/agy-profiles/{acct}/.gemini/config/skills" for acct in ("primary", "secondary")]

    def change_source(self, text="\nchanged in the source\n"):
        with open(self.repo / "skills/hub-coord/SKILL.md", "a", encoding="utf-8") as fh:
            fh.write(text)

    # -- which agents and skills ---------------------------------------------------------

    def test_default_covers_only_agents_with_a_folder(self):
        self.agent_folders(".codex", ".pi/agent")
        report = self.install()
        self.assertEqual({(i["agent"], i["name"]) for i in report["items"]}, {
            *(("codex", s) for s in ("external-agents", "hub-coord", "hub-knowledge", "project-handoff", "site-capabilities")),
            ("pi", "hub-coord"), ("pi", "hub-knowledge"),
        })
        self.assertEqual(sorted(p.name for p in self.home.iterdir()), [".codex", ".pi"])
        self.assertIn("claude, agy", report["notes"]["agents_not_found"])
        self.assertIn("project-handoff", report["notes"]["not_available_pi"])

    def test_default_without_any_agent_folder_asks_for_agents(self):
        report = self.install(rc=2)
        self.assertIn("--agents", report["error"])
        self.assertEqual(snapshot(self.home), {})

    def test_named_agents_and_skills_only(self):
        self.agent_folders(".claude")
        self.install("--agents", "codex", "--skills", "hub-coord,hub-knowledge")
        self.assertEqual(sorted(p.name for p in (self.home / ".codex/skills").iterdir()), ["hub-coord", "hub-knowledge"])
        self.assertEqual(list((self.home / ".claude").iterdir()), [])

        report = self.install("--agents", "claude,codex,agy,pi")
        self.assertEqual((len(report["items"]), report["counts"]["unchanged"]), (17, 2))
        self.assertEqual(self.install("--agents", "claude,codex,agy,pi")["counts"],
                         {"new": 0, "update": 0, "unchanged": 17, "conflict": 0})

    def test_invalid_selections_exit_2_and_write_nothing(self):
        self.assertEqual(self.run_cli("build")[0], 0)
        for args, reason in (
            (["--agents", "codex", "--skills", "hub-cord"], "unknown skill(s): hub-cord"),
            (["--agents", "codex", "--skills", "hub-cord", "--no-build"], "unknown skill(s): hub-cord"),
            (["--agents", "codx"], "unsupported value(s): codx"),
            (["--agents", "pi", "--skills", "external-agents"], "external-agents is not available for pi"),
            (["--agents", "pi", "--skills", "hub-coord,external-agents"], "external-agents is not available for pi"),
        ):
            with self.subTest(args=args):
                self.assertIn(reason, self.install(*args, rc=2)["error"])
                self.assertEqual(snapshot(self.home), {})
        # A skill that at least one named agent supports is fine; the gap is reported.
        report = self.install("--agents", "codex,pi", "--skills", "external-agents")
        self.assertEqual([i["agent"] for i in report["items"]], ["codex"])
        self.assertIn("external-agents", report["notes"]["not_available_pi"])

    # -- preview and conflicts -----------------------------------------------------------

    def test_preview_changes_nothing(self):
        self.agy_profiles()
        for mode in ("copy", "symlink"):
            with self.subTest(mode=mode):
                self.run_cli("build")
                self.install("--agents", "agy,codex", "--mode", mode)
                self.change_source()
                before = snapshot(self.root)
                in_use = (self.home / ".codex/skills/hub-coord/SKILL.md").read_text(encoding="utf-8")
                report = self.install("--agents", "agy,codex", "--mode", mode, "--dry-run")
                self.assertEqual((report["counts"]["update"], report["written"]), (2, 0))
                self.assertEqual(snapshot(self.root), before)
                self.assertEqual((self.home / ".codex/skills/hub-coord/SKILL.md").read_text(encoding="utf-8"), in_use)
                self.install("--agents", "agy,codex", "--mode", mode)

    def test_one_conflict_stops_everything(self):
        profile = self.agy_profiles()[1]
        elsewhere = self.root / "elsewhere"
        elsewhere.mkdir()
        target = self.home / ".codex/skills/hub-coord"

        def folder(path):
            path.mkdir(parents=True)
            (path / "notes.txt").write_text("mine", encoding="utf-8")

        def file(path):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("mine", encoding="utf-8")

        def link(path, to=elsewhere):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.symlink_to(to)

        cases = {
            "own folder": (target, folder), "own file": (target, file), "own link": (target, link),
            "broken link": (target, lambda p: link(p, self.root / "gone")),
            "profile link to something else": (profile / "hub-coord", link),
            "profile folder": (profile / "hub-coord", folder),
            "file where the folder belongs": (self.home / ".claude/skills", file),
        }
        for name, (path, make) in cases.items():
            for mode in ("copy", "symlink"):
                with self.subTest(case=name, mode=mode):
                    make(path)
                    before = snapshot(self.root)
                    for extra in (["--dry-run"], []):
                        report = self.install("--agents", "claude,codex,agy,pi", "--mode", mode, *extra, rc=1)
                        self.assertEqual(report["counts"]["conflict"], 5 if path.name == "skills" else 1)
                        self.assertTrue(all(i["reason"] for i in report["items"] if i["status"] == "conflict"))
                        self.assertEqual(report["written"], 0)
                        self.assertEqual(snapshot(self.root), before)
                    remove(path)

    def test_links_are_judged_by_where_they_really_lead(self):
        profile = self.agy_profiles()[0]
        self.run_cli("build")
        skill = self.home / ".codex/skills/hub-coord"
        hop = self.root / "far" / "hop"
        hop.mkdir(parents=True)
        profile.mkdir(parents=True)
        (profile / "hop").symlink_to(hop)
        decoy = os.path.relpath(self.home / ".gemini/config/skills/hub-coord", profile)
        for name, path, target in (
            ("other file in dist", skill, self.dist / "codex/hub-knowledge/SKILL.md"),
            ("another agent's bundle", skill, self.dist / "claude/hub-coord"),
            ("itself", skill, skill),
            ("detour through a link", profile / "hub-coord", f"hop/../{decoy}"),
        ):
            with self.subTest(case=name):
                path.parent.mkdir(parents=True, exist_ok=True)
                path.symlink_to(target)
                before = snapshot(self.root)
                self.assertEqual(self.install("--agents", "codex,agy", "--skills", "hub-coord", rc=1)["counts"]["conflict"], 1)
                self.assertEqual(snapshot(self.root), before)
                path.unlink()
        (profile / "hub-coord").symlink_to(decoy)  # relative, and right
        report = self.install("--agents", "agy", "--skills", "hub-coord")
        self.assertEqual(report["items"][1]["status"], "unchanged")

    def test_no_build_never_writes_through_links_in_dist(self):
        mine = self.root / "mine"
        mine.mkdir()
        (mine / "host.md").write_text("mine", encoding="utf-8")
        (self.overlay / "external-agents").mkdir(parents=True)
        (self.overlay / "external-agents" / "host.md").write_text("overlay", encoding="utf-8")
        for name in (skills_cli.MANAGED_MARKER, "references"):
            with self.subTest(link=name):
                self.run_cli("build")
                entry = self.dist / "codex/external-agents" / name
                if entry.exists():
                    shutil.rmtree(entry)
                entry.symlink_to(mine if name == "references" else mine / "host.md")
                before = snapshot(self.root)
                for extra in (["--dry-run"], []):
                    report = self.install("--agents", "codex", "--skills", "external-agents", "--no-build", *extra, rc=2)
                    self.assertIn("make build", report["error"])
                    self.assertEqual(snapshot(self.root), before)

    @unittest.skipIf(os.geteuid() == 0, "root may write anywhere")
    def test_unwritable_folder_is_a_conflict_only_if_something_must_change(self):
        self.install("--agents", "claude,codex", "--skills", "hub-coord")
        folder = self.home / ".codex/skills"
        folder.chmod(0o555)
        self.addCleanup(folder.chmod, 0o755)
        self.assertEqual(self.install("--agents", "claude,codex", "--skills", "hub-coord")["counts"]["unchanged"], 2)
        self.change_source()
        before = snapshot(self.home)
        report = self.install("--agents", "claude,codex", "--skills", "hub-coord", rc=1)
        self.assertIn("no permission", next(i["reason"] for i in report["items"] if i["status"] == "conflict"))
        self.assertEqual(snapshot(self.home), before)

    def test_force_replaces_what_is_in_the_way(self):
        profile = self.agy_profiles()[0]
        mine = self.home / ".claude/skills/hub-coord"
        mine.mkdir(parents=True)
        (mine / "notes.txt").write_text("mine", encoding="utf-8")
        elsewhere = self.root / "elsewhere"
        elsewhere.mkdir()
        (elsewhere / "keep.txt").write_text("keep", encoding="utf-8")
        profile.mkdir(parents=True)
        (profile / "hub-coord").symlink_to(elsewhere)
        report = self.install("--agents", "claude,agy", "--skills", "hub-coord", "--force")
        self.assertEqual(sum("--force" in i["reason"] for i in report["items"]), 2)
        self.assertFalse((mine / "notes.txt").exists())
        self.assertTrue((mine / "SKILL.md").is_file())
        self.assertEqual(os.readlink(profile / "hub-coord"), str(self.home / ".gemini/config/skills/hub-coord"))
        self.assertEqual((elsewhere / "keep.txt").read_text(encoding="utf-8"), "keep")
        self.assertEqual(Path(f"{report['backup']}{mine}/notes.txt").read_text(encoding="utf-8"), "mine")
        self.assertEqual(os.readlink(f"{report['backup']}{profile}/hub-coord"), str(elsewhere))

    def test_force_removes_read_only_folders(self):
        locked = self.home / ".codex/skills/hub-coord/locked"
        locked.mkdir(parents=True)
        (locked / "file").write_text("x", encoding="utf-8")
        locked.chmod(0o555)
        self.assertEqual(self.install("--agents", "codex", "--skills", "hub-coord", "--force")["written"], 1)
        self.assertEqual([p.name for p in (self.home / ".codex/skills").iterdir()], ["hub-coord"])

    # -- applying ------------------------------------------------------------------------

    def test_copies_link_the_overlay_and_the_agy_profiles(self):
        profiles = self.agy_profiles()
        (self.overlay / "external-agents").mkdir(parents=True)
        host_md = self.overlay / "external-agents" / "host.md"
        host_md.write_text("# Private host notes\n", encoding="utf-8")
        self.install("--agents", "claude,codex,agy", "--skills", "external-agents")
        for rel in (".claude/skills", ".codex/skills", ".gemini/config/skills"):
            dest = self.home / rel / "external-agents"
            self.assertTrue((dest / skills_cli.MANAGED_MARKER).is_file())
            self.assertEqual(os.readlink(dest / "references" / "host.md"), str(host_md))
        for profile in profiles:
            self.assertEqual(os.readlink(profile / "external-agents"), str(self.home / ".gemini/config/skills/external-agents"))
        self.assertEqual(self.install("--agents", "claude,codex,agy", "--skills", "external-agents")["written"], 0)

    def test_update_replaces_only_what_changed(self):
        self.install("--agents", "codex", "--skills", "hub-coord,hub-knowledge")
        dest = self.home / ".codex/skills/hub-coord"
        (dest / "__pycache__").mkdir()  # left behind by running a skill's script; not a change
        self.assertEqual(self.install("--agents", "codex", "--skills", "hub-coord")["counts"]["unchanged"], 1)
        (dest / "SKILL.md").unlink()  # nothing of the user's is lost by restoring a deleted file
        other = snapshot(self.home / ".codex/skills/hub-knowledge")
        self.change_source()
        report = self.install("--agents", "codex", "--skills", "hub-coord,hub-knowledge")
        self.assertEqual([i["status"] for i in report["items"]], ["update", "unchanged"])
        self.assertIsNone(report["backup"])
        self.assertIn("changed in the source", (dest / "SKILL.md").read_text(encoding="utf-8"))
        self.assertEqual(snapshot(self.home / ".codex/skills/hub-knowledge"), other)
        self.assertEqual(sorted(p.name for p in dest.parent.iterdir()), ["hub-coord", "hub-knowledge"])

    # -- the user's own changes ----------------------------------------------------------

    def own_changes(self, dest):
        def edit():
            (dest / "SKILL.md").write_text("edited", encoding="utf-8")

        def add():
            (dest / "own").mkdir()
            (dest / "own" / "notes.txt").write_text("mine", encoding="utf-8")

        def link():
            (dest / "SKILL.md").unlink()
            (dest / "SKILL.md").symlink_to(self.root / "elsewhere.md")

        def mode():
            (dest / "SKILL.md").chmod(0o755)

        def cache():
            (dest / "__pycache__").mkdir()
            (dest / "__pycache__" / "mine.txt").write_text("mine", encoding="utf-8")

        return {"SKILL.md": edit, "own/notes.txt": add, "__pycache__/mine.txt": cache, " SKILL.md": link, "SKILL.md ": mode}

    def test_own_changes_stop_an_update_and_force_keeps_a_copy(self):
        dest = self.home / ".codex/skills/hub-coord"
        for install_mode in ("copy", "symlink"):
            for name, change in self.own_changes(dest).items():
                with self.subTest(change=name, mode=install_mode):
                    self.install("--agents", "claude,codex", "--skills", "hub-coord", "--force")
                    change()
                    self.change_source()
                    before = snapshot(self.home)
                    args = ("--agents", "claude,codex", "--skills", "hub-coord", "--mode", install_mode)
                    for extra in (["--dry-run"], []):
                        report = self.install(*args, *extra, rc=1)
                        self.assertIn(name.strip(), report["items"][1]["reason"])
                        self.assertEqual(snapshot(self.home), before)

                    preview = self.install(*args, "--force", "--dry-run")
                    self.assertIn("agent-skills/backups", preview["notes"]["backup"])
                    self.assertEqual(snapshot(self.home), before)
                    report = self.install(*args, "--force")
                    self.assertIn("changed in the source", (dest / "SKILL.md").read_text(encoding="utf-8"))
                    backup = Path(report["backup"])
                    self.assertEqual(backup.stat().st_mode & 0o777, 0o700)
                    # Only what was replaced by force is there, and putting it back restores everything.
                    self.assertFalse(Path(f"{backup}{self.home}/.claude").exists())
                    remove(dest)
                    shutil.copytree(f"{backup}{dest}", dest, symlinks=True)
                    old = {k: v for k, v in before.items() if k.startswith(".codex/skills/hub-coord/")}
                    self.assertEqual({k: v for k, v in snapshot(self.home).items() if k in old or k.startswith(".codex/skills/hub-coord/")}, old)

    def test_a_change_that_the_new_version_also_makes_is_no_conflict(self):
        self.install("--agents", "codex", "--skills", "hub-coord")
        self.change_source()
        shutil.copy2(self.repo / "skills/hub-coord/SKILL.md", self.home / ".codex/skills/hub-coord/SKILL.md")
        self.install("--agents", "codex", "--skills", "hub-coord")
        self.assertEqual(self.install("--agents", "codex", "--skills", "hub-coord")["counts"]["unchanged"], 1)

    def test_installs_without_a_record(self):
        # Earlier versions wrote only the skill's name into the marker file.
        dest = self.home / ".codex/skills/hub-coord"
        for marker in ("hub-coord\n", "{}", '{"content": 1}', ""):
            with self.subTest(marker=marker):
                self.install("--agents", "codex", "--skills", "hub-coord", "--force")
                (dest / skills_cli.MANAGED_MARKER).write_text(marker, encoding="utf-8")
                report = self.install("--agents", "codex", "--skills", "hub-coord")
                self.assertEqual((report["items"][0]["status"], report["backup"]), ("update", None))
                self.assertIn("record", report["items"][0]["reason"])
                self.assertEqual(self.install("--agents", "codex", "--skills", "hub-coord")["counts"]["unchanged"], 1)

                (dest / skills_cli.MANAGED_MARKER).write_text(marker, encoding="utf-8")
                self.change_source()
                before = snapshot(self.home)
                report = self.install("--agents", "codex", "--skills", "hub-coord", rc=1)
                self.assertIn("no record", report["items"][0]["reason"])
                self.assertEqual(snapshot(self.home), before)

    def test_documented_steps_restore_a_skill(self):
        self.install("--agents", "codex", "--skills", "hub-coord")
        dest = self.home / ".codex/skills/hub-coord"
        existing = dest.with_name("hub-coord.old")
        existing.mkdir()
        (existing / "SKILL.md").write_text("another skill", encoding="utf-8")
        (dest / "notes.txt").write_text("mine", encoding="utf-8")
        before = snapshot(self.home / ".codex")
        self.change_source()
        backup = Path(self.install("--agents", "codex", "--skills", "hub-coord", "--force")["backup"])
        guide = (Path(__file__).resolve().parent.parent / "docs/installation.md").read_text(encoding="utf-8")
        steps = guide.split("To put a skill back", 1)[1].split("```sh\n", 1)[1].split("```", 1)[0]
        self.assertIn("20270101T120000", steps)
        run = lambda text: subprocess.run(  # noqa: E731
            ["bash", "-c", text], env={"PATH": os.environ["PATH"], "HOME": str(self.home)}, capture_output=True, text=True, timeout=30
        )
        installed = snapshot(self.home / ".codex")
        saved = snapshot(backup)
        self.assertNotEqual(run(steps).returncode, 0)  # a wrong folder removes nothing
        self.assertEqual(snapshot(self.home / ".codex"), installed)
        proc = run(steps.replace("20270101T120000", backup.name))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(snapshot(self.home / ".codex"), before)
        self.assertEqual(snapshot(backup), saved)
        self.assertEqual((existing / "SKILL.md").read_text(), "another skill")
        self.assertIn("changed in the source", Path(proc.stdout.strip(), "SKILL.md").read_text())

    def test_save_while_copying_the_replacement_is_kept(self):
        dest = self.home / ".codex/skills/hub-coord"
        args = ("--agents", "codex", "--skills", "hub-coord")
        self.install(*args)
        original = (dest / "SKILL.md").read_bytes()
        self.change_source()
        note = dest / "note.txt"
        copytree = shutil.copytree

        def copy_then_save(src, dst, *a, **kw):
            result = copytree(src, dst, *a, **kw)
            if Path(dst).name == "new" and Path(dst).parent.parent == dest.parent:
                note.write_text("last edit")
            return result

        for force in (False, True):
            with self.subTest(force=force):
                if force:
                    note.write_text("before backup")
                with mock.patch.object(shutil, "copytree", copy_then_save):
                    report = self.install(*args, *(["--force"] if force else []), rc=1)
                self.assertEqual(report["written"], 0)
                self.assertIn("during the installation", report["error"])
                self.assertEqual(note.read_text(), "last edit")
                self.assertEqual((dest / "SKILL.md").read_bytes(), original)
                if force:
                    self.assertEqual(Path(f"{report['backup']}{note}").read_text(), "before backup")

    def test_save_at_the_swap_is_detected_even_when_the_destination_is_taken(self):
        dest = self.home / ".codex/skills/hub-coord"
        args = ("--agents", "codex", "--skills", "hub-coord")
        self.install(*args)
        rename = os.rename

        def save_then_move(src, dst):
            if Path(src) == dest:
                (dest / "note.txt").write_text("last edit")
            rename(src, dst)
            if Path(src) == dest and occupied:
                dest.mkdir()
                (dest / "other.txt").write_text("other writer")

        for occupied in (False, True):
            with self.subTest(occupied=occupied):
                self.change_source()
                with mock.patch.object(os, "rename", save_then_move):
                    report = self.install(*args, rc=1)
                self.assertEqual(report["written"], 0)
                if occupied:
                    self.assertEqual((dest / "other.txt").read_text(), "other writer")
                    (kept,) = dest.parent.glob(".hub-coord.*/old")
                    self.assertIn(str(kept), report["error"])
                else:
                    kept = dest
                self.assertEqual((kept / "note.txt").read_text(), "last edit")
                (kept / "note.txt").unlink()

    def test_open_file_saved_during_final_rename_is_recoverable(self):
        dest = self.home / ".codex/skills/hub-coord"
        args = ("--agents", "codex", "--skills", "hub-coord")
        self.install(*args)
        self.change_source()
        rename = os.rename

        def publish_then_flush(src, dst):
            rename(src, dst)
            if Path(dst) == dest:
                editor.write("last edit")
                editor.flush()

        with (dest / "SKILL.md").open("a") as editor, mock.patch.object(os, "rename", publish_then_flush):
            report = self.install(*args, rc=1)
        self.assertEqual(report["written"], 1)
        self.assertIn("changed in the source", (dest / "SKILL.md").read_text())
        (kept,) = dest.parent.glob(".hub-coord.*/old")
        self.assertIn(str(kept), report["error"])
        self.assertTrue((kept / "SKILL.md").read_text().endswith("last edit"))

    def test_an_edit_during_the_installation_is_kept(self):
        import install_common

        self.install("--agents", "codex", "--skills", "hub-coord")
        dest = self.home / ".codex/skills/hub-coord"
        for force in ([], ["--force"]):
            with self.subTest(force=force):
                self.change_source()
                real = install_common.check_items

                def check_then_edit(items, backups):
                    real(items, backups)
                    with (dest / "SKILL.md").open("a", encoding="utf-8") as f:
                        f.write("written meanwhile\n")

                with mock.patch.object(install_common, "check_items", check_then_edit):
                    report = self.install("--agents", "codex", "--skills", "hub-coord", *force, rc=1)
                self.assertIn("during the installation", report["error"])
                self.assertIn("written meanwhile", (dest / "SKILL.md").read_text(encoding="utf-8"))

    def test_a_link_without_a_copy_is_not_replaced(self):
        dest = self.home / ".codex/skills/hub-coord"
        dest.parent.mkdir(parents=True)
        dest.symlink_to(self.root)
        real = shutil.copy2
        with mock.patch("shutil.copy2", lambda src, dst, **kw: None if "/backups/" in str(dst) else real(src, dst, **kw)):
            report = self.install("--agents", "codex", "--skills", "hub-coord", "--force", rc=1)
        self.assertIn("nothing was changed", report["error"])
        self.assertEqual(os.readlink(dest), str(self.root))

    def test_nothing_is_replaced_if_no_copy_can_be_kept(self):
        dest = self.home / ".codex/skills/hub-coord"
        self.install("--agents", "claude,codex", "--skills", "hub-coord")
        (dest / "notes.txt").write_text("mine", encoding="utf-8")
        self.change_source()
        before = snapshot(self.home / ".codex"), snapshot(self.home / ".claude")
        args = ("--agents", "claude,codex", "--skills", "hub-coord", "--force")
        real_copytree = shutil.copytree

        def full_disk(src, dst, **kwargs):
            real_copytree(src, dst, **kwargs)
            if "/backups/" in str(dst):
                Path(dst, "notes.txt").unlink()  # an incomplete copy that raised nothing

        with mock.patch("shutil.copytree", full_disk):
            report = self.install(*args, rc=1)
        self.assertEqual((report["written"], report["backup"]), (0, None))
        self.assertIn("nothing was changed", report["error"])
        self.assertEqual(list((self.home / skills_cli.BACKUPS_REL).iterdir()), [])  # no incomplete backup
        self.assertEqual((snapshot(self.home / ".codex"), snapshot(self.home / ".claude")), before)

        shutil.rmtree(self.home / ".local")
        (self.home / ".local").write_text("a file", encoding="utf-8")
        report = self.install(*args, rc=1)
        self.assertIn("no copy of it can be kept", report["items"][1]["reason"])
        self.assertEqual((snapshot(self.home / ".codex"), snapshot(self.home / ".claude")), before)

    def test_links_survive_build_clean_and_later_installs(self):
        skill = self.home / ".codex/skills/hub-coord"
        self.install("--agents", "codex", "--skills", "hub-coord", "--mode", "symlink")
        first = skill.resolve()
        self.assertEqual((first.name, first.is_relative_to(self.linked)), ("hub-coord", True))
        old = (skill / "SKILL.md").read_text(encoding="utf-8")

        self.change_source()
        self.assertEqual(self.run_cli("build")[0], 0)
        self.assertEqual((skill / "SKILL.md").read_text(encoding="utf-8"), old)
        shutil.rmtree(self.dist)  # make clean
        self.assertEqual((skill / "SKILL.md").read_text(encoding="utf-8"), old)

        self.install("--agents", "codex", "--skills", "hub-coord", "--mode", "symlink")
        self.assertNotEqual(skill.resolve(), first)
        self.assertIn("changed in the source", (skill / "SKILL.md").read_text(encoding="utf-8"))
        self.assertEqual((first / "SKILL.md").read_text(encoding="utf-8"), old)  # for sessions still using it

        # A link into dist/, as earlier versions made it, counts as ours; so does switching modes.
        self.run_cli("build")
        skill.unlink()
        skill.symlink_to(self.dist / "codex" / "hub-coord")
        for mode, is_link in (("symlink", True), ("copy", False), ("symlink", True)):
            self.assertEqual(self.install("--agents", "codex", "--skills", "hub-coord", "--mode", mode)["counts"]["update"], 1)
            self.assertEqual(skill.is_symlink(), is_link)

        (skill / "SKILL.md").write_text("edited through the link", encoding="utf-8")
        report = self.install("--agents", "codex", "--skills", "hub-coord", "--mode", "symlink", rc=1)
        self.assertIn("changed by hand", report["items"][0]["reason"])

        kept = skill.resolve()
        shutil.rmtree(kept)
        kept.write_text("a file of mine", encoding="utf-8")
        self.install("--agents", "codex", "--skills", "hub-coord", "--mode", "symlink", rc=1)
        self.assertEqual(kept.read_text(encoding="utf-8"), "a file of mine")
        report = self.install("--agents", "codex", "--skills", "hub-coord", "--mode", "symlink", "--force")
        self.assertEqual(Path(f"{report['backup']}{kept}").read_text(encoding="utf-8"), "a file of mine")

    def test_edits_behind_a_link_stop_the_next_version(self):
        skill = self.home / ".codex/skills/hub-coord"
        self.install("--agents", "codex", "--skills", "hub-coord", "--mode", "symlink")
        snapshot_dir = skill.resolve()
        (skill / "notes.txt").write_text("mine", encoding="utf-8")
        self.change_source()  # the next version goes to another snapshot
        for install_mode in ("copy", "symlink"):
            with self.subTest(mode=install_mode):
                report = self.install("--agents", "codex", "--skills", "hub-coord", "--mode", install_mode, rc=1)
                self.assertIn("notes.txt", report["items"][0]["reason"])
                self.assertEqual(skill.resolve(), snapshot_dir)
        report = self.install("--agents", "codex", "--skills", "hub-coord", "--force")
        self.assertEqual(Path(f"{report['backup']}{snapshot_dir}/notes.txt").read_text(encoding="utf-8"), "mine")
        self.assertFalse((skill / "notes.txt").exists())

    def test_own_settings_come_from_the_chosen_home(self):
        for home in (self.home, self.root / "usual"):
            (home / ".config/agent-skills/external-agents").mkdir(parents=True)
            (home / ".config/agent-skills/external-agents/host.md").write_text("notes", encoding="utf-8")
            (home / ".config/agent-skills/rules").mkdir()
            (home / ".config/agent-skills/rules/common.md").write_text(f"from {home.name}\n", encoding="utf-8")
        with mock.patch.dict(os.environ, HOME=str(self.root / "usual")), redirect_stdout(io.StringIO()):
            for command in (["install", "--skills", "external-agents"], ["install-rules"]):
                code = skills_cli.main(["--repo-root", str(REPO_ROOT), *command, "--agents", "codex", "--home", str(self.home)])
                self.assertEqual(code, 0)
        link = self.home / ".codex/skills/external-agents/references/host.md"
        self.assertEqual(link.resolve(), self.home / ".config/agent-skills/external-agents/host.md")
        self.assertIn(f"from {self.home.name}\n", (self.home / ".codex/AGENTS.md").read_text(encoding="utf-8"))

    def test_no_build_installs_what_was_built(self):
        self.assertIn("make build", self.install("--agents", "codex", "--no-build", rc=2)["error"])
        self.run_cli("build")
        self.change_source()
        self.install("--agents", "codex", "--skills", "hub-coord", "--no-build")
        installed = (self.home / ".codex/skills/hub-coord/SKILL.md").read_text(encoding="utf-8")
        self.assertNotIn("changed in the source", installed)

    def test_profile_that_shares_the_whole_folder_is_left_alone(self):
        profile = self.agy_profiles()[0]
        shared = self.home / ".gemini/config/skills"
        shared.mkdir(parents=True)
        profile.parent.mkdir()
        profile.symlink_to(shared)
        for _ in range(2):
            self.install("--agents", "agy", "--skills", "hub-coord", "--force")
            self.assertTrue((shared / "hub-coord/SKILL.md").is_file())
            self.assertFalse((shared / "hub-coord").is_symlink())

    def test_failed_write_keeps_the_old_version_and_is_reported(self):
        self.install("--agents", "claude,codex", "--skills", "hub-coord")
        self.change_source()
        before = snapshot(self.home / ".codex")
        real_copytree = shutil.copytree

        def full_disk(src, dst, **kwargs):
            if ".codex" in str(dst):
                Path(dst).mkdir()
                raise OSError(28, "No space left on device")
            return real_copytree(src, dst, **kwargs)

        with mock.patch.object(skills_cli.shutil, "copytree", full_disk):
            report = self.install("--agents", "claude,codex", "--skills", "hub-coord", rc=1)
        self.assertEqual(report["written"], 1)
        self.assertIn("No space left", report["error"])
        self.assertEqual({k: v for k, v in snapshot(self.home / ".codex").items() if v[0] != "dir"},
                         {k: v for k, v in before.items() if v[0] != "dir"})

    def test_interrupted_swap_restores_the_old_version(self):
        self.install("--agents", "codex", "--skills", "hub-coord")
        dest = self.home / ".codex/skills/hub-coord"
        before = {k: v for k, v in snapshot(dest).items()}
        self.change_source()
        real_rename = os.rename
        for stop in (KeyboardInterrupt(), OSError(5, "Input/output error")):
            for failures in (1, 2):  # the swap itself, and then also putting the old version back
                with self.subTest(stop=type(stop).__name__, failures=failures):
                    left = [stop] * failures

                    def rename(src, dst):
                        if Path(dst) == dest and left:
                            raise left.pop()
                        real_rename(src, dst)

                    with mock.patch.object(skills_cli.os, "rename", rename):
                        if isinstance(stop, KeyboardInterrupt):
                            with self.assertRaises(KeyboardInterrupt):
                                self.install("--agents", "codex", "--skills", "hub-coord")
                        else:
                            self.install("--agents", "codex", "--skills", "hub-coord", rc=1)
                    if failures == 2:
                        (kept,) = dest.parent.glob(".hub-coord.*/old")
                        real_rename(kept, dest)
                        shutil.rmtree(kept.parent)
                    self.assertEqual(snapshot(dest), before)
                    self.assertEqual([p.name for p in dest.parent.iterdir()], ["hub-coord"])

    def test_agents_that_share_one_folder(self):
        self.agent_folders(".claude/skills", ".codex")
        (self.home / ".codex/skills").symlink_to(self.home / ".claude/skills")
        for mode in ("copy", "symlink"):
            with self.subTest(mode=mode):
                args = ("--agents", "claude,codex", "--skills", "hub-coord", "--mode", mode)
                self.assertEqual(self.install(*args)["written"], 1)
                report = self.install(*args)
                self.assertIn("same place", report["items"][1]["reason"])
                self.assertEqual(report["counts"]["unchanged"], 2)
        self.assertEqual(self.install("--agents", "codex", "--skills", "hub-coord", "--mode", "symlink")["written"], 0)
        shared = self.home / ".claude/skills/hub-coord"
        original = shared.readlink()
        self.change_source()
        both = ("--agents", "claude,codex", "--skills", "hub-coord")
        self.assertEqual(self.install(*both, "--mode", "symlink")["written"], 1)
        self.assertNotEqual(original, shared.readlink())
        self.assertEqual(self.install(*both, "--mode", "copy")["written"], 1)
        self.assertFalse(shared.is_symlink())
        self.assertIn("changed in the source", (shared / "SKILL.md").read_text())
        self.assertEqual(self.install(*both)["counts"]["unchanged"], 2)
        before = snapshot(self.home)
        report = self.install("--agents", "claude,codex", "--skills", "external-agents", "--force", rc=1)
        self.assertIn("needs different content", report["items"][1]["reason"])
        self.assertEqual(snapshot(self.home), before)

    def test_install_and_validate_identify_the_invalid_bundle(self):
        skill = self.repo / "skills/hub-coord"
        md = skill / "SKILL.md"
        original = md.read_bytes()
        for kind, reason, filename in (
            ("quotes", "unexpected text after frontmatter description quote at line 3", "SKILL.md"),
            ("encoding", "expected UTF-8 text", "SKILL.md"),
            ("python", "Python compilation failed", "invalid.py:1"),
        ):
            with self.subTest(kind=kind):
                if kind == "quotes":
                    md.write_text('---\nname: hub-coord\ndescription: "Use" invalid-body\n---\n')
                elif kind == "encoding":
                    md.write_bytes(b"\xff")
                else:
                    md.write_bytes(original)
                    (skill / "invalid.py").write_text("if : # invalid-body\n")
                code, report, err = self.run_cli("install", "--agents", "codex")
                self.assertEqual(code, 2)
                self.assertFalse(report["ok"])
                self.assertIn("skills/hub-coord (rendered codex/hub-coord/", report["error"])
                self.assertFalse((self.home / ".codex").exists())
                skills_cli.build_skills(self.repo, self.dist, agent_filter=["codex"])
                code, _, validation = self.run_cli("validate")
                self.assertEqual(code, 2)
                for message in (report["error"], err, validation):
                    self.assertIn(reason, message)
                    self.assertIn(f"codex/hub-coord/{filename}", message)
                    self.assertNotIn("invalid-body", message)
                    self.assertNotIn("Traceback", message)

    def test_text_report_says_what_happened(self):
        for args, rc, expected in ((["--dry-run"], 0, "Preview: 1 new"), ([], 0, "Done: 1 new"), ([], 0, "1 unchanged")):
            out, err = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                self.assertEqual(skills_cli.main(["--repo-root", str(self.repo), "install", "--agents", "codex", "--skills",
                                                  "hub-coord", "--home", str(self.home), "--overlay-dir", str(self.overlay), *args]), rc)
            self.assertIn(expected, out.getvalue())
            self.assertEqual(err.getvalue(), "")

    def test_validate_refuses_leftovers_of_removed_skills(self):
        self.run_cli("build")
        self.assertEqual(self.run_cli("validate")[0], 0)
        shutil.rmtree(self.repo / "skills/hub-coord")
        self.run_cli("build")
        rc, _, err = self.run_cli("validate")
        self.assertEqual(rc, 2)
        self.assertIn("make clean", err)


if __name__ == "__main__":
    unittest.main()
