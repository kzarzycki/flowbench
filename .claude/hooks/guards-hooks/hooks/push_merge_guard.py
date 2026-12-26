#!/usr/bin/env python3
"""A Claude Code PreToolUse hook on Bash: the guards skill's ``push_merge_guard.py``, which refuses a ``git push`` of a clean merge of the base into a PR branch (#2602).

The guard is the guards skill's (stdlib only, so git's own ``pre-push`` hook runs the same file with
``--git-pre-push``); this file runs it with the same arguments and stdin through ``poll_loop_guard``'s
``run_guard``, which finds it where APM installed the guards skill beside these hooks, so the rule is written
once. Without the guards skill it prints one stderr line and allows (exit 0), as a missing hook script does. Its
rules are in the guards skill's SKILL.md.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))


def main() -> int:
    try:
        from poll_loop_guard import run_guard
    except ImportError as missing:
        print(missing, file=sys.stderr)
        return 0
    return run_guard("push_merge_guard")


if __name__ == "__main__":
    sys.exit(main())
