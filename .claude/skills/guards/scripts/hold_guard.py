#!/usr/bin/env python3
"""The hold guard: refuse a ``git push`` to a held PR's branch and a PR created for a held issue
(#2998), as git's ``pre-push`` hook (``--git-pre-push``) or as a Claude Code PreToolUse hook on Bash (the tool
call's JSON on stdin, exit 2). The ``guards`` package's hook runs it in that mode. Stdlib only, Python 3.9+.

A hold is the ``loop:hold`` label on the PR or issue, which the gatekeeper's ``hold <n>`` verb sets (the guard imports none of it); the guard reads it with
``gh api`` on every call, so removing the label lifts it. Its rules are in the guards
skill's SKILL.md, Push guards. Anything it can't read or parse, and an offline run, is allowed (exit 0), so a bug never blocks work.
"""

from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _guard_common import (
    REMOTE,
    SHELL_DEPTH,
    TIP_CHANGERS,
    advance_checkout,
    api,
    base_ref,
    checkout_mutates_refs,
    checkout_target,
    clear_git_env,
    gated_repo,
    gh_default_repo,
    git_config_opts,
    git_subcommand,
    hook_remote,
    hook_url,
    legacy_gated_files,
    legacy_layout_refusal,
    parse_repo_spec,
    push_remote,
    push_rows,
    pushed_refs,
    remember_bases,
    repo_of,
    repo_root,
    run,
    segments,
    shell_string,
    simulated_checkout,
    strip_leading,
)

HOLD = "loop:hold"
# the words that tie a PR or a commit to the issue it builds: the closing keywords and `Implements #n` (the gatekeeper skill's SKILL.md)
CLOSES = re.compile(
    r"\b(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?|implement(?:s|ed)?)[ \t]+#(\d+)", re.IGNORECASE
)


def setter(cwd: Path, repo: str, number: int) -> str:
    """Who put the label on, from the last ``labeled`` event naming it; ``unknown`` when it can't be read."""
    events = api(cwd, f"repos/{repo}/issues/{number}/events", "-f", "per_page=100")
    for event in reversed(events if isinstance(events, list) else []):
        if event.get("event") == "labeled" and (event.get("label") or {}).get("name") == HOLD:
            return (event.get("actor") or {}).get("login") or "unknown"
    return "unknown"


def held(cwd: Path, repo: str, number: int) -> str | None:
    """The refusal line when issue or PR ``number`` carries the hold, else None."""
    node = api(cwd, f"repos/{repo}/issues/{number}")
    if not isinstance(node, dict):
        return None
    if HOLD not in {str(x.get("name")) for x in node.get("labels") or []}:
        return None
    return (
        f"hold_guard: refused, #{number} is held (`{HOLD}`, set by @{setter(cwd, repo, number)}): stop and report. "
        f"The hold is the label, not a message; it lifts only when the label is removed."
    )


def closed_issues(text: str) -> list[int]:
    return [int(n) for n in CLOSES.findall(text or "")]


def branch_held(
    cwd: Path,
    repo: str,
    branch: str,
    oid: str | None = None,
    remote: str = "origin",
    url: str | None = None,
    cfg_opts: tuple[str, ...] | list[str] = (),
) -> str:
    """The refusal line when ``branch`` of ``repo`` is held: its open PR, an issue that PR's body names, or, before
    any PR exists (the first push of a branch opens it, #2998), an issue a commit the push adds names: the commits
    since the base up to the pushed ``oid`` (``HEAD`` when not given), whichever branch is checked out."""
    owner = repo.split("/")[0]
    pulls = api(cwd, f"repos/{repo}/pulls", "-f", f"head={owner}:{branch}", "-f", "state=open")
    open_list = pulls if isinstance(pulls, list) else []
    numbers: list[int] = []
    for pull in open_list:
        numbers += [int(n) for n in [pull.get("number")] if n] + closed_issues(
            pull.get("body") or ""
        )
    if pulls == [] and (base := base_ref(cwd, remote, url, cfg_opts=cfg_opts)):
        log = run(cwd, "git", "log", "--format=%B", f"{base}..{oid or 'HEAD'}")
        numbers += closed_issues(log.stdout) if log.returncode == 0 else []
    for number in dict.fromkeys(numbers):
        if line := held(cwd, repo, number):
            return line
    return ""


def pre_push(remote_url: str, lines: list[str], remote: str = "origin") -> str:
    """The git ``pre-push`` hook's check, for an agent that has no Claude Bash hook (Codex, a plain shell): ``lines`` are
    the ``<local ref> <local sha> <remote ref> <remote sha>`` rows git feeds it; a deletion is allowed."""
    cwd = Path.cwd()
    if gated_repo(cwd) is None:
        if legacy := legacy_gated_files(cwd):
            return legacy_layout_refusal("hold_guard", legacy)
        return ""
    match = REMOTE.search(remote_url.strip())
    if not match:
        return ""
    for row in lines:
        parts = row.split()
        pushed = len(parts) == 4 and parts[2].startswith("refs/heads/") and set(parts[1]) != {"0"}
        branch = parts[2].removeprefix("refs/heads/") if pushed else ""
        if branch and (line := branch_held(cwd, match[1], branch, parts[1], remote, remote_url)):
            return line
    return ""


def git_pre_push(text: str, cwd: Path, remote: str = "origin", url: str | None = None) -> str:
    """The refusal line for git's ``pre-push`` hook (``--git-pre-push``) when a pushed branch is held, by the same
    ``branch_held`` check as the PreToolUse mode; the repo is the checkout's ``origin``. "" when allowed."""
    if gated_repo(cwd) is None:
        if legacy := legacy_gated_files(cwd):
            return legacy_layout_refusal("hold_guard", legacy)
        return ""
    repo = repo_of(
        cwd, remote, url
    )  # the repo the push goes to: its push URL, a fork's upstream, say
    if not repo:
        return ""
    for _local_ref, oid, remote_ref in pushed_refs(text, cwd):  # every ref, under pre-commit too
        if not remote_ref.startswith("refs/heads/"):
            continue  # a tag or another ref: no branch, so no PR, is held by it
        branch = remote_ref.removeprefix("refs/heads/")
        if (
            branch
            and branch != "HEAD"
            and (line := branch_held(cwd, repo, branch, oid, remote, url))
        ):
            return line
    return ""


git_call = git_subcommand


def pushing(rest: list[str]) -> tuple[bool, Path | None]:
    subcmd, args, where = git_call(rest)
    return subcmd == "push" and not any(a in ("--delete", "-d") for a in args), where


def create_body(rest: list[str], cwd: Path) -> tuple[bool, str, str | None]:
    """Whether ``rest`` creates a PR, the body it sends, and the repo it names (``--repo``, else None)."""
    if rest[:1] and Path(rest[0]).name == "gh" and rest[1:3] == ["pr", "create"]:
        body, repo, i = "", None, 3
        while i < len(rest):
            word = rest[i]
            flag, eq, value = word.partition("=")
            if flag in ("--body", "-b", "--body-file", "-F", "--repo", "-R") and not eq:
                value = rest[i + 1] if i + 1 < len(rest) else ""
                i += 1
            if flag in ("--body", "-b"):
                body += value + "\n"
            elif flag in ("--body-file", "-F") and value:
                try:
                    body += (cwd / value).read_text(errors="replace") + "\n"
                except OSError:
                    pass
            elif flag in ("--repo", "-R"):
                repo = value
            i += 1
        return True, body, repo
    if (
        rest[:1]
        and Path(rest[0]).name == "curl"
        and any(re.search(r"/repos/([^/\s]+/[^/\s]+)/pulls/?$", w) for w in rest)
    ):
        url = next(w for w in rest if re.search(r"/repos/[^/\s]+/[^/\s]+/pulls/?$", w))
        repo = re.search(r"/repos/([^/\s]+/[^/\s]+)/pulls", url)[1]  # type: ignore[index]
        body = ""
        for j, w in enumerate(rest):
            if w in ("-d", "--data", "--data-raw", "--data-binary") and j + 1 < len(rest):
                data = rest[j + 1]
                try:
                    body += str(json.loads(data).get("body") or "") + "\n"
                except (ValueError, AttributeError):
                    body += data + "\n"
        return True, body, repo
    return False, "", None


def _resolve_dir(here: Path, where: Path | None) -> Path:
    raw = (where if where.is_absolute() else here / where) if where else here
    return Path(os.path.normpath(raw))


def _checkout_key(path: Path) -> Path:
    root = repo_root(path)
    return Path(os.path.normpath(root)) if root is not None else path


def judge(
    command: str,
    cwd: Path,
    depth: int = 0,
    moved: dict[Path, tuple[str | None, str]] | None = None,
    ran: set[str] | None = None,
    exported_gh_repo: str | None = None,
) -> str:
    """The refusal line when ``command`` pushes a held branch or creates a PR for a held issue, else "". A
    ``checkout``/``switch`` earlier in the command moves the ``HEAD`` a later push sends (``moved``, by checkout)."""
    here: Path | None = cwd
    moved = {} if moved is None else moved
    ran = set() if ran is None else ran  # the git subcommands run so far, in nested shells too
    for words in segments(command):
        rest, _, here = strip_leading(words, here)
        if here is None or not rest:
            continue
        if rest[0] == "export":
            for w in rest[1:]:
                if w.startswith("GH_REPO="):
                    exported_gh_repo = w.partition("=")[2]
            continue
        inline_gh_repo = exported_gh_repo
        for w in words[: len(words) - len(rest)]:
            if w.startswith("GH_REPO="):
                inline_gh_repo = w.partition("=")[2]
        if (inner := shell_string(rest)) is not None:
            if depth < SHELL_DEPTH and (
                line := judge(inner, here, depth + 1, moved, ran, inline_gh_repo)
            ):
                return line
            continue
        subcmd, args, where = git_call(rest)
        ran.add(subcmd or "")
        if subcmd in ("checkout", "switch") and (target := checkout_target(subcmd, args)):
            spot = _resolve_dir(here, where)
            key = _checkout_key(spot)
            resolved = advance_checkout(spot, moved.get(key), target)
            if any(a in ("-d", "--detach") for a in args) and target[1] is None:
                resolved = (None, resolved[1])
            moved[key] = resolved
            if checkout_mutates_refs(target, resolved):
                ran.add("commit")
            continue
        push, where = pushing(rest)
        run_in = _resolve_dir(here, where)
        creates, body, named = (False, "", None) if push else create_body(rest, run_in)
        if not push and not creates:
            continue
        if gated_repo(run_in) is None:
            if legacy := legacy_gated_files(run_in):
                return legacy_layout_refusal("hold_guard", legacy)
            continue
        if push:
            cfg_opts = git_config_opts(rest)
            checkout = moved.get(_checkout_key(run_in))
            remote = push_remote(
                args,
                run_in,
                (checkout or simulated_checkout(run_in, None))[0],
                cfg_opts=cfg_opts,
            )
            repo = repo_of(run_in, remote, cfg_opts=cfg_opts)
            rows = (
                push_rows(args, run_in, checkout, fresh=not ran & TIP_CHANGERS, cfg_opts=cfg_opts)
                if repo
                else []
            )
            for _local, oid, ref in rows:
                branch = ref.removeprefix("refs/heads/") if ref.startswith("refs/heads/") else ""
                if branch and (
                    line := branch_held(run_in, repo, branch, oid, remote, cfg_opts=cfg_opts)
                ):
                    return line
            continue
        if creates and (
            repo := parse_repo_spec(named)
            or parse_repo_spec(inline_gh_repo)
            or parse_repo_spec(os.environ.get("GH_REPO"))
            or gh_default_repo(run_in)
        ):
            for number in closed_issues(body):
                if line := held(run_in, repo, number):
                    return line
    return ""


def verdict(payload: dict) -> tuple[int, str]:
    if payload.get("tool_name") not in (None, "Bash"):
        return 0, ""
    command = (payload.get("tool_input") or {}).get("command")
    if not isinstance(command, str) or not re.search(r"push|pr create|pulls", command):
        return 0, ""
    line = judge(command, Path(payload.get("cwd") or os.getcwd()))
    return (2, line) if line else (0, "")


def main() -> int:
    remember_bases()
    if "--git-pre-push" in sys.argv[1:]:
        try:
            clear_git_env()
            line = git_pre_push(
                sys.stdin.read(), Path.cwd(), hook_remote(sys.argv[1:]), hook_url(sys.argv[1:])
            )
        except Exception:  # noqa: BLE001  (a parse or network bug must never block a push)
            return 0
        if line:
            print(line, file=sys.stderr)
        return 1 if line else 0
    if sys.argv[1:2] == [
        "--pre-push"
    ]:  # git's hook: `hold_guard.py --pre-push <remote> <url>`, the refs on stdin
        try:
            line = pre_push(
                sys.argv[3] if len(sys.argv) > 3 else "",
                sys.stdin.read().splitlines(),
                sys.argv[2] if len(sys.argv) > 2 else "origin",
            )
        except Exception:  # noqa: BLE001  (a parse or network bug must never block a push)
            return 0
        if line:
            print(line, file=sys.stderr)
        return 1 if line else 0
    try:
        payload = json.load(sys.stdin)
        code, line = verdict(payload) if isinstance(payload, dict) else (0, "")
    except Exception:  # noqa: BLE001  (a parse or network bug must never block a command)
        return 0
    if line:
        print(line, file=sys.stderr)
    return code


if __name__ == "__main__":
    sys.exit(main())
