#!/usr/bin/env python3
"""A Claude Code PreToolUse hook on Bash: the gatekeeper skill's ``push_merge_guard.py``, which refuses a ``git push`` of a clean merge of the base into a PR branch (#2602).

The guard is the gatekeeper's (stdlib only, so git's own ``pre-push`` hook runs the same file with
``--git-pre-push``); this file runs it with the same arguments and stdin through ``heavy_run_guard``'s
``run_gatekeeper_guard``, which finds it where APM installed the gatekeeper beside these hooks, so the rule is written
once. Without the gatekeeper skill it prints one stderr line and allows (exit 0), as a missing hook script does. Its
rules are in the Push guards section of the gatekeeper skill's SKILL.md.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))


def main() -> int:
    try:
        from heavy_run_guard import run_gatekeeper_guard
    except ImportError as missing:
        print(missing, file=sys.stderr)
        return 0
    return run_gatekeeper_guard("push_merge_guard")


if __name__ == "__main__":
    sys.exit(main())
