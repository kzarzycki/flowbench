# Policy

`.gatekeeper.yml`, pure YAML at the repo root beside `.mergify.yml`, holds the gatekeeper's policy, which
`approvals.py` reads, so a team that takes only the gatekeeper writes no loop file; `.agents/loop.md` keeps the prose
for people and agents: why a path is critical, how to judge a finding, the risk criteria in words. The loop's
operational settings are not policy and live in `.agents/loop.yml` (Operational settings, below). `uv run --python '>=3.11' approvals.py check setup` is a consumer's gate on a pack upgrade: it reads the policy this way and
scans the repo's mise config and workflows for a pack script run without `uv run` (README § Upgrading the pack). `approvals.py check policy` reads only the policy, as every loop step does, and exits 1 with the refusal `land` would print (a legacy Markdown layout, a value off this pack's schema), so a cloud session started on a release newer than the repo's pin stops before it builds (#4364). `approvals.py` reads the file
from the base's copy on `origin/<base>`, never the checkout's: the base the
PR a command acts on merges onto, the ref `land` builds on (`check`, `land`, `local-ci <pr>`,
`approve merge`, `brief`), else the default branch. `land` fetches the base before
it reads the policy (what it needs of the place it runs, its key, which drafts to ready) and reads it again after
its fetch under the landing lock, so a policy another land changed meanwhile decides the batch:
it places the land again (refused, the lock released, where the base now needs what the place it
runs lacks; signed with the key it now names), and a draft it readied that the new policy would not
ready goes back to draft. A failed fetch before the lock readies no draft. So a PR can't
loosen its own gate and a checkout behind its
base can't hold an old one: a working-tree copy that differs gets one line naming the file and
both commits, and only a checkout without that ref (no `origin`) reads its own, with a line
saying so. The working tree's copy is read otherwise only by `check setup`, `queue-config`, `timeouts` and
omnigent-agents' `loop_config.py check` (pre-commit), and by `local-ci` and `affected-tests` where `origin/<base>` has no
`.gatekeeper.yml` yet (the PR that adds it), saying so once. A PR that changes the gate is therefore gated, recorded and landed under the base's
gate, and its own applies from the next PR on. A key, section or value the pack has removed (such
as `loop.delegate`, `land.where` or `levels.<level>.merge: owner`) is a problem in the policy a change
writes, not in the one it is judged by: every read of the base's copy drops the key or section, or reads the
value as its replacement (`owner` as `approval`), with one `ignored:` line on stderr per run naming it, its issue
and the fix, and only `check setup` refuses it, in the working tree's copy, naming it, whatever the base sets. So a
PR that bumps the pack and deletes a removed key runs every loop step under the meaning it lands with, and a
policy that still sets one can't merge where CI runs `check setup` (#3428). The file is YAML because a person
reads and edits it by hand as `key: value` under section names, a list one item per line,
and it is typed (a boolean, a number and a list are each their own kind, so none is a
string the reader guesses at). A string needs no quotes unless YAML would read it otherwise:
one that starts with `*`, `&`, `!` or `[`, holds `: ` or ` #`, or reads as another type.
YAML 1.1, which PyYAML follows, reads `yes`, `no`, `on` and `off` as booleans and `1.10` as
the number 1.1, so `approvals.py` matches each value's type exactly and refuses, naming the
key, a value or name YAML read as something else: quote it. A value names a thing (a label,
a glob, a skill, a branch, a kind of spec), never a rule in words: which specs the policy
approves is a list of kinds, not a phrase such as `auto unless risk` whose meaning lives in
the reader, so a person reads the policy off the file and may name any part of it.
`approvals.py` refuses, naming the key, a section or key it doesn't know and a value of the
wrong type, so a mistyped setting is never read as a rule nobody wrote; a repo without the file has no policy, and
every key's default holds.

The scripts read the file with PyYAML, the one package they need beyond the standard
library. Each declares it inline (PEP 723), so `uv run <this skill's folder>/scripts/approvals.py` installs it
into uv's cache on first use and nothing is installed by hand; uv comes with the project's
mise. Run with a bare `python3` that lacks PyYAML, a script exits with one line saying to
run it with `uv run`. They need Python 3.9 or later, except `check setup`, which needs 3.11 (it reads mise's TOML). Every key is optional:

```yaml
spec:
  # specs approved by policy, with no owner record; any other waits for the owner, but a migration
  # row its approved parent story covers, whatever this says (SKILL.md, Specs).
  # `auto: true` approves every spec, and by default the risk rule then holds the spec, not the merge
  auto:
    - bug
    - follow-up
    - sub-issue
    - paths:   # a spec labelled spec:paths whose PR stays inside these globs
        - mise.toml
        - docs/**

checks:
  gate: GATE_TIER=full mise run check:all   # the merge check, and the variables it sets
  machine_exit: 78   # the gate's exit for "this machine isn't ready": local-ci refuses it as a machine fault
  required:   # checks that must be green on the head though the forge requires none
    - ci-tests
  affected: mise run check-affected   # the narrowed check; without it every batch check runs the full gate
  report: .qualify/junit.xml
  cost: {cores: 4, gb: 8, reserve_gb: 2}
  acceptance:
    tests: mise run acceptance --
    budget: {spec: 10, nightly: 90}
  gate_base: LOOP_BASE
  wall_clock_variable: SELECT_SECONDS

loop:
  cap: 3
  local_ci_env:
    - GATE_TIER
  required: false
  forge_remote: fork   # the remote the forge's repo is on where a branch has no upstream (default: the current branch's upstream's remote, else origin)
  short_seconds: 120   # a job expected to finish within this takes the host's short lane; 0 turns the lane off
  pre_land: python3 scripts/check_fork.py   # land's check of each PR against the base, before it batches them
  pack_staleness: refuse   # approvals.py exits 1 at start when its checkout is behind its upstream and the script changed there (default warn; omnigent_agent.py only warns)
  stalled_after_hours: 12   # check stalled lists a verified PR still missing its go or record this long after its head's push (default 4)
  head_proof:      # the status land requires on each head, and the names its recording takes from the caller
    status: gate-ui
    env:
      - GATE_UI_TESTS

practice:
  plan: writing-plans
  test: my-testing-skill   # a skill name, a list of skill names ([skill-a, skill-b]), or `none`

risk:
  verifier: true
  labels:
    - size:L
    - size:XL
    - area:billing
  paths:
    - .github/**
    - CODEOWNERS
  critical_paths:   # the `critical` level, whatever the labels and the verifier say; was merge_paths
    - src/orders/**

verifier:
  same_family: when_unavailable   # never (default), low, high, or when_unavailable (lands at any risk only when the verdict's Harnesses: record shows every other-family candidate unavailable at verifier start)

levels:   # what each level asks; the values shown are the defaults
  low:
    spec: policy
    merge: gates
    rerun: false   # false: the worker's record is the proof
  high:   # under `spec.auto: true` {spec: approval, merge: gates}
    spec: policy
    merge: go
    rerun: false   # true: the merge waits for an independent rerun of the head's selection (Independent rerun, below)
  critical:
    spec: policy
    merge: approval
    rerun: false

plan:
  labels:
    - size:XL

signoff:
  labels:
    - area:ios

bot:
  dependabot[bot]:
    paths:
      - uv.lock
      - "**/package.json"   # quoted: a leading * is a YAML alias
  renovate:                 # an updater under a person's token: named by its branch
    branch: renovate/
    verifier: required      # waives what Renovate never writes, and still needs a satisfied verdict on the head
    waive: [issue, evidence]
    paths:
      - uv.lock
  pack-bump:                # the engineering pack's bump, which a cloud worker can push
    branch: claude/ready-pack-bump-
    verifier: tag-pin       # no review only when its files are a released tag's byte for byte, never on who pushed it
    paths:
      - apm.yml
      - apm.lock.yaml
      - ".agents/**"
      - ".claude/**"        # every folder the pack sync writes its copies to

land:
  signed_squash_to: main
  allowed_signers: ~/.config/git/allowed_signers
  batch_wait_seconds: 600   # land waits up to this long before it merges, while another PR waits only on its required checks; default 0
  # wait: 4h30m             # deprecated: `land --wait`'s ceiling is derived from `timeouts.run` below; a set value still wins
  # queue: mergify   # land hands each landable PR to a Mergify merge queue (`.mergify.yml`, `approvals.py queue-config`'s render of this skill's mergify.yml) instead; refused with signed_squash_to
  # batch_size: 3    # with `queue: mergify`, the PRs per queue batch (1: one PR per entry); queue-config renders it and batch_wait_seconds (as the batch's wait) into `.mergify.yml`
  # queue: github    # the base's ruleset requires GitHub's merge queue: land hands PRs to it as it would anyway, and refuses the setting where the ruleset has no merge_queue rule
  # auto_land: false # opt-in forge auto-land (auto-land.yml): when true (and no land.queue is set), `gatekeeper.py auto-land <pr>` squash-merges verified `merge: gates` PRs pinned to their head SHA; `merge: go` and `merge: approval` PRs are never auto-merged (#4200)

timeouts:   # every time limit of a run; the rest are derived from these (`gatekeeper.py timeouts` prints them)
  test: 60s   # one test: the project maps it onto its runner's per-test option in `checks.affected`
  run: 60m    # one selection run, the queue's check included
  # file_budget: 5m   # optional: the most one test file may take in the nightly's durations (`durations --check`)
  # test_budget: 30s  # optional: the most one test may take there
```

| Section | Key | Value | Without it |
|---|---|---|---|
| `spec` | `auto` | a list of `bug`, `follow-up`, `sub-issue` and `paths` terms, or `true` for every spec (Approvals and proof) | every spec waits for the owner |
| `checks` | `gate` | the merge check `local-ci` runs: a command, with any variables it sets in front (Adopting the loop) | `mise run check:all` |
| | `steps` | the merge check as steps, in place of `gate`: a list of `name`, `command` (parsed as `gate` is), `where` (`any`; `host`: never run in a cloud session; or `linux`: only where `sys.platform` is Linux, a Linux host or a cloud session, never macOS) and optionally `paths`, globs of the files the step reads, matched on the full path as `paths` are, so its pass is reused on any tree whose files under them are the same, and optionally `on_demand: true`, a step `local-ci` and `local-ci --record` skip, saying so, and `land` never needs, which runs only when named (`local-ci --record --step <name>`) and is keyed, recorded and reused as any step: a check too costly for every PR, refused on every step, since the gate would then have no step (#2295), and optionally `select`, the project's selector for the step, a command with no shell operator run from a worktree of the head's merge base with its base branch (never the head, so a PR can't pick its own judge) with `GATE_BASE`, `GATE_HEAD` and `GATE_STEP` set: exit 0 picks the step for the head, exit 10 does not, and `local-ci --record` then writes a skip record keyed by the head's tree, that merge base and the `checks.steps` setting, which `land`, `check merge` and `gate-record` count as the step's pass while that key holds; when `gate-record` (and so `land` and `check merge`) finds neither a pass nor a skip record for a step not in `select.unkeyed`, it asks the selector itself against that merge base, counting exit 10 as not needed and keeping the refusal on any other answer or no merge base (#3745, #4099), any other exit running the step; each step's pass recorded and reused by itself (Adopting the loop) | the one `gate` command; a step without `paths` reads the whole tree |
| | `machine_exit` | the gate's exit that means the machine isn't ready (a locked screen, low disk), such as 78: `local-ci` refuses it as a machine fault (`approvals.py`'s docstring); `land` runs no gate, so it reads none | every non-zero exit is red |
| | `required` | a list of checks that must be green on the head though the forge requires none (a base with no rules or protection, or a plan with no rules API): `check merge` and `land` hold the merge on one missing or not green, naming it; it adds to the checks the forge requires (a name both give is one check) and never holds on the loop's own statuses (`loop:approvals`, `gatekeeper`, `land`); `land` reads it from the policy fetched under its lock; a blank name is refused | only the checks the forge requires |
| | `affected` | the narrowed check: the command that selects and runs the tests a change affects, plus the project's cheap whole-repo lint and type checks, as one task (the narrowed mode); `affected-tests`, the queue's batch check and `rerun-tests` run it | none: every batch check runs the full `gate`, and a worker runs `test:changed` |
| | `report` | where `affected` writes its JUnit XML report, relative to the checkout's root, which `rerun-tests` reads | none |
| | `cost` | `cores`, `gb` (both above 0) and optional `reserve_gb`, numbers: what one run of the heaviest gate costs, which sizes the host's `heavy` slots (lock files under `${XDG_CACHE_HOME:-~/.cache}/gatekeeper/`, named after the loop before #4239: a host running a pack release from before it and one from after at once holds two separate slot sets until every checkout is on one; none at all where the host's `host.heavy_wrapper` takes the slot's place, SKILL.md, Host config) | a third of the cores |
| | `acceptance` | `tests`, the command that runs one spec's checks (`acceptance.py`, `loop.py brief`), and `budget`, `spec` and `nightly` minutes (`acceptance.py`) | no command; `10` and `90` |
| | `gate_base` | the variable the selection reads its base from, a name | `GATE_BASE` |
| | `wall_clock_variable` | the variable the project's wall-clock limit is set in, in seconds, which `timeouts --check` holds to `timeouts.run` | none |
| `loop` | `cap` | a whole number (The cap) | the default |
| | `local_ci_env` | the environment variables the check reads, cleared for its run unless `checks.gate` sets them (Adopting the loop) | none |
| | `forge_remote` | the remote the forge's repo is on, read from origin's default branch, never a PR's own copy, and only where the current branch has no upstream (the branch's upstream's remote wins, `git rev-parse --abbrev-ref @{u}`): `local-ci`, `land`, the events and `omnigent_agent.py claude-cloud-run` fetch, push and read policy from it | `origin` |
| | `short_seconds` | a whole number of seconds: a job expected to finish within it takes the host's short lane instead of the heavy slot, and `0` turns the lane off (Rules, One heavy gate per host slot) | `120` |
| | `required` | `true` holds a PR with no loop trail (no verifier review, claim, `Approved: spec\|plan` record, `loop:*` label, revert line or bot exemption; a bare `approved:spec` label is none): `land` never takes it and `check merge` exits 1; `false` lets a person work outside the loop and merge such a PR their usual way: `land` still refuses it, and `check merge` exits 4, which the `loop:approvals` status maps to success, or 1 while a risk rule (`risk.paths`, `risk:high`) holds it until a person adds `approved:merge` after the head's last push (Approvals and proof). It replaces `opt_out`, inverted, which `check setup` refuses (#3183) | `true` |
| | `spec_required` | `false` lets a PR into the base merge with no approved spec and no issue to hold one (#4240): `check build` and `check merge` ask for no `Approved: spec` record or `approved:spec` label and skip the spec's `issue_lint`, while every other gate holds the PR as it holds a loop PR (the verifier's pass, the gate record and CI, `## Evidence`, resolved threads, the risk rating and its go, sign-off, the `Impl:` line and claims); a linked issue's own state (`needs-owner`, labels) still holds it. Unlike `required: false` the PR stays in the loop: `land` merges it. Most useful in a `targets:` entry (Per-target-branch policy) | `true` |
| | `pre_land` | a check `land` runs for each PR before batching it, parsed as `gate` is, from the base's tree with `LAND_HEAD` and `LAND_BASE` set, such as one refusing a branch forked before a restructuring; non-zero leaves that PR out of the batch with one comment per head holding its output, and it stays ready; `check merge` runs it too, as a wait, so it never calls clear a PR `land` would leave out (`approvals.py`'s docstring says how) | no check |
| | `head_proof` | `status`, a commit status `land` requires on each head, and `env`, the variables `local-ci --record --head-proof` takes from the caller for that run, both required (Approvals and proof) | no head proof is asked |
| | `rerun_pusher` | the account whose push of a rerun record counts as the CI's rerun (Independent rerun, below), such as `my-ci-app[bot]` | `github-actions[bot]` |
| | `session_field_id` | the issue `Session` field's REST id, which `check setup` records: the write target for a run that has a session URL, so a claim from a cloud session sets the field where no issue holds a value yet. It requires nothing: a run with no session URL (plain Claude Code, herdr, a local-ID runner) still claims, and `loop.session_required` alone requires a URL | none |
| | `session_required` | `true` is the one switch that requires a session URL: `check session` and `check merge` then also need `Session: <url>` on the PR's `Impl:` line, an `Owner:` record on the PR that is that session (or the newest `Handover:`'s), and each closing issue's `Session` field holding it, read over REST. Without it a loop PR still needs an `Impl:` line, an active claim (`Assigned:` or `Handover:`, not released) and an assignee on each closing issue, and an assignee on the PR, but no session URL (#4287) | `false` |
| | `stalled_after_hours` | a whole number of hours: `check stalled` lists an open PR whose newest verifier pass on its head is satisfied (or at the cap) but that still lacks the go its rating asks or the `head_proof` record, once both its head's push and its newest verdict on that head are more than this long ago, with neither coming in, naming what it misses (`missing: go`, `missing: record`) | `4` |
| `mutate` | `inconclusive_exit` | a whole number from 1 to 255: the exit a test command returns for "setup failed, no verdict", which `mutate.py` reports as an inconclusive patch (never killed) and exits 3 for; the project's test command exits with it when its device or build setup fails (verifier.md, Mutation-check the new tests) | `75` |
| `select` | `unkeyed`, `build_inputs` (globs of the project's build inputs: source dirs, build files, dependency locks, toolchain pins), `non_product` (globs of config no build or test reads, non-product as `docs/*` is, so a docs and config diff selects no suite; a `build_inputs` glob or a check's `paths` still wins, #2511) and `checks`, a list of `paths` and `command`, each command in one row only (a policy naming one twice is refused); all optional, and `checks` does nothing without `build_inputs` | `unkeyed` is a list of checks, each a `checks.steps` step's `name` or `command`, or `checks.gate`'s command: checks that read what no record key covers (a live service, a credential that rotates, the host itself), so the same tree can give another result. `local-ci`, `local-ci --record` and `land` run a listed check every time and never reuse its pass, and `queue-select` prints it for every queue batch; `local-ci <pr>` without a run names it as the step to run. `build_inputs` cuts `affected-tests` and the narrowed gate (`local-ci --record --base`) by build input before `checks.affected` runs: a change with any build input runs it; one whose every file is non-product (matching no `build_inputs` but the pack's set `docs/*`, `*.md`, `.agents/*`, `.claude/*`, `apm.yml`, `apm.lock.yaml`, `.gatekeeper.yml`, or a check's `paths`) skips it and runs each check whose `paths` it touches, none passing at once, so a docs, skills, policy-only or pack-bump change skips the build and the suites; such a narrowed record's command names the checks it ran (`select.checks: <command>...`, or `none`). The change is the head's commits since the base: `local-ci <pr>`, `land` and the merge queue read the PR's head from any checkout, and a checkout with uncommitted or untracked changes, or a diff git can't list, runs `checks.affected` (`local-ci --record` is then refused, as on any checkout with changes). A moved file counts under both its names. A file matching neither counts as a build input, since a path whose effect on the build is unclear tests; a project whose tests or build read a file under `docs/`, `.claude/`, `.agents/`, `.gatekeeper.yml`, or any `.md` lists it in `build_inputs` (or in a `select.checks` step's `paths`) | every step's pass is reused on its key, and every change runs `checks.affected`; `select` without `build_inputs` cuts nothing |
| `select` | `whole_suite` | globs of the `build_inputs` whose change selects the whole test root (a root conftest, the runner's config, a lockfile, the toolchain pins), never a source dir `checks.affected` narrows. `affected-tests` runs no test for a change touching one: it says `whole suite selected; CI runs it` and exits 0 (still running the `select.checks` the rest of the change touches), and `local-ci --record` records that pass keyed `select.checks: [<command>...] ci`, the record `land`, `check merge` and the verifier start read for the head's tests; the merge queue or required check runs the suite, sharded (`shards`). `affected-tests --local` runs it here (#2621) | `affected-tests` runs the selection here, as before |
| `select` | `shards` | a whole number of at least 1: how many disjoint shards a whole-suite selection splits into, balanced by the durations the last full run recorded, each shard run as its own job by the project's CI and recorded as its own pass keyed by the tree and the shard's command; the run passes when every shard has a pass on the tree. Only a whole-suite selection splits (a build input changed, over half the suite, the nightly), or one whose estimate, the sum of its items' recorded seconds (an unrecorded item at the mean of the recorded ones), is over `timeouts.run`; a narrow selection under it never does, and with no recorded durations there is no estimate. `approvals.py shards --suite <file> [--selection <file>] [--whole] [--durations <json of seconds per item>]` prints the split (one `# shard i/n` block each; a count above the items is capped). A CI job for shard `i` runs `approvals.py shards ... --record <head> --shard <i> --command <cmd>`: it runs `<cmd>` with the shard's items as its last arguments, on the checkout at `<head>`, and on exit 0 pushes the shard's pass as R1's record branch (the same record `local-ci --record` pushes, keyed by the tree and the shard's command). The gate asks `approvals.py shards ... --passed <head> --command <cmd>`, which exits 0 only when every shard has that pass. The project maps a shard onto its runner here and in its CI | `1`: one selection, one runner, as before |
| `select` | `build_inputs_in_queue` | `floor` or `full`: what the merge queue's selection does with a build input (#2445). `floor` (default): the other changed files' tests, plus, for a `uv.lock` the project's selector can read, the tests that import a package whose version moved; other build inputs add nothing in the queue, and a nightly workflow that also triggers on a push to main touching a `build_inputs` path covers them after the merge (`timeouts --check` fails when that workflow, marked `# timeouts: nightly`, lists other push paths). `full`: a build input selects the whole suite, as before, and `land` hands that PR over with `loop:solo`, which the rendered `.mergify.yml`'s `solo` queue rule (`batch_size: 1`) takes, so it is tested and merged in a batch of its own; a project with no `checks.affected` hands every PR over so | `floor` |
| `practice` | `intent`, `spec`, `plan`, `build`, `review`, `test`, `land` | the skill that fills that stage (Practice). `test` accepts a skill name (e.g. a property-based or prescriptive testing skill), a non-empty list of skill names (e.g. `[skill-a, skill-b]`), or `none` to disable testing-skill instructions; when `test` configures a property-based testing skill, `check setup` verifies PR CI workflows do not override the deterministic `pr` profile with a non-deterministic nightly/unseeded profile | the stage's default (`test`: unset) |
| `risk`, `plan`, `signoff` | `always` (`true` or `false`), `labels`, `paths`, and in `risk` `verifier` | a rule (Approvals and proof); `plan` has no `paths`, since a plan comes before the change | no rule |
| `risk` | `critical_paths` | globs matched on the PR's files, as `paths` are: a PR touching one rates `critical` (Approvals and proof); `merge_paths` is its deprecated name, read with a `deprecated:` line, and both set is refused | nothing rates `critical` |
| `verifier` | `same_family` (`never`, `low`, `high` or `when_unavailable`) | when a verdict from the author's own family may land (#609, #3132): a heading naming `same-family`, or whose family is that of the PR body's `Impl:` signature, or none: for `never`, `low` or `high`, the highest risk level at which it may land (`check merge` and `land` refuse above it, naming the setting); for `when_unavailable` (#4038), it lands at any risk level only when the verdict's `Harnesses:` record (written by the verifier start into `<report>.harnesses` from the loop config's `agents.verifier` harness and `fallback` entries, and carried by `record verdict`) shows exactly one candidate `selected`, on the verdict's own harness, and every other candidate whose model family is not the author's (`agy/gemini-*` is Gemini's, a bare `agy` of unknown family), at least one of them, as `unavailable` at verifier start, refusing otherwise (no record, a malformed one, one naming no such candidate, or one with such a candidate `available`) and naming the candidate that was available | `never`: a same-family verdict lands at no level |
| `incubating` | `append_paths` (globs of existing files a feature may only append lines to), `waive` (any of `evidence`, `proof_run`, `verifier`, `full_gate`, `coverage`) | what an eligible `incubating` PR stops owing (Approvals and proof, Incubating) | the mode is off; with the section and no `waive`, all five |
| `levels` | `low`, `high`, `critical`, each with `spec` (`policy` or `approval`), `merge` (`gates`, `go` or `approval`; `owner` is gone, #3181: rename it to `approval`; the base's copy reads it as `approval` until then) and `rerun` (`true` or `false`) | what a change rated at that level needs (Approvals and proof); `approval` asks an explicit approval by someone, never a bot: a record and `approved:spec` (spec), or a go on the head (merge), and no `approved:merge` label stands in for it into the default branch; a key left out keeps its default. `rerun: true` makes `check merge` and `land` wait for an independent rerun of the head's selection (Independent rerun, below) | `low` {policy, gates}; `high` {policy, go}, or under `spec.auto: true` {approval, gates}; `critical` {policy, approval}; `rerun` false at every level |
| `bot.<login>` | `paths`, `branch` (a head-branch prefix to name an updater by its branch instead), `waive` (optional list of `issue` and/or `evidence`; default empty), and `verifier` (`exempt`, the default, `required` or `tag-pin`; any other value is refused) | a bot whose PR needs no verifier review (Approvals and proof); `verifier: required` keeps the lane's waivers and its tracking exemption but still needs a satisfied verdict on the head, and a high-risk PR in it still waits for the owner's go (#4434), so a dependency updater such as Renovate waives `[issue, evidence]` and keeps its review; `verifier: tag-pin`, which needs `branch`, names a PR only when its files are a released tag's byte for byte (`pin_target`), never on the commit-author check alone, so a pack-bump lane can't skip the review on who pushed it; `waive` explicitly opts a matching lane out of body checks that bots like Renovate do not author (`issue` waives needing a `Closes #<issue>` line when the PR names no issue, matching `pin_target`—a linked issue is still checked; `evidence` waives `## Evidence` and `## Demo` form checks in `check merge`, `land` and `check ready`), only when the PR matches the lane (`laning()`: paths, author/branch, no `verify` label, no moved files or foreign commits, or under `tag-pin` the tag proof alone), whatever its `verifier` asks, while keeping all CI, risk and merge-approval guardrails enforced; under `branch`, a commit author with no GitHub account (a cloud worker's) counts as the PR's author, a pack bump whose files match a released `engineering-v<ver>` tag (including `-dev` and legacy `-next`) byte for byte (`laning()`'s `pin_target` path, not other packs) needs neither the commit-author check nor the move check and also waives needing a linked issue, and a PR whose `apm.yml` changes only `ref:` lines of its `kzarzycki/agent-skills/<pack>` dependencies (one or several), each to a release of its own pack (a version, a range of one, or that pack's own `<pack>-v<ver>` tag including `-dev` and legacy `-next`, never a branch, a commit, or another pack's tag), the rest of the diff matching `paths`, needs no spec approval either (a pack bump) | every PR needs one |
| `land` | `signed_squash_to` and `allowed_signers`, set together or not at all; `needs` (a list of capability tags the place `land` runs must offer, such as `env:loop-work`; no `where`: it is gone, #3133, and `check setup` refuses a working-tree policy that sets it), `signing_key_env`, `merge_queue`, `merge_commit_heads` (a list of fnmatch patterns over head branch names, such as `sync/*`), `batch_wait_seconds` (a whole number of seconds, 0 or more; under `queue: mergify` also the queue batch's wait), `batch_size` (a whole number, 1 or more: the Mergify queue's PRs per batch, 1 for one PR per entry), `wait` (deprecated: a duration such as `4h30m`, which still overrides the ceiling `timeouts` derives, with a `deprecated:` line), `queue` (`mergify` or `github`) and `auto_land` (`bool`, default `false`: opt-in forge-side auto-land via `auto-land.yml` and `gatekeeper.py auto-land <pr>` for verified `merge: gates` PRs in repos without `land.queue`; never auto-merges `merge: go` or `merge: approval` PRs) | for a repo that trusts only commits its maintainers sign, the branch and the allowed signers file: `land` then squashes and signs the PR in the checkout instead of merging it on GitHub; `needs` is what `land` asks of the host or cloud route it runs in (default none: any host or cloud session lands, with no `land` section on a base whose ruleset requires GitHub's merge queue; see Capability tags below), and in a cloud session a repo with `signed_squash_to` signs with the key in the variable `signing_key_env` names, which must be in the allowed signers, never the session's own, and lands a PR there only with `merge_queue: false`, since REST can't say whether the base requires a merge queue (`approvals.py`'s docstring says how); a base whose ruleset requires GitHub's merge queue needs no key there, since GitHub merges and signs; `batch_wait_seconds` makes `land`, holding the lock, wait up to that long before it merges the batch while another open PR into the same base is held by nothing but its required checks still running (the proofs and any owner go already hold, and a PR whose required check no workflow will run, a conflicting one or a readied draft whose workflow lacks `ready_for_review`, never counts), and each such PR whose checks turn green in that time joins the batch; its wait and who joined are printed and shown on the `Landed` comment's `Batch:` line, and `land` of named PRs only never waits; `land --wait` waits in all for the ceiling `timeouts` derives (below), or `wait` where a project still sets it, whatever the lock's own staleness (2 hours); a wait that reaches it leaves the event `waiting` for a PR a queue or its running checks still move, else `needs-owner`; no gate runs at `land`, on the batch or on the base's new tip: a PR merges on the verifier's record on its head (#1872), and the old keys `gate_on`, `cloud_gate_timeout_seconds` and `host_gate` are ignored, each with one `ignored:` line on stderr; it is optional, so it needs no signing keys; `queue: mergify` names a Mergify merge queue as the base's queue, on a base whose rules require no GitHub merge queue (they win): `land` posts the `land` status on each candidate's head and adds `loop:queued`, which the repo's `.mergify.yml` queue conditions read (they also exclude a PR carrying `loop:hold`, which `land` never hands over), and Mergify tests and merges (below), with no lock and no signing key, so a cloud session lands too (where its proxy refuses the status write, `land` comments a `Queued for Mergify` record naming the head instead, and the repo needs `.github/workflows/land-status.yml` to post `land` from it); the repo's `.mergify.yml` is `approvals.py queue-config`'s render of this skill's `mergify.yml`: the template with the `land` batch keys above and the `checks_timeout` `timeouts.run` sets (`gatekeeper.py timeouts --mergify` prints the same file), and `gatekeeper.py timeouts --check` (exit 1, one line) or `check setup` says when its `checks_timeout` is out of step (read it when setting the queue up: its comments say what each key does), which retries a red batch once, then splits it until only the failing PR leaves (`batch_max_failure_resolution_attempts: null`), and tests every batch on a draft PR from `mergify/merge-queue/`; a repo runs its tests once per tree by giving its required check's job a test step with the step-level `if: startsWith(github.head_ref, 'mergify/merge-queue/')`, never a job-level `if`, since a skipped required check never reports, so the PR head's run does only the cheap checks and still reports success, and `land` reads nothing more than that green check on the head; in a repo with a merge queue and free CI minutes, gate in the queue only instead (the header of mergify.yml lays it out): the gate's job gets that `if` at job level, so it runs only on `mergify/merge-queue/` heads and a PR head shows it skipped, the base's ruleset drops the gate from its required checks (a skipped required check never reports, so Mergify would never queue the PR), and the queue rule adds `merge_conditions: [check-success = <gate>]`, which differs from `queue_conditions`, so Mergify always tests on a draft PR and never in place; its undo adds the required check back, drops the job-level `if` and drops `merge_conditions`; keep the step-level variant in a repo that pays for CI minutes or whose queue rejects often, since there a PR head's run catches what the queue would reject; either way the supervisor sends a dequeue back to the lead that owns the PR, with its failing check, job and tests, and counts the queue's rejections; `approve merge` and `record verdict` each end by that hand-over when `check merge` passes (else they print what is missing and queue nothing), and `check stalled` lists each open PR with its go and a satisfied verdict that is neither queued nor merged (exit 1), so a land that was stopped or died is noticed, and also each verified PR that has waited past `loop.stalled_after_hours` for a go or record it lacks, naming what is missing (on any base: one `land` merges itself is listed while still open, one GitHub's merge queue holds while not in it, and a PR it can't judge from this checkout, such as one stacked on another PR's branch, gets its own `not judged` line and stops no other, and leaves the exit as it is: exit 0 with `not judged` lines means those PRs were not judged, not that none is stalled; a checkout's own edit of the policy files changes nothing, since the base's are read); with `signed_squash_to` it is refused, since GitHub signs Mergify's merges; `queue: github` records that the base uses GitHub's own merge queue: where the base's rules carry a `merge_queue` rule `land` hands PRs to it exactly as without the setting, and where they carry none `land` and `check stalled` refuse it, naming the missing rule, since `land` would then merge each PR itself while the policy says a queue does | GitHub merges, on a host, or in a cloud session on a base whose ruleset requires the merge queue; no wait for `batch_wait_seconds`; a PR whose head matches `merge_commit_heads` lands with `gh pr merge --merge --match-head-commit`, keeping the head's ancestry (an upstream-sync PR needs it), and every other PR is squashed as before; `land` prints each PR's method, and a match with `signed_squash_to` set is refused, since a signed squash has no merge-commit form |
| `timeouts` | `test` and `run`, and the optional `file_budget` and `test_budget` (the time one test file's total and one test may take in the nightly's durations: `gatekeeper.py durations --check <durations.json> [--tests <durations-tests.json>]` prints the slowest and exits 1 with a line naming each file or test over its budget, its time and the budget; `durations --record <log> --out <file> --tests-out <file>` writes both files; a test the log names on a `budget-exempt <node id>` line, which the project's test runner writes by its own rule (a mark for tests allowed to be slow), `--record` writes with its seconds to `<out stem>.exempt.json` beside its `--out` file, and `--check`, which reads it beside the file it checks with or without `--tests`, still lists among the slowest but judges by neither budget, its time leaving its file's total; unset, nothing is checked), each a duration of days, hours, minutes and seconds in that order (`90s`, `60m`, `4h15m`); a malformed one is refused, naming the key | every time limit of a run, from one place, so raising one moves the others with it: `test` is one test's, which the project maps onto its runner's own per-test option in `checks.affected` (no runner is named here); `run` is one selection run's, the queue's check included. Derived from `run`: the Mergify queue's `checks_timeout` (`.mergify.yml`, rendered as above), a CI job's `timeout-minutes` (`run` in whole minutes, for the templates that render workflows) and `land --wait`'s ceiling, the queue's checks timeout plus a margin of one more run (the batch ahead of the PR, or the one retry of a red batch). `affected-tests` stops a run still going at `run` and exits 124 with one line naming the budget, the selection's size where it knows it (the whole suite without `checks.affected`; else unknown, with the count of changed files) and that it ran unsharded; a timeout is never a test's failure: a GitHub queue removal red only by `TIMED_OUT` checks counts for nothing, and a Mergify dequeue its own queue check run, red, calls a timeout is queued again, evicting no one (a refused queue command leaves `loop:dequeued` for the next land). `gatekeeper.py timeouts [--json]` prints every derived limit, and `timeouts --check` reports each one out of step (#2445): a workflow job whose `timeout-minutes` carries the comment `# timeouts.run`, the variable `checks.wall_clock_variable` names (seconds), a hand-set `land.wait`. `affected-tests` estimates a run it can list (the whole suite) from `.qualify/durations.json` (`GATE_DURATIONS`; the nightly writes it with `durations --record`, the file `shards --durations` reads): recorded seconds over `GATE_WORKERS`, plus `GATE_SETUP_SECONDS`, the longest shard's under `select.shards`; over 80% of `run` it exits 124 in one line naming the estimate, the budget and the cause, with no durations it says so and runs. Each run appends its estimate and actual time to `.qualify/gate-runs.jsonl`, and `durations --report` flags drift over 25% | `test: 60s`, `run: 60m`: a 1 hour queue timeout, 60-minute jobs and a 2 hour `land --wait` |
| `breakglass` | `max_age` (`7d` or `12h`), `max_commits`, `smoke` (a command, as `gate`), `earlier_runs`, `artifact`, all optional | the windows of the break-glass proof (breakglass.md); only a person's status and record count, never a bot's | `7d`, `20`, the `gate`, `2`, `failed-tests` |
| `adapters` | `tracker`, `forge`, `evidence` | the adapter each of the gatekeeper's ports runs on, by name: `github`, `gatekeeper.py`'s own (`github_adapter.py`), is the one it ships, and a name no adapter has is refused, naming it (`gatekeeper.py`'s docstring) | `github` |
| `issue_lint` | `mode` (`off`, `warn` or `enforce`), `exempt_kinds` and `exempt_labels` (lists), `require_after_merge` and `require_before_merge_checks` (`true` or `false`), `public_repo_hygiene` (`true` or `false`), `since` (a quoted ISO date or time) | the issue and spec linter's settings (`scripts/issue_lint.py`, verbs.md's `lint-issue`): `mode` is what the gate does at `approve spec` and `check build` (verbs.md, `issue_lint` at the gate), read from the base's policy as every gate reads it: `off` runs no lint there, `warn` prints each finding on stderr and passes, `enforce` refuses on each error (`lint-issue` reads the other keys whatever the mode); an item whose kind (`bug` or `kind:bug`) or label is listed is exempt; `require_after_merge: false` drops the `After merge` rules (SPEC-001's heading, SPEC-003), `require_before_merge_checks: false` the `Before merge` check rule (SPEC-002); `public_repo_hygiene` flags local user paths and private hostnames and addresses outside fenced code (HYG-002): unset, it holds an issue of a repo the forge says is public, and no text linted from a file; `lint-issue <n>` reports an issue created before `since` as exempt (`since:<date>`), and the gate passes it with a one-line notice; `since` and the creation date are compared as instants in UTC (an offset honoured, a date alone its midnight UTC); an issue with no creation date is never grandfathered, nor any issue by a `since` that is no ISO 8601 date, which `check setup` refuses (an unquoted date is YAML's, not a string, and refused as one). A `signoff` section makes a spec say `Sign-off: owner` or `Sign-off: none` (SPEC-004) | `mode: off`, nothing exempt, both `require_` keys `true`, HYG-002 on a public repo's issue only, no `since` |

The `tracker:` section holds the label and board facts, read by `approvals.py` (`label_names`), `labels.py` and
`board.py` and refused the same way. The tracker itself is the one `adapters.tracker` names (`github` by default), and
what must never be posted there stays prose, under `## Never on GitHub` in `.agents/loop.md`. Each subsection's values
are strings:

```yaml
tracker:
  components:
    # a component, bare or in full: its label's description
    billing: invoices and payment runs.
  categories:
    ops: runbooks and alerts.
  labels:
    customer-reported: filed from a support ticket.
  renames:
    # old label: new label
    frontend: area:web
  board:
    # loop column: the board's column
    Build: In progress
```

| Key | Key: value | Without it |
|---|---|---|
| `tracker.components` | a component (`billing` or `area:billing`): its description | no `area:` label |
| `tracker.categories` | an extra category (`ops` or `kind:ops`): its description | the loop's categories only |
| `tracker.labels` | any other label, in full: its description | none |
| `tracker.renames` | an old label name: its new one (issues.md, Labels) | the loop's own renames only |
| `tracker.board` | a loop column: the board's column (github.md, Board) | each column keeps its own name |

## Where each setting lives

Two places hold what the loop depends on, and they are different settings: the repository's own, which
only GitHub's settings change, and the policy's, which `.gatekeeper.yml` holds. `approvals.py
check setup` prints its findings under the same two group names, in the same words. One line each: what
it does, and what happens when it is off.

### on GitHub

- Required status checks (a ruleset's or a branch protection's): `land` and `check merge` hold a PR until each is green on its head; off, they ask CI for nothing but what `checks.required` lists.
- A `merge_queue` rule on the base's ruleset: `land` hands each PR to GitHub's merge queue; off, `land` merges each PR itself (or hands it to Mergify under `land.queue: mergify`), and `land.queue: github` is refused.
- `allow_auto_merge` (Allow auto-merge): when off, `land` queues a PR through auto-merge where GitHub refuses it GraphQL (a cloud session), and GitHub refuses that while Allow auto-merge is off, so `land` exits 1 on the PR: turn on Allow auto-merge in the repo's settings to let it queue.
- `delete_branch_on_merge` (Automatically delete head branches): the remote branch goes when `land` merges the PR, since `land` deletes none; off, merged branches stay on the remote.

### in .gatekeeper.yml

- `spec.auto`: the kinds of spec that pass with no owner approval; off, every spec waits for the owner.
- `checks.required`: checks that must be green on the head though the forge requires none; off, only the checks the forge requires are held.
- `loop.required`: `false` lets a person work outside the loop, and `land` then refuses a PR with no loop trail, leaving its author to merge it, while `check merge` exits 4 on it (1 while a risk rule holds it without a person's `approved:merge`); `true` (the default), every PR goes through the loop.
- `loop.spec_required`: `false` drops the approved spec from a PR's merge bar and keeps every other gate, so a promoted spike merges through `land` on the same proof as a loop PR; `true` (the default), every PR needs its spec approved.
- `targets.<branch or glob>`: the policy sections that apply to a PR into that base over the top-level ones (Per-target-branch policy, below); off, every base gets the top-level sections.
- `checks.gate`: the merge check `local-ci` runs; off, `mise run check:all`.
- `checks.affected`: the narrowed check, the tests a change affects plus the cheap whole-repo checks; off, every batch check runs the full `checks.gate`.
- `levels.<level>.merge` and `levels.<level>.spec`: what a change at that risk level needs of the merge and the spec; off, the defaults (`low` gates alone, `high` a go, `critical` the owner's go).
- `levels.<level>.rerun`: `true` makes the merge wait for an independent rerun of the head's selection (Independent rerun, below), and `check setup` warns when no workflow records one; off, the worker's record is the proof.
- `verifier.same_family`: the highest risk level at which a verdict from the author's own model family may land; off, `never`.
- `land.queue`: which queue merges the base's PRs (`github`, or `mergify`); off, `land` follows the base's rules, and merges each PR itself where they carry no queue.
- `land.merge_queue`: `false` tells a cloud session the base requires no merge queue, which a signed squash there needs; off, `land` signs no squash there, since REST can't say.
- `land.signed_squash_to`: `land` squashes and signs the PR in the checkout instead of merging on GitHub; off, GitHub merges.
- `land.auto_land`: `true` lets the opt-in `auto-land.yml` workflow (`gatekeeper.py auto-land <pr>`) squash-merge verified `merge: gates` PRs pinned to their head SHA when no `land.queue` is set (`merge: go` and `merge: approval` PRs are never auto-merged); off (`false`), leads run `gatekeeper.py land <pr>`.

The other keys of the file, by section (each is described in this file, under its own heading or in the table that names it; off, the key's default holds):

- `checks.` `steps`, `machine_exit`, `report`, `cost`, `acceptance`, `gate_base`, `wall_clock_variable`
- `loop.` `cap`, `local_ci_env`, `forge_remote`, `short_seconds`, `pre_land`, `head_proof`, `pack_staleness`, `stalled_after_hours`, `rerun_pusher`, `session_field_id`, `session_required`, `spec_required`
- `targets.<branch or glob>.` `spec`, `loop`, `levels`, `checks`, `risk`, `verifier`, `plan`, `signoff`, `land`
- `mutate.` `inconclusive_exit`
- `practice.` `intent`, `spec`, `plan`, `build`, `review`, `test`, `land`
- `risk.` `always`, `labels`, `paths`, `verifier`, `critical_paths`, `merge_paths`
- `incubating.` `append_paths`, `waive`
- `plan.` `always`, `labels`
- `signoff.` `always`, `labels`, `paths`
- `bot.<login>.` `paths`, `branch`, `waive`, `verifier`
- `land.` `allowed_signers`, `needs`, `signing_key_env`, `merge_commit_heads`, `batch_wait_seconds`, `batch_size`, `wait`
- `select.` `build_inputs`, `non_product`, `checks`, `unkeyed`, `shards`, `build_inputs_in_queue`, `whole_suite`
- `timeouts.` `test`, `run`, `file_budget`, `test_budget`
- `breakglass.` `max_age`, `max_commits`, `smoke`, `earlier_runs`, `artifact`
- `adapters.` `tracker`, `forge`, `evidence`
- `issue_lint.` `mode`, `exempt_kinds`, `exempt_labels`, `require_after_merge`, `require_before_merge_checks`, `public_repo_hygiene`, `since`
- `tracker.` `components`, `categories`, `labels`, `renames`, `board`

## Per-target-branch policy: `targets:`

One `.gatekeeper.yml` holds the rules of every base a PR may merge into (#4240), so a long-lived branch merged back
never brings a policy of its own nor conflicts on the file. `targets:` maps a base branch name or an `fnmatch` glob
(case-sensitive; `*` also matches `/`) to the sections that apply to a PR into it over the top-level ones:

```yaml
loop:
  cap: 3
targets:
  "project/*":        # a team's long-lived branch: people merge their own PRs
    loop: {required: false, spec_required: false}
  dev:                # integration: the full merge bar, no up-front spec
    loop: {spec_required: false}
  main:               # release promotion: an approver's go on every change
    levels:
      low: {merge: go}
```

- The base is the PR's own (`baseRefName`), or `--base`, or the default branch for a command with no PR; no branch
  name is special to the gatekeeper.
- The entry named exactly as the base wins over every glob; among globs, the first declared that matches wins. No
  entry matching: the top-level sections apply unchanged, as they do in a file without `targets:`.
- An entry's maps merge into the top-level ones key by key (`loop: {spec_required: false}` keeps the other `loop`
  keys); a list or a scalar replaces the top-level value. The top-level sections are never changed.
- An entry may set `spec`, `loop`, `levels`, `checks`, `risk`, `verifier`, `plan`, `signoff` and `land`, each
  checked as its top-level section is, a removed key refused by `check setup` as it is there; any other section, a
  nested `targets:` among them, is refused, never dropped as an unknown key is.
- The file is read from `origin/<base>` as always, so the entry that judges a PR is its base's, never the PR's own
  edit. The entry that applied is said once per run on stderr.

## Three scopes: hygiene, workflow, merge authority

What holds a change sits in three scopes, each configured where its owner can change it:

1. Commit and push hygiene, universal: `hold_guard` (an owner's `loop:hold`) and the secret guard run on every
   branch of every checkout, whatever a developer's opt-out or ignore list says.
2. The loop's workflow, per developer and per branch: `Engineering loop: off` in `AGENTS.local.md` or
   `CLAUDE.local.md` turns the loop's own guards off for a checkout, and `loop.ignore_branches` in the loop config
   (`.agents/loop.yml`, `.agents/loop.local.yml` or the home layers, the highest layer that sets it winning, `[]`
   clearing it) names branch globs (`spike/*`, `project/*`) where they stand down: `push_merge_guard` lets a push of
   such a branch through without asking the forge, and the heavy-run hook lets local runs through. A file the guards
   can't read for sure keeps them on. A detached HEAD is never ignored.
3. Merge authority, per base: `.gatekeeper.yml` read from `origin/<base>`, with its `targets:` entry for that base
   and `loop.spec_required`, decides what a PR into that base needs; neither a developer's opt-out nor an ignored
   branch changes it.

## Capability tags: `land.needs` and the environment's offers

A repo declares what a step needs, never where it runs. `land.needs` is a list of positive capability tags the host or
cloud route running `land` must offer; an empty or absent list matches every host and cloud route. A capability is
`<namespace>:<name>` or a plain name such as `orchestration` (`^[a-z][a-z0-9._-]*(?::[A-Za-z0-9._-]+)?$`), an open
vocabulary: the matcher checks the syntax and set inclusion, never a closed list. One off that form is refused when the
policy loads (and in a host's capabilities), naming it and both forms. The standard namespaces:

| namespace | meaning | examples |
| --- | --- | --- |
| `os:` | operating system; every environment offers its own, detected | `os:linux`, `os:macos` |
| `tool:` | a required toolchain | `tool:xcode` |
| `device:` | attached hardware or a simulator | `device:phone` |
| `login:` | an interactive or session login | `login:browser` |
| `secret:` | a credential or signing key available | `secret:signing-key` |
| `net:` | network reach | `net:forge-direct`: forge API writes with no proxy that refuses them (a cloud session's does) |
| `env:` | execution-environment clearance | `env:loop-work`: cleared for autonomous loop work and landing, left off a host that serves production |

The environment's offers are generic host metadata, never a repo's: the repo says what it needs, the host says what it
is.

- **With Omnigent** (`LOOP_HOSTS_JSON` names a file of host rows, else `OMNIGENT_SERVER` is set or
  `~/.omnigent/config.yaml` exists and the omnigent-agents skill is installed, which `omnigent_agent.py hosts --json`
  reads from `GET /v1/hosts`): each row's `capabilities`, `placement` (`auto` or `manual`) and `status`. This host is
  its row by name (plus its own `os:` tag); a host no row names reads its local file as below.
- **Standalone**: this host only, its `os:<platform>` tag and `net:forge-direct`, plus the `capabilities` of the `host:`
  map of `~/.agents/loop.local.yml` (the machine layer, which no other layer may set):

```yaml
host:
  capabilities: [env:loop-work, tool:xcode]
  placement: auto        # manual: never matched unasked
```

Without capabilities a host never offers `env:loop-work`, so it fails closed for a repo that needs it. A cloud session
(`CLAUDE_CODE_REMOTE=true`) is the `claude-cloud` route (`LOOP_CLOUD_KIND` names another), offering `os:linux` and
`env:loop-work`, never `net:forge-direct`. A match picks only an online host that is neither `placement: manual` nor an
orchestration host (capability `orchestration`); such a host still runs what it is explicitly asked to. A host file or
host rows that can't be read, or are off their form, are refused naming the file (or `Omnigent /v1/hosts`); where a step
needs nothing, neither is read.

A land a merge queue merges (GitHub's, or Mergify's under `land.queue: mergify`) runs nothing on the host but forge
calls, so where the policy sets no `pre_land` it drops `env:loop-work` from `land.needs` and holds every other need;
a land that merges locally, or runs a `pre_land`, keeps it (#4493).

`land` refuses (exit 1, before any PR is read, and again under the landing lock on the fetched base's policy) where a
need is not offered, naming the step, the missing capability, the host and its source: `land needs env:loop-work: host
mac-1 lacks env:loop-work (~/.agents/loop.local.yml host.capabilities); matching environments: worker-1, claude-cloud`
(or `(Omnigent /v1/hosts)`). Migrating the retired `land.where`: `cloud` (avoid a production host) becomes
`needs: [env:loop-work]`, with `env:loop-work` offered by the allowed worker hosts and left off the production ones;
`host` (a cloud proxy refuses the merge write) becomes `needs: [net:forge-direct]`; `both` is no `needs`. The retired
`loop.gate_exclude_hosts` is refused: mark such a host `placement: manual` or give it the `orchestration` capability.
`gatekeeper.py match-hosts` lists the environments that match, and `omnigent_agent.py` places a lead there
(omnigent-agents).

## Operational settings

What runs the loop on a machine is not policy, so `.gatekeeper.yml` holds none of it (a key of it there is refused,
naming the file it belongs in): omnigent-agents' `.agents/loop.yml` holds it, the gitignored `.agents/loop.local.yml`
one checkout's own values, and its `loop_config.py` resolves them (omnigent-agents' SKILL.md, Model and effort, has the
schema): `backend` (the orchestration backend), `agents.<role>` (harness, model, effort, `autocompact`, `tools`, a
verifier's `session`), `placement` (`same machine`, `CI`, or `auto`), `cloud.worker`,
`cloud.gate`, `cloud.env`, `cloud.verifier`, `cloud.setup_script`, `ledger.path` and `loop.ignore_branches` (Three
scopes, above; its other `loop.` keys are this file's). `loop_config.py check`, which
pre-commit runs, validates both files strictly. `.agents/loop.md` is the loop's prose runbook, which an agent reads
(`Standing decisions:`, how to judge a finding); no script reads it but for its `## Verifier brief`, which `loop.py brief`
puts into each verifier brief.

## A PR head's lint

A project's `.gatekeeper.yml` (its `checks.gate` comment, a "runs nothing" line about a PR head) states what a PR head runs. Where it says a PR head runs no check, or only what a gate record skips, rewrite it to this rule: every PR push runs lint and format checks on its changed files, with no tests and no build, in a separate always-on `lint` job that is a required check, and only the tests run once per tree, in the queue. A gate record skips lint only when it shows lint ran on that tree. `queue-only-ci.yml` is the job's shape, and the cost is about 1 minute of Actions time a push (#2687).

## Independent rerun

A record (`loop-gate/<tree>-<key>`) proves a run of a command on a tree, not who ran it: workers share one forge
account, so a record branch pushed by hand counts for as much as one the gatekeeper pushed. For a change rated at a
level with `rerun: true` (off by default at every level; a repo with a workflow that pushes the record turns it on for `high` and `critical`), a red the nightly finds is found too late, so its merge
needs its selection run again where the worker has no control. The rule in inputs and results:

- **Input:** the head's tree, and origin's records on it made by `local-ci --record --rerun`, which runs the
  `checks.affected` selection against `--base`, else the merge base (the full gate without it), reusing no
  pass, and names `LOOP_RERUN` in its command and `Env:` line, so its record is keyed apart from the worker's and a
  branch of that name already on origin makes it fail rather than reuse it.
- **Result:** the merge passes when one such record either was pushed by the CI's app (the forge's newest push to
  its branch set it to that commit, from the app account `loop.rerun_pusher` names, by default
  `github-actions[bot]`, the workflow token), or is named by its commit on a `Rerun: <commit>` line of a verifier
  pass on the head, or on a head of the same tree that carries its verdict (a fresh session the verifier started,
  in a repo with no CI, pushed it; `loop.py brief` tells the verifier so there, and `report` warns on a high-risk
  report there that names none). Otherwise `check merge` and `land` refuse, naming what is missing. A level with
  `rerun: false` keeps the worker's record as the proof, and so does a PR that owes no verifier pass: an exact
  revert, a bot's PR and an incubating PR that waives the verifier.

In a repo with CI the rerun is two jobs, so the PR's code never runs with a token that can write. The first, with a
read-only token, runs `check rerun <pr>` (`rerun: needed`, `done` or `not needed (<why>)`, by the rule `check merge` applies, the
one step on a head that needs none),
then, where needed, `local-ci --record --rerun --no-push`, which makes the record commit, keeps it as a local branch
and names it, and hands it on as a git bundle. The second, holding the write token, needs the first's success,
checks out and runs nothing of the PR, checks that the bundle holds one branch, `loop-gate/<the head's tree>-<key>`,
whose commit holds the head's tree with the head as its one parent, and pushes it; on a fork's PR, which gets no
write token, it says so in one line and pushes nothing. Its triggers include the PR's labels and reviews, since a
`risk:high` label or a verifier's `Risk: high` can raise the rating after the push.

What it does not stop: in a repo with CI, the PR's own code decides the first job's result and the record it hands
on, so a PR whose code fakes a green run still gets its record pushed; what the split stops is that code pushing
anything else, or a record of another tree, with the write token. A workflow file a same-repo PR edits runs in place
of the base's, so such a PR can change both jobs; the verifier reads that diff, and a project whose CI pushes records
keeps its workflows under `risk.paths`. Only one account's push counts, `loop.rerun_pusher`'s: a repo whose
workers push with that same token (an agent run inside the CI, whose token is the workflow's) gets no independence
from this route, since a worker's hand-pushed record is then that account's push too; name another app there, or
leave such a repo on the verifier's `Rerun:` line. With no CI, a verifier pass is a review by the shared
account, so the gatekeeper trusts the verifier's `Rerun:` line as it trusts its `SATISFIED:` line. Signed attestations
are #2143's Not now.

## Migrating from `docs/agents/*.md`

Since `v0.37.44`, the pack reads policy only from `.gatekeeper.yml` and operational settings from `.agents/loop.yml`;
`docs/agents/gatekeeper.md`, `docs/agents/loop.md` and `docs/agents/issue-tracker.md` are no longer read. When
`docs/agents/gatekeeper.md` or `docs/agents/loop.md` exists without `.gatekeeper.yml`, `gatekeeper.py` (including
`check setup`) and the hooks (`hold_guard.py`, `push_merge_guard.py`, `heavy_run_guard.py`) fail closed so a repo
never silently loses gating on a pack bump (#4188).

To migrate a repository:

1. **Via Copier (recommended):** update from `kzarzycki/project-templates >= v0.21.0-dev.3` (`copier update --trust`),
   which writes `.gatekeeper.yml` and `.agents/loop.yml` and removes the legacy Markdown config files.
2. **By hand:**
   - Move the YAML block from `docs/agents/gatekeeper.md` (`## Policy`) into `.gatekeeper.yml` at the repo root,
     moving check commands from `docs/agents/gatekeeper.md` and `docs/agents/loop.md` (`gate`, `steps` — renamed from
     `gate_steps`, `machine_exit`, `required` — renamed from `required_checks`, `affected`, `report`, `cost`,
     `acceptance`, `gate_base`) under `checks:` and tracker settings from `docs/agents/issue-tracker.md` under
     `tracker:`.
   - Move operational loop settings (`backend`, `agents.<role>.autocompact`, `cloud.worker`, `cloud.env`,
     `cloud.setup_script`, etc.) from `docs/agents/loop.md` into `.agents/loop.yml`, and move any remaining agent
     prose to `.agents/loop.md`.
   - Remove `docs/agents/gatekeeper.md`, `docs/agents/loop.md` and `docs/agents/issue-tracker.md`.
3. **Verify:** run `uv run --python '>=3.11' <gatekeeper>/scripts/gatekeeper.py check setup` and confirm it exits `0`.
