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
import warnings
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
import skills_cli as cli
from install_common import Item, describe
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
        self.stderr = err.getvalue()
        self.assertEqual(result, rc, out.getvalue() + err.getvalue())
        return out.getvalue() if result == 0 else err.getvalue() + out.getvalue()

    def install(self, *options, source=None, rc=0):
        selection = ["--source", source, "install"] if source else ["install", "--all-sources"]
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            result = cli.main([*selection, "--json", "--home", str(self.home), *options])
        self.stderr = err.getvalue()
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
        env = {"HOME": str(self.home), "PATH": os.environ.get("PATH", os.defpath)}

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
        self.assertEqual(self.install("--skills", "sample")["written"], 1)
        self.assertFalse(self.link.exists())
        self.assertFalse((self.home / ".codex/skills/hub-coord").exists())

    def test_unknown_source_identifies_registry_and_available_ids(self):
        for available in ("builtin, first, second", "builtin"):
            error = self.install(source="unknown", rc=2)["error"]
            self.assertIn("unknown source ID 'unknown'", error)
            self.assertIn(str(self.registry), error)
            self.assertTrue(error.endswith(available))
            self.assertNotIn(str(self.two), error)
            self.registry.unlink(missing_ok=True)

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

    def test_frozen_legacy_snapshot_and_profile_migration(self):
        # Generated by v0.2.0 from the "another" fixture. Do not regenerate with the current installer.
        record = {"skill": "another", "content": {"SKILL.md": [
            "file", False, "a71d5f747b3c24550f41b9a13821a4fab48642866958cac08335a3c67a1a0310",
        ]}}
        agents = list(cli.AGENT_INSTALL_REL)
        (self.shared / "skill.json").unlink()
        self.sources[1]["agents"] = agents
        self.save()
        for agent in agents:
            folder = self.two / "dist-linked/6421f5f32e337ab3" / agent / "another"
            folder.mkdir(parents=True)
            shutil.copyfile(self.shared / "SKILL.md", folder / "SKILL.md")
            (folder / cli.MANAGED_MARKER).write_text(json.dumps(record))
            dest = self.home / cli.AGENT_INSTALL_REL[agent] / "another"
            dest.parent.mkdir(parents=True)
            dest.symlink_to(folder)
        for profile in ("primary", "secondary"):
            links = self.home / ".local/share/agy-profiles" / profile / ".gemini/config/skills"
            links.mkdir(parents=True)
            (links / "another").symlink_to(self.link)
        original = self.link.readlink()
        other = self.base / "other" / original.relative_to(self.two)
        shutil.copytree(original, other)
        self.link.unlink()
        self.link.symlink_to(other)
        self.assertEqual(self.install("--adopt", "--force", source="second", rc=1)["written"], 0)
        self.link.unlink()
        self.link.symlink_to(original)
        result = self.install("--adopt", source="second")
        self.assertEqual(result["counts"], {"new": 0, "update": 4, "unchanged": 2, "conflict": 0})
        self.assertEqual(self.install(source="second")["counts"]["unchanged"], 6)

    def test_missing_snapshot_recovers_only_the_expected_build(self):
        self.install(source="second")
        original = self.link.readlink()
        previous = describe(original)
        shutil.rmtree(self.home / STATE)
        preview = self.install("--dry-run", source="second")
        self.assertEqual(preview["counts"]["update"], 1)
        self.assertIn("restore", preview["items"][0]["reason"])
        self.assertFalse((self.home / STATE).exists())
        self.assertEqual(self.install(source="second")["written"], 1)
        self.assertEqual(self.link.readlink(), original)
        self.assertEqual(describe(original), previous)
        self.assertEqual(self.install(source="second")["written"], 0)

        shutil.rmtree(original)
        result = self.install("--mode", "copy", "--force", source="second", rc=1)
        self.assertIn("missing snapshot", result["items"][0]["reason"])
        moved = self.base / "moved"
        shutil.copytree(self.two, moved)
        self.sources[1]["root"] = str(moved)
        self.save()
        self.install("--force", "--adopt", rc=1)
        self.sources[1]["root"] = str(self.two)
        self.save()
        with (self.shared / "SKILL.md").open("a") as out:
            out.write("new revision")
        result = self.install("--force", rc=1)
        self.assertEqual(result["written"], 0)
        self.assertFalse(self.dest.exists())
        self.assertEqual(self.link.readlink(), original)
        self.assertFalse(original.exists())

    def test_foreign_dangling_link_and_unmarked_folder_are_preserved(self):
        self.install(source="second")
        target = self.link.readlink()
        foreign = self.home / STATE / "foreign" / target.relative_to(self.home / STATE / "second")
        self.link.unlink()
        self.link.symlink_to(foreign)
        self.install("--force", "--adopt", rc=1)
        self.assertEqual(self.link.readlink(), foreign)
        self.link.unlink()
        self.link.symlink_to(target)
        (target / cli.MANAGED_MARKER).unlink()
        self.install("--force", "--adopt", rc=1)
        self.assertFalse((target / cli.MANAGED_MARKER).exists())

    def test_broken_direct_link_is_not_a_missing_snapshot(self):
        self.dest.parent.mkdir()
        target = self.base / "moved"
        self.dest.symlink_to(target)
        result = self.install("--force", "--adopt", source="first", rc=1)
        reason = result["items"][0]["reason"]
        self.assertIn("broken link", reason)
        self.assertIn(str(target), reason)
        self.assertNotIn("snapshot", reason)
        self.assertEqual(self.dest.readlink(), target)

    def set_up_shared_skills_dir(self):
        self.sources[0].pop("targets")
        self.sources[0]["mode"] = "symlink"
        self.save()
        folder = self.home / ".claude/skills"
        folder.mkdir()
        self.dest.parent.symlink_to(folder)

    def test_shared_skills_dir_reuses_one_snapshot_and_recovers_it(self):
        self.set_up_shared_skills_dir()
        # Start with the second target to avoid depending on the registry order.
        self.assertEqual(self.install("--agents", "claude", source="first")["written"], 1)
        original = self.dest.readlink()
        self.assertEqual(self.install(source="first")["written"], 0)
        self.assertEqual(self.install("--agents", "codex", source="first")["written"], 0)
        self.assertEqual(self.dest.readlink(), original)
        shutil.rmtree(original)
        self.assertEqual(self.install(source="first")["written"], 1)
        self.assertTrue(original.is_dir())
        with (self.plain / "SKILL.md").open("a") as out:
            out.write("revision\n")
        self.assertEqual(self.install(source="first")["written"], 1)
        self.assertNotEqual(self.dest.readlink(), original)
        self.assertEqual(self.install(source="first")["counts"]["unchanged"], 2)

    def test_shared_skill_remains_updatable_after_narrowing_targets(self):
        self.set_up_shared_skills_dir()
        self.install(source="first")
        original = self.dest.readlink()
        self.assertEqual(original.parent.name, "codex")
        self.sources[0]["agents"] = ["claude"]
        self.save()
        result = self.install(source="first")
        self.assertEqual([i["agent"] for i in result["items"]], ["claude"])
        self.assertEqual(result["written"], 0)
        self.assertEqual(self.dest.readlink(), original)
        with (self.plain / "SKILL.md").open("a") as out:
            out.write("changed\n")
        self.assertEqual(self.install(source="first")["written"], 1)
        self.assertNotEqual(self.dest.readlink(), original)
        self.assertEqual(self.install(source="first")["written"], 0)
        self.install("--agents", "codex", source="first", rc=2)

    def test_shared_skills_dir_adopts_one_legacy_link(self):
        self.set_up_shared_skills_dir()
        (self.plain / "skill.json").write_text(json.dumps({
            "name": "sample", "kind": "shared", "targets": ["claude", "codex"],
        }))
        self.invoke("--repo-root", str(self.one), "install", "--home", str(self.home),
                    "--agents", "codex", "--mode", "symlink")
        old = self.dest.readlink()
        self.assertEqual(self.install("--force", source="first", rc=1)["written"], 0)
        self.assertEqual(self.dest.readlink(), old)
        result = self.install("--adopt", source="first")
        self.assertEqual(result["counts"], {"new": 0, "update": 1, "unchanged": 1, "conflict": 0})
        self.assertTrue(old.is_dir())
        self.assertEqual(self.dest.readlink().parent.name, "codex")
        self.assertEqual(cli.marker(self.dest)["source"]["id"], "first")
        self.assertEqual(self.install(source="first")["counts"]["unchanged"], 2)

    def test_distinct_skills_dirs_cannot_claim_each_others_snapshots(self):
        self.set_up_shared_skills_dir()
        self.assertEqual(self.install(source="first")["written"], 1)
        target = self.dest.readlink()
        self.dest.parent.unlink()
        self.dest.parent.mkdir()
        self.dest.symlink_to(target)
        for missing in (False, True):
            if missing:
                shutil.rmtree(target)
            result = self.install("--force", "--adopt", source="first", rc=1)
            self.assertEqual(result["written"], 0)
            conflict = next(i for i in result["items"] if i["agent"] == "claude")
            self.assertIn("snapshot for codex", conflict["reason"])
            self.assertIn("move this link outside", conflict["reason"])
            self.assertEqual(self.dest.readlink(), target)
            self.assertEqual(target.exists(), not missing)
        (self.home / ".claude/skills/sample").rename(self.base / "saved-link")
        self.assertEqual(self.install(source="first")["written"], 2)
        self.assertEqual(self.install(source="first")["counts"]["unchanged"], 2)

    def test_shared_skills_dir_refuses_different_rendered_outputs(self):
        self.set_up_shared_skills_dir()
        (self.plain / "skill.json").write_text(json.dumps({
            "name": "sample", "kind": "per-agent", "targets": ["codex", "claude"],
        }))
        (self.plain / "common").mkdir()
        (self.plain / "common/SKILL.common.md").write_text("For {{AGENT}}")
        (self.plain / "targets").mkdir()
        for agent in ("codex", "claude"):
            (self.plain / f"targets/{agent}.md").write_text(
                "---\nname: sample\ndescription: Test\n---\n{{COMMON}}\n")
        result = self.install("--force", source="first", rc=1)
        self.assertEqual(result["written"], 0)
        self.assertIn("different content", result["items"][1]["reason"])
        self.assertFalse(self.dest.is_symlink())
        self.install("--agents", "codex", source="first")
        result = self.install("--agents", "claude", source="first", rc=1)
        self.assertIn("Include both agents", result["items"][0]["reason"])
        self.sources[0]["targets"] = {"sample": ["claude"]}
        self.save()
        original = self.dest.readlink()
        for options in ([], ["--agents", "claude", "--force"]):
            report = self.install(*options, source="first", rc=1)
            self.assertEqual(report["written"], 0)
            reason = report["items"][0]["reason"]
            self.assertIn("codex is not an eligible target", reason)
            self.assertIn("Separate the skills directories", reason)
            self.assertNotIn("Include both agents", reason)
            self.assertEqual(self.dest.readlink(), original)

    def test_restore_stops_if_snapshot_returns_during_install(self):
        self.install(source="second")
        old = self.link.readlink()
        shutil.rmtree(old)
        write = Item.write

        def concurrent_restore(item):
            old.mkdir()
            (old / "notes").write_text("restored by someone else")
            write(item)

        with patch.object(Item, "write", concurrent_restore):
            result = self.install("--force", source="second", rc=1)
        self.assertEqual(result["written"], 0)
        self.assertEqual((self.link / "notes").read_text(), "restored by someone else")

    def test_retry_after_partial_install(self):
        write = Item.write

        def fail_second(item):
            if item.source == "second":
                raise OSError("simulated failure")
            write(item)

        with patch.object(Item, "write", fail_second):
            self.install(rc=1)
        self.assertTrue(self.dest.is_dir())
        self.assertFalse(self.link.exists())
        self.assertEqual(self.install()["written"], 1)
        self.assertEqual(self.install()["written"], 0)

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
        self.assertIn("second/another", report["error"])
        self.assertIn("frontmatter name", report["error"])
        self.assertNotIn("private-example-token", str(report))
        self.assertFalse(self.dest.exists())

    def test_diagnostics_identify_the_input_without_echoing_its_contents(self):
        self.registry.write_text('{"private-setting":')
        error = self.install(rc=2)["error"]
        self.assertIn(str(self.registry), error)
        self.assertIn("line 1", error)
        self.assertNotIn("private-setting", error)
        self.sources[0]["targets"]["removed"] = ["codex"]
        self.save()
        error = self.install(rc=2)["error"]
        for token in ("first", "removed", "targets"):
            self.assertIn(token, error)
        del self.sources[0]["targets"]["removed"]
        self.save()
        manifest = self.plain / "skill.json"
        for data in ('{"private-setting":', '{"name": "private-setting"}'):
            manifest.write_text(data)
            error = self.install(rc=2)["error"]
            self.assertIn("first/sample", error)
            self.assertIn("skill.json", error)
            self.assertNotIn("private-setting", error)
        manifest.unlink()
        (self.one / "skills/stale/__pycache__").mkdir(parents=True)
        error = self.install(rc=2)["error"]
        self.assertIn("first/stale", error)
        self.assertIn("SKILL.md", error)

    def test_plain_skill_name_error_identifies_the_directory(self):
        plain(self.one, "Build_Report")
        error = self.install(source="first", rc=2)["error"]
        self.assertIn("first/Build_Report", error)
        self.assertIn("lowercase", error)
        self.assertNotIn("skill.json", error)

    def test_private_validation_errors_omit_body_and_code(self):
        for body, reason in (("bad private-value", "frontmatter"), ("[x](private-value)", "link"),
                             ("{{PRIVATE_VALUE}}", "placeholder"), ("", "Python")):
            text = "---\nname: sample\ndescription: Test\n---\n" + body
            if reason == "frontmatter":
                text = "---\n" + body + "\n---\n"
            if not body:
                (self.plain / "bad.py").write_text("print('private-value'\n")
            (self.plain / "SKILL.md").write_text(text)
            error = self.install(rc=2)["error"]
            self.assertIn("first/sample", error)
            self.assertIn(reason, error)
            self.assertNotIn("private-value", error.lower().replace("_", "-"))
            self.assertNotIn("private-value", self.stderr.lower().replace("_", "-"))

    def test_private_compile_warnings_and_data_links_are_quiet(self):
        (self.plain / "example.py").write_text('x = 1\nif x is "private-code": pass\n')
        skill = self.plain / "SKILL.md"
        skill.write_text(skill.read_text() + "[a](data:,short)\n![b](DATA:image/png;base64," + "a" * 4500 + ")\n")
        with warnings.catch_warnings():
            warnings.simplefilter("always")
            filters = warnings.filters[:]
            output = self.invoke("--source", "first", "validate", "--home", str(self.home))
            self.assertEqual(self.stderr, "")
            self.assertNotIn("private-code", output)
            report = self.install("--dry-run", source="first")
            self.assertEqual(self.stderr, "")
            self.assertNotIn("private-code", str(report))
            self.assertEqual(warnings.filters, filters)

    def test_uncheckable_link_does_not_echo_the_target(self):
        skill = self.plain / "SKILL.md"
        skill.write_text(skill.read_text() + "[x](private-value" + "x" * 350 + ")\n")
        text = self.invoke("--source", "first", "validate", "--home", str(self.home), rc=2)
        error = self.install(source="first", rc=2)["error"]
        for message in (text, error, self.stderr):
            self.assertIn("first/sample", message)
            self.assertIn("relative link", message)
            self.assertNotIn("private-value", message)

    def test_indented_metadata_and_wrapped_description(self):
        text = ("---\nmetadata:\n  name: nested\n  more:\n    version: 1\nname: sample\n"
                "description: Use when inspecting\n  local files.\n---\n# Example\n")
        (self.plain / "SKILL.md").write_text(text)
        self.install(source="first")
        self.assertEqual((self.dest / "SKILL.md").read_text(), text)
        self.assertEqual(cli.parse_frontmatter(text)["description"], "Use when inspecting local files.")
        for missing in ("name: sample\n", "description: Use when inspecting\n  local files.\n"):
            (self.plain / "SKILL.md").write_text(text.replace(missing, ""))
            self.install(source="first", rc=2)

    def test_unindented_list_and_quoted_multiline_description(self):
        for quote in ("'", '"'):
            text = ("---\nallowed-tools:\n- Read\n# comment\n- Write\nmetadata:\n- name: nested\n"
                    "  description: nested\nname: sample\n"
                    f"description: {quote}Use with a\n  context: test{quote}\n---\n# Example\n")
            (self.plain / "SKILL.md").write_text(text)
            self.assertEqual(cli.parse_frontmatter(text),
                             {"name": "sample", "description": "Use with a context: test"})
            self.install(source="first")
            self.assertEqual((self.dest / "SKILL.md").read_text(), text)

    def test_quoted_description_on_next_line_or_with_escaped_quotes(self):
        for value in ('\n  "Use when: test"', " 'Use ''deploy''\n  when: test'",
                      ' "Use \\"deploy\\"\n  when: test"', ' # note\n  "Use\n  when: test" # end'):
            with self.subTest(value=value):
                text = f"---\nname: sample\ndescription:{value}\n---\n"
                (self.plain / "SKILL.md").write_text(text)
                self.assertTrue(cli.parse_frontmatter(text)["description"].endswith("when: test"))
                self.install(source="first")
                self.assertEqual((self.dest / "SKILL.md").read_text(), text)

    def test_frontmatter_comments_preserve_hashes_inside_values(self):
        for value, expected in (
            ("Use C# and docs#section  # note", "Use C# and docs#section"),
            ("Use\n  C#  # note: text", "Use C#"),
            (">- # folded\n  Use when: testing # part of the value", "Use when: testing # part of the value"),
            ("| # literal\n  # heading\n  text", "# heading\ntext"),
            ('"Use # tags" # note', "Use # tags"),
            ("# note\n  'Use # tags' # another note", "Use # tags"),
        ):
            with self.subTest(value=value):
                text = f"---\nname: sample  # skill name\ndescription: {value}\n---\n# Example\n"
                (self.plain / "SKILL.md").write_text(text)
                self.assertEqual(cli.parse_frontmatter(text), {"name": "sample", "description": expected})
                self.install(source="first")
                self.assertEqual((self.dest / "SKILL.md").read_text(), text)

    def test_unescaped_quote_reports_the_problem_without_echoing_text(self):
        for value in ("'Don't print private-value'", '"Use "private-value" now"'):
            (self.plain / "SKILL.md").write_text(f"---\nname: sample\ndescription: {value}\n---\n")
            error = self.install(source="first", rc=2)["error"]
            self.assertIn("unexpected text after frontmatter description quote at line 3", error)
            self.assertNotIn("private-value", error + self.stderr)

    def test_doubled_single_quote_does_not_close_the_description(self):
        for value, line in (("'Use ''private-value''", 3),
                            ("\n  'Use ''private-value''", 4),
                            ("'Use when the user says\n  ''private-value'' and\n  testing.", 3)):
            with self.subTest(value=value):
                skill = self.plain / "SKILL.md"
                skill.write_text(f"---\nname: sample\ndescription: {value}\n---\n")
                error = self.install(source="first", rc=2)["error"]
                self.assertIn(f"unclosed frontmatter description quote at line {line}", error)
                self.assertNotIn("private-value", error + self.stderr)
                skill.write_text(f"---\nname: sample\ndescription: {value}'\n---\n")
                self.install("--dry-run", source="first")

    def test_bad_frontmatter_identifies_line_without_contents(self):
        for fields, line in (("private-value", 3), ("name: private-value", 3),
                             ("description:\n- private-value", 4),
                             ("description: test\n  nested: private-value", 4),
                             ('description: "done"\n  nested: private-value', 4),
                             ('description: "private-value\\"', 3),
                             ('description: "test\n  private-value', 3)):
            with self.subTest(fields=fields):
                (self.plain / "SKILL.md").write_text(f"---\nname: sample\n{fields}\n---\n")
                error = self.install(source="first", rc=2)["error"]
                self.assertIn(f"line {line}", error)
                self.assertNotIn("private-value", error + self.stderr)

    def test_missing_or_empty_registry_is_visible_on_combined_commands(self):
        self.sources.clear()
        self.save()
        for missing in (False, True):
            if missing:
                self.registry.unlink()
            report = self.install("--dry-run")
            self.assertIn(str(self.registry), report["notes"]["sources"])
            for op in ("list", "validate"):
                out, err = io.StringIO(), io.StringIO()
                with redirect_stdout(out), redirect_stderr(err):
                    self.assertEqual(cli.main([op, "--all-sources", "--home", str(self.home)]), 0)
                self.assertIn(str(self.registry), err.getvalue())
                self.assertNotIn(str(self.registry), out.getvalue())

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

    def test_per_agent_failure_identifies_only_the_source_skill_and_agent(self):
        template = self.one / "skills/notes"
        (template / "common").mkdir(parents=True)
        (template / "targets").mkdir()
        (template / "skill.json").write_text(json.dumps({
            "name": "notes", "kind": "per-agent", "targets": ["codex", "claude"],
        }))
        (template / "common/SKILL.common.md").write_text("Common")
        (template / "targets/codex.md").write_text("---\nname: notes\ndescription: Notes\n---\n")
        for data, reason in ((b'"Use" private-value', "quote at line 3"),
                             (b'# private-value', "description is empty"),
                             (b'\xff', "UTF-8")):
            (template / "targets/claude.md").write_bytes(b"---\nname: notes\ndescription: " + data + b"\n---\n")
            error = self.install(source="first", rc=2)["error"]
            for message in (error, self.stderr):
                self.assertIn("first/notes (claude)", message)
                self.assertIn(reason, message)
                self.assertNotIn("private-value", message)
                self.assertNotIn(str(self.one), message)
                self.assertNotIn("SKILL.md", message)
            self.assertFalse((self.home / ".codex/skills/notes").exists())

    def test_profile_conflict_blocks_other_sources(self):
        profile = self.home / ".local/share/agy-profiles/primary/.gemini/config/skills/another"
        profile.mkdir(parents=True)
        for flags in ([], ["--force"]):
            result = self.install(*flags, rc=1)
            conflict, = [i for i in result["items"] if i["status"] == "conflict"]
            self.assertNotIn("--force", conflict["reason"])
            self.assertIn("move", conflict["reason"])
            self.assertTrue(profile.is_dir() and not profile.is_symlink())
        self.assertFalse(self.dest.exists())
        self.assertFalse(self.link.exists())

    def test_snapshot_redirection_is_rejected(self):
        state = self.home / STATE
        state.mkdir(parents=True)
        (state / "second").symlink_to(self.base)
        self.install("--force", rc=1)
        self.assertFalse((self.base / "linked").exists())
        self.assertFalse(self.dest.exists())
