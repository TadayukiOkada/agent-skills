#!/usr/bin/env python3
"""CLI entrypoint for agent-hub (cross-project coordination & shared knowledge)."""

from __future__ import annotations

import argparse
import fcntl
import json
import os
from pathlib import Path
import sys
import tempfile
import traceback
from typing import Any

from . import SCHEMA_VERSION
from .coord import (
    artifact_get,
    artifact_list,
    artifact_put,
    lease_holder,
    lock_acquire,
    lock_check,
    lock_list,
    lock_release,
    lock_renew,
    msg_ack,
    msg_inbox,
    msg_resolve,
    msg_send,
    msg_show,
    task_claim,
    task_create,
    task_handoff,
    task_list,
    task_release,
    task_renew,
    task_show,
    task_transition,
)
from .db import db_path_for, init_database
from .drift import drift_report, drift_scan
from .errors import EXIT_INTERNAL, EXIT_OK, EXIT_VALIDATION, HubError, fencing_error, validation_error
from .knowledge import (
    knowledge_add,
    knowledge_conflict,
    knowledge_get,
    knowledge_link_supersedes,
    knowledge_promote,
    knowledge_resolve_conflict,
    knowledge_search,
    knowledge_supersede,
    knowledge_verify,
)
from .maintenance import (
    hub_backup,
    hub_compact,
    hub_doctor,
    hub_export_jsonl,
    hub_restore,
    hub_status,
    maybe_auto_backup,
)
from .models import DEFAULT_LEASE_TTL_S, now_ms
from .security import (
    ensure_private_dir,
    frame_untrusted_text,
    read_checked_text,
    resolve_state_dir,
    verify_private_file,
)


def _load_json_arg(raw_json: str | None, file_path: str | None, *, label: str) -> Any:
    if raw_json and file_path:
        raise validation_error(f"specify only one of --{label}-json or --{label}-file")
    if file_path:
        text = read_checked_text(file_path, option=f"--{label}-file")
        try:
            return json.loads(text)
        except json.JSONDecodeError as exc:
            raise validation_error(f"invalid JSON in {file_path}: {exc}") from exc
    if raw_json is not None:
        try:
            return json.loads(raw_json)
        except json.JSONDecodeError as exc:
            raise validation_error(f"invalid --{label}-json: {exc}") from exc
    return None


def _read_text_arg(raw_text: str | None, file_path: str | None, *, label: str, required: bool = True) -> str:
    if raw_text is not None and file_path:
        raise validation_error(f"specify only one of --{label} or --{label}-file")
    if file_path:
        return read_checked_text(file_path, option=f"--{label}-file")
    if raw_text is not None:
        return raw_text
    if required:
        raise validation_error(f"either --{label} or --{label}-file is required")
    return ""


def _parse_scope_flags(items: list[str] | None) -> list[dict[str, Any]]:
    """Parse --scope 'type:key' or 'type:host:key' arguments."""
    scopes: list[dict[str, Any]] = []
    for raw in items or []:
        parts = raw.split(":", 2)
        if len(parts) == 2:
            stype, skey = parts
            host = "local"
        elif len(parts) == 3 and parts[0] in ("path", "worktree", "host", "resource"):
            stype, host, skey = parts
        elif len(parts) == 3 and parts[0] == "branch" and (parts[2].startswith(":") or "/" in parts[1]):
            # branch:<repo_path>::<branch>
            stype = "branch"
            host = "local"
            skey = f"{parts[1]}:{parts[2]}"
        elif len(parts) == 3 and parts[0] == "branch":
            # branch:<host>:<repo_path>::<branch>
            stype, host, skey = parts
        else:
            raise validation_error(f"invalid --scope format (use type:key or type:host:key): {raw!r}")
        scopes.append({"scope_type": stype, "host_id": host, "scope_key": skey})
    return scopes


def _token_cache_path(state_dir: Path) -> Path:
    return state_dir / "tokens.json"


def _read_token_cache(path: Path) -> dict[str, str]:
    if not path.is_file():
        return {}
    verify_private_file(path)
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return {str(k): str(v) for k, v in loaded.items()} if isinstance(loaded, dict) else {}


def _save_cached_token(state_dir: Path, entity_id: str, token: str) -> list[str]:
    """Cache a raw lease token in a 0600 file so context compaction does not lose it.

    The lease is already committed when this runs, so a cache problem is returned as a warning:
    raising would hide the only copy of the token from the caller that now holds the lease.
    """
    path = _token_cache_path(state_dir)
    tmp_name: str | None = None
    try:
        ensure_private_dir(state_dir)
        lock_fd = os.open(state_dir / ".tokens.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX)
            verify_private_file(path)
            data = _read_token_cache(path)
            data[entity_id] = token
            tmp_fd, tmp_name = tempfile.mkstemp(prefix=".tokens-", dir=state_dir)
            with os.fdopen(tmp_fd, "w", encoding="utf-8") as fh:
                fh.write(json.dumps(data, indent=2, sort_keys=True) + "\n")
            os.replace(tmp_name, path)
            tmp_name = None
        finally:
            os.close(lock_fd)
    except (OSError, HubError) as exc:
        if tmp_name:
            Path(tmp_name).unlink(missing_ok=True)
        return [f"lease token for {entity_id} was not cached ({exc}); keep lease_token and pass it with --token"]
    return []


def _lease_token(
    state_dir: Path, given: str | None, *, entity: str, entity_id: str, agent: str, session: str | None
) -> str:
    """Return the given token, or the cached one if the caller is the recorded holder.

    Without this check any session could end another one's lease by naming its ID. It prevents
    mix-ups between cooperating sessions; it is no defense against the same OS user, who can
    read the cache.
    """
    if given:
        return given
    holder = lease_holder(state_dir, entity=entity, entity_id=entity_id)
    if holder is None:
        return ""  # Unknown, not held or expired: the operation reports that itself.
    owner = holder["owner_agent"]
    if agent != owner or (session is not None and session != holder["owner_session"]):
        advice = "ask the holder or wait until it expires"
        if holder["status"] == "in_review" and agent != owner:
            advice = "to review it, pass --role reviewer"
        raise fencing_error(
            "E_NOT_OWNER", f"{entity} {entity_id} is held by another session ({owner}); {advice}", owner_agent=owner
        )
    if holder["coupled_task_id"]:
        raise fencing_error(
            "E_INVALID_TRANSITION",
            f"lock {entity_id} belongs to task {holder['coupled_task_id']}; use `task renew` or `task release`",
        )
    if session is None:
        raise validation_error(f"pass --token, or the --session that holds {entity} {entity_id}")
    cached = _read_token_cache(_token_cache_path(state_dir)).get(entity_id)
    if not cached:
        raise validation_error("--token is required (not found in local token cache)")
    return cached


def _emit(
    *,
    ok: bool,
    code: str,
    data: Any,
    state_dir: Path,
    as_text: bool = False,
    error: str | None = None,
    retryable: bool = False,
    warnings: list[str] | None = None,
) -> None:
    envelope: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "ok": ok,
        "code": code,
        "data": data,
        "warnings": warnings or [],
        "meta": {
            "db_path": str(db_path_for(state_dir)),
            "timestamp_ms": now_ms(),
        },
    }
    if not ok:
        envelope["error"] = error or code
        envelope["retryable"] = retryable

    if not as_text:
        print(json.dumps(envelope, ensure_ascii=False, indent=2))
        return

    if not ok:
        print(f"ERROR [{code}]: {error}", file=sys.stderr)
        return
    if isinstance(data, dict) and "items" in data and isinstance(data["items"], list):
        print(f"Matched {data.get('count', len(data['items']))} item(s). Excluded: {data.get('excluded', {})}")
        for item in data["items"]:
            prov = f"{item.get('item_id')} status={item.get('status')} freshness={item.get('freshness')} confidence={item.get('confidence')}"
            print(frame_untrusted_text(f"{item.get('title')}\n{item.get('summary')}", provenance=prov, flags=item.get("sanitization_flags", [])))
    else:
        print(json.dumps(data, ensure_ascii=False, indent=2))


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="agent-hub", description="Multi-agent coordination and shared knowledge hub.")
    p.add_argument("--state-dir", type=Path, help="Override state directory (testing only)")
    p.add_argument("--json", dest="as_text", action="store_false", default=False, help="Output structured JSON (default)")
    p.add_argument("--text", dest="as_text", action="store_true", help="Output human-readable framed text")

    sub = p.add_subparsers(dest="domain", required=True)

    # Top-level maintenance / admin commands
    sub.add_parser("init", help="Initialize hub directories and SQLite schema")
    sub.add_parser("status", help="Show hub counts and health summary")
    p_doc = sub.add_parser("doctor", help="Check permissions, SQLite integrity, FTS sync, and artifact hashes")
    p_doc.add_argument("--rebuild-fts", action="store_true")

    p_bk = sub.add_parser("backup", help="Create hot online SQLite backup + artifact snapshot + JSONL export")
    p_bk.add_argument("--out", type=Path)
    p_bk.add_argument("--keep", type=int, default=14)

    p_exp = sub.add_parser("export", help="Export hub tables to JSONL")
    p_exp.add_argument("--out", type=Path, required=True)

    p_rst = sub.add_parser("restore", help="Verify and optionally restore from a backup directory")
    p_rst.add_argument("--from", dest="backup_dir", type=Path, required=True)
    p_rst.add_argument("--apply", action="store_true")
    p_rst.add_argument("--actor", default="operator")

    p_cmp = sub.add_parser("compact", help="Dry-run or apply safe archival compaction")
    p_cmp.add_argument("--retention-days", type=int, default=30)
    p_cmp.add_argument("--apply", action="store_true")
    p_cmp.add_argument("--actor", default="operator")

    sub.add_parser("mcp-serve", help="Run thin pure-stdlib MCP stdio server")

    # ---- task ----
    p_task = sub.add_parser("task", help="Task ownership and lease lifecycle")
    tsub = p_task.add_subparsers(dest="op", required=True)

    tc = tsub.add_parser("create")
    tc.add_argument("--project", required=True)
    tc.add_argument("--title", required=True)
    tc.add_argument("--description", default="")
    tc.add_argument("--actor", required=True)
    tc.add_argument("--priority", type=int, default=50)
    tc.add_argument("--parent-task-id")
    tc.add_argument("--metadata-json")

    tl = tsub.add_parser("list")
    tl.add_argument("--project")
    tl.add_argument("--status")
    tl.add_argument("--owner")
    tl.add_argument("--limit", type=int, default=50)

    ts = tsub.add_parser("show")
    ts.add_argument("task_id")

    tcl = tsub.add_parser("claim")
    tcl.add_argument("task_id")
    tcl.add_argument("--agent", required=True)
    tcl.add_argument("--session", required=True)
    tcl.add_argument("--ttl", type=int, default=DEFAULT_LEASE_TTL_S)
    tcl.add_argument("--scope", action="append", help="Repeatable type:key or type:host:key")
    tcl.add_argument("--reclaim-expired", action="store_true")

    trn = tsub.add_parser("renew")
    trn.add_argument("task_id")
    trn.add_argument("--agent", required=True)
    trn.add_argument("--session", required=True)
    trn.add_argument("--token")
    trn.add_argument("--ttl", type=int, default=DEFAULT_LEASE_TTL_S)

    ttr = tsub.add_parser("transition")
    ttr.add_argument("task_id")
    ttr.add_argument("--to", required=True)
    ttr.add_argument("--actor", required=True)
    ttr.add_argument("--role", default="owner", choices=("owner", "reviewer", "admin"))
    ttr.add_argument("--token")
    ttr.add_argument("--session")
    ttr.add_argument("--summary")
    ttr.add_argument("--failure-reason")
    ttr.add_argument("--artifact-id")

    trl = tsub.add_parser("release")
    trl.add_argument("task_id")
    trl.add_argument("--actor", required=True)
    trl.add_argument("--token")
    trl.add_argument("--session")

    tho = tsub.add_parser("handoff")
    tho.add_argument("task_id")
    tho.add_argument("--from", dest="from_agent", required=True)
    tho.add_argument("--to", dest="to_agent", required=True)
    tho.add_argument("--subject", required=True)
    tho.add_argument("--payload-json")
    tho.add_argument("--payload-file")
    tho.add_argument("--next-status", default="open", choices=("open", "in_review", "blocked"))
    tho.add_argument("--token")
    tho.add_argument("--session")
    tho.add_argument("--artifact-id", action="append")
    tho.add_argument("--idempotency-key")

    # ---- lock ----
    p_lock = sub.add_parser("lock", help="Standalone scope lock operations")
    lsub = p_lock.add_subparsers(dest="op", required=True)

    la = lsub.add_parser("acquire")
    la.add_argument("--scope-type", required=True)
    la.add_argument("--scope-key", required=True)
    la.add_argument("--host", default="local")
    la.add_argument("--agent", required=True)
    la.add_argument("--session", required=True)
    la.add_argument("--purpose", required=True)
    la.add_argument("--ttl", type=int, default=DEFAULT_LEASE_TTL_S)
    la.add_argument("--task-id")

    lrn = lsub.add_parser("renew")
    lrn.add_argument("lock_id")
    lrn.add_argument("--agent", required=True)
    lrn.add_argument("--session")
    lrn.add_argument("--token")
    lrn.add_argument("--ttl", type=int, default=DEFAULT_LEASE_TTL_S)

    lrl = lsub.add_parser("release")
    lrl.add_argument("lock_id")
    lrl.add_argument("--agent", required=True)
    lrl.add_argument("--session")
    lrl.add_argument("--token")

    ll = lsub.add_parser("list")
    ll.add_argument("--include-expired", action="store_true")

    lc = lsub.add_parser("check")
    lc.add_argument("--scope-type", required=True)
    lc.add_argument("--scope-key", required=True)
    lc.add_argument("--host", default="local")

    # ---- msg ----
    p_msg = sub.add_parser("msg", help="Structured inter-agent messages")
    msub = p_msg.add_subparsers(dest="op", required=True)

    ms = msub.add_parser("send")
    ms.add_argument("--project", required=True)
    ms.add_argument("--type", dest="msg_type", required=True)
    ms.add_argument("--from", dest="from_agent", required=True)
    ms.add_argument("--to", dest="to_agent", required=True)
    ms.add_argument("--subject", required=True)
    ms.add_argument("--payload-json")
    ms.add_argument("--payload-file")
    ms.add_argument("--task-id")
    ms.add_argument("--artifact-id", action="append")
    ms.add_argument("--priority", type=int, default=50)
    ms.add_argument("--correlation-id")
    ms.add_argument("--idempotency-key")
    ms.add_argument("--ttl", type=int)

    mi = msub.add_parser("inbox")
    mi.add_argument("--for", dest="recipient", required=True)
    mi.add_argument("--project")
    mi.add_argument("--all", dest="unread_only", action="store_false", default=True)
    mi.add_argument("--no-broadcast", dest="include_broadcast", action="store_false", default=True)
    mi.add_argument("--limit", type=int, default=50)

    msh = msub.add_parser("show")
    msh.add_argument("msg_id")

    ma = msub.add_parser("ack")
    ma.add_argument("msg_id")
    ma.add_argument("--agent", required=True)

    mr = msub.add_parser("resolve")
    mr.add_argument("msg_id")
    mr.add_argument("--agent", required=True)

    # ---- artifact ----
    p_art = sub.add_parser("artifact", help="Content-addressed artifact store")
    asub = p_art.add_subparsers(dest="op", required=True)

    ap = asub.add_parser("put")
    ap.add_argument("--project", required=True)
    ap.add_argument("--kind", required=True)
    ap.add_argument("--file", dest="file_path", required=True)
    ap.add_argument("--summary", required=True)
    ap.add_argument("--actor", required=True)
    ap.add_argument("--classification", default="confidential_agents")
    ap.add_argument("--mime-type", default="text/plain")

    ag = asub.add_parser("get")
    ag.add_argument("artifact_id")
    ag.add_argument("--head", type=int, default=8192)

    al = asub.add_parser("list")
    al.add_argument("--project")
    al.add_argument("--limit", type=int, default=50)

    # ---- knowledge ----
    p_knw = sub.add_parser("knowledge", help="Long-term shared knowledge store")
    ksub = p_knw.add_subparsers(dest="op", required=True)

    ka = ksub.add_parser("add")
    ka.add_argument("--project", required=True)
    ka.add_argument("--kind", required=True)
    ka.add_argument("--title", required=True)
    ka.add_argument("--summary", required=True)
    ka.add_argument("--body")
    ka.add_argument("--body-file")
    ka.add_argument("--actor", required=True)
    ka.add_argument("--tag", action="append")
    ka.add_argument("--scope-path", action="append")
    ka.add_argument("--canonical-ref")
    ka.add_argument("--canonical-heading")
    ka.add_argument("--classification", default="confidential_agents")
    ka.add_argument("--status", default="active")
    ka.add_argument("--confidence", default="verified")
    ka.add_argument("--trust-source", default="agent_verified")
    ka.add_argument("--evidence-json")
    ka.add_argument("--evidence-file")
    ka.add_argument("--review-after-days", type=int)

    ks = ksub.add_parser("search")
    ks.add_argument("query", nargs="?", default="")
    ks.add_argument("--project")
    ks.add_argument("--kind")
    ks.add_argument("--tag")
    ks.add_argument("--include-stale", action="store_true")
    ks.add_argument("--include-history", action="store_true")
    ks.add_argument("--limit", type=int, default=10)

    kg = ksub.add_parser("get")
    kg.add_argument("item_id")
    kg.add_argument("--with-chain", action="store_true")

    kv = ksub.add_parser("verify")
    kv.add_argument("item_id")
    kv.add_argument("--actor", required=True)
    kv.add_argument("--evidence-json")
    kv.add_argument("--evidence-file")
    kv.add_argument("--confidence", default="verified")
    kv.add_argument("--review-after-days", type=int)

    ksp = ksub.add_parser("supersede")
    ksp.add_argument("old_item_id")
    ksp.add_argument("--title", required=True)
    ksp.add_argument("--summary", required=True)
    ksp.add_argument("--body")
    ksp.add_argument("--body-file")
    ksp.add_argument("--reason", required=True)
    ksp.add_argument("--actor", required=True)
    ksp.add_argument("--tag", action="append")
    ksp.add_argument("--scope-path", action="append")
    ksp.add_argument("--canonical-ref")
    ksp.add_argument("--canonical-heading")
    ksp.add_argument("--confidence", default="verified")
    ksp.add_argument("--trust-source")
    ksp.add_argument("--evidence-json")
    ksp.add_argument("--evidence-file")
    ksp.add_argument("--review-after-days", type=int)

    kls = ksub.add_parser("link-supersedes")
    kls.add_argument("src_item_id")
    kls.add_argument("dst_item_id")
    kls.add_argument("--reason", required=True)
    kls.add_argument("--actor", required=True)

    kcf = ksub.add_parser("conflict")
    kcf.add_argument("challenger_id")
    kcf.add_argument("target_id")
    kcf.add_argument("--reason", required=True)
    kcf.add_argument("--actor", required=True)

    krc = ksub.add_parser("resolve-conflict")
    krc.add_argument("link_id")
    krc.add_argument("--resolution", required=True)
    krc.add_argument("--actor", required=True)

    kpr = ksub.add_parser("promote")
    kpr.add_argument("item_id")
    kpr.add_argument("--to-doc", required=True)
    kpr.add_argument("--actor", required=True)
    kpr.add_argument("--heading")

    # ---- drift ----
    p_drf = sub.add_parser("drift", help="Read-only drift detection")
    dsub = p_drf.add_subparsers(dest="op", required=True)

    dsc = dsub.add_parser("scan")
    dsc.add_argument("--project")
    dsc.add_argument("--item-id")
    dsc.add_argument("--host", default="local")
    dsc.add_argument("--env", action="append", help="Repeatable key=value declared env probe")
    dsc.add_argument("--apply", action="store_true")
    dsc.add_argument("--actor", default="drift-scanner")

    drp = dsub.add_parser("report")
    drp.add_argument("--project")
    drp.add_argument("--limit", type=int, default=50)

    return p


def _dispatch(args: argparse.Namespace, state_dir: Path) -> tuple[Any, list[str]]:
    warnings: list[str] = []
    dom = args.domain

    if dom == "init":
        return init_database(state_dir), warnings
    if dom == "status":
        return hub_status(state_dir), warnings
    if dom == "doctor":
        return hub_doctor(state_dir, rebuild_fts=args.rebuild_fts), warnings
    if dom == "backup":
        return hub_backup(state_dir, out_dir=args.out, keep=args.keep), warnings
    if dom == "export":
        return hub_export_jsonl(state_dir, out_path=args.out), warnings
    if dom == "restore":
        return hub_restore(state_dir, backup_dir=args.backup_dir, apply=args.apply, actor=args.actor), warnings
    if dom == "compact":
        return hub_compact(state_dir, retention_days=args.retention_days, apply=args.apply, actor=args.actor), warnings
    if dom == "mcp-serve":
        from .mcp_stdio import run_stdio_server

        run_stdio_server(state_dir)
        return None, warnings

    if dom == "task":
        op = args.op
        if op == "create":
            meta = _load_json_arg(args.metadata_json, None, label="metadata") if args.metadata_json else None
            return task_create(
                state_dir,
                project=args.project,
                title=args.title,
                description=args.description,
                actor=args.actor,
                priority=args.priority,
                parent_task_id=args.parent_task_id,
                metadata=meta,
            ), warnings
        if op == "list":
            return task_list(state_dir, project=args.project, status=args.status, owner=args.owner, limit=args.limit), warnings
        if op == "show":
            return task_show(state_dir, task_id=args.task_id), warnings
        if op == "claim":
            res, w = task_claim(
                state_dir,
                task_id=args.task_id,
                agent=args.agent,
                session=args.session,
                ttl_s=args.ttl,
                scopes=_parse_scope_flags(args.scope),
                reclaim_expired=args.reclaim_expired,
            )
            return res, [*w, *_save_cached_token(state_dir, args.task_id, res["lease_token"])]
        if op == "renew":
            tok = _lease_token(
                state_dir, args.token, entity="task", entity_id=args.task_id, agent=args.agent, session=args.session
            )
            return task_renew(
                state_dir, task_id=args.task_id, lease_token=tok, agent=args.agent, session=args.session, ttl_s=args.ttl
            ), warnings
        if op == "transition":
            tok = args.token
            if args.role == "owner":
                tok = _lease_token(
                    state_dir, tok, entity="task", entity_id=args.task_id, agent=args.actor, session=args.session
                )
            return task_transition(
                state_dir,
                task_id=args.task_id,
                to_status=args.to,
                actor=args.actor,
                actor_role=args.role,
                lease_token=tok,
                session=args.session,
                summary=args.summary,
                failure_reason=args.failure_reason,
                artifact_id=args.artifact_id,
            ), warnings
        if op == "release":
            tok = _lease_token(
                state_dir, args.token, entity="task", entity_id=args.task_id, agent=args.actor, session=args.session
            )
            return task_release(state_dir, task_id=args.task_id, lease_token=tok, actor=args.actor, session=args.session), warnings
        if op == "handoff":
            tok = _lease_token(
                state_dir, args.token, entity="task", entity_id=args.task_id, agent=args.from_agent, session=args.session
            )
            payload = _load_json_arg(args.payload_json, args.payload_file, label="payload")
            return task_handoff(
                state_dir,
                task_id=args.task_id,
                lease_token=tok,
                from_agent=args.from_agent,
                to_agent=args.to_agent,
                subject=args.subject,
                payload=payload,
                next_status=args.next_status,
                session=args.session,
                artifact_ids=args.artifact_id,
                idempotency_key=args.idempotency_key,
            ), warnings

    if dom == "lock":
        op = args.op
        if op == "acquire":
            res = lock_acquire(
                state_dir,
                scope_type=args.scope_type,
                scope_key=args.scope_key,
                host_id=args.host,
                agent=args.agent,
                session=args.session,
                purpose=args.purpose,
                ttl_s=args.ttl,
                task_id=args.task_id,
            )
            return res, _save_cached_token(state_dir, res["lock_id"], res["lease_token"])
        if op == "renew":
            tok = _lease_token(
                state_dir, args.token, entity="lock", entity_id=args.lock_id, agent=args.agent, session=args.session
            )
            return lock_renew(state_dir, lock_id=args.lock_id, lease_token=tok, agent=args.agent, ttl_s=args.ttl), warnings
        if op == "release":
            tok = _lease_token(
                state_dir, args.token, entity="lock", entity_id=args.lock_id, agent=args.agent, session=args.session
            )
            return lock_release(state_dir, lock_id=args.lock_id, lease_token=tok, agent=args.agent), warnings
        if op == "list":
            return lock_list(state_dir, include_expired=args.include_expired), warnings
        if op == "check":
            return lock_check(state_dir, scope_type=args.scope_type, scope_key=args.scope_key, host_id=args.host), warnings

    if dom == "msg":
        op = args.op
        if op == "send":
            payload = _load_json_arg(args.payload_json, args.payload_file, label="payload")
            return msg_send(
                state_dir,
                project=args.project,
                msg_type=args.msg_type,
                from_agent=args.from_agent,
                to_agent=args.to_agent,
                subject=args.subject,
                payload=payload,
                task_id=args.task_id,
                artifact_ids=args.artifact_id,
                priority=args.priority,
                correlation_id=args.correlation_id,
                idempotency_key=args.idempotency_key,
                ttl_s=args.ttl,
            ), warnings
        if op == "inbox":
            return msg_inbox(
                state_dir,
                recipient=args.recipient,
                project=args.project,
                unread_only=args.unread_only,
                include_broadcast=args.include_broadcast,
                limit=args.limit,
            ), warnings
        if op == "show":
            return msg_show(state_dir, msg_id=args.msg_id), warnings
        if op == "ack":
            return msg_ack(state_dir, msg_id=args.msg_id, agent=args.agent), warnings
        if op == "resolve":
            return msg_resolve(state_dir, msg_id=args.msg_id, agent=args.agent), warnings

    if dom == "artifact":
        op = args.op
        if op == "put":
            return artifact_put(
                state_dir,
                project=args.project,
                kind=args.kind,
                file_path=args.file_path,
                summary=args.summary,
                actor=args.actor,
                classification=args.classification,
                mime_type=args.mime_type,
            ), warnings
        if op == "get":
            return artifact_get(state_dir, artifact_id=args.artifact_id, head_bytes=args.head), warnings
        if op == "list":
            return artifact_list(state_dir, project=args.project, limit=args.limit), warnings

    if dom == "knowledge":
        op = args.op
        if op == "add":
            body = _read_text_arg(args.body, args.body_file, label="body")
            ev = _load_json_arg(args.evidence_json, args.evidence_file, label="evidence") or []
            if isinstance(ev, dict):
                ev = [ev]
            return knowledge_add(
                state_dir,
                project=args.project,
                kind=args.kind,
                title=args.title,
                summary=args.summary,
                body=body,
                actor=args.actor,
                tags=args.tag,
                scope_paths=args.scope_path,
                canonical_ref=args.canonical_ref,
                canonical_heading=args.canonical_heading,
                classification=args.classification,
                status=args.status,
                confidence=args.confidence,
                trust_source=args.trust_source,
                evidence=ev,
                review_after_days=args.review_after_days,
            ), warnings
        if op == "search":
            return knowledge_search(
                state_dir,
                query=args.query,
                project=args.project,
                kind=args.kind,
                tag=args.tag,
                include_stale=args.include_stale,
                include_history=args.include_history,
                limit=args.limit,
            ), warnings
        if op == "get":
            return knowledge_get(state_dir, item_id=args.item_id, with_chain=args.with_chain), warnings
        if op == "verify":
            ev = _load_json_arg(args.evidence_json, args.evidence_file, label="evidence")
            if isinstance(ev, dict):
                ev = [ev]
            return knowledge_verify(
                state_dir,
                item_id=args.item_id,
                actor=args.actor,
                evidence=ev or [],
                confidence=args.confidence,
                review_after_days=args.review_after_days,
            ), warnings
        if op == "supersede":
            body = _read_text_arg(args.body, args.body_file, label="body")
            ev = _load_json_arg(args.evidence_json, args.evidence_file, label="evidence") or []
            if isinstance(ev, dict):
                ev = [ev]
            return knowledge_supersede(
                state_dir,
                old_item_id=args.old_item_id,
                title=args.title,
                summary=args.summary,
                body=body,
                reason=args.reason,
                actor=args.actor,
                tags=args.tag,
                scope_paths=args.scope_path,
                canonical_ref=args.canonical_ref,
                canonical_heading=args.canonical_heading,
                confidence=args.confidence,
                trust_source=args.trust_source,
                evidence=ev,
                review_after_days=args.review_after_days,
            ), warnings
        if op == "link-supersedes":
            return knowledge_link_supersedes(
                state_dir,
                src_item_id=args.src_item_id,
                dst_item_id=args.dst_item_id,
                reason=args.reason,
                actor=args.actor,
            ), warnings
        if op == "conflict":
            return knowledge_conflict(
                state_dir,
                challenger_id=args.challenger_id,
                target_id=args.target_id,
                reason=args.reason,
                actor=args.actor,
            ), warnings
        if op == "resolve-conflict":
            return knowledge_resolve_conflict(
                state_dir, link_id=args.link_id, resolution=args.resolution, actor=args.actor
            ), warnings
        if op == "promote":
            return knowledge_promote(
                state_dir, item_id=args.item_id, to_doc=args.to_doc, actor=args.actor, heading=args.heading
            ), warnings

    if dom == "drift":
        op = args.op
        if op == "scan":
            env_map: dict[str, str] = {}
            for pair in args.env or []:
                if "=" not in pair:
                    raise validation_error(f"--env must use key=value format: {pair!r}")
                k, v = pair.split("=", 1)
                env_map[k.strip()] = v.strip()
            return drift_scan(
                state_dir,
                project=args.project,
                item_id=args.item_id,
                current_host=args.host,
                current_env=env_map,
                apply=args.apply,
                actor=args.actor,
            ), warnings
        if op == "report":
            return drift_report(state_dir, project=args.project, limit=args.limit), warnings

    raise validation_error(f"unknown command: {dom}")


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        code = exc.code if isinstance(exc.code, int) else EXIT_VALIDATION
        return code

    state_dir = resolve_state_dir(args.state_dir)
    try:
        data, warnings = _dispatch(args, state_dir)
        if args.domain == "mcp-serve":
            return EXIT_OK
        mutating_ops = {
            ("task", "create"),
            ("task", "claim"),
            ("task", "transition"),
            ("task", "handoff"),
            ("msg", "send"),
            ("artifact", "put"),
            ("knowledge", "add"),
            ("knowledge", "verify"),
            ("knowledge", "supersede"),
            ("knowledge", "conflict"),
            ("knowledge", "resolve-conflict"),
        }
        if (args.domain, getattr(args, "op", None)) in mutating_ops and not os.environ.get("AGENT_HUB_DISABLE_AUTO_BACKUP"):
            maybe_auto_backup(state_dir)
        _emit(ok=True, code="OK", data=data, state_dir=state_dir, as_text=args.as_text, warnings=warnings)
        return EXIT_OK
    except HubError as exc:
        _emit(
            ok=False,
            code=exc.code,
            error=exc.message,
            data=exc.data,
            state_dir=state_dir,
            as_text=args.as_text,
            retryable=exc.retryable,
        )
        return exc.exit_code
    except Exception as exc:
        _emit(
            ok=False,
            code="E_INTERNAL",
            error=f"{type(exc).__name__}: {exc}",
            data={"trace_tail": traceback.format_exc().splitlines()[-3:]},
            state_dir=state_dir,
            as_text=args.as_text,
        )
        return EXIT_INTERNAL


if __name__ == "__main__":
    raise SystemExit(main())
