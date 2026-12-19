#!/usr/bin/env -S uv run -q --script
# /// script
# requires-python = ">=3.9"
# dependencies = ["PyYAML==6.0.3"]
# ///
"""The loop's own operations, which decide nothing, so they are not the gatekeeper's.

    uv run scripts/loop.py brief <pr> [--pass <n>] [--same-family] [--priorities <file>] [--proof <log>]... [--far <dir>] [--allow-conflict]  # a verifier pass's brief
    uv run scripts/loop.py deviations <pr>            # the PR body's `Spec deviations:` line, checked as `brief` will
    uv run scripts/loop.py release <issue>            # parked or dropped: release the early claim, remove the assignee the loop added
    uv run scripts/loop.py stamp <report> --pass <n> [--signature S] [--same-family] [--qualifier Q]  # a verifier report's lines

`brief`, `deviations` and `release` read the PR or the issue through the `gatekeeper` skill's gatekeeper.py and its ports, found
where the host installed that skill (`installed` below); `stamp` reads the report and the checkout. Each exits as
gatekeeper.py does: 0 done, 1 refused with the reason.
"""

from __future__ import annotations

import argparse
import importlib.util
import os
import re
import subprocess
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _installed import installed


def load(skill: str, name: str) -> ModuleType:
    """`<name>.py` from `skill`'s scripts, loaded by path; Python writes no bytecode into the installed skill."""
    sys.dont_write_bytecode = True
    spec = importlib.util.spec_from_file_location(name, installed(skill) / f"{name}.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


gatekeeper = load("gatekeeper", "gatekeeper")


def release(number: int) -> int:
    """Parked or dropped: release this session's early claim (`claim --release`), remove each assignee the loop added
    (assigned_by_loop), and keep a claim a person made."""
    issue = gatekeeper.issue_node(number)
    try:  # with a session to name, end this session's early claim too, so another session's `check build` is not refused by it (#2591)
        if gatekeeper.session_link():
            gatekeeper.claim_verb(number, release=True)
    except gatekeeper.Refused as exc:  # another session's claim is not this one's to end
        print(exc)
    for login in sorted(gatekeeper.assignees(issue)):
        if gatekeeper.assigned_by_loop(issue, login):
            gatekeeper.assign(number, login, add=False)
            print(f"#{number}: removed @{login}, whom the loop assigned")
        else:
            print(f"#{number}: kept @{login}, whose claim it is")
    return 0


STAMPED = re.compile(r"(Verifier|Head|VERDICT|SATISFIED):")
NOT_RUN = re.compile(r"Not run:(?!\s*none\.?\s*$)", re.IGNORECASE)
# a line of the closing block stamp's lines open: one `verdict` reads only after `Head:` (Scope:, Rerun:), one it reads
# anywhere (Risk:, Logic change:, Not run:, Accepted on evidence:), or one verifier.md places beside them (Out of scope:,
# After merge: and its list); any case, since gatekeeper reads `Not run:` in any case and a stray case only widens the block
CLOSING = re.compile(
    "|".join(
        re.escape(key)
        for key in (
            "Risk:",
            "Scope:",
            f"{gatekeeper.LOGIC}:",
            f"{gatekeeper.RERUN_LINE}:",
            "Not run:",
            "Out of scope:",
            "After merge:",
            gatekeeper.ACCEPTED,
        )
    ),
    re.IGNORECASE,
)
LISTED = re.compile(r"(?:[-*+]|\d+[.)])[ \t]")


def stamp(
    report: Path, number: int, signature: str = "", same_family: bool = False, qualifier: str = ""
) -> int:
    """Write the lines a verifier report's counts settle, replacing any the verifier wrote outside a code fence:
    `Verifier: <signature>, pass <n>` atop it (orchestrating-agents' `omnigent_agent.py signature` unless `signature`
    names one), and `Head:` (this checkout's HEAD), `VERDICT:` (the finding headings, counted as `verdict` counts them)
    and `SATISFIED:` (yes exactly with no blocker, no major and no `Not run:` line) before the run of closing lines
    (CLOSING, with blank lines and an `After merge:` list between them) that holds its last `Risk:` line, so a
    `Scope:` or `Rerun:` the verifier wrote above `Risk:` still follows `Head:`, where `verdict` reads it; with
    no `Risk:` line, at its end. Then check it as
    `verdict` reads it (gatekeeper.py report), which refuses what is left to fix. Refuses, writing nothing, a pass
    below 1, a report it can't read, a directory outside a git checkout and a signature it can't find."""
    if number < 1:
        raise gatekeeper.Refused(f"stamp: --pass {number}: a pass is numbered from 1")
    text = gatekeeper.read(report)
    try:
        head = subprocess.run(
            ["git", "rev-parse", "HEAD"], capture_output=True, text=True, check=True
        ).stdout.strip()
    except (OSError, subprocess.CalledProcessError) as exc:
        raise gatekeeper.Refused(
            "stamp: no git checkout here: run it in the tree you reviewed"
        ) from exc
    if not signature:
        hint = "pass --signature with the value of the brief's AGENT_SIGNATURE= line"
        try:
            driver = installed("omnigent-agents") / "omnigent_agent.py"
        except SystemExit as exc:
            raise gatekeeper.Refused(f"stamp: {exc.code}: {hint}") from exc
        said = subprocess.run(
            [sys.executable, str(driver), "signature"], capture_output=True, text=True, check=False
        )
        if said.returncode or not (signature := said.stdout.strip()):
            raise gatekeeper.Refused(
                f"stamp: `omnigent_agent.py signature` failed ({said.stderr.strip()[-200:]}): {hint}"
            )
    if "?" in signature.split(", ")[0].split("/"):
        raise gatekeeper.Refused(
            f"stamp: signature {signature!r} has a `?` part: pass --signature with the value of the "
            "brief's AGENT_SIGNATURE= line"
        )
    kept: list[str] = []
    risk, fence = None, ""
    for line in text.splitlines():
        bare = line.strip()
        if fence:
            fence = "" if bare.startswith(fence) else fence
        elif found := re.match(r"(`{3,}|~{3,})", bare):
            fence = found[1]
        elif STAMPED.match(bare):
            continue
        elif re.match(r"Risk:[ \t]*\S", bare):
            risk = len(kept)
        kept.append(line)
    tally = [
        sum(f[1] == kind for f in gatekeeper.findings("\n".join(kept), report))
        for kind in ("blocker", "major", "minor")
    ]
    held = tally[0] or tally[1] or any(NOT_RUN.match(line.strip()) for line in kept)
    closing = [
        f"Head: {head}",
        f"VERDICT: {tally[0]} blocker, {tally[1]} major, {tally[2]} minor",
        f"SATISFIED: {'no' if held else 'yes'}",
    ]
    if risk is None:
        kept += ["", *closing]
    else:
        while risk and (
            CLOSING.match(above := kept[risk - 1].strip()) or LISTED.match(above) or not above
        ):
            risk -= 1
        # the block starts at its first closing line, after any blank or a finding's list the walk passed
        while not CLOSING.match(kept[risk].strip()):
            risk += 1
        kept[risk:risk] = closing
    family = f"{signature}, same-family" if same_family else signature
    top = f"Verifier: {family}, pass {number}" + (f" {qualifier}" if qualifier else "")
    # a restamp drops the blank its earlier `Verifier:` line left
    while kept and not kept[0].strip():
        kept.pop(0)
    report.write_text("\n".join([top, "", *kept]).rstrip("\n") + "\n")
    return gatekeeper.report_check(report)


def fenced(text: str) -> list[str]:
    """`text` verbatim in a code fence one backtick longer than the longest run inside it (three at least), so
    a fence in the text never closes this one."""
    ticks = "`" * max(3, max((len(run) for run in re.findall(r"`+", text)), default=0) + 1)
    return [ticks, text.rstrip("\n"), ticks]


# a verifier pass's tool-call budget: past it the pass stops and reports what it checked (#2870). Passes seen ran 11-62
# calls, most under 30; 40 leaves a full pass room and stops a pass that explores the tree on a resent ~100k context.
# the loop's pure-prose runbook for this repo, whose `## Verifier brief` section goes into every verifier brief
RUNBOOK = Path(".agents/loop.md")
TOOL_CALL_BUDGET = 40
FILE_LIST_CAP = 120
# lines of a PR body a verifier gains nothing from, since no criterion is about them
NOISE = re.compile(r"^(?:Token estimate|Tokens spent):.*\n?", re.MULTILINE)


def host_only_lines(body: str) -> list[str]:
    """The spec's Before merge lines that start `Host:` (as `Manual:` marks a line for a person), each as written
    without its list marker: a check only a host can run, which a cloud verifier can't, so the brief names it up front
    instead of the verifier stopping on it (#962). A flat `## Acceptance` list reads as all Before merge."""
    acceptance = re.search(
        r"^## Acceptance[ \t]*\n(.*?)(?=^## |\Z)", body, re.DOTALL | re.MULTILINE
    )
    if not acceptance:
        return []
    text = acceptance[1]
    after = re.search(r"^### After merge\b.*?(?=^### |\Z)", text, re.DOTALL | re.MULTILINE)
    if after:
        text = text[: after.start()] + text[after.end() :]
    return [
        line[1].strip()
        for line in re.finditer(
            r"^[ \t]*(?:[-*+]|\d+[.)])?[ \t]*(Host:.*?)[ \t]*$", text, re.MULTILINE
        )
    ]


def diff_summary(base: str, head: str) -> list[str]:
    """The brief's diff lines: `git diff --stat` between the merge-base and the head and the changed files with their
    status, so the verifier reads them from the brief instead of exploring the tree for them. The head is fetched
    first when this clone lacks it; where git can't answer, one line says so."""

    def git(*args: str) -> str:
        return subprocess.run(
            ["git", *args], capture_output=True, text=True, check=True
        ).stdout.rstrip("\n")

    try:
        try:
            git("cat-file", "-e", f"{head}^{{commit}}")
        except subprocess.CalledProcessError:
            git("fetch", "-q", "origin", head)
        stat = git("diff", "--stat=100", base, head)
        names = git("diff", "--name-status", base, head).splitlines()
    except (subprocess.CalledProcessError, OSError):
        return ["- Diff: not available here; run `git diff --stat <base> <head>`"]
    shown = names[:FILE_LIST_CAP]
    more = [f"  ...and {len(names) - FILE_LIST_CAP} more: run `git diff --name-status`"] * (
        len(names) > FILE_LIST_CAP
    )
    return [
        f"- Changed files ({len(names)}, status then path):",
        *(f"  {line}" for line in shown),
        *more,
        "- Diff stat (base to head):",
        *(f"  {line}" for line in stat.splitlines()[-FILE_LIST_CAP - 1 :]),
    ]


def repeat_counts(pull: dict[str, Any], last: int) -> dict[str, int]:
    """How many passes have reported each finding of pass `last` (R4): a finding repeats one of the pass before it when
    it says `Origin: prior <id> not fixed` for it or carries its title. Keyed by the finding's id in pass `last`."""
    head = re.compile(r"\**Verifier \([^)]*\), pass \d+ · (\S+?)\*\*\s*\(\w+\):\s*(.+)")
    outside = re.compile(r", at `[^`]+`, a file outside the diff$")
    found = {
        n: [
            (m[1], outside.sub("", m[2].strip()).lower(), t)
            for t in gatekeeper.previous_findings(pull, n)
            if (m := head.match(t))
        ]
        for n in range(1, last + 1)
    }

    def count(n: int, title: str, text: str) -> int:
        for other, earlier, before in found.get(n - 1, []):
            if earlier == title or re.search(
                rf"^Origin:[ \t]*prior {re.escape(other)} not fixed\b",
                text,
                re.MULTILINE | re.IGNORECASE,
            ):
                return 1 + count(n - 1, earlier, before)
        return 1

    return {name: count(last, title, text) for name, title, text in found.get(last, [])}


def fid(text: str) -> str:
    """The id (`F1`) a posted finding's comment heads itself with."""
    return (re.match(r"\**Verifier \([^)]*\), pass \d+ · (\S+?)\*\*", text) or [None, ""])[1]


# the label, plain or in the template's other labels' styles: a list bullet, and bold or underscore around the label with
# its colon inside or outside (`- **Spec deviations:** none`), so a body written in either reads the same (#3967)
DEVIATIONS_LABEL = re.compile(
    r"^(?P<indent>[ \t]*)(?P<bullet>[-*][ \t]+)?"
    r"(?:(?P<mark>\*\*|__)Spec deviations(?::(?P=mark)|(?P=mark):)|Spec deviations:)[ \t]*(?P<value>.*?)[ \t]*$",
    re.IGNORECASE,
)
FENCE = re.compile(r"^[ \t]*(?:```|~~~)")
DEVIATIONS_FIX = (
    "write the plain line `Spec deviations: none` in the PR body, or each deviation with a link to the owner's"
    " decision; deviations are measured against the spec as last approved, so an amendment the owner re-approved is"
    " `none`"
)


def deviations_gap(body: str) -> str | None:
    """Why the PR body's `Spec deviations:` line (lead.md step 7) can't start a verifier, else None: the line is absent,
    or a deviation it lists (inline, or as the `- ` bullets under it) carries no link to the owner's decision (a URL or
    `#n`), read outside fenced code blocks. `none` inline is fine, and ends the line: a list after it is the body's, never a deviation. A label in a
    bullet reads only the bullets nested under it. Each refusal names the PR body, since a report's line never counts
    (#3967)."""
    lines, fenced = NOISE.sub("", body).splitlines(), False
    for at, line in enumerate(lines):
        if FENCE.match(
            line
        ):  # a code block quotes text, as a diff of the template does: never the body's line
            fenced = not fenced
        elif not fenced and (found := DEVIATIONS_LABEL.match(line)):
            break
    else:
        return f"the PR body has no `Spec deviations:` line (the report's line doesn't count): {DEVIATIONS_FIX}"
    value = found["value"].strip()
    if value.strip("`*_ .").lower() == "none":
        return None
    nested = len(found["indent"].expandtabs()) if found["bullet"] else -1
    items = [value] if value.strip("`*_ ") else []
    for line in lines[at + 1 :]:
        stripped = line.lstrip()
        if not stripped.startswith(("- ", "* ")) or len(line) - len(stripped) <= nested:
            break
        items.append(stripped[2:])
    if items and [item.strip("`*_ .").lower() for item in items] == ["none"]:
        return None
    if not items:
        return f"the PR body's `Spec deviations:` line lists nothing: {DEVIATIONS_FIX}"
    if bare := [item for item in items if not re.search(r"https?://|(?<![\w&])#\d+", item)]:
        return (
            f"the PR body's `Spec deviations:` line lists a deviation with no link to the owner's decision: {bare[0]}"
            " (a change the owner re-approved in the spec is no deviation: write `none`)"
        )
    return None


def deviations(pr: int) -> int:
    """Check the live PR body's `Spec deviations:` line as `brief` will (`deviations_gap`), so a worker or lead fixes it
    before a pass is asked for: 0 when it holds, 1 refused with the reason (#3967)."""
    body = gatekeeper.pull_request(pr)["body"] or ""
    if problem := deviations_gap(body):
        raise gatekeeper.Refused(f"PR #{pr}: {problem}")
    print(f"PR #{pr}: the body's `Spec deviations:` line holds")
    return 0


def gates_line(head: str, base: str) -> str:
    """The brief's `- Gates:` line: whether the gate has a recorded pass on the head's tree (the gatekeeper's `reusable`),
    so the verifier reruns the full gate only when it has none (verifier.md, Gates and repros). Under `checks.affected`
    the worker's record is the narrowed run `affected-tests --record` keys against the merge base with `base` (the PR's
    base branch), read first, as `land` reads it (head_recorded), else a full gate's record (#4441)."""
    try:
        record = None
        if (
            gatekeeper.narrowing() is not None
            and (point := gatekeeper.merge_base_of(base, head)) is not None
        ):
            with gatekeeper.narrowed_to(point, head):
                record = gatekeeper.reusable(head)
        if record is None:
            record = gatekeeper.reusable(head)
    except (gatekeeper.Refused, subprocess.CalledProcessError, OSError, ValueError):
        record = None
    if record is not None:
        return f"- Gates: passed on the head's tree at {record.get('time', 'a recorded time')}, recorded: don't rerun the gate"
    return "- Gates: no recorded pass on the head: run `approvals.py gate-record <head>` and run the gate only if it names a missing record"


def reviewed_path(path: Path, top: Path, root: Path | None = None) -> Path:
    """The reviewed checkout's own copy of a pack file (#3429): the file at the same repo-relative path under `root` (default
    `top`, the checkout under review), where it exists. The running script may sit in another checkout of the repo, at another
    pack version, so its own copy is the fallback, used when the reviewed tree lacks the file or the path can't be placed
    in a repo. With `root` given (a far verifier's worktree, not yet made here) the mapping is not checked for existence."""
    try:
        found = subprocess.run(
            ["git", "-C", str(path.parent), "rev-parse", "--show-toplevel"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        relative = path.relative_to(Path(found).resolve())
    except (subprocess.CalledProcessError, OSError, ValueError):
        try:
            relative = path.relative_to(top.resolve())  # the script is in the reviewed tree already
        except ValueError:
            return path
    mapped = (root or top) / relative
    return mapped if root is not None or mapped.is_file() else path


def brief(
    pr: int,
    priorities: Path | None,
    proofs: list[Path],
    far: Path | None = None,
    allow_conflict: bool = False,
    number: int | None = None,
    same_family: bool = False,
) -> int:
    """Print a verifier pass's brief (lead.md step 7) with its facts read from the PR, so none is a previous pass's: the
    verifier role, the base (the merge-base with the PR's own base branch), the head, the spec, the pass (one after the
    newest verdict review's) and its report path, from pass 2 the previous report and its head, then the PR's labels, its title and body verbatim (fenced, so a verifier with no GitHub access reads them),
    then the priorities
    file as is and the runbook's `## Verifier brief` (.agents/loop.md). For each spec it
    prints `- Acceptance tests: <command> <issue>`, the command .gatekeeper.yml's `checks.acceptance.tests` names, else the
    fallback `uv run <this folder>/acceptance.py`, so the verifier runs the one the worker ran. A proof log whose first line isn't the head is refused, since the
    verifier counts a stale proof as missing and spends the pass on it. With `far` (a verifier on another host, `far` an
    absolute path there holding a clone of the repo) its paths are that host's: it fetches the head and makes its own
    detached worktree under `far`'s `tmp/loop/` first, the role is read there, and the report, the previous report and
    the proof logs are in `far`'s `tmp/loop/`, where the lead's `start --file` writes the last two, as are the previous
    pass's repros, each named by its path there from the copy of that report `wait` brought to `tmp/loop/` here.
    `number` sets the pass where the PR's reviews can't count it (a verdict posted as a comment, say), so no lead edits
    the brief by hand: from pass 2 the `Previous report:` line names pass `number - 1`'s report, with its head where a
    review of that pass is on the PR. `same_family` adds the `verifier: same family` line, which tells the verifier to
    stamp its report `--same-family` (verifier.md), and says nothing of who wrote the code (SKILL.md, Independent
    verification)."""
    if number is not None and number < 1:
        raise gatekeeper.Refused(f"PR #{pr}: --pass {number}: a pass is numbered from 1")
    pull = gatekeeper.pull_request(pr)
    with gatekeeper.policy_from(pull["baseRefName"]):
        _, loop = gatekeeper.project()
        # read under the PR's own base's policy, so a stacked PR's gate is its base's, not the default branch's
        gate_line = gates_line(pull["headRefOid"], pull["baseRefName"])
    policy = loop
    runbook = gatekeeper.toplevel() / RUNBOOK
    notes = gatekeeper.read(runbook) if runbook.exists() else ""
    head = pull["headRefOid"]
    # first, before anything is written: a pass on a head that conflicts with its base is spent on a head that can't land
    if not allow_conflict and (files := gatekeeper.conflicted(pr, pull["baseRefName"], head)):
        raise gatekeeper.Refused(
            f"PR #{pr}: head {head} does not merge cleanly into origin/{pull['baseRefName']}, conflicted: "
            f"{', '.join(files)}; merge the base in first, or pass --allow-conflict to review this head"
        )
    if missing := [str(log) for log in proofs if not log.is_file()]:
        raise gatekeeper.Refused(f"PR #{pr}: no proof log at {', '.join(missing)}")
    # byte for byte, as lead.md's `head -1 <log> | grep -qx <head>` compares: a trailing space or CR is another line
    firsts = {log: log.read_bytes().split(b"\n", 1)[0].decode(errors="replace") for log in proofs}
    wrong = {log: first for log, first in firsts.items() if first != head}
    sha = {log for log, first in wrong.items() if re.fullmatch(r"[0-9a-f]{40}", first)}
    problems = []  # both kinds in one refusal, so a mixed set is repaired in one round
    if stale := [f"{log} ({first})" for log, first in wrong.items() if log in sha]:
        problems.append(
            f"stale proof, its first line is another commit than the head {head}: {', '.join(stale)}; rerun it"
        )
    if found := [f"{log} ({first!r})" for log, first in wrong.items() if log not in sha]:
        # a label or a stray character on line 1: the log may be fresh, only its stamp is misshapen (#3835)
        problems.append(
            "proof not stamped with the head: line 1 must be the bare `git rev-parse HEAD` output "
            f"{head} and nothing else, found {', '.join(found)}"
        )
    if problems:
        raise gatekeeper.Refused(f"PR #{pr}: " + "; ".join(problems))
    if problem := deviations_gap(pull["body"] or ""):
        raise gatekeeper.Refused(f"PR #{pr}: {problem}")
    reviewed = gatekeeper.passes(pull)
    if isinstance(reviewed, str):
        raise gatekeeper.Refused(f"PR #{pr} {reviewed}")
    if number is None:
        number = max((n for _, n, _ in reviewed), default=0) + 1
    if over := gatekeeper.over_cap(pull, number, policy):
        raise gatekeeper.Refused(f"PR #{pr}: {over}")
    # the PR's own base, so a stacked PR gets its real base and not the default branch's
    base = gatekeeper.merge_base(pull["baseRefName"], head)
    issues = sorted(
        {issue["number"] for issue in pull["closingIssuesReferences"]["nodes"]}
        | set(gatekeeper.named(pull["body"] or ""))
    )
    role = Path(__file__).resolve().parents[1] / "verifier.md"
    runner = Path(gatekeeper.__file__).resolve().with_name("acceptance.py")
    top = gatekeeper.toplevel()
    loop_dir = far / "tmp" / "loop" if far else Path("tmp/loop")  # the verifier's tmp/loop/
    tree = loop_dir / f"pr{pr}-v{number}-tree"
    if far:
        if not far.is_absolute():
            raise gatekeeper.Refused(f"--far {far}: an absolute path on the verifier's host")
        role = reviewed_path(role, top, tree)  # the worktree's own copy
        runner = reviewed_path(runner, top, tree)
    else:
        role = reviewed_path(role, top)
        runner = reviewed_path(runner, top)
    lines = [
        f"Review PR #{pr} as the verifier, pass {number}, following {os.path.relpath(role) if not far else role}.",
        f"- Base: {base}",
        f"- Reviewed head: {head}",
        f"- Spec: {', '.join(f'#{n}' for n in issues) or 'none linked'}",
        gate_line,
    ]
    if same_family:
        lines.append(
            "- verifier: same family: stamp your report with `loop.py stamp --same-family`"
        )
    # the command the worker ran for each spec's checks, so the verifier runs the same one (references/check-rules.md, Acceptance checks)
    command = gatekeeper.check_setting(policy, "acceptance.tests") or (
        f"uv run {runner if far else os.path.relpath(runner)}"
    )
    lines += [f"- Acceptance tests: {command} {n}" for n in issues]
    # a check only a host can run: named up front, so a verifier in a cloud VM leaves it to the lead (#962)
    host = [
        line
        for node in pull["closingIssuesReferences"]["nodes"]
        for line in host_only_lines(node.get("body") or "")
    ]
    if host:
        lines += [
            "- Host-only lines (a host runs these, not your VM: leave them, and say so in your report):",
            *(f"  - {line}" for line in host),
        ]
    if far:
        lines.append(
            f"- Worktree: first, in {far}, run `git fetch origin pull/{pr}/head` and"
            f" `git worktree add --detach {tree} {head}`, then run every command of this brief in {tree}"
        )
    lines += diff_summary(base, head)
    lines.append(
        f"- Budget: {TOOL_CALL_BUDGET} tool calls. Read the changed files above, not the tree; at the budget stop,"
        " write the report with what you checked and what you did not, and say so on a `Budget:` line"
    )
    lines.append(f"- Report: {loop_dir / f'pr{pr}-v{number}.md'}")
    if number > 1:
        # pass number - 1's newest review, absent where the reviews can't count it and --pass named the pass
        newest = next((commit for commit, n, _ in reversed(reviewed) if n == number - 1), None)
        lines.append(
            f"- Previous report: {loop_dir / f'pr{pr}-v{number - 1}.md'}"
            + (
                f", on {newest}: review the diff since that head"
                if newest
                else ": review the diff since its head"
            )
            + " and rerun its repros"
        )
        # the findings themselves, since the previous report stays on the lead's host and a cloud verifier can't read it
        if prior := gatekeeper.previous_findings(pull, number - 1):
            repeats = repeat_counts(pull, number - 1)
            lines += [
                f"- Previous findings, pass {number - 1}:",
                *(
                    f"  {n}. "
                    + f.replace("\n", "\n     ")
                    + f"\n     Repeat count: {repeats.get(fid(f), 1)}"
                    for n, f in enumerate(prior, 1)
                ),
            ]
            # R4: the same finding twice means the patches are not closing the class
            if again := {name: n for name, n in repeats.items() if n >= 2}:
                lines.append(
                    "- Repeated findings: "
                    + ", ".join(f"{name} (reported {n} times)" for name, n in again.items())
                    + ". The fix needs one design note naming the class and the single mechanism that replaces the"
                    " patches, or the lead's `Cap:` exit: review that note, not another patch"
                )
            # R2: a delta pass mutates the production change for each prior finding being closed, and these mutants
            if mutants := gatekeeper.mutants_listed(prior):
                lines.append(f"- Mutants to kill, pass {number - 1}: " + "; ".join(mutants))
        # a far verifier works in its worktree, but the last one saved its repros beside its report, in the clone's
        # tmp/loop/: each by its path there, from the copy wait brought home
        if far and (home := Path("tmp/loop") / f"pr{pr}-v{number - 1}.md").is_file():
            saved = re.findall(r"tmp/loop/([\w.-]+)(?![\w./-])", home.read_text())
            lines += [
                f"- Repro: {loop_dir / name}"
                for name in dict.fromkeys(saved)
                if name not in (home.name, f"pr{pr}-v{number}.md")
            ]
    lines += [
        f"- Proof log: {loop_dir / log.name if far else log} (its first line is the head)"
        for log in proofs
    ]
    if line := gatekeeper.unforced(pull):
        lines.append(f"- Note: {line}")
    if labels := [label["name"] for label in pull["labels"]["nodes"]]:
        lines.append(f"- Labels: {', '.join(labels)}")
    # the PR's own text, verbatim, so a verifier with no GitHub access can check a criterion about it
    lines += [
        "",
        "PR title:",
        *fenced(pull["title"] or ""),
        "",
        "PR body:",
        *fenced(NOISE.sub("", pull["body"] or "")),
    ]
    if priorities is not None:
        lines += ["", "Priorities:", priorities.read_text().rstrip()]
    # as written, but for the blank lines around it: indentation may be a snippet's
    if (own := gatekeeper.section(notes, "Verifier brief").strip("\n")).strip():
        lines += ["", own]
    # a warning for the lead, on stderr: the brief on stdout is the verifier's and stays as it is
    try:
        if shared := gatekeeper.overlaps(pr):
            print(f"warning: PR #{pr} overlaps other open PRs:", *shared, sep="\n", file=sys.stderr)
    except (gatekeeper.Refused, subprocess.CalledProcessError, OSError, ValueError) as exc:
        why = (getattr(exc, "stderr", None) or str(exc)).strip().splitlines()
        print(f"warning: overlap lookup failed: {why[0] if why else exc!r}", file=sys.stderr)
    print("\n".join(lines))
    return 0


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    commands = parser.add_subparsers(dest="command", required=True)
    briefing = commands.add_parser("brief")
    briefing.add_argument("pr", type=int)
    # a verifier on another host: the absolute path there holding a clone of the repo
    briefing.add_argument("--far", type=Path)
    briefing.add_argument("--priorities", type=Path)
    briefing.add_argument("--allow-conflict", action="store_true")
    briefing.add_argument("--proof", type=Path, action="append", default=[])
    # the pass where the PR's reviews can't count it, and a verifier of the author's own family
    briefing.add_argument("--pass", dest="number", type=int)
    briefing.add_argument("--same-family", action="store_true")
    checking = commands.add_parser("deviations")
    checking.add_argument("pr", type=int)
    releasing = commands.add_parser("release")
    releasing.add_argument("issue", type=int)
    stamping = commands.add_parser("stamp")
    stamping.add_argument("report", type=Path)
    stamping.add_argument("--pass", dest="number", type=int, required=True)
    stamping.add_argument("--signature", default="")
    stamping.add_argument("--same-family", action="store_true")
    stamping.add_argument("--qualifier", default="")
    args = parser.parse_args(argv)
    if args.command == "stamp":  # a local file and the checkout: no forge
        try:
            return stamp(args.report, args.number, args.signature, args.same_family, args.qualifier)
        except gatekeeper.Refused as exc:
            print(exc)
            return 1
    # the policy's adapters, read at the first port call, as gatekeeper.py's main does
    gatekeeper.running, gatekeeper.using = True, None
    try:
        gatekeeper.one_repo()
        if args.command == "brief":
            return brief(
                args.pr,
                args.priorities,
                args.proof,
                args.far,
                args.allow_conflict,
                args.number,
                args.same_family,
            )
        if args.command == "deviations":
            return deviations(args.pr)
        return release(args.issue)
    except gatekeeper.Refused as exc:
        print(exc)
        return 1
    except subprocess.CalledProcessError as exc:
        print(exc.stderr.strip() or exc)  # gh's reason
        return 1
    finally:
        gatekeeper.running, gatekeeper.using = False, None


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
