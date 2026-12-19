---
name: gatekeeper
description: Decide whether a change may take its next step - be built or merge - from proof on the forge and the team's policy in .gatekeeper.yml, and record the proofs (an approval, a verifier verdict, a check pass). Use when running a merge gate or required check, recording an approval, a verdict or a check pass, or landing a PR on its proofs.
metadata:
  requires: "gh uv"
---

# Gatekeeper

The gatekeeper answers one question: may this change take its next step? It reads the
proof on the forge (approval records, verifier reviews, check passes) and the team's policy,
and never decides on an agent's word, so its answer on a laptop is CI's answer.

Run `uv run <this skill's folder>/scripts/gatekeeper.py <verb>` anywhere in the checkout: it
reads `.gatekeeper.yml` from `origin/<base>`, the ref `land` merges on, not the checkout's copy (the copy only with no origin ref or with `GATEKEEPER_POLICY_FROM_WORKING_TREE` set, for `queue-config`, `timeouts` and `check setup`'s Mergify drift check, and for `local-ci` and `affected-tests` where `origin/<base>` has no `.gatekeeper.yml` yet). `uv run` installs PyYAML, the one package it
needs beyond the standard library, from the script's inline header; a bare `python3` without
it exits with one line saying so. It needs Python 3.9 or later and `gh`, logged in, for GitHub.

| Verb | Does |
|---|---|
| `check build\|merge` | whether the change may be built, or merge |
| `record approval\|verdict\|checks` | records a person's approval, a verifier report as a review, or a check pass on the head |
| `land [<pr>... [--only\|--all]] [--wait]` | every merge proof, then marks the PR ready and merges it, pinned to the head (named PRs default to `--only`; bare `land` or `--all` batch-lands) |
| `auto-land <pr> [--dry-run]` | opt-in forge auto-land: squash-merges `<pr>` pinned to its head only when `origin/<base>` sets `land.auto_land: true`, no `land.queue` is set, and `check merge` passes with `merge: gates` |
| `report [--json]` | reads a verifier report as the gatekeeper does; `--json` prints its facts |
| `claim <issue> [--takeover\|--release]` | an early claim as a record on the issue naming this session (none for a run with no session), `check build` exits 1 naming the holder when another session holds it, `--takeover` writes a `Handover:` record, `--release` a `Released:` one |
| `durations --record <log> --out <file> [--tests-out <file>]\|--check <file> [--tests <file>]` | the nightly's per-file (and per-test) durations; `--check` lists the slowest and exits 1 naming each file or test over `timeouts.file_budget` or `timeouts.test_budget`, judging by neither a test the log's `budget-exempt <node id>` lines name |
| `timeouts [--json\|--mergify\|--check]` | every time limit the policy's `timeouts` derive; `--mergify` renders `.mergify.yml`, `--check` exits 1 where it is out of step |
| `heavy [--override <reason>] <command>` | run a heavy command under a host gate slot and heavy wrapper until its process group exits; `--plan` prints the slot plan; `--check` preflights the host (exits `machine_exit` on an orchestration host) |

Exit codes, for every verb: `0` allowed or done; `1` refused, with one line per missing
proof; `3` waiting (pending checks, a forge state not computed yet): run it again; `4`, from
`check merge` only, a PR outside the loop under `loop.required: false` that no risk rule holds:
the project's `loop:approvals` status maps it to success, since its author merges it their way,
and `land` still refuses it (verbs.md, `required: false`). The
script's docstring is the manual: every proof each verb checks and every record it writes.

A PR carrying `needs-owner` or `loop:hold` is refused at merge, by `land` and `check merge` alike, with a line naming the
label: `loop:hold` is a lead's hold, or another coordinator's claim, and its PR comment says who and why.

When `check merge <pr>` exits `0` against `origin/<base>`'s `.gatekeeper.yml` with `merge: gates` (deterministic checks/paths and cross-family verifier risk evaluation), that machine-checked pass is the owner's standing repo policy authorization to run `land <pr>` without asking on an owner card; only `merge: go` or `merge: approval` (high-risk or critical paths, unless delegated) requires an owner card.

The session that holds an issue: under Omnigent, `check build`'s claim adds `Session: <server>/c/<lead's session id>`
to the issue's `Assigned:` record and sets the issue's `Session` issue field to the same link, so an issue, and a PR
through the issue it closes, leads to its lead and the lead's children. The field is optional unless `loop.session_required: true`: the account's owner
creates it once, as a text field, in the account's issue settings, since the loop's token can't. When `loop.session_required` is off and no `loop.session_field_id` write is refused, an account without
it uses the gatekeeper unchanged: every command works, the record still carries the link when one is present, and the missing field costs
one lookup and one informational line a run, never an error or a non-zero exit. Where `loop.session_field_id` records the field, a run that has a session link (`LOOP_SESSION_URL`, `OMNIGENT_SESSION_URL` or `OMNIGENT_SESSION_LINK`) must set it, and `check build` fails when that write is refused; a local run with no link is not blocked and still writes its assignment record (`Assigned:` without `Session:`), writing nothing to the issue field. When `loop.session_required: true`, a missing session link or an empty `Session` issue field (even when `loop.session_field_id` is unset) refuses `check session` and `check merge` with a non-zero exit.
Where GitHub refuses GraphQL, REST checks the field exists and sets it, reading the field's id off an issue that
already carries a value, or reading the id `check setup` recorded as `loop.session_field_id`, since no REST route lists a personal account's fields: with neither, the run says so in its
one line, and the omnigent-agents supervisor, which runs where GraphQL works, sets the field from the claim's `Session:` line. `check setup` prints its findings under the two groups of policy.md § Where each setting lives (settings on GitHub, and keys in .gatekeeper.yml), and reports a missing field in one line, with the steps to create it on GitHub (Settings >
Planning > Issue fields > New field, name `Session`, type Text), and exits as it would without it.

## Files

- `scripts/gatekeeper.py`: the CLI, the policy reader and the gate.
- `scripts/github_adapter.py`: the GitHub adapter. The gatekeeper reaches the tracker, the
  forge and the evidence store only through ports, each served by the adapter the policy's
  `adapters` section names; GitHub's is the only one, and `gatekeeper.py` loads it from
  beside itself.
- `scripts/denylist.py`: the local deny list (`LOOP_DENY_LIST`), the one check `gatekeeper.py`, the loop's nightly run and `omnigent_agent.py` run on a text before posting it; an Omnigent session link is let through. Read it to change the rule.
- `scripts/folding.py`: builds and reads the folded comments the gatekeeper and the loop post.
- `scripts/issue_lint.py`: the tracker-agnostic linter of an issue or its spec (rule ids `HYG`, `LBL`, `INT`, `SPEC` in
  its docstring), which `gatekeeper.py lint-issue` runs, and the Stage 2 spec verifier's seam (`--json`, the folded
  `Spec Verdict` record). Read it to change a rule; verbs.md's `lint-issue` has the verb.
- `scripts/verifier_pass.py`: the one predicate of a Codex verifier pass on a head, which the gatekeeper, `cloud_verifier.py` and `omnigent_agent.py` share (#3003).
- `scripts/events.py` and [events.md](events.md): a step's state written as a small git ref
  (`emit`, `read`, `wait`, `clear`), which the gatekeeper reads and the loop and a runner write.
  events.md has the kinds, states, beat intervals and `event.json` fields; read it to write or
  read an event.
- `scripts/loop_metrics.py`: `loop-metrics <owner/repo>... --since <date>` prints one read-only line per repo for the week: merged PRs, median ready->merged time, runner-minutes per merged PR, reverts and red nights, with the week before beside them (`merged with no record N of M` reads each merged PR's `land` status, which `land` writes before it deletes the record, #2310). Run it for the weekly numbers; its docstring holds the quota it spends.
- `scripts/verifier_metrics.py`: `verifier-metrics <owner/repo>... --since <date> [--days N] [--breakdown] [--json]` prints one read-only table per repo of how good the verifier's review was, a row per verifier family and tier: findings by resolution (`ADDRESSED`, `WONT_FIX`, `INVALID`, read from the word each thread's last reply starts with), the `INVALID` share (the verifier's noise), reverts of PRs whose final head had a satisfied verdict (its misses) and verifier passes per landed PR (#1252). Pass `--breakdown` to append ROI (verified PRs with an addressed blocker/major), severity, pass-by-pass, pass-2+ `Origin:` (`missed`/`regression`/`repeat`/`new`) and detection-source (`review`/`repro`/`mutation`/`acceptance`/`proof`) tables with zero extra API calls, or `--json` for machine-readable output (#3521). Run it to judge a change to `verifier.md`, its model tier or its family; its docstring holds the quota it spends and what it does not cover.
- `scripts/acceptance.py`: runs one spec's acceptance checks from its `acceptance/<issue>/` folder, and
  the gatekeeper's `check` reads the evidence it leaves.
- `scripts/job.py`: starts, inspects, and stops long-lived jobs in their own session and process
  group, and provides the shared process-group wait/stop logic that `gatekeeper.py`'s `run_heavy()`
  uses to hold a heavy slot until the job's whole process group and tracked descendants have exited.
- [policy.md](policy.md): every policy key, its type and default, the rules the policy
  states, the batching queue, carry-over of a merge of main, `loop.required: false`, and
  the `tracker:` section. Read it when writing or changing a project's policy, or
  when a refusal names a key.
- [verbs.md](verbs.md): each verb's full usage line and what it checks, writes and refuses (what `gatekeeper.py`'s module
  docstring held until #2834). Read it when a verb's `--help` is not enough or a refusal needs its rule.
- [breakglass.md](breakglass.md): the owner's break-glass land of a head with a red required check, its proof and
  the owner-side bypass setup. Read it when a required check blocks a PR the owner wants landed anyway.
- [queue-only-ci.yml](queue-only-ci.yml): the CI of mergify.yml's "Gate in the queue only" variant, a gate that runs only on the queue's draft PRs and an always-on `lint` job (changed files, no tests, no build) that stays a required check. Read it when setting up or auditing that variant (#2687).
- [auto-land.yml](auto-land.yml): opt-in GitHub Actions workflow template for forge-side auto-land (`land.auto_land: true` in `.gatekeeper.yml`, off by default), running `gatekeeper.py auto-land <pr>` from the default branch to squash-merge verified `merge: gates` PRs pinned to their head SHA (#4200). Read it when enabling forge-side auto-land in a repo without a merge queue.
- `scripts/approvals.py`: the gatekeeper's former name, kept for one release line. It runs
  `gatekeeper.py` with today's verbs (`approve`, `verdict`, `local-ci`), so a project's
  `approvals.py` command keeps working.
- `scripts/push_merge_guard.py`, `scripts/hold_guard.py` and the helpers they share, `scripts/_guard_common.py`: the
  push guards, git's `pre-push` hook for any agent or person and gatekeeper-hooks' Claude Code PreToolUse hooks. Push
  guards below says what they refuse and how to wire them; read the scripts to change a rule.
- `scripts/hook_sync.py`: run by a project's agent sync after `apm install` (stdlib, no `uv`), it rewrites or drops, in
  one pass, each entry in `.claude/settings.json`, `.claude/apm-hooks.json` and `.pre-commit-config.yaml` naming a
  pack hook or skill script the install moved (a package rename) or pruned, so a missing PreToolUse script refuses no
  Bash call (#4113); entries naming no pack path stay. Its docstring has the rules; run it with `--check` to see what
  it would change.

## Push guards

Two stdlib-only scripts (Python 3.9+, no `uv`, no PyYAML) guard a push in a gated repo, one with `.gatekeeper.yml` at
its root; outside one they allow everything, except that legacy `docs/agents/gatekeeper.md` or `docs/agents/loop.md`
without `.gatekeeper.yml` refuses, naming the migration (#4188).

- `push_merge_guard.py` refuses a push of a branch tip that is a clean merge of the base (the push destination's default branch)
  into a PR branch: the merge's second parent is on the base and its first is not, they merge with no conflict, and
  the tip's tree is that mechanical merge (#2602). `land` merges each head onto the base itself, and a merge of the
  base changes the head, voiding the verifier's verdict on it. A merge that resolved a conflict, one carrying a
  semantic-conflict fix, and a push of no merge pass. When `land` would fail on the merged tree, prefix the push with
  `LOOP_MERGE_MAIN=<why>`. It skips a push when the developer turned the loop off (the line `Engineering loop: off`
  on its own in `AGENTS.local.md` or `CLAUDE.local.md` at the repo root, or at a linked worktree's main checkout, read
  before anything reaches the network), when the loop config's `loop.ignore_branches` (`.agents/loop.yml`,
  `.agents/loop.local.yml` or their home layers, the highest that sets it winning) names the destination branch as a
  glob (#4240, also read before the network; an unreadable file keeps the guard on), or when `gh api` answers that no branch the push updates has an open PR into the base (#4238): each destination is
  judged by the commit pushed to it, so a spike destination never exempts a PR branch in the same push, and a merge
  of the base earlier in the same command counts only for the refs it lands on, whatever is checked out after it. A branch it can't name, a repo off
  GitHub, a reply it can't read and a missing or offline `gh` keep it on, since the merge check needs no network.
- `hold_guard.py` refuses a push of a branch whose open PR carries `loop:hold`, or closes an issue that does (or,
  before a PR exists, an issue a pushed commit names, whichever branch is checked out), and a PR created for a held
  issue (#2998). `hold <n>`
  sets the label; the guard reads it on every call, so removing it lifts the hold. A missing or offline `gh` allows.
  Neither the loop opt-out nor `loop.ignore_branches` turns it off (policy.md, Three scopes).

Each runs in two modes. With `--git-pre-push` it is git's `pre-push` hook: it reads git's ref rows on stdin (or, under
the `pre-commit` framework, `PRE_COMMIT_LOCAL_BRANCH`, `PRE_COMMIT_REMOTE_BRANCH` and `PRE_COMMIT_TO_REF`), skips a
deletion, clears git's repository-local variables first (so it works in a linked worktree) and exits 1 with the
refusal on stderr. The `pre-commit` framework reads git's rows itself and hands a hook only the push's first ref, so
under it a guard reads the arguments of the `git push` it runs under (its ancestor process, from `/proc` or `ps`) and
works out from them which refs it updates: refspecs (a tag may update a branch; a tag destination is no branch; a
source without `:<dst>` honours configured `remote.<r>.push` mappings), `*`
patterns, `--tags` alone as no branch, and with no refspec `remote.<r>.mirror=true`, the remote's `push` refspecs or
`push.default` (`upstream`
to the branch's merge ref), never treating a remote-tracking branch's cached tip as up to date. Only a push whose refs depend on the remote's (`--all`, `--branches`, `--mirror`, `remote.<r>.mirror=true`, the matching `:`, a `*` wildcard
refspec, multiple explicit refspecs such as `git push origin aaa pr`, or no refspec where the remote's `push` refspec
uses `:`, `*`, or multiple entries, or `push.default` is `matching`, including command-level `-c` push-selection
settings) asks git which refs it updates (`git push --dry-run --porcelain --no-verify`):
the branches it would create, move or force, never one already up to date or a tag; a single named branch push
(`git push origin pr`) is read from the arguments with no probe. That probe passes on only the
ref-choosing options it knows (`--all`, `--force`, `--force-with-lease`, ...) and runs not at all for a push carrying
any other, since one such as `--no-dry-run` would turn it into a real push; with no probe, or the remote unreachable,
the arguments decide. When that push sends just the checked-out branch to its own
name, or no ancestor is a `git push`, pre-commit's one ref is the push. The Claude mode reads the push the same way,
and never probes when an earlier step of the command moved `HEAD` (a `checkout` or `switch`, a branch it creates with
`-b`/`-c` at its start point) or a branch tip (`commit`, `merge`, `pull`, `rebase`, `cherry-pick`, `revert`, `reset`,
`am`). Both judge each ref on the remote it goes to, by the URL it pushes to (git's `<url>` argument or
`PRE_COMMIT_REMOTE_URL`, else the remote's `pushurl`, else its URL): that repo's PRs and that remote's default branch
(a fork's `upstream`, say), asked once a run. Without
`--git-pre-push`, it is a Claude Code PreToolUse hook on Bash: the tool call's JSON on stdin, exit 2 to
refuse, following a merge and a push chained in one command; gatekeeper-hooks' `hooks/` wrappers run it so. Anything
either can't read exits 0. Wire the pre-push mode with `pre-commit install --hook-type pre-push` and a local hook per
guard, the path being wherever the project installed this skill:

```yaml
repos:
  - repo: local
    hooks:
      - id: push_merge_guard
        name: push_merge_guard
        entry: python3 .agents/skills/gatekeeper/scripts/push_merge_guard.py --git-pre-push
        language: system
        stages: [pre-push]
        pass_filenames: false
        always_run: true
      - id: hold_guard
        name: hold_guard
        entry: python3 .agents/skills/gatekeeper/scripts/hold_guard.py --git-pre-push
        language: system
        stages: [pre-push]
        pass_filenames: false
        always_run: true
```

## Host config

A host's own settings live in the `host:` map of its machine layer, `~/.agents/loop.local.yml`
(no other layer may set it). With Omnigent, a host's `capabilities` and `placement` come from
Omnigent's generic host rows (`GET /v1/hosts`) instead; the tuning keys below stay local. A file
that can't be read, is not YAML, or holds an unknown key or a value off its form is refused naming
it where a step needs a capability (`land.needs`, `match-hosts`), and read as absent (one stderr
line) by admission, which never fails the gate. A `heavy_wrapper` off its form is refused naming the
file wherever a heavy step reads it, since it decides whether the step takes a host slot at all.

```yaml
host:
  name: build-1                    # optional; LOOP_HOST_NAME wins, else the short hostname
  capabilities: [env:loop-work, tool:xcode, orchestration]
  placement: auto                  # or manual: never matched unasked
  max_load: 8
  heavy_wrapper: systemd-run --user --scope -p MemoryMax=12G --
```

| Key | Meaning |
|---|---|
| `name` | this host's name (a non-empty string); `LOOP_HOST_NAME` wins over it |
| `capabilities` | a list of capabilities (policy.md, Capability tags) this host offers beside its `os:` tag and `net:forge-direct`; `orchestration` marks a coordinating host where `heavy` and `heavy --check` refuse with the project's `checks.machine_exit` (default `78`) before starting; `--override <reason>` allows a one-off run and prints the reason in the log |
| `placement` | `auto` (default) or `manual`: a manual host is never matched unasked |
| `heavy_wrapper` | how heavy steps are throttled on this host, in the host gate slot's place (`verbs.md`, `local-ci`): unset, the slot as before (`${XDG_CACHE_HOME:-~/.cache}/gatekeeper/gate.<n>.lock`; `GATE_SLOTS=off` turns it off); `none`, every heavy step runs directly, with no slot and no slot folder (a pod or a VM of its own); a command prefix, split as a shell splits it and never run through one, every heavy step runs as `<prefix> <command>` with no slot, each in a call of its own: every step of `checks.steps` (a lint step there too), `pre_land`, `mutate.py`'s runs and `approvals.py heavy`, while lint run outside the gate (a PR push's `lint-changed`, pre-commit) stays unwrapped. Either way a step carries `GATE_SLOTS=off`, so a slot taker inside it (`gate-slot`, a nested `heavy`) takes none either, and `LOOP_HEAVY_WRAPPED=1` prevents double-wrapping; a custom wrapper must forward `LOOP_HEAVY_WRAPPED`, `GATE_SLOTS`, and (when set) `LOOP_HEAVY_ADMITTED` to the step (so a wrapper that clears the environment uses a small script that forwards them, e.g. `exec env -i PATH=/bin:/usr/bin HOME="$HOME" ${LOOP_HEAVY_WRAPPED:+"LOOP_HEAVY_WRAPPED=$LOOP_HEAVY_WRAPPED"} ${GATE_SLOTS:+"GATE_SLOTS=$GATE_SLOTS"} ${LOOP_HEAVY_ADMITTED:+"LOOP_HEAVY_ADMITTED=$LOOP_HEAVY_ADMITTED"} "$@"`). A prefix that can't be split, blank, `''` or holding a NUL byte is refused naming the file; one whose command is missing (no executable on `PATH`) prints one line and the step runs unwrapped under the normal host slot settings (the slot, none under `GATE_SLOTS=off`). Otherwise the prefix decides and is never run to probe it: its exit is the step's, so a busy wrapper (`flock -n <lock>` held elsewhere) or one that refuses never lets the step run, and one that can't be started (an exec error) is refused, the step not run |
| `max_load` | 1-minute load ceiling, a positive number; `take_slot()` waits while above it, reporting every `SLOT_SAY_SECONDS` |
| `load_wait_seconds` | bounded wait in seconds for load/memory/swap admission (default `300`); on expiry, frees the slot and exits with `machine_exit` |
| `min_available_mb` | minimum live available RAM in MiB required before admitting a second (or subsequent) concurrent heavy job; a single job on an idle host is never held back |
| `max_swap_used_mb` | maximum live swap used in MiB allowed before admitting a second (or subsequent) concurrent heavy job; a single job on an idle host is never held back |

## Policy

The policy is the project's `.gatekeeper.yml`, pure YAML at the repo root, and only the gatekeeper reads it
(omnigent-agents' `loop_config.py check` validates it in pre-commit). It refuses, naming
the key, a section or key it doesn't know and a value of the wrong type, so a mistyped
setting is never read as a rule nobody wrote. [policy.md](policy.md) has every key, with an
example file, and `SCHEMA` in `gatekeeper.py` is the same list as code. Label names come
from its `tracker:` section (policy.md, `tracker`); the loop's operational settings are `.agents/loop.yml`'s
(policy.md, Operational settings).

A `checks.steps` step marked `on_demand: true` is no part of the gate: `local-ci` and `local-ci --record` skip it,
each saying so in one line, `land` reads only the other steps' records, and the gate's pass never needs it, since
every other step runs on each PR
whose tree has no pass of it, and a check too costly for every PR (an hours-long run against a paid system) would
then cost hours or go red without its credential. It runs only when named, `local-ci --record --step <name>`, and
its pass is keyed by its `paths`, recorded, published and reused like any step's, so a spec that needs it asks for
its pass on the head's inputs key, and an unchanged input never runs it again. A `checks.steps` whose every step is
on demand is refused, since its gate would have no step and pass every head with no run.

A `checks.steps` step may name `select`, the project's selector for it (#3745): a step it doesn't pick for a head needs
no run. `local-ci --record` (and `--step <name>`), finding no pass, runs the selector from a detached worktree of the
head's merge base with the base branch, never from the head, so a PR can't pick its own judge, with `GATE_BASE` (that
merge base), `GATE_HEAD` and `GATE_STEP` set. Exit 0 picks the step, which runs as before; exit 10 doesn't, and the
run writes and publishes a skip record instead, said on one line, under the step's command plus that base and a digest
of the `checks.steps` setting; any other exit, or a selector that can't start, runs the step. `land`, `gate-record` and
`local-ci` count a skip record as the step's pass only while its key holds: the same tree, the same merge base and the
same setting, so a head that changes what the step covers, a merge of the base or an edit of the selector's setting
needs the step's real record again. A `host` step not picked is skipped in a cloud session too, so a docs-only head
gets a pass on the whole gate there; `select.unkeyed` steps and `--rerun` never skip. `check merge`, for a policy
with `checks.steps`, lists each step `land` will need on the head and whether origin holds its pass, a skip record, or
neither, read as `land` reads them (`gate-record`), so a missing record shows before `land` refuses; the lines are
advice and change no exit code.

## Specs

An issue's spec needs the owner's `Approved: spec` record and the `approved:spec` label, unless the policy's
`spec.auto` covers it (policy.md). A migration row is covered by its parent story's approval, whatever `spec.auto`
says: a GitHub sub-issue whose body opens with `Part of #<parent> (row <name>)`, naming that parent, whose spec
carries the label and a current record as a direct link's would, opened by an account that can write to the repo,
where neither the issue nor the PR carries `risk:high` and neither the risk rule nor `risk.critical_paths` holds on
the PR's files. The owner approved the row once, in the parent's table, so asking again for each row's restatement
adds an approval and no review; a stale parent approval, a stranger's issue or a risky change still reaches the
owner. The gate takes the row line as a claim and the verifier checks it against the parent's table, failing a row
that adds scope. `check` prints `#141: covered by #140's approved spec (row "pack pin")` for a row it credits, and
the missing piece for one it doesn't.

## A PR waiting on another agent tree's go

A PR that waits on another agent tree (its go, a decision) carries a `Waiting on:` record, so the wait is on GitHub and not
in a message. `record waiting <pr> --on "<what>" [--within <span>]` posts it: the first line `Waiting on: <what>`, a
`Deadline:` line under it (default `24h` on, or the span given), and nothing else: no session, host or name.
`record waiting <pr> --clear` posts the same line with `Cleared:` in place of the deadline; the newest record decides.
Past the deadline with no clearing record, the supervisor of the agent tree that owns the PR (its `Owner:` record, see
`omnigent-agents`) raises one event to the owner; the other agent tree's supervisor, which does not list that session,
raises none. A project with no such record has nothing read or raised. The gate does not read the record: it lets no
PR merge and holds none.

## Verifier report

`record verdict` posts a verifier's report as one PR review on the commit it names, and
`report [--json]` reads it the same way, so a report is written once, for people, in this
shape (anything else in it is prose the review carries):

- near the top, `Verifier: <family>, pass <n>`, such as `Verifier: codex/terra-6.1/med, pass
  5`.  Text after the pass
  number (`(merge of main)`) goes into the review's first line;
- per finding, a heading `### <id> (<blocker|major|minor>) <path>:<line>: <title>`, its body
  up to the next heading outside a code fence. Any other `### ` heading is a sub-heading;
- at the end, `Head: <sha>`, the full commit reviewed, then `VERDICT: <n> blocker, <n>
  major, <n> minor`, `SATISFIED: yes|no` and `Risk: low — <reason>` or `Risk: high —
  <reason>`;
- where it started the independent rerun a high-risk head needs, after the `Head:` line, a line `Rerun: <commit>`, the
  full commit of the record branch that rerun pushed ([policy.md](policy.md), Independent rerun), which the review
  carries;
- where the verifier start wrote `<report>.harnesses` beside the report, `record
  verdict` carries that `Harnesses:` record (each candidate harness's availability) into the review's closing lines for
  `verifier.same_family: when_unavailable` ([policy.md](policy.md)).

It refuses a report without the `Head:`, `Verifier:` or `Risk:` line, a `Rerun:` line naming no full commit, a `### ` heading with a
`(<severity>)` it can't read, and finding headings that don't add up to the `VERDICT:`
counts. A question for the owner goes in `<report>.question` beside it, which `report --json`
prints.

## Known-red tests

A test that fails for a reason unrelated to a PR turns the required check red for every PR, so it
gets a skip marker that links its issue, with the issue filed in the same change: pytest's `skip`
or `xfail(run=False)` with `#<issue>` in the reason, or the project's runner's equivalent. An
expected-failures list keeps the test running and its cost on every PR, so the gatekeeper takes
none: a project's entries become skips. A project's repo check refuses a skip or `xfail` whose
reason links no issue. A skip for the environment (a missing tool) needs no issue.

## The cap

The cap is 3 passes, unless the project's .gatekeeper.yml sets its own with `cap` under `loop`. It is the last verifier pass that runs on its own: a head at it with a blocker
or major open lands only under the lead's recorded `Cap:` decision, which `check merge` reads, and `loop.py brief`
starts no pass past the cap's one scoped pass without it. `gatekeeper.py` reads the default from this line, the one place to change it.

## A spec-only finding

A verifier pass can end `SATISFIED: no` on findings that are all one thing: the spec lacks a line and the code
is right. The owner approves the line into the spec, the code and the head stay as they are, and `check merge`
accepts the verdict on that head without a new pass when both hold for every finding in it:

- a recorded spec approval newer than the verdict closes it: an `Approved: spec` record, a person's, of the
  spec's current text on an issue the PR links, in a comment by the account running the gate or a writer, never a bot
  (the `By:` line is only what the comment says);
- that record names it in its `Closes:` line, `F1, F2 of the pass-2 verdict on <sha>` (several verdicts joined by `;`),
  which `approve spec <n> --closes "F1 of the pass-2 verdict on <sha>"` writes.

The verdict's finding headings must add up to its counts, and a verdict naming a run never made (`Not run:`) is never
closed, nor is a finding id that two verifiers of one pass both used, since the approval can't say which it means.
One finding left open, an approval recorded before the verdict, or one that names no finding or another pass or
commit still blocks. `check merge` prints each finding with the approval that closed it.
