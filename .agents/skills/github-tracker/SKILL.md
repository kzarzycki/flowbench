---
name: github-tracker
description: The GitHub tracker and forge conventions the engineering loop and the gatekeeper run on - issue, label, assignee, review-trail and board operations with gh, linted issue authoring (issue.py), label sync (labels.py), Issue Form sync (issue_forms.py) and board moves (board.py). Use when a project's .gatekeeper.yml names GitHub as its tracker (the default), or when creating, editing or speccing an issue, syncing a repo's labels or Issue Forms, or moving an issue on its board.
metadata:
  requires: "gh uv"
---

# GitHub tracker

[github.md](github.md) is the GitHub tracker's realization file: how the loop's issue
conventions are done with `gh`. A project whose `.gatekeeper.yml` names GitHub as its tracker
(`adapters.tracker: github`, the default) follows it in place.

The scripts, each run with `uv run <this skill's folder>/scripts/<name>.py` from the
checkout, read the label names and the tracker settings through the `gatekeeper` skill's
`gatekeeper.py`, found where the host installed that skill (the package depends on
`gatekeeper`), and exit naming that skill when it is missing:

- `scripts/issue.py` creates, edits or specs an issue: a deny-list hit posts nothing, lint findings
  are printed and the write goes on, and `--strict` refuses on a lint error (github.md, Operations).
- `scripts/issue_forms.py` syncs the `component` and `category` dropdowns of `.github/ISSUE_TEMPLATE/*.yml`
  with the tracker's components and categories (`--sync`), or names the drift (`--check`) (github.md, Issue Forms).
- `scripts/labels.py` syncs the repo's labels with the loop's fixed set and the project's
  components and categories (github.md, Labels).
- `scripts/board.py` moves an issue to a board column, or prints the loop's column for it
  (github.md, Board).
- `scripts/rulesets.py` commits what the repo's rulesets are meant to block (`snapshot`) and notices
  when they stop (`check`).
- `scripts/_installed.py` is the one lookup these scripts use to find a skill another package ships; read it to add a host layout.

Each docstring is its manual.
