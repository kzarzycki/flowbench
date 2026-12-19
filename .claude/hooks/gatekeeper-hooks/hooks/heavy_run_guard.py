#!/usr/bin/env python3
"""A Claude Code PreToolUse hook on Bash: refuse a heavy test or check run on a host (#1233), and a hand-written
poll loop anywhere in a loop repo (#2623).

engineering-loop's SKILL.md, Where work runs, sends a lead's own suite, build and check runs
to a Claude cloud session; this hook makes that the default. It reads the tool call's JSON on
stdin and refuses (exit 2, the reason on stderr, as Claude Code's PreToolUse contract takes it) a
command one of whose segments is heavy (``heavy``), when all of these hold:

- the session is not a cloud one (``CLAUDE_CODE_REMOTE`` is not ``true``);
- the call's ``cwd`` is inside a gated repository (``.gatekeeper.yml`` at its root) whose loop config's
  ``cloud.worker`` (``.agents/loop.yml``, a local layer over it) is not ``none`` (a project that keeps its workers on hosts runs there);
- the developer has not turned the loop off (``Engineering loop: off`` in ``AGENTS.local.md`` or ``CLAUDE.local.md``
  at the repo root, #4238), nor is the checked-out branch one the loop config's ``loop.ignore_branches`` names (#4240);
  either skips the poll-loop check too;
- the segment is not prefixed ``LOOP_HOST_RUN=<reason>`` (nor the whole command), the host
  fallback: the cloud route failed, or the run needs this host;
- the cloud route can run here: an Omnigent server is configured for this session
  (``RUNNER_SERVER_URL`` set). Without one (plain Claude Code) the run is allowed with one line on
  stderr saying it stayed on this machine, so nobody is blocked by a route they can't use.

A hand-written poll loop (``poll_loop``: a ``while``/``until`` loop that ``sleep``s, or a bare ``sleep`` of 30 seconds or
more) is refused in a cloud session too, where the heavy-run rules above do not apply: the pack's ``wait-for`` helper
is the wait, and a loop of one's own can hang a session for hours on a line that never comes (``POLL_REFUSAL`` names it).

The refusal names the ``claude-cloud-run`` call for that exact command and the fallback. Anything it
can't read or parse is allowed (exit 0), so a bug here never blocks work. Stdlib only (PyYAML where it is there), no
subprocess: it runs on every Bash call. A ``cloud.worker`` it can't read for sure is cloud-routed (fails closed).
Its shell parsing is the gatekeeper skill's ``_guard_common.py``, found beside these hooks (``gatekeeper_scripts``).
"""

from __future__ import annotations

import json
import os
import re
import shlex
import sys
from pathlib import Path

# the gatekeeper skill's scripts folder, which holds _guard_common.py: in this pack's own repo the sibling package, in
# an install the skill APM deployed beside these hooks (gatekeeper-hooks depends on gatekeeper), first match wins
GATEKEEPER_SCRIPTS = Path("skills") / "gatekeeper" / "scripts"
APM_SOURCE = Path("apm_modules") / "kzarzycki" / "agent-skills" / "gatekeeper" / GATEKEEPER_SCRIPTS
MISSING = (
    "gatekeeper-hooks: found no gatekeeper skill (its scripts/_guard_common.py) beside these hooks, so their guards"
    " are off; install the gatekeeper package (gatekeeper-hooks depends on it)"
)


def gatekeeper_scripts(here: Path) -> Path | None:
    """The gatekeeper skill's ``scripts/`` for the hooks folder ``here``: in an install (``here`` is
    ``<project>/.claude/hooks/gatekeeper-hooks/hooks``) the skill in the same ``.claude/``, the project's
    ``.agents/skills`` (the Codex and Antigravity copy) or its ``apm_modules`` source; in this pack's own repo
    (``here`` is ``<repo>/gatekeeper-hooks/hooks``) the sibling ``gatekeeper/`` package. None when none holds
    ``_guard_common.py``."""
    up = list(here.parents)  # [package, .claude/hooks or the repo, .claude, project, ...]
    candidates = []
    if len(up) > 1:
        candidates.append(up[1] / "gatekeeper" / GATEKEEPER_SCRIPTS)
    if len(up) > 3 and up[1].name == "hooks" and up[2].name == ".claude":
        candidates += [
            up[2] / GATEKEEPER_SCRIPTS,
            up[3] / ".agents" / GATEKEEPER_SCRIPTS,
            up[3] / APM_SOURCE,
        ]
    return next((c for c in candidates if (c / "_guard_common.py").is_file()), None)


SCRIPTS_DIR = gatekeeper_scripts(Path(__file__).resolve().parent)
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
    legacy_gated_files,
    legacy_layout_refusal,
    loop_layers,
    loop_off,
    repo_root,
    segments,
    shell_string,
    strip_leading,
)

# the loop config (omnigent-agents' loop_config.py), whose `cloud.worker` says whether workers run in the cloud
LOOP_YML = Path(".agents") / "loop.yml"
LOCAL_YML = Path(".agents") / "loop.local.yml"
UNREAD = "\0unread"  # a cloud.worker the hook can't read for sure: cloud-routed
# the Omnigent server claude-cloud-run launches through; unset, the cloud route can't run here
RUNNER = "RUNNER_SERVER_URL"
NOTICE = (
    "heavy_run_guard: this test or check run stayed on this machine, since no Omnigent server is"
    f" configured for this session ({RUNNER} unset), so it can't go to a Claude cloud session; how to"
    " set up the cloud route is in engineering-loop's references/cloud-worker.md, Cloud worker."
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
LAUNCHER = Path("skills") / "omnigent-agents" / "scripts" / "omnigent_agent.py"


def run_gatekeeper_guard(name: str) -> int:
    """Run the gatekeeper skill's ``<name>.py`` guard (``SCRIPTS_DIR``) with this process's arguments and stdin, for
    the thin hook wrappers beside this file, so its rule is written once; exit 0 with one stderr line when it is
    missing or fails to load, as a missing hook script does. It lives here because every APM copies this file (a
    hook command names it), where a helper module no command names may not be copied."""
    import importlib.util

    try:
        spec = importlib.util.spec_from_file_location(
            f"gatekeeper_{name}", SCRIPTS_DIR / f"{name}.py"
        )
        assert spec and spec.loader
        guard = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(guard)
    except Exception:  # noqa: BLE001  (a gatekeeper without this guard, or one that fails to load, never blocks)
        print(
            f"gatekeeper-hooks: the gatekeeper skill has no loadable {name}.py, so its guard is off",
            file=sys.stderr,
        )
        return 0
    return guard.main()


def loop_repo(cwd: Path) -> Path | None:
    """The repository root when it runs the loop with cloud workers: it is gated (``.gatekeeper.yml``), the developer
    has not turned the loop off (``Engineering loop: off`` in ``AGENTS.local.md`` or ``CLAUDE.local.md``, #4238), the
    branch checked out there is not one ``loop.ignore_branches`` names (branch_ignored, #4240) and its loop config's
    ``cloud.worker`` is not ``none``; else None."""
    root = gated_repo(cwd)
    if root is None or loop_off(root) or branch_ignored(root, load=yaml_load()) or on_hosts(root):
        return None
    return root


def yaml_load():
    """PyYAML's ``safe_load`` where it is installed, for the loop config's reads; None without it, where the stdlib
    readers read the forms a person writes and leave every other one unread (the guard stays on)."""
    try:
        import yaml  # optional: the hook stays stdlib only without it
    except ImportError:
        return None
    return yaml.safe_load


def loop_files(root: Path) -> list[Path]:
    """The loop config's files, highest layer first (loop_config.py's layers): this checkout's, the repo's, this
    machine's, the setup's."""
    return loop_layers(root)


def worker_of(text: str) -> str | None:
    """``cloud.worker`` in a loop.yml's ``text``, None where it sets none; UNREAD where it can't be read for sure, which
    the caller takes as cloud-routed. PyYAML where it is installed, else a read of the two forms a person writes,
    ``cloud:`` with an indented ``worker:`` under it, or ``cloud: {worker: ...}``."""
    try:
        import yaml  # optional: the hook stays stdlib only without it
    except ImportError:
        return _worker_by_line(text)
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError:
        return UNREAD
    cloud = data.get("cloud") if isinstance(data, dict) else None
    worker = cloud.get("worker") if isinstance(cloud, dict) else None
    return worker if isinstance(worker, str) else None if worker is None else UNREAD


def _worker_by_line(text: str) -> str | None:
    lines = text.splitlines()
    for at, line in enumerate(lines):
        found = re.match(r"^cloud:[ \t]*(.*?)[ \t]*$", line)
        if not found:
            continue
        rest = re.sub(r"[ \t]+#.*$|^#.*$", "", found[1])
        if rest.startswith("{"):
            flow = re.search(r"(?:^|[{,])[ \t]*worker:[ \t]*([^,}]*?)[ \t]*(?:[,}]|$)", rest)
            return flow[1].strip("'\"") if flow and flow[1] else None
        if rest:
            return UNREAD
        indent = None
        for row in lines[at + 1 :]:
            if not row.strip() or row.lstrip().startswith("#"):
                continue
            depth = len(row) - len(row.lstrip())
            if depth == 0:
                break
            indent = depth if indent is None else indent
            if depth != indent:
                continue
            item = re.match(r"^[ \t]+worker:[ \t]*(.*?)[ \t]*(?:[ \t]#.*)?$", row)
            if item:
                return item[1].strip("'\"") or None
        return None
    return None


def on_hosts(root: Path) -> bool:
    """Whether the loop config keeps this repo's workers on hosts: the highest layer that sets ``cloud.worker`` sets it
    to ``none``. Unset everywhere is a cloud worker (``claude-cloud``, the default), and a file the hook can't read for
    sure is too, so a heavy run off the host is refused, never allowed on a guess."""
    for path in loop_files(root):
        try:
            text = path.read_text(errors="replace")
        except OSError:
            continue
        worker = worker_of(text)
        if worker is None:
            continue
        return worker is not UNREAD and worker.strip().lower() == "none"
    return False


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
    """The directory a heavy segment of ``command`` runs in, inside a loop repo (``loop_repo``),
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
        if heavy(rest, here) and (loop_repo(here) is not None or legacy_gated_files(here)):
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
    """Where the `omnigent-agents` skill's launcher is for this repository: the consumer's deployed skill,
    this pack's own copy, else a placeholder naming it. Never the deprecated orchestrating-agents
    forwarder, which prints a deprecation notice before it runs (#3280)."""
    here = Path(__file__).resolve().parent
    for path in (
        root / ".claude" / LAUNCHER,
        root / ".agents" / LAUNCHER,
        root / "omnigent" / LAUNCHER,
        here.parent.parent / "omnigent" / LAUNCHER,
        here.parent / LAUNCHER,
    ):
        if path.is_file():
            return str(path)
    return "<omnigent-agents>/scripts/omnigent_agent.py"


def refusal(command: str, cwd: Path, root: Path) -> str:
    """The reason the hook prints: the ``claude-cloud-run`` call for this exact command on the
    checkout ``root`` its heavy run lands in (its ``cd`` steps rewritten by ``cloud_command``), and
    the fallback; with a ``cd`` no cloud session can follow, the fallback alone, since a suggested
    call would fail as the command's own failure."""
    run = cloud_command(command, cwd, root)
    if run is None:
        head = (
            "Heavy run refused on this host: engineering-loop's SKILL.md, Where work runs, sends"
            f" a test or check run to a Claude cloud session, but a `cd` in it goes outside {root} or"
            " can't be followed, so no claude-cloud-run call runs it as written. Rewrite it to run"
            f" inside that checkout, or, when it needs this host, run it with the reason as a prefix:"
            f" {HOST_RUN}=<reason> {command.strip()}"
        )
    else:
        call = (
            f"python3 {shlex.quote(launcher(root))} claude-cloud-run --checkout {shlex.quote(str(root))}"
            f" -- {shlex.quote(run)}"
        )
        head = (
            "Heavy run refused on this host: engineering-loop's SKILL.md, Where work runs, sends"
            " a test or check run to a Claude cloud session. Run it there (commit and push first; it"
            " exits with the command's own code):\n"
            f"  {call}\n"
            f"If claude-cloud-run fails, or the run needs this host (a device, a `host` gate step), run it with"
            f" the reason as a prefix: {HOST_RUN}=<reason> {command.strip()}"
        )
    return head + (
        "\nThe cloud clone has no `.pytest_cache`, so `--lf` or `--ff` there runs the full selection."
        if LAST_FAILED & set(re.findall(r"--[\w-]+", command))
        else ""
    )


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


def verdict(payload: dict, env: dict[str, str]) -> tuple[int, str]:
    """The hook's exit code and stderr line for this tool call: ``(2, <refusal>)`` for a heavy run
    the cloud route could make, ``(0, NOTICE)`` for one it can't (no Omnigent server), else ``(0, "")``."""
    if payload.get("tool_name", "Bash") != "Bash":
        return 0, ""
    command = (payload.get("tool_input") or {}).get("command")
    if not isinstance(command, str) or not command.strip():
        return 0, ""
    cwd = Path(payload.get("cwd") or os.getcwd())
    if poll_loop(command):  # a cloud session too: its waits are where this hangs
        if loop_repo(cwd):
            return 2, POLL_REFUSAL
        if legacy := legacy_gated_files(cwd):
            return 2, legacy_layout_refusal("heavy_run_guard", legacy)
    if env.get("CLAUDE_CODE_REMOTE") == "true":
        return 0, ""
    parts = segments(command)
    if parts and parts[0][0].startswith(HOST_RUN + "=") and parts[0][0].partition("=")[2].strip():
        return 0, ""  # the whole command starts with the fallback prefix
    place = find_heavy(command, cwd)
    if place is None:
        return 0, ""
    root = loop_repo(place)
    if root is None:
        if legacy := legacy_gated_files(place):
            return 2, legacy_layout_refusal("heavy_run_guard", legacy)
        return 0, ""
    if not env.get(RUNNER):
        return 0, NOTICE
    return 2, refusal(command, cwd, root)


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
