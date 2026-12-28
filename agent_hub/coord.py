"""Coordination operations: tasks, coupled scope locks, handoffs, messages, artifacts."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import tempfile
from typing import Any

from .db import artifacts_dir_for, open_connection, write_tx
from .errors import conflict_error, fencing_error, not_found_error, storage_error, validation_error
from .models import (
    ALLOWED_TRANSITIONS,
    ARTIFACT_KINDS,
    CLASSIFICATIONS,
    DEFAULT_LEASE_TTL_S,
    LOCK_HOLDING_STATUSES,
    MAX_ARTIFACT_BYTES,
    MAX_DESC_BYTES,
    MAX_LEASE_TTL_S,
    MAX_METADATA_BYTES,
    MAX_PAYLOAD_BYTES,
    MAX_PURPOSE_BYTES,
    MAX_SUBJECT_BYTES,
    MAX_SUMMARY_BYTES,
    MAX_TITLE_BYTES,
    MIN_LEASE_TTL_S,
    TERMINAL_TASK_STATUSES,
    hash_token,
    new_id,
    new_lease_token,
    now_ms,
    validate_msg_payload,
)
from .security import (
    canonicalize_scope,
    check_confidential_paths,
    ensure_private_dir,
    read_checked_bytes,
    safe_git_env,
    sanitize_json_value,
    sanitize_text,
    scan_secrets,
    scopes_conflict,
    strip_dangerous_chars,
    validate_identifier,
    verify_private_file,
)


def log_event(
    con: sqlite3.Connection,
    ts: int,
    actor: str,
    entity_type: str,
    entity_id: str,
    action: str,
    details: dict[str, Any],
) -> None:
    con.execute(
        """
        INSERT INTO events(occurred_at_ms, actor, entity_type, entity_id, action, details_json)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (ts, actor, entity_type, entity_id, action, json.dumps(details, ensure_ascii=False, sort_keys=True)),
    )


def _validate_ttl(ttl_s: int) -> int:
    if not isinstance(ttl_s, int) or ttl_s < MIN_LEASE_TTL_S or ttl_s > MAX_LEASE_TTL_S:
        raise validation_error(
            f"ttl_s must be between {MIN_LEASE_TTL_S} and {MAX_LEASE_TTL_S} seconds",
            ttl_s=ttl_s,
        )
    return ttl_s


def _expire_stale_locks(con: sqlite3.Connection, ts: int) -> int:
    rows = con.execute(
        "SELECT lock_id, task_id, scope_key FROM scope_locks WHERE released_at_ms IS NULL AND expires_at_ms <= ?",
        (ts,),
    ).fetchall()
    if not rows:
        return 0
    con.execute(
        "UPDATE scope_locks SET released_at_ms = expires_at_ms WHERE released_at_ms IS NULL AND expires_at_ms <= ?",
        (ts,),
    )
    for row in rows:
        log_event(
            con,
            ts,
            "system",
            "lock",
            row["lock_id"],
            "expired",
            {"task_id": row["task_id"], "scope_key": row["scope_key"]},
        )
    return len(rows)


def _check_worktree_dirty(local_path: str) -> bool:
    """Read-only dirty check for reclaimed local worktree scopes."""
    p = Path(local_path)
    target = p if p.is_dir() else p.parent
    if not target.is_dir():
        return False
    try:
        proc = subprocess.run(
            ["git", "-C", str(target), "status", "--porcelain"],
            env=safe_git_env(),
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return proc.returncode == 0 and bool(proc.stdout.strip())


def _parse_scope_specs(
    scopes: list[dict[str, Any]] | None,
) -> list[tuple[str, str, str, str | None, str]]:
    """Validate, canonicalize, and confidential-check scope specifications outside write_tx."""
    if not scopes:
        return []
    parsed: list[tuple[str, str, str, str | None, str]] = []
    local_ref_paths: list[str] = []
    for item in scopes:
        if not isinstance(item, dict):
            raise validation_error("each scope must be an object with scope_type and scope_key")
        stype = item.get("scope_type", "")
        skey = item.get("scope_key", "")
        host_id = item.get("host_id") or "local"
        purpose_raw = item.get("purpose") or "task scope lock"
        purpose, _ = sanitize_text(str(purpose_raw), field="scope.purpose", max_bytes=MAX_PURPOSE_BYTES)
        c_type, c_host, c_key, c_top = canonicalize_scope(str(stype), str(skey), str(host_id))
        if c_host == "local" and c_type in ("path", "worktree"):
            local_ref_paths.append(c_key)
        elif c_host == "local" and c_type == "branch":
            local_ref_paths.append(c_key.split("::", 1)[0])
        parsed.append((c_type, c_host, c_key, c_top, purpose))
    if local_ref_paths:
        check_confidential_paths(local_ref_paths, mode="reference", purpose="agents")
    # Sort deterministically to prevent multi-scope acquisition ordering anomalies.
    parsed.sort(key=lambda x: (x[1], x[0], x[2]))
    return parsed


def _check_scope_conflicts_in_tx(
    con: sqlite3.Connection,
    ts: int,
    candidate_scopes: list[tuple[str, str, str, str | None, str]],
    *,
    ignore_task_id: str | None = None,
) -> None:
    if not candidate_scopes:
        return
    active_locks = con.execute(
        """
        SELECT lock_id, task_id, scope_type, host_id, scope_key, git_toplevel, owner_agent, owner_session, expires_at_ms
        FROM scope_locks
        WHERE released_at_ms IS NULL AND expires_at_ms > ?
        """,
        (ts,),
    ).fetchall()
    for c_type, c_host, c_key, c_top, _ in candidate_scopes:
        for row in active_locks:
            if ignore_task_id and row["task_id"] == ignore_task_id:
                continue
            if scopes_conflict(
                c_type,
                c_host,
                c_key,
                c_top,
                row["scope_type"],
                row["host_id"],
                row["scope_key"],
                row["git_toplevel"],
            ):
                raise conflict_error(
                    "E_LOCK_CONFLICT",
                    f"scope ({c_host}:{c_type}:{c_key}) conflicts with active lock {row['lock_id']} "
                    f"held by {row['owner_agent']}; ask the holder or wait until it expires",
                    conflict={
                        "lock_id": row["lock_id"],
                        "task_id": row["task_id"],
                        "scope_type": row["scope_type"],
                        "host_id": row["host_id"],
                        "scope_key": row["scope_key"],
                        "owner_agent": row["owner_agent"],
                        "expires_at_ms": row["expires_at_ms"],
                    },
                )


def _format_task_row(row: sqlite3.Row, locks: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    out = {
        "task_id": row["task_id"],
        "project": row["project"],
        "title": row["title"],
        "description": row["description"],
        "status": row["status"],
        "priority": row["priority"],
        "owner_agent": row["owner_agent"],
        "owner_session": row["owner_session"],
        "lease_expires_at_ms": row["lease_expires_at_ms"],
        "fencing_epoch": row["fencing_epoch"],
        "parent_task_id": row["parent_task_id"],
        "result_summary": row["result_summary"],
        "result_artifact_id": row["result_artifact_id"],
        "failure_reason": row["failure_reason"],
        "metadata": json.loads(row["metadata_json"]),
        "created_at_ms": row["created_at_ms"],
        "updated_at_ms": row["updated_at_ms"],
        "completed_at_ms": row["completed_at_ms"],
    }
    if locks is not None:
        out["active_locks"] = locks
    return out


def _format_lock_row(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "lock_id": row["lock_id"],
        "task_id": row["task_id"],
        "scope_type": row["scope_type"],
        "host_id": row["host_id"],
        "scope_key": row["scope_key"],
        "git_toplevel": row["git_toplevel"],
        "owner_agent": row["owner_agent"],
        "owner_session": row["owner_session"],
        "fencing_epoch": row["fencing_epoch"],
        "purpose": row["purpose"],
        "acquired_at_ms": row["acquired_at_ms"],
        "expires_at_ms": row["expires_at_ms"],
        "released_at_ms": row["released_at_ms"],
    }


def _format_msg_row(row: sqlite3.Row) -> dict[str, Any]:
    flags = json.loads(row["sanitization_flags_json"])
    return {
        "msg_id": row["msg_id"],
        "project": row["project"],
        "task_id": row["task_id"],
        "msg_type": row["msg_type"],
        "from_agent": row["from_agent"],
        "to_agent": row["to_agent"],
        "subject": row["subject"],
        "payload": json.loads(row["payload_json"]),
        "artifact_ids": json.loads(row["artifact_ids_json"]),
        "status": row["status"],
        "priority": row["priority"],
        "correlation_id": row["correlation_id"],
        "idempotency_key": row["idempotency_key"],
        "sanitization_flags": flags,
        "untrusted": True,
        "created_at_ms": row["created_at_ms"],
        "acked_at_ms": row["acked_at_ms"],
        "acked_by": row["acked_by"],
        "resolved_at_ms": row["resolved_at_ms"],
        "resolved_by": row["resolved_by"],
        "expires_at_ms": row["expires_at_ms"],
    }


# ---- Tasks ---------------------------------------------------------------------------


def task_create(
    state_dir: Path,
    *,
    project: str,
    title: str,
    actor: str,
    description: str = "",
    priority: int = 50,
    parent_task_id: str | None = None,
    metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
    project_id = validate_identifier(project, "project")
    actor_id = validate_identifier(actor, "actor")
    title_clean, _ = sanitize_text(title, field="title", max_bytes=MAX_TITLE_BYTES)
    desc_clean, _ = sanitize_text(description, field="description", max_bytes=MAX_DESC_BYTES, allow_empty=True)
    if not isinstance(priority, int) or priority < 0 or priority > 100:
        raise validation_error("priority must be an integer between 0 and 100")
    meta_clean, _ = sanitize_json_value(metadata or {}, field="metadata", max_bytes=MAX_METADATA_BYTES)

    con = open_connection(state_dir)
    try:
        with write_tx(con) as ts:
            if parent_task_id:
                parent = con.execute("SELECT 1 FROM tasks WHERE task_id = ?", (parent_task_id,)).fetchone()
                if not parent:
                    raise not_found_error(f"parent_task_id not found: {parent_task_id}")
            task_id = new_id("tsk")
            con.execute(
                """
                INSERT INTO tasks(
                    task_id, project, title, description, status, priority,
                    parent_task_id, metadata_json, created_at_ms, updated_at_ms
                )
                VALUES (?, ?, ?, ?, 'open', ?, ?, ?, ?, ?)
                """,
                (
                    task_id,
                    project_id,
                    title_clean,
                    desc_clean,
                    priority,
                    parent_task_id,
                    json.dumps(meta_clean, ensure_ascii=False, sort_keys=True),
                    ts,
                    ts,
                ),
            )
            log_event(con, ts, actor_id, "task", task_id, "created", {"project": project_id, "priority": priority})
            row = con.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
            return _format_task_row(row, [])
    finally:
        con.close()


def task_list(
    state_dir: Path,
    *,
    project: str | None = None,
    status: str | None = None,
    owner: str | None = None,
    limit: int = 50,
) -> list[dict[str, Any]]:
    clauses: list[str] = []
    params: list[Any] = []
    if project:
        clauses.append("project = ?")
        params.append(project)
    if status:
        clauses.append("status = ?")
        params.append(status)
    if owner:
        clauses.append("owner_agent = ?")
        params.append(owner)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    params.append(max(1, min(int(limit), 500)))

    con = open_connection(state_dir, readonly=True)
    try:
        rows = con.execute(
            f"SELECT * FROM tasks {where} ORDER BY priority ASC, created_at_ms ASC LIMIT ?",
            params,
        ).fetchall()
        return [_format_task_row(r) for r in rows]
    finally:
        con.close()


def task_show(state_dir: Path, *, task_id: str) -> dict[str, Any]:
    con = open_connection(state_dir, readonly=True)
    try:
        row = con.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
        if not row:
            raise not_found_error(f"task not found: {task_id}")
        locks = con.execute(
            "SELECT * FROM scope_locks WHERE task_id = ? AND released_at_ms IS NULL ORDER BY acquired_at_ms ASC",
            (task_id,),
        ).fetchall()
        return _format_task_row(row, [_format_lock_row(lk) for lk in locks])
    finally:
        con.close()


def lease_holder(state_dir: Path, *, entity: str, entity_id: str) -> dict[str, Any] | None:
    """Describe who holds a live task lease or scope lock, or return None if nobody does."""
    ts = now_ms()
    con = open_connection(state_dir, readonly=True)
    try:
        if entity == "task":
            row = con.execute(
                """
                SELECT owner_agent, owner_session, status, NULL AS coupled_task_id FROM tasks
                WHERE task_id = ? AND lease_token_hash IS NOT NULL AND lease_expires_at_ms > ?
                """,
                (entity_id, ts),
            ).fetchone()
        else:
            row = con.execute(
                """
                SELECT owner_agent, owner_session, NULL AS status, task_id AS coupled_task_id FROM scope_locks
                WHERE lock_id = ? AND released_at_ms IS NULL AND expires_at_ms > ?
                """,
                (entity_id, ts),
            ).fetchone()
        return dict(row) if row else None
    finally:
        con.close()


def task_claim(
    state_dir: Path,
    *,
    task_id: str,
    agent: str,
    session: str,
    ttl_s: int = DEFAULT_LEASE_TTL_S,
    scopes: list[dict[str, Any]] | None = None,
    reclaim_expired: bool = False,
) -> tuple[dict[str, Any], list[str]]:
    """Atomically claim a task and acquire all requested scope locks in one transaction."""
    agent_id = validate_identifier(agent, "agent")
    session_id = validate_identifier(session, "session")
    ttl = _validate_ttl(ttl_s)
    parsed_scopes = _parse_scope_specs(scopes)
    warnings: list[str] = []

    con = open_connection(state_dir)
    try:
        with write_tx(con) as ts:
            _expire_stale_locks(con, ts)
            row = con.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
            if not row:
                raise not_found_error(f"task not found: {task_id}")

            status = row["status"]
            was_reclaimed = False
            if status in TERMINAL_TASK_STATUSES:
                raise fencing_error(
                    "E_INVALID_TRANSITION",
                    f"cannot claim terminal task {task_id} in status {status}",
                    status=status,
                )
            if status in LOCK_HOLDING_STATUSES:
                exp = row["lease_expires_at_ms"]
                expired = exp is None or exp <= ts
                if not expired:
                    raise conflict_error(
                        "E_ALREADY_CLAIMED",
                        f"task {task_id} is currently {status} by {row['owner_agent']} until {exp}; "
                        "ask the holder or wait until it expires",
                        owner_agent=row["owner_agent"],
                        status=status,
                        lease_expires_at_ms=exp,
                    )
                if not reclaim_expired:
                    raise conflict_error(
                        "E_ALREADY_CLAIMED",
                        f"task {task_id} lease expired in status {status}; pass --reclaim-expired to take over",
                        owner_agent=row["owner_agent"],
                        status=status,
                        lease_expires_at_ms=exp,
                        expired=True,
                    )
                was_reclaimed = True
                # Release any leftover locks from the expired owner before checking conflicts.
                con.execute(
                    "UPDATE scope_locks SET released_at_ms = ? WHERE task_id = ? AND released_at_ms IS NULL",
                    (ts, task_id),
                )

            _check_scope_conflicts_in_tx(con, ts, parsed_scopes)

            token = new_lease_token()
            token_hash = hash_token(token)
            new_epoch = int(row["fencing_epoch"]) + 1
            expires_at = ts + ttl * 1000

            cur = con.execute(
                """
                UPDATE tasks
                SET status = 'claimed',
                    owner_agent = ?,
                    owner_session = ?,
                    lease_token_hash = ?,
                    lease_expires_at_ms = ?,
                    fencing_epoch = ?,
                    updated_at_ms = ?
                WHERE task_id = ? AND fencing_epoch = ?
                """,
                (agent_id, session_id, token_hash, expires_at, new_epoch, ts, task_id, row["fencing_epoch"]),
            )
            if cur.rowcount != 1:
                raise conflict_error("E_ALREADY_CLAIMED", f"concurrent modification claiming {task_id}")

            created_locks: list[dict[str, Any]] = []
            for c_type, c_host, c_key, c_top, purpose in parsed_scopes:
                lock_id = new_id("lck")
                con.execute(
                    """
                    INSERT INTO scope_locks(
                        lock_id, task_id, scope_type, host_id, scope_key, git_toplevel,
                        owner_agent, owner_session, lease_token_hash, fencing_epoch,
                        purpose, acquired_at_ms, expires_at_ms
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        lock_id,
                        task_id,
                        c_type,
                        c_host,
                        c_key,
                        c_top,
                        agent_id,
                        session_id,
                        token_hash,
                        new_epoch,
                        purpose,
                        ts,
                        expires_at,
                    ),
                )
                lrow = con.execute("SELECT * FROM scope_locks WHERE lock_id = ?", (lock_id,)).fetchone()
                created_locks.append(_format_lock_row(lrow))

            log_event(
                con,
                ts,
                agent_id,
                "task",
                task_id,
                "reclaimed" if was_reclaimed else "claimed",
                {
                    "session": session_id,
                    "fencing_epoch": new_epoch,
                    "expires_at_ms": expires_at,
                    "lock_count": len(created_locks),
                },
            )
            updated = con.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
            result = _format_task_row(updated, created_locks)
            result["lease_token"] = token

        # Post-commit read-only dirty worktree check on reclaim (never run git inside write_tx).
        if was_reclaimed:
            for c_type, c_host, c_key, _, _ in parsed_scopes:
                if c_host == "local" and c_type in ("path", "worktree") and _check_worktree_dirty(c_key):
                    warnings.append(
                        f"reclaimed local scope has uncommitted git changes; inspect before editing: {c_key}"
                    )
        return result, warnings
    finally:
        con.close()


def task_renew(
    state_dir: Path,
    *,
    task_id: str,
    lease_token: str,
    agent: str,
    session: str,
    ttl_s: int = DEFAULT_LEASE_TTL_S,
) -> dict[str, Any]:
    """Atomically renew a task lease and ALL its coupled scope locks; fail if any lock lapsed."""
    agent_id = validate_identifier(agent, "agent")
    session_id = validate_identifier(session, "session")
    ttl = _validate_ttl(ttl_s)
    tok_hash = hash_token(lease_token)

    con = open_connection(state_dir)
    try:
        with write_tx(con) as ts:
            _expire_stale_locks(con, ts)
            row = con.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
            if not row:
                raise not_found_error(f"task not found: {task_id}")
            if row["status"] not in LOCK_HOLDING_STATUSES:
                raise fencing_error(
                    "E_INVALID_TRANSITION",
                    f"task {task_id} in status {row['status']} cannot be renewed",
                )
            if (
                row["lease_token_hash"] != tok_hash
                or row["owner_session"] != session_id
                or row["lease_expires_at_ms"] is None
                or row["lease_expires_at_ms"] <= ts
            ):
                raise fencing_error(
                    "E_FENCING_STALE",
                    f"stale or expired lease token for task {task_id}",
                    task_id=task_id,
                    fencing_epoch=row["fencing_epoch"],
                )

            # Verify no lock belonging to this epoch was already expired or lost.
            lost = con.execute(
                """
                SELECT lock_id FROM scope_locks
                WHERE task_id = ? AND fencing_epoch = ? AND released_at_ms IS NOT NULL
                """,
                (task_id, row["fencing_epoch"]),
            ).fetchone()
            if lost:
                raise fencing_error(
                    "E_FENCING_STALE",
                    f"task {task_id} lost coupled lock {lost['lock_id']}; re-claim required",
                    lost_lock_id=lost["lock_id"],
                )

            new_exp = ts + ttl * 1000
            cur = con.execute(
                """
                UPDATE tasks
                SET lease_expires_at_ms = ?, updated_at_ms = ?
                WHERE task_id = ? AND fencing_epoch = ? AND lease_token_hash = ? AND lease_expires_at_ms > ?
                """,
                (new_exp, ts, task_id, row["fencing_epoch"], tok_hash, ts),
            )
            if cur.rowcount != 1:
                raise fencing_error("E_FENCING_STALE", f"lease renewal CAS failed for {task_id}")

            con.execute(
                """
                UPDATE scope_locks
                SET expires_at_ms = ?
                WHERE task_id = ? AND fencing_epoch = ? AND lease_token_hash = ? AND released_at_ms IS NULL
                """,
                (new_exp, task_id, row["fencing_epoch"], tok_hash),
            )
            log_event(
                con,
                ts,
                agent_id,
                "task",
                task_id,
                "renewed",
                {"fencing_epoch": row["fencing_epoch"], "expires_at_ms": new_exp},
            )
            updated = con.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
            locks = con.execute(
                "SELECT * FROM scope_locks WHERE task_id = ? AND released_at_ms IS NULL",
                (task_id,),
            ).fetchall()
            return _format_task_row(updated, [_format_lock_row(lk) for lk in locks])
    finally:
        con.close()


def task_transition(
    state_dir: Path,
    *,
    task_id: str,
    to_status: str,
    actor: str,
    actor_role: str = "owner",
    lease_token: str | None = None,
    session: str | None = None,
    summary: str | None = None,
    failure_reason: str | None = None,
    artifact_id: str | None = None,
) -> dict[str, Any]:
    """Transition task state enforcing the state x actor_role permission matrix and fencing."""
    actor_id = validate_identifier(actor, "actor")
    if actor_role not in ("owner", "reviewer", "admin"):
        raise validation_error("actor_role must be owner|reviewer|admin")
    summary_clean = None
    if summary is not None:
        summary_clean, _ = sanitize_text(summary, field="summary", max_bytes=MAX_DESC_BYTES, allow_empty=True)
    reason_clean = None
    if failure_reason is not None:
        reason_clean, _ = sanitize_text(failure_reason, field="failure_reason", max_bytes=MAX_DESC_BYTES)

    con = open_connection(state_dir)
    try:
        with write_tx(con) as ts:
            _expire_stale_locks(con, ts)
            row = con.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
            if not row:
                raise not_found_error(f"task not found: {task_id}")
            from_status = row["status"]
            allowed = ALLOWED_TRANSITIONS.get((from_status, to_status))
            if not allowed:
                raise fencing_error(
                    "E_INVALID_TRANSITION",
                    f"transition {from_status} -> {to_status} is not allowed",
                    from_status=from_status,
                    to_status=to_status,
                )
            if actor_role not in allowed:
                raise fencing_error(
                    "E_UNAUTHORIZED_ACTOR",
                    f"role {actor_role!r} cannot transition {from_status} -> {to_status}",
                )

            if artifact_id:
                art = con.execute("SELECT 1 FROM artifact_refs WHERE artifact_id = ?", (artifact_id,)).fetchone()
                if not art:
                    raise not_found_error(f"artifact not found: {artifact_id}")

            # Roles are self-declared, so a role alone never ends a live lease. The exception is a
            # reviewer, who acts only on tasks that their holder put in review.
            lease_live = row["lease_expires_at_ms"] is not None and row["lease_expires_at_ms"] > ts
            needs_token = from_status in LOCK_HOLDING_STATUSES and (
                actor_role == "owner" or (actor_role == "admin" and lease_live)
            )
            if needs_token:
                if not lease_token:
                    if actor_role == "admin":
                        raise fencing_error(
                            "E_FENCING_STALE",
                            f"task {task_id} has a live lease held by {row['owner_agent']}; role 'admin' can "
                            "transition it without the lease token only after the lease expires",
                            owner_agent=row["owner_agent"],
                            lease_expires_at_ms=row["lease_expires_at_ms"],
                        )
                    raise fencing_error(
                        "E_FENCING_STALE",
                        "owner transition requires lease_token"
                        if lease_live
                        else f"the lease on {task_id} has expired; claim it again with --reclaim-expired",
                    )
                tok_hash = hash_token(lease_token)
                if (
                    row["lease_token_hash"] != tok_hash
                    or (session and row["owner_session"] != session)
                    or row["lease_expires_at_ms"] is None
                    or row["lease_expires_at_ms"] <= ts
                ):
                    raise fencing_error(
                        "E_FENCING_STALE",
                        f"stale or expired lease token for transition on {task_id}",
                        fencing_epoch=row["fencing_epoch"],
                    )

            releases_locks = to_status in TERMINAL_TASK_STATUSES or to_status == "open"
            completed_at = ts if to_status in TERMINAL_TASK_STATUSES else row["completed_at_ms"]

            if releases_locks:
                con.execute(
                    "UPDATE scope_locks SET released_at_ms = ? WHERE task_id = ? AND released_at_ms IS NULL",
                    (ts, task_id),
                )
                cur = con.execute(
                    """
                    UPDATE tasks
                    SET status = ?,
                        owner_agent = CASE WHEN ? = 'open' THEN NULL ELSE owner_agent END,
                        owner_session = CASE WHEN ? = 'open' THEN NULL ELSE owner_session END,
                        lease_token_hash = NULL,
                        lease_expires_at_ms = NULL,
                        result_summary = COALESCE(?, result_summary),
                        result_artifact_id = COALESCE(?, result_artifact_id),
                        failure_reason = COALESCE(?, failure_reason),
                        updated_at_ms = ?,
                        completed_at_ms = ?
                    WHERE task_id = ? AND fencing_epoch = ?
                    """,
                    (
                        to_status,
                        to_status,
                        to_status,
                        summary_clean,
                        artifact_id,
                        reason_clean,
                        ts,
                        completed_at,
                        task_id,
                        row["fencing_epoch"],
                    ),
                )
            else:
                cur = con.execute(
                    """
                    UPDATE tasks
                    SET status = ?,
                        result_summary = COALESCE(?, result_summary),
                        result_artifact_id = COALESCE(?, result_artifact_id),
                        failure_reason = COALESCE(?, failure_reason),
                        updated_at_ms = ?
                    WHERE task_id = ? AND fencing_epoch = ?
                    """,
                    (
                        to_status,
                        summary_clean,
                        artifact_id,
                        reason_clean,
                        ts,
                        task_id,
                        row["fencing_epoch"],
                    ),
                )

            if cur.rowcount != 1:
                raise fencing_error("E_FENCING_STALE", f"concurrent transition conflict on {task_id}")

            log_event(
                con,
                ts,
                actor_id,
                "task",
                task_id,
                f"transition:{from_status}->{to_status}",
                {"actor_role": actor_role, "released_locks": releases_locks},
            )
            updated = con.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
            locks = con.execute(
                "SELECT * FROM scope_locks WHERE task_id = ? AND released_at_ms IS NULL",
                (task_id,),
            ).fetchall()
            return _format_task_row(updated, [_format_lock_row(lk) for lk in locks])
    finally:
        con.close()


def task_release(
    state_dir: Path,
    *,
    task_id: str,
    lease_token: str,
    actor: str,
    session: str | None = None,
) -> dict[str, Any]:
    """Release a claimed task and all coupled locks back to open."""
    actor_id = validate_identifier(actor, "actor")
    tok_hash = hash_token(lease_token)
    con = open_connection(state_dir)
    try:
        with write_tx(con) as ts:
            _expire_stale_locks(con, ts)
            row = con.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
            if not row:
                raise not_found_error(f"task not found: {task_id}")
            if row["status"] not in LOCK_HOLDING_STATUSES:
                raise fencing_error("E_INVALID_TRANSITION", f"task {task_id} is not held ({row['status']})")
            if (
                row["lease_token_hash"] != tok_hash
                or (session and row["owner_session"] != session)
                or row["lease_expires_at_ms"] is None
                or row["lease_expires_at_ms"] <= ts
            ):
                raise fencing_error("E_FENCING_STALE", f"stale or expired lease token for release on {task_id}")

            con.execute(
                "UPDATE scope_locks SET released_at_ms = ? WHERE task_id = ? AND released_at_ms IS NULL",
                (ts, task_id),
            )
            cur = con.execute(
                """
                UPDATE tasks
                SET status = 'open',
                    owner_agent = NULL,
                    owner_session = NULL,
                    lease_token_hash = NULL,
                    lease_expires_at_ms = NULL,
                    updated_at_ms = ?
                WHERE task_id = ? AND fencing_epoch = ? AND lease_token_hash = ?
                """,
                (ts, task_id, row["fencing_epoch"], tok_hash),
            )
            if cur.rowcount != 1:
                raise fencing_error("E_FENCING_STALE", f"release CAS failed on {task_id}")
            log_event(con, ts, actor_id, "task", task_id, "released", {"fencing_epoch": row["fencing_epoch"]})
            updated = con.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
            return _format_task_row(updated, [])
    finally:
        con.close()


def task_handoff(
    state_dir: Path,
    *,
    task_id: str,
    lease_token: str,
    from_agent: str,
    to_agent: str,
    subject: str,
    payload: dict[str, Any],
    next_status: str = "open",
    session: str | None = None,
    artifact_ids: list[str] | None = None,
    idempotency_key: str | None = None,
) -> dict[str, Any]:
    """Atomically send a structured handoff message and release/transition the task."""
    if next_status not in ("open", "in_review", "blocked"):
        raise validation_error("task_handoff next_status must be open|in_review|blocked")
    from_id = validate_identifier(from_agent, "from_agent")
    to_id = validate_identifier(to_agent, "to_agent")
    subj_clean, s_flags = sanitize_text(subject, field="subject", max_bytes=MAX_SUBJECT_BYTES)
    validated = validate_msg_payload("handoff", payload)
    clean_payload, p_flags = sanitize_json_value(validated, field="payload", max_bytes=MAX_PAYLOAD_BYTES)
    all_flags = sorted(set(s_flags + p_flags))
    payload_str = json.dumps(clean_payload, ensure_ascii=False, sort_keys=True)
    payload_sha = hashlib.sha256(payload_str.encode("utf-8")).hexdigest()
    tok_hash = hash_token(lease_token)
    art_list = list(artifact_ids or [])

    con = open_connection(state_dir)
    try:
        with write_tx(con) as ts:
            _expire_stale_locks(con, ts)
            row = con.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
            if not row:
                raise not_found_error(f"task not found: {task_id}")
            if row["status"] not in LOCK_HOLDING_STATUSES:
                raise fencing_error("E_INVALID_TRANSITION", f"task {task_id} is not held ({row['status']})")
            if (
                row["lease_token_hash"] != tok_hash
                or (session and row["owner_session"] != session)
                or row["lease_expires_at_ms"] is None
                or row["lease_expires_at_ms"] <= ts
            ):
                raise fencing_error("E_FENCING_STALE", f"stale or expired lease token for handoff on {task_id}")

            for aid in art_list:
                if not con.execute("SELECT 1 FROM artifact_refs WHERE artifact_id = ?", (aid,)).fetchone():
                    raise not_found_error(f"artifact not found: {aid}")

            msg_id = new_id("msg")
            if idempotency_key:
                existing = con.execute(
                    "SELECT * FROM messages WHERE project = ? AND from_agent = ? AND idempotency_key = ?",
                    (row["project"], from_id, idempotency_key),
                ).fetchone()
                if existing:
                    if existing["payload_sha256"] != payload_sha:
                        raise validation_error("idempotency_key reused with different payload")
                    return {
                        "task": _format_task_row(row),
                        "message": _format_msg_row(existing),
                        "idempotent_replay": True,
                    }

            con.execute(
                """
                INSERT INTO messages(
                    msg_id, project, task_id, msg_type, from_agent, to_agent, subject,
                    payload_json, payload_sha256, artifact_ids_json, status, priority,
                    idempotency_key, sanitization_flags_json, created_at_ms
                )
                VALUES (?, ?, ?, 'handoff', ?, ?, ?, ?, ?, ?, 'pending', ?, ?, ?, ?)
                """,
                (
                    msg_id,
                    row["project"],
                    task_id,
                    from_id,
                    to_id,
                    subj_clean,
                    payload_str,
                    payload_sha,
                    json.dumps(art_list),
                    row["priority"],
                    idempotency_key,
                    json.dumps(all_flags),
                    ts,
                ),
            )

            # Release locks when returning to open; keep or release according to next_status.
            if next_status == "open":
                con.execute(
                    "UPDATE scope_locks SET released_at_ms = ? WHERE task_id = ? AND released_at_ms IS NULL",
                    (ts, task_id),
                )
                con.execute(
                    """
                    UPDATE tasks
                    SET status = 'open',
                        owner_agent = NULL,
                        owner_session = NULL,
                        lease_token_hash = NULL,
                        lease_expires_at_ms = NULL,
                        updated_at_ms = ?
                    WHERE task_id = ? AND fencing_epoch = ? AND lease_token_hash = ?
                    """,
                    (ts, task_id, row["fencing_epoch"], tok_hash),
                )
            else:
                con.execute(
                    """
                    UPDATE tasks
                    SET status = ?, updated_at_ms = ?
                    WHERE task_id = ? AND fencing_epoch = ? AND lease_token_hash = ?
                    """,
                    (next_status, ts, task_id, row["fencing_epoch"], tok_hash),
                )

            log_event(
                con,
                ts,
                from_id,
                "task",
                task_id,
                "handoff",
                {"to_agent": to_id, "msg_id": msg_id, "next_status": next_status},
            )
            trow = con.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
            mrow = con.execute("SELECT * FROM messages WHERE msg_id = ?", (msg_id,)).fetchone()
            return {"task": _format_task_row(trow), "message": _format_msg_row(mrow), "idempotent_replay": False}
    finally:
        con.close()


# ---- Standalone Scope Locks ----------------------------------------------------------


def lock_acquire(
    state_dir: Path,
    *,
    scope_type: str,
    scope_key: str,
    agent: str,
    session: str,
    purpose: str,
    host_id: str = "local",
    ttl_s: int = DEFAULT_LEASE_TTL_S,
    task_id: str | None = None,
) -> dict[str, Any]:
    agent_id = validate_identifier(agent, "agent")
    session_id = validate_identifier(session, "session")
    ttl = _validate_ttl(ttl_s)
    parsed = _parse_scope_specs(
        [{"scope_type": scope_type, "scope_key": scope_key, "host_id": host_id, "purpose": purpose}]
    )
    c_type, c_host, c_key, c_top, purpose_clean = parsed[0]

    con = open_connection(state_dir)
    try:
        with write_tx(con) as ts:
            _expire_stale_locks(con, ts)
            if task_id:
                trow = con.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
                if not trow:
                    raise not_found_error(f"task not found: {task_id}")
            # Never waive conflict by owner_agent alone; every acquisition checks active locks.
            _check_scope_conflicts_in_tx(con, ts, parsed)

            token = new_lease_token()
            token_hash = hash_token(token)
            lock_id = new_id("lck")
            expires_at = ts + ttl * 1000
            con.execute(
                """
                INSERT INTO scope_locks(
                    lock_id, task_id, scope_type, host_id, scope_key, git_toplevel,
                    owner_agent, owner_session, lease_token_hash, fencing_epoch,
                    purpose, acquired_at_ms, expires_at_ms
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?)
                """,
                (
                    lock_id,
                    task_id,
                    c_type,
                    c_host,
                    c_key,
                    c_top,
                    agent_id,
                    session_id,
                    token_hash,
                    purpose_clean,
                    ts,
                    expires_at,
                ),
            )
            log_event(con, ts, agent_id, "lock", lock_id, "acquired", {"scope": f"{c_host}:{c_type}:{c_key}"})
            row = con.execute("SELECT * FROM scope_locks WHERE lock_id = ?", (lock_id,)).fetchone()
            out = _format_lock_row(row)
            out["lease_token"] = token
            return out
    finally:
        con.close()


def lock_renew(
    state_dir: Path,
    *,
    lock_id: str,
    lease_token: str,
    agent: str,
    ttl_s: int = DEFAULT_LEASE_TTL_S,
) -> dict[str, Any]:
    agent_id = validate_identifier(agent, "agent")
    ttl = _validate_ttl(ttl_s)
    tok_hash = hash_token(lease_token)
    con = open_connection(state_dir)
    try:
        with write_tx(con) as ts:
            _expire_stale_locks(con, ts)
            row = con.execute("SELECT * FROM scope_locks WHERE lock_id = ?", (lock_id,)).fetchone()
            if not row:
                raise not_found_error(f"lock not found: {lock_id}")
            if row["task_id"]:
                raise fencing_error(
                    "E_INVALID_TRANSITION",
                    f"lock {lock_id} is coupled to task {row['task_id']}; renew via `task renew`",
                )
            if row["released_at_ms"] is not None or row["lease_token_hash"] != tok_hash or row["expires_at_ms"] <= ts:
                raise fencing_error("E_FENCING_STALE", f"stale or expired token for lock {lock_id}")
            new_exp = ts + ttl * 1000
            cur = con.execute(
                """
                UPDATE scope_locks SET expires_at_ms = ?
                WHERE lock_id = ? AND lease_token_hash = ? AND released_at_ms IS NULL AND expires_at_ms > ?
                """,
                (new_exp, lock_id, tok_hash, ts),
            )
            if cur.rowcount != 1:
                raise fencing_error("E_FENCING_STALE", f"lock renew CAS failed for {lock_id}")
            log_event(con, ts, agent_id, "lock", lock_id, "renewed", {"expires_at_ms": new_exp})
            updated = con.execute("SELECT * FROM scope_locks WHERE lock_id = ?", (lock_id,)).fetchone()
            return _format_lock_row(updated)
    finally:
        con.close()


def lock_release(
    state_dir: Path,
    *,
    lock_id: str,
    lease_token: str,
    agent: str,
) -> dict[str, Any]:
    agent_id = validate_identifier(agent, "agent")
    tok_hash = hash_token(lease_token)
    con = open_connection(state_dir)
    try:
        with write_tx(con) as ts:
            _expire_stale_locks(con, ts)
            row = con.execute("SELECT * FROM scope_locks WHERE lock_id = ?", (lock_id,)).fetchone()
            if not row:
                raise not_found_error(f"lock not found: {lock_id}")
            if row["released_at_ms"] is not None or row["lease_token_hash"] != tok_hash:
                raise fencing_error("E_FENCING_STALE", f"stale or already-released lock {lock_id}")
            cur = con.execute(
                "UPDATE scope_locks SET released_at_ms = ? WHERE lock_id = ? AND lease_token_hash = ? AND released_at_ms IS NULL",
                (ts, lock_id, tok_hash),
            )
            if cur.rowcount != 1:
                raise fencing_error("E_FENCING_STALE", f"lock release CAS failed for {lock_id}")
            log_event(con, ts, agent_id, "lock", lock_id, "released", {})
            updated = con.execute("SELECT * FROM scope_locks WHERE lock_id = ?", (lock_id,)).fetchone()
            return _format_lock_row(updated)
    finally:
        con.close()


def lock_list(state_dir: Path, *, include_expired: bool = False) -> list[dict[str, Any]]:
    con = open_connection(state_dir, readonly=True)
    try:
        now = int(os.environ.get("AGENT_HUB_NOW_MS", "0")) or int(__import__("time").time_ns() // 1_000_000)
        if include_expired:
            rows = con.execute("SELECT * FROM scope_locks ORDER BY acquired_at_ms DESC LIMIT 200").fetchall()
        else:
            rows = con.execute(
                "SELECT * FROM scope_locks WHERE released_at_ms IS NULL AND expires_at_ms > ? ORDER BY acquired_at_ms ASC",
                (now,),
            ).fetchall()
        return [_format_lock_row(r) for r in rows]
    finally:
        con.close()


def lock_check(
    state_dir: Path,
    *,
    scope_type: str,
    scope_key: str,
    host_id: str = "local",
) -> dict[str, Any]:
    parsed = _parse_scope_specs(
        [{"scope_type": scope_type, "scope_key": scope_key, "host_id": host_id, "purpose": "check"}]
    )
    c_type, c_host, c_key, c_top, _ = parsed[0]
    con = open_connection(state_dir, readonly=True)
    try:
        now = int(__import__("time").time_ns() // 1_000_000)
        active = con.execute(
            "SELECT * FROM scope_locks WHERE released_at_ms IS NULL AND expires_at_ms > ?",
            (now,),
        ).fetchall()
        conflicts = [
            _format_lock_row(r)
            for r in active
            if scopes_conflict(
                c_type, c_host, c_key, c_top, r["scope_type"], r["host_id"], r["scope_key"], r["git_toplevel"]
            )
        ]
        return {
            "clear": len(conflicts) == 0,
            "canonical_scope": {"scope_type": c_type, "host_id": c_host, "scope_key": c_key, "git_toplevel": c_top},
            "conflicts": conflicts,
        }
    finally:
        con.close()


# ---- Structured Messages -------------------------------------------------------------


def msg_send(
    state_dir: Path,
    *,
    project: str,
    msg_type: str,
    from_agent: str,
    to_agent: str,
    subject: str,
    payload: dict[str, Any],
    task_id: str | None = None,
    artifact_ids: list[str] | None = None,
    priority: int = 50,
    correlation_id: str | None = None,
    idempotency_key: str | None = None,
    ttl_s: int | None = None,
) -> dict[str, Any]:
    project_id = validate_identifier(project, "project")
    from_id = validate_identifier(from_agent, "from_agent")
    to_id = validate_identifier(to_agent, "to_agent")
    subj_clean, s_flags = sanitize_text(subject, field="subject", max_bytes=MAX_SUBJECT_BYTES)
    validated = validate_msg_payload(msg_type, payload)
    clean_payload, p_flags = sanitize_json_value(validated, field="payload", max_bytes=MAX_PAYLOAD_BYTES)
    all_flags = sorted(set(s_flags + p_flags))
    payload_str = json.dumps(clean_payload, ensure_ascii=False, sort_keys=True)
    payload_sha = hashlib.sha256(payload_str.encode("utf-8")).hexdigest()
    art_list = list(artifact_ids or [])
    if idempotency_key is not None:
        idempotency_key = validate_identifier(idempotency_key, "idempotency_key")
    if ttl_s is not None and (not isinstance(ttl_s, int) or ttl_s <= 0):
        raise validation_error("ttl_s must be a positive integer")

    con = open_connection(state_dir)
    try:
        with write_tx(con) as ts:
            if idempotency_key:
                existing = con.execute(
                    "SELECT * FROM messages WHERE project = ? AND from_agent = ? AND idempotency_key = ?",
                    (project_id, from_id, idempotency_key),
                ).fetchone()
                if existing:
                    if existing["payload_sha256"] != payload_sha:
                        raise validation_error(
                            "idempotency_key already exists with different payload",
                            existing_msg_id=existing["msg_id"],
                        )
                    out = _format_msg_row(existing)
                    out["idempotent_replay"] = True
                    return out

            if task_id:
                if not con.execute("SELECT 1 FROM tasks WHERE task_id = ?", (task_id,)).fetchone():
                    raise not_found_error(f"task not found: {task_id}")
            for aid in art_list:
                if not con.execute("SELECT 1 FROM artifact_refs WHERE artifact_id = ?", (aid,)).fetchone():
                    raise not_found_error(f"artifact not found: {aid}")

            msg_id = new_id("msg")
            expires_at = ts + ttl_s * 1000 if ttl_s else None
            con.execute(
                """
                INSERT INTO messages(
                    msg_id, project, task_id, msg_type, from_agent, to_agent, subject,
                    payload_json, payload_sha256, artifact_ids_json, status, priority,
                    correlation_id, idempotency_key, sanitization_flags_json, created_at_ms, expires_at_ms
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?, ?, ?, ?, ?)
                """,
                (
                    msg_id,
                    project_id,
                    task_id,
                    msg_type,
                    from_id,
                    to_id,
                    subj_clean,
                    payload_str,
                    payload_sha,
                    json.dumps(art_list),
                    priority,
                    correlation_id,
                    idempotency_key,
                    json.dumps(all_flags),
                    ts,
                    expires_at,
                ),
            )
            log_event(con, ts, from_id, "message", msg_id, "sent", {"to_agent": to_id, "msg_type": msg_type})
            row = con.execute("SELECT * FROM messages WHERE msg_id = ?", (msg_id,)).fetchone()
            out = _format_msg_row(row)
            out["idempotent_replay"] = False
            return out
    finally:
        con.close()


def msg_inbox(
    state_dir: Path,
    *,
    recipient: str,
    project: str | None = None,
    unread_only: bool = True,
    include_broadcast: bool = True,
    limit: int = 50,
) -> dict[str, Any]:
    """Retrieve inbox messages, lazily expiring overdue items while surfacing expired blockers."""
    con = open_connection(state_dir)
    try:
        with write_tx(con) as ts:
            con.execute(
                "UPDATE messages SET status = 'expired' WHERE status = 'pending' AND expires_at_ms IS NOT NULL AND expires_at_ms <= ?",
                (ts,),
            )
            targets = [recipient, "any"] if include_broadcast else [recipient]
            ph = ",".join("?" for _ in targets)
            clauses = [f"to_agent IN ({ph})"]
            params: list[Any] = list(targets)
            if project:
                clauses.append("project = ?")
                params.append(project)
            if unread_only:
                clauses.append("(status IN ('pending', 'acked') OR (status = 'expired' AND msg_type = 'blocker'))")
            where = " AND ".join(clauses)
            params.append(max(1, min(int(limit), 200)))
            rows = con.execute(
                f"SELECT * FROM messages WHERE {where} ORDER BY priority ASC, created_at_ms ASC LIMIT ?",
                params,
            ).fetchall()
            items = [_format_msg_row(r) for r in rows]
            return {
                "recipient": recipient,
                "count": len(items),
                "pending_count": sum(1 for m in items if m["status"] == "pending"),
                "acked_unresolved_count": sum(1 for m in items if m["status"] == "acked"),
                "expired_blocker_count": sum(
                    1 for m in items if m["status"] == "expired" and m["msg_type"] == "blocker"
                ),
                "messages": items,
            }
    finally:
        con.close()


def msg_show(state_dir: Path, *, msg_id: str) -> dict[str, Any]:
    con = open_connection(state_dir, readonly=True)
    try:
        row = con.execute("SELECT * FROM messages WHERE msg_id = ?", (msg_id,)).fetchone()
        if not row:
            raise not_found_error(f"message not found: {msg_id}")
        return _format_msg_row(row)
    finally:
        con.close()


def msg_ack(state_dir: Path, *, msg_id: str, agent: str) -> dict[str, Any]:
    """Conditionally acknowledge a pending message (prevents double-ack race on broadcast)."""
    agent_id = validate_identifier(agent, "agent")
    con = open_connection(state_dir)
    try:
        with write_tx(con) as ts:
            row = con.execute("SELECT * FROM messages WHERE msg_id = ?", (msg_id,)).fetchone()
            if not row:
                raise not_found_error(f"message not found: {msg_id}")
            cur = con.execute(
                "UPDATE messages SET status = 'acked', acked_at_ms = ?, acked_by = ? WHERE msg_id = ? AND status = 'pending'",
                (ts, agent_id, msg_id),
            )
            if cur.rowcount != 1:
                raise conflict_error(
                    "E_ALREADY_CLAIMED",
                    f"message {msg_id} cannot be acked (current status: {row['status']}, acked_by: {row['acked_by']})",
                    status=row["status"],
                    acked_by=row["acked_by"],
                )
            log_event(con, ts, agent_id, "message", msg_id, "acked", {})
            updated = con.execute("SELECT * FROM messages WHERE msg_id = ?", (msg_id,)).fetchone()
            return _format_msg_row(updated)
    finally:
        con.close()


def msg_resolve(state_dir: Path, *, msg_id: str, agent: str) -> dict[str, Any]:
    agent_id = validate_identifier(agent, "agent")
    con = open_connection(state_dir)
    try:
        with write_tx(con) as ts:
            row = con.execute("SELECT * FROM messages WHERE msg_id = ?", (msg_id,)).fetchone()
            if not row:
                raise not_found_error(f"message not found: {msg_id}")
            if row["status"] == "resolved":
                return _format_msg_row(row)
            con.execute(
                """
                UPDATE messages
                SET status = 'resolved',
                    acked_at_ms = COALESCE(acked_at_ms, ?),
                    acked_by = COALESCE(acked_by, ?),
                    resolved_at_ms = ?,
                    resolved_by = ?
                WHERE msg_id = ?
                """,
                (ts, agent_id, ts, agent_id, msg_id),
            )
            log_event(con, ts, agent_id, "message", msg_id, "resolved", {})
            updated = con.execute("SELECT * FROM messages WHERE msg_id = ?", (msg_id,)).fetchone()
            return _format_msg_row(updated)
    finally:
        con.close()


# ---- Content-Addressed Artifacts -----------------------------------------------------


def artifact_put(
    state_dir: Path,
    *,
    project: str,
    kind: str,
    file_path: str,
    summary: str,
    actor: str,
    classification: str = "confidential_agents",
    mime_type: str = "text/plain",
) -> dict[str, Any]:
    """Ingest an immutable artifact after fd-verified confidentiality and secret checks."""
    project_id = validate_identifier(project, "project")
    actor_id = validate_identifier(actor, "actor")
    if kind not in ARTIFACT_KINDS:
        raise validation_error(f"invalid artifact kind: {kind!r}")
    if classification not in CLASSIFICATIONS:
        raise validation_error(f"invalid classification: {classification!r}")
    summary_clean, _ = sanitize_text(summary, field="summary", max_bytes=MAX_SUMMARY_BYTES)
    mime_clean, _ = sanitize_text(mime_type, field="mime_type", max_bytes=120)

    raw, fd_path = read_checked_bytes(
        file_path,
        option="--file",
        max_bytes=MAX_ARTIFACT_BYTES,
        hint="; register large logs via `site tmp-ledger` instead",
    )

    # Scan UTF-8 text (after stripping invisible chars) without mutating stored raw bytes.
    try:
        decoded = raw.decode("utf-8")
        cleaned_for_scan, _ = strip_dangerous_chars(decoded)
        scan_secrets(cleaned_for_scan, "artifact.content")
    except UnicodeDecodeError:
        pass

    digest = hashlib.sha256(raw).hexdigest()
    art_root = ensure_private_dir(artifacts_dir_for(state_dir))
    shard = ensure_private_dir(art_root / "sha256")
    bucket = ensure_private_dir(shard / digest[:2])
    blob_path = bucket / f"{digest}.blob"
    rel_path = f"sha256/{digest[:2]}/{digest}.blob"

    # Persist blob atomically BEFORE committing DB metadata so DB never points to a missing file.
    if not blob_path.exists():
        fd_tmp, tmp_name = tempfile.mkstemp(prefix=".blob-", dir=str(bucket))
        try:
            with os.fdopen(fd_tmp, "wb") as out_fh:
                out_fh.write(raw)
                out_fh.flush()
                os.fsync(out_fh.fileno())
            os.chmod(tmp_name, 0o600)
            os.replace(tmp_name, blob_path)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise
    else:
        verify_private_file(blob_path)

    con = open_connection(state_dir)
    try:
        with write_tx(con) as ts:
            con.execute(
                """
                INSERT OR IGNORE INTO artifact_blobs(sha256, rel_path, byte_size, mime_type, created_at_ms)
                VALUES (?, ?, ?, ?, ?)
                """,
                (digest, rel_path, len(raw), mime_clean, ts),
            )
            artifact_id = new_id("art")
            con.execute(
                """
                INSERT INTO artifact_refs(
                    artifact_id, sha256, project, kind, summary, classification,
                    source_path, created_by, created_at_ms
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (artifact_id, digest, project_id, kind, summary_clean, classification, fd_path, actor_id, ts),
            )
            log_event(
                con,
                ts,
                actor_id,
                "artifact",
                artifact_id,
                "put",
                {"sha256": digest, "byte_size": len(raw), "classification": classification},
            )
            return {
                "artifact_id": artifact_id,
                "sha256": digest,
                "project": project_id,
                "kind": kind,
                "summary": summary_clean,
                "classification": classification,
                "byte_size": len(raw),
                "mime_type": mime_clean,
                "rel_path": rel_path,
                "created_at_ms": ts,
            }
    finally:
        con.close()


def artifact_get(state_dir: Path, *, artifact_id: str, head_bytes: int = 8192) -> dict[str, Any]:
    con = open_connection(state_dir, readonly=True)
    try:
        row = con.execute(
            """
            SELECT r.*, b.rel_path, b.byte_size, b.mime_type
            FROM artifact_refs r
            JOIN artifact_blobs b ON b.sha256 = r.sha256
            WHERE r.artifact_id = ?
            """,
            (artifact_id,),
        ).fetchone()
        if not row:
            raise not_found_error(f"artifact not found: {artifact_id}")
        blob_path = artifacts_dir_for(state_dir) / row["rel_path"]
        verify_private_file(blob_path)
        raw = blob_path.read_bytes()
        actual_sha = hashlib.sha256(raw).hexdigest()
        if actual_sha != row["sha256"]:
            raise storage_error(
                "E_STORAGE_CORRUPT",
                f"artifact blob hash mismatch for {artifact_id}",
                expected=row["sha256"],
                actual=actual_sha,
            )
        snippet_raw = raw[: max(1, min(int(head_bytes), MAX_ARTIFACT_BYTES))]
        try:
            text_preview, flags = strip_dangerous_chars(snippet_raw.decode("utf-8"))
        except UnicodeDecodeError:
            text_preview, flags = "<binary content>", ["binary"]
        return {
            "artifact_id": row["artifact_id"],
            "sha256": row["sha256"],
            "project": row["project"],
            "kind": row["kind"],
            "summary": row["summary"],
            "classification": row["classification"],
            "byte_size": row["byte_size"],
            "mime_type": row["mime_type"],
            "truncated": len(raw) > len(snippet_raw),
            "untrusted": True,
            "display_flags": flags,
            "preview": text_preview,
        }
    finally:
        con.close()


def artifact_list(state_dir: Path, *, project: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
    con = open_connection(state_dir, readonly=True)
    try:
        if project:
            rows = con.execute(
                """
                SELECT r.*, b.byte_size, b.mime_type
                FROM artifact_refs r JOIN artifact_blobs b ON b.sha256 = r.sha256
                WHERE r.project = ? ORDER BY r.created_at_ms DESC LIMIT ?
                """,
                (project, max(1, min(int(limit), 200))),
            ).fetchall()
        else:
            rows = con.execute(
                """
                SELECT r.*, b.byte_size, b.mime_type
                FROM artifact_refs r JOIN artifact_blobs b ON b.sha256 = r.sha256
                ORDER BY r.created_at_ms DESC LIMIT ?
                """,
                (max(1, min(int(limit), 200)),),
            ).fetchall()
        return [
            {
                "artifact_id": r["artifact_id"],
                "sha256": r["sha256"],
                "project": r["project"],
                "kind": r["kind"],
                "summary": r["summary"],
                "classification": r["classification"],
                "byte_size": r["byte_size"],
                "mime_type": r["mime_type"],
                "created_by": r["created_by"],
                "created_at_ms": r["created_at_ms"],
            }
            for r in rows
        ]
    finally:
        con.close()
