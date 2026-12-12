#!/usr/bin/env python3
"""A Claude Code PreToolUse hook on Bash: refuse a ``git push`` of a merge of the base into a PR
branch that merges cleanly (#2602), including when the merge and push are chained in one Bash
command (such as ``git merge origin/main && git push`` or inside a worktree created in the same
command, #3615).

engineering-loop's lead.md says a lead merges ``origin/main`` into its PR only when ``land`` reports a
conflict, since the merge changes the head, voids the verifier's verdict on it and costs another pass,
and ``land`` merges each head onto main itself. A lead read that and did it anyway, so this is the check
in code. It reads the tool call's JSON on stdin and refuses (exit 2, the reason on stderr, as Claude
Code's PreToolUse contract takes it) a ``git push`` run inside a gated repo (one with
``.gatekeeper.yml`` at its root) when either:

- the checked-out HEAD is a merge of two parents, the second reachable from the base
  (``base_ref``: origin's default branch) and the first not, and the first parent merges cleanly
  with the second (``git merge-tree --write-tree``, exit 0); or
- an earlier segment in the same command merges the base into a non-base branch of the same
  checkout or a worktree created in that command, and that merge is clean.

The one bypass, for the case where ``land`` would fail on the merged tree (by a text conflict or
by a failing check needing a fix on top of the merge): prefix the push with
``LOOP_MERGE_MAIN=<reason>`` (naming which). A merge that resolved a text conflict, a merge commit
whose tree carries edits beyond the mechanical merge (a semantic-conflict fix), and a push that is
no merge of the base, pass. Anything it can't read or parse is allowed (exit 0), so a bug here never
blocks work.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from heavy_run_guard import (
    SHELL_DEPTH,
    gated_repo,
    repo_root,
    segments,
    shell_string,
    strip_leading,
)

BYPASS = "LOOP_MERGE_MAIN"
REFUSAL = (
    "push_merge_guard: refused, HEAD merges the base into this PR branch, and the PR merges cleanly "
    "into it. `land` merges the head onto main itself, and a merge of main changes the head, which "
    "voids the verifier's verdict and costs another pass (lead.md, step 8). Push without the merge "
    "(reset to the commit before it). If `land` would fail on the merged tree — either by a text "
    "conflict (`Conflicts in the landing batch`) or by a failing check needing a fix on top of the "
    f"merge — prefix the push with `{BYPASS}=<why>` (naming which) to bypass this check."
)
CHAINED_REFUSAL = (
    "push_merge_guard: refused, this command merges the base into a PR branch that merges cleanly "
    "into it and pushes. `land` merges the head onto main itself, and a merge of main changes the "
    "head, which voids the verifier's verdict and costs another pass (lead.md, step 8). Drop the "
    "merge from the command and push the PR branch as is. If `land` would fail on the merged tree — "
    "either by a text conflict (`Conflicts in the landing batch`) or by a failing check needing a "
    f"fix on top of the merge — prefix the push with `{BYPASS}=<why>` (naming which) to bypass this check."
)

# Options that take the following word as their value
_MERGE_VALUED = {
    "-m",
    "-F",
    "-s",
    "-X",
    "--strategy",
    "--strategy-option",
    "--cleanup",
    "--into-name",
    "--file",
    "--message",
}
_FETCH_VALUED = {
    "--depth",
    "--shallow-since",
    "--shallow-exclude",
    "--negotiation-tip",
    "--upload-pack",
    "-o",
    "--server-option",
    "-j",
    "--jobs",
    "--refmap",
}
_PULL_VALUED = _MERGE_VALUED | _FETCH_VALUED


def git(cwd: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", str(cwd), *args], capture_output=True, text=True, timeout=8, check=False
    )


# seconds origin may take to say its default branch, inside the hook's 10 s budget
ASK_ORIGIN = 4


def base_ref(cwd: Path) -> str | None:
    """``origin/<default branch>``: the branch origin says its HEAD is now (``git ls-remote --symref``), else, when
    origin can't be reached or names none, ``origin/HEAD`` as the clone recorded it, else ``origin/main``; None when
    no such ref answers. Origin first, since ``git fetch`` never moves the recorded one, so a clone made while the
    default was another branch would judge against that branch (#3197). hold_guard reads its base here too."""
    try:
        said = subprocess.run(
            ["git", "-C", str(cwd), "ls-remote", "--symref", "origin", "HEAD"],
            capture_output=True,
            text=True,
            timeout=ASK_ORIGIN,
            check=False,
            env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
        )
        asked = re.search(r"^ref: refs/heads/(\S+)\tHEAD$", said.stdout, re.MULTILINE)
    except (OSError, subprocess.TimeoutExpired):
        asked = None
    if asked and said.returncode == 0:
        return f"origin/{asked[1]}"
    head = git(cwd, "symbolic-ref", "--short", "refs/remotes/origin/HEAD")
    if head.returncode == 0 and head.stdout.strip():
        return head.stdout.strip()
    return (
        "origin/main"
        if git(cwd, "rev-parse", "--verify", "-q", "origin/main").returncode == 0
        else None
    )


def _is_ancestor(cwd: Path, ancestor: str, descendant: str) -> bool:
    return git(cwd, "merge-base", "--is-ancestor", ancestor, descendant).returncode == 0


def clean_base_merge(cwd: Path, rev: str = "HEAD") -> bool:
    """Whether ``rev`` (HEAD by default) is a bare clean merge of the base into the branch (no text conflict
    and no semantic-conflict edits beyond the mechanical merge tree)."""
    parents = git(cwd, "rev-list", "--parents", "-n", "1", rev).stdout.split()[1:]
    if len(parents) != 2 or (base := base_ref(cwd)) is None:
        return False
    first, second = parents
    if not _is_ancestor(cwd, second, base) or _is_ancestor(cwd, first, base):
        return False
    merged = git(cwd, "merge-tree", "--write-tree", first, second)
    if merged.returncode != 0 or not merged.stdout.split():
        return False
    head_tree = git(cwd, "rev-parse", f"{rev}^{{tree}}")
    if head_tree.returncode != 0 or not head_tree.stdout.strip():
        return False
    return head_tree.stdout.strip() == merged.stdout.split()[0]


def _git_subcommand(rest: list[str]) -> tuple[str | None, list[str], Path | None]:
    """``(subcommand, args, -C dir)`` when ``rest`` runs ``git``, else ``(None, [], None)``."""
    if not rest or Path(rest[0]).name != "git":
        return None, [], None
    i, where = 1, None
    while i < len(rest) and rest[i].startswith("-"):
        if rest[i] == "-C" and i + 1 < len(rest):
            where = Path(rest[i + 1])
            i += 2
        else:
            i += 2 if rest[i] in ("-c", "--git-dir", "--work-tree") else 1
    if i >= len(rest):
        return None, [], where
    return rest[i], rest[i + 1 :], where


def _positional(args: list[str], valued: set[str], *, stop_at_dashdash: bool = False) -> list[str]:
    """Positional arguments in ``args``, skipping flags and the values of options in ``valued``."""
    out: list[str] = []
    i = 0
    while i < len(args):
        arg = args[i]
        if arg == "--":
            if not stop_at_dashdash:
                out.extend(args[i + 1 :])
            break
        if arg in valued:
            i += 2
            continue
        if arg.startswith("-"):
            i += 1
            continue
        out.append(arg)
        i += 1
    return out


def _resolve_dir(here: Path, where: Path | None) -> Path:
    raw = (where if where.is_absolute() else here / where) if where else here
    return Path(os.path.normpath(raw))


def _worktree_add(args: list[str], run_in: Path, repo_dir: Path) -> tuple[Path, str] | None:
    """``(worktree_path, start_ref)`` for ``git worktree add``, else None."""
    if not args or args[0] != "add":
        return None
    valued = {"-b", "-B", "--orphan", "--reason"}
    creates_branch = any(a in ("-b", "-B") for a in args[1:])
    pos = _positional(args[1:], valued)
    if not pos:
        return None
    wt_path = _resolve_dir(run_in, Path(pos[0]))
    if len(pos) >= 2:
        start_ref = pos[1]
    elif not creates_branch:
        # `git worktree add <path>` with no branch/commit checks out a branch matching the basename if it exists
        candidate = wt_path.name
        exists = (
            git(repo_dir, "rev-parse", "--verify", "-q", f"refs/heads/{candidate}").returncode == 0
        )
        start_ref = candidate if exists else "HEAD"
    else:
        start_ref = "HEAD"
    return wt_path, start_ref


def _checkout_target(subcmd: str, args: list[str]) -> str | None:
    """The branch or commit ``git checkout`` / ``git switch`` moves HEAD to, or None."""
    valued = (
        {"-b", "-B", "--orphan", "--conflict"}
        if subcmd == "checkout"
        else {"-c", "-C", "--orphan", "--conflict"}
    )
    pos = _positional(args, valued, stop_at_dashdash=True)
    if not pos or pos[0] == "-":
        return None
    return pos[0]


def _base_names(base: str) -> set[str]:
    short = base.removeprefix("origin/")
    return {base, short, f"refs/remotes/{base}", f"refs/heads/{short}"}


def _rev_commit(cwd: Path, ref: str, *, dwim_origin: bool = False) -> str | None:
    candidates = [ref]
    if dwim_origin and "/" not in ref and ref != "HEAD":
        candidates.append(f"origin/{ref}")
    for candidate in candidates:
        res = git(cwd, "rev-parse", "--verify", "-q", f"{candidate}^{{commit}}")
        if res.returncode == 0 and res.stdout.strip():
            return res.stdout.strip()
    return None


def _would_cleanly_merge_base(
    repo_dir: Path,
    base: str,
    branch_head: str,
    target: str,
    *,
    fetch_kind: str | None,
) -> bool:
    """Whether merging ``target`` into ``branch_head`` in ``repo_dir`` would create a clean merge of ``base``.

    ``fetch_kind`` is ``"base"`` when an earlier ``git fetch`` in this command fetched the base branch,
    ``"other"`` when an earlier fetch fetched something else, or ``None`` when no fetch ran in this command.
    """
    base_names = _base_names(base)
    if branch_head in base_names:
        return False
    if branch_head == "HEAD":
        cur = git(repo_dir, "symbolic-ref", "--short", "HEAD")
        if cur.returncode == 0 and cur.stdout.strip() in base_names:
            return False
    if target == "FETCH_HEAD":
        if fetch_kind == "other":
            return False
        merge_ref = base if fetch_kind == "base" else "FETCH_HEAD"
        named_base = fetch_kind == "base"
    else:
        merge_ref = target
        named_base = target in base_names

    head_sha = _rev_commit(repo_dir, branch_head, dwim_origin=True)
    target_sha = _rev_commit(repo_dir, merge_ref)
    if head_sha is None or target_sha is None:
        return False
    if not named_base and not _is_ancestor(repo_dir, target_sha, base):
        return False
    if _is_ancestor(repo_dir, head_sha, base) or _is_ancestor(repo_dir, target_sha, head_sha):
        return False
    return git(repo_dir, "merge-tree", "--write-tree", head_sha, target_sha).returncode == 0


def _merge_targets(args: list[str]) -> list[str] | None:
    """Targets of ``git merge``, or None when flags rule out creating a merge commit."""
    if any(a in ("--abort", "--continue", "--quit", "--ff-only") for a in args):
        return None
    return _positional(args, _MERGE_VALUED)


def _pull_base_target(args: list[str], base: str) -> str | None:
    """The base ref when ``git pull`` explicitly merges ``base`` (not ``--rebase`` / ``--ff-only``), else None."""
    for a in args:
        if a in ("--rebase", "-r", "--ff-only"):
            return None
        if a.startswith("--rebase=") and a.split("=", 1)[1].lower() != "false":
            return None
    pos = _positional(args, _PULL_VALUED)
    if len(pos) < 2:
        return None
    names = _base_names(base)
    return base if any(r.split(":", 1)[0].lstrip("+") in names for r in pos[1:]) else None


def _fetch_kind(repo_dir: Path, args: list[str], base: str, branch_head: str) -> str:
    """``"base"`` when ``git fetch`` fetches ``base``, else ``"other"``."""
    pos = _positional(args, _FETCH_VALUED)
    if len(pos) >= 2:
        names = _base_names(base)
        return "base" if any(r.split(":", 1)[0].lstrip("+") in names for r in pos[1:]) else "other"
    # No explicit refspec: FETCH_HEAD holds the current branch's upstream, if any
    ref = f"{branch_head}@{{u}}" if branch_head != "HEAD" else "@{u}"
    upstream = git(repo_dir, "rev-parse", "--abbrev-ref", ref)
    if upstream.returncode == 0 and upstream.stdout.strip() in _base_names(base):
        return "base"
    return "other"


class _State:
    """Per-command state carried across chained segments and nested shells."""

    def __init__(self) -> None:
        self.worktrees: dict[Path, tuple[Path, str]] = {}
        self.checked_out: dict[Path, str] = {}
        self.fetched: dict[Path, str] = {}
        self.pending_base_merge: set[Path] = set()
        self.exported_bypass: bool = False

    def checkout_key(self, run_in: Path) -> tuple[Path, Path, str]:
        """``(state_key, git_repo_dir, default_head)`` for ``run_in`` (normalising subdirectories to their root)."""
        for wt_path, (parent_repo, start_ref) in self.worktrees.items():
            if run_in == wt_path or wt_path in run_in.parents:
                return wt_path, parent_repo, start_ref
        root = repo_root(run_in)
        key = Path(os.path.normpath(root)) if root is not None else run_in
        return key, key, "HEAD"


def judge(command: str, cwd: Path, depth: int = 0, state: _State | None = None) -> str | None:
    """Refusal message when ``command`` pushes a clean base merge (existing or chained), else None."""
    here: Path | None = cwd
    st = state if state is not None else _State()

    for words in segments(command):
        rest, _, here = strip_leading(words, here)
        if here is None or not rest:
            continue
        if (inner := shell_string(rest)) is not None:
            if depth < SHELL_DEPTH:
                saved_bypass = st.exported_bypass
                reason = judge(inner, here, depth + 1, st)
                st.exported_bypass = saved_bypass
                if reason:
                    return reason
            continue
        if rest[0] == "export" and any(re.fullmatch(rf"{BYPASS}=.*\S.*", w) for w in rest[1:]):
            st.exported_bypass = True
            continue
        bypass = st.exported_bypass or any(
            re.fullmatch(rf"{BYPASS}=.*\S.*", w) for w in words[: len(words) - len(rest)]
        )
        subcmd, args, where = _git_subcommand(rest)
        if subcmd is None:
            continue
        run_in = _resolve_dir(here, where)
        key, repo_dir, default_head = st.checkout_key(run_in)
        branch_head = st.checked_out.get(key, default_head)

        if subcmd == "worktree":
            if added := _worktree_add(args, run_in, repo_dir):
                wt_path, start_ref = added
                st.worktrees[wt_path] = (repo_dir, start_ref)
        elif subcmd in ("checkout", "switch"):
            if target := _checkout_target(subcmd, args):
                st.checked_out[key] = target
                st.pending_base_merge.discard(key)
        elif subcmd == "reset":
            st.pending_base_merge.discard(key)
        elif subcmd == "fetch":
            if gated_repo(repo_dir) is not None and (base := base_ref(repo_dir)) is not None:
                st.fetched[key] = _fetch_kind(repo_dir, args, base, branch_head)
        elif subcmd == "merge":
            if "--abort" in args:
                st.pending_base_merge.discard(key)
                continue
            if bypass or (targets := _merge_targets(args)) is None:
                continue
            if (
                gated_repo(repo_dir) is not None
                and (base := base_ref(repo_dir)) is not None
                and any(
                    _would_cleanly_merge_base(
                        repo_dir,
                        base,
                        branch_head,
                        t,
                        fetch_kind=st.fetched.get(key),
                    )
                    for t in targets
                )
            ):
                st.pending_base_merge.add(key)
        elif subcmd == "pull":
            if bypass:
                continue
            if (
                gated_repo(repo_dir) is not None
                and (base := base_ref(repo_dir)) is not None
                and (target := _pull_base_target(args, base))
                and _would_cleanly_merge_base(
                    repo_dir,
                    base,
                    branch_head,
                    target,
                    fetch_kind="base",
                )
            ):
                st.pending_base_merge.add(key)
        elif subcmd == "push":
            if bypass or any(a in ("--delete", "-d") for a in args):
                continue
            if key in st.pending_base_merge:
                return CHAINED_REFUSAL
            if gated_repo(run_in) is not None and clean_base_merge(run_in):
                return REFUSAL
    return None


def verdict(payload: dict) -> tuple[int, str]:
    if payload.get("tool_name") not in (None, "Bash"):
        return 0, ""
    command = (payload.get("tool_input") or {}).get("command")
    if not isinstance(command, str) or "push" not in command:
        return 0, ""
    cwd = Path(payload.get("cwd") or os.getcwd())
    reason = judge(command, cwd)
    return (2, reason) if reason else (0, "")


ZERO_OID = "0" * 40


def pushed_refs(text: str, cwd: Path | None = None) -> list[tuple[str, str, str]]:
    """``(local ref, local oid, remote ref)`` for each row git's ``pre-push`` hook feeds on stdin
    (``<local ref> <local oid> <remote ref> <remote oid>``), skipping deletions (an all-zero local oid) and
    anything malformed. Run through the ``pre-commit`` framework, which eats that stdin and exports
    ``PRE_COMMIT_LOCAL_BRANCH``, ``PRE_COMMIT_REMOTE_BRANCH`` and (not on a new-branch push)
    ``PRE_COMMIT_TO_REF`` instead, the one pushed ref comes from those (#3880)."""
    rows = []
    for line in text.splitlines():
        parts = line.split()
        if len(parts) == 4 and set(parts[1]) != {"0"}:
            rows.append((parts[0], parts[1], parts[2]))
    if rows or not os.environ.get("PRE_COMMIT"):
        return rows
    local_ref = os.environ.get("PRE_COMMIT_LOCAL_BRANCH", "").strip()
    remote_ref = os.environ.get("PRE_COMMIT_REMOTE_BRANCH", "").strip()
    oid = os.environ.get("PRE_COMMIT_TO_REF", "").strip()
    if not local_ref:
        return []
    if not oid and cwd is not None:
        oid = git(cwd, "rev-parse", "--verify", "-q", f"{local_ref}^{{commit}}").stdout.strip()
    if not oid or set(oid) == {"0"}:
        return []
    return [(local_ref, oid, remote_ref or local_ref)]


def clear_git_env() -> None:
    """Drop the repository-local variables git exports to a hook (``GIT_DIR``, ``GIT_INDEX_FILE``, ...), so
    a linked worktree's hook run neither corrupts nor misreads the main checkout."""
    try:
        out = subprocess.run(
            ["git", "rev-parse", "--local-env-vars"],
            capture_output=True,
            text=True,
            timeout=8,
            check=False,
        )
        names = out.stdout.split() if out.returncode == 0 else []
    except (OSError, subprocess.TimeoutExpired):
        names = []
    for name in names or ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_PREFIX"):
        os.environ.pop(name, None)


def git_pre_push(text: str, cwd: Path) -> str:
    """Refusal message for git's ``pre-push`` hook (``--git-pre-push``) when a pushed branch tip is a clean merge of
    the base, by the same check as the PreToolUse mode; "" when allowed."""
    if os.environ.get(BYPASS, "").strip() or gated_repo(cwd) is None:
        return ""
    for _local_ref, oid, remote_ref in pushed_refs(text, cwd):
        if remote_ref.startswith("refs/heads/") and clean_base_merge(cwd, oid):
            return REFUSAL
    return ""


def main() -> int:
    if "--git-pre-push" in sys.argv[1:]:
        try:
            clear_git_env()
            line = git_pre_push(sys.stdin.read(), Path.cwd())
        except Exception:  # noqa: BLE001  (a bug or an unreadable input must never block a push)
            return 0
        if line:
            print(line, file=sys.stderr)
        return 1 if line else 0
    try:
        payload = json.load(sys.stdin)
        code, line = verdict(payload) if isinstance(payload, dict) else (0, "")
    except Exception:  # noqa: BLE001  (a parse bug must never block a command)
        return 0
    if line:
        print(line, file=sys.stderr)
    return code


if __name__ == "__main__":
    sys.exit(main())
