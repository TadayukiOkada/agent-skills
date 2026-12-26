"""Exercise the handoff helper without any real site commands or project files."""
import importlib.util
import json
from pathlib import Path
import subprocess
import unittest
from unittest.mock import patch

SKILL = Path(__file__).resolve().parents[1] / "skills" / "project-handoff"
spec = importlib.util.spec_from_file_location("handoff", SKILL / "scripts" / "handoff.py")
helper = importlib.util.module_from_spec(spec)
spec.loader.exec_module(helper)


def report():
    paths = ["/demo/START", "/linked tree/RULES", "/demo/H"]
    return dict(version=1, project="demo", live_checked=False,
                roots=dict(workspace="/demo", checkout="/linked tree", registered="/source",
                           candidates=["/source"]),
                read_order=paths, guidance=["review the branch ledger"],
                handoff=dict(path=paths[-1], mode="fixed", last_line=19),
                checks=[dict(id="document.exists", source=p, status="ok", required=True) for p in paths])


class ProjectHandoffTests(unittest.TestCase):
    def test_preview_keeps_paths_and_only_runs_discovery(self):
        calls = []

        def run(cmd, **kwargs):
            calls.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, json.dumps(report()), "")

        with patch.object(subprocess, "run", side_effect=run):
            result = helper.preview("resume", "/linked tree")
        self.assertEqual(calls, [["site", "project"]] + [
            ["site", "project", op, "--from", "/linked tree", "--json"] for op in ("show", "check")])
        self.assertEqual(result["state"], "reference")
        for key in ("read_order", "roots", "guidance", "handoff"):
            self.assertEqual(result[key], report()[key])
        self.assertFalse(result["live_checked"])

    def test_hold_on_conflict_denial_or_incomplete_evidence(self):
        for change in ({"project": "other"}, {"read_order": ["/other"]}, {"checks": []},
                       {"roots": {}}, {"handoff": {}}, {"guidance": []},
                       {"checks": report()["checks"] + [dict(required=True, status="unknown")]}):
            with self.subTest(change=change):
                result = helper.assemble(report(), report() | change, "check")
                self.assertEqual(result["state"], "hold")
                self.assertFalse(result["read_order"])

    def test_discovery_failure_vs_access_denied(self):
        ok = subprocess.CompletedProcess([], 0, json.dumps(report()), "")
        refused = subprocess.CompletedProcess([], 1, "private text", "")
        unavailable = subprocess.CompletedProcess([], 3, "", "")
        for sequence, state in (([FileNotFoundError()], "fallback"), ([unavailable], "fallback"),
                                ([ok, ok, refused], "hold"), ([ok, unavailable], "hold"),
                                ([ok, FileNotFoundError()], "hold")):
            with patch.object(subprocess, "run", side_effect=sequence):
                result = helper.preview("close", "/demo")
            self.assertEqual(result["state"], state)
            self.assertNotIn("private text", json.dumps(result))

    def test_workspace_candidates_are_not_selected(self):
        data = report()
        data["roots"].update(checkout=None, candidates=["/one", "/two"])
        self.assertEqual(helper.assemble(data, data, "resume")["state"], "hold")
        self.assertEqual(helper.assemble(data, data, "check")["state"], "reference")
