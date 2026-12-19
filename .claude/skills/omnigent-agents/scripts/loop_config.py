#!/usr/bin/env -S uv run -q --script
# /// script
# requires-python = ">=3.11"
# dependencies = ["PyYAML==6.0.3"]
# ///
"""The loop's operational config: one resolver for the `loop.yml` files, with where each value came from.

    uv run loop_config.py show   [--repo DIR] [--setup FILE] [--role ROLE [--size S] [--risk R]] [--model ID] [--effort E] [--harness H] [--env NAME]
    uv run loop_config.py check  [--repo DIR] [--setup FILE] [FILE...]
    uv run loop_config.py export [--repo DIR] [--setup FILE]

Layers, lowest first: the built-in defaults (no model id), `~/.agents/loop.yml` (the setup), `~/.agents/loop.local.yml`
(this machine), `<repo>/.agents/loop.yml` (the repo), `<repo>/.agents/loop.local.yml` (this checkout), then flags.
`setup: <file>` in the checkout's file, or `--setup`, replaces the setup file for that checkout. `show` prints the
effective config with each leaf's source, `check` validates every file strictly, the repo's .gatekeeper.yml too
(exit 1; pre-commit runs it), `export` prints the setup
file without its `host:` block or secret-looking values, for a cloud VM's `~/.agents/loop.yml`. omnigent-agents' SKILL.md has the
schema; the Python API is `load_config`, `resolve`, `for_harness`, `cloud_env`, `watched_files`, `ignored_branches` and
`branch_ignored` (`loop.ignore_branches`), and `load_gatekeeper` (the repo's .gatekeeper.yml from origin/<base>,
GATEKEEPER_SCHEMA, with `target_policy` resolving its `targets:` for a base branch).
"""

from __future__ import annotations

import argparse
import copy
import difflib
import fnmatch
import json
import math
import re
import shlex
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

HARNESSES = ("claude", "claude-cloud", "codex", "agy")
BACKENDS = ("native", "omnigent", "herdr-link")
ROLES = ("lead", "worker", "verifier", "helper")
SIZES = ("XS", "S", "M", "L", "XL")
RISKS = ("low", "medium", "high", "critical")
ATTRS = ("harness", "model", "effort", "autocompact", "tools", "session", "fallback")
# the layers, lowest first; `defaults` names no model, so with nothing set the harness's own config decides
LAYERS = ("defaults", "setup", "machine", "repo", "checkout", "flag")
DEFAULTS: dict[str, Any] = {}
SETUP_FILE = Path(".agents") / "loop.yml"
# the variable a cloud environment carries the setup's export in (base64), which the VM writes to ~/.agents/loop.yml
SNAPSHOT_VAR = "AGENTS_LOOP_YML"
LOCAL_FILE = Path(".agents") / "loop.local.yml"
# repo policy keys: they belong in the repo policy file, never in an operational loop.yml (`loop:` there holds only the
# operational keys SCHEMA's `loop` names, LOOP_OPERATIONAL)
POLICY_KEYS = (
    "spec", "levels", "loop", "land", "risk", "select", "timeouts", "breakglass", "bot", "incubating",
    "signoff", "issue_lint", "tracker", "forge", "adapters", "practice", "plan", "policy", "checks", "mutate",
    "verifier",
)  # fmt: skip
SECRET_PREFIXES = (
    "ghp_",
    "gho_",
    "ghs_",
    "ghu_",
    "ghr_",
    "github_pat_",
    "glpat-",
    "sk-",
    "xox",
    "eyJ",
    "AKIA",
)
# an untagged token: 40+ characters of base64 or hex with no hyphen, holding lower case, upper case and digits; a model
# id (`vendor/family-tier-date`) has hyphens, so a long one stays
LONG_SECRET = re.compile(r"(?=.*[a-z])(?=.*[A-Z])(?=.*[0-9])[A-Za-z0-9+/_=]{40,}")
REPO_SLUG = re.compile(r"[\w.-]+/[\w.-]+")


class ConfigError(Exception):
    """A config file that does not parse or does not validate: the message names the file and the key."""


# ── schema ─────────────────────────────────────────────────────────────────────────────────────────────────────────
# A node is a type word, a tuple of allowed words, a dict of keys, or ("map", key_check, node) / ("list", node).


def _text(where: str, value: Any) -> str | None:
    return (
        None if isinstance(value, str) and value.strip() else f"{where}: must be a non-empty string"
    )


def _size(where: str, value: Any) -> str | None:
    """A compaction window as Claude Code spells it (150000, 150k, 0.15M, a bare number up to 1000 as thousands),
    from 100k to 1M."""
    found = (
        re.fullmatch(r"(\d+(?:\.\d+)?)([kKmM]?)", str(value))
        if not isinstance(value, bool)
        else None
    )
    number = float(found[1]) if found else 0.0
    unit = found[2].lower() if found else ""
    tokens = number * (1e6 if unit == "m" else 1000 if unit == "k" or number <= 1000 else 1)
    return (
        None
        if 100_000 <= tokens <= 1_000_000
        else f"{where}: {value!r} is not a size from 100k to 1M, like 300k"
    )


PLACEMENTS = ("same machine", "CI", "auto")
# a host's static list of hosts (`placement: {hosts: [...]}`) is gone (#4040): what a host offers is its own
HOSTS_GONE = (
    "a list of hosts is gone (#4040): each host declares what it offers as Omnigent host capabilities"
    " (`~/.agents/loop.local.yml` `host.capabilities` without Omnigent) and the repo what a step needs in"
    " .gatekeeper.yml `land.needs`; write `placement: auto` for a gate or verifier on any eligible host"
)


def _placement(where: str, value: Any) -> str | None:
    """Where a gate or verifier runs: `same machine`, `CI`, or `auto` (an eligible host, chosen by its capabilities
    and capacity). The old map of `hosts` is refused, saying what replaced it."""
    if isinstance(value, str) and value in PLACEMENTS:
        return None
    if isinstance(value, dict) and "hosts" in value:
        return f"{where}: {HOSTS_GONE}"
    return f"{where}: {value!r} is not `same machine`, `CI` or `auto`"


# a capability a host offers or a step needs: `<namespace>:<name>` (os:macos, env:loop-work, tool:xcode) or a plain
# lower-case name (orchestration)
CAPABILITY = re.compile(r"[a-z][a-z0-9._-]*(?::[A-Za-z0-9._-]+)?")
CAPABILITY_FORMAT = (
    "`<namespace>:<name>` (os:macos, env:loop-work) or a plain lower-case name (orchestration)"
)


def _capabilities(where: str, value: Any) -> str | None:
    if not isinstance(value, list):
        return f"{where}: must be a list of capabilities, each {CAPABILITY_FORMAT}"
    for n, item in enumerate(value):
        if not (isinstance(item, str) and CAPABILITY.fullmatch(item)):
            return f"{where}[{n}]: {item!r} is no capability: write {CAPABILITY_FORMAT}"
    return None


def _limit(least: float, strictly: bool) -> Callable[[str, Any], str | None]:
    """A number above `least` (`strictly`) or at least it, never a bool or an infinity."""

    def check(where: str, value: Any) -> str | None:
        ok = (
            isinstance(value, (int, float))
            and not isinstance(value, bool)
            and math.isfinite(value)
            and (value > least if strictly else value >= least)
        )
        said = "a positive number" if strictly else "a number, 0 or more"
        return None if ok else f"{where}: {value!r} is not {said}"

    return check


def _globs(where: str, value: Any) -> str | None:
    """A list of non-empty branch globs (`loop.ignore_branches`)."""
    if not isinstance(value, list):
        return f"{where}: must be a list of branch globs, like [spike/*]"
    for n, item in enumerate(value):
        if not (isinstance(item, str) and item.strip()):
            return f"{where}[{n}]: {item!r} is no branch glob: write a non-empty name or glob"
    return None


def _wrapper(where: str, value: Any) -> str | None:
    """`host.heavy_wrapper`: `none` (heavy steps run with no wrapper and no host slot) or a command prefix the
    gatekeeper splits as a shell splits it, so a value it can't split is refused here, before a gate reads it."""
    if not isinstance(value, str) or not value.strip():
        return f"{where}: must be `none` or a command prefix, a non-empty string"
    if "\0" in value:
        return f"{where}: {value!r} holds a NUL byte, which no command takes"
    try:
        words = shlex.split(value)
    except ValueError as exc:
        return f"{where}: {value!r} can't be split as a command ({exc})"
    if not words or not words[0]:
        return f"{where}: {value!r} names no command to run"
    return None


# this machine's own facts (`host:`), read only from ~/.agents/loop.local.yml: what it offers, whether automatic
# placement may pick it, and its capacity limits; with Omnigent its host record says the same
HOST: dict[str, Any] = {
    "name": _text,  # in place of the hostname
    "capabilities": _capabilities,
    "placement": ("auto", "manual"),  # manual: only a run that names it
    "max_load": _limit(0, True),  # the 1-minute load average ceiling
    "min_available_mb": _limit(0, True),
    "max_swap_used_mb": _limit(0, False),
    "load_wait_seconds": _limit(0, False),
    "heavy_wrapper": _wrapper,  # `none`, or a command prefix heavy runs go under in the host slot's place
}


FALLBACK = {"harness": HARNESSES, "model": _text, "effort": _text}
ENTRY: dict[str, Any] = {
    "harness": HARNESSES,
    "model": _text,
    "effort": _text,
    "autocompact": _size,
    "tools": _text,
    "session": _text,
    "fallback": ("list", FALLBACK),
}
ROLE = {**ENTRY, "by_size": ("map", SIZES, ENTRY), "by_risk": ("map", RISKS, ENTRY)}
SCHEMA: dict[str, Any] = {
    "setup": _text,
    # the backend that starts and watches the loop's agents (orchestrating-agents)
    "backend": BACKENDS,
    "agents": {**ENTRY, **dict.fromkeys(ROLES, ROLE)},
    # where a gate or a verifier runs when no cloud worker takes it
    "placement": _placement,
    "cloud": {
        # the cloud agent workers run as (`claude-cloud`), or `none` for host workers
        "worker": _text,
        # the gate task a cloud worker runs (empty: `checks.gate` in .gatekeeper.yml)
        "gate": _text,
        # where a cloud worker's PR is verified: `worker session`, `codex thread`, or both in order
        "verifier": _text,
        "env": _text,
        "envs": ("map", REPO_SLUG, _text),
        # the environment's setup script, where it is not .agents/scripts/cloud-setup.sh
        "setup_script": _text,
    },
    # the loop's ledger: `path`, where it is not docs/ledger.md
    "ledger": {"path": _text},
    # this machine's own facts: ~/.agents/loop.local.yml only (validate refuses it in any other file)
    "host": HOST,
    # the branches the loop leaves alone (#4240): globs of branch names (`spike/*`) where the loop's own guards
    # (heavy_run_guard, push_merge_guard) stand down; the highest layer that sets the list wins, `[]` clears it
    "loop": {"ignore_branches": _globs},
}
# the operational keys a loop.yml's `loop:` may hold; every other `loop.` key is the repo policy's (.gatekeeper.yml)
LOOP_OPERATIONAL = ("ignore_branches",)


class Required(dict):
    """A map node some of whose keys must be set (`required`), as the gatekeeper's `Table` and `Rows` hold them."""

    def __init__(self, *required: str, **keys: Any) -> None:
        super().__init__(**keys)
        self.required = required


def _check(node: Any, value: Any, where: str, errors: list[str]) -> None:
    # a key with nothing after it (`agents:`) sets nothing, save `host.heavy_wrapper:`, which the gatekeeper refuses at
    # every heavy step, so `check` refuses it too
    if value is None and node is not _wrapper:
        return
    if callable(node):
        if error := node(where, value):
            errors.append(error)
    elif isinstance(node, tuple) and node[:1] == ("list",):
        if not isinstance(value, list):
            errors.append(f"{where}: must be a list")
            return
        for n, item in enumerate(value):
            if item is None:  # an empty list item (`- `, `[null]`) is no entry, never a skipped one
                errors.append(f"{where}[{n}]: must be a map, not empty")
                continue
            _check(node[1], item, f"{where}[{n}]", errors)
    elif isinstance(node, tuple) and node[:1] == ("map",):
        if not isinstance(value, dict):
            errors.append(f"{where}: must be a map")
            return
        _, keys, inner = node
        for key, item in value.items():
            if isinstance(keys, tuple) and key not in keys:
                errors.append(f"{where}.{key}: not one of {', '.join(keys)}")
            elif isinstance(keys, re.Pattern) and not keys.fullmatch(str(key)):
                errors.append(f"{where}.{key}: not an owner/repo name")
            elif inner is not None:
                _check(inner, item, f"{where}.{key}", errors)
    elif isinstance(node, tuple):
        if value not in node:
            errors.append(f"{where}: {value!r} is not one of {', '.join(node)}")
    elif isinstance(node, dict):
        if not isinstance(value, dict):
            errors.append(f"{where}: must be a map")
            return
        for key, item in value.items():
            if key not in node:
                near = difflib.get_close_matches(str(key), list(node), n=1)
                hint = f" (did you mean {near[0]}?)" if near else f" (known: {', '.join(node)})"
                errors.append(f"{where}.{key}: unknown key{hint}")
            else:
                _check(node[key], item, f"{where}.{key}", errors)
        for key in getattr(node, "required", ()):
            if value.get(key) is None:
                errors.append(f"{where}: lacks {key}")


def validate(data: Any, where: str, layer: str) -> dict[str, Any]:
    """`data` checked against the schema for a file of `layer`; a `ConfigError` lists every problem."""
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ConfigError(f"{where}: must hold a map of keys, not {type(data).__name__}")
    errors: list[str] = []
    for key, value in data.items():
        if key == "loop":
            # `loop:` here holds the operational keys alone (LOOP_OPERATIONAL); a policy one is named as such
            given = value if isinstance(value, dict) else {}
            policy = [
                k for k in given if k not in LOOP_OPERATIONAL and k in GATEKEEPER_SCHEMA["loop"]
            ]
            errors += [
                f"{where}: loop.{k} is a repo policy key: it belongs in .gatekeeper.yml, not in an operational loop.yml"
                for k in policy
            ]
            rest = {k: v for k, v in given.items() if k not in policy} if given else value
            _check(SCHEMA["loop"], rest, f"{where}: loop", errors)
        elif key in POLICY_KEYS:
            errors.append(
                f"{where}: {key} is a repo policy key: it belongs in .gatekeeper.yml, not in an operational loop.yml"
            )
        elif key == "setup" and layer != "checkout":
            errors.append(
                f"{where}: setup: is read only from <repo>/{LOCAL_FILE} (one checkout's escape hatch), never chained"
            )
        elif key == "host" and layer != "machine":
            errors.append(
                f"{where}: host: describes one machine: it belongs in ~/{LOCAL_FILE} (this machine's file),"
                f" never in a {layer} file"
            )
        elif key not in SCHEMA:
            near = difflib.get_close_matches(str(key), list(SCHEMA), n=1)
            hint = f" (did you mean {near[0]}?)" if near else f" (known: {', '.join(SCHEMA)})"
            errors.append(f"{where}: {key}: unknown key{hint}")
        else:
            _check(SCHEMA[key], value, f"{where}: {key}", errors)
    if errors:
        raise ConfigError("\n".join(errors))
    return data


# ── .gatekeeper.yml ────────────────────────────────────────────────────────────────────────────────────────────────
# The repo's gatekeeping policy, pure YAML at the repo root: checked here by key and shape (every key the gatekeeper
# reads, each with its type), and by the gatekeeper's own loader for what each value means. tests/ hold the two
# schemas to the same keys.
GATEKEEPER_FILE = Path(".gatekeeper.yml")
LEVEL_NAMES = ("low", "high", "critical")


def _bool(where: str, value: Any) -> str | None:
    return None if isinstance(value, bool) else f"{where}: {value!r} is not true or false"


def _int(where: str, value: Any) -> str | None:
    ok = isinstance(value, int) and not isinstance(value, bool)
    return None if ok else f"{where}: {value!r} is not a whole number"


def _number(where: str, value: Any) -> str | None:
    ok = isinstance(value, (int, float)) and not isinstance(value, bool)
    return None if ok else f"{where}: {value!r} is not a number"


def _strings(where: str, value: Any) -> str | None:
    ok = isinstance(value, list) and all(isinstance(v, str) and v.strip() for v in value)
    return None if ok else f"{where}: must be a list of strings"


SPEC_KINDS = ("bug", "follow-up", "sub-issue")


def _auto(where: str, value: Any) -> str | None:
    """`spec.auto`: true, false, or a list of spec kinds (SPEC_KINDS) and `paths` terms (a map holding a list of
    globs)."""
    if isinstance(value, bool):
        return None
    if isinstance(value, list) and all(
        v in SPEC_KINDS
        or (isinstance(v, dict) and list(v) == ["paths"] and not _strings("", v["paths"]))
        for v in value
    ):
        return None
    return (
        f"{where}: {value!r} is not true, false or a list of spec kinds ({', '.join(SPEC_KINDS)}) and"
        " `paths` terms"
    )


def _practice_test(where: str, value: Any) -> str | None:
    if isinstance(value, str) and value.strip():
        return None
    if isinstance(value, list) and value and all(isinstance(v, str) and v.strip() for v in value):
        return None
    return f"{where}: must be a non-empty string or a non-empty list of non-empty strings"


BOT_WAIVABLE = ("issue", "evidence")


def _bot_waive(where: str, value: Any) -> str | None:
    if bad := _strings(where, value):
        return bad
    if unknown := [name for name in value if name not in BOT_WAIVABLE]:
        return f"{where} names {', '.join(unknown)}; it may name {', '.join(BOT_WAIVABLE)}"
    return None


# what `bot.<login>.verifier` may say (gatekeeper.py's BOT_VERIFIER, #4459)
BOT_VERIFIER = ("exempt", "required", "tag-pin")


def _bot_verifier(where: str, value: Any) -> str | None:
    if value not in BOT_VERIFIER:
        return f"{where}: must be one of {', '.join(BOT_VERIFIER)}, not {value!r}"
    return None


def _command(where: str, value: Any) -> str | None:
    return _text(where, value)


GATE_STEP = Required(
    "name",
    "command",
    "where",
    name=_text,
    command=_command,
    where=("any", "host", "linux"),
    paths=_strings,
    on_demand=_bool,
    select=_text,
)
NAMES = ("map", None, _text)
GATEKEEPER_SCHEMA: dict[str, Any] = {
    "checks": {
        "gate": _command,
        "steps": ("list", GATE_STEP),
        "machine_exit": _int,
        "required": _strings,
        "affected": _command,
        "report": _text,
        "cost": Required("cores", "gb", cores=_number, gb=_number, reserve_gb=_number),
        "acceptance": {
            "tests": _command,
            "budget": Required("spec", "nightly", spec=_number, nightly=_number),
        },
        "gate_base": _text,
        "wall_clock_variable": _text,
    },
    "loop": {
        "cap": _int,
        "required": _bool,
        "local_ci_env": _strings,
        "forge_remote": _text,
        "short_seconds": _int,
        "pre_land": _command,
        "head_proof": Required("status", "env", status=_text, env=_strings),
        "pack_staleness": ("warn", "refuse"),
        "stalled_after_hours": _int,
        "rerun_pusher": _text,
        "session_field_id": _int,
        "session_required": _bool,
        # whether a PR into the base needs an approved spec (#4240): false keeps every other merge gate
        "spec_required": _bool,
    },
    "tracker": dict.fromkeys(("components", "categories", "labels", "renames", "board"), NAMES),
    "mutate": {"inconclusive_exit": _int},
    "spec": {"auto": _auto},
    "practice": {
        **dict.fromkeys(("intent", "spec", "plan", "build", "review", "land"), _text),
        "test": _practice_test,
    },
    "risk": {
        "always": _bool,
        "labels": _strings,
        "paths": _strings,
        "verifier": _bool,
        "critical_paths": _strings,
        "merge_paths": _strings,
    },
    "verifier": {"same_family": ("never", "low", "high", "when_unavailable")},
    "levels": {
        level: {
            "spec": ("policy", "approval"),
            "merge": ("gates", "go", "approval"),
            "rerun": _bool,
        }
        for level in LEVEL_NAMES
    },
    "incubating": {"append_paths": _strings, "waive": _strings},
    "plan": {"always": _bool, "labels": _strings},
    "signoff": {"always": _bool, "labels": _strings, "paths": _strings},
    "issue_lint": {
        "mode": ("off", "warn", "enforce"),
        "exempt_kinds": _strings,
        "exempt_labels": _strings,
        "require_after_merge": _bool,
        "require_before_merge_checks": _bool,
        "public_repo_hygiene": _bool,
        "since": _text,
    },
    "bot": (
        "map",
        None,
        Required("paths", paths=_strings, branch=_text, waive=_bot_waive, verifier=_bot_verifier),
    ),
    "land": {
        "signed_squash_to": _text,
        "allowed_signers": _text,
        "needs": _strings,
        "signing_key_env": _text,
        "merge_queue": _bool,
        "merge_commit_heads": _strings,
        "batch_wait_seconds": _int,
        "batch_size": _int,
        "wait": _text,
        "queue": ("mergify", "github"),
        "auto_land": _bool,
    },
    "select": {
        "build_inputs": _strings,
        "non_product": _strings,
        "checks": ("list", Required("paths", "command", paths=_strings, command=_command)),
        "unkeyed": _strings,
        "shards": _int,
        "build_inputs_in_queue": ("floor", "full"),
        "whole_suite": _strings,
    },
    "timeouts": {"test": _text, "run": _text, "file_budget": _text, "test_budget": _text},
    "breakglass": {
        "max_age": _text,
        "max_commits": _int,
        "smoke": _text,
        "earlier_runs": _int,
        "artifact": _text,
    },
    "adapters": {"tracker": _text, "forge": _text, "evidence": _text},
}
# the sections a `targets.<branch or glob>` entry may set over the top-level ones (#4240), each checked as the top-level
# section is; gatekeeper.py's TARGET_SECTIONS is the same list, and tests hold the two to it
TARGET_SECTIONS = (
    "spec",
    "loop",
    "levels",
    "checks",
    "risk",
    "verifier",
    "plan",
    "signoff",
    "land",
)
TARGET_ENTRY: dict[str, Any] = {name: GATEKEEPER_SCHEMA[name] for name in TARGET_SECTIONS}
GATEKEEPER_SCHEMA["targets"] = ("map", None, TARGET_ENTRY)
# operational keys: they belong in .agents/loop.yml, never in the policy file (`loop:` is both: its policy keys here,
# its operational ones, LOOP_OPERATIONAL, there)
OPERATIONAL_KEYS = tuple(k for k in SCHEMA if k not in ("setup", "loop"))
# keys a policy may no longer set, with what replaced each: a strict check (pre-commit, `check`) refuses one, naming
# it; this loader's read of the base's copy lets it through, since a PR that bumps the pack can't yet change the base's
# file, while the gatekeeper's own loader refuses it outright (its MOVED_TO_HOSTS), so the base must drop it first
GATEKEEPER_GONE: dict[str, dict[str, str]] = {
    "loop": {
        "gate_exclude_hosts": "is gone (#4040): a host kept for other work sets `placement: manual` in its Omnigent"
        " host record (`host.placement` in ~/.agents/loop.local.yml without Omnigent), and the orchestration host"
        " carries the `orchestration` capability; automatic placement picks neither: remove it",
    },
}


# policy-file flags the gatekeeper refuses when present but empty (`auto_land:`, `auto_land: ~`)
GATEKEEPER_NOT_EMPTY = {"land": ("auto_land",)}


def validate_gatekeeper(data: Any, where: str, strict: bool = True) -> dict[str, Any]:
    """`data`, a parsed .gatekeeper.yml, checked against GATEKEEPER_SCHEMA; a `ConfigError` lists every problem, each
    naming the file and the key. Not `strict` (a read of the base's file by an older pack), an unknown key is let
    through, so a newer policy on main never stops a branch on an older pack; a wrong type is refused either way."""
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ConfigError(f"{where}: must hold a map of sections, not {type(data).__name__}")
    errors: list[str] = []
    for key, value in data.items():
        if key in OPERATIONAL_KEYS:
            errors.append(
                f"{where}: {key} is an operational key: it belongs in {SETUP_FILE}, not in the policy file"
            )
        elif key == "targets":
            errors += _target_errors(value, where, strict)
        elif key not in GATEKEEPER_SCHEMA:
            near = difflib.get_close_matches(str(key), list(GATEKEEPER_SCHEMA), n=1)
            hint = (
                f" (did you mean {near[0]}?)"
                if near
                else f" (known: {', '.join(GATEKEEPER_SCHEMA)})"
            )
            errors.append(f"{where}: {key}: unknown key{hint}")
        else:
            if isinstance(value, dict):
                # `_check` reads a bare key as "sets nothing", which the operational files rely on; the policy file's
                # flags are read strictly by the gatekeeper, so a blank one is refused here too
                errors += [
                    f"{where}: {key}.{k}: must be true or false, not empty"
                    for k in GATEKEEPER_NOT_EMPTY.get(key, ())
                    if k in value and value[k] is None
                ]
            errors += _section_errors(key, value, f"{where}: {key}", strict)
    if not strict:
        errors = [e for e in errors if ": unknown key" not in e]
    if errors:
        raise ConfigError("\n".join(errors))
    return data


def _section_errors(key: str, value: Any, where: str, strict: bool) -> list[str]:
    """The problems of one policy section `key` (top-level or a target's), checked against GATEKEEPER_SCHEMA."""
    errors: list[str] = []
    if isinstance(value, dict):
        # `_check` reads a bare key as "sets nothing", which the operational files rely on; the policy file's
        # flags are read strictly by the gatekeeper, so a blank one is refused here too
        errors += [
            f"{where}.{k}: must be true or false, not empty"
            for k in GATEKEEPER_NOT_EMPTY.get(key, ())
            if k in value and value[k] is None
        ]
        if key == "loop":
            errors += [
                f"{where}.{k}: is an operational key: it belongs in {SETUP_FILE}'s `loop:`, not in the policy file"
                for k in value
                if k in LOOP_OPERATIONAL
            ]
            value = {k: v for k, v in value.items() if k not in LOOP_OPERATIONAL}
    gone = GATEKEEPER_GONE.get(key, {})
    if gone and isinstance(value, dict):
        errors += [f"{where}.{k}: {gone[k]}" for k in value if k in gone and strict]
        value = {k: v for k, v in value.items() if k not in gone}
    if key == "bot" and isinstance(value, dict):
        # a tag pin is proven only on a `branch` lane, as gatekeeper.py's read_sections refuses (#4459)
        errors += [
            f"{where}.{login}.verifier: is `tag-pin`, which needs `branch`: only a branch lane's PR is proven a pin"
            " to a released tag"
            for login, lane in value.items()
            if isinstance(lane, dict) and lane.get("verifier") == "tag-pin" and "branch" not in lane
        ]
    _check(GATEKEEPER_SCHEMA[key], value, where, errors)
    return errors


def _target_errors(value: Any, where: str, strict: bool) -> list[str]:
    """The problems of `targets:` (#4240): a map of branch names or globs, each a map of the sections TARGET_SECTIONS
    names, each checked as its top-level section is. A section a target may not set, a nested `targets:` among them,
    is refused whether or not the read is `strict`, since a target entry that silently drops it loosens no rule."""
    if value is None:
        return []
    if not isinstance(value, dict):
        return [
            f"{where}: targets: must be a map of branch names or globs, each holding policy sections"
        ]
    errors: list[str] = []
    for pattern, entry in value.items():
        at = f"{where}: targets.{pattern}"
        if not (isinstance(pattern, str) and pattern.strip()):
            errors.append(f"{where}: targets: {pattern!r} is no branch name or glob: quote it")
            continue
        if entry is None:
            continue
        if not isinstance(entry, dict):
            errors.append(f"{at}: must be a map of policy sections ({', '.join(TARGET_SECTIONS)})")
            continue
        for key, section in entry.items():
            if key == "targets":
                errors.append(f"{at}.targets: a target entry holds no `targets:` of its own")
            elif key not in TARGET_ENTRY:
                errors.append(
                    f"{at}.{key}: not a section a target may set ({', '.join(TARGET_SECTIONS)}) (refused)"
                )
            else:
                errors += _section_errors(key, section, f"{at}.{key}", strict)
    return errors


def target_for(branch: str | None, targets: dict[str, Any] | None) -> str | None:
    """The `targets:` key that applies to the base `branch` (#4240): the entry named exactly `branch`, else the first
    declared glob (`fnmatch`, case-sensitive) that matches it; None for no entry, no branch or no `targets:`."""
    if not branch or not isinstance(targets, dict):
        return None
    if branch in targets:
        return branch
    return next((p for p in targets if isinstance(p, str) and fnmatch.fnmatchcase(branch, p)), None)


def deep_merged(base: Any, over: Any) -> Any:
    """`over` laid on `base`, neither changed: maps merge key by key, a list or a scalar in `over` replaces `base`'s,
    and a key `over` leaves empty (`loop:`) keeps `base`'s."""
    if over is None:
        return copy.deepcopy(base)
    if isinstance(base, dict) and isinstance(over, dict):
        merged = copy.deepcopy(base)
        for key, value in over.items():
            merged[key] = deep_merged(base.get(key), value)
        return merged
    return copy.deepcopy(over)


def target_policy(data: dict[str, Any], branch: str | None) -> tuple[dict[str, Any], str | None]:
    """A parsed .gatekeeper.yml as it applies to a PR into `branch`: its top-level sections with the matching
    `targets:` entry (target_for) deep-merged over them (deep_merged), without `targets:`; and that entry's key, None
    where no entry applies (the top-level sections as they are). `data` is not changed."""
    targets = data.get("targets")
    base = {k: copy.deepcopy(v) for k, v in data.items() if k != "targets"}
    key = target_for(branch, targets)
    if key is None:
        return base, None
    return deep_merged(base, targets[key]), key


def ignored_branches(config: Config) -> tuple[list[str], str]:
    """`loop.ignore_branches` as the highest layer that sets it gives it, and that layer's source; ([], "") where no
    layer sets it. A higher layer's `[]` clears a lower layer's list."""
    for layer in reversed(config.layers):
        loop = layer.data.get("loop")
        if isinstance(loop, dict) and loop.get("ignore_branches") is not None:
            return list(loop["ignore_branches"]), layer.path
    return [], ""


def branch_ignored(branch: str | None, patterns: list[str]) -> bool:
    """Whether `branch` matches one of `patterns` (`loop.ignore_branches`, case-sensitive `fnmatch` globs, where `*`
    also matches `/`); a detached HEAD (no branch) never does."""
    return bool(branch) and any(fnmatch.fnmatchcase(branch, p) for p in patterns)  # type: ignore[arg-type]


def _git(root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(root), *args], capture_output=True, text=True, check=False
    )


def default_base(root: Path) -> str:
    """origin's default branch as the clone recorded it (`origin/HEAD`), else `main`."""
    found = _git(
        root, "symbolic-ref", "--quiet", "--short", "refs/remotes/origin/HEAD"
    ).stdout.strip()
    return found.removeprefix("origin/") if found else "main"


def load_gatekeeper(
    repo: str | Path, base: str | None = None, *, working_tree: bool = False, strict: bool = False
) -> tuple[dict[str, Any], str]:
    """The repo's .gatekeeper.yml, parsed (YAML 1.2) and validated, and where it was read: from `origin/<base>` (`base`,
    else the default branch), never the working tree, so a branch can't loosen the policy it is judged by; the working
    tree's copy only with `working_tree` (a pre-commit check, `check setup`) or where there is no such ref (a clone
    with no origin). ({}, "") where the ref, or the working tree without one, has no file: no policy."""
    root = Path(repo)
    ref = f"origin/{base or default_base(root)}"
    if (
        not working_tree
        and _git(root, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}").returncode == 0
    ):
        shown = _git(root, "show", f"{ref}:{GATEKEEPER_FILE.as_posix()}")
        if shown.returncode:
            return {}, ""
        where = f"{ref}:{GATEKEEPER_FILE}"
        return validate_gatekeeper(parse(shown.stdout, where), where, strict), where
    path = root / GATEKEEPER_FILE
    text = _read_file(path)
    if text is None:
        return {}, ""
    return validate_gatekeeper(parse(text, str(path)), str(path), strict), str(path)


# ── parsing ────────────────────────────────────────────────────────────────────────────────────────────────────────


def _loader() -> Any:
    import yaml

    class Loader(yaml.SafeLoader):
        """YAML 1.2 booleans: only true/false, so a bare on/off/yes/no stays a string. A key set twice in one map is
        refused, naming it, since YAML would keep the last one silently (the gatekeeper's loader refuses it too)."""

        def construct_mapping(self, node: Any, deep: bool = False) -> Any:
            seen: set[Any] = set()
            for key_node, _ in node.value:
                key = self.construct_object(key_node, deep=deep)
                if isinstance(key, str) and key in seen:
                    raise yaml.constructor.ConstructorError(
                        None, None, f"{key!r} is set twice", key_node.start_mark
                    )
                if isinstance(key, str):
                    seen.add(key)
            return super().construct_mapping(node, deep)

    Loader.yaml_implicit_resolvers = {
        ch: [(tag, rx) for tag, rx in rs if tag != "tag:yaml.org,2002:bool"]
        for ch, rs in yaml.SafeLoader.yaml_implicit_resolvers.items()
    }
    Loader.add_implicit_resolver(
        "tag:yaml.org,2002:bool", re.compile(r"^(?:true|false)$"), list("tf")
    )
    return Loader


def parse(text: str, where: str) -> Any:
    """`text` as YAML 1.2. Where this interpreter has no PyYAML (a script run as plain python3), this file runs
    itself through uv, whose script header installs it, and hands the parse back as JSON."""
    try:
        import yaml
    except ImportError:
        return _parse_through_uv(text, where)
    try:
        return yaml.load(text, Loader=_loader())
    except yaml.YAMLError as e:
        raise ConfigError(f"{where}: not YAML: {e}") from None


def _parse_through_uv(text: str, where: str) -> Any:
    try:
        done = subprocess.run(
            ["uv", "run", "-q", "--script", str(Path(__file__).resolve()), "parse", where],
            input=text,
            capture_output=True,
            text=True,
            timeout=300,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        raise ConfigError(f"{where}: no PyYAML here and uv could not run to read it: {e}") from None
    if done.returncode:
        raise ConfigError(done.stderr.strip() or f"{where}: not read (uv exited {done.returncode})")
    return json.loads(done.stdout)


# ── layers ─────────────────────────────────────────────────────────────────────────────────────────────────────────


class Layer:
    """One layer: its name (`LAYERS`), its source as `show` prints it, and its validated data."""

    def __init__(self, name: str, path: str, data: dict[str, Any]) -> None:
        self.name, self.path, self.data = name, path, data


class Config:
    """The layers, lowest first (the flag layer last), and every file looked for, present or not. A plain class, not a
    dataclass: a caller loads this file by path, where a dataclass would need it registered in sys.modules."""

    def __init__(self, layers: list[Layer], files: list[str] | None = None) -> None:
        self.layers, self.files = layers, files or []

    def value(self, *path: str) -> tuple[Any, str]:
        """The highest layer's value at `path` and its source, else (None, "")."""
        for layer in reversed(self.layers):
            node: Any = layer.data
            for key in path:
                node = node.get(key) if isinstance(node, dict) else None
            if node is not None:
                return node, layer.path
        return None, ""

    def leaves(self) -> list[tuple[str, Any, str]]:
        """Every leaf any layer sets, with the value and source the highest layer gives it. A key with nothing after
        it (`model:`) sets nothing, as in `value` and `resolve`, so it never hides a lower layer's value."""
        seen: dict[str, tuple[Any, str]] = {}

        def walk(node: Any, at: list[str], source: str) -> None:
            if isinstance(node, dict):
                for key, item in node.items():
                    walk(item, [*at, str(key)], source)
            elif node is not None:
                seen[".".join(at)] = (node, source)

        for layer in self.layers:
            walk(layer.data, [], layer.path)
        return [(k, v, s) for k, (v, s) in sorted(seen.items())]


def home_dir(home: Path | None = None) -> Path:
    return home if home is not None else Path.home()


def watched_files(home: Path | None = None) -> list[Path]:
    """The setup's files a long-running reader reloads on: `~/.agents/loop.yml` and `~/.agents/loop.local.yml`."""
    return [home_dir(home) / SETUP_FILE, home_dir(home) / LOCAL_FILE]


def _read_file(path: Path) -> str | None:
    try:
        return path.read_text()
    except FileNotFoundError:
        return None
    except OSError as e:
        raise ConfigError(f"{path}: not readable: {e}") from None


def load_config(
    repo: str | Path | None = None,
    setup: str | Path | None = None,
    flags: dict[str, Any] | None = None,
    read: Callable[[Path], str | None] | None = None,
    home: Path | None = None,
) -> Config:
    """Every layer, read and validated: a file that is not there is no layer, one that does not parse or validate is
    a `ConfigError`. `repo` is the checkout's root (None: no repo layers); `read` reads a repo file by its path under
    the root (another host's checkout), else the files are read here. `setup` (the `--setup` flag) beats the checkout's
    `setup:`, and both replace `~/.agents/loop.yml`. `flags` (`model`, `effort`, `harness`, `env`) are the top layer."""
    home = home_dir(home)
    root = Path(repo) if repo else None

    def repo_text(rel: Path) -> str | None:
        if root is None:
            return None
        return read(rel) if read else _read_file(root / rel)

    found: dict[str, tuple[str, str | None]] = {}
    found["checkout"] = (str(root / LOCAL_FILE) if root else "", repo_text(LOCAL_FILE))
    found["repo"] = (str(root / SETUP_FILE) if root else "", repo_text(SETUP_FILE))
    found["machine"] = (str(home / LOCAL_FILE), _read_file(home / LOCAL_FILE))
    data = {
        name: validate(parse(text, where), where, name)
        for name, (where, text) in found.items()
        if text is not None
    }
    chosen = setup or (data.get("checkout") or {}).get("setup")
    if chosen:
        path = Path(str(chosen)).expanduser()
        if not path.is_absolute() and root is not None and not setup:
            path = root / path
        text = _read_file(path)
        if text is None:
            source = "--setup" if setup else found["checkout"][0]
            raise ConfigError(f"{source}: the setup file {path} is not there")
        found["setup"] = (str(path), text)
    else:
        found["setup"] = (str(home / SETUP_FILE), _read_file(home / SETUP_FILE))
    if found["setup"][1] is not None:
        data["setup"] = validate(
            parse(found["setup"][1], found["setup"][0]), found["setup"][0], "setup"
        )
    layers = [Layer("defaults", "defaults", DEFAULTS)]
    layers += [Layer(n, found[n][0], data[n]) for n in LAYERS[1:5] if n in data]
    flag = {k: v for k, v in (flags or {}).items() if v}
    if flag:
        layers.append(Layer("flag", "flag", _flag_tree(flag)))
    files = [found[n][0] for n in LAYERS[1:5] if found[n][0]]
    return Config(layers, files)


def _flag_tree(flags: dict[str, Any]) -> dict[str, Any]:
    tree: dict[str, Any] = {}
    agents = {k: flags[k] for k in ("harness", "model", "effort") if flags.get(k)}
    if agents:
        tree["agents"] = agents
    if flags.get("env"):
        tree["cloud"] = {"env": flags["env"]}
    return tree


# ── resolution ─────────────────────────────────────────────────────────────────────────────────────────────────────


def resolve(
    config: Config,
    role: str,
    job: Callable[[], dict[str, str | None]] = dict,
    flags: dict[str, Any] | None = None,
) -> dict[str, tuple[Any, str]]:
    """Each of `ATTRS` for `role` as (value, source), source `harness` where nothing sets it (the harness's own
    config decides). Layer first: the highest layer that sets the attribute anywhere that applies wins; within one
    layer the deepest scope wins, a `by_risk` or `by_size` entry `job()` matches (`by_risk` over `by_size` when both do), then the
    role's block, then the top of `agents:`. So a lower layer's `by_risk` entry never beats a higher layer's role value.
    `job()` is asked only where some layer's role block has a `by_` entry. `flags` beat every layer."""
    attrs: dict[str, str | None] | None = None

    def scopes(agents: dict[str, Any]) -> list[dict[str, Any]]:
        nonlocal attrs
        block = agents.get(role) if isinstance(agents.get(role), dict) else {}
        deeper = []
        for key in ("size", "risk"):
            entries = block.get(f"by_{key}")
            if isinstance(entries, dict) and entries:
                if attrs is None:
                    attrs = job()
                if isinstance(hit := entries.get((attrs or {}).get(key)), dict):
                    deeper.append(hit)
        return [*reversed(deeper), block, agents]  # deepest first

    out: dict[str, tuple[Any, str]] = {}
    for attr in ATTRS:
        if (flags or {}).get(attr):
            out[attr] = (flags[attr], "flag")  # type: ignore[index]
            continue
        out[attr] = (None, "harness")
        for layer in reversed(config.layers):
            agents = layer.data.get("agents")
            if not isinstance(agents, dict):
                continue
            hit = next((s[attr] for s in scopes(agents) if s.get(attr) not in (None, "", [])), None)
            if hit is not None:
                out[attr] = (hit, layer.name)
                break
    return out


def for_harness(
    resolved: dict[str, tuple[Any, str]], harness: str
) -> tuple[str | None, str | None, str]:
    """The model and effort `resolved` names for running on `harness`, and their source: the role's own where its harness is
    `harness` (or it names none), else the first `fallback` entry on `harness`, else nothing."""
    own = resolved.get("harness", (None, ""))[0]
    if own in (None, harness):
        return resolved["model"][0], resolved["effort"][0], resolved["model"][1]
    for entry in resolved.get("fallback", (None, ""))[0] or []:
        if isinstance(entry, dict) and entry.get("harness") == harness:
            return entry.get("model"), entry.get("effort"), f"{resolved['fallback'][1]} fallback"
    return None, None, "harness"


def cloud_env(config: Config, slug: str = "") -> tuple[str, str]:
    """The cloud environment a session of repo `slug` (owner/repo) runs in and its source: the `--env` flag, else
    the highest layer's `cloud.envs.<slug>` or `cloud.env` (within a layer the repo's own entry first); ("", "") for
    none, which a caller refuses: nothing falls back to the account's default environment."""
    for layer in reversed(config.layers):
        cloud = layer.data.get("cloud") if isinstance(layer.data.get("cloud"), dict) else {}
        envs = cloud.get("envs") if isinstance(cloud.get("envs"), dict) else {}
        if slug and envs.get(slug):
            return str(envs[slug]), f"{layer.path} (cloud.envs.{slug})"
        if cloud.get("env"):
            return str(cloud["env"]), f"{layer.path} (cloud.env)"
    return "", ""


# ── export ─────────────────────────────────────────────────────────────────────────────────────────────────────────


def looks_secret(value: Any) -> bool:
    return isinstance(value, str) and (
        value.startswith(SECRET_PREFIXES) or bool(LONG_SECRET.fullmatch(value))
    )


def export(config: Config) -> tuple[str, list[str]]:
    """The setup layer as YAML for a cloud VM's `~/.agents/loop.yml`, and the dotted keys left out: `host` (this host's
    own) and every value that looks like a token. This machine's and the checkout's files stay here: they are this
    machine's, and a launcher passes what they resolve as flags."""
    setup = next((layer for layer in config.layers if layer.name == "setup"), None)
    dropped: list[str] = []

    def clean(node: Any, at: str) -> Any:
        if isinstance(node, dict):
            kept = {}
            for key, item in node.items():
                where = f"{at}.{key}" if at else str(key)
                if not at and key == "host":
                    dropped.append(where)
                    continue
                value = clean(item, where)
                if value is not _DROP:
                    kept[key] = value
            return kept
        if isinstance(node, list):
            return [
                v for i, item in enumerate(node) if (v := clean(item, f"{at}[{i}]")) is not _DROP
            ]
        if looks_secret(node):
            dropped.append(at)
            return _DROP
        return node

    data = clean(setup.data, "") if setup else {}
    head = f"# loop_config.py export of {setup.path if setup else 'no setup file'}: the setup for a cloud VM\n"
    try:
        import yaml

        body = yaml.safe_dump(data, sort_keys=False, default_flow_style=False) if data else ""
    except ImportError:  # JSON is YAML 1.2: the same data, read back the same
        body = json.dumps(data, indent=2) + "\n" if data else ""
    return head + body, dropped


_DROP = object()


# ── CLI ────────────────────────────────────────────────────────────────────────────────────────────────────────────


def repo_root(start: str | Path | None) -> Path | None:
    """The checkout holding `start` (the working directory by default), else None."""
    done = subprocess.run(
        ["git", "-C", str(start or "."), "rev-parse", "--show-toplevel"],
        capture_output=True,
        text=True,
        check=False,
    )
    return Path(done.stdout.strip()) if done.returncode == 0 and done.stdout.strip() else None


def _show_value(value: Any) -> str:
    return (
        json.dumps(value) if isinstance(value, (list, dict, bool)) or value is None else str(value)
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    for name, text in (
        ("show", "the effective config, each leaf with its source"),
        ("check", "validate every file strictly: exit 1 on any problem"),
        (
            "export",
            "the setup file for a cloud VM's ~/.agents/loop.yml, without host keys or secret-looking values",
        ),
    ):
        p = sub.add_parser(name, help=text)
        p.add_argument(
            "--repo", help="the checkout (default: the one holding the working directory)"
        )
        p.add_argument("--setup", help="a setup file in place of ~/.agents/loop.yml")
        if name == "check":
            # the files pre-commit passes: the check covers the whole repo whichever changed
            p.add_argument("files", nargs="*", help=argparse.SUPPRESS)
        if name == "show":
            p.add_argument("--role", choices=ROLES, help="also print what this role resolves")
            p.add_argument("--size", choices=SIZES)
            p.add_argument("--risk", choices=RISKS)
            p.add_argument("--model")
            p.add_argument("--effort")
            p.add_argument("--harness", choices=HARNESSES)
            p.add_argument("--env", help="the cloud environment, beating cloud.env")
    parse_p = sub.add_parser("parse", help=argparse.SUPPRESS)
    parse_p.add_argument("where")
    args = parser.parse_args(argv)
    try:
        import yaml  # noqa: F401
    except ImportError:  # run as plain python3: uv's run of this file's header has PyYAML
        return subprocess.run(
            ["uv", "run", "-q", "--script", __file__, *(argv or sys.argv[1:])], check=False
        ).returncode
    if args.command == "parse":
        try:
            print(json.dumps(parse(sys.stdin.read(), args.where), default=str))
        except ConfigError as e:
            print(e, file=sys.stderr)
            return 1
        return 0
    root = Path(args.repo) if args.repo else repo_root(None)
    flags = {k: getattr(args, k, None) for k in ("model", "effort", "harness", "env")}
    try:
        config = load_config(root, args.setup, flags)
    except ConfigError as e:
        print(f"loop_config: {e}", file=sys.stderr)
        return 1 if args.command == "check" else 2
    if args.command == "check":
        read = [f for f in config.files if Path(f).is_file()]
        if root is not None:
            try:
                _, policy = load_gatekeeper(root, working_tree=True, strict=True)
            except ConfigError as e:
                print(f"loop_config: {e}", file=sys.stderr)
                return 1
            read += [policy] if policy else []
        print(f"ok: {', '.join(read) if read else 'no loop.yml or .gatekeeper.yml file'}")
        return 0
    if args.command == "export":
        text, dropped = export(config)
        if dropped:
            print(f"loop_config: left out of the export: {', '.join(dropped)}", file=sys.stderr)
        print(text, end="")
        return 0
    for key, value, source in config.leaves():
        print(f"{key}: {_show_value(value)}  # {source}")
    if args.role:
        job = lambda: {"size": args.size, "risk": args.risk}
        for attr, (value, source) in resolve(config, args.role, job).items():
            path = next((layer.path for layer in config.layers if layer.name == source), source)
            print(f"{args.role}.{attr}: {_show_value(value)}  # {path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
