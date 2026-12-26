"""Maintenance operations: doctor, status, hot backup, JSONL export, safe restore, compact."""

from __future__ import annotations

from contextlib import contextmanager
import fcntl
import gzip
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import tempfile
import time
from typing import Any, Iterator

from . import SCHEMA_VERSION
from .coord import log_event
from .db import (
    archives_dir_for,
    artifacts_dir_for,
    backups_dir_for,
    check_sqlite_capabilities,
    db_path_for,
    open_connection,
    write_tx,
)
from .errors import not_found_error, storage_error, validation_error
from .knowledge import nfkc_fold
from .models import now_ms
from .security import ensure_private_dir, verify_private_file

_MS_PER_DAY = 86_400_000
DEFAULT_BACKUP_KEEP = 14


@contextmanager
def _maintenance_lock(state_dir: Path) -> Iterator[None]:
    """Acquire exclusive advisory maintenance flock for backup/restore/compact."""
    ensure_private_dir(state_dir)
    lock_path = state_dir / "hub.maint.lock"
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        os.chmod(lock_path, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def _sha256_path(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def hub_status(state_dir: Path) -> dict[str, Any]:
    con = open_connection(state_dir, readonly=True)
    try:
        ts = now_ms()
        counts = {
            "tasks_open": con.execute("SELECT COUNT(*) FROM tasks WHERE status = 'open'").fetchone()[0],
            "tasks_active": con.execute(
                "SELECT COUNT(*) FROM tasks WHERE status IN ('claimed', 'blocked', 'in_review')"
            ).fetchone()[0],
            "tasks_terminal": con.execute(
                "SELECT COUNT(*) FROM tasks WHERE status IN ('done', 'failed', 'cancelled')"
            ).fetchone()[0],
            "locks_active": con.execute(
                "SELECT COUNT(*) FROM scope_locks WHERE released_at_ms IS NULL AND expires_at_ms > ?", (ts,)
            ).fetchone()[0],
            "messages_pending": con.execute("SELECT COUNT(*) FROM messages WHERE status = 'pending'").fetchone()[0],
            "messages_acked": con.execute("SELECT COUNT(*) FROM messages WHERE status = 'acked'").fetchone()[0],
            "knowledge_active": con.execute("SELECT COUNT(*) FROM knowledge_items WHERE status = 'active'").fetchone()[0],
            "knowledge_disputed": con.execute(
                "SELECT COUNT(*) FROM knowledge_items WHERE status = 'disputed'"
            ).fetchone()[0],
            "knowledge_stale": con.execute(
                "SELECT COUNT(*) FROM knowledge_items WHERE status = 'active' AND freshness IN ('stale', 'env_mismatch', 'suspect', 'unknown')"
            ).fetchone()[0],
            "artifacts": con.execute("SELECT COUNT(*) FROM artifact_refs").fetchone()[0],
        }
        backups = sorted(p.name for p in backups_dir_for(state_dir).glob("backup-*") if p.is_dir())
        return {
            "state_dir": str(state_dir),
            "db_path": str(db_path_for(state_dir)),
            "schema_version": SCHEMA_VERSION,
            "journal_mode": con.execute("PRAGMA journal_mode").fetchone()[0],
            "counts": counts,
            "local_backups_count": len(backups),
            "latest_backup": backups[-1] if backups else None,
            "offhost_backup_configured": False,
        }
    finally:
        con.close()


def hub_doctor(state_dir: Path, *, rebuild_fts: bool = False) -> dict[str, Any]:
    """Inspect permissions, SQLite integrity, FTS consistency, artifact blobs, and backup health."""
    issues: list[str] = []
    warnings: list[str] = []
    caps = check_sqlite_capabilities()
    if not (caps["fts5"] and caps["trigram"] and caps["json1"]):
        issues.append("SQLite missing FTS5/trigram/JSON1 capability")

    ensure_private_dir(state_dir)
    db_file = db_path_for(state_dir)
    verify_private_file(db_file)

    con = open_connection(state_dir, readonly=not rebuild_fts)
    try:
        integrity = [r[0] for r in con.execute("PRAGMA integrity_check").fetchall()]
        if integrity != ["ok"]:
            issues.append(f"SQLite integrity_check failed: {integrity}")
        fk_issues = con.execute("PRAGMA foreign_key_check").fetchall()
        if fk_issues:
            issues.append(f"foreign_key_check found {len(fk_issues)} violation(s)")

        k_count = con.execute("SELECT COUNT(*) FROM knowledge_items").fetchone()[0]
        fts_count = con.execute("SELECT COUNT(*) FROM knowledge_fts").fetchone()[0]
        if k_count != fts_count:
            if rebuild_fts:
                with write_tx(con):
                    con.execute("DELETE FROM knowledge_fts")
                    for row in con.execute("SELECT id, title, summary, body, tags_json FROM knowledge_items").fetchall():
                        con.execute(
                            "INSERT INTO knowledge_fts(rowid, title, summary, body, tags) VALUES (?, ?, ?, ?, ?)",
                            (
                                int(row["id"]),
                                nfkc_fold(row["title"]),
                                nfkc_fold(row["summary"]),
                                nfkc_fold(row["body"]),
                                nfkc_fold(" ".join(json.loads(row["tags_json"]))),
                            ),
                        )
                fts_count = k_count
            else:
                issues.append(f"FTS row count mismatch: knowledge_items={k_count}, knowledge_fts={fts_count}")

        # Verify every artifact blob exists and matches recorded SHA-256.
        art_root = artifacts_dir_for(state_dir)
        expected_blobs: set[str] = set()
        for row in con.execute("SELECT sha256, rel_path FROM artifact_blobs").fetchall():
            expected_blobs.add(row["rel_path"])
            bpath = art_root / row["rel_path"]
            if not bpath.is_file():
                issues.append(f"missing artifact blob: {row['rel_path']}")
            else:
                verify_private_file(bpath)
                if _sha256_path(bpath) != row["sha256"]:
                    issues.append(f"corrupt artifact blob hash: {row['rel_path']}")

        # Detect orphan blob files on disk.
        orphan_blobs = 0
        sha_dir = art_root / "sha256"
        if sha_dir.is_dir():
            for p in sha_dir.rglob("*.blob"):
                rel = str(p.relative_to(art_root))
                if rel not in expected_blobs:
                    orphan_blobs += 1
        if orphan_blobs:
            warnings.append(f"{orphan_blobs} orphan artifact blob(s) on disk (not referenced in DB)")

        backups = sorted(p for p in backups_dir_for(state_dir).glob("backup-*") if p.is_dir())
        if not backups:
            warnings.append("no local hot backup found yet; run `backup`")
        warnings.append("backups are local-only under state_dir/backups (no automatic off-host upload)")

        return {
            "healthy": len(issues) == 0,
            "issues": issues,
            "warnings": warnings,
            "capabilities": caps,
            "knowledge_count": k_count,
            "fts_count": fts_count,
            "orphan_blobs": orphan_blobs,
            "local_backups_count": len(backups),
        }
    finally:
        con.close()


def hub_export_jsonl(state_dir: Path, *, out_path: Path) -> dict[str, Any]:
    """Export all tables as deterministic line-delimited JSON for auditability."""
    con = open_connection(state_dir, readonly=True)
    try:
        tables = (
            "hub_meta",
            "artifact_blobs",
            "artifact_refs",
            "tasks",
            "scope_locks",
            "messages",
            "knowledge_items",
            "knowledge_evidence",
            "knowledge_links",
            "knowledge_promotions",
            "drift_checks",
            "events",
        )
        total = 0
        fd, tmp = tempfile.mkstemp(prefix=".export-", dir=str(out_path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                for table in tables:
                    for row in con.execute(f"SELECT * FROM {table}").fetchall():
                        fh.write(json.dumps({"table": table, "row": dict(row)}, ensure_ascii=False, sort_keys=True) + "\n")
                        total += 1
                fh.flush()
                os.fsync(fh.fileno())
            os.chmod(tmp, 0o600)
            os.replace(tmp, out_path)
        except Exception:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
        return {"out_path": str(out_path), "record_count": total, "sha256": _sha256_path(out_path)}
    finally:
        con.close()


def hub_backup(
    state_dir: Path,
    *,
    out_dir: Path | None = None,
    keep: int = DEFAULT_BACKUP_KEEP,
) -> dict[str, Any]:
    """Create an online SQLite backup + artifact manifest + JSONL export with rolling retention."""
    with _maintenance_lock(state_dir):
        broot = ensure_private_dir(backups_dir_for(state_dir))
        stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime()) + f"-{now_ms() % 1000:03d}"
        target_dir = Path(out_dir).resolve() if out_dir else (broot / f"backup-{stamp}")
        ensure_private_dir(target_dir)

        db_dst = target_dir / "hub.sqlite3"
        src_con = open_connection(state_dir, readonly=True)
        dst_con = sqlite3.connect(str(db_dst))
        try:
            src_con.backup(dst_con)
            blob_rows = src_con.execute("SELECT sha256, rel_path, byte_size FROM artifact_blobs").fetchall()
            row_counts = {
                t: src_con.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                for t in ("tasks", "scope_locks", "messages", "knowledge_items", "artifact_refs")
            }
        finally:
            dst_con.close()
            src_con.close()
        os.chmod(db_dst, 0o600)

        # Snapshot artifact blobs alongside DB so backups are self-contained.
        art_src = artifacts_dir_for(state_dir)
        art_dst = ensure_private_dir(target_dir / "artifacts")
        manifest_blobs: list[dict[str, Any]] = []
        for row in blob_rows:
            src_blob = art_src / row["rel_path"]
            if src_blob.is_file():
                dst_blob = art_dst / row["rel_path"]
                dst_blob.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                shutil.copy2(src_blob, dst_blob)
                os.chmod(dst_blob, 0o600)
                manifest_blobs.append(
                    {"sha256": row["sha256"], "rel_path": row["rel_path"], "byte_size": row["byte_size"]}
                )

        jsonl_path = target_dir / "export.jsonl"
        export_info = hub_export_jsonl(state_dir, out_path=jsonl_path)

        manifest = {
            "schema_version": SCHEMA_VERSION,
            "created_at_ms": now_ms(),
            "db_sha256": _sha256_path(db_dst),
            "export_sha256": export_info["sha256"],
            "row_counts": row_counts,
            "blobs": manifest_blobs,
        }
        manifest_path = target_dir / "manifest.json"
        manifest_path.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        os.chmod(manifest_path, 0o600)

        # Rolling retention only inside default backups dir.
        pruned: list[str] = []
        if out_dir is None and keep > 0:
            all_backups = sorted(p for p in broot.glob("backup-*") if p.is_dir())
            while len(all_backups) > keep:
                old = all_backups.pop(0)
                shutil.rmtree(old)
                pruned.append(old.name)

        return {
            "backup_dir": str(target_dir),
            "db_sha256": manifest["db_sha256"],
            "row_counts": row_counts,
            "blob_count": len(manifest_blobs),
            "pruned_backups": pruned,
        }


def maybe_auto_backup(state_dir: Path) -> str | None:
    """Create at most one local hot backup per UTC day after writes (best-effort, non-fatal)."""
    today = time.strftime("%Y-%m-%d", time.gmtime())
    try:
        ro = open_connection(state_dir, readonly=True)
        try:
            row = ro.execute("SELECT value FROM hub_meta WHERE key = 'last_auto_backup_day'").fetchone()
            if row and row["value"] == today:
                return None
        finally:
            ro.close()
        info = hub_backup(state_dir)
        con = open_connection(state_dir)
        try:
            with write_tx(con):
                con.execute(
                    "INSERT OR REPLACE INTO hub_meta(key, value) VALUES ('last_auto_backup_day', ?)",
                    (today,),
                )
        finally:
            con.close()
        return str(info["backup_dir"])
    except Exception:
        return None


def hub_restore(
    state_dir: Path,
    *,
    backup_dir: Path,
    apply: bool = False,
    actor: str = "operator",
) -> dict[str, Any]:
    """Verify a backup manifest and (with --apply) restore via Backup API + invalidate old leases."""
    bdir = Path(backup_dir).expanduser().resolve()
    manifest_path = bdir / "manifest.json"
    db_src_path = bdir / "hub.sqlite3"
    if not manifest_path.is_file() or not db_src_path.is_file():
        raise not_found_error(f"incomplete backup directory: {bdir}")

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if manifest.get("schema_version") != SCHEMA_VERSION:
        raise storage_error(
            "E_SCHEMA_MISMATCH",
            f"backup schema_version {manifest.get('schema_version')} != {SCHEMA_VERSION}",
        )
    actual_db_sha = _sha256_path(db_src_path)
    if actual_db_sha != manifest.get("db_sha256"):
        raise storage_error("E_STORAGE_CORRUPT", "backup hub.sqlite3 SHA-256 mismatch against manifest")

    # Verify SQLite integrity of backup file + artifact blobs before applying anything.
    src_ro = sqlite3.connect(f"file:{db_src_path}?mode=ro", uri=True)
    try:
        ic = [r[0] for r in src_ro.execute("PRAGMA integrity_check").fetchall()]
        if ic != ["ok"]:
            raise storage_error("E_STORAGE_CORRUPT", f"backup DB failed integrity_check: {ic}")
    finally:
        src_ro.close()

    art_src = bdir / "artifacts"
    for blob in manifest.get("blobs", []):
        bp = art_src / blob["rel_path"]
        if not bp.is_file() or _sha256_path(bp) != blob["sha256"]:
            raise storage_error("E_STORAGE_CORRUPT", f"backup artifact missing or corrupt: {blob['rel_path']}")

    summary = {
        "backup_dir": str(bdir),
        "applied": apply,
        "db_sha256": actual_db_sha,
        "row_counts": manifest.get("row_counts", {}),
        "blob_count": len(manifest.get("blobs", [])),
    }
    if not apply:
        return summary

    with _maintenance_lock(state_dir):
        ensure_private_dir(state_dir)
        ensure_private_dir(artifacts_dir_for(state_dir))
        live_db = db_path_for(state_dir)

        # Copy via SQLite Online Backup API (safe against open handles, avoids stale inode writes).
        # If the existing live DB file is physically corrupt, replace it cleanly after backup check.
        src_con = sqlite3.connect(f"file:{db_src_path}?mode=ro", uri=True)
        try:
            try:
                dst_con = sqlite3.connect(str(live_db), timeout=5.0)
                src_con.backup(dst_con)
                dst_con.close()
            except sqlite3.DatabaseError:
                tmp_db = state_dir / ".restore.tmp.sqlite3"
                dst_con = sqlite3.connect(str(tmp_db))
                src_con.backup(dst_con)
                dst_con.close()
                os.chmod(tmp_db, 0o600)
                os.replace(tmp_db, live_db)
        finally:
            src_con.close()
        os.chmod(live_db, 0o600)

        # Restore artifact blobs.
        art_dst = artifacts_dir_for(state_dir)
        for blob in manifest.get("blobs", []):
            src_b = art_src / blob["rel_path"]
            dst_b = art_dst / blob["rel_path"]
            dst_b.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            shutil.copy2(src_b, dst_b)
            os.chmod(dst_b, 0o600)

        # Critical security step: invalidate ALL active leases & bump fencing epochs so old
        # pre-restore tokens can NEVER revive after rollback!
        con = open_connection(state_dir)
        try:
            with write_tx(con) as ts:
                row = con.execute("SELECT value FROM hub_meta WHERE key = 'global_epoch'").fetchone()
                new_global = (int(row["value"]) if row else 1) + 1
                con.execute(
                    "INSERT OR REPLACE INTO hub_meta(key, value) VALUES ('global_epoch', ?)",
                    (str(new_global),),
                )
                inv_locks = con.execute(
                    "UPDATE scope_locks SET released_at_ms = ? WHERE released_at_ms IS NULL",
                    (ts,),
                ).rowcount
                inv_tasks = con.execute(
                    """
                    UPDATE tasks
                    SET status = 'open',
                        owner_agent = NULL,
                        owner_session = NULL,
                        lease_token_hash = NULL,
                        lease_expires_at_ms = NULL,
                        fencing_epoch = fencing_epoch + 1000,
                        updated_at_ms = ?
                    WHERE status IN ('claimed', 'blocked', 'in_review')
                    """,
                    (ts,),
                ).rowcount
                log_event(
                    con,
                    ts,
                    actor,
                    "maintenance",
                    "restore",
                    "applied",
                    {
                        "backup_dir": str(bdir),
                        "invalidated_tasks": inv_tasks,
                        "invalidated_locks": inv_locks,
                        "global_epoch": new_global,
                    },
                )
                summary["invalidated_tasks"] = inv_tasks
                summary["invalidated_locks"] = inv_locks
                summary["global_epoch"] = new_global
        finally:
            con.close()
    return summary


def hub_compact(
    state_dir: Path,
    *,
    retention_days: int = 30,
    apply: bool = False,
    actor: str = "operator",
) -> dict[str, Any]:
    """Dry-run by default: report expired/archivable items; --apply archives terminal rows safely.

    Never deletes active or disputed knowledge items. Takes a hot backup before mutating.
    """
    if not isinstance(retention_days, int) or retention_days < 0:
        raise validation_error("retention_days must be a non-negative integer")

    ro = open_connection(state_dir, readonly=True)
    try:
        ts = now_ms()
        cutoff = ts - retention_days * _MS_PER_DAY
        exp_locks = ro.execute(
            "SELECT COUNT(*) FROM scope_locks WHERE released_at_ms IS NULL AND expires_at_ms <= ?", (ts,)
        ).fetchone()[0]
        exp_msgs = ro.execute(
            "SELECT COUNT(*) FROM messages WHERE status = 'pending' AND expires_at_ms IS NOT NULL AND expires_at_ms <= ?",
            (ts,),
        ).fetchone()[0]
        old_msgs = ro.execute(
            "SELECT * FROM messages WHERE status IN ('resolved', 'expired') AND created_at_ms < ?",
            (cutoff,),
        ).fetchall()
        old_tasks = ro.execute(
            """
            SELECT * FROM tasks
            WHERE status IN ('done', 'failed', 'cancelled')
              AND completed_at_ms IS NOT NULL AND completed_at_ms < ?
              AND task_id NOT IN (SELECT DISTINCT parent_task_id FROM tasks WHERE parent_task_id IS NOT NULL)
              AND task_id NOT IN (SELECT DISTINCT task_id FROM messages WHERE task_id IS NOT NULL AND status IN ('pending', 'acked'))
            """,
            (cutoff,),
        ).fetchall()
    finally:
        ro.close()

    report: dict[str, Any] = {
        "applied": apply,
        "retention_days": retention_days,
        "expired_locks_to_release": exp_locks,
        "expired_messages_to_mark": exp_msgs,
        "archivable_messages": len(old_msgs),
        "archivable_tasks": len(old_tasks),
    }
    if not apply:
        return report

    # Always create a pre-compact hot backup before any archival write!
    backup_info = hub_backup(state_dir)
    report["pre_compact_backup"] = backup_info["backup_dir"]

    with _maintenance_lock(state_dir):
        archive_path: Path | None = None
        if old_msgs or old_tasks:
            adir = ensure_private_dir(archives_dir_for(state_dir))
            month = time.strftime("%Y-%m", time.gmtime())
            archive_path = adir / f"compact-{month}-{now_ms()}.jsonl.gz"
            with gzip.open(archive_path, "wt", encoding="utf-8") as gz:
                for m in old_msgs:
                    gz.write(json.dumps({"entity": "message", "row": dict(m)}, ensure_ascii=False, sort_keys=True) + "\n")
                for t in old_tasks:
                    gz.write(json.dumps({"entity": "task", "row": dict(t)}, ensure_ascii=False, sort_keys=True) + "\n")
            os.chmod(archive_path, 0o600)

        con = open_connection(state_dir)
        try:
            with write_tx(con) as wts:
                con.execute(
                    "UPDATE scope_locks SET released_at_ms = expires_at_ms WHERE released_at_ms IS NULL AND expires_at_ms <= ?",
                    (wts,),
                )
                con.execute(
                    "UPDATE messages SET status = 'expired' WHERE status = 'pending' AND expires_at_ms IS NOT NULL AND expires_at_ms <= ?",
                    (wts,),
                )
                archived_msg_ids = [m["msg_id"] for m in old_msgs]
                if archived_msg_ids:
                    ph = ",".join("?" for _ in archived_msg_ids)
                    con.execute(f"DELETE FROM messages WHERE msg_id IN ({ph})", archived_msg_ids)
                archived_task_ids = [t["task_id"] for t in old_tasks]
                if archived_task_ids:
                    ph = ",".join("?" for _ in archived_task_ids)
                    con.execute(f"DELETE FROM scope_locks WHERE task_id IN ({ph})", archived_task_ids)
                    con.execute(f"DELETE FROM messages WHERE task_id IN ({ph})", archived_task_ids)
                    con.execute(f"DELETE FROM tasks WHERE task_id IN ({ph})", archived_task_ids)
                log_event(
                    con,
                    wts,
                    actor,
                    "maintenance",
                    "compact",
                    "applied",
                    {
                        "archived_messages": len(archived_msg_ids),
                        "archived_tasks": len(archived_task_ids),
                        "archive_path": str(archive_path) if archive_path else None,
                    },
                )
            con.execute("PRAGMA optimize")
        finally:
            con.close()

        report["archive_path"] = str(archive_path) if archive_path else None
    return report
