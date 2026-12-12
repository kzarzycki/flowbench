# Approvals and merge

The gatekeeper evaluates every rule this file names, and its skill states each one in full: policy.md has every key, its type and its default, and verbs.md, The policy block and its rules, and `check build`, `check merge`, `land` and the other verbs, say how the gate reads them. Read those sections before you rate a change or set up a queue; this file keeps what the lead does.

## Policy keys and levels

.gatekeeper.yml's policy (SKILL.md, Settings) holds:

- `spec.auto` approves by policy, with no record or label, the spec of each kind it names: `bug`; `follow-up`, an issue whose body has a `Found while #<n>` line (SKILL.md, Triage); `sub-issue`, a native sub-issue of an epic the owner approved. `spec.auto: true` approves every spec, except one the `risk` rule matches or one opened by an account without write access, which waits for the owner's record and `approved:spec`: under `true` the risk rule holds the spec instead of the merge, so the owner decides while the change is still cheap and is not asked twice. Any other spec, a new epic included, waits for the owner.
- A `paths` term in the `spec.auto` list (`- paths: [mise.toml, docs/**]`) approves the spec of an issue labelled `spec:paths`. Add the label only when the spec's change stays inside those globs, since the label is the claim: the gate can't read where a change lands from the spec, and judges it on every path the PR touches, so a move across the boundary voids it. The label without the term approves nothing.
- `risk` rates a change `high` (terms `labels`, `paths`, `always`, `verifier`: the last reads the verifier's `Risk:` line, verifier.md), and `risk.critical_paths` rates it `critical` whatever the labels, `spec.auto` and the verifier say. loop.md § Risk criteria adds the project's own criteria in words, which the verifier reads.
- `levels` says what each rating asks of the spec (`policy` or `approval`) and of the merge (`gates`, `go` or `approval`, an approver's go on the head into any branch, no label counting). Defaults: `low` {policy, gates}, `high` {policy, go}, or under `spec.auto: true` {approval, gates}, `critical` {policy, approval}. `check merge` and `land` print the level and the action they applied on stderr.
- `verifier.same_family` decides when a verdict from the author's own model family may land (`never` by default; SKILL.md, Independent verification).
- `plan` asks for the owner's approval of a matching plan.
- `bot.<login>`: a PR that bot opens, or under `branch` an updater opens with a person's token, needs no verifier review when every commit and file matches the section; a PR labelled `verify` (a major update) needs it either way. A pack bump (an `apm.yml` change of only `ref:` lines of this repository's packs, each to a release of its own pack, stable or `-dev`, the rest being lock and generated files) also needs no spec approval, since the releases it pins were reviewed and tagged: name its branch `claude/ready-pack-bump-<tag>`, which a cloud session may push.
- `signoff`: the owner signs off a matching change in use after it lands, which no gate can do for them. The spec records `Sign-off: owner` or `Sign-off: none`. Link such an issue with `Implements #<n>`, which GitHub does not close, so it stays open for the sign-off, and every other issue with `Closes #<n>`; `check build` and `check merge` refuse the wrong keyword.

## Rating a change and the go

Where a change's level asks a go (by default `high`, but not a rule that held its spec under `spec.auto: true`, and `critical`), its merge waits for the owner's go on its head. Ask for it once `check` is green there, and record it with `uv run <gatekeeper>/scripts/approvals.py approve merge <pr> --head <sha>`, naming the head you showed them, run in the session where the owner said it: the script writes every word, so nobody's paraphrase of the change travels with it, and it refuses a head that moved since. `--withdraw` takes the go back. A go relayed from another session is none: ask the approver to say it where the landing runs. A go covers one commit; it carries to a head that only takes the base in (Carried verdicts), else to one whose commits since are only merges of the base once the verifier's pass there says `Logic change: none`. Into the default branch `approved:merge` is no go, since anyone with triage rights can add a label. Into a feature branch an approver's `approved:merge` added after the head's push is a go, once a satisfied verdict covers the head, so dependent work goes on landing behind a high-risk change; the branch's own merge to the default branch is then high risk while any PR merged into it carries `risk:high`, and gets one go for the whole stream.

Where the level asks `gates`, the gates are the merge approval: every verifier review on the newest pass's commit satisfied with no blocker or major open (at the cap, what the lead's `Cap:` line covers: SKILL.md, The cap), that commit covering the head that lands, every review thread resolved, and no review requesting changes; no CI check on the head is part of it (references/check-rules.md, Merge model).

## Owner approvals and spec changes

When a spec or plan needs the owner, add `needs-owner`, comment what to approve, and stop: a person approves by adding `approved:<point>`, by saying so in the session, or, for a spec on a repo with a board, by moving the issue to `Ready` while it has `needs-owner` (`uv run <github-tracker>/scripts/board.py column <issue>` prints `Ready`), and then you run `approve`, which records their word, adds the label and removes `needs-owner`. A label a person (never a bot) added after the spec's last edit is recorded by `check` and `land` themselves. Changing an approved spec's scope or acceptance is a decision the owner never saw: rewrite the issue body, comment briefly what changed and why, remove `approved:spec`, add `needs-owner`, and stop until they approve. A spec the owner approved and then edited for wording needs their `approve` again, since `approvals.py` can't tell wording from scope; one covered by policy needs nothing. `mise run loop:approvals build` before building and `mise run loop:approvals merge` before merging check every proof; `merge` exits 3 while it waits for `check` or the owner's go, and 1 when a proof is missing.

## Landing and the local merge queue

An agent merges only with `uv run <gatekeeper>/scripts/approvals.py land [<pr>...]` (the project's `loop:land` task), through the base's merge queue: GitHub's where the ruleset requires it (references/adopting.md, Adopting the loop), Mergify's under `land.queue: mergify`, else the local one. The local queue takes a lock any host sees, merges the candidates' heads onto the base oldest first, and runs no test on the result, since the verifier's e2e proof on each head was the run before the merge and the nightly runs the full suite. Its lock, candidates, `pre_land` and `Landed` comment: the gatekeeper skill's verbs.md, `check build`, `check merge`, `land` and the other verbs. What the lead does:

- Never run `gh pr ready` or `gh pr merge` by hand, because `land` is what refuses a PR whose proof is missing: `land <pr>` marks a named draft ready, never on a missing proof, since ready starts CI.
- With .gatekeeper.yml's `loop.head_proof`, record each head's proof, the PR's own acceptance tests named by their test classes, on a clean checkout of the head: `GATE_UI_TESTS=<the PR's acceptance test classes> uv run <gatekeeper>/scripts/approvals.py local-ci --record --head-proof`. A full UI or e2e suite is never a gate step, since it tests far more than the change and holds every landing for its run.
- `land` posts the commit status `land` on each head right before its GitHub merge call, so a base can require `land` and refuse a merge made without it; a signed squash (`signed_squash_to`) and GitHub's merge queue post none, so a base that lands either way must not require it.
- Leave the `loop-landing/<base>` and `loop-waiting/<base>/<id>` branches alone while a land runs or waits: they are the lock and its waiting order.
- `land <pr>... --only` lands those PRs alone, for a lead that must not land another lead's work. `--wait` makes it one background command that ends when the PR landed or needs someone: exit 3 while it waits on the lock or CI, 1 for a refusal or an eviction, 0 once merged or enqueued on GitHub's queue.

## Mergify and GitHub merge queues

With `land.queue: mergify`, a Mergify merge queue stands in for GitHub's, which only an organisation-owned repo can have: `land` posts the `land` status on each candidate's head, adds `loop:queued` and exits, and Mergify tests each batch as a draft PR with a check that runs only what R6 selects (SKILL.md, A check runs only if it can fail because of the change), retries a red one once (the whole check: the same gap against R5 as the GitHub queue's, below) and squash-merges on green. A push leaves the new head without `land`, so it no longer qualifies; a PR it dequeues gets `loop:dequeued`, and the next `land` turns it back to draft.

GitHub's merge queue takes no lock and runs no local gate: `land` enqueues each candidate pinned to its head, and its `merge_group` check runs only what R6 selects (SKILL.md, A check runs only if it can fail because of the change). An entry the queue removes for a red check gets a comment with that check's log tail and goes in once more; a second red on the same head turns it back to draft. That second run repeats the whole check, which R5 rules out (SKILL.md, A check runs only if it can fail because of the change): a red reruns by `approvals.py rerun-tests`, once, after its log is read. `land`'s once-more enqueue and Mergify's retry of a red batch don't call it yet and rerun the whole check, until [kzarzycki/agent-skills#1400](https://github.com/kzarzycki/agent-skills/issues/1400) (no once-more rerun in `land`) and [kzarzycki/agent-skills#1794](https://github.com/kzarzycki/agent-skills/issues/1794) (CI reruns by that verb) land. A red main evicts nobody, and the queue runs in a cloud session too, over the REST routes the session's proxy serves.

Every comment and review `approvals.py` posts, and a cloud worker's report, is first checked against the deny list the variable `LOOP_DENY_LIST` names, since GitHub's edit history keeps a comment's first text; the list and the variable live outside the repo, since listing a private name in a public repo would publish it. A rule GitHub can enforce, such as a required review or a code owner, belongs in branch protection or `CODEOWNERS`, which the loop obeys and never overrides.

## Carried verdicts

A verdict, and the owner's go, recorded on head H stay valid for a new head H' that only takes the base in with no hand edit,
so `land` and `check merge` ask for no new verifier pass and no new `Logic change: none`. The gate computes the proof
(`catch_up`, one function for the verdict and the go) and prints which one carried it and from which head: for a rebase,
`git range-diff` of `merge-base(H, base)..H` against `merge-base(H', base)..H'` marks every commit `=`, with none added or
dropped; for a merge of the base, every commit after H is a merge of the base whose first parent is the previous head and
whose `git show --remerge-diff` is empty. A resolved conflict, a changed or new commit, or a dropped one keeps the old
rule: no verdict on H' until a verifier reviews it, and the go carries only on `Logic change: none`. A clean catch-up
changes no line the PR wrote, so only what the old pass would have read for how main's new code meets the PR's is left,
to a merge queue's batch check where the base has one and else to the nightly (references/check-rules.md, Merge model).

## PRs: concerns, stacks and takeovers

One concern per PR and who owns a PR: SKILL.md, One concern per PR. Beyond it:

- `approvals.py overlap <pr>` (or `overlap --files <path>...` for a story with no PR yet) lists the other open PRs into the same base that change a file this one does, with each side's hunk lines and whether the two heads merge cleanly (`brief` prints it on stderr), so the lead lands or orders the overlapping ones first.
- Search for the symptom (the test id, the error line, the file) in this repo and in the repo that owns the cause, since the board's `Build` column misses an issue filed an hour ago and agents sharing one account share an assignee. Comment your evidence on what you find and don't pause other work waiting for it; whoever filed first owns it. An issue an open PR links is taken, so the lead opens its draft PR when it cuts the branch (lead.md step 3).
- A takeover on its lead's word is recorded in the PR thread, so other leads see the new owner.
- A stacked PR lands itself with its own `Closes` or `Implements` once moved onto main. Anything that can't stack one deep waits, or builds on main behind a seam.

## Opting out with required: false

With `loop.required: false` in .gatekeeper.yml, a developer keeps their own PRs out of the loop by the line `Engineering loop: off` in their personal instructions (`CLAUDE.local.md` or `AGENTS.local.md` at the repo root) and nothing on the PR. `check merge` then exits 4 on a PR with no loop trail, which the project's `loop:approvals` status maps to success, and `land` never takes it, so its author merges it their usual way; a risk rule still holds it until a person adds `approved:merge` after the head's last push. What counts as a trail: the gatekeeper skill's verbs.md, `check build`, `check merge`, `land` and the other verbs, and policy.md's `required` row.
