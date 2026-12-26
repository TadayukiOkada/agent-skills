"""SQLite storage, explicit schema migrations, and atomic transaction control."""

from __future__ import annotations

from contextlib import contextmanager
import os
from pathlib import Path
import random
import sqlite3
import time
from typing import Iterator

from . import SCHEMA_VERSION
from .errors import busy_error, storage_error
from .models import now_ms
from .security import ensure_private_dir, verify_private_file

# Explicit DDL statements executed inside one atomic migration transaction (never executescript).
MIGRATION_V1_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE schema_migrations (
        version INTEGER PRIMARY KEY,
        name TEXT NOT NULL,
        applied_at_ms INTEGER NOT NULL
    )
    """,
    """
    CREATE TABLE hub_meta (
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE artifact_blobs (
        sha256 TEXT PRIMARY KEY,
        rel_path TEXT NOT NULL,
        byte_size INTEGER NOT NULL,
        mime_type TEXT NOT NULL,
        created_at_ms INTEGER NOT NULL
    )
    """,
    """
    CREATE TABLE artifact_refs (
        artifact_id TEXT PRIMARY KEY,
        sha256 TEXT NOT NULL REFERENCES artifact_blobs(sha256),
        project TEXT NOT NULL,
        kind TEXT NOT NULL CHECK(kind IN (
            'log_excerpt','diff','test_report','benchmark','config_snapshot','doc_excerpt','other'
        )),
        summary TEXT NOT NULL,
        classification TEXT NOT NULL CHECK(classification IN ('public','confidential_agents')),
        source_path TEXT,
        created_by TEXT NOT NULL,
        created_at_ms INTEGER NOT NULL,
        expires_at_ms INTEGER
    )
    """,
    """
    CREATE TABLE tasks (
        task_id TEXT PRIMARY KEY,
        project TEXT NOT NULL,
        title TEXT NOT NULL,
        description TEXT NOT NULL,
        status TEXT NOT NULL CHECK(status IN (
            'open','claimed','blocked','in_review','done','failed','cancelled'
        )),
        priority INTEGER NOT NULL DEFAULT 50,
        owner_agent TEXT,
        owner_session TEXT,
        lease_token_hash TEXT,
        lease_expires_at_ms INTEGER,
        fencing_epoch INTEGER NOT NULL DEFAULT 0,
        parent_task_id TEXT REFERENCES tasks(task_id),
        result_summary TEXT,
        result_artifact_id TEXT REFERENCES artifact_refs(artifact_id),
        failure_reason TEXT,
        metadata_json TEXT NOT NULL DEFAULT '{}',
        created_at_ms INTEGER NOT NULL,
        updated_at_ms INTEGER NOT NULL,
        completed_at_ms INTEGER
    )
    """,
    """
    CREATE TABLE scope_locks (
        lock_id TEXT PRIMARY KEY,
        task_id TEXT REFERENCES tasks(task_id),
        scope_type TEXT NOT NULL CHECK(scope_type IN ('path','worktree','branch','host','resource')),
        host_id TEXT NOT NULL DEFAULT 'local',
        scope_key TEXT NOT NULL,
        git_toplevel TEXT,
        owner_agent TEXT NOT NULL,
        owner_session TEXT NOT NULL,
        lease_token_hash TEXT NOT NULL,
        fencing_epoch INTEGER NOT NULL DEFAULT 1,
        purpose TEXT NOT NULL,
        acquired_at_ms INTEGER NOT NULL,
        expires_at_ms INTEGER NOT NULL,
        released_at_ms INTEGER
    )
    """,
    """
    CREATE TABLE messages (
        msg_id TEXT PRIMARY KEY,
        project TEXT NOT NULL,
        task_id TEXT REFERENCES tasks(task_id),
        msg_type TEXT NOT NULL CHECK(msg_type IN (
            'handoff','question','blocker','review_request','review_result','artifact_ref','status_update'
        )),
        from_agent TEXT NOT NULL,
        to_agent TEXT NOT NULL,
        subject TEXT NOT NULL,
        payload_json TEXT NOT NULL,
        payload_sha256 TEXT NOT NULL,
        artifact_ids_json TEXT NOT NULL DEFAULT '[]',
        status TEXT NOT NULL CHECK(status IN ('pending','acked','resolved','expired')),
        priority INTEGER NOT NULL DEFAULT 50,
        correlation_id TEXT,
        idempotency_key TEXT,
        sanitization_flags_json TEXT NOT NULL DEFAULT '[]',
        created_at_ms INTEGER NOT NULL,
        acked_at_ms INTEGER,
        acked_by TEXT,
        resolved_at_ms INTEGER,
        resolved_by TEXT,
        expires_at_ms INTEGER
    )
    """,
    """
    CREATE UNIQUE INDEX idx_messages_idempotency
        ON messages(project, from_agent, idempotency_key)
        WHERE idempotency_key IS NOT NULL
    """,
    """
    CREATE TABLE knowledge_items (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        item_id TEXT NOT NULL UNIQUE,
        project TEXT NOT NULL,
        kind TEXT NOT NULL CHECK(kind IN (
            'finding','decision','workaround','constraint','runbook_note','benchmark','negative_result'
        )),
        title TEXT NOT NULL,
        summary TEXT NOT NULL,
        body TEXT NOT NULL,
        tags_json TEXT NOT NULL DEFAULT '[]',
        scope_paths_json TEXT NOT NULL DEFAULT '[]',
        canonical_ref TEXT,
        canonical_heading TEXT,
        canonical_hash TEXT,
        classification TEXT NOT NULL CHECK(classification IN ('public','confidential_agents')),
        status TEXT NOT NULL CHECK(status IN ('draft','active','superseded','disputed','archived')),
        freshness TEXT NOT NULL CHECK(freshness IN (
            'fresh','suspect','stale','env_mismatch','unverified','unknown'
        )),
        confidence TEXT NOT NULL CHECK(confidence IN ('verified','observed','hypothesis')),
        trust_source TEXT NOT NULL CHECK(trust_source IN (
            'agent_verified','human_curated','external_untrusted'
        )),
        sanitization_flags_json TEXT NOT NULL DEFAULT '[]',
        version INTEGER NOT NULL DEFAULT 1,
        created_by TEXT NOT NULL,
        created_at_ms INTEGER NOT NULL,
        updated_at_ms INTEGER NOT NULL,
        verified_at_ms INTEGER,
        verified_by TEXT,
        review_after_ms INTEGER,
        last_checked_at_ms INTEGER
    )
    """,
    """
    CREATE TRIGGER trg_knowledge_immutable
    BEFORE UPDATE ON knowledge_items
    WHEN OLD.status != 'draft' AND (
        NEW.title != OLD.title OR
        NEW.summary != OLD.summary OR
        NEW.body != OLD.body OR
        NEW.status = 'draft'
    )
    BEGIN
        SELECT RAISE(ABORT, 'IMMUTABLE_KNOWLEDGE_ITEM');
    END
    """,
    """
    CREATE TABLE knowledge_evidence (
        evidence_id TEXT PRIMARY KEY,
        item_id TEXT NOT NULL REFERENCES knowledge_items(item_id),
        evidence_type TEXT NOT NULL CHECK(evidence_type IN (
            'git_blob','file_hash','command_result','tool_version','env_snapshot',
            'artifact','external_url','human_attestation'
        )),
        repo_path TEXT,
        git_commit TEXT,
        git_ref TEXT,
        target_paths_json TEXT NOT NULL DEFAULT '[]',
        blob_oids_json TEXT NOT NULL DEFAULT '{}',
        file_hashes_json TEXT NOT NULL DEFAULT '{}',
        host_id TEXT NOT NULL DEFAULT 'local',
        env_fingerprint_json TEXT NOT NULL DEFAULT '{}',
        verification_cmd TEXT,
        verification_outcome TEXT NOT NULL CHECK(verification_outcome IN ('pass','fail','observed','not_run')),
        artifact_id TEXT REFERENCES artifact_refs(artifact_id),
        observed_at_ms INTEGER NOT NULL
    )
    """,
    """
    CREATE TABLE knowledge_links (
        link_id TEXT PRIMARY KEY,
        src_item_id TEXT NOT NULL REFERENCES knowledge_items(item_id),
        dst_item_id TEXT NOT NULL REFERENCES knowledge_items(item_id),
        relation TEXT NOT NULL CHECK(relation IN ('supersedes','contradicts','supports','depends_on')),
        reason TEXT NOT NULL,
        created_by TEXT NOT NULL,
        created_at_ms INTEGER NOT NULL,
        resolved_at_ms INTEGER,
        resolved_by TEXT,
        resolution TEXT,
        UNIQUE(src_item_id, dst_item_id, relation)
    )
    """,
    """
    CREATE UNIQUE INDEX idx_single_successor
        ON knowledge_links(dst_item_id)
        WHERE relation = 'supersedes'
    """,
    """
    CREATE TABLE knowledge_promotions (
        promotion_id TEXT PRIMARY KEY,
        item_id TEXT NOT NULL REFERENCES knowledge_items(item_id),
        doc_path TEXT NOT NULL,
        heading TEXT,
        promoted_by TEXT NOT NULL,
        promoted_at_ms INTEGER NOT NULL
    )
    """,
    """
    CREATE TABLE drift_checks (
        drift_id TEXT PRIMARY KEY,
        item_id TEXT NOT NULL REFERENCES knowledge_items(item_id),
        checked_at_ms INTEGER NOT NULL,
        prev_freshness TEXT NOT NULL,
        new_freshness TEXT NOT NULL,
        signals_json TEXT NOT NULL,
        recommended_action TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE events (
        event_id INTEGER PRIMARY KEY AUTOINCREMENT,
        occurred_at_ms INTEGER NOT NULL,
        actor TEXT NOT NULL,
        entity_type TEXT NOT NULL,
        entity_id TEXT NOT NULL,
        action TEXT NOT NULL,
        details_json TEXT NOT NULL
    )
    """,
    """
    CREATE VIRTUAL TABLE knowledge_fts USING fts5(
        title,
        summary,
        body,
        tags,
        tokenize='trigram'
    )
    """,
    "CREATE INDEX idx_tasks_project_status ON tasks(project, status, priority)",
    "CREATE INDEX idx_locks_active ON scope_locks(released_at_ms, expires_at_ms, host_id, scope_type)",
    "CREATE INDEX idx_locks_task ON scope_locks(task_id, released_at_ms)",
    "CREATE INDEX idx_messages_inbox ON messages(to_agent, status, project, priority)",
    "CREATE INDEX idx_knowledge_filter ON knowledge_items(project, status, freshness, kind)",
    "CREATE INDEX idx_evidence_item ON knowledge_evidence(item_id)",
    "CREATE INDEX idx_links_dst ON knowledge_links(dst_item_id, relation)",
    "CREATE INDEX idx_drift_item ON drift_checks(item_id, checked_at_ms)",
)


def db_path_for(state_dir: Path) -> Path:
    return state_dir / "hub.sqlite3"


def artifacts_dir_for(state_dir: Path) -> Path:
    return state_dir / "artifacts"


def backups_dir_for(state_dir: Path) -> Path:
    return state_dir / "backups"


def archives_dir_for(state_dir: Path) -> Path:
    return state_dir / "archives"


def check_sqlite_capabilities() -> dict[str, object]:
    """Verify runtime SQLite supports FTS5, trigram, JSON1, and DELETE journal."""
    con = sqlite3.connect(":memory:")
    try:
        opts = [r[0] for r in con.execute("PRAGMA compile_options").fetchall()]
        fts5_ok = False
        trigram_ok = False
        json_ok = False
        try:
            con.execute("CREATE VIRTUAL TABLE _cap_fts USING fts5(x, tokenize='trigram')")
            con.execute("INSERT INTO _cap_fts VALUES ('日本語テスト')")
            rows = con.execute("SELECT x FROM _cap_fts WHERE _cap_fts MATCH '\"テスト\"'").fetchall()
            fts5_ok = True
            trigram_ok = len(rows) == 1
        except sqlite3.Error:
            pass
        try:
            res = con.execute("SELECT json_valid('{\"a\":1}')").fetchone()
            json_ok = bool(res and res[0] == 1)
        except sqlite3.Error:
            pass
        return {
            "sqlite_version": sqlite3.sqlite_version,
            "fts5": fts5_ok,
            "trigram": trigram_ok,
            "json1": json_ok,
            "compile_options_count": len(opts),
        }
    finally:
        con.close()


def _configure_connection(con: sqlite3.Connection, *, readonly: bool = False) -> None:
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys = ON")
    con.execute("PRAGMA busy_timeout = 5000")
    con.execute("PRAGMA temp_store = MEMORY")
    if not readonly:
        con.execute("PRAGMA synchronous = FULL")


def open_connection(
    state_dir: Path,
    *,
    readonly: bool = False,
    require_initialized: bool = True,
) -> sqlite3.Connection:
    """Open a verified SQLite connection enforcing private permissions and schema version."""
    ensure_private_dir(state_dir)
    db_file = db_path_for(state_dir)
    if require_initialized and not db_file.exists():
        raise storage_error(
            "E_STORAGE_CORRUPT",
            f"hub database not initialized: {db_file} (run `init` first)",
        )
    verify_private_file(db_file)
    try:
        if readonly:
            uri = f"file:{db_file}?mode=ro"
            con = sqlite3.connect(uri, uri=True, timeout=5.0, isolation_level=None)
        else:
            con = sqlite3.connect(str(db_file), timeout=5.0, isolation_level=None)
        _configure_connection(con, readonly=readonly)
    except sqlite3.DatabaseError as exc:
        raise storage_error("E_STORAGE_CORRUPT", f"cannot open hub database: {exc}") from exc

    if require_initialized:
        try:
            ver = con.execute("PRAGMA user_version").fetchone()[0]
        except sqlite3.DatabaseError as exc:
            con.close()
            raise storage_error("E_STORAGE_CORRUPT", f"database header unreadable: {exc}") from exc
        if ver != SCHEMA_VERSION:
            con.close()
            raise storage_error(
                "E_SCHEMA_MISMATCH",
                f"database schema version {ver} does not match expected version {SCHEMA_VERSION}",
                db_version=ver,
                expected_version=SCHEMA_VERSION,
            )
    return con


@contextmanager
def write_tx(con: sqlite3.Connection, *, deadline_s: float = 8.0) -> Iterator[int]:
    """Acquire BEGIN IMMEDIATE with bounded jitter retry and yield authoritative UTC ms."""
    deadline = time.monotonic() + deadline_s
    attempt = 0
    while True:
        try:
            con.execute("BEGIN IMMEDIATE")
            break
        except sqlite3.OperationalError as exc:
            msg = str(exc).lower()
            if ("locked" in msg or "busy" in msg) and time.monotonic() < deadline:
                attempt += 1
                sleep_s = min(0.05 * attempt, 0.25) * random.uniform(0.5, 1.5)
                time.sleep(sleep_s)
                continue
            if "locked" in msg or "busy" in msg:
                raise busy_error(f"database busy after {deadline_s:.1f}s: {exc}") from exc
            raise storage_error("E_STORAGE_CORRUPT", f"sqlite operational error: {exc}") from exc

    ts = now_ms()
    try:
        yield ts
        con.execute("COMMIT")
    except Exception:
        try:
            con.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise


def init_database(state_dir: Path) -> dict[str, object]:
    """Idempotently initialize private directories and SQLite v1 schema."""
    caps = check_sqlite_capabilities()
    if not (caps["fts5"] and caps["trigram"] and caps["json1"]):
        raise storage_error("E_STORAGE_CORRUPT", "SQLite missing required FTS5/trigram/JSON1", capabilities=caps)

    ensure_private_dir(state_dir)
    ensure_private_dir(artifacts_dir_for(state_dir))
    ensure_private_dir(backups_dir_for(state_dir))
    ensure_private_dir(archives_dir_for(state_dir))

    db_file = db_path_for(state_dir)
    created = not db_file.exists()
    con = open_connection(state_dir, readonly=False, require_initialized=False)
    try:
        os.chmod(db_file, 0o600)
        cur_mode = str(con.execute("PRAGMA journal_mode").fetchone()[0]).lower()
        if cur_mode != "delete":
            con.execute("PRAGMA journal_mode = DELETE")
        with write_tx(con) as ts:
            ver = con.execute("PRAGMA user_version").fetchone()[0]
            if ver == 0:
                for stmt in MIGRATION_V1_STATEMENTS:
                    con.execute(stmt)
                con.execute(
                    "INSERT INTO schema_migrations(version, name, applied_at_ms) VALUES (?, ?, ?)",
                    (SCHEMA_VERSION, "initial_v1", ts),
                )
                con.execute(
                    "INSERT INTO hub_meta(key, value) VALUES ('global_epoch', '1')"
                )
                con.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
            elif ver != SCHEMA_VERSION:
                raise storage_error(
                    "E_SCHEMA_MISMATCH",
                    f"unsupported schema version {ver} (expected {SCHEMA_VERSION})",
                )
        os.chmod(db_file, 0o600)
        return {
            "state_dir": str(state_dir),
            "db_path": str(db_file),
            "created": created,
            "schema_version": SCHEMA_VERSION,
            "journal_mode": con.execute("PRAGMA journal_mode").fetchone()[0],
            "capabilities": caps,
        }
    finally:
        con.close()
