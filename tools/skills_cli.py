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
import time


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
            raise ValueError(f"unsupported value(s): {', '.join(unknown)}")
    return items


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
    specs = discover_skills(repo_root)
    if skill_filter is not None:
        known = {s.name for s in specs}
        missing = [s for s in skill_filter if s not in known]
        if missing:
            raise ValueError(f"unknown skill(s): {', '.join(missing)}")
        specs = [s for s in specs if s.name in skill_filter]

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


def validate_dist(dist_dir: Path) -> int:
    if not dist_dir.is_dir():
        raise ValueError(f"dist directory does not exist: {dist_dir}")
    checked = 0
    with tempfile.TemporaryDirectory() as tmp_cache:
        cache_dir = Path(tmp_cache)
        for agent_dir in sorted(dist_dir.iterdir(), key=lambda p: p.name):
            if not agent_dir.is_dir() or agent_dir.name not in SUPPORTED_AGENTS:
                continue
            for skill_dir in sorted(agent_dir.iterdir(), key=lambda p: p.name):
                if not skill_dir.is_dir():
                    continue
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


def is_managed_destination(dest: Path, dist_dir: Path) -> bool:
    if dest.is_symlink():
        try:
            dest.resolve().relative_to(dist_dir.resolve())
            return True
        except ValueError:
            return False
    return dest.is_dir() and (dest / MANAGED_MARKER).is_file()


def remove_existing_path(path: Path) -> None:
    if path.is_symlink() or path.is_file():
        path.unlink()
    elif path.is_dir():
        shutil.rmtree(path)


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
) -> int:
    if not no_build:
        build_skills(repo_root, dist_dir, skill_filter=skill_filter, agent_filter=agent_filter)

    specs = {s.name: s for s in discover_skills(repo_root)}
    allowed_agents = agent_filter or list(SUPPORTED_AGENTS)
    allowed_skills = set(skill_filter) if skill_filter else set(specs)

    blocked = False
    for skill_name in sorted(allowed_skills):
        spec = specs[skill_name]
        for agent in spec.targets:
            if agent not in allowed_agents:
                continue
            src = dist_dir / agent / skill_name
            if not src.is_dir():
                raise ValueError(f"built skill directory missing: {src}")
            dest = home_dir / AGENT_INSTALL_REL[agent] / skill_name
            exists = dest.exists() or dest.is_symlink()
            managed = is_managed_destination(dest, dist_dir) if exists else False

            if exists and not managed and not force:
                msg = f"REFUSED (unmanaged existing path; pass --force to replace): {dest}"
                if dry_run:
                    print(msg)
                    continue
                print(msg, file=sys.stderr)
                blocked = True
                continue

            action = "WOULD INSTALL" if dry_run else "INSTALLED"
            print(f"{action} [{mode}] {src} -> {dest}")
            if not dry_run:
                dest.parent.mkdir(parents=True, exist_ok=True)
                if exists:
                    remove_existing_path(dest)
                if mode == "symlink":
                    dest.symlink_to(src.resolve())
                else:
                    shutil.copytree(src, dest, symlinks=True)
                    (dest / MANAGED_MARKER).write_text(f"{skill_name}\n", encoding="utf-8")

            if spec.host_overlay:
                host_md = overlay_dir / spec.host_overlay / "host.md"
                if host_md.is_file():
                    if mode == "copy":
                        link_path = dest / "references" / "host.md"
                        print(f"  {'WOULD LINK' if dry_run else 'LINKED'} overlay {link_path} -> {host_md}")
                        if not dry_run:
                            link_path.parent.mkdir(parents=True, exist_ok=True)
                            if link_path.exists() or link_path.is_symlink():
                                link_path.unlink()
                            link_path.symlink_to(host_md.resolve())
                    else:
                        print(f"  NOTE: symlink mode skips writing references/host.md into dist/; overlay lives at {host_md}")

            if agent == "agy":
                profiles_root = home_dir / ".local" / "share" / "agy-profiles"
                for acct in ("primary", "secondary"):
                    gemini_dir = profiles_root / acct / ".gemini"
                    if not gemini_dir.is_dir():
                        continue
                    profile_link = gemini_dir / "config" / "skills" / skill_name
                    p_exists = profile_link.exists() or profile_link.is_symlink()
                    if p_exists and not profile_link.is_symlink() and not force:
                        msg = f"  REFUSED profile link (non-symlink exists; pass --force): {profile_link}"
                        if dry_run:
                            print(msg)
                            continue
                        print(msg, file=sys.stderr)
                        blocked = True
                        continue
                    print(f"  {'WOULD LINK' if dry_run else 'LINKED'} profile {profile_link} -> {dest}")
                    if not dry_run:
                        profile_link.parent.mkdir(parents=True, exist_ok=True)
                        if p_exists:
                            remove_existing_path(profile_link)
                        profile_link.symlink_to(dest)

    return 1 if blocked else 0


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
AGY_PROFILES = ("primary", "secondary")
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
    if not path.exists():
        return "absent"
    text = path.read_text(encoding="utf-8")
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


def install_rules(
    repo_root: Path,
    home_dir: Path,
    overlay_dir: Path,
    agents: list[str],
    force: bool,
    dry_run: bool,
) -> int:
    """Write each agent's host-wide rules file. Refuses to replace a file that was not
    generated here, or a generated one edited since, unless --force (then it keeps a copy)."""
    blocked = False
    stamp = time.strftime("%Y%m%dT%H%M%S")
    literals = private_literals(overlay_dir)
    for agent in agents:
        text = render_rules(repo_root, overlay_dir, agent)
        dest = home_dir / RULES_INSTALL_REL[agent]
        if agent in RULES_DENYLIST_CHECKED:
            hits = sum(1 for lit in literals if lit.lower() in text.lower())
            if hits:
                print(f"REFUSED {dest}: {hits} private literal(s) in the rendered rules; it is sent to the "
                      f"{agent} vendor with every session. Move them to the claude-only site rules.", file=sys.stderr)
                blocked = True
                continue
        state = rules_state(dest)
        if state in ("unmanaged", "edited") and not force:
            why = "not generated by agent-skills" if state == "unmanaged" else "edited by hand since it was generated"
            msg = f"REFUSED {dest}: {why}; move its content into rules/ or pass --force (keeps a copy)"
            print(msg, file=sys.stderr if not dry_run else sys.stdout)
            blocked = blocked or not dry_run
            continue
        if state != "absent" and dest.read_text(encoding="utf-8") == text:
            print(f"UNCHANGED {dest}")
        else:
            backup = dest.with_name(f"{dest.name}.before-agent-skills-{stamp}") if state in ("unmanaged", "edited") else None
            print(f"{'WOULD WRITE' if dry_run else 'WROTE'} {dest} ({state}){f'; copy at {backup}' if backup else ''}")
            if not dry_run:
                dest.parent.mkdir(parents=True, exist_ok=True)
                if backup:
                    shutil.copy2(dest, backup)
                tmp = dest.with_name(dest.name + ".tmp")
                tmp.write_text(text, encoding="utf-8")
                os.replace(tmp, dest)
        if agent == "agy":
            for acct in AGY_PROFILES:
                gemini_dir = home_dir / ".local" / "share" / "agy-profiles" / acct / ".gemini"
                if not gemini_dir.is_dir():
                    continue
                link = gemini_dir / "config" / "AGENTS.md"
                if link.is_symlink() and link.resolve() == dest.resolve():
                    continue
                if (link.exists() or link.is_symlink()) and not link.is_symlink() and not force:
                    msg = f"  REFUSED profile link (a file exists; pass --force): {link}"
                    print(msg, file=sys.stderr if not dry_run else sys.stdout)
                    blocked = blocked or not dry_run
                    continue
                print(f"  {'WOULD LINK' if dry_run else 'LINKED'} profile {link} -> {dest}")
                if not dry_run:
                    link.parent.mkdir(parents=True, exist_ok=True)
                    if link.exists() or link.is_symlink():
                        if not link.is_symlink():
                            shutil.copy2(link, link.with_name(f"AGENTS.md.before-agent-skills-{stamp}"))
                        link.unlink()
                    link.symlink_to(dest)
    return 1 if blocked else 0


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

    p_inst = sub.add_parser("install", help="Install built skills into agent directories")
    p_inst.add_argument("--dist", type=Path)
    p_inst.add_argument("--skills", help="Comma-separated skill names")
    p_inst.add_argument("--agents", help="Comma-separated target agents")
    p_inst.add_argument("--mode", choices=("copy", "symlink"), default="copy")
    p_inst.add_argument("--overlay-dir", type=Path, default=Path.home() / ".config" / "agent-skills")
    p_inst.add_argument("--home", type=Path, default=Path.home())
    p_inst.add_argument("--force", action="store_true")
    p_inst.add_argument("--dry-run", action="store_true")
    p_inst.add_argument("--no-build", action="store_true")

    p_rb = sub.add_parser("build-rules", help="Render host-wide rules files into dist/rules/")
    p_rb.add_argument("--dist", type=Path)
    p_rb.add_argument("--agents", help="Comma-separated target agents")
    p_rb.add_argument("--overlay-dir", type=Path, default=Path.home() / ".config" / "agent-skills")

    p_ri = sub.add_parser("install-rules", help="Write host-wide rules files (CLAUDE.md, AGENTS.md)")
    p_ri.add_argument("--agents", help="Comma-separated target agents")
    p_ri.add_argument("--overlay-dir", type=Path, default=Path.home() / ".config" / "agent-skills")
    p_ri.add_argument("--home", type=Path, default=Path.home())
    p_ri.add_argument("--force", action="store_true")
    p_ri.add_argument("--dry-run", action="store_true")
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
            count = validate_dist(dist_dir)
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
            )

        if args.command == "build-rules":
            agents = parse_csv_arg(args.agents, SUPPORTED_AGENTS) or list(SUPPORTED_AGENTS)
            for path in build_rules(repo_root, args.overlay_dir.expanduser().resolve(), dist_dir, agents):
                print(f"BUILT {path}")
            return 0

        if args.command == "install-rules":
            agents = parse_csv_arg(args.agents, SUPPORTED_AGENTS) or list(SUPPORTED_AGENTS)
            return install_rules(
                repo_root=repo_root,
                home_dir=args.home.resolve(),
                overlay_dir=args.overlay_dir.expanduser().resolve(),
                agents=agents,
                force=args.force,
                dry_run=args.dry_run,
            )
    except ValueError as err:
        print(f"error: {err}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
