---
name: guards
description: The pack's push guards - refuse a push of a clean merge of the base into a PR branch (push_merge_guard) and a push or PR for a held PR or issue (hold_guard), as git's pre-push hook for any agent or person, with settings in .agents/guards.yml. Use when wiring a pre-push guard, setting the branches the guards skip, or when a push is refused by one.
---

# Guards

The push guards are not merge decisions, so they are no part of the gatekeeper; this skill depends on nothing, and
the gatekeeper imports none of it (#4756). It ships to every target, since git's own `pre-push` hook runs the scripts
for any agent or person, Codex-only installs included. The Claude Code PreToolUse wiring of the same guards (and the
heavy-run, secret and approve guards) is the `guards-hooks` package's, which depends on this skill.

- `scripts/push_merge_guard.py` and `scripts/hold_guard.py`: the two push guards; `scripts/_guard_common.py` is the
  shell parser and repo discovery they share (stdlib only, Python 3.9+, so git's hook runs them with no `uv`).

## Settings: `.agents/guards.yml`

```yaml
push_merge: off              # this guard off (#4595); `poll_loop: off` is the other's, each guard follows only its own
ignore_branches: [spike/*]   # branch globs push_merge_guard and poll_loop_guard stand down on; [] in a higher layer clears it
```

Layers, highest first: `.agents/guards.local.yml` (gitignored, this checkout), `.agents/guards.yml` (committed, the
team), then the same two names under `~/`. A file the guards can't read for sure keeps the guards on. The guards read no
`.agents/loop.yml`: `loop.ignore_branches` moved here, and `loop_config.py check` refuses it there, naming this file.

## Push guards (`push_merge_guard.py`, `hold_guard.py`)

Two stdlib-only scripts in `scripts/` (Python 3.9+, no `uv`, no PyYAML) guard a push in a gated repo, one with `.gatekeeper.yml` at
its root; outside one they allow everything, except that legacy `docs/agents/gatekeeper.md` or `docs/agents/loop.md`
without `.gatekeeper.yml` refuses, naming the migration (#4188).

- `push_merge_guard.py` refuses a push of a branch tip that is a clean merge of the base (the push destination's default branch)
  into a PR branch: the merge's second parent is on the base and its first is not, they merge with no conflict, and
  the tip's tree is that mechanical merge (#2602). `land` merges each head onto the base itself, and a merge of the
  base changes the head, voiding the verifier's verdict on it. A merge that resolved a conflict, one carrying a
  semantic-conflict fix, and a push of no merge pass. When `land` would fail on the merged tree, prefix the push with
  `LOOP_MERGE_MAIN=<why>`. It skips a push when the developer turned this guard off (`push_merge: off` in
  `.agents/guards.yml`, `.agents/guards.local.yml` or their home layers, the highest that sets it winning, read before anything
  reaches the network; a linked worktree reads its main checkout's `guards.local.yml` too, an unreadable value keeps the
  guard on, #4595), when `ignore_branches` in `.agents/guards.yml`
  (`.agents/guards.local.yml` or their home layers, the highest that sets it winning) names the destination branch as a
  glob (#4240, also read before the network; an unreadable file keeps the guard on), or when `gh api` answers that no branch the push updates has an open PR into the base (#4238): each destination is
  judged by the commit pushed to it, so a spike destination never exempts a PR branch in the same push, and a merge
  of the base earlier in the same command counts only for the refs it lands on, whatever is checked out after it. A branch it can't name, a repo off
  GitHub, a reply it can't read and a missing or offline `gh` keep it on, since the merge check needs no network.
- `hold_guard.py` refuses a push of a branch whose open PR carries `loop:hold`, or closes an issue that does (or,
  before a PR exists, an issue a pushed commit names, whichever branch is checked out), and a PR created for a held
  issue (#2998). `hold <n>`
  sets the label; the guard reads it on every call, so removing it lifts the hold. A missing or offline `gh` allows.
  Neither the loop opt-out nor `ignore_branches` turns it off (the gatekeeper's policy.md, Three scopes).

Each runs in two modes. With `--git-pre-push` it is git's `pre-push` hook: it reads git's ref rows on stdin (or, under
the `pre-commit` framework, `PRE_COMMIT_LOCAL_BRANCH`, `PRE_COMMIT_REMOTE_BRANCH` and `PRE_COMMIT_TO_REF`), skips a
deletion, clears git's repository-local variables first (so it works in a linked worktree) and exits 1 with the
refusal on stderr. The `pre-commit` framework reads git's rows itself and hands a hook only the push's first ref, so
under it a guard reads the arguments of the `git push` it runs under (its ancestor process, from `/proc` or `ps`) and
works out from them which refs it updates: refspecs (a tag may update a branch; a tag destination is no branch; a
source without `:<dst>` honours configured `remote.<r>.push` mappings), `*`
patterns, `--tags` alone as no branch, and with no refspec `remote.<r>.mirror=true`, the remote's `push` refspecs or
`push.default` (`upstream`
to the branch's merge ref), never treating a remote-tracking branch's cached tip as up to date. Only a push whose refs depend on the remote's (`--all`, `--branches`, `--mirror`, `remote.<r>.mirror=true`, the matching `:`, a `*` wildcard
refspec, multiple explicit refspecs such as `git push origin aaa pr`, or no refspec where the remote's `push` refspec
uses `:`, `*`, or multiple entries, or `push.default` is `matching`, including command-level `-c` push-selection
settings) asks git which refs it updates (`git push --dry-run --porcelain --no-verify`):
the branches it would create, move or force, never one already up to date or a tag; a single named branch push
(`git push origin pr`) is read from the arguments with no probe. That probe passes on only the
ref-choosing options it knows (`--all`, `--force`, `--force-with-lease`, ...) and runs not at all for a push carrying
any other, since one such as `--no-dry-run` would turn it into a real push; with no probe, or the remote unreachable,
the arguments decide. When that push sends just the checked-out branch to its own
name, or no ancestor is a `git push`, pre-commit's one ref is the push. The Claude mode reads the push the same way,
and never probes when an earlier step of the command moved `HEAD` (a `checkout` or `switch`, a branch it creates with
`-b`/`-c` at its start point) or a branch tip (`commit`, `merge`, `pull`, `rebase`, `cherry-pick`, `revert`, `reset`,
`am`). Both judge each ref on the remote it goes to, by the URL it pushes to (git's `<url>` argument or
`PRE_COMMIT_REMOTE_URL`, else the remote's `pushurl`, else its URL): that repo's PRs and that remote's default branch
(a fork's `upstream`, say), asked once a run. Without
`--git-pre-push`, it is a Claude Code PreToolUse hook on Bash: the tool call's JSON on stdin, exit 2 to
refuse, following a merge and a push chained in one command; the Claude Code wiring (`hooks/hooks-claude.json`) runs it so. Anything
either can't read exits 0. Wire the pre-push mode with `pre-commit install --hook-type pre-push` and a local hook per
guard, the path being wherever the project installed this package (APM deploys the skill under `.agents/skills/guards/` for Codex and Antigravity and `.claude/skills/guards/` for Claude):

```yaml
repos:
  - repo: local
    hooks:
      - id: push_merge_guard
        name: push_merge_guard
        entry: python3 .agents/skills/guards/scripts/push_merge_guard.py --git-pre-push
        language: system
        stages: [pre-push]
        pass_filenames: false
        always_run: true
      - id: hold_guard
        name: hold_guard
        entry: python3 .agents/skills/guards/scripts/hold_guard.py --git-pre-push
        language: system
        stages: [pre-push]
        pass_filenames: false
        always_run: true
```
