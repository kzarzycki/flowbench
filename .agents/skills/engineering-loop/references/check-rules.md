# Check rules and the merge model

**Merge model.** Each role runs its tests under the rule (SKILL.md, A check runs only if it can fail because of the change):

- The worker runs only the tests the PR affects, on each head it pushes, never the whole suite, and no gate of
  record but its one `local-ci --record` on its final head, and writes the e2e tests that prove the change
  (worker.md, Gates and push).
- The verifier reviews as always, and proves the change with those e2e tests, running no full suite (verifier.md,
  Run the checks yourself).
- Without a merge queue, `land` merges the PR on the verifier's satisfied record and its head's pass record (R6), with no gate step: no
  full-suite run and no rerun at land. The head's CI reads the worker's record for its tree and runs its checks only without one.
- With a merge queue (GitHub's, or Mergify's under `land.queue: mergify`), the PR head's CI still runs only where
  the head's tree has no record. The queue's batch check is the one run on the merged tree, and it runs only what R6
  selects (Each rule by role). Nothing else reruns at land.
- The nightly runs the full suite (Nightly). Main may stay broken until it does, since a break shows within a day
  and costs less than a full run on every PR.
- Owner-only merges (the top `risk.levels` rule's `paths`, and a project's own owner-only paths) stay as references/approvals-and-merge.md, Policy keys and levels
  says: the owner's go is on the head that lands.

## Narrowed mode

Narrowed mode is `.gatekeeper.yml`'s `checks.changed: <command>`. Its command is the whole narrowed check: the project's selector plus its cheap whole-repo lint and type checks, as one task (such as `mise run check-fast`), reading the base from the variable `checks.gate_base` names, else `GATE_BASE`. It selects from the diff against that base and from nothing else the pack provides: it runs on a clean checkout, often a fresh clone, a cloud VM or a CI runner, with only the base variable set. A selector that can't tell which tests a change touches (pytest-testmon without its local data file, or a `<rev>` git can't resolve, such as the all-zeros SHA of a new branch) falls back as SKILL.md, A check runs only if it can fail because of the change says. A stateful selector says in the project's `.agents/loop.md` how the project supplies its state (CI caching it keyed on the base commit, say). The worker runs it as `uv run <gatekeeper>/scripts/approvals.py affected-tests`, against the merge base with the branch's base; a merge queue's batch check runs `affected-tests --base <rev>` with the base tip the batch merges onto, so it selects over the batch's combined diff. `checks.full`'s variable assignments do not apply to the narrowed command: a project writes any variable its checks need in `checks.changed` itself. Without `checks.changed`, a merge queue's batch check runs the full check instead of the selection. The pre-queue run is that same selection and nothing narrower: the worker's proof before `READY FOR VERIFIER` and the verifier's own run are `checks.changed` (`approvals.py affected-tests`), run in the queue's environment so that a root rule test the PR did not change, and a test that reads where it runs, fail before the PR is queued, never "the changed test files" (#2455; whether `check build` or `land` refuses a head with no recorded run is left to the project's policy).

The risk of this model is a main that breaks between nightlies: a test the selector misses (a data file, config, a script run as a subprocess), or two PRs each green alone that break together where no queue tests them together. Its guard is the nightly's full suite and the issue it opens on red (Nightly). Without `checks.changed`, the worker runs `mise run test:changed`, and `approvals.py check build` says in one line that every gate runs the full check.

**Gate records.** `approvals.py local-ci --record` runs .gatekeeper.yml's `checks.full` (default `mise run check:all`), or
each step of `checks.steps`, and records a clean, green run by tree and command: in the clone's git dir, and by a plain
git push as the ref `refs/loop/gate/<tree>-<key>` (the branch `loop-gate/<tree>-<key>` where origin refuses a ref, as
a cloud session's proxy does), so any host or cloud session reuses the pass with no host credential, and a red run
records nothing. The loop runs it on a PR head only for the worker's one run on its final head (worker.md, Report) and
the cases of Records a head still needs; a ready PR's CI reads that record by the head's tree (`gate-record <head>`),
and `local-ci <pr>` at landing posts that pass rather than running the check again. A project's own gate script never
writes a record: it is `checks.full`, and this call runs it. The `gate` commit status only shows a pass on the PR, and no
decision reads it, since anyone who can write a status may type one. A `checks.steps` step may name `paths`, globs of
the files it reads, and its pass is then reused on any tree with the same inputs: a project whose docs no step reads
gives every step `paths` that leave `docs/**` out, and a change to `paths` is high risk, since a wrong glob passes a
step that never ran on what it reads. A project whose check reads environment variables (a tier, a scope) names them in
.gatekeeper.yml's `checks.env`, cleared for the run so a host's own setting never changes what a pass proves; the tier
the merge needs goes in front of the command in `checks.full`. The step kinds (`any`, `host`, `linux`, `on_demand`)
and `paths`: the gatekeeper skill's policy.md, `steps`. How a pass is keyed, published, reused and pruned, the
prefix each step runs behind, the detached run and `local-ci --status <head>`, and what is refused: the gatekeeper skill's
verbs.md, `check build`, `check merge`, `land` and the other verbs.

**Acceptance checks.** Each scriptable Before merge line of a spec becomes a check committed in
its PR, so a later change that breaks the example fails a run rather than a reader's memory.
The acceptance command runs one spec's checks: with `.gatekeeper.yml`'s optional `checks.acceptance.tests:
<command>`, it is `<command> <issue>`, which the project wires however its suite selects tests
(a tag or marker, a name filter such as `#842` in the test name, a folder per spec), prints one
line per check and exits 0 when all pass; the loop names no runner. Without it, it is
`uv run <gatekeeper>/scripts/acceptance.py <issue>`, which runs every executable file in
`acceptance/<issue>/` at the repo root (a shell script, a SQL client call, an HTTP call, any language), prints one
line per file and the total, and exits 2 when there is nothing to run, so "no checks" is never read as "passed".
An issue that extends a check another issue owns, rather than copying a slow one, links it into its own folder
(`acceptance/<issue>/<file> -> ../<other issue>/<file>`) and names its own path, so `acceptance.py <issue>` runs it (and `--all` runs it once per folder).
`--all` runs every `acceptance/*/` folder, for a nightly. Its docstring has which files it runs or skips, the line
formats and the exit codes. The worker runs it on the head before its report (worker.md, Report).
One spec's checks finish within 10 min on the gate's machine and the `--all` run within 90, or
the minutes of `checks.acceptance.budget` (`spec`, `nightly`), since each
minute adds to the spec's and the nightly's run time: a longer check is split or moves to the nightly. Over the
budget the runner prints one line saying so and still exits on the checks' result, since the
budget is a signal, not a gate.

**Nightly.** After a merge nothing reruns a spec's checks but the project's nightly, and
nothing else runs the full suite at all (Merge model), so the
nightly runs the project's full suite, which holds every spec's acceptance checks, plus
`uv run <gatekeeper>/scripts/acceptance.py --all` where the project uses the
`acceptance/<issue>/` folders; the workflow itself (its schedule, where it runs) is the
project's. It runs only when the default branch moved since its last green (the newest scheduled
run that passed, read from the forge): on an unmoved branch it can fail because of no change, so it
skips and links that run (SKILL.md, A check runs only if it can fail because of the change). The nightly's first step calls `python3 <this skill's folder>/scripts/nightly.py moved schedule`, a push run on the default branch calls `moved push`, which skips a tree a merge queue's batch run already tested, and a tag-check job that runs the nightly's suites calls `moved tag`, which skips them when a green nightly ran the tagged commit (only the suites the nightly runs are guarded); each writes `skip=true|false` to `GITHUB_OUTPUT` and runs the checks on any forge failure (the comment above `moved` in nightly.py has the modes, the `land.queue` it reads and the job's permissions; a GitHub queue's batches are `merge_group` runs, so the workflow needs that trigger). When it ends red, it calls `uv run <this skill's folder>/scripts/nightly.py red
--last-green <sha> --red <sha> --run <url>`, which opens one issue
`Nightly red since <short sha>` listing the PRs merged since the last green, or comments the new merges on it while
it is open, so a person or a lead bisects from a short list rather than the whole history (its docstring has the
arguments, the deny-list check and the exit codes). A new red test that no merge on the list explains gets a skip marker with its issue (SKILL.md, Known-red tests) in the same change, so the next run is green and the fix stays tracked. That
issue goes through the loop like any other: a lead bisects the listed merges, and the fix or the
revert of the merge that broke main lands as a PR, never a push to main. A project's worker heads run narrowed
from the pack once its `.gatekeeper.yml` names its `checks.changed` command; what it adds itself is that
command (its selector plus its cheap lint and type checks, one task), a merge queue's batch check
of `affected-tests --base` where it has a queue, and the nightly workflow that runs the full suite
and calls `nightly.py red`. Until a project has that nightly, nothing runs its full suite, so it
adds the nightly before it adopts this model.

**Fixing the gate itself.** `land` reads `checks.steps` from the default branch, so a PR that changes them lands under the old
policy, which still runs the step the PR moves (to `where: linux`, say) on a host where it can't pass. Run from a host where
the step runs, a clean checkout of the merge tree `land` will build (`git fetch origin pull/<n>/merge`, or the queue's
branch, then `git checkout --detach FETCH_HEAD`) and `approvals.py local-ci --record` there records and pushes the step's
pass, so `land` reuses it by tree and command and runs no step again. `local-ci` plans from `origin/<base>`'s policy, the
one `land` reads, never the checkout's own, so a PR cannot loosen its own gate: the plan holds the steps `land` will ask
for, including one the PR moves or drops, and each pass is keyed on the base's `checks.steps` setting. A PR that changes
`checks.steps` therefore gets passes under the old setting, and `land` finds them. To plan from the checkout's policy in a
test or preview, set `GATEKEEPER_POLICY_FROM_WORKING_TREE=1`; a real run never does.

## Each rule by role

What SKILL.md, A check runs only if it can fail because of the change states in one line each, in full where no script's docstring already holds it.

- R1: lint and format checks run on a PR head's changed files with no tests and no build (a lint-only task, a required check that reports on every push, drafts included), about a minute of Actions time a push; a record of the tests alone proves no lint, since a cloud session may have run no commit hook: no gate assumes one ran. A PR CI step skips on a `gate-record` only when the recorded `gate` command is a strict superset of that step (the `lint` job's `lint-changed` against `check-fast`, #2422), and runs normally when no record exists or reading it fails (fail-closed). Where: the worker (its push hook and affected-test run are one run), PR CI on ready, a merge of the base or a reword that changes nothing the tests read, the queue, the verifier, main's push run after the queue tested that tree.
- The selector's fallbacks when it can't tell exactly: a precise selector that can't run (no per-test map, no testmon data, a base git can't resolve) falls back to the next coarser selection and a base to the merge base with the default branch; a test-setup file (a `conftest.py`) runs the tests under its directory; a file a test reads by path runs that test; a file no test names runs its package's or directory's tests; a build input (`select.build_inputs`) runs the whole suite. A zero selection's record says `0 selected: <layer>`, still keyed `select.checks: none`.
- R2: where: the worker, PR CI, the queue, the verifier's pass on an instructions change (lead.md step 7). R3: the worker, the queue, the nightly-built map.
- R4: where: worker fix rounds (`affected-tests --base <the last head its run passed on>`), the lead's stale-proof check before a pass, the verifier's later passes.
- R5: where: CI job reruns, the merge queue's red entry, `land`, the nightly's red, the verifier, the flaky retry. A red run that listed no failed test id has no flake candidate; a rerun that ran no test prints why and is never "red again" (`rerun-tests`'s docstring).
- R6: the local queue's `land` refuses a head with no record of the `checks.changed` run (`gate-record <head> -- <the narrowed command>`), naming the `affected-tests --record` that makes one; a project with no narrowed run (no `checks.changed`, or a `checks.steps` with two or more steps that are not `on_demand`) reads its gate's `local-ci --record` there, since its gate is the run that tests the PR. The queue merges only on a check its test step sets once it ran its selection, so a path that skips that step merges nothing and says why. A record of the gate alone proves no test, and without `checks.changed` every PR's own tests run. Without a per-test map the queue falls back to the entry's affected tests, saying so and why. GitHub's and Mergify's batch checks run the lines `approvals.py queue-select [<base>]` prints for the batch at HEAD, each to pass; the local queue runs no test. Batch size and wait are .gatekeeper.yml's `land` section (`batch_size`, `batch_wait_seconds`), from which `approvals.py queue-config` renders the queue's config.
- R7: where: lead.md step 9's read of main's push run, and the nightly (Nightly).

## Flaky and known-red in detail

- A project's test task retries a failed test once with its runner's own retry option and prints each test that passed only on the retry; the run is then green. A runner's own retry right after a failure, in the same process, stays. Without one, `approvals.py rerun-tests` gives R5's selection; all green, the run is green, and the report gives each command with its exit code.
- Each test that passed on a retry has one open `kind:bug` issue titled `Flaky: <test id>`: search the open issues for the id before filing and comment each occurrence on it (head SHA, PR, run, failure line), so two leads find one issue and its comments count the occurrences. An occurrence is its head SHA plus the failing run (a CI run's id, else the time the local gate started); a pair the issue already has is not a new one. The third occurrence gets a PR from main that skips the test, citing the issue, which stays open for the fix. A test red on both tries is a real failure: run it on main before blaming the PR.
- A test that fails only under load usually asserts on wall-clock time: the fix is an injected clock (`now`/`sleep` parameter or fake clock) asserted on its own time, and a real-time wait is bounded only by `timeouts.test` (the `tdd` skill, Tests worth keeping).
- A known-red test is marked with its runner's skip linking a new issue (pytest: `skip`, or `xfail(run=False)`, with `reason="<why>, #<issue>"`), and that issue, the fix's home, is filed in the same change. The nightly's new red (Nightly) gets one PR from main that adds the marker and opens the issue. The project's repo check refuses a skip without an issue link, since an unlinked skip is a test nobody tracks. A project that keeps an expected-failures list turns each entry into a marked skip and drops the list. A skip for an environment (a missing tool, an opt-in flag) names it and needs no issue.

## Records a head still needs

A host makes no gate pass for a cloud worker's head, since the worker's VM already holds the checkout and build and the host's cores run the sessions, and no session is started per head just to make a record (SKILL.md, Where work runs). Beyond the worker's run on its final head, a head gets a record only in two cases: a configured `head_proof`, by `local-ci --record --head-proof`, since plain `--record` publishes no proof status and `land` stops at the missing proof before it reads CI; and a `host` step of `checks.steps`, which no cloud pass can cover. For the first, when `local-ci <pr>` on a host finds no pass for the head, have the worker run the command above on that head and push its record, then run `local-ci <pr>` again; never `--run` it, or `--record` it, on the host. A `host` step has its own follow-up, since the worker's retry can't make its pass: `local-ci --record` in the VM leaves it unrun and exits 0 with no pass on the whole gate, so pass the step on a host on that head. A `head_proof` in a project with a host step needs both: `local-ci --record --head-proof` returns with the host step left, before it publishes the proof, and `land` stops at the missing proof before it builds a batch, so neither recovers it. Get the host pass on the PR head first, then publish the proof by running `local-ci --record --head-proof` on that head from a host that can run the steps, since only then does it see no step left. A host step over SSH runs as SKILL.md, Where work runs says (orchestrating-agents' `omnigent_agent.py ssh`, its Omnigent backend, Host steps over SSH).
