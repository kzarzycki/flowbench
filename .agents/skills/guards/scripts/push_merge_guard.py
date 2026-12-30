#!/usr/bin/env python3
"""The push guard: refuse a ``git push`` of a clean merge of the base into a PR branch (#2602), as
git's ``pre-push`` hook (``--git-pre-push``) or as a Claude Code PreToolUse hook on Bash (the tool call's JSON on
stdin, exit 2), where it also follows a merge and push chained in one command (#3615). the ``guards`` package's hook
runs it in that mode. Stdlib only, Python 3.9+.

Its rules, the ``LOOP_MERGE_MAIN=<reason>`` bypass and the scope (a gated repo, the developer's loop opt-out, a
branch ``.agents/guards.yml``'s ``ignore_branches`` doesn't name, with an open PR into the base) are in the guards skill's SKILL.md, Push guards. Anything it can't read
or parse is allowed (exit 0), so a bug here never blocks work.
"""

from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _guard_common import (
    SHELL_DEPTH,
    TIP_CHANGERS,
    advance_checkout,
    base_ref,
    branch_ignored,
    checkout_mutates_refs,
    checkout_target,
    clear_git_env,
    full_ref,
    gated_repo,
    git,
    git_config_opts,
    git_subcommand,
    guard_off,
    hook_remote,
    hook_url,
    legacy_gated_files,
    legacy_layout_refusal,
    norm_head,
    open_pulls,
    positional,
    push_remote,
    push_rows,
    pushed_refs,
    remember_bases,
    repo_of,
    repo_root,
    segments,
    shell_string,
    simulated_checkout,
    strip_leading,
    with_retired_notice,
)

BYPASS = "LOOP_MERGE_MAIN"
SWITCH = "push_merge"  # this guard's own key in .agents/guards.yml (#4595)
REFUSAL = (
    "push_merge_guard: refused, HEAD merges the base into this PR branch, and the PR merges cleanly "
    "into it. `land` merges the head onto main itself, and a merge of main changes the head, which "
    "voids the verifier's verdict and costs another pass (the guards skill's SKILL.md, Push guards). Push without the merge "
    "(reset to the commit before it). If `land` would fail on the merged tree — either by a text "
    "conflict (`Conflicts in the landing batch`) or by a failing check needing a fix on top of the "
    f"merge — prefix the push with `{BYPASS}=<why>` (naming which) to bypass this check."
)
CHAINED_REFUSAL = (
    "push_merge_guard: refused, this command merges the base into a PR branch that merges cleanly "
    "into it and pushes. `land` merges the head onto main itself, and a merge of main changes the "
    "head, which voids the verifier's verdict and costs another pass (the guards skill's SKILL.md, Push guards). Drop the "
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


def _is_ancestor(cwd: Path, ancestor: str, descendant: str) -> bool:
    return git(cwd, "merge-base", "--is-ancestor", ancestor, descendant).returncode == 0


def clean_base_merge(
    cwd: Path,
    rev: str = "HEAD",
    remote: str = "origin",
    url: str | None = None,
    cfg_opts: tuple[str, ...] | list[str] = (),
) -> bool:
    """Whether ``rev`` (HEAD by default) is a bare clean merge of the base (the default branch of ``remote``, the one
    the push goes to) into the branch (no text conflict and no semantic-conflict edits beyond the mechanical merge
    tree)."""
    parents = git(cwd, "rev-list", "--parents", "-n", "1", rev).stdout.split()[1:]
    if len(parents) != 2 or (base := base_ref(cwd, remote, url, cfg_opts=cfg_opts)) is None:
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


_git_subcommand = git_subcommand


def _resolve_dir(here: Path, where: Path | None) -> Path:
    raw = (where if where.is_absolute() else here / where) if where else here
    return Path(os.path.normpath(raw))


def _worktree_add(
    args: list[str], run_in: Path, repo_dir: Path
) -> tuple[Path, str | None, str] | None:
    """``(worktree_path, branch, start_ref)`` for ``git worktree add``, else None."""
    if not args or args[0] != "add":
        return None
    valued = {"-b", "-B", "--orphan", "--reason"}
    created_branch: str | None = None
    detach = False
    i = 1
    while i < len(args):
        a = args[i]
        if a == "--":
            break
        if a in ("-d", "--detach"):
            detach = True
        elif a in ("-b", "-B", "--orphan") and i + 1 < len(args):
            created_branch = args[i + 1]
            i += 1
        elif a.startswith("--orphan="):
            created_branch = a.split("=", 1)[1]
        i += 1
    pos = positional(args[1:], valued)
    if not pos:
        return None
    wt_path = _resolve_dir(run_in, Path(pos[0]))
    if len(pos) >= 2:
        start_ref = pos[1]
        if created_branch is not None:
            branch: str | None = created_branch
        elif detach:
            branch = None
        elif (
            git(repo_dir, "rev-parse", "--verify", "-q", f"refs/heads/{start_ref}").returncode == 0
        ):
            branch = start_ref
        else:
            branch = None
    elif created_branch is not None:
        start_ref = "HEAD"
        branch = created_branch
    elif detach:
        start_ref = "HEAD"
        branch = None
    else:
        # `git worktree add <path>` with no branch/commit checks out or creates a branch matching the basename
        candidate = wt_path.name
        exists = (
            git(repo_dir, "rev-parse", "--verify", "-q", f"refs/heads/{candidate}").returncode == 0
        )
        start_ref = candidate if exists else "HEAD"
        branch = candidate
    return wt_path, branch, start_ref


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
    return positional(args, _MERGE_VALUED)


def _pull_base_target(args: list[str], base: str) -> str | None:
    """The base ref when ``git pull`` explicitly merges ``base`` (not ``--rebase`` / ``--ff-only``), else None."""
    for a in args:
        if a in ("--rebase", "-r", "--ff-only"):
            return None
        if a.startswith("--rebase=") and a.split("=", 1)[1].lower() != "false":
            return None
    pos = positional(args, _PULL_VALUED)
    if len(pos) < 2:
        return None
    names = _base_names(base)
    return base if any(r.split(":", 1)[0].lstrip("+") in names for r in pos[1:]) else None


def _fetch_kind(repo_dir: Path, args: list[str], base: str, branch_head: str) -> str:
    """``"base"`` when ``git fetch`` fetches ``base``, else ``"other"``."""
    pos = positional(args, _FETCH_VALUED)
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
        self.worktrees: dict[Path, tuple[Path, str | None, str]] = {}
        self.checked_out: dict[Path, tuple[str | None, str]] = {}
        self.fetched: dict[Path, str] = {}
        # the local refs that receive a pending clean merge of the base, by checkout: a later push judges only the
        # rows those refs send as the merge, and every other row by its own tip
        self.pending_base_merge: dict[Path, set[str]] = {}
        self.exported_bypass: bool = False
        # a step that moved a branch tip ran earlier in the command (TIP_CHANGERS): the refs are no longer probed
        self.tip_changed: bool = False

    def checkout_key(self, run_in: Path) -> tuple[Path, Path, str]:
        """``(state_key, git_repo_dir, default_head)`` for ``run_in`` (normalising subdirectories to their root)."""
        for wt_path, (parent_repo, _branch, start_ref) in self.worktrees.items():
            if run_in == wt_path or wt_path in run_in.parents:
                return wt_path, parent_repo, start_ref
        root = repo_root(run_in)
        key = Path(os.path.normpath(root)) if root is not None else run_in
        return key, key, "HEAD"


def unscoped(
    cwd: Path,
    branch: str | None,
    remote: str = "origin",
    url: str | None = None,
    cfg_opts: tuple[str, ...] | list[str] = (),
) -> bool:
    """Whether a push of ``branch`` from ``cwd`` is outside the guard's scope: the developer turned this guard off
    (``push_merge: off`` in ``.agents/guards.yml``, ``guard_off``, #4595), ``ignore_branches`` in ``.agents/guards.yml`` names ``branch``
    (branch_ignored, #4240; asked before the forge, so an ignored branch is never looked up), or the forge answers that ``branch`` has no open PR into the base, every
    PR it lists having a readable base other than the base. A branch it can't name, a repo off GitHub, a ``gh`` that
    is missing, offline or refused, and a reply it can't read keep the guard on, as it was before the scope (#4238):
    the merge check itself needs no network. Asked only once a push would be refused, so an allowed push never waits
    on the forge. The repo and base are those of ``remote``, the one the push goes to (a fork's upstream, say)."""
    if guard_off(cwd, SWITCH) or (branch and branch_ignored(cwd, branch)):
        return True
    repo = repo_of(cwd, remote, url, cfg_opts=cfg_opts) if branch else None
    base = base_ref(cwd, remote, url, cfg_opts=cfg_opts) if repo else None
    if not repo or not base or not branch:
        return False
    pulls = open_pulls(cwd, repo, branch)
    if not isinstance(pulls, list):
        return False
    target = base.split("/", 1)[1]
    return all(_other_base(pull, target) for pull in pulls)


def _other_base(pull: object, target: str) -> bool:
    """Whether the listed PR ``pull`` readably targets a base other than ``target``; a malformed entry does not."""
    base = pull.get("base") if isinstance(pull, dict) else None
    ref = base.get("ref") if isinstance(base, dict) else None
    return isinstance(ref, str) and bool(ref) and ref != target


def refused_row(
    cwd: Path,
    oid: str,
    remote_ref: str,
    remote: str = "origin",
    url: str | None = None,
    cfg_opts: tuple[str, ...] | list[str] = (),
) -> bool:
    """Whether a push of ``oid`` to ``remote_ref`` on ``remote`` is a clean base merge in scope: a branch's (or an
    unnameable destination's, "") tip that merges the base cleanly, whose branch is not out of scope (``unscoped``)."""
    if remote_ref and not remote_ref.startswith("refs/heads/"):
        return False
    return clean_base_merge(cwd, oid, remote, url, cfg_opts=cfg_opts) and not unscoped(
        cwd, remote_ref.removeprefix("refs/heads/") or None, remote, url, cfg_opts=cfg_opts
    )


def merged_row_in_scope(
    cwd: Path,
    remote_ref: str,
    remote: str,
    cfg_opts: tuple[str, ...] | list[str] = (),
) -> bool:
    """Whether a row that sends a pending clean base merge (a merge earlier in the same command) to ``remote_ref`` on
    ``remote`` is in scope: a branch, or an unnameable destination (""), that ``unscoped`` does not exempt."""
    if remote_ref and not remote_ref.startswith("refs/heads/"):
        return False
    return not unscoped(
        cwd, remote_ref.removeprefix("refs/heads/") or None, remote, cfg_opts=cfg_opts
    )


def _checkout(st: _State, key: Path, repo_dir: Path) -> tuple[str | None, str] | None:
    """``(branch, rev)`` of ``HEAD`` where a push in this command runs, when an earlier step moved it: the branch or
    commit a ``checkout``/``switch`` moved to, or a branch it created at its start point (``advance_checkout``); for
    a worktree the same command made, the branch it checks out (or None when detached) and its start ref. None
    when nothing in the command moved it, so git itself can be asked what the push sends."""
    if key in st.checked_out:
        return st.checked_out[key]
    if key in st.worktrees:
        _, branch, start_ref = st.worktrees[key]
        return branch, start_ref
    return None


def _merged_ref(st: _State, key: Path, repo_dir: Path) -> str:
    """The local ref a merge in this command lands on: the branch ``HEAD`` is there, or ``HEAD`` when it has none."""
    branch = (_checkout(st, key, repo_dir) or simulated_checkout(repo_dir, None))[0]
    return f"refs/heads/{branch}" if branch else "HEAD"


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
        move = st.checked_out.get(key)
        branch_head = move[1] if move else default_head

        if subcmd in TIP_CHANGERS:
            st.tip_changed = True
        if subcmd == "worktree":
            if added := _worktree_add(args, run_in, repo_dir):
                wt_path, branch, start_ref = added
                st.worktrees[wt_path] = (repo_dir, branch, start_ref)
        elif subcmd in ("checkout", "switch"):
            if target := checkout_target(subcmd, args):
                prev_ref = _merged_ref(st, key, repo_dir)
                new_checkout = advance_checkout(repo_dir, st.checked_out.get(key), target)
                detach = any(a in ("-d", "--detach") for a in args)
                if detach and target[1] is None:
                    new_checkout = (None, new_checkout[1])
                st.checked_out[key] = new_checkout
                if checkout_mutates_refs(target, new_checkout):
                    st.tip_changed = True
                if pending := st.pending_base_merge.get(key):
                    if target[1] is not None:
                        start = norm_head(target[1])
                        src_ref = prev_ref if start == "HEAD" else full_ref(start)
                        new_ref = f"refs/heads/{target[0]}"
                        if src_ref in pending:
                            pending.add(new_ref)
                        else:
                            pending.discard(new_ref)
                    elif detach:
                        src = norm_head(target[0])
                        src_ref = prev_ref if src == "HEAD" else full_ref(src)
                        if src_ref in pending:
                            pending.add("HEAD")
                        else:
                            pending.discard("HEAD")
                    if new_checkout[0] is not None:
                        pending.discard("HEAD")
                    if not pending:
                        st.pending_base_merge.pop(key, None)
        elif subcmd == "reset":
            pos = positional(args, set(), stop_at_dashdash=True)
            target_rev = norm_head(pos[0]) if pos else "HEAD"
            if target_rev != "HEAD" and (pending := st.pending_base_merge.get(key)):
                pending.discard(_merged_ref(st, key, repo_dir))
                if not pending:
                    st.pending_base_merge.pop(key, None)
        elif subcmd == "fetch":
            if (
                not guard_off(repo_dir, SWITCH)
                and gated_repo(repo_dir) is not None
                and (base := base_ref(repo_dir, cfg_opts=git_config_opts(rest))) is not None
            ):
                st.fetched[key] = _fetch_kind(repo_dir, args, base, branch_head)
        elif subcmd == "merge":
            if "--abort" in args:
                if pending := st.pending_base_merge.get(key):
                    pending.discard(_merged_ref(st, key, repo_dir))
                    if not pending:
                        st.pending_base_merge.pop(key, None)
                continue
            if bypass or guard_off(repo_dir, SWITCH) or (targets := _merge_targets(args)) is None:
                continue
            if (
                gated_repo(repo_dir) is not None
                and (base := base_ref(repo_dir, cfg_opts=git_config_opts(rest))) is not None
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
                st.pending_base_merge.setdefault(key, set()).add(_merged_ref(st, key, repo_dir))
        elif subcmd == "pull":
            if bypass or guard_off(repo_dir, SWITCH):
                continue
            if (
                gated_repo(repo_dir) is not None
                and (base := base_ref(repo_dir, cfg_opts=git_config_opts(rest))) is not None
                and (target := _pull_base_target(args, base))
                and _would_cleanly_merge_base(
                    repo_dir,
                    base,
                    branch_head,
                    target,
                    fetch_kind="base",
                )
            ):
                st.pending_base_merge.setdefault(key, set()).add(_merged_ref(st, key, repo_dir))
        elif subcmd == "push":
            if (
                not any(a in ("--delete", "-d") for a in args)
                and gated_repo(repo_dir) is None
                and (legacy := legacy_gated_files(repo_dir))
            ):
                return legacy_layout_refusal("push_merge_guard", legacy)
            if bypass or any(a in ("--delete", "-d") for a in args):
                continue
            if guard_off(repo_dir, SWITCH):
                continue  # the developer turned this guard off: no probe, no forge
            cfg_opts = git_config_opts(rest)
            checkout = _checkout(st, key, repo_dir)
            remote = push_remote(
                args,
                repo_dir,
                (checkout or simulated_checkout(repo_dir, None))[0],
                cfg_opts=cfg_opts,
            )
            if merged := st.pending_base_merge.get(key):
                # the merge doesn't exist yet: the rows read from the arguments, never a dry run of the pre-merge tip
                rows = push_rows(
                    args,
                    repo_dir,
                    checkout or simulated_checkout(repo_dir, None),
                    fresh=False,
                    cfg_opts=cfg_opts,
                )
                for local, oid, ref in rows:
                    if local in merged and merged_row_in_scope(
                        repo_dir, ref, remote, cfg_opts=cfg_opts
                    ):
                        return with_retired_notice(CHAINED_REFUSAL, repo_dir, SWITCH)
                    if local not in merged and refused_row(
                        repo_dir, oid, ref, remote, cfg_opts=cfg_opts
                    ):
                        return with_retired_notice(REFUSAL, repo_dir, SWITCH)
                continue
            if gated_repo(repo_dir) is None:
                continue
            rows = push_rows(args, repo_dir, checkout, fresh=not st.tip_changed, cfg_opts=cfg_opts)
            if any(
                refused_row(repo_dir, oid, ref, remote, cfg_opts=cfg_opts)
                for _local, oid, ref in rows
            ):
                return with_retired_notice(REFUSAL, repo_dir, SWITCH)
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


def git_pre_push(text: str, cwd: Path, remote: str = "origin", url: str | None = None) -> str:
    """Refusal message for git's ``pre-push`` hook (``--git-pre-push``) when a pushed branch tip is a clean merge of
    the base of ``remote`` (the one the push goes to), by the same check as the PreToolUse mode; "" when allowed."""
    if gated_repo(cwd) is None:
        if legacy := legacy_gated_files(cwd):
            return legacy_layout_refusal("push_merge_guard", legacy)
        return ""
    if os.environ.get(BYPASS, "").strip() or guard_off(cwd, SWITCH):
        return ""  # the bypass, or the developer turned this guard off: no probe, no forge
    for _local_ref, oid, remote_ref in pushed_refs(text, cwd):  # every ref, under pre-commit too
        if refused_row(cwd, oid, remote_ref, remote, url):
            return with_retired_notice(REFUSAL, cwd, SWITCH)
    return ""


def main() -> int:
    remember_bases()
    if "--git-pre-push" in sys.argv[1:]:
        try:
            clear_git_env()
            argv = sys.argv[1:]
            line = git_pre_push(sys.stdin.read(), Path.cwd(), hook_remote(argv), hook_url(argv))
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
