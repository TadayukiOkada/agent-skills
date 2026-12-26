"""Coordination tests: 16-process claim race, coupled leases, fencing, scopes, messages, artifacts."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from agent_hub.coord import (  # noqa: E402
    artifact_get,
    artifact_put,
    lock_acquire,
    lock_check,
    lock_release,
    msg_ack,
    msg_inbox,
    msg_resolve,
    msg_send,
    task_claim,
    task_create,
    task_handoff,
    task_release,
    task_renew,
    task_show,
    task_transition,
)
from agent_hub.db import init_database, open_connection  # noqa: E402
from agent_hub.errors import (  # noqa: E402
    EXIT_CONFLICT,
    EXIT_FENCING,
    EXIT_GPU_LEASE,
    EXIT_VALIDATION,
    HubError,
)
from agent_hub.security import safe_git_env  # noqa: E402


def _git(repo: Path, *args: str) -> str:
    return subprocess.check_output(
        ["git", "-C", str(repo), *args],
        env=safe_git_env(),
        text=True,
    ).strip()


def _make_git_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-b", "main")
    _git(path, "config", "user.email", "test@example.invalid")
    _git(path, "config", "user.name", "Test User")
    (path / "README.md").write_text("# demo\n", encoding="utf-8")
    _git(path, "add", "README.md")
    _git(path, "commit", "-m", "init")
    return path


class AgentHubCoordTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.state_dir = self.root / "state"
        self._old_conf = os.environ.get("AGENT_HUB_CONFIDENTIAL_MODE")
        os.environ["AGENT_HUB_CONFIDENTIAL_MODE"] = "disabled_for_unit_tests"
        init_database(self.state_dir)

    def tearDown(self) -> None:
        if self._old_conf is None:
            os.environ.pop("AGENT_HUB_CONFIDENTIAL_MODE", None)
        else:
            os.environ["AGENT_HUB_CONFIDENTIAL_MODE"] = self._old_conf
        self._tmp.cleanup()

    def test_16_process_parallel_claim_race_with_barrier(self) -> None:
        task = task_create(self.state_dir, project="DEMO", title="Race task", description="", actor="codex")
        barrier = self.root / "go.barrier"
        worker_code = (
            "import json, os, sys, time\n"
            f"sys.path.insert(0, {str(REPO_ROOT)!r})\n"
            "from pathlib import Path\n"
            "from agent_hub.cli import main\n"
            "barrier = Path(sys.argv[1])\n"
            "while not barrier.exists(): time.sleep(0.002)\n"
            "rc = main(sys.argv[2:])\n"
            "sys.exit(rc)\n"
        )
        env = os.environ.copy()
        env["AGENT_HUB_CONFIDENTIAL_MODE"] = "disabled_for_unit_tests"
        env["AGENT_HUB_DISABLE_AUTO_BACKUP"] = "1"
        procs = []
        for idx in range(16):
            p = subprocess.Popen(
                [
                    sys.executable,
                    "-c",
                    worker_code,
                    str(barrier),
                    "--state-dir",
                    str(self.state_dir),
                    "task",
                    "claim",
                    task["task_id"],
                    "--agent",
                    f"worker-{idx}",
                    "--session",
                    f"sess-{idx}",
                    "--ttl",
                    "600",
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                env=env,
            )
            procs.append(p)

        time.sleep(0.35)
        barrier.write_text("go\n", encoding="utf-8")

        codes = []
        winners = []
        for p in procs:
            out, err = p.communicate(timeout=20)
            codes.append(p.returncode)
            payload = json.loads(out)
            if p.returncode == 0:
                winners.append(payload["data"]["owner_agent"])
            else:
                self.assertEqual(p.returncode, EXIT_CONFLICT, f"unexpected rc={p.returncode}, out={out}, err={err}")
                self.assertEqual(payload["code"], "E_ALREADY_CLAIMED")

        self.assertEqual(codes.count(0), 1)
        self.assertEqual(codes.count(EXIT_CONFLICT), 15)
        final = task_show(self.state_dir, task_id=task["task_id"])
        self.assertEqual(final["status"], "claimed")
        self.assertEqual(final["owner_agent"], winners[0])
        self.assertEqual(final["fencing_epoch"], 1)

    def test_atomic_multi_scope_claim_rolls_back_completely_on_second_scope_conflict(self) -> None:
        dir_a = self.root / "dir_a"
        dir_b = self.root / "dir_b"
        dir_a.mkdir()
        dir_b.mkdir()
        lock_acquire(
            self.state_dir,
            scope_type="path",
            scope_key=str(dir_b),
            agent="codex",
            session="s-lock",
            purpose="hold dir_b",
        )
        t = task_create(self.state_dir, project="DEMO", title="Multi scope", description="", actor="claude")
        with self.assertRaises(HubError) as ctx:
            task_claim(
                self.state_dir,
                task_id=t["task_id"],
                agent="claude",
                session="s1",
                scopes=[
                    {"scope_type": "path", "scope_key": str(dir_a)},
                    {"scope_type": "path", "scope_key": str(dir_b)},
                ],
            )
        self.assertEqual(ctx.exception.code, "E_LOCK_CONFLICT")
        # Task must remain open and dir_a must NOT have a leaked lock!
        self.assertEqual(task_show(self.state_dir, task_id=t["task_id"])["status"], "open")
        self.assertTrue(lock_check(self.state_dir, scope_type="path", scope_key=str(dir_a))["clear"])

    def test_coupled_lease_expiry_reclaim_fencing_and_dirty_worktree_warning(self) -> None:
        repo = _make_git_repo(self.root / "repo1")
        t = task_create(self.state_dir, project="DEMO", title="Fenced work", description="", actor="claude")
        claimed, w0 = task_claim(
            self.state_dir,
            task_id=t["task_id"],
            agent="claude",
            session="s1",
            ttl_s=1,
            scopes=[{"scope_type": "worktree", "scope_key": str(repo)}],
        )
        self.assertEqual(w0, [])
        old_token = claimed["lease_token"]
        self.assertNotIn("lease_token", task_show(self.state_dir, task_id=t["task_id"]))

        # Dirty the repo before expiry to verify reclaim warns about uncommitted edits.
        (repo / "README.md").write_text("# dirty\n", encoding="utf-8")
        time.sleep(1.15)

        # Without --reclaim-expired, reclaim must fail with E_ALREADY_CLAIMED.
        with self.assertRaises(HubError) as ctx:
            task_claim(self.state_dir, task_id=t["task_id"], agent="codex", session="s2", reclaim_expired=False)
        self.assertEqual(ctx.exception.code, "E_ALREADY_CLAIMED")

        # Reclaim succeeds, bumps fencing_epoch, rotates token, and warns about dirty worktree.
        reclaimed, warnings = task_claim(
            self.state_dir,
            task_id=t["task_id"],
            agent="codex",
            session="s2",
            ttl_s=600,
            scopes=[{"scope_type": "worktree", "scope_key": str(repo)}],
            reclaim_expired=True,
        )
        self.assertEqual(reclaimed["fencing_epoch"], 2)
        self.assertNotEqual(reclaimed["lease_token"], old_token)
        self.assertTrue(any("uncommitted git changes" in w for w in warnings))

        # Every mutating API with old_token MUST fail with E_FENCING_STALE and leave codex untouched.
        for fn in (
            lambda: task_renew(self.state_dir, task_id=t["task_id"], lease_token=old_token, agent="claude", session="s1"),
            lambda: task_transition(
                self.state_dir, task_id=t["task_id"], to_status="done", actor="claude", lease_token=old_token, session="s1"
            ),
            lambda: task_release(self.state_dir, task_id=t["task_id"], lease_token=old_token, actor="claude", session="s1"),
            lambda: task_handoff(
                self.state_dir,
                task_id=t["task_id"],
                lease_token=old_token,
                from_agent="claude",
                to_agent="agy",
                subject="stale",
                payload={"completed": [], "next_steps": [], "open_decisions": [], "unverified": [], "changed_paths": []},
            ),
        ):
            with self.assertRaises(HubError) as fctx:
                fn()
            self.assertEqual(fctx.exception.exit_code, EXIT_FENCING)
            self.assertEqual(fctx.exception.code, "E_FENCING_STALE")

        state_after = task_show(self.state_dir, task_id=t["task_id"])
        self.assertEqual(state_after["owner_agent"], "codex")
        self.assertEqual(state_after["fencing_epoch"], 2)

    def test_coupled_lock_loss_blocks_task_renew(self) -> None:
        d = self.root / "work"
        d.mkdir()
        t = task_create(self.state_dir, project="DEMO", title="Renew check", description="", actor="agy")
        c, _ = task_claim(
            self.state_dir,
            task_id=t["task_id"],
            agent="agy",
            session="s1",
            ttl_s=600,
            scopes=[{"scope_type": "path", "scope_key": str(d)}],
        )
        # Simulate external/explicit release of the coupled lock.
        lock_release(self.state_dir, lock_id=c["active_locks"][0]["lock_id"], lease_token=c["lease_token"], agent="agy")
        with self.assertRaises(HubError) as ctx:
            task_renew(self.state_dir, task_id=t["task_id"], lease_token=c["lease_token"], agent="agy", session="s1")
        self.assertEqual(ctx.exception.code, "E_FENCING_STALE")

    def test_scope_rules_component_prefix_nested_worktree_remote_host_and_gpu_refusal(self) -> None:
        # 1. /a/b vs /a/bb must NOT collide.
        ab = self.root / "a" / "b"
        abb = self.root / "a" / "bb"
        ab.mkdir(parents=True)
        abb.mkdir(parents=True)
        lock_acquire(self.state_dir, scope_type="path", scope_key=str(ab), agent="claude", session="s1", purpose="p1")
        self.assertTrue(lock_check(self.state_dir, scope_type="path", scope_key=str(abb))["clear"])
        # 2. Cross-type worktree:/a/b vs path:/a/b/sub MUST collide.
        sub = ab / "sub"
        sub.mkdir()
        self.assertFalse(lock_check(self.state_dir, scope_type="worktree", scope_key=str(sub))["clear"])
        # 3. Same-session second lock on same path MUST still collide.
        with self.assertRaises(HubError) as ctx:
            lock_acquire(self.state_dir, scope_type="path", scope_key=str(ab), agent="claude", session="s1", purpose="dup")
        self.assertEqual(ctx.exception.code, "E_LOCK_CONFLICT")

        # 4. Nested linked Git worktree (.trials/wt1 inside main_repo) MUST NOT falsely collide!
        main_repo = _make_git_repo(self.root / "main_repo")
        nested_wt = main_repo / ".trials" / "wt1"
        _git(main_repo, "worktree", "add", "-b", "trial/wt1", str(nested_wt))
        lock_acquire(
            self.state_dir, scope_type="worktree", scope_key=str(main_repo), agent="claude", session="s1", purpose="main"
        )
        self.assertTrue(lock_check(self.state_dir, scope_type="worktree", scope_key=str(nested_wt))["clear"])

        # 5. Remote host vs local host same path MUST NOT collide.
        lock_acquire(
            self.state_dir,
            scope_type="path",
            scope_key="/opt/shared/src",
            host_id="remote-a",
            agent="codex",
            session="s2",
            purpose="remote",
        )
        self.assertTrue(
            lock_check(self.state_dir, scope_type="path", scope_key="/opt/shared/src", host_id="remote-b")["clear"]
        )

        # 6. GPU scope MUST ALWAYS be refused with E_USE_GPU_LEASE (exit 13).
        with self.assertRaises(HubError) as gctx:
            lock_acquire(
                self.state_dir,
                scope_type="host",
                scope_key="host-a:gpu",
                agent="claude",
                session="s1",
                purpose="gpu test",
            )
        self.assertEqual(gctx.exception.exit_code, EXIT_GPU_LEASE)
        self.assertEqual(gctx.exception.code, "E_USE_GPU_LEASE")

    def test_atomic_handoff_reviewer_transition_and_message_idempotency(self) -> None:
        d = self.root / "src"
        d.mkdir()
        t = task_create(self.state_dir, project="DEMO", title="Review flow", description="", actor="claude")
        c, _ = task_claim(
            self.state_dir,
            task_id=t["task_id"],
            agent="claude",
            session="s1",
            scopes=[{"scope_type": "path", "scope_key": str(d)}],
        )
        payload = {
            "completed": ["implemented parser"],
            "next_steps": ["review edge cases"],
            "open_decisions": [],
            "unverified": ["perf"],
            "changed_paths": ["src/parser.py"],
        }
        ho = task_handoff(
            self.state_dir,
            task_id=t["task_id"],
            lease_token=c["lease_token"],
            from_agent="claude",
            to_agent="codex",
            subject="Ready for review",
            payload=payload,
            next_status="in_review",
            idempotency_key="ho-1",
        )
        self.assertFalse(ho["idempotent_replay"])
        self.assertEqual(ho["task"]["status"], "in_review")

        # Reviewer can approve in_review -> done without owner's token, releasing locks atomically!
        done = task_transition(
            self.state_dir,
            task_id=t["task_id"],
            to_status="done",
            actor="codex",
            actor_role="reviewer",
            summary="LGTM",
        )
        self.assertEqual(done["status"], "done")
        self.assertTrue(lock_check(self.state_dir, scope_type="path", scope_key=str(d))["clear"])

        # Structured message validation rejects free-form payload missing required keys.
        with self.assertRaises(HubError) as vctx:
            msg_send(
                self.state_dir,
                project="DEMO",
                msg_type="blocker",
                from_agent="claude",
                to_agent="codex",
                subject="bad",
                payload={"free_text": "stuck"},
            )
        self.assertEqual(vctx.exception.exit_code, EXIT_VALIDATION)

        # Idempotency key: same payload replays; different payload errors; different project allowed.
        m1 = msg_send(
            self.state_dir,
            project="DEMO",
            msg_type="question",
            from_agent="claude",
            to_agent="any",
            subject="Q1",
            payload={"question": "Use DELETE?", "context_refs": ["db.py"], "blocking": True},
            idempotency_key="k1",
        )
        m1_dup = msg_send(
            self.state_dir,
            project="DEMO",
            msg_type="question",
            from_agent="claude",
            to_agent="any",
            subject="Q1",
            payload={"question": "Use DELETE?", "context_refs": ["db.py"], "blocking": True},
            idempotency_key="k1",
        )
        self.assertTrue(m1_dup["idempotent_replay"])
        self.assertEqual(m1["msg_id"], m1_dup["msg_id"])

        with self.assertRaises(HubError):
            msg_send(
                self.state_dir,
                project="DEMO",
                msg_type="question",
                from_agent="claude",
                to_agent="any",
                subject="Q1",
                payload={"question": "Changed?", "context_refs": [], "blocking": False},
                idempotency_key="k1",
            )
        # Same key in another project succeeds.
        m_other = msg_send(
            self.state_dir,
            project="OTHER",
            msg_type="question",
            from_agent="claude",
            to_agent="codex",
            subject="Q2",
            payload={"question": "Other?", "context_refs": [], "blocking": False},
            idempotency_key="k1",
        )
        self.assertNotEqual(m_other["msg_id"], m1["msg_id"])

        # Broadcast ack is conditional (second ack fails).
        msg_ack(self.state_dir, msg_id=m1["msg_id"], agent="codex")
        with self.assertRaises(HubError) as actx:
            msg_ack(self.state_dir, msg_id=m1["msg_id"], agent="agy")
        self.assertEqual(actx.exception.code, "E_ALREADY_CLAIMED")
        msg_resolve(self.state_dir, msg_id=m1["msg_id"], agent="codex")

        # Expired blocker still surfaces in inbox!
        blk = msg_send(
            self.state_dir,
            project="DEMO",
            msg_type="blocker",
            from_agent="claude",
            to_agent="codex",
            subject="Need decision",
            payload={"cause": "x", "impact": "y", "needed_action": "z"},
            ttl_s=1,
        )
        time.sleep(1.1)
        inbox = msg_inbox(self.state_dir, recipient="codex", project="DEMO")
        self.assertEqual(inbox["expired_blocker_count"], 1)
        self.assertTrue(any(m["msg_id"] == blk["msg_id"] and m["status"] == "expired" for m in inbox["messages"]))

    def test_artifacts_blob_dedup_separate_classification_and_raw_hash_integrity(self) -> None:
        f = self.root / "log.txt"
        content = "line1\u202eline2\n"
        f.write_text(content, encoding="utf-8")
        a1 = artifact_put(
            self.state_dir,
            project="P1",
            kind="log_excerpt",
            file_path=str(f),
            summary="public excerpt",
            actor="claude",
            classification="public",
        )
        a2 = artifact_put(
            self.state_dir,
            project="P2",
            kind="log_excerpt",
            file_path=str(f),
            summary="confidential excerpt",
            actor="codex",
            classification="confidential_agents",
        )
        self.assertEqual(a1["sha256"], a2["sha256"])
        self.assertNotEqual(a1["artifact_id"], a2["artifact_id"])
        self.assertEqual(a1["classification"], "public")
        self.assertEqual(a2["classification"], "confidential_agents")
        got = artifact_get(self.state_dir, artifact_id=a1["artifact_id"])
        # Raw blob stayed intact (hash check passed), display preview stripped Bidi char.
        self.assertNotIn("\u202e", got["preview"])
        self.assertIn("stripped_bidi", got["display_flags"])

        # > 2 MiB rejected.
        big = self.root / "big.bin"
        big.write_bytes(b"a" * (2 * 1024 * 1024 + 10))
        with self.assertRaises(HubError) as bctx:
            artifact_put(
                self.state_dir,
                project="P1",
                kind="other",
                file_path=str(big),
                summary="too big",
                actor="claude",
            )
        self.assertEqual(bctx.exception.exit_code, EXIT_VALIDATION)


if __name__ == "__main__":
    unittest.main()
