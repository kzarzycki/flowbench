"""Restores pytest-testmon data for `mise run test:changed` from the full run on the default branch.

    python scripts/testmon_data.py restore    # prints what it did; exits 0, but 1 in CI when GitHub refuses the download
    python scripts/testmon_data.py mode       # prints the pytest flag: --testmon-forceselect, or --testmon-noselect
    python scripts/testmon_data.py stamp      # dates the data to HEAD, after a whole-tier run that passed
    python scripts/testmon_data.py run [TARGET...] [-- PYTEST_OPTION...]   # restore, pytest with the mode flag, retry and stamp: test:changed and test:affected
    python scripts/testmon_data.py key        # prints the artifact name's dependency key
    python scripts/testmon_data.py ignore     # prints the pytest option that ignores the uv workspace members, or nothing

A fresh worktree or cloud VM has no `.testmondata`, so testmon selects every test. The push run on the default
branch (loop-ci.yml) uploads that file as the artifact `testmon-<key>-<sha>`, `<key>` being a hash of the locked
dependency set and .python-version. `restore` walks the first-parent history from the merge base with
origin/<default branch>, downloads the nearest commit's artifact whose key matches. Testmon compares installed
packages and the Python micro version with the data's, and reruns every test when they differ, as they do between
Linux CI and a Mac: `restore` says so and drops the data, so that host runs the whole tier. Anything that goes wrong
(no `gh`, no artifact, a failed download, another environment) leaves no `.testmondata`, and testmon then runs the
whole tier, never a run of no test. Existing data is kept. A refused download (HTTP 401 or 403: the job's token
lacks `actions: read`) is a config bug: with GITHUB_ACTIONS set `restore` exits 1 with the reason; any other
fall-back in CI is also a `::warning::` and a step-summary line.

Options after `--` (and TESTMON_PYTEST_OPTS, split like a shell line, which a project sets under `[env]` of its
mise.toml) go to pytest as they are, e.g. `-- -n auto --dist loadgroup`; they do not change what the stamp means.

testmon traces Python imports only, so a change to a file a test reads without importing it (a Dockerfile, a data
file, a fixture script) selects no test and passes. `mode` says `--testmon-noselect` (the whole tier) when the
change since the data's commit touches such a path. A release bump (the project's own version in pyproject.toml
and uv.lock, and CHANGELOG.md) is not such a change, and pyproject.toml's `testmon_ignore_dependencies` keeps testmon
from counting the project's own package and pytest-testmon as changed dependencies at the bump.
"""

import contextlib
import hashlib
import json
import os
import re
import shlex
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path

try:
    import tomllib
except ImportError:
    # Python 3.10, which a project may still support: pytest needs tomli there, so it is installed
    import tomli as tomllib

# ponytail: DEPTH and PAGES are ceilings. A merge base more than DEPTH first-parent commits behind the default
# branch, or a matching artifact beyond the newest PAGES*100 (other artifacts fill them), finds none and runs the
# whole tier, which is safe; raise them, or filter the list by name server-side, when that happens often.
DEPTH = 60  # commits walked from the merge base; the artifacts' retention is shorter
PAGES = 3  # of 100 artifacts each, newest first
GH = os.environ.get("TESTMON_GH", "gh")  # a test offers a stand-in
REV_FILE = ".testmondata.rev"  # the commit the restored data was recorded on
LIVE = (
    ".testmondata",
    ".testmondata-wal",
    ".testmondata-shm",
    REV_FILE,
)  # the files of the data in use
# Directories whose non-.py files tests do not read (docs, CI and agent config): a change there selects nothing,
# and the nightly's full run covers the few tests that read them. ponytail: add a directory here to widen the net.
NOT_READ = ("docs/", "acceptance/", ".github/", ".claude/", ".agents/", ".apm/", "CHANGELOG.md")


def table(x: object, what: str) -> dict:
    """Input from outside (uv.lock, GitHub's reply) is checked at the boundary: a wrong shape is a ValueError."""
    if not isinstance(x, dict):
        raise ValueError(f"{what} is not a table")
    return x


def tables(x: object, what: str) -> list[dict]:
    if not isinstance(x, list):
        raise ValueError(f"{what} is not a list")
    return [table(i, what) for i in x]


def is_own(p: dict) -> bool:
    """An entry of uv.lock that is the project's own: an editable or virtual source, at any path, so every member
    of a uv workspace (each takes its version from git, which changes at every commit) counts, not only `.`."""
    src = table(p.get("source", {}), "uv.lock source")
    return "editable" in src or "virtual" in src


def unreadable() -> tuple[type[Exception], ...]:
    """What a read of a TOML file or a git blob can raise. A call and not a constant, so a `tomllib` stand-in is read
    only when something raises, and `except unreadable():` is no tuple literal for the formatter to rewrite as
    `except A, B:` for the project's Python version."""
    return (subprocess.CalledProcessError, OSError, ValueError, tomllib.TOMLDecodeError)


def config_errors() -> tuple[type[Exception], ...]:
    """What a read of pyproject's testmon setting can raise: see unreadable()."""
    return (OSError, KeyError, TypeError, tomllib.TOMLDecodeError)


def without_release(path: str, text: str) -> dict:
    """The file's table without what a release bump changes: pyproject's own version, uv.lock's own entry."""
    data = tomllib.loads(text)
    if path == "uv.lock":
        data["package"] = [
            p for p in tables(data.get("package", []), "uv.lock package") if not is_own(p)
        ]
    else:
        table(data.get("project", {}), "pyproject project").pop("version", None)
    return data


def release_only(path: str, base: str) -> bool:
    """True when pyproject.toml or uv.lock differs from `base` by the project's own version alone."""
    try:
        old = run("git", "show", f"{base}:{path}")
        return without_release(path, old) == without_release(path, Path(path).read_text())
    except unreadable():
        return False


def lock_key() -> str:
    """Hash of the locked dependency set (name and version of each package) and .python-version.

    The project's own entry (source `.`, editable or virtual) is left out: a release bump changes only that
    line of uv.lock, and the data of the commit before it is still the right data, so the key must not move.
    """
    packages = sorted(
        f"{p['name']}=={p.get('version', '')}"
        for p in tables(
            tomllib.loads(Path("uv.lock").read_text()).get("package", []), "uv.lock package"
        )
        if not is_own(p)
    )
    python = Path(".python-version")
    h = hashlib.sha256("\n".join(packages).encode())
    h.update(b"\0" + (python.read_bytes() if python.exists() else b""))
    return h.hexdigest()[:12]


def run(*cmd: str) -> str:
    return subprocess.run(cmd, check=True, capture_output=True, text=True).stdout


def default_branch_ref() -> str:
    """`origin/<the default branch>`: origin's HEAD when the clone knows it. actions/checkout sets none, so then the
    pull request's base (GITHUB_BASE_REF), else the remote's own answer (`git ls-remote --symref`), each used only when
    this clone has that branch; else origin/main."""
    try:
        return run("git", "symbolic-ref", "--short", "refs/remotes/origin/HEAD").strip()
    except subprocess.CalledProcessError:
        pass
    names = [os.environ.get("GITHUB_BASE_REF", "")]
    try:
        head = run("git", "ls-remote", "--symref", "origin", "HEAD")
        names += re.findall(r"^ref: refs/heads/(\S+)\tHEAD$", head, re.MULTILINE)
    except Exception:  # best effort: a missing remote or git leaves the names found so far
        pass
    for name in filter(None, names):
        try:
            run("git", "rev-parse", "--verify", "--quiet", f"refs/remotes/origin/{name}")
            return f"origin/{name}"
        except subprocess.CalledProcessError:
            continue
    return "origin/main"


def history() -> list[str]:
    try:
        base = run("git", "merge-base", "HEAD", default_branch_ref()).strip()
    except subprocess.CalledProcessError:
        base = "HEAD"
    return run("git", "rev-list", "--first-parent", f"-n{DEPTH}", base).split()


def unseen() -> list[str]:
    """Changed paths testmon cannot trace: a non-Python file, or a fixture script a test runs, outside NOT_READ."""
    # The revision to compare with: TESTMON_BASE (a check that must see only its own edit), else the commit the
    # restored data was recorded on (the default branch may have moved a data file since: the merge base would not
    # show it), else the merge base with the default branch.
    rev = Path(REV_FILE)
    try:
        base = (
            os.environ.get("TESTMON_BASE")
            or (rev.read_text().strip() if rev.exists() else "")
            or run("git", "merge-base", "HEAD", default_branch_ref()).strip()
        )
        changed = run("git", "diff", "--name-only", "--no-renames", base).split()
    except subprocess.CalledProcessError:
        # no base to compare with: data recorded on this checkout has none; a restored recording whose commit
        # this clone lacks cannot say what changed since
        return [f"(no diff against {REV_FILE})"] if rev.exists() else []
    changed += run("git", "ls-files", "--others", "--exclude-standard").split()
    return [
        f
        for f in changed
        if not f.startswith(NOT_READ)
        and not (f in ("pyproject.toml", "uv.lock") and release_only(f, base))
        and (not f.endswith(".py") or "fixtures" in Path(f).parts[:-1] or f.endswith("conftest.py"))
    ]


def mode() -> str:
    """The whole tier when testmon cannot see what changed, which includes data of an unknown base (no revision file)."""
    rev = Path(REV_FILE)
    if not os.environ.get("TESTMON_BASE") and not (rev.exists() and rev.read_text().strip()):
        print("testmon: the data has no known base: running the whole tier", file=sys.stderr)
        return "--testmon-noselect"
    if paths := unseen():
        print(
            f"testmon: cannot see {', '.join(paths[:5])}: running the whole tier", file=sys.stderr
        )
        return "--testmon-noselect"
    print("testmon: selecting the tests the change affects", file=sys.stderr)
    return "--testmon-forceselect"


def stamp() -> str:
    """After a whole-tier run that passed: the data records every test, so it is as current as this commit."""
    Path(REV_FILE).write_text(run("git", "rev-parse", "HEAD").strip() + "\n")
    return "testmon: data dated to this commit"


def artifacts() -> dict[str, int]:
    """name -> workflow run id of every live `testmon-` artifact, newest first."""
    out: dict[str, int] = {}
    for page in range(1, PAGES + 1):
        reply = json.loads(
            run(
                GH,
                "api",
                "-X",
                "GET",
                "repos/{owner}/{repo}/actions/artifacts",
                "-f",
                "per_page=100",
                "-f",
                f"page={page}",
            )
        )
        data = tables(table(reply, "the artifact list")["artifacts"], "the artifacts")
        for a in data:
            if a["name"].startswith("testmon-") and not a["expired"]:
                out.setdefault(a["name"], table(a["workflow_run"], "workflow_run")["id"])
        if len(data) < 100:
            break
    return out


def workspace_members() -> list[str]:
    """Names of the own entries of uv.lock (editable or virtual, root `.` included) when it holds a workspace, that
    is an own entry beside the root; [] for a single-package project (pyproject's `testmon_ignore_dependencies`
    names the root there) or a lock this cannot read."""
    try:
        packages = tables(
            tomllib.loads(Path("uv.lock").read_text()).get("package", []), "uv.lock package"
        )
        own = [p for p in packages if is_own(p)]
        if all("." in table(p.get("source", {}), "uv.lock source").values() for p in own):
            return []
        return sorted(p["name"] for p in own)
    except unreadable():
        return []


def ignored_dependencies() -> list[str] | None:
    """What testmon leaves out of the packages it records: pyproject.toml's `testmon_ignore_dependencies` (a list,
    or a line of names as pytest reads an `args` option; none set is testmon's own default, None) and the uv
    workspace members, whose git versions change at every commit. The same list goes to the record run (pytest())
    and to local_environment(), so recorded and compared data agree."""
    try:
        names = tomllib.loads(Path("pyproject.toml").read_text())["tool"]["pytest"]["ini_options"][
            "testmon_ignore_dependencies"
        ]
        names = shlex.split(names) if isinstance(names, str) else [str(n) for n in names]
    except config_errors():
        names = []
    members = workspace_members()
    if members and not names:
        names = ["pytest-testmon"]  # testmon's default, which an explicit list replaces
    return list(dict.fromkeys([*names, *members])) or None


def local_environment() -> tuple[str, str]:
    """The (packages, python) strings testmon would record here: its own functions, so the format matches, and the
    packages it ignores here, since the recorded data left those out too."""
    from testmon.common import drop_patch_version, get_system_packages

    v = sys.version_info
    packages = drop_patch_version(get_system_packages(ignore=ignored_dependencies()))
    return packages, f"{v.major}.{v.minor}.{v.micro}"


def check_environment(db: Path) -> None:
    packages, python = local_environment()
    con = sqlite3.connect(db)
    try:
        row = con.execute("SELECT system_packages, python_version FROM environment").fetchone()
    finally:
        con.close()
    if row != (packages, python):
        raise RuntimeError(
            "the data was recorded in another environment, which testmon reruns every test for"
        )


DENIED = ("HTTP 401", "HTTP 403", "Resource not accessible by integration")


def whole_tier(why: str) -> str:
    """The message of a fall-back to the whole tier. In CI it is also an annotation and a step-summary line, so a
    run that spent its time on the whole tier says why on the run page."""
    msg = f"testmon: {why}; running the whole tier"
    if os.environ.get("GITHUB_ACTIONS"):
        print(f"::warning::{msg}")
        if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
            with open(summary, "a") as f:
                f.write(f"{msg}\n")
    return msg


def drop(names: list[str] | tuple[str, ...]) -> None:
    """Removes these files if they are there. An error is ignored: a file left behind is rerun-safe, an exception is not."""
    for n in names:
        with contextlib.suppress(OSError):
            Path(n).unlink(missing_ok=True)


def refusal(e: Exception) -> str | None:
    """The line of gh's diagnostic that says the token was refused, if any line does."""
    lines = (getattr(e, "stderr", "") or "").splitlines()
    return next((ln.strip() for ln in lines if any(d in ln for d in DENIED)), None)


def restore() -> str:
    if Path(".testmondata").exists():
        return "testmon: using the .testmondata already here"
    installed: list[str] = []  # what this attempt put here: the only files an error may remove
    try:
        key = lock_key()
        found = artifacts()
        name = next((n for sha in history() if (n := f"testmon-{key}-{sha}") in found), None)
        if name is None:
            return whole_tier(f"no artifact for dependency key {key} near the merge base")
        with tempfile.TemporaryDirectory() as tmp:
            run(GH, "run", "download", str(found[name]), "-n", name, "-D", tmp)
            files = [f for f in Path(tmp).glob(".testmondata*") if f.is_file()]
            if not any(f.name == ".testmondata" for f in files):
                raise RuntimeError("the artifact holds no .testmondata")
            check_environment(Path(tmp, ".testmondata"))
            for f in files:
                installed.append(f.name)
                f.replace(f.name)
            installed.append(REV_FILE)
            Path(REV_FILE).write_text(name.rsplit("-", 1)[1] + "\n")
        return f"testmon: restored {name}"
    except (
        OSError,
        RuntimeError,
        subprocess.CalledProcessError,
        sqlite3.Error,
        ImportError,
        KeyError,
        ValueError,
        TypeError,
        AttributeError,
    ) as e:
        drop(installed)
        if denied := refusal(e):
            # a config bug (the token lacks `actions: read`), not missing data: CI fails at once with the reason
            # instead of spending the whole tier's time on it; a host or cloud VM falls back and names the scope
            msg = f"testmon: the download was refused ({denied}): the token needs `actions: read`"
            if os.environ.get("GITHUB_ACTIONS"):
                print(f"::error::{msg}")
                sys.exit(msg)
            return f"{msg}; running the whole tier"
        stderr = (getattr(e, "stderr", "") or "").strip().splitlines()
        return whole_tier(f"no data restored ({stderr[-1] if stderr else repr(e)})")


def ignore_option() -> str:
    """The pytest option that leaves the workspace members out of the recorded packages, shell-quoted (for
    PYTEST_ADDOPTS, which the CI recording task sets); empty without members, where pyproject's setting applies."""
    ignore = workspace_members() and ignored_dependencies()
    return shlex.join(["-o", f"testmon_ignore_dependencies={shlex.join(ignore)}"]) if ignore else ""


def pytest(flag: str, targets: list[str], opts: tuple[str, ...] | list[str] = ()) -> int:
    ignore = (
        workspace_members() and ignored_dependencies()
    )  # [] without members: pyproject's own setting applies
    extra = ["-o", f"testmon_ignore_dependencies={shlex.join(ignore)}"] if ignore else []
    return subprocess.run(
        [sys.executable, "-m", "pytest", *targets, *opts, *extra, flag]
    ).returncode


def test(targets: list[str], opts: tuple[str, ...] | list[str]) -> int:
    """Restore the data, run pytest (the given targets, or the project's selection) with the mode flag.

    Exit 3 means testmon could not read its data: only the live database files go, and the whole tier runs again.
    A whole-tier pass over the project's own selection (no targets) records every test, so it stamps the data.
    `opts` are the project's own pytest options (parallelism, say); they are passed on both runs and keep the stamp."""
    print(restore(), flush=True)  # a cancelled CI job's log shows why it ran what it ran
    flag = mode()
    opts = [*shlex.split(os.environ.get("TESTMON_PYTEST_OPTS", "")), *opts]
    rc = pytest(flag, targets, opts)
    if rc == 3:
        drop(LIVE)
        flag = "--testmon-noselect"
        rc = pytest(flag, targets, opts)
    if rc == 0 and flag == "--testmon-noselect" and not targets:
        print(stamp())
    return rc


if __name__ == "__main__":
    arg = sys.argv[1:]
    if arg[:1] == ["run"]:
        rest = arg[1:]
        cut = rest.index("--") if "--" in rest else len(rest)
        sys.exit(test(rest[:cut], rest[cut + 1 :]))
    print(
        lock_key()
        if arg == ["key"]
        else mode()
        if arg == ["mode"]
        else stamp()
        if arg == ["stamp"]
        else restore()
        if arg == ["restore"]
        else ignore_option()
        if arg == ["ignore"]
        else sys.exit(__doc__)
    )
