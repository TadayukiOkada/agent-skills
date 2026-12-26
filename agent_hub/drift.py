"""Read-only Drift detection engine for shared knowledge items.

Evaluates 4 consolidated signal families against target repos/files without ever
mutating target repositories or executing stored verification commands:
  1. Git blob OID / local file SHA-256 comparison (+ dirty working tree warning)
  2. Explicitly declared environment fingerprint comparison (same host only)
  3. TTL / review_after expiration
  4. Unresolved contradictions & canonical Markdown heading hash changes
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re
import subprocess
from typing import Any

from .coord import log_event
from .db import open_connection, write_tx
from .errors import not_found_error
from .knowledge import extract_markdown_section
from .models import KIND_DEFAULT_TTL_DAYS, new_id, now_ms
from .security import safe_git_env

_MS_PER_DAY = 86_400_000
_FRESHNESS_SEVERITY = {
    "fresh": 0,
    "unverified": 1,
    "suspect": 2,
    "unknown": 3,
    "stale": 4,
    "env_mismatch": 5,
}
_OID_RE = re.compile(r"^[0-9a-f]{40,64}$")


def _worst_freshness(current: str, candidate: str) -> str:
    return candidate if _FRESHNESS_SEVERITY.get(candidate, 0) > _FRESHNESS_SEVERITY.get(current, 0) else current


def _git_current_blob_oid(repo_path: str, ref: str, rel_path: str) -> tuple[str, str | None]:
    """Return ('ok', oid), ('missing', None), or ('error', reason)."""
    try:
        proc = subprocess.run(
            ["git", "-C", repo_path, "rev-parse", "--verify", f"{ref}:{rel_path}"],
            env=safe_git_env(),
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return "error", str(exc)
    if proc.returncode != 0:
        err = proc.stderr.strip()
        if "not a git repository" in err.lower() or "cannot change to" in err.lower():
            return "error", err or "repo unreachable"
        return "missing", err or "path missing at ref"
    oid = proc.stdout.strip().lower()
    if not _OID_RE.match(oid):
        return "error", "unexpected git rev-parse output"
    return "ok", oid


def _git_working_tree_dirty_paths(repo_path: str, rel_paths: list[str]) -> list[str]:
    if not rel_paths:
        return []
    try:
        proc = subprocess.run(
            ["git", "-C", repo_path, "status", "--porcelain", "--", *rel_paths],
            env=safe_git_env(),
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired):
        return []
    if proc.returncode != 0:
        return []
    return [line.strip() for line in proc.stdout.splitlines() if line.strip()]


def _sha256_file(path: Path) -> tuple[str, str | None]:
    if not path.exists():
        return "missing", None
    if not path.is_file():
        return "error", "not a regular file"
    try:
        h = hashlib.sha256()
        with open(path, "rb") as fh:
            while True:
                chunk = fh.read(65536)
                if not chunk:
                    break
                h.update(chunk)
        return "ok", h.hexdigest()
    except OSError as exc:
        return "error", str(exc)


def _evaluate_item(
    item: dict[str, Any],
    evidences: list[dict[str, Any]],
    unresolved_conflicts: list[dict[str, Any]],
    *,
    ts: int,
    current_host: str,
    current_env: dict[str, str],
) -> dict[str, Any]:
    """Evaluate a single knowledge item purely read-only."""
    prev_freshness = str(item["freshness"])
    evaluated = "unverified" if item["confidence"] == "hypothesis" else "fresh"
    signals: list[dict[str, Any]] = []

    # Signal 1: Git blob OID & local file SHA-256 comparison (immune to rebase/squash/unrelated commits).
    for ev in evidences:
        ev_host = str(ev.get("host_id") or "local")
        repo_path = ev.get("repo_path")
        blob_oids: dict[str, str] = ev.get("blob_oids") or {}
        if repo_path and blob_oids:
            if ev_host != current_host:
                signals.append(
                    {"type": "remote_host_skipped", "host_id": ev_host, "repo_path": repo_path}
                )
            elif not Path(repo_path).is_dir():
                evaluated = _worst_freshness(evaluated, "unknown")
                signals.append({"type": "repo_unreachable", "repo_path": repo_path})
            else:
                ref = ev.get("git_ref") or "HEAD"
                for rel_path, expected_oid in blob_oids.items():
                    state, cur_val = _git_current_blob_oid(repo_path, ref, rel_path)
                    if state == "ok":
                        if cur_val != expected_oid:
                            evaluated = _worst_freshness(evaluated, "stale")
                            signals.append(
                                {
                                    "type": "git_blob_changed",
                                    "repo_path": repo_path,
                                    "ref": ref,
                                    "path": rel_path,
                                    "expected_oid": expected_oid[:12],
                                    "current_oid": (cur_val or "")[:12],
                                }
                            )
                    elif state == "missing":
                        evaluated = _worst_freshness(evaluated, "stale")
                        signals.append(
                            {"type": "git_path_missing", "repo_path": repo_path, "ref": ref, "path": rel_path}
                        )
                    else:
                        evaluated = _worst_freshness(evaluated, "unknown")
                        signals.append(
                            {
                                "type": "git_check_error",
                                "repo_path": repo_path,
                                "path": rel_path,
                                "reason": cur_val,
                            }
                        )
                dirty = _git_working_tree_dirty_paths(repo_path, list(blob_oids.keys()))
                if dirty:
                    evaluated = _worst_freshness(evaluated, "suspect")
                    signals.append(
                        {"type": "git_worktree_dirty", "repo_path": repo_path, "entries": dirty[:10]}
                    )

        file_hashes: dict[str, str] = ev.get("file_hashes") or {}
        if file_hashes and ev_host == current_host:
            for fpath_str, expected_sha in file_hashes.items():
                state, cur_sha = _sha256_file(Path(fpath_str))
                if state == "ok":
                    if cur_sha != expected_sha:
                        evaluated = _worst_freshness(evaluated, "stale")
                        signals.append(
                            {
                                "type": "file_hash_changed",
                                "path": fpath_str,
                                "expected_sha256": expected_sha[:12],
                                "current_sha256": (cur_sha or "")[:12],
                            }
                        )
                elif state == "missing":
                    evaluated = _worst_freshness(evaluated, "stale")
                    signals.append({"type": "file_missing", "path": fpath_str})
                else:
                    evaluated = _worst_freshness(evaluated, "unknown")
                    signals.append({"type": "file_unreadable", "path": fpath_str, "reason": cur_sha})

        # Signal 2: Explicitly declared relevant environment keys (same host only).
        env_fp: dict[str, Any] = ev.get("env_fingerprint") or {}
        if env_fp and current_env and ev_host == current_host:
            for k, expected_v in env_fp.items():
                if k in current_env and str(current_env[k]) != str(expected_v):
                    evaluated = _worst_freshness(evaluated, "env_mismatch")
                    signals.append(
                        {
                            "type": "env_version_changed",
                            "key": k,
                            "expected": str(expected_v),
                            "current": str(current_env[k]),
                        }
                    )

    # Signal 3: TTL / review_after expiration.
    review_after_ms = item.get("review_after_ms")
    if review_after_ms is not None and ts > int(review_after_ms):
        evaluated = _worst_freshness(evaluated, "suspect")
        signals.append({"type": "review_after_expired", "review_after_ms": review_after_ms})
    else:
        default_days = KIND_DEFAULT_TTL_DAYS.get(str(item["kind"]))
        anchor = item.get("verified_at_ms") or item.get("created_at_ms")
        if default_days is not None and anchor is not None and ts - int(anchor) > default_days * _MS_PER_DAY:
            evaluated = _worst_freshness(evaluated, "suspect")
            signals.append({"type": "kind_ttl_expired", "kind": item["kind"], "ttl_days": default_days})

    # Signal 4a: Canonical Markdown section hash change.
    canon_ref = item.get("canonical_ref")
    canon_hash = item.get("canonical_hash")
    if canon_ref and canon_hash:
        p = Path(str(canon_ref))
        if not p.is_file():
            evaluated = _worst_freshness(evaluated, "suspect")
            signals.append({"type": "canonical_doc_missing", "path": str(p)})
        else:
            try:
                text = p.read_text(encoding="utf-8", errors="replace")
                section = extract_markdown_section(text, item.get("canonical_heading"))
                if section is None:
                    evaluated = _worst_freshness(evaluated, "suspect")
                    signals.append(
                        {
                            "type": "canonical_heading_missing",
                            "path": str(p),
                            "heading": item.get("canonical_heading"),
                        }
                    )
                else:
                    cur_hash = hashlib.sha256(section.encode("utf-8")).hexdigest()
                    if cur_hash != canon_hash:
                        evaluated = _worst_freshness(evaluated, "suspect")
                        signals.append(
                            {
                                "type": "canonical_doc_changed",
                                "path": str(p),
                                "heading": item.get("canonical_heading"),
                            }
                        )
            except OSError as exc:
                evaluated = _worst_freshness(evaluated, "unknown")
                signals.append({"type": "canonical_doc_unreadable", "path": str(p), "reason": str(exc)})

    # Signal 4b: Unresolved contradictions.
    if unresolved_conflicts:
        signals.append(
            {
                "type": "unresolved_contradiction",
                "count": len(unresolved_conflicts),
                "link_ids": [c["link_id"] for c in unresolved_conflicts],
            }
        )

    # Never silently upgrade from unknown/stale to fresh without explicit `knowledge verify`.
    if prev_freshness in ("stale", "env_mismatch") and evaluated == "fresh":
        evaluated = prev_freshness

    if unresolved_conflicts:
        recommended = "resolve_conflict"
    elif evaluated in ("stale", "env_mismatch", "suspect", "unknown"):
        recommended = "reverify"
    else:
        recommended = "none"

    return {
        "item_id": item["item_id"],
        "project": item["project"],
        "title": item["title"],
        "status": item["status"],
        "prev_freshness": prev_freshness,
        "new_freshness": evaluated,
        "changed": evaluated != prev_freshness,
        "signals": signals,
        "recommended_action": recommended,
    }


def drift_scan(
    state_dir: Path,
    *,
    project: str | None = None,
    item_id: str | None = None,
    current_host: str = "local",
    current_env: dict[str, str] | None = None,
    apply: bool = False,
    actor: str = "drift-scanner",
) -> dict[str, Any]:
    """Scan active/disputed knowledge items for drift. Dry-run by default; --apply records results."""
    env_map = dict(current_env or {})
    ro = open_connection(state_dir, readonly=True)
    try:
        ts = now_ms()
        if item_id:
            rows = ro.execute("SELECT * FROM knowledge_items WHERE item_id = ?", (item_id,)).fetchall()
            if not rows:
                raise not_found_error(f"knowledge item not found: {item_id}")
        elif project:
            rows = ro.execute(
                "SELECT * FROM knowledge_items WHERE project = ? AND status IN ('active', 'disputed') ORDER BY id ASC",
                (project,),
            ).fetchall()
        else:
            rows = ro.execute(
                "SELECT * FROM knowledge_items WHERE status IN ('active', 'disputed') ORDER BY id ASC"
            ).fetchall()

        bundle: list[tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]]]] = []
        for r in rows:
            item_dict = dict(r)
            # Evaluate evidence from the latest verification baseline so historical pre-verify
            # evidence rows remain preserved for audit without causing permanent false drift.
            ver_ms = r["verified_at_ms"]
            if ver_ms is not None:
                ev_rows = ro.execute(
                    "SELECT * FROM knowledge_evidence WHERE item_id = ? AND observed_at_ms >= ? ORDER BY observed_at_ms ASC",
                    (r["item_id"], ver_ms),
                ).fetchall()
            else:
                ev_rows = []
            if not ev_rows:
                ev_rows = ro.execute(
                    "SELECT * FROM knowledge_evidence WHERE item_id = ? ORDER BY observed_at_ms ASC",
                    (r["item_id"],),
                ).fetchall()
            ev_list = [
                {
                    "evidence_id": e["evidence_id"],
                    "repo_path": e["repo_path"],
                    "git_commit": e["git_commit"],
                    "git_ref": e["git_ref"],
                    "blob_oids": json.loads(e["blob_oids_json"]),
                    "file_hashes": json.loads(e["file_hashes_json"]),
                    "host_id": e["host_id"],
                    "env_fingerprint": json.loads(e["env_fingerprint_json"]),
                }
                for e in ev_rows
            ]
            conflicts = ro.execute(
                """
                SELECT link_id, src_item_id, dst_item_id, reason
                FROM knowledge_links
                WHERE relation = 'contradicts' AND resolved_at_ms IS NULL
                  AND (src_item_id = ? OR dst_item_id = ?)
                """,
                (r["item_id"], r["item_id"]),
            ).fetchall()
            bundle.append((item_dict, ev_list, [dict(c) for c in conflicts]))
    finally:
        ro.close()

    # Evaluate completely outside SQLite write transactions (zero lock held during git/disk I/O).
    results = [
        _evaluate_item(item, evs, confs, ts=ts, current_host=current_host, current_env=env_map)
        for item, evs, confs in bundle
    ]

    if apply and results:
        con = open_connection(state_dir)
        try:
            with write_tx(con) as wts:
                for res in results:
                    con.execute(
                        """
                        INSERT INTO drift_checks(
                            drift_id, item_id, checked_at_ms, prev_freshness,
                            new_freshness, signals_json, recommended_action
                        )
                        VALUES (?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            new_id("drf"),
                            res["item_id"],
                            wts,
                            res["prev_freshness"],
                            res["new_freshness"],
                            json.dumps(res["signals"], ensure_ascii=False, sort_keys=True),
                            res["recommended_action"],
                        ),
                    )
                    con.execute(
                        """
                        UPDATE knowledge_items
                        SET freshness = ?, last_checked_at_ms = ?, updated_at_ms = ?
                        WHERE item_id = ? AND status IN ('active', 'disputed')
                        """,
                        (res["new_freshness"], wts, wts, res["item_id"]),
                    )
                log_event(
                    con,
                    wts,
                    actor,
                    "drift",
                    project or item_id or "all",
                    "scan_applied",
                    {
                        "scanned": len(results),
                        "changed": sum(1 for r in results if r["changed"]),
                    },
                )
        finally:
            con.close()

    return {
        "applied": apply,
        "scanned": len(results),
        "changed_count": sum(1 for r in results if r["changed"]),
        "flagged_count": sum(1 for r in results if r["recommended_action"] != "none"),
        "results": results,
    }


def drift_report(state_dir: Path, *, project: str | None = None, limit: int = 50) -> dict[str, Any]:
    """Return latest recorded drift status and flagged knowledge items."""
    con = open_connection(state_dir, readonly=True)
    try:
        clauses = ["status IN ('active', 'disputed')", "(freshness != 'fresh' OR status = 'disputed')"]
        params: list[Any] = []
        if project:
            clauses.append("project = ?")
            params.append(project)
        params.append(max(1, min(int(limit), 200)))
        rows = con.execute(
            f"""
            SELECT item_id, project, kind, title, status, freshness, confidence, last_checked_at_ms
            FROM knowledge_items
            WHERE {' AND '.join(clauses)}
            ORDER BY updated_at_ms DESC
            LIMIT ?
            """,
            params,
        ).fetchall()
        flagged = []
        for r in rows:
            latest = con.execute(
                "SELECT * FROM drift_checks WHERE item_id = ? ORDER BY checked_at_ms DESC LIMIT 1",
                (r["item_id"],),
            ).fetchone()
            entry = dict(r)
            if latest:
                entry["last_drift"] = {
                    "drift_id": latest["drift_id"],
                    "checked_at_ms": latest["checked_at_ms"],
                    "signals": json.loads(latest["signals_json"]),
                    "recommended_action": latest["recommended_action"],
                }
            flagged.append(entry)
        return {"flagged_count": len(flagged), "items": flagged}
    finally:
        con.close()
