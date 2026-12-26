#!/usr/bin/env python3
"""A Claude Code PreToolUse hook on Bash: send a heavy test or check run to a Claude cloud session (#1233, #4758).

It reads the tool call's JSON on stdin and refuses (exit 2, the reason on stderr, as Claude Code's PreToolUse
contract takes it) a command one of whose segments is heavy (``heavy``), when all of these hold:

- the session is not a cloud one (``CLAUDE_CODE_REMOTE`` is not ``true``);
- the call's ``cwd`` is inside a git checkout whose cloud environment is pinned (``remote.defaultEnvironmentId`` in
  ``.claude/settings.local.json``, what ``claude_cloud.py setup`` writes): the pin is the opt-in, since an unpinned
  ``claude --cloud`` would start in another project's environment, so a checkout without one is left alone with one line
  on stderr naming the setup;
- the package's own setting (``guard`` in ``.agents/cloud-run.yml``, a ``cloud-run.local.yml`` layer over it, then
  ``~/.agents/``) is not ``off``, and the checked-out branch is not one its ``ignore_branches`` names. It reads no loop
  config, no Omnigent and no gatekeeper file, so it acts with the loop off and without Omnigent;
- the segment is not prefixed ``LOOP_HOST_RUN=<reason>`` (nor the whole command), the host fallback: the cloud route
  failed, or the run needs this host.

The refusal names the cloud-run skill's ``claude_cloud.py run`` call for that exact command and the fallback. Anything it
can't read or parse is allowed (exit 0), so a bug here never blocks work; a setting it can't read for sure keeps the guard
on. Stdlib only (PyYAML where it is there), no subprocess: it runs on every Bash call. Its shell parsing is the guards
skill's ``_guard_common.py``, found beside these hooks.
"""

from __future__ import annotations

import fnmatch
import json
import os
import re
import shlex
import sys
from pathlib import Path

# the guards skill's scripts folder, which holds _guard_common.py: in this pack's own repo the sibling package, in
# an install the skill APM deployed beside these hooks (guards-hooks depends on guards), first match wins
GUARDS_SCRIPTS = Path("skills") / "guards" / "scripts"
APM_SOURCE = Path("apm_modules") / "kzarzycki" / "agent-skills" / "guards" / GUARDS_SCRIPTS
MISSING = (
    "cloud-run-hooks: found no guards skill (its scripts/_guard_common.py) beside these hooks, so their guards"
    " are off; install the guards package (cloud-run-hooks depends on it)"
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
from _guard_common import (  # noqa: F401  (shell parsing shared with the guards)
    HEREDOC,
    HOST_RUN,
    SEPARATORS,
    SHELL_DEPTH,
    SHELLS,
    chdir,
    drop_heredocs,
    head_branch,
    repo_root,
    segments,
    shell_string,
    strip_leading,
)

# pytest's reruns of the last failures read .pytest_cache, which a cloud clone has none of
LAST_FAILED = {"--lf", "--last-failed", "--ff", "--failed-first"}
# a ``cd <dir>`` step anywhere a command starts: the line's start, after an operator or a grouping
# character, after ``then``/``do``/``else``, or as the first word of a ``sh -c '...'`` string
CD_STEP = re.compile(
    r"(?:^|(?<=[;&|(){\n])|(?<=c ')|(?<=c \")|(?<=\bthen)|(?<=\bdo)|(?<=\belse))[ \t]*"
    r"(cd)[ \t]+((?:'[^']*'|\"[^\"]*\"|[^\s;&|'\"()])+)"
)
SEP_AFTER = re.compile(r"[ \t]*(?:&&|;)[ \t]*")
# a directory change the rewrite does not parse: options, ``pushd``/``popd``, ``builtin cd``, ``command cd``
UNPARSED_CD = re.compile(r"\b(?:pushd|popd)\b|\b(?:builtin|command)[ \t]+cd\b|\bcd[ \t]+-")
# pytest options that take the next word as their value, so it is no test path
PYTEST_VALUED = {
    "-k",
    "-m",
    "-p",
    "-c",
    "-o",
    "-W",
    "-r",
    "--deselect",
    "--ignore",
    "--ignore-glob",
    "--rootdir",
    "--confcutdir",
    "--basetemp",
    "--junitxml",
    "--junit-xml",
    "--maxfail",
    "--durations",
    "--tb",
    "--log-level",
    "--override-ini",
    "--import-mode",
    "--cov",
    "--cov-report",
}
UV_VALUED = {
    "--with",
    "--with-editable",
    "--with-requirements",
    "--project",
    "--directory",
    "--python",
    "-p",
    "--extra",
    "--group",
    "--env-file",
    "--package",
    "--index",
    "--from",
}

# the package's settings, highest layer first: this checkout's, the repo's, this machine's, the setup's
CLOUD_YML = Path(".agents") / "cloud-run.yml"
LOCAL_YML = Path(".agents") / "cloud-run.local.yml"
SETTINGS = (
    Path(".claude") / "settings.local.json"
)  # where `claude_cloud.py setup` pins the environment
UNREAD = "\0unread"  # a setting the hook can't read for sure: the guard stays on
SCRIPT = Path("skills") / "cloud-run" / "scripts" / "claude_cloud.py"
NOTICE = (
    "cloud_run_guard: this test or check run stayed on this machine, since this checkout has no pinned cloud"
    " environment; set one up with the cloud-run skill's `claude_cloud.py setup` to send such runs to a Claude cloud"
    " session, or turn this guard off with `guard: off` in .agents/cloud-run.yml."
)


def layers(root: Path) -> list[Path]:
    home = Path.home()
    return [root / LOCAL_YML, root / CLOUD_YML, home / LOCAL_YML, home / CLOUD_YML]


def setting(text: str, key: str):
    """``key`` at the top level of a cloud-run.yml's ``text``: its value, None where it sets none, UNREAD where it can't
    be read for sure. PyYAML where it is installed, else a read of ``key: value`` and ``key: [a, b]`` lines."""
    try:
        import yaml  # optional: the hook stays stdlib only without it
    except ImportError:
        return _by_line(text, key)
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError:
        return UNREAD
    if data is None:
        return None
    return data.get(key) if isinstance(data, dict) else UNREAD


def _by_line(text: str, key: str):
    lines = [ln for ln in text.splitlines() if re.match(rf"^{key}:", ln)]
    if len(lines) != 1 or any(re.match(r"^[\[{]", ln) for ln in text.splitlines()):
        return None if not lines else UNREAD
    value = re.sub(r"(?:^|[ \t]+)#.*$", "", lines[0][len(key) + 1 :]).strip()
    if key == "guard":
        return value.strip("'\"").lower() or UNREAD
    flow = re.fullmatch(r"\[([^\[\]{}]*)\]", value)
    if not flow:
        return UNREAD  # a block list or another shape: YAML's to read
    return [item.strip().strip("'\"") for item in flow[1].split(",") if item.strip()]


def layered(root: Path, key: str):
    """``key`` from the highest layer that sets it, None when none does."""
    for path in layers(root):
        try:
            found = setting(path.read_text(errors="replace"), key)
        except OSError:
            continue
        if found is not None:
            return found
    return None


def guard_off(root: Path) -> bool:
    """Whether ``guard: off`` is the highest layer's word (YAML reads an unquoted ``off`` as false); any other value, or
    one it can't read for sure, leaves it on."""
    found = layered(root, "guard")
    if found is False:
        return True
    return (
        isinstance(found, str)
        and found is not UNREAD
        and found.strip().lower() in ("off", "false", "no")
    )


def branch_ignored(root: Path) -> bool:
    """Whether the checked-out branch matches a glob of ``ignore_branches`` (``[]`` in a higher layer clears a lower
    one's); a detached HEAD, or a list it can't read for sure, is never ignored."""
    found = layered(root, "ignore_branches")
    branch = head_branch(root)
    if not branch or not isinstance(found, list) or found is UNREAD:
        return False
    return any(isinstance(p, str) and fnmatch.fnmatchcase(branch, p) for p in found)


def pinned(root: Path) -> bool:
    try:
        return bool(json.loads((root / SETTINGS).read_text())["remote"]["defaultEnvironmentId"])
    except (OSError, ValueError, KeyError, TypeError):
        return False


def cloud_repo(cwd: Path) -> Path | None:
    """The checkout root where this guard is on: the guard is not ``off`` and the branch is not ignored; else None."""
    root = repo_root(cwd)
    if root is None or guard_off(root) or branch_ignored(root):
        return None
    return root


def is_test_path(word: str) -> bool:
    """Whether ``word`` names one test file or a node id in one (``path.py::Test::test``)."""
    return word.split("::", 1)[0].endswith(".py")


def heavy_pytest(args: list[str], here: Path) -> bool:
    """A pytest run is heavy when no word names a test file or node id, when a word is an existing
    directory (a suite), or with ``-n`` (xdist) or a rerun of the last failures (``--lf``, ``--ff``).
    An option's value never counts either way."""
    named = False
    i = 0
    while i < len(args):
        word = args[i]
        if word == "-n" or word.startswith("--numprocesses") or re.fullmatch(r"-n\S+", word):
            return True
        if word in LAST_FAILED:
            return True
        if word in PYTEST_VALUED:
            i += 2
            continue
        if not word.startswith("-"):
            if is_test_path(word):
                named = True
            elif (here / word).is_dir():
                return True
        i += 1
    return not named


def python_m_pytest(words: list[str]) -> list[str] | None:
    """The pytest arguments of ``python[3[.x]] -m pytest ...``, else None."""
    python = bool(words) and re.fullmatch(r"python(\d+(\.\d+)?)?", Path(words[0]).name)
    return words[3:] if python and words[1:3] == ["-m", "pytest"] else None


def after_uv_run(words: list[str]) -> list[str]:
    """The command ``uv run``, ``uv tool run`` or ``uvx`` runs (past their options), else ``words``."""
    name = Path(words[0]).name if words else ""
    if name == "uv" and words[1:2] == ["run"]:
        i = 2
    elif name == "uv" and words[1:3] == ["tool", "run"]:
        i = 3
    elif name == "uvx":
        i = 1
    else:
        return words
    while i < len(words) and words[i].startswith("-"):
        if words[i] == "--":
            i += 1
            break
        i += 2 if words[i] in UV_VALUED else 1
    return words[i:]


def heavy(words: list[str], here: Path) -> bool:
    """Whether one segment's command (its leading words already stripped), run in ``here``, is a
    heavy run."""
    words = after_uv_run(words)
    if not words:
        return False
    prog = Path(words[0]).name
    args = words[1:]
    if (pytest_args := python_m_pytest(words)) is not None:
        return heavy_pytest(pytest_args, here)
    if prog == "pytest" or prog == "py.test":
        return heavy_pytest(args, here)
    if prog == "mise" and args[:1] in (["run"], ["r"]):
        tasks = [a for a in args[1:] if not a.startswith("-")]
        return any(t.startswith(("check", "test")) for t in tasks)
    if prog == "make":
        return any(a in ("check", "test") for a in args)
    if prog in ("npm", "pnpm", "yarn"):
        rest = args[1:] if args[:1] == ["run"] else args
        return rest[:1] == ["test"]
    if prog in ("cargo", "go"):
        return args[:1] == ["test"]
    if prog in ("tox", "nox"):
        return True
    if prog in ("gradle", "gradlew"):
        return any(a in ("test", "check", "build") for a in args)
    if prog in ("mvn", "mvnw"):
        return any(a in ("test", "verify") for a in args)
    for i, word in enumerate(words):
        if Path(word).name == "approvals.py":
            sub = words[i + 1 : i + 2]
            rest = words[i + 2 :]
            if sub == ["affected-tests"]:
                return True
            return sub == ["local-ci"] and any(a in ("--run", "--record") for a in rest)
    return False


def find_heavy(command: str, cwd: Path, depth: int = 0) -> Path | None:
    """The directory a heavy segment of ``command`` runs in, inside a pinned checkout (``cloud_repo``),
    following each ``cd`` from ``cwd`` and judging a ``sh -c`` string as a command of its own; None
    when there is none. A segment after a ``cd`` it can't follow is not judged."""
    here: Path | None = cwd
    for words in segments(command):
        rest, host, here = strip_leading(words, here)
        if host or here is None or not rest:
            continue
        if (inner := shell_string(rest)) is not None:
            if depth < SHELL_DEPTH and (found := find_heavy(inner, here, depth + 1)):
                return found
            continue
        if heavy(rest, here) and cloud_repo(here) is not None:
            return here
    return None


def cloud_command(command: str, cwd: Path, root: Path) -> str | None:
    """``command`` as the cloud session runs it from the checkout's root ``root``: every ``cd`` step,
    nested ``sh -c`` strings included, made relative to where the session is at that point (the
    first one to ``root``), and dropped when it moves nowhere; a command that starts in a
    subdirectory of ``root`` gets a ``cd`` there first. None when a ``cd`` can't be followed or leaves
    ``root``: the host path it names is not in the cloud clone, so the ``cd`` would fail there and
    its exit code would read as the command's own failure. As a net under every form it does not
    rewrite, also None when the result still names a host directory it knows (the call's, the
    root's, one a ``cd`` reached) or a directory change it does not parse (``UNPARSED_CD``), and when
    a ``cd`` inside a ``( … )`` group is followed by another, since the group's ``cd`` does not
    persist and the flat walk here would misplace the later one."""
    text = command.strip()
    host, vm = (
        cwd,
        root,
    )  # each cd is followed from where the host's shell is; the session starts at root
    prefix = ""
    if not CD_STEP.match(text) and cwd != root and cwd.is_relative_to(root):
        # it starts where the call is, which the clone has too
        prefix = f"cd {shlex.quote(os.path.relpath(cwd, root))} && "
        vm = cwd
    out: list[str] = []
    pos = 0
    followed = {cwd, root}
    grouped = False  # a cd seen inside a ( … ) group
    for found in CD_STEP.finditer(text):
        if found.start(1) < pos:
            continue
        if grouped:
            return None
        before = text[: found.start(1)]
        grouped = before.count("(") > before.count(")")
        try:
            target = shlex.split(found.group(2))[0]
        except (ValueError, IndexError):
            return None
        moved = chdir(host, target)
        if moved is None or not (moved == root or moved.is_relative_to(root)):
            return None
        step = os.path.relpath(moved, vm)
        host = vm = moved
        followed.add(moved)
        out.append(text[pos : found.start(1)])
        pos = found.end()
        if step == "." and (sep := SEP_AFTER.match(text, pos)):
            pos = sep.end()  # a cd that moves nowhere goes, with its separator
        else:
            out.append(f"cd {shlex.quote(step)}")
    run = prefix + "".join(out) + text[pos:]
    named = [str(d) for d in followed if len(d.parts) > 1]  # never the bare "/"
    if UNPARSED_CD.search(run) or any(d in run for d in named):
        return None
    return run


def launcher(root: Path) -> str:
    """Where the cloud-run skill's ``claude_cloud.py`` is for this repository: the consumer's deployed skill, this pack's
    own copy, else a placeholder naming it."""
    here = Path(__file__).resolve().parent
    for path in (
        root / ".claude" / SCRIPT,
        root / ".agents" / SCRIPT,
        root / "cloud-run" / SCRIPT,
        here.parent.parent / "cloud-run" / SCRIPT,
        here.parent / SCRIPT,
    ):
        if path.is_file():
            return str(path)
    return "<cloud-run>/scripts/claude_cloud.py"


def refusal(command: str, cwd: Path, root: Path) -> str:
    """The reason the hook prints: the ``claude_cloud.py run`` call for this exact command on the checkout ``root`` its
    heavy run lands in (its ``cd`` steps rewritten by ``cloud_command``), and the fallback; with a ``cd`` no cloud
    session can follow, the fallback alone, since a suggested call would fail as the command's own failure."""
    run = cloud_command(command, cwd, root)
    if run is None:
        head = (
            "Heavy run refused on this host: it goes to a Claude cloud session, but a `cd` in it goes outside"
            f" {root} or can't be followed, so no cloud-run call runs it as written. Rewrite it to run inside that"
            f" checkout, or, when it needs this host, run it with the reason as a prefix: {HOST_RUN}=<reason>"
            f" {command.strip()}"
        )
    else:
        call = (
            f"python3 {shlex.quote(launcher(root))} run --checkout {shlex.quote(str(root))}"
            f" -- {shlex.quote(run)}"
        )
        head = (
            "Heavy run refused on this host: it goes to a Claude cloud session (commit and push first; the call"
            " exits with the command's own code, 125 when the cloud route itself failed):\n"
            f"  {call}\n"
            f"If the cloud run fails, or the run needs this host (a device), run it with the reason as a prefix:"
            f" {HOST_RUN}=<reason> {command.strip()}"
        )
    return head + (
        "\nThe cloud clone has no `.pytest_cache`, so `--lf` or `--ff` there runs the full selection."
        if LAST_FAILED & set(re.findall(r"--[\w-]+", command))
        else ""
    )


def verdict(payload: dict, env: dict[str, str]) -> tuple[int, str]:
    """The hook's exit code and stderr line for this tool call: ``(2, <refusal>)`` for a heavy run in a pinned checkout,
    ``(0, NOTICE)`` for one in a checkout with no pin, else ``(0, "")``."""
    if payload.get("tool_name", "Bash") != "Bash" or env.get("CLAUDE_CODE_REMOTE") == "true":
        return 0, ""
    command = (payload.get("tool_input") or {}).get("command")
    if not isinstance(command, str) or not command.strip():
        return 0, ""
    cwd = Path(payload.get("cwd") or os.getcwd())
    parts = segments(command)
    if parts and parts[0][0].startswith(HOST_RUN + "=") and parts[0][0].partition("=")[2].strip():
        return 0, ""  # the whole command starts with the fallback prefix
    place = find_heavy(command, cwd)
    if place is None:
        return 0, ""
    root = cloud_repo(place)
    if root is None:
        return 0, ""
    return (2, refusal(command, cwd, root)) if pinned(root) else (0, NOTICE)


def main() -> int:
    try:
        payload = json.load(sys.stdin)
        code, line = verdict(payload, dict(os.environ)) if isinstance(payload, dict) else (0, "")
    except Exception:  # noqa: BLE001  (a parse bug must never block a command)
        return 0
    if line:
        print(line, file=sys.stderr)
    return code


if __name__ == "__main__":
    sys.exit(main())
