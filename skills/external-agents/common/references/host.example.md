# Host Overlay Template (`host.md`)

Copy this template to `~/.config/agent-skills/external-agents/host.md` (and
optionally copy `config.example.json` to `~/.config/agent-skills/external-agents/config.json`)
to customize host-specific models, cluster rules, quota commands, and
confidentiality boundaries without storing private data in Git.

## Model Tiers and Preferred Aliases

| Tier | Local (`agentiac`) | Cloud (`codex` / `claude` / `agy`) |
| --- | --- | --- |
| **Easy** | `local-coder` / `local-any` | Light cloud models only if local cluster is unavailable |
| **Medium** | High-throughput local worker (e.g. `--thinking medium`) | Standard coding/review models |
| **Hard** | — | High-effort reasoning models across a different vendor |
| **Very hard** | — | Top-tier reasoning models; compare two vendors when critical |

## Local Cluster Policy

- Check cluster status before the first delegation in a session (e.g. `agentiac status`).
- Record whether shared hosts require explicit user confirmation before claiming
  or releasing, and whether any task-logging command (e.g. `agentiac log-task`)
  applies after real verified runs.

## Quota Helpers and Thresholds

- Document host quota commands (e.g. checking remaining 5-hour and weekly headroom).
- Define fallback thresholds (for example, switch accounts or vendors below 20%
  remaining and avoid below 5% unless critical).

## Confidential Paths and Repositories

- Point to the site's confidential list (`site confidential list`). Separate
  local-only data that must never reach cloud providers (`codex`, `claude`,
  `agy`) or cloud-backed gateway aliases (customer data, credentials, traces)
  from confidential material that cloud agents may read but nobody may publish.

## Calibration Log

- `YYYY-MM-DD | worker/model | task type | outcome | tier note`
