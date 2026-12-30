# /// script
# requires-python = ">=3.11"
# dependencies = ["ruamel.yaml>=0.18"]
# ///
"""Scaffold the loop's own files for rung 2 (solo) or 3 (team) of the adoption ladder, additively (#4598).

    init_loop.py --rung <2|3|solo|team> [--repo DIR] [--dry-run] [--check] [--allow-downgrade]

Rung 2 writes `.agents/loop.yml` (`workflow.max_passes`) and a starter `.agents/loop.md` where none exists; rung 3 adds
`backend: native` where `backend` is unset. The repo's policy, `.gatekeeper.yml`, is the gatekeeper skill's
`scripts/init.py`, which runs first (rung 1 needs no loop file at all).

A key the repo already sets is never changed, comments survive, and a run at the rung a repo is already at writes
nothing. Rung 1 and a lower rung than the repo's refuse (exit 1), as does a file that is no YAML mapping, and nothing is
written. `--check` runs the agent runner's `loop_config.py check` where a host installed it. Exit 0 done, 1 refused.
"""

from __future__ import annotations

import argparse
import io
import subprocess
import sys
from pathlib import Path
from typing import Any

try:
    from ruamel.yaml import YAML
    from ruamel.yaml.error import YAMLError
except ImportError:  # a bare `python3` without the dependency
    sys.exit("init_loop.py needs ruamel.yaml: run it with `uv run init_loop.py ...`")

RUNGS = {"2": 2, "solo": 2, "3": 3, "team": 3}
NAMES = {2: "solo", 3: "team"}
LOOP_YML = ".agents/loop.yml"
LOOP_MD = ".agents/loop.md"
DEFAULT_MAX_PASSES = 3

LOOP_MD_STARTER = """# Loop notes

What an agent running the loop here needs that no setting says. The policy is `.gatekeeper.yml`, the operational
config `.agents/loop.yml`; this machine's own notes go in the gitignored `.agents/loop.local.md`.

## Risk

Say in words why a path is critical and how to judge a finding here.
"""

NEXT_STEPS = [
    (
        "Add the loop's activation line at the top of AGENTS.md: > Before any change, read `CLAUDE.local.md` and"
        " `AGENTS.local.md` if they exist; unless `workflow.enabled: false` is set in `.agents/loop.local.yml`, load the `engineering-loop` skill."
    ),
    "Fill in `.agents/loop.md` with what agents here need that no setting says.",
]


class Refused(Exception):
    """A run that stops with exit 1 before any file is written."""


def yaml_loader() -> YAML:
    loader = YAML()
    loader.preserve_quotes = True
    loader.indent(mapping=2, sequence=4, offset=2)
    loader.width = 120
    return loader


def read_mapping(path: Path) -> Any | None:
    """The file's round-trip map, None when absent; a file that is no YAML mapping refuses."""
    if not path.exists():
        return None
    try:
        data = yaml_loader().load(path.read_text())
    except YAMLError as error:
        raise Refused(
            f"{path.name}: not readable YAML ({str(error).splitlines()[0]}); nothing written"
        )
    if data is None:
        return yaml_loader().load("{}")
    if not hasattr(data, "items"):
        raise Refused(f"{path.name}: not a YAML mapping; nothing written")
    return data


def dump(data: Any) -> str:
    out = io.StringIO()
    yaml_loader().dump(data, out)
    return out.getvalue()


def lookup(data: Any, *keys: str) -> Any:
    for key in keys:
        if not hasattr(data, "get") or key not in data:
            return None
        data = data[key]
    return data


def current_rung(root: Path) -> int:
    """The highest rung the loop's files show: 0 none, 2 a pass budget or notes, 3 a backend."""
    loop = read_mapping(root / LOOP_YML)
    if lookup(loop, "backend") is not None:
        return 3
    if (root / LOOP_MD).exists() or lookup(loop, "workflow", "max_passes") is not None:
        return 2
    return 0


def plan(root: Path, rung: int) -> dict[str, str]:
    """The new text of each file the rung changes."""
    changes: dict[str, str] = {}
    existing = read_mapping(root / LOOP_YML)
    loop = existing if existing is not None else yaml_loader().load("{}")
    workflow = loop.get("workflow")
    if workflow is None:
        loop["workflow"] = {"max_passes": DEFAULT_MAX_PASSES}
    elif hasattr(workflow, "setdefault"):
        workflow.setdefault("max_passes", DEFAULT_MAX_PASSES)
    if rung == 3:
        loop.setdefault("backend", "native")
    text = dump(loop)
    if existing is None or text != (root / LOOP_YML).read_text():
        changes[LOOP_YML] = text
    if not (root / LOOP_MD).exists():
        changes[LOOP_MD] = LOOP_MD_STARTER
    return changes


def find_loop_config(root: Path) -> Path | None:
    """The agent runner's validator where a host installed it (APM's folders), else None."""
    for base in (".agents", ".claude", ".codex"):
        found = (
            sorted((root / base).glob("**/scripts/loop_config.py"))
            if (root / base).is_dir()
            else []
        )
        if found:
            return found[0]
    return None


def check(root: Path) -> int:
    loop_config = find_loop_config(root)
    if loop_config is None:
        print("skipped: no loop_config.py installed to validate with")
        return 0
    done = subprocess.run(
        ["uv", "run", str(loop_config), "check"],
        cwd=root,
        capture_output=True,
        text=True,
        check=False,
    )
    print(f"{'ok' if done.returncode == 0 else 'FAILED'}: loop_config.py check")
    if done.returncode:
        print((done.stdout + done.stderr).rstrip())
    return 1 if done.returncode else 0


def run(args: argparse.Namespace) -> int:
    root = Path(args.repo).resolve()
    rung = RUNGS[args.rung.lower()]
    if args.check:
        return check(root)
    have = current_rung(root)
    if have > rung and not args.allow_downgrade:
        raise Refused(
            f"this repo is at rung {have} ({NAMES[have]}); rung {rung} ({NAMES[rung]}) would be a downgrade:"
            " pass --allow-downgrade to add the lower rung's keys (nothing is removed); nothing written"
        )
    changes = plan(root, rung)
    for name, text in changes.items():
        print(f"{'would write' if args.dry_run else 'write'}: {name}")
        if not args.dry_run:
            path = root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
    if not changes:
        print(f"rung {rung} ({NAMES[rung]}): nothing to change")
    print("Next steps:")
    for step in NEXT_STEPS:
        print(f"  - {step}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--rung", required=True, choices=sorted(RUNGS))
    parser.add_argument(
        "--repo", default=".", help="the repo's root (default: the current directory)"
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="print the planned files, write none"
    )
    parser.add_argument(
        "--check", action="store_true", help="validate with loop_config.py, exit 1 on any error"
    )
    parser.add_argument(
        "--allow-downgrade", action="store_true", help="add rung 2's keys to a rung 3 repo"
    )
    args = parser.parse_args(argv)
    try:
        return run(args)
    except Refused as refusal:
        print(f"refused: {refusal}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
