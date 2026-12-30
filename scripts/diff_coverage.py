"""Diff coverage that leaves out each .py file whose code did not change, so a reformat does not fail it.

    python scripts/diff_coverage.py <base>    # runs diff-cover on coverage.xml against <base>; its exit code

diff-cover counts every line a formatter rewraps as changed. A file is left out when its syntax tree is the same as at
the merge base and so is what `# pragma: no cover` excludes in it, which the tree does not hold. A file with any change
to its code is measured as before, its reformatted lines included; so is a file that can't be parsed.
`mise run check:unit` and CI's Diff coverage step both call this, so they apply one rule.
"""

from __future__ import annotations

import ast
import glob
import importlib.util
import io
import os
import re
import subprocess
import sys
import tokenize
from pathlib import Path

from coverage.parser import PythonParser

PRAGMA = r"#\s*(pragma|PRAGMA)[:\s]?\s*(no|NO)\s*(cover|COVER)"


def git(*args: str) -> bytes:
    return subprocess.run(["git", *args], check=True, stdout=subprocess.PIPE).stdout


def meaning(source: bytes) -> tuple[str, int, list[int]]:
    """What must be equal for two versions of a file: the syntax tree, the number of pragmas, and which statements
    they exclude (by position in the tree, so a pragma that moved to another statement counts)."""
    tree = ast.parse(source)
    text = importlib.util.decode_source(source)
    parser = PythonParser(text=text, exclude=PRAGMA)
    parser.parse_source()
    tokens = tokenize.generate_tokens(io.StringIO(text).readline)
    pragmas = sum(t.type == tokenize.COMMENT and bool(re.search(PRAGMA, t.string)) for t in tokens)
    statements = [
        n for n in ast.walk(tree) if isinstance(n, (ast.stmt, ast.excepthandler, ast.match_case))
    ]
    excluded = [
        i for i, n in enumerate(statements) if getattr(n, "pattern", n).lineno in parser.excluded
    ]
    return ast.dump(tree), pragmas, excluded


def unchanged_files(base: str) -> list[str]:
    """The modified .py files that mean what they meant at the merge base, as paths from the repository's root."""
    merge_base = git("merge-base", base, "HEAD").decode().strip()
    root = Path(git("rev-parse", "--show-toplevel").decode().strip())
    names = git(
        "diff", "--name-only", "-z", "--no-renames", "--diff-filter=M", merge_base, "--", "*.py"
    )
    unchanged = []
    for name in filter(None, names.decode().split("\0")):
        try:
            if meaning(git("show", f"{merge_base}:{name}")) == meaning((root / name).read_bytes()):
                unchanged.append(name)
        except Exception as error:  # any parse failure: measuring is the safe answer
            print(f"diff coverage: measuring {name}, which could not be compared: {error}")
    return unchanged


def main(base: str) -> int:
    command = ["diff-cover", "coverage.xml", f"--compare-branch={base}", "--fail-under=100"]
    unchanged = unchanged_files(base)
    if unchanged:
        print("diff coverage: left out, syntax tree unchanged:", *unchanged, sep="\n  ", flush=True)
        # absolute, because diff-cover also matches a pattern against every file's basename
        command += ["--exclude", *(glob.escape(os.path.abspath(name)) for name in unchanged)]
    return subprocess.run(command, check=False).returncode


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))
