## Model Tiers and Worker Choice

`agentiac` has no cloud quota and keeps data local. Prefer local workers first
for easy, routine, and bounded medium work so cloud quota stays available for
hard reasoning and cross-vendor reviews. Choose the tier by difficulty, not by
confidentiality: the orchestrating agent is usually a cloud model itself, so
confidential (unpublishable) code may go to cloud workers. Only local-only data
(`site confidential check --for agents` exits 1: customer data, credentials,
detailed traces) is limited to local workers.

| Tier | Typical task | First choice | Fallback |
| --- | --- | --- | --- |
| **Easy** | File summaries/search, mechanical edits, boilerplate, simple tests, log triage, anything local-only | `agentiac` (host-preferred local alias) | Light cloud model only if local gateway is down or task exceeds it |
| **Medium** | Clear-spec feature or bug fix, moderate review, research question | Host-preferred fast local worker when available; otherwise standard cloud model | Escalate one tier to another vendor |
| **Hard** | Design decisions, subtle bugs, concurrency/security, large refactors, pre-merge review | High-effort cross-vendor cloud model | Alternate cloud vendor at the same tier |
| **Very hard** | Hard-tier failures/disagreements, long-lived architecture, high-stakes final review | Top-tier reasoning model | Query **both** external cloud vendors and compare |

**Do not compete with your own GPU jobs.** While you have GPU compute running or
planned on a host (calibration, training, inference servers, notebook kernels),
do not delegate to any local model served on that same host, and do not ask to
claim it. Use a local alias on another host for local-only work, or a cloud
worker for the rest, and switch back only after your GPU job has ended and
been cleaned up. This also applies when another session of yours owns the job.
The host overlay maps local aliases to hosts.

**Vendors change the models they offer.** Do not carry model ids in rules or
notes: name a tier, and keep the ids in `model_tiers` of the host `config.json`
(`{"agy": {"hard": ["model-a", "model-b"]}, "codex": {"hard": ["model-c@high"]}}`,
in order of preference). Codex and Claude accept an optional `@effort` suffix.
An explicit `--effort` (e.g. `--effort xhigh`) overrides the tier setting.
In an installed agy profile, the launcher uses the login user's external
agent settings and selects the appropriate CLI config directory for each
worker. The agy profile retains its own `HOME`.

`delegate.py models` shows what
each worker offers now and how every tier resolves; `delegate.py models --check`
also reports models added or dropped since the last check. Exit 1 means a tier
has no offered model, exit 2 that it runs on a fallback: update `model_tiers`
(and record why in the host calibration log). Every launch, refusal and fallback
is appended to `~/.local/state/agent-skills/external-agents/model-events.jsonl`.

Check your host-local configuration (`{{HOST_OVERLAY_DIR}}/host.md`, linked at
`references/host.md` in `copy` installs; see [host example](references/host.example.md)
and [protocol reference](references/protocol.md)) for exact local model aliases,
host claim/task-logging rules, and quota helper commands.

## Data and Safety Rules (Hard)

- Cloud CLIs (`codex`, `claude`, `agy`) send prompts and any files they read to
  external providers. Never pass credentials, `.env`, `auth.json`, API keys,
  model weights, detailed evaluation traces, or local-only files
  (`site confidential check --for agents` exits 1) to cloud workers or
  cloud-backed gateway aliases; use private local `agentiac` aliases for them.
  Confidential files that are merely unpublishable may go to cloud workers, but
  workers must not publish them.
- Never pass `--dangerously-skip-permissions`,
  `--dangerously-bypass-approvals-and-sandbox`,
  `--dangerously-bypass-hook-trust`, or `danger-full-access`.
- Workers must never delegate onward, push, open PRs, deploy, claim, warm,
  reroute, release, restart services, delete, or operate shared hosts.
- Before letting a cloud worker inspect an untrusted repository, rename/strip
  `AGENTS.md`, `GEMINI.md`, and `CLAUDE.md` in a disposable scratch copy.

## Usage Limits

- Check available quota before the first cloud delegation in a session, before
  any hard or very-hard run, and before large batches (`agentiac` has no usage
  limits). Run `delegate.py models --check` at the same time, and tell the user
  about any tier that has no offered model or new models nobody has placed.
- If remaining headroom in a window drops below **20%**, prefer another account,
  another vendor, a lower tier, or `agentiac`. Below **5%**, avoid that
  account/bucket until reset unless the work is critical and tell the user.
- Weekly headroom matters more than five-hour headroom. Mention any low account
  when reporting delegations.

## Delegate Procedure

1. **Read vs. write**: Use `--mode read` (default) for reviews and research. For
   edits, create a dedicated linked Git worktree (`git -C <repo> worktree add ...`)
   and pass `--mode write` with `--cwd` at the worktree root.
2. **Self-contained brief**: Write a UTF-8 brief file (e.g. under `/tmp`) with
   the goal, exact files/paths, constraints (including `"do not modify files"`
   for read-only runs), and requested output format (`file:line` citations for
   reviews).
3. **Run the shared launcher**: Execute [scripts/delegate.py](scripts/delegate.py)
   using the commands above. Run independent parallel tasks in separate shell
   sessions, and inspect `answer.txt` on success (`stderr.log` and `stdout.log`
   on failure).
4. **Verify and report**: Check worker claims against source files. For edits,
   inspect tracked and untracked changes (`git status`, `git diff`), run the
   relevant tests in the worktree, apply only verified in-scope changes, report
   which worker and model produced what (the launcher prints `Model:`), and complete any host-local task
   logging documented in `references/host.md`.
