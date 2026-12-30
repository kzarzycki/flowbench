# Incubating changes

### Incubating

A feature merged to main early and not yet proven is incubating: its PR carries the label `incubating` and a body line
`Incubates: #<epic>`, naming the open epic (labelled `incubating`) that tracks the feature. Anyone who can write to the repo
may add both. The label is a claim, judged by `check merge` on every file the PR touches: it holds while every file is
added, or modified with no line deleted and matching `incubating.append_paths`, the epic is open and labelled, and the
change doesn't rate `high` or `critical`. A PR that fails owes the full loop, and `check merge` says why. While it holds,
`check merge` stops requiring what `incubating.waive` names: `evidence` (the `## Evidence` section and the `## Demo`
form), and `verifier` (the verifier's review on the head). Nothing here forbids them, and a review thread or a
`CHANGES_REQUESTED` review still blocks. The other three names (`proof_run`, `full_gate`, `coverage`) are for the project's gate:
`local-ci <pr>` runs the gate with `GATE_INCUBATING=1` and
`GATE_INCUBATING_WAIVES` (the waived names, comma-joined) set for an eligible PR, and the gate command decides what each
skips (the pack can't know a project's e2e or coverage tasks). The pass is keyed by that env, so it never stands in for a
full one; a batch queue and a project's own CI read the label themselves. Without an `incubating` section the label means nothing.
An `incubating` issue stays open while the feature incubates: `check merge` refuses a PR that would close one unless its
body also says `Graduates #<n>`, and a PR that says it owes the full loop, labelled `incubating` or not. A slice closes its own
sub-issue (`Closes #<sub-issue>`), never the epic.
`approvals.py graduate <epic> --pr <n>` graduates an epic once PR <n> has merged with `Graduates #<epic>`: it comments,
removes the label and then closes. The graduating PR says `Part of #<epic>` beside `Graduates #<epic>` (and a `Closes` for the sub-issue it finishes), so GitHub leaves
the epic for that command. The workflow `.github/workflows/incubating-epic.yml` (an adopting project copies it) reopens
an `incubating` issue someone closed, and puts a dropped label back on an open `epic`, each with a comment; both leave
an issue alone once a `Graduated by` comment is on it. Anyone with write access can still graduate by hand: the
workflow keeps accidents out, not a person set on it.
A second workflow, `.github/workflows/incubating-nightly.yml` (also copied), runs nightly over the open `incubating` epics.
It lists each with its age in days, counted from the first time the label was put on, so a label put back does not restart it.
For an epic whose body names a `Flag:` (not `none`) and a `Nightly:` command, it runs that command with the flag set to 1
and comments a failure on the epic with the run link. It runs only a `Nightly:` line of the form `mise run <task>`,
since an issue body is editable text. It comments `Still incubating` on an epic whose label, or whose last such comment
by the bot, is `STALE_DAYS` (30) old. It blocks no PR: only its own run turns red. With no open epic it runs nothing.
