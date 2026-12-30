---
name: engineering-loop
description: The engineering loop, run for every change that will land as a PR, however small - intent, a spec the owner reads, build, gates, proof, an independent verifier, triage, the pass cap and autonomous landing. Use from the owner's request onward ("fix this issue", "build this", "open a PR"), when briefed as the loop's lead, worker or verifier, when landing a PR, or when deciding whether a finding is worth fixing.
metadata:
  requires: "gh>=2.99.0 uv"
---

# Engineering loop

A project turns the loop on with one line at the top of its `AGENTS.md`:

> Before any change, read `CLAUDE.local.md` and `AGENTS.local.md` if they exist; unless `workflow.enabled: false` is set in `.agents/loop.local.yml`, load the `engineering-loop` skill.

From then on every change that lands as a PR runs it, from the owner's request to the merge (tooling, agent configuration and files under `~/` too, through the repo that owns them). Each step prevents a failure and leaves proof on GitHub that `approvals.py` checks. Size changes who builds and how long the spec is, never which steps run: a step is skipped only when the owner asks, and the PR body says so (opting out: references/approvals-and-merge.md, Opting out with required: false).

| Step | Prevents |
|---|---|
| **Intent.** File the request as an issue, read it and the code it touches, ask the owner only at a fork. | building the wrong thing |
| **Spec.** In the issue, approved (`approved:spec`), with a Before merge and an After merge list. | a decision the owner never saw |
| **Build.** Workers, or the lead for a small change, under the worker's rules. | nothing: the one step that scales |
| **Gates.** The worker runs only the tests the PR affects on each pushed head; CI lints every push; the nightly runs the full suite (A check runs only if it can fail because of the change). | a broken change |
| **Proof.** The spec's Before merge list on the PR branch before review, its After merge list after landing, each against a reference the code did not produce. | works in tests, not in use |
| **Verify.** A fresh verifier, of the other model family where available, up to the pass budget. | the author's blind spots |
| **Land**, clean up everything the run created, then report. | a disk full of finished runs |

## What the project states

The loop never names a project's tools. Each step reads a section of one of these ("loop.md § Worktree" means `.agents/loop.md`'s `## Worktree`); a missing fact is a question for the owner, not a guess:

| Where | Sections | Read at |
|---|---|---|
| mise tasks (`mise tasks ls`) | `test:changed` while iterating; `approvals.py affected-tests` (else `test:changed`) on each pushed head; `check`, the full suite, only in the nightly; `loop:approvals <build\|merge> [pr]`, `loop:land <pr>`, `setup:dev` on a fresh checkout | Build, Gates, Land |
| `.gatekeeper.yml` | The policy, pure YAML, read from `origin/<base>` (the gatekeeper skill's policy.md has every key): `checks` (the gate, the `affected` tests, the `acceptance` command), `tracker` (labels and board, read by `approvals.py`, `labels.py`, `board.py`) and the rules | Spec, Gates, Land |
| `.agents/loop.yml` | The loop's operational config, resolved by omnigent-agents' `loop_config.py` (a checkout's own values in the gitignored `.agents/loop.local.yml`): `backend`, `agents.<role>` (a verifier's `session`: Independent verification), `placement`, `cloud`, `ledger.path` (default `docs/ledger.md`) | every step |
| `.agents/loop.md` | Owner; Proof on a branch (bring an instance up, tell it is up, read its log, a step to rerun after a schema or build change); Acceptance references, in order; Approvals (the owner's reasons for the settings, short); Risk criteria (optional, the project's own, in words, which the verifier reads); In use (how to judge a finding); Worktree (create and tear down); Verifier checklist; Verifier brief (`loop.py brief` puts it into each verifier brief); Never on GitHub. Prose only and optional, with a gitignored `.agents/loop.local.md` beside it. Lines an agent reads: `OMP worker profile: <name>` (an OMP worker's) and `Standing decisions: <path>` (lead.md reads it each turn). | every step but Gates |
| `docs/coding-standards.md` | Domain facts | Build, Verify |

### Settings

The gatekeeper's policy is `.gatekeeper.yml` at the repo root, read only by the `gatekeeper` skill's `scripts/gatekeeper.py`, from `origin/<base>`, so a PR can't weaken its own gate (policy.md has every key and default); omnigent-agents' `loop_config.py check` validates it and `.agents/loop.yml` in pre-commit. Its verbs (`check build|merge`, `record approval|verdict|checks`, `land [--wait]`, `report [--json]`) exit 0 allowed, 1 refused, 3 waiting; `scripts/approvals.py`, its former name, runs it too, so every `approvals.py` command here works. This skill's `scripts/loop.py` runs `brief` (a verifier's brief), `stamp` (a host verifier's report lines), `claim`, `record waiting`, `session-field` and `release`.

### Scopes

Hygiene (the hold and secret guards) holds on every branch. The workflow is per developer (`workflow.enabled: false`) and per branch: on a branch `.agents/guards.yml`'s `ignore_branches` names (`spike/*`) no step is forced, and the push-merge hook stands down (heavy-run: `cloud-run.yml`). Merge authority is per base: a PR meets its base's `.gatekeeper.yml` and `branches:` entry; under `spec.required: false` it needs no approved spec but every other proof, so a promoted spike is verified and landed from Verify on (the gatekeeper skill's policy.md, Three scopes).

## A check runs only if it can fail because of the change

**A check runs only if it can fail because of this change.** <!-- rule: no-whole-suite --> Its result is known, so it doesn't run, when it is deterministic and its inputs equal a run that passed: the files it reads, its command, the base where it reads one, lock files, toolchain pins, `local_ci_env` and platform. No role runs the whole suite on a PR; the nightly does. The rule names no language or tool: .gatekeeper.yml says which files are build inputs (`select.build_inputs`, `checks`), which variables a check reads (`local_ci_env`) and which checks are unkeyed (`select.unkeyed`).

<!-- rule: check-rule-exceptions -->
Exceptions: **The base moved and the check reads it**: it runs on what the new base commits reach (R6). **Flaky or time-dependent tests**: a pass is reused; a red retries once, by R5 (Flaky tests). **Environment-dependent checks**: the project keys the input (`local_ci_env`, a pin) or lists the check unkeyed. **Secrets and network**: unkeyed, run every time, never reused.

<!-- rule: never-select-nothing -->
Can't tell whether inputs changed: they changed. A selector that can't tell runs the narrowest set it can still name, never nothing for a change it can't classify (fallbacks: `approvals.py affected-tests`'s docstring), and selects zero only when every changed path is in a layer whose checks reach no product test, saying `0 selected: <layer>`. A selection over half the suite runs as picked (#1872).

- **R1. Once per tree.** <!-- rule: r1-once-per-tree --> No test set runs again on a tree it passed on; a pass is a gatekeeper record by tree and command (`--record`, read by `gate-record`), never a log or status someone wrote. Every push still lints its changed files, unless a record shows lint ran on that tree.
- **R2. Scope by what the change touches.** <!-- rule: r2-scope-by-layer --> A diff that cannot reach the product (agentic layer, skills, docs, CI outside the gating job) runs no product suite, only its layer's `checks` entries of `select`; a file `select` doesn't classify counts as a build input, so the product's affected tests run for it.
- **R3. Affected tests only, selected by what a test executes.** <!-- rule: r3-affected-only --> From the nightly's per-test map, else by name, against the merge commit's first parent on a PR run.
- **R4. A fix round runs only what the round's diff reaches.** <!-- rule: r4-fix-round-delta --> It selects against the last head its run passed on; a later verifier pass reruns the acceptance checks and repros the round's diff reaches, plus every repro still `NOT FIXED`.
- **R5. A red run reruns once, and only after it is read.** <!-- rule: r5-rerun-once --> A fix since the red: the failed tests plus what the fix reaches; no fix, or one that misses a failed test: the red run's own selection, same order and environment. Never the whole suite again, never the failed tests alone on an unchanged tree, never a sleep, wait loop or retry added to the test ([#1482](https://github.com/kzarzycki/agent-skills/issues/1482)). `approvals.py rerun-tests <failed-tests.json> --red <head>` picks the case; a flake is only a failed test it did not reselect, in a selection that runs green.
- **R6. The merge queue runs only the cross-change check.** <!-- rule: r6-queue-cross-change --> The `select.unkeyed` checks, the tests both the PR and the rest of the batch reach, and the floor: the affected tests of a PR with no record of its `checks.changed` run; nothing to run with a PR unrecorded is refused, and so is that head at the local queue's `land` (`approvals.py queue-select`'s docstring; batching is .gatekeeper.yml's `land` section).
- **R7. After the merge, only a tree nobody tested runs.** <!-- rule: r7-after-merge-untested --> Main's push run skips a tree the queue tested; the nightly runs the full suite only when main moved since its last green.

**The five tiers of a gate.** No tier assumes an earlier one ran lint: (1) Commit: `pre-commit` hooks, which `check build` installs where `.pre-commit-config.yaml` exists and the hook is missing (a fresh clone, a linked worktree); (2) Push: `pre-push`; (3) Recorded head: `local-ci --record` and `affected-tests --record`, which always cover lint on the final head; (4) PR CI: a step skips on a `gate-record` only when the recorded `gate` command is a strict superset of that step, else, or with no record, it runs (fail-closed); (5) Merge queue and nightly: the batch's own run.

<!-- rule: independent-rerun -->
A head at a level whose .gatekeeper.yml `risk.levels[].rerun` is on (off by default) merges only on a rerun the worker doesn't control (the gatekeeper skill's policy.md, Independent rerun). Each rule by role, the merge model, records, acceptance checks, the nightly, flaky and known-red detail: [references/check-rules.md](references/check-rules.md).

## Files, practice and approvals

[coding-standards.md](coding-standards.md) is the generic half of the standards; [issues.md](issues.md) holds issue states, sizes and board columns, which the `github-tracker` skill's github.md does on GitHub. `scripts/` is this skill's folder; `<gatekeeper>`, `<github-tracker>` and `<browsing>` are those skills' folders, which `scripts/_installed.py` finds. Run scripts from the worktree with `uv run`. In a cloud VM, run the pack's scripts from the release clone your brief names, never the vendored copy; in the pack's own repo, its plugin folders at the checkout. Each script's docstring has its flags, formats and exit codes: `<browsing>/scripts/browse.py` (worker.md, Report), `scripts/mutate.py` (verifier.md, Mutation-check the new tests), `scripts/job.py`, `<gatekeeper>/scripts/events.py` (the `gatekeeper` skill's events.md).

### Practice

.agents/loop.yml's `workflow.stage_skills` names the skill for a stage; an unnamed stage runs the default. Either way it produces:

| Stage | Must produce | Default skill |
|---|---|---|
| Intent | open questions settled, or asked in the issue | `grilling` |
| Spec | the spec in the issue, with Before merge and After merge examples and each one's reference | `to-spec` |
| Plan, only when one is named | ordered slices with checks, as a `## Plan` comment | none |
| Build | commits on the branch, its affected tests green | the worker role |
| Test, only when one is named | tests per `workflow.stage_skills.test` (invariants, deterministic `pr` profile, shrunk regressions) | none |
| Review | findings with path, cost and repro, then the verdict lines | `code-review`, by the verifier |
| Land | the PR body | `pr` |

The issue and the board hold the state and the loop merges, whatever the practice: a practice skill's own merging or state-keeping is overridden, since two writers of one state drift apart.

### Approvals and proof

<!-- rule: agents-never-approve -->
Only people approve, never a bot, and no agent on its own judgment, since an agent approving its own work is no approval; where nobody was asked, the authority is the owner's policy in .gatekeeper.yml, which `approvals.py` evaluates from GitHub. `uv run <gatekeeper>/scripts/approvals.py approve <spec|plan> <issue>` records a person's word, tied to the text's sha256 so an edit needs approving again; a person's own `approved:<point>` label added after the last edit counts too. The verifier only gives the verdict, which `approvals.py verdict <pr> <report>` posts as a review on the commit it reviewed. Which change needs whose approval or go (the `spec` and `plan` rules, `levels`, `risk.critical_paths`): [references/approvals-and-merge.md](references/approvals-and-merge.md), Policy keys and levels.

## References and roles

| Read | When |
|---|---|
| [references/adopting.md](references/adopting.md) | turning the loop on in a repo or changing its setup |
| [references/check-rules.md](references/check-rules.md) | acceptance checks, a nightly red, a `local-ci` record, a flaky or known-red test, changing the gate |
| [references/approvals-and-merge.md](references/approvals-and-merge.md) | before you approve, rate, hold or land a change, or take over or stack a PR |
| [references/incubating.md](references/incubating.md) | an issue, PR or epic labelled `incubating` |
| [references/cloud-worker.md](references/cloud-worker.md) | before starting a worker or verifier, unless `cloud.worker: none` |
| [references/placement.md](references/placement.md) | a run goes to a host, a cloud launch fails, placing or starting a verifier, a verifier harness is refused, or a native backend |
| [references/long-runs.md](references/long-runs.md) | before a test suite, gate, build or mutation run on a host |
| [references/agent-tracking.md](references/agent-tracking.md) | claims and waits |
| [references/scripts.md](references/scripts.md) | loop and verifier metrics, the Codex pass predicate |

- **Lead** ([lead.md](lead.md)): takes a request to merged PRs; a session whose brief names no role is the lead.
- **Worker** ([worker.md](worker.md)): builds a piece of the spec, or a list of findings, on its own branch.
- **Verifier** ([verifier.md](verifier.md)): reviews the PR, drives its instance, leaves the tree as it found it.
- **One-shot verifier** ([one-shot-verifier.md](one-shot-verifier.md)): a cheap Codex pass over one bundle (`scripts/one_shot.py`).
- **Proof run** ([proof-run.md](proof-run.md)): a child that makes a verifier's runs its sandbox or the busy queue refused.

The `orchestrating-agents` skill starts, messages, watches and closes agents; reports and questions are files. Review angles inside a worker or verifier are native subagents.

## Where work runs

<!-- rule: placement -->
One rule for every project, machine and role, stated only here. All loop work runs in the cloud, the lead, worker and verifier alike; a physical host only when the step needs that machine (a device, an Apple build, production or a deploy, host-held secrets or a login, a repo not allowed in the cloud). In order:

1. A Claude cloud session: the agent `.agents/loop.yml`'s `cloud.worker` names, else `claude-cloud` (references/cloud-worker.md, Cloud worker). The gate and the verifier run on the worker's machine unless its `placement` says otherwise.
2. Else a host offering the harness the step needs, under the start's capacity check; with `cloud.worker: none` every run starts here.
3. A step that needs a particular machine stays on it.

Which machines may run a project's work is each host's generic `capabilities` and `placement` (Omnigent's `GET /v1/hosts`, else the `host:` block of `~/.agents/loop.local.yml`) matched against what the repo's steps need (`.gatekeeper.yml`'s `land.needs`), never this rule: a host with `placement: manual` or the `orchestration` capability takes only a run that names it. A failed launch takes the next option (a refused, twice-failed or out-of-quota cloud launch goes to a host; a refusing, full or unreachable host passes it on), never the step run locally on a host that refused, since a refusal is that machine's configuration; with none left, stop and report the refusal. The lead's report says which run went where and why, since a run off the cloud loads a host the owner expects free.

<!-- rule: lead-own-run -->
A lead's own run (a build, a check) is one call on a pushed head: orchestrating-agents' `omnigent_agent.py claude-cloud-run [--checkout DIR] -- <command>`, which exits with the command's code (125: the cloud route failed). The pack's PreToolUse hook refuses a host test run naming that call; `LOOP_HOST_RUN=<reason>` is only for a run `claude-cloud-run` could not make or one that needs this host. With a cloud worker no head gets a gate before it merges: the worker's session records its final head (worker.md, Report; other cases: references/check-rules.md, Records a head still needs). A host step over SSH runs through `omnigent_agent.py ssh <host> --why <purpose> -- <command>`, posting the card it prints.

## Rules for every role

- **Config, not prose.** Choices that change often (models, effort, routes, hosts, budgets) live in YAML config, never skill code, prose or environment variables.
- **The owner is on the loop, not in it.** They read specs, never code. Ask only at a fork that changes what gets built, before something hard to undo, for a credential only they hold, or at an approval the policy requires. When a guard blocks a command, ask once for a scoped approval with a narrow allow rule, never an interpreter-wide one. While they are away, make the reversible decisions, log each in the decision-log issue, wait out a usage limit and resume, leave a handoff (`handoff` skill) when finished or stuck, and never idle: schedule a time-gated check and keep working.
- **Owner steps park, they don't block.** <!-- rule: held-approval --> A step only the owner can unblock (a dialog, a device, a permission prompt or classifier denial, a credential, an expiring link) stops at its first sign and releases what it holds. A tool call held for approval is waiting for the owner, not hung: never make its change by another route (REST, another tool, a script), since the approval is the owner's control. Carry on with other work, or, in a session the owner reads, end the turn `USER NEEDED` naming the prompt. Comment `Owner step: <the exact action>, unblocks <what>` unless that action's comment is there, add `needs-owner` and a decision-log checklist line, and move on; ask once, since a retry while they are away fails the same way. Before a long or unattended run, try each owner-only prerequisite once while the owner can still answer.
- **Heavy runs queue.** A suite, gate, build or mutation run goes behind `GATEKEEPER_RUN_PREFIX`: [references/long-runs.md](references/long-runs.md).
- **Long-lived processes go through `scripts/job.py`.** <!-- rule: job-helper --> `scripts/job.py start` and `scripts/job.py stop --record`, never a hand-written `setsid`, `nohup` or background shell, since job.py records what it owns, frees a lock only once the process group is gone, and refuses targets `~/.agents/host.md` protects (verifier.md, A long or locked run is detached).
- **Independent verification.** <!-- rule: brief-silent-on-author --> A fresh verifier session, never the author's. Cross-family is opt-in: a developer's loop.yml `agents.verifier.cross_family: preferred` (#4632) tries another family first among the harnesses it names and falls back to the same family with no proof; the repo's `verifier.cross_family: required` lands no same-family verdict; omitted, any family verifies. A same-family verdict's PR body says `verifier: same family`. A brief never says who wrote the code or why the verifier shares its family, since that biases the review. A verifier reviews a pushed PR head only.
  <!-- rule: verifier-session-reuse --> `.agents/loop.yml`'s `agents.verifier.session`, `reuse` or `fresh` (the old `Verifier session: reuse or fresh`): `reuse` keeps one session across a PR's passes (lead.md step 7), independent of the author but not fresh: it anchors on its own findings and triage replies can persuade it.
- **Nothing private on GitHub.** <!-- rule: nothing-private-on-github --> A post can't be taken back, so nothing posted names a host or a local path, and nothing posted or committed names a private project, product or customer (`LOOP_DENY_LIST`). An Omnigent session link is fine.
- **Reports are files**, sent as a path to whoever started the agent (orchestrating-agents, Reports are files).
- **Evidence, not claims.** <!-- rule: real-exit-codes --> Report each step's real exit code (a chain's is its last command's); prove a tooling change with a live round trip and "can't" with a real call. Before saying done, check each item of the owner's feedback against what shipped, their example as one case of a class.
- **Stop on repeated failure.** <!-- rule: stop-on-repeated-failure --> Three tool calls in a row failing with the same error, even different calls or a permission classifier failing closed: stop and report yourself blocked with the error line, since every retry is a full-context turn.
- **Flaky tests.** <!-- rule: flaky-and-known-red --> The rule's exception (A check runs only if it can fail because of the change): a red retries once, by the runner's own retry or R5's `approvals.py rerun-tests`, never the whole run nor the failed tests alone, and never a sleep, wait or retry in the test (R5). A test green only on retry gets an occurrence on its one `Flaky: <test id>` issue, and a skip PR from main at the third.
- **Known-red tests.** A red the diff doesn't explain is skipped with a marker linking a new issue, filed in the same change, never waived or listed as expected, since a list keeps its cost on every PR and a waiver hands the red to the next lead (references/check-rules.md, Flaky and known-red in detail).
- **Land small and soon.** Branch off a fresh `origin/main` and merge once the gates pass, since a long-lived branch goes stale and a pile of them breaks main as they land. An epic lands one PR per sub-issue, each off main; unusable work lands unexposed (no entry point, or a flag the docs don't name), and the sub-issue that exposes it comes last.
- **One concern per PR.** <!-- rule: search-before-filing --> A change the spec's diff doesn't need gets its own PR from main; a finding goes on an open PR only when it makes that PR wrong or unmergeable (a blocker or major, a bug it introduced, its CI red, a break on main it would cause), since anything else restarts its review and couples two concerns. Before filing or fixing, search the open issues and PRs for the symptom and add to what you find. Never push to a PR someone else owns, and take one over only on its lead's word (or whoever started the leads), never because it looks idle, since it may wait on CI or an answer its lead owns (references/approvals-and-merge.md, PRs: concerns, stacks and takeovers).
- **Stacks are one deep.** Stack only when waiting isn't possible, and only on a PR already in Land, since a base still in review changes under its stack; move it onto main the moment its base lands.
- **Revert first.** When main goes red after a merge, or a merged change proves wrong, the first fix is a revert PR off main, since a revert returns main to a state that passed while a fix forward holds every merge back; the fix forward is a new change.
- **Review trail on the PR.** The PR is a draft from its first push; each verifier pass is a review `approvals.py verdict` posts, which is the verdict. The worker resolves only threads it fixed (`ADDRESSED`), the lead the rest (`WONT_FIX`, `INVALID`); the owner may override any of it, and alone dismisses a teammate's `CHANGES_REQUESTED` (an agent only when the owner asks in the session, quoting the ask). CI skips drafts: the worker's affected-test run is a draft's check.
- **Remove, don't append.** <!-- rule: remove-dont-append --> Remove a thing as if it never existed; a costly manual step becomes a deterministic tool; a routine with nothing to do succeeds silently.
- **Models.** Model, effort and harness come from configuration: the flags over the four `loop.yml` files (the checkout's `.agents/loop.local.yml`, the repo's `.agents/loop.yml`, this machine's `~/.agents/loop.local.yml`, the setup's `~/.agents/loop.yml`), then the harness (the backend's Model and effort section). A PR rated high never gets a `by_risk.low` entry. A capacity failure takes the next placement option, else retries later on the same model. Out of quota: the other family in a fresh session briefed from the notes, spec and PR, never a fork, since a fork re-reads the whole transcript; revive a stuck agent rather than restart it.
- **Turns.** <!-- rule: turn-endings --> A turn the owner reads (not a child's path-only reply) ends `DONE`, `STILL WORKING` or `USER NEEDED`, which wins over an earlier `DONE`. A status reply opens with a tl;dr: the step with links to the spec, PR and instance, what is blocked, what the owner must do (or "nothing"), each open question restated. A report naming an automation change (skills, hooks, settings, prompts, gatekeeper or board rules) carries its diff (the PR's `/files` link). Past about 150K tokens, offer the owner a compact command with the summary to keep.
- **Landing.** Once the last verdict is satisfied and triaged with no core finding open and the ledger is updated, `approvals.py land <pr> --wait` marks it ready and lands it with every landable PR, with no gate step; it merges only when the newest verdict covers the head, a queue's batch check is green, and any go the risk asks is on that head.
  <!-- rule: carried-verdict --> Any commit after the verdict needs a pass, unless the head has the verdict's tree or only takes the base in with no hand edit (references/approvals-and-merge.md, Carried verdicts); a triage or comment is no verdict.

## Triage

Judge each finding by how the system is used (loop.md § In use), not by what a hostile input could do. **Path**: core (hit every run), edge (real but rare), theoretical (never produced). **Cost**: silent (wrong result, lost data, a leak) or visible.

| Path | Silent | Visible |
|---|---|---|
| core | fix now | fix now |
| edge | fix if a one-liner, else fail-fast guard + ledger | ledger |
| theoretical | reject, one line why | reject |

A fail-fast guard turns a silent wrong answer into a loud refusal at the boundary, with a `ponytail:` comment. A rejection costs one line in the PR body. A fix that needs a new mechanism, or a finding reported twice, is a design change: one note or ADR naming the class and the one mechanism, built once, not iterated against the verifier. A finding that contradicts the spec may be fixed by correcting the spec. The ledger (`.agents/loop.yml`'s `ledger.path`, default `docs/ledger.md`) gets one line per entry (what, where, guard, what would make it matter, issue), written by the lead in the fix commit and read first by the verifier, which doesn't re-report it. Everything real left unfixed is placed before the report, so closing the issue stays honest: within its acceptance, the issue stays open and the PR closes a new sub-issue holding the part done (`Part of #n`); outside it, a new issue; caused in another repo, an issue there too ([issues.md](issues.md), Placing what a PR leaves unfixed). A rejected finding gets no issue.

## The pass budget

<!-- rule: cap-line -->
The loop owns the pass budget: 3 passes by default, `workflow.max_passes` in `.agents/loop.yml`, which the gatekeeper never reads (a `SATISFIED: no` fails `check merge` at any pass). Pass 1 reviews the full diff, each later pass the diff since the last report (R4). `loop.py brief` starts no pass past the budget's one scoped pass; passes the `verifier.cross_family` policy cannot land and force-pushed ones are not counted. When the last pass under the budget leaves a blocker or major open, the lead fixes them and runs one scoped pass past it, or narrows the change and files the rest as a follow-up issue, or escalates for a go, or parks the PR. Below the budget an unsatisfied verdict gets another pass; a satisfied one lands at any pass. The budget adds no risk and no owner stop: the PR's own rating decides whether its merge waits for a go.
