"""Knowledge store, evidence gate, supersede/conflict, FTS5 literal search, and Drift tests."""

from __future__ import annotations

import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from agent_hub.db import init_database, open_connection  # noqa: E402
from agent_hub.drift import drift_report, drift_scan  # noqa: E402
from agent_hub.errors import EXIT_KNOWLEDGE, HubError  # noqa: E402
from agent_hub.knowledge import (  # noqa: E402
    knowledge_add,
    knowledge_conflict,
    knowledge_get,
    knowledge_link_supersedes,
    knowledge_resolve_conflict,
    knowledge_search,
    knowledge_supersede,
    knowledge_update_body_forbidden,
    knowledge_verify,
)
from agent_hub.security import safe_git_env  # noqa: E402


def _git(repo: Path, *args: str) -> str:
    return subprocess.check_output(
        ["git", "-C", str(repo), *args],
        env=safe_git_env(),
        text=True,
    ).strip()


def _make_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, "init", "-b", "main")
    _git(path, "config", "user.email", "test@example.invalid")
    _git(path, "config", "user.name", "Test User")
    (path / "src").mkdir()
    (path / "src" / "foo-bar.py").write_text("VALUE = 1\n", encoding="utf-8")
    (path / "src" / "other.py").write_text("OTHER = 1\n", encoding="utf-8")
    _git(path, "add", ".")
    _git(path, "commit", "-m", "initial")
    return path


class AgentHubKnowledgeDriftTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.state_dir = self.root / "state"
        self.repo = _make_repo(self.root / "repo")
        self._old_conf = os.environ.get("AGENT_HUB_CONFIDENTIAL_MODE")
        os.environ["AGENT_HUB_CONFIDENTIAL_MODE"] = "disabled_for_unit_tests"
        init_database(self.state_dir)

    def tearDown(self) -> None:
        if self._old_conf is None:
            os.environ.pop("AGENT_HUB_CONFIDENTIAL_MODE", None)
        else:
            os.environ["AGENT_HUB_CONFIDENTIAL_MODE"] = self._old_conf
        self._tmp.cleanup()

    def _passing_git_evidence(self, paths: list[str] | None = None, env_fp: dict[str, str] | None = None) -> list[dict]:
        ev: dict = {
            "evidence_type": "git_blob",
            "repo_path": str(self.repo),
            "target_paths": paths or ["src/foo-bar.py"],
            "verification_cmd": "python3 -m unittest",
            "verification_outcome": "pass",
        }
        if env_fp:
            ev["env_fingerprint"] = env_fp
        return [ev]

    def test_evidence_gate_and_db_immutability_trigger(self) -> None:
        # 1. Missing evidence fails for active+verified.
        with self.assertRaises(HubError) as ctx:
            knowledge_add(
                self.state_dir,
                project="DEMO",
                kind="finding",
                title="No evidence",
                summary="Should fail",
                body="Body",
                actor="claude",
                confidence="verified",
                evidence=[],
            )
        self.assertEqual(ctx.exception.exit_code, EXIT_KNOWLEDGE)
        self.assertEqual(ctx.exception.code, "E_EVIDENCE_REQUIRED")

        # 2. Env-only fingerprint fails as verified anchor.
        with self.assertRaises(HubError) as ectx:
            knowledge_add(
                self.state_dir,
                project="DEMO",
                kind="finding",
                title="Env only",
                summary="Should fail",
                body="Body",
                actor="claude",
                confidence="verified",
                evidence=[{"evidence_type": "env_snapshot", "env_fingerprint": {"py": "3.10"}, "verification_outcome": "pass"}],
            )
        self.assertEqual(ectx.exception.code, "E_EVIDENCE_REQUIRED")

        # 3. external_untrusted cannot be registered as verified.
        with self.assertRaises(HubError) as uctx:
            knowledge_add(
                self.state_dir,
                project="DEMO",
                kind="finding",
                title="Untrusted",
                summary="Should fail",
                body="Body",
                actor="claude",
                confidence="verified",
                trust_source="external_untrusted",
                evidence=self._passing_git_evidence(),
            )
        self.assertEqual(uctx.exception.code, "E_EVIDENCE_REQUIRED")

        # 4. Valid verified item captures Hub-verified 40-char git blob OID.
        item = knowledge_add(
            self.state_dir,
            project="DEMO",
            kind="finding",
            title="Verified item",
            summary="Works cleanly",
            body="Detailed rationale",
            actor="claude",
            confidence="verified",
            evidence=self._passing_git_evidence(),
        )
        self.assertEqual(item["freshness"], "fresh")
        self.assertEqual(len(item["evidence"][0]["blob_oids"]["src/foo-bar.py"]), 40)

        # 5. In-place body mutation rejected by service AND SQLite trigger blocks active->draft / body edit.
        with self.assertRaises(HubError) as ictx:
            knowledge_update_body_forbidden(self.state_dir, item_id=item["item_id"], new_body="hacked")
        self.assertEqual(ictx.exception.code, "E_IMMUTABLE_USE_SUPERSEDE")

        con = open_connection(self.state_dir)
        try:
            with self.assertRaises(sqlite3.IntegrityError):
                con.execute("UPDATE knowledge_items SET body = 'tampered' WHERE item_id = ?", (item["item_id"],))
            with self.assertRaises(sqlite3.IntegrityError):
                con.execute("UPDATE knowledge_items SET status = 'draft' WHERE item_id = ?", (item["item_id"],))
        finally:
            con.close()

    def test_supersede_chain_single_successor_and_cycle_rejection(self) -> None:
        a = knowledge_add(
            self.state_dir,
            project="DEMO",
            kind="finding",
            title="Version A",
            summary="Initial finding",
            body="Body A",
            actor="claude",
            evidence=self._passing_git_evidence(),
        )
        res_b = knowledge_supersede(
            self.state_dir,
            old_item_id=a["item_id"],
            title="Version B",
            summary="Refined finding",
            body="Body B",
            reason="Found edge case",
            actor="codex",
            evidence=self._passing_git_evidence(),
        )
        b_id = res_b["new_item"]["item_id"]

        # Second supersede of A must be rejected (no branching).
        with self.assertRaises(HubError) as sctx:
            knowledge_supersede(
                self.state_dir,
                old_item_id=a["item_id"],
                title="Branch C",
                summary="Should fail",
                body="Body C",
                reason="Concurrent branch",
                actor="agy",
                evidence=self._passing_git_evidence(),
            )
        self.assertEqual(sctx.exception.code, "E_ALREADY_SUPERSEDED")

        # Extend to C, verify chain traversal, and verify cycle C -> A -> B -> C is rejected.
        res_c = knowledge_supersede(
            self.state_dir,
            old_item_id=b_id,
            title="Version C",
            summary="Final finding",
            body="Body C",
            reason="Confirmed",
            actor="agy",
            evidence=self._passing_git_evidence(),
        )
        c_id = res_c["new_item"]["item_id"]
        got_c = knowledge_get(self.state_dir, item_id=c_id, with_chain=True)
        self.assertEqual([n["item_id"] for n in got_c["chain"]["supersedes"]], [b_id, a["item_id"]])

        with self.assertRaises(HubError) as cctx:
            knowledge_link_supersedes(
                self.state_dir, src_item_id=a["item_id"], dst_item_id=c_id, reason="cycle", actor="claude"
            )
        self.assertEqual(cctx.exception.code, "E_CYCLE_DETECTED")

    def test_contradiction_trust_gating_and_resolution_survives_drift_scan(self) -> None:
        v1 = knowledge_add(
            self.state_dir,
            project="DEMO",
            kind="decision",
            title="Verified decision",
            summary="Use DELETE journal",
            body="Benchmarked at 78ms p95",
            actor="claude",
            confidence="verified",
            evidence=self._passing_git_evidence(),
        )
        hyp = knowledge_add(
            self.state_dir,
            project="DEMO",
            kind="finding",
            title="Unverified rumor",
            summary="Maybe DELETE is slow",
            body="Guess without test",
            actor="agy",
            confidence="hypothesis",
            trust_source="external_untrusted",
        )
        # Weak hypothesis MUST NOT hide verified decision from default search!
        c_weak = knowledge_conflict(
            self.state_dir, challenger_id=hyp["item_id"], target_id=v1["item_id"], reason="weak claim", actor="agy"
        )
        self.assertTrue(c_weak["target_remained_active"])
        res_default = knowledge_search(self.state_dir, query="DELETE", project="DEMO")
        self.assertEqual([i["item_id"] for i in res_default["items"]], [v1["item_id"]])
        self.assertEqual(len(res_default["items"][0]["conflict_warnings"]), 1)

        # Resolve weak conflict first.
        knowledge_resolve_conflict(self.state_dir, link_id=c_weak["link_id"], resolution="disproved", actor="claude")

        # Equal-strength verified challenger marks both disputed, hiding from default search.
        v2 = knowledge_add(
            self.state_dir,
            project="DEMO",
            kind="finding",
            title="Verified counter-evidence",
            summary="DELETE journal issue under condition X",
            body="Measured detail",
            actor="codex",
            confidence="verified",
            evidence=self._passing_git_evidence(),
        )
        c_strong = knowledge_conflict(
            self.state_dir, challenger_id=v2["item_id"], target_id=v1["item_id"], reason="measured", actor="codex"
        )
        self.assertFalse(c_strong["target_remained_active"])
        hidden = knowledge_search(self.state_dir, query="DELETE", project="DEMO")
        # Both verified items are now disputed & excluded; only the previously restored hypothesis matches.
        self.assertEqual([i["item_id"] for i in hidden["items"]], [hyp["item_id"]])
        self.assertEqual(hidden["excluded"].get("disputed"), 2)

        # Resolving restores active status AND drift_scan does NOT flip back to disputed!
        resolved = knowledge_resolve_conflict(
            self.state_dir, link_id=c_strong["link_id"], resolution="scoped both", actor="claude"
        )
        self.assertEqual(set(resolved["restored_items"]), {v1["item_id"], v2["item_id"]})
        scan = drift_scan(self.state_dir, project="DEMO", apply=True)
        for r in scan["results"]:
            if r["item_id"] in (v1["item_id"], v2["item_id"]):
                self.assertEqual(r["status"], "active")
                self.assertEqual(r["recommended_action"], "none")

    def test_fts5_literal_edge_cases_japanese_short_terms_and_pre_limit_filtering(self) -> None:
        # Insert 3 superseded items + 1 active fresh item matching the same special tokens.
        first = knowledge_add(
            self.state_dir,
            project="DEMO",
            kind="finding",
            title="ボード接続時のタイムアウト対策と権限確認",
            summary="src/foo-bar.py GPU-01 C++ 設定の調査 v1",
            body="詳細メモ 検索 テスト 100% _underscore_",
            actor="claude",
            tags=["timeout", "gpu-01"],
            evidence=self._passing_git_evidence(),
        )
        cur_id = first["item_id"]
        for ver in (2, 3):
            sup = knowledge_supersede(
                self.state_dir,
                old_item_id=cur_id,
                title=f"ボード接続時のタイムアウト対策と権限確認 v{ver}",
                summary=f"src/foo-bar.py GPU-01 C++ 設定の調査 v{ver}",
                body=f"詳細メモ 検索 テスト 100% _underscore_ v{ver}",
                reason=f"update {ver}",
                actor="codex",
                evidence=self._passing_git_evidence(),
            )
            cur_id = sup["new_item"]["item_id"]

        # Literal special syntax tokens must NOT raise FTS5 errors and must return the active v3 even with limit=1!
        for q in ("src/foo-bar.py", "GPU-01", "C++", "タイムアウト", "検索", "権限 タイムアウト", '"quoted"'):
            res = knowledge_search(self.state_dir, query=q, project="DEMO", limit=1)
            if q == '"quoted"':
                self.assertEqual(res["count"], 0)
            else:
                self.assertEqual(res["count"], 1, f"query failed: {q!r} -> {res}")
                self.assertEqual(res["items"][0]["item_id"], cur_id)
                self.assertEqual(res["excluded"].get("superseded"), 2)

        # Escaped LIKE wildcards '%' and '_' must NOT match unrelated items!
        other = knowledge_add(
            self.state_dir,
            project="DEMO",
            kind="finding",
            title="Unrelated note",
            summary="Plain ASCII only",
            body="Nothing special here",
            actor="agy",
            evidence=self._passing_git_evidence(),
        )
        pct_res = knowledge_search(self.state_dir, query="%", project="DEMO")
        self.assertEqual([i["item_id"] for i in pct_res["items"]], [cur_id])
        self.assertNotIn(other["item_id"], [i["item_id"] for i in pct_res["items"]])

        # --include-history returns all 3 versions (proving excluded items genuinely exist).
        hist = knowledge_search(self.state_dir, query="タイムアウト", project="DEMO", include_history=True, limit=10)
        self.assertEqual(hist["count"], 3)

    def test_drift_all_signals_read_only_and_canonical_heading_scoping(self) -> None:
        canon_doc = self.root / "FINDINGS.md"
        canon_doc.write_text("# Top\n\n## Section A\nAlpha fact\n\n## Section B\nBeta fact\n", encoding="utf-8")
        extra_file = self.root / "local.conf"
        extra_file.write_text("mode=1\n", encoding="utf-8")

        item = knowledge_add(
            self.state_dir,
            project="DEMO",
            kind="finding",
            title="Tracked finding",
            summary="Tracks repo, file, env, and heading",
            body="Details",
            actor="claude",
            canonical_ref=str(canon_doc),
            canonical_heading="Section A",
            evidence=[
                {
                    "evidence_type": "git_blob",
                    "repo_path": str(self.repo),
                    "target_paths": ["src/foo-bar.py"],
                    "file_paths": [str(extra_file)],
                    "env_fingerprint": {"sdk_ver": "2.51"},
                    "verification_outcome": "pass",
                }
            ],
        )

        # 1. Commit to UNRELATED file + edit UNRELATED Markdown section -> must stay fresh!
        (self.repo / "src" / "other.py").write_text("OTHER = 2\n", encoding="utf-8")
        _git(self.repo, "add", "src/other.py")
        _git(self.repo, "commit", "-m", "unrelated change")
        canon_doc.write_text("# Top\n\n## Section A\nAlpha fact\n\n## Section B\nBeta EDITED\n", encoding="utf-8")

        s1 = drift_scan(self.state_dir, project="DEMO", current_env={"sdk_ver": "2.51", "noise": "999"}, apply=True)
        self.assertEqual(s1["results"][0]["new_freshness"], "fresh")
        self.assertEqual(s1["results"][0]["signals"], [])

        # 2. Dirty working tree on target file -> suspect.
        (self.repo / "src" / "foo-bar.py").write_text("VALUE = 99\n", encoding="utf-8")
        s2 = drift_scan(self.state_dir, project="DEMO", current_env={"sdk_ver": "2.51"}, apply=False)
        self.assertEqual(s2["results"][0]["new_freshness"], "suspect")
        self.assertTrue(any(sig["type"] == "git_worktree_dirty" for sig in s2["results"][0]["signals"]))

        # 3. Commit change to target file -> stale.
        _git(self.repo, "add", "src/foo-bar.py")
        _git(self.repo, "commit", "-m", "target changed")
        s3 = drift_scan(self.state_dir, project="DEMO", current_env={"sdk_ver": "2.51"}, apply=True)
        self.assertEqual(s3["results"][0]["new_freshness"], "stale")
        self.assertTrue(any(sig["type"] == "git_blob_changed" for sig in s3["results"][0]["signals"]))

        # 4. Declared env version change -> env_mismatch (highest severity).
        s4 = drift_scan(self.state_dir, project="DEMO", current_env={"sdk_ver": "2.52"}, apply=True)
        self.assertEqual(s4["results"][0]["new_freshness"], "env_mismatch")
        rep = drift_report(self.state_dir, project="DEMO")
        self.assertEqual(rep["flagged_count"], 1)

        # 5. Re-verify restores fresh; editing target heading triggers suspect (canonical_doc_changed).
        knowledge_verify(
            self.state_dir,
            item_id=item["item_id"],
            actor="codex",
            evidence=[
                {
                    "evidence_type": "git_blob",
                    "repo_path": str(self.repo),
                    "target_paths": ["src/foo-bar.py"],
                    "file_paths": [str(extra_file)],
                    "env_fingerprint": {"sdk_ver": "2.52"},
                    "verification_outcome": "pass",
                }
            ],
        )
        canon_doc.write_text("# Top\n\n## Section A\nAlpha CHANGED\n\n## Section B\nBeta EDITED\n", encoding="utf-8")
        s5 = drift_scan(self.state_dir, project="DEMO", current_env={"sdk_ver": "2.52"}, apply=False)
        self.assertEqual(s5["results"][0]["new_freshness"], "suspect")
        self.assertTrue(any(sig["type"] == "canonical_doc_changed" for sig in s5["results"][0]["signals"]))

        # 6. Deleting local file triggers file_missing -> stale.
        extra_file.unlink()
        s6 = drift_scan(self.state_dir, project="DEMO", current_env={"sdk_ver": "2.52"}, apply=False)
        self.assertEqual(s6["results"][0]["new_freshness"], "stale")
        self.assertTrue(any(sig["type"] == "file_missing" for sig in s6["results"][0]["signals"]))

        # Verify target repo remained completely untouched (clean status).
        self.assertEqual(_git(self.repo, "status", "--porcelain"), "")


if __name__ == "__main__":
    unittest.main()
