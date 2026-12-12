#!/usr/bin/env python3
"""engineering-loop/scripts/job.py: forwarder to the `gatekeeper` skill's scripts/job.py.

`job.py` lives in `gatekeeper` (layer 2) so `gatekeeper` can use it when installed without `loop`,
and `loop` (layer 3, which depends on `gatekeeper`) forwards to it with the same arguments, stdio
and exit code.
"""

import runpy
import sys

# a forwarder, never a module: an import that found it took the wrong folder
if __name__ != "__main__":
    raise ImportError(f"{__file__} only forwards to another skill's script: import that script")

from _installed import installed

target = installed("gatekeeper") / "job.py"
# as if the target ran itself, so no forwarder beside this one is importable
sys.path[0] = str(target.parent)
# the target loads its own `_installed`, not this folder's
sys.modules.pop("_installed", None)
runpy.run_path(str(target), run_name="__main__")
