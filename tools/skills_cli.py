#!/usr/bin/env python3
"""Build, validate, and install multi-agent skill bundles and host-wide rules files."""

import argparse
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
import warnings

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.dont_write_bytecode = True  # a preview changes nothing, not even this checkout
from install_common import (  # noqa: E402
    BACKUPS_REL,
    CONFLICT,
    IGNORED_NAMES,
    UNCHANGED,
    UPDATE,
    Item,
    check_unchanged,
    describe,
    finish_plan,
    is_folder,
    link_target,
    location,
    name_some,
    replace_path,
    tree_entries,
    unusable_parent,
)
from skill_sources import NAME_RE, REGISTRY, STATE, SUPPORTED_AGENTS, Source, check_tree, read_sources  # noqa: E402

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
PLACEHOLDER_RE = re.compile(r"\{\{[A-Z0-9_]+\}\}")
MARKDOWN_LINK_RE = re.compile(r"\[[^\]]+\]\(([^)]+)\)")
QUOTED_SCALAR_RE = re.compile(r"'(?:[^']|'')*'(?!')|" r'"(?:[^"\\]|\\.)*"', re.DOTALL)
MANAGED_MARKER = ".managed-by-agent-skills"


@dataclass(frozen=True)
class SkillSpec:
    name: str
    kind: str
    targets: tuple[str, ...]
    host_overlay: str | None
    source_dir: Path
    source: Source | None = None

    @property
    def source_id(self) -> str:
        return self.source.id if self.source else "builtin"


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


def discover_skills(repo_root: Path, source: Source | None = None) -> list[SkillSpec]:
    skills_dir = repo_root / "skills"
    if not skills_dir.is_dir():
        return []
    specs: list[SkillSpec] = []
    for entry in sorted(skills_dir.iterdir(), key=lambda p: p.name):
        if not entry.is_dir():
            continue
        manifest_path = entry / "skill.json"
        label = f"{source.id}/{entry.name}" if source else str(entry)
        if source and not manifest_path.is_file() and (entry / "SKILL.md").is_file():
            if not NAME_RE.fullmatch(entry.name):
                raise ValueError(f"{label}: invalid skill directory name. Use lowercase ASCII letters "
                                 "and digits separated by single hyphens")
            data = {"name": entry.name, "kind": "shared", "targets": list(source.agents)}
        elif not manifest_path.is_file():
            expected = "skill.json or SKILL.md" if source else "skill.json"
            raise ValueError(f"{label}: missing {expected}")
        else:
            try:
                data = json.loads(manifest_path.read_text(encoding="utf-8"))
            except json.JSONDecodeError as error:
                raise ValueError(f"{label}/skill.json: invalid JSON at line {error.lineno}, column {error.colno}") from None
            except UnicodeDecodeError:
                raise ValueError(f"{label}/skill.json: expected UTF-8") from None
        if not isinstance(data, dict):
            raise ValueError(f"{label}/skill.json: expected a JSON object")
        name = data.get("name")
        kind = data.get("kind")
        targets = data.get("targets")
        host_overlay = data.get("host_overlay")

        if not isinstance(name, str) or name != entry.name or not NAME_RE.fullmatch(name):
            raise ValueError(f"{label}/skill.json: invalid name or mismatch with directory")
        if kind not in ("shared", "per-agent"):
            raise ValueError(f"{label}/skill.json: kind must be shared or per-agent")
        if (
            not isinstance(targets, list)
            or not targets
            or any(t not in SUPPORTED_AGENTS for t in targets)
            or len(set(targets)) != len(targets)
        ):
            raise ValueError(f"{label}/skill.json: expected distinct supported targets")
        if host_overlay is not None:
            if not isinstance(host_overlay, str) or not host_overlay or "/" in host_overlay or ".." in host_overlay:
                raise ValueError(f"{label}/skill.json: invalid host_overlay")
        if source:
            allowed = source.targets.get(name, source.agents)
            if name in source.targets and not set(allowed) <= set(targets):
                raise ValueError(f"{label}: sources.json targets exceed the skill.json targets")
            targets = [a for a in targets if a in allowed]
            if not targets:
                raise ValueError(f"{label}: no manifest target is allowed by sources.json")
            if (entry / MANAGED_MARKER).exists():
                raise ValueError(f"{label}: reserved installer record in skill directory")

        specs.append(
            SkillSpec(
                name=name,
                kind=kind,
                targets=tuple(targets),
                host_overlay=host_overlay,
                source_dir=entry,
                source=source,
            )
        )
    if source:
        unknown = sorted(source.targets.keys() - {s.name for s in specs})
        if unknown:
            raise ValueError(f"{source.id}: unknown skill in sources.json targets: {name_some(unknown)}")
        if not specs:
            raise ValueError(f"{source.id}: no skills found in skills/")
    return specs


def registered_sources(repo: Path, home: Path) -> list[Source]:
    destinations = [home / rel for rel in AGENT_INSTALL_REL.values()]
    destinations.extend(home / ".local/share/agy-profiles" / profile / ".gemini/config/skills"
                        for profile in AGY_PROFILES)
    destinations.extend([home / STATE, home / BACKUPS_REL])
    return read_sources(home, repo, destinations)


def catalog(
    repo: Path, home: Path, selected: str | None, all_sources: bool,
) -> tuple[list[SkillSpec], list[tuple[Source, tuple]]]:
    """Return specs and the inputs to recheck before committing a combined plan."""
    specs = discover_skills(repo)
    inputs = []
    if selected is None and not all_sources:
        return specs, inputs
    owners = {s.name: s.source_id for s in specs}
    for source in registered_sources(repo, home):
        inputs.append((source, check_tree(source)))
        for spec in discover_skills(source.root, source):
            if spec.name in owners:
                raise OSError(f"{spec.name} is defined by both {owners[spec.name]} and {source.id}")
            owners[spec.name] = source.id
            specs.append(spec)
    if selected is not None:
        specs = [s for s in specs if s.source_id == selected]
        if not specs:
            available = ["builtin", *(source.id for source, _ in inputs)]
            raise ValueError(f"unknown source ID {selected!r}. Checked {home / REGISTRY}. "
                             f"Available IDs: {', '.join(available)}")
    return specs, inputs


def no_sources_note(home: Path) -> str:
    return f"No local sources registered in {home / REGISTRY}. Only bundled skills are included."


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
    return render_skills(specs, dist_dir, agent_filter)


class BundleError(ValueError):
    """Only the fixed reason may appear in a registered source's report."""

    def __init__(self, reason: str, detail: str = ""):
        self.reason = reason
        self.detail = detail
        super().__init__(f"{reason}: {detail}" if detail else reason)


def read_bundle_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        raise BundleError("expected UTF-8 text", str(path)) from None


def render_skills(specs: list[SkillSpec], dist_dir: Path, agent_filter: list[str] | None) -> list[Path]:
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
                    raise BundleError("missing SKILL.md", spec.name)
                copy_tree_filtered(spec.source_dir, out_dir, {"skill.json"})
            else:
                common_dir = spec.source_dir / "common"
                common_md = common_dir / "SKILL.common.md"
                target_md = spec.source_dir / "targets" / f"{agent}.md"
                if not common_md.is_file():
                    raise BundleError("missing common/SKILL.common.md", spec.name)
                if not target_md.is_file():
                    raise BundleError(f"missing targets/{agent}.md", spec.name)

                copy_tree_filtered(common_dir, out_dir, {"SKILL.common.md"})
                overlay_name = spec.host_overlay or spec.name
                common_body = read_bundle_text(common_md).rstrip("\n")
                mapping = {
                    "COMMON": common_body,
                    "AGENT": agent,
                    "SKILL_DIR": f"{AGENT_TILDE_PREFIX[agent]}/{spec.name}",
                    "HOST_OVERLAY_DIR": f"~/.config/agent-skills/{overlay_name}",
                }
                # Render target first so {{COMMON}} expands, then expand placeholders inside {{COMMON}}.
                rendered = render_templates(read_bundle_text(target_md), {"COMMON": common_body})
                rendered = render_templates(rendered, {k: v for k, v in mapping.items() if k != "COMMON"})
                if not rendered.endswith("\n"):
                    rendered += "\n"
                (out_dir / "SKILL.md").write_text(rendered, encoding="utf-8")

            built_dirs.append(out_dir)
    return built_dirs


def strip_plain_comment(value: str) -> str:
    """A hash starts a YAML comment only at the start or after separation space."""
    return re.sub(r"(?:^|[ \t])#.*", "", value).rstrip()


def frontmatter_scalar(key: str, value: str, continuation: list[str], lineno: int) -> str:
    """Read a plain or quoted scalar for validation, without rewriting its YAML."""
    lines = [value, *(part.strip() for part in continuation)]
    for offset, first in enumerate(lines):
        if first and not first.startswith("#"):
            break
    else:
        return ""
    if first.startswith(("'", '"')):
        # A doubled single quote or backslash-escaped double quote can end a line.
        raw = "\n".join(lines[offset:])
        match = QUOTED_SCALAR_RE.match(raw)
        if not match:
            raise BundleError(f"unclosed frontmatter {key} quote at line {lineno + offset}")
        tail = raw[match.end():]
        for num, part in enumerate(tail.splitlines(), lineno + offset + match[0].count("\n")):
            if part.strip() and not part.lstrip().startswith("#"):
                raise BundleError(f"unexpected text after frontmatter {key} quote at line {num}")
        return " ".join(match[0][1:-1].splitlines())
    parts = []
    for num, part in enumerate(lines, lineno):
        part = strip_plain_comment(part)
        if not part:
            continue
        if num > lineno and (key != "description" or ": " in part or part.startswith("- ")):
            raise BundleError(f"invalid frontmatter {key} continuation at line {num}")
        parts.append(part)
    return " ".join(parts)


def parse_frontmatter(text: str) -> dict[str, str]:
    """Read scalar headers used by the validator, leaving other YAML fields intact on disk."""
    if not text.startswith("---\n"):
        raise BundleError("missing opening YAML frontmatter delimiter '---'")
    end_idx = text.find("\n---\n", 4)
    if end_idx == -1:
        raise BundleError("missing closing YAML frontmatter delimiter '---'")
    block = text[4:end_idx]
    lines = block.splitlines()
    data: dict[str, str] = {}
    i = 0
    while i < len(lines):
        line = lines[i]
        lineno = i + 2  # Include the opening delimiter.
        if not line.strip() or line.lstrip().startswith("#"):
            i += 1
            continue
        if line[0].isspace() or line.startswith("- ") or ":" not in line:
            raise BundleError(f"invalid frontmatter line {lineno}", repr(line))
        key, raw_val = line.split(":", 1)
        key = key.strip()
        val = raw_val.strip()
        if not val.startswith(("'", '"')):
            val = strip_plain_comment(val)
        i += 1
        start = i
        ignored = key not in ("name", "description")
        # YAML emitters often put sequence markers at the same indent as their key.
        allow_list = ignored and not val
        while i < len(lines):
            part = lines[i]
            if part.strip() and not part.startswith(" "):
                if not allow_list or not (part.startswith(("- ", "#")) or part == "-"):
                    break
            i += 1
        if ignored:
            # Nested metadata may have its own name or description.
            continue
        if key in data:
            raise BundleError(f"duplicate frontmatter {key} at line {lineno}")
        continuation = lines[start:i]
        if val in (">", ">-", ">+", "|", "|-", "|+"):
            if val.startswith(">"):
                val = " ".join(s.strip() for s in continuation if s.strip())
            else:
                val = "\n".join(s.lstrip() for s in continuation).strip()
        else:
            val = frontmatter_scalar(key, val, continuation, lineno)
        data[key] = val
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
                validate_bundle(skill_dir, cache_dir)
                checked += 1
    if checked == 0:
        raise ValueError(f"no built skills found under {dist_dir}")
    return checked


def validate_bundle(skill_dir: Path, cache_dir: Path, *, private: bool = False) -> None:
    skill_md = skill_dir / "SKILL.md"
    if not skill_md.is_file():
        raise BundleError("missing SKILL.md", str(skill_dir))
    text = read_bundle_text(skill_md)
    try:
        fm = parse_frontmatter(text)
    except BundleError as error:
        raise BundleError(error.reason, str(skill_md)) from None
    if fm.get("name") != skill_dir.name:
        raise BundleError("frontmatter name must match the directory", f"{skill_md}: {fm.get('name')!r}")
    if not fm.get("description", "").strip():
        raise BundleError("frontmatter description is empty", str(skill_md))
    leftover = PLACEHOLDER_RE.findall(text)
    if leftover:
        raise BundleError("unexpanded placeholder(s)", f"{skill_md}: {', '.join(leftover)}")

    resolved_root = skill_dir.resolve()
    for raw_target in MARKDOWN_LINK_RE.findall(strip_fenced_code(text)):
        target = raw_target.strip().split("#", 1)[0]
        if not target or "://" in target or target.lower().startswith(("mailto:", "data:", "/", "~")):
            continue
        try:
            linked = (skill_dir / target).resolve()
            if not linked.is_relative_to(resolved_root):
                raise BundleError("link escapes skill directory", f"{skill_md}: {raw_target}")
            if not linked.exists():
                raise BundleError("broken relative link", f"{skill_md}: {raw_target}")
        except (OSError, RuntimeError):
            # Filesystem errors can include the full Markdown target.
            raise BundleError("cannot check relative link", str(skill_md)) from None

    for py_file in sorted(skill_dir.rglob("*.py")):
        cfile = cache_dir / f"{skill_dir.parent.name}_{skill_dir.name}_{py_file.name}c"
        # Even successful compilation can print a source line with a warning.
        with warnings.catch_warnings():
            if private:
                warnings.simplefilter("ignore")
            try:
                py_compile.compile(str(py_file), cfile=str(cfile), doraise=True)
            except py_compile.PyCompileError as error:
                line = getattr(error.exc_value, "lineno", None)
                detail = f"{py_file}:{line}" if line else str(py_file)
                raise BundleError("Python compilation failed", detail) from None


def build_checked(specs: list[SkillSpec], built: Path, agents: list[str] | None) -> int:
    """Validate each rendered bundle once, without exposing private parser diagnostics."""
    count = 0
    with tempfile.TemporaryDirectory() as tmp:
        for spec in specs:
            for agent in spec.targets:
                if agents is not None and agent not in agents:
                    continue
                try:
                    directory, = render_skills([spec], built, [agent])
                    validate_bundle(directory, Path(tmp), private=spec.source is not None)
                    count += 1
                except ValueError as error:
                    if not spec.source:
                        # The build directory disappears when installation exits.
                        if isinstance(error, BundleError) and error.detail.startswith(f"{built}{os.sep}"):
                            bundle_file = error.detail.removeprefix(f"{built}{os.sep}")
                            raise BundleError(error.reason, f"skills/{spec.name} (rendered {bundle_file})") from None
                        raise
                    label = f"{spec.source_id}/{spec.name}"
                    if spec.kind == "per-agent":
                        label += f" ({agent})"
                    reason = error.reason if isinstance(error, BundleError) else "invalid skill bundle"
                    raise ValueError(f"{label}: {reason}") from None
    if not count:
        raise ValueError("no selected skill supports these agents")
    return count


# ---- Installing (see install_common.py for how a plan is checked and applied) -----------

AGY_PROFILES = ("primary", "secondary")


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


def plan_profile_links(
    home_dir: Path, agent: str, name: str, rel: Path, dest: Path, force: bool, *, external: bool = False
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
        item = Item(agent, name, "profile-link", link, content=("link", dest))
        items.append(item)
        if location(link) == location(dest):
            # The whole folder is shared already: `link` is `dest` itself and must not be replaced.
            item.status, item.reason = UNCHANGED, f"shares {dest.parent}"
            continue
        if link.is_symlink() and link_target(link) == location(dest):
            item.status = UNCHANGED
        elif os.path.lexists(link):
            if external:
                item.status = CONFLICT
                item.reason = f"expected a profile link to {dest}. Inspect and move the existing entry before retrying"
            else:
                why = (f"links to {link_target(link)}, not to {dest}" if link.is_symlink()
                       else f"exists and is not a link to {dest}")
                item.blocked_by(why, force)

        def apply(item: Item = item) -> None:
            replace_path(item, lambda new: new.symlink_to(dest))

        item.apply = apply
    return items


def skill_content(folder: Path) -> dict[str, tuple]:
    return {rel: entry for rel, entry in tree_entries(folder).items() if rel != MANAGED_MARKER}


def write_record(folder: Path, name: str, source: Source | None = None) -> None:
    """Note in the marker file what is installed, so that the next install can tell what the user changed."""
    record = {"skill": name, "content": skill_content(folder)}
    if source:
        record.update(version=1, source=source.owner())
    (folder / MANAGED_MARKER).write_text(json.dumps(record, indent=1, sort_keys=True) + "\n", encoding="utf-8")


def marker(folder: Path) -> dict:
    path = folder / MANAGED_MARKER
    if not path.is_file() or path.is_symlink():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except ValueError:
        return {}


def read_record(folder: Path) -> dict[str, tuple] | None:
    """Return what was installed, or None if the marker does not say (earlier versions wrote only the name)."""
    try:
        content = marker(folder)["content"]
        return {rel: tuple(entry) for rel, entry in content.items()}
    except (ValueError, KeyError, TypeError, AttributeError):
        return None


def own_changes(folder: Path, wanted: dict[str, tuple]) -> tuple[bool, list[str]]:
    """Return whether `folder` has a record of what was installed, and what differs from both that and `wanted`."""
    present, recorded = skill_content(folder), read_record(folder)
    changed = [rel for rel in present if present[rel] not in ((recorded or {}).get(rel), wanted.get(rel))]
    return recorded is not None, changed


def check_owner(item: Item, source: Source | None, adopt: bool, snapshot_agent: str) -> bool:
    """Set non-overridable ownership conflicts. Return True for a matching legacy installation."""
    dest = item.path
    if not dest.is_dir() or not (dest / MANAGED_MARKER).is_file():
        if source and os.path.lexists(dest):
            item.status, item.reason = CONFLICT, "existing destination has no managed source record"
        return False
    record = marker(dest)
    if "source" in record:
        if (not source or record["source"] != source.owner() or record.get("version") != 1
                or record.get("skill") != item.name):
            item.status, item.reason = CONFLICT, "installed by another source or root"
        return False
    if not source:
        return False
    matches = (adopt and record.get("skill") == item.name and read_record(dest) == item.content
               and skill_content(dest) == item.content)
    if matches and dest.is_symlink():
        digest = bundle_digest(item.content)
        expected = linked_root(source.root / "dist") / digest / snapshot_agent / item.name
        matches = link_target(dest) == expected and expected.resolve() == expected
    if not matches:
        item.status, item.reason = CONFLICT, "use --adopt only for an identical legacy install from this root"
    return matches


def bundle_digest(content: object) -> str:
    return hashlib.sha256(json.dumps(content, sort_keys=True).encode("utf-8")).hexdigest()[:16]


def plan_skill(spec: SkillSpec, agent: str, staged: Path, dest: Path, home: Path, dist_dir: Path,
               mode: str, force: bool, adopt: bool, agents: list[str]) -> Item:
    """Compare one finished folder with its destination. Links point to content-addressed snapshots."""
    name, source = spec.name, spec.source
    wanted = skill_content(staged)
    item = Item(agent, name, "skill", dest, content=wanted)
    link_root = home / STATE / source.id / "linked" if source else linked_root(dist_dir)
    snapshot: Path | None = None
    target = link_target(dest) if dest.is_symlink() else None
    snapshot_agent = agent
    if target and target.parent.name != agent:
        # A shared skills directory has just one link. Reuse its agent only for
        # the same destination. check_items still rejects differing outputs.
        other = target.parent.name
        # A shared skill can still point to an agent removed from the target list.
        # For per-agent templates both outputs must be present in this plan.
        if (other in AGENT_INSTALL_REL and (spec.kind == "shared" or (other in spec.targets and other in agents))
                and location(home / AGENT_INSTALL_REL[other] / name) == location(dest)):
            snapshot_agent = other
    if mode == "symlink":
        identity = [source.owner(), wanted] if source else wanted
        snapshot = link_root / bundle_digest(identity) / snapshot_agent / name
        if source and snapshot.resolve() != snapshot:
            item.status, item.reason = CONFLICT, f"snapshot path contains a symbolic link: {snapshot}"
            return item
        if source and snapshot.exists() and marker(snapshot) != marker(staged):
            item.status, item.reason = CONFLICT, f"unexpected source record at {snapshot}"
            return item
        item.seen[snapshot] = describe(snapshot)

    # A missing snapshot has no marker. Only the exact destination derived from the
    # registered root, source ID, content, agent and name can be rebuilt in place.
    restore = bool(source and snapshot and target == snapshot and item.seen[snapshot] == ("nothing",))
    source_snapshot = bool(source and target and target.parent.parent.parent == link_root
                           and target.name == name and target.parent.name in AGENT_INSTALL_REL)
    if source_snapshot and target.parent.name != snapshot_agent:
        other = target.parent.name
        item.status = CONFLICT
        item.reason = f"link points to a snapshot for {other}. "
        if location(home / AGENT_INSTALL_REL[other] / name) != location(dest):
            item.reason += "Inspect the snapshot, move this link outside the skills directories and preview again"
        elif other not in spec.targets:
            item.reason += (f"{other} is not an eligible target. Separate the skills directories "
                            "or restore eligibility if both agents should receive this skill")
        else:
            item.reason += "Include both agents to compare their outputs or separate their skills directories"
        return item
    if source and target and not restore and not dest.exists():
        item.status = CONFLICT
        if source_snapshot:
            item.reason = ("missing snapshot does not match this build. Restore the original source revision "
                           "and symlink mode, or inspect and move the dangling link before retrying")
        else:
            item.reason = f"broken link to {target}. Inspect and move the link before retrying"
        return item
    adopting = False if restore else check_owner(item, source, adopt, snapshot_agent)
    if item.status == CONFLICT:
        return item

    if target:
        bundles = target.parent.parent  # <dist>, as earlier versions linked, or <dist>-linked/<hash>
        ours = target.parts[-2:] == (snapshot_agent, name) and (
            bundles == location(dist_dir) or bundles.parent == location(linked_root(dist_dir))
        )
        if source:
            ours = adopting or (source_snapshot and target.resolve() == target)
            if not ours:
                item.status, item.reason = CONFLICT, "link points outside this source's snapshots"
                return item
            if target != snapshot:
                item.seen[target] = describe(target)
        if restore:
            item.status, item.reason = UPDATE, "restore missing snapshot for this build"
        elif snapshot and target == location(snapshot) and snapshot.is_dir():
            item.status = UNCHANGED
        elif ours:
            item.status, item.reason = UPDATE, "" if snapshot else "replaces a link by a copy"
            if (target / MANAGED_MARKER).is_file():  # without it, this is a link to dist/, as earlier versions made
                _, changed = own_changes(target, wanted)
                if changed:
                    item.blocked_by(f"its linked copy {target} holds changes of yours: {name_some(changed)}", force, target)
        else:
            item.blocked_by(f"links to {target}", force)
    elif dest.is_dir() and (dest / MANAGED_MARKER).is_file():
        has_record, changed = own_changes(dest, wanted)
        if changed and not has_record:
            item.blocked_by("differs from this version and has no record of what was installed, so it may hold changes of yours", force)
        elif changed:
            item.blocked_by(f"holds changes of yours: {name_some(changed)}", force)
        elif snapshot:
            item.status, item.reason = UPDATE, "replaces a copy by a link"
        elif not adopting and skill_content(dest) == wanted and read_record(dest) == wanted:
            item.status = UNCHANGED
        else:
            item.status = UPDATE
            if not has_record:
                item.reason = "adds a record of what is installed"
    elif dest.exists():
        item.blocked_by("exists and was not installed by agent-skills", force)

    if adopting:
        item.status, item.reason = UPDATE, f"registers the existing installation under {source.id}"
    if snapshot and (problem := unusable_parent(snapshot)):
        item.status, item.reason = CONFLICT, problem
    elif snapshot and not restore and os.path.lexists(snapshot) and not (is_folder(snapshot) and skill_content(snapshot) == wanted):
        item.blocked_by(f"the linked copy {snapshot} was changed by hand", force, snapshot)

    def copy(new: Path) -> None:
        shutil.copytree(staged, new, symlinks=True)
        if source:
            new.chmod(0o700)

    def apply() -> None:
        if not snapshot:
            replace_path(item, copy)
            return
        if source:
            if snapshot.resolve() != snapshot:
                raise OSError("snapshot location changed during installation")
            (home / STATE).mkdir(mode=0o700, parents=True, exist_ok=True)
            link_root.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            link_root.mkdir(mode=0o700, exist_ok=True)
        if not is_folder(snapshot) or skill_content(snapshot) != wanted:
            replace_path(item, copy, path=snapshot)
        if restore:
            check_unchanged(dest, item.seen[dest])
            return
        if source and target and target != snapshot:
            check_unchanged(target, item.seen[target])
        replace_path(item, lambda new: new.symlink_to(snapshot))

    item.apply = apply
    return item


def linked_root(dist_dir: Path) -> Path:
    """Where symlink installs point. Kept apart from dist/, which every build rewrites."""
    return dist_dir.with_name(f"{dist_dir.name}-linked")


def install_skills(
    repo_root: Path,
    dist_dir: Path,
    home_dir: Path,
    overlay_dir: Path,
    mode: str | None = None,
    skill_filter: list[str] | None = None,
    agent_filter: list[str] | None = None,
    force: bool = False,
    dry_run: bool = False,
    no_build: bool = False,
    as_json: bool = False,
    source_id: str | None = None,
    all_sources: bool = False,
    adopt: bool = False,
) -> int:
    """Install skills for the given agents, or for those that this home already has a folder for."""
    available, inputs = catalog(repo_root, home_dir, source_id, all_sources)
    specs = select_skills(available, skill_filter)
    agents, not_found = choose_agents(home_dir, agent_filter)
    notes: dict[str, str] = {}
    if all_sources and not inputs:
        notes["sources"] = no_sources_note(home_dir)
    if not_found:
        notes["agents_not_found"] = f"No folder for {', '.join(not_found)} in {home_dir}; name them with --agents to set them up."
    unavailable: dict[str, list[str]] = {}
    for spec in specs:
        missing = [a for a in agents if a not in spec.targets]
        if spec.source and missing and agent_filter and (
                skill_filter or (source_id and not set(agents) <= set(spec.source.agents))):
            raise ValueError(f"{spec.source_id}/{spec.name} does not allow {', '.join(missing)}")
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
            build_checked(specs, built, agents)

        items: list[Item] = []
        for spec in specs:
            effective_mode = mode or (spec.source.mode if spec.source else "copy")
            for agent in (a for a in spec.targets if a in agents):
                src = built / agent / spec.name
                if not src.is_dir():
                    raise ValueError(f"{src} has not been built; run `make build`, or leave out --no-build")
                staged = stage / agent / spec.name
                shutil.copytree(src, staged, symlinks=True)
                if links := [rel for rel, entry in tree_entries(staged).items() if entry[0] not in ("file", "dir")]:
                    raise ValueError(f"{src / links[0]} is not a regular file, which no build produces; run `make build`")
                host_md = overlay_dir / spec.host_overlay / "host.md" if spec.host_overlay else None
                if host_md and host_md.is_file():
                    if effective_mode == "copy":
                        link = staged / "references" / "host.md"
                        link.parent.mkdir(exist_ok=True)
                        link.unlink(missing_ok=True)
                        link.symlink_to(os.path.realpath(host_md))
                        notes[f"overlay_{spec.name}"] = f"references/host.md of {spec.name} links to {host_md}."
                    else:
                        notes[f"overlay_{spec.name}"] = f"Symlink mode does not link references/host.md; the overlay is {host_md}."
                write_record(staged, spec.name, spec.source)

                dest = home_dir / AGENT_INSTALL_REL[agent] / spec.name
                skill = plan_skill(spec, agent, staged, dest, home_dir, dist_dir, effective_mode, force, adopt, agents)
                profiles = plan_profile_links(home_dir, agent, spec.name, Path("config/skills") / spec.name,
                                              dest, force, external=spec.source is not None)
                for item in [skill, *profiles]:
                    if source_id or all_sources:
                        item.source = spec.source_id
                    items.append(item)
        if (all_sources or source_id) and registered_sources(repo_root, home_dir) != [source for source, _ in inputs]:
            raise OSError("registered sources changed while planning")
        for source, before in inputs:
            if check_tree(source) != before:
                raise OSError(f"{source.id}: source changed while planning")
        return finish_plan(items, home_dir=home_dir, dry_run=dry_run, as_json=as_json, notes=notes)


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


def plan_rules(agent: str, text: str, dest: Path, private_hits: int, force: bool) -> Item:
    item = Item(agent, "rules", "rules", dest, content=text)
    if private_hits:
        item.status = CONFLICT
        item.reason = (
            f"{private_hits} private literal(s) in the rendered rules, which are sent to the {agent} vendor with "
            "every session; move them to the claude-only site rules"
        )
        return item
    state = "link" if dest.is_symlink() else rules_state(dest)
    if state == "link":
        # Never accept a link, whatever it shows now: through a link to another agent's rules, this
        # agent would later see content that is checked for the other agent only.
        item.blocked_by(f"is a link to {link_target(dest)}", force)
    elif state == "edited":
        item.blocked_by("was edited by hand since it was generated; put the change into rules/", force)
    elif state == "unmanaged":
        item.blocked_by("was not generated by agent-skills; put its content into rules/", force)
    elif state == "managed":
        item.status = UNCHANGED if dest.read_text(encoding="utf-8") == text else UPDATE

    def write(new: Path) -> None:
        new.write_text(text, encoding="utf-8")

    item.apply = lambda: replace_path(item, write)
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
    generated here, or a generated one edited since, unless --force is given."""
    agents, not_found = choose_agents(home_dir, agents)
    notes = {}
    if not_found:
        notes["agents_not_found"] = f"No folder for {', '.join(not_found)} in {home_dir}; name them with --agents to set them up."
    literals = private_literals(overlay_dir)
    items: list[Item] = []
    for agent in agents:
        text = render_rules(repo_root, overlay_dir, agent)
        dest = home_dir / RULES_INSTALL_REL[agent]
        hits = sum(lit.lower() in text.lower() for lit in literals) if agent in RULES_DENYLIST_CHECKED else 0
        items.append(plan_rules(agent, text, dest, hits, force))
        items += plan_profile_links(home_dir, agent, "rules", Path("config/AGENTS.md"), dest, force)
    return finish_plan(items, home_dir=home_dir, dry_run=dry_run, as_json=as_json, notes=notes)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--repo-root", type=Path)
    group.add_argument("--source", help="ID in the local sources.json registry")
    sub = parser.add_subparsers(dest="command", required=True)

    p_list = sub.add_parser("list", help="List declared skills")

    p_build = sub.add_parser("build", help="Build rendered per-agent skill bundles")
    p_build.add_argument("--dist", type=Path)
    p_build.add_argument("--skills", help="Comma-separated skill names")
    p_build.add_argument("--agents", help="Comma-separated target agents")

    p_val = sub.add_parser("validate", help="Validate built skill bundles")
    p_val.add_argument("--dist", type=Path)

    exit_help = "Exit status: 0 installed or installable, 1 a conflict or a failed write, 2 invalid arguments."
    force_help = f"Replace conflicts after backing them up in ~/{BACKUPS_REL}"
    overlay_help = "Your own settings (default: .config/agent-skills in the home)"
    agents_help = "Comma-separated target agents (default: those with a configuration folder in the home)"
    p_inst = sub.add_parser("install", help="Install skills into agent directories", epilog=exit_help)
    p_inst.add_argument("--dist", type=Path)
    p_inst.add_argument("--skills", help="Comma-separated skill names (default: all)")
    p_inst.add_argument("--agents", help=agents_help)
    p_inst.add_argument("--mode", choices=("copy", "symlink"),
                        help="link to a snapshot in <dist>-linked/ or in the registered source's local state")
    p_inst.add_argument("--overlay-dir", type=Path, help=overlay_help)
    p_inst.add_argument("--home", type=Path, default=Path.home())
    p_inst.add_argument("--force", action="store_true",
                        help=force_help + ". Registered sources still require the same owner and correct profile links")
    p_inst.add_argument("--dry-run", action="store_true", help="Show what would happen and change nothing")
    p_inst.add_argument("--no-build", action="store_true", help="Install what `build` left in dist/")
    p_inst.add_argument("--json", dest="as_json", action="store_true", help="Report as JSON")
    p_inst.add_argument("--adopt", action="store_true", help="Claim matching legacy copies or snapshots")
    for command in (p_list, p_val, p_inst):
        command.add_argument("--all-sources", action="store_true", help="Include all registered local sources")
        if command != p_inst:
            command.add_argument("--home", type=Path, default=Path.home())

    p_rb = sub.add_parser("build-rules", help="Render host-wide rules files into dist/rules/")
    p_rb.add_argument("--dist", type=Path)
    p_rb.add_argument("--agents", help="Comma-separated target agents")
    p_rb.add_argument("--overlay-dir", type=Path, help=overlay_help)

    p_ri = sub.add_parser("install-rules", help="Write host-wide rules files (CLAUDE.md, AGENTS.md)", epilog=exit_help)
    p_ri.add_argument("--agents", help=agents_help)
    p_ri.add_argument("--overlay-dir", type=Path, help=overlay_help)
    p_ri.add_argument("--home", type=Path, default=Path.home())
    p_ri.add_argument("--force", action="store_true", help=force_help)
    p_ri.add_argument("--dry-run", action="store_true", help="Show what would happen and change nothing")
    p_ri.add_argument("--json", dest="as_json", action="store_true", help="Report as JSON")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    repo_root = (args.repo_root or repo_root_default()).resolve()
    dist_dir = (getattr(args, "dist", None) or (repo_root / "dist")).resolve()
    settings_home = (getattr(args, "home", None) or Path.home()).resolve()
    overlay_dir = (getattr(args, "overlay_dir", None) or settings_home / ".config" / "agent-skills").expanduser().resolve()

    try:
        all_sources = getattr(args, "all_sources", False)
        registered = args.source is not None or all_sources
        if all_sources and (args.repo_root or args.source is not None):
            raise ValueError("--all-sources cannot be combined with --repo-root or --source")
        if registered and (args.command not in ("list", "validate", "install") or args.source == ""
                           or getattr(args, "dist", None) or getattr(args, "no_build", False)):
            raise ValueError("registered sources require list, validate or install without --dist or --no-build")
        if getattr(args, "adopt", False) and not registered:
            raise ValueError("--adopt needs --source or --all-sources")
        if args.command == "list" or (args.command == "validate" and registered):
            specs, inputs = catalog(repo_root, settings_home, args.source, all_sources)
            if all_sources and not inputs:
                print(no_sources_note(settings_home), file=sys.stderr)
        if args.command == "list":
            for spec in specs:
                overlay = f" overlay={spec.host_overlay}" if spec.host_overlay else ""
                prefix = f"{spec.source_id}\t" if registered else ""
                print(f"{prefix}{spec.name}\t{spec.kind}\t{','.join(spec.targets)}{overlay}")
            return 0

        if args.command == "build":
            skills = parse_csv_arg(args.skills)
            agents = parse_csv_arg(args.agents, SUPPORTED_AGENTS)
            built = build_skills(repo_root, dist_dir, skill_filter=skills, agent_filter=agents)
            for path in built:
                print(f"BUILT {path}")
            return 0

        if args.command == "validate":
            if registered:
                with tempfile.TemporaryDirectory(prefix="agent-skills-") as tmp:
                    count = build_checked(specs, Path(tmp), None)
            else:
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
                overlay_dir=overlay_dir,
                mode=args.mode,
                skill_filter=skills,
                agent_filter=agents,
                force=args.force,
                dry_run=args.dry_run,
                no_build=args.no_build,
                as_json=args.as_json,
                source_id=args.source,
                all_sources=all_sources,
                adopt=args.adopt,
            )

        if args.command == "build-rules":
            agents = parse_csv_arg(args.agents, SUPPORTED_AGENTS) or list(SUPPORTED_AGENTS)
            for path in build_rules(repo_root, overlay_dir, dist_dir, agents):
                print(f"BUILT {path}")
            return 0

        if args.command == "install-rules":
            agents = parse_csv_arg(args.agents, SUPPORTED_AGENTS)
            return install_rules(
                repo_root=repo_root,
                home_dir=args.home.resolve(),
                overlay_dir=overlay_dir,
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
