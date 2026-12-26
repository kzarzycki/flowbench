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
| `durations --record <log> --out <file> [--tests-out <file>]\|--check <file> [--tests <file>]` | the nightly's per-file (and per-test) durations; `--check` lists the slowest and exits 1 naming each file or test over `timeouts.file_budget` or `timeouts.test_budget`, judging by neither a test the log's `budget-exempt <node id>` lines name |
| `timeouts [--json\|--mergify\|--check]` | every time limit the policy's `timeouts` derive; `--mergify` renders `.mergify.yml`, `--check` exits 1 where it is out of step |

Exit codes, for every verb: `0` allowed or done; `1` refused, with one line per missing
proof; `3` waiting (pending checks, a forge state not computed yet): run it again; `4`, from
`check merge` only, a PR outside the loop under `land.require_trail: false` that no risk rule holds:
the project's `loop:approvals` status maps it to success, since its author merges it their way,
and `land` still refuses it (verbs.md, `required: false`). The
script's docstring is the manual: every proof each verb checks and every record it writes.

A PR carrying `needs-owner` or `loop:hold` is refused at merge, by `land` and `check merge` alike, with a line naming the
label: `loop:hold` is a lead's hold, or another coordinator's claim, and its PR comment says who and why.

When `check merge <pr>` exits `0` against `origin/<base>`'s `.gatekeeper.yml` with `merge: gates` (deterministic checks/paths and cross-family verifier risk evaluation), that machine-checked pass is the owner's standing repo policy authorization to run `land <pr>` without asking for a go; only `merge: go` or `merge: approval` (high-risk or critical paths, unless delegated) requires an approver's go on the head (`approve merge <pr> --head <sha>`).

The gatekeeper reads no agent bookkeeping: which agent or session built a change, who claimed its issue and which
agent tree owns its PR decide nothing here. Those records (claims, the PR's `Owner:` and `Waiting on:`, the issue
`Session` field) are the loop's to write and a runner's to read; `check build`, `check merge` and `land` read none of
them, and the verbs that wrote them left this script (`claim` and `record waiting` are the loop's `loop.py`'s now,
`check session` is gone, #4679).

## Files

- `scripts/gatekeeper.py`: the CLI, the policy reader and the gate.
- `scripts/init.py`: `uv run init.py --rung <1|2|3|gatekeeper|solo|team> [--repo DIR] [--gate-cmd CMD] [--dry-run] [--check] [--allow-downgrade]` scaffolds `.gatekeeper.yml` for one rung of the adoption ladder (the merge check and `reviewed_by`; at rung 3 the risk levels and `verifier.cross_family`). It only adds keys the repo has not set, keeps comments, writes nothing on a rerun, and refuses a lower rung than the repo's or a file that is no YAML mapping (exit 1). Run it on a repo's first day or to move it up a rung; `--check` runs `check setup` on the result.
- `scripts/github_adapter.py`: the GitHub adapter. The gatekeeper reaches the tracker, the
  forge and the evidence store only through ports, each served by the adapter the policy's
  `adapters` section names; GitHub's is the only one, and `gatekeeper.py` loads it from
  beside itself.
- `scripts/denylist.py`: the local deny list (`LOOP_DENY_LIST`), the one check `gatekeeper.py`, the loop's nightly run and the agent runner run on a text before posting it; a chat link is let through. Read it to change the rule.
- `scripts/folding.py`: builds and reads the folded comments the gatekeeper and the loop post.
- `scripts/issue_lint.py`: the tracker-agnostic linter of an issue or its spec (rule ids `HYG`, `LBL`, `INT`, `SPEC` in
  its docstring), which `gatekeeper.py lint-issue` runs, and the Stage 2 spec verifier's seam (`--json`, the folded
  `Spec Verdict` record). Read it to change a rule; verbs.md's `lint-issue` has the verb.
- `scripts/events.py` and [events.md](events.md): a step's state written as a small git ref
  (`emit`, `read`, `wait`, `clear`), which the gatekeeper reads and the loop and a runner write.
  events.md has the kinds, states, beat intervals and `event.json` fields; read it to write or
  read an event.
- `scripts/acceptance.py`: runs one spec's acceptance checks from its `acceptance/<issue>/` folder, and
  the gatekeeper's `check` reads the evidence it leaves.
- `scripts/job.py`: starts, inspects, and stops long-lived jobs in their own session and process
  group, and provides the shared process-group wait/stop logic that `gatekeeper.py`'s `run_check()`
  uses to return only once a check's whole process group and tracked descendants have exited.
- [policy.md](policy.md): every policy key, its type and default, the rules the policy
  states, the batching queue, carry-over of a merge of main, `land.require_trail: false`, and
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
- The push guards (hold, push-merge) are the pack's separate guards package's; Push guards below points to it.
- `scripts/hook_sync.py`: run by a project's agent sync after `apm install` (stdlib, no `uv`), it rewrites or drops, in
  one pass, each entry in `.claude/settings.json`, `.claude/apm-hooks.json` and `.pre-commit-config.yaml` naming a
  pack hook or skill script the install moved (a package rename) or pruned, so a missing PreToolUse script refuses no
  Bash call (#4113); entries naming no pack path stay. Its docstring has the rules; run it with `--check` to see what
  it would change.

## Push guards

The push guards (`push_merge_guard`, `hold_guard`, `poll_loop_guard`, `secret_env_guard`, `approve_guard`) are the pack's separate guards package's, not the gatekeeper's: they are not merge decisions, and the gatekeeper ships no guard script (#4756). A hold is the `loop:hold` label that `hold <n>` sets; the push guard `hold_guard` reads it itself, with no import of `gatekeeper.py`. Install the guards package for them; its SKILL.md has their rules, the git `pre-push` wiring and `.agents/guards.yml`.

## Host config

A host's own settings live in the `host:` map of its machine layer, `~/.agents/loop.local.yml`
(no other layer may set it); the gatekeeper reads no other host's. A file that can't be read, is not YAML, or
holds an unknown key or a value off its form is refused naming it where a step needs a capability
(`land.needs`, the runner's `match-hosts`).

```yaml
host:
  name: build-1                    # optional; LOOP_HOST_NAME wins, else the short hostname
  capabilities: [env:loop-work, tool:xcode, orchestration]
  placement: auto                  # or manual: never matched unasked
  max_load: 8
```

| Key | Meaning |
|---|---|
| `name` | this host's name (a non-empty string); `LOOP_HOST_NAME` wins over it |
| `capabilities` | a list of capabilities (policy.md, Capability tags) this host offers beside its `os:` tag and `net:forge-direct`; `orchestration` marks a coordinating host that no automatic match picks |
| `placement` | `auto` (default) or `manual`: a manual host is never matched unasked |
| `max_load` | a positive number: the 1-minute load ceiling the agent runner's start check reads; the gatekeeper reads none |

How many checks a host runs at once is not the gatekeeper's: it runs each check behind the caller's
`GATEKEEPER_RUN_PREFIX` (verbs.md, `local-ci`), which the resources package's optional queue sets.

## Policy

The policy is the project's `.gatekeeper.yml`, pure YAML at the repo root, and only the gatekeeper reads it
(the agent runner's `loop_config.py check` validates it in pre-commit). It refuses, naming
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
where neither the issue nor the PR carries `risk:high` and neither the risk rule nor the top level's `risk.levels` rule holds on
the PR's files. The owner approved the row once, in the parent's table, so asking again for each row's restatement
adds an approval and no review; a stale parent approval, a stranger's issue or a risky change still reaches the
owner. The gate takes the row line as a claim and the verifier checks it against the parent's table, failing a row
that adds scope. `check` prints `#141: covered by #140's approved spec (row "pack pin")` for a row it credits, and
the missing piece for one it doesn't.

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
  `verifier.cross_family: preferred` ([policy.md](policy.md)); a repo that omits `cross_family` needs none.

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

## No pass budget

The gatekeeper counts no verifier passes and reads no `.agents/loop.yml`: `check merge` asks only whether the head has a fresh `SATISFIED: yes` verdict with no blocker or major open that meets `verifier.cross_family`, with its review threads resolved, and `record verdict` takes any pass number. A `SATISFIED: no` fails the check at any pass; only an approver's go overrides it, or a narrowed change with a clean `SATISFIED: yes`. How many passes a lead may spend is the loop's `workflow.max_passes` (engineering-loop, The pass budget); `verifier.max_passes` and `loop.cap` in `.gatekeeper.yml` are refused, naming it (MIGRATING.md).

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
