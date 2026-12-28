"""Keep the documentation true: links resolve, names exist, and the first steps work as shown."""

from __future__ import annotations

import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import tempfile
import unittest

REPO_ROOT = Path(__file__).resolve().parent.parent
# Links in skills/ are checked in the built bundles by `skills_cli.py validate`.
PAGES = [*REPO_ROOT.glob("*.md"), *(p for name in ("docs", "examples", "rules") for p in (REPO_ROOT / name).rglob("*.md"))]
FENCE = re.compile(r"^ *```(\w*)\n(.*?)^ *```$", re.M | re.S)


def anchors(page: Path) -> set[str]:
    """The anchors that GitHub gives to a page's headings."""
    text = FENCE.sub("", page.read_text(encoding="utf-8"))
    titles = re.findall(r"^#+ (.+)$", text, re.M)
    return {re.sub(r"[^\w\- ]", "", t.strip().lower()).replace(" ", "-") for t in titles}


class DocsTests(unittest.TestCase):
    def test_links_resolve(self) -> None:
        broken = []
        for page in PAGES:
            text = FENCE.sub("", page.read_text(encoding="utf-8"))
            for target in re.findall(r"\]\(([^)\s]+)\)", text):
                path, _, anchor = target.partition("#")
                if "://" in target:
                    continue
                dest = (page.parent / path) if path else page
                if not dest.exists() or (anchor and anchor not in anchors(dest)):
                    broken.append(f"{page.relative_to(REPO_ROOT)}: {target}")
        self.assertEqual(broken, [])

    def test_named_targets_and_skills_exist(self) -> None:
        makefile = (REPO_ROOT / "Makefile").read_text(encoding="utf-8")
        text = "\n".join(p.read_text(encoding="utf-8") for p in PAGES)
        targets = set(re.findall(r"(?:^|`)make ([a-z][a-z-]*)", text, re.M))
        self.assertIn("install-dry-run", targets)
        self.assertEqual([t for t in targets if f"\n{t}:" not in makefile], [])
        table = (REPO_ROOT / "README.md").read_text(encoding="utf-8").split("## What works", 1)[1].split("\n## ", 1)[0]
        skills = {p.parent.name for p in (REPO_ROOT / "skills").glob("*/skill.json")}
        self.assertEqual({s for s in skills if f"`{s}`" not in table}, set())

    def test_readme_quotes_the_demo(self) -> None:
        quoted = re.search(r"```text\n(3\. .*?)```", (REPO_ROOT / "README.md").read_text(encoding="utf-8"), re.S)
        self.assertIn(quoted.group(1), (REPO_ROOT / "examples/hub-demo/README.md").read_text(encoding="utf-8"))

    def copy_repo(self, repo: Path, home: Path) -> None:
        """Copy the tools, and make the login user's home, which the hub uses whatever HOME says, the sandbox."""
        for name in ("agent_hub", "examples", "skills", "tools"):
            shutil.copytree(REPO_ROOT / name, repo / name, ignore=shutil.ignore_patterns("__pycache__"))
        security = repo / "agent_hub/security.py"
        code, found = re.subn(r"pwd\.getpwuid\(os\.getuid\(\)\)\.pw_dir", lambda _: repr(str(home)), security.read_text(encoding="utf-8"))
        self.assertEqual(found, 1)
        security.write_text(code, encoding="utf-8")

    def run_steps(self, steps: list[str], home: Path, cwd: Path) -> list[tuple[str, int]]:
        """Run documented commands in one shell. Returns each step's output and exit status."""
        script = f'[ "$HOME" = "{home}" ] || exit 99\n' + "".join(f"{code}echo @@$?\n" for code in steps)
        scratch = home.parent / "temporary files"
        scratch.mkdir(exist_ok=True)
        env = {"HOME": str(home), "PATH": os.environ.get("PATH", "/usr/bin:/bin"), "TMPDIR": str(scratch)}
        proc = subprocess.run(
            ["bash", "-c", script], cwd=cwd, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=120
        )
        results = re.findall(r"(.*?)^@@(\d+)\n", proc.stdout, re.M | re.S)
        self.assertEqual(len(results), len(steps), proc.stdout)
        self.assertEqual(list(scratch.iterdir()), [], "the trial left temporary files behind")
        return [(output, int(status)) for output, status in results]

    def test_getting_started_works_as_shown_and_leaves_nothing(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        home, repo = root / "home", root / "repo"
        self.copy_repo(repo, home)
        for name in (".codex/config.toml", ".codex/skills/own/SKILL.md", ".local/bin/other", ".local/state/other/data"):
            (home / name).parent.mkdir(parents=True, exist_ok=True)
            (home / name).write_text("mine", encoding="utf-8")

        def files() -> dict[str, bytes]:
            return {str(p.relative_to(home)): p.read_bytes() for p in home.rglob("*") if p.is_file()}

        before = files()
        blocks = FENCE.findall((REPO_ROOT / "docs/getting-started.md").read_text(encoding="utf-8"))
        steps = [(code, blocks[i + 1][1] if blocks[i + 1 : i + 2] and blocks[i + 1][0] == "text" else None)
                 for i, (kind, code) in enumerate(blocks) if kind == "sh"]
        self.assertGreater(len(steps), 8)
        results = self.run_steps([code for code, _ in steps], home, repo)
        for (code, expected), (output, status) in zip(steps, results):
            trial = re.escape(str(root / "temporary files")) + r"/agent-skills\.[a-zA-Z0-9]{10}"
            shown = re.sub(r"\b(lck|tsk)_\w+", r"\1_...", re.sub(trial, "$demo_home", output))
            with self.subTest(step=code):
                self.assertEqual(status, 11 if expected and "E_LOCK_CONFLICT" in expected else 0, output)
                if expected is not None:
                    self.assertEqual(shown, expected, "update docs/getting-started.md")
        everything = "".join(output for output, _ in results)
        self.assertIn("Demo passed.", everything)
        self.assertIn('"healthy": true', everything)
        self.assertIn("Done: 2 new, 0 updated, 0 unchanged.", everything)
        self.assertEqual(files(), before)
        self.assertEqual(list(repo.rglob("__pycache__")), [])

    def readme_setup(self, *, profile: bool = False) -> tuple[Path, Path, Path, list[str]]:
        """Use the README's shell blocks intact, as a reader pasting them into Bash would."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        login, repo = root / "login home", root / "repo"
        home = root / "profile" if profile else login
        self.copy_repo(repo, login)
        (home / ".codex").mkdir(parents=True)
        page = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
        section = page.split("## Set it up", 1)[1].split("\n## ", 1)[0]
        return repo, login, home, [code for kind, code in FENCE.findall(section) if kind == "sh"]

    def other_launcher(self, home: Path) -> Path:
        """Leave a marker if setup invokes an unrelated command, even if it exits successfully."""
        launcher = home / ".local/bin/agent-hub"
        launcher.parent.mkdir(parents=True)
        launcher.write_text('#!/bin/sh\ntouch "$HOME/other-called"\n', encoding="utf-8")
        launcher.chmod(0o755)
        return home / "other-called"

    def test_readme_preview_changes_nothing(self) -> None:
        repo, login, home, blocks = self.readme_setup(profile=True)
        self.assertEqual(len(blocks), 2, "expected a preview and a separate installation block")
        preview, _ = blocks
        (output, status), = self.run_steps([preview], home, repo)
        self.assertEqual(status, 0, output)
        self.assertIn(f"{login}/.local/bin/agent-hub", output)
        self.assertIn(f"{home}/.codex/skills/hub-coord", output)
        self.assertEqual(list(repo.rglob("__pycache__")), [])
        self.assertFalse(login.exists())
        self.assertEqual(list(home.rglob("*")), [home / ".codex"])

    def test_readme_setup_leaves_a_working_hub(self) -> None:
        repo, _, home, blocks = self.readme_setup()
        setup = blocks[-1]
        first_task = '"$HOME/.local/bin/agent-hub" task create --project notes --title "First task" --actor codex\n'
        count = '"$HOME/.local/bin/agent-hub" task list --project notes | grep -c \'"task_id"\'\n'
        results = self.run_steps([setup, first_task, setup, count], home, repo)
        self.assertEqual([status for _, status in results], [0] * len(results), results)
        self.assertEqual(results[-1][0], "1\n")
        self.assertTrue((home / ".codex/skills/hub-coord/SKILL.md").is_file())

    def test_readme_setup_uses_login_hub_in_a_profile(self) -> None:
        repo, login, home, blocks = self.readme_setup(profile=True)
        marker = self.other_launcher(home)
        doctor = f'{shlex.quote(str(login / ".local/bin/agent-hub"))} doctor\n'
        setup, check = self.run_steps([blocks[-1], doctor], home, repo)
        self.assertFalse(marker.exists())
        self.assertEqual(setup[1], 0, setup)
        self.assertEqual(check[1], 0, check)
        self.assertIn('"healthy": true', check[0])
        self.assertTrue((login / ".local/state/agent-hub/hub.sqlite3").is_file())
        self.assertFalse((home / ".local/state/agent-hub").exists())
        for name in ("hub-coord", "hub-knowledge"):
            self.assertTrue((home / ".codex/skills" / name / "SKILL.md").is_file())

    def test_readme_setup_stops_on_launcher_conflict(self) -> None:
        repo, _, home, blocks = self.readme_setup()
        marker = self.other_launcher(home)
        (output, status), = self.run_steps([blocks[-1]], home, repo)
        self.assertFalse(marker.exists())
        self.assertEqual(status, 1, output)
        self.assertFalse((home / ".local/state/agent-hub").exists())
        self.assertFalse((home / ".codex/skills").exists())

    def test_readme_setup_stops_if_init_fails(self) -> None:
        repo, _, home, blocks = self.readme_setup()
        state = home / ".local/state/agent-hub"
        state.parent.mkdir(parents=True)
        state.write_text("occupied", encoding="utf-8")
        (output, status), = self.run_steps([blocks[-1]], home, repo)
        self.assertTrue((home / ".local/bin/agent-hub").is_file())
        self.assertEqual(status, 17, output)
        self.assertEqual(state.read_text(encoding="utf-8"), "occupied")
        self.assertFalse((home / ".codex/skills").exists())

    def test_trial_spares_existing_skills_hub_files_and_profile_links(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        home, repo = root / "home", root / "repo"
        self.copy_repo(repo, home)
        for name in (".codex", ".gemini/config", ".local/lib/agent-hub", ".local/state/agent-hub"):
            (home / name).mkdir(parents=True)
        (home / ".local/state/agent-hub").chmod(0o700)
        for name in ("lib", "state"):
            (home / f".local/{name}/agent-hub/notes.txt").write_text("keep me")
        for profile in ("primary", "secondary"):
            links = home / f".local/share/agy-profiles/{profile}/.gemini/config/skills"
            links.mkdir(parents=True)
            (links / "mine").symlink_to(home / ".codex")
        installed = self.run_steps(
            ['python3 tools/skills_cli.py install --agents codex --skills hub-coord\n'], home, repo
        )
        self.assertEqual(installed[0][1], 0)

        def entries():
            return {p: os.readlink(p) if p.is_symlink() else p.read_bytes() if p.is_file() else None
                    for p in home.rglob("*")}

        before = entries()
        page = (REPO_ROOT / "docs/getting-started.md").read_text()
        steps = [code for kind, code in FENCE.findall(page) if kind == "sh"]
        results = self.run_steps(steps, home, repo)
        for output, code in results:
            self.assertEqual(code, 11 if output.startswith("ERROR [E_LOCK_CONFLICT]") else 0, output)
        self.assertEqual(sorted(entries()), sorted(before))
        self.assertEqual(entries(), before)
        self.assertTrue(all(p.exists() for p in before))

    def test_removal_listing_only_shows_managed_skills(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        home = Path(tmp.name).resolve() / "home"
        ours, own = home / ".claude/skills/hub-coord", home / ".codex/skills/hub-coord"
        for folder in (ours, own):
            folder.mkdir(parents=True)
            (folder / "SKILL.md").write_text("x", encoding="utf-8")
        (ours / ".managed-by-agent-skills").write_text("{}", encoding="utf-8")

        guide = (REPO_ROOT / "docs/installation.md").read_text(encoding="utf-8")
        listing = next(code for _, code in FENCE.findall(guide.split("## Removing", 1)[1]))
        self.assertEqual(self.run_steps([listing], home, home), [(f"{ours}/.managed-by-agent-skills\n", 0)])

        self.assertTrue(ours.exists() and own.exists())


if __name__ == "__main__":
    unittest.main()
