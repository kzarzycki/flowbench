"""Prints the check: parts this change needs, for CI's matrix: `mise run ci:parts`.

BASE_REF is the change's base, as check:secrets reads it. A part with a key in .github/check-paths.yml runs only when a
file changed since the merge base matches its filter; without a usable base (none set, as when run locally, all zeros,
or a commit the checkout lacks) every part runs. A push lists no part when a merge_group run of this workflow already
passed on its commit (ci:queued): a merge queue lands the commit it tested, so the push would repeat it; any other push,
or a failed lookup, goes by the filters. With NARROWED=true (the plan's ci:narrowed answer) the test part (TEST_PART,
default check:unit) runs as test:affected on a PR, when the project has that task; every other part is kept. A narrowed
push lists no part. In GitHub Actions it also writes the list to the step's output and summary. Standard library only.
"""

import json
import os
import re
import subprocess
import sys
from pathlib import Path

tasks = subprocess.run(["mise", "tasks", "ls", "--json"], stdout=subprocess.PIPE, check=True).stdout
# A mise monorepo root lists its own tasks as //:<task>, and CI runs them by the bare name.
names = [t["name"].removeprefix("//:") for t in json.loads(tasks)]
parts = sorted(name for name in names if name.startswith("check:") and name != "check:all")
paths = Path(".github/check-paths.yml")
# The project version alone may change in these files: a release bump is no change to test.
VERSION_FILES = ("pyproject.toml", "uv.lock", "package.json", "package-lock.json")
GLOB = {"**/": "(?:.*/)?", "/**": "/.*", "**": ".*", "*": "[^/]*"}


def git(*args):
    return os.fsdecode(subprocess.run(["git", *args], capture_output=True, check=True).stdout)


def read_filters(text):
    # ponytail: the YAML subset this file is written in (part keys over block lists of globs, or a
    # one-line flow list); any other line fails the plan, since a misread filter would skip a part silently.
    filters, globs = {}, None
    for number, line in enumerate(text.splitlines(), 1):
        bare = re.sub(r"(^|\s)#.*", "", line).strip()
        key = re.fullmatch(r"""["']?(check:[\w:-]+)["']?\s*:(?:\s*\[(.*)\])?""", bare)
        item = re.fullmatch(r"""-\s+(["']?)(.+?)\1""", bare)
        if key and key.group(2) is not None:
            # An item is one quoted string with no comma, or a plain one that YAML reads as a string (no
            # leading * alias or & anchor, no brackets or quotes); anything else fails, nested or split lists too.
            flow = [
                re.fullmatch(r""""([^",]*)"|'([^',]*)'|([^"'\[\]&*\s][^"'\[\],]*)""", glob.strip())
                for glob in key.group(2).split(",")
                if glob.strip()
            ]
            if not all(flow):
                sys.exit(f"{paths}:{number}: a flow list item this reader cannot read: {line}")
            filters.setdefault(key.group(1), []).extend(
                next(g for g in glob.groups() if g is not None) for glob in flow
            )
            globs = None
        elif key:
            globs = filters.setdefault(key.group(1), [])
        elif item and globs is not None:
            globs.append(item.group(2))
        elif bare not in ("", "{}"):
            sys.exit(f"{paths}:{number}: neither a check: part key nor a glob under one: {line}")
    return filters


def pattern(glob):
    # ponytail: ** and * only; braces, classes and ? match themselves.
    return re.compile(
        "".join(
            GLOB.get(piece, re.escape(piece)) for piece in re.split(r"(\*\*/|/\*\*$|\*\*|\*)", glob)
        )
    )


def matches(path, globs):
    hit = [glob for glob in globs if pattern(glob.removeprefix("!")).fullmatch(path)]
    return any(not glob.startswith("!") for glob in hit) and not any(
        glob.startswith("!") for glob in hit
    )


def without_own_version(name, text):
    if name in ("pyproject.toml", "uv.lock"):
        import tomllib  # Python 3.11+; without it the file counts as changed

        data = tomllib.loads(text)
    else:
        data = json.loads(text)
    if name == "pyproject.toml":
        data.get("project", {}).pop("version", None)
    elif name == "uv.lock":
        for package in data.get("package", []):
            if {"editable", "virtual"} & set(package.get("source", {})):
                package.pop("version", None)
    else:
        data.pop("version", None)
        if name == "package-lock.json":
            data.get("packages", {}).get("", {}).pop("version", None)
    return data


def version_only(path, merge_base):
    name = path.rsplit("/", 1)[-1]
    if name not in VERSION_FILES:
        return False
    try:  # a file missing on either side or that fails to parse counts as changed
        old, new = (
            without_own_version(name, git("show", f"{rev}:{path}")) for rev in (merge_base, "HEAD")
        )
        return old == new
    except Exception:
        return False


filters = read_filters(paths.read_text()) if paths.exists() else {}
ref, changed = os.environ.get("BASE_REF", ""), None
# A branch's name, or on a push or in a merge queue a 40-hex commit (as _diff_base.part reads it).
base = ref if not ref or re.fullmatch("[0-9a-f]{40}", ref) else f"origin/{ref}"
if not base:
    print(
        "every part runs: BASE_REF is unset, so there is no base to compare with", file=sys.stderr
    )
else:
    try:
        merge_base = git("merge-base", base, "HEAD").strip()
        # --no-renames: a file moved out of a folder counts for that folder too.
        changed = [
            path
            for path in git("diff", "-z", "--no-renames", "--name-only", f"{base}...HEAD").split(
                "\0"
            )
            if path
        ]
    except subprocess.CalledProcessError:
        print(
            f"every part runs: {base} is not in this checkout or shares no history with HEAD",
            file=sys.stderr,
        )
if changed is not None:
    for path in [path for path in changed if version_only(path, merge_base)]:
        print(f"{path}: only the project version changed, not counted", file=sys.stderr)
        changed.remove(path)
run = [
    part
    for part in parts
    if part not in filters
    or changed is None
    or any(matches(path, filters[part]) for path in changed)
]
skipped = [part for part in parts if part not in run]
# ponytail: one test part, named by TEST_PART; a project with several test parts narrows each by its own task.
test_part = os.environ.get("TEST_PART") or "check:unit"
if os.environ.get("NARROWED") == "true" and os.environ.get("GITHUB_EVENT_NAME") != "pull_request":
    # a narrowed push keeps its current plan: no part, the narrowed run checks it
    run, skipped = [], []
elif os.environ.get("NARROWED") == "true" and "test:affected" in names:
    run = ["test:affected" if part == test_part else part for part in run]
queued = ""
if os.environ.get("GITHUB_EVENT_NAME") == "push":
    # Fails open: any answer but a found run leaves it empty, and the parts run.
    lookup = ["mise", "run", "--quiet", "--skip-tools", "ci:queued"]
    queued = subprocess.run(lookup, capture_output=True, text=True).stdout.strip()
if queued:
    run, skipped = [], []
print(json.dumps(run))
if queued:
    print(
        "skipped every part: a merge_group run of this workflow passed on this commit",
        file=sys.stderr,
    )
for part in skipped:
    print(f"skipped {part}: its filter in {paths} matched no changed file", file=sys.stderr)
if os.environ.get("GITHUB_OUTPUT"):
    with open(os.environ["GITHUB_OUTPUT"], "a") as out:
        out.write(f"parts={json.dumps(run)}\n")
if os.environ.get("GITHUB_STEP_SUMMARY"):
    with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as out:
        if queued:
            out.write(f"- every part: skipped, the merge queue tested this commit: {queued}\n")
        out.write("".join(f"- `{part}`: runs\n" for part in run))
        out.write(
            "".join(f"- `{part}`: skipped, its path filter matched no change\n" for part in skipped)
        )
