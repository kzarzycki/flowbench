---
name: orchestrating-agents
description: Start, message, wait on, watch, list and close agent sessions through one backend (native subagents, Omnigent or herdr-link), with reports as files and questions as files. Use when starting a child agent such as a worker, verifier or lead, waiting on or collecting the agents you started, or choosing which backend runs them. Operating or repairing a runner backend itself belongs to that backend's operations skill.
---

# Orchestrating agents

## Five runtime seams

Every orchestration backend implements the same five runtime seams (with honest graceful
degradation where a local runtime lacks an always-on server):

1. **`spawn`** (start, message, list, close): create a child session with its role brief,
   send follow-ups, enumerate live sessions, and close finished ones.
2. **`await`**: deliver a child's completion, question, or failure back to whoever started
   it (this covers both direct `wait` calls and the legacy child-observing `watch` verb in
   existing backend docs).
3. **`watch`**: wake the caller on external events outside any child session (PR checks
   settling, queue evictions, merges, or timers) — distinct from child completion (`await`).
4. **`place`**: match a step's required capabilities (OS, tool, cloud environment) against
   available local, remote, or cloud hosts.
5. **`session_url`** *(optional)*: expose a canonical URL for the running session via
   `LOOP_SESSION_URL` (with `OMNIGENT_SESSION_URL` as the Omnigent-specific export) when
   the runtime hosts durable sessions; local-only CLIs leave it unset.

| Seam | Native Claude / T3code | Plain Herdr (CLI / managed sessions) | Omnigent (host & cloud) |
|---|---|---|---|
| `spawn` | Harness background subagents (same family) | Managed CLI sessions (Claude Code, Codex, etc.) | Host & cloud sessions across harnesses |
| `await` | In-session subagent notification (ends if parent exits) | Live session peer/completion tracking while host runs | Host turn-end subscriptions; today `supervise --registry` bridges cloud turn-end recovery (target: native server-side cloud coverage) |
| `watch` | Foreground wait or manual resume (closed local CLI cannot wake offline) | Foreground wait or user-triggered resume | Today bridged by `supervise --registry` polling PR checks, queue evictions, and timed waits (target: native server-side PR/event watches) |
| `place` | Single local host (`~/.agents/loop.local.yml` `host:`) | Local host(s) managed by Herdr | Capability-matched placement across hosts (`GET /v1/hosts`) and cloud envs |
| `session_url` | None — cannot satisfy a policy requiring a session URL | Optional (`LOOP_SESSION_URL` when hosted) | Canonical per-session URL (`OMNIGENT_SESSION_URL` / `LOOP_SESSION_URL`) |

Both a conversational orchestrator (an agent lead) and an external deterministic workflow
engine can drive these same five seams, sharing the same role briefs, enforcement checks,
adapters, and durable forge state (claims, approvals, verdicts, and labels live on the
forge, not in local supervisor files). An always-on server adapter upgrades `await` and
`watch` without changing any caller's workflow or role briefs; a closed local CLI cannot
receive background wakeups hours later, so it falls back cleanly to foreground waits or
resuming on the next user turn.

## Backend

Agents are started, messaged, listed and closed through one backend, the first that holds:
a pin in the project's instructions (under the engineering loop, loop.md's line
`Orchestration backend: <name>`); the same line in the developer's personal instructions;
the session you run in, read from its environment (`OMNIGENT=1` is omnigent,
`HERDR_ENV=1` is herdr); else native. Then read that backend's file:
[backends/native.md](backends/native.md), the `omnigent-agents` skill (in the `omnigent`
package), or for Herdr with MCP link tools [backends/herdr-link.md](backends/herdr-link.md)
(plain Herdr users running Claude Code or other CLIs drive sessions with Herdr's CLI
directly under the same five seams above). Only that line names a backend: an
instruction about which CLI or model to use is not one, and never turns a child into a
separate process outside the backend, since nothing then lists, watches or closes it. This skill's
`scripts/omnigent_agent.py`, the Omnigent driver's former path, runs the `omnigent-agents`
skill's for one release line, after a deprecation line on stderr: call that one.

Each file gives the backend's operations: **start** a child with its brief, **message**
it, **wait** for its report, **watch** children nothing waits on, **list** them and
**close** them; Omnigent's also **approves** a child's pending approval prompt
(`approve`), on whatever authority the project's instructions give, and **broadcasts** one
message to many sessions at once (`broadcast`); a short read-only check or setup step on another host runs over SSH through `ssh --why` (never what the rule *Host work* lists), which turns the host's SSH
check into an owner card; a long-lived supervisor runs as a user
service that restarts it and survives a reboot (`supervise --registry <file> --install --log <file>`). A `scripts/` path is relative to this skill's folder; run it with
`python3` (standard library only).

## Rules

- **Reports are files.** An agent writes its report to a file and sends only the path to
  whoever started it, through the backend's message operation, then stops. It writes the
  report path once, at the end: whoever waits takes that file as the final report, so
  progress notes go to another file. Text left in
  its own session reaches nobody. A report names each agent's model, and returns only
  what the next step needs; the agent cleans up what it created first, and only that: a
  process it stops by the pid or process group it saved at launch, or by a pattern holding its
  own worktree path once each match's working directory is checked, never by a `pkill -f` or
  `killall` pattern other agents share, since that kills their runs too.
- **Questions are files.** A child never asks the owner, who is not watching it: it
  writes its question to `<report>.question`, replies with that path and stops. Whoever
  started it answers from the brief, the spec and the owner's stated intent, asks the owner
  only when none of them settles it, and sends the answer to the same child.
- **A wait wakes you, or you stay in the turn.** A harness wakes a session only for its own
  background tasks (Claude Code's `run_in_background` or Monitor, Codex's equivalent), a child's
  turn end through the backend, or a message, never for a process it does not track, and a cloud
  session not even for a native subagent it started. So a long
  build, test, gate or land runs as a harness-tracked background task, whose exit wakes you (not in a claude-cloud session, which no finished background task wakes: it waits in the foreground); or
  detached with a wrapper that tells you when it ends (the `omnigent-agents` skill's `wait-for
  --notify` with `LOOP_NOTIFY` set); or you wait on it in the same turn (`wait-for --log <log>
  --pid <pid file>`, called again on `still running`, or a cloud subagent's result). Never end a
  turn waiting on a bare pid, a log or, in a cloud session, a subagent, since nothing re-invokes
  you when it ends; Omnigent's supervisor nudges a lead that does.
- **Whoever starts a child collects it.** Keep a wait or a watch on each child you start,
  read its report before you report yourself, and close it once its report is in; never
  end your own work while one is still out, since its report then reaches nobody.
- **A dead child is resumed, not replaced.** A child that died before its report (a crash, a
  closed terminal, a lost runner) still holds its context and half-done work, the cheapest way
  to finish: resume it in place where the backend keeps its session (Omnigent: `relay
  --unarchive <session> <message>`, the command its failure line names with the session's id),
  and start a fresh child only once that resume fails, or where the backend keeps nothing to
  resume (a herdr-link peer gone from its list). A follow-up pass with a new brief (a fix round,
  a merge of the base) is a fresh child, since its brief changed, not a dead one.
- **A taken result archives its session, at one point.** `run`, `wait`, the supervisor's relay of a
  child's `DONE` report or failure, a followed lead's `DONE` once a lead waiting on it (`--after`) is told, and `reap` all
  finish a session through the script's `finish_delivered`, so none has its own rule. A session stays
  open when it is kept (`--keep`, a `--pr` worker whose PR is open, an open question card, a pending prompt, background work);
  a lead that no lead waits on (one a followed lead started included) is archived by `reap <session>` from
  whoever started it, once it has its result; a named `reap` also finishes a session carrying `omni.keep`. An unarchive covers a follow-up.
  A run that ended failed, cancelled or errored counts as finished too; an `omnigent.keep` label holds
  nothing, since only an open card keeps a session; and archiving a parent finishes its children, bar one
  that is running, holds a card or is kept.
- **Cloud GitHub writes.** A cloud lead needs the target repo attached to its session with push access (a call to any other repo answers 403 "not enabled for this session"), and the proxy refuses commit-status and `check-runs` writes on every repo: report a gate result in a PR comment or a pushed ref, never a status.
- **Host work.** Builds, tests, gates, lands and `git push` for another host run in a session there or in a cloud session, never over `ssh`.
