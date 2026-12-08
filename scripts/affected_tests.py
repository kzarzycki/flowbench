"""The pytest targets a change touches, one per line: what `mise run test:affected` runs.

Usage: uv run --with PyYAML python scripts/affected_tests.py <base>

It runs from the project's root, on Python 3.10 or later (pytest 9's floor; below 3.11 it reads TOML with tomli,
which pytest installs there). The changed files are those that differ between the merge base of `<base>` and HEAD
and the working tree, committed or not, plus untracked files git doesn't ignore: pytest runs the working tree, so the
selection reads it, and on a clean tree that is `git diff <base>...HEAD`. They are read NUL-separated, so a path
with a space stays one path; a base git can't diff against fails the run. Where it can't tell exactly which tests a
change touches, it selects the narrowest set it can still name, never nothing for a product change:

- A build input, which every test reads, selects the whole suite (the test roots).
- A changed test file pytest collects selects itself, by each path pytest collects it under (a symlinked directory
  gives it a second one). A changed file pytest doesn't collect (in a pruned directory, say) is not a test here.
- A nested `conftest.py` selects the test files under its directory, including those pytest reaches through a
  symlink to that directory.
- A changed file a test reads by path selects the tests whose source names its path, or its parent directory and
  file name, each quoted.
- Any other changed file selects every test file that names it: a script by its stem, another file by its file
  name. A file no test names selects the tests of its nearest directory that has some, else the whole suite.
- Prose (a `.md`) outside the non-product paths selects the sweeps, else what a file no test names selects.
- Every product change also selects the sweeps.
- A change whose every path is non-product, and read by no test, selects nothing: the output is empty and stderr
  says `0 selected: non-product`. The task then runs no test, since pytest with no target runs the whole suite.
- A selection over half the test files runs as picked: only the nightly runs the whole suite.

In a merge queue's check (`GATE_IN_QUEUE=1`), under gatekeeper.md's `select.build_inputs_in_queue: floor` (the
default), a build input adds nothing itself, and a changed `uv.lock` selects the test files that import a package
whose version moved; under `full` it selects the whole suite, as outside the queue.

The rules, each with its default:

- docs/agents/gatekeeper.md, the `select:` block of its `## Policy`, keys the pack's gatekeeper also reads and
  checks: `build_inputs` (default pyproject.toml, uv.lock and the root conftest.py) and `non_product` (added to
  docs/*, *CHANGELOG.md, .agents/* and .claude/*; a glob starting with `/` matches from the root, its `*` crossing
  no `/`; any other is fnmatch's, whose `*` crosses `/`).
- pyproject.toml, `[tool.affected_tests]`, the pytest rules this project owns: `test_roots` (default pytest's own
  `testpaths`, else the project's root, as pytest collects) and `sweeps` (test files or globs; default none).

The test files are listed as pytest collects them: its config file found in pytest's order, `testpaths`,
`python_files` and `norecursedirs`, `__pycache__` and virtualenv directories pruned unless `addopts` (or
PYTEST_ADDOPTS) sets `--collect-in-virtualenv`, and symlinked directories followed, as pytest follows them, with a
directory already on the walk's path skipped so a symlink cycle ends.
"""

from __future__ import annotations

import argparse
import configparser
import fnmatch
import glob
import importlib.metadata
import os
import re
import shlex
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any, NamedTuple

try:
    import tomllib
except ImportError:  # Python 3.10: pytest installs tomli there
    import tomli as tomllib  # type: ignore[no-redef]

POLICY = Path("docs/agents/gatekeeper.md")
PYPROJECT = Path("pyproject.toml")
# the runner's config, the lock and the root conftest: every test reads them
DEFAULT_BUILD_INPUTS = ("pyproject.toml", "uv.lock", "conftest.py")
# paths no product test can fail on, unless a test reads one: design notes, changelogs, an agent's config and
# vendored skills (fnmatch: `*` crosses `/`)
DEFAULT_NON_PRODUCT = ("docs/*", "*CHANGELOG.md", ".agents/*", ".claude/*")
# pytest 9.1's defaults of the two ini values (python.py, main.py): the files it collects and, replaced by a
# configured `norecursedirs`, the directories it never walks into
PYTHON_FILES = ("test_*.py", "*_test.py")
NORECURSE = ("*.egg", ".*", "_darcs", "build", "CVS", "dist", "node_modules", "venv", "{arch}")
# [tool.affected_tests]'s keys
OWN_KEYS = ("test_roots", "sweeps")


class Rules(NamedTuple):
    """The selection's rules: the test roots, build inputs, non-product globs and sweeps; what a build input selects
    in the merge queue; and the pytest settings the test files are listed by."""

    roots: list[str]
    build_inputs: list[str]
    non_product: list[str]
    sweeps: list[str]
    in_queue: str
    python_files: list[str]
    norecurse: list[str]
    in_venv: bool


def say(line: str) -> None:
    """One line on stderr naming the rule that picked a target, so a run's log shows why it ran what it did."""
    print(f"affected-tests: {line}", file=sys.stderr)


def strings(table: dict[str, Any], key: str, where: str) -> list[str] | None:
    """`table[key]` as a list of strings, None when unset; a value of another type is refused, naming it."""
    if key not in table:
        return None
    value = table[key]
    if not (isinstance(value, list) and all(isinstance(item, str) for item in value)):
        raise SystemExit(f"affected-tests: {where} `{key}` must be a list of strings")
    return value


def policy_select() -> dict[str, Any]:
    """The `select:` section of gatekeeper.md's `## Policy` YAML block; {} without the file, block or section."""
    if not POLICY.is_file():
        return {}
    try:
        import yaml
    except ImportError:
        raise SystemExit(
            "affected-tests: reading docs/agents/gatekeeper.md needs PyYAML: run it with `uv run --with PyYAML`"
        ) from None
    policy = re.search(
        r"^## Policy[ \t]*\n(.*?)(?=^## |\Z)", POLICY.read_text(), re.DOTALL | re.MULTILINE
    )
    block = (
        re.search(r"^```yaml[ \t]*\n(.*?)^```", policy[1], re.DOTALL | re.MULTILINE)
        if policy
        else None
    )
    data = yaml.safe_load(block[1]) if block else None
    select = data.get("select") if isinstance(data, dict) else None
    return select if isinstance(select, dict) else {}


def pyproject() -> dict[str, Any]:
    """pyproject.toml's tables; {} without the file."""
    return tomllib.loads(PYPROJECT.read_text()) if PYPROJECT.is_file() else {}


def own_rules() -> dict[str, Any]:
    """pyproject.toml's `[tool.affected_tests]`; a key it does not know is refused, as the gatekeeper refuses one."""
    table = pyproject().get("tool", {}).get("affected_tests", {})
    if unknown := sorted(set(table) - set(OWN_KEYS)):
        raise SystemExit(
            f"affected-tests: pyproject.toml [tool.affected_tests] has no key `{unknown[0]}`;"
            f" it knows {', '.join(OWN_KEYS)}"
        )
    return table


def ini_args(value: Any) -> list[str]:
    """An `args` value as pytest reads it (Config._getini): an ini string split by shlex, a TOML list as it is."""
    return shlex.split(value) if isinstance(value, str) else [str(item) for item in value or []]


def ini_section(name: str, section: str) -> dict[str, Any] | None:
    found = configparser.ConfigParser(interpolation=None)
    if not (Path(name).is_file() and found.read(name) and found.has_section(section)):
        return None
    return dict(found[section])


def pytest_config() -> dict[str, Any]:
    """The values of the config file pytest reads, found as pytest 9.1's findpaths does (locate_config) in the
    project's root: pytest.toml or .pytest.toml (`[pytest]`), pytest.ini or .pytest.ini (`[pytest]`, the source even
    when empty), pyproject.toml (`[tool.pytest]`, else `[tool.pytest.ini_options]`), tox.ini (`[pytest]`), setup.cfg
    (`[tool:pytest]`); {} with none."""
    for name in ("pytest.toml", ".pytest.toml"):
        if Path(name).is_file():
            return tomllib.loads(Path(name).read_text()).get("pytest") or {}
    for name in ("pytest.ini", ".pytest.ini"):
        if Path(name).is_file():
            return ini_section(name, "pytest") or {}
    tool = pyproject().get("tool", {}).get("pytest", {})
    native = {key: value for key, value in tool.items() if key != "ini_options"}
    if native or isinstance(tool.get("ini_options"), dict):
        return native or tool["ini_options"]
    for name, section in (("tox.ini", "pytest"), ("setup.cfg", "tool:pytest")):
        if (found := ini_section(name, section)) is not None:
            return found
    return {}


def repo_path(path: str) -> str | None:
    """`path` as git names it, relative to the project's root (`./tests` and `tests/` are `tests`, `.` the root);
    an absolute path inside the project made relative, None for one outside it."""
    given = Path(path)
    if given.is_absolute():
        try:
            given = given.resolve().relative_to(Path.cwd().resolve())
        except ValueError:
            return None
    normal = os.path.normpath(given.as_posix()).replace(os.sep, "/")
    return None if normal == ".." or normal.startswith("../") else normal


def expand(entries: list[str], literal: bool) -> list[str]:
    """Test roots as pytest expands `testpaths` (Config._decide_args: `sorted(glob.iglob(entry, recursive=True))`
    each), in git's path space; with `literal`, an entry with no wildcard is kept though it matches nothing."""
    roots: dict[str, None] = {}
    for entry in entries:
        found = sorted(glob.iglob(entry, recursive=True))
        if not found and literal and not glob.has_magic(entry):
            found = [entry]
        roots.update(dict.fromkeys(r for r in map(repo_path, found) if r is not None))
    return list(roots)


def under(path: str, root: str) -> bool:
    """Whether `path` (as git names it) is `root` or below it; everything is below the root `.`."""
    return root == "." or path == root or path.startswith(f"{root}/")


def rules() -> Rules:
    """The selection's rules, from gatekeeper.md's `select`, pyproject.toml's `[tool.affected_tests]` and pytest's own
    config, each with the default the module docstring names."""
    select, own, config = policy_select(), own_rules(), pytest_config()
    where = "docs/agents/gatekeeper.md select:"
    roots = strings(own, "test_roots", "pyproject.toml [tool.affected_tests]")
    addopts = [*ini_args(config.get("addopts")), *shlex.split(os.environ.get("PYTEST_ADDOPTS", ""))]
    build_inputs = strings(select, "build_inputs", where)
    in_queue = select.get("build_inputs_in_queue", "floor")
    if in_queue not in ("floor", "full"):
        raise SystemExit(f"affected-tests: {where} `build_inputs_in_queue` must be floor or full")
    return Rules(
        # no roots: pytest's testpaths, and where they match nothing the directory it runs in (Config._decide_args)
        roots=(roots and expand(roots, literal=True))
        or expand(ini_args(config.get("testpaths")), literal=False)
        or ["."],
        # an empty list is the project's own rule (no build input), not an unset one
        build_inputs=list(DEFAULT_BUILD_INPUTS) if build_inputs is None else build_inputs,
        non_product=list(
            dict.fromkeys([*DEFAULT_NON_PRODUCT, *(strings(select, "non_product", where) or [])])
        ),
        sweeps=strings(own, "sweeps", "pyproject.toml [tool.affected_tests]") or [],
        in_queue=in_queue,
        python_files=ini_args(config["python_files"])
        if "python_files" in config
        else list(PYTHON_FILES),
        norecurse=ini_args(config["norecursedirs"])
        if "norecursedirs" in config
        else list(NORECURSE),
        # ponytail: of addopts only this flag is read; another that widens collection (`-o python_files=…`,
        # `--doctest-modules`) is not, so add it here the first time a project sets one
        in_venv="--collect-in-virtualenv" in addopts,
    )


def fnmatch_ex(pattern: str, path: Path) -> bool:
    """pytest's _pytest.pathlib.fnmatch_ex on an absolute path: a pattern with no `/` matches the file name, any
    other the whole path, `*/`-prefixed when it is relative."""
    if "/" not in pattern:
        return fnmatch.fnmatch(path.name, pattern)
    return fnmatch.fnmatch(path.as_posix(), pattern if os.path.isabs(pattern) else f"*/{pattern}")


def pruned(folder: Path, r: Rules) -> bool:
    """Whether pytest's pytest_ignore_collect skips `folder`, a directory below a root: `__pycache__`, a virtualenv
    (`pyvenv.cfg` or `conda-meta/history`, _in_venv) unless `--collect-in-virtualenv`, or a `norecursedirs` match."""
    if folder.name == "__pycache__":
        return True
    venv = (folder / "pyvenv.cfg").is_file() or (folder / "conda-meta" / "history").is_file()
    if venv and not r.in_venv:
        return True
    return any(fnmatch_ex(pattern, folder.absolute()) for pattern in r.norecurse)


def collects(path: Path, r: Rules) -> bool:
    """Whether pytest collects the `.py` file `path` as a test module (pytest_collect_file: `python_files`); never a
    conftest.py, which pytest loads as a plugin whatever `python_files` matches (`*test*.py`, `*.py`)."""
    return (
        path.suffix == ".py"
        and path.name != "conftest.py"
        and any(fnmatch_ex(p, path.absolute()) for p in r.python_files)
    )


def walk(folder: Path, r: Rules, seen: frozenset[str]) -> Iterator[Path]:
    """The files pytest collects below `folder`, a directory pytest walks into. It follows a symlinked directory as
    pytest's Dir.collect does (`is_dir()` follows links); `seen`, the real paths of the walk's path, skips a directory
    already on it, which pytest would walk forever."""
    for entry in sorted(os.scandir(folder), key=lambda e: e.name):
        path = Path(entry.path)
        if entry.is_dir():
            real = os.path.realpath(path)
            if real not in seen and not pruned(path, r):
                yield from walk(path, r, seen | {real})
        elif entry.is_file() and collects(path, r):
            yield path


def test_files(r: Rules) -> list[Path]:
    """The test files under the roots as pytest collects them: a root that is a file as it is (an initial path);
    below a root directory every file walk() lists, each once."""
    found: dict[Path, None] = {}
    for root in r.roots:
        base = Path(root)
        if base.is_file():
            found.setdefault(base)
        elif base.is_dir():
            found.update(dict.fromkeys(walk(base, r, frozenset({os.path.realpath(base)}))))
    return list(found)


def sweep_files(globs: list[str]) -> list[str]:
    """The test files the sweep globs name, from the project's root; a path with no wildcard as it is."""
    out: set[str] = set()
    for pattern in globs:
        out |= (
            {p.as_posix() for p in Path().glob(pattern)} if glob.has_magic(pattern) else {pattern}
        )
    return sorted(out)


def git(*args: str) -> str | None:
    """git's output, None when it fails."""
    done = subprocess.run(["git", *args], capture_output=True, text=True, check=False)
    return done.stdout if done.returncode == 0 else None


def changed(base: str) -> tuple[str, list[str]] | None:
    """The merge base of `base` and HEAD, and the paths that differ between it and the working tree plus the
    untracked files git doesn't ignore, NUL-separated (`-z`) so a path with a space or a newline stays one path;
    None when git can't diff against `base`."""
    if not (merge := (git("merge-base", base, "HEAD") or "").strip()):
        return None
    diff = git("diff", "-z", "--name-only", "--no-renames", merge)
    untracked = git("ls-files", "-z", "--others", "--exclude-standard")
    if diff is None or untracked is None:
        return None
    return merge, list(dict.fromkeys(path for path in (diff + untracked).split("\0") if path))


def queue_build_inputs(r: Rules) -> str:
    """`floor` or `full`: what a build input selects. `full` outside a merge queue's check; inside it (GATE_IN_QUEUE=1)
    gatekeeper.md's `select.build_inputs_in_queue`, `floor` when unset."""
    return r.in_queue if os.environ.get("GATE_IN_QUEUE") == "1" else "full"


def locked(text: str | None) -> dict[str, str]:
    """The package versions a `uv.lock` text pins; empty with no lock or one that isn't TOML."""
    try:
        data = tomllib.loads(text or "")
    except tomllib.TOMLDecodeError:
        return {}
    return {p["name"]: p.get("version", "") for p in data.get("package", []) if "name" in p}


def import_names(package: str) -> set[str]:
    """The names a package is imported by, from the top-level modules its installed distribution provides (`pyyaml` is
    imported as `yaml`). Empty when no installed distribution provides one: the name is not known."""
    wanted = re.sub(r"[-_.]+", "-", package).lower()
    return {
        module
        for module, dists in importlib.metadata.packages_distributions().items()
        if any(re.sub(r"[-_.]+", "-", dist).lower() == wanted for dist in dists)
    }


def lock_floor(base: str, tests: list[Path], sources: dict[Path, str]) -> set[str] | None:
    """The test files that import a package `uv.lock` adds, removes or moves to another version between `base` and
    the working tree; None when a moved package maps to no import name (not installed here), since the floor can't
    tell what imports it."""
    lock = Path("uv.lock")
    before, after = (
        locked(git("show", f"{base}:uv.lock")),
        locked(lock.read_text() if lock.is_file() else None),
    )
    moved = sorted(
        name for name in before.keys() | after.keys() if before.get(name) != after.get(name)
    )
    picked: set[str] = set()
    for package in moved:
        if not (names := import_names(package)):
            say(f"uv.lock: {package} maps to no import name: the whole suite")
            return None
        for name in names:
            use = re.compile(rf"^\s*(?:import|from)\s+{re.escape(name)}\b", re.MULTILINE)
            picked |= {str(t) for t in tests if use.search(sources[t])}
    say(f"uv.lock moved {len(moved)} packages: {len(picked)} test files import them")
    return picked


QUOTE = "[\"'/]"


def reads(path: str, text: str) -> bool:
    """Whether a test's source names `path` as a file it reads: its whole path, or its parent directory and its file
    name each as a quoted string or a path segment (`GUIDE / "intro.md"` beside `"guide"`)."""
    if path in text:
        return True
    parent, name = Path(path).parent.name, Path(path).name
    if not parent:
        return False
    return all(re.search(f"{QUOTE}{re.escape(word)}{QUOTE}", text) for word in (name, parent))


def home_tests(path: str, tests: list[Path], roots: list[str]) -> tuple[str, list[str]]:
    """The tests of the package or directory nearest `path` that has any: walking up from its directory, the first of
    `<dir>/tests` or `<dir>` itself, under a test root, that holds a test file; with none, every test file. The
    fallback for a file no test names, since a change nothing names is not one nothing depends on."""
    parts = Path(path).parts[:-1]
    for depth in range(len(parts), -1, -1):
        here = "/".join(parts[:depth])
        for root in (f"{here}/tests" if here else "tests", here):
            inside = root and any(under(root, r) for r in roots)
            if inside and (found := [str(t) for t in tests if under(t.as_posix(), root)]):
                return root, found
    return "the test roots", [str(t) for t in tests]


def matches(path: str, pattern: str) -> bool:
    """fnmatch, whose `*` crosses `/`; a glob starting with `/` is anchored at the root and matched part by part, so
    `/*.md` is a `.md` at the top level only."""
    if not pattern.startswith("/"):
        return fnmatch.fnmatch(path, pattern)
    parts, pieces = path.split("/"), pattern[1:].split("/")
    return len(parts) == len(pieces) and all(
        fnmatch.fnmatch(part, piece) for part, piece in zip(parts, pieces, strict=True)
    )


def targets(files: list[str], base: str, r: Rules) -> list[str]:
    """The pytest targets for the change `files` since `base` (the merge base): the narrowest set the rules above can
    name. A changed path is matched against the test files by its real path too, since pytest reaches a file through
    a symlinked directory under a path git never names."""
    inputs = [f for f in files if any(fnmatch.fnmatch(f, g) for g in r.build_inputs)]
    if inputs and queue_build_inputs(r) == "full":
        say(f"{inputs[0]}: a build input, which every test reads: the whole suite")
        return list(r.roots)
    files = [f for f in files if f not in inputs]
    tests = test_files(r)
    sources = {t: t.read_text(errors="ignore") for t in tests}
    reals = {t: os.path.realpath(t) for t in tests}
    picked: set[str] = set()
    # a changed path some test can fail on: only a change with none selects zero
    product = bool(inputs)
    if inputs:
        if "uv.lock" in inputs:
            if (floor := lock_floor(base, tests, sources)) is None:
                return list(r.roots)
            picked |= floor
        say(f"{inputs[0]}: a build input: the floor, the whole suite runs after the merge")
    for f in files:
        path = Path(f)
        if by_path := {str(t) for t, text in sources.items() if reads(f, text)}:
            say(f"{f}: {len(by_path)} test files read it by path")
            picked |= by_path
            product = True
        if as_tests := sorted(str(t) for t, real in reals.items() if real == os.path.realpath(f)):
            picked.update(as_tests)
            product = True
            say(f"{f}: a changed test, collected as {' '.join(as_tests)}")
        elif path.name == "conftest.py":  # a nested one: the root's is a build input
            here, there = path.parent.as_posix(), os.path.realpath(path.parent)
            setup = [
                str(t)
                for t in tests
                if under(t.as_posix(), here) or reals[t].startswith(there + os.sep)
            ]
            say(f"{f}: test setup: the {len(setup)} test files under {here}")
            picked.update(setup)
            product = True
        elif any(matches(f, g) for g in r.non_product):
            named = (
                set()
                if path.suffix == ".md"
                else {str(t) for t, text in sources.items() if path.name in text}
            )
            picked |= named
            product = product or bool(named)
            if not (named or by_path):
                say(f"{f}: non-product, and no test reads it")
        elif path.suffix == ".md":
            product = True
            say(f"{f}: prose outside select.non_product: the sweeps read it")
            if not (by_path or r.sweeps):  # nothing reads it: as a file no test names
                home, found = home_tests(f, tests, r.roots)
                say(f"{f}: no sweep or test reads it: the {len(found)} test files under {home}")
                picked.update(found)
        else:
            product = True
            needle = path.stem if path.suffix == ".py" else path.name
            named = [str(t) for t, text in sources.items() if needle in text]
            say(f"{f}: {len(named)} test files name it")
            picked.update(named)
            if not named and not by_path:
                home, found = home_tests(f, tests, r.roots)
                say(f"{f}: no test names it: the {len(found)} test files under {home}")
                picked.update(found)
    if not product:
        say("0 selected: non-product")
        return []
    picked.update(sweep_files(r.sweeps))
    return sorted(picked)


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    parser.add_argument("base", help="the commit the change is diffed against (GATE_BASE)")
    base = parser.parse_args(argv).base
    if (found := changed(base)) is None:
        say(f"git can't diff against {base}: fetch it, or run every test")
        return 1
    merge, files = found
    # an empty selection prints nothing, not an empty line
    for target in targets(files, merge, rules()):
        print(target)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
