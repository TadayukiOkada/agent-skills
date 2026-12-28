"""Verify that repository files contain no host-local or sensitive literals."""

import os
from pathlib import Path
import re
import unittest


REPO_ROOT = Path(__file__).resolve().parent.parent
SKIP_DIRS = {".git", "dist", "dist-linked", "local", "__pycache__", ".venv", ".pytest_cache"}

SENSITIVE_PATTERNS = (
    ("home_path", re.compile(r"/(?:home|Users)/[A-Za-z0-9._-]+")),
    (
        "private_ip",
        re.compile(
            r"(?<![\d.])(?:192\.168\.\d{1,3}\.\d{1,3}|10\.\d{1,3}\.\d{1,3}\.\d{1,3}|"
            r"100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.\d{1,3}\.\d{1,3})(?![\d.])"
        ),
    ),
    ("github_pat", re.compile(r"\b(?:" + "ghp" + r"_|" + "github_pat" + r"_)[A-Za-z0-9_]{8,}")),
    ("google_key", re.compile(r"\b" + "AI" + r"za[0-9A-Za-z_-]{10,}")),
    ("api_key_prefix", re.compile(r"\b" + "sk" + r"-(?:proj|ant)-[A-Za-z0-9_-]{8,}")),
    ("private_key", re.compile(r"-----BEGIN [A-Z0-9 ]*" + "PRIVATE KEY-----")),
)


def iter_repo_files(root: Path):
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        rel_parts = path.relative_to(root).parts
        if any(part in SKIP_DIRS for part in rel_parts):
            continue
        yield path


def load_denylist() -> list[str]:
    env_path = os.environ.get("AGENT_SKILLS_DENYLIST_FILE")
    candidate = Path(env_path).expanduser() if env_path else (Path.home() / ".config" / "agent-skills" / "private-literals.txt")
    if not candidate.is_file():
        return []
    literals: list[str] = []
    for raw in candidate.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        literals.append(line)
    return literals


class PublicHygieneTests(unittest.TestCase):
    def test_no_sensitive_patterns_or_private_literals(self):
        denylist = load_denylist()
        findings: list[str] = []

        for path in iter_repo_files(REPO_ROOT):
            rel = path.relative_to(REPO_ROOT)
            try:
                text = path.read_text(encoding="utf-8")
            except UnicodeDecodeError:
                continue

            for lineno, line in enumerate(text.splitlines(), 1):
                for label, pattern in SENSITIVE_PATTERNS:
                    match = pattern.search(line)
                    if match:
                        findings.append(f"{rel}:{lineno}: matched {label}: {match.group(0)!r}")

                lower_line = line.lower()
                for literal in denylist:
                    if literal.lower() in lower_line:
                        findings.append(f"{rel}:{lineno}: matched denylist literal {literal!r}")

        self.assertEqual(findings, [], "\n".join(findings))


if __name__ == "__main__":
    unittest.main()
