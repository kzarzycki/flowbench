#!/usr/bin/env python3
"""A Claude Code PreToolUse hook on Bash: refuse a hand-written poll loop in a gated repo (#2623), and the shared loader
of the guards skill's scripts for the guards-hooks wrappers beside this file (``run_guard``, ``_guard_common``'s names).

A hand-written poll loop (``poll_loop``: a ``while``/``until`` loop that ``sleep``s, or a bare ``sleep`` of 30 seconds or
more) is refused in a gated repository (``.gatekeeper.yml`` at its root), a cloud session too: the pack's ``wait-for``
helper is the wait, and a loop of one's own can hang a session for hours on a line that never comes (``POLL_REFUSAL``
names it). It is off where the developer wrote ``poll_loop: off`` in ``.agents/guards.yml`` or ``guards.local.yml`` (#4595; the
prose line ``Engineering loop: off`` is no longer read: a refusal adds one line saying what to write) or the checked-out branch is one ``ignore_branches`` in ``.agents/guards.yml``
names (#4240). Sending a heavy run to a cloud session is the cloud-run package's ``cloud_run_guard`` (#4758).

It reads the tool call's JSON on stdin and refuses with exit 2 and the reason on stderr, as Claude Code's PreToolUse
contract takes it. Anything it can't read or parse is allowed (exit 0), so a bug here never blocks work. Stdlib only, no
subprocess: it runs on every Bash call. Its shell parsing is ``_guard_common.py``, beside the guards skill.
"""

from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path

# the guards skill's scripts folder, which holds _guard_common.py: in this pack's own repo the sibling package, in
# an install the skill APM deployed beside these hooks (guards-hooks depends on guards), first match wins
GUARDS_SCRIPTS = Path("skills") / "guards" / "scripts"
APM_SOURCE = Path("apm_modules") / "kzarzycki" / "agent-skills" / "guards" / GUARDS_SCRIPTS
MISSING = (
    "guards-hooks: found no guards skill (its scripts/_guard_common.py) beside these hooks, so their guards"
    " are off; install the guards package (guards-hooks depends on it)"
)


def guards_scripts(here: Path) -> Path | None:
    """The guards skill's ``scripts/`` for the hooks folder ``here``: in an install (``here`` is
    ``<project>/.claude/hooks/guards-hooks/hooks``) the skill in the same ``.claude/``, the project's
    ``.agents/skills`` (the Codex and Antigravity copy) or its ``apm_modules`` source; in this pack's own repo
    (``here`` is ``<repo>/guards-hooks/hooks``) the sibling ``guards/`` package. None when none holds
    ``_guard_common.py``."""
    up = list(here.parents)  # [package, .claude/hooks or the repo, .claude, project, ...]
    candidates = []
    if len(up) > 1:
        candidates.append(up[1] / "guards" / GUARDS_SCRIPTS)
    if len(up) > 3 and up[1].name == "hooks" and up[2].name == ".claude":
        candidates += [
            up[2] / GUARDS_SCRIPTS,
            up[3] / ".agents" / GUARDS_SCRIPTS,
            up[3] / APM_SOURCE,
        ]
    return next((c for c in candidates if (c / "_guard_common.py").is_file()), None)


SCRIPTS_DIR = guards_scripts(Path(__file__).resolve().parent)
if SCRIPTS_DIR is None:
    if __name__ == "__main__":
        print(MISSING, file=sys.stderr)
        sys.exit(0)  # fail open, saying so, as a missing hook script does
    raise ImportError(MISSING)
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.append(str(SCRIPTS_DIR))
from _guard_common import (  # noqa: F401  (secret_env_guard and the wrappers import these from here)
    HEREDOC,
    HOST_RUN,
    SEPARATORS,
    SHELL_DEPTH,
    SHELLS,
    branch_ignored,
    chdir,
    drop_heredocs,
    gated_repo,
    guard_off,
    legacy_gated_files,
    legacy_layout_refusal,
    repo_root,
    segments,
    shell_string,
    strip_leading,
    with_retired_notice,
)

# the loop config (omnigent-agents' loop_config.py), whose `cloud.worker` says whether workers run in the cloud


def run_guard(name: str) -> int:
    """Run the guards skill's ``<name>.py`` guard (``SCRIPTS_DIR``) with this process's arguments and stdin, for
    the thin hook wrappers beside this file, so its rule is written once; exit 0 with one stderr line when it is
    missing or fails to load, as a missing hook script does. It lives here because every APM copies this file (a
    hook command names it), where a helper module no command names may not be copied."""
    import importlib.util

    try:
        spec = importlib.util.spec_from_file_location(f"guards_{name}", SCRIPTS_DIR / f"{name}.py")
        assert spec and spec.loader
        guard = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(guard)
    except Exception:  # noqa: BLE001  (a guards skill without this guard, or one that fails to load, never blocks)
        print(
            f"guards-hooks: the guards skill has no loadable {name}.py, so its guard is off",
            file=sys.stderr,
        )
        return 0
    return guard.main()


def loop_repo(cwd: Path) -> Path | None:
    """The repository root when it is gated (``.gatekeeper.yml``), the developer has not turned this guard off (``poll_loop: off``, #4595) and
    the branch checked out there is not one ``ignore_branches`` in ``.agents/guards.yml`` names (#4240); else None."""
    root = gated_repo(cwd)
    if root is None or guard_off(root, "poll_loop") or branch_ignored(root):
        return None
    return root


POLL_REFUSAL = (
    "poll_loop_guard: a hand-written wait loop (`while`/`until` with `sleep`, or a long `sleep`) is refused: one"
    " typo in the line it greps for and it never ends. Wait with the pack's helper: `omnigent_agent.py wait-for --log"
    " <log> --pid <pid file> --budget 570` (from the pack's omnigent-agents skill), or `wait-for --pr <n>`, called"
    " again on `still running`."
)
LONG_SLEEP = 30  # seconds: a shorter sleep is a pause, not a wait
LOOPS = {"while", "until"}


def poll_loop(command: str, depth: int = 0) -> bool:
    """Whether ``command`` waits by hand: a ``while`` or ``until`` loop with a ``sleep`` command in it, or a
    ``sleep`` of ``LONG_SLEEP`` seconds or more, in no command that also runs the helper (``wait-for``). A
    ``sh -c`` string is read too. A line it can't parse is no poll loop."""
    try:
        parts = segments(command)
    except ValueError:
        return False
    if any(w.endswith("wait-for") or w == "wait-for" for words in parts for w in words):
        return False
    looped = any(words[0] in LOOPS for words in parts)
    for words in parts:
        words, _, _ = strip_leading(words, None)
        if words and words[0] == "sleep":
            nums = [w for w in words[1:] if re.fullmatch(r"\d+(?:\.\d+)?[smhd]?", w)]
            long = any(
                float(w.rstrip("smhd")) * {"s": 1, "m": 60, "h": 3600, "d": 86400}.get(w[-1], 1)
                >= LONG_SLEEP
                for w in nums
            )
            if looped or long:
                return True
        if depth < SHELL_DEPTH and (inner := shell_string(words)) and poll_loop(inner, depth + 1):
            return True
    return False


def verdict(payload: dict) -> tuple[int, str]:
    """The hook's exit code and stderr line for this tool call: ``(2, <refusal>)`` for a poll loop in a gated repo."""
    if payload.get("tool_name", "Bash") != "Bash":
        return 0, ""
    command = (payload.get("tool_input") or {}).get("command")
    if not isinstance(command, str) or not command.strip():
        return 0, ""
    cwd = Path(payload.get("cwd") or os.getcwd())
    if poll_loop(command):  # a cloud session too: its waits are where this hangs
        if loop_repo(cwd):
            return 2, with_retired_notice(POLL_REFUSAL, cwd, "poll_loop")
        if legacy := legacy_gated_files(cwd):
            return 2, legacy_layout_refusal("poll_loop_guard", legacy)
    return 0, ""


def main() -> int:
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
