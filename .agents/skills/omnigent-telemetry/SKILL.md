---
name: omnigent-telemetry
description: Report Omnigent spend, tokens by model, session trees, scheduled-task health and Codex rate limits over the last N days, with one-line anomaly flags and an optional self-contained HTML page. Use for a retro across Omnigent sessions, or when asked where spend or a quota went.
---

# Omnigent telemetry

```sh
python3 scripts/omnigent_telemetry.py [--days N] [--server URL] [--max-sessions N] [--json] [--html PATH] [--split-tool NAME | --split-label KEY] [--values FILE] [--activities [--max-activity-sessions N] [--no-activity-cache] [--loop-only] [--role ROLE] [--pr-num N] [--workspace TEXT] [--timeline-bucket-minutes N]]
```

`scripts/omnigent_telemetry.py` is relative to this skill's folder; `scripts/activity_telemetry.py`
holds the opt-in activity classifier, local item cache, time/cost attributor, and text/HTML
renderers (read it when tuning classification rules or activity flag thresholds). `scripts/.gitignore` holds `__pycache__/`, so the bytecode a run writes stays out of a consumer's git. The window is the last
`N` UTC days, today included (default 7), counted as `GET /v1/usage` counts its 7 and 30; each request carries the window, so the server builds only that, and the report waits up to 180 s for it.
Outside an Omnigent session on a machine with several logins,
`--server URL` names the server the API sections are read from; without it they are left out
with the reason. `--max-sessions N` (default 500) caps the sessions the telemetry call returns. It exits 0 whenever it prints a report. `--json` prints the report as data; `--html PATH`
also writes one page from the same data, with no script and nothing fetched, so it opens
offline. The page holds the numbers, not a retro's narrative.

## Sources

| Source | Where it answers | Gives |
|---|---|---|
| `GET /v1/usage/telemetry?since=&until=&max_sessions=` | any host logged in to the server (`omnigent-agents`' `scripts/omnigent_agent.py` does the login and token refresh) | `daily_cost`, `models`, `sessions` (labels, turns, tool calls, usage by model, `subscribes_to`), `scheduled_tasks`, `sidebar` and a `truncated` list of strings; every flag and the split read this |
| `GET /v1/usage?days=N` | the same | spend today, over 7 and 30 days; each top-level session tree's cost by model; each session's `child_usage[]` |
| Codex rollouts, `~/.omnigent/codex-native/*/codex-home/sessions/` | each host that ran Codex | the newest rate-limit snapshot, per window (5h, weekly) |

There is no database route: the report runs from any logged-in host and holds no SQL and no
credentials. A source that does not answer leaves its sections out, and the report's `Left out`
lists each one with why. A section the server cut at `--max-sessions` comes back in `truncated`
and prints under "Truncated by the server" as a gap, never as zeros: raise the cap or narrow
`--days`. Tokens and per-model numbers are each session's lifetime totals for the sessions the
server returned; harnesses report uncached (`input_tokens + output_tokens`) and cache-read
(`cache_read_input_tokens`) tokens separately where recorded, and sessions without token counts
show `no tokens recorded`. A tree's cost is the API's subtree
sum, and the API lists only unarchived top-level sessions, so an archived tree is missing.
`SUBSCRIPTION_AMPLIFICATION` is computed from each session's `subscribes_to` among the returned
sessions, and `SIDEBAR_NOISE` from `sidebar.from_scheduled_tasks`. `--days` is 1 to 90, the longest
window the server serves.

## Splitting sessions

The setup, not the pack, names what to compare: `--split-tool <tool name>` puts sessions that called
that tool at least once against those that never did; `--split-label <key>` does the same by a launch
label key (and by each value when there are several). `--values FILE` takes the same two keys
(`split_tool`, `split_label`) from a JSON file the setup passes. Each side, and each role on it (lead,
worker, verifier, from the `omni.role` label or a word of the title), shows sessions, cost,
uncached and cache-read tokens where recorded, turns, wall time, tool calls and the share of calls that went to the split's tool.
One call of a tool that runs code can do the work of several direct calls, so raw call counts are not
comparable across sides. Needs the telemetry call: without it the split is left out.

## Cloud sessions, children and unpriced tokens

`claude-cloud` sessions are their own table: cost, models, status (a failed session still counts what
the server recorded) and, under each, the usage its `codex` or `agy` children posted. That is read
back from `GET /v1/usage` `sessions[].child_usage[]`, which `cloud_verifier.py` fills by posting to
`POST /v1/sessions/{id}/child-usage` where the deployment sets `OMNIGENT_SERVER_URL`. The server adds
child usage into neither cost nor models, and the report does not either, so nothing is counted
twice: the table shows it beside its parent. Any session with recorded tokens (uncached or
cache-read) and no cost is listed under "Tokens with no price" instead of showing a bare $0.

## Flags

Thresholds are constants at the top of the script; a flag fires at its threshold.

- `SUBAGENT_EXPLOSION`: a tree with 25 sub-agents, or 6 nested Codex ones (sessions
  Codex spawned itself, `sub_agent_name` `Codex`). Usually a reviewer that fans out per
  axis on every pass, or a lead that starts a session per small step.
- `VERIFIER_CHURN`: a verifier session titled pass 4 or later (`-p4`, `pass 4`), more
  passes than one change usually needs. Usually mechanical rejections (proof not at the reviewed head, a
  dirty worktree) or a spec the verifier reads differently each pass. It reads the title
  only, so verifiers named another way never fire it.
- `FORK_BLOAT`: a session started in the window with 500 items inherited from a fork.
  Usually a fork to switch harness after a quota wall, or to run one diagnosis, where a
  fresh session from a handover file costs a fraction.
- `SUBSCRIPTION_AMPLIFICATION`: one session wakes 2 or more subscribers each time it ends a
  turn. Usually a handover that left the old chief of staff subscribed.
- `CRON_FAIL_LOOP`: a scheduled task with 3 failed runs in the window (the run failed, or the
  session it started did); `last error` names the latest code, such as `host_offline`.
- `SIDEBAR_NOISE`: 10 or more unarchived top-level sessions that scheduled-task runs created,
  found by their run, not their title. Usually a task whose runs never archive themselves.

## Activity breakdown (`--activities`)

Pass `--activities` to fetch per-session items (`GET /v1/sessions/{id}/items`) and break down
where active time, blocking wait, cost, and distinct uncached vs. cache-read tokens go across a
hierarchical `role x category.sub + command` taxonomy:

- **Categories:** `coding` (`edit`, `docs`, `notebook`), `exploring` (`read`, `search`,
  `inspect`), `building` (`compile`, `typecheck`, `lint`, `deps`), `testing`
  (`unit`, `e2e`, `smoke`), `verifying` (`mutation`, `gate`, `review`, `evidence`),
  `overhead` (`git`, `forge`, `tracker`, `orchestration`, `env`), `waiting`
  (`sync_poll`), and `unclassified` (`unknown`).
- **Compound shell and REPL calls:** Unwraps shell wrappers (`bash -c`, `zsh -lc`, `mise`, `uv`,
  `just`, `pnpm`, `npm`, `ssh`) and generic `*__repl` / `repl` script payloads, weighting heavy
  commands (`testing`, `building`, `verifying`) over featherweight setup/inspection statements so
  packed scripts are not diluted.
- **Four time metrics:** **Active time** (capped active step deltas), **Blocking wait** (explicit
  waits/timers; async user-question tools are never counted as blocking wait), **Between-turns
  idle** (inter-turn/user gaps over 300 s), and **Calendar span** (`updated_at - created_at`,
  reference only). Where a session's call/output timestamps record real tool execution durations,
  exact **LLM vs. Tool** time is reported alongside exact-pair coverage.
- **Chronological timeline, per-session summary & `time_to_first_code`:** Auto-scales UTC time
  buckets (`15m`–`24h`, or `--timeline-bucket-minutes N`) to show how active time, blocking wait,
  weighted calls, cost, and category mix shift across stages (rendered as text tables and zero-JS
  stacked CSS bars in `--html`). Emits chronological per-session rows with `created -> updated`,
  `time_to_first_code` (`created_at -> first coding.edit`), active/wait/idle/span, turns, cost,
  uncached/cache-read tokens, and pass/retry counts. Role inference prefers explicit `omni.role`
  and lead/lane/coordinator markers over `"pass N"` / `"review"` substrings.
- **Idle-gap breakdown (`>= 15m`):** Lists every inter-turn or intra-turn gap of 15 minutes or
  more with duration, `wait_kind` (consuming structured server `wait_kind` / `wait_target` /
  `wake_trigger` fields when present, otherwise deterministically inferring `quota_wall`,
  `runner_offline`, `host_lock`, `ci_queue`, `child_session`, `silent_stall`, `user_or_pm`, or
  `unknown`), preceding state, wake trigger, and a cause rollup.
- **Per-turn usage & context growth:** Consumes per-turn `usage` snapshots on items (or optional
  `usage_timeline` / `GET /v1/sessions/{id}/usage-timeline` when advertised by the server) to
  attribute actual per-turn cost/tokens and plot context-window growth across turns, falling back
  to active-time proration when absent and reporting per-turn coverage explicitly.
- **Caching and scope:** Items are cached under `${XDG_CACHE_HOME:-~/.cache}/omnigent-telemetry/items/`
  keyed by `(session_id, updated_at)`; repeat runs skip unchanged sessions (`--no-activity-cache`
  bypasses the cache). `--max-activity-sessions N` (default 100 highest-cost sessions; `0` = all)
  caps item fetches and prints when capped. Filter with `--loop-only`, `--role <role>`,
  `--pr-num <N>` (alias `--pr`), or `--workspace <text>`.
- **Activity flags** (thresholds at the top of `scripts/activity_telemetry.py`):
  - `HIGH_OVERHEAD`: `overhead` is 25% or more of active time.
  - `HIGH_BLOCKING_WAIT`: `blocking_wait` is 20% or more of `(active + blocking_wait)`.
  - `TEST_THINK_BOTTLENECK`: `testing` is 25% or more of active time.
  - `HIGH_UNCLASSIFIED`: 10% or more of tool calls are unclassified (lists the top unknown commands).
