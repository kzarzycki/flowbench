# /// script
# requires-python = ">=3.11"
# dependencies = ["ruamel.yaml>=0.18"]
# ///
"""Scaffold a repo's files for one rung of the progressive adoption ladder, additively (#4598).

    init.py --rung <1|2|3|gatekeeper|solo|team> [--repo DIR] [--gate-cmd CMD] [--dry-run] [--check] [--allow-downgrade]

Writes `.gatekeeper.yml` only: rung 1 (gatekeeper) the merge check and a person's review, rung 2 (solo) the same with
`reviewed_by: either` (an agent shares the developer's login, whose own approval the forge refuses), rung 3 (team) the
risk levels and the cross-family verifier gate. The loop's own files are another package's to scaffold
(docs/progressive-adoption.md, Scaffolding a rung), since the gatekeeper reads and names none of them.

A key the repo already sets is never changed, a file's comments survive (a round-trip YAML edit), and a run at the
rung a repo is already at writes nothing. A lower rung than the repo's own, and a file that is not a YAML mapping,
refuse (exit 1) and write nothing. Exit 0 done, 1 refused, 2 bad usage.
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
    sys.exit("init.py needs ruamel.yaml: run it with `uv run init.py ...`")

RUNGS = {"1": 1, "gatekeeper": 1, "2": 2, "solo": 2, "3": 3, "team": 3}
NAMES = {1: "gatekeeper", 2: "solo", 3: "team"}
DEFAULT_GATE = "mise run check"
POLICY = ".gatekeeper.yml"

NEXT_STEPS = {
    1: [
        (
            "Wire the push guards as git's pre-push hook (stdlib only): `hold_guard.py --git-pre-push` and"
            " `push_merge_guard.py --git-pre-push`; on Claude Code the guards' hooks package wraps the same checks."
        ),
        "Branches the push guards stand down on go in `.agents/guards.yml` (`ignore_branches`).",
        (
            "A PR still needs an issue with an approved spec: set `spec.required: false` in `.gatekeeper.yml`"
            " where PRs merge without one."
        ),
    ],
    2: [
        "The loop's own files come from its own initialiser (docs/progressive-adoption.md, Scaffolding a rung).",
    ],
    3: [
        "The loop's own files come from its own initialiser (docs/progressive-adoption.md, Scaffolding a rung).",
        (
            "A cross-family verifier needs two model families among the loop's agents;"
            " with one, lower `verifier.cross_family` or drop it."
        ),
        "Rate paths and labels into the risk levels (`risk.levels[].when`) to decide what needs a go.",
    ],
}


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


def ensure(data: Any, *keys: str, value: Any) -> None:
    """Set the nested key to `value` only where it is absent: a key the repo set is the repo's."""
    for key in keys[:-1]:
        if not hasattr(data.get(key), "items"):
            if key in data:
                return  # the repo set this section to something else: leave it for `--check` to judge
            data[key] = {}
        data = data[key]
    data.setdefault(keys[-1], value)


def ensure_level(policy: Any, name: str, row: dict[str, Any]) -> None:
    """Add risk level `name` when no level carries it, and fill its absent keys when one does."""
    risk = policy.setdefault("risk", {})
    if not hasattr(risk, "items"):
        raise Refused(f"{POLICY}: `risk` is not a mapping; nothing written")
    levels = risk.get("levels")
    if levels is None:
        levels = risk["levels"] = []
    if not isinstance(levels, list):
        return
    for level in levels:
        if hasattr(level, "get") and level.get("name") == name:
            for key, value in row.items():
                level.setdefault(key, value)
            return
    levels.append({"name": name, **row})


def current_rung(root: Path) -> int:
    """The highest rung the policy already shows: 0 none, 1 a merge check, 3 a team gate (rung 2 sets no key of its own)."""
    policy = read_mapping(root / POLICY)
    if lookup(policy, "verifier", "cross_family") is not None:
        return 3
    return 1 if lookup(policy, "checks", "full") else 0


def plan(root: Path, rung: int, gate_cmd: str) -> dict[str, str]:
    """The new text of each file the rung changes, from what the repo has."""
    changes: dict[str, str] = {}

    def stage(name: str, before: Any, after: Any) -> None:
        text = dump(after)
        if before is None or text != (root / name).read_text():
            changes[name] = text

    existing = read_mapping(root / POLICY)
    policy = existing if existing is not None else yaml_loader().load("{}")
    ensure(policy, "checks", "full", value=gate_cmd)
    ensure_level(policy, "low", {"reviewed_by": "person" if rung == 1 else "either"})
    if rung == 3:
        ensure(policy, "verifier", "cross_family", value="required")
        ensure_level(policy, "low", {"merge": "gates"})
        ensure_level(policy, "high", {"label": "risk:high", "merge": "go"})
    stage(POLICY, existing, policy)

    return changes


def check(root: Path) -> int:
    """Validate the scaffolded policy with the gate's own `check setup`."""
    here = Path(__file__).resolve().parent
    failed = False
    steps = [["uv", "run", str(here / "gatekeeper.py"), "check", "setup"]]
    for command in steps:
        done = subprocess.run(command, cwd=root, capture_output=True, text=True, check=False)
        label = f"{Path(command[2]).name} {' '.join(command[3:])}"
        print(f"{'ok' if done.returncode == 0 else 'FAILED'}: {label}")
        if done.returncode:
            failed = True
            print((done.stdout + done.stderr).rstrip())
    return 1 if failed else 0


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
    changes = plan(root, rung, args.gate_cmd)
    for name, text in changes.items():
        print(f"{'would write' if args.dry_run else 'write'}: {name}")
        if not args.dry_run:
            path = root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
    if not changes:
        print(f"rung {rung} ({NAMES[rung]}): nothing to change")
    print(f"Next steps for rung {rung} ({NAMES[rung]}):")
    for step in NEXT_STEPS[rung]:
        print(f"  - {step}")
    print("Then validate: init.py --rung N --check")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--rung", required=True, choices=sorted(RUNGS, key=str.lower))
    parser.add_argument(
        "--repo", default=".", help="the repo's root (default: the current directory)"
    )
    parser.add_argument(
        "--gate-cmd", default=DEFAULT_GATE, help=f"the merge check (default: {DEFAULT_GATE!r})"
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="print the planned files, write none"
    )
    parser.add_argument(
        "--check", action="store_true", help="validate the scaffolded files, exit 1 on any error"
    )
    parser.add_argument(
        "--allow-downgrade",
        action="store_true",
        help="add a lower rung's keys to a higher-rung repo",
    )
    args = parser.parse_args(argv)
    try:
        return run(args)
    except Refused as refusal:
        print(f"refused: {refusal}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
