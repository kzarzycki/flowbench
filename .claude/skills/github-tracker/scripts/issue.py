#!/usr/bin/env -S uv run -q --script
# /// script
# requires-python = ">=3.9"
# dependencies = ["PyYAML==6.0.3"]
# ///
"""Issue authoring (github-tracker): create, edit or spec a GitHub issue, linted before it is posted.

    uv run scripts/issue.py create --title <t> (--body <b> | --body-file <f>) [--label <l>...] [--stage S] [--strict] [--dry-run]
    uv run scripts/issue.py edit <n> [--title <t>] [--body <b> | --body-file <f>] [--add-label <l>...]
                                     [--remove-label <l>...] [--stage S] [--strict] [--dry-run]
    uv run scripts/issue.py spec <n> (--body <b> | --body-file <f>) [--comment] [--strict] [--dry-run]

Run in the project's checkout. Before any gh call, a read too, it checks every text it was given to post (title,
body, labels) against the deny list (gatekeeper's denylist.py, HYG-001): a hit exits 1 with nothing posted, whatever the flags,
since a public repo keeps an issue's first text in its edit history for good. Then it lints the issue as it will
stand after the write (gatekeeper's issue_lint.py, with .gatekeeper.yml's `tracker:`'s labels and
.gatekeeper.yml's issue_lint settings, read as lint-issue reads them): an edit or spec reads the issue's
title, body, labels and comments first and lints the result, and create adds the creation check (LBL-003).
Each finding is one stderr line. By default they are a nudge: the write still goes through and the exit is 0.
`--strict` refuses on any lint error, exit 1 and nothing written. `--dry-run` runs both checks and prints the gh
calls it would make, writing nothing: exit 1 where a real run would refuse, else 0. `spec` replaces the body with
the spec, or with `--comment` posts it as a `## Spec` comment. `--body-file -` reads standard input.

Every gh call is REST (`gh api`) with a list argv, never a shell. github.md, Operations, is its manual.
"""

from __future__ import annotations

import argparse
import json
import shlex
import subprocess
import sys
from pathlib import Path
from typing import Any
from urllib.parse import quote

# importing gatekeeper.py would cache its bytecode in the installed skill folder, an untracked change there
sys.dont_write_bytecode = True

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _installed import installed

sys.path.insert(0, str(installed("gatekeeper")))
import denylist
import issue_lint

from gatekeeper import Refused, issue_lint_settings, label_names, project, toplevel

REPO = "repos/{owner}/{repo}"
SPEC_HEADING = "## Spec"


def gh(*args: str) -> str:
    return subprocess.run(["gh", *args], check=True, capture_output=True, text=True).stdout


def context() -> tuple[str | None, str | None]:
    """The project's issue-tracker.md and policy texts as lint-issue reads them, (None, None) outside a checkout."""
    try:
        toplevel()
    except Refused:
        return None, None
    return project()


def is_public() -> bool:
    """Whether the repo is public, so HYG-002 holds its issues where the policy leaves public_repo_hygiene unset; a
    repo gh can't read counts as public, since a nudge too many costs less than a leak."""
    try:
        return gh("api", REPO, "--jq", ".private").strip() != "true"
    except subprocess.CalledProcessError:
        return True


def current(number: int) -> dict[str, Any]:
    """The issue's title, body, labels, creation time and comment bodies (oldest first), read through REST."""
    issue = json.loads(gh("api", f"{REPO}/issues/{number}"))
    out = gh(
        "api", "--paginate", f"{REPO}/issues/{number}/comments?per_page=100", "--jq", ".[] | {body}"
    )
    return {
        "title": issue.get("title") or "",
        "body": issue.get("body") or "",
        "labels": [label["name"] for label in issue.get("labels") or []],
        "created": issue.get("created_at") or "",
        "comments": [
            json.loads(line).get("body") or "" for line in out.splitlines() if line.strip()
        ],
    }


def body_of(args: argparse.Namespace) -> str | None:
    if args.body_file is not None:
        return sys.stdin.read() if args.body_file == "-" else Path(args.body_file).read_text()
    return args.body


def spec_comment(text: str) -> str:
    """The spec as a comment the gatekeeper reads as the spec: its first line `## Spec`."""
    return text if issue_lint.first_line(text) == SPEC_HEADING else f"{SPEC_HEADING}\n\n{text}"


Plan = tuple[dict[str, Any], list[list[str]]]


def plan(args: argparse.Namespace, body: str | None) -> Plan:
    """The issue as it will stand, and the gh writes that make it so."""
    if args.command == "create":
        labels = sorted(set(args.label or []))
        item = {
            "title": args.title,
            "body": body or "",
            "labels": labels,
            "comments": [],
            "created": "",
        }
        call = [
            "api",
            "-X",
            "POST",
            f"{REPO}/issues",
            "-f",
            f"title={args.title}",
            "-f",
            f"body={body or ''}",
        ]
        call += [arg for label in labels for arg in ("-f", f"labels[]={label}")]
        return item, [[*call, "--jq", ".html_url"]]
    item = current(args.number)
    path = f"{REPO}/issues/{args.number}"
    if args.command == "spec":
        if args.comment:
            posted = spec_comment(body or "")
            item["comments"] = [*item["comments"], posted]
            call = [
                "api",
                "-X",
                "POST",
                f"{path}/comments",
                "-f",
                f"body={posted}",
                "--jq",
                ".html_url",
            ]
            return item, [call]
        item["body"] = body or ""
        return (
            item,
            [["api", "-X", "PATCH", path, "-f", f"body={item['body']}", "--jq", ".html_url"]],
        )
    fields: list[str] = []
    calls: list[list[str]] = []
    if args.title is not None:
        item["title"] = args.title
        fields += ["-f", f"title={args.title}"]
    if body is not None:
        item["body"] = body
        fields += ["-f", f"body={body}"]
    if fields:
        calls.append(["api", "-X", "PATCH", path, *fields, "--jq", ".html_url"])
    added = sorted({label for label in args.add_label or [] if label not in item["labels"]})
    removed = sorted({label for label in args.remove_label or [] if label in item["labels"]})
    if added:
        pairs = [arg for label in added for arg in ("-f", f"labels[]={label}")]
        calls.append(["api", "-X", "POST", f"{path}/labels", *pairs, "--silent"])
    calls += [
        ["api", "-X", "DELETE", f"{path}/labels/{quote(label, safe='')}", "--silent"]
        for label in removed
    ]
    item["labels"] = sorted((set(item["labels"]) | set(added)) - set(removed))
    return item, calls


def linted(args: argparse.Namespace, item: dict[str, Any]) -> issue_lint.Result:
    """issue_lint on the issue as it will stand, with the project's labels and settings, as lint-issue lints it."""
    tracker, loop = context()
    policy = issue_lint_settings(loop)
    exempt = None
    if (since := policy["since"]) and item["created"] and item["created"] < since:
        exempt = f"since:{since}"
    if policy["public_repo_hygiene"] is None:
        policy = policy | {"public_repo_hygiene": is_public()}
    return issue_lint.lint(
        item["title"],
        item["body"],
        item["labels"],
        comments=item["comments"],
        stage="spec" if args.command == "spec" else args.stage,
        strict=args.strict,
        creating=args.command == "create",
        tracker_labels=label_names(tracker) if tracker is not None else None,
        policy=policy,
        exempt=exempt,
    )


def run(args: argparse.Namespace) -> int:
    body = body_of(args)
    # every text this run can post comes from its arguments, so the deny list runs before any gh call, a read too
    given = [getattr(args, "title", None), body, *(getattr(args, "label", None) or [])]
    given += getattr(args, "add_label", None) or []
    try:
        for text in given:
            if text is not None:
                denylist.check(text)
    except denylist.Denied as exc:
        print(f"issue.py: HYG-001 {exc}", file=sys.stderr)
        return 1
    item, calls = plan(args, body)
    if not calls:
        print("issue.py: nothing to change", file=sys.stderr)
        return 0
    result = linted(args, item)
    for line in issue_lint.report_lines(result):
        print(f"issue.py: {line}", file=sys.stderr)
    refused = args.strict and not result.ok
    if refused:
        print(
            f"issue.py: --strict refuses on {len(result.errors)} lint error(s): nothing posted",
            file=sys.stderr,
        )
    elif result.violations and not args.dry_run:
        print("issue.py: posting anyway; fix the lines above, or --strict refuses", file=sys.stderr)
    if refused:
        return 1
    if args.dry_run:
        for call in calls:
            print("would run: " + shlex.join(["gh", *call]))
        return 0
    for call in calls:
        if out := gh(*call).strip():
            print(out)
    return 0


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    commands = parser.add_subparsers(dest="command", required=True)
    create = commands.add_parser("create", help="create an issue")
    edit = commands.add_parser("edit", help="edit an issue's title, body or labels")
    spec = commands.add_parser("spec", help="write an issue's spec: its body, or a ## Spec comment")
    for sub in (edit, spec):
        sub.add_argument("number", type=int)
    create.add_argument("--title", required=True)
    edit.add_argument("--title")
    for sub, required in ((create, True), (edit, False), (spec, True)):
        given = sub.add_mutually_exclusive_group(required=required)
        given.add_argument("--body")
        given.add_argument("--body-file", help="a file holding the body, - for standard input")
        sub.add_argument("--strict", action="store_true", help="refuse on any lint error")
        sub.add_argument(
            "--dry-run", action="store_true", help="check, print the gh calls, post nothing"
        )
    create.add_argument("--label", action="append")
    edit.add_argument("--add-label", action="append")
    edit.add_argument("--remove-label", action="append")
    for sub in (create, edit):
        sub.add_argument("--stage", choices=issue_lint.STAGES, default="auto")
    spec.add_argument("--comment", action="store_true", help="post the spec as a ## Spec comment")
    args = parser.parse_args(argv)
    try:
        return run(args)
    except Refused as exc:
        print(f"issue.py: {exc}", file=sys.stderr)
        return 1
    except subprocess.CalledProcessError as exc:
        print(f"issue.py: {(exc.stderr or '').strip() or exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
