#!/usr/bin/env python3
"""Two sessions want the same resource: conflict, release, and claim again.

Run it from a checkout. Nothing has to be installed, and no agent or model is called:

    python3 -B examples/hub-demo/demo.py

Every step runs the real CLI in its own process against a temporary database. The exit status
is 0 only if every step behaved as described. Lease tokens are never printed.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import time

REPO_ROOT = Path(__file__).resolve().parents[2]
SCOPE = "resource:shared-notes"
EXIT_CONFLICT = 11


class DemoError(Exception):
    """A step did not behave as the demo describes."""


class Demo:
    def __init__(self, state_dir: Path) -> None:
        # Ignore the user's own hub settings, so the demo can never touch the real database.
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("AGENT_HUB_")}
        self.env.update(
            AGENT_HUB_STATE_DIR=str(state_dir),
            AGENT_HUB_DISABLE_AUTO_BACKUP="1",
            PYTHONDONTWRITEBYTECODE="1",
            PYTHONPATH=str(REPO_ROOT),
        )
        self.ids: dict[str, str] = {}

    def hub(self, *args: str, exit_code: int = 0, show: bool = True) -> dict:
        """Run one CLI command and return its data. `$TASK_A` and `$TASK_B` stand for the task IDs."""
        shown = "agent-hub " + " ".join(a if a in self.ids else shlex.quote(a) for a in args)
        if show:
            print(f"   $ {shown}")
        proc = subprocess.run(
            [sys.executable, "-B", "-m", "agent_hub", *(self.ids.get(a, a) for a in args)],
            env=self.env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=60,
        )
        try:
            out = json.loads(proc.stdout)
        except ValueError:
            reason = (proc.stderr.strip().splitlines() or ["no output"])[-1]
            raise DemoError(f"`{shown}` gave no result: {reason}") from None
        if proc.returncode != exit_code:
            # Name the error only: the full output of a claim contains its lease token.
            detail = f"{out['code']} {out.get('error', '')}".strip()
            raise DemoError(f"`{shown}` ended with exit {proc.returncode}, expected {exit_code}: {detail}")
        return out

    def run(self) -> None:
        self.hub("init", show=False)

        step("1. Each session creates its own task.")
        for name, title, agent in (("$TASK_A", "Update the notes", "claude"), ("$TASK_B", "Sort the notes", "codex")):
            out = self.hub("task", "create", "--project", "demo", "--title", title, "--actor", agent)
            self.ids[name] = out["data"]["task_id"]
            result(f"created {name[1:]}")

        claim_a = ("task", "claim", "$TASK_A", "--agent", "claude", "--session", "s1", "--scope", SCOPE)
        claim_b = ("task", "claim", "$TASK_B", "--agent", "codex", "--session", "s2", "--scope", SCOPE)

        step("2. claude claims its task together with the shared resource.")
        lease_end_ms = self.hub(*claim_a)["data"]["lease_expires_at_ms"]
        result(f"OK: claude holds {SCOPE}")

        step("3. codex wants the same resource while claude is still working.")
        out = self.hub(*claim_b, exit_code=EXIT_CONFLICT)
        expect(out["code"] == "E_LOCK_CONFLICT", f"expected E_LOCK_CONFLICT, got {out['code']}")
        result(f"refused with exit {EXIT_CONFLICT}, {out['code']}: held by {out['data']['conflict']['owner_agent']}")

        step("4. claude finishes its task, which releases the resource.")
        self.hub("task", "transition", "$TASK_A", "--to", "done", "--actor", "claude", "--session", "s1")
        result("OK: released")

        step("5. codex tries again and gets it, long before claude's lease would have expired.")
        self.hub(*claim_b)
        expect(time.time() * 1000 < lease_end_ms, "the first lease expired, so this did not show an early release")
        result(f"OK: codex holds {SCOPE}")

        step("6. codex finishes too. Nothing stays locked.")
        self.hub("task", "transition", "$TASK_B", "--to", "done", "--actor", "codex", "--session", "s2")
        locks = self.hub("lock", "list")["data"]
        expect(locks == [], f"{len(locks)} lock(s) left")
        result("OK: 0 locks held")


def step(text: str) -> None:
    print(f"\n{text}")


def result(text: str) -> None:
    print(f"   -> {text}")


def expect(condition: bool, message: str) -> None:
    if not condition:
        raise DemoError(message)


def main() -> int:
    if sys.version_info < (3, 10):
        print("This demo needs Python 3.10 or later.", file=sys.stderr)
        return 1
    print("Two sessions, one shared resource. The names claude and codex are only labels here.")
    try:
        with tempfile.TemporaryDirectory(prefix="agent-hub-demo-") as tmp:
            Demo(Path(tmp) / "state").run()
    except DemoError as exc:
        sys.stdout.flush()
        print(f"\nDEMO FAILED: {exc}", file=sys.stderr)
        return 1
    print("\nDemo passed. The temporary database has been removed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
