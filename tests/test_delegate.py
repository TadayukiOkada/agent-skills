"""Tests for skills/external-agents/common/scripts/delegate.py."""

import importlib.util
import json
import os
from pathlib import Path
from unittest import mock
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest


REPO_ROOT = Path(__file__).resolve().parent.parent
DELEGATE_PATH = REPO_ROOT / "skills" / "external-agents" / "common" / "scripts" / "delegate.py"

spec = importlib.util.spec_from_file_location("delegate", DELEGATE_PATH)
delegate = importlib.util.module_from_spec(spec)
spec.loader.exec_module(delegate)


class DelegateTests(unittest.TestCase):
    def test_worker_commands_default_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            run_dir = base / "run"
            run_dir.mkdir()
            plain = base / "plain"
            plain.mkdir()

            # claude read & write
            cmd, stdin = delegate.worker_command(
                SimpleNamespace(worker="claude", mode="read", model="sonnet", thinking=None, effort=None, account=None, cwd=plain, timeout=600),
                "review prompt", run_dir,
            )
            self.assertEqual(cmd[cmd.index("--permission-mode") + 1], "dontAsk")
            self.assertEqual(cmd[cmd.index("--tools") + 1], "Read,Glob,Grep")
            self.assertEqual(cmd[cmd.index("--model") + 1], "sonnet")
            self.assertEqual(stdin, "review prompt")
            self.assertNotIn("--effort", cmd)

            cmd, _ = delegate.worker_command(
                SimpleNamespace(worker="claude", mode="write", model=None, thinking=None, effort=None, account=None, cwd=plain, timeout=600),
                "edit prompt", run_dir,
            )
            self.assertEqual(cmd[cmd.index("--permission-mode") + 1], "acceptEdits")
            self.assertEqual(cmd[cmd.index("--tools") + 1], "Read,Glob,Grep,Edit,Write")

            # codex read & write
            cmd, stdin = delegate.worker_command(
                SimpleNamespace(worker="codex", mode="read", model="model-x", thinking=None, effort="high", account=None, cwd=plain, timeout=600),
                "codex prompt", run_dir,
            )
            self.assertEqual(cmd[:6], ["codex", "exec", "-C", str(plain), "-s", "read-only"])
            self.assertIn("--skip-git-repo-check", cmd)
            self.assertEqual(cmd[cmd.index("-c") + 1], "model_reasoning_effort=high")
            self.assertEqual(cmd[-1], "-")
            self.assertEqual(stdin, "codex prompt")

            cmd, _ = delegate.worker_command(
                SimpleNamespace(worker="codex", mode="write", model=None, thinking=None, effort=None, account=None, cwd=plain, timeout=600),
                "codex write", run_dir,
            )
            self.assertEqual(cmd[cmd.index("-s") + 1], "workspace-write")
            self.assertNotIn("--skip-git-repo-check", cmd)

            # agy default config
            cmd, stdin = delegate.worker_command(
                SimpleNamespace(worker="agy", mode="read", model="flash", thinking=None, effort=None, account=None, cwd=plain, timeout=300),
                "agy prompt", run_dir,
            )
            self.assertEqual(cmd[0], "agy")
            self.assertEqual(cmd[cmd.index("--print-timeout") + 1], "300s")
            settings = json.loads(cmd[cmd.index("--settings") + 1])
            self.assertFalse(settings["allowNonWorkspaceAccess"])
            self.assertIn("write_file(*)", settings["permissions"]["deny"])
            self.assertNotIn("--mode", cmd)
            self.assertEqual(json.loads(stdin)["message"]["content"], "agy prompt")

            cmd, _ = delegate.worker_command(
                SimpleNamespace(worker="agy", mode="write", model=None, thinking=None, effort=None, account=None, cwd=plain, timeout=300),
                "agy edit", run_dir,
            )
            settings = json.loads(cmd[cmd.index("--settings") + 1])
            self.assertNotIn("write_file(*)", settings["permissions"]["deny"])
            self.assertEqual(cmd[cmd.index("--mode") + 1], "accept-edits")

            # agentiac default config
            cmd, stdin = delegate.worker_command(
                SimpleNamespace(worker="agentiac", mode="read", model=None, thinking=None, effort=None, account=None, cwd=plain, timeout=600),
                "local prompt", run_dir,
            )
            self.assertEqual(cmd[cmd.index("--model") + 1], "local-coder")
            self.assertEqual(cmd[cmd.index("--thinking") + 1], "off")
            self.assertEqual(stdin, "")
            self.assertTrue((run_dir / "brief.md").is_file())

    def test_custom_host_config_overrides(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            cfg_path = base / "config.json"
            cfg_path.write_text(
                json.dumps({
                    "default_local_model": "local-any",
                    "local_models": ["local-coder", "local-any", "fast-worker"],
                    "default_thinking": {"fast-worker": "medium", "*": "off"},
                    "agy_command": "agy-wrapper",
                    "agy_accounts": ["alpha", "beta"],
                    "default_agy_account": "alpha",
                    "default_timeout": 900,
                }),
                encoding="utf-8",
            )
            cfg = delegate.load_host_config(cfg_path)
            run_dir = base / "run"
            run_dir.mkdir()
            plain = base / "plain"
            plain.mkdir()

            cmd, _ = delegate.worker_command(
                SimpleNamespace(worker="agentiac", mode="read", model="fast-worker", thinking=None, effort=None, account=None, cwd=plain, timeout=None),
                "p", run_dir, config=cfg,
            )
            self.assertEqual(cmd[cmd.index("--model") + 1], "fast-worker")
            self.assertEqual(cmd[cmd.index("--thinking") + 1], "medium")

            cmd, _ = delegate.worker_command(
                SimpleNamespace(worker="agy", mode="read", model=None, thinking=None, effort=None, account=None, cwd=plain, timeout=None),
                "p", run_dir, config=cfg,
            )
            self.assertEqual(cmd[:2], ["agy-wrapper", "alpha"])
            self.assertEqual(cmd[cmd.index("--print-timeout") + 1], "900s")

    def test_resolve_answer(self):
        with tempfile.TemporaryDirectory() as tmp:
            run_dir = Path(tmp)
            # agy success
            (run_dir / "stdout.log").write_text(
                '{"event":"init"}\n{"event":"result","result":{"status":"SUCCESS","response":"ok answer"}}\n',
                encoding="utf-8",
            )
            self.assertEqual(delegate.resolve_answer("agy", run_dir), "ok answer")
            self.assertEqual((run_dir / "answer.txt").read_text(encoding="utf-8"), "ok answer")

            # agy failure
            (run_dir / "stdout.log").write_text(
                '{"event":"result","result":{"status":"ERROR","response":""}}\n',
                encoding="utf-8",
            )
            with self.assertRaises(ValueError):
                delegate.resolve_answer("agy", run_dir)

            # codex uses -o answer.txt when present, falls back to stdout.log
            (run_dir / "answer.txt").write_text("codex direct", encoding="utf-8")
            (run_dir / "stdout.log").write_text("codex stdout", encoding="utf-8")
            self.assertEqual(delegate.resolve_answer("codex", run_dir), "codex direct")

            (run_dir / "answer.txt").unlink()
            self.assertEqual(delegate.resolve_answer("codex", run_dir), "codex stdout")

            # claude / agentiac
            (run_dir / "stdout.log").write_text("claude answer", encoding="utf-8")
            self.assertEqual(delegate.resolve_answer("claude", run_dir), "claude answer")

    def test_cli_validation_rejections(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            plain = base / "plain"
            plain.mkdir()
            brief = base / "brief.md"
            brief.write_text("do review", encoding="utf-8")
            default_cfg = base / "default_cfg.json"
            default_cfg.write_text("{}", encoding="utf-8")
            wrapper_cfg = base / "wrapper_cfg.json"
            wrapper_cfg.write_text(
                json.dumps({"agy_command": "agy-wrapper", "agy_accounts": ["alpha", "beta"]}),
                encoding="utf-8",
            )

            bad_invocations = [
                ["agentiac", "--config", str(default_cfg), "--cwd", str(plain), "--brief", str(brief), "--model", "unknown-model"],
                ["agy", "--config", str(default_cfg), "--cwd", str(plain), "--brief", str(brief), "--effort", "high"],
                ["agentiac", "--config", str(default_cfg), "--cwd", str(plain), "--brief", str(brief), "--effort", "high"],
                ["codex", "--config", str(default_cfg), "--cwd", str(plain), "--brief", str(brief), "--thinking", "medium"],
                ["codex", "--config", str(default_cfg), "--cwd", str(plain), "--brief", str(brief), "--account", "alpha"],
                ["agy", "--config", str(default_cfg), "--cwd", str(plain), "--brief", str(brief), "--account", "alpha"],
                ["agy", "--config", str(wrapper_cfg), "--cwd", str(plain), "--brief", str(brief), "--account", "gamma"],
                ["codex", "--config", str(default_cfg), "--cwd", "/tmp", "--brief", str(brief), "--mode", "write"],
            ]
            for argv in bad_invocations:
                res = subprocess.run(
                    [sys.executable, "-B", str(DELEGATE_PATH), *argv],
                    capture_output=True, text=True,
                )
                self.assertEqual(res.returncode, 2, f"Expected exit 2 for {argv}, got {res.returncode}: {res.stderr}")

    def test_git_probes_ignore_inherited_git_dir_env(self):
        with tempfile.TemporaryDirectory() as tmp:
            plain = Path(tmp) / "plain"
            plain.mkdir()
            repo = Path(tmp) / "repo"
            clean = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
            subprocess.run(["git", "init", "-q", str(repo)], check=True, capture_output=True, env=clean)
            with mock.patch.dict(os.environ, {"GIT_DIR": str(repo / ".git")}, clear=False):
                self.assertFalse(delegate.is_git_repo(plain))
                self.assertFalse(delegate.linked_worktree_root(plain))


if __name__ == "__main__":
    unittest.main()
