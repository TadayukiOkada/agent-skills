#!/usr/bin/env python3
"""Build, validate, and install multi-agent skill bundles and host-wide rules files."""

import argparse
from collections import Counter
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import py_compile
import re
import shutil
import sys
import tempfile
import time
from typing import Callable


SUPPORTED_AGENTS = ("claude", "codex", "agy", "pi")
AGENT_INSTALL_REL = {
    "claude": Path(".claude/skills"),
    "codex": Path(".codex/skills"),
    "agy": Path(".gemini/config/skills"),
    "pi": Path(".pi/agent/skills"),
}
AGENT_TILDE_PREFIX = {
    "claude": "~/.claude/skills",
    "codex": "~/.codex/skills",
    "agy": "~/.gemini/config/skills",
    "pi": "~/.pi/agent/skills",
}
NAME_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
PLACEHOLDER_RE = re.compile(r"\{\{[A-Z0-9_]+\}\}")
MARKDOWN_LINK_RE = re.compile(r"\[[^\]]+\]\(([^)]+)\)")
MANAGED_MARKER = ".managed-by-agent-skills"
IGNORED_NAMES = {"__pycache__", ".DS_Store"}


@dataclass(frozen=True)
class SkillSpec:
    name: str
    kind: str
    targets: tuple[str, ...]
    host_overlay: str | None
    source_dir: Path


def repo_root_default() -> Path:
    return Path(__file__).resolve().parent.parent


def parse_csv_arg(value: str | None, valid: tuple[str, ...] | None = None) -> list[str] | None:
    if value is None:
        return None
    items = [item.strip() for item in value.split(",") if item.strip()]
    if not items:
        raise ValueError("empty filter list")
    if valid is not None:
        unknown = [item for item in items if item not in valid]
        if unknown:
            raise ValueError(f"unsupported value(s): {', '.join(unknown)} (choose from {', '.join(valid)})")
    return list(dict.fromkeys(items))


def discover_skills(repo_root: Path) -> list[SkillSpec]:
    skills_dir = repo_root / "skills"
    if not skills_dir.is_dir():
        return []
    specs: list[SkillSpec] = []
    for entry in sorted(skills_dir.iterdir(), key=lambda p: p.name):
        if not entry.is_dir():
            continue
        manifest_path = entry / "skill.json"
        if not manifest_path.is_file():
            raise ValueError(f"missing skill.json in {entry}")
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
        name = data.get("name")
        kind = data.get("kind")
        targets = data.get("targets")
        host_overlay = data.get("host_overlay")

        if not isinstance(name, str) or name != entry.name or not NAME_RE.match(name):
            raise ValueError(f"invalid skill name in {manifest_path}: {name!r}")
        if kind not in ("shared", "per-agent"):
            raise ValueError(f"invalid skill kind in {manifest_path}: {kind!r}")
        if (
            not isinstance(targets, list)
            or not targets
            or any(t not in SUPPORTED_AGENTS for t in targets)
            or len(set(targets)) != len(targets)
        ):
            raise ValueError(f"invalid targets in {manifest_path}: {targets!r}")
        if host_overlay is not None:
            if not isinstance(host_overlay, str) or not host_overlay or "/" in host_overlay or ".." in host_overlay:
                raise ValueError(f"invalid host_overlay in {manifest_path}: {host_overlay!r}")

        specs.append(
            SkillSpec(
                name=name,
                kind=kind,
                targets=tuple(targets),
                host_overlay=host_overlay,
                source_dir=entry,
            )
        )
    return specs


def select_skills(specs: list[SkillSpec], names: list[str] | None) -> list[SkillSpec]:
    """Return the named skills, or all of them if no names are given."""
    if names is None:
        return specs
    missing = [n for n in names if n not in {s.name for s in specs}]
    if missing:
        raise ValueError(f"unknown skill(s): {', '.join(missing)} (choose from {', '.join(s.name for s in specs)})")
    return [s for s in specs if s.name in names]


def copy_tree_filtered(src: Path, dst: Path, exclude_names: set[str]) -> None:
    dst.mkdir(parents=True, exist_ok=True)
    for item in sorted(src.iterdir(), key=lambda p: p.name):
        if item.name in IGNORED_NAMES or item.name in exclude_names or item.name.endswith(".pyc"):
            continue
        target = dst / item.name
        if item.is_dir():
            copy_tree_filtered(item, target, set())
        elif item.is_file():
            shutil.copy2(item, target)


def render_templates(text: str, mapping: dict[str, str]) -> str:
    rendered = text
    for key, value in mapping.items():
        rendered = rendered.replace(f"{{{{{key}}}}}", value)
    return rendered


def build_skills(
    repo_root: Path,
    dist_dir: Path,
    skill_filter: list[str] | None = None,
    agent_filter: list[str] | None = None,
) -> list[Path]:
    specs = select_skills(discover_skills(repo_root), skill_filter)
    agents_allowed = set(agent_filter) if agent_filter is not None else set(SUPPORTED_AGENTS)
    built_dirs: list[Path] = []

    for spec in specs:
        for agent in spec.targets:
            if agent not in agents_allowed:
                continue
            out_dir = dist_dir / agent / spec.name
            if out_dir.exists() or out_dir.is_symlink():
                shutil.rmtree(out_dir)

            if spec.kind == "shared":
                if not (spec.source_dir / "SKILL.md").is_file():
                    raise ValueError(f"shared skill {spec.name} missing SKILL.md")
                copy_tree_filtered(spec.source_dir, out_dir, {"skill.json"})
            else:
                common_dir = spec.source_dir / "common"
                common_md = common_dir / "SKILL.common.md"
                target_md = spec.source_dir / "targets" / f"{agent}.md"
                if not common_md.is_file():
                    raise ValueError(f"per-agent skill {spec.name} missing {common_md}")
                if not target_md.is_file():
                    raise ValueError(f"per-agent skill {spec.name} missing {target_md}")

                copy_tree_filtered(common_dir, out_dir, {"SKILL.common.md"})
                overlay_name = spec.host_overlay or spec.name
                common_body = common_md.read_text(encoding="utf-8").rstrip("\n")
                mapping = {
                    "COMMON": common_body,
                    "AGENT": agent,
                    "SKILL_DIR": f"{AGENT_TILDE_PREFIX[agent]}/{spec.name}",
                    "HOST_OVERLAY_DIR": f"~/.config/agent-skills/{overlay_name}",
                }
                # Render target first so {{COMMON}} expands, then expand placeholders inside {{COMMON}}.
                rendered = render_templates(target_md.read_text(encoding="utf-8"), {"COMMON": common_body})
                rendered = render_templates(rendered, {k: v for k, v in mapping.items() if k != "COMMON"})
                if not rendered.endswith("\n"):
                    rendered += "\n"
                (out_dir / "SKILL.md").write_text(rendered, encoding="utf-8")

            built_dirs.append(out_dir)
    return built_dirs


def parse_frontmatter(text: str) -> dict[str, str]:
    if not text.startswith("---\n"):
        raise ValueError("missing opening YAML frontmatter delimiter '---'")
    end_idx = text.find("\n---\n", 4)
    if end_idx == -1:
        raise ValueError("missing closing YAML frontmatter delimiter '---'")
    block = text[4:end_idx]
    lines = block.splitlines()
    data: dict[str, str] = {}
    i = 0
    while i < len(lines):
        line = lines[i]
        if not line.strip() or line.lstrip().startswith("#"):
            i += 1
            continue
        if line.startswith(" ") or ":" not in line:
            raise ValueError(f"invalid frontmatter line: {line!r}")
        key, raw_val = line.split(":", 1)
        key = key.strip()
        val = raw_val.strip()
        if val in (">", ">-", "|", "|-"):
            fold = val.startswith(">")
            block_lines: list[str] = []
            i += 1
            while i < len(lines) and (lines[i].startswith("  ") or not lines[i].strip()):
                block_lines.append(lines[i][2:] if lines[i].startswith("  ") else "")
                i += 1
            joined = " ".join(l.strip() for l in block_lines if l.strip()) if fold else "\n".join(block_lines)
            data[key] = joined.strip()
            continue
        if (val.startswith('"') and val.endswith('"')) or (val.startswith("'") and val.endswith("'")):
            val = val[1:-1]
        data[key] = val
        i += 1
    return data


def strip_fenced_code(text: str) -> str:
    out: list[str] = []
    in_fence = False
    for line in text.splitlines():
        if line.strip().startswith("```"):
            in_fence = not in_fence
            continue
        if not in_fence:
            out.append(line)
    return "\n".join(out)


def validate_dist(dist_dir: Path, specs: list[SkillSpec] | None = None) -> int:
    """Check every built bundle. With `specs`, also refuse bundles that no skill defines any more."""
    if not dist_dir.is_dir():
        raise ValueError(f"dist directory does not exist: {dist_dir}")
    defined = None if specs is None else {(agent, s.name) for s in specs for agent in s.targets}
    checked = 0
    with tempfile.TemporaryDirectory() as tmp_cache:
        cache_dir = Path(tmp_cache)
        for agent_dir in sorted(dist_dir.iterdir(), key=lambda p: p.name):
            if not agent_dir.is_dir() or agent_dir.name not in SUPPORTED_AGENTS:
                continue
            for skill_dir in sorted(agent_dir.iterdir(), key=lambda p: p.name):
                if not skill_dir.is_dir():
                    continue
                if defined is not None and (agent_dir.name, skill_dir.name) not in defined:
                    raise ValueError(f"{skill_dir} is left over from an earlier build; run `make clean` and build again")
                skill_md = skill_dir / "SKILL.md"
                if not skill_md.is_file():
                    raise ValueError(f"missing SKILL.md in {skill_dir}")
                text = skill_md.read_text(encoding="utf-8")
                fm = parse_frontmatter(text)
                if fm.get("name") != skill_dir.name:
                    raise ValueError(f"{skill_md}: frontmatter name {fm.get('name')!r} != {skill_dir.name!r}")
                if not fm.get("description", "").strip():
                    raise ValueError(f"{skill_md}: frontmatter description is empty")
                leftover = PLACEHOLDER_RE.findall(text)
                if leftover:
                    raise ValueError(f"{skill_md}: unexpanded placeholder(s): {', '.join(leftover)}")

                resolved_root = skill_dir.resolve()
                for raw_target in MARKDOWN_LINK_RE.findall(strip_fenced_code(text)):
                    target = raw_target.strip().split("#", 1)[0]
                    if not target or "://" in target or target.startswith(("mailto:", "/", "~")):
                        continue
                    linked = (skill_dir / target).resolve()
                    try:
                        linked.relative_to(resolved_root)
                    except ValueError as err:
                        raise ValueError(f"{skill_md}: link escapes skill directory: {raw_target}") from err
                    if not linked.exists():
                        raise ValueError(f"{skill_md}: broken relative link: {raw_target}")

                for py_file in sorted(skill_dir.rglob("*.py")):
                    cfile = cache_dir / f"{agent_dir.name}_{skill_dir.name}_{py_file.name}c"
                    py_compile.compile(str(py_file), cfile=str(cfile), doraise=True)
                checked += 1
    if checked == 0:
        raise ValueError(f"no built skills found under {dist_dir}")
    return checked


# ---- Installing: look at every destination first, then write ---------------------------
#
# Both install commands work in the same order: choose the agents, describe each destination as
# an Item without writing anything, and apply the items only if none of them is a conflict.

NEW, UNCHANGED, UPDATE, CONFLICT = "new", "unchanged", "update", "conflict"
AGY_PROFILES = ("primary", "secondary")


@dataclass
class Item:
    """One destination: what is there now, and how to bring it up to date."""

    agent: str
    name: str
    kind: str  # "skill", "rules" or "profile-link"
    path: Path
    status: str
    reason: str = ""
    apply: Callable[[], None] | None = None
    content: object = None  # what `path` will hold, to compare agents that share a folder


def occupied(status_reason: str, force: bool) -> tuple[str, str]:
    """Something that agent-skills did not put there is in the way."""
    if force:
        return UPDATE, f"{status_reason}; will be replaced because of --force"
    return CONFLICT, f"{status_reason}; move it away, or pass --force to replace it"


def choose_agents(home_dir: Path, requested: list[str] | None) -> tuple[list[str], list[str]]:
    """Return (agents to install for, agents skipped because this home has no folder for them)."""
    if requested is not None:
        return requested, []
    found = [a for a in SUPPORTED_AGENTS if (home_dir / AGENT_INSTALL_REL[a]).parent.is_dir()]
    if not found:
        raise ValueError(
            f"no agent configuration found in {home_dir}; name the agents to set up with --agents "
            f"(choose from {', '.join(SUPPORTED_AGENTS)})"
        )
    return found, [a for a in SUPPORTED_AGENTS if a not in found]


def tree_entries(root: Path, prefix: str = "") -> dict[str, tuple]:
    """Describe a folder's content for comparison, without the caches that running it leaves behind."""
    entries: dict[str, tuple] = {}
    for entry in sorted(os.scandir(root), key=lambda e: e.name):
        if entry.name in IGNORED_NAMES or entry.name.endswith(".pyc"):
            continue
        rel = prefix + entry.name
        if entry.is_symlink():
            entries[rel] = ("link", os.readlink(entry.path))
        elif entry.is_dir():
            entries[rel] = ("dir",)
            entries.update(tree_entries(Path(entry.path), f"{rel}/"))
        elif entry.is_file():
            digest = hashlib.sha256(Path(entry.path).read_bytes()).hexdigest()
            entries[rel] = ("file", bool(entry.stat().st_mode & 0o100), digest)
        else:
            entries[rel] = ("special",)
    return entries


def unusable_parent(path: Path) -> str | None:
    """Explain why nothing can be written at `path`, judged by its nearest existing parent."""
    parent = path.parent
    while not os.path.lexists(parent):
        parent = parent.parent
    if not parent.is_dir():
        return f"{parent} is not a folder"
    if not os.access(parent, os.W_OK | os.X_OK):
        return f"no permission to write in {parent}"
    return None


def replace_path(dest: Path, create: Callable[[Path], None]) -> None:
    """Create the new version next to `dest`, then swap it in. A failure or an interrupt keeps the old version."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix=f".{dest.name}.", dir=dest.parent))
    new, old = work / "new", work / "old"
    try:
        create(new)
        # A file or link is replaced in one step. A folder has to be moved out of the way first.
        if os.path.lexists(dest) and (is_folder(dest) or is_folder(new)):
            os.rename(dest, old)
        os.rename(new, dest)
    finally:
        if os.path.lexists(old) and not os.path.lexists(dest):
            os.rename(old, dest)  # If this fails too, `work` is not removed and still holds the old version.
        for folder, _, _ in os.walk(work):
            os.chmod(folder, 0o700)  # A read-only folder in the old version must not block its removal.
        shutil.rmtree(work)


def is_folder(path: Path) -> bool:
    return path.is_dir() and not path.is_symlink()


def location(path: Path) -> Path:
    """Where `path` really is: links in its parent folders are followed, a link at `path` itself is not."""
    return Path(os.path.realpath(path.parent)) / path.name


def link_target(link: Path) -> Path:
    return location(link.parent / os.readlink(link))


def free_backup_name(path: Path, suffix: str) -> Path:
    backup, n = path.with_name(path.name + suffix), 1
    while os.path.lexists(backup):
        n += 1
        backup = path.with_name(f"{path.name}{suffix}-{n}")
    return backup


def plan_profile_links(
    home_dir: Path, agent: str, name: str, rel: Path, dest: Path, force: bool, backup_suffix: str | None = None
) -> list[Item]:
    """Each agy profile sees the shared file or folder `dest` through a symlink at <profile>/.gemini/<rel>."""
    if agent != "agy":
        return []
    items = []
    for acct in AGY_PROFILES:
        gemini_dir = home_dir / ".local" / "share" / "agy-profiles" / acct / ".gemini"
        if not gemini_dir.is_dir():
            continue
        link = gemini_dir / rel
        item = Item(agent, name, "profile-link", link, NEW, f"link to {dest}", content=("link", dest))
        items.append(item)
        backup: Path | None = None
        if location(link) == location(dest):
            # The whole folder is shared already: `link` is `dest` itself and must not be replaced.
            item.status, item.reason = UNCHANGED, f"shares {dest.parent}"
            continue
        if link.is_symlink():
            target = link_target(link)
            if target == location(dest):
                item.status, item.reason = UNCHANGED, ""
            else:
                item.status, item.reason = occupied(f"links to {target}, not to {dest}", force)
        elif link.exists():
            item.status, item.reason = occupied(f"exists and is not a link to {dest}", force)
            if backup_suffix and link.is_file():
                backup = free_backup_name(link, backup_suffix)

        def apply(link: Path = link, backup: Path | None = backup) -> None:
            if backup:
                shutil.copy2(link, backup)
            replace_path(link, lambda new: new.symlink_to(dest))

        item.apply = apply
    return items


def plan_skill(agent: str, name: str, staged: Path, dest: Path, link_root: Path | None, dist_dir: Path, force: bool) -> Item:
    """Compare one finished skill folder with its destination.

    With `link_root`, the destination becomes a symlink to a snapshot below it. The snapshot's path
    contains a hash of its content, so building or installing never changes a folder in use.
    """
    wanted = tree_entries(staged)
    item = Item(agent, name, "skill", dest, NEW, content=wanted)
    snapshot: Path | None = None
    if link_root:
        digest = hashlib.sha256(json.dumps(wanted, sort_keys=True).encode("utf-8")).hexdigest()
        snapshot = link_root / digest[:16] / agent / name

    if snapshot and (problem := unusable_parent(snapshot)):
        item.status, item.reason = CONFLICT, problem
    elif snapshot and os.path.lexists(snapshot) and not (is_folder(snapshot) and tree_entries(snapshot) == wanted):
        item.status, item.reason = occupied(f"the linked copy {snapshot} was changed by hand", force)
    elif dest.is_symlink():
        target = link_target(dest)
        bundles = target.parent.parent  # <dist>, as earlier versions linked, or <dist>-linked/<hash>
        ours = target.parts[-2:] == (agent, name) and (
            bundles == location(dist_dir) or bundles.parent == location(linked_root(dist_dir))
        )
        if snapshot and target == location(snapshot) and snapshot.is_dir():
            item.status = UNCHANGED
        elif ours:
            item.status, item.reason = UPDATE, "" if snapshot else "replaces a link by a copy"
        else:
            item.status, item.reason = occupied(f"links to {target}", force)
    elif dest.is_dir() and (dest / MANAGED_MARKER).is_file():
        if snapshot:
            item.status, item.reason = UPDATE, "replaces a copy by a link"
        else:
            present = tree_entries(dest)
            item.status = UNCHANGED if present == wanted else UPDATE
            if removed := [rel for rel in present if rel not in wanted]:
                item.reason = f"removes {', '.join(removed[:5])}{' and more' if len(removed) > 5 else ''}"
    elif dest.exists():
        item.status, item.reason = occupied("exists and was not installed by agent-skills", force)

    def copy(new: Path) -> None:
        shutil.copytree(staged, new, symlinks=True)

    def apply() -> None:
        if not snapshot:
            replace_path(dest, copy)
            return
        if not is_folder(snapshot) or tree_entries(snapshot) != wanted:
            replace_path(snapshot, copy)
        replace_path(dest, lambda new: new.symlink_to(snapshot))

    item.apply = apply
    return item


def linked_root(dist_dir: Path) -> Path:
    """Where symlink installs point. Kept apart from dist/, which every build rewrites."""
    return dist_dir.with_name(f"{dist_dir.name}-linked")


def finish_plan(items: list[Item], *, dry_run: bool, as_json: bool, notes: dict[str, str] | None = None) -> int:
    """Report the plan and, unless it is a preview or has a conflict, carry it out.

    Returns 0 if everything is or could be installed, else 1.
    """
    first_at: dict[Path, Item] = {}
    for item in items:
        if item.status in (NEW, UPDATE) and (problem := unusable_parent(item.path)):
            item.status, item.reason = CONFLICT, problem
        if item.status == CONFLICT or item.apply is None:
            continue
        # Folders of different agents or profiles can be one and the same through a symlink.
        first = first_at.setdefault(location(item.path), item)
        if first is not item and first.content == item.content:
            item.status, item.reason = UNCHANGED, f"is the same place as {first.path}"
        elif first is not item:
            item.status = CONFLICT
            item.reason = f"is the same place as {first.path}, which needs different content"
    conflicts = sum(i.status == CONFLICT for i in items)
    todo = [i for i in items if i.status in (NEW, UPDATE)]
    failure = None
    applied = 0
    if not conflicts and not dry_run:
        for item in todo:
            try:
                item.apply()
            except OSError as err:
                failure = f"{item.path}: {err}"
                break
            applied += 1

    ok = not conflicts and failure is None
    counts = Counter(i.status for i in items)
    if as_json:
        report = {
            "ok": ok,
            "dry_run": dry_run,
            "written": applied,
            "counts": {s: counts[s] for s in (NEW, UPDATE, UNCHANGED, CONFLICT)},
            "items": [
                {"agent": i.agent, "name": i.name, "kind": i.kind, "status": i.status, "path": str(i.path), "reason": i.reason}
                for i in items
            ],
            "notes": notes or {},
        }
        if failure:
            report["error"] = failure
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0 if ok else 1

    for i in items:
        label = i.name if i.kind != "profile-link" else f"{i.name} (profile)"
        print(f"{i.status:<10} {i.agent:<7} {label:<28} {i.path}")
        if i.reason:
            print(f"{'':<11}{i.reason}")
    for note in (notes or {}).values():
        print(note)
    summary = f"{counts[NEW]} new, {counts[UPDATE]} to update, {counts[UNCHANGED]} unchanged"
    if conflicts:
        print(f"REFUSED: {conflicts} conflict(s) ({summary}). Nothing was changed.", file=sys.stderr)
    elif failure:
        print(f"FAILED after {applied} of {len(todo)} change(s): {failure}. Fix the cause and run it again.", file=sys.stderr)
    elif dry_run:
        print(f"Preview: {summary}. Nothing was changed.")
    else:
        print(f"Done: {counts[NEW]} new, {counts[UPDATE]} updated, {counts[UNCHANGED]} unchanged.")
    return 0 if ok else 1


def install_skills(
    repo_root: Path,
    dist_dir: Path,
    home_dir: Path,
    overlay_dir: Path,
    mode: str = "copy",
    skill_filter: list[str] | None = None,
    agent_filter: list[str] | None = None,
    force: bool = False,
    dry_run: bool = False,
    no_build: bool = False,
    as_json: bool = False,
) -> int:
    """Install skills for the given agents, or for those that this home already has a folder for."""
    specs = select_skills(discover_skills(repo_root), skill_filter)
    agents, not_found = choose_agents(home_dir, agent_filter)
    notes: dict[str, str] = {}
    if not_found:
        notes["agents_not_found"] = f"No folder for {', '.join(not_found)} in {home_dir}; name them with --agents to set them up."
    unavailable: dict[str, list[str]] = {}
    for spec in specs:
        missing = [a for a in agents if a not in spec.targets]
        if len(missing) == len(agents) and skill_filter is not None:
            raise ValueError(f"{spec.name} is not available for {', '.join(missing)} (only for {', '.join(spec.targets)})")
        for agent in missing:
            unavailable.setdefault(agent, []).append(spec.name)
    for agent, names in unavailable.items():
        notes[f"not_available_{agent}"] = f"Not available for {agent}: {', '.join(names)}."

    # Everything is prepared outside the repository and the home, so a preview changes neither.
    with tempfile.TemporaryDirectory(prefix="agent-skills-") as tmp:
        stage = Path(tmp) / "stage"
        built = dist_dir if no_build else Path(tmp) / "build"
        if not no_build:
            build_skills(repo_root, built, skill_filter=[s.name for s in specs], agent_filter=agents)
            validate_dist(built)

        items: list[Item] = []
        for spec in specs:
            for agent in (a for a in spec.targets if a in agents):
                src = built / agent / spec.name
                if not src.is_dir():
                    raise ValueError(f"{src} has not been built; run `make build`, or leave out --no-build")
                staged = stage / agent / spec.name
                shutil.copytree(src, staged, symlinks=True)
                if links := [rel for rel, entry in tree_entries(staged).items() if entry[0] not in ("file", "dir")]:
                    raise ValueError(f"{src / links[0]} is not a regular file, which no build produces; run `make build`")
                (staged / MANAGED_MARKER).write_text(f"{spec.name}\n", encoding="utf-8")
                host_md = overlay_dir / spec.host_overlay / "host.md" if spec.host_overlay else None
                if host_md and host_md.is_file():
                    if mode == "copy":
                        link = staged / "references" / "host.md"
                        link.parent.mkdir(exist_ok=True)
                        link.unlink(missing_ok=True)
                        link.symlink_to(os.path.realpath(host_md))
                        notes[f"overlay_{spec.name}"] = f"references/host.md of {spec.name} links to {host_md}."
                    else:
                        notes[f"overlay_{spec.name}"] = f"Symlink mode does not link references/host.md; the overlay is {host_md}."

                dest = home_dir / AGENT_INSTALL_REL[agent] / spec.name
                link_root = linked_root(dist_dir) if mode == "symlink" else None
                items.append(plan_skill(agent, spec.name, staged, dest, link_root, dist_dir, force))
                items += plan_profile_links(home_dir, agent, spec.name, Path("config/skills") / spec.name, dest, force)
        return finish_plan(items, dry_run=dry_run, as_json=as_json, notes=notes)


# ---- Host-wide rules files (CLAUDE.md / AGENTS.md) ----------------------------------

RULES_INSTALL_REL = {
    "claude": Path(".claude/CLAUDE.md"),
    "codex": Path(".codex/AGENTS.md"),
    "agy": Path(".gemini/config/AGENTS.md"),
    "pi": Path(".pi/agent/AGENTS.md"),
}
RULES_MARKER_PREFIX = "<!-- managed-by-agent-skills rules sha256="
RULES_MARKER_RE = re.compile(r"^<!-- managed-by-agent-skills rules sha256=([0-9a-f]{64}) -->\n")
# agy cuts a rule file past 24 KB; keep every target well under it.
RULES_MAX_BYTES = 20 * 1024
# Rules files of these agents travel to their vendors with every session (pi can also route to cloud
# aliases), so they must not carry the site's private literals (overlay private-literals.txt).
RULES_DENYLIST_CHECKED = ("codex", "agy", "pi")


def private_literals(overlay_dir: Path) -> list[str]:
    path = overlay_dir / "private-literals.txt"
    if not path.is_file():
        return []
    return [l.strip() for l in path.read_text(encoding="utf-8").splitlines() if l.strip() and not l.strip().startswith("#")]


def rules_sources(repo_root: Path, overlay_dir: Path, agent: str) -> list[Path]:
    """General rules first, then the site overlay; each layer: common.md, then <agent>.md."""
    sources = []
    for base in (repo_root / "rules", overlay_dir / "rules"):
        for name in ("common.md", f"{agent}.md"):
            path = base / name
            if path.is_file():
                sources.append(path)
    return sources


def render_rules(repo_root: Path, overlay_dir: Path, agent: str) -> str:
    sources = rules_sources(repo_root, overlay_dir, agent)
    if not sources:
        raise ValueError(f"no rules sources for {agent}")
    note = (
        "<!-- Generated by agent-skills `make install-rules`; do not edit here. General rules: "
        "rules/ in the agent-skills repository. Site rules: rules/ in the site overlay "
        "(~/.config/agent-skills/rules/). -->\n\n"
    )
    body = note + "\n".join(p.read_text(encoding="utf-8").strip() + "\n" for p in sources)
    if PLACEHOLDER_RE.search(body):
        raise ValueError(f"unrendered placeholder in rules for {agent}")
    digest = hashlib.sha256(body.encode("utf-8")).hexdigest()
    text = f"{RULES_MARKER_PREFIX}{digest} -->\n{body}"
    if len(text.encode("utf-8")) > RULES_MAX_BYTES:
        raise ValueError(f"rules for {agent} exceed {RULES_MAX_BYTES} bytes")
    return text


def rules_state(path: Path) -> str:
    """'absent', 'managed' (unchanged since generated), 'edited' (managed but changed) or 'unmanaged'."""
    if not os.path.lexists(path):
        return "absent"
    if not path.is_file():
        return "unmanaged"
    text = path.read_text(encoding="utf-8", errors="replace")
    match = RULES_MARKER_RE.match(text)
    if not match:
        return "unmanaged"
    body = text[match.end():]
    return "managed" if hashlib.sha256(body.encode("utf-8")).hexdigest() == match.group(1) else "edited"


def build_rules(repo_root: Path, overlay_dir: Path, dist_dir: Path, agents: list[str]) -> list[Path]:
    out = []
    for agent in agents:
        dest = dist_dir / "rules" / f"{agent}.md"
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(render_rules(repo_root, overlay_dir, agent), encoding="utf-8")
        out.append(dest)
    return out


def plan_rules(agent: str, text: str, dest: Path, private_hits: int, force: bool, backup_suffix: str) -> Item:
    item = Item(agent, "rules", "rules", dest, NEW, content=text)
    state = rules_state(dest)
    if private_hits:
        item.status = CONFLICT
        item.reason = (
            f"{private_hits} private literal(s) in the rendered rules, which are sent to the {agent} vendor with "
            "every session; move them to the claude-only site rules"
        )
        return item
    backup: Path | None = None
    if dest.is_symlink():
        # Never accept a link, whatever it shows now: through a link to another agent's rules, this
        # agent would later see content that is checked for the other agent only.
        item.status, item.reason = occupied(f"is a link to {link_target(dest)}", force)
    elif os.path.lexists(dest) and not dest.is_file():
        item.status, item.reason = CONFLICT, "exists and is not a file; move it away"
    elif state == "managed":
        item.status = UNCHANGED if dest.read_text(encoding="utf-8") == text else UPDATE
    elif state != "absent":
        why = "was edited by hand since it was generated; put the change into rules/"
        if state == "unmanaged":
            why = "was not generated by agent-skills; put its content into rules/"
        item.status, item.reason = occupied(why, force)
    if item.status == UPDATE and state != "managed" and dest.is_file():
        backup = free_backup_name(dest, backup_suffix)
        item.reason += f" (copy: {backup})"

    def write(new: Path) -> None:
        new.write_text(text, encoding="utf-8")

    def apply() -> None:
        if backup:
            shutil.copy2(dest, backup)
        replace_path(dest, write)

    item.apply = apply
    return item


def install_rules(
    repo_root: Path,
    home_dir: Path,
    overlay_dir: Path,
    agents: list[str] | None,
    force: bool,
    dry_run: bool,
    as_json: bool = False,
) -> int:
    """Write each agent's host-wide rules file. Refuses to replace a file that was not
    generated here, or a generated one edited since, unless --force (then it keeps a copy)."""
    agents, not_found = choose_agents(home_dir, agents)
    notes = {}
    if not_found:
        notes["agents_not_found"] = f"No folder for {', '.join(not_found)} in {home_dir}; name them with --agents to set them up."
    backup_suffix = f".before-agent-skills-{time.strftime('%Y%m%dT%H%M%S')}"
    literals = private_literals(overlay_dir)
    items: list[Item] = []
    for agent in agents:
        text = render_rules(repo_root, overlay_dir, agent)
        dest = home_dir / RULES_INSTALL_REL[agent]
        hits = sum(lit.lower() in text.lower() for lit in literals) if agent in RULES_DENYLIST_CHECKED else 0
        items.append(plan_rules(agent, text, dest, hits, force, backup_suffix))
        items += plan_profile_links(home_dir, agent, "rules", Path("config/AGENTS.md"), dest, force, backup_suffix)
    return finish_plan(items, dry_run=dry_run, as_json=as_json, notes=notes)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo-root", type=Path, default=repo_root_default())
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("list", help="List declared skills")

    p_build = sub.add_parser("build", help="Build rendered per-agent skill bundles")
    p_build.add_argument("--dist", type=Path)
    p_build.add_argument("--skills", help="Comma-separated skill names")
    p_build.add_argument("--agents", help="Comma-separated target agents")

    p_val = sub.add_parser("validate", help="Validate built skill bundles")
    p_val.add_argument("--dist", type=Path)

    exit_help = "Exit status: 0 installed or installable, 1 a conflict or a failed write, 2 invalid arguments."
    agents_help = "Comma-separated target agents (default: those with a configuration folder in the home)"
    p_inst = sub.add_parser("install", help="Install skills into agent directories", epilog=exit_help)
    p_inst.add_argument("--dist", type=Path)
    p_inst.add_argument("--skills", help="Comma-separated skill names (default: all)")
    p_inst.add_argument("--agents", help=agents_help)
    p_inst.add_argument("--mode", choices=("copy", "symlink"), default="copy",
                        help="symlink is for developing skills: it links to a snapshot in <dist>-linked/")
    p_inst.add_argument("--overlay-dir", type=Path, default=Path.home() / ".config" / "agent-skills")
    p_inst.add_argument("--home", type=Path, default=Path.home())
    p_inst.add_argument("--force", action="store_true", help="Replace what is in the way of an installation")
    p_inst.add_argument("--dry-run", action="store_true", help="Show what would happen and change nothing")
    p_inst.add_argument("--no-build", action="store_true", help="Install what `build` left in dist/")
    p_inst.add_argument("--json", dest="as_json", action="store_true", help="Report as JSON")

    p_rb = sub.add_parser("build-rules", help="Render host-wide rules files into dist/rules/")
    p_rb.add_argument("--dist", type=Path)
    p_rb.add_argument("--agents", help="Comma-separated target agents")
    p_rb.add_argument("--overlay-dir", type=Path, default=Path.home() / ".config" / "agent-skills")

    p_ri = sub.add_parser("install-rules", help="Write host-wide rules files (CLAUDE.md, AGENTS.md)", epilog=exit_help)
    p_ri.add_argument("--agents", help=agents_help)
    p_ri.add_argument("--overlay-dir", type=Path, default=Path.home() / ".config" / "agent-skills")
    p_ri.add_argument("--home", type=Path, default=Path.home())
    p_ri.add_argument("--force", action="store_true", help="Replace files in the way, keeping a copy next to them")
    p_ri.add_argument("--dry-run", action="store_true", help="Show what would happen and change nothing")
    p_ri.add_argument("--json", dest="as_json", action="store_true", help="Report as JSON")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    repo_root = args.repo_root.resolve()
    dist_dir = (getattr(args, "dist", None) or (repo_root / "dist")).resolve()

    try:
        if args.command == "list":
            for spec in discover_skills(repo_root):
                overlay = f" overlay={spec.host_overlay}" if spec.host_overlay else ""
                print(f"{spec.name}\t{spec.kind}\t{','.join(spec.targets)}{overlay}")
            return 0

        if args.command == "build":
            skills = parse_csv_arg(args.skills)
            agents = parse_csv_arg(args.agents, SUPPORTED_AGENTS)
            built = build_skills(repo_root, dist_dir, skill_filter=skills, agent_filter=agents)
            for path in built:
                print(f"BUILT {path}")
            return 0

        if args.command == "validate":
            count = validate_dist(dist_dir, discover_skills(repo_root))
            print(f"VALIDATED {count} built skill bundle(s)")
            return 0

        if args.command == "install":
            skills = parse_csv_arg(args.skills)
            agents = parse_csv_arg(args.agents, SUPPORTED_AGENTS)
            return install_skills(
                repo_root=repo_root,
                dist_dir=dist_dir,
                home_dir=args.home.resolve(),
                overlay_dir=args.overlay_dir.expanduser().resolve(),
                mode=args.mode,
                skill_filter=skills,
                agent_filter=agents,
                force=args.force,
                dry_run=args.dry_run,
                no_build=args.no_build,
                as_json=args.as_json,
            )

        if args.command == "build-rules":
            agents = parse_csv_arg(args.agents, SUPPORTED_AGENTS) or list(SUPPORTED_AGENTS)
            for path in build_rules(repo_root, args.overlay_dir.expanduser().resolve(), dist_dir, agents):
                print(f"BUILT {path}")
            return 0

        if args.command == "install-rules":
            agents = parse_csv_arg(args.agents, SUPPORTED_AGENTS)
            return install_rules(
                repo_root=repo_root,
                home_dir=args.home.resolve(),
                overlay_dir=args.overlay_dir.expanduser().resolve(),
                agents=agents,
                force=args.force,
                dry_run=args.dry_run,
                as_json=args.as_json,
            )
    except ValueError as err:
        if getattr(args, "as_json", False):
            print(json.dumps({"ok": False, "error": str(err)}, ensure_ascii=False))
        print(f"error: {err}", file=sys.stderr)
        return 2
    except OSError as err:
        # The install commands handle failed writes themselves, so this is a file that cannot be read.
        if getattr(args, "as_json", False):
            print(json.dumps({"ok": False, "error": str(err)}, ensure_ascii=False))
        print(f"error: {err}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
