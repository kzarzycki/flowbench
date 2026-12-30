#!/usr/bin/env -S uv run -q --script
# /// script
# requires-python = ">=3.9"
# dependencies = ["PyYAML==6.0.3"]
# ///
"""Mutation check (engineering-loop): undo one production change at a time and see whether a test notices.

    uv run scripts/mutate.py --test '<command>' --log <path> <patch>...

Each patch undoes one change (verifier.md, Mutation-check the new tests, says how to write one). On a clean checkout
it applies each patch alone with `git apply`, runs the test command through the shell, records its exit code, undoes
the patch with `git apply -R` and checks the tree is clean again before the next one. A test command that fails has
killed the patch; one that passes means no test covers that change, and the patch survived. Two outcomes say nothing
about the patch and are `inconclusive`, never killed or survived: a test command that exits with the reserved code
(75, or the policy's `mutate.inconclusive_exit`) means setup failed, no verdict, and with `--built <path>` (repeatable,
globs: a file, or a directory hashed over every file under it) naming what the test command builds, a patch whose hashes
equal the head run's was never built into what the tests ran (`not built: inconclusive`). Hashes are taken after the
head run and after each patch's run; a glob that matches
nothing after the head run is refused. A test command that did not run says nothing either: exit 126 (not executable),
127 (not found) or 5 (pytest collected no tests; any command's 5 is read so, since it is rare as a real failure) on the
head run is refused (exit 2, naming the exit and the command), since a wrong `--test` would otherwise prove every patch;
on a patch's run, which a patch can break (a collection error, a deleted script), it is `inconclusive: test command did
not run`.
It refuses a tracked change or an untracked file that isn't ignored, the check `approvals.py local-ci` makes, so
patches under a gitignored `tmp/loop/` don't count, and it refuses any patch that doesn't apply before running a test,
and a head run (below) that leaves a change, which the first patch's restore would take for its own.
On SIGINT or SIGTERM it stops the test command, undoes the applied patch and then dies of that signal, so a killed run
leaves no mutation in the tree. The test command runs with PYTHONDONTWRITEBYTECODE=1, since a .pyc written in the
same second as its source would hide the next same-sized patch of that file.

Each test run, the head's and each patch's, goes behind the caller's `GATEKEEPER_RUN_PREFIX` when it is set
(run_check: the gatekeeper skill's verbs.md, local-ci), as a gate step does, so a host queue such as the resources package's
`heavy` takes it per run and a gate can run between two. Before any patch the test command runs once on the
unmutated head, timed: its output is what `--built` compares against, and a head run that did not run a test is
refused. A prefix that exits before the test command's shell starts (a busy queue that refuses) leaves the head run
refused and a patch's run `inconclusive: test command did not start`.

The log: line 1 is `git rev-parse HEAD`, line 2 this command line, line 3 the head run's exit and seconds (`head: exit 0 in
6.5 s`), then `<patch>: exit <n> killed|survived|inconclusive: ...` per patch, then the head run's
output under `== head ==` and each patch's test output under a `== <patch> ==` header. It is rewritten after every
run, so a stopped run keeps what it finished. Each log line is also printed to stdout as it is added, so a detached run's recipe log (what
`wait-for --stall` watches) advances with it. Exit 0 when every patch was killed, 1 when one survived (the log names it),
else 3 when one was inconclusive, 2 when it refuses, a patch doesn't apply, or the tree can't be restored (stderr names the paths). The log goes outside the
checkout or to an ignored path, never a tracked file or a patch, since writing it would destroy that file. Standard
library and git, and the gatekeeper skill's approvals.py, to read the policy and run each test command behind
GATEKEEPER_RUN_PREFIX (so PyYAML).
"""

from __future__ import annotations

import argparse
import contextlib
import glob
import hashlib
import os
import shlex
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any


class Interrupted(Exception):
    def __init__(self, signum: int) -> None:
        self.signum = signum


class Refused(Exception):
    pass


def git(*args: str, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    # a session of its own: wait-for's SIGTERM reaches mutate's whole group, and a git killed mid-restore would leave
    # the mutation in the tree
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
        start_new_session=True,
    )


def changes() -> str:
    """Every change in the checkout, empty when it is clean (approvals.py's `checkout_state`)."""
    # untracked files and submodule edits listed whatever status.showUntrackedFiles or submodule.*.ignore say
    status = git(
        "status", "--porcelain", "--untracked-files=all", "--ignore-submodules=none"
    ).stdout
    # status skips files whose index flag says so (assume-unchanged, set by core.ignoreStat; skip-worktree)
    hidden = [
        f"{line[2:]} (index flag hides its changes)\n"
        for line in git("ls-files", "-v").stdout.splitlines()
        if line[:1].islower() or line[:1] == "S"
    ]
    return status + "".join(hidden)


def on_signal(signum: int, _frame: object) -> None:
    # a second signal while the patch is undone would leave it half applied
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    raise Interrupted(signum)


@contextlib.contextmanager
def signals_held() -> Any:
    """Hold SIGINT and SIGTERM while a patch is applied and named `current`: a stop that lands mid-apply would kill
    git there, or leave the patch in the tree unnamed, and no restore would undo it. A stop that came meanwhile is
    delivered when the block ends, with `current` set."""
    stops = {signal.SIGINT, signal.SIGTERM}
    signal.pthread_sigmask(signal.SIG_BLOCK, stops)
    try:
        yield
    finally:
        signal.pthread_sigmask(signal.SIG_UNBLOCK, stops)


# the policy's `mutate.inconclusive_exit` when it sets none: a test command's exit for "setup failed, no verdict"
# (EX_TEMPFAIL, sysexits.h), which no test runner reports for a failed assertion
INCONCLUSIVE_EXIT = 75


sys.path.insert(0, str(Path(__file__).resolve().parent))
from _installed import installed


def approvals() -> Any:
    """The gatekeeper skill's approvals.py, found by the host's install layout, which holds the policy's reader and the
    check runner (run_check)."""
    sys.path.insert(0, str(installed("gatekeeper")))
    import approvals as loaded

    return loaded


def policy() -> int:
    """The policy's `mutate.inconclusive_exit` (INCONCLUSIVE_EXIT without it); a policy off its schema is refused, as
    approvals.py refuses it, and so is a reserved exit outside 1..255, which no command can return or which would read
    a pass as a setup failure."""
    loaded = approvals()
    try:
        settings = loaded.settings(loaded.project()[1])
    except loaded.Refused as refusal:
        raise Refused(str(refusal)) from refusal
    reserved = settings.get("mutate", {}).get("inconclusive_exit", INCONCLUSIVE_EXIT)
    if not 1 <= reserved <= 255:
        raise Refused(
            f"`mutate.inconclusive_exit` is {reserved}: it must be a whole number from 1 to 255"
        )
    return reserved


def digest(paths: list[str], head: bool = False) -> str:
    """One hash over what `paths` (globs, relative to the working directory) name: a file's bytes, and for a directory
    every file under it by relative path and bytes, so a library beside an unchanged stub binary still changes it.
    A glob that names nothing is refused for the head run, since an empty comparison would call every patch not built;
    after a patch's run it only counts as a difference (that build removed its output), since the patch is applied."""
    whole = hashlib.sha256()
    for pattern in paths:
        found = sorted(glob.glob(pattern, recursive=True))
        if not found and head:
            raise Refused(f"--built {pattern} matches nothing after the head run")
        whole.update(f"pattern {pattern} {len(found)}\0".encode())
        for match in found:
            files = (
                sorted(
                    os.path.join(root, name) for root, _, names in os.walk(match) for name in names
                )
                if os.path.isdir(match)
                else [match]
            )
            for file in files:
                whole.update(file.encode() + b"\0")
                if os.path.islink(file):
                    whole.update(b"link " + os.readlink(file).encode())
                else:
                    with open(file, "rb") as handle:
                        for chunk in iter(lambda: handle.read(1 << 20), b""):
                            whole.update(chunk)
                whole.update(b"\0")
    return whole.hexdigest()


class NotStarted(Exception):
    """The test command never started: GATEKEEPER_RUN_PREFIX exited first (a busy queue that refuses), with `code`."""

    def __init__(self, code: int, output: str) -> None:
        super().__init__(code)
        self.code, self.output = code, output


def run_test(command: str) -> tuple[int, str, float]:
    """The test command's exit code, output and seconds, run behind GATEKEEPER_RUN_PREFIX (approvals.run_check); on a
    signal its whole process group is stopped first. NotStarted when its shell never ran, since a prefix that refuses
    exits before it, and that exit says nothing about the tests."""
    try:
        with tempfile.TemporaryDirectory(prefix="mutate-") as folder:
            marker = Path(folder) / "started"
            began = time.monotonic()
            code, output = run_command(command, marker)
            if not marker.exists():
                raise NotStarted(code, output)
            return code, output, time.monotonic() - began
    except approvals().Refused as refusal:
        raise Refused(str(refusal)) from refusal


# exits of a test command that never ran: not executable, not found, pytest's "no tests collected"
NOT_RUN = (126, 127, 5)


def head_run(command: str) -> tuple[int, str, float]:
    """The unmutated head's run, refused when the test command did not run (NOT_RUN) or never started (NotStarted)."""
    try:
        code, output, seconds = run_test(command)
    except NotStarted as never:
        raise Refused(
            f"the head run exited {never.code} before `{command}` started: GATEKEEPER_RUN_PREFIX refused it"
        ) from None
    if code in NOT_RUN:
        raise Refused(
            f"the head run exited {code}, so `{command}` did not run any test: check --test"
        )
    return code, output, seconds


def run_command(command: str, marker: Path | None = None) -> tuple[int, str]:
    # a check (approvals.run_check): the shell's argv as shell=True builds it, behind GATEKEEPER_RUN_PREFIX, in a
    # session of its own, so stopping it (Interrupted) reaches every process the shell started; with `marker`, touch the
    # quoted path and export PYTHONDONTWRITEBYTECODE inside the shell too so an `env -i` prefix cannot clear it (a
    # same-second .pyc would hide the next same-sized patch, and a missing marker would misread a real run as a
    # refusal). Separate preamble statements with ` ; ` so run_check's shlex-based host_forbids check sees `command`
    # as its own segment instead of arguments to the preamble
    script = (
        command
        if marker is None
        else f": > {shlex.quote(str(marker))} ; export PYTHONDONTWRITEBYTECODE=1 ;\n{command}"
    )
    try:
        return approvals().run_check(
            ["/bin/sh", "-c", script],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            # a test may print bytes that aren't UTF-8; strict decoding would raise with the patch still applied
            encoding="utf-8",
            errors="replace",
            # a .pyc written in the same second as its source hides the next same-sized patch of it
            env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
        )
    except (
        approvals().Refused
    ) as refusal:  # the host's policy forbids the command (approvals.host_forbids)
        raise Refused(str(refusal)) from refusal


def restore(top: Path, patch: Path) -> None:
    """Undo `patch` when the tree shows it, then require a clean tree."""
    if changes():
        git("apply", "-R", str(patch), cwd=top)
    left = changes()
    if left:
        raise Refused(f"the tree could not be restored after {patch}:\n{left}")


def leave_own_environment() -> None:
    """Hand every command this script starts the caller's environment, not the script's own. uv puts the script's
    environment in VIRTUAL_ENV, its bin first on PATH and counts the run in UV_RUN_RECURSION_DEPTH, and a tool that
    follows VIRTUAL_ENV (a type checker) would check the project against the script's packages. A VIRTUAL_ENV equal
    to this script's own is dropped with its bin on PATH, and one that points elsewhere (the script started by an
    interpreter directly) is passed on unchanged; no value is reconstructed, so under `uv run`, which replaces the
    caller's VIRTUAL_ENV before the script starts, the caller's own value does not reach the commands."""
    own = os.path.normpath(sys.prefix)
    if os.path.normpath(os.environ.get("VIRTUAL_ENV", "\0")) != own:
        return
    del os.environ["VIRTUAL_ENV"]
    bin_dir = os.path.join(own, "bin")
    os.environ["PATH"] = os.pathsep.join(
        e for e in os.environ.get("PATH", "").split(os.pathsep) if os.path.normpath(e) != bin_dir
    )
    if (depth := os.environ.get("UV_RUN_RECURSION_DEPTH", "")).isdigit():
        if int(depth) > 1:
            os.environ["UV_RUN_RECURSION_DEPTH"] = str(int(depth) - 1)
        else:
            del os.environ["UV_RUN_RECURSION_DEPTH"]


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--test", required=True, help="the test command, run through the shell")
    parser.add_argument("--log", required=True, type=Path)
    parser.add_argument(
        "--built",
        action="append",
        default=[],
        metavar="PATH",
        help="what the test command builds from the code under test (repeatable, globs): a file, or a directory"
        " hashed over every file under it; a patch whose hash equals the head run's is inconclusive, not built",
    )
    parser.add_argument("patches", nargs="+", type=Path)
    args = parser.parse_args(argv)
    head = git("rev-parse", "HEAD")
    if head.returncode:
        print(f"mutate: not in a git checkout: {head.stderr.strip()}", file=sys.stderr)
        return 2
    top = Path(git("rev-parse", "--show-toplevel").stdout.strip())
    # git apply run in a subdirectory skips paths outside it, so every apply runs at the top
    patches = [(name, name.resolve()) for name in args.patches]
    # the log is written before the tree is checked: a tracked file or a patch there would be lost to it
    where = args.log.resolve()
    if where in {path for _, path in patches} or (
        where.is_relative_to(top.resolve())
        and git("check-ignore", "-q", str(where), cwd=top).returncode
    ):
        print(
            f"mutate: the log {args.log} is a patch, or a path in the checkout that isn't ignored: write it under an"
            " ignored folder such as tmp/loop/, or outside the checkout",
            file=sys.stderr,
        )
        return 2
    lines = [head.stdout.strip(), shlex.join(sys.argv)]
    outputs: list[str] = []

    def write_log() -> None:
        args.log.write_text("\n".join(lines + outputs) + "\n")

    def say(line: str) -> None:
        """A line of the log, also on stdout: a detached run's recipe log sees nothing of --log, and wait-for kills a
        run whose log is silent for its --stall."""
        lines.append(line)
        print(line, flush=True)

    def refused(refusal: Refused) -> int:
        say(f"refused: {str(refusal).splitlines()[0]}")
        write_log()
        print(f"mutate: {refusal}", file=sys.stderr)
        return 2

    write_log()
    signal.signal(signal.SIGINT, on_signal)
    signal.signal(signal.SIGTERM, on_signal)
    survived = inconclusive = False
    current: Path | None = None  # the patch applied to the tree, only while it is
    restoring = False
    try:
        dirty = changes()
        if dirty:
            raise Refused(
                f"the tree has changes, so a restore could not tell them from a patch:\n{dirty.rstrip()}\n"
                "commit or stash them, then run mutate again"
            )
        for name, path in patches:
            check = git("apply", "--check", str(path), cwd=top)
            if check.returncode:
                raise Refused(f"{name} does not apply: {check.stderr.strip()}")
        reserved = policy()
        code, head_output, seconds = head_run(args.test)
        why = f"head: exit {code} in {seconds:.1f} s"
        say(why)
        outputs += ["", "== head ==", head_output.rstrip("\n")]
        write_log()
        # what the head run built, which a patch's run must differ from to have reached it
        built = digest(args.built, head=True) if args.built else None
        # a change the head run left would read as the first patch's own and fail its restore
        left = changes()
        if left:
            raise Refused(f"the head run left changes in the tree:\n{left}")
        for name, path in patches:
            # applies: --check passed on this same tree, which restore() left clean
            with signals_held():
                git("apply", str(path), cwd=top)
                current = path
            try:
                code, output, _ = run_test(args.test)
                started = True
            except NotStarted as never:
                code, output, started = never.code, never.output, False
            # a setup failure, or a build that left the output as the head's, says nothing about the patch
            if not started:
                verdict = (
                    "inconclusive: test command did not start (GATEKEEPER_RUN_PREFIX refused it)"
                )
            elif code == reserved:
                verdict = "inconclusive: setup failed, no verdict"
            elif code in NOT_RUN:
                verdict = "inconclusive: test command did not run"
            elif built is not None and digest(args.built) == built:
                verdict = "not built: inconclusive"
            else:
                verdict = "survived" if code == 0 else "killed"
            survived |= verdict == "survived"
            inconclusive |= "inconclusive" in verdict
            # logged before the restore, so a restore that refuses keeps the result it followed
            say(f"{name}: exit {code} {verdict}")
            outputs += ["", f"== {name} ==", output.rstrip("\n")]
            write_log()
            restoring = True
            restore(top, path)
            restoring = False
            current = None
    except Interrupted as stop:
        if current:
            try:
                restore(top, current)
            except Refused as refusal:
                return refused(refusal)
        say(f"stopped by {signal.Signals(stop.signum).name}")
        write_log()
        signal.signal(stop.signum, signal.SIG_DFL)
        os.kill(os.getpid(), stop.signum)
        return 128 + stop.signum
    except Refused as refusal:
        # a refusal while a patch is applied (the prefix gone, or refused at launch) undoes it first; a failed
        # restore names what it left, and git apply is all or nothing
        if current and not restoring:
            try:
                restore(top, current)
            except Refused as also:
                return refused(Refused(f"{refusal}\n{also}"))
        return refused(refusal)
    except BaseException:
        # any other failure still undoes the applied patch, since the next gate or push runs in this tree
        if current:
            git("apply", "-R", str(current), cwd=top)
        raise
    return 1 if survived else 3 if inconclusive else 0


if __name__ == "__main__":
    leave_own_environment()  # before the test command starts
    sys.exit(main(sys.argv[1:]))
