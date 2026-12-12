#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = ["pyyaml"]
# ///
"""The chief of staff's nightly hygiene scan (SKILL.md, "Hygiene scan").

Five checks and one list, printed as a report; the exit code is 0 only when there is nothing to
report and no host or repo went unreached.

    hygiene.py [--file <values>] [--home <dir>] [--today <date>] [--no-archive] [--json]
               [--pack <dir>] [--pack-repo <url>] [--installed-cmd <cmd>] [--checkouts <dir>]
               [--hosts-json <file>]

* ``board``: the board (``board``) is over 4 KB. It only reports: the board is the owner's, so the
  scan never rewrites it.
* ``retention``: a report in ``reports_dir`` older than 14 days that no registry or state file
  names (its lead was reaped) moves to ``<reports_dir>/archive/``, unless ``--no-archive``. A
  report any registry (the root's and each manager's) or state file still names is a live lead's
  and is never touched; when a registry cannot be read, nothing is archived.
* ``decisions``: a ``budget`` or ``parked`` entry past its end date or with none. The values file is the owner's, so it names each entry
  to drop and edits nothing.
* ``pack lag``: for each host of Omnigent's host registry (``GET /v1/hosts`` at the setup's ``server``, or
  ``--hosts-json``; ``omnigent_hosts.py``), each installed package whose version is behind the pack's latest
  release tag (``<package>-v<version>`` on ``--pack-repo``). ``--installed-cmd`` is run once per
  host with ``{host}`` replaced and prints ``{"<package>": "<version>"}`` or an ``apm.lock.yaml``
  (JSON or YAML), of which every package counts, transitive ones too. A host the registry shows
  offline is not reached; a setup with no ``server`` has no host to scan.
* ``restate``: a setup file (``CLAUDE.md``, ``AGENTS.md``, ``.agents/loop.md``, ``docs/coding-standards.md``) of a repo in
  ``hygiene.repos``, found at ``--checkouts/<name>``, or the ``## Standing decisions`` section of
  the board, or an ``AGENTS.md``/``CLAUDE.md`` in the folder of a ``managers`` entry's board,
  with a sentence copied from any Markdown file of a skill of the pack at ``--pack`` (role
  files included).
* ``not reached``: every host and repo the scan could not read, since a skipped one looks the same
  as a clean one.

Reads ``board``, ``registry``, ``managers``, ``reports_dir``, ``server``, ``budget``, ``parked`` and
``hygiene.repos`` through ``cos_values``. The retention, the
board limit and the authors are fixed (the account the scan runs as): no key sets them.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import re
import shlex
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import cos_values
import omnigent_hosts

RETENTION_DAYS = 14
BOARD_MAX_KB = 4
DEFAULT_PACK_REPO = "https://github.com/kzarzycki/agent-skills"
MIN_WORDS = 10  # a sentence of fewer words is too short to be a copied rule
SETUP_FILES = ("CLAUDE.md", "AGENTS.md")
# a repo's own loop docs: its runbook and its coding standards (#4039)
REPO_DOCS = (".agents/loop.md", "docs/coding-standards.md")


def _date(v) -> dt.date | None:
    if isinstance(v, dt.datetime):
        return v.date()
    if isinstance(v, dt.date):
        return v
    try:
        return dt.date.fromisoformat(str(v))
    except ValueError:
        return None


def _version(v: str) -> tuple[int, ...]:
    return tuple(int(x) for x in re.findall(r"\d+", v))


def _words(text: str) -> str:
    return " ".join(re.sub(r"[`*_>#\-]", " ", text).lower().split())


# board -----------------------------------------------------------------------------------------


def check_board(board: Path) -> list[str]:
    if not board.is_file():
        return []
    kb = board.stat().st_size / 1024
    # ponytail: open question 7 proposed a fixed 4 KB that only reports; open question 13 (the
    # board's section names) is not settled, so the check reads no section.
    if kb <= BOARD_MAX_KB:
        return []
    return [
        f"{board} is {kb:.1f} KB, over {BOARD_MAX_KB} KB: move finished items to a dated archive"
    ]


# retention -------------------------------------------------------------------------------------


def _registries(values: cos_values.Values) -> list[Path]:
    root = values.path("registry")
    out = [root]
    for m in values.get("managers"):
        r = Path(m["registry"]).expanduser()
        out.append(r if r.is_absolute() else root.parent / r)
    return out


def _live_text(registries: list[Path]) -> str:
    """Every registry and state file's text. A registry that exists but cannot be read raises."""
    text = []
    for reg in registries:
        for f in (reg, reg.with_suffix(".state.json")):
            if f.exists():
                text.append(f.read_text())  # a directory or an unreadable file raises OSError
    return "\n".join(text)


def check_retention(
    values: cos_values.Values, today: dt.date, *, archive: bool
) -> tuple[list[str], list[str]]:
    """(findings, archived paths). A file a registry or state names is never a candidate."""
    reports = values.path("reports_dir")
    if not reports.is_dir():
        return [], []
    try:
        live = _live_text(_registries(values))
    except OSError as e:
        return [f"retention skipped, a registry cannot be read ({e}): nothing archived"], []
    skip = {values.path("board"), values.path("registry"), values.path("decisions.file")}
    if values.file:
        skip.add(values.file.resolve())
    found, moved = [], []
    for f in sorted(reports.iterdir()):
        if not f.is_file() or f in skip or f.name.startswith("."):
            continue
        if f.suffix in (".registry",) or f.name.endswith((".state.json", ".events.jsonl")):
            continue
        age = (today - dt.datetime.fromtimestamp(f.stat().st_mtime, dt.timezone.utc).date()).days
        # ponytail: a name found anywhere in a registry or state file counts as live (a few
        # reports stay that should go, none that are live is moved).
        if age <= RETENTION_DAYS or f.name in live or str(f) in live:
            continue
        if archive:
            dest = reports / "archive" / f.name
            dest.parent.mkdir(exist_ok=True)
            if dest.exists():
                dest = dest.with_name(f"{dest.stem}.{int(f.stat().st_mtime)}{dest.suffix}")
            f.rename(dest)
            moved.append(str(dest))
            found.append(f"archived {f.name} ({age} days old, no live lead names it)")
        else:
            found.append(f"{f.name} is {age} days old and no live lead names it (would archive)")
    return found, moved


# decisions -------------------------------------------------------------------------------------


def check_decisions(values: cos_values.Values, today: dt.date) -> list[str]:
    out: list[str] = []

    def judge(label: str, until) -> None:
        d = _date(until)
        if d is None:
            out.append(f"{label}: no end date (add `until`)")
        elif d < today:
            out.append(f"{label}: ended {d}, drop it from the values file")

    budget = values.get("budget")
    if budget:
        judge("budget", budget.get("until"))
    for i, item in enumerate(values.get("parked")):
        label = f"parked[{i}]" + (f" {item.get('item')}" if isinstance(item, dict) else "")
        judge(label, item.get("until") if isinstance(item, dict) else None)
    return out


# pack lag --------------------------------------------------------------------------------------


def latest_releases(pack_repo: str) -> dict[str, str]:
    r = subprocess.run(
        ["git", "ls-remote", "--tags", "--refs", pack_repo, "*-v*"],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    if r.returncode:
        raise RuntimeError(f"git ls-remote {pack_repo}: {r.stderr.strip()}")
    best: dict[str, str] = {}
    for line in r.stdout.splitlines():
        m = re.search(r"refs/tags/(.+)-v(\d+(?:\.\d+)*)$", line)
        if m and (m[1] not in best or _version(m[2]) > _version(best[m[1]])):
            best[m[1]] = m[2]
    return best


def hosts_in_scope(
    values: cos_values.Values, hosts_json: str | None
) -> tuple[list[str], list[str]]:
    """(hosts to scan, hosts not reached): every host of Omnigent's host registry, an offline one not reached.

    No registry (no ``server``, no ``--hosts-json``) means no host to reach: the scan once fell back to the
    local hostname, which no installed command was ever given, so it always read "not reached"."""
    try:
        rows = omnigent_hosts.rows(values.get("server"), hosts_json)
    except omnigent_hosts.HostsError as e:
        return [], [f"hosts ({e})"]
    online, offline = [], []
    for h in rows or []:
        if h["name"]:
            (online if h["status"] == "online" else offline).append(h["name"])
    return sorted(set(online)), [
        f"{h} (offline in Omnigent's host registry)" for h in sorted(set(offline))
    ]


def installed_versions(out: str) -> dict | None:
    """``{package: version}`` from a JSON map, or from every package of an ``apm.lock.yaml``."""
    try:
        data = json.loads(out)
    except ValueError:
        import yaml

        try:
            data = yaml.safe_load(out)
        except yaml.YAMLError:
            return None
    if isinstance(data, dict) and isinstance(data.get("dependencies"), list):
        return {
            str(d["name"]): str(d["version"])
            for d in data["dependencies"]
            if isinstance(d, dict) and d.get("name") and d.get("version")
        }
    return data if isinstance(data, dict) else None


def check_pack_lag(
    hosts: list[str], installed_cmd: str | None, pack_repo: str
) -> tuple[list[str], list[str]]:
    """(findings, hosts not reached)."""
    if not hosts:
        return [], []
    if not installed_cmd:
        return [], list(hosts)
    try:
        latest = latest_releases(pack_repo)
    except (RuntimeError, OSError, subprocess.TimeoutExpired) as e:
        return [], [f"{h} (latest releases unreadable: {e})" for h in hosts]
    found, missed = [], []
    for host in hosts:
        try:
            r = subprocess.run(
                shlex.split(installed_cmd.replace("{host}", shlex.quote(host))),
                capture_output=True,
                text=True,
                timeout=120,
                check=False,
            )
            installed = installed_versions(r.stdout) if r.returncode == 0 else None
            if not isinstance(installed, dict):
                raise TypeError(r.stderr.strip() or "no JSON object")
        except (ValueError, TypeError, OSError, subprocess.TimeoutExpired) as e:
            missed.append(f"{host} ({e})")
            continue
        for pkg, have in sorted(installed.items()):
            want = latest.get(pkg)
            if want and _version(str(have)) < _version(want):
                found.append(f"{host}: {pkg} {have} is behind the release {want}")
    return found, missed


# restate ---------------------------------------------------------------------------------------


def pack_sentences(pack: Path) -> dict[str, str]:
    """Normalized sentence -> the skill it is from, for every long enough sentence in the pack.

    Every Markdown file of a skill counts (role files and references too), not only SKILL.md.
    """
    out: dict[str, str] = {}
    for f in sorted(pack.glob("*/skills/*/**/*.md")):
        skill = f.relative_to(pack).parts[2]
        raw = f.read_text()
        text = re.sub(r"\n\s*\n", "\n", raw.split("---", 2)[-1] if raw.startswith("---") else raw)
        for s in re.split(r"(?<=[.!?])\s+|\n", text):
            n = _words(s)
            if len(n.split()) >= MIN_WORDS:
                out.setdefault(n, skill)
    return out


def standing_decisions(board: Path) -> str:
    """The text under the board's ``## Standing decisions`` heading, up to the next ``## ``."""
    if not board.is_file():
        return ""
    m = re.search(
        r"^## Standing decisions[^\n]*\n(.*?)(?=^## |\Z)",
        board.read_text(),
        re.MULTILINE | re.DOTALL,
    )
    return m[1] if m else ""


def manager_nodes(values: cos_values.Values) -> list[Path]:
    """The folder of each manager's board: a node of the tree of coordinators."""
    root = values.path("board")
    nodes = []
    for m in values.get("managers"):
        b = Path(m["board"]).expanduser()
        nodes.append((b if b.is_absolute() else root.parent / b).parent)
    return nodes


def check_nodes(nodes: list[Path], pack: Path | None) -> list[str]:
    """Findings for a manager node's setup file that copies a sentence of the pack."""
    if pack is None or not pack.is_dir():
        return []
    rules, found = pack_sentences(pack), []
    for node in dict.fromkeys(nodes):
        for n in SETUP_FILES:
            f = node / n
            if f.is_file():
                body = _words(f.read_text())
                found += [
                    f"manager node {node.name}: {n} restates the {skill} skill: “{rule[:70]}…”"
                    for rule, skill in rules.items()
                    if rule in body
                ]
    return found


def check_restate(
    repos: list[str],
    checkouts: Path | None,
    pack: Path | None,
    board: Path | None = None,
    nodes: list[Path] | None = None,
) -> tuple[list[str], list[str]]:
    """(findings, repos not reached)."""
    found, missed = [], []
    found += check_nodes(nodes or [], pack)
    if pack is not None and pack.is_dir() and board is not None:
        body = _words(standing_decisions(board))
        for rule, skill in pack_sentences(pack).items():
            if rule in body:
                found.append(f"board: Standing decisions restate the {skill} skill: “{rule[:70]}…”")
    if not repos:
        return found, []
    if checkouts is None or pack is None or not pack.is_dir():
        return found, [f"{r} (no --checkouts and --pack to read it with)" for r in repos]
    rules = pack_sentences(pack)
    for repo in repos:
        root = checkouts / repo.rsplit("/", 1)[-1]
        if not root.is_dir():
            missed.append(f"{repo} (no checkout at {root})")
            continue
        files = [root / n for n in (*SETUP_FILES, *REPO_DOCS)]
        for f in files:
            if not f.is_file():
                continue
            body = _words(f.read_text())
            for rule, skill in rules.items():
                if rule in body:
                    found.append(
                        f"{repo}: {f.relative_to(root)} restates the {skill} skill: “{rule[:70]}…”"
                    )
    return found, missed


# main ------------------------------------------------------------------------------------------


def scan(values: cos_values.Values, args: argparse.Namespace) -> dict:
    today = _date(args.today) if args.today else dt.datetime.now(dt.timezone.utc).date()
    retention, archived = check_retention(values, today, archive=not args.no_archive)
    hosts, offline = hosts_in_scope(values, args.hosts_json)
    lag, host_miss = check_pack_lag(hosts, args.installed_cmd, args.pack_repo or DEFAULT_PACK_REPO)
    host_miss = offline + host_miss
    restate, repo_miss = check_restate(
        values.get("hygiene.repos"),
        Path(args.checkouts).expanduser() if args.checkouts else None,
        Path(args.pack).expanduser() if args.pack else None,
        values.path("board"),
        manager_nodes(values),
    )
    return {
        "board": check_board(values.path("board")),
        "retention": retention,
        "archived": archived,
        "decisions": check_decisions(values, today),
        "pack lag": lag,
        "restate": restate,
        "not reached": host_miss + repo_miss,
    }


def render(report: dict) -> str:
    out = []
    for name, items in report.items():
        if name == "archived":
            continue
        out.append(f"## {name}")
        out += [f"- {i}" for i in items] or ["- none"]
        out.append("")
    return "\n".join(out)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="The chief of staff's nightly hygiene scan.")
    ap.add_argument("--file", help="the values file")
    ap.add_argument("--home", help="the setup's home folder")
    ap.add_argument("--today", help=argparse.SUPPRESS)
    ap.add_argument("--no-archive", action="store_true", help="report old reports, move none")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--pack", help="a clone of the pack (its skills' sentences are the rules)")
    ap.add_argument("--pack-repo", help=f"where releases are tagged (default {DEFAULT_PACK_REPO})")
    ap.add_argument("--installed-cmd", help="prints a host's installed versions as JSON; {host}")
    ap.add_argument("--checkouts", help="folder holding each hygiene.repos repo's checkout")
    ap.add_argument(
        "--hosts-json",
        help='host registry rows ({"hosts": [...]}, as omnigent_agent.py hosts --json prints);'
        " default: read from the setup's server",
    )
    a = ap.parse_args(argv)
    try:
        report = scan(cos_values.load(a.file, home=a.home), a)
    except cos_values.ValuesError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    print(json.dumps(report, indent=2) if a.json else render(report))
    return int(any(v for k, v in report.items() if k != "archived"))


if __name__ == "__main__":
    sys.exit(main())
