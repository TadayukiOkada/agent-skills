"""Thin pure-stdlib JSON-RPC 2.0 MCP Stdio adapter for agent-hub.

Exposes only safe operational tools (never destructive `restore --apply` or raw
filesystem reads bypassing confidentiality checks). Delegates 100% of logic to
the exact same core service functions used by the CLI.
"""

from __future__ import annotations

import json
from pathlib import Path
import sys
from typing import Any, Callable

from . import SCHEMA_VERSION, __version__
from .coord import (
    lock_check,
    lock_list,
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
from .drift import drift_report, drift_scan
from .errors import HubError
from .knowledge import (
    knowledge_add,
    knowledge_conflict,
    knowledge_get,
    knowledge_promote,
    knowledge_resolve_conflict,
    knowledge_search,
    knowledge_supersede,
    knowledge_verify,
)
from .maintenance import hub_status

PROTOCOL_VERSION = "2024-11-05"


def _tool_specs() -> list[dict[str, Any]]:
    return [
        {
            "name": "hub_status",
            "description": "Show hub status counts and backup health.",
            "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
        },
        {
            "name": "hub_task_create",
            "description": "Create an open task in a project.",
            "inputSchema": {
                "type": "object",
                "required": ["project", "title", "actor"],
                "properties": {
                    "project": {"type": "string"},
                    "title": {"type": "string"},
                    "description": {"type": "string"},
                    "actor": {"type": "string"},
                    "priority": {"type": "integer"},
                },
            },
        },
        {
            "name": "hub_task_list",
            "description": "List tasks filtered by project, status, or owner.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "project": {"type": "string"},
                    "status": {"type": "string"},
                    "owner": {"type": "string"},
                    "limit": {"type": "integer"},
                },
            },
        },
        {
            "name": "hub_task_show",
            "description": "Show one task and its active coupled scope locks.",
            "inputSchema": {
                "type": "object",
                "required": ["task_id"],
                "properties": {"task_id": {"type": "string"}},
            },
        },
        {
            "name": "hub_task_claim",
            "description": "Atomically claim a task and acquire coupled scope locks.",
            "inputSchema": {
                "type": "object",
                "required": ["task_id", "agent", "session"],
                "properties": {
                    "task_id": {"type": "string"},
                    "agent": {"type": "string"},
                    "session": {"type": "string"},
                    "ttl_s": {"type": "integer"},
                    "scopes": {"type": "array", "items": {"type": "object"}},
                    "reclaim_expired": {"type": "boolean"},
                },
            },
        },
        {
            "name": "hub_task_renew",
            "description": "Atomically renew a task lease and all coupled locks.",
            "inputSchema": {
                "type": "object",
                "required": ["task_id", "lease_token", "agent", "session"],
                "properties": {
                    "task_id": {"type": "string"},
                    "lease_token": {"type": "string"},
                    "agent": {"type": "string"},
                    "session": {"type": "string"},
                    "ttl_s": {"type": "integer"},
                },
            },
        },
        {
            "name": "hub_task_transition",
            "description": "Transition task state (enforces fencing and role matrix). actor_role admin needs the lease token while the lease is live.",
            "inputSchema": {
                "type": "object",
                "required": ["task_id", "to_status", "actor"],
                "properties": {
                    "task_id": {"type": "string"},
                    "to_status": {"type": "string"},
                    "actor": {"type": "string"},
                    "actor_role": {"type": "string"},
                    "lease_token": {"type": "string"},
                    "session": {"type": "string"},
                    "summary": {"type": "string"},
                    "failure_reason": {"type": "string"},
                },
            },
        },
        {
            "name": "hub_task_release",
            "description": "Release a held task and its coupled locks back to open.",
            "inputSchema": {
                "type": "object",
                "required": ["task_id", "lease_token", "actor"],
                "properties": {
                    "task_id": {"type": "string"},
                    "lease_token": {"type": "string"},
                    "actor": {"type": "string"},
                    "session": {"type": "string"},
                },
            },
        },
        {
            "name": "hub_task_handoff",
            "description": "Atomically send a structured handoff message and release/transition the task.",
            "inputSchema": {
                "type": "object",
                "required": ["task_id", "lease_token", "from_agent", "to_agent", "subject", "payload"],
                "properties": {
                    "task_id": {"type": "string"},
                    "lease_token": {"type": "string"},
                    "from_agent": {"type": "string"},
                    "to_agent": {"type": "string"},
                    "subject": {"type": "string"},
                    "payload": {"type": "object"},
                    "next_status": {"type": "string"},
                    "session": {"type": "string"},
                    "idempotency_key": {"type": "string"},
                },
            },
        },
        {
            "name": "hub_lock_check",
            "description": "Check whether a path/worktree/branch/host scope is free or locked.",
            "inputSchema": {
                "type": "object",
                "required": ["scope_type", "scope_key"],
                "properties": {
                    "scope_type": {"type": "string"},
                    "scope_key": {"type": "string"},
                    "host_id": {"type": "string"},
                },
            },
        },
        {
            "name": "hub_lock_list",
            "description": "List active scope locks.",
            "inputSchema": {"type": "object", "properties": {"include_expired": {"type": "boolean"}}},
        },
        {
            "name": "hub_msg_send",
            "description": "Send a schema-validated structured inter-agent message.",
            "inputSchema": {
                "type": "object",
                "required": ["project", "msg_type", "from_agent", "to_agent", "subject", "payload"],
                "properties": {
                    "project": {"type": "string"},
                    "msg_type": {"type": "string"},
                    "from_agent": {"type": "string"},
                    "to_agent": {"type": "string"},
                    "subject": {"type": "string"},
                    "payload": {"type": "object"},
                    "task_id": {"type": "string"},
                    "idempotency_key": {"type": "string"},
                },
            },
        },
        {
            "name": "hub_msg_inbox",
            "description": "List pending, acked-unresolved, and expired-blocker messages for a recipient.",
            "inputSchema": {
                "type": "object",
                "required": ["recipient"],
                "properties": {
                    "recipient": {"type": "string"},
                    "project": {"type": "string"},
                    "unread_only": {"type": "boolean"},
                },
            },
        },
        {
            "name": "hub_msg_show",
            "description": "Fetch a single structured message by ID.",
            "inputSchema": {"type": "object", "required": ["msg_id"], "properties": {"msg_id": {"type": "string"}}},
        },
        {
            "name": "hub_msg_ack",
            "description": "Acknowledge a pending message.",
            "inputSchema": {
                "type": "object",
                "required": ["msg_id", "agent"],
                "properties": {"msg_id": {"type": "string"}, "agent": {"type": "string"}},
            },
        },
        {
            "name": "hub_msg_resolve",
            "description": "Mark a message resolved.",
            "inputSchema": {
                "type": "object",
                "required": ["msg_id", "agent"],
                "properties": {"msg_id": {"type": "string"}, "agent": {"type": "string"}},
            },
        },
        {
            "name": "hub_knowledge_search",
            "description": "Search shared knowledge (defaults to active+fresh prioritized, returns excluded counts).",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "query": {"type": "string"},
                    "project": {"type": "string"},
                    "kind": {"type": "string"},
                    "tag": {"type": "string"},
                    "include_stale": {"type": "boolean"},
                    "include_history": {"type": "boolean"},
                    "limit": {"type": "integer"},
                },
            },
        },
        {
            "name": "hub_knowledge_get",
            "description": "Get a knowledge item with evidence and optional supersede chain.",
            "inputSchema": {
                "type": "object",
                "required": ["item_id"],
                "properties": {"item_id": {"type": "string"}, "with_chain": {"type": "boolean"}},
            },
        },
        {
            "name": "hub_knowledge_add",
            "description": "Add a knowledge item with Hub-verified evidence.",
            "inputSchema": {
                "type": "object",
                "required": ["project", "kind", "title", "summary", "body", "actor"],
                "properties": {
                    "project": {"type": "string"},
                    "kind": {"type": "string"},
                    "title": {"type": "string"},
                    "summary": {"type": "string"},
                    "body": {"type": "string"},
                    "actor": {"type": "string"},
                    "tags": {"type": "array", "items": {"type": "string"}},
                    "scope_paths": {"type": "array", "items": {"type": "string"}},
                    "canonical_ref": {"type": "string"},
                    "canonical_heading": {"type": "string"},
                    "classification": {"type": "string"},
                    "status": {"type": "string"},
                    "confidence": {"type": "string"},
                    "trust_source": {"type": "string"},
                    "evidence": {"type": "array", "items": {"type": "object"}},
                    "review_after_days": {"type": "integer"},
                },
            },
        },
        {
            "name": "hub_knowledge_verify",
            "description": "Re-verify an existing knowledge item with fresh Hub-verified evidence.",
            "inputSchema": {
                "type": "object",
                "required": ["item_id", "actor", "evidence"],
                "properties": {
                    "item_id": {"type": "string"},
                    "actor": {"type": "string"},
                    "evidence": {"type": "array", "items": {"type": "object"}},
                    "confidence": {"type": "string"},
                },
            },
        },
        {
            "name": "hub_knowledge_supersede",
            "description": "Replace an active/disputed knowledge item with a new item (preserves history).",
            "inputSchema": {
                "type": "object",
                "required": ["old_item_id", "title", "summary", "body", "reason", "actor"],
                "properties": {
                    "old_item_id": {"type": "string"},
                    "title": {"type": "string"},
                    "summary": {"type": "string"},
                    "body": {"type": "string"},
                    "reason": {"type": "string"},
                    "actor": {"type": "string"},
                    "confidence": {"type": "string"},
                    "evidence": {"type": "array", "items": {"type": "object"}},
                },
            },
        },
        {
            "name": "hub_knowledge_conflict",
            "description": "Record a contradiction between two knowledge items.",
            "inputSchema": {
                "type": "object",
                "required": ["challenger_id", "target_id", "reason", "actor"],
                "properties": {
                    "challenger_id": {"type": "string"},
                    "target_id": {"type": "string"},
                    "reason": {"type": "string"},
                    "actor": {"type": "string"},
                },
            },
        },
        {
            "name": "hub_knowledge_resolve_conflict",
            "description": "Resolve an open contradiction link.",
            "inputSchema": {
                "type": "object",
                "required": ["link_id", "resolution", "actor"],
                "properties": {
                    "link_id": {"type": "string"},
                    "resolution": {"type": "string"},
                    "actor": {"type": "string"},
                },
            },
        },
        {
            "name": "hub_knowledge_promote",
            "description": "Generate a Markdown promotion snippet for an active knowledge item (does not edit files).",
            "inputSchema": {
                "type": "object",
                "required": ["item_id", "to_doc", "actor"],
                "properties": {
                    "item_id": {"type": "string"},
                    "to_doc": {"type": "string"},
                    "actor": {"type": "string"},
                    "heading": {"type": "string"},
                },
            },
        },
        {
            "name": "hub_drift_scan",
            "description": "Run read-only drift scan over active knowledge items (dry-run unless apply=true).",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "project": {"type": "string"},
                    "item_id": {"type": "string"},
                    "current_env": {"type": "object"},
                    "apply": {"type": "boolean"},
                },
            },
        },
        {
            "name": "hub_drift_report",
            "description": "Show knowledge items flagged by drift or contradiction checks.",
            "inputSchema": {
                "type": "object",
                "properties": {"project": {"type": "string"}, "limit": {"type": "integer"}},
            },
        },
    ]


def _dispatch_tool(state_dir: Path, name: str, args: dict[str, Any]) -> dict[str, Any]:
    handlers: dict[str, Callable[..., Any]] = {
        "hub_status": lambda **kw: hub_status(state_dir),
        "hub_task_create": lambda **kw: task_create(state_dir, **kw),
        "hub_task_list": lambda **kw: task_list(state_dir, **kw),
        "hub_task_show": lambda **kw: task_show(state_dir, **kw),
        "hub_task_renew": lambda **kw: task_renew(state_dir, **kw),
        "hub_task_transition": lambda **kw: task_transition(state_dir, **kw),
        "hub_task_release": lambda **kw: task_release(state_dir, **kw),
        "hub_task_handoff": lambda **kw: task_handoff(state_dir, **kw),
        "hub_lock_check": lambda **kw: lock_check(state_dir, **kw),
        "hub_lock_list": lambda **kw: lock_list(state_dir, **kw),
        "hub_msg_send": lambda **kw: msg_send(state_dir, **kw),
        "hub_msg_inbox": lambda **kw: msg_inbox(state_dir, **kw),
        "hub_msg_show": lambda **kw: msg_show(state_dir, **kw),
        "hub_msg_ack": lambda **kw: msg_ack(state_dir, **kw),
        "hub_msg_resolve": lambda **kw: msg_resolve(state_dir, **kw),
        "hub_knowledge_search": lambda **kw: knowledge_search(state_dir, **kw),
        "hub_knowledge_get": lambda **kw: knowledge_get(state_dir, **kw),
        "hub_knowledge_add": lambda **kw: knowledge_add(state_dir, **kw),
        "hub_knowledge_verify": lambda **kw: knowledge_verify(state_dir, **kw),
        "hub_knowledge_supersede": lambda **kw: knowledge_supersede(state_dir, **kw),
        "hub_knowledge_conflict": lambda **kw: knowledge_conflict(state_dir, **kw),
        "hub_knowledge_resolve_conflict": lambda **kw: knowledge_resolve_conflict(state_dir, **kw),
        "hub_knowledge_promote": lambda **kw: knowledge_promote(state_dir, **kw),
        "hub_drift_scan": lambda **kw: drift_scan(state_dir, **kw),
        "hub_drift_report": lambda **kw: drift_report(state_dir, **kw),
    }
    if name == "hub_task_claim":
        data, warnings = task_claim(state_dir, **args)
        return {"ok": True, "code": "OK", "data": data, "warnings": warnings}
    if name not in handlers:
        raise HubError("E_NOT_FOUND", f"unknown MCP tool: {name}")
    data = handlers[name](**args)
    return {"ok": True, "code": "OK", "data": data, "warnings": []}


def handle_jsonrpc_message(state_dir: Path, req: dict[str, Any]) -> dict[str, Any] | None:
    """Process a single JSON-RPC 2.0 request and return response (or None for notifications)."""
    req_id = req.get("id")
    method = req.get("method")
    params = req.get("params") or {}

    if method == "notifications/initialized" or (req_id is None and str(method).startswith("notifications/")):
        return None
    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "agent-hub", "version": __version__, "schemaVersion": SCHEMA_VERSION},
            },
        }
    if method == "ping":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": _tool_specs()}}
    if method == "tools/call":
        tname = params.get("name", "")
        targs = params.get("arguments") or {}
        try:
            payload = _dispatch_tool(state_dir, str(tname), dict(targs))
            is_error = False
        except HubError as exc:
            payload = {"ok": False, **exc.to_dict()}
            is_error = True
        except TypeError as exc:
            payload = {"ok": False, "code": "E_VALIDATION", "error": f"invalid arguments: {exc}", "data": {}}
            is_error = True
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False, indent=2)}],
                "isError": is_error,
            },
        }
    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {"code": -32601, "message": f"Method not found: {method}"},
    }


def run_stdio_server(state_dir: Path) -> None:
    """Serve newline-delimited JSON-RPC 2.0 MCP requests over stdin/stdout."""
    for line in sys.stdin:
        text = line.strip()
        if not text:
            continue
        try:
            req = json.loads(text)
        except json.JSONDecodeError as exc:
            resp = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": f"Parse error: {exc}"}}
        else:
            resp = handle_jsonrpc_message(state_dir, req)
        if resp is not None:
            sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
            sys.stdout.flush()
