"""Fails while apm.yml pins a pack release that apm.lock.yaml, and so the vendored skills, doesn't hold: `mise run
lint:pack-lock`.

copier update can raise the pack pin in apm.yml (the floor its files need), and a project that merged that without
re-vendoring would run the old pack against the new files. It reads the two files only, with no network. No
apm.lock.yaml means nothing is vendored yet, which this doesn't judge. A `^X.Y.Z` or `~X.Y.Z` range pin passes when the
lock holds a release of the same package whose X.Y.Z satisfies it, as npm reads the range (a -dev/-next suffix aside).
"""

import re
import sys
from pathlib import Path

if not Path("apm.lock.yaml").is_file():
    print("lint:pack-lock: no apm.lock.yaml, nothing vendored yet")
    sys.exit(0)
# apm.yml's pinned git dependencies: each `- git: <owner>/<repo>[/<path>]` line with the `ref:` under it.
pins, source = {}, None
for line in Path("apm.yml").read_text().splitlines():
    line = re.sub(
        r"[ \t]+#.*$", "", line
    )  # a YAML comment after the source or the ref, as the floor strips it
    found = re.fullmatch(r"\s*- git:\s*(\S+)\s*", line)
    held = re.fullmatch(
        r"\s*ref:\s*([\"']?)(\S+?)\1\s*", line
    )  # YAML's quotes, as the floor strips them
    if found:
        source = found[1]
    elif held and source:
        pins[source], source = held[2], None
    else:
        source = None
# apm.lock.yaml's top-level dependencies: the repo_url, virtual_path and resolved_ref of each `- repo_url:` entry.
# ponytail: reads the lock's plain YAML lines, as agent:intake does; parse YAML if apm writes another form.
entries, entry = [], None
for line in Path("apm.lock.yaml").read_text().splitlines():
    if line.startswith("- "):
        entry = {}
        entries.append(entry)
        line = "  " + line[2:]
    elif not line.startswith("  "):
        entry = None
    found = (
        re.fullmatch(r"  (repo_url|virtual_path|resolved_ref):\s*'?([^'\s]+)'?\s*", line)
        if entry is not None
        else None
    )
    if found:
        entry[found[1]] = found[2]
locked = {
    "/".join(filter(None, (e.get("repo_url"), e.get("virtual_path")))): e
    for e in entries
    if "resolved_ref" in e
}


def holds(entry, ref):
    """Whether the locked entry is the pin: the same ref, or for a range, a release of the package that satisfies it."""
    if entry["resolved_ref"] == ref:
        return True
    pinned = re.fullmatch(r"([~^])(\d+)\.(\d+)\.(\d+)", ref)
    package = re.escape(entry.get("virtual_path", "").split("/")[0])
    release = (
        re.fullmatch(rf"{package}-v(\d+)\.(\d+)\.(\d+)(?:-dev|-next)?", entry["resolved_ref"])
        if package
        else None
    )
    if not pinned or not release:
        return False
    low, have = tuple(map(int, pinned.groups()[1:])), tuple(map(int, release.groups()))
    # npm: a caret keeps the leftmost non-zero part (^0.5.0 allows 0.5.x only), a tilde the major and minor.
    kept = 2 if pinned[1] == "~" else next((i + 1 for i, part in enumerate(low[:2]) if part), 3)
    return have >= low and have[:kept] == low[:kept]


stale = [
    f"{source} {ref} (apm.lock.yaml: {locked[source]['resolved_ref'] if source in locked else 'none'})"
    for source, ref in pins.items()
    if source not in locked or not holds(locked[source], ref)
]
for line in stale:
    print(f"lint:pack-lock: apm.yml pins {line}", file=sys.stderr)
if stale:
    sys.exit("lint:pack-lock: the vendored pack is not the pinned release; run mise run agent:sync")
print(f"lint:pack-lock: apm.lock.yaml holds every pin ({len(pins)})")
