"""Read explicitly registered local sources. No network, repository discovery or config writes."""

from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import stat

from install_common import describe

NAME_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
SUPPORTED_AGENTS = ("claude", "codex", "agy", "pi")
STATE = Path(".local/state/agent-skills/sources")
REGISTRY = Path(".config/agent-skills/sources.json")


@dataclass(frozen=True)
class Source:
    id: str
    root: Path
    agents: tuple[str, ...]
    targets: dict[str, tuple[str, ...]]
    mode: str

    def owner(self) -> dict:
        return {"id": self.id, "root_sha256": hashlib.sha256(os.fsencode(self.root)).hexdigest()}


def unique_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate key in sources.json")
        result[key] = value
    return result


def agent_list(values, label: str, allowed=SUPPORTED_AGENTS) -> tuple[str, ...]:
    if (not isinstance(values, list) or not values or any(a not in allowed for a in values)
            or len(set(values)) != len(values)):
        raise ValueError(f"sources.json {label}: expected a non-empty list of distinct allowed agents")
    return tuple(values)


def overlaps(a: Path, b: Path) -> bool:
    return a.is_relative_to(b) or b.is_relative_to(a)


def read_sources(home: Path, repo: Path, destinations: list[Path]) -> list[Source]:
    path = home / REGISTRY
    if not os.path.lexists(path):
        return []
    if not path.is_file() or path.resolve().is_relative_to(repo):
        raise ValueError("sources.json must be a local file outside the checkout")
    try:
        data = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=unique_keys)
    except json.JSONDecodeError as error:
        raise ValueError(f"{path}: invalid JSON at line {error.lineno}, column {error.colno}") from None
    except UnicodeDecodeError:
        raise ValueError(f"{path}: expected UTF-8") from None
    if (not isinstance(data, dict) or set(data) != {"version", "sources"}
            or type(data["version"]) is not int or data["version"] != 1 or not isinstance(data["sources"], list)):
        raise ValueError("expected sources.json version 1 with a sources array")
    sources = []
    reserved = [p.resolve() for p in destinations]
    for entry in data["sources"]:
        if (not isinstance(entry, dict) or not {"id", "root", "agents"} <= entry.keys()
                or entry.keys() - {"id", "root", "agents", "targets", "mode"}):
            raise ValueError("invalid source fields in sources.json")
        key, raw = entry["id"], entry["root"]
        if (not isinstance(key, str) or not NAME_RE.fullmatch(key) or key == "builtin"
                or any(s.id == key for s in sources)):
            raise ValueError("invalid, duplicate or reserved source ID")
        if not isinstance(raw, str) or not raw.startswith(("/", "~/")) or "\x00" in raw:
            raise ValueError(f"{key}: use an absolute path or ~/ for root")
        root = (home / raw[2:] if raw.startswith("~/") else Path(raw)).resolve()
        if any(overlaps(root, p) for p in (repo, *reserved, *(s.root for s in sources))):
            raise ValueError(f"{key}: source overlaps the checkout, another source or an installation directory")
        if not (root / "skills").is_dir():
            raise ValueError(f"{key}: missing skills directory")
        agents = agent_list(entry["agents"], f"{key} agents")
        targets = entry.get("targets", {})
        mode = entry.get("mode", "copy")
        if (mode not in ("copy", "symlink") or not isinstance(targets, dict)
                or any(not NAME_RE.fullmatch(name) for name in targets)):
            raise ValueError(f"{key}: invalid mode or targets")
        limits = {k: agent_list(v, f"{key}/{k} targets", agents) for k, v in targets.items()}
        sources.append(Source(key, root, agents, limits, mode))
    if sources and any(overlaps(repo, p) for p in reserved):
        raise ValueError("installation directory overlaps the checkout")
    return sources


def check_tree(source: Source) -> tuple:
    """Check every entry, including hidden and ignored ones, before a renderer can follow a link."""
    def visit(path: Path) -> None:
        info = path.lstat()
        if stat.S_ISDIR(info.st_mode):
            for child in path.iterdir():
                visit(child)
        elif not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            entry = path.relative_to(skills).parts
            label = f"{source.id}/{entry[0]}" if entry else source.id
            raise ValueError(f"{label}: links and special files are not allowed under skills/")

    skills = source.root / "skills"
    visit(skills)
    return describe(skills, caches=True)
