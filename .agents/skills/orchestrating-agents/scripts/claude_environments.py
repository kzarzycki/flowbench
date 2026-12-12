#!/usr/bin/env -S uv run -q --script
# /// script
# requires-python = ">=3.9"
# dependencies = ["PyYAML==6.0.3"]
# ///
"""orchestrating-agents/scripts/claude_environments.py: the claude.ai environments client's former path, which the `omnigent-agents` skill's scripts/claude_environments.py is now.
Kept for one release line, so a project pinned to engineering keeps its commands, in a checkout of this repo as in
an install: it runs that script with the same arguments, input and exit code, after one deprecation line on stderr.
It goes away with the release that drops engineering's dependencies on the packages split out of it."""

import runpy
import sys

# a forwarder, never a module: an import that found it took the wrong folder
if __name__ != "__main__":
    raise ImportError(f"{__file__} only forwards to another skill's script: import that script")

from _installed import installed

skill = "omnigent-agents"
target = installed(skill) / "claude_environments.py"
print(
    f"orchestrating-agents/scripts/claude_environments.py is deprecated: run the `{skill}` skill's scripts/{target.name}",
    file=sys.stderr,
)
# as if the target ran itself, so no forwarder beside this one is importable
sys.path[0] = str(target.parent)
# the target loads its own `_installed`, not this folder's
sys.modules.pop("_installed", None)
runpy.run_path(str(target), run_name="__main__")
