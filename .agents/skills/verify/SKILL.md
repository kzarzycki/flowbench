---
name: verify
description: Verify a change you did not write against its spec - derive the criteria from the issue before reading the diff, run the checks yourself, probe, reproduce and mutate, and write a structured verdict. Invoke it by hand with /verify, or from a verifier agent's brief; never self-triggered.
disable-model-invocation: true
metadata:
  requires: "gh>=2.99.0 uv"
---

# Verify

Review a change you did not write. A human runs it as `/verify` in any session; the engineering loop's verifier agent runs it from a brief of run parameters. Fresh-context isolation is the caller's: this skill never starts a session, so run it in one that did not write the change, or accept that it reviews its own work.

Run parameters, asked of the caller when missing: the PR or branch, the head SHA, the base, the spec (issue number or text), the pass number, the scope (`full`, or the diff since a prior head), a tool-call budget and the report path (default `tmp/loop/pr<n>-v<pass>.md`). A repo's own rules are read from its files, never restated here: `.gatekeeper.yml` (checks, risk, the family policy) and `.agents/loop.md` (its Verifier checklist and Risk criteria) where present; a repo with neither is reviewed on the spec and the diff alone.

## Protocol

1. **Tree.** `git rev-parse HEAD` is the head to review, else stop and say so. A tracked change or an untracked source, test or config file the change could depend on is a blocker: review the committed diff and run no gate, since it would test the dirty tree. Make no commit or push, and leave `git status --porcelain` as found.
2. **Criteria first.** Before the diff, the author's report or its proof logs, write from the spec alone (body and comments) the criteria the change must meet, as a `## Criteria` section, and map each to a Before merge line and the check it names. A criterion no line covers is a finding, since nothing reruns it after the merge. Reading the author's evidence first lets its framing narrow the review.
3. **Review.** Standards and spec as separate axes over `git diff <base>...HEAD` (the `code-review` skill where installed), then correctness: a bug with a concrete failing input and how it arises in use, a spec requirement missing or contradicted. Under a correctness finding list its siblings (other states, callers, boundary values) as `Sibling: <case>: failing|fine|not run`.
4. **Run the checks yourself.** The spec's acceptance command and the PR's own tests on the head, never the author's log, and never widened into a whole-suite run. A Before merge line you did not run blocks a yes: mark each one run (with evidence), accepted on evidence, failing or not run. After merge lines are listed, never counted.
5. **Probe.** Try the edge inputs (empty, missing, malformed, duplicate, oversized) of any parser or loader the change touches, and reproduce each claimed bug before reporting it. Keep each repro as a runnable file beside the report.
6. **Mutate.** Undo each production change the spec adds, one at a time, as a patch (`git diff -- <file>`), and run the patches with the engineering loop's `scripts/mutate.py --test '<tests>' --log <log> <patch>...`. A change whose undoing leaves every test green is untested: a minor, unless the spec requires the line.
7. **Judge risk.** High when the change weakens or removes a gate, changes CI permissions, secrets, branch protection or the approval rules, or changes what users see beyond the spec; else low.
8. **Report and record.** Write the report, then record it with `uv run <gatekeeper>/scripts/approvals.py report <report>` (a dry parse, no GitHub) and, when the caller asks, `approvals.py verdict`; the `gatekeeper` skill's SKILL.md, Verifier report, is the format's source of truth.

## Severity

- **Major**: breaks an Acceptance line, a spec-declared invariant or a documented-use repro, or a standing bar the spec never states (an exploitable hole, a permission bypass, a secret leak, data loss, a weakened gate), with a concrete path. Anything else is a **minor**. Style and naming are notes. An input the system never produces is out of scope.
- A test skipped without an issue link, or an expected-failures list, is a major; a red the diff doesn't explain gets a skip marker linking a new issue, and the verdict stands on the rest.

## Report

Markdown, `## Criteria` first. A finding is `### <id> (<blocker|major|minor>) <path>:<line>: <title>`, then the failing input and its evidence; a blocker or major adds `Breaks: Acceptance <line>|repro <command>|standing bar <kind>` and a `Path:` line. Close with each of these alone on its line: `Head: <full sha>`, `VERDICT: <n> blocker, <n> major, <n> minor`, `SATISFIED: yes|no` (yes exactly when no blocker, no major and no `Not run:` line) and `Risk: low — <reason>` or `Risk: high — <reason>`. A report posts to the PR or the caller, so it holds no secret, private host, local path or real data. In the loop, `engineering-loop`'s verifier.md adds its stamp, events, detached runs and delta-pass rules on top of this protocol.

Merge-proof rules (an independent session, cross-family verdicts) stay the `gatekeeper`'s: a `/verify` run is a review, and counts toward a merge only when the gate's policy accepts its verdict.
