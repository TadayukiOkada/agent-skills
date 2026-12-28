"""End-to-end CLI tests: lease ownership, confidentiality of input files, and the token cache.

These run `python -m agent_hub` as separate processes, because the defects they guard against
sat in the CLI layer and were invisible to tests that call the Python API directly.
"""

from __future__ import annotations

from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from agent_hub.cli import main as hub_main  # noqa: E402
from agent_hub.db import open_connection  # noqa: E402
from agent_hub.errors import (  # noqa: E402
    EXIT_CONFLICT,
    EXIT_FENCING,
    EXIT_NOT_FOUND,
    EXIT_OK,
    EXIT_SECURITY,
    EXIT_VALIDATION,
    HubError,
)
from agent_hub.security import read_checked_text  # noqa: E402

HANDOFF_PAYLOAD = {
    "completed": ["x"],
    "next_steps": ["y"],
    "open_decisions": [],
    "unverified": [],
    "changed_paths": ["a.py"],
}

# Denies anything at or below $STUB_DENY for `--for agents`; `--for publish` follows $STUB_PUBLISH.
CHECKER = """#!{python}
import os, sys, time
time.sleep(float(os.environ.get("STUB_SLEEP", "0")))
purpose, paths = sys.argv[2], sys.argv[3:]
if purpose == "publish":
    mode = os.environ.get("STUB_PUBLISH", "private")
    if mode == "crash":
        raise SystemExit("checker broke")  # exit 1 with nothing on stdout
    if mode == "usage":
        print("usage: checker check\\n  --for PURPOSE")
        sys.exit(1)
    if mode == "public":
        sys.exit(0)
    print("CONFIDENTIAL", *paths)
    print("  inside /private (stub)")
    sys.exit(1)
deny = os.environ.get("STUB_DENY")
hit = False
for raw in paths:
    path = os.path.realpath(raw)
    if deny and (path == deny or path.startswith(deny + os.sep)):
        print("LOCAL-ONLY", raw)
        print("  inside", deny, "(stub)")
        hit = True
    elif deny and deny.startswith(path + os.sep):
        print("LOCAL-ONLY", raw)
        print("  contains", deny, "(stub)")
        hit = True
sys.exit(1 if hit else 0)
"""


class HubCliTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name).resolve()
        self.state_dir = self.root / "state"
        self.home = self.root / "home"
        self.home.mkdir()
        self.private = self.root / "private"
        self.private.mkdir()
        checker = self.root / "checker.py"
        checker.write_text(CHECKER.format(python=sys.executable), encoding="utf-8")
        checker.chmod(0o755)
        self.env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": str(self.home),
            "PYTHONPATH": str(REPO_ROOT),
            "PYTHONDONTWRITEBYTECODE": "1",
            "AGENT_HUB_STATE_DIR": str(self.state_dir),
            "AGENT_HUB_DISABLE_AUTO_BACKUP": "1",
            "AGENT_HUB_CONFIDENTIAL_CMD": str(checker),
            "STUB_DENY": str(self.private),
        }
        self.ok("init")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    # -- helpers ---------------------------------------------------------------------

    def hub(self, *args: str, **env: str) -> tuple[int, dict]:
        proc = subprocess.run(
            [sys.executable, "-B", "-m", "agent_hub", *args],
            env={**self.env, **env},
            cwd=self.root,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=60,
        )
        try:
            return proc.returncode, json.loads(proc.stdout)
        except ValueError:
            self.fail(f"no JSON from {args}: exit {proc.returncode}\n{proc.stdout}\n{proc.stderr}")

    def ok(self, *args: str, **env: str) -> dict:
        code, out = self.hub(*args, **env)
        self.assertEqual((code, out["code"]), (EXIT_OK, "OK"), out.get("error"))
        return out

    def refused(self, exit_code: int, *args: str, **env: str) -> dict:
        code, out = self.hub(*args, **env)
        self.assertEqual(code, exit_code, out)
        self.assertFalse(out["ok"])
        return out

    def new_task(self, title: str = "t", actor: str = "claude") -> str:
        return self.ok("task", "create", "--project", "DEMO", "--title", title, "--actor", actor)["data"]["task_id"]

    def claim(self, scope: str = "resource:demo", ttl: int | None = None) -> tuple[str, str]:
        task = self.new_task()
        extra = ["--ttl", str(ttl)] if ttl else []
        out = self.ok("task", "claim", task, "--agent", "claude", "--session", "s1", "--scope", scope, *extra)
        return task, out["data"]["lease_token"]

    def assert_still_held(self, task: str) -> None:
        shown = self.ok("task", "show", task)["data"]
        self.assertEqual((shown["status"], shown["owner_agent"], shown["owner_session"]), ("claimed", "claude", "s1"))
        self.assertEqual(len(shown["active_locks"]), 1)

    # -- lease ownership ---------------------------------------------------------------

    def test_non_holder_cannot_use_the_cached_token(self) -> None:
        task, _ = self.claim()
        payload = json.dumps(HANDOFF_PAYLOAD)
        for agent, session in (("codex", "s2"), ("codex", "s1"), ("claude", "s2"), ("codex", None), ("claude", None)):
            ses = ["--session", session] if session else []
            attempts = [
                ["task", "release", task, "--actor", agent, *ses],
                ["task", "transition", task, "--to", "done", "--actor", agent, *ses],
                ["task", "transition", task, "--to", "cancelled", "--actor", agent, *ses],
                ["task", "handoff", task, "--from", agent, "--to", "agy", "--subject", "s", "--payload-json", payload, *ses],
            ]
            if session:
                attempts.append(["task", "renew", task, "--agent", agent, *ses])
            for args in attempts:
                with self.subTest(agent=agent, session=session, op=args[1:2] + args[3:5]):
                    if (agent, session) == ("claude", None):  # may be the holder: ask for proof
                        self.assertEqual(self.refused(EXIT_VALIDATION, *args)["code"], "E_VALIDATION")
                    else:
                        self.assertEqual(self.refused(EXIT_FENCING, *args)["code"], "E_NOT_OWNER")
                    self.assert_still_held(task)
        self.assertEqual(self.ok("msg", "inbox", "--for", "agy")["data"]["count"], 0)

    def mcp(self, *calls: tuple[str, dict]) -> list[dict]:
        requests = [
            {"jsonrpc": "2.0", "id": i, "method": "tools/call", "params": {"name": name, "arguments": args}}
            for i, (name, args) in enumerate(calls)
        ]
        proc = subprocess.run(
            [sys.executable, "-B", "-m", "agent_hub", "mcp-serve"], input="".join(json.dumps(r) + "\n" for r in requests),
            env=self.env, cwd=self.root, capture_output=True, text=True, timeout=60,
        )
        return [json.loads(json.loads(line)["result"]["content"][0]["text"]) for line in proc.stdout.splitlines()]

    def test_non_holder_is_refused_over_mcp_too(self) -> None:
        task, token = self.claim()
        for agent, session in (("codex", "s2"), ("claude", "s2"), ("codex", "s1")):
            who = {"task_id": task, "actor": agent, "session": session}
            handoff = {"task_id": task, "from_agent": agent, "to_agent": "agy", "subject": "s", "payload": HANDOFF_PAYLOAD,
                       "session": session}
            calls = [
                ("hub_task_transition", {**who, "to_status": "done"}),
                ("hub_task_transition", {**who, "to_status": "cancelled", "actor_role": "admin"}),
                ("hub_task_transition", {**who, "to_status": "done", "actor_role": "reviewer"}),
                ("hub_task_transition", {**who, "to_status": "done", "lease_token": "guess"}),
                ("hub_task_release", who),
                ("hub_task_release", {**who, "lease_token": "guess"}),
                ("hub_task_renew", {"task_id": task, "agent": agent, "session": session, "lease_token": "guess"}),
                ("hub_task_handoff", {**handoff, "lease_token": "guess", "next_status": "open"}),
                ("hub_task_handoff", handoff),
            ]
            for (name, args), answer in zip(calls, self.mcp(*calls), strict=True):
                with self.subTest(agent=agent, session=session, tool=name, args=sorted(args)):
                    self.assertFalse(answer["ok"], answer)
                    self.assertNotIn(token, json.dumps(answer))
            self.assert_still_held(task)
        self.assertEqual(self.ok("msg", "inbox", "--for", "agy")["data"]["count"], 0)
        done = self.mcp(("hub_task_transition", {"task_id": task, "actor": "claude", "to_status": "done", "lease_token": token}))
        self.assertNotIn("error", done[0])
        self.assertEqual(self.ok("lock", "list")["data"], [])

    def test_id_shown_in_a_conflict_does_not_open_the_lock(self) -> None:
        self.claim()
        other = self.new_task(actor="codex")
        want = ["task", "claim", other, "--agent", "codex", "--session", "s2", "--scope", "resource:demo"]
        out = self.refused(EXIT_CONFLICT, *want)
        self.assertEqual(out["code"], "E_LOCK_CONFLICT")
        shown_id = out["data"]["conflict"]["task_id"]
        refusal = self.refused(EXIT_FENCING, "task", "release", shown_id, "--actor", "codex", "--session", "s2")
        self.assertEqual(refusal["code"], "E_NOT_OWNER")
        self.refused(EXIT_CONFLICT, *want)

    def test_holder_may_omit_the_token_and_anyone_may_present_it(self) -> None:
        task, _ = self.claim()
        self.ok("task", "renew", task, "--agent", "claude", "--session", "s1")
        self.ok("task", "transition", task, "--to", "blocked", "--actor", "claude", "--session", "s1")
        self.ok("task", "transition", task, "--to", "claimed", "--actor", "claude", "--session", "s1")
        self.ok("task", "release", task, "--actor", "claude", "--session", "s1")

        task, _ = self.claim()
        self.ok(
            "task", "handoff", task, "--from", "claude", "--to", "codex", "--subject", "s",
            "--payload-json", json.dumps(HANDOFF_PAYLOAD), "--next-status", "open", "--session", "s1",
        )
        task, token = self.claim()
        self.ok("task", "transition", task, "--to", "done", "--actor", "human", "--token", token)

    def test_unheld_and_unknown_tasks_keep_their_own_errors(self) -> None:
        task = self.new_task()
        self.assertEqual(self.refused(EXIT_FENCING, "task", "release", task, "--actor", "codex")["code"], "E_INVALID_TRANSITION")
        self.assertEqual(self.refused(EXIT_NOT_FOUND, "task", "release", "tsk_none", "--actor", "codex")["code"], "E_NOT_FOUND")
        self.ok("task", "transition", task, "--to", "cancelled", "--actor", "claude")

    def test_standalone_lock_ownership(self) -> None:
        def acquire() -> str:
            return self.ok(
                "lock", "acquire", "--scope-type", "resource", "--scope-key", "ledger",
                "--agent", "claude", "--session", "s1", "--purpose", "edit",
            )["data"]["lock_id"]

        lock = acquire()
        for op in ("renew", "release"):
            for who, exit_code in (
                (["--agent", "codex", "--session", "s2"], EXIT_FENCING),
                (["--agent", "claude", "--session", "s2"], EXIT_FENCING),
                (["--agent", "codex"], EXIT_FENCING),
                (["--agent", "claude"], EXIT_VALIDATION),
            ):
                with self.subTest(op=op, who=who):
                    self.refused(exit_code, "lock", op, lock, *who)
        self.assertEqual(len(self.ok("lock", "list")["data"]), 1)
        self.ok("lock", "renew", lock, "--agent", "claude", "--session", "s1")
        self.ok("lock", "release", lock, "--agent", "claude", "--session", "s1")
        self.assertEqual(self.ok("lock", "list")["data"], [])

        task, _ = self.claim()
        coupled = self.ok("task", "show", task)["data"]["active_locks"][0]["lock_id"]
        for op in ("renew", "release"):
            out = self.refused(EXIT_FENCING, "lock", op, coupled, "--agent", "claude", "--session", "s1")
            self.assertIn("task release", out["error"])
        self.assert_still_held(task)

    def test_admin_role_only_clears_expired_leases(self) -> None:
        task, token = self.claim(ttl=60)
        for status in ("done", "failed", "cancelled", "blocked", "in_review"):
            with self.subTest(to=status):
                self.refused(EXIT_FENCING, "task", "transition", task, "--to", status, "--actor", "codex", "--role", "admin")
                self.assert_still_held(task)
        for held_as in ("blocked", "in_review"):
            self.ok("task", "transition", task, "--to", held_as, "--actor", "claude", "--session", "s1")
            for status in ("cancelled", "failed", "claimed"):
                with self.subTest(held_as=held_as, to=status):
                    self.refused(EXIT_FENCING, "task", "transition", task, "--to", status, "--actor", "codex", "--role", "admin")
            self.ok("task", "transition", task, "--to", "claimed", "--actor", "claude", "--session", "s1")
        self.assert_still_held(task)
        self.ok("task", "transition", task, "--to", "cancelled", "--actor", "human", "--role", "admin", "--token", token)

        expired, _ = self.claim(scope="resource:other", ttl=1)
        time.sleep(1.2)
        out = self.refused(EXIT_FENCING, "task", "transition", expired, "--to", "done", "--actor", "codex", "--session", "s2")
        self.assertIn("--reclaim-expired", out["error"])  # not "wait until it expires"
        out = self.ok("task", "transition", expired, "--to", "cancelled", "--actor", "codex", "--role", "admin")
        self.assertEqual(out["data"]["status"], "cancelled")

    def test_reviewer_still_approves_without_the_token(self) -> None:
        task, _ = self.claim()
        self.refused(EXIT_FENCING, "task", "transition", task, "--to", "done", "--actor", "codex", "--role", "reviewer")
        self.ok("task", "transition", task, "--to", "in_review", "--actor", "claude", "--session", "s1")
        out = self.refused(EXIT_FENCING, "task", "transition", task, "--to", "done", "--actor", "codex", "--session", "s2")
        self.assertIn("--role reviewer", out["error"])
        self.ok("task", "transition", task, "--to", "done", "--actor", "codex", "--role", "reviewer")

    # -- token cache -------------------------------------------------------------------

    def test_parallel_saves_keep_every_token(self) -> None:
        # Claims are serialized by the database, so drive the cache itself to provoke lost updates.
        saver = (
            "import sys; from pathlib import Path; from agent_hub.cli import _save_cached_token as save\n"
            "bad = [w for i in sys.argv[2:] for w in save(Path(sys.argv[1]), i, 'token-' + i)]\n"
            "sys.exit('; '.join(bad) or 0)"
        )
        ids = [f"tsk_{n}" for n in range(400)]
        procs = [
            subprocess.Popen([sys.executable, "-B", "-c", saver, str(self.state_dir), *ids[n::8]],
                             env=self.env, stderr=subprocess.PIPE, text=True)
            for n in range(8)
        ]
        for proc in procs:
            _, err = proc.communicate(timeout=60)
            self.assertEqual(proc.returncode, 0, err)
        cache = self.state_dir / "tokens.json"
        self.assertEqual(json.loads(cache.read_text(encoding="utf-8")), {i: f"token-{i}" for i in ids})
        self.assertEqual(cache.stat().st_mode & 0o777, 0o600)
        self.assertEqual(list(self.state_dir.glob(".tokens-*")), [])

    def test_claim_reports_its_token_when_the_cache_cannot_be_written(self) -> None:
        cache = self.state_dir / "tokens.json"
        cache.write_text("{}", encoding="utf-8")
        cache.chmod(0o644)  # refused by the private-file check
        task = self.new_task()
        out = self.ok("task", "claim", task, "--agent", "claude", "--session", "s1", "--scope", "resource:demo")
        self.assertTrue(any("token" in w for w in out["warnings"]), out["warnings"])
        self.ok("task", "release", task, "--actor", "claude", "--token", out["data"]["lease_token"])
        out = self.ok("lock", "acquire", "--scope-type", "resource", "--scope-key", "ledger", "--agent", "claude",
                      "--session", "s1", "--purpose", "edit")
        self.assertTrue(any("token" in w for w in out["warnings"]), out["warnings"])
        self.ok("lock", "release", out["data"]["lock_id"], "--agent", "claude", "--token", out["data"]["lease_token"])

    # -- confidentiality of input files and branch scopes ----------------------------------

    def _knowledge(self, *extra: str) -> list[str]:
        return ["knowledge", "add", "--project", "DEMO", "--kind", "finding", "--title", "t", "--summary", "s",
                "--actor", "claude", "--confidence", "hypothesis", *extra]

    def _file_commands(self, body: Path, payload: Path, evidence: Path) -> dict[str, list[str]]:
        task, token = self.claim()
        item = self.ok(*self._knowledge("--body", "b"))["data"]["item_id"]
        self.before = self.counts()
        return {
            "add body": self._knowledge("--body-file", str(body)),
            "add evidence": self._knowledge("--body", "b", "--evidence-file", str(evidence)),
            "verify evidence": ["knowledge", "verify", item, "--actor", "claude", "--confidence", "hypothesis",
                                "--evidence-file", str(evidence)],
            "supersede body": ["knowledge", "supersede", item, "--title", "t", "--summary", "s", "--reason", "r",
                               "--actor", "claude", "--confidence", "hypothesis", "--body-file", str(body)],
            "supersede evidence": ["knowledge", "supersede", item, "--title", "t", "--summary", "s", "--reason", "r",
                                   "--actor", "claude", "--confidence", "hypothesis", "--body", "b2",
                                   "--evidence-file", str(evidence)],
            "artifact": ["artifact", "put", "--project", "DEMO", "--kind", "log_excerpt", "--file", str(body),
                         "--summary", "s", "--actor", "claude"],
            "msg payload": ["msg", "send", "--project", "DEMO", "--type", "handoff", "--from", "claude", "--to", "codex",
                            "--subject", "s", "--payload-file", str(payload)],
            "handoff payload": ["task", "handoff", task, "--from", "claude", "--to", "codex", "--subject", "s",
                                "--token", token, "--payload-file", str(payload)],
        }

    def counts(self) -> dict[str, int]:
        """Rows in every table, so that a refused command that wrote anything at all shows up."""
        con = open_connection(self.state_dir, readonly=True)
        try:
            tables = [r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name")]
            return {t: con.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in tables}
        finally:
            con.close()

    def _write_inputs(self, folder: Path) -> tuple[Path, Path, Path]:
        body, payload, evidence = folder / "body.md", folder / "payload.json", folder / "evidence.json"
        body.write_text("CANARY\n", encoding="utf-8")
        payload.write_text(json.dumps(HANDOFF_PAYLOAD), encoding="utf-8")
        evidence.write_text("[]", encoding="utf-8")
        return body, payload, evidence

    def test_input_files_pass_the_confidentiality_check_first(self) -> None:
        private = self._write_inputs(self.private)
        commands = self._file_commands(*private)
        missing_checker = {"AGENT_HUB_CONFIDENTIAL_CMD": str(self.root / "no-such-checker")}
        for name, args in commands.items():
            for reason, env in (("denied", {}), ("no checker", {**missing_checker, "STUB_DENY": ""})):
                with self.subTest(command=name, reason=reason):
                    out = self.refused(EXIT_SECURITY, *args, **env)
                    self.assertEqual(out["code"], "E_CONFIDENTIALITY_BLOCKED")
                    self.assertNotIn("CANARY", json.dumps(out))
        self.assertEqual(self.counts(), self.before)

        # A link from an allowed folder does not hide a protected file.
        link = self.root / "innocent.md"
        link.symlink_to(private[0])
        self.refused(EXIT_SECURITY, *self._knowledge("--body-file", str(link)))
        self.assertEqual(self.counts(), self.before)

    def test_no_route_opens_without_a_clear_answer_from_the_checker(self) -> None:
        """Every operation on a file or repository, with a checker that is missing, refuses, or never answers."""
        private = self._write_inputs(self.private)
        repo = self.private / "repo"
        repo.mkdir()
        routes = self._file_commands(*private)
        blob = [{"evidence_type": "git_blob", "repo_path": str(repo), "target_paths": ["a"], "verification_outcome": "pass"}]
        digest = [{"evidence_type": "file_hash", "file_paths": [str(private[0])], "verification_outcome": "pass"}]
        routes["git evidence"] = self._knowledge("--body", "b", "--evidence-json", json.dumps(blob))
        routes["file evidence"] = self._knowledge("--body", "b", "--evidence-json", json.dumps(digest))
        routes["canonical ref"] = self._knowledge("--body", "b", "--canonical-ref", str(private[0]))
        task = self.new_task()
        for kind, key in (("path", str(repo / "a")), ("worktree", str(repo)), ("branch", f"{repo}::main")):
            who = ["--agent", "claude", "--session", "s1"]
            routes[f"claim {kind}"] = ["task", "claim", task, *who, "--scope", f"{kind}:{key}"]
            routes[f"lock {kind}"] = ["lock", "acquire", "--scope-type", kind, "--scope-key", key, *who, "--purpose", "p"]
        before = self.counts()

        tools = self.root / "tools"  # a PATH without `site`
        tools.mkdir()
        (tools / "git").symlink_to(shutil.which("git"))
        checker = self.env["AGENT_HUB_CONFIDENTIAL_CMD"]
        real_run = subprocess.run
        asked = []

        def impatient(cmd, **kwargs):
            if cmd[0] in (checker, "site"):
                asked.append(cmd[0])
                kwargs["timeout"] = min(kwargs["timeout"], 0.2 if "STUB_SLEEP" in os.environ else 15)
            return real_run(cmd, **kwargs)

        for reason, env in (
            ("missing", {"AGENT_HUB_CONFIDENTIAL_CMD": "", "PATH": str(tools)}),
            ("refuses", {}),
            ("never answers", {"STUB_DENY": "", "STUB_SLEEP": "5"}),
        ):
            with mock.patch.dict(os.environ, {**self.env, **env}, clear=True), mock.patch(
                "agent_hub.security.subprocess.run", side_effect=impatient
            ):
                for name, args in routes.items():
                    with self.subTest(checker=reason, route=name):
                        asked.clear()
                        out = io.StringIO()
                        with redirect_stdout(out):
                            code = hub_main(args)
                        self.assertEqual((code, json.loads(out.getvalue())["code"]), (EXIT_SECURITY, "E_CONFIDENTIALITY_BLOCKED"))
                        self.assertEqual(asked[:1], ["site" if reason == "missing" else checker])
        self.assertEqual(self.counts(), before)

    def test_allowed_input_files_still_work(self) -> None:
        allowed = self.root / "allowed"
        allowed.mkdir()
        commands = self._file_commands(*self._write_inputs(allowed))
        for name in ("artifact", "add body", "add evidence", "supersede evidence", "msg payload", "handoff payload"):
            with self.subTest(command=name):
                self.ok(*commands[name])

    def test_unusable_input_files_are_reported_as_such(self) -> None:
        put = ["artifact", "put", "--project", "DEMO", "--kind", "other", "--summary", "s", "--actor", "claude", "--file"]
        fifo = self.root / "fifo"
        os.mkfifo(fifo)
        for args in (self._knowledge("--body-file"), put):
            with self.subTest(op=args[:2]):
                self.refused(EXIT_NOT_FOUND, *args, str(self.root / "absent.md"))
                self.refused(EXIT_VALIDATION, *args, str(self.root))
                self.refused(EXIT_VALIDATION, *args, str(fifo))
        binary = self.root / "binary"
        binary.write_bytes(b"\xff\xfe\x00")
        self.refused(EXIT_VALIDATION, *self._knowledge("--body-file", str(binary)))

    def test_slow_checker_blocks_the_file(self) -> None:
        body = self.root / "body.md"
        body.write_text("CANARY\n", encoding="utf-8")
        real_run = subprocess.run
        with mock.patch.dict(os.environ, {**self.env, "STUB_SLEEP": "5"}), mock.patch(
            "agent_hub.security.subprocess.run", side_effect=lambda *a, **kw: real_run(*a, **{**kw, "timeout": 0.2})
        ), self.assertRaises(HubError) as ctx:
            os.environ.pop("AGENT_HUB_CONFIDENTIAL_MODE", None)
            read_checked_text(str(body), option="--body-file")
        self.assertEqual(ctx.exception.code, "E_CONFIDENTIALITY_BLOCKED")

    def test_branch_scope_checks_the_repository_path(self) -> None:
        repo = self.private / "repo"
        repo.mkdir()
        task = self.new_task()
        for scope_args in (
            ["task", "claim", task, "--agent", "claude", "--session", "s1", "--scope", f"branch:{repo}::main"],
            ["task", "claim", task, "--agent", "claude", "--session", "s1", "--scope", f"branch:local:{repo}::main"],
            ["lock", "acquire", "--scope-type", "branch", "--scope-key", f"{repo}::main", "--agent", "claude",
             "--session", "s1", "--purpose", "p"],
        ):
            with self.subTest(op=scope_args[:2]):
                self.refused(EXIT_SECURITY, *scope_args)
        self.assertEqual(self.ok("lock", "list")["data"], [])
        # A repository that merely contains a protected folder is fine, as for path and worktree scopes.
        out = self.ok("task", "claim", task, "--agent", "claude", "--session", "s1",
                      "--scope", f"branch:{self.root}::main", "--scope", "branch:host-b:/srv/repo::main")
        self.assertEqual(
            sorted((lk["host_id"], lk["scope_key"]) for lk in out["data"]["active_locks"]),
            [("host-b", "/srv/repo::main"), ("local", f"{self.root}::main")],
        )

    def test_promotion_needs_a_reasoned_refusal_not_just_exit_1(self) -> None:
        item = self.ok(*self._knowledge("--body", "b"))["data"]["item_id"]
        doc = self.root / "FINDINGS.md"
        doc.write_text("# F\n", encoding="utf-8")
        promote = ["knowledge", "promote", item, "--to-doc", str(doc), "--actor", "claude"]
        self.refused(EXIT_SECURITY, *promote, STUB_PUBLISH="crash")
        self.refused(EXIT_SECURITY, *promote, STUB_PUBLISH="usage")
        self.refused(EXIT_SECURITY, *promote, STUB_PUBLISH="public")
        self.ok(*promote, STUB_PUBLISH="private")


if __name__ == "__main__":
    unittest.main()
