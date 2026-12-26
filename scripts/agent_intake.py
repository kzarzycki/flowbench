"""Turns each local edit of a deployed skill file into a patch against the pack's copy: `mise run agent:intake`.

The task's `--refresh` takes the newer compatible pack first. Its `--check` exits 1 while a drifted file has no intake
or a patch is unresolved, and else removes each dropped edit to a file the pack no longer ships (agent:sync runs it).
mise passes both flags as `usage_*` variables, and the task sets APM_PINNED to the apm version mise.toml pins.

A patch is resolved by porting it into the pack and taking that release with --refresh, or by deleting it: the next
agent:sync then restores the pack's copy, or removes a file the pack no longer ships. Standard library only.
"""

import base64
import contextlib
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

APM_PINNED = os.environ.get("APM_PINNED", "")
flags = {flag for flag in ("refresh", "check") if os.environ.get(f"usage_{flag}") == "true"}
# --check wins: agent:sync --refresh runs `agent:intake -- --check` with its own usage_refresh still set
mode = "check" if "check" in flags else "refresh" if "refresh" in flags else "intake"
INTAKE = Path(".agent-intake")
# Each line is "<sha256 of the edited file>  <path>": the edits intake has taken in.
LEDGER = INTAKE / "intaken"
# Per edited file: its bytes ("edit", base64, null for a deleted file), on disk before apm update can
# overwrite them, and the hash of what the update deployed ("deployed", null until it finished).
# Its presence means a --refresh did not finish: the next intake puts the edits back.
SAVED = INTAKE / "saved.json"


def fail(message):
    print(f"agent:intake: {message}", file=sys.stderr)
    sys.exit(1)


def scalar(text):
    if text[:1] == "'":
        return text[1:-1].replace("''", "'")
    return json.loads(text) if text[:1] == '"' else text


# The lock's deployed directories and the sha256 it records for each deployed file.
# ponytail: reads the lock's plain YAML lines; a hash line in any other form fails, parse YAML if APM writes one.
def locked():
    if not Path("apm.lock.yaml").is_file():
        return set(), {}
    deployed, hashes, section = set(), {}, None
    for line in Path("apm.lock.yaml").read_text().splitlines():
        stripped = line.lstrip(" ")
        indent = len(line) - len(stripped)
        if stripped in ("deployed_files:", "deployed_file_hashes:"):
            section, depth = stripped[:-1], indent
        elif section == "deployed_files" and indent >= depth and stripped.startswith("- "):
            deployed.add(scalar(stripped[2:]))
        elif section == "deployed_file_hashes" and indent > depth:
            match = re.fullmatch(r"(.+): sha256:([0-9a-f]{64})", stripped)
            if match is None:
                fail(f"apm.lock.yaml: cannot read the deployed file hash line {stripped!r}")
            hashes[scalar(match.group(1))] = match.group(2)
        else:
            section = None
    # A deployed directory has no hash of its own; a deployed file without one hides its edits.
    unhashed = sorted(
        path
        for path in deployed - hashes.keys()
        if not any(file.startswith(f"{path}/") for file in hashes)
    )
    if unhashed:
        fail(
            f"apm.lock.yaml records no hash for {', '.join(unhashed)}, so an edit to it cannot be told from the "
            f"pack's copy; a lock apm {APM_PINNED} writes records one"
        )
    return deployed - hashes.keys(), hashes


# An edit is a deployed file whose bytes no longer match the sha256 apm.lock.yaml records for it. The
# lock alone settles it: apm audit replays the install from apm.yml, so a ref edited ahead of the lock
# (every pack minor bump) stops its drift check, and the edits would read as none. A deployed file that is missing
# and that git ignores is no edit (#265): no commit can carry its deletion, so it is a fresh clone of a project that
# gitignores its deployed skills, and sync deploys it. A missing file git doesn't ignore stays an edit.
def drifted():
    changed = [path for path, sha in locked()[1].items() if digest(Path(path)) != sha]
    return sorted(set(changed) - ignored([path for path in changed if not os.path.lexists(path)]))


# The paths git ignores: none outside a work tree, and never a tracked one.
def ignored(paths):
    found = subprocess.run(
        ["git", "check-ignore", "-z", "--stdin"],
        input="".join(f"{path}\0" for path in paths).encode(),
        capture_output=True,
    )
    return set(found.stdout.decode().split("\0")) - {""}


# The skill root a dropped file may be removed from: one the lock deploys skill directories into
# (.claude/skills, .agents/skills), the file at least one directory below it, reached through no
# symlink. A matching hash proves the bytes, not that the path is the pack's.
def skill_root(path, roots):
    parts = Path(path).parts
    if Path(path).is_absolute() or ".." in parts:
        return None
    if any(Path(*parts[:end]).is_symlink() for end in range(1, len(parts) + 1)):
        return None
    return next(
        (
            root
            for root in roots
            if len(parts) >= len(root.parts) + 2 and parts[: len(root.parts)] == root.parts
        ),
        None,
    )


def content(path):
    return path.read_bytes() if path.is_file() else None


def digest(path):
    data = content(path)
    return "absent" if data is None else hashlib.sha256(data).hexdigest()


def ledger():
    lines = LEDGER.read_text().splitlines() if LEDGER.is_file() else []
    return {path: sha for sha, path in (line.split("  ", 1) for line in lines if line)}


def patches():
    if not INTAKE.is_dir():
        return []
    return sorted(
        patch.relative_to(INTAKE).as_posix().removesuffix(".patch")
        for patch in INTAKE.rglob("*.patch")
    )


# The drifted files, and each file a patch still holds: a release that removes a file drops it from
# the lock, so only its patch remembers the edit, against /dev/null, until it is ported or dropped.
def edited():
    return sorted(set(drifted()) | set(patches()))


def save(entries):
    INTAKE.mkdir(exist_ok=True)
    encoded = {
        path: {
            **entry,
            "edit": None if entry["edit"] is None else base64.b64encode(entry["edit"]).decode(),
        }
        for path, entry in entries.items()
    }
    staged = INTAKE / "saved.json.tmp"
    with staged.open("w") as file:
        json.dump(encoded, file)
        file.flush()
        os.fsync(file.fileno())
    os.replace(staged, SAVED)


def saved():
    if not SAVED.is_file():
        return {}
    return {
        path: {**entry, "edit": None if entry["edit"] is None else base64.b64decode(entry["edit"])}
        for path, entry in json.loads(SAVED.read_text()).items()
    }


def put(target, data):
    if data is None:
        target.unlink(missing_ok=True)
    else:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)


# Puts each saved edit back over the bytes the update deployed, and only over those: a file that
# differs from them (or whose update never finished) may hold a newer edit, so both versions stay
# on disk and saved.json stays until each is resolved.
def recover():
    entries = saved()
    conflicts = []
    for path, entry in entries.items():
        target, kept = Path(path), INTAKE / f"{path}.saved"
        if content(target) == entry["edit"]:
            pass
        elif entry["deployed"] is not None and digest(target) == entry["deployed"]:
            put(target, entry["edit"])
        elif entry.get("kept") and not kept.exists():
            pass  # its saved copy was deleted: the file as it is now wins
        else:
            if not entry.get("kept"):
                put(kept, entry["edit"] or b"")
                entry["kept"] = True
            conflicts.append(path)
            continue
        kept.unlink(missing_ok=True)
    if conflicts:
        save({path: entries[path] for path in conflicts})
        for path in conflicts:
            saved_edit = (
                f"the interrupted run's edit deletes it ({INTAKE}/{path}.saved marks it): to keep the deletion, "
                f"delete both {path} and the marker"
                if entries[path]["edit"] is None
                else f"the interrupted run's edit is {INTAKE}/{path}.saved"
            )
            print(
                f"agent:intake: {path} changed after an interrupted --refresh: the file keeps its current bytes; {saved_edit}",
                file=sys.stderr,
            )
        fail(
            "keep one version of each: put the saved edit in place of the file (or port it into the pack first), "
            "or delete the .saved file to keep the current one; then run 'mise run agent:intake' again"
        )
    SAVED.unlink(missing_ok=True)
    return list(entries)


# The pack's copy: what an install would deploy, written to a scratch root so the tree keeps its edits.
@contextlib.contextmanager
def release():
    pristine = Path(tempfile.mkdtemp(prefix="agent-intake-"))
    try:
        shutil.copy("apm.lock.yaml", pristine)
        install = subprocess.run(
            ["apm", "install", "--frozen", "--root", str(pristine)], capture_output=True, text=True
        )
        if install.returncode != 0:
            fail(
                f"could not install the pack's copy:\n{install.stdout}{install.stderr}"
                "a ref in apm.yml edited ahead of apm.lock.yaml takes 'mise run agent:intake -- --refresh'"
            )
        yield pristine
    finally:
        shutil.rmtree(pristine, ignore_errors=True)


def write_patches(paths):
    diffs = {}
    if paths:
        with release() as pristine:
            for path in paths:
                old, new = pristine / path, Path(path)
                diff = subprocess.run(
                    [
                        "diff",
                        "-u",
                        "--label",
                        f"a/{path}",
                        "--label",
                        f"b/{path}",
                        str(old) if old.is_file() else "/dev/null",
                        str(new) if new.is_file() else "/dev/null",
                    ],
                    capture_output=True,
                )
                if diff.returncode not in (0, 1):
                    fail(f"diff of {path} failed:\n{diff.stderr.decode()}")
                if diff.returncode == 1:
                    diffs[path] = diff.stdout
    # The old patches go only once every new one is in hand.
    for path in patches():
        (INTAKE / f"{path}.patch").unlink()
    LEDGER.unlink(missing_ok=True)
    for path, diff in diffs.items():
        patch = INTAKE / f"{path}.patch"
        patch.parent.mkdir(parents=True, exist_ok=True)
        patch.write_bytes(diff)
    if diffs:
        LEDGER.write_text("".join(f"{digest(Path(path))}  {path}\n" for path in diffs))
    elif not SAVED.exists():
        shutil.rmtree(INTAKE, ignore_errors=True)


def report():
    remaining = patches()
    for path in remaining:
        print(
            f"{INTAKE}/{path}.patch: port it into the pack, or delete it to drop the edit (the next agent:sync restores the pack's copy, or removes a file the pack no longer ships)"
        )
    if remaining:
        sys.exit(1)
    print("agent:intake: no unresolved patch")


if mode == "check":
    if SAVED.is_file():
        print(
            f"agent:sync: {SAVED} holds edits an interrupted 'agent:intake --refresh' saved",
            file=sys.stderr,
        )
        fail("run 'mise run agent:intake' to put them back, then port or drop each patch")
    seen = ledger()
    unseen = [path for path in drifted() if seen.get(path) != digest(Path(path))]
    for path in unseen:
        print(
            f"agent:sync: {path} differs from the pack's copy; an install would revert it",
            file=sys.stderr,
        )
    for path in patches():
        print(f"agent:sync: {INTAKE}/{path}.patch is unresolved", file=sys.stderr)
    if unseen or patches():
        fail("run 'mise run agent:intake', then port or drop each patch")
    # A dropped edit to a file the pack no longer ships: an install keeps a user-edited file it no
    # longer deploys, so sync removes it, and only while it holds the bytes intake took in.
    dropped = [path for path in seen if os.path.lexists(path)]
    roots = {Path(directory).parent for directory in locked()[0]}
    owner = {path: skill_root(path, roots) for path in dropped}
    outside = [path for path in dropped if owner[path] is None]
    for path in outside:
        print(
            f"agent:sync: {path} is in {LEDGER} but is not a file inside a deployed skill directory "
            "reached without a symlink",
            file=sys.stderr,
        )
    if outside:
        fail(
            f"sync removes nothing outside the deployed skills: take each such line out of {LEDGER}"
        )
    if dropped:
        with release() as pristine:
            dropped = [path for path in dropped if not (pristine / path).exists()]
    changed = [path for path in dropped if digest(Path(path)) != seen[path]]
    for path in changed:
        print(
            f"agent:sync: {path} changed after intake took in its dropped edit, and the pack no longer ships it",
            file=sys.stderr,
        )
    if changed:
        fail("run 'mise run agent:intake', then port or drop each patch")
    for path in dropped:
        Path(path).unlink()
        directory = Path(path).parent
        while directory != owner[path] and not any(directory.iterdir()):
            directory.rmdir()  # each emptied directory up to the skill root
            directory = directory.parent
        print(f"agent:sync: removed {path}: its edit was dropped and the pack no longer ships it")
    sys.exit(0)

if SAVED.is_file():
    print(
        f"agent:intake: put back the edits an interrupted --refresh saved: {', '.join(recover())}"
    )
edits = edited()
if mode == "refresh":
    # The patches are written once, against the release the update takes: the pack's copy of the
    # locked release cannot be installed once apm.yml's ref is ahead of the lock.
    if edits:
        save({path: {"edit": content(Path(path)), "deployed": None} for path in edits})
    # The update refills apm_modules/ with another release, so sync's stamp of the pins it holds no longer holds: without
    # this, reverting the bump makes the stamp match again and agent:sync keeps the new release's cache.
    Path("apm_modules/.installed-lock").unlink(missing_ok=True)
    try:
        updated = subprocess.run(["apm", "update", "--yes"]).returncode == 0
    except KeyboardInterrupt:
        updated = False
    entries = saved()
    if not updated:
        # This run's own update wrote the bytes on disk: put each edit back over them.
        for path, entry in entries.items():
            put(Path(path), entry["edit"])
        SAVED.unlink(missing_ok=True)
        fail("apm update failed; the edits are put back")
    for path, entry in entries.items():
        entry["deployed"] = digest(Path(path))
    if entries:
        save(entries)
        recover()
    write_patches(sorted(set(edited()) | set(entries)))
    for path in sorted(entries.keys() - set(patches())):
        print(f"resolved: the release carries the edit to {path}")
else:
    write_patches(edits)
report()
