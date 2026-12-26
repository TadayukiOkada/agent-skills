"""Domain constants, ID generation, transition matrices, and payload schemas."""

from __future__ import annotations

import hashlib
import secrets
import time
from typing import Any

from .errors import validation_error

TASK_STATUSES = ("open", "claimed", "blocked", "in_review", "done", "failed", "cancelled")
TERMINAL_TASK_STATUSES = frozenset({"done", "failed", "cancelled"})
LOCK_HOLDING_STATUSES = frozenset({"claimed", "blocked", "in_review"})

SCOPE_TYPES = ("path", "worktree", "branch", "host", "resource")
PATH_LIKE_SCOPES = frozenset({"path", "worktree"})

MSG_TYPES = (
    "handoff",
    "question",
    "blocker",
    "review_request",
    "review_result",
    "artifact_ref",
    "status_update",
)
MSG_STATUSES = ("pending", "acked", "resolved", "expired")

ARTIFACT_KINDS = (
    "log_excerpt",
    "diff",
    "test_report",
    "benchmark",
    "config_snapshot",
    "doc_excerpt",
    "other",
)
CLASSIFICATIONS = ("public", "confidential_agents")

KNOWLEDGE_KINDS = (
    "finding",
    "decision",
    "workaround",
    "constraint",
    "runbook_note",
    "benchmark",
    "negative_result",
)
KNOWLEDGE_STATUSES = ("draft", "active", "superseded", "disputed", "archived")
KNOWLEDGE_FRESHNESS = ("fresh", "suspect", "stale", "env_mismatch", "unverified", "unknown")
KNOWLEDGE_CONFIDENCE = ("verified", "observed", "hypothesis")
TRUST_SOURCES = ("agent_verified", "human_curated", "external_untrusted")

EVIDENCE_TYPES = (
    "git_blob",
    "file_hash",
    "command_result",
    "tool_version",
    "env_snapshot",
    "artifact",
    "external_url",
    "human_attestation",
)
VERIFICATION_OUTCOMES = ("pass", "fail", "observed", "not_run")
LINK_RELATIONS = ("supersedes", "contradicts", "supports", "depends_on")

DEFAULT_LEASE_TTL_S = 1800
MAX_LEASE_TTL_S = 14400
MIN_LEASE_TTL_S = 1

# Kind-specific default TTL in days for Drift checks (None = no automatic TTL expiry).
KIND_DEFAULT_TTL_DAYS: dict[str, int | None] = {
    "workaround": 90,
    "benchmark": 90,
    "runbook_note": 180,
    "finding": 180,
    "constraint": 180,
    "negative_result": 180,
    "decision": None,
}

# Field size limits (UTF-8 bytes) to prevent DB bloat and raw log dumping.
MAX_TITLE_BYTES = 200
MAX_SUBJECT_BYTES = 200
MAX_PURPOSE_BYTES = 500
MAX_SUMMARY_BYTES = 1000
MAX_DESC_BYTES = 4000
MAX_BODY_BYTES = 16000
MAX_PAYLOAD_BYTES = 16384
MAX_METADATA_BYTES = 4096
MAX_ARTIFACT_BYTES = 2 * 1024 * 1024  # 2 MiB

# Confidence & trust precedence for contradiction gating.
CONFIDENCE_RANK = {"hypothesis": 0, "observed": 1, "verified": 2}
TRUST_RANK = {"external_untrusted": 0, "agent_verified": 1, "human_curated": 2}

# Explicit state x actor_role transition rules for task_transition.
# Note: open -> claimed happens only via task_claim (not generic transition).
ALLOWED_TRANSITIONS: dict[tuple[str, str], frozenset[str]] = {
    ("open", "cancelled"): frozenset({"owner", "admin"}),
    ("claimed", "blocked"): frozenset({"owner", "admin"}),
    ("claimed", "in_review"): frozenset({"owner", "admin"}),
    ("claimed", "done"): frozenset({"owner", "admin"}),
    ("claimed", "failed"): frozenset({"owner", "admin"}),
    ("claimed", "cancelled"): frozenset({"owner", "admin"}),
    ("blocked", "claimed"): frozenset({"owner", "admin"}),
    ("blocked", "open"): frozenset({"owner", "admin"}),
    ("blocked", "failed"): frozenset({"owner", "admin"}),
    ("blocked", "cancelled"): frozenset({"owner", "admin"}),
    ("in_review", "done"): frozenset({"owner", "reviewer", "admin"}),
    ("in_review", "claimed"): frozenset({"owner", "reviewer", "admin"}),
    ("in_review", "open"): frozenset({"owner", "reviewer", "admin"}),
    ("in_review", "failed"): frozenset({"owner", "reviewer", "admin"}),
    ("in_review", "cancelled"): frozenset({"owner", "admin"}),
}

# Required top-level keys per structured message type (no free-form chat blobs).
MSG_REQUIRED_KEYS: dict[str, tuple[str, ...]] = {
    "handoff": ("completed", "next_steps", "open_decisions", "unverified", "changed_paths"),
    "question": ("question", "context_refs", "blocking"),
    "blocker": ("cause", "impact", "needed_action"),
    "review_request": ("repo", "base_ref", "head_ref", "focus_areas"),
    "review_result": ("verdict", "findings", "verified_items"),
    "artifact_ref": ("summary", "artifact_ids"),
    "status_update": ("state", "summary"),
}


def now_ms() -> int:
    """Return current UTC epoch time in integer milliseconds."""
    return time.time_ns() // 1_000_000


def new_id(prefix: str) -> str:
    """Generate a lexicographically time-ordered prefixed identifier."""
    ts = now_ms()
    rand = secrets.token_hex(6)
    return f"{prefix}_{ts:013x}_{rand}"


def new_lease_token() -> str:
    """Generate an opaque cryptographic fencing token."""
    return f"tok_{secrets.token_urlsafe(24)}"


def hash_token(token: str) -> str:
    """Return SHA-256 hex digest of a lease token (never store raw tokens in DB)."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def validate_msg_payload(msg_type: str, payload: Any) -> dict[str, Any]:
    """Validate structured message payload against per-type required keys."""
    if msg_type not in MSG_REQUIRED_KEYS:
        raise validation_error(f"unsupported msg_type: {msg_type!r}")
    if not isinstance(payload, dict):
        raise validation_error("message payload must be a JSON object")
    required = MSG_REQUIRED_KEYS[msg_type]
    missing = [k for k in required if k not in payload]
    if missing:
        raise validation_error(
            f"{msg_type} payload missing required key(s): {', '.join(missing)}",
            msg_type=msg_type,
            missing=missing,
        )
    if msg_type == "handoff":
        for list_key in ("completed", "next_steps", "open_decisions", "unverified", "changed_paths"):
            if not isinstance(payload[list_key], list):
                raise validation_error(f"handoff.{list_key} must be a list")
    elif msg_type == "question":
        if not isinstance(payload["question"], str) or not payload["question"].strip():
            raise validation_error("question.question must be a non-empty string")
        if not isinstance(payload["context_refs"], list):
            raise validation_error("question.context_refs must be a list")
        if not isinstance(payload["blocking"], bool):
            raise validation_error("question.blocking must be a boolean")
    elif msg_type == "blocker":
        for str_key in ("cause", "impact", "needed_action"):
            if not isinstance(payload[str_key], str) or not payload[str_key].strip():
                raise validation_error(f"blocker.{str_key} must be a non-empty string")
    elif msg_type == "review_request":
        if not isinstance(payload["focus_areas"], list) or not payload["focus_areas"]:
            raise validation_error("review_request.focus_areas must be a non-empty list")
    elif msg_type == "review_result":
        if payload["verdict"] not in ("approve", "changes_requested", "blocked", "comment"):
            raise validation_error("review_result.verdict must be approve|changes_requested|blocked|comment")
        if not isinstance(payload["findings"], list):
            raise validation_error("review_result.findings must be a list")
    elif msg_type == "artifact_ref":
        if not isinstance(payload["artifact_ids"], list) or not payload["artifact_ids"]:
            raise validation_error("artifact_ref.artifact_ids must be a non-empty list")
    elif msg_type == "status_update":
        if not isinstance(payload["summary"], str) or not payload["summary"].strip():
            raise validation_error("status_update.summary must be a non-empty string")
    return payload
