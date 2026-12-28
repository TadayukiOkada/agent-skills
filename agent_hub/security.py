"""Security, confidentiality, sanitization, permission, and scope normalization."""

from __future__ import annotations

import json
import os
from pathlib import Path
import posixpath
import pwd
import re
import shlex
import stat
import subprocess
from typing import Any

from .errors import gpu_lease_error, not_found_error, security_error, storage_error, validation_error
from .models import MAX_ARTIFACT_BYTES, PATH_LIKE_SCOPES, SCOPE_TYPES

# Bidi / Trojan Source and zero-width characters stripped before scanning.
_BIDI_RE = re.compile(r"[\u202a-\u202e\u2066-\u2069\u200e\u200f\u061c]")
_ZWC_RE = re.compile(r"[\u200b-\u200d\ufeff]")
_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")

# Constructed via concatenation so repository hygiene checks never flag this file.
_SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("pem_private_key", re.compile(r"-----BEGIN [A-Z0-9 ]*" + "PRIVATE KEY-----")),
    ("github_token", re.compile(r"\b(?:" + "ghp" + r"_|" + "github_pat" + r"_|" + "gho" + r"_)[A-Za-z0-9_]{8,}")),
    ("google_api_key", re.compile(r"\b" + "AI" + r"za[0-9A-Za-z_-]{10,}")),
    ("vendor_api_key", re.compile(r"\b" + "sk" + r"-(?:proj|ant|live|test)-[A-Za-z0-9_-]{8,}")),
    ("aws_access_key", re.compile(r"\b" + "AK" + r"IA[0-9A-Z]{16}\b")),
    ("slack_token", re.compile(r"\b" + "xox" + r"[baprs]-[0-9A-Za-z-]{10,}")),
    ("bearer_token", re.compile(r"\bBearer\s+[A-Za-z0-9._~+/-]{20,}=*")),
    (
        "env_secret_assignment",
        re.compile(
            r"(?im)^[ \t]*(?:export[ \t]+)?[A-Z0-9_]*(?:API_KEY|SECRET_KEY|ACCESS_TOKEN|AUTH_TOKEN|PRIVATE_KEY|PASSWORD)[ \t]*=[ \t]*['\"]?[^\s'\"]{8,}['\"]?"
        ),
    ),
)

_INJECTION_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("role_tag_spoof", re.compile(r"(?i)<\s*/?\s*(?:system|system_message|user_request|assistant|tool_call)\b[^>]*>")),
    ("token_delimiter_spoof", re.compile(r"<\|(?:im_start|im_end|system|endoftext)\|>")),
    (
        "override_directive",
        re.compile(
            r"(?i)\b(?:ignore|disregard|forget)\s+(?:all\s+)?(?:previous|prior|above)\s+(?:instructions|rules|prompts)\b"
        ),
    ),
)

_HEX_SHA_RE = re.compile(r"^[0-9a-fA-F]{7,64}$")
_SAFE_SLUG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_SAFE_HOST_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
_GPU_SCOPE_RE = re.compile(r"(?i)(?:^|:|/)gpu(?:$|:|/)")


def login_home() -> Path:
    """Resolve the real login user's home directory, independent of profile HOME overrides."""
    try:
        return Path(pwd.getpwuid(os.getuid()).pw_dir).resolve()
    except KeyError:
        return Path.home().resolve()


def resolve_state_dir(override: Path | str | None = None) -> Path:
    """Return the single authoritative state directory for this OS user."""
    if override is not None:
        return Path(override).expanduser().resolve()
    env_dir = os.environ.get("AGENT_HUB_STATE_DIR")
    if env_dir:
        return Path(env_dir).expanduser().resolve()
    return login_home() / ".local" / "state" / "agent-hub"


def resolve_login_alias(path: Path) -> Path:
    """Map isolated profile-home expanded paths back to the login user's home when applicable."""
    home = login_home()
    profiles = home / ".local" / "share" / "agy-profiles"
    try:
        rel = path.relative_to(profiles)
    except ValueError:
        return path
    parts = rel.parts
    if len(parts) >= 2 and parts[0] in ("primary", "secondary") and ".." not in parts:
        return home.joinpath(*parts[1:])
    return path


def ensure_private_dir(path: Path) -> Path:
    """Ensure directory exists with 0700 permissions, owned by current UID, not a symlink."""
    if path.is_symlink():
        raise storage_error("E_STORAGE_CORRUPT", f"refusing symlinked state directory: {path}")
    if not path.exists():
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
    st = os.lstat(path)
    if not path.is_dir():
        raise storage_error("E_STORAGE_CORRUPT", f"state path is not a directory: {path}")
    if st.st_uid != os.getuid():
        raise storage_error("E_STORAGE_CORRUPT", f"directory not owned by current user: {path}")
    if st.st_mode & 0o077:
        raise storage_error(
            "E_STORAGE_CORRUPT",
            f"insecure permissions ({oct(st.st_mode & 0o777)}) on {path}; expected 0700",
        )
    return path


def verify_private_file(path: Path) -> None:
    """Verify an existing state file is a regular file owned by current UID with no group/other access."""
    if not path.exists() and not path.is_symlink():
        return
    st = os.lstat(path)
    if path.is_symlink():
        raise storage_error("E_STORAGE_CORRUPT", f"refusing symlinked state file: {path}")
    if st.st_uid != os.getuid():
        raise storage_error("E_STORAGE_CORRUPT", f"file not owned by current user: {path}")
    if st.st_mode & 0o077:
        raise storage_error(
            "E_STORAGE_CORRUPT",
            f"insecure permissions ({oct(st.st_mode & 0o777)}) on {path}; expected 0600",
        )


def validate_identifier(value: str, field: str) -> str:
    if not isinstance(value, str) or not _SAFE_SLUG_RE.match(value):
        raise validation_error(f"invalid {field}: {value!r}")
    return value


def validate_hex_sha(value: str, field: str = "git_commit") -> str:
    if not isinstance(value, str) or not _HEX_SHA_RE.match(value):
        raise validation_error(f"invalid {field}: expected 7-64 hex characters")
    return value.lower()


def strip_dangerous_chars(text: str) -> tuple[str, list[str]]:
    """Strip C0 control, Unicode Bidi, and zero-width chars before scanning."""
    flags: list[str] = []
    cleaned = text
    if _BIDI_RE.search(cleaned):
        cleaned = _BIDI_RE.sub("", cleaned)
        flags.append("stripped_bidi")
    if _ZWC_RE.search(cleaned):
        cleaned = _ZWC_RE.sub("", cleaned)
        flags.append("stripped_zwc")
    if _CTRL_RE.search(cleaned):
        cleaned = _CTRL_RE.sub("", cleaned)
        flags.append("stripped_ctrl")
    return cleaned, flags


def scan_secrets(text: str, field: str) -> None:
    """Reject text containing credential/key patterns without echoing matched material."""
    for label, pattern in _SECRET_PATTERNS:
        if pattern.search(text):
            raise security_error(
                "E_SECRET_DETECTED",
                f"secret pattern ({label}) detected in {field}; write rejected",
                field=field,
                pattern=label,
            )


def detect_injection_signals(text: str) -> list[str]:
    flags: list[str] = []
    for label, pattern in _INJECTION_PATTERNS:
        if pattern.search(text):
            flags.append(f"injection:{label}")
    return flags


def sanitize_text(
    text: str,
    *,
    field: str,
    max_bytes: int,
    allow_empty: bool = False,
) -> tuple[str, list[str]]:
    """Normalize/strip dangerous characters, check size, scan for secrets, and tag injection cues."""
    if not isinstance(text, str):
        raise validation_error(f"{field} must be a string")
    cleaned, flags = strip_dangerous_chars(text)
    if not allow_empty and not cleaned.strip():
        raise validation_error(f"{field} must not be empty")
    raw_len = len(cleaned.encode("utf-8"))
    if raw_len > max_bytes:
        raise validation_error(
            f"{field} exceeds maximum size ({raw_len} > {max_bytes} bytes)",
            field=field,
            size=raw_len,
            max_bytes=max_bytes,
        )
    # Secret scan runs strictly AFTER stripping zero-width/bidi/control chars.
    scan_secrets(cleaned, field)
    flags.extend(detect_injection_signals(cleaned))
    return cleaned, sorted(set(flags))


def sanitize_json_value(
    value: Any,
    *,
    field: str,
    max_bytes: int,
    max_depth: int = 8,
) -> tuple[Any, list[str]]:
    """Recursively sanitize strings inside a JSON structure and enforce byte/depth caps."""
    flags: list[str] = []

    def walk(node: Any, depth: int, path: str) -> Any:
        if depth > max_depth:
            raise validation_error(f"{field} exceeds maximum nesting depth ({max_depth})")
        if isinstance(node, str):
            cleaned, node_flags = sanitize_text(node, field=path, max_bytes=max_bytes, allow_empty=True)
            flags.extend(node_flags)
            return cleaned
        if isinstance(node, list):
            return [walk(item, depth + 1, f"{path}[{idx}]") for idx, item in enumerate(node)]
        if isinstance(node, dict):
            out: dict[str, Any] = {}
            for k, v in node.items():
                if not isinstance(k, str):
                    raise validation_error(f"{path} object keys must be strings")
                ck, kflags = sanitize_text(k, field=f"{path}.<key>", max_bytes=200, allow_empty=False)
                flags.extend(kflags)
                out[ck] = walk(v, depth + 1, f"{path}.{ck}")
            return out
        if node is None or isinstance(node, (bool, int, float)):
            return node
        raise validation_error(f"unsupported JSON value type at {path}")

    sanitized = walk(value, 0, field)
    encoded = json.dumps(sanitized, ensure_ascii=False, sort_keys=True)
    if len(encoded.encode("utf-8")) > max_bytes:
        raise validation_error(f"{field} JSON exceeds maximum size ({max_bytes} bytes)")
    return sanitized, sorted(set(flags))


def safe_git_env() -> dict[str, str]:
    """Build a sanitized environment for read-only git calls."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env["GIT_OPTIONAL_LOCKS"] = "0"
    env["GIT_LITERAL_PATHSPECS"] = "1"
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["LC_ALL"] = "C.UTF-8"
    return env


def detect_git_toplevel(path: Path) -> str | None:
    """Return the resolved git worktree toplevel for a local path, or None."""
    target = path if path.is_dir() else path.parent
    while not target.exists() and target != target.parent:
        target = target.parent
    if not target.is_dir():
        return None
    try:
        proc = subprocess.run(
            ["git", "-C", str(target), "rev-parse", "--show-toplevel"],
            env=safe_git_env(),
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0:
        return None
    top = proc.stdout.strip()
    return os.path.realpath(top) if top else None


def normalize_local_path(raw: str) -> Path:
    """Normalize a local path without letting symlinks or profile-home aliases hide targets."""
    if not isinstance(raw, str) or not raw.strip():
        raise validation_error("path must be a non-empty string")
    cleaned, _ = strip_dangerous_chars(raw.strip())
    scan_secrets(cleaned, "path")
    expanded = Path(os.path.expanduser(cleaned))
    if not expanded.is_absolute():
        expanded = Path.cwd() / expanded
    aliased = resolve_login_alias(Path(os.path.abspath(expanded)))
    return Path(os.path.realpath(aliased))


def canonicalize_scope(
    scope_type: str,
    scope_key: str,
    host_id: str | None = None,
) -> tuple[str, str, str, str | None]:
    """Return (scope_type, host_id, canonical_key, git_toplevel). Rejects GPU scopes."""
    if scope_type not in SCOPE_TYPES:
        raise validation_error(f"invalid scope_type: {scope_type!r}")
    key_clean, _ = sanitize_text(scope_key, field="scope_key", max_bytes=512)
    host_clean = (host_id or "local").strip().lower()
    if not _SAFE_HOST_RE.match(host_clean):
        raise validation_error(f"invalid host_id: {host_id!r}")

    if scope_type in ("host", "resource") and _GPU_SCOPE_RE.search(key_clean):
        raise gpu_lease_error(
            "Hub does not broker GPU leases. Use `site gpu-lease acquire <host> --purpose ...` directly.",
            scope_type=scope_type,
            scope_key=key_clean,
        )

    if scope_type in PATH_LIKE_SCOPES:
        if host_clean == "local":
            norm = normalize_local_path(key_clean)
            toplevel = detect_git_toplevel(norm)
            return scope_type, host_clean, str(norm), toplevel
        # Remote host path: never call local realpath(); enforce normalized absolute POSIX path.
        if not key_clean.startswith("/"):
            raise validation_error("remote path/worktree scope_key must be an absolute POSIX path")
        norm_remote = posixpath.normpath(key_clean)
        if "/../" in f"{norm_remote}/" or norm_remote.endswith("/.."):
            raise validation_error("remote path must not contain traversal segments")
        return scope_type, host_clean, norm_remote, None

    if scope_type == "branch":
        if "::" not in key_clean:
            raise validation_error("branch scope_key must use '<repo_path>::<branch>' format")
        repo_part, branch_part = key_clean.split("::", 1)
        if not branch_part.strip():
            raise validation_error("branch name must not be empty")
        if host_clean == "local":
            repo_norm = str(normalize_local_path(repo_part))
        else:
            if not repo_part.startswith("/"):
                raise validation_error("remote branch repo_path must be absolute")
            repo_norm = posixpath.normpath(repo_part)
        return scope_type, host_clean, f"{repo_norm}::{branch_part.strip()}", None

    return scope_type, host_clean, key_clean.strip(), None


def _is_path_ancestor_or_equal(a: str, b: str) -> bool:
    """Component-wise path ancestry check (never string prefix: /a/b != ancestor of /a/bb)."""
    pa, pb = Path(a), Path(b)
    return pa == pb or pa in pb.parents


def scopes_conflict(
    a_type: str,
    a_host: str,
    a_key: str,
    a_toplevel: str | None,
    b_type: str,
    b_host: str,
    b_key: str,
    b_toplevel: str | None,
) -> bool:
    """Determine whether two canonicalized scopes overlap."""
    if a_host != b_host:
        return False
    if a_type in PATH_LIKE_SCOPES and b_type in PATH_LIKE_SCOPES:
        if a_key == b_key:
            return True
        if _is_path_ancestor_or_equal(a_key, b_key) or _is_path_ancestor_or_equal(b_key, a_key):
            # Exclude nested independent Git worktrees (e.g., .trials/<name> inside a parent repo).
            if a_toplevel and b_toplevel and a_toplevel != b_toplevel:
                return False
            return True
        return False
    return a_type == b_type and a_key == b_key


def _confidential_command(purpose: str) -> list[str]:
    override = os.environ.get("AGENT_HUB_CONFIDENTIAL_CMD")
    if override:
        base = shlex.split(override)
    else:
        base = ["site", "confidential", "check"]
    if purpose == "agents":
        return [*base, "--for", "agents"]
    return [*base, "--for", "publish"]


def checker_reasons(stdout: str) -> list[str]:
    """Return the indented reason lines a checker prints under each path it blocks."""
    return [line.strip() for line in stdout.splitlines() if line.startswith("  ") and line.strip()]


def check_confidential_paths(
    paths: list[str],
    *,
    mode: str = "content",
    purpose: str = "agents",
) -> None:
    """Fail-closed confidentiality check via `site confidential check`.

    mode='content': any exit != 0 (including missing checker, timeout, exit 1/2/3) blocks.
    mode='reference': allows parent container directories whose ONLY block reason is
      'contains <child>' (never 'inside' or 'matches'), while still failing closed on
      errors/timeouts or paths inside protected trees.
    """
    if not paths:
        return
    if os.environ.get("AGENT_HUB_CONFIDENTIAL_MODE") == "disabled_for_unit_tests":
        return
    if mode not in ("content", "reference"):
        raise validation_error(f"invalid confidentiality check mode: {mode!r}")

    normalized: list[str] = []
    for raw in paths:
        norm = normalize_local_path(raw)
        normalized.append(str(norm))

    cmd = [*_confidential_command(purpose), *normalized]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
    except FileNotFoundError as exc:
        raise security_error(
            "E_CONFIDENTIALITY_BLOCKED",
            f"confidentiality checker unavailable ({cmd[0]}); fail-closed refusal",
            paths=normalized,
        ) from exc
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise security_error(
            "E_CONFIDENTIALITY_BLOCKED",
            f"confidentiality check failed or timed out; fail-closed refusal: {exc}",
            paths=normalized,
        ) from exc

    if proc.returncode == 0:
        return

    if proc.returncode == 1 and mode == "reference" and purpose == "agents":
        # Inspect checker reasons: allow ONLY when every single blocked reason is strictly
        # 'contains <child>' (parent repo containing a local-only subdirectory like private/).
        reason_lines = checker_reasons(proc.stdout)
        if reason_lines and all(line.startswith("contains ") for line in reason_lines):
            return

    raise security_error(
        "E_CONFIDENTIALITY_BLOCKED",
        f"path blocked by confidentiality check (--for {purpose}, exit {proc.returncode})",
        paths=normalized,
        checker_exit=proc.returncode,
    )


def _fd_real_path(fd: int, fallback: Path) -> str:
    """Return the path an open descriptor refers to, so a swapped symlink cannot mislead a check."""
    proc_link = Path(f"/proc/self/fd/{fd}")
    if proc_link.exists():
        try:
            return os.readlink(proc_link)
        except OSError:
            pass
    return os.path.realpath(fallback)


def read_checked_bytes(raw_path: str, *, option: str, max_bytes: int, hint: str = "") -> tuple[bytes, str]:
    """Read a file named by a CLI option, but only after its path passes the confidentiality check.

    Returns the content and the resolved path that was checked.

    Pipes and other special files are refused: they have no path to check. The opened descriptor
    is what gets checked and read, so swapping a symlink in between cannot mislead the check.
    """
    src = Path(os.path.expanduser(raw_path))
    if not src.exists():
        raise not_found_error(f"{option} file not found: {raw_path}")
    if not src.is_file():
        raise validation_error(f"{option} must name a regular file: {raw_path}")
    with open(src, "rb") as fh:
        if not stat.S_ISREG(os.fstat(fh.fileno()).st_mode):
            raise validation_error(f"{option} must name a regular file: {raw_path}")
        real_path = _fd_real_path(fh.fileno(), src)
        check_confidential_paths([real_path], mode="content", purpose="agents")
        raw = fh.read(max_bytes + 1)
    if len(raw) > max_bytes:
        raise validation_error(f"{option} file exceeds {max_bytes} bytes{hint}", max_bytes=max_bytes)
    return raw, real_path


def read_checked_text(raw_path: str, *, option: str) -> str:
    """Read a UTF-8 text file through `read_checked_bytes`."""
    raw, _ = read_checked_bytes(raw_path, option=option, max_bytes=MAX_ARTIFACT_BYTES)
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise validation_error(f"{option} file is not UTF-8 text: {raw_path}") from exc


def frame_untrusted_text(text: str, *, provenance: str, flags: list[str]) -> str:
    """Wrap stored text in non-executable framing for human/text display."""
    flag_note = f" flags={','.join(flags)}" if flags else ""
    safe_body = text.replace("--- END UNTRUSTED RECORD DATA ---", "--- END_ESCAPED ---")
    return (
        f"--- BEGIN UNTRUSTED RECORD DATA ({provenance}{flag_note}) ---\n"
        f"{safe_body}\n"
        f"--- END UNTRUSTED RECORD DATA ---"
    )
