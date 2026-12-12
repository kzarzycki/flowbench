"""Omnigent's host registry (``GET /v1/hosts``) for the chief of staff's scripts.

Omnigent holds each host's generic metadata: ``capabilities`` (a list of strings such as ``os:macos`` or
``orchestration``), ``placement`` (``auto``, or ``manual``: the host takes only starts someone asked for)
and ``max_load``. The setup's cos.yml holds none of it: ``start_gate.py`` and ``hygiene.py`` read it here.

Rows come from a file a caller already holds (``{"hosts": [...]}``, what ``omnigent_agent.py hosts --json``
prints; tests pass one), else from running the installed omnigent-agents script's ``hosts --json`` against the
setup's ``server``. Each row is reduced to ``name``, ``host_id``, ``status``, ``capabilities`` (missing: ``[]``),
``placement`` (missing: ``auto``) and ``max_load`` (missing: ``None``).
"""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

HOSTS_SECONDS = 60
ORCHESTRATION = "orchestration"


class HostsError(RuntimeError):
    """The host registry could not be read; the message says where and why."""


def _row(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise HostsError(f"a host row must be a mapping, got {raw!r}")
    caps = raw.get("capabilities")
    caps = [] if caps is None else caps
    if not isinstance(caps, list) or not all(isinstance(c, str) for c in caps):
        raise HostsError(f"host {raw.get('name')!r}: capabilities must be a list of strings")
    # missing (an older server): auto; present but neither auto nor manual: refused, never read as auto
    placement = raw.get("placement")
    placement = "auto" if placement is None else placement
    if not (isinstance(placement, str) and placement in ("auto", "manual")):
        raise HostsError(
            f"host {raw.get('name')!r}: placement must be auto or manual, not {placement!r}"
        )
    return {
        "name": str(raw.get("name") or ""),
        "host_id": str(raw.get("host_id") or "").removeprefix("host_"),
        "status": raw.get("status"),
        "capabilities": list(caps),
        "placement": placement,
        "max_load": raw.get("max_load"),
    }


def parse(text: str, where: str) -> list[dict[str, Any]]:
    """The rows of ``{"hosts": [...]}`` (or a bare list) read from ``where``."""
    try:
        data = json.loads(text)
    except ValueError as e:
        raise HostsError(f"{where}: not JSON: {e}") from e
    rows = data.get("hosts") if isinstance(data, dict) else data
    if not isinstance(rows, list):
        raise HostsError(f'{where}: must be {{"hosts": [...]}} or a list of host rows')
    return [_row(r) for r in rows]


def from_file(path: str | Path) -> list[dict[str, Any]]:
    p = Path(path).expanduser()
    try:
        return parse(p.read_text(), str(p))
    except OSError as e:
        raise HostsError(f"{p}: {e}") from e


def _script() -> Path:
    """The omnigent-agents script, found the way every pack script finds a sibling skill (``_installed.py``)."""
    name = f"{__name__}_installed"
    if name not in sys.modules:
        spec = importlib.util.spec_from_file_location(
            name, Path(__file__).resolve().with_name("_installed.py")
        )
        assert spec and spec.loader
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        sys.modules[name] = module
    folder = sys.modules[name].found("omnigent-agents")
    if folder is None or not (folder / "omnigent_agent.py").is_file():
        raise HostsError("needs the `omnigent-agents` skill: install the package that ships it")
    return folder / "omnigent_agent.py"


def from_server(server: str) -> list[dict[str, Any]]:
    """The rows ``omnigent_agent.py --server <server> hosts --json`` prints."""
    cmd = [sys.executable, "-B", str(_script()), "--server", server, "hosts", "--json"]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=HOSTS_SECONDS, check=False)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise HostsError(f"Omnigent host registry at {server}: {e}") from e
    if r.returncode:
        why = (r.stderr.strip().splitlines() or [f"exit {r.returncode}"])[-1]
        raise HostsError(f"Omnigent host registry at {server}: {why}")
    return parse(r.stdout, f"Omnigent host registry at {server}")


def rows(server: str | None, file: str | Path | None = None) -> list[dict[str, Any]] | None:
    """The registry's rows: from ``file`` when given, else from ``server``; None when neither is set."""
    if file:
        return from_file(file)
    if server:
        return from_server(server)
    return None


def find(hosts: list[dict[str, Any]], host: str) -> dict[str, Any] | None:
    """The row of ``host``, by name or id (``host_<id>`` too)."""
    bare = host.removeprefix("host_")
    return next((h for h in hosts if host == h["name"] or bare == h["host_id"]), None)
