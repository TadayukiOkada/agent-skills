"""Long-term shared knowledge store: evidence capture, supersede/conflict, FTS5 search."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
from typing import Any
import unicodedata

from .coord import log_event
from .db import open_connection, write_tx
from .errors import knowledge_error, not_found_error, security_error, validation_error
from .models import (
    CLASSIFICATIONS,
    CONFIDENCE_RANK,
    EVIDENCE_TYPES,
    KIND_DEFAULT_TTL_DAYS,
    KNOWLEDGE_CONFIDENCE,
    KNOWLEDGE_KINDS,
    KNOWLEDGE_STATUSES,
    MAX_BODY_BYTES,
    MAX_METADATA_BYTES,
    MAX_PURPOSE_BYTES,
    MAX_SUMMARY_BYTES,
    MAX_TITLE_BYTES,
    TRUST_RANK,
    TRUST_SOURCES,
    VERIFICATION_OUTCOMES,
    new_id,
    now_ms,
)
from .security import (
    _confidential_command,
    check_confidential_paths,
    checker_reasons,
    normalize_local_path,
    safe_git_env,
    sanitize_json_value,
    sanitize_text,
    validate_hex_sha,
    validate_identifier,
)

_HEADING_RE = re.compile(r"^(#{1,6})\s+(.*?)\s*$")
_MS_PER_DAY = 86_400_000


def nfkc_fold(text: str) -> str:
    return unicodedata.normalize("NFKC", text).lower()


def _fts_quote_literal(term: str) -> str:
    escaped = term.replace('"', '""')
    return f'"{escaped}"'


def _escape_like(term: str) -> str:
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def extract_markdown_section(text: str, heading: str | None) -> str | None:
    """Extract a specific Markdown heading section (or full text if heading is None)."""
    if not heading:
        return text
    target = heading.strip().lstrip("#").strip().lower()
    lines = text.splitlines()
    start_idx: int | None = None
    start_level = 0
    for idx, line in enumerate(lines):
        m = _HEADING_RE.match(line)
        if not m:
            continue
        level = len(m.group(1))
        title = m.group(2).strip().lower()
        if start_idx is None:
            if title == target:
                start_idx = idx
                start_level = level
        elif level <= start_level:
            return "\n".join(lines[start_idx:idx])
    if start_idx is not None:
        return "\n".join(lines[start_idx:])
    return None


def compute_canonical_hash(canonical_ref: str, canonical_heading: str | None = None) -> tuple[str, str | None, str]:
    """Verify canonical_ref confidentiality and hash its heading section (or entire doc)."""
    ref_clean, _ = sanitize_text(canonical_ref, field="canonical_ref", max_bytes=512)
    heading = canonical_heading
    path_part = ref_clean
    if "#" in ref_clean and not heading:
        path_part, heading = ref_clean.split("#", 1)
    norm_path = normalize_local_path(path_part)
    check_confidential_paths([str(norm_path)], mode="content", purpose="agents")
    if not norm_path.is_file():
        raise not_found_error(f"canonical_ref file not found: {norm_path}")
    text = norm_path.read_text(encoding="utf-8", errors="replace")
    section = extract_markdown_section(text, heading)
    if section is None:
        raise not_found_error(f"heading {heading!r} not found in {norm_path}")
    digest = hashlib.sha256(section.encode("utf-8")).hexdigest()
    return str(norm_path), heading, digest


def _git_verify_commit(repo_path: Path, commit_spec: str | None) -> str:
    if commit_spec:
        commit_spec = validate_hex_sha(commit_spec, "evidence.git_commit")
        target = f"{commit_spec}^{{commit}}"
    else:
        target = "HEAD^{commit}"
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo_path), "rev-parse", "--verify", target],
            env=safe_git_env(),
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise validation_error(f"failed to verify git commit in {repo_path}: {exc}") from exc
    if proc.returncode != 0:
        raise validation_error(f"git commit not found in {repo_path}: {commit_spec or 'HEAD'}")
    return proc.stdout.strip().lower()


def _git_blob_oid(repo_path: Path, commit_sha: str, rel_path: str) -> str | None:
    if rel_path.startswith("/") or ".." in Path(rel_path).parts:
        raise validation_error(f"target_path must be repo-relative without '..': {rel_path!r}")
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo_path), "rev-parse", "--verify", f"{commit_sha}:{rel_path}"],
            env=safe_git_env(),
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0:
        return None
    oid = proc.stdout.strip().lower()
    return oid if re.fullmatch(r"[0-9a-f]{40,64}", oid) else None


def _hash_local_file(path: Path) -> str:
    with open(path, "rb") as fh:
        proc_link = Path(f"/proc/self/fd/{fh.fileno()}")
        fd_path = os.readlink(proc_link) if proc_link.exists() else os.path.realpath(path)
        check_confidential_paths([fd_path], mode="content", purpose="agents")
        h = hashlib.sha256()
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _capture_and_validate_evidence(
    con: sqlite3.Connection,
    evidence_list: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[str]]:
    """Hub-verify all evidence entries (commits, blob OIDs, local file SHA-256, artifacts)."""
    captured: list[dict[str, Any]] = []
    all_flags: list[str] = []

    for idx, raw in enumerate(evidence_list):
        if not isinstance(raw, dict):
            raise validation_error(f"evidence[{idx}] must be an object")
        etype = raw.get("evidence_type")
        if etype not in EVIDENCE_TYPES:
            raise validation_error(f"invalid evidence[{idx}].evidence_type: {etype!r}")
        outcome = raw.get("verification_outcome", "observed")
        if outcome not in VERIFICATION_OUTCOMES:
            raise validation_error(f"invalid evidence[{idx}].verification_outcome: {outcome!r}")

        host_id = str(raw.get("host_id") or "local").strip().lower()
        repo_path_str: str | None = None
        git_commit: str | None = None
        git_ref: str | None = None
        target_paths: list[str] = []
        blob_oids: dict[str, str] = {}
        file_hashes: dict[str, str] = {}

        if raw.get("repo_path"):
            repo_norm = normalize_local_path(str(raw["repo_path"]))
            check_confidential_paths([str(repo_norm)], mode="reference", purpose="agents")
            if not repo_norm.is_dir():
                raise validation_error(f"evidence[{idx}].repo_path does not exist: {repo_norm}")
            repo_path_str = str(repo_norm)
            git_commit = _git_verify_commit(repo_norm, raw.get("git_commit"))
            if raw.get("git_ref"):
                git_ref, rflags = sanitize_text(str(raw["git_ref"]), field="evidence.git_ref", max_bytes=200)
                all_flags.extend(rflags)

            tpaths = raw.get("target_paths") or []
            if not isinstance(tpaths, list):
                raise validation_error(f"evidence[{idx}].target_paths must be a list")
            for tp in tpaths:
                tp_clean, tflags = sanitize_text(str(tp), field="evidence.target_path", max_bytes=400)
                all_flags.extend(tflags)
                full_target = (repo_norm / tp_clean).resolve()
                check_confidential_paths([str(full_target)], mode="content", purpose="agents")
                oid = _git_blob_oid(repo_norm, git_commit, tp_clean)
                if oid:
                    blob_oids[tp_clean] = oid
                elif full_target.is_file():
                    file_hashes[str(full_target)] = _hash_local_file(full_target)
                else:
                    raise validation_error(
                        f"evidence[{idx}].target_path not found in commit {git_commit[:12]} or working tree: {tp_clean}"
                    )
                target_paths.append(tp_clean)

        if raw.get("file_paths"):
            fpaths = raw["file_paths"]
            if not isinstance(fpaths, list):
                raise validation_error(f"evidence[{idx}].file_paths must be a list")
            for fp in fpaths:
                fp_norm = normalize_local_path(str(fp))
                if not fp_norm.is_file():
                    raise validation_error(f"evidence[{idx}].file_path not found: {fp_norm}")
                file_hashes[str(fp_norm)] = _hash_local_file(fp_norm)

        env_fp: dict[str, Any] = {}
        if raw.get("env_fingerprint"):
            if not isinstance(raw["env_fingerprint"], dict):
                raise validation_error(f"evidence[{idx}].env_fingerprint must be an object")
            env_fp, eflags = sanitize_json_value(
                raw["env_fingerprint"], field="evidence.env_fingerprint", max_bytes=MAX_METADATA_BYTES
            )
            all_flags.extend(eflags)

        vcmd: str | None = None
        if raw.get("verification_cmd"):
            vcmd, cflags = sanitize_text(str(raw["verification_cmd"]), field="evidence.verification_cmd", max_bytes=1000)
            all_flags.extend(cflags)

        artifact_id: str | None = raw.get("artifact_id")
        if artifact_id:
            if not con.execute("SELECT 1 FROM artifact_refs WHERE artifact_id = ?", (artifact_id,)).fetchone():
                raise not_found_error(f"evidence[{idx}].artifact_id not found: {artifact_id}")

        captured.append(
            {
                "evidence_type": etype,
                "repo_path": repo_path_str,
                "git_commit": git_commit,
                "git_ref": git_ref,
                "target_paths": target_paths,
                "blob_oids": blob_oids,
                "file_hashes": file_hashes,
                "host_id": host_id,
                "env_fingerprint": env_fp,
                "verification_cmd": vcmd,
                "verification_outcome": outcome,
                "artifact_id": artifact_id,
            }
        )
    return captured, sorted(set(all_flags))


def _has_verifiable_anchor(ev: dict[str, Any]) -> bool:
    """Env-only fingerprint is NOT sufficient as a standalone verified anchor."""
    return bool(ev["blob_oids"] or ev["file_hashes"] or ev["artifact_id"] or ev["git_commit"])


def _enforce_evidence_gate(
    *,
    status: str,
    confidence: str,
    trust_source: str,
    captured_evidence: list[dict[str, Any]],
) -> None:
    if status != "active":
        return
    if confidence == "verified":
        if trust_source == "external_untrusted":
            raise knowledge_error(
                "E_EVIDENCE_REQUIRED",
                "external_untrusted items cannot be stored as verified; verify independently first",
            )
        qualified = [
            ev
            for ev in captured_evidence
            if (
                (ev["verification_outcome"] == "pass" and _has_verifiable_anchor(ev))
                or (
                    ev["evidence_type"] == "human_attestation"
                    and trust_source == "human_curated"
                    and ev["verification_outcome"] in ("pass", "observed")
                )
            )
        ]
        if not qualified:
            raise knowledge_error(
                "E_EVIDENCE_REQUIRED",
                "active+verified knowledge requires at least one passing evidence entry with a Hub-verified "
                "anchor (git_commit/blob_oid, file_hash, or artifact_id; env-only is insufficient)",
            )
    elif confidence == "observed" and not captured_evidence:
        raise knowledge_error(
            "E_EVIDENCE_REQUIRED",
            "active+observed knowledge requires at least one evidence entry",
        )


def _sync_fts_row(
    con: sqlite3.Connection,
    *,
    rowid: int,
    title: str,
    summary: str,
    body: str,
    tags: list[str],
) -> None:
    con.execute("DELETE FROM knowledge_fts WHERE rowid = ?", (rowid,))
    con.execute(
        "INSERT INTO knowledge_fts(rowid, title, summary, body, tags) VALUES (?, ?, ?, ?, ?)",
        (
            rowid,
            nfkc_fold(title),
            nfkc_fold(summary),
            nfkc_fold(body),
            nfkc_fold(" ".join(tags)),
        ),
    )


def _effective_freshness(row: sqlite3.Row, ts: int) -> str:
    """Lazily evaluate TTL expiration on read without mutating DB."""
    freshness = str(row["freshness"])
    if freshness != "fresh":
        return freshness
    review_after = row["review_after_ms"]
    if review_after is not None and ts > int(review_after):
        return "suspect"
    default_days = KIND_DEFAULT_TTL_DAYS.get(str(row["kind"]))
    if default_days is not None:
        anchor = row["verified_at_ms"] or row["created_at_ms"]
        if anchor is not None and ts - int(anchor) > default_days * _MS_PER_DAY:
            return "suspect"
    return freshness


def _format_knowledge_row(
    row: sqlite3.Row,
    ts: int,
    *,
    evidence: list[dict[str, Any]] | None = None,
    conflict_warnings: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    eff_freshness = _effective_freshness(row, ts)
    out: dict[str, Any] = {
        "item_id": row["item_id"],
        "project": row["project"],
        "kind": row["kind"],
        "title": row["title"],
        "summary": row["summary"],
        "body": row["body"],
        "tags": json.loads(row["tags_json"]),
        "scope_paths": json.loads(row["scope_paths_json"]),
        "canonical_ref": row["canonical_ref"],
        "canonical_heading": row["canonical_heading"],
        "canonical_hash": row["canonical_hash"],
        "classification": row["classification"],
        "status": row["status"],
        "freshness": eff_freshness,
        "stored_freshness": row["freshness"],
        "confidence": row["confidence"],
        "trust_source": row["trust_source"],
        "sanitization_flags": json.loads(row["sanitization_flags_json"]),
        "untrusted": True,
        "version": row["version"],
        "created_by": row["created_by"],
        "created_at_ms": row["created_at_ms"],
        "updated_at_ms": row["updated_at_ms"],
        "verified_at_ms": row["verified_at_ms"],
        "verified_by": row["verified_by"],
        "review_after_ms": row["review_after_ms"],
        "last_checked_at_ms": row["last_checked_at_ms"],
    }
    if evidence is not None:
        out["evidence"] = evidence
    if conflict_warnings:
        out["conflict_warnings"] = conflict_warnings
    return out


def _load_evidence_rows(con: sqlite3.Connection, item_id: str) -> list[dict[str, Any]]:
    rows = con.execute(
        "SELECT * FROM knowledge_evidence WHERE item_id = ? ORDER BY observed_at_ms ASC",
        (item_id,),
    ).fetchall()
    return [
        {
            "evidence_id": r["evidence_id"],
            "evidence_type": r["evidence_type"],
            "repo_path": r["repo_path"],
            "git_commit": r["git_commit"],
            "git_ref": r["git_ref"],
            "target_paths": json.loads(r["target_paths_json"]),
            "blob_oids": json.loads(r["blob_oids_json"]),
            "file_hashes": json.loads(r["file_hashes_json"]),
            "host_id": r["host_id"],
            "env_fingerprint": json.loads(r["env_fingerprint_json"]),
            "verification_cmd": r["verification_cmd"],
            "verification_outcome": r["verification_outcome"],
            "artifact_id": r["artifact_id"],
            "observed_at_ms": r["observed_at_ms"],
        }
        for r in rows
    ]


def _insert_evidence(
    con: sqlite3.Connection,
    item_id: str,
    captured: list[dict[str, Any]],
    ts: int,
) -> None:
    for ev in captured:
        ev_id = new_id("evd")
        con.execute(
            """
            INSERT INTO knowledge_evidence(
                evidence_id, item_id, evidence_type, repo_path, git_commit, git_ref,
                target_paths_json, blob_oids_json, file_hashes_json, host_id,
                env_fingerprint_json, verification_cmd, verification_outcome, artifact_id, observed_at_ms
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                ev_id,
                item_id,
                ev["evidence_type"],
                ev["repo_path"],
                ev["git_commit"],
                ev["git_ref"],
                json.dumps(ev["target_paths"], ensure_ascii=False),
                json.dumps(ev["blob_oids"], ensure_ascii=False, sort_keys=True),
                json.dumps(ev["file_hashes"], ensure_ascii=False, sort_keys=True),
                ev["host_id"],
                json.dumps(ev["env_fingerprint"], ensure_ascii=False, sort_keys=True),
                ev["verification_cmd"],
                ev["verification_outcome"],
                ev["artifact_id"],
                ts,
            ),
        )


def _insert_knowledge_in_tx(
    con: sqlite3.Connection,
    ts: int,
    *,
    project: str,
    kind: str,
    title: str,
    summary: str,
    body: str,
    actor: str,
    tags: list[str],
    scope_paths: list[str],
    canonical_ref: str | None,
    canonical_heading: str | None,
    canonical_hash: str | None,
    classification: str,
    status: str,
    confidence: str,
    trust_source: str,
    sanitization_flags: list[str],
    captured_evidence: list[dict[str, Any]],
    review_after_ms: int | None,
) -> sqlite3.Row:
    if status == "draft" or confidence == "hypothesis":
        freshness = "unverified"
    else:
        freshness = "fresh"

    verified_at = ts if (status == "active" and confidence == "verified") else None
    verified_by = actor if verified_at else None
    item_id = new_id("knw")

    cur = con.execute(
        """
        INSERT INTO knowledge_items(
            item_id, project, kind, title, summary, body, tags_json, scope_paths_json,
            canonical_ref, canonical_heading, canonical_hash, classification,
            status, freshness, confidence, trust_source, sanitization_flags_json,
            version, created_by, created_at_ms, updated_at_ms,
            verified_at_ms, verified_by, review_after_ms, last_checked_at_ms
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            item_id,
            project,
            kind,
            title,
            summary,
            body,
            json.dumps(tags, ensure_ascii=False),
            json.dumps(scope_paths, ensure_ascii=False),
            canonical_ref,
            canonical_heading,
            canonical_hash,
            classification,
            status,
            freshness,
            confidence,
            trust_source,
            json.dumps(sanitization_flags, ensure_ascii=False),
            actor,
            ts,
            ts,
            verified_at,
            verified_by,
            review_after_ms,
            ts,
        ),
    )
    rowid = int(cur.lastrowid)
    _insert_evidence(con, item_id, captured_evidence, ts)
    _sync_fts_row(con, rowid=rowid, title=title, summary=summary, body=body, tags=tags)
    return con.execute("SELECT * FROM knowledge_items WHERE item_id = ?", (item_id,)).fetchone()


def _prepare_knowledge_inputs(
    con: sqlite3.Connection,
    *,
    project: str,
    kind: str,
    title: str,
    summary: str,
    body: str,
    actor: str,
    tags: list[str] | None,
    scope_paths: list[str] | None,
    canonical_ref: str | None,
    canonical_heading: str | None,
    classification: str,
    status: str,
    confidence: str,
    trust_source: str,
    evidence: list[dict[str, Any]] | None,
    review_after_days: int | None,
) -> dict[str, Any]:
    project_id = validate_identifier(project, "project")
    actor_id = validate_identifier(actor, "actor")
    if kind not in KNOWLEDGE_KINDS:
        raise validation_error(f"invalid knowledge kind: {kind!r}")
    if classification not in CLASSIFICATIONS:
        raise validation_error(f"invalid classification: {classification!r}")
    if status not in ("draft", "active"):
        raise validation_error("new knowledge status must be draft|active")
    if confidence not in KNOWLEDGE_CONFIDENCE:
        raise validation_error(f"invalid confidence: {confidence!r}")
    if trust_source not in TRUST_SOURCES:
        raise validation_error(f"invalid trust_source: {trust_source!r}")

    title_c, tf = sanitize_text(title, field="title", max_bytes=MAX_TITLE_BYTES)
    summary_c, sf = sanitize_text(summary, field="summary", max_bytes=MAX_SUMMARY_BYTES)
    body_c, bf = sanitize_text(body, field="body", max_bytes=MAX_BODY_BYTES)

    tags_clean: list[str] = []
    for t in tags or []:
        tc, tgf = sanitize_text(str(t), field="tag", max_bytes=64)
        tf.extend(tgf)
        tags_clean.append(tc.strip())
    tags_clean = sorted(set(tags_clean))

    spaths_clean: list[str] = []
    for sp in scope_paths or []:
        spc, spf = sanitize_text(str(sp), field="scope_path", max_bytes=400)
        tf.extend(spf)
        spaths_clean.append(spc)

    canon_path = None
    canon_heading = canonical_heading
    canon_hash = None
    if canonical_ref:
        canon_path, canon_heading, canon_hash = compute_canonical_hash(canonical_ref, canonical_heading)

    captured_ev, ev_flags = _capture_and_validate_evidence(con, evidence or [])
    _enforce_evidence_gate(
        status=status,
        confidence=confidence,
        trust_source=trust_source,
        captured_evidence=captured_ev,
    )

    review_after_ms = None
    if review_after_days is not None:
        if not isinstance(review_after_days, int) or review_after_days <= 0:
            raise validation_error("review_after_days must be a positive integer")
        review_after_ms = now_ms() + review_after_days * _MS_PER_DAY

    return {
        "project": project_id,
        "kind": kind,
        "title": title_c,
        "summary": summary_c,
        "body": body_c,
        "actor": actor_id,
        "tags": tags_clean,
        "scope_paths": spaths_clean,
        "canonical_ref": canon_path,
        "canonical_heading": canon_heading,
        "canonical_hash": canon_hash,
        "classification": classification,
        "status": status,
        "confidence": confidence,
        "trust_source": trust_source,
        "sanitization_flags": sorted(set(tf + sf + bf + ev_flags)),
        "captured_evidence": captured_ev,
        "review_after_ms": review_after_ms,
    }


def knowledge_add(
    state_dir: Path,
    *,
    project: str,
    kind: str,
    title: str,
    summary: str,
    body: str,
    actor: str,
    tags: list[str] | None = None,
    scope_paths: list[str] | None = None,
    canonical_ref: str | None = None,
    canonical_heading: str | None = None,
    classification: str = "confidential_agents",
    status: str = "active",
    confidence: str = "verified",
    trust_source: str = "agent_verified",
    evidence: list[dict[str, Any]] | None = None,
    review_after_days: int | None = None,
) -> dict[str, Any]:
    """Register a knowledge item after Hub-side evidence & confidentiality verification."""
    # Perform git/file/confidential verification OUTSIDE write_tx to keep locks ultra-short.
    ro_con = open_connection(state_dir, readonly=True)
    try:
        prepared = _prepare_knowledge_inputs(
            ro_con,
            project=project,
            kind=kind,
            title=title,
            summary=summary,
            body=body,
            actor=actor,
            tags=tags,
            scope_paths=scope_paths,
            canonical_ref=canonical_ref,
            canonical_heading=canonical_heading,
            classification=classification,
            status=status,
            confidence=confidence,
            trust_source=trust_source,
            evidence=evidence,
            review_after_days=review_after_days,
        )
    finally:
        ro_con.close()

    con = open_connection(state_dir)
    try:
        with write_tx(con) as ts:
            row = _insert_knowledge_in_tx(con, ts, **prepared)
            log_event(
                con,
                ts,
                prepared["actor"],
                "knowledge",
                row["item_id"],
                "added",
                {"project": prepared["project"], "kind": prepared["kind"], "confidence": prepared["confidence"]},
            )
            return _format_knowledge_row(row, ts, evidence=_load_evidence_rows(con, row["item_id"]))
    finally:
        con.close()


def knowledge_update_body_forbidden(state_dir: Path, *, item_id: str, new_body: str) -> None:
    """Explicit helper demonstrating/enforcing that non-draft items reject in-place body edits."""
    body_c, _ = sanitize_text(new_body, field="body", max_bytes=MAX_BODY_BYTES)
    con = open_connection(state_dir)
    try:
        with write_tx(con) as ts:
            row = con.execute("SELECT id, status FROM knowledge_items WHERE item_id = ?", (item_id,)).fetchone()
            if not row:
                raise not_found_error(f"knowledge item not found: {item_id}")
            if row["status"] != "draft":
                raise knowledge_error(
                    "E_IMMUTABLE_USE_SUPERSEDE",
                    f"knowledge item {item_id} is {row['status']} and immutable; use `knowledge supersede`",
                    item_id=item_id,
                    status=row["status"],
                )
            con.execute(
                "UPDATE knowledge_items SET body = ?, updated_at_ms = ? WHERE item_id = ?",
                (body_c, ts, item_id),
            )
            updated = con.execute("SELECT * FROM knowledge_items WHERE item_id = ?", (item_id,)).fetchone()
            _sync_fts_row(
                con,
                rowid=int(updated["id"]),
                title=updated["title"],
                summary=updated["summary"],
                body=updated["body"],
                tags=json.loads(updated["tags_json"]),
            )
    finally:
        con.close()


def knowledge_verify(
    state_dir: Path,
    *,
    item_id: str,
    actor: str,
    evidence: list[dict[str, Any]],
    confidence: str = "verified",
    review_after_days: int | None = None,
) -> dict[str, Any]:
    """Attach new Hub-verified evidence and refresh an item's freshness."""
    actor_id = validate_identifier(actor, "actor")
    if confidence not in KNOWLEDGE_CONFIDENCE:
        raise validation_error(f"invalid confidence: {confidence!r}")

    ro_con = open_connection(state_dir, readonly=True)
    try:
        old = ro_con.execute("SELECT * FROM knowledge_items WHERE item_id = ?", (item_id,)).fetchone()
        if not old:
            raise not_found_error(f"knowledge item not found: {item_id}")
        if old["status"] in ("superseded", "archived"):
            raise knowledge_error(
                "E_IMMUTABLE_USE_SUPERSEDE",
                f"cannot verify {old['status']} item {item_id}",
            )
        captured, _ = _capture_and_validate_evidence(ro_con, evidence)
        _enforce_evidence_gate(
            status="active",
            confidence=confidence,
            trust_source=old["trust_source"],
            captured_evidence=captured,
        )
        new_canon_hash = old["canonical_hash"]
        if old["canonical_ref"]:
            _, _, new_canon_hash = compute_canonical_hash(old["canonical_ref"], old["canonical_heading"])
    finally:
        ro_con.close()

    con = open_connection(state_dir)
    try:
        with write_tx(con) as ts:
            cur_row = con.execute("SELECT * FROM knowledge_items WHERE item_id = ?", (item_id,)).fetchone()
            if not cur_row:
                raise not_found_error(f"knowledge item not found: {item_id}")
            if cur_row["status"] in ("superseded", "archived"):
                raise knowledge_error("E_IMMUTABLE_USE_SUPERSEDE", f"item {item_id} became {cur_row['status']}")

            _insert_evidence(con, item_id, captured, ts)
            review_after_ms = (
                ts + review_after_days * _MS_PER_DAY
                if review_after_days is not None
                else cur_row["review_after_ms"]
            )
            new_status = "active" if cur_row["status"] == "draft" else cur_row["status"]
            con.execute(
                """
                UPDATE knowledge_items
                SET status = ?,
                    freshness = 'fresh',
                    confidence = ?,
                    canonical_hash = ?,
                    verified_at_ms = ?,
                    verified_by = ?,
                    review_after_ms = ?,
                    last_checked_at_ms = ?,
                    updated_at_ms = ?,
                    version = version + 1
                WHERE item_id = ?
                """,
                (new_status, confidence, new_canon_hash, ts, actor_id, review_after_ms, ts, ts, item_id),
            )
            log_event(con, ts, actor_id, "knowledge", item_id, "verified", {"confidence": confidence})
            updated = con.execute("SELECT * FROM knowledge_items WHERE item_id = ?", (item_id,)).fetchone()
            return _format_knowledge_row(updated, ts, evidence=_load_evidence_rows(con, item_id))
    finally:
        con.close()


def knowledge_supersede(
    state_dir: Path,
    *,
    old_item_id: str,
    title: str,
    summary: str,
    body: str,
    reason: str,
    actor: str,
    tags: list[str] | None = None,
    scope_paths: list[str] | None = None,
    canonical_ref: str | None = None,
    canonical_heading: str | None = None,
    confidence: str = "verified",
    trust_source: str | None = None,
    evidence: list[dict[str, Any]] | None = None,
    review_after_days: int | None = None,
) -> dict[str, Any]:
    """Create a replacement item and atomically mark old_item_id as superseded (single-successor CAS)."""
    reason_clean, _ = sanitize_text(reason, field="reason", max_bytes=MAX_PURPOSE_BYTES)

    ro_con = open_connection(state_dir, readonly=True)
    try:
        old = ro_con.execute("SELECT * FROM knowledge_items WHERE item_id = ?", (old_item_id,)).fetchone()
        if not old:
            raise not_found_error(f"knowledge item not found: {old_item_id}")
        if old["status"] == "superseded":
            raise knowledge_error(
                "E_ALREADY_SUPERSEDED",
                f"knowledge item {old_item_id} is already superseded",
            )
        if old["status"] not in ("active", "disputed"):
            raise knowledge_error(
                "E_IMMUTABLE_USE_SUPERSEDE",
                f"cannot supersede item {old_item_id} in status {old['status']}",
            )
        # Preserve external_untrusted taint unless explicitly replaced with verified evidence.
        eff_trust = trust_source or str(old["trust_source"])
        if old["trust_source"] == "external_untrusted" and trust_source != "human_curated":
            if not (evidence and confidence == "verified"):
                eff_trust = "external_untrusted"

        prepared = _prepare_knowledge_inputs(
            ro_con,
            project=old["project"],
            kind=old["kind"],
            title=title,
            summary=summary,
            body=body,
            actor=actor,
            tags=tags if tags is not None else json.loads(old["tags_json"]),
            scope_paths=scope_paths if scope_paths is not None else json.loads(old["scope_paths_json"]),
            canonical_ref=canonical_ref if canonical_ref is not None else old["canonical_ref"],
            canonical_heading=canonical_heading if canonical_heading is not None else old["canonical_heading"],
            classification=old["classification"],
            status="active",
            confidence=confidence,
            trust_source=eff_trust,
            evidence=evidence,
            review_after_days=review_after_days,
        )
    finally:
        ro_con.close()

    con = open_connection(state_dir)
    try:
        with write_tx(con) as ts:
            cur_old = con.execute("SELECT * FROM knowledge_items WHERE item_id = ?", (old_item_id,)).fetchone()
            if not cur_old:
                raise not_found_error(f"knowledge item not found: {old_item_id}")
            if cur_old["status"] == "superseded":
                raise knowledge_error("E_ALREADY_SUPERSEDED", f"item {old_item_id} was concurrently superseded")
            if cur_old["status"] not in ("active", "disputed"):
                raise knowledge_error("E_IMMUTABLE_USE_SUPERSEDE", f"item {old_item_id} status is {cur_old['status']}")

            new_row = _insert_knowledge_in_tx(con, ts, **prepared)
            new_item_id = new_row["item_id"]

            # Enforce single-successor CAS & partial unique index.
            cur = con.execute(
                """
                UPDATE knowledge_items
                SET status = 'superseded', updated_at_ms = ?, version = version + 1
                WHERE item_id = ? AND status IN ('active', 'disputed') AND version = ?
                """,
                (ts, old_item_id, cur_old["version"]),
            )
            if cur.rowcount != 1:
                raise knowledge_error("E_ALREADY_SUPERSEDED", f"concurrent supersede race on {old_item_id}")

            try:
                con.execute(
                    """
                    INSERT INTO knowledge_links(link_id, src_item_id, dst_item_id, relation, reason, created_by, created_at_ms)
                    VALUES (?, ?, ?, 'supersedes', ?, ?, ?)
                    """,
                    (new_id("lnk"), new_item_id, old_item_id, reason_clean, prepared["actor"], ts),
                )
            except sqlite3.IntegrityError as exc:
                raise knowledge_error("E_ALREADY_SUPERSEDED", f"item {old_item_id} already has a successor") from exc

            log_event(
                con,
                ts,
                prepared["actor"],
                "knowledge",
                new_item_id,
                "supersedes",
                {"old_item_id": old_item_id, "reason": reason_clean},
            )
            return {
                "new_item": _format_knowledge_row(new_row, ts, evidence=_load_evidence_rows(con, new_item_id)),
                "superseded_item_id": old_item_id,
            }
    finally:
        con.close()


def knowledge_link_supersedes(
    state_dir: Path,
    *,
    src_item_id: str,
    dst_item_id: str,
    reason: str,
    actor: str,
) -> dict[str, Any]:
    """Link two existing items with supersedes, enforcing cycle prevention (CTE) and single successor."""
    actor_id = validate_identifier(actor, "actor")
    reason_clean, _ = sanitize_text(reason, field="reason", max_bytes=MAX_PURPOSE_BYTES)
    if src_item_id == dst_item_id:
        raise knowledge_error("E_CYCLE_DETECTED", "item cannot supersede itself")

    con = open_connection(state_dir)
    try:
        with write_tx(con) as ts:
            for iid in (src_item_id, dst_item_id):
                if not con.execute("SELECT 1 FROM knowledge_items WHERE item_id = ?", (iid,)).fetchone():
                    raise not_found_error(f"knowledge item not found: {iid}")

            # Check if dst_item_id already reaches src_item_id along supersedes edges (cycle!).
            cycle = con.execute(
                """
                WITH RECURSIVE chain(node) AS (
                    SELECT dst_item_id FROM knowledge_links WHERE src_item_id = ? AND relation = 'supersedes'
                    UNION
                    SELECT l.dst_item_id FROM knowledge_links l
                    JOIN chain c ON l.src_item_id = c.node
                    WHERE l.relation = 'supersedes'
                )
                SELECT 1 FROM chain WHERE node = ?
                """,
                (dst_item_id, src_item_id),
            ).fetchone()
            if cycle:
                raise knowledge_error(
                    "E_CYCLE_DETECTED",
                    f"supersedes link {src_item_id} -> {dst_item_id} would introduce a cycle",
                )

            dst_row = con.execute("SELECT status, version FROM knowledge_items WHERE item_id = ?", (dst_item_id,)).fetchone()
            if dst_row["status"] == "superseded":
                raise knowledge_error("E_ALREADY_SUPERSEDED", f"item {dst_item_id} is already superseded")

            link_id = new_id("lnk")
            try:
                con.execute(
                    """
                    INSERT INTO knowledge_links(link_id, src_item_id, dst_item_id, relation, reason, created_by, created_at_ms)
                    VALUES (?, ?, ?, 'supersedes', ?, ?, ?)
                    """,
                    (link_id, src_item_id, dst_item_id, reason_clean, actor_id, ts),
                )
            except sqlite3.IntegrityError as exc:
                raise knowledge_error("E_ALREADY_SUPERSEDED", f"item {dst_item_id} already superseded") from exc

            con.execute(
                "UPDATE knowledge_items SET status = 'superseded', updated_at_ms = ?, version = version + 1 WHERE item_id = ?",
                (ts, dst_item_id),
            )
            log_event(con, ts, actor_id, "knowledge", src_item_id, "link_supersedes", {"dst_item_id": dst_item_id})
            return {"link_id": link_id, "src_item_id": src_item_id, "dst_item_id": dst_item_id}
    finally:
        con.close()


def knowledge_conflict(
    state_dir: Path,
    *,
    challenger_id: str,
    target_id: str,
    reason: str,
    actor: str,
) -> dict[str, Any]:
    """Record a contradiction. Low-confidence/untrusted challengers warn without hiding verified targets."""
    actor_id = validate_identifier(actor, "actor")
    reason_clean, _ = sanitize_text(reason, field="reason", max_bytes=MAX_PURPOSE_BYTES)
    if challenger_id == target_id:
        raise validation_error("an item cannot contradict itself")

    con = open_connection(state_dir)
    try:
        with write_tx(con) as ts:
            c_row = con.execute("SELECT * FROM knowledge_items WHERE item_id = ?", (challenger_id,)).fetchone()
            t_row = con.execute("SELECT * FROM knowledge_items WHERE item_id = ?", (target_id,)).fetchone()
            if not c_row:
                raise not_found_error(f"challenger item not found: {challenger_id}")
            if not t_row:
                raise not_found_error(f"target item not found: {target_id}")
            if t_row["status"] in ("superseded", "archived"):
                raise knowledge_error(
                    "E_IMMUTABLE_USE_SUPERSEDE",
                    f"cannot mark {t_row['status']} item {target_id} as contradicted",
                )

            link_id = new_id("lnk")
            try:
                con.execute(
                    """
                    INSERT INTO knowledge_links(link_id, src_item_id, dst_item_id, relation, reason, created_by, created_at_ms)
                    VALUES (?, ?, ?, 'contradicts', ?, ?, ?)
                    """,
                    (link_id, challenger_id, target_id, reason_clean, actor_id, ts),
                )
            except sqlite3.IntegrityError as exc:
                raise validation_error("contradiction link already exists between these items") from exc

            c_strength = (TRUST_RANK[c_row["trust_source"]], CONFIDENCE_RANK[c_row["confidence"]])
            t_strength = (TRUST_RANK[t_row["trust_source"]], CONFIDENCE_RANK[t_row["confidence"]])

            demoted: list[str] = []
            # Only demote target to disputed if challenger has at least equal trust+confidence.
            if c_strength >= t_strength:
                if t_row["status"] == "active":
                    con.execute(
                        "UPDATE knowledge_items SET status = 'disputed', updated_at_ms = ?, version = version + 1 WHERE item_id = ?",
                        (ts, target_id),
                    )
                    demoted.append(target_id)
                if c_row["status"] == "active":
                    con.execute(
                        "UPDATE knowledge_items SET status = 'disputed', updated_at_ms = ?, version = version + 1 WHERE item_id = ?",
                        (ts, challenger_id),
                    )
                    demoted.append(challenger_id)
            else:
                # Challenger is weaker: warn on target, do not hide verified target from default search.
                if c_row["status"] == "active":
                    con.execute(
                        "UPDATE knowledge_items SET status = 'disputed', updated_at_ms = ?, version = version + 1 WHERE item_id = ?",
                        (ts, challenger_id),
                    )
                    demoted.append(challenger_id)

            log_event(
                con,
                ts,
                actor_id,
                "knowledge",
                target_id,
                "contradicts",
                {"link_id": link_id, "challenger_id": challenger_id, "demoted": demoted},
            )
            return {
                "link_id": link_id,
                "challenger_id": challenger_id,
                "target_id": target_id,
                "demoted_to_disputed": demoted,
                "target_remained_active": target_id not in demoted,
            }
    finally:
        con.close()


def knowledge_resolve_conflict(
    state_dir: Path,
    *,
    link_id: str,
    resolution: str,
    actor: str,
) -> dict[str, Any]:
    """Resolve an active contradiction link and restore disputed items that have no remaining conflicts."""
    actor_id = validate_identifier(actor, "actor")
    res_clean, _ = sanitize_text(resolution, field="resolution", max_bytes=MAX_PURPOSE_BYTES)

    con = open_connection(state_dir)
    try:
        with write_tx(con) as ts:
            link = con.execute(
                "SELECT * FROM knowledge_links WHERE link_id = ? AND relation = 'contradicts'",
                (link_id,),
            ).fetchone()
            if not link:
                raise not_found_error(f"contradiction link not found: {link_id}")
            if link["resolved_at_ms"] is not None:
                return {"link_id": link_id, "already_resolved": True, "restored_items": []}

            con.execute(
                "UPDATE knowledge_links SET resolved_at_ms = ?, resolved_by = ?, resolution = ? WHERE link_id = ?",
                (ts, actor_id, res_clean, link_id),
            )
            restored: list[str] = []
            for iid in (link["src_item_id"], link["dst_item_id"]):
                row = con.execute("SELECT status FROM knowledge_items WHERE item_id = ?", (iid,)).fetchone()
                if not row or row["status"] != "disputed":
                    continue
                remaining = con.execute(
                    """
                    SELECT 1 FROM knowledge_links
                    WHERE relation = 'contradicts' AND resolved_at_ms IS NULL
                      AND (src_item_id = ? OR dst_item_id = ?)
                    """,
                    (iid, iid),
                ).fetchone()
                if not remaining:
                    con.execute(
                        "UPDATE knowledge_items SET status = 'active', updated_at_ms = ?, version = version + 1 WHERE item_id = ?",
                        (ts, iid),
                    )
                    restored.append(iid)

            log_event(
                con,
                ts,
                actor_id,
                "knowledge",
                link_id,
                "conflict_resolved",
                {"resolution": res_clean, "restored_items": restored},
            )
            return {"link_id": link_id, "already_resolved": False, "restored_items": restored}
    finally:
        con.close()


def knowledge_get(state_dir: Path, *, item_id: str, with_chain: bool = False) -> dict[str, Any]:
    con = open_connection(state_dir, readonly=True)
    try:
        ts = now_ms()
        row = con.execute("SELECT * FROM knowledge_items WHERE item_id = ?", (item_id,)).fetchone()
        if not row:
            raise not_found_error(f"knowledge item not found: {item_id}")
        conflicts = con.execute(
            """
            SELECT link_id, src_item_id, dst_item_id, reason, resolved_at_ms
            FROM knowledge_links
            WHERE relation = 'contradicts' AND resolved_at_ms IS NULL
              AND (src_item_id = ? OR dst_item_id = ?)
            """,
            (item_id, item_id),
        ).fetchall()
        out = _format_knowledge_row(
            row,
            ts,
            evidence=_load_evidence_rows(con, item_id),
            conflict_warnings=[dict(c) for c in conflicts],
        )
        if with_chain:
            supersedes = con.execute(
                """
                WITH RECURSIVE anc(item_id, depth) AS (
                    SELECT dst_item_id, 1 FROM knowledge_links WHERE src_item_id = ? AND relation = 'supersedes'
                    UNION ALL
                    SELECT l.dst_item_id, a.depth + 1 FROM knowledge_links l
                    JOIN anc a ON l.src_item_id = a.item_id
                    WHERE l.relation = 'supersedes' AND a.depth < 32
                )
                SELECT item_id, depth FROM anc ORDER BY depth ASC
                """,
                (item_id,),
            ).fetchall()
            superseded_by = con.execute(
                """
                WITH RECURSIVE desc_c(item_id, depth) AS (
                    SELECT src_item_id, 1 FROM knowledge_links WHERE dst_item_id = ? AND relation = 'supersedes'
                    UNION ALL
                    SELECT l.src_item_id, d.depth + 1 FROM knowledge_links l
                    JOIN desc_c d ON l.dst_item_id = d.item_id
                    WHERE l.relation = 'supersedes' AND d.depth < 32
                )
                SELECT item_id, depth FROM desc_c ORDER BY depth ASC
                """,
                (item_id,),
            ).fetchall()
            out["chain"] = {
                "supersedes": [dict(r) for r in supersedes],
                "superseded_by": [dict(r) for r in superseded_by],
            }
        return out
    finally:
        con.close()


def knowledge_search(
    state_dir: Path,
    *,
    query: str,
    project: str | None = None,
    kind: str | None = None,
    tag: str | None = None,
    include_stale: bool = False,
    include_history: bool = False,
    limit: int = 10,
) -> dict[str, Any]:
    """Literal NFKC search combining trigram FTS5 (>=3 chars) + per-term instr/LIKE (1-2 chars).

    Filters status/freshness/project BEFORE LIMIT and returns meta.excluded counts.
    """
    q_clean, _ = sanitize_text(query, field="query", max_bytes=512, allow_empty=True)
    terms = [t for t in nfkc_fold(q_clean).split() if t]
    long_terms = [t for t in terms if len(t) >= 3]
    short_terms = [t for t in terms if len(t) < 3]
    cap = max(1, min(int(limit), 100))

    con = open_connection(state_dir, readonly=True)
    try:
        ts = now_ms()
        # Step 1: Collect candidate rowids matching all query terms (without premature LIMIT).
        candidate_ids: set[int] | None = None
        fts_ranks: dict[int, float] = {}

        if long_terms:
            fts_query = " AND ".join(_fts_quote_literal(t) for t in long_terms)
            rows = con.execute(
                "SELECT rowid, bm25(knowledge_fts) AS rank FROM knowledge_fts WHERE knowledge_fts MATCH ?",
                (fts_query,),
            ).fetchall()
            candidate_ids = {int(r["rowid"]) for r in rows}
            fts_ranks = {int(r["rowid"]): float(r["rank"]) for r in rows}
            if not candidate_ids:
                return {"query": q_clean, "count": 0, "items": [], "excluded": {}}

        if short_terms:
            # Per-term substring match against NFKC-folded FTS columns (safe parameterized LIKE).
            like_clauses: list[str] = []
            like_params: list[str] = []
            for st in short_terms:
                pat = f"%{_escape_like(st)}%"
                like_clauses.append(
                    "(title LIKE ? ESCAPE '\\' OR summary LIKE ? ESCAPE '\\' OR body LIKE ? ESCAPE '\\' OR tags LIKE ? ESCAPE '\\')"
                )
                like_params.extend([pat, pat, pat, pat])
            where_short = " AND ".join(like_clauses)
            if candidate_ids is not None:
                ph = ",".join("?" for _ in candidate_ids)
                srows = con.execute(
                    f"SELECT rowid FROM knowledge_fts WHERE rowid IN ({ph}) AND {where_short}",
                    [*sorted(candidate_ids), *like_params],
                ).fetchall()
            else:
                srows = con.execute(
                    f"SELECT rowid FROM knowledge_fts WHERE {where_short}",
                    like_params,
                ).fetchall()
            candidate_ids = {int(r["rowid"]) for r in srows}
            if not candidate_ids:
                return {"query": q_clean, "count": 0, "items": [], "excluded": {}}

        # Step 2: Load matching knowledge_items rows and apply filters BEFORE LIMIT.
        if candidate_ids is not None:
            ph = ",".join("?" for _ in candidate_ids)
            all_rows = con.execute(
                f"SELECT * FROM knowledge_items WHERE id IN ({ph})",
                sorted(candidate_ids),
            ).fetchall()
        else:
            all_rows = con.execute("SELECT * FROM knowledge_items").fetchall()

        excluded: dict[str, int] = {}
        matched: list[tuple[tuple[int, int, int, float, int], dict[str, Any]]] = []

        for r in all_rows:
            if project and r["project"] not in (project, "SITE"):
                excluded["other_project"] = excluded.get("other_project", 0) + 1
                continue
            if kind and r["kind"] != kind:
                continue
            if tag:
                item_tags = [nfkc_fold(t) for t in json.loads(r["tags_json"])]
                if nfkc_fold(tag) not in item_tags:
                    continue

            status = str(r["status"])
            eff_fresh = _effective_freshness(r, ts)

            if status in ("superseded", "archived", "draft"):
                if not include_history:
                    excluded[status] = excluded.get(status, 0) + 1
                    continue
            elif status == "disputed":
                if not include_stale and not include_history:
                    excluded["disputed"] = excluded.get("disputed", 0) + 1
                    continue
            elif eff_fresh in ("stale", "env_mismatch", "unknown"):
                if not include_stale and not include_history:
                    excluded[eff_fresh] = excluded.get(eff_fresh, 0) + 1
                    continue

            # Deterministic ranking: active > disputed > historical; fresh > suspect > unverified > stale;
            # verified > observed > hypothesis; then BM25; then newest updated_at_ms.
            status_tier = {"active": 0, "disputed": 1, "draft": 2, "superseded": 3, "archived": 4}[status]
            fresh_tier = {
                "fresh": 0,
                "suspect": 1,
                "unverified": 2,
                "unknown": 3,
                "stale": 4,
                "env_mismatch": 4,
            }[eff_fresh]
            conf_tier = {"verified": 0, "observed": 1, "hypothesis": 2}[str(r["confidence"])]
            bm25_score = fts_ranks.get(int(r["id"]), 0.0)

            conflicts = con.execute(
                """
                SELECT link_id, src_item_id, dst_item_id, reason
                FROM knowledge_links
                WHERE relation = 'contradicts' AND resolved_at_ms IS NULL
                  AND (src_item_id = ? OR dst_item_id = ?)
                """,
                (r["item_id"], r["item_id"]),
            ).fetchall()
            item_dict = _format_knowledge_row(r, ts, conflict_warnings=[dict(c) for c in conflicts])
            sort_key = (status_tier, fresh_tier, conf_tier, bm25_score, -int(r["updated_at_ms"]))
            matched.append((sort_key, item_dict))

        matched.sort(key=lambda pair: pair[0])
        top = [item for _, item in matched[:cap]]
        return {
            "query": q_clean,
            "count": len(top),
            "total_matched": len(matched),
            "items": top,
            "excluded": excluded,
        }
    finally:
        con.close()


def _check_publish_safe_for_promotion(doc_path: Path, classification: str) -> None:
    """Prevent promoting non-public knowledge into a publishable/public document path."""
    if classification == "public":
        return
    if os.environ.get("AGENT_HUB_CONFIDENTIAL_MODE") == "disabled_for_unit_tests":
        return
    cmd = [*_confidential_command("publish"), str(doc_path)]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise security_error(
            "E_CONFIDENTIALITY_BLOCKED",
            f"publish confidentiality check failed; refusing promotion of non-public item: {exc}",
        ) from exc
    # Exit 0 on `--for publish` means the destination path is PUBLISHABLE (public)!
    if proc.returncode == 0:
        raise security_error(
            "E_CONFIDENTIALITY_BLOCKED",
            f"refusing to promote {classification} knowledge into publishable path: {doc_path}",
            doc_path=str(doc_path),
            classification=classification,
        )
    # A checker that merely failed may also exit 1, so exit 1 counts as "not publishable" only
    # together with a reason that places this document in a confidential location.
    if proc.returncode != 1 or not any(r.startswith(("inside ", "matches ")) for r in checker_reasons(proc.stdout)):
        raise security_error(
            "E_CONFIDENTIALITY_BLOCKED",
            f"publish confidentiality check gave no clear answer (exit {proc.returncode}); fail-closed refusal",
        )


def knowledge_promote(
    state_dir: Path,
    *,
    item_id: str,
    to_doc: str,
    actor: str,
    heading: str | None = None,
) -> dict[str, Any]:
    """Generate a canonical Markdown snippet and record promotion without modifying target doc."""
    actor_id = validate_identifier(actor, "actor")
    doc_norm = normalize_local_path(to_doc)
    check_confidential_paths([str(doc_norm)], mode="content", purpose="agents")

    # Pre-check classification and publish safety OUTSIDE write_tx so subprocess never holds DB lock.
    ro = open_connection(state_dir, readonly=True)
    try:
        pre_row = ro.execute("SELECT status, classification FROM knowledge_items WHERE item_id = ?", (item_id,)).fetchone()
        if not pre_row:
            raise not_found_error(f"knowledge item not found: {item_id}")
        if pre_row["status"] != "active":
            raise knowledge_error(
                "E_IMMUTABLE_USE_SUPERSEDE",
                f"only active knowledge items can be promoted (current status: {pre_row['status']})",
            )
        _check_publish_safe_for_promotion(doc_norm, str(pre_row["classification"]))
    finally:
        ro.close()

    con = open_connection(state_dir)
    try:
        with write_tx(con) as ts:
            row = con.execute("SELECT * FROM knowledge_items WHERE item_id = ?", (item_id,)).fetchone()
            if not row:
                raise not_found_error(f"knowledge item not found: {item_id}")
            if row["status"] != "active":
                raise knowledge_error(
                    "E_IMMUTABLE_USE_SUPERSEDE",
                    f"only active knowledge items can be promoted (current status: {row['status']})",
                )

            ev_list = _load_evidence_rows(con, item_id)
            promo_id = new_id("prm")
            con.execute(
                """
                INSERT INTO knowledge_promotions(promotion_id, item_id, doc_path, heading, promoted_by, promoted_at_ms)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (promo_id, item_id, str(doc_norm), heading, actor_id, ts),
            )
            log_event(con, ts, actor_id, "knowledge", item_id, "promoted", {"doc_path": str(doc_norm)})

            ev_lines = []
            for ev in ev_list:
                parts = [ev["evidence_type"], f"outcome={ev['verification_outcome']}"]
                if ev["git_commit"]:
                    parts.append(f"commit={ev['git_commit'][:12]}")
                if ev["artifact_id"]:
                    parts.append(f"artifact={ev['artifact_id']}")
                ev_lines.append("- " + ", ".join(parts))

            snippet = "\n".join(
                [
                    f"### {row['title']} (`{row['item_id']}`)",
                    f"- **Kind**: `{row['kind']}` | **Confidence**: `{row['confidence']}` | **Classification**: `{row['classification']}`",
                    f"- **Summary**: {row['summary']}",
                    "",
                    row["body"],
                    "",
                    "**Evidence**:",
                    *(ev_lines or ["- (none)"]),
                ]
            )
            return {
                "promotion_id": promo_id,
                "item_id": item_id,
                "doc_path": str(doc_norm),
                "heading": heading,
                "markdown_snippet": snippet,
            }
    finally:
        con.close()
