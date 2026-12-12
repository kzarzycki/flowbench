#!/usr/bin/env -S uv run -q --script
# /// script
# requires-python = ">=3.9"
# dependencies = ["PyYAML==6.0.3"]
# ///
"""Issue Form sync (github-tracker): keep the `component` and `category` dropdowns of .github/ISSUE_TEMPLATE/*.yml
equal to .gatekeeper.yml's `tracker:`'s components and categories.

    uv run scripts/issue_forms.py (--sync | --check) [--root <dir>]

Run in the project's checkout (`--root` names another). A form opts in by a dropdown's field id: `id: component`
gets the tracker's components as `area:*` labels, sorted; `id: category` gets the loop's four kinds (`kind:bug`,
`kind:enhancement`, `kind:chore`, `kind:documentation`) and then the tracker's extra categories as `kind:*` labels,
sorted. A file with no `body:` list, such as `config.yml`, and every other field are left alone.

`--sync` rewrites only the managed `options:` lists, line by line, so the rest of the file keeps its comments and
layout, and an option's own comment moves with it. A flow list (`options: [...]`, on one line or several) becomes a
block list, and an option that reads as a mapping or a list is replaced. The list's lines are found from PyYAML's own
parse (its node marks), so a flow list's quotes, nesting and lines read as YAML reads them. It re-reads each rewritten
file and refuses to write one that does not parse, or that reads back as anything but the form with its managed
options made the listed ones. A second run changes nothing. `--check` writes nothing and exits 1 naming each
drifting form, field and option, else 0. Both exit 0 when there is no .github/ISSUE_TEMPLATE/, and 1 when a
managed dropdown has no tracker file or nothing to list. github.md, Issue Forms, is its manual.
"""

from __future__ import annotations

import argparse
import copy
import json
import re
import sys
from pathlib import Path
from typing import Any

import yaml

# importing gatekeeper.py would cache its bytecode in the installed skill folder, an untracked change there
sys.dont_write_bytecode = True

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _installed import installed

sys.path.insert(0, str(installed("gatekeeper")))
from gatekeeper import (
    CATEGORIES,
    POLICY,
    Refused,
    qualified,
    split_policy,
    toplevel,
    tracker_settings,
)

FORMS = Path(".github/ISSUE_TEMPLATE")
# the field id a dropdown opts in by, and the tracker section it lists
MANAGED = {"component": "components", "category": "categories"}
# the loop's kinds (gatekeeper.py's CATEGORIES), first in a category dropdown, in the order labels.py lists them
DEFAULT_KINDS = ["kind:bug", "kind:enhancement", "kind:chore", "kind:documentation"]
assert set(DEFAULT_KINDS) == CATEGORIES
ITEM = re.compile(r"^(\s*)-(?:\s+(.*))?$")


def wanted(tracker: str | None) -> dict[str, list[str]]:
    """Each managed field id's options, from the tracker's settings; none at all without a `tracker:` section."""
    if (
        tracker is None
    ):  # nothing says which options are the repo's, so every managed dropdown is refused
        return {"component": [], "category": []}
    found = tracker_settings(tracker)
    areas = sorted({qualified("component", name) for name in found.get("components", {})})
    extra = {qualified("category", name) for name in found.get("categories", {})} - set(
        DEFAULT_KINDS
    )
    return {"component": areas, "category": DEFAULT_KINDS + sorted(extra)}


def managed(data: Any) -> dict[str, list[Any]]:
    """The form's managed dropdowns, each field id's options as parsed; none for a file with no body list."""
    if not isinstance(data, dict) or not isinstance(data.get("body"), list):
        return {}
    found = {}
    for field in data["body"]:
        if (
            isinstance(field, dict)
            and field.get("type") == "dropdown"
            and field.get("id") in MANAGED
        ):
            found[field["id"]] = list((field.get("attributes") or {}).get("options") or [])
    return found


def indent(line: str) -> int:
    return len(line) - len(line.lstrip(" "))


def scalar(text: str) -> str:
    """An option as YAML writes it in a block list: plain where it reads back the same, else JSON-quoted."""
    try:
        if yaml.safe_load(f"- {text}") == [text]:
            return text
    except yaml.YAMLError:
        pass
    return json.dumps(text)


def value(text: str) -> Any:
    """A list item's value, its trailing comment dropped."""
    try:
        found = yaml.safe_load(f"- {text}")
    except yaml.YAMLError:
        return text
    return found[0] if isinstance(found, list) and found else text


def trailing(text: str) -> str:
    """An item's own comment (`  # ...`), kept with it through a rewrite."""
    match = re.search(r"\s+#.*$", text)
    return match[0] if match and value(text[: match.start()]) == value(text) else ""


def entry(node: yaml.Node | None, key: str) -> tuple[yaml.Node, yaml.Node] | None:
    """A mapping node's key and value nodes for `key`, None when `node` is no mapping or lacks it."""
    if not isinstance(node, yaml.MappingNode):
        return None
    return next(
        ((k, v) for k, v in node.value if isinstance(k, yaml.ScalarNode) and k.value == key), None
    )


def options_span(text: str, field_id: str) -> tuple[int, int, int, str] | None:
    """The managed field's `options:` line, the end of its list (exclusive), its items' indent and the comment its
    opening line keeps, from the marks of PyYAML's own parse, so a flow list's quotes, nesting and lines are
    read as YAML reads them; None where the form has no such field."""
    lines = text.split("\n")
    body = entry(yaml.compose(text), "body")
    fields = body[1].value if body and isinstance(body[1], yaml.SequenceNode) else []
    for field in fields:
        kind, named = entry(field, "type"), entry(field, "id")
        if not (kind and named and kind[1].value == "dropdown" and named[1].value == field_id):
            continue
        found = entry((entry(field, "attributes") or (None, None))[1], "options")
        if found is None:
            return None
        key, options = found
        at, col = key.start_mark.line, key.start_mark.column
        after = lines[at][key.end_mark.column :].split(":", 1)[1]
        comment = after if after.strip().startswith("#") else ""
        if not isinstance(options, yaml.SequenceNode):  # `options:` left empty
            return at, at + 1, col + 2, comment
        # the list ends where its node does: before the next token when only indent precedes the mark (a block
        # list), else after the mark's line (a flow list's `]`, or the text's end)
        end = options.end_mark
        stop = end.line if not lines[end.line][: end.column].strip() else end.line + 1
        while stop - 1 > at and (
            not lines[stop - 1].strip() or lines[stop - 1].lstrip().startswith("#")
        ):
            stop -= 1  # blank lines and comments after the last option stay where they are
        if options.flow_style:
            tail = lines[end.line][end.column :]
            return at, stop, col + 2, tail if tail.strip().startswith("#") else ""
        return at, stop, options.start_mark.column, comment  # a block list's mark is its first `-`
    return None


def rewritten(text: str, field_id: str, options: list[str]) -> str:
    """`text` with the field's options list made `options`, every other line as it was. A comment on an item's line,
    or on full lines just above it, moves with that item; comments above the first item stay first, those after the
    last stay last."""
    lines = text.split("\n")
    span = options_span(text, field_id)
    if span is None:
        raise Refused(f"the {field_id} dropdown has no options: list this script can rewrite")
    at, stop, col, comment = span
    leading: list[str] = []
    pending: list[str] = []
    kept: dict[str, tuple[list[str], str]] = {}
    seen = False
    for line in lines[at + 1 : stop]:
        item = ITEM.match(line)
        if item and indent(line) == col:
            said = item[2] or ""
            if not seen:
                leading, pending, seen = pending, [], True
            # an option that reads as a mapping or a list matches no wanted label: it is replaced, its comments dropped
            if isinstance(option := value(said), str):
                kept[option] = (pending, trailing(said))
            pending = []
        elif line.strip().startswith("#"):
            pending.append(line)
        # anything else is a blank line or the rest of a multi-line item, which is written anew
    body = list(leading)
    for option in options:
        above, own = kept.get(option, ([], ""))
        body += [*above, f"{' ' * col}- {scalar(option)}{own}"]
    opening = lines[at].split("options:", 1)[0] + "options:" + comment
    return "\n".join([*lines[:at], opening, *body, *pending, *lines[stop:]])


def expected(data: Any, want: dict[str, list[str]]) -> Any:
    """The form as a sync must leave it: `data` with each managed dropdown's options made the listed ones and every
    other key, field and value as parsed, which the rewrite must read back as exactly."""
    data = copy.deepcopy(data)
    for field in data["body"]:
        if (
            isinstance(field, dict)
            and field.get("type") == "dropdown"
            and field.get("id") in MANAGED
        ):
            field.setdefault("attributes", {})["options"] = list(want[field["id"]])
    return data


def forms(root: Path) -> list[Path]:
    folder = root / FORMS
    return sorted([*folder.glob("*.yml"), *folder.glob("*.yaml")]) if folder.is_dir() else []


def drift(found: list[Any], want: list[str]) -> list[str]:
    missing = [option for option in want if option not in found]
    extra = [str(option) for option in found if option not in want]
    said = [f"missing {', '.join(missing)}"] if missing else []
    said += [f"unlisted {', '.join(extra)}"] if extra else []
    return said or ([f"out of order, want {', '.join(want)}"] if found != want else [])


def run(root: Path, sync: bool) -> int:
    paths = forms(root)
    # the tracker is the policy file only where it holds `tracker:` (split_policy): else no dropdown has its options
    tracker = split_policy((root / POLICY).read_text())[0] if (root / POLICY).is_file() else None
    want = wanted(tracker)
    drifted = changed = 0
    for path in paths:
        name = path.relative_to(root).as_posix()
        text = path.read_text()
        try:
            fields = managed(yaml.safe_load(text))
        except yaml.YAMLError as exc:
            print(f"{name}: not valid YAML ({exc.__class__.__name__}): fix it by hand")
            drifted += 1
            continue
        new, refused = text, False
        for field_id, found in fields.items():
            if not want[field_id]:
                print(
                    f"{name}: the {field_id} dropdown has nothing to list: {POLICY} names no {MANAGED[field_id]}"
                )
                drifted, refused = drifted + 1, True
                continue
            said = drift(found, want[field_id])
            if not said:
                continue
            if sync:
                try:
                    new = rewritten(new, field_id, want[field_id])
                except Refused as exc:
                    print(f"{name}: {exc}: nothing written, sync it by hand")
                    drifted, refused = drifted + 1, True
                    break
                print(f"{name}: synced {field_id}: {'; '.join(said)}")
            else:
                print(f"{name}: {field_id} drifts from {POLICY}: {'; '.join(said)}")
                drifted += 1
        if refused:  # a form is written whole or not at all
            continue
        if new != text:
            try:
                back = yaml.safe_load(new)
            except yaml.YAMLError:
                back = None
            if back != expected(yaml.safe_load(text), want):
                print(
                    f"{name}: the rewrite does not read back as the form with only its listed options changed:"
                    " nothing written, sync it by hand"
                )
                drifted += 1
                continue
            path.write_text(new)
            changed += 1
    if not drifted:
        print(
            f"issue forms: {len(paths)} file(s) in sync with {POLICY}"
            + (f", {changed} rewritten" if changed else "")
        )
    return 1 if drifted else 0


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--sync", action="store_true", help="rewrite the managed options lists")
    mode.add_argument("--check", action="store_true", help="exit 1 naming each drifting option")
    parser.add_argument("--root", type=Path, help="the checkout to read (default: this one)")
    args = parser.parse_args(argv)
    try:
        return run(args.root if args.root is not None else toplevel(), args.sync)
    except Refused as exc:
        print(f"issue_forms.py: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
