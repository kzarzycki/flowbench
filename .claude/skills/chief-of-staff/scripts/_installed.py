"""Where a skill that another package ships is installed: the one lookup every pack script that needs a sibling skill
uses, so the layouts it knows cannot drift between copies. Skills install separately and none may import another's,
so each skill folder whose scripts need one holds a copy beside them; all copies are identical (tests/test_packages.py).
A script loads its own folder's copy by path, since a script may be imported from anywhere and a forwarder runs before
anything of its own.

The rule: a script uses the sibling skills of the tree it runs from (an APM install, a Claude Code plugin cache entry,
a git checkout of the pack), since one install, or one commit, put them there together; Claude Code's cache under the
home directory counts only when that tree holds no copy (#4021)."""

from __future__ import annotations

import sys
from collections.abc import Iterable
from pathlib import Path

MARKETPLACE = Path(".claude-plugin") / "marketplace.json"
PLUGIN = Path(".claude-plugin") / "plugin.json"


def usable(folder: Path) -> bool:
    """A skill folder holding its SKILL.md, in no plugin version a Claude Code update has orphaned."""
    return (folder / "SKILL.md").is_file() and not (folder.parents[1] / ".orphaned_at").exists()


def newest(folders: Iterable[Path]) -> list[Path]:
    """Folders newest first: Claude Code keeps several versions of a plugin side by side in its cache."""
    return sorted(folders, key=lambda path: path.stat().st_mtime, reverse=True)


def first(folders: Iterable[Path]) -> Path | None:
    """The scripts folder of the first usable skill folder, else None."""
    return next((folder / "scripts" for folder in folders if usable(folder)), None)


def in_tree(skill: str) -> Path | None:
    """The scripts folder of `skill` in the tree this file sits in, else None. The tree is: the sibling skill folders
    (APM's one skills directory, a user-level one), the skills of the plugins beside this one's (a git checkout of the
    pack, a marketplace Claude Code loads in place, APM's `.agents/plugins/`), the native plugins APM deployed to the
    project's `.agents/plugins/`, and, in a Claude Code plugin cache entry (`<marketplace>/<plugin>/<version>/`), the
    newest version of each other plugin of its own marketplace."""
    # ponytail: the layouts APM and Claude Code use; a host with another adds its glob here.
    own = Path(__file__).resolve().parents[1]
    plugin = own.parent.parent
    root = plugin.parent
    folders = [
        own.parent / skill,
        *sorted(root.glob(f"[!.]*/skills/{skill}")),
        *sorted(root.glob(f".agents/plugins/*/skills/{skill}")),
    ]
    # a cache entry is a plugin version with no marketplace at its root: its marketplace is the folder above the plugin
    if (plugin / PLUGIN).is_file() and not (root / MARKETPLACE).is_file():
        folders += newest(root.parent.glob(f"[!.]*/[!.]*/skills/{skill}"))
    return first(folders)


def cached(skill: str) -> Path | None:
    """The scripts folder of the newest version of `skill` in Claude Code's plugin cache under the home directory
    (`<marketplace>/<plugin>/<version>/`) that no update has orphaned, else None."""
    return first(
        newest(
            (Path.home() / ".claude" / "plugins" / "cache").glob(
                f"[!.]*/[!.]*/[!.]*/skills/{skill}"
            )
        )
    )


def found(skill: str) -> Path | None:
    """The scripts folder of `skill`: its own tree's copy, else the home cache's only when the tree holds none."""
    return in_tree(skill) or cached(skill)


def installed(skill: str) -> Path:
    """The scripts folder of `skill`, as `found` finds it. Exits naming the skill to install when none holds it."""
    folder = found(skill)
    if folder is None:
        sys.exit(
            f"{Path(sys.argv[0]).name} needs the `{skill}` skill: install the package that ships it"
        )
    return folder


def checkout() -> bool:
    """Whether this file sits in a git checkout of the pack (a git tree holding the marketplace file), which can sit on
    any branch and never sees a release: what a long-lived service must not run from (#2761)."""
    root = Path(__file__).resolve().parents[4]
    return (root / ".git").exists() and (root / MARKETPLACE).is_file()
