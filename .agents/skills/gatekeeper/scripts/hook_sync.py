#!/usr/bin/env python3
"""Rewrite or drop, in one pass, every hook entry whose pack script an install moved or removed (#4113).

    python3 hook_sync.py [--root <repo>] [--check]

`apm install` deletes a hook script a package stopped shipping, or one a package rename moved
(`.claude/hooks/engineering-hooks/hooks/x.py` to `.claude/hooks/gatekeeper-hooks/hooks/x.py`), but keeps the entries that
run it in `.claude/settings.json` and `.claude/apm-hooks.json`, and a project's `.pre-commit-config.yaml` still names the
old path. A PreToolUse command whose script is gone exits 2 and so refuses every Bash call. A project's agent sync runs
this after `apm install`, so no one edits a hook entry by hand.

A pack path is one under an APM-deployed tree, `<.claude|.agents|.codex>/<hooks|skills>/<package>/<rest>`. For each
entry naming one that does not exist:

- in the two JSON files, the entry is dropped when another entry of the same event already runs the same `<rest>` from
  a package that has it (the install wrote the new entry beside the stale one) or when no package has it (pruned), and
  otherwise its path is rewritten to the one package that has it;
- in `.pre-commit-config.yaml`, the path is rewritten to the one package that has `<rest>`, and the hook item naming it
  is removed when none has it.

An entry naming no pack path, or only pack paths that exist, is left as it is, a project's own hooks among them. A
missing file is skipped, and a file it changes nothing in is not written. It prints one line per change. Exit 0 done
(with `--check`: nothing to change), 1 when `--check` finds a change to make, or a missing path has several packages
that ship `<rest>`, which it names and leaves for a person to choose. Stdlib only, Python 3.9+, so it runs before any
environment exists.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

SETTINGS = Path(".claude/settings.json")
APM_HOOKS = Path(".claude/apm-hooks.json")
PRE_COMMIT = Path(".pre-commit-config.yaml")
# a pack path, relative to the project: at the start, after a space, a quote, `=` or `./`, or after the project dir's
# variable; never inside another path, so a hook under `~/.claude/hooks/` is the user's own and left alone
PACK_PATH = re.compile(
    r"(?:^|(?<=[\s\"'=])|(?<=\./)|(?<=\$CLAUDE_PROJECT_DIR/)|(?<=\$\{CLAUDE_PROJECT_DIR\}/)"
    r"|(?<=\$CLAUDE_PROJECT_DIR\"/)|(?<=\$\{CLAUDE_PROJECT_DIR\}\"/))"
    r"((?:\.claude|\.agents|\.codex)/(?:hooks|skills)/[\w.-]+/[^\s\"';|&)]+)"
)


def candidates(root: Path, path: str) -> list[str]:
    """The paths that ship `path`'s `<rest>` from another package of its tree, sorted."""
    tree, kind, package, rest = path.split("/", 3)
    base = root / tree / kind
    if not base.is_dir():
        return []
    return sorted(
        f"{tree}/{kind}/{other.name}/{rest}"
        for other in base.iterdir()
        if other.is_dir() and other.name != package and (other / rest).is_file()
    )


def missing(root: Path, text: str) -> list[str]:
    return [p for p in dict.fromkeys(PACK_PATH.findall(text)) if not (root / p).exists()]


def rest(path: str) -> str:
    return path.split("/", 3)[3]


class Sync:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.changes: list[str] = []
        self.unresolved: list[str] = []

    def events(self, name: Path, data: object) -> None:
        """Reconcile a `{event: [{matcher, hooks: [{type, command}]}]}` map in place."""
        if not isinstance(data, dict):
            return
        for event, groups in list(data.items()):
            if not isinstance(groups, list):
                continue
            # what the live entries of this event run, by `<rest>`: a stale entry beside one of these is a duplicate
            live = {
                rest(p)
                for group in groups
                if isinstance(group, dict)
                for hook in group.get("hooks") or []
                if isinstance(hook, dict) and isinstance(hook.get("command"), str)
                for p in PACK_PATH.findall(hook["command"])
                if (self.root / p).exists()
            }
            kept_groups = []
            for group in groups:
                if not isinstance(group, dict) or not isinstance(group.get("hooks"), list):
                    kept_groups.append(group)
                    continue
                kept = []
                for hook in group["hooks"]:
                    command = hook.get("command") if isinstance(hook, dict) else None
                    gone = missing(self.root, command) if isinstance(command, str) else []
                    if not gone:
                        kept.append(hook)
                        continue
                    if hook := self.entry(name, event, hook, gone, live):
                        kept.append(hook)
                if kept:
                    group["hooks"] = kept
                    kept_groups.append(group)
                elif group["hooks"]:  # emptied here, not empty before
                    self.changes.append(f"{name}: {event}: removed a hook group left empty")
                else:
                    kept_groups.append(group)
            if kept_groups:
                data[event] = kept_groups
            elif groups:
                del data[event]
                self.changes.append(f"{name}: {event}: removed the event left with no hook")

    def entry(
        self, name: Path, event: str, hook: dict, gone: list[str], live: set[str]
    ) -> dict | None:
        """The hook rewritten to its moved scripts, or None when it is dropped."""
        command = hook["command"]
        for path in gone:
            if rest(path) in live:
                self.changes.append(
                    f"{name}: {event}: dropped {path} (another entry already runs {rest(path)})"
                )
                return None
            found = candidates(self.root, path)
            if not found:
                self.changes.append(f"{name}: {event}: dropped {path} (no package ships it)")
                return None
            if len(found) > 1:
                self.unresolved.append(
                    f"{name}: {event}: {path} is missing and {', '.join(found)} all ship it: edit the entry"
                )
                return hook
            command = command.replace(path, found[0])
            old_package, new_package = path.split("/")[2], found[0].split("/")[2]
            # the fail-open warning names the package: keep it naming the one that runs
            command = command.replace(f"{old_package}: ", f"{new_package}: ")
            self.changes.append(f"{name}: {event}: rewrote {path} -> {found[0]}")
            live.add(rest(path))  # a later stale entry for the same script is then a duplicate
        return {**hook, "command": command}

    def json_file(self, name: Path, nested: bool, check: bool) -> None:
        path = self.root / name
        if not path.is_file():
            return
        text = path.read_text()
        data = json.loads(text)
        before = len(self.changes)
        self.events(name, data.get("hooks") if nested and isinstance(data, dict) else data)
        if len(self.changes) > before and not check:
            path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n")

    def pre_commit(self, check: bool) -> None:
        path = self.root / PRE_COMMIT
        if not path.is_file():
            return
        lines = path.read_text().splitlines(keepends=True)
        before = len(self.changes)
        index = 0
        while index < len(lines):
            # a comment is no hook: a path it names is neither rewritten nor a reason to remove anything
            code, comment = split_comment(lines[index])
            gone = missing(self.root, code)
            dropped = False
            for stale in gone:
                found = candidates(self.root, stale)
                if len(found) == 1:
                    code = code.replace(stale, found[0])
                    lines[index] = code + comment
                    self.changes.append(f"{PRE_COMMIT}:{index + 1}: rewrote {stale} -> {found[0]}")
                elif found:
                    self.unresolved.append(
                        f"{PRE_COMMIT}:{index + 1}: {stale} is missing and {', '.join(found)} all ship it: edit the hook"
                    )
                elif (span := item(lines, index)) is None:
                    self.unresolved.append(
                        f"{PRE_COMMIT}:{index + 1}: {stale} is missing and no package ships it, outside a hook item"
                        " under `hooks:`: edit the file"
                    )
                else:
                    start, end = span
                    self.changes.append(
                        f"{PRE_COMMIT}:{start + 1}: removed the hook naming {stale} (no package ships it)"
                    )
                    del lines[start:end]
                    index, dropped = start, True
                    break
            if not dropped:
                index += 1
        if len(self.changes) > before and not check:
            path.write_text("".join(emptied(lines)))


def indent(line: str) -> int:
    return len(line) - len(line.lstrip(" "))


def split_comment(line: str) -> tuple[str, str]:
    """A YAML line as its code and its comment: a `#` at the line's start or after a space, outside quotes."""
    quote = ""
    for n, char in enumerate(line):
        if quote:
            quote = "" if char == quote else quote
        elif char in "\"'":
            quote = char
        elif char == "#" and (n == 0 or line[n - 1] in " \t"):
            return line[:n], line[n:]
    return line, ""


def blank(line: str) -> bool:
    return not split_comment(line)[0].strip()


def item(lines: list[str], at: int) -> tuple[int, int] | None:
    """The `[start, end)` lines of the hook item holding line `at`: from the nearest `- ` line above it, indented no
    deeper, to the next code line as shallow as that dash. None unless that item sits in a `hooks:` list, so nothing
    but a hook, never a `- repo:` block, is removed. Comment-only and blank lines never start or end an item."""
    start = at
    while start >= 0 and not (
        not blank(lines[start])
        and lines[start].lstrip(" ").startswith("- ")
        and indent(lines[start]) <= indent(lines[at])
    ):
        start -= 1
    if start < 0:
        return None
    parent = next(
        (
            lines[n]
            for n in range(start - 1, -1, -1)
            if not blank(lines[n])
            and indent(lines[n]) < indent(lines[start])
            or not blank(lines[n])
            and indent(lines[n]) == indent(lines[start])
            and not lines[n].lstrip(" ").startswith("- ")
        ),
        "",
    )
    if not re.fullmatch(r"\s*(?:- )?hooks:\s*", split_comment(parent)[0].rstrip("\n")):
        return None
    end = start + 1
    while end < len(lines) and (blank(lines[end]) or indent(lines[end]) > indent(lines[start])):
        end += 1
    # trailing comment and blank lines belong to what follows, not to the removed hook
    while end > start + 1 and blank(lines[end - 1]):
        end -= 1
    return start, end


def emptied(lines: list[str]) -> list[str]:
    """A `hooks:` key left with no item becomes `hooks: []`, which pre-commit reads as a list."""
    out = []
    for n, line in enumerate(lines):
        if re.fullmatch(r"\s*(?:- )?hooks:\s*", line.rstrip("\n")):
            key = indent(line) + (2 if line.lstrip(" ").startswith("- ") else 0)
            following = next((x for x in lines[n + 1 :] if not blank(x)), "")
            listed = bool(following) and (
                indent(following) > key
                or (indent(following) == key and following.lstrip(" ").startswith("- "))
            )
            if not listed:
                line = line.rstrip("\n") + " []\n"
        out.append(line)
    return out


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--root", type=Path, default=Path("."))
    parser.add_argument(
        "--check", action="store_true", help="change nothing; exit 1 if a change is due"
    )
    args = parser.parse_args(argv)
    sync = Sync(args.root)
    sync.json_file(SETTINGS, nested=True, check=args.check)
    sync.json_file(APM_HOOKS, nested=False, check=args.check)
    sync.pre_commit(args.check)
    for line in sync.changes:
        print(f"hook_sync: {'would: ' if args.check else ''}{line}")
    for line in sync.unresolved:
        print(f"hook_sync: {line}", file=sys.stderr)
    return 1 if sync.unresolved or (args.check and sync.changes) else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
