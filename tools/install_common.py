"""Shared by the installers: look at every destination first, then write.

An installer describes each destination as an Item without writing anything. `finish_plan` reports
the items and applies them only if none is a conflict. Whatever `--force` replaces is copied to a
private backup folder before the first write.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
import hashlib
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import time
from typing import Callable

NEW, UNCHANGED, UPDATE, CONFLICT = "new", "unchanged", "update", "conflict"
IGNORED_NAMES = {"__pycache__", ".DS_Store"}
BACKUPS_REL = Path(".local/state/agent-skills/backups")


@dataclass
class Item:
    """One destination: what is there now, and how to bring it up to date."""

    agent: str
    name: str
    kind: str
    path: Path
    status: str = NEW
    reason: str = ""
    apply: Callable[[], None] | None = None
    content: object = None  # what `path` will hold, to compare items that turn out to be the same place
    save: list[Path] = field(default_factory=list)  # copied to the backup folder before anything is written
    source: str | None = None
    seen: dict[Path, tuple] = field(default_factory=dict, init=False)  # what the decision was based on

    def __post_init__(self) -> None:
        self.seen[self.path] = describe(self.path)

    def write(self) -> None:
        """Carry the item out, unless somebody changed the destination since it was checked."""
        for path, before in self.seen.items():
            check_unchanged(path, before)
        self.apply()

    def blocked_by(self, why: str, force: bool, path: Path | None = None) -> None:
        """Record that `path` (default: the destination) holds something that is not ours to replace."""
        path = path or self.path
        self.save.append(path)
        self.seen.setdefault(path, describe(path))
        self.status = UPDATE if force else CONFLICT
        advice = "--force replaces it and keeps a copy" if force else "move it away, or pass --force to replace it and keep a copy"
        self.reason = "; ".join(filter(None, [self.reason, f"{why} ({advice})"]))


def describe(path: Path, caches: bool = False) -> tuple:
    """Describe what is at `path` for comparison. Links are described, not followed."""
    if path.is_symlink():
        return ("link", os.readlink(path))
    if path.is_dir():
        return ("dir", tree_entries(path, caches=caches))
    if path.is_file():
        return ("file", bool(path.stat().st_mode & 0o100), hashlib.sha256(path.read_bytes()).hexdigest())
    return ("special",) if os.path.lexists(path) else ("nothing",)


def tree_entries(root: Path, prefix: str = "", caches: bool = False) -> dict[str, tuple]:
    """Describe a folder's content, by default without the caches that running it leaves behind."""
    entries: dict[str, tuple] = {}
    for entry in sorted(os.scandir(root), key=lambda e: e.name):
        rel = prefix + entry.name
        if entry.is_dir(follow_symlinks=False):
            below = tree_entries(Path(entry.path), f"{rel}/", caches)
            if below or caches or entry.name not in IGNORED_NAMES:  # a cache folder may hold a file of the user's
                entries[rel] = ("dir",)
                entries.update(below)
        elif caches or not (entry.name in IGNORED_NAMES or entry.name.endswith(".pyc")):
            entries[rel] = describe(Path(entry.path))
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


class InstalledWithChanges(OSError):
    """The replacement is live, but the previous folder must be retained."""


def check_unchanged(path: Path, expected: tuple) -> None:
    if describe(path) != expected:
        raise OSError(f"{path} was changed by something else during the installation")


def replace_path(item: Item, create: Callable[[Path], None], *, path: Path | None = None) -> None:
    """Create the new version next to `dest`, then swap it in. A failure or an interrupt keeps the old version."""
    dest = path if path is not None else item.path
    expected = item.seen[dest]
    dest.parent.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix=f".{dest.name}.", dir=dest.parent))
    new, old = work / "new", work / "old"
    installed = False
    try:
        create(new)
        # Copying can take time. Even --force only backed up what we saw at preflight.
        check_unchanged(dest, expected)
        # A file or link is replaced in one step. A folder has to be moved out of the way first.
        if expected[0] != "nothing" and (expected[0] == "dir" or is_folder(new)):
            os.rename(dest, old)
            # Check the actual directory we moved, including saves just before the rename.
            if describe(old) != expected:
                raise OSError(f"{dest} was changed by something else during the installation")
            if os.path.lexists(dest):
                raise OSError(f"{dest} was recreated during the installation")
        os.rename(new, dest)
        installed = True
    finally:
        if os.path.lexists(old):
            try:
                if installed:
                    # An editor may still have had a file in the old tree open.
                    check_unchanged(old, expected)
                elif os.path.lexists(dest):
                    raise OSError(f"{dest} is in use")
                else:
                    os.rename(old, dest)
            except OSError as err:
                # Leave the work folder intact if we cannot safely put the original back.
                if installed and dest == item.path:
                    raise InstalledWithChanges(f"{err}. New version installed. Previous contents kept at {old}") from err
                raise OSError(f"{err}. Previous contents kept at {old}") from err
        remove_folder(work)


def remove_folder(root: Path) -> None:
    for folder, _, _ in os.walk(root):
        os.chmod(folder, 0o700)  # A read-only folder must not block the removal.
    shutil.rmtree(root)


def is_folder(path: Path) -> bool:
    return path.is_dir() and not path.is_symlink()


def location(path: Path) -> Path:
    """Where `path` really is: links in its parent folders are followed, a link at `path` itself is not."""
    return Path(os.path.realpath(path.parent)) / path.name


def link_target(link: Path) -> Path:
    return location(link.parent / os.readlink(link))


def name_some(names: list[str]) -> str:
    return ", ".join(names[:5]) + (f" and {len(names) - 5} more" if len(names) > 5 else "")


def save_copies(paths: list[Path], backup_dir: Path) -> None:
    """Copy each path to <backup_dir>/<absolute path>. Leaves no backup behind unless every copy is complete."""
    backup_dir.parent.mkdir(parents=True, exist_ok=True)
    backup_dir.mkdir(mode=0o700)
    try:
        for path in paths:
            copy = Path(f"{backup_dir}{path}")
            copy.parent.mkdir(parents=True, exist_ok=True)
            if is_folder(path):
                shutil.copytree(path, copy, symlinks=True)
            else:
                shutil.copy2(path, copy, follow_symlinks=False)
            if describe(copy, caches=True) != describe(path, caches=True):
                raise OSError(f"the copy of {path} is not complete")
    except BaseException:
        remove_folder(backup_dir)
        raise


def check_items(items: list[Item], backups: Path) -> None:
    """Turn items into conflicts that could not be written, or that want different content in one place."""
    first_at: dict[Path, Item] = {}
    for item in items:
        if item.status in (NEW, UPDATE):
            problem = unusable_parent(item.path)
            if not problem and item.save and (problem := unusable_parent(backups / "x")):
                problem = f"no copy of it can be kept: {problem}"
            if problem:
                item.status, item.reason = CONFLICT, problem
        if item.status == CONFLICT or item.apply is None:
            continue
        # Folders of different agents or profiles can be one and the same through a symlink.
        first = first_at.setdefault(location(item.path), item)
        if first is not item and first.content == item.content:
            item.status, item.reason, item.save = UNCHANGED, f"is the same place as {first.path}", []
        elif first is not item:
            item.status = CONFLICT
            item.reason = f"is the same place as {first.path}, which needs different content"


def finish_plan(
    items: list[Item], *, home_dir: Path, dry_run: bool, as_json: bool, notes: dict[str, str] | None = None
) -> int:
    """Report the plan and, unless it is a preview or has a conflict, carry it out.

    Returns 0 if everything is or could be installed, else 1.
    """
    notes = dict(notes or {})
    backups = home_dir / BACKUPS_REL
    check_items(items, backups)
    conflicts = sum(i.status == CONFLICT for i in items)
    todo = [i for i in items if i.status in (NEW, UPDATE)]
    to_save = [path for i in todo for path in i.save]
    backup_dir: Path | None = None
    failure = None
    applied = 0
    if to_save and not conflicts and dry_run:
        notes["backup"] = f"Copies of what --force replaces would be kept in {backups}."
    if not conflicts and not dry_run:
        try:
            if to_save:
                stamp, n = time.strftime("%Y%m%dT%H%M%S"), 1
                backup_dir = backups / stamp
                while os.path.lexists(backup_dir):
                    n += 1
                    backup_dir = backups / f"{stamp}-{n}"
                save_copies(to_save, backup_dir)
                notes["backup"] = f"Copies of what was replaced: {backup_dir}"
            for item in todo:
                item.write()
                applied += 1
        except OSError as err:
            if to_save and "backup" not in notes:
                failure = f"no copy of what --force replaces could be kept, so nothing was changed: {err}"
                backup_dir = None
            else:
                failure = f"{todo[applied].path}: {err}"
                if isinstance(err, InstalledWithChanges):
                    applied += 1

    ok = not conflicts and failure is None
    counts = Counter(i.status for i in items)
    if as_json:
        report = {
            "ok": ok,
            "dry_run": dry_run,
            "written": applied,
            "backup": str(backup_dir) if backup_dir else None,
            "counts": {s: counts[s] for s in (NEW, UPDATE, UNCHANGED, CONFLICT)},
            "items": [
                {"agent": i.agent, "name": i.name, "kind": i.kind, "status": i.status, "path": str(i.path),
                 "reason": i.reason, **({"source": i.source} if i.source else {})}
                for i in items
            ],
            "notes": notes,
        }
        if failure:
            report["error"] = failure
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0 if ok else 1

    for i in items:
        label = i.name if i.kind != "profile-link" else f"{i.name} (profile)"
        if i.source:
            label = f"{i.source}/{label}"
        print(f"{i.status:<10} {i.agent:<7} {label:<28} {i.path}")
        if i.reason:
            print(f"{'':<11}{i.reason}")
    for note in notes.values():
        print(note)
    sys.stdout.flush()  # the result comes last, also when both streams go to one file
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
