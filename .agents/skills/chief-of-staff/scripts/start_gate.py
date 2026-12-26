#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = ["pyyaml"]
# ///
"""The start gate: whether a lead for a repo may start on a host (SKILL.md, "Start gate").

    start_gate.py check --repo <repo> --host <host> [--owner-requested] [--registry <name>] [--role <role>]
                        [--agent <agent>] [--hosts-json <file>]

Exit 0 allows the start; exit 1 refuses it and prints each reason; exit 2 is a bad values file or a host
registry that could not be read. It reads ``managers`` and ``server`` through ``cos_values`` and the host's
``capabilities`` and ``placement`` from Omnigent's host registry (``GET /v1/hosts``, ``omnigent_hosts.py``):
from ``--hosts-json`` (``{"hosts": [...]}``, what ``omnigent_agent.py hosts --json`` prints) when given, else from
the setup's ``server``. It refuses:

* a host whose ``placement`` is ``manual`` when the start is not ``--owner-requested``: such a host takes only
  starts the owner asked for;
* on a host whose ``capabilities`` include ``orchestration`` (where registries, reports and the coordinator
  checkout live), any ``verifier`` role start, and any ``agy`` / ``antigravity`` start whose role is not a
  manager's (``cos``, ``pm``, ``manager``);
* a repo in a manager's ``scope`` without that manager's registry (except a manager start): the lead must be
  recorded in the registry the manager's supervisor follows, so ``--registry`` must name it.

A setup with no ``server`` and no ``--hosts-json``, or a host the registry does not list, gets no host rule. The
gate does not measure the host: the capacity check (``omnigent_agent.py capacity``) stays the one place that
judges memory, CPU and ``max_load``. Which repo may run where is the repo's ``land.needs`` against the
host's capabilities, judged by the gatekeeper and omnigent-agents, not here.
Common options: ``--file`` (the values file), ``--home`` (the setup's home folder).
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import cos_values
import omnigent_hosts

MANAGER_ROLES = ("cos", "pm", "manager")


def _role_stem(role: str | None) -> str:
    return Path(str(role)).stem.lower() if role else ""


def _is_manager(role: str | None) -> bool:
    return _role_stem(role) in MANAGER_ROLES


def _is_verifier(role: str | None) -> bool:
    return _role_stem(role) == "verifier"


def _is_agy(agent: str | None) -> bool:
    if not agent:
        return False
    low = agent.lower()
    return low == "agy" or "antigravity" in low


def refusals(
    values: cos_values.Values,
    repo: str,
    host: str,
    owner_requested: bool = False,
    registry: str | None = None,
    role: str | None = None,
    agent: str | None = None,
    hosts: list[dict[str, Any]] | None = None,
) -> list[str]:
    """Every reason the start is refused; empty when it is allowed. ``hosts`` is the host registry's rows
    (``omnigent_hosts.rows``), None when there is none to read."""
    out: list[str] = []
    manager = _is_manager(role)
    row = omnigent_hosts.find(hosts or [], host)
    if row is not None:
        if row["placement"] == "manual" and not owner_requested:
            out.append(
                f"host {host} has placement: manual in Omnigent's host registry: it takes only starts"
                " the owner asked for (pass --owner-requested)"
            )
        if omnigent_hosts.ORCHESTRATION in row["capabilities"]:
            if _is_verifier(role):
                out.append(
                    f"host {host} has the orchestration capability: verifiers never start there"
                )
            elif _is_agy(agent) and not manager:
                out.append(
                    f"host {host} has the orchestration capability: only a manager role may start"
                    " an agy session there"
                )
    if not manager:
        for m in values.get("managers"):
            if repo in m["scope"] and registry != m["registry"]:
                out.append(
                    f"repo {repo} is managed: start it in its manager's registry {m['registry']}"
                    + (f", not {registry}" if registry else " (pass --registry)")
                )
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="Refuse a lead start the host registry or a manager's scope does not allow."
    )
    ap.add_argument("--file", help="the values file")
    ap.add_argument("--home", help="the setup's home folder")
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("check", help="exit 0 to allow the start, 1 to refuse it")
    c.add_argument("--repo", required=True)
    c.add_argument("--host", required=True)
    c.add_argument("--owner-requested", action="store_true")
    c.add_argument("--registry", help="the registry the lead will be recorded in")
    c.add_argument("--role", help="session role (e.g. lead, manager, verifier, worker)")
    c.add_argument("--agent", help="agent or harness name (e.g. antigravity-native-ui, agy)")
    c.add_argument(
        "--hosts-json",
        help='host registry rows ({"hosts": [...]}, as omnigent_agent.py hosts --json prints);'
        " default: read from the setup's server",
    )
    a = ap.parse_args(argv)
    try:
        values = cos_values.load(a.file, home=a.home)
        hosts = omnigent_hosts.rows(values.get("server"), a.hosts_json)
    except (cos_values.ValuesError, omnigent_hosts.HostsError) as e:
        print(f"start_gate: {e}", file=sys.stderr)
        return 2
    why = refusals(
        values, a.repo, a.host, a.owner_requested, a.registry, a.role, a.agent, hosts=hosts
    )
    for r in why:
        print(f"REFUSED: {r}")
    if not why:
        print(f"ALLOWED: {a.repo} on {a.host}")
    return 1 if why else 0


if __name__ == "__main__":
    sys.exit(main())
