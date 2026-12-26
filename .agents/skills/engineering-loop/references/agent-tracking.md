# Agent tracking: claims, the PR's owner, waits and the `Session` field

Several agent trees (independent groups of agents) can work one repo and align only through GitHub, so the loop
leaves records saying which session holds an issue and which leads a PR. They are bookkeeping, not proof: the
gatekeeper reads none of them and gates on none (#4679). `scripts/loop.py` writes them, in the formats below, which
the omnigent-agents supervisor reads.

```
uv run scripts/loop.py claim <issue> [--takeover|--release]  # an early claim: an `Assigned: @` record naming this session
uv run scripts/loop.py claim --pr <pr>                       # building starts: claim the PR's issues, assign them, write its `Owner:`
uv run scripts/loop.py record waiting <pr> --on <what> [--within 4h|2d]  # `Waiting on:` and its `Deadline:` (default 24h); `--clear` ends it
uv run scripts/loop.py session-field                         # the account's `Session` issue field: a note, else its id recorded in the policy
uv run scripts/loop.py release <issue>                       # parked or dropped: release the early claim, remove the assignee the loop added
```

Each exits 0 done, 1 refused with the reason.

## The session link

A run names its session by the first of `LOOP_SESSION_URL`, `OMNIGENT_SESSION_URL` and `OMNIGENT_SESSION_LINK` that
holds a `<server>/c/<id>` link (an http(s) scheme, a host, a port that parses, no query, credentials or fragment);
never `OMNIGENT_RUNNER_PRIMARY_SESSION_ID`, which names a manager when the lead runs under one. A run with no link
writes and reads no session, and nothing refuses it, so a project that does not use sessions changes nothing.

## Claims

`claim <issue>` is the early claim, before any PR exists (lead.md step 1): an `Assigned: @<login>` record on the issue
(the issue's approver, else the account running the loop), `By: claim` and `Session: <link>` folded under it, and
`Preassigned: yes` over an issue already assigned, which `release` never undoes. A claim on a closed issue writes
nothing. Another session's unreleased claim refuses it, naming the holder; `--takeover` takes it over with a
`Handover: @<login>` record naming the session it came `From:`; `--release` ends this session's claim with a
`Released: @<login>` record. A record with no `Session:` line names no holder, so it blocks no one.

`claim --pr <pr>` runs once `check build <pr>` exits 0, as building starts. It refuses, writing nothing, while another
session holds an unreleased claim on one of the PR's issues, or while one of them has no `## Plan` comment where
`.agents/loop.yml`'s `workflow.stage_skills` names a `plan` skill (#4681). Otherwise each part is made good on its own, so a retry
repairs what an earlier run left: an `Assigned:` record (`By: loop`, `PR: #<pr>`) on each issue with no active claim,
an assignee (the approver, else the account running the loop) on each issue with none, the PR given its issues'
assignees, and, with a session link, the issue's `Session` field and the PR's `Owner: <link>` record (nothing else on
that line; not written again while the PR's last one says the same). Under `.agents/loop.yml`'s `workflow.session_required: true` a run with no
link is refused before any write. A write GitHub refuses (the record, an assignee, the `Owner:` record, or the
`Session` field where `workflow.session_field_id` names it) exits 1; a missing field is one line.

`release <issue>`, when the loop parks or drops an issue, releases this session's early claim and removes an assignee
the loop's own `Assigned:` record (`By: loop`) names, unless someone assigned them again after it; a claim a person
made stays.

## The `Session` issue field

An account may have a text issue field named `Session` (the owner creates it once: Settings > Planning > Issue fields
> New field, name `Session`, type Text). A claim with a session link sets it to the link, so an issue, and a PR
through the issue it closes, leads to its lead. The field is optional unless the loop config's `workflow.session_field_id`
records it: without it a claim says so in one line after one lookup and claims as before. Where GitHub refuses
GraphQL, REST sets it, with the field's id read off an issue already carrying a value or the loop config's
`workflow.session_field_id`; with neither, the supervisor, which runs where GraphQL works, sets it from the record's
`Session:` line. `session-field` prints one line and GitHub's steps where the account lacks the field, else records
its id in the working tree's `.agents/loop.yml` as `workflow.session_field_id`, to commit.

## Waits

A PR that waits on another agent tree (its go, a decision) carries a `Waiting on: <what>` record with a `Deadline:`
line under it (the span given, default `24h` on) and nothing else: no session, host or name. `--clear` posts the same
line with `Cleared:` in place of the deadline; the newest record decides. Past the deadline with no clearing record,
the supervisor of the agent tree that owns the PR (its `Owner:` record) raises one event to the owner; the other
tree's supervisor, which does not list that session, raises none.

## The `Impl:` line

A PR body ends with `Impl: <harness>/<model>/<effort>`, the signature of the agent that did most of the work, its
`· Session: <link>` part included for a lead (lead.md step 3). It is a convention: the gatekeeper reads its harness to
tell the author's family from the verifier's, and reads the line as a loop trail under `land.require_trail: false`, but no
check refuses a PR for its form.
