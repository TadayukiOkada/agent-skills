"""Model tiers, catalogs and fallback in delegate.py, with fake workers."""

import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
from types import SimpleNamespace
import stat
import subprocess
import tempfile
import unittest
from unittest import mock


REPO_ROOT = Path(__file__).resolve().parent.parent
DELEGATE_PATH = REPO_ROOT / "skills" / "external-agents" / "common" / "scripts" / "delegate.py"

spec = importlib.util.spec_from_file_location("delegate_models", DELEGATE_PATH)
delegate = importlib.util.module_from_spec(spec)
spec.loader.exec_module(delegate)

# A fake agy: lists models on `models`; refuses ids in GONE like the real CLI; answers otherwise.
FAKE_AGY = """#!/usr/bin/env python3
import json, os, sys
args = sys.argv[1:]
offered = os.environ["FAKE_OFFERED"].split(",")
if args and args[-1] == "models":
    print("Fetching available models...")
    for name in offered:
        print(name + "\\t" + name.title())
    raise SystemExit(0)
model = args[args.index("--model") + 1] if "--model" in args else None
with open(os.environ["FAKE_CALLS"], "a") as calls:
    calls.write(str(model) + "\\n")
if model and model not in offered:
    print(f'Error: invalid model selection (--model "{model}"): model {model} is not recognized as a known model', file=sys.stderr)
    raise SystemExit(1)
sys.stdin.read()
print(json.dumps({"event": "result", "result": {"status": "SUCCESS", "response": "done by " + str(model)}}))
"""


def codex_cache(path: Path, models):
    path.write_text(json.dumps({
        "fetched_at": "2026-12-18T08:49:35.3Z",
        "models": [{"slug": slug, "supported_reasoning_levels": [{"effort": e} for e in efforts]}
                   for slug, efforts in models],
    }))


def init_work_repo(path: Path):
    # A linked worktree's pre-push hook exports GIT_DIR. Inheriting it here
    # can reinitialize the caller's repository and set its shared core.bare.
    subprocess.run(["git", "init", "-q", str(path)], check=True, env=delegate._clean_git_env())


class ModelTierTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.env = mock.patch.dict(os.environ, {
            "XDG_CACHE_HOME": str(self.base / "cache"),
            "XDG_STATE_HOME": str(self.base / "state"),
            "FAKE_CALLS": str(self.base / "calls.txt"),
            "FAKE_OFFERED": "new-pro,new-flash",
        })
        self.env.start()
        # Keep fake worker logs in the test fixture, not in the live run area.
        make_dir = tempfile.mkdtemp
        tmp = mock.patch.object(delegate.tempfile, "mkdtemp",
                                side_effect=lambda prefix, dir: make_dir(prefix=prefix, dir=self.base))
        tmp.start()
        self.addCleanup(tmp.stop)
        self.agy = self.base / "fake-agy"
        self.agy.write_text(FAKE_AGY)
        self.agy.chmod(self.agy.stat().st_mode | stat.S_IEXEC)
        self.cache = self.base / "models_cache.json"
        codex_cache(self.cache, [("big-model", ["low", "medium", "high"]), ("small-model", ["low"])])
        self.config_path = self.base / "config.json"
        self.write_config({
            "agy_command": str(self.agy),
            "codex_models_cache": str(self.cache),
            "model_tiers": {
                "agy": {"medium": ["old-flash", "new-flash"], "hard": ["new-pro"], "light": ["old-lite"]},
                "codex": {"hard": ["gone-model@high", "big-model@high"], "light": ["small-model@high", "small-model@low"]},
            },
        })
        self.work = self.base / "work"
        init_work_repo(self.work)
        self.brief = self.base / "brief.md"
        self.brief.write_text("Summarize the repository.")

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def write_config(self, data):
        self.config_path.write_text(json.dumps(data))

    def config(self):
        return delegate.load_host_config(self.config_path)

    def run_main(self, *argv):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()) as err:
            try:
                status = delegate.main(list(argv))
            except SystemExit as exit_:
                status = exit_.code
        return status, out.getvalue(), err.getvalue()

    def events(self):
        path = self.base / "state" / "agent-skills" / "external-agents" / "model-events.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def test_git_init_ignores_inherited_git_dir(self):
        foreign = self.work / ".git" / "worktrees" / "linked"
        target = self.base / "second"
        with mock.patch.dict(os.environ, {"GIT_DIR": str(foreign)}):
            init_work_repo(target)
        self.assertTrue((target / ".git").is_dir())
        self.assertFalse(foreign.exists())

    def test_config_rejects_bad_tier_tables(self):
        for bad in ({"claude": {"medium": ["x@typo"]}},
                    {"agy": {"medium": ["x@high"]}}, {"agy": {"huge": ["x"]}},
                    {"agentiac": {"light": ["x"]}}, {"codex": {"hard": "big-model"}}):
            with self.subTest(bad=bad):
                self.write_config({"model_tiers": bad})
                with self.assertRaises(ValueError):
                    self.config()

    def test_codex_tier_skips_models_and_efforts_not_offered(self):
        config = self.config()
        catalog = delegate.get_catalog("codex", config)
        self.assertEqual(catalog.models, ["big-model", "small-model"])
        offered, missing = delegate.resolve_tier("codex", "hard", config, catalog)
        self.assertEqual(offered, [("big-model", "high")])
        self.assertEqual(missing, [("gone-model", "high")])
        offered, missing = delegate.resolve_tier("codex", "light", config, catalog)
        self.assertEqual(offered, [("small-model", "low")])  # small-model has no high effort
        self.assertEqual(missing, [("small-model", "high")])

    def test_profile_config_catalog_and_worker_env(self):
        settings = self.base / ".config/agent-skills/external-agents/config.json"
        settings.parent.mkdir(parents=True)
        settings.write_text(json.dumps({"model_tiers": {"codex": {"hard": ["model-x@xhigh"]}}}))
        cache = self.base / ".codex/models_cache.json"
        cache.parent.mkdir()
        codex_cache(cache, [("model-x", ["xhigh"])])
        with mock.patch.object(delegate.pwd, "getpwuid", return_value=SimpleNamespace(pw_dir=str(self.base))), \
                mock.patch.dict(os.environ, {}, clear=True):
            for account in ("primary", "secondary"):
                home = str(self.base / ".local/share/agy-profiles" / account)
                os.environ["HOME"] = home
                cfg = delegate.load_host_config()
                self.assertEqual(delegate.tier_candidates("codex", "hard", cfg), [("model-x", "xhigh")])
                self.assertTrue(delegate.get_catalog("codex", cfg).offers("model-x", "xhigh"))
                self.assertEqual(delegate.cache_dir(), self.base / ".cache/agent-skills/external-agents")
                self.assertEqual(delegate.state_dir(), self.base / ".local/state/agent-skills/external-agents")
                self.assertEqual(delegate.worker_env("claude"), {"HOME": home,
                                 "CLAUDE_CONFIG_DIR": str(self.base / ".claude")})
                self.assertEqual(delegate.worker_env("codex"), {"HOME": home, "CODEX_HOME": str(cache.parent)})
                for worker in ("agy", "agentiac"):
                    self.assertEqual(delegate.worker_env(worker), {"HOME": home})
                self.assertEqual(dict(os.environ), {"HOME": home})
            os.environ.update(CODEX_HOME=str(self.base), CLAUDE_CONFIG_DIR="custom")
            self.assertEqual(delegate.worker_env("claude")["CLAUDE_CONFIG_DIR"], "custom")
            self.assertEqual(delegate.get_catalog("codex", cfg).models, ["big-model", "small-model"])
            other = self.base / "other/.local/share/agy-profiles/primary"
            os.environ.update(HOME=str(other), AGY_HOST_HOME=str(self.base))
            self.assertEqual(delegate.external_home(), other)

    def test_claude_effort_at_launch(self):
        self.write_config({"model_tiers": {"claude": {"hard": ["test-model@medium"]}}})
        fake = self.base / "claude"
        fake.write_text('#!/bin/sh\nprintf "%s\\n" "$@" > "$FAKE_CALLS"\necho ok\n')
        fake.chmod(0o700)
        with mock.patch.dict(os.environ, {"PATH": str(self.base) + os.pathsep + os.environ["PATH"]}):
            for options, expected in ((["--model", "test-model", "--effort", "xhigh"], "xhigh"),
                                      (["--tier", "hard"], "medium"),
                                      (["--tier", "hard", "--effort", "max"], "max")):
                status, out, err = self.run_main("claude", "--config", str(self.config_path),
                                                 "--cwd", str(self.work), "--brief", str(self.brief), *options)
                self.assertEqual(status, 0, err)
                args = (self.base / "calls.txt").read_text().splitlines()
                self.assertEqual(args.count("--effort"), 1)
                self.assertEqual(args[args.index("--effort") + 1], expected)
                self.assertIn("--restricted", args)
                self.assertIn("test-model@" + expected, out)

    def test_effort_override_checked_before_selecting_codex_tier(self):
        cfg = self.config()
        catalog = delegate.get_catalog("codex", cfg)
        offered, _ = delegate.resolve_tier("codex", "hard", cfg, catalog, "xhigh")
        self.assertEqual(offered, [])

    def test_agy_catalog_is_cached_and_refreshed(self):
        config = self.config()
        first = delegate.get_catalog("agy", config)
        self.assertEqual(first.models, ["new-pro", "new-flash"])
        os.environ["FAKE_OFFERED"] = "new-pro"
        self.assertEqual(delegate.get_catalog("agy", config).models, ["new-pro", "new-flash"])  # cached
        self.assertEqual(delegate.get_catalog("agy", config, refresh=True).models, ["new-pro"])

    def test_tier_launch_skips_a_model_the_catalog_does_not_list(self):
        status, out, _ = self.run_main("agy", "--cwd", str(self.work), "--brief", str(self.brief),
                                       "--tier", "medium", "--config", str(self.config_path))
        self.assertEqual(status, 0, out)
        self.assertIn("Not offered now, skipped: old-flash", out)
        self.assertIn("Model: agy new-flash (tier medium)", out)
        self.assertEqual((self.base / "calls.txt").read_text().split(), ["new-flash"])
        self.assertIn("launch", [event["event"] for event in self.events()])

    def test_refusal_at_launch_falls_back_to_the_next_candidate(self):
        delegate.get_catalog("agy", self.config())  # cache lists old-flash as offered...
        cache = self.base / "cache" / "agent-skills" / "external-agents" / "catalog-agy-default.json"
        data = json.loads(cache.read_text())
        data["models"].append("old-flash")
        cache.write_text(json.dumps(data))
        # ...but the vendor has dropped it: the worker refuses it, the launcher moves on.
        status, out, _ = self.run_main("agy", "--cwd", str(self.work), "--brief", str(self.brief),
                                       "--tier", "medium", "--config", str(self.config_path))
        self.assertEqual(status, 0, out)
        self.assertEqual((self.base / "calls.txt").read_text().split(), ["old-flash", "new-flash"])
        self.assertIn("refused old-flash as not offered; trying new-flash", out)
        self.assertIn("refused-by-worker", [event["event"] for event in self.events()])
        self.assertNotIn("old-flash", json.loads(cache.read_text())["models"])  # refreshed

    def test_tier_with_nothing_offered_stops_before_launch(self):
        status, _, err = self.run_main("agy", "--cwd", str(self.work), "--brief", str(self.brief),
                                       "--tier", "light", "--config", str(self.config_path))
        self.assertEqual(status, 2)
        self.assertIn("offers none of the light candidates (old-lite)", err)
        self.assertFalse((self.base / "calls.txt").exists())
        self.assertEqual(self.events()[-1]["event"], "no-candidate")

    def test_explicit_model_not_offered_is_refused_before_launch(self):
        status, _, err = self.run_main("agy", "--cwd", str(self.work), "--brief", str(self.brief),
                                       "--model", "old-flash", "--config", str(self.config_path))
        self.assertEqual(status, 2)
        self.assertIn("does not offer old-flash now", err)
        self.assertFalse((self.base / "calls.txt").exists())
        status, out, _ = self.run_main("agy", "--cwd", str(self.work), "--brief", str(self.brief),
                                       "--model", "old-flash", "--skip-model-check",
                                       "--config", str(self.config_path))
        self.assertEqual(status, 1)  # the worker itself refused; no tier, so no fallback
        self.assertIn("no candidate is left", out)

    def test_model_and_tier_are_exclusive(self):
        status, _, _ = self.run_main("agy", "--cwd", str(self.work), "--brief", str(self.brief),
                                     "--tier", "hard", "--model", "new-pro", "--config", str(self.config_path))
        self.assertEqual(status, 2)

    def test_models_report_status_and_new_models(self):
        status, out, _ = self.run_main("models", "--config", str(self.config_path))
        self.assertEqual(status, 1)  # agy light offers nothing
        self.assertIn("medium     new-flash  (fallback)   not offered: old-flash", out)
        self.assertIn("light      NONE offered", out)
        self.write_config({**json.loads(self.config_path.read_text()), "model_tiers": {
            "agy": {"medium": ["new-flash"], "hard": ["new-pro"]},
            "codex": {"hard": ["big-model@high"]},
        }})
        status, out, _ = self.run_main("models", "--check", "--config", str(self.config_path))
        self.assertEqual(status, 0, out)
        self.assertIn("in no tier: small-model", out)
        self.write_config({**json.loads(self.config_path.read_text()), "models_not_used": {"codex": ["small-*"]}})
        status, out, _ = self.run_main("models", "--config", str(self.config_path))
        self.assertNotIn("in no tier", out)
        os.environ["FAKE_OFFERED"] = "new-pro,new-flash,next-pro"
        status, out, _ = self.run_main("models", "--check", "--refresh", "--config", str(self.config_path))
        self.assertIn("NEW on agy: next-pro", out)
        status, out, _ = self.run_main("models", "--json", "--config", str(self.config_path))
        report = json.loads(out)
        self.assertEqual(report["status"], 0)


if __name__ == "__main__":
    unittest.main()
