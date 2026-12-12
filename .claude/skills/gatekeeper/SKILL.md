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
| `land [--wait]` | every merge proof, then marks the PR ready and merges it, pinned to the head |
| `report [--json]` | reads a verifier report as the gatekeeper does; `--json` prints its facts |
| `claim <issue> [--takeover\|--release]` | an early claim as a record on the issue naming this session (none for a run with no session), `check build` exits 1 naming the holder when another session holds it, `--takeover` writes a `Handover:` record, `--release` a `Released:` one |
| `durations --record <log> --out <file> [--tests-out <file>]\|--check <file> [--tests <file>]` | the nightly's per-file (and per-test) durations; `--check` lists the slowest and exits 1 naming each file or test over `timeouts.file_budget` or `timeouts.test_budget` |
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

The session that holds an issue: under Omnigent, `check build`'s claim adds `Session: <server>/c/<lead's session id>`
to the issue's `Assigned:` record and sets the issue's `Session` issue field to the same link, so an issue, and a PR
through the issue it closes, leads to its lead and the lead's children. The field is optional: the account's owner
creates it once, as a text field, in the account's issue settings, since the loop's token can't. An account without
it uses the gatekeeper unchanged: every command works, the record still carries the link, and the missing field costs
one lookup and one informational line a run, never an error or a non-zero exit. Outside Omnigent neither is written.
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
- `scripts/denylist.py`: the local deny list (`LOOP_DENY_LIST`), the one check `gatekeeper.py`, engineering-loop's `nightly.py` and `omnigent_agent.py` run on a text before posting it; an Omnigent session link is let through. Read it to change the rule.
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
- `scripts/approvals.py`: the gatekeeper's former name, kept for one release line. It runs
  `gatekeeper.py` with today's verbs (`approve`, `verdict`, `local-ci`), so a project's
  `approvals.py` command keeps working.

## Host config

A host's own settings live in the `host:` map of its machine layer, `~/.agents/loop.local.yml`
(no other layer may set it). With Omnigent, a host's `capabilities` and `placement` come from
Omnigent's generic host rows (`GET /v1/hosts`) instead; the tuning keys below stay local. A file
that can't be read, is not YAML, or holds an unknown key or a value off its form is refused naming
it where a step needs a capability (`land.needs`, `match-hosts`), and read as absent (one stderr
line) by the heavy wrapper and admission, which never fail the gate.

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
| `heavy_wrapper` | command prefix every heavy step runs under (`LOOP_HEAVY_WRAPPED=1` prevents double-wrapping) |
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
