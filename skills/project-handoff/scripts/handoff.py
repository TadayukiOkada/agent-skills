"""Preview a project handoff from local site reports. Never execute any suggested actions."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import subprocess


def stop(reason, *, fallback=False):
    return {"state": "fallback" if fallback else "hold", "reason": reason,
            "read_order": [], "live_checked": False}


def assemble(show, check, intent):
    """Keep paths from the dispatcher verbatim. Never infer a replacement checkout."""
    if not all(isinstance(report, dict) and report.get("version") == 1
               and report.get("live_checked") is False for report in (show, check)):
        return stop("unrecognized report")
    for report in (show, check):
        checks = report.get("checks")
        if not isinstance(checks, list) or not checks or any(
                not isinstance(item, dict) or item.get("required") is not False and item.get("status") != "ok"
                for item in checks):
            return stop("required check failed or unknown")
    for field in ("project", "roots", "read_order", "guidance"):
        if field not in show or show[field] != check.get(field):
            return stop("project reports disagree on " + field)
    if not isinstance(show["guidance"], list) or not all(isinstance(note, str) for note in show["guidance"]):
        return stop("invalid project guidance")
    roots, paths = show["roots"], show["read_order"]
    if (not show["project"] or not isinstance(roots, dict) or not roots.get("workspace")
            or not isinstance(roots.get("candidates"), list) or "checkout" not in roots
            or not isinstance(paths, list) or not paths or not all(
                isinstance(path, str) and Path(path).is_absolute() for path in paths)):
        return stop("incomplete project report")
    for report in (show, check):
        evidence = {item.get("source") for item in report["checks"] if isinstance(item.get("source"), str) and item.get("id") in
                    ("document.exists", "handoff.exists") and item.get("status") == "ok"}
        if not set(paths) <= evidence:
            return stop("required path unverified")
    h = check.get("handoff")
    if not isinstance(h, dict) or not isinstance(show.get("handoff"), dict):
        return stop("missing handoff metadata")
    if any(h.get(k) != show["handoff"].get(k) for k in ("mode", "path")):
        return stop("handoff selection changed")
    if h.get("mode") and (h.get("path") not in paths or type(h.get("last_line")) is not int):
        return stop("handoff position unverified")
    if intent == "resume" and not roots.get("checkout") and roots.get("candidates"):
        return stop("select an implementation checkout using --from")
    scope = {
        "check": "Read and report only. Leave pending decisions and files unchanged.",
        "resume": "Check the target task and instructions. Hold only work affected by conflicting sources.",
        "close": "Record changes only. Hold cleanup without recovery evidence. Mark unmeasured state unknown.",
    }[intent]
    return dict(state="reference", intent=intent, scope=scope, project=show["project"], roots=roots,
                read_order=paths, guidance=show["guidance"], handoff=h, live_checked=False,
                warnings=[item for item in check["checks"] if item.get("status") == "warn"])


def preview(intent, location):
    def call(*args):
        return subprocess.run(["site", "project", *args], text=True, capture_output=True,
                              stdin=subprocess.DEVNULL, timeout=60)
    try:
        capability = call()
    except FileNotFoundError:
        return stop("site not installed", fallback=True)
    except (OSError, subprocess.TimeoutExpired):
        return stop("dispatcher unavailable")
    if capability.returncode == 3 or (capability.returncode == 2 and
                                      "unknown capability 'project'" in capability.stderr):
        return stop("project extension unavailable", fallback=True)
    if capability.returncode:
        return stop("project discovery failed")
    reports = []
    for operation in ("show", "check"):
        try:
            proc = call(operation, "--from", str(location), "--json")
            if proc.returncode:
                return stop(operation + " failed; inspect required checks")
            reports.append(json.loads(proc.stdout))
        except (OSError, subprocess.TimeoutExpired, ValueError):
            return stop(operation + " did not produce a usable report")
    return assemble(*reports, intent)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("intent", choices=("check", "resume", "close"))
    parser.add_argument("--from", dest="location", required=True, type=Path)
    args = parser.parse_args()
    result = preview(args.intent, args.location)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    raise SystemExit(0 if result["state"] == "reference" else 1)
