# Adopting a repository

### Adopting the loop

To start a repo on the ladder, the gatekeeper skill's `scripts/init.py` scaffolds `.gatekeeper.yml` and this skill's `scripts/init_loop.py --rung <2|3>` scaffolds `.agents/loop.yml` and a starter `.agents/loop.md`, both additively (`docs/progressive-adoption.md`, Scaffolding a rung); the files below are what a rung 3 project takes on top.

Every agent reads `.agents/loop.md` on every step, like a system prompt, so it holds only what agents act on, with a reason only where it changes a decision; history and evidence go in the PR or issue that set the line.

kzarzycki/project-templates holds the repo files the loop runs on, so the pack keeps no
second copy. A new repo starts from it with Copier
(`copier copy --trust gh:kzarzycki/project-templates <dest>`); answering yes to mise, the
agent layer, the engineering pack and the engineering loop sets `loop_enabled`. An existing
repo takes these files from it. They are Jinja with includes, so render the template for the
repo's `project_type` into a scratch directory with `copier copy` and copy the rendered files:

- `mise.toml` tasks: the `check:`, `lint:`, `test:`, `ci:`, `loop:`, `setup:` and `agent:`
  groups, with the old names as aliases;
- `.pre-commit-config.yaml`: the git hooks, each one a caller of a mise task;
- `.github/workflows/`: CI, which runs every `check:` part on a head whose tree has no pass record, says which record it found on one that has, and still reports success (SKILL.md, A check runs only if it can fail because of the change, R1), and the `loop:approvals`
  workflow, which turns `mise run loop:approvals merge`'s exit into the `loop:approvals`
  commit status on the head (0 success, 1 failure, 3 pending, since a job's own result can't
  hold a merge as pending), runs again when CI completes, and removes `approved:merge` on a
  push;
- `.github/check-paths.yml`: each part's path filter;
- the test runner's retry of a failed test, once (SKILL.md, Flaky tests);
- `.github/rulesets/main.json`: a ruleset on main allowing squash merges only, requiring
  the one check `loop:approvals` and no up-to-date branch, since no CI check gates a PR head
  (references/check-rules.md, Merge model). The ruleset picks `land`'s merge queue. Without a
  `merge_queue` rule it is the local merge queue: `land` merges each PR on its satisfied
  verdict within one call, with no gate step. With one it is the GitHub merge queue: `land`
  enqueues each landable PR, and the queue's `merge_group` check, the one test run on the
  merged tree, runs only what R6 selects, the unkeyed checks and the cross-change tests with the floor (SKILL.md, A check runs only if it can fail because of the change) and merges it, so nothing heavy runs
  on a laptop and no test runs twice. It suits a project that has code built around the queue.
  CI then needs `merge_group` triggers and `loop:approvals` success on the queue's commit. A private repo on
  GitHub's free plan has no rulesets, branch protection or auto-merge, so the ruleset can't be
  applied: `land` reads no required checks there, merges directly once its proofs hold, and
  says GitHub enforces no rules there, since its proofs are the only gate. `mise run
  setup:github` applies it; GitHub layers it on top of the repo's own rulesets, which it
  leaves untouched, and reverting deletes only it. `setup:github` also syncs the repo's
  labels with `<github-tracker>/scripts/labels.py` (github.md, Labels). The files here are also what
  `<github-tracker>/scripts/rulesets.py check` compares the live rulesets against, one line per difference
  (`rulesets.py snapshot` writes them from a repo set up by hand): GitHub sends no alert when
  a ruleset is deleted, disabled, narrowed or given a bypass actor, so a project runs the check
  on a schedule, for example from its hygiene job.
  Which settings live on GitHub and which in `.gatekeeper.yml`, with what each does when off: the gatekeeper's policy.md, § Where each setting lives.

**Which token the agents use.** What the token can do bounds what a misbehaving agent can undo.

- *In an organization:* a fine-grained token with the organization as resource owner. Repository
  permissions: Contents, Pull requests, Issues, Commit statuses and Workflows read and write;
  Metadata and Actions read. Organization permission: Projects read and write (`board.py`
  writes the board through GraphQL). It gets no Administration, so the rulesets bind the agents.
  Open question, unproved: `approvals.py check` reads each head's check runs
  (`commits/<sha>/check-runs` and `check-suites`, plus the `actions/runs` that name them and the
  commit statuses). GitHub's fine-grained permissions table lists the `actions/runs` and commit
  status routes (under Actions and Commit statuses, read), but it has no Checks permission and
  lists neither check-runs nor check-suites. If the token can't read check runs, `check` has no CI result to
  read and `check merge` can't tell a green head from a missing one, so it holds the merge
  (it has no fallback to the statuses alone); until someone runs
  `gh api repos/<owner>/<repo>/commits/<sha>/check-runs` with such a token and records the
  answer, treat the gap as real.
- *On a personal account:* a fine-grained token can't reach a repo the account only collaborates
  on, nor a user-owned Projects board, so the loop needs a classic `repo` token (plus the
  `project` scope for `board.py`). That token is admin, so rulesets don't bind it; the
  protection is detection: no-bypass rulesets plus `rulesets.py check` run on a schedule (the command ships, the schedule doesn't: issue #1041).
- *Renewal:* the `github-authentication-token-expiration` header of `gh api -i user` shows
  when a token runs out.

Hooks are git hooks, installed by `mise run setup:dev`; no check runs from a coding agent's
harness hook. A commit runs the `lint:` tasks on the staged files (a cloud session skips it, so the CI's `lint` job on every PR push is the lint that always runs: R1), and a push runs
`check:secrets` and the worker's one affected-test run (`approvals.py affected-tests`, else `test:changed`: worker.md, Gates and push), which the worker doesn't run a second time. The proofs stay off the push, because a push is
reversible and a draft can't merge: `loop:approvals build` runs when the branch is cut, and
`loop:approvals merge` on ready PRs in CI.

A PR stays a draft until SKILL.md, Review trail on the PR's ready condition holds (a satisfied verdict with no core finding open,), so CI skips its
jobs on draft PRs (`if: ${{ !github.event.pull_request.draft }}` on each job) and lists
`ready_for_review` in its `pull_request` types, so marking a PR ready starts them.
Merge-queue (`merge_group`) runs have no draft.

#### Moving a repo onto the rule set

A repo keeps only what really differs per repo: its loop configuration (`.agents/loop.yml`) and its
`.gatekeeper.yml` (step 2), its `checks` section included.
Anything else repo-local that implements a loop rule is a copy to delete (step 3), since a rule fix in the
pack reaches a copy only by hand and each copy drifts on its own. A repo's migration story is then the
release tag, the config block and one row per deleted file with its kind from step 3, and links here.

1. **Install the pack at a release tag.**
   - `apm.yml` pins `kzarzycki/agent-skills/engineering` to an `engineering-v*` tag; `apm install` writes
     `.claude/` and `.agents/`. Renovate or a scheduled `apm update` moves the pin.
   - Delete what reads the pack another way: a host checkout path, a vendored copy of a pack directory, a
     script that copies skill files in.
   - `apm audit` shows no local edit to a deployed skill. A needed change goes upstream as an agent-skills
     issue.
2. **State the project's facts in `.gatekeeper.yml`.** The rules are the pack's; the repo supplies
   only its facts:

   | Key | What the repo says | Rule |
   |---|---|---|
   | `land.queue` | `mergify`, `github`, or none | R6 |
   | `land` batch keys | batch size and wait, or per-PR | R6 |
   | `select.layers` | which paths are docs, agent config, CI config, infra; which checks each reaches | R2 |
   | `select.build_inputs` | lock files, toolchain pins, test-runner config, and the affected-test selector's own code and map: a change to the selector can't be judged by the selector it changes, so it runs the whole suite | R3 |
   | `select.unkeyed` | checks every PR head runs | R1 |
   | `select.shards` | optional, only where runners allow | R3 |
   | `timeouts` | `test` and `run` | every run's limit |

   Its `checks` section names the selector, `affected: <command>` (R3), and, where the project has
   acceptance checks, `acceptance: {tests: <command>, budget: {spec: <minutes>, nightly: <minutes>}}`.
3. **Delete the local copies, by kind.**

   | Kind | What it looks like | Replaced by |
   |---|---|---|
   | Selector | a script that maps changed paths to tests, or a path-filter file read by repo code | the pack's `affected-tests` with its fallback to the narrowest set it can name; paths move to `select` |
   | Red rerun | a script or workflow step that reruns failed tests or a failed job | R5 |
   | Queue selection | a queue job that reruns each PR's own tests or the whole suite | the cross-change set with the floor (R6) |
   | Push run | a run on main for a tree the queue tested | R7 |
   | Nightly | an unconditional cron, or a repo-local "main moved" guard | the pack's nightly (R7) |
   | Release or tag run | a full-suite run on a tagged tree the queue or nightly already tested | a read of the record (R1) |
   | Hook | a pre-push hook that runs product tests | the recorded head run (R1) |
   | Limits | per-test timeouts, job `timeout-minutes`, queue timeouts set by hand | `timeouts` |
   | Carry rule | prose in `.agents/loop.md` saying when a result carries to a new tree | R1 |
   | Duplicate skill text | a second copy of a pack skill under another path | one path |

   Keep only the loop configuration from step 2, plus the project's own check commands (`check:*` tasks and
   the like), which are the product's checks, not loop rules. A file that decides when, where or how often a
   check runs is a loop rule: if it isn't step 2's configuration, it's a copy to delete.

After a migration, the repo's loop-specific content is its `.gatekeeper.yml` and `.agents/loop.yml`, and
nothing else.
