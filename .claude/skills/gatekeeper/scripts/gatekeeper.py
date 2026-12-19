#!/usr/bin/env -S uv run -q --script
# /// script
# requires-python = ">=3.9"
# dependencies = ["PyYAML==6.0.3"]
# ///
"""The gatekeeper: decides from proof on the forge and the team's policy whether a change may take
its next step (be built, merge), records that proof, and lands PRs. It reads .gatekeeper.yml from origin/<base>, the ref land merges on
(so a PR can't loosen its own gate); the checkout's copy only with no origin ref or with GATEKEEPER_POLICY_FROM_WORKING_TREE set, for queue-config, timeouts and check setup's Mergify drift check, and for local-ci and affected-tests where origin/<base> has no .gatekeeper.yml yet (the PR that adds it). It reaches the tracker, the forge and the evidence only through their ports (github_adapter.py by default).

Run `uv run scripts/gatekeeper.py <verb> --help` for one verb; the verbs, in one line each:

    check <point>        what a point (build, merge, ready, session, rerun, setup, stalled) still lacks; exit 1, or 3 waiting, or 4 (merge) outside the loop
    land [<pr>...]       land every landable PR through the base's merge queue
    record <kind>        write evidence: approval, verdict, checks (the gate's pass on a head), waiting
    claim <issue>        claim an issue early; --takeover, --release; graduate <epic>, breakglass-proof <pr>
    report <report>      check a verifier report as `record verdict` reads it; posts nothing
    overlap              other open PRs changing the same files
    affected-tests       the tests a head affects; queue-select, rerun-tests, shards, gate-record, durations
    match-hosts          the hosts and cloud routes whose capabilities hold what `land.needs` (or --needs) asks; read-only
    queue-config, timeouts, prune-records, heavy: the merge queue's config, derived limits, gate records, heavy runs

Exit codes: 0 holds, 1 refused (a line per missing proof), 3 waiting, 4 `check merge` on a PR outside the loop no risk rule holds (OUTSIDE) (`check rerun` exits 0 once it has printed a state; a missing PR or an unloadable policy exits 1). `approvals.py` is this script's name before #614.

Where the rules live:
    policy.md          every key of the policy file (.gatekeeper.yml) and what it decides
    verbs.md           what each verb checks, writes and refuses, and the full usage lines
    SKILL.md           how the loop uses the gatekeeper; events.md, breakglass.md: the event and breakglass records
    the tests          gatekeeper/tests/ states each rule as a check; a rule that is only in --help is not checked
"""

from __future__ import annotations

import argparse
import atexit
import contextlib
import contextvars
import copy
import difflib
import fcntl
import fnmatch
import functools
import hashlib
import importlib.util
import io
import itertools
import json
import math
import os
import re
import secrets
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import xml.etree.ElementTree as ET
from collections import Counter
from collections.abc import Callable, Iterator, Sequence
from datetime import datetime, timedelta, timezone
from fractions import Fraction
from pathlib import Path
from types import ModuleType
from typing import Any, NamedTuple, NoReturn
from urllib.parse import urlsplit

try:
    import yaml
except ImportError:  # run as `python3 approvals.py` where PyYAML isn't installed
    sys.exit(
        f"{Path(sys.argv[0]).name} needs PyYAML: run it with `uv run {sys.argv[0]}`, which installs it"
    )

# the ready state: an approved spec (board: Ready); waiting for the owner
READY, NEEDS_OWNER = "approved:spec", "needs-owner"
# a hold put on a PR by its lead, or a claim by another coordinator: land skips it, and Mergify takes none carrying it
HOLD = "loop:hold"
BUG, EPIC = "kind:bug", "epic"
# the lead's claim that a spec's change stays inside `spec.auto`'s `paths`, which the policy then approves (scoped)
SCOPED = "spec:paths"
CATEGORIES = {BUG, "kind:enhancement", "kind:chore", "kind:documentation"}
# a component's label is `area:<name>` and a category's `kind:<name>`; the docs name them bare or in full (qualified)
PREFIXES = {"component": "area:", "category": "kind:"}
SIZE_ORDER = ["size:XS", "size:S", "size:M", "size:L", "size:XL"]
SIZES = set(SIZE_ORDER)
# the repo's gatekeeping policy, pure YAML at the repo root beside .mergify.yml: its `checks:` the gate's commands, its
# `tracker:` the issue tracker's components and board (policy.md has every key)
POLICY = Path(".gatekeeper.yml")
# legacy Markdown policy files no longer read since v0.37.44 (#4039, #4188): their presence without `.gatekeeper.yml`
# fails closed so a repo bumping its pack pin without migrating never silently runs ungated
LEGACY_POLICY_FILES = (
    Path("docs/agents/gatekeeper.md"),
    Path("docs/agents/loop.md"),
)
POINTS = ("spec", "plan")
# the plain line atop the merge records `approve merge` writes, by the script, so a person reads off the PR whose go it is
# (`By: owner` is the wire format of an approver's word, whoever the approver is)
VOICED = {"owner": "Approved by the owner."}
MERGE_LABEL = "approved:merge"
# the go on a high-risk head, an approver's, a commit status on that one commit (approve merge), so no
# push carries it over but merges of the base a verifier pass says change no logic (carried_go)
OWNER_GO = "owner"
# the verdict line a verifier pass on a merge-only delta writes, `Logic change: none`, which carries the go (carried_go)
LOGIC = "Logic change"
# an independent rerun of the head's selection (levels' `rerun`, rerun_gap): the variable `local-ci --record --rerun`
# sets in front of the command it runs, so its record names it in its command and `Env:` line and is never the worker's
# record of the same command (its key differs); and the verdict line `Rerun: <record commit>` by which a verifier names
# the record a fresh session it started pushed
RERUN_VAR = "LOOP_RERUN"
RERUN_LINE = "Rerun"
# the candidate record the launcher writes at verifier start (`<report>.harnesses`): each harness (and model) of the
# loop config's `agents.verifier` with its availability, carried into the verdict (`Harnesses: ...`) so
# `verifier.same_family: when_unavailable` checks which other-family candidates could not run (#3132, #4038)
HARNESSES_LINE = "Harnesses"
VERIFIER_HARNESSES = ("claude", "claude-cloud", "codex", "agy")
# the account whose push of a rerun record counts as the CI run's (rerun_gap), unless `loop.rerun_pusher` names another:
# GitHub Actions' workflow token
RERUN_PUSHER = "github-actions[bot]"
# how an OWNER_GO status the gate once turned from the `approved:merge` label ends: no go, since the label can be a
# bot's
LABELLED = f"from their `{MERGE_LABEL}` label"
# a change's consequences, not its urgency (that is the tracker's priority): set by a person or at triage, or by the gate
RISK_LABEL = "risk:high"
# a follow-up an agent raised: the agent puts this line on every issue it files (policy.md, Rules, `spec.auto`)
FOUND_WHILE = re.compile(r"^[ \t>*-]*Found while[ \t]+#\d+", re.MULTILINE | re.IGNORECASE)
# check merge's exit while it waits for `check` or the owner; argparse's usage error is 2
WAITING = 3
# check merge's exit for a PR outside the loop (outside) that no risk rule holds (outside_holds): a team's status maps
# it to success, since its author merges it their way, while land still refuses it (#3218)
OUTSIDE = 4
# a verifier pass's PR review starts with this; same-family included, as `Verifier (claude, same-family), pass 2`
PASS = re.compile(r"Verifier \((.+?)\), pass (\d+)")
SAME_FAMILY = re.compile(r"(?<![^\s,])same-family(?![^\s,])", re.IGNORECASE)
# The cap, the last pass the loop runs on its own (a core finding open after it is the lead's call), is defined once:
# its default in SKILL.md § The cap, a project's own in .gatekeeper.yml's `cap` setting.
CAP_DEFAULT = re.compile(r"^The cap is (\d+) passes\b", re.MULTILINE)
# the lead's decision at the cap to land with majors open, filed as a follow-up issue, as a PR body line of its own:
# `Cap: #<follow-up>` (SKILL.md § The cap); a quoted line (`>`, a code span or block) is an example, not the record. ponytail: the gate trusts the number the lead names; fetch the issue and
# check its `Found while` line if a lead ever names one it never filed.
# at most 3 spaces before it, since 4 or a tab make the line an indented code block: an example, not the decision
CAP_DECISION = re.compile(
    r"^ {0,3}(?:[*-][ \t]+)?\**Cap\**:?\**[ \t]*#\d+\b", re.MULTILINE | re.IGNORECASE
)
# the first line of the record claim() leaves when it assigns an issue, which release() reads
ASSIGNED = "Assigned: @"
# GitHub's closing keywords, plus two links that leave the issue open: `Part of` for a spec the PR builds on but
# leaves unfinished, and `Implements` for one the owner signs off after landing (`signoff`). ponytail: same-repo `#n`
# only, add owner/repo#n and issue URLs when a PR here uses one.
CLOSING = re.compile(
    r"\b(?:(close[sd]?|fix(?:e[sd])?|resolve[sd]?)|(part[ \t]+of)|(implements)):?[ \t]+#(\d+)\b",
    re.IGNORECASE,
)
# a link's kind, in the order one wins when a body names an issue twice: GitHub closes on any closing keyword
CLOSES, IMPLEMENTS, PART = "closes", "implements", "part of"
# code (a ``` or ~~~ block, a code span) and comments: an example, not a closing line. A block closes on a line of
# its fence character at least as long as its opening, CRLF included; an unclosed one quotes nothing, since what
# Markdown closes it on (the end of a quote or list) is beyond a regex. A ``` opening with a later backtick is a span.
QUOTED = re.compile(
    r"^[ \t>]*(`{3,})(?![^\n]*`).*?^[ \t>]*\1`*[ \t]*\r?$"
    r"|^[ \t>]*(~{3,}).*?^[ \t>]*\2~*[ \t]*\r?$"
    r"|`[^`\n]*`|<!--.*?-->",
    re.DOTALL | re.MULTILINE,
)
# the first line of the comment flag() leaves when the verifier's `Risk:` line made it add `risk:high`, which says the
# label is the gate's to take off again when a later pass judges the risk low
FLAGGED = f"`{RISK_LABEL}` added by the gate"
# the board's single-select field holding a PR's risk beside its `risk:high` label (the board template's)
BOARD_RISK = "Risk"
# a revert's line, as GitHub's Revert button writes it or by hand; ponytail: one revert per PR, the first line counts.
REVERTS = re.compile(r"^[ \t]*Reverts[ \t]+([\w.-]+/[\w.-]+)?#(\d+)\b", re.MULTILINE)
CHECKED = "Local check passed"
# a gate pass published as a commit status: its context, and its description (described): tree, commit, command
PUBLISHED = "gate"
# where publish() pushes a pass in origin, the one route another clone reads it by: a branch, since a cloud session's
# proxy refuses a push outside refs/heads/; land deletes it once no head needs it (drop_records), and
# every land ends with that sweep, so a merge it only handed to a queue leaves none either (#1869)
RECORD_BRANCH = "refs/heads/loop-gate/{}"
# where a host publishes a pass, outside refs/heads/ so no branch list shows it (#2821); a push the proxy of a cloud
# session refuses goes to RECORD_BRANCH instead, which the record workflow moves here. Every reader reads this name
# first, then the branch, and `drop_records` sweeps both.
RECORD_REF = "refs/loop/gate/{}"
# a record's name, `<tree>-<gate key>`: refs/loop/gate/ also holds the gate's loop events, named by their branch
# (a rerun's ends `-<8 hex>`, push_record's fallback branch of an inputs-keyed step `-<12 hex>` of its inputs key)
RECORD_NAME = re.compile(
    r"[0-9a-f]{40}(?:[0-9a-f]{24})?-[0-9a-f]{12}(?:-[0-9a-f]{8}|-[0-9a-f]{12})?"
)
# the tail push_record's fallback branch name adds for an inputs-keyed pass: the inputs key's first 12 digits (#4373)
INPUTS_TAIL = re.compile(r"-([0-9a-f]{12})")
# how old a record branch whose tree is no open PR's head must be before land deletes it: a record may be pushed
# before its PR is opened
RECORD_AGE = 24 * 60 * 60
# how long the newest inputs-keyed record per (step, inputs_key) stays reusable while its inputs match (#4176)
INPUTS_RECORD_AGE = 30 * 24 * 60 * 60
# a pushed record's author and committer: no person's name or address reaches the repo through it
RECORDER = {"GIT_AUTHOR_NAME": "loop", "GIT_AUTHOR_EMAIL": "loop@invalid"} | {
    "GIT_COMMITTER_NAME": "loop",
    "GIT_COMMITTER_EMAIL": "loop@invalid",
}
PASSED = re.compile(r"Tree ([0-9a-f]{40,64}) on ([0-9a-f]{7,64}): (.+)")
LOG_TAIL = 30
CHANGED = {
    "spec": "The spec changed after the last approval, so it was checked again.\n",
    "plan": "The plan changed after the last approval, so it was checked again.\n",
}
GREEN = {"SUCCESS", "NEUTRAL", "SKIPPED"}
# a finished check run or a set status that is not green: it turns green only when run again, never by waiting
RED = {"FAILURE", "ERROR", "CANCELLED", "TIMED_OUT", "ACTION_REQUIRED", "STARTUP_FAILURE", "STALE"}
# the commit status the project's approvals workflow posts: check merge's own output, under its name before #614 and,
# for one release line, also under the gatekeeper's; the gate accepts either and waits for neither (OWN, below)
APPROVALS, GATEKEEPER = "loop:approvals", "gatekeeper"
# the commit status land posts on a head right before its merge call; a base that requires it must not make land wait for it
LAND = "land"
# every status the loop posts itself: a wait on the base's required checks never waits for them, a head_proof can't take them
OWN = {APPROVALS, GATEKEEPER, LAND}
# a URL in a `## Demo` comment; gh's --attach embeds a video or image as a bare user-attachments one, which plays inline
URL = re.compile(r"https?://[^\s<>()\[\]\"'`]+")
ATTACHMENT = "https://github.com/user-attachments/"
# land --wait: seconds between tries; a landing lock older than CEILING is stale, whatever the policy's `timeouts` make
# land --wait's own ceiling (ceiling_of)
POLL, CEILING = 30, 2 * 60 * 60
# the policy's `timeouts` where it sets none: today's values, one test and one selection run (#2228)
TIMEOUTS = {"test": "60s", "run": "60m"}
# the exit of a run stopped at its budget (run_heavy), coreutils `timeout`'s: a timeout, never a test's failure
TIMED_OUT = 124
# run_heavy's output for a run it stopped at its budget, so a command's own exit 124 is never read as one
SPENT = object()
# land --wait runs landing() (a GraphQL read of every named PR's PULL, 5 points each, and more) again only this many
# seconds after the last run, unless it waits on something its probe watches (FULL): a merge queue or a check takes minutes to move, so
# 30 s polls spend the account's quota, and its per-minute limit, on answers that did not change. POLL is the step
# the sleep goes in, so the log is never silent and a lock that moved is seen at once
QUEUE_POLL = 300
# between two landing() rounds a wait probes, each POLL, only what it waits on (#1915): a held lock with one `git
# ls-remote` of its ref, which costs no API quota, running landing() again only when the lock moves past a heartbeat
# (restamped), or has not moved for STALE seconds (its land died, so the round breaks it), never on FULL; a wait on CI
# with one
# ls-remote of the base and the named PRs' heads, and an ETag read (rest_if_changed: a 304 costs no quota) of each
# head's check runs and statuses, running landing() again once a head, the base or a required check's state moved.
# Nothing else a round reads can end such a wait, so the round runs again only after FULL seconds otherwise
FULL = 900
# what the last landing() round waited on, for that probe: the base, the named PRs and the base's required checks
# and whether the round left the free lock to another land (locked: an older waiter, or lands that kept taking it),
# so the probe also watches the lock only then: a CI wait on the local queue frees the lock each round, and lands that
# all watched it would wake each other
watched: dict[str, Any] = {
    "base": "",
    "pulls": [],
    "required": set(),
    "deferred": False,
    "queued": {},
}
# a wait on named PRs Mergify's queue holds (`watched["queued"]`, PR -> which; GitHub's queue is never waited on, #1287)
# reads only what ends it (#2101): each QUEUE_WATCH seconds one queue_watch call, the PRs' state, head and labels, and
# runs the round once one merged, closed, left the queue or was pushed to. A queue merges in minutes, and a round re-reads the
# rules, the permissions and the merged high-risk PRs, none of which moves while a PR waits in it
QUEUE_WATCH = 60
# the poll while the account's remaining quota is under LOW_QUOTA of its limit: waiting lands then ask GitHub less often
LOW_POLL, LOW_QUOTA = 600, 0.1
# the longest poll of a wait whose state stays the same round after round: QUEUE_POLL doubles up to it (#1771). With
# POLL_JITTER it stays inside the twice-300 s window a `land` event is live in (events.md) and under WAITER_STALE, so a
# quiet wait never reads as a dead one; a lock that moves is still seen at once, since the sleep checks it each POLL
QUIET_POLL = 480
POLL_JITTER = 60  # most seconds of random delay added to a land --wait poll
# a wait that meets this many network failures in a row (NETWORK) fails with the last one
MISSES = 3
# what git and gh print when the network, not the request, failed: a name that did not resolve, a dropped or timed-out
# connection, a ref listing cut short; an HTTP refusal (`unable to access … error: 403`, `RPC failed; HTTP 404`) is no
# network failure, so a revoked token or a renamed repo fails at once
NETWORK = re.compile(
    r"Could not resolve host|RPC failed; curl \d+|Recv failure|expected flush|Operation timed out"
    r"|Connection (?:timed out|reset|refused)|Failed to connect|early EOF|Network is unreachable"
    # gh's own client words a failed connection differently from git's curl
    r"|error connecting to|dial tcp|no such host|i/o timeout|connection reset by peer",
    re.IGNORECASE,
)
# (lock ref, tip) of the last HELD lock locked() waited on; land() polls it without GitHub calls
held_tip: tuple[str, str] | None = None
# the signals that stop a land and release its lock (stopped)
STOPS = (signal.SIGTERM, signal.SIGHUP)
# the landing lock of a base: a branch that only moves forward, since a host may be allowed only to create and
# fast-forward a branch (a cloud session's proxy refuses a push outside refs/heads/ and every delete); its tip's title
# says whether it is held, and [skip ci] in it starts no workflow
LOCK = "refs/heads/loop-landing/{}"
HELD, FREE = "landing lock: held", "landing lock: free"
# a land re-stamps its lock every BEAT seconds; a lock that says it beats (BEATS in its body) and has not been stamped for STALE
# seconds was left by a land that died, and is broken. A lock without the word is a land of an earlier version's: CEILING.
# waiting order (#1216): a `land --wait` keeps one ref per waiting land, stamped at every poll, holding when it began to
# wait; a free lock goes to the longest waiter that still stamps (younger than WAITER_STALE, above a poll with its jitter)
WAIT_REF = "refs/heads/loop-waiting/{}/{}"
WAITER_STALE = 600  # above the longest gap between stamps: LOW_POLL + POLL_JITTER, and the reads before the lock
waiting = False
waited = {"since": 0.0, "id": "", "base": "", "tip": "", "took": False, "idle": False}
WAIT_ENV = "LOOP_LAND_WAIT"  # the place in the waiting order, across a land run again on the base's new code
BEAT, STALE, BEATS, BEAT_PUSH = 300, 900, "beats", 120
beating = (
    threading.Lock()
)  # one push of the lock at a time: the heartbeat's, the repointing's, the release's
# the lock before #814, a ref outside refs/heads/: a land waits while it is on origin, never writing it, so a host still
# on that version and this one never land at once
LEGACY = "refs/loop/landing"
# how ci() ends its refusal of a head with more checks than the one page it reads, which no CI run clears
PAGED = "CI checks: the gate reads one page"


def links(body: str) -> dict[int, str]:
    """The issues a PR body names after a closing keyword, `Part of` or `Implements` on the same line, in order, each
    once, with the link's kind (CLOSES, PART, IMPLEMENTS); a closing keyword wins over the others, since GitHub closes
    the issue on it whatever else the body says, and `Implements` over `Part of`."""
    found: dict[int, str] = {}
    rank = (CLOSES, IMPLEMENTS, PART)
    for closes, part, implements, number in CLOSING.findall(QUOTED.sub("", body)):
        kind = CLOSES if closes else IMPLEMENTS if implements else PART
        previous = found.setdefault(int(number), kind)
        found[int(number)] = min(previous, kind, key=rank.index)
    return found


def named(body: str) -> list[int]:
    """The issue numbers a PR body links (links), in order, each once."""
    return list(links(body))


def section(text: str, heading: str) -> str:
    """The text under `## <heading>`, up to the next `## ` heading; empty when there is none."""
    found = re.search(
        rf"^## {re.escape(heading)}[ \t]*\n(.*?)(?=^## |\Z)", text, re.DOTALL | re.MULTILINE
    )
    return found.group(1) if found else ""


def qualified(kind: str, name: str) -> str:
    """A component's or category's label: `billing` and `area:billing` both name `area:billing`."""
    prefix = PREFIXES[kind.lower()]
    return prefix + name.removeprefix(prefix)


def label_names(tracker: str) -> dict[str, set[str]]:
    """The loop's label rule: each kind's names, the loop's fixed set plus .gatekeeper.yml's `tracker:`, a
    component as `area:<name>` and a category as `kind:<name>`."""
    found = tracker_settings(tracker)
    return {
        "category": CATEGORIES
        | {qualified("category", name) for name in found.get("categories", {})},
        "component": {qualified("component", name) for name in found.get("components", {})},
        "size": SIZES,
    }


class Table(dict):
    """A settings section whose every key is required but those `optional` names, such as `land`."""

    def __init__(
        self,
        *args: Any,
        optional: tuple[str, ...] = (),
        together: tuple[str, ...] = (),
        **kinds: Any,
    ) -> None:
        super().__init__(*args, **kinds)
        self.optional = frozenset(optional)
        self.together = together  # optional keys that are all set or all unset


class Choice(tuple):
    """A setting that is one of these names, such as `loop.pack_staleness`, or one of its `aliases` (an old or a longer
    name, mapped to the name it stands for)."""

    aliases: dict[str, str]  # set where a setting has some; read through getattr
    # a name that is gone, with the name it reads as, the issue that removed it and what to write instead; read
    # through getattr
    removed: dict[str, tuple[str, int, str]]


def removing(kind: Choice, **gone_names: tuple[str, int, str]) -> Choice:
    """`kind` reading each of `gone_names` as the name it maps to, with one `ignored:` line naming the issue and saying
    the text beside it (typed), and refused with them by `check setup` (removals), instead of the plain list of what
    is allowed."""
    kind.removed = gone_names
    return kind


class Number:
    """A setting that is a whole or a decimal number, such as .gatekeeper.yml's `checks.cost.cores`."""


class Either(tuple):
    """A setting that is any one of these kinds; `says` words them for the refusal."""

    says = ""


def either(says: str, *kinds: Any) -> Either:
    """An Either of `kinds`, worded `says` in a refusal."""
    found = Either(kinds)
    found.says = says
    return found


class Rows(Table):
    """A setting that is a list of sections, each holding these keys, such as `loop.gate_steps`; `unique` names the
    keys no two rows may share."""

    def __init__(self, *args: Any, unique: tuple[str, ...] = (), **kinds: Any) -> None:
        super().__init__(*args, **kinds)
        self.unique = unique


# where a gate step may run (.gatekeeper.yml's `checks.steps`): any machine, or only a host, never a cloud session (CLOUD)
STEP_PLACES = ("any", "host", "linux")
# .gatekeeper.yml's settings (SKILL.md § Settings), one section each: each key's type, or a tuple of the values it allows.
# A list holds strings; `bot.<login>` is a section per bot.
STAGES = ("intent", "spec", "plan", "build", "review", "test", "land")
# the specs `spec.auto` may name: an issue that is a bug, a follow-up an agent raised, a sub-issue of an approved epic
SPEC_KINDS = ("bug", "follow-up", "sub-issue")
# the levels the risk rating gives a change, lowest first (.gatekeeper.yml's `levels`: what each asks of the spec and
# the merge); `low` is every change nothing raises
LEVELS = ("low", "high", "critical")
# what a level asks of the spec: `policy`, spec.auto decides; `approval`, an explicit approval: the record and `approved:spec`
OWNER_RENAMED = "rename `owner` to `approval` (an explicit approval by someone, never a bot)"
SPEC_ACTIONS = ("policy", "approval")
# what a level asks of the merge, weakest first: the gates alone; an approver's go on the head, or the
# `approved:merge` label into a feature branch; an approver's go on the head alone, into any branch
MERGE_ACTIONS = ("gates", "go", "approval")
# `verifier.same_family`: the highest risk level (LEVELS) at which a same-family verdict may land; `never` lands none;
# `when_unavailable` lands at any risk level only when the verdict's `Harnesses:` record shows every other-family
# candidate unavailable at verifier start (#3132)
SAME_FAMILY_LIMITS = ("never", "low", "high", "when_unavailable")
# the body/spec requirements `bot.<login>.waive` may explicitly opt out of (bot_waives): empty by default
BOT_WAIVABLE = ("issue", "evidence")
# what `bot.<login>.verifier` asks of a matching lane's verifier review (laning, exempting; #4459): `exempt`, the
# default, needs none; `required` still needs a satisfied verdict on the head, so a lane may waive its body checks and
# keep the review; `tag-pin` needs none only for a pin to a released tag byte for byte (pin_target), never on the
# commit check alone, and so needs `branch`
BOT_VERIFIER = ("exempt", "required", "tag-pin")
SCHEMA: dict[str, dict[str, Any]] = {
    # the repo's check commands (#4039): what local-ci, affected-tests and land run, read as the settings keys CHECK_KEYS
    # names, flat beside `loop`'s
    "checks": {
        "gate": str,
        "steps": Rows(
            name=str,
            command=str,
            where=Choice(STEP_PLACES),
            paths=list,
            on_demand=bool,
            select=str,
            unique=("name", "command"),
            optional=("paths", "on_demand", "select"),
        ),
        "machine_exit": int,
        "required": list,
        "affected": str,
        "report": str,
        "cost": Table(cores=Number, gb=Number, reserve_gb=Number, optional=("reserve_gb",)),
        "acceptance": Table(
            tests=str, budget=Table(spec=Number, nightly=Number), optional=("tests", "budget")
        ),
        "gate_base": str,
        "wall_clock_variable": str,
    },
    "loop": {
        "cap": int,
        "required": bool,
        "local_ci_env": list,
        "forge_remote": str,
        "short_seconds": int,
        "pre_land": str,
        "head_proof": Table(status=str, env=list),
        "pack_staleness": Choice(("warn", "refuse")),
        "stalled_after_hours": int,
        "rerun_pusher": str,
        "session_field_id": int,
        "session_required": bool,
        # whether a PR into the base needs an approved spec (#4240, spec_exempt): false keeps every other merge gate
        "spec_required": bool,
    },
    "mutate": {"inconclusive_exit": int},
    "spec": {"auto": SPEC_KINDS},
    "practice": {
        **dict.fromkeys(STAGES, str),
        "test": either("a skill name or a non-empty list of skill names", str, list),
    },
    "risk": {
        "always": bool,
        "labels": list,
        "paths": list,
        "verifier": bool,
        "critical_paths": list,
        "merge_paths": list,
    },
    # which verifier family may land a PR (#609, #3132): see same_family()
    "verifier": {"same_family": Choice(SAME_FAMILY_LIMITS)},
    "levels": {
        level: {
            "spec": removing(Choice(SPEC_ACTIONS), owner=("approval", 3181, OWNER_RENAMED)),
            "merge": removing(Choice(MERGE_ACTIONS), owner=("approval", 3181, OWNER_RENAMED)),
            "rerun": bool,
        }
        for level in LEVELS
    },
    "incubating": {"append_paths": list, "waive": list},
    "plan": {"always": bool, "labels": list},
    "signoff": {"always": bool, "labels": list, "paths": list},
    # the issue and spec linter's settings (issue_lint.py, lint-issue; issue_lint_settings has the defaults)
    "issue_lint": {
        "mode": Choice(("off", "warn", "enforce")),
        "exempt_kinds": list,
        "exempt_labels": list,
        "require_after_merge": bool,
        "require_before_merge_checks": bool,
        "public_repo_hygiene": bool,
        "since": str,
    },
    "bot": {"paths": list, "branch": str, "waive": list, "verifier": Choice(BOT_VERIFIER)},
    "land": Table(
        signed_squash_to=str,
        allowed_signers=str,
        needs=list,
        signing_key_env=str,
        merge_queue=bool,
        merge_commit_heads=list,
        batch_wait_seconds=int,
        batch_size=int,
        wait=str,
        queue=Choice(("mergify", "github")),
        auto_land=bool,
        together=("signed_squash_to", "allowed_signers"),
        optional=(
            "signed_squash_to",
            "allowed_signers",
            "needs",
            "signing_key_env",
            "merge_queue",
            "merge_commit_heads",
            "batch_wait_seconds",
            "batch_size",
            "wait",
            "queue",
            "auto_land",
        ),
    ),
    # the narrowed gate's first cut (classify): the project's build inputs, and the checks a non-product path still gets
    "select": Table(
        build_inputs=list,
        # globs of config the project says no build or test reads (#2511): non-product, as `docs/*` is, so a docs and
        # config diff selects no suite; a build input or a check's `paths` still wins
        non_product=list,
        checks=Rows(paths=list, command=str, unique=("command",)),
        # the checks whose pass is never reused (#2183): each a gate step's name or command, or `gate`'s command
        unkeyed=list,
        # how many shards a whole-suite selection splits into (shard_selections), 1 or absent is one
        shards=int,
        # what the merge queue's selection does with a build input (#2445): `floor`, the default, the other changed
        # files' tests plus a lockfile's importers; `full`, the whole suite
        build_inputs_in_queue=Choice(("floor", "full")),
        # the build inputs whose change selects the whole test root (#2621): globs, a subset of `build_inputs` in
        # practice; where CI is the merge proof, `affected-tests` runs no test for one (ci_runs_whole_suite)
        whole_suite=list,
        optional=(
            "whole_suite",
            "build_inputs",
            "non_product",
            "checks",
            "unkeyed",
            "shards",
            "build_inputs_in_queue",
        ),
    ),
    # every time limit of a run (timeouts): one test, and one selection run, the queue's check included (#2228)
    # `file_budget` and `test_budget` (#1400): what the nightly's durations may take per test file and per test (`durations --check`)
    "timeouts": Table(
        test=str,
        run=str,
        file_budget=str,
        test_budget=str,
        optional=("test", "run", "file_budget", "test_budget"),
    ),
    # the break-glass land's proof windows (breakglass_settings); every key is optional
    "breakglass": Table(
        max_age=str,
        max_commits=int,
        smoke=str,
        earlier_runs=int,
        artifact=str,
        optional=("max_age", "max_commits", "smoke", "earlier_runs", "artifact"),
    ),
    # each port's adapter by name (ADAPTERS), `github` for a port not named
    "adapters": Table(
        tracker=str, forge=str, evidence=str, optional=("tracker", "forge", "evidence")
    ),
}
# the sections a `targets.<branch or glob>` entry may set over the top-level ones (#4240, targeted): each checked as the
# top-level section is; the pre-commit schema check holds the same list, and a test holds the two to it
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
# .gatekeeper.yml's `tracker:` section: in each subsection every key is a name, its value a description or a new name
TRACKED: dict[str, Any] = dict.fromkeys(
    ("components", "categories", "labels", "renames", "board"), str
)
KINDS = {bool: "true or false", int: "a whole number", list: "a list of strings", str: "a string"}


class Policy(str):
    """.gatekeeper.yml's text, pure YAML, which settings() reads whole."""


def source(policy: str | None) -> str:
    """The file the policy was read from, as its messages name it."""
    return str(POLICY)


@functools.cache
def yaml12() -> Any:
    """A safe loader with YAML 1.2 booleans, the loop config's (loop_config.py): only `true` and `false` are booleans,
    so a bare `on`, `off`, `yes` or `no` stays a string, and typed() refuses it where a boolean is meant."""

    class Loader(yaml.SafeLoader):
        """YAML 1.2 booleans."""

    Loader.yaml_implicit_resolvers = {
        ch: [(tag, rx) for tag, rx in rs if tag != "tag:yaml.org,2002:bool"]
        for ch, rs in yaml.SafeLoader.yaml_implicit_resolvers.items()
    }
    Loader.add_implicit_resolver(
        "tag:yaml.org,2002:bool", re.compile(r"^(?:true|false)$"), list("tf")
    )
    return Loader


def block(text: str, file: str = str(POLICY)) -> dict[str, Any]:
    """The policy file's text, parsed whole as YAML 1.2 (yaml12); refused when it is no YAML mapping. A key set twice
    is refused, since YAML would keep the last one silently."""
    try:
        once(yaml.compose(text, Loader=yaml12()), file)
        data = yaml.load(text, Loader=yaml12())
    except yaml.YAMLError as exc:
        raise Refused(f"{file} is not YAML: {exc}") from None
    if data is None:  # an empty file: no settings
        return {}
    if not isinstance(data, dict):
        raise Refused(f"{file} is not YAML sections of `key: value`, but {data!r}")
    return data


def once(node: Any, file: str, path: str = "") -> None:
    """Refuse a key set twice in the same section of the block's YAML node tree, naming it."""
    if isinstance(node, yaml.MappingNode):
        seen = set()
        for key, value in node.value:
            if key.value in seen:
                raise Refused(f"{file}'s `{path}{key.value}` is set twice")
            seen.add(key.value)
            once(value, file, f"{path}{key.value}.")


def sections(data: dict[str, Any], file: str) -> dict[str, dict[str, Any]]:
    """The block's sections, refusing a key outside one, since every setting belongs to a section. A section with no
    keys under it is empty."""
    for name, value in data.items():
        if value is None:
            data[name] = {}
        elif not isinstance(value, dict):
            raise Refused(f"{file} has a setting `{name}` outside a section")
    return data


def pack_version() -> str:
    """The version of the gatekeeper pack running here, from the `.claude-plugin/plugin.json` above this script, else
    `unversioned`. ponytail: a copy vendored without the manifest (a consumer's `.agents/skills`) names no version."""
    for folder in Path(__file__).resolve().parents[:6]:
        manifest = folder / ".claude-plugin" / "plugin.json"
        if manifest.is_file():
            try:
                found = json.loads(manifest.read_text())
            except (OSError, ValueError):
                continue
            if (
                isinstance(found, dict)
                and found.get("name") == "gatekeeper"
                and found.get("version")
            ):
                return f"v{found['version']}"
    return "unversioned"


def unknown(file: str, where: str, key: str, known: Any, kind: str = "setting") -> None:
    """An unknown setting or section: refused when it is a near match to a key `known` holds in the same place (a
    typo, naming the key it probably meant), else said once per run on stderr and left to the caller to drop, so the
    run goes on as if it were absent (#2475): a repo's main may set a key only a newer pack knows, and every branch
    still on an older one would otherwise refuse every command until it merged main."""
    near = difflib.get_close_matches(key, [k for k in known if isinstance(k, str)], n=1, cutoff=0.8)
    if near:
        raise Refused(
            f"{file} has an unknown {kind} {where}: did you mean `{near[0]}`?"
            if kind == "setting"
            else f"{file} has an unknown settings section `{key}`: did you mean `{near[0]}`?"
        )
    if where not in DEPRECATED:
        DEPRECATED.add(where)
        print(
            f"{file} sets {where}, which this gatekeeper ({pack_version()}) doesn't know: this repo's policy needs a"
            " newer pack; merge main",
            file=sys.stderr,
        )


def typed(
    section: dict[str, Any], schema: Any, name: str, file: str = str(POLICY)
) -> dict[str, Any]:
    """A section's values checked against its schema (a map of keys, or one type for any key), refusing one that
    doesn't match it and naming the key, so a mistyped setting is never read as a rule nobody wrote. Types match
    exactly, which also refuses what YAML 1.1 reads as another type where a name was meant (`no` as false, `1.10` as
    a float), naming the key, since such a value is never the name written. A removed value (`removing`) reads as its
    replacement with one `ignored:` line per run; only `check setup` refuses it, in the working tree (removals,
    #3428)."""
    for key, value in list(section.items()):
        path = f"{name}.{key}" if name else key
        where = f"`{path}`"
        if not isinstance(
            key, str
        ):  # `on:`, `no:` or `1.10:` as a name is read as a boolean or a number
            raise Refused(f"{file}'s {where} is no name: quote it")
        kind = schema.get(key) if isinstance(schema, dict) else schema
        if kind is None:
            unknown(file, where, key, schema)
            del section[key]  # as if it were absent
            continue
        if isinstance(kind, Rows):  # a list of sections, such as `loop.gate_steps`
            if not (
                isinstance(value, list) and value and all(isinstance(row, dict) for row in value)
            ):
                raise Refused(
                    f"{file}'s {where} must be a list of sections each holding `{'`, `'.join(kind)}`"
                )
            for row in value:
                typed(row, kind, path, file)
            for unique in kind.unique:
                seen = [row[unique] for row in value]
                if twice := sorted({v for v in seen if seen.count(v) > 1}):
                    raise Refused(f"{file}'s {where} names the {unique} {twice[0]!r} twice")
        elif isinstance(kind, dict):  # a section within the section, such as `loop.head_proof`
            if not isinstance(value, dict):
                raise Refused(f"{file}'s {where} must be a section holding `{'`, `'.join(kind)}`")
            typed(value, kind, path, file)
        elif isinstance(kind, Either):  # one of several kinds, such as `loop settings`' `placement`
            for alternative in kind:
                try:
                    typed({key: value}, {key: alternative}, name, file)
                    break
                except Refused:
                    continue
            else:
                raise Refused(f"{file}'s {where} must be {kind.says}, not {value!r}")
        elif isinstance(kind, Choice):
            if isinstance(value, str) and value in getattr(kind, "removed", {}):
                instead, said = kind.removed[value][0], gone_value(file, where, value, kind)
                if (marker := f"gone {file} {path}={value}") not in DEPRECATED:
                    DEPRECATED.add(marker)
                    print(f"ignored: {said}; read as `{instead}`", file=sys.stderr)
                section[key] = value = instead
            if not (
                isinstance(value, str) and (value in kind or value in getattr(kind, "aliases", {}))
            ):
                raise Refused(f"{file}'s {where} must be one of {', '.join(kind)}, not {value!r}")
        elif isinstance(kind, tuple):  # true, false, or a list naming some of the tuple's values
            # `spec.auto`'s list may also hold a `paths` term, a list of globs (spec_paths)
            for term in value if isinstance(value, list) else []:
                if not isinstance(term, dict):
                    continue
                globs = term.get("paths")
                if list(term) != ["paths"] or not (
                    isinstance(globs, list)
                    and globs
                    and all(isinstance(g, str) and g for g in globs)
                ):
                    raise Refused(
                        f"{file}'s {where} term must be `paths`, a list of globs, not {term!r}"
                    )
            if not (
                isinstance(value, bool)
                or isinstance(value, list)
                and all(isinstance(item, dict) or item in kind for item in value)
            ):
                raise Refused(
                    f"{file}'s {where} must be true, false or a list of {', '.join(kind)}, not {value!r}"
                )
        elif kind is Number:  # a whole or a decimal number, never a bool (an int to Python)
            if type(value) not in (int, float) or not math.isfinite(
                value
            ):  # .inf and .nan are YAML floats
                raise Refused(f"{file}'s {where} must be a number, not {value!r}")
        # bool is an int to Python, so a type is matched exactly
        elif type(value) is not kind or (
            kind is list and not all(isinstance(item, str) for item in value)
        ):
            raise Refused(f"{file}'s {where} must be {KINDS[kind]}, not {value!r}")
        elif key == "required" and name == "checks" and not all(item.strip() for item in value):
            raise Refused(
                f"{file}'s {where} names a blank check: list check names, or drop the entry"
            )
        elif kind is str and isinstance(schema, dict) and not value:
            raise Refused(
                f"{file}'s {where} is empty"
            )  # a name's description may be empty, a path may not
    if isinstance(schema, Table) and (
        missing := [
            key
            for key in schema
            if key not in section
            and (key not in schema.optional or any(other in section for other in schema.together))
            and (key in schema.together or key not in schema.optional)
        ]
    ):
        raise Refused(f"{file}'s `{name}` lacks `{'`, `'.join(missing)}`")
    return section


def gone_value(file: str, where: str, value: str, kind: Choice) -> str:
    """The text naming a removed value of `kind` (`removing`), its issue and what to write instead."""
    _, issue, why = kind.removed[value]
    return f"{file}'s {where} is `{value}`, which is gone (#{issue}): {why}"


def removals(loop: str | None) -> list[str]:
    """Every removed key, section (GONE) and value (`removing`) the policy's block sets, in its order, each named as
    `check setup` refuses it: read from the parsed block apart from its schema, so a setting off its schema before
    one never hides it (#3428). Refused only where there is no block to read (block)."""
    if loop is None:
        return []
    file = source(loop)
    parsed = block(loop, file)
    found: list[str] = []

    def values(section: Any, schema: Any, name: str) -> None:
        for key, value in section.items() if isinstance(section, dict) else ():
            kind = schema.get(key) if isinstance(schema, dict) else schema
            path = f"{name}.{key}"
            if (
                isinstance(kind, Choice)
                and isinstance(value, str)
                and value in getattr(kind, "removed", {})
            ):
                found.append(gone_value(file, f"`{path}`", value, kind))
            elif isinstance(kind, dict):
                values(value, kind, path)

    def walk(parsed: dict[str, Any], prefix: str) -> None:
        for name, section in parsed.items():
            if name == "targets" and not prefix and isinstance(section, dict):
                for pattern, entry in section.items():
                    if isinstance(entry, dict):
                        walk(entry, f"targets.{pattern}.")
                continue
            for key, why in GONE.get(name, {}).items():
                if key == "" or (isinstance(section, dict) and key in section):
                    said = f"{prefix}{name}{'.' + key if key else ''}"
                    found.append(
                        f"{file}'s `{said}` is gone (#{GONE_ISSUES.get((name, key), 654)}): {why}"
                    )
            if name in SCHEMA:
                values(section, SCHEMA[name], f"{prefix}{name}")

    walk(parsed, "")
    return found


def settings(loop: str | None, *, strict: bool = False) -> dict[str, Any]:
    """The policy's block (.gatekeeper.yml, read whole), checked against
    SCHEMA: `loop`'s keys at the top level, every other section under its name and `bot` a list of `{login, paths}`;
    {} without either file, which has no rules. A file without the block is refused rather than read as one without
    rules, since a project still on the line form would otherwise lose its risk rules unnoticed. A removed key or
    section (GONE) or value (`removing`) is dropped or read as its replacement, with one `ignored:` line per run,
    since every loop step reads the base's copy, which a PR that bumps the pack and deletes the key can't yet change;
    a `strict` read refuses the first one (Gone), naming it, before any other check (removals, #3428)."""
    if loop is None:
        return {}
    if strict and (found := removals(loop)):
        raise Gone(found[0])
    file = source(loop)
    return read_sections(block(loop, file), file)


def read_sections(parsed: dict[str, Any], file: str) -> dict[str, Any]:
    """settings()' reading of a parsed block's sections, each checked against SCHEMA, `file` naming where in its
    messages: the whole file, or one `targets:` entry (targets_checked)."""
    data: dict[str, Any] = {}
    for name, section in sections(parsed, file).items():
        if (section := gone(section, name, file)) is None:
            continue  # a whole section that is gone, such as `carry_over_main`
        if name == "bot":
            for login, bot in section.items():
                where = f"bot.{login}"
                if not isinstance(login, str):
                    raise Refused(f"{file}'s `{where}` is no name: quote it")
                if bot is None:  # a login with nothing under it
                    bot = {}
                if not isinstance(bot, dict):
                    raise Refused(f"{file}'s `{where}` must be a section holding `paths`")
                if "paths" not in bot:
                    raise Refused(f"{file}'s `{where}` lacks `paths`")
                entry = {"login": login, **typed(bot, SCHEMA["bot"], where, file)}
                # not `unknown`: that name is the function this reader calls for an unknown section (#4374)
                if unwaivable := [
                    name for name in entry.get("waive", ()) if name not in BOT_WAIVABLE
                ]:
                    raise Refused(
                        f"{file}'s `{where}.waive` names {', '.join(unwaivable)}; it may name {', '.join(BOT_WAIVABLE)}"
                    )
                # a tag pin is proven only on a `branch` lane (pin_target), so a login lane would never match
                if entry.get("verifier") == "tag-pin" and "branch" not in entry:
                    raise Refused(
                        f"{file}'s `{where}.verifier` is `tag-pin`, which needs `branch`: only a branch lane's PR is"
                        " proven a pin to a released tag"
                    )
                data.setdefault("bot", []).append(entry)
        elif name == "loop":
            for key in section:
                if key in MOVED_TO_CHECKS:
                    raise Refused(
                        f"{file}'s `loop.{key}` is a check: write it as `checks.{MOVED_TO_CHECKS[key]}` (#4039)"
                    )
                if key in MOVED_TO_HOSTS:
                    raise Refused(f"{file}'s `loop.{key}` is gone (#4040): {MOVED_TO_HOSTS[key]}")
            data.update(typed(ignored(section, name, file), SCHEMA["loop"], name, file))
        elif name == "checks":
            data.update(checks_flat(typed(section, SCHEMA["checks"], name, file), file))
        elif name == "tracker":
            data["tracker"] = tracker_sections(section, file)
        elif name == "targets":
            targets_checked(section, file)
        elif name in SCHEMA:
            data[name] = typed(ignored(section, name, file), SCHEMA[name], name, file)
            if name == "practice" and "test" in data[name]:
                given = data[name]["test"]
                if isinstance(given, str):
                    if not given.strip():
                        raise Refused(f"{file}'s `practice.test` is empty")
                elif not given or not all(isinstance(item, str) and item.strip() for item in given):
                    raise Refused(
                        f"{file}'s `practice.test` must be a skill name or a non-empty list of non-empty skill names,"
                        f" not {given!r}"
                    )
            if name == "land" and "needs" in data[name]:
                data[name]["needs"] = parse_tags(
                    data[name]["needs"], f"{file}'s `land.needs`", noun="capability tag"
                )
            if data[name].get("batch_wait_seconds", 0) < 0:
                raise Refused(
                    f"{file}'s `land.batch_wait_seconds` must be a whole number, 0 or more"
                )
            if data[name].get("batch_size", 1) < 1:
                raise Refused(f"{file}'s `land.batch_size` must be a whole number, 1 or more")
            if "wait" in data[name] and name == "land":
                if span(str(data[name]["wait"])) is None:
                    raise Refused(
                        f"{file}'s `land.wait` is {data[name]['wait']!r}: write it as `2h` or `4h30m`"
                    )
                # still honoured, so a project that set it after #2199 keeps its wait (land_wait)
                deprecated(
                    "land.wait",
                    "`land --wait`'s ceiling is derived from `timeouts.run` (the queue's checks timeout plus one"
                    " more run): set `timeouts.run` instead",
                )
            for key, given in data[name].items() if name == "timeouts" else ():
                if span(given) is None:
                    raise Refused(
                        f"{file}'s `timeouts.{key}` is {given!r}: write it as days, hours, minutes and seconds"
                        " in that order, such as `90s`, `60m` or `4h15m`"
                    )
            if name == "risk" and "merge_paths" in section:
                # two sources of one list would drift, so the old name is read only alone
                if "critical_paths" in section:
                    raise Refused(
                        f"{file}'s `risk` sets both `critical_paths` and `merge_paths`, its deprecated name:"
                        " keep `critical_paths`"
                    )
                deprecated("risk.merge_paths", "name its globs `risk.critical_paths`")
            for port_name, adapter in data[name].items() if name == "adapters" else ():
                if adapter not in ADAPTERS:
                    raise Refused(unknown_adapter(file, port_name, adapter))
        else:
            unknown(file, f"`{name}`", name, SCHEMA, "section")
    return data


def targets_checked(section: dict[str, Any], file: str) -> dict[str, dict[str, Any]]:
    """`targets:` (#4240) checked: a map of base branch names or `fnmatch` globs, each holding only the sections
    TARGET_SECTIONS names, each read as the top-level section is (read_sections, its messages naming the entry). A
    section a target may not set, a nested `targets:` among them, is refused, never dropped as an unknown key is,
    since an entry that silently lost one would judge a PR by a rule nobody wrote. The entries, each {} for none."""
    found: dict[str, dict[str, Any]] = {}
    for pattern, entry in section.items():
        if not (isinstance(pattern, str) and pattern.strip()):
            raise Refused(
                f"{file}'s `targets` names {pattern!r}, which is no branch name or glob: quote it"
            )
        where = f"{file}'s `targets.{pattern}`"
        entry = {} if entry is None else entry
        if not isinstance(entry, dict):
            raise Refused(
                f"{where} must be a section of policy sections ({', '.join(TARGET_SECTIONS)})"
            )
        if "targets" in entry:
            raise Refused(
                f"{where} holds a `targets:` of its own: a target entry sets policy sections alone"
            )
        if stray := [name for name in entry if name not in TARGET_SECTIONS]:
            raise Refused(
                f"{where} sets `{stray[0]}`, which a target may not set: it may set {', '.join(TARGET_SECTIONS)}"
            )
        read_sections(copy.deepcopy(entry), where)
        found[pattern] = entry
    return found


def target_for(branch: str | None, targets: dict[str, Any]) -> str | None:
    """The `targets:` key that applies to the base `branch` (#4240): the entry named exactly `branch`, else the first
    declared one whose glob matches it (`fnmatch.fnmatchcase`, where `*` also matches `/`); None for no entry or no
    branch. No branch name is special: the base is the PR's own (`baseRefName`, `--base`), else the default branch."""
    if not branch:
        return None
    if branch in targets:
        return branch
    return next((pattern for pattern in targets if fnmatch.fnmatchcase(branch, pattern)), None)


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


def targeted(text: str | None, branch: str | Callable[[], str | None] | None) -> str | None:
    """.gatekeeper.yml's `text` as it applies to a PR into the base `branch` (a name, or a callable asked only where
    the file has `targets:`): the text itself where it has none, so a file without `targets:` reads byte for byte as
    before; else, once the whole file is checked (settings, targets_checked), its top-level sections with the entry
    target_for picks deep-merged over them (deep_merged), without `targets:`, as YAML, saying once on stderr which
    entry applied. No entry matching leaves the top-level sections as they are."""
    if text is None:
        return None
    parsed = block(text, source(text))
    if "targets" not in parsed:
        return text
    settings(Policy(text))  # the whole file, every entry included, refused before any of it is used
    targets = parsed.get("targets") or {}
    name = branch() if callable(branch) else branch
    key = target_for(name, targets)
    base = {k: v for k, v in parsed.items() if k != "targets"}
    if key is None:
        merged = base
    else:
        merged = deep_merged(base, targets[key])
        applied(key, name or "")
    dumped = yaml.safe_dump(merged, sort_keys=False, allow_unicode=True, default_flow_style=False)
    return Policy("" if not merged else dumped)


@functools.cache
def applied(key: str, branch: str) -> None:
    """One line per run and entry, however often the policy is read."""
    print(f"approvals.py: {POLICY}'s `targets.{key}` applies to the base {branch}", file=sys.stderr)


DEPRECATED: set[str] = set()


# keys a policy may still set that no longer do anything, since land runs no gate (#1872): each is said once on
# stderr and dropped, so a consumer's older policy file still parses
IGNORED = {
    "land": ("gate_on", "cloud_gate_timeout_seconds", "host_gate"),
}


# settings and sections a policy may no longer set (#654): each named once per run on stderr as gone, with what replaced
# it, and dropped, since every loop step reads the base's policy, which a PR that bumps the pack and deletes the key
# can't yet change (#3428); `check setup` refuses one in the working tree's policy, the copy a change writes, since a
# policy that still names one expects a path (a project's own queue, a verdict carried by a glob list, a repo with no
# CI) the pack no longer has
APPROVERS_WHY = (
    "delete it: an approval is the label itself (`approved:spec`, `approved:plan`, `approved:merge`), from whoever"
    " GitHub let add it, never a bot, and the gate reads no setting for who may approve (#3181)"
)
GONE = {
    "land": {
        "where": "name what `land` needs in `land.needs`, a list of capability tags the host or cloud route must offer"
        " (`env:loop-work` where it must avoid a production host, `net:forge-direct` where it needs direct forge merge"
        " writes; `both` is no `needs`): see policy.md's `land.needs`"
    },
    "loop": {
        "ci": "land merges every landable PR as one batch and runs no gate of its own: remove it",
        "batch_queue": "land merges every landable PR as one batch: remove it",
        "approvers": APPROVERS_WHY,
        "owner": APPROVERS_WHY,
        "delegate": APPROVERS_WHY,
        "delegate_spec": APPROVERS_WHY,
        "opt_out": "it is `loop.required`, inverted: write `required: false` where a person may work outside the loop"
        " (`required: true`, the default, holds a PR with no loop trail)",
    },
    "carry_over_main": {
        "": "a merge of the base into a PR head carries its verdict only when it adds nothing (same tree, or a clean merge"
        " of the base): remove the section"
    },
}


# the issue that removed a key of GONE, where it isn't #654
GONE_ISSUES = {
    ("land", "where"): 3133,
    ("loop", "opt_out"): 3183,
    ("loop", "approvers"): 3181,
    ("loop", "owner"): 3181,
    ("loop", "delegate"): 3181,
    ("loop", "delegate_spec"): 3181,
}


def gone(section: Any, name: str, file: str) -> Any:
    """`section` without the keys of GONE, each said in one `ignored:` line on stderr once per run, naming it and
    what replaced it; None for a section that is gone whole, which the caller skips. `check setup` refuses them in
    the working tree instead (removals)."""
    for key, why in GONE.get(name, {}).items():
        if key == "" or (isinstance(section, dict) and key in section):
            issue = GONE_ISSUES.get((name, key), 654)
            said = f"{name}{'.' + key if key else ''}"
            text = f"{file}'s `{said}` is gone (#{issue}): {why}"
            if (marker := f"gone {file} {said}") not in DEPRECATED:
                DEPRECATED.add(marker)
                print(f"ignored: {text}", file=sys.stderr)
            if key == "":
                return None
            section = {k: v for k, v in section.items() if k != key}
    return section


def ignored(section: dict[str, Any], name: str, file: str) -> dict[str, Any]:
    """`section` without the keys IGNORED lists for it, each said in one line on stderr, once per run, never fatal."""
    for key in IGNORED.get(name, ()):
        if key in section and (said := f"{name}.{key}") not in DEPRECATED:
            DEPRECATED.add(said)
            print(
                f"ignored: {file}'s `{said}` does nothing, since land runs no gate (#1872): remove it",
                file=sys.stderr,
            )
    return {key: value for key, value in section.items() if key not in IGNORED.get(name, ())}


def deprecated(name: str, instead: str = "land batches every landable PR (#650)") -> None:
    """Say once per run, on stderr, that a command or setting goes in the next release, and what replaces it: a
    project's own queue keeps working until it adopts the batch `land`."""
    if name not in DEPRECATED:
        DEPRECATED.add(name)
        print(f"deprecated: {name} goes in the next release; {instead}", file=sys.stderr)


# ---- .gatekeeper.yml's `checks:` section: the repo's check commands, read flat under the settings keys the rest of
# the gatekeeper has always read (CHECK_KEYS), one reader for every script (check_setting)
CHECK_KEYS = {
    "gate": "gate",
    "steps": "gate_steps",
    "machine_exit": "machine_exit",
    "required": "required_checks",
    "affected": "affected_tests",
    "report": "test_report",
    "cost": "gate_cost",
    "acceptance": "acceptance",
    "gate_base": "gate_base",
    "wall_clock_variable": "wall_clock_variable",
}
# a check a `loop:` section may no longer hold: refused, naming its `checks:` key, since read as unknown it would drop the gate
# the keys a command refusal names, as the file spells them (command_line)
SAID_AS = {"gate": "checks.gate", "pre_land": "loop.pre_land"}
MOVED_TO_CHECKS = {
    "gate": "gate",
    "gate_steps": "steps",
    "machine_exit": "machine_exit",
    "required_checks": "required",
}
# `loop.` keys that said what a host is, which the host itself now says (#4040), with what to write instead
MOVED_TO_HOSTS = {
    "gate_exclude_hosts": "a host is no repo's to exclude: mark each such host `placement: manual`, or give it the"
    " `orchestration` capability, in Omnigent or in its ~/.agents/loop.local.yml `host:`, and remove the key",
}
VARIABLE = re.compile(r"[A-Za-z_]\w*")


def checks_flat(section: dict[str, Any], file: str) -> dict[str, Any]:
    """`checks:`'s checked values under the settings keys CHECK_KEYS names: `cost` as Fractions (`reserve_gb` None where
    unset), `acceptance` as `acceptance.tests` and `acceptance.budget` (spec, nightly minutes)."""
    flat: dict[str, Any] = {}
    for key, value in section.items():
        if key == "cost":
            cost = {
                "cores": Fraction(str(value["cores"])),
                "gb": Fraction(str(value["gb"])),
                "reserve_gb": (
                    Fraction(str(value["reserve_gb"])) if "reserve_gb" in value else None
                ),
            }
            if cost["cores"] <= 0 or cost["gb"] <= 0:
                raise Refused(f"{file}'s `checks.cost` needs a `cores` and a `gb` above 0")
            if cost["reserve_gb"] is not None and cost["reserve_gb"] < 0:
                raise Refused(f"{file}'s `checks.cost.reserve_gb` must be 0 or more")
            flat["gate_cost"] = cost
        elif key == "acceptance":
            if "tests" in value:
                flat["acceptance.tests"] = value["tests"].strip().strip("`").strip()
            if "budget" in value:
                spec, nightly = float(value["budget"]["spec"]), float(value["budget"]["nightly"])
                if spec < 0 or nightly < 0:
                    raise Refused(f"{file}'s `checks.acceptance.budget` minutes must be 0 or more")
                flat["acceptance.budget"] = (spec, nightly)
        else:
            if key in ("gate_base", "wall_clock_variable") and not VARIABLE.fullmatch(value):
                raise Refused(f"{file}'s `checks.{key}` names {value!r}, which is no variable name")
            flat[CHECK_KEYS[key]] = value
    return flat


def check_setting(policy: str | None, key: str) -> Any:
    """One check value of the policy (settings' flat key: `affected_tests`, `test_report`, `gate_cost`,
    `acceptance.tests`, `acceptance.budget`, `gate_base`, `wall_clock_variable`, ...), None where it is unset: the one
    reader of `checks:`, so no script parses the file on its own."""
    return settings(policy).get(key)


def tracker_sections(section: Any, file: str = str(POLICY)) -> dict[str, dict[str, str]]:
    """`tracker:`'s subsections, checked against TRACKED: each subsection's names with their text. `components` and
    `categories` name a label bare (`billing`) or in full (`area:billing`)."""
    if section is None:
        return {}
    if not isinstance(section, dict):
        raise Refused(f"{file}'s `tracker` must be a section")
    data = {name: {} if value is None else value for name, value in section.items()}
    for name, value in data.items():
        if not isinstance(value, dict):
            raise Refused(f"{file}'s `tracker.{name}` must be a section of names")
    for name in [name for name in data if name not in TRACKED]:
        unknown(file, f"`tracker.{name}`", name, TRACKED, "section")
    return {
        name: typed(value, TRACKED[name], f"tracker.{name}", file)
        for name, value in data.items()
        if name in TRACKED
    }


def tracker_settings(tracker: str) -> dict[str, dict[str, str]]:
    """The policy's `tracker:` section (tracker_sections) of `tracker`, .gatekeeper.yml's text; {} without one."""
    return tracker_sections(block(tracker).get("tracker"))


def is_bot(actor: dict[str, Any] | None) -> bool:
    """Whether an account is a bot or an app, from the type GitHub gives it: GraphQL's `__typename` (`Bot`, `App`) on a
    label event's actor or a comment's author, REST's `type` (`Bot`) on a status's creator, or a `[bot]` login. An
    automation token acts for automation, so it never approves its own work (a code rule, no setting)."""
    actor = actor or {}
    kind = actor.get("__typename") or actor.get("type") or ""
    return kind in ("Bot", "App") or str(actor.get("login") or "").endswith("[bot]")


def is_approver(actor: dict[str, Any] | None, label: bool = False) -> bool:
    """Whether the account's approval counts: a person (never a bot, is_bot), and for a label whoever GitHub let add it
    (labelling takes triage access), else the account running this or a writer, since a status or a comment is anyone's
    to write on a public repo. No policy key decides it: an approval is the label, or the go or record a person writes."""
    login = (actor or {}).get("login")
    if not login or is_bot(actor):
        return False
    return label or login == viewer() or writer(login)


def spec_auto(loop: str | None) -> bool:
    """Whether .gatekeeper.yml's `spec.auto` is true, under which a risk rule holds the spec instead of the merge."""
    return settings(loop).get("spec", {}).get("auto") is True


def spec_kinds(loop: str | None) -> set[str]:
    """The kinds of spec .gatekeeper.yml's `spec.auto` list names (SPEC_KINDS), which the policy approves; empty when it
    is no list."""
    auto = settings(loop).get("spec", {}).get("auto")
    return {kind for kind in auto if isinstance(kind, str)} if isinstance(auto, list) else set()


def spec_paths(loop: str | None) -> list[str]:
    """The globs of .gatekeeper.yml's `spec.auto` `paths` terms, inside which a spec carrying SCOPED is approved by policy
    (scoped); empty without one."""
    auto = settings(loop).get("spec", {}).get("auto")
    terms = [term for term in auto if isinstance(term, dict)] if isinstance(auto, list) else []
    return [glob for term in terms for glob in term["paths"]]


def matches(terms: dict[str, Any], labels: set[str], paths: list[str] | None) -> str | bool | None:
    """The first term of a rule (`always`, a label, a path glob) that holds on labels and paths, as the gate quotes
    it; False when none does, None when only its paths could and the gate doesn't have them all (the loop judges it).
    The `verifier` term never holds here: ruled() adds the verifier's judgment."""
    if terms.get("always"):
        return "always"
    for label in terms.get("labels", []):
        if label in labels:
            return f"label `{label}`"
    for glob in terms.get("paths", []):
        if any(fnmatch.fnmatch(path, glob) for path in paths or []):
            return f"path `{glob}`"
    return None if paths is None and terms.get("paths") else False


# an incubating feature's PR and its tracking epic carry this label (policy.md, `incubating`)
INCUBATING = "incubating"
# the body line naming the epic that tracks the feature an incubating PR belongs to
INCUBATES = re.compile(r"^[ \t>*-]*Incubates:[ \t]+#(\d+)\b", re.MULTILINE | re.IGNORECASE)
GRADUATES = re.compile(r"^[ \t>*-]*Graduates:?[ \t]+#(\d+)\b", re.MULTILINE | re.IGNORECASE)
# the first words of the comment that graduates an epic; the epic workflow (incubating-epic.yml) reads them
GRADUATED = "Graduated by"
# the requirements `incubating.waive` may name; an eligible PR stops owing each (incubation)
WAIVABLE = ("evidence", "proof_run", "verifier", "full_gate", "coverage")


def graduation(pull: dict[str, Any], issues: list[dict[str, Any]]) -> list[str]:
    """One line per `incubating` issue the PR would close without a `Graduates #<n>` line for it: an epic stays open
    while the feature incubates, and graduating is the merge of a full-loop PR that says so (gatekeeper.py graduate)."""
    body = pull["body"] or ""
    kinds = links(body)
    said = {int(n) for n in GRADUATES.findall(QUOTED.sub("", body))}
    return [
        f"PR #{pull['number']} would close #{issue['number']}, which is labelled `{INCUBATING}`: an incubating issue"
        f" stays open until a PR graduates it (`Graduates #{issue['number']}`, with the full loop); use `Part of`"
        f" for a slice"
        for issue in issues
        if INCUBATING in names(issue)
        and kinds.get(issue["number"], CLOSES) == CLOSES
        and issue["number"] not in said
    ]


def incubation(
    pull: dict[str, Any], issues: list[dict[str, Any]], loop: str | None
) -> tuple[set[str], list[str]]:
    """The requirements an incubating PR doesn't owe, and a line when its label can't stand. The label is a claim, like
    SCOPED: without an `incubating` policy section it means nothing, and with one it holds only while the PR is eligible
    (ineligible), else the PR owes the full loop. `incubating.waive` names the waived requirements (WAIVABLE; default all)."""
    policy = settings(loop).get(INCUBATING)
    if policy is None or INCUBATING not in names(pull):
        return set(), []
    if GRADUATES.search(QUOTED.sub("", pull["body"] or "")):
        return set(), [
            f"PR #{pull['number']} graduates an issue, so it owes the full loop, not the `{INCUBATING}` waivers"
        ]
    waive = policy.get("waive", list(WAIVABLE))
    if unknown := [name for name in waive if name not in WAIVABLE]:
        raise Refused(
            f"{source(loop)}'s `incubating.waive` names {', '.join(unknown)}; it may name {', '.join(WAIVABLE)}"
        )
    if why := ineligible(pull, issues, loop, policy.get("append_paths", [])):
        return set(), [
            f"PR #{pull['number']} is labelled `{INCUBATING}`, but {why}: it owes the full loop"
        ]
    return set(waive), []


# the variables a gate run takes only from tier()
INCUBATING_ENV = ("GATE_INCUBATING", "GATE_INCUBATING_WAIVES")


def tier(pull: dict[str, Any], loop: str | None) -> list[str]:
    """The variables an eligible incubating PR's gate run takes from this process (gate's `passed`): `GATE_INCUBATING=1`
    and `GATE_INCUBATING_WAIVES`, the waived names (incubation) comma-joined, both set here. The gate command reads them
    and runs less (a project's own task decides what `full_gate`, `proof_run` and `coverage` skip). They sit in the
    command and env of the pass it records, so that pass is keyed apart from a full one and never stands in for it. An
    ineligible or unlabelled PR gets none: its gate runs in full."""
    if INCUBATING not in settings(loop) or INCUBATING not in names(pull):
        return []
    issues = adopted(closing_issues(pull), loop)
    waived, _ = incubation(pull, issues, loop)
    if not waived:
        return []
    os.environ["GATE_INCUBATING"] = "1"
    os.environ["GATE_INCUBATING_WAIVES"] = ",".join(sorted(waived))
    return list(INCUBATING_ENV)


def ineligible(
    pull: dict[str, Any], issues: list[dict[str, Any]], loop: str | None, appendable: list[str]
) -> str | None:
    """Why the PR can't be incubating, or None: its body names an open epic labelled `incubating` (`Incubates: #<n>`);
    every file is added, or modified with no line deleted and matching `append_paths` (a file new features append to);
    and the change doesn't rate high or critical (risk). A deleted or renamed file, a removed line, a file outside the
    list, or a file list the gate can't read in full is existing code touched, which the full loop covers."""
    found = INCUBATES.search(QUOTED.sub("", pull["body"] or ""))
    if not found:
        return "its body has no `Incubates: #<epic>` line"
    try:
        epic = issue_node(int(found[1]))
    except (Refused, subprocess.CalledProcessError):
        return f"epic #{found[1]} can't be read"
    if INCUBATING not in names(epic) or epic.get("state") != "OPEN":
        return f"#{found[1]} is not an open issue labelled `{INCUBATING}`"
    files = pull["files"]
    if (files.get("totalCount") or 0) > len(files["nodes"]):
        return "GitHub can't give every file the PR changes"
    for file in files["nodes"]:
        kind, path = file.get("changeType"), file["path"]
        if kind == "ADDED" or (
            kind == "MODIFIED"
            and file.get("deletions") == 0
            and any(fnmatch.fnmatch(path, glob) for glob in appendable)
        ):
            continue
        return f"it changes existing code (`{path}`, {str(kind).lower()})"
    # risk() drops a term the spec hold answered (`spec.auto`), which would let an added `.github/` file through; the
    # paths a rule names are existing code's boundary here whoever approved the spec, so read them directly
    if (
        why := risk(pull, issues, loop)
        or ruled(names(pull), touched(pull), loop)
        or critical(pull, loop)
    ):
        return f"it rates high or critical ({why})"
    return None


def unowed(
    pull: dict[str, Any], loop: str | None, revert: int | None, waived: set[str]
) -> str | None:
    """Why the PR owes no verifier pass, and so no independent rerun either (rerun_gap, rerun_state), or None: it is
    an exact revert (`revert`, reverts), a `bot` section names it (exempt), or it is an incubating PR whose `waived`
    (incubation) holds `verifier`. One rule, so `check merge` and `check rerun` never disagree on it."""
    if revert is not None:
        return f"it is an exact revert of #{revert}"
    if "verifier" in waived:
        return "it is incubating and waives the verifier"
    if exempt(pull, loop):
        return "a `bot` section of the policy names it"
    return None


def exempt(pull: dict[str, Any], loop: str | None) -> bool:
    """Whether the PR needs no verifier review: a `bot.<name>` section of .gatekeeper.yml names it (exempting)."""
    return exempting(pull, loop) is not None


def bot_waives(pull: dict[str, Any], loop: str | None) -> set[str]:
    """The body/spec requirements a matching `bot.<name>` section explicitly waives (`waive`: `issue`, `evidence`).
    Empty unless `laning()` matches the PR (paths, author/branch, no `verify` label, no unverified commits/moves),
    whatever its `verifier` asks: a `required` lane waives them and still needs its review (#4459)."""
    bot = laning(pull, loop)
    return set(bot.get("waive", ())) if bot is not None else set()


def exempting(pull: dict[str, Any], loop: str | None) -> dict[str, Any] | None:
    """The `bot.<name>` section that names the PR (laning) when it exempts the PR from verifier review, or None: a
    lane whose `verifier` is `required` names the PR for its waivers and the tracking rules, yet still needs a
    satisfied verdict on the head (#4459)."""
    bot = laning(pull, loop)
    return bot if bot is not None and bot.get("verifier", "exempt") != "required" else None


def laning(pull: dict[str, Any], loop: str | None) -> dict[str, Any] | None:
    """The `bot.<name>` section of .gatekeeper.yml that names the PR and covers every file it changes with one of its
    `paths` (lock and manifest files), or None. A section names a bot by its login, or, with `branch`, a head-branch
    prefix (`renovate/`), for an updater that opens its PRs under a person's token; then the head must be this
    repository's own branch, since a fork's PR may name any branch and only a writer pushes one here. GitHub's GraphQL
    spells a bot's login without the `bot` REST and the setting write, so both compare without it; a person can't
    hold a bot's login, so for a login the author's type is checked too. Every commit's author must be the PR's
    author, and its committer the author or no account (GitHub's web-flow committer on a bot's or an API's commits),
    since another person's push or rebase of its branch is a change no verifier saw. Under a `branch` section an
    author with no account counts as the PR's author too, as a committer does: a cloud worker commits as a git
    identity GitHub ties to no one, and only a writer can push that branch here. A `Co-Authored-By:` trailer names
    no one here: it is text the committer wrote in the message, not another account's push, and GitHub resolves it
    into the commit's `authors` list, so only the commit's own `author` is read. A renamed or copied file refuses
    it, since GraphQL gives only the new path, which may hide code moved onto a lock file's name, and so does the
    label `verify`, which asks for the review (a major update). No entry, or more files or commits than the gate
    reads: no exemption. Under a `branch` section a pack bump whose files are a released tag's byte for byte
    (pin_target) needs neither the commit check nor the move check: a cloud agent commits as an address GitHub may
    tie to a stranger's account (`noreply@anthropic.com` is the user `claude`'s), so who committed proves nothing,
    while the branch (only a writer pushes it) and the release's own bytes do, and the tag proves its moves too. A
    section whose `verifier` is `tag-pin` names the PR only on that proof, never on the commit check alone, since a
    pack bump's own author and committer prove nothing about its bytes (#4459)."""
    labels = {label["name"] for label in pull["labels"]["nodes"]}
    if "verify" in labels:
        return None
    author, files = pull.get("author") or {}, paths(pull)
    if not files:
        return None
    login = (author.get("login") or "").removesuffix("[bot]").lower()
    if not login:
        return None
    moved = moved_files(pull) != []
    commits = pull.get("authored") or {}
    nodes = commits.get("nodes") or []
    complete = bool(nodes) and (commits.get("totalCount") or 0) <= len(nodes)
    released: list[bool] = []

    def proven(bot: dict[str, Any]) -> bool:
        """Whether a `branch` section's PR is a pin to a released tag byte for byte (pin_target), read once."""
        if "branch" not in bot:
            return False
        if not released:
            released.append(pin_target(pull) is not None)
        return released[0]

    # each commit's author and committer login; None for no GitHub account
    accounts = [
        tuple(
            ((node["commit"].get(role) or {}).get("user") or {}).get("login") or None
            for role in ("author", "committer")
        )
        for node in nodes
    ]

    def by(bot: dict[str, Any]) -> bool:
        """Whether every commit is the PR author's; under a `branch` section an author with no account is too."""
        if not complete:
            return False
        for wrote, committer in accounts:
            if wrote is None and "branch" not in bot:
                return False
            if any(
                name.removesuffix("[bot]").lower() != login
                for name in (wrote, committer)
                if name is not None
            ):
                return False
        return True

    def names(bot: dict[str, Any]) -> bool:
        if "branch" in bot:
            return not pull["isCrossRepository"] and pull["headRefName"].startswith(bot["branch"])
        return (
            author.get("__typename") == "Bot"
            and bot["login"].removesuffix("[bot]").lower() == login
        )

    return next(
        (
            bot
            for bot in settings(loop).get("bot", [])
            if names(bot)
            and all(any(fnmatch.fnmatch(path, glob) for glob in bot["paths"]) for path in files)
            and (
                proven(bot)
                if bot.get("verifier") == "tag-pin"
                else ((not moved and by(bot)) or proven(bot))
            )
        ),
        None,
    )


# the packs a pack bump moves: an `apm.yml` dependency on one of this repository's packs, whose `ref:` line is all a
# bump changes
PACK_PREFIX = "kzarzycki/agent-skills/"
PACK_NAME_RE = r"[a-z0-9][a-z0-9_-]*"


def release_pattern(pack: str) -> str:
    """The `ref:` values a bump may give the pack `pack`: a version or a range of one (`^0.36.0`, `0.36.0`), or the
    pack's own tag, stable (`engineering-v0.36.0`) or its `-dev` line (`omnigent-v0.1.34-dev`, `-next` before #3334); never a
    branch or a commit, which no release review saw, nor another pack's tag."""
    tag = re.escape(pack) + r"-v\d+\.\d+\.\d+(?:-dev|-next)?"
    return r"(?:(?:\^|~|>=|=)?v?\d+\.\d+\.\d+|" + tag + ")"


def release_line(pack: str) -> re.Pattern[str]:
    """A `ref:` line naming a release of the pack (release_pattern)."""
    return re.compile(
        r"^[ \t]*(?:-[ \t]+)?ref:[ \t]*(['\"]?)" + release_pattern(pack) + r"\1[ \t]*(?:#.*)?$"
    )


ITEM_LINE = re.compile(r"^([ \t]*)-[ \t]+")
GIT_LINE = re.compile(
    r"^[ \t]*(?:-[ \t]+)?git:[ \t]*['\"]?"
    + re.escape(PACK_PREFIX)
    + "("
    + PACK_NAME_RE
    + r")(?:\.git)?['\"]?[ \t]*$"
)


def mechanical(pull: dict[str, Any], loop: str | None) -> str | None:
    """Why the PR is no mechanical pack bump, whose spec then needs no approval, or None when it is one: a `branch`
    section of `bot` exempts it (exempting); it changes the root `apm.yml`, so it moves a pack; and every `apm.yml`
    it changes changes only `ref:` lines of dependencies on this repository's packs (PACK_PREFIX), one or several,
    each to a release of its own pack, stable or `-dev` (ref_only), so the rest of the diff is the lock and
    generated files the section's `paths` cover. The releases such a bump pins were reviewed and tagged already.
    A PR that leaves `apm.yml` alone (an updater's lock-only PR, a hand edit of a generated file), any other
    `apm.yml` change, a login section's PR, or a patch GitHub can't give keeps the spec gate."""
    bot = exempting(pull, loop)
    if bot is None or "branch" not in bot:
        return "no `bot` section with a `branch` exempts it"
    manifests = [path for path in paths(pull) or [] if path.rsplit("/", 1)[-1] == "apm.yml"]
    if "apm.yml" not in manifests:
        return (
            f"it doesn't change `apm.yml`'s `{PACK_PREFIX}<pack>` `ref:` lines, so it moves no pack"
        )
    changes = changed(pull)
    if changes is None:
        return "GitHub can't give its `apm.yml` patch"
    patches = {change.get("filename"): change.get("patch") for change in changes}
    for path in manifests:
        if not ref_only(patches.get(path) or ""):
            return f"`{path}` changes more than the `ref:` lines of its `{PACK_PREFIX}<pack>` dependencies"
    return None


def ref_only(patch: str) -> bool:
    """Whether a unified diff of `apm.yml` changes only `ref:` lines of dependencies on this repository's packs, each
    to another release of that pack: every run of edits is one `ref:` line removed and then one added, each naming
    a release of its item's pack (release_pattern), the item holding a GIT_LINE for it on its own side of the hunk
    (pack_item). Several packs may move in one diff, each in its own item. Any line that is no hunk header,
    context, edit or `\\ No newline` marker fails it, and so does an item whose `git:` line is out of the hunk's
    context."""
    hunks: list[list[str]] = []
    for line in patch.split("\n"):
        if line.startswith("@@"):
            hunks.append([])
        elif hunks and line[:1] in (" ", "-", "+"):
            hunks[-1].append(line)
        elif hunks and line.startswith("\\"):  # \ No newline at end of file
            continue
        elif line:
            return False
    edited = 0
    for hunk in hunks:
        at = 0
        while at < len(hunk):
            if hunk[at][:1] == " ":
                at += 1
                continue
            run = at
            while run < len(hunk) and hunk[run][:1] in "-+":
                run += 1
            if [line[:1] for line in hunk[at:run]] != ["-", "+"]:
                return False
            for edit in range(at, run):
                pack = pack_item(hunk, edit, " " + hunk[edit][:1])
                if pack is None or not release_line(pack).match(hunk[edit][1:]):
                    return False
            old, new = (pack_item(hunk, edit, " " + hunk[edit][:1]) for edit in (at, at + 1))
            if old != new:
                return False
            edited += 1
            at = run
    return edited > 0


def pack_item(hunk: list[str], edit: int, side: str) -> str | None:
    """The pack whose list item holds line `edit` of `hunk` on its side of the diff (`side`: the context and the
    edits of that side, ` -` old or ` +` new), or None: the item opens at the nearest `- ` line at or above it,
    runs while lines are indented past that dash, and holds a GIT_LINE naming a pack of PACK_PREFIX."""
    lines = [line for line in hunk if line[:1] in side]
    text = [line[1:] for line in lines]
    at = sum(1 for line in hunk[:edit] if line[:1] in side)

    def indent(line: str) -> int:
        return len(line) - len(line.lstrip(" \t"))

    start = at
    while start >= 0 and not ITEM_LINE.match(text[start]):
        start -= 1
    if start < 0:
        return None
    depth = len(ITEM_LINE.match(text[start])[1])
    end = start + 1
    while end < len(text) and text[end].strip() and indent(text[end]) > depth:
        end += 1
    if at >= end:
        return None
    named = [found[1] for line in text[start:end] if (found := GIT_LINE.match(line))]
    return named[0] if len(named) == 1 else None


REST_FILE_CAP = 3000  # the most files GitHub's REST list of a PR holds


def changed(pull: dict[str, Any]) -> list[dict[str, Any]] | None:
    """The PR's REST file list (pr_changes), read once per PR and kept on the pull; None when GitHub can't give it."""
    if "changes" not in pull:
        try:
            pull["changes"] = pr_changes(pull["number"])
        except (subprocess.CalledProcessError, OSError, ValueError, KeyError):
            return None
    return pull["changes"]


def paths(pull: dict[str, Any]) -> list[str] | None:
    """The files the PR changes. Past the one page of 100 GraphQL gives, the full list comes from REST (changed());
    None when that read fails or GitHub capped it (3000 files, or fewer than the PR's count), so a rule on paths holds
    rather than misses one. A rule on paths reads touched(), which adds a moved file's old name."""
    files = pull["files"]
    found = [file["path"] for file in files["nodes"]]
    total = files.get("totalCount") or 0
    if total <= len(found):
        return found
    changes = changed(pull)
    if changes is None:
        return None
    found = [change["filename"] for change in changes if change.get("filename")]
    return None if len(found) >= REST_FILE_CAP or len(found) < total else found


def moved_files(pull: dict[str, Any]) -> list[str] | None:
    """The renamed or copied files' new paths: GraphQL's nodes when its page holds every file, else the REST entries
    (changed()); None when that list can't be read. The one reader of a move, for touched() and exempt()."""
    files = pull["files"]
    if (files.get("totalCount") or 0) <= len(files["nodes"]):
        return [f["path"] for f in files["nodes"] if f.get("changeType") in ("RENAMED", "COPIED")]
    changes = changed(pull)
    if changes is None:
        return None
    return [c["filename"] for c in changes if c.get("status") in ("renamed", "copied")]


def touched(pull: dict[str, Any]) -> list[str] | None:
    """Every path the PR touches on either side of the change: each file's path (a deleted file's is its old one), and
    a renamed or copied file's old name too (previous), since moving a file across a boundary changes both sides;
    None when the file list can't be read in full (paths()), or when any moved file's old name can't be read, so a rule
    on paths holds rather than misses one. The one place the gate reads renames (#791 reads them here too)."""
    found = paths(pull)
    if found is None:
        return None
    moved = moved_files(pull)
    if moved is None:
        return None
    if moved:
        old = previous(pull)
        # every moved file needs its own old name: a response that lacks one (an entry without it, a file list that
        # changed between the two reads) proves nothing about where it came from
        if old is None or not all(old.get(path) for path in moved):
            return None
        found = found + [old[path] for path in moved if old[path] not in found]
    return found


def previous(pull: dict[str, Any]) -> dict[str, str] | None:
    """Each renamed or copied file's old name by its new one, which GitHub's GraphQL omits, read from the PR's REST
    file list (changed()); None when GitHub can't give the list."""
    changes = changed(pull)
    if changes is None:
        return None
    return {
        change["filename"]: change["previous_filename"]
        for change in changes
        if change.get("filename") and change.get("previous_filename")
    }


def ruled(
    labels: set[str], files: list[str] | None, loop: str | None, judged: str | None = None
) -> str | None:
    """Why .gatekeeper.yml's `risk` rule holds on these labels and files, or None; paths the gate can't judge for want of the
    files hold, since nothing else would enforce them. `judged` is why the verifier holds the change high (judged()),
    which its `verifier` term reads; None where no verdict is read, such as a spec before the build."""
    terms = settings(loop).get("risk", {})
    hit = matches(terms, labels, files)
    if hit:
        return f"it matches a risk rule ({hit})"
    if hit is None:
        return "the gate can't read every file the PR changes, so the risk rule's `paths` hold until a person judges them"
    if judged and terms.get("verifier"):
        return f"it matches a risk rule (verifier): {judged}"
    return None


def critical_globs(loop: str | None) -> tuple[str, list[str]]:
    """The key naming the critical paths, `critical_paths` or its deprecated name `merge_paths` (settings() refuses
    both), and its globs."""
    terms = settings(loop).get("risk", {})
    key = "merge_paths" if "merge_paths" in terms else "critical_paths"
    return key, terms.get(key, [])


def critical(pull: dict[str, Any], loop: str | None) -> str | None:
    """Why the change rates `critical`, or None: it touches a path `risk.critical_paths` names, whatever its labels,
    `spec.auto` and the verifier's `Risk:` line say. Files the gate can't read hold, as a risk rule's `paths` do."""
    key, globs = critical_globs(loop)
    if not globs:
        return None
    sole = levels(loop)["critical"]["merge"] == "approval"
    files = touched(pull)
    if files is None:
        who = "an approver judges" if sole else "a person judges"
        return (
            f"the gate can't read every file the PR changes, so `risk.{key}` holds until {who} them"
        )
    for glob in globs:
        for path in files:
            if fnmatch.fnmatch(path, glob):
                why = f"it touches `{path}`, which `risk.{key}` names (`{glob}`)"
                return why + ", so only an approver approves its merge" if sole else why
    return None


def levels(loop: str | None) -> dict[str, dict[str, Any]]:
    """What each level (LEVELS) asks of the spec (SPEC_ACTIONS) and the merge (MERGE_ACTIONS), and whether its merge
    needs an independent rerun of the head's selection (`rerun`, rerun_gap): .gatekeeper.yml's `levels`, each key it
    leaves out at its default, which is the rule before levels existed: `low` {policy, gates}; `high` {policy, go}, or
    under `spec.auto: true` {owner, gates}, since there the owner approved the change before it was built; `critical`
    {policy, owner}; `rerun` false at every level (#2472): a repo opts in once it has a workflow that pushes the rerun record
    (#2240), since for a high-risk change a red the nightly finds is found too late."""
    high: dict[str, Any] = (
        {"spec": "approval", "merge": "gates"}
        if spec_auto(loop)
        else {"spec": "policy", "merge": "go"}
    )
    table: dict[str, dict[str, Any]] = {
        "low": {"spec": "policy", "merge": "gates", "rerun": False},
        "high": {**high, "rerun": False},
        "critical": {"spec": "policy", "merge": "approval", "rerun": False},
    }
    for level, actions in settings(loop).get("levels", {}).items():
        table[level] = {**table[level], **actions}
    return table


def terms(
    pull: dict[str, Any], issues: list[dict[str, Any]], loop: str | None
) -> Iterator[tuple[str, bool, str]]:
    """The risk terms that hold on the change, in the order the gate quotes them, each as (level, after, why): `high`
    for `risk:high` on the PR or an issue it names (or, for a feature branch's merge to the default branch, on a PR
    merged into it), an exact revert of a high-risk change, a risk rule's `always`, `labels` or `paths` (ruled) on the
    labels of the PR and its issues and its files, and its `verifier` term on the verifier's `Risk:` line (judged);
    `critical` for a path `risk.critical_paths` names (critical). `after` marks a term the spec's own hold never reads
    (spec_owned), the label, the revert and the verifier, so it rates the change only after its spec was approved. Lazy, so a
    caller that needs the first term reads no more. An exact revert's issues (gated's `named`) count as its issues."""
    issues = issues + pull.get("named", [])
    marked = [f"PR #{pull['number']}"] * (RISK_LABEL in names(pull)) + [
        f"#{issue['number']}" for issue in issues if RISK_LABEL in names(issue)
    ]
    if not marked and default(pull) and not pull["isCrossRepository"]:
        # a feature branch's merge to the default branch carries every high-risk PR that landed in it
        marked = [
            f"#{n}, merged into {pull['headRefName']}" for n in merged_high(pull["headRefName"])
        ]
    if marked:
        yield "high", True, f"`{RISK_LABEL}` is on {', '.join(marked)}"
    if why := pull.get("reverted"):
        yield "high", True, why
    if why := critical(pull, loop):
        yield "critical", False, why
    labels = names(pull).union(*(names(issue) for issue in issues))
    if why := ruled(labels, touched(pull), loop):
        yield "high", False, why
    if settings(loop).get("risk", {}).get("verifier") and (why := judged(pull, loop)):
        # spec_hold() read the paths and labels before the build; the verdict comes after it
        if spec_auto(loop):
            yield "high", True, f"it matches a risk rule's `verifier` term: {why}"
        else:
            yield "high", True, f"it matches a risk rule (verifier): {why}"


def merge_for(level: str, after: bool, table: dict[str, dict[str, str]]) -> str:
    """What a term at `level` asks of the merge (levels' `table`): the level's `merge`, but `go` for a term read only
    after the spec was approved (`after`) where the level's `spec` is `approval` and its `merge` is `gates`, since the
    owner's spec approval, which stood in for the go, never saw that rating."""
    merge = table[level]["merge"]
    if after and merge == "gates" and table[level]["spec"] == "approval":
        return "go"
    return merge


class Rated(NamedTuple):
    """The change's rating and the merge action it gets (rating): `level`, the highest it rates, and `why`, the first
    term at that level (None for `low`); `merge`, the strictest action any of its terms asks, `low`'s when none holds,
    with `source`, the level of the first term that asks it, and `because`, that term's why."""

    level: str
    why: str | None
    merge: str
    source: str
    because: str

    def line(self, pull: dict[str, Any], loop: str | None = None) -> str:
        """The line `check merge`, `land` and `record verdict` print: the level, why, and the action they applied.
        The gate's rule only knows `low`, `high` and `critical`, so a PR whose `risk:*` label or verifier `Risk:` word
        says more (`risk:medium`) shows that word instead of `low`, and when the label and the verdict disagree the line
        names both (stated_risk)."""
        label, said = stated_risk(pull, loop)
        words = {*label, *([said] if said else [])}
        level, why = self.level, self.why
        if self.level == "low" and words:
            level = max(words, key=risk_rank)
            if risk_rank(level) > 0:
                why = " and ".join(stated_parts(label, said)) + "; no gate rule rates it higher"
        shown = f"{level} ({why})" if why else level
        note = ""
        extra = ""
        if self.level == "low" and len(words) > 1:
            note = f"; {stated_who(label, said, True)}: {' vs '.join(stated_parts(label, said))}"
        elif self.level != "low" and (words - {self.level} or len(words) > 1):
            # the gate's own rating and merge action stand, on the line as before; what the PR says beside it (the
            # label and the verdict as stated, a low one included) goes on a line of its own, unless it only repeats
            # the rating
            extra = (
                f"\nPR #{pull['number']}: {stated_who(label, said, len(words) > 1)}:"
                f" {' vs '.join(stated_parts(label, said))}"
            )
        return f"PR #{pull['number']}: risk: {shown}; merge: {self.merge}{note}{extra}"


RISK_WORDS = ("low", "medium", "high", "critical")


def risk_rank(word: str) -> int:
    """How high a `risk:*` label's or verdict's word ranks: its place in RISK_WORDS, a word it does not list as medium's."""
    return RISK_WORDS.index(word) if word in RISK_WORDS else 1


def stated_risk(pull: dict[str, Any], loop: str | None = None) -> tuple[list[str], str | None]:
    """What the PR itself says of its risk, apart from the gate's rating: the words of its `risk:*` labels, and the
    `Risk:` word of the verifier's newest pass on the head (None when none is read, or none says one)."""
    label = sorted(n.partition(":")[2].lower() for n in names(pull) if n.startswith("risk:"))
    try:
        found = head_passes(pull, loop)
    except (Refused, OSError, subprocess.CalledProcessError):
        return label, None
    said = None
    if not isinstance(found, str) and found[1]:
        word = re.match(r"[A-Za-z]+", found[1][-1][1].get("Risk", ""))
        said = word[0].lower() if word else None
    return label, said


def stated_who(label: list[str], said: str | None, disagree: bool) -> str:
    """The subject of the line that shows what the PR says of its risk: only the sources that gave a rating (the label,
    the verdict or both), saying they `disagree` or `state` it."""
    if label and said:
        return f"the PR's label and the verdict {'disagree' if disagree else 'state'}"
    if said:
        return "the verdict states"
    return "the PR's labels disagree" if disagree else "the PR's label states"


def stated_parts(label: list[str], said: str | None) -> list[str]:
    """stated_risk's words as the lines name them: each label, then the verdict's `Risk:` line."""
    return [f"PR label `risk:{each}`" for each in label] + (
        [f"verifier `Risk: {said}`"] if said else []
    )


def rating(pull: dict[str, Any], issues: list[dict[str, Any]], loop: str | None) -> Rated:
    """The change's level (terms) and what its merge needs (merge_for), the strictest any term asks; a change no term
    raises is `low` and takes `levels.low.merge`."""
    table = levels(loop)
    found = list(terms(pull, issues, loop))
    if not found:
        merge = table["low"]["merge"]
        because = "nothing rates it above low"
        if merge == "approval":
            because += ", and `levels.low.merge` is `approval`"
        return Rated("low", None, merge, "low", because)
    level = max((term[0] for term in found), key=LEVELS.index)
    why = next(term[2] for term in found if term[0] == level)
    # a bot lane that waives `issue` and names none has no approved spec, so nothing stood in for the go a level on
    # {spec: approval, merge: gates} owes its merge: every term counts as read after the spec (#4434); bot_waives last,
    # since only such a level reads it
    if (
        not issues
        and any(
            merge_for(lvl, True, table) != merge_for(lvl, after, table) for lvl, after, _ in found
        )
        and "issue" in bot_waives(pull, loop)
    ):
        found = [
            (
                lvl,
                True,
                f"{because}, and its bot lane waives `issue`, so no approved spec stood in for the go",
            )
            if merge_for(lvl, True, table) != merge_for(lvl, after, table)
            else (lvl, after, because)
            for lvl, after, because in found
        ]
    asked = [(merge_for(lvl, after, table), lvl, because) for lvl, after, because in found]
    merge = max((ask[0] for ask in asked), key=MERGE_ACTIONS.index)
    _, source, because = next(ask for ask in asked if ask[0] == merge)
    if merge == "approval" and source != "critical":
        because += f", and `levels.{source}.merge` is `approval`"
    return Rated(level, why, merge, source, because)


def rated_issues(pull: dict[str, Any]) -> list[dict[str, Any]]:
    """The issues the PR's rating reads, as gated() finds them, for a command that judges the merge without gating
    it (approve merge); an exact revert's go to `named` and its original's risk to `reverted`."""
    revert, _ = reverts(pull)
    if revert:
        pull["named"], pull["reverted"] = closing_issues(pull), reverted(revert)
        return []
    return closing_issues(pull)


def head_passes(
    pull: dict[str, Any], loop: str | None
) -> tuple[str, list[tuple[int, dict[str, str]]]] | str:
    """The commit the verifier's passes judge, the head or the commit whose proofs it carries (carried), and those
    passes' numbers and lines (passes); a string names why none can be read."""
    found = passes(pull)
    if isinstance(found, str):
        return found
    head = pull["headRefOid"].lower()
    on_head = [(number, lines) for commit, number, lines in found if commit == head]
    if not on_head and found and isinstance(carry := carried(pull, loop, found[-1][0]), tuple):
        head = carry[0]
        on_head = [(number, lines) for commit, number, lines in found if commit == head]
    return head, on_head


def judged(pull: dict[str, Any], loop: str | None = None) -> str | None:
    """Why the verifier holds the change high, or None. Every pass after the first reviews only the diff since the last
    reviewed head, so a verifier's risk is the highest `Risk:` of its passes since the last that reviewed the whole
    change: its first pass (by posting order, so a repeated `pass 1` later is a delta), or a later pass whose closing
    `Scope:` line is exactly `full`. A pass whose `Risk:` is any other word than `low`,
    or has no such line, holds; a mixed PR's two verifiers each count. A head no review covers is None, since reviewed()
    then refuses the merge, or the PR needs no review (exempt, an exact revert)."""
    found = head_passes(pull, loop)
    if isinstance(found, str):
        return f"the gate can't read the verifier's `Risk:` line: PR #{pull['number']} {found}"
    if not found[1]:
        return None
    families: dict[str, list[tuple[int, str, dict[str, str]]]] = {}
    for commit, number, lines in passes(pull):  # type: ignore[union-attr]
        families.setdefault(kin(lines["Family"]), []).append((number, commit, lines))
    for family in families.values():
        whole = [
            i
            for i, (number, _, lines) in enumerate(family)
            if i == 0 or lines.get("Scope", "").lower() == "full"
        ]
        for number, commit, lines in family[whole[-1] if whole else 0 :]:
            said = lines.get("Risk")
            if not re.match(r"low\b", said or "", re.IGNORECASE):
                line = "has no `Risk:` line" if said is None else f"says `Risk: {said}`"
                return f"the verifier's pass {number} on {commit[:7]} {line}"
    return None


def risk(pull: dict[str, Any], issues: list[dict[str, Any]], loop: str | None) -> str | None:
    """Why the change rates `high` or `critical` (terms), as the gate shows it with `risk:high` (flag), or None: the first term but one the spec's own hold answered, a term read before the
    spec (`after` false) at a level whose `spec` is `approval` and `merge` is `gates`, since there the owner approved the
    change before it was built, and the label, read back as a term after the spec, would ask for a go that approval
    already made needless. By default that is a risk rule's `labels`, `paths` and `always` under `spec.auto: true`."""
    table = levels(loop)
    for level, after, why in terms(pull, issues, loop):
        if merge_for(level, after, table) == merge_for(level, True, table):
            return why
    return None


def record_listing(*tails: str) -> list[tuple[str, str]]:
    """Origin's records whose name matches one of the globs `tails` (`<tree>-*`, `*-<key>`), under refs/loop/gate/
    and as `loop-gate/` branches, as (commit, ref); a name held under both forms is listed once, as refs/loop/gate/.
    Raises what `ls-remote` raises."""
    found: dict[str, tuple[str, str]] = {}
    patterns = [form.format(tail) for tail in tails for form in (RECORD_REF, RECORD_BRANCH)]
    out = git("ls-remote", forge(), *patterns)
    for line in out.splitlines():
        commit, _, ref = line.partition("\t")
        name = ref.rsplit("/", 1)[-1]
        if not RECORD_NAME.fullmatch(name):
            continue
        if name not in found or ref.startswith("refs/loop/"):
            found[name] = (commit, ref)
    return list(found.values())


def reruns(held: str) -> list[tuple[str, str]]:
    """Origin's record branches on tree `held` that an independent rerun made, each as (ref, commit): a record branch
    of any command (RECORD_BRANCH, `<held>-<key>`) whose commit holds `held` as its tree, has one parent, says `Tree
    <held> on <that parent>` on its first line, and whose `Env:` line sets RERUN_VAR, which only `local-ci --record
    --rerun` writes. Who pushed it is rerun_gap's question, not this one's. origin unreadable: none."""
    found = []
    try:
        for commit, ref in record_listing(f"{held}-*"):
            name = ref.rsplit("/", 1)[1]
            git("fetch", "-q", "--no-tags", forge(), f"+{ref}:refs/loop/records/{name}")
            header, _, message = git("cat-file", "commit", commit).partition("\n\n")
            fields = [line.split(" ", 1) for line in header.splitlines()]
            parents = [value for key, value in fields if key == "parent"]
            lines = message.splitlines()
            env: Any = None
            for line in lines[1:]:
                if line.startswith("Env: "):
                    with contextlib.suppress(ValueError):
                        env = json.loads(line[len("Env: ") :])
            if (
                [value for key, value in fields if key == "tree"] == [held]
                and len(parents) == 1
                and lines
                and lines[0].startswith(f"Tree {held} on {parents[0][:12]}: ")
                and isinstance(env, dict)
                and RERUN_VAR in env
            ):
                found.append((ref, commit.lower()))
    except (subprocess.CalledProcessError, OSError, ValueError):
        return []
    return found


def rerun_gap(pull: dict[str, Any], issues: list[dict[str, Any]], loop: str | None) -> str | None:
    """Why the PR still lacks the independent rerun its level asks (.gatekeeper.yml's `levels.<level>.rerun`, levels),
    or None. Stated in inputs and results: the head's tree needs a record of its selection run where the worker has no
    control, a rerun record (reruns) that either
    - the forge says the CI's app pushed it (pusher: the newest push to its branch set it to that commit, by the app
      account `loop.rerun_pusher` names, default RERUN_PUSHER), as a CI run on the head pushes it, since no worker's
      own account is that app; or
    - a verifier pass on the head names by its commit on a `Rerun:` line, as the verifier names the record a fresh
      session it started pushed, in a repo with no CI.
    A record branch someone pushed by hand alone is neither, so the worker's own record never satisfies it, nor does a
    rerun record a person's account pushed unless the verifier names it. The level is the rating's (rating), so a
    level whose `rerun` is false (by default every level) keeps the worker's record as the proof (#2143's D1)."""
    level = rating(pull, issues, loop).level
    if not levels(loop)[level].get("rerun"):
        return None
    where, head = f"PR #{pull['number']}", pull["headRefOid"].lower()
    asked = f"{where} is rated {level}, and `levels.{level}.rerun` asks an independent rerun of its selection on its head:"
    if (held := tree_of(head)) is None:
        return f"{asked} the tree of {head} can't be read here, so no record of it can be"
    found = reruns(held)
    ci_pusher = settings(loop).get("rerun_pusher", RERUN_PUSHER)
    on_head = head_passes(pull, loop)
    named = (
        set()
        # a pass the head carries (head_passes) names a record of the tree it reviewed: a same-tree head's record is
        # that one (R1), and reruns() lists no record of another tree, so a carried name never fits another tree
        if isinstance(on_head, str)
        else {lines.get(RERUN_LINE, "").split(" ")[0].lower() for _, lines in on_head[1]} - {""}
    )
    for ref, commit in found:
        if commit in named:
            return None
    for ref, commit in found:
        try:
            push = pusher(ref)
        except (subprocess.CalledProcessError, OSError, ValueError):
            continue
        if (
            push
            and push.get("after", "").lower() == commit
            and push.get("app")
            and push.get("login") == ci_pusher
        ):
            return None
    said = (
        f"origin holds {len(found)} rerun record(s) on tree {held}, but none {ci_pusher} pushed or a verifier pass on"
        " the head names"
        if found
        else f"origin holds no rerun record on tree {held}"
    )
    if missing := rerun_workflow_gap(toplevel(), loop, level, policy_tree(toplevel())):
        return f"{asked} {said}; {missing}"
    return (
        f"{asked} {said}. Where the repo has CI, a CI run on the head runs `local-ci --record --rerun` and pushes its"
        f" record; with no CI, the verifier starts a fresh session that runs it on the head and names the record's"
        f" commit on a `{RERUN_LINE}: <commit>` line of its report"
    )


def rerun_state(pull: dict[str, Any]) -> int:
    """`check rerun <pr>`, a CI job's first step: one line, `PR #<n>: rerun: <state> (rated <level>)`, the state
    `needed` where the rating's level asks a rerun (levels' `rerun`) and rerun_gap finds none yet, `done` where it
    finds one, `not needed (<why>)` where the level asks none or the PR owes no verifier pass (unowed, the rule
    `check merge` applies). Exit 0 whatever the state; it writes nothing."""
    loop = project()[1]
    revert, _ = reverts(pull)
    issues = rated_issues(pull)
    level = rating(pull, issues, loop).level
    waived = incubation(pull, [] if revert else adopting(issues, loop, record=False), loop)[0]
    if why := unowed(pull, loop, revert, waived):
        state = f"not needed ({why})"
    elif not levels(loop)[level].get("rerun"):
        state = f"not needed (`levels.{level}.rerun` is off)"
    else:
        state = "done" if rerun_gap(pull, issues, loop) is None else "needed"
    print(f"PR #{pull['number']}: rerun: {state} (rated {level})")
    return 0


def raises(pull: dict[str, Any], issues: list[dict[str, Any]], loop: str | None) -> str | None:
    """Why flag() adds `risk:high`, or None: the first term (terms) that asks of the merge (merge_for) no less than
    the label itself, read back as a `high` term after the spec, would, since the gate's own label must never ask more
    than the level it shows: not a rule that held the spec at a level on {owner, gates}, nor a `critical` level on
    `gates` beside a `high` one on `go`. By default that is every term risk() shows."""
    table = levels(loop)
    label = MERGE_ACTIONS.index(merge_for("high", True, table))
    for level, after, why in terms(pull, issues, loop):
        if MERGE_ACTIONS.index(merge_for(level, after, table)) >= label:
            return why
    return None


def default(pull: dict[str, Any]) -> bool:
    """Whether the PR's base is its repository's default branch; any other base is a feature branch."""
    return pull["baseRefName"] == pull["baseRepository"]["defaultBranchRef"]["name"]


def signoff(
    pull: dict[str, Any], issue: dict[str, Any], loop: str | None
) -> tuple[bool, str] | None:
    """Whether the owner signs the issue's change off in use after it lands, and why; None when .gatekeeper.yml has no
    `signoff` section, which leaves every link as it was. The rule is judged as the risk rule is (matches), on the
    labels of the PR and this issue and the PR's files, and paths it can't judge hold; with no term matching, the
    spec's own `Sign-off: owner` line asks for it. A spec's `Sign-off: none` never waives a matching rule, since the
    rule is the owner's standing word."""
    terms = settings(loop).get("signoff")
    if terms is None:
        return None
    hit = matches(terms, names(pull) | names(issue), touched(pull))
    if hit:
        return True, f"it matches a sign-off rule ({hit})"
    if hit is None:
        return (
            True,
            "the gate can't read every file the PR changes, so the sign-off rule's `paths` hold",
        )
    found = SIGNOFF.search(QUOTED.sub("", spec_holder(issue).get("body") or ""))
    if found and found[1].lower() == "owner":
        return True, "its spec says `Sign-off: owner`"
    return False, "no sign-off rule matches" + (
        " and its spec says `Sign-off: none`" if found else ""
    )


def linked(pull: dict[str, Any], issues: list[dict[str, Any]], loop: str | None) -> list[str]:
    """One line per issue the PR links with the wrong keyword for its sign-off (signoff): `Implements #n` when the
    owner signs the change off after landing, so the merge leaves the issue open for it, and a closing keyword
    otherwise, so nothing waits for a sign-off nobody asked for. `Part of` suits both, since the issue stays open
    anyway. An issue GitHub links without a body line closes on merge. Each line names the keyword the PR says
    (worded), the one it needs, and the label, path or spec line that decides it, since a line naming only the
    keyword to use reads as a description of the PR."""
    body = pull["body"] or ""
    kinds, found = links(body), []
    for issue in issues:
        judged = signoff(pull, issue, loop)
        if judged is None or any(label.startswith("wayfinder:") for label in names(issue)):
            continue
        number, kind, (needed, why) = issue["number"], kinds.get(issue["number"], CLOSES), judged
        says = worded(body, number, kind)
        if needed and kind == CLOSES:
            found.append(
                f"#{number}: {says}, but #{number} waits for the owner's sign-off after landing, since {why}:"
                f" use `Implements #{number}`, which leaves it open"
            )
        elif not needed and kind == IMPLEMENTS:
            found.append(
                f"#{number}: {says}, but #{number} needs no sign-off ({why}): use `Closes #{number}`, since"
                " `Implements` would leave it open for a sign-off nobody asked for"
            )
    return found


def worded(body: str, number: int, kind: str) -> str:
    """What the PR body says links issue #number with `kind` (links), the keyword as written (`Fixes #3`), or that
    GitHub links it as closing with no body line."""
    for closes, part, implements, found in CLOSING.findall(QUOTED.sub("", body)):
        word = closes or part or implements
        if (
            int(found) == number
            and (CLOSES if closes else IMPLEMENTS if implements else PART) == kind
        ):
            return f"the PR says `{word.capitalize()} #{number}`"
    return f"GitHub links #{number} to the PR as closing, with no line in its body"


def flag(pull: dict[str, Any], issues: list[dict[str, Any]], loop: str | None) -> list[str]:
    """Add `risk:high` to a high-risk PR that lacks it, so the board shows why it waits: take off every other `risk:*`
    label, since two give the board two answers, and comment the reason risk() gave. A line when GitHub refuses,
    never a failure, since the merge already waits for the owner either way. Added for the verifier's `Risk:` line,
    the comment is FLAGGED, and the label comes off once a later pass judges the risk low (unflag).
    The PR's board `Risk` field (BOARD_RISK) follows (boarded): `High` beside the label. A field already at `High` on a
    PR without the label adds it, naming the field in the comment, since whoever set it made the risk call; a lower
    field never takes the label off, since the label is the merge check's input and only the owner lowers a raise."""
    shown = board_risk(pull["number"])
    if RISK_LABEL in names(pull):
        return unflag(pull, issues, loop) + boarded(pull, loop, shown)
    if (why := raises(pull, issues, loop)) is not None:
        return raise_risk(pull, why, loop) + boarded(pull, loop, shown, high=True)
    if shown[1] != "High":
        return boarded(pull, loop, shown)
    # risk() said low, so the checks after flag() read the label added here to hold the merge
    why = f"the board's `{BOARD_RISK}` field says `High`"
    return raise_risk(pull, why, loop, mark=True)


def raise_risk(pull: dict[str, Any], why: str, loop: str | None, mark: bool = False) -> list[str]:
    """flag()'s raise: add `risk:high` for `why`, take off the other `risk:*` labels and comment the reason; `mark`
    puts the label on the PR as read here too, first, so a refused write still holds this run's merge."""
    where, before = f"PR #{pull['number']}", names(pull)
    if mark:
        pull["labels"] = {"nodes": [{"name": n} for n in sorted(before | {RISK_LABEL})]}
    try:
        label(pull["number"], RISK_LABEL, add=True)
    except subprocess.CalledProcessError as exc:
        return [
            f"{where}: could not add `{RISK_LABEL}` ({(exc.stderr or '').strip() or exc}): add it by hand"
        ]
    found = []
    for other in sorted(n for n in before if n.startswith("risk:")):
        try:
            label(pull["number"], other, add=False)
        except subprocess.CalledProcessError as exc:
            found.append(
                f"{where}: could not remove `{other}` beside `{RISK_LABEL}` ({(exc.stderr or '').strip() or exc}): remove it by hand"
            )
    if (verdict := judged(pull, loop)) and verdict in why:
        body = f"{FLAGGED}, since {why}. A later pass that says `Scope: full` and `Risk: low` takes it off.\n"
        failed = f"{where}: could not comment why the gate added `{RISK_LABEL}`, so it stays until a person removes it"
    else:
        body = f"`{RISK_LABEL}` added, since {why}.\n"
        failed = f"{where}: could not comment why `{RISK_LABEL}` was added ({why})"
    try:
        comment(pull["number"], body)
    except subprocess.CalledProcessError as exc:
        found.append(f"{failed} ({exc})")
    return found


# approvals.py's stand-in module when it ran this source by path and out of sys.modules: the module its importers read
IMPORTER: ModuleType | None = None


def board() -> Any:
    """The `github-tracker` skill's board.py, loaded on first use, since it imports this module: it reads this same one."""
    if "board" not in sys.modules:
        if here := sys.modules.get(__name__) or IMPORTER:
            sys.modules.setdefault("approvals", here)
        folder = installed_scripts("github-tracker")
        if folder is None:
            raise OSError(
                "board.py is the `github-tracker` skill's: install the package that ships it"
            )
        spec = importlib.util.spec_from_file_location("board", folder / "board.py")
        assert spec and spec.loader
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        sys.modules["board"] = module
    return sys.modules["board"]


def board_risk(number: int) -> tuple[dict[str, Any] | None, str]:
    """The board's lookup of the PR's `Risk` field (board.py) and the field's option, '' when unset or off the board;
    or None and why the board can't be read: no linked board or field, no `project` token scope, or an API error.
    A workflow's default token can't read a board a personal account owns, so the label alone decides there. The
    board is GitHub's project board, which board.py reads over GraphQL itself, outside the ports."""
    if github._rest_only:
        return None, "GitHub refuses GraphQL here"
    try:
        found = board().lookup(number, BOARD_RISK)
        return found, board().value(found, BOARD_RISK) or ""
    except (ValueError, LookupError, TypeError, OSError, subprocess.CalledProcessError) as exc:
        return None, (getattr(exc, "stderr", "") or "").strip() or str(exc)


def boarded(
    pull: dict[str, Any],
    loop: str | None,
    shown: tuple[dict[str, Any] | None, str],
    high: bool = False,
) -> list[str]:
    """Set the PR's board `Risk` field (board_risk's `shown`) to `High` beside `risk:high` (or `high`, raised this
    run), else to the verifier's `Risk:` word on the head (head_passes), so whoever makes the risk call sets it; no
    pass yet, or the field already at that option, leaves it. Best effort, like a column move: a board that can't
    be read or set is a line, never a failure, since the label is what the merge check reads."""
    if high or RISK_LABEL in names(pull):
        option = "High"
    elif isinstance(found := head_passes(pull, loop), str) or not found[1]:
        return []
    else:
        option = "High" if judged(pull, loop) else "Low"
    repo, said = shown
    if repo is not None and said == option:
        return []
    why = said
    if repo is not None:
        try:
            board().set_field(pull["number"], BOARD_RISK, option, repo)
            return []
        except (ValueError, LookupError, TypeError, OSError, subprocess.CalledProcessError) as exc:
            why = (getattr(exc, "stderr", "") or "").strip() or str(exc)
    # a Low PR has no label, so the verifier's line is what still shows its risk
    shows = f"`{RISK_LABEL}` label" if option == "High" else "verifier's `Risk:` line"
    return [
        (
            f"PR #{pull['number']}: could not set the board's `{BOARD_RISK}` field to `{option}` ({why}); the"
            f" {shows} alone shows the risk"
        )
    ]


def unflaggable(
    pull: dict[str, Any], issues: list[dict[str, Any]], loop: str | None
) -> dict[str, Any] | None:
    """The PR without the `risk:high` the gate added for the verifier's `Risk:` line (FLAGGED), when nothing holds the
    change high without it and unflag would take it off; else None. Reads only, so a check can judge the PR as unflag
    leaves it."""
    flagged = [note["createdAt"] for note in notes(pull) if note["body"].startswith(FLAGGED)]
    added = [
        event["createdAt"]
        for event in pull["timelineItems"]["nodes"]
        if (event.get("label") or {}).get("name") == RISK_LABEL
    ]
    if not flagged or max(added, default="") > max(flagged):
        return None
    unlabelled = {**pull, "labels": {"nodes": [{"name": n} for n in names(pull) - {RISK_LABEL}]}}
    return unlabelled if risk(unlabelled, issues, loop) is None else None


def flagged_as(
    pull: dict[str, Any], issues: list[dict[str, Any]], loop: str | None
) -> dict[str, Any]:
    """The PR as `flag` would leave it, reading only (the board's field included): without the `risk:high` unflag
    would take off (unflaggable), or with the one a board `Risk` field at `High` adds beside a low risk() (flag's
    last case), so a check holds the merge for either as `flag` does in place."""
    if RISK_LABEL in names(pull):
        return unflaggable(pull, issues, loop) or pull
    if risk(pull, issues, loop) is None and board_risk(pull["number"])[1] == "High":
        return {
            **pull,
            "labels": {"nodes": [{"name": n} for n in sorted(names(pull) | {RISK_LABEL})]},
        }
    return pull


def unflag(pull: dict[str, Any], issues: list[dict[str, Any]], loop: str | None) -> list[str]:
    """Take off a `risk:high` the gate added for the verifier's `Risk:` line (FLAGGED) once nothing holds the change
    high without it, since the verifier re-judges a disputed risk. A label added after the gate's comment is a
    person's or the lead's raise, which only the owner lowers."""
    if (unlabelled := unflaggable(pull, issues, loop)) is None:
        return []
    where = f"PR #{pull['number']}"
    try:
        label(pull["number"], RISK_LABEL, add=False)
    except subprocess.CalledProcessError as exc:
        return [f"{where}: could not remove `{RISK_LABEL}` ({(exc.stderr or '').strip() or exc})"]
    pull["labels"] = unlabelled["labels"]
    return [
        f"{where}: removed the `{RISK_LABEL}` the gate added, since the verifier now judges the risk low"
    ]


# the issue field naming the session that holds an issue, which the account's owner creates (claim sets it)
SESSION_FIELD = "Session"
# why this run sets no `Session` field, once a lookup found it missing or unreadable: later claims skip it unasked
unfielded: str | None = None


# the session role exported by the runner; land, worker and verifier sessions must not record approvals
AGENT_ROLE_ENV = "AGENT_ROLE"
APPROVE_REFUSED_ROLES = ("land", "worker", "verifier")

# the variables a lead is given its own session link in, in the order they win (a cloud lead has no server
# variables), and the form it must have: the generic `LOOP_SESSION_URL`, then `OMNIGENT_SESSION_URL`, then the
# legacy `OMNIGENT_SESSION_LINK`
SESSION_LINK_ENVS = ("LOOP_SESSION_URL", "OMNIGENT_SESSION_URL", "OMNIGENT_SESSION_LINK")
SESSION_LINK_ENV = SESSION_LINK_ENVS[-1]
SESSION_LINK_FORM = re.compile(
    r"https?://[A-Za-z0-9.-]+(?::[0-9]+)?(?:/[A-Za-z0-9._~-]+)*/c/[A-Za-z0-9_-]+"
)


def session_link() -> str | None:
    """The lead's session link, `<server>/c/<session id>`; None where the run was given none. The first of
    SESSION_LINK_ENVS that holds a link of the right form wins. `OMNIGENT_RUNNER_PRIMARY_SESSION_ID` is never read:
    it names the root of the session tree, a manager when the lead was started under it, so a claim built on it
    would credit the manager with the lead's work (#4287)."""
    for name in SESSION_LINK_ENVS:
        given = os.environ.get(name, "").strip().rstrip("/")
        if SESSION_LINK_FORM.fullmatch(given) and valid_session_url(given):
            return given
    return None


def issue_field(number: int, name: str) -> tuple[str | None, str]:
    found: tuple[str | None, str] = github.issue_field(number, name)
    return found


def set_issue_field(issue: str, field: str, text: str) -> None:
    github.set_issue_field(issue, field, text)


def issue_field_database_id(name: str) -> int | None:
    found: int | None = github.issue_field_database_id(name)
    return found


def rest_has_issue_field(name: str) -> bool:
    found: bool = github.rest_has_issue_field(name)
    return found


def rest_issue_field_id(name: str) -> int | None:
    found: int | None = github.rest_issue_field_id(name)
    return found


def rest_set_issue_field(number: int, field: int, text: str) -> None:
    github.rest_set_issue_field(number, field, text)


def rest_issue_field_value(number: int, name: str) -> str | None:
    found: str | None = github.rest_issue_field_value(number, name)
    return found


# the `Session` field's REST id once a run where GitHub refuses GraphQL found it, so later claims write unasked
rest_field: int | None = None
# what `check setup` and a claim print where the account lacks the field: GitHub's steps to create it
SESSION_STEPS = (
    f"To add it, on GitHub: your profile picture (or the organization) > Settings > Planning > Issue fields > New field;"
    f" Field name `{SESSION_FIELD}`, Field type Text; Create."
)


def recorded_session_field() -> int | None:
    """The `Session` field's REST id the policy records (`loop.session_field_id`, written by `check setup`), None
    without one or where the policy is unreadable: REST shows the id only on an issue that carries a value, so a repo
    where none does yet needs it recorded to be set from a cloud session, where GraphQL is refused."""
    try:
        found = settings(project()[1]).get("session_field_id")
    except (Refused, OSError, subprocess.CalledProcessError):
        return None
    return found if isinstance(found, int) and not isinstance(found, bool) else None


def record_session_field(root: Path) -> list[str]:
    """`check setup`'s record of the `Session` field's REST id in the working tree's .gatekeeper.yml as
    `loop.session_field_id`, for a commit: one line saying what it did or why not. Nothing where the policy records
    an id already or where the repo has no .gatekeeper.yml; the id is read over GraphQL, else REST off an issue that
    carries a value, else one line says so."""
    path = root / POLICY
    try:
        if recorded_session_field() is not None or not path.exists():
            return []
        try:
            found = issue_field_database_id(
                SESSION_FIELD
            )  # GraphQL: no issue needs to hold a value
        except (subprocess.CalledProcessError, KeyError, TypeError, ValueError):
            found = None
        if found is None:
            found = rest_issue_field_id(SESSION_FIELD)
    except (subprocess.CalledProcessError, Refused, OSError):
        return []
    if found is None:
        return [
            (
                f"setup: no issue carries a `{SESSION_FIELD}` value yet, so its id is not recorded: set it on one"
                " issue, then run `check setup` again, so a claim from a cloud session can set the field"
            )
        ]
    text = read(path)
    entry = f"  session_field_id: {found}   # the `{SESSION_FIELD}` issue field's REST id\n"
    loop = re.search(r"^loop:[ \t]*\n", text, re.MULTILINE)
    if loop:
        new = text[: loop.end()] + entry + text[loop.end() :]
    else:
        new = f"{text.rstrip(chr(10))}\n\nloop:\n{entry}" if text.strip() else f"loop:\n{entry}"
    path.write_text(new, encoding="utf-8")
    return [
        f"setup: recorded the `{SESSION_FIELD}` field's id {found} as loop.session_field_id in {POLICY}: commit it"
    ]


def session_field(number: int, link: str) -> str | None:
    """Set issue `number`'s `Session` field to `link`: None once set, else the line saying why not. Best effort, like a
    board move, since the claim's record carries the link too. GraphQL reads the field and the issue's id in one call
    and sets it; where GitHub refuses GraphQL, REST checks the field exists, reads its id once a run and sets it. A
    field the account lacks, or one no lookup can read, is said once a run and asked no more (unfielded), so an account
    without the field pays one lookup."""
    global unfielded
    if unfielded is not None or port("tracker") is not github.tracker:
        return None
    missing = f"the account has no `{SESSION_FIELD}` issue field"

    def graphql() -> Callable[[], None] | None:
        field, node = issue_field(number, SESSION_FIELD)
        return None if field is None else lambda: set_issue_field(node, field, link)

    def rest() -> Callable[[], None] | None:
        global rest_field
        if rest_field is None:
            rest_field = recorded_session_field()
        if rest_field is None:
            if not rest_has_issue_field(SESSION_FIELD):
                return None
            rest_field = rest_issue_field_id(SESSION_FIELD)
            if rest_field is None:
                raise LookupError(
                    f"GitHub refuses GraphQL here, and REST names the `{SESSION_FIELD}` field's id only once an issue"
                    " carries a value: the supervisor sets the field from this claim's record on its next poll"
                )
        field = rest_field
        return lambda: rest_set_issue_field(number, field, link)

    try:
        write = github.fast(graphql, rest)
    except (subprocess.CalledProcessError, LookupError, KeyError, TypeError, ValueError) as exc:
        unfielded = (getattr(exc, "stderr", "") or "").strip() or str(exc)
    else:
        if write is None:
            unfielded = missing
        else:
            try:
                write()
                return None
            except subprocess.CalledProcessError as exc:
                why = (exc.stderr or "").strip() or str(exc)
                return f"#{number}: could not set the `{SESSION_FIELD}` field ({why}); its `Assigned:` record names the session"
    said = f"no issue's `{SESSION_FIELD}` field set ({unfielded}); the `Assigned:` record names the session"
    return f"{said}. {SESSION_STEPS}" if unfielded == missing else said


def session_notice() -> list[str]:
    """`check setup`'s note on the optional `Session` issue field: one line and GitHub's steps when the account lacks
    it, a line when GitHub can't say, nothing when it has it. Informational: it changes no exit code."""
    try:
        if rest_has_issue_field(SESSION_FIELD):
            return []
    except (subprocess.CalledProcessError, Refused, OSError) as exc:
        why = (getattr(exc, "stderr", "") or "").strip() or str(exc)
        return [
            f"setup: could not tell whether the account has a `{SESSION_FIELD}` issue field ({why})"
        ]
    return [
        (
            f"setup: the account has no `{SESSION_FIELD}` issue field (optional), so a claim's `Assigned:` record"
            " alone names the lead's Omnigent session."
        ),
        SESSION_STEPS,
    ]


class Fatal(str):
    """A line claim() or session_field() returns that `check build` counts as a failure, not a note: a write the
    tracking rules need (the claim's record, an assignee, the `Session` field once the policy names one) that
    GitHub refused (#4287)."""


def session_opted_in(loop: str | None) -> bool:
    """Whether the policy requires a session URL: `loop.session_required: true` and nothing else. A recorded
    `loop.session_field_id` only names where a session link is written when a run has one, so a repo with it and no
    `session_required` (plain Claude Code, a local team) still needs no session URL."""
    try:
        found = settings(loop)
    except (Refused, OSError, subprocess.CalledProcessError):
        return False
    return found.get("session_required") is True


def claim_record(issue: dict[str, Any]) -> tuple[str, str] | None:
    """The newest `Assigned:`, `Handover:` or `Released:` record of `issue` that is a claim, as (first line, session
    link or ""), None when none or the last is a release or the issue is closed. Unlike claim_holder it counts a
    record with no `Session:` line, since a repo with no sessions claims without one."""
    if issue.get("state") == "CLOSED":
        return None
    kept = []
    for note in notes(issue):
        first = note["body"].strip().split("\n", 1)[0].strip()
        if first.startswith((ASSIGNED, HANDOVER, RELEASED)):
            session = re.search(r"^Session: (\S+)", machine(note["body"]), re.MULTILINE)
            kept.append((first, session[1] if session else ""))
    if not kept or kept[-1][0].startswith(RELEASED):
        return None
    return kept[-1]


def claim(pull: dict[str, Any], issues: list[dict[str, Any]], loop: str | None = None) -> list[str]:
    """Building starts, and each part of the claim is made good on its own, so a retry repairs what an earlier run left
    (#4287): an `Assigned:` record on each issue with no active claim (an issue already assigned, to the viewer or a
    person, included); an assignee, the issue's approver else the account running the loop, on each issue with none,
    whether or not the record was written now (an early `claim` writes a record and no assignee); the PR's
    assignees, its issues'; and, under a session link, the issue's `Session` field (session_field). The record comes
    first, so a refused comment leaves no assignment assigned_by_loop would read as a person's, and a record over
    an assignee the account already held says `Preassigned:`, which release never undoes. A policy that asks for
    sessions (session_opted_in: `loop.session_required`) and a run with no link fail before any write; a recorded
    `session_field_id` alone does not, it only makes a failed `Session` field write fatal when a link exists. A
    write GitHub refuses comes back as a Fatal line, which `check build` fails on; a missing `Session` field is a
    plain line, since an account may not have one."""
    found, held = [], set()
    link = session_link()
    pinned = recorded_session_field() is not None
    if link is None and session_opted_in(loop):
        return [
            Fatal(
                "this run names no session, and the policy asks for one (`loop.session_required`):"
                " set `LOOP_SESSION_URL` to the lead's session link"
            )
        ]
    for issue in issues:
        number, owners = issue["number"], assignees(issue)
        record = claim_record(issue)
        if record is not None and link and record[1] not in ("", link):
            held |= owners  # another session's claim: held_claims refuses it, and claim() leaves it alone
            continue
        login = approver(issue) or (min(owners) if owners else None) or viewer()
        if not login:
            found.append(
                Fatal(f"#{number}: no one to record the claim for: the forge names no account")
            )
            continue
        if record is None:
            by = "By: claim\nPreassigned: yes" if owners else "By: loop"
            details = f"{by}\nPR: #{pull['number']}" + (f"\nSession: {link}" if link else "")
            try:
                comment(number, fold(f"{ASSIGNED}{login}", details=details))
            except subprocess.CalledProcessError as exc:
                found.append(
                    Fatal(
                        f"#{number}: did not assign @{login}: could not record the claim ({(exc.stderr or '').strip() or exc})"
                    )
                )
                continue
        if link and (said := session_field(number, link)):
            found.append(Fatal(said) if pinned else said)
        if not owners:
            if record is not None and record[0].startswith(ASSIGNED):
                # an early claim wrote its record with no assignee: the assignment made now is the loop's, and says so
                # (a person who assigned themselves in between is not, and release must keep them)
                details = f"By: loop\nPR: #{pull['number']}" + (
                    f"\nSession: {link}" if link else ""
                )
                try:
                    comment(number, fold(f"{ASSIGNED}{login}", details=details))
                except subprocess.CalledProcessError as exc:
                    found.append(
                        Fatal(
                            f"#{number}: did not assign @{login}: could not record the claim ({(exc.stderr or '').strip() or exc})"
                        )
                    )
                    continue
            try:
                assign(number, login, add=True)
            except subprocess.CalledProcessError as exc:
                found.append(
                    Fatal(
                        f"#{number}: could not assign @{login} ({(exc.stderr or '').strip() or exc})"
                    )
                )
                continue
            owners = {login}
        held |= owners
    for login in sorted(held - assignees(pull)):
        try:
            assign(pull["number"], login, add=True)
        except subprocess.CalledProcessError as exc:
            found.append(
                Fatal(
                    f"PR #{pull['number']}: could not assign @{login} ({(exc.stderr or '').strip() or exc})"
                )
            )
    return found


# the first line of the record `check build` leaves on a PR: `Owner: <the lead's session link>`, and nothing else
OWNER = "Owner: "


def owner_record(pull: dict[str, Any]) -> list[str]:
    """Several agent trees (independent groups of agents) work one repo and align only through GitHub, so `check build`
    writes one `Owner:` record on the PR: the lead's session link (session_link). A line when it cannot write the
    record, which `check build` counts as a failure; nothing is written again while the PR's last `Owner:` record
    already says the same.
    ponytail: the record is written whenever the run has a session to name, and a run with no session at all (a
    project that does not use sessions) writes none and is not refused, so a single-user project changes nothing; the
    epic left open what turns the record on, and the owner chose this reading (#2458)."""
    link = session_link()
    if not link:
        return []
    body = f"{OWNER}{link}\n"
    kept = [n for n in notes(pull) if n["body"].startswith(OWNER)]
    if kept and kept[-1]["body"].strip() == body.strip():
        return []
    try:
        comment(pull["number"], body)
    except subprocess.CalledProcessError as exc:
        return [
            f"PR #{pull['number']}: could not write the `Owner:` record ({(exc.stderr or '').strip() or exc})"
        ]
    return []


# the first line of the record a PR waiting on another agent tree's go carries: `Waiting on: <what>`, its `Deadline:` (ISO
# 8601, UTC) folded under it; the clearing record repeats the line and adds `Cleared:`. The last one on the PR decides.
WAIT_RECORD = "Waiting on: "
# how long a wait may last before the waiting agent tree's supervisor raises it to the PR's owner, when `--within` is absent
WAIT_SPAN = "24h"


def wait_on(number: int, what: str | None, within: str | None, clear: bool) -> int:
    """`record waiting <pr> --on <what> [--within <span>]` posts the PR's `Waiting on:` record with its deadline (now
    plus the span, default WAIT_SPAN); `--clear` posts the one that ends the wait, naming what the PR last waited on.
    The omnigent-agents supervisor of the agent tree that owns the PR (its `Owner:` record) raises one event to that owner
    once the deadline passes with no clearing record. Refused: no `--on` (or `--clear`), both, a span it cannot read, a
    `--clear` with nothing to clear. ponytail (#2501): the record is written on request, never by `check build`, and
    the deadline is the writer's span, not a policy setting: the epic names nothing to configure."""
    if clear == bool(what):
        raise Refused(
            "record waiting takes `--on <what>` to start a wait, or `--clear` to end one, not both or neither"
        )
    pull = pull_request(number)
    last = next((n for n in reversed(notes(pull)) if n["body"].startswith(WAIT_RECORD)), None)
    if clear:
        if last is None or "Cleared:" in machine(last["body"]):
            raise Refused(f"PR #{number} has no `Waiting on:` record to clear")
        first = machine(last["body"]).split("\n", 1)[0]
        comment(number, fold(first, details=f"Cleared: {utcnow():%Y-%m-%dT%H:%M:%SZ}"))
        return 0
    delta = span(within or WAIT_SPAN)
    if delta is None:
        raise Refused(f"--within {within!r} is not a span: write it as `4h`, `2d` or `1d12h`")
    deadline = f"{utcnow() + delta:%Y-%m-%dT%H:%M:%SZ}"
    comment(
        number,
        fold(f"{WAIT_RECORD}{' '.join((what or '').split())}", details=f"Deadline: {deadline}"),
    )
    return 0


def assigned_by_loop(issue: dict[str, Any], login: str) -> bool:
    """Whether the loop's claim() made `login` the issue's assignee: its record names them, and the loop's own
    assignment, the first of them at or after the record, is the last; a later one is a person claiming it again.
    ponytail: when the assignment itself was refused, a person's later assignment reads as the loop's; claim()
    reported that refusal, and removing the approver on parking is undone by assigning them again."""
    newest = None  # only the active claim epoch counts: the newest `Assigned:` or `Released:`, never one before it
    for note in notes(issue):
        first = note["body"].strip().split("\n", 1)[0].strip()
        if first.startswith((ASSIGNED, RELEASED)):
            newest = (first, note)
    if (
        newest is None
        or newest[0] != f"{ASSIGNED}{login}"
        # the account held the issue before the build: a person's
        or "Preassigned:" in machine(newest[1]["body"])
        # only the build's own assignment is the loop's: an early claim's record (`By: claim`) assigned no one
        or not re.search(r"^By: loop$", machine(newest[1]["body"]), re.MULTILINE)
    ):
        return False
    recorded = [newest[1]["createdAt"]]
    later = [
        event
        for event in events(issue, "AssignedEvent")
        if ((event.get("assignee") or {}).get("login") == login)
        and (event.get("createdAt") or "") >= max(recorded)  # ISO 8601 in UTC, so it orders as text
    ]
    return len(later) <= 1


# the first lines of an early claim's records on the issue: `Assigned: @<login>` (ASSIGNED, the line older tooling reads),
# the takeover's `Handover: @<login>` and the release's `Released: @<login>`, each with its `Session:` link folded under it
HANDOVER, RELEASED = "Handover: @", "Released: @"


def claim_holder(issue: dict[str, Any]) -> tuple[str, str] | None:
    """The record and session link of whoever holds `issue`'s claim: the last `Assigned:`, `Handover:` or `Released:`
    record that names a session (a release names none, and ends the claim); None when unclaimed, released or closed.
    ponytail: an `Assigned:` record with no `Session:` (written outside Omnigent) names no holder, so it blocks no one."""
    if issue.get("state") == "CLOSED":
        return None
    kept = []
    for note in notes(issue):
        first = note["body"].strip().split("\n", 1)[0].strip()
        if not first.startswith((ASSIGNED, HANDOVER, RELEASED)):
            continue
        session = re.search(r"^Session: (\S+)", machine(note["body"]), re.MULTILINE)
        if first.startswith(RELEASED) or session:
            kept.append((first, session[1] if session else ""))
    if not kept or kept[-1][0].startswith(RELEASED):
        return None
    return kept[-1]


def held_claims(issues: list[dict[str, Any]], loop: str | None) -> list[str]:
    """`check build`'s refusal, a line per issue another session holds an unreleased claim on, naming the holder.
    ponytail: only for a run that names its own session: a run with no session reads no claim and is not refused,
    so a single-user project changes nothing, and without a link there is no one to tell apart."""
    link = session_link()
    if not link:
        return []
    found = []
    for issue in issues:
        if (holder := claim_holder(issue)) and holder[1] != link:
            found.append(
                f"#{issue['number']}: claimed by {holder[0].split(': ', 1)[1]} (session {holder[1]}): "
                "ask them to `claim --release`, or take it over with `claim --takeover`"
            )
    return found


def claim_verb(number: int, takeover: bool = False, release: bool = False) -> int:
    """`claim <issue>`: the early claim, a record on the issue before any PR exists, which `check build` reads
    (held_claims). `--takeover` takes one another session holds, with a `Handover:` record naming the session it came
    from; `--release` ends this session's claim.
    ponytail: a run with no session to name (session_link()) writes no claim and is not refused, so a project with
    no session changes nothing."""
    link = session_link()
    if not link:
        print(
            f"#{number}: this run names no session, so a claim has no holder to name: nothing written"
        )
        return 0
    issue = issue_node(number)
    if issue.get("state") == "CLOSED" and not release:
        # a claim on a closed issue blocks nothing (claim_holder reads none), so its record is only noise (#2591)
        print(f"#{number}: is closed, so there is nothing to claim: nothing written")
        return 0
    holder = claim_holder(issue)
    login = approver(issue) or viewer()
    if not login:
        raise Refused(f"#{number}: no one to record the claim for: the forge names no account")
    details = "By: claim"
    owners = assignees(issue)
    mine = holder is not None and holder[1] == link
    if release:
        if holder is None:
            print(f"#{number}: no claim to release")
            return 0
        if not mine:
            raise Refused(
                f"#{number}: claimed by {holder[0].split(': ', 1)[1]} (session {holder[1]}), not this session"
            )
        comment(number, fold(f"{RELEASED}{login}", details=details))
        print(f"#{number}: released")
        return 0
    if mine:
        print(f"#{number}: already claimed by this session")
        return 0
    if holder and not takeover:
        raise Refused(
            f"#{number}: claimed by {holder[0].split(': ', 1)[1]} (session {holder[1]}): "
            "`claim --takeover` takes it over"
        )
    if takeover and not holder:
        raise Refused(f"#{number}: no unreleased claim to take over: `claim` it")
    if holder:
        comment(
            number,
            fold(f"{HANDOVER}{login}", details=f"{details}\nFrom: {holder[1]}\nSession: {link}"),
        )
        print(f"#{number}: taken over from session {holder[1]}")
    else:
        # an issue already assigned is a person's, whoever wrote the record: release never undoes it (claim() says the same)
        by = f"{details}\nPreassigned: yes" if owners else details
        comment(number, fold(f"{ASSIGNED}{login}", details=f"{by}\nSession: {link}"))
        print(f"#{number}: claimed")
    if said := session_field(number, link):  # claim and check build alone write the field (#4287)
        if recorded_session_field() is not None:
            raise Refused(said)  # the policy names the field, so a claim that cannot set it fails
        print(said)
    return 0


def hold_verb(number: int, release: bool = False, why: str = "") -> int:
    """`hold <n>`: put the `loop:hold` label on issue or PR `n` with a comment saying who and why, or take it off
    with `--release` (#2998). The label is the hold: the pre-push hook and the PR-create check of this skill's
    hold_guard refuse a push or a PR for a held number, so a lead told to stop mid-turn is stopped by code, whether or
    not it has read the message yet. The manager's stop or hold command is this verb, so no separate step sets it."""
    try:
        node = issue_node(number)
    except (
        Refused,
        subprocess.CalledProcessError,
        KeyError,
        TypeError,
    ):  # a PR number: GraphQL's issue lookup has none, the PR lookup does (#2998)
        node = pull_request(number)
    held = HOLD in names(node)
    login = viewer() or "unknown"
    if release:
        if not held:
            print(f"#{number}: not held")
            return 0
        label(number, HOLD, add=False)
        comment(
            number,
            f"Hold lifted by @{login}: the `{HOLD}` label is off, so a push or a PR is allowed again.",
        )
        print(f"#{number}: hold lifted")
        return 0
    if held:
        print(f"#{number}: already held")
        return 0
    label(number, HOLD, add=True)
    reason = f": {why}" if why else ""
    comment(
        number,
        f"Held by @{login}{reason}. The `{HOLD}` label refuses a push to this branch and a PR for this issue until it is removed.",
    )
    print(f"#{number}: held")
    return 0


# issue_lint's settings where .gatekeeper.yml leaves them unset (policy.md, `issue_lint`)
ISSUE_LINT_DEFAULTS: dict[str, Any] = {
    "mode": "off",
    "exempt_kinds": [],
    "exempt_labels": [],
    "require_after_merge": True,
    "require_before_merge_checks": True,
    # None: on for an issue of a repo the forge says is public, off for a text linted from a file
    "public_repo_hygiene": None,
    "since": None,
}


def issue_lint_settings(loop: str | None) -> dict[str, Any]:
    """.gatekeeper.yml's `issue_lint` with each unset key at its default, plus `require_signoff`: whether the policy has a
    `signoff` section, which makes a spec say `Sign-off: owner` or `Sign-off: none` (SPEC-004)."""
    found = settings(loop)
    return (
        ISSUE_LINT_DEFAULTS | found.get("issue_lint", {}) | {"require_signoff": "signoff" in found}
    )


def lint_issue(args: argparse.Namespace) -> int:
    """`lint-issue`: lint an issue (its number, read through the tracker port) or a text (--file, --stdin) with
    issue_lint.py, printing one line per violation, or the Stage 2 payload with --json, whose `spec_sha256` is the
    digest `approve spec` names the spec by (texted). --post-comment keeps one sticky comment on the issue (lint_sticky).
    Exit 1 on an error, or a warning under --strict; 0 otherwise. A text outside a checkout is linted with no policy."""
    if sum((args.number is not None, args.file is not None, args.stdin)) != 1:
        raise Refused("lint-issue takes one of an issue number, --file <path> or --stdin")
    if args.post_comment and args.number is None:
        raise Refused(
            "lint-issue --post-comment needs an issue number: a file has no item to comment on"
        )
    tracker = loop = None
    try:
        toplevel()
    except Refused:
        if args.number is not None:
            raise
    else:
        tracker, loop = project()
    policy = issue_lint_settings(loop)
    known = label_names(tracker) if tracker is not None else None
    given = (
        None if args.labels is None else [n.strip() for n in args.labels.split(",") if n.strip()]
    )
    options = {
        "stage": args.stage,
        "strict": args.strict,
        "creating": args.creating,
        "tracker_labels": known,
        "policy": policy,
    }
    node: dict[str, Any] | None = None
    if args.number is None:
        text = Path(args.file).read_text() if args.file is not None else sys.stdin.read()
        title, body = (args.title, text) if args.title is not None else issue_lint.split_title(text)
        result = issue_lint.lint(title, body, given or (), **options)
        item: Any = args.file if args.file is not None else "-"
        digest = result.spec_sha256
    else:
        one_repo()
        node = issue_node(args.number)
        result = lint_node(node, args.title, given, **options)
        item, digest = args.number, texted(spec_holder(node)).removeprefix("sha256 ")
    said = f"#{item}" if node is not None else str(item)
    if args.json:
        print(json.dumps(issue_lint.payload(result, item, digest), indent=2))
    else:
        for line in issue_lint.report_lines(result):
            print(line)
        state = (
            f"exempt ({result.exempt})"
            if result.exempt
            else f"{len(result.errors)} error(s), {len(result.warnings)} warning(s)"
        )
        print(f"lint-issue {said} ({result.stage}): {state}")
    if args.post_comment and node is not None:
        done = lint_sticky(args.number, node, result, digest)
        print(
            f"lint-issue {said}: sticky comment {done}",
            file=sys.stderr if args.json else sys.stdout,
        )
    return 1 if result.errors or (args.strict and result.warnings) else 0


# a basic ISO 8601 date, `20261201`, which datetime.fromisoformat reads only from Python 3.11
BASIC_DATE = re.compile(r"(\d{4})(\d{2})(\d{2})")


def parse_iso_utc(value: Any) -> datetime | None:
    """An ISO 8601 date or date-time as an instant in UTC: a trailing `Z` or an offset (`+02:00`) honoured, a space or
    `T` between date and time, a date alone (`2026-12-01`, `20261201`) its midnight UTC, a time with no offset read as
    UTC; None for an empty or unreadable value. `issue_lint.since` and an issue's `createdAt` are compared by it
    (lint_node), and `check setup` refuses a `since` it can't read (issue_lint_gaps)."""
    text = str(value or "").strip()
    if not text:
        return None
    if basic := BASIC_DATE.fullmatch(text):
        text = "-".join(basic.groups())
    if text[-1] in "Zz":
        text = text[:-1] + "+00:00"
    try:
        found = datetime.fromisoformat(text)
    except ValueError:
        return None
    return (
        found.replace(tzinfo=timezone.utc)
        if found.tzinfo is None
        else found.astimezone(timezone.utc)
    )


def lint_node(
    node: dict[str, Any],
    title: str | None = None,
    labels: list[str] | None = None,
    *,
    policy: dict[str, Any],
    **options: Any,
) -> Any:
    """issue_lint.lint on an issue as the tracker port reads it (its title, body, labels and comments; `title` and
    `labels` replace the read ones), for lint-issue <n> and the spec gate (spec_gate) alike. One created before a
    non-empty `issue_lint.since` is exempt (`since:<date>`), one with no `createdAt` is linted; an unset
    `public_repo_hygiene` holds HYG-002 on a repo the forge says is public."""
    created, since = parse_iso_utc(node.get("createdAt")), parse_iso_utc(policy["since"])
    # compared as instants: no date, or a `since` that is no date (check setup refuses it), grandfathers nothing
    if created is not None and since is not None and created < since:
        options["exempt"] = f"since:{policy['since']}"
    elif policy["public_repo_hygiene"] is None:  # unset: HYG-002 holds a public repo's issue
        policy = policy | {"public_repo_hygiene": repo_settings().get("private") is False}
    return issue_lint.lint(
        str(node.get("title") or "") if title is None else title,
        node.get("body") or "",
        names(node) if labels is None else labels,
        comments=bodies(node),
        policy=policy,
        **options,
    )


def spec_gate(issues: list[dict[str, Any]], tracker: str | None, loop: str | None) -> list[str]:
    """`issue_lint` at a transition (`approve spec`, `check build`): each issue linted at the `spec` stage under the
    policy's `issue_lint.mode` (policy.md, `issue_lint`). `off` runs nothing; `warn` prints each finding on stderr
    and returns nothing; `enforce` returns one refusal per error, naming its rule and fix, and one line saying how to
    recheck, its warnings on stderr. An issue created before `issue_lint.since` gets a one-line stderr notice instead;
    an exempt one (`wayfinder:*`, `exempt_kinds`, `exempt_labels`) nothing, and an epic is held to its own profile."""
    policy = issue_lint_settings(loop)
    if policy["mode"] == "off":
        return []
    known = label_names(tracker) if tracker is not None else None
    found: list[str] = []
    for issue in issues:
        where = f"#{issue['number']}"
        result = lint_node(issue, policy=policy, stage="spec", tracker_labels=known)
        if (result.exempt or "").startswith("since:"):
            print(
                f"{where}: issue_lint grandfathers it: created {issue.get('createdAt')}, before"
                f" `issue_lint.since` {policy['since']}",
                file=sys.stderr,
            )
            continue
        refused = []
        for line in issue_lint.report_lines(result):
            if policy["mode"] == "enforce" and line.startswith(f"{issue_lint.ERROR} "):
                refused.append(f"{where}: issue_lint {line}")
            else:
                print(f"{where}: issue_lint {line}", file=sys.stderr)
        if refused:
            recheck = (
                f"{where}: fix each issue_lint error in its spec, then `gatekeeper.py lint-issue {issue['number']}`"
                " rechecks it (`issue_lint.mode: enforce`)"
            )
            found += [*refused, recheck]
    return found


def lint_sticky(number: int, node: dict[str, Any], result: Any, digest: str) -> str:
    """Keep lint-issue's one sticky comment (issue_lint.STICKY) on the issue: posted when it has none and the lint
    found something, edited in place when its text changed (a clean pass included, once the violations clear), left
    alone when it says the same; what was done."""
    body = issue_lint.format_comment(result, digest)
    found = [note for note in notes(node) if issue_lint.is_sticky(note.get("body") or "")]
    if found:
        # as stored: CRLF, a banner a tool added, or public()'s masking changes no text this would post
        if issue_lint.strip_banner(found[-1].get("body") or "").strip() == public(body).strip():
            return "unchanged"
        edit_comment(number, found[-1]["id"], body)
        return "updated"
    if not result.violations:
        return "not posted (clean)"
    comment(number, body)
    return "posted"


def graduate(epic: int, pr: int) -> int:
    """Graduate an `incubating` epic: PR #pr is merged and says `Graduates #epic` (graduation() keeps such a PR to the
    full loop). A comment names the PR first, which the epic workflow reads as leave the label alone, then the label
    comes off and the issue closes, in that order, since a closed issue still labelled is reopened."""
    node = issue_node(epic)
    if INCUBATING not in names(node) or node.get("state") != "OPEN":
        raise Refused(f"#{epic} is not an open issue labelled `{INCUBATING}`")
    merged = merged_pull(pr)
    if not merged:
        raise Refused(f"PR #{pr} is not merged, and graduating #{epic} takes its merge")
    if (base := merged.get("base", {}).get("ref")) != default_branch():
        raise Refused(
            f"PR #{pr} merged into {base}, not the default branch: graduating takes the merge into main"
        )
    if epic not in {int(n) for n in GRADUATES.findall(QUOTED.sub("", merged.get("body") or ""))}:
        raise Refused(f"PR #{pr}'s body has no `Graduates #{epic}` line")
    comment(epic, f"{GRADUATED} #{pr}: the incubating label comes off and this epic closes.")
    label(epic, INCUBATING, add=False)
    close_issue(epic)
    print(f"#{epic}: graduated by PR #{pr}")
    return 0


def version(holder: dict[str, Any]) -> str:
    """The issue or comment holding a spec or plan, named by its last edit, as GitHub's edit history shows it."""
    edited = holder.get("lastEditedAt")
    when = (edited or holder["createdAt"]).replace("T", " ").replace("Z", " UTC")
    return f"as edited {when}" if edited else f"as written {when}"


# Trailing `Before merge` / `After merge` test-file checklist headers and items appended to an approved spec (#3613).
_SPEC_CHECKLIST_HEAD = re.compile(
    r"^(?:"
    r"#{1,6}[ \t]+(?:Before|After)[ \t]+merge[ \t]*:?[ \t]*"
    r"|\*\*[ \t]*(?:Before|After)[ \t]+merge(?::[ \t]*\*\*|\*\*[ \t]*:)(?:[ \t]*(?:none|\(none\)|n/a|`[^`\n]+`))?[ \t]*"
    r"|(?:Before|After)[ \t]+merge[ \t]*:(?:[ \t]*(?:none|\(none\)|n/a|`[^`\n]+`))?[ \t]*"
    r")$",
    re.IGNORECASE,
)
_SPEC_CHECKLIST_BULLET = re.compile(r"^[ \t]*(?:[-*+]|\d+[.)])[ \t]+\S")
_SPEC_CHECKLIST_NONE = re.compile(r"^[ \t]*(?:none|\(none\)|n/a)[ \t]*$", re.IGNORECASE)
_SPEC_CHECKLIST_WRAPPER = re.compile(
    r"^#{1,6}[ \t]+(?:Acceptance(?:[ \t]+criteria)?|Checks|Verification|Proof|Testing)[ \t]*:?[ \t]*$",
    re.IGNORECASE,
)
_FENCE_LINE = re.compile(r"^[ \t]{0,3}(`{3,}|~{3,})")


def _body_sha(text: str) -> str:
    return f"sha256 {hashlib.sha256(text.encode()).hexdigest()}"


def _is_checklist_body(lines: list[str]) -> bool:
    """Whether every non-blank line inside a trailing `Before merge` / `After merge` section is a
    checklist bullet, indented bullet continuation, or `none` placeholder (no prose or headings)."""
    in_bullet = False
    for line in lines:
        if not line.strip():
            continue
        if _SPEC_CHECKLIST_BULLET.match(line):
            in_bullet = True
            continue
        if in_bullet and line.startswith(("  ", "\t")):
            continue
        if not in_bullet and _SPEC_CHECKLIST_NONE.match(line):
            continue
        return False
    return True


def _spec_checklist_prefixes(body: str) -> list[str]:
    """Prefixes of normalized spec ``body`` formed by stripping one or more trailing
    ``Before merge`` / ``After merge`` checklist blocks (and an empty enclosing ``## Acceptance``
    heading left behind). Walking backward preserves approval when checklists are appended after
    owner sign-off while still voiding approval if owner-approved checklist items or prose above
    them change (#3613)."""
    lines = body.split("\n")
    # Track which lines sit outside fenced code blocks so code examples are never treated as headers.
    outside_fence: list[bool] = []
    fence_char = ""
    fence_len = 0
    for line in lines:
        m = _FENCE_LINE.match(line)
        if not fence_char:
            if m:
                fence_char = m.group(1)[0]
                fence_len = len(m.group(1))
                outside_fence.append(False)
            else:
                outside_fence.append(True)
        else:
            outside_fence.append(False)
            if (
                m
                and m.group(1)[0] == fence_char
                and len(m.group(1)) >= fence_len
                and not line[m.end() :].strip()
            ):
                fence_char = ""
                fence_len = 0

    end = len(lines)
    while end > 0 and not lines[end - 1].strip():
        end -= 1

    prefixes: list[str] = []
    while end > 0:
        # Find the nearest checklist header above ``end`` whose trailing lines are all checklist items.
        cut: int | None = None
        for idx in range(end - 1, -1, -1):
            if outside_fence[idx] and _SPEC_CHECKLIST_HEAD.match(lines[idx]):
                if _is_checklist_body(lines[idx + 1 : end]):
                    cut = idx
                break
        if cut is None:
            break
        prefix_end = cut
        while prefix_end > 0 and not lines[prefix_end - 1].strip():
            prefix_end -= 1
        prefix = "\n".join(lines[:prefix_end])
        if not prefix:
            break
        prefixes.append(prefix)
        end = prefix_end

    if (
        prefixes
        and end > 0
        and outside_fence[end - 1]
        and _SPEC_CHECKLIST_WRAPPER.match(lines[end - 1])
    ):
        wrapper_end = end - 1
        while wrapper_end > 0 and not lines[wrapper_end - 1].strip():
            wrapper_end -= 1
        if wrapper_prefix := "\n".join(lines[:wrapper_end]):
            prefixes.append(wrapper_prefix)

    return prefixes


def texted(holder: dict[str, Any]) -> str:
    """The spec or plan named by its text: `sha256 <digest>` of the body as GitHub stores it, line ends made `\\n`.
    An approval names it, so any change to the text voids it wherever the text is read, GraphQL or REST."""
    body = (holder.get("body") or "").replace("\r\n", "\n")
    return _body_sha(body)


def versions(holder: dict[str, Any], point: str = "spec") -> set[str]:
    """The names an approval of this spec or plan may carry: its text's (texted), and, where GraphQL gave its edit
    time, its last edit's (version), which approvals recorded before texts were named carry. REST has no edit time,
    so an approval of the edit alone is unproven there. For a spec (`point == "spec"`), also the sha256 of prefixes
    with trailing `Before merge` / `After merge` test-file checklists stripped, so appending checklists preserves an
    existing approval (#3613)."""
    body = (holder.get("body") or "").replace("\r\n", "\n")
    found = {_body_sha(body)}
    if point == "spec":
        for prefix in _spec_checklist_prefixes(body):
            found.add(_body_sha(prefix))
            found.add(_body_sha(prefix + "\n"))
    if "lastEditedAt" in holder:
        found.add(version(holder))
    return found


def last_change(holder: dict[str, Any]) -> str:
    """When the spec or plan last changed, at the latest: its last edit from GraphQL; from REST, which has no edit
    time, its `updatedAt`, which every edit moves (and any other change, so it is never too early)."""
    if "lastEditedAt" in holder:
        return str(holder.get("lastEditedAt") or holder["createdAt"])
    return str(holder.get("updatedAt") or holder["createdAt"])


def names(node: dict[str, Any]) -> set[str]:
    return {label["name"] for label in node["labels"]["nodes"]}


def notes(node: dict[str, Any]) -> list[dict[str, Any]]:
    """Its comments; refused past one page, where an approval or a spec could be among those not read."""
    comments = node["comments"]
    # ponytail: one page of 100; page with `before:` cursors when a spec or PR outgrows it.
    if (comments.get("totalCount") or 0) > len(comments["nodes"]):
        where = f"#{node['number']}"
        raise Refused(
            f"{where} has more than {len(comments['nodes'])} comments: the gate reads one page"
        )
    found: list[dict[str, Any]] = comments["nodes"]
    return found


def bodies(node: dict[str, Any]) -> list[str]:
    return [note["body"] for note in notes(node)]


def headed(
    node: dict[str, Any], heading: str, keep: Callable[[dict[str, Any]], bool] = lambda _note: True
) -> dict[str, Any] | None:
    """The last comment whose first line is `heading`, among those `keep` takes: `## Specification notes` is no
    `## Spec`. A leading `> 🤖 AI` line (`github-tracker`'s github.md), words after it included, is skipped and CRLF
    read as LF (issue_lint.first_line, which lint-issue reads a spec comment by too), so an agent's marked comment is
    still found."""
    found = [
        note
        for note in notes(node)
        if issue_lint.first_line(note["body"]) == heading and keep(note)
    ]
    return found[-1] if found else None


def spec_holder(issue: dict[str, Any]) -> dict[str, Any]:
    """The issue, or its last `## Spec` comment where a tool owns the body."""
    return headed(issue, "## Spec") or issue


def parsed_record(body: str, kind: str, point: str) -> dict[str, str] | None:
    """A `<kind>: <point>` comment's lower-cased `Key: value` lines; None for any other comment."""
    lines = machine(body).strip().splitlines()
    if lines and lines[0].strip() in VOICED.values():  # the plain line atop a merge record
        lines = lines[1:]
    if not lines or lines[0].strip() != f"{kind}: {point}":
        return None
    return {
        key.strip().lower(): value.strip()
        for key, _, value in (line.partition(":") for line in lines[1:])
    }


def parsed(body: str, point: str) -> dict[str, str] | None:
    """An `Approved: <point>` comment's lower-cased `Key: value` lines; None for any other comment."""
    return parsed_record(body, "Approved", point)


def parsed_withdrawn(body: str, point: str) -> dict[str, str] | None:
    """A `Withdrawn: <point>` comment's lower-cased `Key: value` lines; None for any other comment."""
    return parsed_record(body, "Withdrawn", point)


def records(node: dict[str, Any], point: str) -> list[dict[str, str]]:
    """The approval records for `point` among a node's comments, those a person wrote: a bot's or an app's comment
    approves nothing, whatever it says (is_bot), the one rule every reader of a record (approvals, adopting,
    parent_gaps, go_on) shares."""
    return [
        found
        for note in notes(node)
        if not is_bot(note.get("author")) and (found := parsed(note["body"], point)) is not None
    ]


def _point_status(node: dict[str, Any], point: str, key: str, values: set[str], by: str) -> str:
    """Whether `by`'s newest `point` record on `node` leaves it `'approved'` (matching `key` in `values`),
    `'withdrawn'` (an approver's `Withdrawn: <point>`), or `'none'` (#3639)."""
    status = "none"
    for note in notes(node):
        if (
            (found := parsed_withdrawn(note["body"], point)) is not None
            and approver_note(note)
            and found.get("by") == by
        ):
            status = "withdrawn"
        elif (
            not is_bot(note.get("author"))
            and (found := parsed(note["body"], point)) is not None
            and found.get("by") == by
        ):
            if found.get(key) in values:
                status = "approved"
            elif status == "withdrawn":
                status = "none"
    return status


def current(node: dict[str, Any], point: str, key: str, value: str | set[str], by: str) -> bool:
    """Whether `by` approved `point` for this spec or plan after any approver's `Withdrawn: <point>` record (#3639):
    a record whose `key` is `value`, or one of them."""
    values = {value} if isinstance(value, str) else value
    if point in POINTS:
        return _point_status(node, point, key, values, by) == "approved"
    return any(
        record.get("by") == by and record.get(key) in values for record in records(node, point)
    )


def approvals(
    where: str,
    node: dict[str, Any],
    point: str,
    holder: dict[str, Any],
    pull: dict[str, Any] | None = None,
    loop: str | None = None,
) -> list[str]:
    """One line per approval `point` lacks on `node`: an approver's record of this spec or plan (versions), and the
    label. A record of its last edit where the edit time can't be read (REST) says how to renew it. `pull` and `loop`
    are kept for the callers that pass them."""
    found, held = [], versions(holder, point)
    status = _point_status(node, point, point, held, "owner")
    if status == "withdrawn":
        found.append(f"{where}'s {point} approval was withdrawn: an approver approves it again")
    elif status != "approved":
        owners = [record for record in records(node, point) if record.get("by") == "owner"]
        edited = "lastEditedAt" not in holder and any(
            str(record.get(point, "")).startswith(("as edited ", "as written "))
            for record in owners
        )
        found.append(
            f"{where} has no `Approved: {point}` record by an approver"
            + (
                f" for its current text: its record names the {point}'s last edit, which GitHub's REST API can't"
                f" date, so an approver approves it again (`approve {point} {node['number']}`) or the"
                " check runs where GraphQL answers"
                if edited
                else f" for its current {point}: an approver approves it again"
                if owners
                else ""
            )
        )
    if f"approved:{point}" not in names(node):
        found.append(f"{where} lacks the `approved:{point}` label")
    return found


def spec_policy(issue: dict[str, Any], kinds: set[str]) -> bool:
    """Whether a kind `spec.auto` names (`kinds`) approves the issue's spec: `bug`, an issue labelled a bug;
    `follow-up`, one an agent raised (a `Found while #n` line in its body); `sub-issue`, a native sub-issue of an epic
    with the owner's current spec record and `approved:spec`, opened by someone with write access. An epic is never
    covered: the owner approves it."""
    if EPIC in names(issue):
        return False
    if "bug" in kinds and BUG in names(issue):
        return True
    if "follow-up" in kinds and FOUND_WHILE.search(QUOTED.sub("", issue.get("body") or "")):
        return True
    return "sub-issue" in kinds and not parent_gaps(issue)


def parent_gaps(
    issue: dict[str, Any], pull: dict[str, Any] | None = None, loop: str | None = None
) -> list[str]:
    """Why the issue's native parent's approved spec can't stand for its own, one line each; empty when it can: the
    issue is a sub-issue (its `parent`), approvals() finds the parent's spec approved as a direct link's would be (the
    approver's current record, and the label, so a stale
    parent approval stands for nothing), and the issue's author can write to the repo, since anyone who can open an
    issue could otherwise hang their own spec under an approved one. The `sub-issue` kind (spec_policy) and a
    migration row (row_gap) both read it."""
    parent = issue.get("parent")
    if not parent:
        return ["it is no sub-issue"]
    found = approvals(
        f"its parent #{parent['number']}", parent, "spec", spec_holder(parent), pull, loop
    )
    if found:
        return found
    login = (issue.get("author") or {}).get("login")
    if not (login and writer(login)):
        return [cannot_write(login)]
    return []


def stale_label(node: dict[str, Any], point: str) -> str | None:
    """When `node` carries `approved:<point>` that an approver added before the spec's or plan's last edit (and no
    current approver record), the refusal line telling an approver to add it again; None otherwise. Used both by
    adopting() on an issue and by proofs() on an issue's native parent."""
    holder = spec_holder(node) if point == "spec" else headed(node, "## Plan")
    name = f"approved:{point}"
    if (
        holder is None
        or name not in names(node)
        or current(node, point, point, versions(holder, point), "owner")
    ):
        return None
    added = [
        event
        for event in events(node, "LabeledEvent")
        if (event.get("label") or {}).get("name") == name
    ]
    if added:
        if not labelled_by_person(added[-1]) or added[-1]["createdAt"] > last_change(holder):
            return None
    elif not any(record.get("by") == "owner" for record in records(node, point)):
        return None
    number = node["number"]
    return (
        f"#{number}: the approver's `{name}` was added before the {point}'s last edit ({version(holder)}): an"
        " approver adds it again"
        if "lastEditedAt" in holder
        else f"#{number}: the approver's `{name}` can't be dated after the {point}'s last edit, since GitHub's"
        f" REST API gives no edit time and the {point} changed at {last_change(holder)}, after it: an approver"
        f" records it with `approve {point} {number}`, or the check runs where GraphQL answers"
    )


def row(issue: dict[str, Any]) -> tuple[int, str] | None:
    """The parent and the row name of the `Part of #<parent> (row <name>)` line the issue's body opens with (ROW), or
    None when it opens with none."""
    found = ROW.match(issue.get("body") or "")
    return (int(found[1]), found[2].strip().strip("\"'`")) if found else None


def row_gap(
    pull: dict[str, Any], issue: dict[str, Any], claimed: tuple[int, str], loop: str | None
) -> str | None:
    """Why the parent's approved spec doesn't cover a migration row's issue, whose body opens with its row line
    (`claimed`, row()), or None when it does: the line names the issue's native parent; neither the issue nor the PR carries
    `risk:high`; the risk rule (ruled, the verifier's `Risk:` line included once a review is read) doesn't hold on
    their labels and every path the PR touches, nor `risk.critical_paths` (critical); and the parent's spec is approved
    for it (parent_gaps). The gate takes the line as the row's claim that the parent's table holds it; the verifier
    checks that claim, and fails a row that adds scope."""
    number, parent = claimed[0], issue.get("parent")
    if not parent:
        return f"it is no sub-issue of #{number}"
    if parent["number"] != number:
        return f"its row line names #{number}, but its parent is #{parent['number']}"
    marked = [f"#{issue['number']}"] * (RISK_LABEL in names(issue))
    if RISK_LABEL in names(pull):  # an unopened branch has no number and no labels
        marked.append(f"PR #{pull['number']}")
    if marked:
        return f"`{RISK_LABEL}` is on {', '.join(marked)}"
    verdict = judged(pull, loop) if "reviews" in pull else None
    if why := ruled(names(issue) | names(pull), touched(pull), loop, verdict):
        return why
    if why := critical(pull, loop):
        return why
    return "; ".join(parent_gaps(issue, pull, loop)) or None


def policy_covers(pull: dict[str, Any], issue: dict[str, Any], loop: str | None) -> bool:
    """Whether `spec.auto` approves the issue's spec: `true` where spec_hold() finds nothing that leaves it to the
    owner, or a kind it names (spec_policy) where the rating doesn't (spec_owned)."""
    return bool(
        spec_auto(loop)
        and spec_hold(pull, issue, loop) is None
        or spec_policy(issue, spec_kinds(loop))
        and spec_owned(pull, issue, loop) is None
    )


def credits(pull: dict[str, Any], issues: list[dict[str, Any]], loop: str | None) -> dict[int, str]:
    """Per issue a migration row's approved parent covers (row_gap), the line `check` says for it, naming the parent
    and the row; an issue `spec.auto` already covers (policy_covers) is not credited, nor is any without a policy."""
    if loop is None:
        return {}
    found = {}
    for issue in issues:
        claimed = row(issue)
        if (
            claimed
            and not any(label.startswith("wayfinder:") for label in names(issue))
            and not policy_covers(pull, issue, loop)
            and row_gap(pull, issue, claimed, loop) is None
        ):
            found[issue["number"]] = (
                f'#{issue["number"]}: covered by #{claimed[0]}\'s approved spec (row "{claimed[1]}")'
            )
    return found


def spec_owned(pull: dict[str, Any], issue: dict[str, Any], loop: str | None) -> str | None:
    """Why the spec's rating leaves it to the owner whatever `spec.auto` says, or None: a level whose `spec` is `approval`
    (levels) that the terms read before the build give it, a risk rule (ruled) on the labels of the issue and the PR
    and the files pushed so far for `high`, `risk.critical_paths` (critical) for `critical`, or `low` when neither
    holds, so a file the spec didn't foresee still reaches the owner. Only a level that asks it is judged. By default
    that is `high` under `spec.auto: true`."""
    table = levels(loop)
    if table["high"]["spec"] == "approval" and (
        why := ruled(names(issue) | names(pull), touched(pull), loop)
    ):
        return why
    if table["critical"]["spec"] == "approval" and (why := critical(pull, loop)):
        return why
    if table["low"]["spec"] != "approval":
        return None
    raised = ruled(names(issue) | names(pull), touched(pull), loop) or critical(pull, loop)
    return None if raised else "nothing rates it above low, and `levels.low.spec` is `approval`"


def cannot_write(login: str | None) -> str:
    """Why the issue's author doesn't count as a writer: the forge's rate limit when that read went unanswered, so
    the refusal stands but sends no one chasing a permission that may be fine (#3953)."""
    if login and (why := throttle(login)):
        return f"the forge could not say whether its author @{login} can write to the repo: {why}"
    return f"its author {f'@{login}' if login else '(no account)'} can't write to the repo"


def spec_hold(pull: dict[str, Any], issue: dict[str, Any], loop: str | None) -> str | None:
    """Why `spec.auto: true` leaves the issue's spec to the owner, or None when the policy approves it: its rating
    (spec_owned), by default a risk rule on the labels of the issue and the PR and the files pushed so far; or an
    author without write access, since anyone who can open an issue would otherwise have their own spec approved."""
    if why := spec_owned(pull, issue, loop):
        return why
    login = (issue.get("author") or {}).get("login")
    if not (login and writer(login)):
        return cannot_write(login)
    return None


def scoped(pull: dict[str, Any], issue: dict[str, Any], loop: str | None) -> str | None:
    """Why the issue's SCOPED label doesn't approve its spec, or None when .gatekeeper.yml's `spec.auto` `paths` term
    (spec_paths) does: the term is set; neither the issue nor the PR carries `risk:high`; the risk rule, the
    verifier's `Risk:` line included once a review is read, doesn't hold on their labels and every path the PR
    touches (touched); its author can write to the repo; and every path the PR touches, a moved file's old name
    too, matches one of the globs. A file list the gate can't read in full voids it, so the change is never judged
    on part of its files. At `check build` before the PR exists the files are the branch's so far (unopened); the
    merge judges the PR's."""
    globs = spec_paths(loop)
    if not globs:
        return f"`spec.auto` names no `paths`, so `{SCOPED}` approves nothing"
    marked = [f"#{issue['number']}"] * (RISK_LABEL in names(issue))
    if RISK_LABEL in names(pull):  # an unopened branch has no number and no labels
        marked.append(f"PR #{pull['number']}")
    if marked:
        return f"`{RISK_LABEL}` is on {', '.join(marked)}"
    files = touched(pull)
    verdict = judged(pull, loop) if "reviews" in pull else None
    if why := ruled(names(issue) | names(pull), files, loop, verdict):
        return why
    login = (issue.get("author") or {}).get("login")
    if not (login and writer(login)):
        return cannot_write(login)
    if files is None:
        return "GitHub can't give every file the PR changes, an old name of a moved file included"
    outside = [path for path in files if not any(fnmatch.fnmatch(path, glob) for glob in globs)]
    if outside:
        return f"the PR changes {', '.join(f'`{path}`' for path in outside)}, outside `spec.auto`'s `paths`"
    return None


OWNER_APPROVED = "; the owner has approved it"
OWNER_AWAITED = "; it still awaits their approval"


def spec_state(pull: dict[str, Any], issue: dict[str, Any], loop: str | None) -> str:
    """The ending of a holds() line: whether the spec's approval (the record and label approvals() reads, the same
    ones proofs() judges) is on the issue, so a held spec that is approved doesn't read as a missing approval."""
    lacking = approvals(f"#{issue['number']}", issue, "spec", spec_holder(issue), pull, loop)
    return OWNER_AWAITED if lacking else OWNER_APPROVED


def holds(pull: dict[str, Any], issues: list[dict[str, Any]], loop: str | None) -> list[str]:
    """A line per issue whose spec `spec.auto: true` leaves to the owner (spec_hold), approved or not, so a gate run says
    why that spec needed them and its merge waits for no `approved:merge`; without it, per issue a kind `spec.auto`
    names would cover but whose rating leaves to the owner (spec_owned). Each such line ends with the spec's state
    (spec_state): OWNER_APPROVED or OWNER_AWAITED; missing_holds() keeps the approved ones out of the missing items. A
    migration row its approved parent covers says so instead (credits). A mechanical pack bump holds none
    (mechanical)."""
    if issues and loop is not None and "number" in pull and mechanical(pull, loop) is None:
        return []
    if spec_exempt(loop):  # no spec is anyone's to approve (proofs)
        return []
    credited = credits(pull, issues, loop)
    issues = [issue for issue in issues if issue["number"] not in credited]
    if not spec_auto(loop):
        kinds = spec_kinds(loop)
        return list(credited.values()) + [
            f"#{issue['number']}: its spec is the owner's to approve, though `spec.auto` names its kind, since {why}"
            + spec_state(pull, issue, loop)
            for issue in issues
            if kinds
            and not any(label.startswith("wayfinder:") for label in names(issue))
            and (why := spec_owned(pull, issue, loop))
            and spec_policy(issue, kinds)
        ]
    return list(credited.values()) + [
        f"#{issue['number']}: its spec is the owner's to approve under `spec.auto: true`, since {why}"
        + spec_state(pull, issue, loop)
        for issue in issues
        if not any(label.startswith("wayfinder:") for label in names(issue))
        and (why := spec_hold(pull, issue, loop))
    ]


def missing_holds(lines: list[str]) -> list[str]:
    """holds() lines for the gate's list of what is missing: those whose spec the owner has approved go to stderr,
    beside the rating line, so the list names only what is still to do."""
    for line in lines:
        if line.endswith(OWNER_APPROVED):
            print(line, file=sys.stderr)
    return [line for line in lines if not line.endswith(OWNER_APPROVED)]


def assignees(node: dict[str, Any]) -> set[str]:
    return {user["login"] for user in (node.get("assignees") or {}).get("nodes", [])}


def events(node: dict[str, Any], kind: str) -> list[dict[str, Any]]:
    """The node's timeline events of `kind` (`LabeledEvent`, `AssignedEvent`), oldest first."""
    found = [
        event
        for event in (node.get("timelineItems") or {}).get("nodes", [])
        if event.get("__typename") == kind
    ]
    return sorted(found, key=lambda event: event.get("createdAt") or "")


def approver(issue: dict[str, Any]) -> str | None:
    """Who approved the issue's spec: the person who last added `approved:spec`, or, for a spec .gatekeeper.yml's policy
    approves (no label), the account running the loop, whose policy it is. None for a bot, since an agent is never an
    assignee."""
    added = [
        event
        for event in events(issue, "LabeledEvent")
        if (event.get("label") or {}).get("name") == READY
    ]
    if not added:
        return viewer()
    actor = added[-1].get("actor") or {}
    return actor.get("login") if actor.get("__typename") == "User" else None


def others(issue: dict[str, Any]) -> str | None:
    """A line when the issue is assigned to anyone but the account running the loop: an assignee is who the issue
    belongs to, so the loop never builds someone else's, whoever approved its spec. None when it is assigned to no one
    or to that account alone."""
    held, login = assignees(issue), viewer()
    if held <= {login}:
        return None
    who = ", ".join(f"@{name}" for name in sorted(held))
    running = (
        f"@{login}, the account running the loop, alone"
        if login
        else f"the account running the loop (the forge {f'could not say: {why}' if (why := throttle()) else 'names none'})"
    )
    return f"#{issue['number']} is assigned to {who}, not to {running}: someone else's issue is theirs, so the loop leaves it"


def closed(pull: dict[str, Any], repo: str, loop: str | None) -> set[int]:
    """The issues of `repo` a PR finishes: GitHub's closing references there and each `#n` after a closing keyword,
    plus `Implements` where .gatekeeper.yml has a `signoff` rule, which leaves the issue open only for the owner's sign-off.
    `Part of` builds on an issue without finishing it, so two PRs may share one. A reference to another repo's issue
    is a different issue, whatever its number; a body's `#n` is always `repo`'s (CLOSING)."""
    kinds = {CLOSES, IMPLEMENTS} if "signoff" in settings(loop) else {CLOSES}
    named = {n for n, kind in links(pull.get("body") or "").items() if kind in kinds}
    return named | {
        issue["number"]
        for issue in pull["closingIssuesReferences"]["nodes"]
        if in_repo(issue, repo)
    }


def in_repo(issue: dict[str, Any], repo: str) -> bool:
    """Whether a closing reference's issue is `repo`'s: names compare without case, since GitHub spells them either way."""
    return bool(issue["repository"]["nameWithOwner"].lower() == repo.lower())


# how many open PRs duplicates() reads, in one call; a list that long may have left one out
OPEN_LIMIT = 1000


def duplicates(pull: dict[str, Any], loop: str | None) -> list[str]:
    """One line per issue the PR finishes (closed) that another open PR finishes too, naming that PR and its branch:
    two builds of one issue each run a verifier, a gate and the queue, and one of them is thrown away. A list as long
    as OPEN_LIMIT may have left that PR out, so it refuses rather than pass on a partial comparison."""
    repo = pull["baseRepository"]["nameWithOwner"]
    mine = closed(pull, repo, loop)
    if not mine:
        return []
    found = open_pulls()
    if len(found) >= OPEN_LIMIT:
        return [
            (
                f"the duplicate-build check reads at most {OPEN_LIMIT} open PRs and this repo has at least that many,"
                " so it could not see every open PR: close stale PRs, or check by hand that no other open PR closes"
                f" {', '.join(f'#{n}' for n in sorted(mine))}"
            )
        ]
    return [
        f"#{number} is also closed by open PR #{other['number']} (branch `{other['headRefName']}`): one build per"
        " issue, so close one of the PRs, or link it with `Part of`"
        for other in found
        if other["number"] != pull["number"]
        for number in sorted(mine & closed(other, repo, loop))
    ]


def problems(issues: list[dict[str, Any]], kinds: dict[str, set[str]] | None) -> list[str]:
    """One line per reason an issue the PR closes waits for the owner or lacks a label of `kinds` (label_names;
    None, without .gatekeeper.yml's `tracker:`, checks no label's shape); empty when none does. A missing
    `approved:spec` is proofs()'s line."""
    if not issues:
        return ["the PR names no issue: it needs a `Closes #<issue>` line for an approved spec"]
    found = []
    for issue in issues:
        labels = names(issue)
        if NEEDS_OWNER in labels:
            found.append(f"#{issue['number']} waits for the owner ({NEEDS_OWNER})")
        if any(label.startswith("wayfinder:") for label in labels):
            # a wayfinder ticket settles a decision: its wayfinder: label is its category, it has no component or
            # size, and no approval records, so its state is the label alone
            if READY not in labels:
                found.append(f"#{issue['number']} lacks `{READY}`: spec it first")
            continue
        if kinds is None:
            continue
        for kind in ("category", "size"):
            allowed = kinds[kind]
            if len(labels & allowed) != 1:
                found.append(
                    f"#{issue['number']} needs exactly one {kind} label ({', '.join(sorted(allowed))}), has {len(labels & allowed)}"
                )
        if not labels & kinds["component"]:
            listed = (
                ", ".join(sorted(kinds["component"]))
                or f"{POLICY}'s `tracker.components` lists none"
            )
            found.append(f"#{issue['number']} needs a component label ({listed})")
    return found


# a PR body's `Impl:` line, the signature of the agent that did the work, and the session part it must carry (#2825):
# `Impl: cc/sonnet-5.5/? · Session: <server>/c/<32-hex session id>`
IMPL = re.compile(r"^[ \t]*Impl:[^\n]*", re.MULTILINE)
IMPL_SESSION = re.compile(
    r"\bSession:[ \t]*https?://[^\s/]+(?:/[^\s/]+)*/c/[0-9a-f]{32}(?![0-9A-Za-z_-])"
)
# the signature, `<harness>/<model>/<effort>` (three non-empty parts, the effort `?` where unknown), and the one session
# link, each validated whole: a token that passes is the token published, never another one of the same line (#4287)
IMPL_SIGNATURE = re.compile(r"[^/\s·]+/[^/\s·]+/[^/\s·]+")
IMPL_LINK = re.compile(r"https?://[^\s/]+(?:/[^\s/]+)*/c/[0-9a-f]{32}")


def valid_session_url(token: str | None) -> bool:
    """The one test of a session link, `<server>/c/<session id>` (a trailing slash allowed), for every reader of one
    (`Impl:`, `Handover:`, `Owner:`, the env): SESSION_LINK_FORM, an http(s) scheme, a host, a port that parses and no
    whitespace, so a link one reader takes and another refuses cannot switch a check off (#4287)."""
    if not token or token != token.strip() or any(c.isspace() for c in token):
        return False
    link = token.rstrip("/")
    if not SESSION_LINK_FORM.fullmatch(link):
        return False
    try:
        parts = urlsplit(link)
        parts.port  # noqa: B018 - raises ValueError for a port that is not one
    except ValueError:
        return False
    return parts.scheme in ("http", "https") and bool(parts.hostname)


IMPL_TOKEN = re.compile(r"\bSession:[ \t]*(\S*)")


def impl_line(pull: dict[str, Any]) -> str | None:
    """The PR body's last `Impl:` line, stripped; None for a body with none."""
    lines = IMPL.findall(QUOTED.sub("", pull.get("body") or ""))
    return lines[-1].strip() if lines else None


def impl_parts(pull: dict[str, Any]) -> tuple[str | None, str | None, int]:
    """The last `Impl:` line's (signature, session link, number of `Session:` tokens): the signature is its first word
    when it has the three parts of IMPL_SIGNATURE, else None; the link is the one `Session:` token when it is whole
    a session link (IMPL_LINK) and the line holds no other, else None."""
    line = impl_line(pull)
    if line is None:
        return None, None, 0
    body = line.split(":", 1)[1].strip()
    word = body.split(None, 1)[0] if body else ""
    signature = word if IMPL_SIGNATURE.fullmatch(word) else None
    tokens = IMPL_TOKEN.findall(body)
    link = tokens[0].rstrip("/") if len(tokens) == 1 else None
    ok = link is not None and IMPL_LINK.fullmatch(link) and valid_session_url(link)
    return signature, link if ok else None, len(tokens)


def impl_session(pull: dict[str, Any]) -> str | None:
    """The session link the PR's `Impl:` line carries, validated whole (impl_parts), else None."""
    return impl_parts(pull)[1]


def owner_url(pull: dict[str, Any]) -> str | None:
    """The link of the PR's newest `Owner:` record (owner_record's), None without one."""
    kept = [n["body"].strip() for n in notes(pull) if n["body"].startswith(OWNER)]
    return kept[-1][len(OWNER) :].strip() or None if kept else None


def handover_session(issues: list[dict[str, Any]]) -> str | None:
    """The session of the newest `Handover:` record still active on `issues`, else None. A handover is active on an
    issue only while it is the newest `Assigned:`, `Handover:` or `Released:` record there (claim_record's epoch): a
    release, or a fresh `Assigned:` after it, ends it. An active one with no `Session:` line gives "", which no
    link is, so it fails closed rather than falling back to the `Impl:` session."""
    kept = []
    for issue in issues:
        if issue.get("state") == "CLOSED":
            continue
        newest = None
        for note in notes(issue):
            if note["body"].strip().startswith((ASSIGNED, HANDOVER, RELEASED)):
                newest = note
        if newest is not None and newest["body"].strip().startswith(HANDOVER):
            found = re.search(r"^Session: (\S+)", machine(newest["body"]), re.MULTILINE)
            kept.append((newest.get("createdAt") or "", found[1] if found else ""))
    return max(kept)[1] if kept else None


def active_lead(pull: dict[str, Any], issues: list[dict[str, Any]]) -> str | None:
    """The session that leads the PR now, resolved once for every check that names it: the newest `Handover:` session
    where a claim was taken over (the earlier lead is stale), else the session of the `Impl:` line. None where no
    link of the right form names one, so a link that fails SESSION_LINK_FORM is never published."""
    handed = handover_session(issues)
    lead = handed if handed is not None else impl_session(pull)
    return lead.rstrip("/") if valid_session_url(lead) and lead else None


# Mergify's merge-queue batch PR: its bot's login and the branch prefix it tests each batch on (#4390)
QUEUE_BATCH_BOT, QUEUE_BATCH_BRANCH = "mergify", "mergify/merge-queue/"


def queue_batch(pull: dict[str, Any]) -> bool:
    """Whether the PR is Mergify's temporary batch PR, keyed on facts nobody else produces: the author is the
    `mergify[bot]` Bot account (a person can't hold a bot's login, so the type is checked too) and the head is this
    repository's own `mergify/merge-queue/` branch (a fork's PR may name any branch). Anything unread fails closed."""
    author = pull.get("author") or {}
    return (
        author.get("__typename") == "Bot"
        and (author.get("login") or "").removesuffix("[bot]").lower() == QUEUE_BATCH_BOT
        and pull.get("isCrossRepository") is False
        and (pull.get("headRefName") or "").startswith(QUEUE_BATCH_BRANCH)
    )


def tracking_exempt(pull: dict[str, Any], loop: str | None) -> bool:
    """Whether the tracking rules (tracking_gaps) leave the PR alone: a bot PR the policy exempts, an exact revert
    (reverts' verified answer, as `check merge` reads it: a `Reverts` line alone exempts nothing), a mechanical pack
    bump, or a merge queue's batch PR (queue_batch), none of which an agent session built. A bot lane names the PR
    whatever its `verifier` asks (laning)."""
    if queue_batch(pull) or laning(pull, loop) is not None or reverts(pull)[0] is not None:
        return True
    return loop is not None and "number" in pull and mechanical(pull, loop) is None


def session_gap(pull: dict[str, Any]) -> list[str]:
    """The `Impl:` line's session part, for a repo that opted into session tracking (session_opted_in): a PR whose
    `Impl:` line names no `Session: <server>/c/<id>`, or names two, is refused. A body with no `Impl:` line is
    tracking_gaps's."""
    if impl_line(pull) is None:
        return []
    _, link, tokens = impl_parts(pull)
    if link is not None:
        return []
    what = "more than one `Session:`" if tokens > 1 else "no session part"
    said = (
        f"PR #{pull['number']}: its `Impl:` line has {what}: end it `Impl: <signature> · Session: "
        "<server>/c/<session id>` (the `AGENT_SIGNATURE` line atop your brief is that line), then run `check build`"
        " with `LOOP_SESSION_URL` set, which writes the PR's `Owner:` record"
    )
    return [said]


def untracked_closed(pull: dict[str, Any], issue: dict[str, Any]) -> bool:
    """Whether the tracking rules skip `issue`: only a closed issue of an already merged PR (a historical check). On an
    open PR every closing issue needs its claim, assignee and field, so a closing reference to an issue closed some
    other way fails closed instead of dropping out of the checks."""
    return issue.get("state") == "CLOSED" and pull.get("state") == "MERGED"


def tracking_gaps(
    pull: dict[str, Any], issues: list[dict[str, Any]], loop: str | None
) -> list[str]:
    """`check session` and `check merge`'s tracking rules for a loop PR (#4287), one line per gap, none for a PR
    tracking_exempt leaves alone. Always: an `Impl:` line with a `<harness>/<model>/<effort>` signature (a body
    without one is never a pass), an active claim record (claim_record) and an assignee on every closing issue, an
    assignee on the PR. Where the policy opts into sessions (session_opted_in): one `Session: <url>` on `Impl:`, and
    the active lead (active_lead) as both the PR's `Owner:` record and each issue's `Session` field."""
    if tracking_exempt(pull, loop):
        return []
    number, found = pull["number"], []
    if impl_line(pull) is None:
        found.append(
            f"PR #{number}: its body has no `Impl:` line: add `Impl: <harness>/<model>/<effort>` (the `AGENT_SIGNATURE`"
            " line atop your brief), so a reader knows which agent built it"
        )
    elif impl_parts(pull)[0] is None:
        found.append(
            f"PR #{number}: its `Impl:` line has no `<harness>/<model>/<effort>` signature: write `Impl: cc/opus/high`"
            " (the `AGENT_SIGNATURE` line atop your brief)"
        )
    sessions = session_opted_in(loop)
    if sessions:
        found += session_gap(pull)
    if not assignees(pull):
        found.append(
            f"PR #{number}: has no assignee: run `check build`, which gives it its issues' assignees"
        )
    for issue in issues:
        if untracked_closed(pull, issue):
            continue
        if claim_record(issue) is None:
            found.append(
                f"#{issue['number']}: has no active claim (an `Assigned:` or `Handover:` record that is not released): run `check build`"
            )
        if not assignees(issue):
            found.append(f"#{issue['number']}: has no assignee: run `check build`")
    if sessions:
        found += session_tracking_gaps(pull, issues)
    return found


def session_tracking_gaps(pull: dict[str, Any], issues: list[dict[str, Any]]) -> list[str]:
    """tracking_gaps's session rules: the PR's `Owner:` record and each issue's `Session` field, read over REST
    (`issue_field_values`), must both be the active lead (active_lead): after a `Handover:` the earlier lead's is
    stale."""
    number, found = pull["number"], []
    owner, lead = owner_url(pull), active_lead(pull, issues)
    if owner is None:
        found.append(
            f"PR #{number}: has no `Owner:` record: run `check build` with `LOOP_SESSION_URL` set"
        )
    if lead is None:
        found.append(
            f"PR #{number}: no active lead: the `Impl:` session or the active `Handover:`'s is not a valid"
            " `<server>/c/<session id>` link, so `Owner:` and the issues' `Session` fields cannot be checked"
        )
    elif owner is not None and owner.rstrip("/") != lead:
        found.append(
            f"PR #{number}: its `Owner:` record names {owner}, not the active lead {lead} (the newest `Handover:`'s"
            " session, else its `Impl:` session)"
        )
    if port("tracker") is not github.tracker:
        return found
    for issue in issues:
        if untracked_closed(pull, issue):
            continue
        try:
            value = rest_issue_field_value(issue["number"], SESSION_FIELD)
        except (subprocess.CalledProcessError, OSError, ValueError, KeyError, TypeError) as exc:
            why = (getattr(exc, "stderr", "") or "").strip() or str(exc)
            found.append(
                f"#{issue['number']}: its `{SESSION_FIELD}` field could not be read ({why})"
            )
            continue
        if not value:
            found.append(
                f"#{issue['number']}: its `{SESSION_FIELD}` field is empty: run `check build` with `LOOP_SESSION_URL` set"
            )
        elif lead and value.rstrip("/") != lead:
            found.append(
                f"#{issue['number']}: its `{SESSION_FIELD}` field holds {value}, not the active lead {lead}"
            )
    return found


def session_report(
    pull: dict[str, Any], issues: list[dict[str, Any]], loop: str | None
) -> dict[str, Any]:
    """`check session --json`'s document: {"pr", "ok", "session_url", "impl", "owner_url", "claimed_issues",
    "missing", "assignees"}. `session_url` is the active lead (active_lead), the one link the document names."""
    missing = tracking_gaps(pull, issues, loop)
    report: dict[str, Any] = {
        "pr": pull["number"],
        "ok": not missing,
        "session_url": active_lead(pull, issues),
        "impl": impl_line(pull),
        "owner_url": owner_url(pull),
        "claimed_issues": [i["number"] for i in issues if claim_record(i) is not None],
        "missing": missing,
        "assignees": sorted(assignees(pull)),
    }
    return report


def no_evidence(pull: dict[str, Any]) -> list[str]:
    """A line when the PR's body has no `## Evidence` section with content: `check merge`'s proof and `check ready`'s."""
    if section(pull["body"] or "", "Evidence").strip():
        return []
    return [f"PR #{pull['number']}: its body has no `## Evidence` section with content"]


def demo_form(pull: dict[str, Any]) -> list[str]:
    """A line when the PR's newest `## Demo` comment by a trusted author, not minimized as outdated, links a video or
    screenshot (a release asset, any URL but a user-attachments one) instead of embedding it, or embeds none; a PR
    with no demo has none. A stranger's demo neither holds nor clears the merge."""
    shown = lambda note: not note.get("isMinimized") and trusted(pull, note)
    demo = headed(pull, "## Demo", shown) if "comments" in pull else None
    if demo is None:
        return []
    urls = URL.findall(demo["body"])
    linked = [url for url in urls if not url.startswith(ATTACHMENT)]
    if not linked and urls:
        return []
    what = f"links {linked[0]}" if linked else "embeds no video or screenshot"
    return [
        (
            f"PR #{pull['number']}: its `## Demo` comment {what}: post the demo with the demo skill's"
            " `scripts/demo.sh`, which embeds each video or screenshot as an attachment that plays inline"
        )
    ]


def proofs(
    point: str,
    pull: dict[str, Any],
    issues: list[dict[str, Any]],
    loop: str | None,
    revert: int | None = None,
) -> list[str]:
    """One line per approval or proof the PR and its issues lack at `point` (build or merge); an exact revert of
    #`revert` names no issue and needs no verdict. Without a policy file (`loop` None) an issue needs only the
    `approved:spec` label; with it, the owner's record and the label, unless a kind `spec.auto` names covers it
    (spec_policy), `spec.auto: true` does (spec_hold), a migration row's approved parent does (row_gap), its `paths`
    term does an issue labelled SCOPED (scoped), or the PR is a mechanical pack bump (mechanical).
    A plan needs them where the `plan` rule asks. What the merge
    waits for is waits()'s."""
    rule, found = settings(loop), []
    # a mechanical pack bump's spec needs no approval: the release it pins was reviewed and tagged (mechanical)
    bump = loop is not None and "number" in pull and mechanical(pull, loop) is None
    for issue in issues:
        labels = names(issue)
        if point == "build" and (line := others(issue)):
            found.append(line)
        if any(label.startswith("wayfinder:") for label in labels):
            continue
        where = f"#{issue['number']}"
        if loop is None:
            if READY not in labels:
                found.append(f"{where} lacks the `{READY}` label")
            continue
        # why a row line or `spec:paths` didn't cover the spec: said only beside a missing approval, since the
        # owner's approval covers the spec whatever the row or the paths say
        # a base with `loop.spec_required: false` (spec_exempt) asks no spec approval, so every issue is covered
        covered = bump or spec_exempt(loop) or policy_covers(pull, issue, loop)
        unrowed, uncovered = None, []
        if not covered and (claimed := row(issue)):
            unrowed = row_gap(pull, issue, claimed, loop)
            covered = unrowed is None
        if not covered and SCOPED in labels:
            why = scoped(pull, issue, loop)
            covered = why is None
            if why:
                uncovered.append(
                    f"{where}: its spec is the owner's to approve, though it carries `{SCOPED}`, since {why}"
                )
        if not covered and unrowed:
            uncovered.append(
                f"{where}: its spec is the owner's to approve, though its body names row"
                f' "{claimed[1]}" of #{claimed[0]}, since {unrowed}'
            )
        if not covered and (
            lacking := approvals(where, issue, "spec", spec_holder(issue), pull, loop)
        ):
            found += uncovered + lacking
        elif (
            (parent := issue.get("parent"))
            and (line := stale_label(parent, "spec"))
            and line not in found
        ):
            found.append(line)
        plan = headed(issue, "## Plan")
        if plan is not None:
            if matches(rule.get("plan", {}), labels, None):
                found += approvals(where, issue, "plan", plan, pull, loop)
        elif "plan" in rule.get("practice", {}):
            found.append(f"{where} has no `## Plan` comment, and one is due")
    if (
        point == "build" and "number" in pull
    ):  # before the PR exists (unopened) there is nothing to compare
        found += duplicates(pull, loop)
        # where a lead hands the PR over, so a wrong keyword is fixed before the PR reaches the landing queue
        if loop is not None:
            found += linked(pull, issues, loop)
    waived, lapsed = incubation(pull, issues, loop) if point == "merge" else (set(), [])
    if point == "merge":
        waived = waived | bot_waives(pull, loop)
    found += lapsed
    if point == "merge":
        found += graduation(pull, issues)
    if "evidence" not in waived:
        found += demo_form(pull)
    if point != "merge":
        return found
    where = f"PR #{pull['number']}"
    if "evidence" not in waived:
        found += no_evidence(pull)
    if loop is not None:
        found += linked(pull, issues, loop)
    if not unowed(pull, loop, revert, waived):
        verdicts = passes(pull)
        found += (unreviewed := reviewed(where, pull, loop, verdicts, issues))
        if not unreviewed and (why := same_family(pull, issues, loop, verdicts)):
            found.append(f"{where}: {why}")
        # only on a verdict that would land, since the verifier's pass is one of the two proofs it reads
        if not unreviewed and (line := rerun_gap(pull, issues, loop)):
            found.append(line)
    threads = pull["reviewThreads"]
    if (threads.get("totalCount") or 0) > len(threads["nodes"]):
        found.append(
            f"{where} has more than {len(threads['nodes'])} review threads: the gate reads one page"
        )
    elif unresolved := sum(not thread["isResolved"] for thread in threads["nodes"]):
        found.append(
            f"{where}: {unresolved} review thread(s) unresolved: fix and reply, or triage, then resolve (github-tracker's github.md, Review trail)"
        )
    found += [
        f"{where}: {(review.get('author') or {}).get('login', 'a reviewer')} requested changes: answer the review"
        for review in pull["latestReviews"]["nodes"]
        if review["state"] == "CHANGES_REQUESTED"
    ]
    return found


def previous_findings(pull: dict[str, Any], number: int) -> list[str]:
    """The findings pass `number` posted on the PR, each as its comment's text (`verdict` heads it `**Verifier (<family>),
    pass <n> · <id>** (<severity>): <title>`), including the body of those on a file outside the diff in the review's
    body. Read from GitHub, so a verifier on any host gets them the way a host one does."""
    mine = re.compile(rf"\**Verifier \([^)]*\), pass {number} · ")
    any_pass = re.compile(r"\**Verifier \([^)]*\), pass \d+ · ")
    found = [
        note["body"].strip()
        for thread in (pull.get("reviewThreads") or {}).get("nodes") or []
        for note in (thread.get("comments") or {}).get("nodes") or []
        if mine.match(note.get("body") or "")
    ]
    for review in (pull.get("reviews") or {}).get("nodes") or []:
        current: list[str] | None = None
        lines = (review.get("body") or "").splitlines()
        for line, fenced in zip(lines, _fenced(lines)):
            if fenced:
                if current is not None:
                    current.append(line)
                continue
            if line.startswith("- ") and any_pass.match(line[2:].strip()):
                if current is not None:
                    found.append("\n".join(current).strip())
                current = [line.strip()[2:]] if mine.match(line[2:].strip()) else None
                continue
            if current is not None:
                if line.strip() == "</details>" or line.strip().startswith(ACCEPTED):
                    found.append("\n".join(current).strip())
                    current = None
                else:
                    current.append(line)
        if current is not None:
            found.append("\n".join(current).strip())
    return found


# a finding's `Mutants:` line, the mutants a fix must kill, which the next delta pass mutates and no others (R2)
MUTANTS = re.compile(r"^Mutants:[ \t]*(\S.*?)[ \t]*$", re.MULTILINE)


def _fenced(lines: list[str]) -> list[bool]:
    """Which of `lines` sit in a closed fenced code block (``` or ~~~), its fence lines included. A fence nothing closes
    quotes nothing, as `QUOTED` has it: its opening line and what follows read as plain text."""
    fenced = [False] * len(lines)
    start = 0
    while start < len(lines):
        opened = re.match(r"^[ \t>]*(`{3,}(?![^\n]*`)|~{3,})", lines[start])
        if opened:
            fence = opened[1]
            closer = re.compile(rf"^[ \t>]*{re.escape(fence[0])}{{{len(fence)},}}[ \t]*$")
            end = next((i for i in range(start + 1, len(lines)) if closer.match(lines[i])), None)
            if end is not None:
                fenced[start : end + 1] = [True] * (end + 1 - start)
                start = end
        start += 1
    return fenced


def _unfenced_lines(text: str) -> list[str]:
    """Lines of `text` outside closed fenced code blocks (``` or ~~~)."""
    lines = text.splitlines()
    return [line for line, fenced in zip(lines, _fenced(lines)) if not fenced]


def _mutant(text: str) -> str:
    """Normalise a mutant name from `Mutants:` or `Mutant:`: strip one pair of wrapping backticks, then whitespace."""
    name = text.strip()
    if len(name) >= 2 and name[0] == "`" and name[-1] == "`" and "`" not in name[1:-1]:
        name = name[1:-1].strip()
    return name


def mutants_listed(texts: list[str]) -> list[str]:
    """The mutants a pass's findings name on `Mutants: <a>; <b>` lines outside code fences, normalised."""
    return [
        name
        for text in texts
        for line in _unfenced_lines(text)
        if (m := MUTANTS.fullmatch(line))
        for raw in m[1].split(";")
        if (name := _mutant(raw))
    ]


# `Caught by:` sources that prove a functional bug by failing test or concrete reproduction (#3616)
_REPRO_SOURCES = frozenset({"repro", "test", "acceptance", "proof"})


def _reproduced_finding(unfenced: list[str]) -> bool:
    """Whether a finding's unfenced lines declare a failing-test or reproduction `Caught by:` source."""
    for line in unfenced:
        if caught := re.fullmatch(r"Caught by:[ \t]*(\S.*?)[ \t]*", line.strip(), re.IGNORECASE):
            sources = {
                tokens[0].strip("`").lower()
                for part in re.split(r"[,/;+]+", caught[1])
                if (tokens := part.strip().strip("`").split())
            }
            if sources & _REPRO_SOURCES:
                return True
    return False


def check_mutants(report: Path, found: list[tuple[str, ...]], prior: list[str]) -> None:
    """On a delta pass a blocker or major's `Mutant: <name>` must be one the previous pass's findings listed for killing
    unless the finding is proved by a failing test or concrete reproduction (`Caught by: repro|test|acceptance|proof`,
    #3616): an un-reproduced survivor of a mutant the prior pass never named is a minor. Refused, naming the fix."""
    allowed = {_mutant(m) for m in prior}
    for name, severity, _path, _at, _title, body in found:
        if severity == "minor":
            continue
        unfenced = _unfenced_lines(body)
        if _reproduced_finding(unfenced):
            continue
        for line in unfenced:
            if (said := re.fullmatch(r"Mutant:[ \t]*(\S.*?)[ \t]*", line.strip())) and (
                _mutant(said[1]) not in allowed
            ):
                raise Refused(
                    f"{report}: {name} names the mutant `{said[1]}`, which the previous pass's `Mutants:` lines don't "
                    f"list ({'; '.join(prior) or 'none'}): a new survivor is a minor unless the finding is reproduced. Rewrite it with "
                    "`Caught by: repro|test|acceptance|proof` (the failing test or command in its `Repro:` or `Evidence:` line), "
                    "or put the mutant, as its path or name alone, on the previous pass's `Mutants:` line"
                )


def passes(pull: dict[str, Any]) -> list[tuple[str, int, dict[str, str]]] | str:
    """The verifier's PR reviews in order, each as its commit, pass number and `VERDICT:`/`SATISFIED:`/`Risk:`/`Scope:`/`Logic change:`/`Harnesses:` lines (`Scope:` and `Harnesses:` read from the visible closing block only,
    since a criteria line may say anything): a body
    starting `Verifier (<family>), pass <n>`, by the PR's author, the account running this or a writer (writer), since
    anyone can review a public repo, and a colleague (or their agent) verifying someone else's PR posts as themself.
    A verifier's newest review on a commit and pass replaces its earlier ones there (kin), since one that parked on a
    question rewrites its verdict in the same pass; a mixed PR's two families both stay. A string names why none can
    be read."""
    reviews = pull["reviews"]
    if (reviews.get("totalCount") or 0) > len(reviews["nodes"]):
        return f"has more than {len(reviews['nodes'])} reviews: the gate reads one page"
    found = [review for review in reviews["nodes"] if PASS.match(review.get("body") or "")]
    # the lines read, plus the heading's family
    trusted = {(pull.get("author") or {}).get("login"), viewer() if found else None} - {None}
    others = {(review.get("author") or {}).get("login") for review in found} - trusted - {None}
    trusted |= {login for login in others if writer(login)}
    read = [
        (
            ((review.get("commit") or {}).get("oid") or "").lower(),
            int(PASS.match(review["body"])[2]),
            {
                "Family": PASS.match(review["body"])[1],
                # the findings' ids and when the review was posted, which a later spec approval that closes them reads
                # (closing)
                "Findings": " ".join(finding_ids(review)),
                "At": review.get("submittedAt") or "",
                **{
                    key.strip(): value.strip()
                    for key, _, value in (
                        line.partition(":") for line in review["body"].splitlines()
                    )
                    if key.strip() in ("VERDICT", "SATISFIED", "Risk", LOGIC, RERUN_LINE)
                },
                **({NOT_RUN: "\n".join(unrun)} if (unrun := not_run(review["body"])) else {}),
                **{
                    key.strip(): value.strip()
                    for key, _, value in (
                        line.partition(":")
                        for line in re.split(
                            r"\r?\n\r?\n", folding.visible(review["body"]).rstrip()
                        )[-1].splitlines()
                    )
                    if key.strip() in ("Scope", HARNESSES_LINE)
                },
            },
        )
        for review in found
        if (review.get("author") or {}).get("login") in trusted
    ]
    keys = [(commit, number, kin(lines["Family"])) for commit, number, lines in read]
    return [entry for i, entry in enumerate(read) if keys[i] not in keys[i + 1 :]]


# a finding as verdict() posts it, in an inline comment or, outside the diff, in the review's body:
# `**<heading> · <id>** (<severity>): <title>`
FOUND = re.compile(r" · (\S+)\*\* \((?:blocker|major|minor)\)")


def finding_ids(review: dict[str, Any]) -> list[str]:
    """The ids of the findings a verifier review posts (verdict): in its inline comments, and in its body for a file
    outside the diff. Read from the review as GitHub returns it, since the body alone holds none of the inline ones."""
    texts = [
        review.get("body") or "",
        *(c["body"] for c in (review.get("comments") or {}).get("nodes", [])),
    ]
    return [found[1] for text in texts for found in FOUND.finditer(text)]


# a spec approval's `Closes:` clause: `<id>[, <id>...] of the pass-<n> verdict on <sha>`, several joined by `;`
CLOSES = re.compile(
    r"(.+?)\s+of\s+the\s+pass-(\d+)\s+verdict\s+on\s+([0-9a-f]{7,40})\b", re.IGNORECASE
)


def closes(record: dict[str, str]) -> list[tuple[str, int, str]]:
    """The (finding id, pass number, commit) triples an `Approved: spec` record's `Closes:` line names."""
    found = []
    for clause in record.get("closes", "").split(";"):
        if match := CLOSES.fullmatch(clause.strip().rstrip(".")):
            ids = [word for word in re.split(r"[\s,]+", match[1]) if word.lower() != "and"]
            found += [(word, int(match[2]), match[3].lower()) for word in ids]
    return found


def closing(
    where: str,
    pull: dict[str, Any],
    issues: list[dict[str, Any]],
    loop: str | None,
    number: int,
    head: str,
    lines: dict[str, str],
    shared: set[str] = frozenset(),  # type: ignore[assignment]
) -> bool:
    """Whether a verdict that is not satisfied (pass `number` on `head`) has only findings a spec approval closes: each
    named by the `Closes:` line of an approver's record of a spec
    linked to the PR, a record of the spec's current text, posted after the verdict by an approver (approver_note),
    since the `By:` line is only what the comment says. A finding id two
    verdicts of the pass share (`shared`) is never closed. The verdict's findings must add up to
    its counts, and a verdict naming a run never made stays open. Prints each finding with the approval that closed it."""
    ids = lines.get("Findings", "").split()
    pair = counts(lines)
    minor = re.search(r"(\d+)\s+minors?\b", lines.get("VERDICT", ""))
    if not ids or pair is None or "Not run" in lines or not lines.get("At"):
        return False
    if shared & set(
        ids
    ):  # an id two verifiers of one pass both used: the approval cannot say which it closes
        return False
    if len(ids) != sum(pair) + int(minor[1] if minor else 0):
        return False
    said: dict[str, str] = {}
    for issue in issues:
        holder = spec_holder(issue)
        issue_said: dict[str, str] = {}
        for note in notes(issue):
            if (
                (withdrawn := parsed_withdrawn(note["body"], "spec")) is not None
                and approver_note(note)
                and withdrawn.get("by") == "owner"
            ):
                issue_said.clear()
                continue
            record = parsed(note["body"], "spec")
            if (
                record is None
                or not approver_note(note)  # the comment's own author, not the `By:` it claims
                or record.get("spec") not in versions(holder)
                or (note.get("createdAt") or "")
                <= lines["At"]  # ISO 8601 in UTC, so it orders as text
                or record.get("by") != "owner"
            ):
                continue
            for found, nth, commit in closes(record):
                if nth == number and head.startswith(commit):
                    issue_said.setdefault(
                        found,
                        f"{record['by']}'s spec approval on #{issue['number']} ({note['createdAt']})",
                    )
        for found, by_text in issue_said.items():
            said.setdefault(found, by_text)
    if not all(found in said for found in ids):
        return False
    for found in ids:
        print(
            f"{where}: {found} of the pass-{number} verdict on {head} is closed by {said[found]}: no new pass"
        )
    return True


NOT_RUN = "Not run"
OWNER_ACTION = re.compile(r"Not run:(.*?),\s*owner action:\s*(\S.*)", re.IGNORECASE)


def not_run(body: str) -> list[str]:
    """The `Not run:` lines of a review's body outside its folded part, each stripped, in order."""
    return [
        line.strip()
        for line in folding.visible(body).splitlines()
        if re.match(r"Not run:(?!\s*none\.?\s*$)", line.strip(), re.IGNORECASE)
    ]


def owner_gap(same: list[dict[str, str]]) -> list[str] | None:
    """The owner's actions a pass waits on, or None: every review of the pass has no blocker or major, says it is not
    satisfied, and its only `Not run:` lines are `Not run: <step>, owner action: <what>` ones (at least one). A
    satisfied pass, a finding, or any other `Not run:` line leaves it unsatisfied as before (#994)."""
    actions: list[str] = []
    for lines in same:
        unrun = lines.get(NOT_RUN, "").splitlines()
        found = [OWNER_ACTION.match(line) for line in unrun]
        if counts(lines) != (0, 0) or held(lines) or not unrun or None in found:
            return None
        actions += [f"{m[1].strip()}: {m[2].strip()}" for m in found if m]
    return actions or None


# Harnesses that host models from more than one family; `kin()` reads the model word instead of the harness (#3618)
MULTI_FAMILY_HARNESSES = frozenset(
    {"agy", "antigravity", "antigravity-native", "agy-native", "agy-cloud", "acp:agy-cloud"}
)


def _model_kin(model: str) -> str:
    """The model family for a model word (`gemini-...` is `gemini`, `claude-...` is `claude`,
    `codex-...` / `gpt-...` is `codex`), or `unknown` when the word names no known family."""
    if not model:
        return "unknown"
    if model == "gemini" or model.startswith("gemini-"):
        return "gemini"
    if (
        model == "claude"
        or model.startswith(("claude-", "opus-", "sonnet-", "haiku-"))
        or model in ("opus", "sonnet", "haiku")
    ):
        return "claude"
    if model in ("codex", "gpt") or model.startswith(("codex-", "gpt-")):
        return "codex"
    return "unknown"


def kin(family: str) -> str:
    """A review heading's verifier family: its harness word (`codex/...` is `codex`), with Claude Code's `cc`
    read as `claude`, and for multi-family harnesses (such as `agy`) the family of its model word (`agy/gemini-...`
    is `gemini`, `agy/claude-...` is `claude`, unknown model stays `unknown`), so one family's reviews group
    whatever harness or model qualifier each names (#3618)."""
    head = re.match(r"[^,\s]*", family.lstrip())[0].lower()  # type: ignore[index]
    parts = head.split("/")
    word = parts[0]
    if word in MULTI_FAMILY_HARNESSES:
        return _model_kin(parts[1] if len(parts) > 1 else "")
    if word in ("cc", "claude", "claude-native", "claude-cloud") or word.startswith("claude-"):
        return "claude"
    if word == "gemini" or word.startswith("gemini-"):
        return "gemini"
    if word == "codex" or word.startswith("codex-"):
        return "codex"
    return word


# A PR that only bumps the engineering pack's pin (#1218): the pack's repository and release tags, the pin files apm
# reads, and a skill file apm vendors (`.agents/skills/<skill>/...`, `.claude/skills/<skill>/...`) from the pack's
# `<virtual_path>/skills/`.
PACK_REPO = "kzarzycki/agent-skills"
PACK_TAG = re.compile(r"engineering-v(\d+)\.(\d+)\.(\d+)(?:-dev|-next)?")
COMMIT_SHA = re.compile(r"[0-9a-f]{40}", re.IGNORECASE)
PIN_FILES = ("apm.yml", "apm.lock.yaml")
VENDORED = re.compile(r"\.[^/]+/skills/(.+)")
# a file apm deploys under a harness root namespaced by its package (`.claude/hooks/<virtual_path>/hooks/x.py`), from
# the pack's `<virtual_path>/`: a package with no skill, such as a hooks-only one (#4419); tag_source() reads it
PACKAGED = re.compile(r"\.[^/]+/[^/]+/([^/]+)/(.+)")


def tag_source(virtual: str, deployed: str) -> str | None:
    """The path in the pack's tag that the package folder `virtual` deploys at `deployed`: a skill file (VENDORED) from
    `<virtual>/skills/`, a package-namespaced file (PACKAGED, its namespace `virtual`) from `<virtual>/`; None for any
    other layout, which no pin bump may then touch."""
    if found := VENDORED.fullmatch(deployed):
        return f"{virtual}/skills/{found[1]}"
    if (found := PACKAGED.fullmatch(deployed)) and found[1] == virtual:
        return f"{virtual}/{found[2]}"
    return None


def harness_word(name: str | None) -> str:
    """The concrete harness (`claude`, `codex`, `agy`) a candidate record entry or verdict heading names by its first
    word (`cc` and `claude-cloud` are Claude Code's, Omnigent's `antigravity-native` agy's), else ''."""
    word = re.match(r"[^/,\s]*", (name or "").strip())[0].lower()  # type: ignore[index]
    if word in ("cc", "claude", "claude-native", "claude-cloud") or word.startswith("claude-"):
        return "claude"
    if word == "codex" or word.startswith("codex-"):
        return "codex"
    if word in MULTI_FAMILY_HARNESSES or word.startswith("agy") or "antigravity" in word:
        return "agy"
    return ""


CANDIDATE_ENTRY = re.compile(r"^([\w.:/\[\]-]+)\s*=\s*([a-z]+)(?:\s*\(([^)]*)\))?$", re.IGNORECASE)
CANDIDATE_STATES = ("selected", "available", "unavailable")


def parse_harness_record(text: str | None) -> tuple[dict[str, tuple[str, str]] | None, str | None]:
    """Parse a verdict's `Harnesses:` value (`codex=unavailable (usage limit); agy/gemini-x=selected; claude=available`),
    each entry a candidate of `agents.verifier` as `<harness>` or `<harness>/<model>`, into
    `({candidate: (state, reason)}, None)`. Returns `(None, None)` when absent or empty, or `(None, error)` when an entry
    is malformed or duplicated, or names a harness other than VERIFIER_HARNESSES or an unknown state."""
    if text is None or not text.strip():
        return None, None
    record: dict[str, tuple[str, str]] = {}
    for part in text.split(";"):
        item = part.strip()
        if not item:
            return None, "empty entry"
        match = CANDIDATE_ENTRY.fullmatch(item)
        if not match:
            return None, f"unparseable entry {item!r}"
        name, state, reason = match[1], match[2].lower(), (match[3] or "").strip()
        if name.split("/", 1)[0].lower() not in VERIFIER_HARNESSES:
            return (
                None,
                f"unknown harness in {name!r}; expected one of {', '.join(VERIFIER_HARNESSES)}",
            )
        if state not in CANDIDATE_STATES:
            return None, f"unknown state {state!r} for {name}"
        if name in record:
            return None, f"duplicate candidate {name!r}"
        record[name] = (state, reason)
    return record, None


def available_other_candidates(
    verdicts_in_pass: list[dict[str, str]],
    author: str | None,
) -> tuple[list[str], bool, str | None]:
    """For a same-family pass under `verifier.same_family: when_unavailable`, check every verdict's `Harnesses:`
    record (the launcher's, from `agents.verifier`'s harness and fallback) and return
    `(available_candidates, has_record, invalid_reason)`:
    - every verdict in `verdicts_in_pass` must carry a valid record, with exactly one candidate `selected`, on the
      verdict's own harness;
    - every other candidate whose model family (kin: `agy/gemini-...` is `gemini`, a bare `agy` is unknown) is not
      the author's must be `unavailable`: one of another or an unknown family that was available holds the pass;
    - and the record must name at least one such candidate: a record of the author's family alone (a repo's own
      `.agents/loop.yml` can name only Claude candidates) shows no other family unavailable, so it holds the pass too."""
    available: list[str] = []
    missing = False
    invalid: str | None = None
    for lines in verdicts_in_pass:
        rec, err = parse_harness_record(lines.get(HARNESSES_LINE))
        if err is not None:
            invalid = invalid or err
            continue
        if rec is None:
            missing = True
            continue
        selected = [name for name, (state, _) in rec.items() if state == "selected"]
        if len(selected) != 1:
            invalid = invalid or f"{len(selected)} candidates are marked `selected`, not one"
            continue
        if harness_word(selected[0]) != harness_word(lines["Family"]):
            invalid = invalid or (
                f"the selected candidate {selected[0]!r} is not the verdict's harness ({lines['Family']})"
            )
            continue
        others = 0
        for name, (state, _) in rec.items():
            family = kin(name)
            if name == selected[0] or not (family in ("", "?", "unknown") or family != author):
                continue
            others += 1
            if state != "unavailable" and name not in available:
                available.append(name)
        if not others:
            invalid = invalid or (
                "it names no candidate of another model family, so none is shown unavailable"
            )
    if available:
        return available, True, invalid
    if invalid is not None:
        return [], True, invalid
    return [], not missing, None


def kindred(family: str, author: str | None) -> bool:
    """Whether a verdict's heading family is the author's own: it names `same-family`, its harness word (kin) is the
    author's (the PR body's last `Impl:` signature, `cc/sonnet-5.5/?` being `claude`), or it names no family
    (`unknown`, `?` or nothing), which can't be told apart from the author's; and any verdict where the author is an
    agent of unknown harness (`Impl: ?/...`). A verdict is independent only when it names a family that is not the
    author's, or when the PR names no agent author (a person's) and it is not marked."""
    if SAME_FAMILY.search(family):
        return True
    word = kin(family)
    return word in ("", "?", "unknown") or author == "?" or word == author


def author_family(pull: dict[str, Any]) -> str | None:
    """The harness word (kin) of the PR body's last `Impl:` signature; `?` for an agent's signature whose harness is
    unknown, which no verdict is shown independent of; None for a body with no `Impl:` line, a person's PR."""
    found = IMPL.findall(QUOTED.sub("", pull.get("body") or ""))
    if not found:
        return None
    signature = found[-1].split(":", 1)[1].split("·")[0].strip().split()
    word = kin(signature[0]) if signature else ""
    return "?" if word in ("", "?", "unknown") else word


def same_family(
    pull: dict[str, Any],
    issues: list[dict[str, Any]],
    loop: str | None,
    verdicts: list[tuple[str, int, dict[str, str]]] | str,
) -> str | None:
    """Why the newest verifier pass, when every verdict in it is the author's own family (kindred), may not land this
    PR, or None: .gatekeeper.yml's `verifier.same_family` (`never`, the default, `low`, `high`, or `when_unavailable`):
    for a risk level, the highest level (LEVELS) at which such a verdict lands; for `when_unavailable`, it lands at any
    risk level only when the verdict's `Harnesses:` record shows every other-family candidate unavailable at verifier
    start (#3132). A pass with a verdict of another family is never held (#609)."""
    terms_ = settings(loop).get("verifier", {})
    limit = terms_.get("same_family", "never")
    if isinstance(verdicts, str) or not verdicts:
        return None
    head = verdicts[-1][0]
    on_head = [(number, lines) for commit, number, lines in verdicts if commit == head]
    last = max(number for number, _ in on_head)
    author = author_family(pull)
    in_pass = [lines for number, lines in on_head if number == last]
    if not all(kindred(lines["Family"], author) for lines in in_pass):
        return None
    if limit == "when_unavailable":
        avail, has_record, invalid = available_other_candidates(in_pass, author)
        if not avail and invalid is None and has_record:
            return None
        if invalid is not None and not avail:
            return (
                "its newest verdict is from the author's own family under `verifier.same_family: when_unavailable`,"
                f" but its `{HARNESSES_LINE}:` record is invalid ({invalid})"
            )
        if not has_record:
            return (
                "its newest verdict is from the author's own family under `verifier.same_family: when_unavailable`,"
                f" but the verdict carries no `{HARNESSES_LINE}:` record showing every other-family candidate harness"
                " was unavailable at verifier start"
            )
        named = ", ".join(avail)
        verb = "was" if len(avail) == 1 else "were"
        noun = "candidate" if len(avail) == 1 else "candidates"
        return (
            "its newest verdict is from the author's own family under `verifier.same_family: when_unavailable`,"
            f" but other-family {noun} {named} {verb} available at verifier start:"
            f" run a verifier on {avail[0].split('/', 1)[0]} (--harness {avail[0].split('/', 1)[0]})"
        )
    found = [level for level, _, _ in terms(pull, issues, loop)]
    level = "critical" if "critical" in found else "high" if found else "low"
    order = (
        "never",
        "low",
        "high",
        "critical",
    )  # a change rates low at the least, so `never` lands none
    if order.index(level) <= order.index(limit):
        return None
    return (
        f"its newest verdict is from the author's own family and the change rates {level}, above"
        f" `verifier.same_family: {limit}`: a verdict of another family first"
        " (or `verifier.same_family: when_unavailable` once every other-family candidate harness is unavailable)"
    )


def pin_target(pull: dict[str, Any]) -> str | None:
    """The released pack tag (PACK_TAG of PACK_REPO) the PR pins, when its diff touches only the pin (PIN_FILES) and
    the pack's vendored skill files, and every vendored file in it equals the tag's byte for byte (by blob SHA, a hash
    of the bytes; a removed one is one the tag lacks, and one main's own lock lists), and so does every file the head's
    lock deploys, in the diff or not, with every skill the tag ships deployed and all its files present (deployed_is_tag); else None. The lock at the head names the target: its pack
    dependency's `resolved_ref`, whose `resolved_commit` must be the tag's commit, with apm.yml pinning that ref; a
    `resolved_ref` that is a full commit SHA names the release tag at that commit (sha_tag); a
    vendored file is one either side's lock lists among the pack's `deployed_files`. The tag is read from the pack's
    repository, never from the PR's tree, which its author controls. Any read that fails, or a file list past the
    one REST gives: None, so main's rule judges, as before."""
    shaped = touched(pull)
    if shaped is not None and (
        not shaped
        or any(
            path not in PIN_FILES and not (VENDORED.fullmatch(path) or PACKAGED.fullmatch(path))
            for path in shaped
        )
    ):
        return None  # most PRs, and one changing nothing: no call beyond the PR node
    try:
        changes = pr_changes(pull["number"])
        total = pull["files"].get("totalCount") or 0
        head = pinned_pack(file_at(pull["headRefOid"], "apm.lock.yaml"))
        if head is None or total > len(changes):
            return None
        ref, commit, packages, deployed = head
        tag = sha_tag(ref) if COMMIT_SHA.fullmatch(ref) else ref
        if tag is None or not PACK_TAG.fullmatch(tag):
            return None
        if not pins(file_at(pull["headRefOid"], "apm.yml"), ref):
            return None
        base = pinned_pack(file_at(pull["baseRefOid"], "apm.lock.yaml"))
        released = tag_tree(PACK_REPO, tag)
        placed = tree(
            pull["headRefOid"]
        )  # one read of the head's tree, for deployed_is_tag() below
    except (
        subprocess.CalledProcessError,
        OSError,
        ValueError,
        KeyError,
        TypeError,
        yaml.YAMLError,
    ):
        return None
    if released is None or placed is None or released[0].lower() != str(commit).lower():
        return None
    files = released[1]
    if not deployed_is_tag(deployed, packages, files, placed):
        return None
    owned = {
        path: v for v, path in (base[3] if base else ())
    }  # main's lock alone controls what a PR may remove
    # deployed path -> the package folder (virtual_path) that ships it; the head's package wins a skill that moved
    vendored = owned | {path: v for v, path in deployed}

    def source(path: str, removed: bool = False) -> str | None:
        virtual = (owned if removed else vendored).get(path)
        return tag_source(virtual, path) if virtual else None

    for change in changes:
        path, status = change["filename"], change.get("status")
        # a rename removes its old path, which must be a vendored file the tag lacks (a pin file is none)
        old = change.get("previous_filename")
        if old and status == "renamed" and ((was := source(old, True)) is None or was in files):
            return None
        if path in PIN_FILES:
            continue
        if (want := source(path, status == "removed")) is None:
            return None
        if status == "removed":
            if want in files:
                return None
        elif want not in files or files[want][1] != change.get("sha"):
            return None
    return tag


def deployed_is_tag(
    deployed: list[tuple[str, str]],
    packages: list[str],
    tagged: dict[str, tuple[str, str]],
    placed: dict[str, tuple[str, str]],
) -> bool:
    """Whether the head's deployed pack files, in the diff or not, are the tag's: every file under a `deployed_files`
    entry that maps to the pack (VENDORED) is in the tag at the same blob SHA, each such entry names a file in the
    head's tree, and every file the tag ships for those skills is in the head's tree under the entry's root and
    covered by an entry (a skill the tag ships that no entry deploys fails; a `skills/<name>/` folder with no SKILL.md,
    such as a package's script-only forwarders, is no skill, so apm deploys none of it and the lock need not:
    #4445). `deployed` is pinned_pack()'s
    (package folder, entry) pairs and `packages` its resolved package folders, each checked for completeness even
    when it has no entries (a lock that empties a package's `deployed_files` fails): the pack's skills live in the tag under the folder of the package that deploys
    them (`engineering/`, `loop/`, `gatekeeper/`...), so each entry is read against its own package's folder, and a
    package the lock does not list is none of the check's concern. `tagged` is tag_tree()'s files, `placed` tree()'s.
    A package-namespaced entry (PACKAGED: a hooks-only package's `.claude/hooks/<package>/...`, which has no SKILL.md)
    is read the same way against `<package>/` in the tag (tag_source), with no completeness check, since apm
    deploys only the files its manifests name there (#4419). Any other entry is none of the pack's files and is
    skipped."""
    for virtual, entry in deployed:
        if VENDORED.fullmatch(entry) or tag_source(virtual, entry) is None:
            continue
        here = [p for p in placed if p == entry or p.startswith(f"{entry}/")]
        if not here or any(
            (want := tag_source(virtual, path)) not in tagged or tagged[want][1] != placed[path][1]
            for path in here
        ):
            return False
    entries = [(v, d, found) for v, d in deployed if (found := VENDORED.fullmatch(d))]
    roots: dict[
        tuple[str, str], set[str]
    ] = {}  # (package, skill) -> the roots (`.claude`, `.agents`) the lock deploys it under
    for virtual, entry, found in entries:
        root = entry[: found.start(1) - len("/skills/")]
        roots.setdefault((virtual, found[1].split("/")[0]), set()).add(root)
        here = [p for p in placed if p == entry or p.startswith(f"{entry}/")]
        if not here:
            return False
        for path in here:
            want = f"{virtual}/skills/{path[len(root) + len('/skills/') :]}"
            if want not in tagged or tagged[want][1] != placed[path][1]:
                return False
    for virtual in dict.fromkeys(packages):
        prefix = f"{virtual}/skills/"
        for want in tagged:
            if not want.startswith(prefix):
                continue
            skill, _, rest = want.removeprefix(prefix).partition("/")
            if not rest:
                continue
            if (virtual, skill) not in roots:
                if f"{prefix}{skill}/SKILL.md" not in tagged:
                    continue  # a folder with no SKILL.md is no skill, so apm deploys none of it (#4445)
                return False  # a skill the tag ships and the lock does not deploy
            for root in roots[virtual, skill]:
                path = f"{root}/skills/{skill}/{rest}"
                covered = any(path == d or path.startswith(f"{d}/") for _, d, _ in entries)
                if path not in placed or not covered:
                    return False
    return True


def sha_tag(sha: str) -> str | None:
    """The release tag (PACK_TAG) of PACK_REPO whose commit is `sha`, the highest version when several are (stable
    above `-dev`/`-next` on the same version), or None when none is: one read of the pack's tag list."""
    found = [
        (
            tuple(int(part) for part in match.groups()),
            not name.endswith(("-dev", "-next")),
            name,
        )
        for name, commit in repo_tags(PACK_REPO).items()
        if (match := PACK_TAG.fullmatch(name)) and commit.lower() == sha.lower()
    ]
    return max(found)[2] if found else None


def pinned_pack(
    lock: str | None,
) -> tuple[str, str, list[str], list[tuple[str, str]]] | None:
    """The pack's (resolved_ref, resolved_commit, packages, deployed) in an apm.lock.yaml's text, or None when it has no
    dependency on the pack from GitHub. The `engineering` dependency names the pin; `deployed` is the
    (virtual_path, deployed_files entry) pairs of it and of every other package of the pack's repository the lock
    resolves at that same commit (`loop`, `gatekeeper`, `omnigent`... deploy their skills through their own
    entries, never `engineering`'s), since the tag's tree holds each under its own folder. A package at another
    commit is another pin's, and is left out."""
    data = yaml.safe_load(lock) if lock else None
    if data is not None and not isinstance(data, dict):
        raise ValueError("apm.lock.yaml is not a mapping")
    deps = [
        dep
        for dep in (data or {}).get("dependencies") or []
        if isinstance(dep, dict)
        and dep.get("repo_url") == PACK_REPO
        and dep.get("host", "github.com") == "github.com"
        and isinstance(dep.get("virtual_path"), str)
    ]
    for dep in deps:
        if dep["virtual_path"] != "engineering":
            continue
        ref, commit = dep.get("resolved_ref"), dep.get("resolved_commit")
        if isinstance(ref, str) and isinstance(commit, str):
            same = [o for o in deps if str(o.get("resolved_commit")).lower() == commit.lower()]
            return (
                ref,
                commit,
                [other["virtual_path"] for other in same],
                [
                    (other["virtual_path"], str(path))
                    for other in same
                    for path in other.get("deployed_files") or []
                ],
            )
    return None


def pins(manifest: str | None, tag: str) -> bool:
    """Whether an apm.yml's text pins the pack at `tag`: `{git: <repo>/engineering, ref: <tag>}` or
    `<repo>/engineering#<tag>` among its apm dependencies."""
    data = yaml.safe_load(manifest) if manifest else None
    deps = data.get("dependencies") if isinstance(data, dict) else data
    if deps is not None and not isinstance(deps, dict):
        raise ValueError("apm.yml is not a mapping")
    entries = (deps or {}).get("apm") or []
    want = f"{PACK_REPO}/engineering"
    return any(
        entry == f"{want}#{tag}"
        or (isinstance(entry, dict) and entry.get("git") == want and entry.get("ref") == tag)
        for entry in entries
    )


def counts(lines: dict[str, str]) -> tuple[int, int] | None:
    """A verdict's blocker and major counts; None when its `VERDICT:` line lacks one."""
    found = [
        re.search(rf"(\d+)\s+{kind}s?\b", lines.get("VERDICT", "")) for kind in ("blocker", "major")
    ]
    return None if None in found else (int(found[0][1]), int(found[1][1]))


def held(lines: dict[str, str]) -> bool:
    """Whether a verdict is satisfied with no blocker or major open."""
    return lines.get("SATISFIED", "").lower().split()[:1] == ["yes"] and counts(lines) == (0, 0)


def over_cap(pull: dict[str, Any], number: int, loop: str | None) -> str | None:
    """Why pass `number` may not start: past the cap's one pass (the lead's fix-the-open-items option), it needs the lead's
    `Cap: #<issue>` line in the PR body (the issue the follow-up or the owner's exception lives in), else it runs on."""
    if number <= cap(loop) + 1 or CAP_DECISION.search(QUOTED.sub("", pull.get("body") or "")):
        return None
    return (
        f"pass {number} is past the cap ({cap(loop)}) plus its one scoped pass: the PR body needs a `Cap: #<issue>` line "
        "(the follow-up for the open findings, or the owner's exception), else park or close it (SKILL.md, The cap)"
    )


# a blocker or major's sibling the verifier didn't run (the verifier role, Siblings): `Sibling: <case>: not run`, optionally `: <reason>`
UNRUN_SIBLING = re.compile(
    r"^Siblings?:(?:.*:)?\s*[`*_]*not run(?![-\w])(?::?[^:]*)$", re.IGNORECASE
)


def check_siblings(report: Path, found: list[tuple[str, ...]], lines: list[str]) -> None:
    """A blocker or major with a sibling `not run` is refused unless the report's `Budget:` line says why the pass
    stopped short, since a class left unchecked costs the next pass a case."""
    if any(re.match(r"Budget:[ \t]*\S", line) for line in lines):
        return
    for name, severity, _path, _at, _title, body in found:
        if severity != "minor" and any(
            UNRUN_SIBLING.match(line.strip()) for line in body.splitlines()
        ):
            raise Refused(
                f"{report}: {name} is a {severity} with a sibling `not run`: run it before the verdict, or say on a "
                "`Budget: <why>` line why the pass stopped (the verifier role, Siblings)"
            )


def cap(loop: str | None) -> int:
    """The project's cap: .gatekeeper.yml's `cap` setting, else this skill's SKILL.md's default."""
    if (own := settings(loop).get("cap")) is not None:
        return own
    skill = Path(__file__).resolve().parents[1] / "SKILL.md"
    found = CAP_DEFAULT.search(skill.read_text())
    if found is None:
        raise Refused(
            "the gatekeeper skill's SKILL.md § The cap names no default (`The cap is <n> passes`)"
        )
    return int(found[1])


def reviewed(
    where: str,
    pull: dict[str, Any],
    loop: str | None,
    verdicts: list[tuple[str, int, dict[str, str]]] | str | None = None,
    issues: list[dict[str, Any]] | None = None,
) -> list[str]:
    """One line per reason the verifier's PR reviews (passes) let nothing land: the newest pass is not on the head,
    since every commit after a verdict needs one of its own, unless the head carries that commit's proofs (carried: on
    the same tree, or when every commit since only takes the base in with no hand edit, a clean merge of the base or a clean
    rebase (catch_up), with no setting needed; it prints the proof's line when it carries and nothing when it doesn't,
    so a head that doesn't needs a verdict of its own), or on its commit the highest pass (a mixed PR's two
    verifiers share one, and a later pass on the same commit supersedes an earlier one) is not satisfied, or has a
    blocker or a major open; majors or minors with no blocker at the cap or later pass once the PR body records the
    lead's decision (CAP_DECISION). A triage or comment is no verdict. An allow-listed bot's lock- or manifest-only PR
    needs none (exempt). A verdict that is not satisfied lands when a spec approval newer than it closes each of its
    findings by name (closing): the spec was missing a line and the code is right, so no new pass runs.
    `verdicts` is passes()'s, when the caller has read it; `issues` the PR's linked ones, which hold those approvals."""
    verdicts = passes(pull) if verdicts is None else verdicts
    if isinstance(verdicts, str):
        return [f"{where} {verdicts}"]
    if not verdicts:
        return [f"{where}: no verifier review posted (approvals.py verdict)"]
    head = verdicts[-1][0]
    on_head = [(number, lines) for commit, number, lines in verdicts if commit == head]
    last = max(number for number, _ in on_head)
    same = [lines for number, lines in on_head if number == last]
    if not head or any(counts(lines) is None or "SATISFIED" not in lines for lines in same):
        return [
            f"{where}: a verifier review lacks its commit, or a `VERDICT:` or `SATISFIED:` line (approvals.py verdict)"
        ]
    pairs = [pair for pair in map(counts, same) if pair is not None]
    blocker, major = sum(pair[0] for pair in pairs), sum(pair[1] for pair in pairs)
    minor = sum(
        int(found[1])
        for lines in same
        if (found := re.search(r"(\d+)\s+minors?\b", lines["VERDICT"]))
    )
    # at the cap the lead decides: majors or minors filed as a follow-up (CAP_DECISION) land on this verdict, since a
    # verifier writes `SATISFIED: no` for any open finding; a blocker never does, nothing open is no decision, and a
    # verdict naming a run never made (`Not run:`, an acceptance line not run) stays unsatisfied
    decided = (
        not blocker
        and (major or minor)
        and not any("Not run" in lines for lines in same)
        and last >= cap(loop)
        and CAP_DECISION.search(QUOTED.sub("", pull.get("body") or "")) is not None
    )
    found = []
    if pull["headRefOid"].lower() != head and not carries(where, pull, loop, head):
        found.append(
            f"{where}: the newest verifier review is on {head}, not on the head {pull['headRefOid']}:"
            " every commit after a verdict needs a verdict of its own"
        )
    if decided:
        return found
    # a not-satisfied verdict whose every finding a newer spec approval names lands without another pass
    ids = [word for lines in same for word in lines.get("Findings", "").split()]
    shared = {word for word in ids if ids.count(word) > 1}
    if issues and all(
        held(lines) or closing(where, pull, issues, loop, last, head, lines, shared)
        for lines in same
    ):
        return found
    if any(lines["SATISFIED"].lower().split()[:1] != ["yes"] for lines in same) and not owner_gap(
        same
    ):
        found.append(f"{where}: a verifier review on {head} is not satisfied: fix and verify again")
    if blocker or major:
        found.append(
            f"{where}: the verifier reviews on {head} have {blocker} blocker and {major} major open: fix and verify again"
        )
    return found


def waits(
    pull: dict[str, Any],
    issues: list[dict[str, Any]],
    loop: str | None,
    pushed: Callable[[dict[str, Any]], str | None] | None = None,
    checks: list[str] | None = None,
) -> list[str]:
    """One line per thing the merge waits for: ran()'s checks (`checks`, when the caller read them), and the owner's go
    (owner_waits)."""
    return (ran(pull, loop) if checks is None else checks) + owner_waits(pull, issues, loop, pushed)


def spec_exempt(loop: str | None) -> bool:
    """Whether the policy (as it applies to the PR's base, targeted) sets `loop.spec_required: false` (#4240): a PR
    into that base needs no approved spec, nor an issue to hold one, while every other merge gate (CI and the gate
    record, risk and path rules, the verifier's pass, threads, sign-off, tracking) holds it as it holds any PR."""
    return settings(loop).get("spec_required", True) is False


def opted_out(loop: str | None) -> bool:
    """Whether the policy sets `loop.required: false`: a PR with no loop trail may pass (the default holds it)."""
    return settings(loop).get("required", True) is False


# the variable Claude Code sets to `true` in a cloud session's VM, where the checkout's signing key is the session's own
CLOUD = "CLAUDE_CODE_REMOTE"
# the config every git command takes during a cloud land (placed): sign and verify a squash with the landing key, through
# ssh-keygen itself rather than the VM's signing program, which signs with the session's key
SIGNING: list[str] = []


# a signed land runs ssh-keygen to read the key and to sign and verify each squash
NO_KEYGEN = "land with `land.signed_squash_to` needs `ssh-keygen` (the OpenSSH client), which is not installed: install it"


def in_cloud() -> bool:
    return os.environ.get(CLOUD) == "true"


def listed(public: str, signers: Path) -> bool:
    """Whether the public key `public` (`<type> <base64> [comment]`) is a line of the allowed signers file."""
    key = public.split()[:2]
    lines = signers.read_text().splitlines()
    return len(key) == 2 and any(
        fields[i : i + 2] == key
        for line in lines
        if not line.lstrip().startswith("#")
        for fields in [line.split()]
        for i in range(len(fields) - 1)
    )


def armoured(value: str) -> str:
    """A signing key as ssh-keygen reads it: literal `\\n` as newlines, and a value with no `-----BEGIN` line, which
    a one-line environment variable leaves, as its base64 in OpenSSH armour at 70 characters a line."""
    value = value.replace("\\n", "\n")
    if "-----BEGIN" in value:
        return value
    body = "".join(value.split())
    lines = [body[i : i + 70] for i in range(0, len(body), 70)]
    return "\n".join(
        # pragma: allowlist nextline secret
        ["-----BEGIN OPENSSH PRIVATE KEY-----", *lines, "-----END OPENSSH PRIVATE KEY-----"]
    )


# the clearance a land drops where a queue merges and nothing runs on the host (placed, #4493): `env:loop-work` keeps
# local loop work off a production host, and a forge-only land does none
FORGE_ONLY_DROPS = ("env:loop-work",)


@contextlib.contextmanager
def placed(loop: str | None, queue: bool = False) -> Any:
    """Refuse a land where the policy's `land.needs` (default none) names a capability tag the place it runs doesn't offer
    (require_offers), before any PR is read. A land a queue merges (`queue`: GitHub's or Mergify's) with no `pre_land`
    runs nothing on the host but forge calls, so it needs no `env:loop-work` (FORGE_ONLY_DROPS, #4493); every other need
    still holds, and a local merge or a `pre_land` keeps it.
    A cloud session (CLOUD) on a base without GitHub's merge queue (`queue`, which merges and signs each PR itself) and
    without `land.signed_squash_to` holds no key: GitHub's merge, over REST there, signs with GitHub's key. With
    `land.signed_squash_to` refuse a land with no `ssh-keygen` installed, and one whose `signing_key_env` variable is
    unset, empty or holds a key the allowed signers lack; else hold that key (armoured(), if a one-line variable stripped its armour) in a mode-0600 file in
    a fresh temporary directory, removed whatever happens, and sign each squash with it (SIGNING). The key and the variable's value are never printed."""
    global SIGNING
    land, cloud = settings(loop).get("land"), in_cloud()
    needs = (land or {}).get("needs", [])
    if queue and not settings(loop).get("pre_land"):
        needs = [tag for tag in needs if tag not in FORGE_ONLY_DROPS]
    require_offers("land", needs)
    # a cloud land without `signed_squash_to` merges over REST, which GitHub signs: no key is held
    if not cloud or queue or not (land or {}).get("signed_squash_to"):
        yield
        return
    if not shutil.which("ssh-keygen"):
        raise Refused(NO_KEYGEN)
    name = land.get("signing_key_env")
    if not name:
        raise Refused(
            "land in a cloud session signs with the key in the variable .gatekeeper.yml's `land.signing_key_env` names,"
            " and it names none"
        )
    key = os.environ.get(name)
    if key is None:
        raise Refused(f"the variable {name} (.gatekeeper.yml's `land.signing_key_env`) is not set")
    if not key.strip():
        raise Refused(f"the variable {name} (.gatekeeper.yml's `land.signing_key_env`) is empty")
    signers = Path(land["allowed_signers"]).expanduser()
    if not signers.is_file():
        raise Refused(f"no allowed signers file at {signers}")
    folder = Path(tempfile.mkdtemp(prefix="land-key-"))
    try:
        file, key = folder / "key", armoured(key)
        with os.fdopen(os.open(file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as out:
            out.write(key if key.endswith("\n") else key + "\n")
        public = subprocess.run(
            ["ssh-keygen", "-y", "-P", "", "-f", str(file)],
            capture_output=True,
            text=True,
            check=False,
            stdin=subprocess.DEVNULL,
        )
        # ssh-keygen's error is not repeated: it is about the key, which stays unprinted
        if public.returncode:
            raise Refused(
                f"the variable {name} (.gatekeeper.yml's `land.signing_key_env`) holds no SSH private key without a"
                " passphrase"
            )
        if not listed(public.stdout, signers):
            raise Refused(
                f"the key in the variable {name} (.gatekeeper.yml's `land.signing_key_env`) is not in {signers}: add its"
                " public key there"
            )
        SIGNING = [
            *("-c", "gpg.format=ssh"),
            *("-c", f"user.signingkey={file}"),
            *("-c", "gpg.ssh.program=ssh-keygen"),
        ]
        try:
            yield
        finally:
            SIGNING = []
    finally:
        shutil.rmtree(folder, ignore_errors=True)


def signed(loop: str | None) -> tuple[str, Path] | None:
    """.gatekeeper.yml's `land` section as (branch, signers), None without one."""
    land = settings(loop).get("land") or {}
    if "signed_squash_to" not in land:
        return None
    return (land["signed_squash_to"], Path(land["allowed_signers"]).expanduser())


def merge_method(pull: dict[str, Any], loop: str | None) -> str:
    """How land merges the PR: `merge` (a merge commit, which keeps the head's ancestry) when its head branch matches
    a pattern of .gatekeeper.yml's `land.merge_commit_heads`, else `squash`. A match with `land.signed_squash_to` set is
    Refused, since a signed squash has no merge-commit form."""
    patterns = (settings(loop).get("land") or {}).get("merge_commit_heads", [])
    head = pull["headRefName"]
    if not any(fnmatch.fnmatchcase(head, pattern) for pattern in patterns):
        return "squash"
    if signed(loop):
        raise Refused(
            f"PR #{pull['number']}'s head `{head}` matches `land.merge_commit_heads`, but `land.signed_squash_to` is"
            " set, and a signed squash has no merge-commit form: unset one of the two keys"
        )
    return "merge"


def unsignable(pull: dict[str, Any], branch: str, signers: Path) -> str | None:
    """Why this checkout can't land the PR as a signed squash, checked before the PR is touched."""
    where = f"PR #{pull['number']}"
    if pull["isCrossRepository"]:
        return f"{where} comes from another repository: its branch isn't ours to push, push it to {pull['baseRepository']['nameWithOwner']} first"
    if pull["baseRefName"] != branch:
        return f"{where} targets {pull['baseRefName']}, but the policy lands signed squashes only to {branch}"
    if pull["autoMergeRequest"] is not None or pull["isInMergeQueue"]:
        return f"{where}: auto-merge or the merge queue would merge it with GitHub's signature: turn it off"
    # REST can't say whether a PR is queued, nor whether classic branch protection requires a queue (required_checks()
    # reports only a ruleset's): a cloud session, where only REST answers, takes the project's word in .gatekeeper.yml
    if pull["isInMergeQueue"] is None and not (
        in_cloud() and settings(project()[1]).get("land", {}).get("merge_queue") is False
    ):
        return (
            f"{where}: GitHub's REST API doesn't say whether it is in a merge queue, which would merge it with GitHub's"
            " signature: land it where GraphQL answers, or, where the base requires no merge queue, say so with"
            " `merge_queue: false` in .gatekeeper.yml's `land` section"
        )
    # the URL as configured, before any `insteadOf` rewrite
    origin = subprocess.run(
        ["git", "config", "--get", f"remote.{forge()}.url"],
        capture_output=True,
        text=True,
        check=False,
    )
    if github_repo(origin.stdout.strip()) != pull["baseRepository"]["nameWithOwner"].lower():
        return f"this checkout's `{forge()}` is not {pull['baseRepository']['nameWithOwner']}, where {where} lives"
    # with SIGNING, as the land signs: a cloud land's own key over the VM's
    config = subprocess.run(
        ["git", *SIGNING, "config", "--get", "user.signingkey"],
        capture_output=True,
        text=True,
        check=False,
    )
    gpg = subprocess.run(
        ["git", *SIGNING, "config", "--get", "gpg.format"],
        capture_output=True,
        text=True,
        check=False,
    )
    if not config.stdout.strip() or gpg.stdout.strip() != "ssh":
        return "this checkout signs no commits with an SSH key: set `gpg.format ssh` and `user.signingkey`"
    if not signers.is_file():
        return f"no allowed signers file at {signers}"
    return None


def signed_squash(pull: dict[str, Any], signers: Path, onto: tuple[str, str] | None = None) -> str:
    """Squash the PR's head onto its base here, signed with this checkout's key and checked against `signers`, then
    push it to the PR's branch and fast-forward the base to it: GitHub marks a PR merged once its head is in the
    base. The head must be the one the proofs judged and contain the base's tip, so the squash undoes nothing; with
    `onto` (a commit and a tree, from land's batch), the base's tip must be that commit and the squash holds that
    tree, the head merged into the batch."""
    if not shutil.which("ssh-keygen"):
        raise Refused(NO_KEYGEN)
    pr, base, branch, head = (
        pull["number"],
        pull["baseRefName"],
        pull["headRefName"],
        pull["headRefOid"],
    )
    git("fetch", "-q", forge(), f"+refs/heads/{base}:refs/remotes/{forge()}/{base}")
    git(
        "fetch", "-q", forge(), f"refs/pull/{pr}/head"
    )  # alone: FETCH_HEAD names the first ref fetched
    if git("rev-parse", "FETCH_HEAD").strip() != head:
        raise Refused(f"PR #{pr}'s head moved past {head}: run land again")
    tip = git("rev-parse", f"refs/remotes/{forge()}/{base}").strip()
    if onto is not None:
        if tip != onto[0]:
            raise Refused(
                f"PR #{pr}: {base} moved to {tip} since the batch was merged onto {onto[0]}: land again"
            )
        tree = onto[1]
    elif subprocess.run(["git", "merge-base", "--is-ancestor", tip, head], check=False).returncode:
        raise Refused(
            f"PR #{pr} does not contain {base}'s head {tip}: merge {forge()}/{base} in, rerun the gates, get a"
            " verdict on the merge, then land again"
        )
    else:
        tree = git("rev-parse", f"{head}^{{tree}}").strip()
    try:
        commit = git("commit-tree", "-S", "-p", tip, "-m", f"{pull['title']} (#{pr})", tree).strip()
        git("-c", f"gpg.ssh.allowedSignersFile={signers}", "verify-commit", commit)
    except subprocess.CalledProcessError as exc:
        raise Refused(
            f"PR #{pr}: the squash is not signed by a key in {signers}: {' '.join(exc.stderr.split())}"
        ) from exc
    # the PR's branch first, pinned to the head the gates checked: GitHub marks the PR merged only when its head is
    # already the PR's branch as the base reaches it (one atomic push of both leaves the PR closed instead)
    git(
        "push",
        "-q",
        f"--force-with-lease=refs/heads/{branch}:{head}",
        forge(),
        f"{commit}:refs/heads/{branch}",
    )
    try:
        git(
            "push",
            "-q",
            f"--force-with-lease=refs/heads/{base}:{tip}",
            forge(),
            f"{commit}:refs/heads/{base}",
        )
    except subprocess.CalledProcessError as exc:
        # a base that moved meanwhile, or refused the push: put the PR's branch back on the checked head, leased to
        # the squash so a push to the branch since then stays
        git(
            "push",
            "-q",
            f"--force-with-lease=refs/heads/{branch}:{commit}",
            forge(),
            f"{head}:refs/heads/{branch}",
        )
        raise Refused(
            f"PR #{pr}: {base} refused the squash, so {branch} is back at {head}: {' '.join(exc.stderr.split())}"
        ) from exc
    return commit


def outside(pull: dict[str, Any], loop: str | None) -> str | None:
    """Why the PR is outside the loop, or None when it left a loop trail or .gatekeeper.yml lacks `required: false`. A trail
    is what the loop itself leaves: a verifier review (passes), or on the PR or an issue it links a claim, an
    `Approved: spec` or `Approved: plan` record or a `loop:*` label (trailed); and a `Reverts #<n>` line or a bot PR
    .gatekeeper.yml exempts keep a PR in the loop too. A bare `approved:spec` label is no trail, since a team may use it
    as its own approval whether or not the loop builds (#3218); a spec a policy covers is none either, since under
    `spec.auto: true` every issue is covered, so a person who opted out could never link one."""
    if not opted_out(loop):
        return None
    found = passes(pull)
    if (isinstance(found, str) or found) or laning(pull, loop) is not None:
        return None
    if REVERTS.search(QUOTED.sub("", pull["body"] or "")):
        return None
    if any(trailed(node) for node in (pull, *closing_issues(pull))):
        return None
    return (
        f"PR #{pull['number']} is outside the loop ({source(loop)} `required: false`, no verifier review, claim,"
        " approval record, loop label, revert or bot exemption): land refuses it, and its author merges it"
    )


def trailed(node: dict[str, Any]) -> bool:
    """Whether a PR or issue carries a loop trail of its own (outside): a `loop:*` label, an `Approved: spec|plan`
    record (records), or a claim (an `Assigned:` or `Handover:` record, claim() and claim_verb's)."""
    return (
        any(name.startswith("loop:") for name in names(node))
        or bool(records(node, "spec") or records(node, "plan"))
        or any(
            note["body"].strip().startswith((ASSIGNED, HANDOVER)) and not is_bot(note.get("author"))
            for note in notes(node)
        )
    )


def outside_holds(pull: dict[str, Any], loop: str | None) -> list[str]:
    """What holds a PR outside the loop (outside) at `check merge`: a risk term (terms: `risk:high`, a risk rule's
    `paths`, `labels` or `always`, a critical path) until a person adds `approved:merge` after the head's last push
    (merge_label_gap), since the team's risk rules hold a person's PR too and people don't run `approve merge`.
    None: `check merge` exits OUTSIDE."""
    term = next(terms(pull, closing_issues(pull), loop), None)
    if term is None:
        return []
    held = (
        f"PR #{pull['number']} is outside the loop, but {term[2]}, so it waits for"
        f" `{MERGE_LABEL}`, added by a person after its head's last push"
    )
    if MERGE_LABEL not in names(pull):
        return [held]
    gap = merge_label_gap(pull)
    return [held, gap] if gap else []


def listed_checks(loop: str | None) -> set[str]:
    """The check names `loop.required_checks` lists (#3023): checks that must be green on the head whether or not the
    forge requires them, since a base with no branch protection or rules (a free plan's 403 reads as none) would
    otherwise hold a merge on no CI check. The forge's own required checks stay the authority and the list adds to
    them: a name both name is one check, and the loop's own statuses (OWN) are never listed."""
    return {str(name) for name in settings(loop).get("required_checks") or ()} - OWN


def ran(pull: dict[str, Any], loop: str | None = None) -> list[str]:
    """One line per check the merge waits for on the head: ci()'s lines for the checks the base branch requires but the
    loop's own statuses (OWN), since GitHub merges nothing without them. A base that requires none waits for nothing:
    no aggregate `check`, and no local-ci pass, since the verifier's record is the merge's proof and no gate runs
    between it and the merge (#1872)."""
    # the approvals status is check merge's own output: waiting for it never ends
    required = (required_checks(pull["baseRefName"]) - OWN) | listed_checks(loop)
    return ci(f"PR #{pull['number']}", pull, required) if required else []


def merge_base_of(base: str, head: str) -> str | None:
    """`git merge-base origin/<base> <head>`, origin's `base` fetched first, else None where git can't answer."""
    with contextlib.suppress(subprocess.CalledProcessError, OSError):
        git(
            "fetch", "-q", "--no-tags", forge(), f"+refs/heads/{base}:refs/remotes/{forge()}/{base}"
        )
    with contextlib.suppress(subprocess.CalledProcessError, OSError):
        return git("merge-base", f"{forge()}/{base}", head).strip()
    return None


def trusted(pull: dict[str, Any], note: dict[str, Any], author: bool = True) -> bool:
    """Whether a proof comment's author counts: the account running this, a writer (writer), and with `author` the
    PR's author, as passes() reads verifier reviews, since anyone can comment on a public repo."""
    login = (note.get("author") or {}).get("login")
    if login is None:
        return False
    if author and login == (pull.get("author") or {}).get("login"):
        return True
    return login == viewer() or writer(login)


def approver_note(note: dict[str, Any]) -> bool:
    """Whether a comment's own author counts (is_approver), whatever `By:` it says."""
    return is_approver(note.get("author"))


def merged(first: str, second: str) -> tuple[str, str] | str:
    """The tree `git merge-tree --write-tree` makes of commits `first` and `second`, so a merge with that tree resolved
    no conflict and added nothing; a string names why not. Fail-closed: a git error is a why, never a carry."""
    try:
        clean = subprocess.run(
            ["git", "merge-tree", "--write-tree", first, second],
            capture_output=True,
            text=True,
            check=False,
        )
        if clean.returncode or not clean.stdout.split():
            return f"{first} and {second} conflict"
        return clean.stdout.split()[0], ""
    except (subprocess.CalledProcessError, OSError) as exc:
        return f"git failed reading the merge of {first} and {second}: {exc}"


def carried(
    pull: dict[str, Any], loop: str | None, verified: str
) -> tuple[str, list[str]] | str | None:
    """`verified`, the newest verdict's commit, with the line saying why, when the PR's head carries its verdict: the
    head holds `verified`'s tree (same_tree), or only takes the base in since (catch_up). None otherwise."""
    if tree := same_tree(pull["headRefOid"], verified):
        return verified, [same_tree_line(verified, tree)]
    proof = catch_up(pull, verified)
    return (
        (verified, [f"verdict on {verified} carried to {pull['headRefOid']}: {proof}"])
        if proof
        else None
    )


def same_tree(head: str, old: str) -> str | None:
    """The tree `head` and `old` both hold (tree_of), else None: a head whose tree is an earlier head's keeps that
    head's verdict (carried) and go (carried_go), since every file reviewed and approved there is byte-for-byte the
    same, as after a reword of commit messages only. A tree neither the clone nor origin has is None."""
    mine = tree_of(head)
    return mine if mine is not None and mine == tree_of(old) else None


def _clean_range_diff(old_span: str, new_span: str) -> bool:
    """Whether `git range-diff` of `old_span` against `new_span` marks every commit `=` with none added, dropped or
    merged (`git range-diff` leaves merge commits out, #1497)."""
    if any(git("rev-list", "--merges", span).strip() for span in (old_span, new_span)):
        return False
    shown = git("range-diff", "--no-color", old_span, new_span).splitlines()
    # one line per commit pair (`1:  abc1234 = 1:  def5678 subject`, padded with a leading space once a side has 10+
    # commits), a changed one followed by its 4-space-indented diff; any other line is not understood: not clean
    pair = re.compile(r"^\s*(?:\d+|-):\s+\S+\s+([=!<>])\s+(?:\d+|-):")
    marks: list[str] = []
    for line in shown:
        if found := pair.match(line):
            marks.append(found[1])
        elif line.strip() and not line.startswith("    "):
            return False
    return bool(marks) and set(marks) == {"="}


def _stack_base(old: str, first: str, second: str, count: int) -> str | None:
    """The ancestor `S` of `old` lying `count` first-parent commits below it when `first..S` is a non-empty prefix
    already absorbed into `second` (`git merge-tree --write-tree --no-messages second S == second^{tree}`), so
    `S..old` is the remaining PR history above a dependency (or already-landed commits) absorbed into the base
    (#3614). `_clean_range_diff` still rejects any merge commit inside `S..old` or `second..head`."""
    cur = old
    for _ in range(count):
        parents = git("rev-list", "--parents", "-n", "1", cur).split()[1:]
        if not parents:
            return None
        cur = parents[0]
    # `first` must be the unique merge-base of `second` and `cur` (which implies `first` is an ancestor of both)
    # so merge-tree compares `first..cur` directly against `first..second` with no unmerged ancestry on either side
    if git("merge-base", "--all", second, cur).split() != [first]:
        return None
    tree_first = git("rev-parse", f"{first}^{{tree}}").strip()
    tree_cur = git("rev-parse", f"{cur}^{{tree}}").strip()
    tree_second = git("rev-parse", f"{second}^{{tree}}").strip()
    if tree_cur == tree_first:
        return None
    clean = subprocess.run(
        ["git", "merge-tree", "--write-tree", "--no-messages", second, cur],
        capture_output=True,
        text=True,
        check=False,
    )
    if clean.returncode or clean.stdout.split()[:1] != [tree_second]:
        return None
    return cur


def catch_up(pull: dict[str, Any], old: str) -> str | None:
    """What shows, mechanically, that the PR's head only takes the base in since `old` (an earlier head), with no hand
    edit, or None: the proof's words, which carried() and whose() print. Either (a rebase) `git range-diff` of
    `merge-base(old, tip)..old` against `merge-base(head, tip)..head` marks every commit `=` with none added or dropped
    and neither range holds a merge commit, which range-diff does not show (#1497) — or, for a stacked PR whose
    dependency landed into the base, the same clean `range-diff` above that landed stack base once `merge-tree` proves
    every change in `first..stack_base` is already absorbed into `merge-base(head, tip)` (#3614),
    or (a merge of the base) every commit since `old` is a merge of the base (base_merges) and `git show --remerge-diff`
    of each is empty, so no conflict was resolved by hand. A verdict (carried) and a go (carried_go) on `old` carry to
    the head by this one test, which nobody asserts. Fail-closed: a git error, or a commit origin lacks, is None (#1314)."""
    head, old, tip = pull["headRefOid"].lower(), old.lower(), pull["baseRefOid"].lower()
    base = pull["baseRefName"]
    if head == old or not all(map(fetched, (head, old, tip))):
        return None
    try:
        walked = base_merges(pull, old)
        if not isinstance(walked, str):
            if all(
                not git(
                    "show",
                    "--remerge-diff",
                    "--format=",
                    "--no-color",
                    "--no-relative",  # diff.relative would hide what lies outside the current directory
                    "--ignore-submodules=none",  # diff.ignoreSubmodules and .gitmodules would hide a gitlink
                    "--no-ext-diff",
                    "--no-textconv",  # a textconv driver can make two versions of a file read alike
                    commit,
                ).strip()
                for commit, _, _ in walked
            ):
                return f"every commit since is a merge of {base} whose `git show --remerge-diff` is empty: no conflict was resolved by hand"
            return None
        first, second = (git("merge-base", commit, tip).strip() for commit in (old, head))
        if _clean_range_diff(f"{first}..{old}", f"{second}..{head}"):
            return f"`git range-diff` against {base} shows every commit unchanged: a rebase with no added or dropped commit"
        new_count = len(git("rev-list", f"{second}..{head}").split())
        if (stack := _stack_base(old, first, second, new_count)) and _clean_range_diff(
            f"{stack}..{old}", f"{second}..{head}"
        ):
            return (
                f"`git range-diff` against {base} (above absorbed commit {stack[:7]}) shows every commit unchanged: "
                "a rebase with no added or dropped commit"
            )
    except (subprocess.CalledProcessError, OSError):
        return None
    return None


def same_tree_line(old: str, tree: str) -> str:
    """The line check merge and land print when the head carries `old`'s verdict on the same tree (same_tree)."""
    return f"verdict on {old} carried: same tree {tree}"


def base_merges(pull: dict[str, Any], since: str) -> list[tuple[str, str, str]] | str:
    """Each commit on the PR head's first-parent line down to `since`, newest first, as (commit, first parent, second
    parent), when every one is a merge whose second parent is on the base (an ancestor of its tip), so nothing but
    merges of the base, conflict fixes and all, came after `since`; a string names the first commit that is anything
    else. Fail-closed: a git error is a why."""
    head, tip, base = pull["headRefOid"].lower(), pull["baseRefOid"].lower(), pull["baseRefName"]
    commit, found = head, []
    try:
        if not (fetched(head) and fetched(tip)):
            return f"the head or {base}'s head {tip} is not a commit origin has"
        while commit != since:
            it, its = ("it", "its") if commit == head else (commit, f"{commit}'s")
            parents = git("rev-list", "--parents", "-n", "1", commit).split()[1:]
            if len(parents) != 2:
                return f"{it} is no merge of two parents"
            first, second = parents
            on_base = ["git", "merge-base", "--is-ancestor", second, tip]
            if subprocess.run(on_base, capture_output=True, check=False).returncode:
                return f"{its} second parent {second} is not on {base}"
            found.append((commit, first, second))
            commit = first
    except (subprocess.CalledProcessError, OSError) as exc:
        return f"git failed reading {commit}: {exc}"
    return found


def pipeline_down(run: int) -> bool:
    """Whether a job of Actions run `run` shows CI down: cancelled, timed out, never started, or with no steps, so no test
    ran (breakglass_verify's `infra`, and red_base's warning). Skipped jobs have no steps by design (#4135)."""
    broken = {"cancelled", "timed_out", "startup_failure"}
    return any(
        job.get("conclusion") != "skipped"
        and (job.get("conclusion") in broken or not job.get("steps"))
        for job in run_jobs(run)
    )


def red_base(base: str, loop: str | None = None) -> tuple[list[str], list[str]]:
    """What `base`'s latest push run, the checks on its tip, tells a lander (#2565, #4092): (advice, refusals). Every
    failing required check (or any failing check when `base` requires none) is advice, with the run's link — including
    when its jobs show the pipeline down (cancelled, timed out, startup failure or no steps) — because hard merge
    blocking lives on the PR's own required checks, merge queue, local gate pass and independent rerun (#4092). A forge
    read that fails is one advice line saying so, never silence."""
    advice: list[str] = []
    try:
        checks = commit_checks(base)
        wanted = required_checks(base) - OWN
    except (Refused, subprocess.CalledProcessError, OSError, ValueError) as err:
        return [
            f"{base}'s latest push run could not be read from the forge ({err}): check it before landing"
        ], []
    for name, run in sorted(checks.items()):
        if run["conclusion"] not in RED or name in OWN or (wanted and name not in wanted):
            continue
        where = f"{base} is red: its latest push run failed `{name}`: {run_link(run['url'])}"
        number = re.search(r"/actions/runs/(\d+)", run["url"])
        try:
            down = number is not None and pipeline_down(int(number[1]))
        except (Refused, subprocess.CalledProcessError, OSError, ValueError) as err:
            advice.append(f"{where}; its jobs could not be read ({err})")
            continue
        if down:
            advice.append(f"{where}; its jobs show the pipeline down, so no test ran")
        else:
            advice.append(f"{where}; fix it or stop before landing more onto it")
    return advice, []


def unforced(pull: dict[str, Any]) -> str | None:
    """The line check merge and brief print when every commit since the newest verdict's commit is a merge of the
    base (base_merges) whose parents merge cleanly (merged) and land posted no CONFLICTS comment naming a head that
    walk passes, so nothing forced the merge: land merges each head onto the base itself and gates that, and the
    merge only costs a gate and a verifier pass. None otherwise, a head or base tip that one fetch (fetched, in
    base_merges) cannot bring included, since the line is advice and blocks nothing."""
    verdicts = passes(pull)
    if isinstance(verdicts, str) or not verdicts or not (verified := verdicts[-1][0]):
        return None
    if verified == pull["headRefOid"].lower():
        return None
    walked = base_merges(pull, verified)
    # a merge whose parents conflict was forced, CONFLICTS comment or not
    if isinstance(walked, str) or any(
        isinstance(merged(first, second), str) for _, first, second in walked
    ):
        return None
    earlier = {first for _, first, _ in walked}
    try:
        found = notes(pull)
    except Refused:
        return None
    # as land writes it (merged_onto), by an account whose word counts, since anyone can comment on a public repo
    if any(
        note["body"].startswith(CONFLICTS)
        and trusted(pull, note)
        and earlier
        & {
            line[len("Head: ") :].strip().lower()
            for line in note["body"].splitlines()
            if line.startswith("Head: ")
        }
        for note in found
    ):
        return None
    base = pull["baseRefName"]
    return f"unforced merge of {base}: land merges heads itself (the lead role, step 8); this pass is avoidable"


def carries(where: str, pull: dict[str, Any], loop: str | None, verified: str) -> bool:
    """Whether the PR's head carries the proofs of `verified`, the newest verdict's commit (carried), printing the
    lines that say so when it does; a refusal prints nothing, so reviewed() asks for a verdict on the head."""
    carry = carried(pull, loop, verified)
    if carry is None:
        return False
    if isinstance(carry, str):
        print(f"{where}: {pull['headRefOid']} carries nothing from {verified}: {carry}")
        return False
    for line in carry[1]:
        print(f"{where}: {line}")
    return True


def fetched(sha: str) -> bool:
    """Whether `sha` names a commit here, fetching `origin` once when it doesn't yet."""
    if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", sha):
        return False
    have = ["git", "cat-file", "-e", f"{sha}^{{commit}}"]
    if subprocess.run(have, capture_output=True, check=False).returncode == 0:
        return True
    subprocess.run(["git", "fetch", "--quiet", forge()], capture_output=True, check=False)
    return subprocess.run(have, capture_output=True, check=False).returncode == 0


def owner_steps(pull: dict[str, Any], loop: str | None) -> list[str]:
    """One line while the newest pass on the head has no blocker or major and waits only on steps the owner holds
    (owner_gap): each action named, so check merge exits WAITING, not 1, and land asks the owner (#994)."""
    verdicts = passes(pull)
    if isinstance(verdicts, str) or not verdicts:
        return []
    head = pull["headRefOid"].lower()
    on_head = [(number, lines) for commit, number, lines in verdicts if commit == head]
    if not on_head:
        return []
    last = max(number for number, _ in on_head)
    actions = owner_gap([lines for number, lines in on_head if number == last])
    if not actions:
        return []
    return [
        f"PR #{pull['number']} waits for the owner: "
        + "; ".join(actions)
        + f" (pass {last} found nothing else; a new verifier pass judges once the evidence is in)"
    ]


def owner_waits(
    pull: dict[str, Any],
    issues: list[dict[str, Any]],
    loop: str | None,
    pushed: Callable[[dict[str, Any]], str | None] | None = None,
) -> list[str]:
    """The owner's go (go_waits) and the steps the owner holds (owner_steps)."""
    return owner_steps(pull, loop) + go_waits(pull, issues, loop, pushed)


def go_waits(
    pull: dict[str, Any],
    issues: list[dict[str, Any]],
    loop: str | None,
    pushed: Callable[[dict[str, Any]], str | None] | None = None,
) -> list[str]:
    """A line while the change's rating asks a go of its merge (rating: `go` or `approval`) and no go is on the head
    (owned): an approver's. Into the default branch only such a head-pinned go counts, since a label there is no go;
    into a feature branch the `approved:merge` label, added by an approver after the head's push, counts too.
    `pushed(pull)` is when the head was pushed (default: GitHub's repository activity). A rating that asks `approval`, by
    default a path `risk.critical_paths` names, takes an approver's go on the head, into any branch, and no label.
    """
    where, found = f"PR #{pull['number']}", []
    rated = rating(pull, issues, loop)
    if rated.merge == "gates":
        return found
    why = rated.because
    carry, sole = carried_go(pull, loop), why if rated.merge == "approval" else None
    by = carry[0] if isinstance(carry, tuple) else None
    if sole and by and isinstance(carry, tuple) and not card_question(pull, carry[1]):
        # a go with no verified card may be a delegate's word (#4454): `approval` takes the owner's card alone
        return [
            (
                f"{where} waits for the owner's card-verified go on its head (`approve merge {pull['number']} --head"
                f" {pull['headRefOid']} --question-id <id>`), since {sole}: the go on {carry[1]} names no answered"
                " question card, so it may be a delegate's"
            )
        ]
    if by == "owner" or by and not sole:
        return found
    command = f"`approve merge {pull['number']} --head {pull['headRefOid']}`"
    if sole:
        # no label, into any branch: the path takes the owner's card-verified go on the head alone
        return [
            (
                f"{where} waits for the owner's card-verified go on its head ({command[:-1]} --question-id <id>`;"
                f" `{MERGE_LABEL}` is no go), since {sole}"
            )
        ]
    # why the go on an earlier head stops short of this one, so the lead knows what a new verdict could fix
    stale = [f"{where}: {carry}"] if isinstance(carry, str) else []
    if default(pull):
        return [
            (
                f"{where} waits for an approver's go on its head ({command}; into {pull['baseRefName']}"
                f" `{MERGE_LABEL}` is no go), since it is {rated.source} risk: {why}"
            ),
            *stale,
        ]
    if MERGE_LABEL not in names(pull):
        return [
            (
                f"{where} waits for an approver's go on its head ({command}, or `{MERGE_LABEL}`), since it is"
                f" {rated.source} risk: {why}"
            ),
            *stale,
        ]
    return [gap] if (gap := merge_label_gap(pull, pushed)) else found


def merge_label_gap(
    pull: dict[str, Any], pushed: Callable[[dict[str, Any]], str | None] | None = None
) -> str | None:
    """Why the PR's `approved:merge` label approves no merge of its head, or None: its newest add was a person's
    (labelled_by_person) after the head's push (`pushed(pull)`, default head_pushed), so a later push voids it by time.
    The one label rule for a feature branch's merge (owner_waits) and an outside PR a risk rule holds (outside_holds);
    the caller has checked the label is on the PR."""
    where = f"PR #{pull['number']}"
    added = max(
        (
            event
            for event in pull["timelineItems"]["nodes"]
            if (event.get("label") or {}).get("name") == MERGE_LABEL
        ),
        key=lambda event: event["createdAt"],
        default={},
    )
    when = (pushed or head_pushed)(pull)
    if when is None:
        return f"{where}: GitHub lists no push of the head {pull['headRefOid']}, so `{MERGE_LABEL}` can't be dated after it"
    if added.get("createdAt", "") <= when:  # ISO 8601 in UTC, so it orders as text
        return f"{where}: `{MERGE_LABEL}` was added before the head was pushed: an approver adds it again"
    if not labelled_by_person(added):
        who = (added.get("actor") or {}).get("login") or "an account GitHub doesn't name"
        return f"{where}: `{MERGE_LABEL}` was added by {who}, a bot, which approves nothing: a person adds it"
    return None


def labelled_by_person(event: dict[str, Any]) -> bool:
    """Whether a LabeledEvent was a person's (is_approver, as a label): GitHub let the actor add it, and a bot never
    approves. An event that names no actor (an account GitHub no longer shows) counts, since GitHub accepted it."""
    actor = event.get("actor")
    return True if not actor else is_approver(actor, label=True)


def owned(pull: dict[str, Any], loop: str | None = None) -> str | None:
    """`owner` when an approver's go covers the PR's head, else None: one on the head, or one carried to it
    (carried_go)."""
    found = carried_go(pull, loop)
    return found[0] if isinstance(found, tuple) else None


def carried_go(pull: dict[str, Any], loop: str | None) -> tuple[str, str] | str | None:
    """(whose, the head it is on) for the go (go_on) covering the PR's head: the go on the head itself, else the go
    on the head of the PR's newest merge record, when the head has that head's tree (same_tree), or every commit since
    is a merge of the base (base_merges) and the newest verifier pass on the head is satisfied with no blocker or major
    open and says `Logic change: none`, since the approver saw that change and a merge adds none to it. Any status on
    the head decides alone, so a go withdrawn there stays withdrawn. A string names why the older go carries nothing;
    None: no go to carry."""
    head = pull["headRefOid"]
    by = go_on(pull, head, loop)
    if by is not None:
        return (by, head) if by else None
    earlier = [
        record["head"]
        for record in records(pull, "merge")
        if record.get("head") and record["head"].lower() != head.lower()
    ]
    if not earlier or not (by := go_on(pull, earlier[-1], loop)):
        return None
    old = earlier[-1]
    if same_tree(head, old) or catch_up(pull, old):
        return by, old
    why = unchanged(pull, old.lower())
    return f"the go on {old} carries nothing to {head}: {why}" if why else (by, old)


def unchanged(pull: dict[str, Any], old: str) -> str | None:
    """Why the PR's head may not keep the go on `old` (carried_go), or None: the newest verifier pass on the head is
    satisfied with no blocker or major open and says `Logic change: none`, and every commit since `old` is a merge of
    the base (base_merges). The verdict is read first, since it needs no git."""
    head = pull["headRefOid"].lower()
    verdicts = passes(pull)
    if isinstance(verdicts, str):
        return f"the PR {verdicts}"
    on_head = [(n, lines) for commit, n, lines in verdicts if commit == head]
    if not on_head:
        return f"no verifier review is on {head}"
    last = max(n for n, _ in on_head)
    same = [lines for n, lines in on_head if n == last]
    if not all(held(lines) for lines in same):
        return (
            f"the verifier's pass {last} on {head} is not satisfied, or has a blocker or major open"
        )
    if any(lines.get(LOGIC, "").lower().split()[:1] != ["none"] for lines in same):
        return f"the verifier's pass {last} on {head} does not say `{LOGIC}: none`"
    walked = base_merges(pull, old)
    return walked if isinstance(walked, str) else None


def go_on(pull: dict[str, Any], head: str, loop: str | None) -> str | None:
    """`owner` when an approver's go (go) is on `head`; '' when a status there is no go; None with no status there:
    the newest `owner` status there by an approver (is_approver) is green, so a later one withdrawing it wins, and
    the PR holds the record naming that head. A record recorded_go counts, written after that status, decides over
    it; with no status, those records decide alone. A status once turned from the label (LABELLED) is no go. GitHub
    unreachable: no go."""
    try:
        found = statuses(head)
    except (subprocess.CalledProcessError, OSError, ValueError):
        return ""
    for status in found:  # newest first
        if status.get("context") != OWNER_GO or not is_approver(status.get("creator")):
            continue
        # a record written after this status, where a later status write was refused (a cloud withdrawal or go,
        # #1816), decides over it, so a withdrawal that could only be recorded still takes the go back
        if (at := status.get("created_at")) and (
            later := recorded_go(pull, head, loop, at)
        ) is not None:
            return later
        description = status.get("description") or ""
        if status.get("state") != "success" or description.endswith(LABELLED):
            return ""
        return "owner" if current(pull, "merge", "head", head, "owner") else ""
    return recorded_go(pull, head, loop)


# the first line of the record `approve merge --withdraw` writes, beside `Approved: merge`
WITHDRAWN = "Withdrawn: merge"
# the line an `Approved: merge` record carries when GitHub refused its `owner` status (unwritten), which lets it stand
# as the go alone (recorded_go); a record without it still needs its status
UNSTATUSED = "Status: refused"


def recorded_go(
    pull: dict[str, Any], head: str, loop: str | None, after: str | None = None
) -> str | None:
    """go_on for a head with no `owner` status, as a cloud session leaves it when its proxy refuses the status write
    (#1816): the newest `Approved: merge` record that says its status was refused (UNSTATUSED), or `Withdrawn: merge`
    record, naming `head` and written by an approver (a comment is anyone's to write in a public repo, so its author is
    what counts: approver_note), decides: `owner` for a go, '' for a withdrawal, None with no such record. An `Approved: merge` record without the line, as a host
    writes beside its status, is still no go alone. With `after` (an ISO 8601 UTC time, a status's), only records
    written after it count."""
    for note in reversed(notes(pull)):
        if after is not None and not (note.get("createdAt") or "") > after:
            continue
        lines = machine(note["body"]).strip().splitlines()
        if lines and lines[0].strip() in VOICED.values():
            lines = lines[1:]
        if not lines or lines[0].strip() not in {"Approved: merge", WITHDRAWN}:
            continue
        found = fields("\n".join(lines))
        if (
            found.get("head", "").lower() != head.lower()
            or found.get("by") not in VOICED
            or lines[0].strip() != WITHDRAWN
            and found.get("status") != UNSTATUSED.split(": ", 1)[1].lower()
            or not approver_note(note)
        ):
            continue
        return "" if lines[0].strip() == WITHDRAWN else found["by"]
    return None


def whose(pull: dict[str, Any], loop: str | None) -> list[str]:
    """The line check merge and land print for a head that carries a go (owned): the head it was given on, and the
    head it is carried to (carried_go)."""
    found = carried_go(pull, loop)
    if not isinstance(found, tuple):
        return []
    _, old = found
    line = f"PR #{pull['number']}: the go on {old} is an approver's"
    if old != pull["headRefOid"] and (tree := same_tree(pull["headRefOid"], old)):
        line += f", carried to {pull['headRefOid']}: same tree {tree}"
    elif old != pull["headRefOid"] and (proof := catch_up(pull, old)):
        line += f", carried to {pull['headRefOid']}: {proof}"
    elif old != pull["headRefOid"]:
        line += (
            f", carried to {pull['headRefOid']}: every commit since is a merge of {pull['baseRefName']}, and the"
            f" verifier's pass on it says `{LOGIC}: none`"
        )
    return [line]


# what a cloud session's GitHub proxy answers a commit-status write it refuses (#1816): comments, labels and the
# merge pass, `POST statuses/<sha>` alone does not
STATUS_REFUSED = "HTTP 403"


def status_refused(exc: BaseException) -> bool:
    """Whether a status write failed because GitHub, or a proxy in front of it, refuses this token the path: a 403.
    Any other failure (unreachable, a 422 on a bad sha) is no refusal, and stops as before."""
    return isinstance(exc, subprocess.CalledProcessError) and STATUS_REFUSED in (exc.stderr or "")


def unwritten(head: str, context: str, description: str, state: str = "success") -> str | None:
    """post_status, and None; the refusal's text when the write is refused (status_refused), printed with what still
    carries the step, so a cloud session goes on: the go's record (go_on reads it with no status there), or
    `loop:queued` and the hand-over record (mergify_step). Any other failure raises."""
    try:
        post_status(head, context, description, state)
    except subprocess.CalledProcessError as exc:
        if not status_refused(exc):
            raise
        why = stderr_of(exc)
        print(
            f"the `{context}` status on {head} was not written, GitHub refused it: {why}{refused_carry(context)}"
        )
        return why
    return None


def refused_carry(context: str) -> str:
    """What carries a step whose `context` status a cloud session's proxy refused (#4204), as a tail for the line saying
    so: the record that stands in for it, or the host command that writes it."""
    if context == OWNER_GO:
        return "; the go's `Approved: merge` record carries it"
    if context == LAND:
        return "; land goes on without it, and a `land` run on the host that lands writes it"
    if context == PUBLISHED:
        return f"; the record is on origin, and {WRITE_PENDING} writes the status"
    return ""


# A card-verified go (#4454): the owner chose an approving answer on an Omnigent question card
# (`sys_ask_user_question`) that names the PR and its head, and `approve merge --question-id <id>` read the card
# `answered` before it wrote the record, which then carries these two lines. A `merge: approval` level (by default a
# `risk.critical_paths` change) takes only such a go, since a go recorded without one may be a delegate's word.
QUESTION, CARD = "Question", "Card"
CARD_ANSWERED = "answered"
# how long the card read (`omnigent_agent.py question <id>`) may take before it counts as unreadable
CARD_SECONDS = 60
# an approving answer opens with one of these words, so `Hold` or `Don't approve` is no go
CARD_APPROVES = re.compile(r"\s*approve[ds]?\b", re.IGNORECASE)


def question_card(question_id: str) -> dict[str, Any] | str:
    """The question card `question_id` as Omnigent holds it (`/v1/questions/<id>`), read through the omnigent-agents
    skill's `omnigent_agent.py question`, since skills install separately and that script holds the Omnigent login; a
    string names why it can't be read (no skill, no server, an error, no JSON), which every caller refuses on."""
    script = agent_script()
    if not script.is_file():
        return f"the omnigent-agents skill's {script.name} is not installed here, so no card can be read"
    try:
        ran = subprocess.run(
            [sys.executable, str(script), "question", question_id],
            capture_output=True,
            text=True,
            check=False,
            timeout=CARD_SECONDS,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return f"reading it failed: {exc}"
    if ran.returncode:
        said = (ran.stderr.strip().splitlines() or [f"exit {ran.returncode}"])[-1]
        return f"Omnigent can't be read: {said}"
    try:
        found = json.loads(ran.stdout)
    except ValueError:
        return "Omnigent answered no JSON"
    return found if isinstance(found, dict) else "Omnigent answered no card"


def card_answers(card: dict[str, Any]) -> list[str]:
    """The answers the owner chose on a card: the strings under its `answers` or `answer` (a list, a
    `{question: answer}` map, or answer objects with an `answer`, `label` or `value`), never the options offered."""
    found: list[str] = []

    def take(value: Any) -> None:
        if isinstance(value, str):
            found.append(value)
        elif isinstance(value, list):
            for item in value:
                take(item)
        elif isinstance(value, dict):
            picked = [value[key] for key in ("answer", "label", "value") if key in value]
            for item in picked or list(value.values()):
                take(item)

    for key in ("answers", "answer"):
        take(card.get(key))
    return found


def card_refusal(
    card: dict[str, Any] | str, question_id: str, number: int, head: str
) -> str | None:
    """Why card `question_id` is no owner's go on PR #number's `head`, or None: Omnigent reads it `answered` (the owner
    chose on the card; `resolved_by_session`, `waiting`, `dismissed` or `unknown` is not their choice), the card names
    `#<number>` and the head (its first 12 characters at least), so an answer to another question is no go here, and
    every answer it records opens with `Approve`. Fail-closed: an unreadable card is a refusal."""
    where = f"question {question_id}"
    if isinstance(card, str):
        return f"{where} can't be verified: {card}"
    status = str(card.get("status") or "unknown").strip().lower()
    if status != CARD_ANSWERED:
        return f"{where} is `{status}`, not `{CARD_ANSWERED}`: only an answer the owner chose on the card is their go"
    if card.get("resolved_by"):
        return (
            f"{where} was resolved by {card['resolved_by']}, not answered by the owner on the card"
        )
    asked = json.dumps(
        {key: value for key, value in card.items() if key not in ("answers", "answer")}
    )
    if not re.search(rf"#{number}\b", asked) or head[:12].lower() not in asked.lower():
        return f"{where} does not name PR #{number} and its head {head[:12]}: ask about this PR's head on the card"
    answers = card_answers(card)
    if not answers:
        return f"{where} records no answer"
    if refused := [answer for answer in answers if not CARD_APPROVES.match(answer)]:
        return f"{where}'s answer {refused[0]!r} is no go: an approving answer opens with `Approve`"
    return None


def card_question(pull: dict[str, Any], head: str) -> str | None:
    """The question id of the card-verified go (go with a question) on `head`, or None: the newest `Approved: merge`
    or `Withdrawn: merge` record naming the head, by an approver (approver_note), is an `Approved: merge` that carries
    `Question:` and `Card: answered`. A later go recorded without a card, or a withdrawal, leaves the head with none."""
    for note in reversed(notes(pull)):
        if not approver_note(note):
            continue
        found = parsed(note["body"], "merge")
        withdrawn = parsed_withdrawn(note["body"], "merge")
        record = found if found is not None else withdrawn
        if record is None or record.get("head", "").lower() != head.lower():
            continue
        if found is None:
            return None
        question = found.get(QUESTION.lower(), "")
        return question if question and found.get(CARD.lower()) == CARD_ANSWERED else None
    return None


def go(number: int, head: str, withdraw: bool = False, question_id: str | None = None) -> int:
    """approve merge: the go on `head`, the PR's head the approver was shown, on their word; the status OWNER_GO on that
    commit and a record naming it, whose first line says whose go it is; with `withdraw`, a newer failing status and
    record that take it back. The script writes every word, so no agent's description of the change travels with it. A
    head that moved is refused, since the approver saw the one they were asked about. Whether the go counts is
    decided where it is read (go_on): by who wrote it (is_approver). With `question_id`, the go is card-verified: the
    card is read first (question_card) and anything but the owner's approving answer about this head refuses before a
    word is written (card_refusal), and the record carries the question."""
    pull = pull_request(number)
    if pull["state"] != "OPEN":
        raise Refused(f"PR #{number} is {pull['state'].lower()}: nothing to approve")
    if pull["headRefOid"].lower() != head.lower():
        raise Refused(
            f"PR #{number}'s head is {pull['headRefOid']}, not {head}: ask about the head it has now"
        )
    head = pull["headRefOid"]
    if question_id is not None and (
        why := card_refusal(question_card(question_id), question_id, number, head)
    ):
        raise Refused(f"PR #{number}: no go recorded: {why}")
    if withdraw:
        # the label off too, since into a feature branch it is a go of its own
        label(number, MERGE_LABEL, add=False)
        unwritten(head, OWNER_GO, f"The approver withdrew their go on {head[:12]}", "failure")
        comment(
            number,
            fold(
                WITHDRAWN,
                f"The approver withdrew their go on {head[:7]}.",
                f"By: owner\nHead: {head}",
            ),
        )
        print(f"PR #{number}: the approver's go on {head} is withdrawn")
        return 0
    refused = unwritten(head, OWNER_GO, f"The approver's go on {head[:12]}")
    comment(
        number,
        fold(
            VOICED["owner"],
            f"Go to merge {head[:7]}.",
            f"Approved: merge\nBy: owner\nHead: {head}"
            + (f"\n{QUESTION}: {question_id}\n{CARD}: {CARD_ANSWERED}" if question_id else "")
            + (f"\n{UNSTATUSED}" if refused is not None else ""),
        ),
    )
    if refused is not None:
        print(f"PR #{number}: the record alone carries the go on {head}")
    print(
        f"PR #{number}: the approver's go is on {head}"
        + (f", card-verified (question {question_id})" if question_id else "")
    )
    if NEEDS_OWNER in names(pull):
        # an approver's go names this PR, so the hold it waited on is theirs to lift
        label(number, NEEDS_OWNER, add=False)
        print(f"PR #{number}: `{NEEDS_OWNER}` removed, since the approver's go names it")
    hand_over(number)
    return 0


# The break-glass land (#1722): the owner approves one exact head with a red or missing required check, and land
# verifies the proof from run data and leaves the merge to the owner's own bypass in the GitHub UI. The status context
# and the `Approved:` record's point are one name.
BREAKGLASS = "breakglass"
# the first line of the proof comment (breakglass_proof): run ids and, once verified, how each failed test was classified
PROOF = "Break-glass proof"
# hours an approval lasts when the owner names no `--expires`
BREAKGLASS_HOURS = 48
# the proof's windows when the policy sets none: runs and heads older than 7 days or 20 commits count for nothing, and at
# least 2 earlier green runs show the suite was healthy
BREAKGLASS_AGE, BREAKGLASS_COMMITS, BREAKGLASS_EARLIER = "7d", 20, 2
# the Actions artifact `qualify` publishes (JSON `{"failed": [test ids], "selected": [test ids]}`) that the proof reads
BREAKGLASS_ARTIFACT = "failed-tests"
ISO = "%Y-%m-%dT%H:%M:%SZ"


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def parse_time(text: str) -> datetime | None:
    """An ISO 8601 time as an aware datetime (UTC where it names no zone), None when it is none."""
    try:
        found = datetime.fromisoformat(text.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return found if found.tzinfo else found.replace(tzinfo=timezone.utc)


def span(text: str) -> timedelta | None:
    """A duration written as days, hours, minutes and seconds in that order (`7d`, `12h`, `4h30m`, `1d12h`, `90s`) as a
    timedelta, None for anything else or for zero: the one parser of the policy's durations (`breakglass.max_age`,
    `land.wait`, `timeouts`)."""
    if not (found := re.fullmatch(r"(?:(\d+)d)?(?:(\d+)h)?(?:(\d+)m)?(?:(\d+)s)?", text.strip())):
        return None
    days, hours, minutes, seconds = (int(part or 0) for part in found.groups())
    total = timedelta(days=days, hours=hours, minutes=minutes, seconds=seconds)
    return total if total else None


def breakglass_settings(loop: str | None) -> dict[str, Any]:
    """The policy's `breakglass` section with its defaults: `max_age` as a timedelta, `max_commits`, `smoke` (the gate
    command, else `check-land`), `earlier_runs`, and the `artifact` name."""
    found = settings(loop)
    given = found.get(BREAKGLASS, {})
    age = str(given.get("max_age", BREAKGLASS_AGE)).strip()
    if (found_span := span(age)) is None:
        raise Refused(
            f"{source(loop)}'s `breakglass.max_age` is {age!r}: write it as `7d` or `12h`"
        )
    return {
        "max_age": found_span,
        "max_commits": given.get("max_commits", BREAKGLASS_COMMITS),
        "smoke": given.get("smoke") or found.get("gate") or "check-land",
        "earlier_runs": given.get("earlier_runs", BREAKGLASS_EARLIER),
        "artifact": given.get("artifact", BREAKGLASS_ARTIFACT),
    }


def fields(body: str) -> dict[str, str]:
    """The lower-cased `Key: value` lines under a comment's first line, as a parser reads it (machine)."""
    return {
        key.strip().lower(): value.strip()
        for key, _, value in (
            line.partition(":") for line in machine(body).strip().splitlines()[1:]
        )
    }


def proofs_on(pull: dict[str, Any], head: str) -> list[dict[str, Any]]:
    """The proof comments (breakglass_proof) that name `head`, oldest first."""
    return [
        note
        for note in notes(pull)
        if (machine(note["body"]).strip().splitlines() or [""])[0].strip() == PROOF
        and fields(note["body"]).get("head", "").lower() == head.lower()
    ]


def proof_hash(note: dict[str, Any]) -> str:
    """The sha256 of a proof comment's text as a parser reads it (machine), which an edit changes."""
    return hashlib.sha256(machine(note["body"]).strip().encode()).hexdigest()


def breakglass_post(number: int, head: str) -> dict[str, Any]:
    """PR #number as the break-glass verbs may act on it: open, at `head`, which is then the full SHA."""
    pull = pull_request(number)
    if pull["state"] != "OPEN":
        raise Refused(f"PR #{number} is {pull['state'].lower()}: nothing to approve")
    if pull["headRefOid"].lower() != head.lower():
        raise Refused(
            f"PR #{number}'s head is {pull['headRefOid']}, not {head}: ask about the head it has now"
        )
    return pull


def breakglass(
    number: int, head: str, reason: str, expires: str | None = None, withdraw: bool = False
) -> int:
    """approve breakglass: the owner's word that this exact head may land with a red or missing required check, once
    land verifies the proof (breakglass_verify): the status BREAKGLASS on the commit and a record naming the head, the
    hash of the newest proof comment on it and when it lapses. A record counts only when the status and the
    comment are a person's, never a bot's (standing). `withdraw` posts a newer
    failing status and a `Withdrawn: breakglass` record. A head that moved is refused; a push voids the approval."""
    pull = breakglass_post(number, head)
    head = pull["headRefOid"]
    if withdraw:
        post_status(
            head, BREAKGLASS, f"The owner withdrew their break-glass on {head[:12]}", "failure"
        )
        comment(
            number,
            fold(
                f"Withdrawn: {BREAKGLASS}",
                f"The owner withdrew their break-glass on {head[:7]}.",
                f"By: owner\nHead: {head}",
            ),
        )
        print(f"PR #{number}: the owner's break-glass on {head} is withdrawn")
        return 0
    if not re.fullmatch(r"[0-9a-f]{40}", head.lower()) or head.lower() != head:
        raise Refused(f"PR #{number}: break-glass pins the full 40-character head, got {head}")
    if "\n" in reason or not reason.strip():
        raise Refused("approve breakglass --reason is one line")
    if not (found := proofs_on(pull, head)):
        raise Refused(
            f"PR #{number} has no `{PROOF}` comment on {head}: post one first"
            " (approvals.py breakglass-proof), since the owner's record pins its hash"
        )
    until = parse_time(expires) if expires else utcnow() + timedelta(hours=BREAKGLASS_HOURS)
    if until is None or until <= utcnow():
        raise Refused(f"--expires {expires!r} is no future ISO 8601 time")
    post_status(head, BREAKGLASS, f"The owner's break-glass on {head[:12]}")
    comment(
        number,
        fold(
            VOICED["owner"],
            f"Break-glass for {head[:7]}.",
            f"Approved: {BREAKGLASS}\nBy: owner\nHead: {head}\nProof: {proof_hash(found[-1])}\n"
            f"Expires: {until.astimezone(timezone.utc).strftime(ISO)}\nReason: {reason.strip()}",
        ),
    )
    print(f"PR #{number}: the owner's break-glass is on {head}, until {until.strftime(ISO)}")
    return 0


def breakglass_proof(
    number: int,
    head: str,
    failed: int,
    rerun: int | None,
    smoke: int | None,
    earlier: list[int],
) -> int:
    """breakglass-proof: the proof comment for `head`, which any writer or agent posts. It names run ids, and under
    them what verifying them found (each failed test's classification, with its run links), posted only when every item
    holds. The owner's record pins its hash, and land reads every item from GitHub's runs again, never from these words."""
    pull = breakglass_post(number, head)
    head = pull["headRefOid"]
    lines = [f"Head: {head}", f"Failed-run: {failed}"]
    if rerun is not None:
        lines.append(f"Rerun: {rerun}")
    if smoke is not None:
        lines.append(f"Smoke: {smoke}")
    if earlier:
        lines.append(f"Earlier-runs: {', '.join(map(str, earlier))}")
    heading = f"Run ids for the break-glass on {head[:7]}; land reads each from GitHub's runs."
    # the proof as land will read it, so a refusal is said before the owner is asked to pin it
    with policy_from(pull["baseRefName"]):
        loop = project()[1]
    proved = breakglass_verify(pull, loop, {"body": fold(PROOF, heading, "\n".join(lines))})
    for line in proved.why:
        print(line)
    if proved.why:
        print(f"PR #{number}: no proof posted: fix what is named, or name other runs")
        return 1
    url = comment(
        number,
        fold(
            PROOF,
            heading,
            "\n".join(
                lines + ["", "Found (land reads the runs again, not these lines):", *proved.lines]
            ),
        ),
    )
    print(f"PR #{number}: proof posted for {head}: {url}")
    return 0


class Standing(NamedTuple):
    """What the PR holds of the owner's break-glass on its head: `held`, whether anyone wrote a record or status (else the
    PR is judged as it was before break-glass); `why`, a line per gap, none when the approval is current; the owner's
    `record` and the `proof` comment it pins."""

    held: bool
    why: list[str]
    record: dict[str, str] | None = None
    proof: dict[str, Any] | None = None


def standing(pull: dict[str, Any], loop: str | None) -> Standing:
    """The owner's break-glass on the PR's head (section 1 and the refusals of section 5 that need no run): the newest
    `breakglass` status by a person (is_approver) is green, the record names the head with `By: owner` in the
    approver's own comment, it has not lapsed, and the proof comment still hashes to what it pins. Any other login's
    status or record counts for nothing and is named."""
    head, where = pull["headRefOid"], f"PR #{pull['number']}"
    found = [
        (note, record)
        for note in notes(pull)
        if (record := parsed(note["body"], BREAKGLASS)) is not None
    ]
    try:
        marks = [s for s in statuses(head) if s.get("context") == BREAKGLASS]
    except (subprocess.CalledProcessError, OSError, ValueError):
        return Standing(bool(found), [f"{where}: GitHub's statuses on {head} can't be read"])
    if not found and not marks:
        return Standing(False, [])
    why = []
    theirs = [s for s in marks if is_approver(s.get("creator"))]
    if not theirs:
        by = (marks[0].get("creator") or {}).get("login") if marks else None
        why.append(
            f"{where}: no `{BREAKGLASS}` status on {head} by an approver"
            + (f" (the one there is {by}'s)" if by else "")
        )
    elif theirs[0].get("state") != "success":
        why.append(f"{where}: the approver's break-glass on {head} is withdrawn")
    on_head = [
        (note, record) for note, record in found if record.get("head", "").lower() == head.lower()
    ]
    owned = [
        (note, record)
        for note, record in on_head
        if record.get("by") == "owner" and approver_note(note)
    ]
    if not owned:
        if on_head:
            by = ", ".join(
                sorted(
                    {
                        f"By: {r.get('by')}, comment by {(n.get('author') or {}).get('login')}"
                        for n, r in on_head
                    }
                )
            )
            why.append(
                f"{where}: the `Approved: {BREAKGLASS}` record on {head} is not an approver's ({by})"
            )
        elif found:
            why.append(
                f"{where}: the approver's break-glass names {found[-1][1].get('head', 'no head')}, not the head {head}:"
                " a push voids it"
            )
        else:
            why.append(f"{where}: no `Approved: {BREAKGLASS}` record names {head}")
        return Standing(True, why)
    record = owned[-1][1]
    until = parse_time(record.get("expires", ""))
    if until is None or until <= utcnow():
        why.append(
            f"{where}: the approver's break-glass on {head} lapsed at {record.get('expires') or 'no time'}"
        )
    pinned = [note for note in proofs_on(pull, head) if proof_hash(note) == record.get("proof")]
    if not pinned:
        edited = bool(proofs_on(pull, head))
        why.append(
            f"{where}: the proof comment on {head} "
            + (
                "was edited after the approver approved it (its hash no longer matches their record)"
                if edited
                else "is missing"
            )
        )
    return Standing(True, why, record, pinned[-1] if pinned else None)


# the events whose run of `qualify` runs the whole check; a `workflow_dispatch` run runs only its `tests` input
FULL_EVENTS = ("pull_request", "push", "schedule")


class Proved(NamedTuple):
    """breakglass_verify's answer: `why`, a line per refusal (none: every item holds); `lines`, what was found, one line per
    fact (the classification of each failed test with its run links, each item's run); `infra`, a failure with no test ids."""

    why: list[str]
    lines: list[str]
    infra: bool = False


def smoke_recorded(head: str, command: str) -> bool:
    """Whether a local-ci record for `head`'s tree holds `command` with exit 0 (the record `local-ci --status` reads)."""
    try:
        held = str(tree_of(head))
        record = json.loads(recorded(held, command).read_text())
    except (OSError, ValueError, subprocess.CalledProcessError):
        return False
    return isinstance(record, dict) and (
        record.get("tree"),
        record.get("command"),
        record.get("exit"),
    ) == (
        held,
        command,
        0,
    )


def breakglass_verify(pull: dict[str, Any], loop: str | None, proof: dict[str, Any]) -> Proved:
    """Section 2: every item of the proof read from GitHub's runs, never from the proof comment's words, which only name
    the run ids. A run counts only in this repo, completed, within `breakglass.max_age` of its `completed_at`, and, but
    for the failed run's own, of the workflow that produces the required check. 2a the failing run on the exact head and
    the test ids it failed (`infra` when it published none because the runner or CI was down); 2b each failed test
    classified against completed runs on `main`'s recent heads and the merge base (`not caused by this change` when it
    failed there too, else `unexplained`, which refuses); 2c the failed tests re-run alone on this head and green
    (not for `infra`); 2d a smoke run: a local-ci record for the head's tree under `breakglass.smoke`, or a green
    full Actions run on the head; 2e at least `breakglass.earlier_runs` green full runs on recent heads that are ancestors
    of the head or of the base. A full run is one that ran the whole required check: of the workflow that produces it,
    started by a `pull_request`, `push` or `schedule` (never a `workflow_dispatch`, whose `tests` input can empty or
    narrow it), with a green job of each required check. A failure with no test ids is `infra` only when a job shows CI
    down (cancelled, timed out, no steps); otherwise it is the change's own and refused."""
    cfg, head, base = breakglass_settings(loop), pull["headRefOid"], pull["baseRefName"]
    where, repo = f"PR #{pull['number']}", pull["baseRepository"]["nameWithOwner"].lower()
    ids, why, lines = fields(proof.get("body", "")), [], []
    now = utcnow()

    def mine(run: dict[str, Any]) -> bool:
        return all(
            str((run.get(key) or {}).get("full_name")).lower() == repo
            for key in ("repository", "head_repository")
        )

    def fresh(run: dict[str, Any]) -> bool:
        when = parse_time(run.get("completed_at") or run.get("updated_at") or "")
        return (
            run.get("status") == "completed" and when is not None and now - when <= cfg["max_age"]
        )

    def read(key: str, role: str) -> dict[str, Any] | None:
        raw = ids.get(key, "")
        if not raw.isdigit():
            why.append(f"{where}: the proof names no {role} run (`{key.capitalize()}:`)")
            return None
        run = run_info(int(raw))
        if not mine(run):
            why.append(f"{where}: run {raw} ({role}) is not this repository's")
        elif not fresh(run):
            why.append(
                f"{where}: run {raw} ({role}) is older than breakglass.max_age or not complete"
            )
        else:
            return run
        return None

    def near(sha: str, onto: str) -> bool:
        """`sha` lies within `max_commits` of the head: the commits either side of it."""
        found = compare(sha, onto)
        return found["ahead_by"] + found["behind_by"] <= cfg["max_commits"]

    def link(run: dict[str, Any]) -> str:
        return run.get("html_url") or f"run {run['id']}"

    def tests(run_id: int) -> dict[str, Any] | None:
        return run_artifact(run_id, cfg["artifact"])

    def full(run: dict[str, Any], flow: Any, required: set[str]) -> bool:
        """The run ran the full selection of the required check: of the workflow that produces it, started by a
        `pull_request`, `push` or `schedule` (never a `workflow_dispatch`, whose `tests` input narrows it to nothing or
        to a few ids), with a green job of each required check."""
        if run.get("workflow_id") != flow or run.get("event") not in FULL_EVENTS:
            return False
        return not required or required <= {
            job["name"] for job in run_jobs(run["id"]) if job.get("conclusion") == "success"
        }

    try:
        failed = read("failed-run", "failed")
        if failed is None:
            return Proved(why, lines)
        flow = failed.get("workflow_id")
        if failed.get("head_sha") != head or failed.get("conclusion") != "failure":
            why.append(f"{where}: run {failed['id']} is not a failure on the head {head}")
        required = required_checks(base) - OWN
        if required and not required & {job["name"] for job in run_jobs(failed["id"])}:
            why.append(
                f"{where}: run {failed['id']} is of a workflow that produces none of the required checks"
                f" ({', '.join(sorted(required))})"
            )
        got = tests(failed["id"])
        down = pipeline_down(failed["id"])
        if got is None and not down:
            why.append(
                f"{where}: run {failed['id']} published no `{cfg['artifact']}` artifact and no job shows CI down:"
                " the failed tests are unknown"
            )
        want = set(got.get("failed", [])) if got else set()
        infra = not want and down
        if not want and not infra and got is not None:
            why.append(
                f"{where}: run {failed['id']} failed with no failed test ids and no job shows CI down:"
                " a failure that is no test's is the change's own, so it is refused"
            )
        lines.append(
            f"{where}: failing run {link(failed)}: "
            + (
                "infra (no failed test ids), so only the smoke run and earlier green runs apply"
                if infra
                else f"{len(want)} failed test(s)"
            )
        )
        if not infra:
            earlier: dict[str, list[str]] = {}
            tip = merge_base(base, head)
            seen: set[int] = set()
            for run in workflow_runs(flow, branch=base) + workflow_runs(flow, head=tip):
                if run["id"] in seen or run.get("head_sha") == head:
                    continue
                seen.add(run["id"])
                if run.get("conclusion") != "failure" or not mine(run) or not fresh(run):
                    continue
                if not near(run["head_sha"], head):
                    continue
                for test in (tests(run["id"]) or {}).get("failed", []):
                    earlier.setdefault(test, []).append(link(run))
            for test in sorted(want):
                if test in earlier:
                    lines.append(
                        f"`{test}`: not caused by this change; it also failed in {', '.join(earlier[test])}"
                    )
                else:
                    lines.append(
                        f"`{test}`: unexplained; it failed on no recent run of main or the merge base"
                    )
                    why.append(
                        f"{where}: `{test}` is unexplained: only this change can explain it, so it is refused"
                    )
            rerun = read("rerun", "re-run")
            if rerun is not None:
                got_rerun = tests(rerun["id"])
                if (
                    rerun.get("head_sha") != head
                    or rerun.get("conclusion") != "success"
                    or rerun.get("workflow_id") != flow
                ):
                    why.append(
                        f"{where}: run {rerun['id']} is not a green run of the workflow on the head {head}"
                    )
                elif not got_rerun or not want <= set(got_rerun.get("selected", [])):
                    why.append(f"{where}: run {rerun['id']} did not re-run every failed test alone")
                else:
                    lines.append(
                        f"{where}: the failed tests passed alone on the head: {link(rerun)}"
                    )
        smoke = ids.get("smoke")
        if smoke:
            run = read("smoke", "smoke")
            if run is not None and (
                run.get("head_sha") != head
                or run.get("conclusion") != "success"
                or not full(run, flow, required)
            ):
                why.append(
                    f"{where}: run {smoke} is not a green full run of the required check on the head {head}"
                    " (a `workflow_dispatch` run, or one of another workflow, is not one)"
                )
            elif run is not None:
                lines.append(f"{where}: smoke run {link(run)}")
        elif smoke_recorded(head, cfg["smoke"]):
            lines.append(f"{where}: smoke: local-ci `{cfg['smoke']}` passed on the head's tree")
        else:
            why.append(
                f"{where}: no smoke proof on the head: `local-ci` of `{cfg['smoke']}` for its tree, or a green Actions run"
                " (`Smoke:`)"
            )
        good: set[int] = set()
        for raw in ids.get("earlier-runs", "").replace(",", " ").split():
            if not raw.isdigit() or int(raw) in good:
                continue
            run = run_info(int(raw))
            if (
                mine(run)
                and fresh(run)
                and run.get("conclusion") == "success"
                and full(run, flow, required)
                and run.get("head_sha") != head
                and near(run["head_sha"], head)
                and any(
                    compare(run["head_sha"], onto)["status"] in ("ahead", "identical")
                    for onto in (head, base)
                )
            ):
                good.add(run["id"])
                lines.append(f"{where}: earlier green run {link(run)}")
        if len(good) < cfg["earlier_runs"]:
            why.append(
                f"{where}: {len(good)} earlier green run(s) of the required check in the window, not the"
                f" {cfg['earlier_runs']} breakglass.earlier_runs asks"
            )
    except (subprocess.CalledProcessError, OSError, ValueError, KeyError) as exc:
        return Proved(
            [f"{where}: a run the proof names can't be read from GitHub: {stderr_of(exc)}"], lines
        )
    return Proved(why, lines, infra)


class Covered(NamedTuple):
    """breakglass_cover's answer: the lines that still hold the merge, and the lines to say beside them."""

    lines: list[str]
    said: list[str]


# a line ci() writes for a required check that is red, or one the head lacks, which a break-glass may cover; a pending
# one, or a head with more checks than one page, is nothing it covers
CI_RED = re.compile(r": `([^`]+)` is (\w+) on the head commit$")
CI_MISSING = re.compile(r": no `([^`]+)` on the head commit yet")


def breakglass_cover(pull: dict[str, Any], loop: str | None, lines: list[str]) -> Covered:
    """ci()'s lines for the head, as they stand with the owner's break-glass: with a current approval (standing) and
    every line a required check red or missing, none, and a line saying so; with a record that is no approval, the
    lines and what is wrong with it; with no record or status, or a pending check among the lines, the lines as they
    were. Every other proof stays required: this replaces the green gate and nothing else."""
    if not lines:
        return Covered(lines, [])
    names: dict[str, str] = {}
    for line in lines:
        if red := CI_RED.search(line):
            if red[2].upper() not in RED:
                return Covered(lines, [])
            names[red[1]] = "red"
        elif missing := CI_MISSING.search(line):
            names[missing[1]] = "missing"
        else:
            return Covered(lines, [])
    stand = standing(pull, loop)
    if not stand.held:
        return Covered(lines, [])
    if stand.why:
        return Covered(lines + stand.why, [])
    proved = breakglass_verify(pull, loop, stand.proof or {})
    if proved.why:
        return Covered(lines + proved.why, [])
    what = ", ".join(f"`{name}` {state}" for name, state in names.items())
    return Covered(
        [],
        [
            f"PR #{pull['number']}: required check {what}; break-glass approved by the owner on {pull['headRefOid']}",
            *proved.lines,
        ],
    )


def changed_lines(patch: str) -> list[tuple[list[str], list[str]]]:
    """Each run of changed lines in a file's patch, in order, as the lines it adds and the lines it removes; a context
    or `@@` line ends a run, and a line that ends without a newline is marked so."""
    runs: list[tuple[list[str], list[str]]] = []
    last: list[str] | None = None
    for line in patch.split("\n"):
        if line.startswith("\\") and last:  # `\ No newline at end of file`, about the line before
            last[-1] += "\n\\ no newline"
        elif line[:1] in ("+", "-"):
            if last is None:
                runs.append(([], []))
            last = runs[-1][0 if line[0] == "+" else 1]
            last.append(line[1:])
        else:
            last = None
    return runs


# the status a file has in the PR that undoes a change of that status
UNDONE = {"added": "removed", "removed": "added", "modified": "modified", "renamed": "renamed"}


def inexact(
    original: list[dict[str, Any]],
    revert: list[dict[str, Any]],
    number: int,
    undone: tuple[dict[str, tuple[str, str]] | None, dict[str, tuple[str, str]] | None],
    undoing: tuple[dict[str, tuple[str, str]] | None, dict[str, tuple[str, str]] | None],
) -> list[str]:
    """Why `revert` does not undo #number, both as GitHub's REST API lists a PR's files; empty when it does. Each file
    must have the inverse status and the inverse runs of changed lines in order, while line numbers and context move
    with main. Every path either touches must have, in `undoing` (the revert's merge base and head trees), the modes
    it had in `undone` (#number's base and merge commit trees) the other way round, absence included. A tree GitHub
    truncated is None. Trees map a path to its (mode, blob): a revert that touches only #number's paths and whose
    trees hold #number's blobs the other way round is exact whatever its diff looks like, since a diff can pair the
    same change's lines another way (#351)."""
    why: list[str] = []
    before, after = undone
    base, head = undoing
    trees = None not in (before, after, base, head)

    def paths(entries: list[dict[str, Any]]) -> set[str]:
        return {
            entry[name]
            for entry in entries
            for name in ("filename", "previous_filename")
            if entry.get(name)
        }

    touched = paths(original) | paths(revert)
    if (
        trees
        and touched == paths(original)
        and all(base.get(p) == after.get(p) and head.get(p) == before.get(p) for p in touched)
    ):
        return why

    def changes(entries: list[dict[str, Any]], inverted: bool) -> dict[tuple[str, str], Any]:
        found = {}
        for entry in entries:
            old, new = entry.get("previous_filename") or entry["filename"], entry["filename"]
            if (
                not entry.get("changes") or "patch" not in entry
            ):  # binary, too large, or only renamed or moded
                why.append(f"GitHub shows no diff of `{new}` to compare")
            runs = changed_lines(entry.get("patch") or "")
            status = entry.get("status", "")
            found[(new, old) if inverted else (old, new)] = (
                (UNDONE.get(status, f"no inverse of {status}"), [(r, a) for a, r in runs])
                if inverted
                else (status, runs)
            )
        return found

    def shown(old: str, new: str) -> str:
        return new if old == new else f"{old} -> {new}"

    expected, actual = changes(original, inverted=True), changes(revert, inverted=False)
    for key in sorted(expected.keys() | actual.keys()):
        if key not in actual:
            why.append(f"it leaves `{shown(key[1], key[0])}` as #{number} changed it")
        elif key not in expected:
            why.append(f"it changes `{shown(*key)}`, which #{number} did not")
        elif actual[key][0] != expected[key][0]:
            why.append(
                f"`{shown(*key)}` is {actual[key][0]}, and undoing #{number} needs {expected[key][0]}"
            )
        elif actual[key][1] != expected[key][1]:
            lines, undo = (
                Counter(
                    (sign, line) for run in runs for sign, side in zip("+-", run) for line in side
                )
                for runs in (actual[key][1], expected[key][1])
            )
            extra, missing = sum((lines - undo).values()), sum((undo - lines).values())
            why.append(
                f"`{shown(*key)}` has {extra} line(s) beyond the inverse of #{number}, {missing} missing"
                if extra or missing
                else f"`{shown(*key)}` changes the lines #{number} changed in another order"
            )
    if not trees:
        why.append("GitHub truncates a tree it would compare file modes in")
    else:
        for path in sorted(touched):
            for theirs, ours, where, when in (
                (after, base, "at the merge base", "after"),
                (before, head, "at the head", "before"),
            ):
                mode, wanted = (ours.get(path, ("absent",))[0], theirs.get(path, ("absent",))[0])
                if mode != wanted:
                    why.append(f"`{path}` has mode {mode} {where}, and {wanted} {when} #{number}")
    return why


def reverts(pull: dict[str, Any]) -> tuple[int | None, list[str]]:
    """The merged PR this one exactly reverts, or a line saying why its `Reverts #<n>` is no exact revert; (None, [])
    for a PR without one."""
    found = REVERTS.search(QUOTED.sub("", pull["body"] or ""))
    if not found:
        return None, []
    repo, number = found.group(1), int(found.group(2))
    base = pull["baseRepository"]["nameWithOwner"]
    if repo and repo.lower() != base.lower():
        why = [f"it names a PR of {repo}, and this is {base}"]
    elif not (original := merged_pull(number)):
        why = [f"#{number} is not a merged pull request"]
    else:
        changes, theirs = pr_changes(number), pr_changes(pull["number"])
        why = [
            f"GitHub lists {len(listed)} of {where}'s {total} files"
            for where, listed, total in (
                (f"#{number}", changes, original["changed_files"]),
                (f"PR #{pull['number']}", theirs, pull["files"].get("totalCount") or len(theirs)),
            )
            if len(listed) < total
        ] or inexact(
            changes,
            theirs,
            number,
            (tree(original["base"]["sha"]), tree(original["merge_commit_sha"])),
            (tree(merge_base(pull["baseRefOid"], pull["headRefOid"])), tree(pull["headRefOid"])),
        )
    if not why:
        return number, []
    return None, [
        f"PR #{pull['number']} is not an exact revert of #{number}: {'; '.join(why)}. It needs every proof of any PR"
    ]


def head_checks(
    pull: dict[str, Any], required: set[str]
) -> tuple[list[tuple[str, str]], int | None, set[str]]:
    """The state of the newest run of each check on the head the merge reads, as (name, state): `required` (empty:
    every check); how many checks GitHub returned when it holds more than that one page, else None; and the names
    whose only run is a draft's skip, which the ready PR's CI has not reached yet."""
    commits = pull["commits"]["nodes"]
    contexts = commits[0]["commit"]["statusCheckRollup"] if commits else None
    every = contexts["contexts"]["nodes"] if contexts else []
    more = (
        len(every)
        if contexts and (contexts["contexts"].get("totalCount") or 0) > len(every)
        else None
    )
    wanted = required
    # CI skips a draft, and GitHub counts the skipped run as passing: one completed before the newest ready-for-review
    # is the draft's and says nothing about the ready PR. A run that completed on the draft is the head's result.
    ready = max(
        (
            event["createdAt"]
            for event in pull["timelineItems"]["nodes"]
            if event.get("__typename") == "ReadyForReviewEvent"
        ),
        default="",
    )
    # A rerun, or a run cancelled by a newer one in its concurrency group, leaves several runs of one check on the
    # head; only the newest says whether it is green. One job name in two workflows is two checks.
    newest: dict[tuple[str, str], dict[str, Any]] = {}
    drafts: set[tuple[str, str]] = set()

    def skipped(node: dict[str, Any]) -> bool:
        return node.get("conclusion") == "SKIPPED" and (node.get("completedAt") or "") < ready

    # A workflow whose run since ready has finished never produces a name only its draft run had, such as a matrix
    # job's literal `matrix.part`, skipped before the matrix expanded. Only a finished run says so: a job that needs
    # another has no check run until it starts. A draft's skip is no such run, though GitHub may give it a
    # `startedAt` after its `completedAt`, and so after a ready right behind it.
    finished = {
        workflow(node)
        for node in every
        if not skipped(node)
        and started(node) >= ready
        and (node.get("checkSuite") or {}).get("status") == "COMPLETED"
    }
    for node in every:
        name = node.get("name") or node.get("context")
        if wanted and name not in wanted:
            continue
        if skipped(node):
            drafts.add((workflow(node), name))
            continue
        key = (workflow(node), name)
        if key not in newest or started(node) >= started(newest[key]):
            newest[key] = node
    checks = [
        (name, node.get("conclusion") or node.get("state") or node.get("status"))
        for (_, name), node in newest.items()
    ]
    # a draft skip is replaced only by its own workflow's run: a job of that name in another workflow says nothing
    return checks, more, {name for flow, name in drafts - newest.keys() if flow not in finished}


def ci(where: str, pull: dict[str, Any], required: set[str]) -> list[str]:
    """A line per check head_checks() reads that is not green on the head, or not there yet."""
    checks, more, drafts = head_checks(pull, required)
    wanted = required
    if wanted:
        missing = [f"`{name}`" for name in sorted(wanted - {name for name, _ in checks})]
    else:  # every check of none would pass a head CI has not reached yet, or one only the draft skipped
        missing = [f"`{name}`" for name in sorted(drafts)] or ([] if checks else ["check"])
    if more is not None and (missing or not wanted):
        return [f"{where} has more than {more} {PAGED}"]
    # ponytail: a job that skips for another reason in a workflow without `ready_for_review` never reruns, so it waits
    # for good; the line names the cause. Bound the wait by time since ready if a project hits it.
    late = " since the PR went ready (its workflow may lack the `ready_for_review` type)"
    return [
        f"{where}: no {name} on the head commit yet{late if name.strip('`') in drafts else ''}"
        for name in missing
    ] + [
        f"{where}: `{name}` is {state} on the head commit"
        for name, state in checks
        if state not in GREEN
    ]


def workflow(node: dict[str, Any]) -> str:
    """The name of the workflow a check run belongs to; empty for a status."""
    run = (node.get("checkSuite") or {}).get("workflowRun") or {}
    return (run.get("workflow") or {}).get("name", "")


def started(node: dict[str, Any]) -> str:
    """When a check run started, or a status was set; ISO 8601, so it orders as text."""
    return node.get("startedAt") or node.get("createdAt") or ""


# the environment variable naming the local deny list (denied), a file kept outside the repo
DENY_LIST = "LOOP_DENY_LIST"


def denied(text: str) -> None:
    """Refuse to post `text` when it names a term of the local deny list (denylist.py, which has the format and the
    one allowance: an Omnigent session link); a refusal exits 1 like any other."""
    try:
        denylist.check(text)
    except denylist.Denied as exc:
        raise Refused(str(exc)) from exc


def closing_issues(pull: dict[str, Any]) -> list[dict[str, Any]]:
    """GitHub's closing references into the PR's own repo plus every `#n` after a closing keyword, `Part of` or `Implements`
    in the body: GitHub sometimes never links a closing line, and has no API to set the link. A reference to another
    repo's issue is a different issue, whatever its number (closed()), and stays out of every gate."""
    repo = pull["baseRepository"]["nameWithOwner"]
    issues: list[dict[str, Any]] = [
        issue for issue in pull["closingIssuesReferences"]["nodes"] if in_repo(issue, repo)
    ]
    unlinked = sorted(set(named(pull["body"] or "")) - {issue["number"] for issue in issues})
    if unlinked:  # a `#n` that is a pull request is left out
        issues = issues + issues_of(unlinked)
    return issues


def public(text: str) -> str:
    """`text` as posted: the home directory written `~` and the temp dir `<tmp>`, pytest's `pytest-of-<user>/pytest-<n>`
    under it included, since a path under either (a log's, a cache's, a failing test's) names the person whose machine
    posted it, and GitHub's edit history keeps a comment's first text for good."""
    # the longest temp dir first and home last, since a temp dir can sit under /tmp or under home
    # ponytail: this process's temp dir and /tmp; another TMPDIR's paths stay, with only the account name masked
    tmps = {tempfile.gettempdir(), os.path.realpath(tempfile.gettempdir()), "/tmp"}
    for tmp in sorted(filter(None, (t.rstrip("/") for t in tmps)), key=len, reverse=True):
        text = re.sub(
            r"(?<![\w.~-])" + re.escape(tmp) + r"(?:/pytest-of-[^/\s]+(?:/pytest-\w+)?)?(?![\w.-])",
            "<tmp>",
            text,
        )
    if home := str(Path.home()).rstrip("/"):
        text = re.sub(re.escape(home) + r"(?![\w.-])", "~", text)
    return re.sub(r"pytest-of-[^/\s]+", "pytest-of-<user>", text)


DEFAULT_MACHINE_EXIT = getattr(os, "EX_CONFIG", 78)


def machine_exit_code() -> int:
    """The project's `loop.machine_exit` from policy (.gatekeeper.yml's `checks.machine_exit`), else EX_CONFIG (78)."""
    with contextlib.suppress(Refused, subprocess.CalledProcessError, OSError):
        configured = settings(project()[1]).get("machine_exit")
        if isinstance(configured, int) and 1 <= configured <= 255:
            return configured
    return DEFAULT_MACHINE_EXIT


class Refused(Exception):
    """A reason to stop with exit 1, printed as is."""


class MachineFault(Refused):
    """A host-level refusal (orchestration host, load/memory wait timeout) exiting with `machine_exit`."""

    def __init__(self, message: str, code: int | None = None) -> None:
        super().__init__(message)
        self.code = machine_exit_code() if code is None else code


class WrapperRefused(Refused):
    """machine_host's refusal of `host.heavy_wrapper` itself, the one host key a heavy step reads strictly
    (heavy_wrapper), since the wrapper decides whether the step takes a host slot at all."""


class Gone(Refused):
    """A strict read of a policy (`check setup`'s of the working tree) names a setting the pack no longer has; every
    other read drops it with an `ignored:` line (settings)."""


class Drifted(Refused):
    """judge_with_base's refusal of code or policy here that is not `origin/<base>`'s, which `land --wait` can catch up on."""

    def __init__(self, message: str, base: str) -> None:
        super().__init__(message)
        self.base = base


# Ports: the policy reaches the tracker, the forge and the evidence only through these operations, each a function of
# an adapter's `tracker`, `forge` or `evidence` (github_adapter.py's are the reference). An item is an issue or a PR by
# number; reads return nodes shaped as github_adapter.py's ISSUE and PULL queries read them, and a failed call raises
# subprocess.CalledProcessError with the tool's reason as its stderr. An approval record, a verdict's review and a
# check pass's comment are notes on the item the node's `comments` and `reviews` hold; a pass is also a record branch
# on origin, which is git (publish), and a commit status (evidence).
# ponytail: GitHub's node shapes are the data model; give the ports their own when a second adapter needs them.
PORTS = {
    # issue_node(n) (an issue, Refused for a PR), issues(numbers) (the issues among them), comment(n, body),
    # label(n, name, add), assign(n, login, add), close_issue(n), edit_comment(n, comment_id, body) (a comment's
    # text replaced; its id as the node's comments hold it)
    "tracker": (
        "issue_node",
        "issues",
        "comment",
        "label",
        "assign",
        "close_issue",
        "edit_comment",
    ),
    "forge": (
        "pull_request",  # (pr) -> the PR node, with its reviews, threads, checks, comments and closing issues
        "pull_status",  # (pr) -> {state, baseRefName, headRefOid, mergeable} alone, for a caller that reads no more
        "queue_watch",  # (prs) -> {pr: {state, headRefOid, isInMergeQueue, labels}}: a queue wait's poll, one call
        "current_pr",  # () -> the checkout's branch's open PR number, or None
        "pr_changes",  # (pr) -> each file the PR changes, with its patch
        "merged_pull",  # (pr) -> the merged PR with its head and merge commit, or None
        "merge_base",  # (base, head) -> the commit the PR's diff starts from
        "diff_lines",  # (base, head) -> per file, the lines a review at head can comment on
        "tree",  # (sha) -> {path: (mode, blob)} of the commit, or None when too large
        "head_pushed",  # (pull) -> when the head was pushed to the PR's branch, or None
        "merged_labelled",  # (branch, name) -> the merged PRs into branch carrying the label
        "open_pulls",  # (limit) -> up to limit open PRs, each with its number, branches, draft, body and closing issues
        "open_pull_files",  # (limit) -> up to limit open PRs, each with its number, base, head commit and changed paths
        "open_heads",  # () -> the head commit of every open PR
        "required_checks",  # (base) -> the checks the base requires, `queue` the merge method of a merge queue its
        # rules require (None, or no such attribute, without one)
        "default_branch",  # () -> the repository's default branch
        "repo_settings",  # () -> the repository's settings as the forge reads them (`allow_auto_merge`, `private`: True, False, or None when unread)
        "viewer",  # () -> the account running this, or None when the forge won't say
        "writer",  # (login) -> whether the account can write to the repo
        "throttle",  # (login=None) -> why the last writer read of login (None: viewer's) went unanswered when the
        # forge rate-limited it, else None
        "github_repo",  # (remote URL) -> the `owner/repo` it names on this forge, lowercased, or None
        "one_repo",  # () -> Refused when the checkout can't tell which repo its calls reach
        "ready",  # (pr, undo=False) -> marks a draft ready, or a ready PR a draft
        "merge",  # (pr, method, head) -> merges pinned to head, with the forge's default body
        "enqueue_pull",  # (pr, node, head, method) -> puts the PR in its base's merge queue pinned to head; its position, or None
        "dequeue_pull",  # (pr, node) -> takes the PR out of the merge queue
        "run_info",  # (run) -> an Actions run: repository, workflow_id, head_sha, conclusion, completed times
        "run_jobs",  # (run) -> its jobs, each with name, conclusion and steps
        "workflow_runs",  # (workflow, branch=None, head=None) -> the newest completed runs of a workflow
        "run_artifact",  # (run, name) -> the JSON in the run's artifact, or None
        "compare",  # (base, head) -> {status, ahead_by, behind_by} of head against base
        "commit_checks",  # (ref) -> {name: {conclusion, url, id, title, summary}} of the newest run of each check on the commit
        "job_log",  # (job) -> a check run's job log
        "flaky_issue_ids",  # () -> the test ids of the open issues titled `Flaky: <test id>`
        "commit_tree",  # (sha) -> the commit's tree SHA
        "repo_tags",  # (repo) -> {name: commit} of every tag of `repo`
        "tag_tree",  # (repo, tag) -> (commit, {path: (mode, blob)}) of tag `tag` of `repo`, or None when it has none
        "file_at",  # (ref, path, repo=None) -> the file's text at ref, of `repo` or this one, or None when absent
        "pusher",  # (ref) -> {after, login, app} of the newest push to the branch `ref`, `app` true for an app's account, or None
    ),
    # a commit's statuses, newest first, each with its context, state, description, creator and creation time
    # (statuses(sha)); one set (post_status(sha, context, description, state="success")); a verdict posted as a review
    # on its commit (post_review(pr, review)); an outdated note collapsed (minimize(id))
    "evidence": ("statuses", "post_status", "post_review", "minimize"),
}


def sibling(name: str) -> ModuleType:
    """The adapter module `<name>.py` beside this file, loaded by path, so two copies of the gatekeeper in one process
    (a project's and an installed one) each load their own; then given this file's Refused, public and denied, so a
    refusal it raises exits 1 and every text it posts is masked and checked as the gatekeeper's own."""
    spec = importlib.util.spec_from_file_location(
        f"{__name__}_{name}", Path(__file__).with_name(f"{name}.py")
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    module.Refused, module.public, module.denied = Refused, public, denied
    module.OWN_CHECKS = frozenset(OWN)
    return module


# importing approvals.py would cache its bytecode in the installed skill folder, an untracked change there
sys.dont_write_bytecode = True
github = sibling("github_adapter")
# every comment the loop writes: a heading, a short summary and the rest folded (folding.py)
folding = sibling("folding")
denylist = sibling("denylist")
job_helper = sibling("job")
# the issue and spec linter, tracker-agnostic: lint-issue hands it an item's text (lint_issue)
issue_lint = sibling("issue_lint")
# owned by issue_lint.py, so the linter and the gate read a spec alike: a migration row's claim, the line its
# sub-issue's body opens with, `Part of #<parent> (row <name>)`, a row of the parent's approved table, which then
# covers its spec (row_gap); the spec's sign-off record, a line of its own, `Sign-off: owner` or `Sign-off: none`
ROW, SIGNOFF = issue_lint.ROW, issue_lint.SIGNOFF
fold, machine = folding.fold, folding.machine
# the adapters a policy's `adapters` section may name, by name; another agent tree's adapter is added here
ADAPTERS: dict[str, Any] = {"github": github}
# each port's adapter while main() runs, read from the policy at the first call (port); GitHub's outside main()
using: dict[str, Any] | None = None


def adapters(policy: str | None) -> dict[str, Any]:
    """Each port's adapter, by the policy's `adapters` names (`github` for one it doesn't name); a name no adapter
    has is refused, naming it (settings() refuses it first), and so is an adapter lacking an operation of its port."""
    named = settings(policy).get("adapters", {})
    chosen = {}
    for name, operations in PORTS.items():
        adapter = named.get(name, "github")
        if adapter not in ADAPTERS:
            raise Refused(unknown_adapter(source(policy), name, adapter))
        chosen[name] = getattr(ADAPTERS[adapter], name, None)
        if missing := [op for op in operations if not hasattr(chosen[name], op)]:
            raise Refused(f"the {adapter} adapter's {name} port lacks {', '.join(missing)}")
    return chosen


def unknown_adapter(file: str, port_name: str, adapter: Any) -> str:
    return (
        f"{file}'s `adapters.{port_name}` names {adapter!r}, which no adapter implements:"
        f" {', '.join(sorted(ADAPTERS))}"
    )


def port(name: str) -> Any:
    """Port `name`'s adapter: GitHub's outside main(); in it, the default branch's policy's, read once at the first call."""
    global using
    if not running:
        return getattr(github, name)
    if using is None:
        # outside a checkout there is no policy, and the adapter says why it can't run
        try:
            toplevel()
        except Refused:
            using = adapters(None)
        else:
            # the default branch's policy whatever policy_from the first call sits in: the adapters are chosen before any
            # PR is read, so no PR's base can choose them, and a run's adapters don't depend on which call came first
            with policy_from(None):
                using = adapters(project()[1])
    return using[name]


# whether main() runs, so a port reads the policy's `adapters`; a test calling a function alone gets GitHub's
running = False


def through(name: str, operation: str) -> Callable[..., Any]:
    """`operation` of port `name`, called on the adapter in use at the call."""
    return lambda *args, **kwargs: getattr(port(name), operation)(*args, **kwargs)


issue_node, issues_of = through("tracker", "issue_node"), through("tracker", "issues")
label, assign = through("tracker", "label"), through("tracker", "assign")
close_issue = through("tracker", "close_issue")
pull_request, current_pr = through("forge", "pull_request"), through("forge", "current_pr")
queue_watch = through("forge", "queue_watch")
pull_status = through("forge", "pull_status")
pr_changes, merged_pull = through("forge", "pr_changes"), through("forge", "merged_pull")
tag_tree, file_at = through("forge", "tag_tree"), through("forge", "file_at")
repo_tags = through("forge", "repo_tags")
merge_base, diff_lines = through("forge", "merge_base"), through("forge", "diff_lines")
tree, head_pushed = through("forge", "tree"), through("forge", "head_pushed")
required_checks, default_branch = (
    through("forge", "required_checks"),
    through("forge", "default_branch"),
)
repo_settings = through("forge", "repo_settings")
viewer, writer = through("forge", "viewer"), through("forge", "writer")
throttle = through("forge", "throttle")
github_repo, one_repo = through("forge", "github_repo"), through("forge", "one_repo")
open_heads, open_pull_files = through("forge", "open_heads"), through("forge", "open_pull_files")
enqueue_pull, dequeue_pull = through("forge", "enqueue_pull"), through("forge", "dequeue_pull")
commit_checks, job_log = through("forge", "commit_checks"), through("forge", "job_log")
flaky_issue_ids = through("forge", "flaky_issue_ids")
pusher = through("forge", "pusher")
run_info, run_jobs = through("forge", "run_info"), through("forge", "run_jobs")
workflow_runs, run_artifact = through("forge", "workflow_runs"), through("forge", "run_artifact")
compare = through("forge", "compare")
commit_tree = through("forge", "commit_tree")
statuses, post_status = through("evidence", "statuses"), through("evidence", "post_status")
post_review, minimize = through("evidence", "post_review"), through("evidence", "minimize")


comment = through("tracker", "comment")
edit_comment = through("tracker", "edit_comment")


def merged_high(branch: str) -> list[int]:
    """The merged PRs into `branch` that carry `risk:high` (flag() adds it to each high-risk PR that lands)."""
    found: list[int] = port("forge").merged_labelled(branch, RISK_LABEL)
    return found


def open_pulls() -> list[dict[str, Any]]:
    """The repo's open PRs, up to OPEN_LIMIT, each with its number, branch, head commit, base, whether it is a draft, body and
    closing references (each naming its issue's repo as `nameWithOwner`, as the PR query does), in one call."""
    found: list[dict[str, Any]] = port("forge").open_pulls(OPEN_LIMIT)
    return found


def read(path: Path) -> str:
    try:
        return path.read_text()
    except OSError as exc:
        raise Refused(f"{path}: {exc.strerror}") from exc


def toplevel() -> Path:
    """The checkout's root, so a run from a subdirectory reads the same files."""
    try:
        return Path(git("rev-parse", "--show-toplevel").strip())
    except subprocess.CalledProcessError as exc:
        raise Refused("not in a git checkout: run from the repo's checkout") from exc


def forge(root: Path | str | None = None) -> str:
    """The remote this checkout's forge is on: the current branch's upstream's, else `forge_remote` in
    .gatekeeper.yml, else `origin` (loop_events.forge_remote), so a worktree whose branch tracks a fork
    judges and fetches from the fork's repo, not the upstream's."""
    prefix = ["-C", str(root)] if root else []
    return loop_events.forge_remote(root, lambda *args: git(*prefix, *args))


def working_tree(root: Path) -> bool:
    """Whether the clone at `root` has its files checked out: False when HEAD names a commit and there is no index, as
    in a `--no-checkout` clone or worktree that a host keeps only to launch cloud sessions from."""
    index = subprocess.run(
        ["git", "-C", str(root), "rev-parse", "--path-format=absolute", "--git-path", "index"],
        capture_output=True,
        text=True,
        check=False,
    ).stdout.strip()
    born = subprocess.run(
        ["git", "-C", str(root), "rev-parse", "--verify", "-q", "HEAD^{commit}"],
        capture_output=True,
        check=False,
    )
    return born.returncode != 0 or not index or Path(index).exists()


@functools.cache
def policy_ref(root: Path) -> str | None:
    """Where the policy files are read: None in a clone with a working tree, whose files they are (judge_with_base
    refuses a land or merge check where they differ from the base's); in one without, origin's default branch's
    remote-tracking ref, fetched once per run, since its files are the ones main holds and the host needs no checkout.
    A failed fetch is refused, since the ref as last fetched may hold an older policy than main's now."""
    if working_tree(root):
        return None

    def run(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["git", "-C", str(root), *args], capture_output=True, text=True, check=False
        )

    if not (name := default_base(str(root))):
        raise Refused(
            f"{root} has no working tree and origin names no default branch, so there is no policy to read:"
            " run where the files are checked out"
        )
    ref = f"refs/remotes/{forge(root)}/{name}"
    if run("fetch", "-q", forge(root), f"+refs/heads/{name}:{ref}").returncode:
        raise Refused(
            f"{root} has no working tree and {forge(root)}/{name} could not be fetched, so the policy would be the last"
            " fetched one: retry, or run where the files are checked out"
        )
    return ref


def shown_at(root: Path, ref: str, path: Path) -> bytes | None:
    """`path`'s bytes at `ref`, None where the ref holds no such file."""
    found = subprocess.run(
        ["git", "-C", str(root), "show", f"{ref}:{path.as_posix()}"],
        capture_output=True,
        check=False,
    )
    return found.stdout if found.returncode == 0 else None


def policy_tree(root: Path) -> str | None:
    """The ref whose files the policy is read from (policy_file): origin's default branch in a clone with no working
    tree (policy_ref), else `origin/<base>` of the PR the run acts on (policy_from); None where the policy is the
    working tree's, which has no such ref."""
    if (ref := policy_ref(root)) is not None:
        return ref
    found = policy_base(str(root), POLICY_BASE.get())
    return found[1] if found else None


def policy_bytes(root: Path, path: Path) -> bytes | None:
    """A policy file's bytes as this run reads it (policy_ref): the working tree's, else origin's default branch's."""
    if (ref := policy_ref(root)) is not None:
        return shown_at(root, ref, path)
    try:
        return (root / path).read_bytes()
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise Refused(f"{root / path}: {exc.strerror}") from exc


# the base the PR a command acts on merges onto, which project() reads the policy from (policy_from); None: the
# default branch, for a command with no PR
POLICY_BASE: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "POLICY_BASE", default=None
)


@contextlib.contextmanager
def policy_from(base: str | None) -> Any:
    """Read the policy from `origin/<base>` for what runs inside, every project() call down to gate() and gate_plan():
    the entry point that has a PR (check, land, local-ci <pr>, batch, go, brief) sets its base once, so no
    caller looks it up again. None leaves the default branch."""
    token = POLICY_BASE.set(base)
    try:
        yield
    finally:
        POLICY_BASE.reset(token)


def project(*, base: str | None = None) -> tuple[str | None, str | None]:
    """The base's .gatekeeper.yml as (tracker, policy), each None where it lacks it: the policy is the file (a Policy),
    the tracker the same text where it holds a `tracker:` section, so a repo without the file has no rules and its
    issues no label shape. The file is read from `origin/<base>` (policy_file), the ref `land` builds its merge on:
    `base`, else the one policy_from set, else the default branch, so a PR can't loosen its own gate and a checkout
    behind its base can't hold an old one; a copy in the working tree that differs gets one stderr line naming both
    commits, and the base's is used. Without that ref (no origin) the working tree's is read, with one stderr line
    saying so. Settings off their schema are refused here, before any proof is printed or any PR touched."""
    root, base = toplevel(), base or POLICY_BASE.get()
    text = policy_file(root, POLICY, base)
    return split_policy(targeted(text, lambda: base or default_base(str(root))))


def split_policy(text: str | None) -> tuple[str | None, str | None]:
    """(tracker, policy) of .gatekeeper.yml's `text` (project): the policy checked against its schema here."""
    if text is None:
        return None, None
    policy = Policy(text)
    found = settings(policy)
    return (policy if "tracker" in found else None), policy


def legacy_policy_files(root: Path, tip: str | None) -> list[Path]:
    """Legacy Markdown policy files present when `.gatekeeper.yml` is absent (#4188): checked in the working tree
    when one exists, else in `tip` (the base ref of a clone with no working tree)."""
    if working_tree(root):
        return [p for p in LEGACY_POLICY_FILES if (root / p).is_file()]
    if tip is None:
        return []
    found = []
    for p in LEGACY_POLICY_FILES:
        if (
            subprocess.run(
                ["git", "-C", str(root), "cat-file", "-e", f"{tip}:./{p.as_posix()}"],
                capture_output=True,
                check=False,
            ).returncode
            == 0
        ):
            found.append(p)
    return found


def legacy_layout_refusal(files: list[Path]) -> str:
    """Fail-closed refusal naming the legacy Markdown policy files and the migration path (#4188)."""
    found = ", ".join(p.as_posix() for p in files)
    return (
        f"found legacy policy file(s) ({found}) without `{POLICY}`: since v0.37.44 the pack reads policy only from"
        " `.gatekeeper.yml` and `.agents/loop.yml`, so this repo would otherwise run ungated (fail-open)."
        " Migrate to `.gatekeeper.yml` + `.agents/loop.yml` (update via Copier from project-templates >="
        " v0.21.0-dev.3, or follow gatekeeper's policy.md migration steps) and remove the legacy Markdown files."
    )


def policy_file(root: Path, path: Path, base: str | None = None) -> str | None:
    """`path` as project() reads it: from `origin/<base>` (policy_base), None where the base lacks it, printing
    `differs` once when the working tree's copy is another; from the working tree, printing `unbased` once, when there
    is no such ref."""
    policy_ref(
        root
    )  # a clone with no working tree: origin's default branch fetched once, a failed fetch refused
    found = policy_base(str(root), base)
    held = read(root / path) if (root / path).exists() else None
    if found is None:
        if not working_tree(root):  # no files to fall back to: empty policy would judge by defaults
            raise Refused(
                f"{root} has no working tree and no {forge(root)}/{base or default_base(str(root))} ref, so there is no"
                " policy to read: fetch that base, or run where the files are checked out"
            )
        unbased(str(root))
        if path == POLICY and held is None and (legacy := legacy_policy_files(root, None)):
            raise Refused(legacy_layout_refusal(legacy))
        return held
    ref, tip = found
    shown = subprocess.run(
        ["git", "-C", str(root), "show", f"{tip}:./{path.as_posix()}"],
        capture_output=True,
        text=True,
        check=False,
    )
    based = shown.stdout if shown.returncode == 0 else None
    if based is None and held is not None and BOOTSTRAP.get() and working_tree(root):
        # the PR that adds the file (a migration to it): the base has no gate to weaken yet, so local-ci and
        # affected-tests run the checks the PR brings; every merge-judging command keeps the base's (none)
        bootstrapped(path.as_posix(), ref)
        return held
    if (
        path == POLICY
        and based is None
        and held is None
        and (legacy := legacy_policy_files(root, tip))
    ):
        raise Refused(legacy_layout_refusal(legacy))
    if held != based and working_tree(root):  # with no working tree there is no copy to differ
        head = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            check=False,
        ).stdout.strip()
        differs(path.as_posix(), head or "no commit", ref, tip)
    return based


# set by local-ci and affected-tests alone (bootstrap): where `origin/<base>` holds no .gatekeeper.yml and the working
# tree does, policy_file reads the working tree's, saying so once; a merge-judging command (check merge, check build,
# land, check rerun) never sets it, so with `origin/<base>` there it reads the base's file or none
BOOTSTRAP: contextvars.ContextVar[bool] = contextvars.ContextVar("BOOTSTRAP", default=False)
# the verbs that read the working tree's .gatekeeper.yml where the base has none (BOOTSTRAP)
BOOTSTRAPPING = ("local-ci", "affected-tests")


@contextlib.contextmanager
def bootstrap() -> Any:
    """Within the block, a base without .gatekeeper.yml reads the working tree's copy (BOOTSTRAP)."""
    token = BOOTSTRAP.set(True)
    try:
        yield
    finally:
        BOOTSTRAP.reset(token)


@functools.cache
def bootstrapped(path: str, ref: str) -> None:
    """One line per run, however often the policy is read."""
    print(
        f"approvals.py: {ref} has no {path} yet, so this run reads the working tree's (the PR that adds it)",
        file=sys.stderr,
    )


# set to any value, project() reads the working tree's policy files, never `origin/<base>`'s: for tests and previews
# that edit the policy after opening PRs. A real run leaves it unset, so a PR cannot loosen its own gate.
WORKING_TREE_POLICY = "GATEKEEPER_POLICY_FROM_WORKING_TREE"


def policy_base(root: str, base: str | None = None) -> tuple[str, str] | None:
    """The ref the policy is read from in the checkout at `root`, `origin/<base>` (`base`, else its default branch:
    default_base), and that ref's commit now, since `land` fetches it during a run; None without such a ref."""
    if os.environ.get(
        WORKING_TREE_POLICY
    ):  # a test or preview that edits the policy in the working tree
        return None
    base = base or default_base(root) or ""  # none: `refs/remotes/origin/` names no commit
    tip = subprocess.run(
        [
            "git",
            "-C",
            root,
            "rev-parse",
            "--verify",
            "--quiet",
            f"refs/remotes/{forge(root)}/{base}^{{commit}}",
        ],
        capture_output=True,
        text=True,
        check=False,
    ).stdout.strip()
    return (f"{forge(root)}/{base}", tip) if tip else None


def default_base(root: str) -> str | None:
    """The default branch of the checkout at `root`, as its forge's remote names it now, else as the clone recorded it
    (loop_events.default_branch, which asks once per run); None when neither answers."""
    return loop_events.default_branch(root, forge(root))


@functools.cache
def unbased(root: str) -> None:
    """One line per run and checkout, however often the policy is read; none for a directory that is no checkout (a
    test's, since toplevel() refuses one), which has no base to fall back from."""
    inside = subprocess.run(
        ["git", "-C", root, "rev-parse", "--is-inside-work-tree"], capture_output=True, check=False
    )
    if inside.returncode:
        return
    why = (
        f"{WORKING_TREE_POLICY} is set"
        if os.environ.get(WORKING_TREE_POLICY)
        else "no origin/<base> ref"
    )
    print(f"approvals.py: {why}, so the policy is read from the working tree", file=sys.stderr)


@functools.cache
def differs(path: str, head: str, ref: str, tip: str) -> None:
    """One line per run, file and pair of commits, however often the policy is read."""
    print(
        f"approvals.py: {path} in the working tree (at {head}) differs from {ref}'s (at {tip}): using {ref}'s",
        file=sys.stderr,
    )


def chosen(policy: str | None) -> str | None:
    """.gatekeeper.yml's text as the policy (a Policy), None where there is none; settings off their schema are refused
    here."""
    return split_policy(policy)[1]


def base_policy(base: str, checkout: str | None) -> str | None:
    """The policy on `origin/<base>` after a fetch of it, since a branch's own edit of the policy is not the one the
    owner approved; `checkout`, project()'s, when that ref holds no .gatekeeper.yml (or no fetch ever made it). A failed
    fetch reads the ref as last fetched."""
    root = toplevel()
    ref = f"refs/remotes/{forge(root)}/{base}"
    subprocess.run(
        ["git", "-C", str(root), "fetch", "-q", forge(root), f"+refs/heads/{base}:{ref}"],
        capture_output=True,
        check=False,
    )
    found = subprocess.run(
        ["git", "-C", str(root), "show", f"{ref}:{POLICY.as_posix()}"],
        capture_output=True,
        text=True,
        check=False,
    )
    if found.returncode:
        return checkout
    return chosen(targeted(found.stdout, base))


def adopted(issues: list[dict[str, Any]], loop: str | None) -> list[dict[str, Any]]:
    """adopting, recording: the issues after each approver's label it finds is recorded as their approval."""
    return adopting(issues, loop, record=True)


def adopting(issues: list[dict[str, Any]], loop: str | None, record: bool) -> list[dict[str, Any]]:
    """The issues, each read again after recording an `approved:<point>` label a person (labelled_by_person: whoever
    GitHub let add it, never a bot) added after the spec's or plan's last edit as their approval (approve), which also
    removes `needs-owner`, printing a line for each; a label added before that edit gets a line saying so and changes
    nothing, nor does a bot's. Without `record`, the same decision read-only, for a command that writes nothing (rerun_state, under a CI
    token that can't write): no approval is recorded and nothing printed, and each issue it would record comes back
    as the record leaves its labels, `needs-owner` gone."""
    found = []
    for issue in issues:
        number, recorded = issue["number"], False
        for point in POINTS:
            holder = spec_holder(issue) if point == "spec" else headed(issue, "## Plan")
            name = f"approved:{point}"
            if holder is None or name not in names(issue):
                continue
            value = texted(holder)
            if current(issue, point, point, versions(holder, point), "owner"):
                continue  # the record already stands
            added = [
                event
                for event in events(issue, "LabeledEvent")
                if (event.get("label") or {}).get("name") == name
            ]
            if not added or not labelled_by_person(added[-1]):
                continue
            if line := stale_label(issue, point):
                if record:
                    print(line)
                continue
            if not record:
                labels = [
                    label for label in issue["labels"]["nodes"] if label["name"] != NEEDS_OWNER
                ]
                issue = {**issue, "labels": {**issue["labels"], "nodes": labels}}
                continue
            approve(point, number, value)
            recorded = True
            print(
                f"#{number}: recorded the approver's `{name}`, added after the {point}'s last edit, as their approval"
            )
        found.append(issue_node(number) if recorded else issue)
    return found


def gated(
    point: str, pull: dict[str, Any], tracker: str | None, loop: str | None
) -> tuple[list[str], list[dict[str, Any]]]:
    """Every missing proof at `point`, and the issues the PR names (none for an exact revert, which needs no spec: risk()
    reads its issues from `named` and the reverted PR's risk from `reverted` instead). At merge, a PR that itself carries
    `needs-owner` waits for the owner, and one that carries `loop:hold` is held by its lead or another coordinator, so no
    batch takes either."""
    held = (
        [f"#{pull['number']} waits for the owner ({NEEDS_OWNER})"]
        if point == "merge" and NEEDS_OWNER in names(pull)
        else []
    ) + (
        [f"#{pull['number']} is held ({HOLD}): see the hold comment on the PR"]
        if point == "merge" and HOLD in names(pull)
        else []
    )
    revert, found = reverts(pull)
    found = held + found
    if revert:
        pull["named"], pull["reverted"] = closing_issues(pull), reverted(revert)
        return found + proofs(point, pull, [], loop, revert), []
    issues = adopted(closing_issues(pull), loop)
    # a mechanical bump, or a matching bot lane with `waive: [issue]`, names no issue: there is no spec to build from;
    # nor does a PR into a base that requires none (spec_exempt)
    if issues or not (
        spec_exempt(loop) or "issue" in bot_waives(pull, loop) or machine_made(pull, loop)
    ):
        found += problems(issues, None if tracker is None else label_names(tracker))
    found += closes_nothing(pull, issues, loop)
    return found + proofs(point, pull, issues, loop, revert), issues


def machine_made(pull: dict[str, Any], loop: str | None) -> bool:
    """Whether the PR is a mechanical bump the gate itself proves (#2040): a pack bump (mechanical: a `bot` section's
    `branch` PR whose `apm.yml` moves only the pack's `ref:` line, the rest its lock and generated files) or a pin to a
    released pack tag byte for byte (pin_target). Such a PR names no issue and needs none. A `branch` section alone
    is not enough, since it vouches only for the paths, not the change; and the release fold, which only CI's
    `release-verify` checks, still names its issue. Read only when the PR names no issue, since both read the forge."""
    return mechanical(pull, loop) is None or pin_target(pull) is not None


def closes_nothing(
    pull: dict[str, Any], issues: list[dict[str, Any]], loop: str | None
) -> list[str]:
    """A line when the PR closes no open issue: GitHub lists a PR in an issue's Development panel (and the issue in
    the PR's) only for a closing keyword, so a PR that only says `Part of #n` shows on no issue. A slice of an epic closes
    its own sub-issue, never the epic. A PR naming no issue at all is problems()'s refusal, not repeated here; a revert has its own path (gated),
    and a verified release pin bump (pin_target) and a PR a `bot` section covers (exempting: the release workflow's
    fold, whose `Part of` names a standing release epic that stays open across releases) are exempt."""
    if not issues:
        return []
    mine = closed(pull, pull["baseRepository"]["nameWithOwner"], loop)
    # a merged PR's issue is closed by that merge: it was open when the PR was judged, so closed now is no finding
    live = {"OPEN", "CLOSED"} if pull.get("state") == "MERGED" else {"OPEN"}
    if any(i["number"] in mine and str(i.get("state", "OPEN")).upper() in live for i in issues):
        return []
    if pin_target(pull) is not None:  # a verified release pin bump has no issue to close
        return []
    # a bot's PR, the release fold among them, finishes no issue of its own
    if laning(pull, loop) is not None:
        return []
    return [
        (
            "the PR closes no open issue: GitHub lists a PR on an issue's Development panel only for a closing keyword, so"
            " `Part of` alone leaves it on none. Add `Closes #<n>` for the issue it finishes; a slice of an epic gets its own"
            " sub-issue to close, never the epic"
        )
    ]


def reverted(number: int) -> str | None:
    """Why an exact revert of #number is high risk for what it reverts, or None: `risk:high` on #number, or #number's
    last verdict judging it high (judged), since undoing a high-risk change (or re-landing one, a revert of its
    revert) changes as much as making it."""
    original = pull_request(number)
    if RISK_LABEL in names(original):
        return f"`{RISK_LABEL}` is on #{number}, which it reverts"
    if why := judged(original):
        return f"it reverts #{number}, and {why}"
    return None


# what GitHub says of a PR number no PR has: GraphQL's refusal, REST's 404
NO_PULL = ("Could not resolve to a PullRequest", "Not Found")


# the pack's scripts as a repo's mise tasks and workflows name them, and the one way each must not be run: a bare
# python, which has no PyYAML; `uv run` (or the script's own shebang) installs it
# a pack script's file name, which must start its path component (after the start, whitespace, `/` or a quote,
# the only real starts), so a consumer's own `pr_board.py`, `my:board.py` or `my+board.py` is not the pack's
PACK_NAME = r"(?<![^\s/'\"])(?:approvals|gatekeeper|labels|board)\.py\b"
PACK_SCRIPT = re.compile(PACK_NAME)
BARE_PYTHON = re.compile(r"\bpython[\d.]*\s+(?:-\S+\s+)*\S*?" + PACK_NAME)
MISE_CONFIGS = (
    "mise*.toml",
    ".mise*.toml",
    ".config/mise*.toml",
    ".config/mise/*.toml",
    "mise/config*.toml",
    ".mise/config*.toml",
)
MISE_TASK_DIRS = ("mise-tasks", ".mise-tasks", ".mise/tasks", ".config/mise/tasks", "mise/tasks")


def tree_names(root: Path, ref: str) -> list[str]:
    """Every file path `ref` holds, relative to the repo root; none where git can't list it."""
    found = subprocess.run(
        ["git", "-C", str(root), "ls-tree", "-r", "--name-only", ref],
        capture_output=True,
        text=True,
        check=False,
    )
    return found.stdout.splitlines() if found.returncode == 0 else []


def text_at(root: Path, ref: str | None, path: Path) -> str:
    """`path`'s text in the working tree, or at `ref` (empty where the ref holds no such file)."""
    if ref is None:
        return read(path)
    return (shown_at(root, ref, path.relative_to(root)) or b"").decode(errors="replace")


def mise_files(root: Path, ref: str | None = None) -> list[Path]:
    """The mise configs and file tasks of the repo, in every place mise reads them: the working tree's, or those `ref`
    holds."""
    if ref is not None:
        names = tree_names(root, ref)
        return sorted(
            root / name
            for name in names
            if any(
                fnmatch.fnmatchcase(name, pattern) and name.count("/") == pattern.count("/")
                for pattern in MISE_CONFIGS
            )
            or any(name.startswith(f"{folder}/") for folder in MISE_TASK_DIRS)
        )
    configs = {path for pattern in MISE_CONFIGS for path in root.glob(pattern) if path.is_file()}
    tasks = {path for name in MISE_TASK_DIRS for path in (root / name).rglob("*") if path.is_file()}
    return sorted(configs | tasks)


def flat(body: object) -> str:
    """A mise task's text (a string, or a table or list holding strings) as lines."""
    if isinstance(body, dict):
        body = list(body.values())
    return "\n".join(map(flat, body)) if isinstance(body, list) else str(body)


def runs_task(text: str, task: str) -> bool:
    """Whether a `mise run` command in the text names the task; a command ends at a newline or a shell operator."""
    return bool(re.search(rf"mise run\b[^\n;&|]*[ '\"]{re.escape(task)}\b", text))


def task_bodies(root: Path, ref: str | None = None) -> dict[str, str]:
    """Each mise task's command text by name: `[tasks.<name>]` tables, the `[tasks]` table form, and file tasks (named
    by their path, `/` as `:`). Needs tomllib (Python 3.11+), imported here so the other commands still start on the
    pack's 3.9."""
    import tomllib

    bodies: dict[str, str] = {}
    for path in mise_files(root, ref):
        if path.suffix == ".toml":
            try:
                tasks = tomllib.loads(text_at(root, ref, path)).get("tasks") or {}
            except tomllib.TOMLDecodeError:
                continue
            for task, body in tasks.items():
                bodies[task] = bodies.get(task, "") + flat(body)
        else:
            folder = next(d for d in MISE_TASK_DIRS if (root / d) in path.parents)
            task = ":".join(path.relative_to(root / folder).parts)
            bodies[task] = bodies.get(task, "") + text_at(root, ref, path)
    return bodies


def tasks_matching(bodies: dict[str, str], found: Callable[[str], bool]) -> set[str]:
    """The tasks whose text `found` accepts, directly or through `mise run <task>` of one that does."""
    named: set[str] = set()
    while grew := {
        task
        for task, body in bodies.items()
        if task not in named and (found(body) or any(runs_task(body, other) for other in named))
    }:
        named |= grew
    return named


def pack_tasks(root: Path) -> set[str]:
    """The names of the mise tasks that run a pack script, directly or through `mise run <task>` of one that does."""
    return tasks_matching(task_bodies(root), lambda body: bool(PACK_SCRIPT.search(body)))


RERUN_STEP = re.compile(r"\blocal-ci\b[^\n;&|]*--rerun\b")


def rerun_workflow_gap(
    root: Path, loop: str | None, level: str, ref: str | None = None
) -> str | None:
    """A line, or None: `levels.<level>.rerun` is on, and no workflow under
    .github/workflows runs `local-ci --record --rerun`, in a step or through a mise task a step runs, so the rerun
    record `rerun_gap` waits on can never come: a setup problem, not a wait. ponytail: a text scan of the workflows and
    of mise's tasks, as setup_problems reads them (#2473's open question); where mise's TOML can't be read (Python
    before 3.11) the tasks are not scanned, so a rerun run only through a task reads as present, never as missing.
    With `ref` the files are read from that ref, as the policy is (policy_tree), so a clone with no working tree sees
    the base's workflows; a ref git can't list reads as present too, since nothing then shows one missing."""
    if not levels(loop)[level].get("rerun"):
        return None
    flows = sorted((root / ".github" / "workflows").glob("*.y*ml")) if ref is None else []
    if ref is not None:
        names = tree_names(root, ref)
        if not names:
            return None
        flows = [
            root / name
            for name in names
            if fnmatch.fnmatchcase(name, ".github/workflows/*.y*ml") and name.count("/") == 2
        ]
    try:
        tasks = tasks_matching(task_bodies(root, ref), lambda body: bool(RERUN_STEP.search(body)))
    except ImportError:
        return None
    for path in flows:
        try:
            jobs = (yaml.safe_load(text_at(root, ref, path)) or {}).get("jobs") or {}
        except (yaml.YAMLError, AttributeError):
            continue
        for body in jobs.values():
            runs = "\n".join(
                str(step.get("run", ""))
                for step in (body.get("steps") or [] if isinstance(body, dict) else [])
                if isinstance(step, dict)
            )
            if RERUN_STEP.search(runs) or any(runs_task(runs, task) for task in tasks):
                return None
    return (
        f"`levels.{level}.rerun` asks an independent rerun, but no workflow under .github/workflows runs"
        " `local-ci --record --rerun` (directly or through a mise task), so the rerun record can't come: add a rerun"
        f" workflow, or set `levels.{level}.rerun: false` in .gatekeeper.yml"
    )


def loop_refs_workflow_gap(root: Path, loop: str | None) -> str | None:
    """A line, or None: the GitHub forge adapter is active, and no workflow under .github/workflows moves cloud
    `loop-gate/` and `loop-event/` branches to `refs/loop/` (#4152). A warning in `check setup`, not a refusal."""
    if settings(loop).get("adapters", {}).get("forge", "github") != "github":
        return None
    workflows = root / ".github" / "workflows"
    if workflows.is_dir():
        for path in sorted(workflows.glob("*.y*ml")):
            try:
                doc = yaml.safe_load(path.read_text()) or {}
            except (OSError, yaml.YAMLError):
                continue
            if not isinstance(doc, dict):
                continue
            triggers = doc.get(True) if True in doc else doc.get("on")
            if not isinstance(triggers, dict):
                continue
            push = triggers.get("push")
            branches = push.get("branches") if isinstance(push, dict) else None
            push_matches = isinstance(branches, list) and (
                any(str(b).startswith("loop-gate/") for b in branches)
                and any(str(b).startswith("loop-event/") for b in branches)
            )
            scheduled_sweep = bool(triggers.get("schedule"))
            if not (push_matches or scheduled_sweep):
                continue
            jobs = doc.get("jobs") or {}
            if not isinstance(jobs, dict):
                continue
            for body in jobs.values():
                if not isinstance(body, dict):
                    continue
                runs = "\n".join(
                    str(step.get("run", ""))
                    for step in (body.get("steps") or [])
                    if isinstance(step, dict)
                )
                if "refs/loop/" in runs and (
                    push_matches or ("loop-gate/" in runs and "loop-event/" in runs)
                ):
                    return None
    return (
        "no workflow under .github/workflows moves cloud `loop-gate/` and `loop-event/` branches to `refs/loop/`:"
        " copy gatekeeper's `loop-refs.yml` to `.github/workflows/loop-refs.yml`"
    )


def setup_problems(root: Path) -> list[str]:
    """Where the repo's own loop steps would exit non-zero for a reason the policy parse can't show: a pack script run
    by a bare python in a mise config or workflow (no PyYAML), and a workflow job that runs one through a mise task
    after `jdx/mise-action` was told not to install (`install: false`, or `install_args` without uv), so there is no
    `uv`. ponytail: a text scan of mise.toml and .github/workflows, not a run of each step, which needs the forge;
    the upgrade is `check setup --run`, executing each task against a stub forge."""
    try:
        tasks = pack_tasks(root)
    except ImportError:
        refusal = (
            "check setup reads mise's TOML with tomllib, which needs Python 3.11 or later: "
            "run `uv run --python '>=3.11' <path to>/approvals.py check setup`"
        )
        return [refusal]
    found = []
    workflows = sorted((root / ".github" / "workflows").glob("*.y*ml"))
    for path in mise_files(root) + workflows:
        for number, line in enumerate(read(path).splitlines(), 1):
            if BARE_PYTHON.search(line):
                found.append(
                    f"{path.relative_to(root)}:{number}: `{line.strip()}` runs a pack script with a bare python, "
                    "which has no PyYAML: run it with `uv run <script>`"
                )
    for path in workflows:
        try:
            jobs = (yaml.safe_load(read(path)) or {}).get("jobs") or {}
        except yaml.YAMLError:
            continue
        for job, body in jobs.items():
            steps = body.get("steps") or [] if isinstance(body, dict) else []
            withs = [
                step.get("with") or {}
                for step in steps
                if "mise-action" in str(step.get("uses", ""))
            ]
            skipped = any(
                str(w.get("install", True)).lower() == "false"
                or ("install_args" in w and not re.search(r"\buv\b", str(w["install_args"])))
                for w in withs
            )
            runs = "\n".join(str(step.get("run", "")) for step in steps)
            runs_pack = PACK_SCRIPT.search(runs) or any(runs_task(runs, task) for task in tasks)
            # another step that installs uv (mise install, setup-uv) makes the skip harmless; step order is not read
            installs_uv = any(
                "setup-uv" in str(step.get("uses", ""))
                or re.search(r"\bmise install\b", str(step.get("run", "")))
                for step in steps
            )
            if skipped and runs_pack and not installs_uv:
                found.append(
                    f"{path.relative_to(root)}: job `{job}` runs a pack script but mise-action installs no uv "
                    "(`install: false`, or `install_args` without uv): set `install_args: uv`"
                )
    return found


# PBT profile overrides in PR CI workflows that break R1/R5 determinism when `practice.test` enables a PBT skill (#4225)
_PBT_VAL = r"""(?P<q>['"]?)(?P<val>\$\{\{[^}]*\}\}|[^'"\s`]+)(?P=q)"""
PBT_PROFILE_FLAG = re.compile(rf"""--hypothesis-profile(?:=|\s+){_PBT_VAL}""")
PBT_SEED_RANDOM = re.compile(
    r"""--hypothesis-seed(?:=|\s+)(?P<q>['"]?)random(?P=q)(?=\s|$|;|&|\|)"""
)
PBT_ENV_INLINE = re.compile(
    rf"""\b(?P<var>HYPOTHESIS_PROFILE|PBT_PROFILE|FC_PROFILE|FAST_CHECK_PROFILE)={_PBT_VAL}"""
)
PBT_ENV_VARS = ("HYPOTHESIS_PROFILE", "PBT_PROFILE", "FC_PROFILE", "FAST_CHECK_PROFILE")
PR_TRIGGERS = ("pull_request", "pull_request_target", "merge_group")
GHA_TOKEN = re.compile(
    r"""\s*(?:(?P<op>\|\||&&|==|!=|[!()])|'(?P<sq>(?:''|[^'])*)'|"(?P<dq>[^"]*)"|(?P<id>[A-Za-z0-9_.*-]+))"""
)
_GHA_UNKNOWN = object()


def _practice_test_uses_pbt(loop: str | None) -> bool:
    """True when `practice.test` names a property-based testing skill (not unset or `none`)."""
    raw = settings(loop).get("practice", {}).get("test")
    if raw is None:
        return False
    names = [raw] if isinstance(raw, str) else list(raw)
    return any(
        n != "none" and ("property" in n or n == "pbt" or n.endswith("/pbt"))
        for n in (item.strip().lower() for item in names)
    )


def _workflow_pr_events(doc: dict[str, Any]) -> list[str]:
    """PR/merge-queue events a GitHub Actions workflow triggers on, in PR_TRIGGERS order."""
    triggers = doc.get("on") if "on" in doc else doc.get(True)
    if isinstance(triggers, str):
        names = {triggers}
    elif isinstance(triggers, (list, dict)):
        names = {str(t) for t in triggers}
    else:
        return []
    return [ev for ev in PR_TRIGGERS if ev in names]


def _gha_truthy(val: Any) -> bool | None:
    """Three-valued GitHub Actions truthiness: True, False, or None (unknown)."""
    if val is _GHA_UNKNOWN:
        return None
    if isinstance(val, bool):
        return val
    if val is None or val == "":
        return False
    return bool(val)


def _gha_eval_expr(text: str, event: str, matrix: dict[str, list[Any]] | None = None) -> list[Any]:
    """Small recursive-descent tokenizer + 3-valued GitHub Actions expression evaluator shared by both
    `if:` guards and `${{ ... }}` profile values. Returns the list of possible values on `event`."""
    expr = text.strip()
    if expr.startswith("${{") and expr.endswith("}}"):
        expr = expr[3:-2].strip()
    if not expr:
        return [True]
    tokens: list[tuple[str, str]] = []
    pos = 0
    while pos < len(expr):
        match = GHA_TOKEN.match(expr, pos)
        if not match:
            return [_GHA_UNKNOWN]
        pos = match.end()
        if match.group("op") is not None:
            tokens.append(("op", match.group("op")))
        elif match.group("sq") is not None:
            tokens.append(("str", match.group("sq").replace("''", "'")))
        elif match.group("dq") is not None:
            tokens.append(("str", match.group("dq")))
        elif match.group("id") is not None:
            tokens.append(("id", match.group("id")))
    idx = 0

    def peek() -> tuple[str, str] | None:
        return tokens[idx] if idx < len(tokens) else None

    def take() -> tuple[str, str]:
        nonlocal idx
        tok = tokens[idx]
        idx += 1
        return tok

    def dedup(vals: list[Any]) -> list[Any]:
        out: list[Any] = []
        for v in vals:
            if not any(type(v) is type(o) and v == o for o in out):
                out.append(v)
        return out

    def parse_or() -> list[Any]:
        left = parse_and()
        while peek() == ("op", "||"):
            take()
            right = parse_and()
            out: list[Any] = []
            for lv in left:
                t = _gha_truthy(lv)
                if t is True:
                    out.append(lv)
                elif t is False:
                    out.extend(right)
                else:
                    out.append(lv)
                    out.extend(right)
            left = dedup(out)
        return left

    def parse_and() -> list[Any]:
        left = parse_cmp()
        while peek() == ("op", "&&"):
            take()
            right = parse_cmp()
            out: list[Any] = []
            for lv in left:
                t = _gha_truthy(lv)
                if t is False:
                    out.append(lv)
                elif t is True:
                    out.extend(right)
                else:
                    out.append(False)
                    out.extend(right)
            left = dedup(out)
        return left

    def parse_cmp() -> list[Any]:
        left = parse_unary()
        if peek() in (("op", "=="), ("op", "!=")):
            op = take()[1]
            right = parse_unary()
            out: list[Any] = []
            for lv in left:
                for rv in right:
                    if lv is _GHA_UNKNOWN or rv is _GHA_UNKNOWN:
                        out.append(_GHA_UNKNOWN)
                    else:
                        eq = str(lv).lower() == str(rv).lower()
                        out.append(eq if op == "==" else not eq)
            return dedup(out)
        return left

    def parse_unary() -> list[Any]:
        if peek() == ("op", "!"):
            take()
            vals = parse_unary()
            return dedup([_GHA_UNKNOWN if (t := _gha_truthy(v)) is None else (not t) for v in vals])
        if peek() == ("op", "("):
            take()
            vals = parse_or()
            if peek() == ("op", ")"):
                take()
            return vals
        tok = peek()
        if tok is None:
            return [_GHA_UNKNOWN]
        kind, val = take()
        if kind == "str":
            return [val]
        if kind == "id":
            # Consume optional function call arguments `fn(...)` as unknown
            if peek() == ("op", "("):
                depth = 0
                while (t := peek()) is not None:
                    take()
                    if t == ("op", "("):
                        depth += 1
                    elif t == ("op", ")"):
                        depth -= 1
                        if depth == 0:
                            break
                return [_GHA_UNKNOWN]
            low = val.lower()
            if low == "true":
                return [True]
            if low == "false":
                return [False]
            if low == "null":
                return [""]
            if low == "github.event_name":
                return [event]
            if low == "github.event.schedule" or low.startswith("inputs."):
                return [""]
            if low.startswith("matrix.") and matrix:
                key = val.split(".", 1)[1]
                if matrix.get(key):
                    return list(matrix[key])
            return [_GHA_UNKNOWN]
        return [_GHA_UNKNOWN]

    result = parse_or()
    return result if idx == len(tokens) else [_GHA_UNKNOWN]


def _if_runs_for_event(cond: str, event: str, matrix: dict[str, list[Any]] | None = None) -> bool:
    """True when `if:` condition can be truthy (True or unknown) on `event`."""
    if not cond.strip():
        return True
    return any(_gha_truthy(v) is not False for v in _gha_eval_expr(cond, event, matrix))


def _non_pr_profile_values(
    val: str, event: str, matrix: dict[str, list[Any]] | None = None
) -> str | None:
    """Return a non-`pr` profile literal that `val` can evaluate to on `event`, else None."""
    cleaned = val.strip()
    if cleaned.startswith("${{") and cleaned.endswith("}}"):
        for candidate in _gha_eval_expr(cleaned, event, matrix):
            if isinstance(candidate, str):
                s = candidate.strip()
                if s and s.lower() != "pr":
                    return s
        return None
    unquoted = cleaned.strip("'\"")
    if not unquoted or unquoted.lower() == "pr" or unquoted.startswith("$"):
        return None
    return unquoted


def _non_pr_profile_override(
    env: Any, run: str, event: str, matrix: dict[str, list[Any]] | None = None
) -> str | None:
    """Return the offending profile/seed override text if `env` or `run` selects a non-`pr` PBT profile for `event`."""
    if isinstance(env, dict):
        for var in PBT_ENV_VARS:
            if var in env and (bad := _non_pr_profile_values(str(env[var]), event, matrix)):
                return f"{var}={bad}"
    for match in PBT_PROFILE_FLAG.finditer(run):
        if bad := _non_pr_profile_values(match.group("val"), event, matrix):
            return f"--hypothesis-profile={bad}"
    if PBT_SEED_RANDOM.search(run):
        return "--hypothesis-seed=random"
    for match in PBT_ENV_INLINE.finditer(run):
        if bad := _non_pr_profile_values(match.group("val"), event, matrix):
            return f"{match.group('var')}={bad}"
    return None


def _job_matrix(body: dict[str, Any]) -> dict[str, list[Any]]:
    """Extract literal list values from a job's `strategy.matrix`."""
    strategy = body.get("strategy")
    if not isinstance(strategy, dict) or not isinstance(strategy.get("matrix"), dict):
        return {}
    return {
        str(k): [str(item) for item in v]
        for k, v in strategy["matrix"].items()
        if isinstance(v, list)
    }


def _merged_env(*layers: Any) -> dict[str, Any]:
    """Merge GitHub Actions `env:` mappings from outermost (workflow) to innermost (step)."""
    merged: dict[str, Any] = {}
    for layer in layers:
        if isinstance(layer, dict):
            merged.update(layer)
    return merged


def _pbt_finding(rel: Path, scope: str, bad: str) -> str:
    return (
        f"{rel}: {scope} sets `{bad}`, overriding the deterministic `pr` PBT profile (R1/R5): "
        "keep PR CI on `pr` and run non-deterministic profiles in the nightly workflow"
    )


def pbt_pr_ci_problems(root: Path, loop: str | None) -> list[str]:
    """`check setup`'s light PBT contract check (#4225): when `practice.test` enables a PBT skill, PR CI workflows
    must keep the deterministic `pr` profile rather than overriding it with a nightly/unseeded profile (R1/R5)."""
    if not _practice_test_uses_pbt(loop):
        return []
    found: list[str] = []
    workflows = sorted((root / ".github" / "workflows").glob("*.y*ml"))
    for path in workflows:
        try:
            doc = yaml.safe_load(read(path)) or {}
        except yaml.YAMLError:
            continue
        if not isinstance(doc, dict):
            continue
        pr_events = _workflow_pr_events(doc)
        if not pr_events:
            continue
        rel = path.relative_to(root)
        wf_env = _merged_env(doc.get("env"))
        jobs = doc.get("jobs") or {}
        if not isinstance(jobs, dict) or not jobs:
            for ev in pr_events:
                if bad := _non_pr_profile_override(wf_env, "", ev):
                    found.append(_pbt_finding(rel, "PR workflow", bad))
                    break
            continue
        for job, body in jobs.items():
            if not isinstance(body, dict):
                continue
            matrix = _job_matrix(body)
            job_if = str(body.get("if", ""))
            job_events = [ev for ev in pr_events if _if_runs_for_event(job_if, ev, matrix)]
            if not job_events:
                continue
            job_env = _merged_env(wf_env, body.get("env"))
            steps = [s for s in (body.get("steps") or []) if isinstance(s, dict)]
            reported: set[str] = set()
            if not steps:
                for ev in job_events:
                    if (
                        bad := _non_pr_profile_override(job_env, "", ev, matrix)
                    ) and bad not in reported:
                        reported.add(bad)
                        found.append(_pbt_finding(rel, f"job `{job}`", bad))
                continue
            for step in steps:
                step_if = str(step.get("if", ""))
                step_events = [ev for ev in job_events if _if_runs_for_event(step_if, ev, matrix)]
                if not step_events:
                    continue
                step_env = _merged_env(job_env, step.get("env"))
                run_text = str(step.get("run", ""))
                for ev in step_events:
                    if (
                        bad := _non_pr_profile_override(step_env, run_text, ev, matrix)
                    ) and bad not in reported:
                        reported.add(bad)
                        found.append(_pbt_finding(rel, f"job `{job}`", bad))
    return found


def issue_lint_gaps(loop: str | None) -> list[str]:
    """`check setup`'s read of the `issue_lint` section past its schema (settings() refuses a key, type or mode off it):
    a `since` that is no ISO 8601 date, which every issue's `createdAt` would be compared with as text."""
    since = issue_lint_settings(loop)["since"]
    if since is None:
        return []
    if parse_iso_utc(since) is None:
        said = (
            f"`issue_lint.since` is {since!r}, no ISO 8601 date, so no issue is grandfathered by it: write it"
            ' quoted, `since: "2026-12-01"` or `since: "2026-12-01T00:00:00Z"`'
        )
        return [said]
    return []


# github-tracker's Issue Forms generator, whose `--check` exits non-zero when .github/ISSUE_TEMPLATE/ drifted from the policy
ISSUE_FORMS = "issue_forms.py"


def issue_forms_drift(root: Path, loop: str | None) -> str | None:
    """`check setup`'s Issue Forms drift check: with the `github` tracker adapter, a `.github/ISSUE_TEMPLATE/` folder
    and `github-tracker`'s issue_forms.py installed, that script's `--check` run at the repo's root; its output as
    one problem when it exits non-zero. Nothing when any of the three is absent: the forms are optional."""
    if settings(loop).get("adapters", {}).get("tracker", "github") != "github":
        return None
    if not (root / ".github" / "ISSUE_TEMPLATE").is_dir():
        return None
    folder = installed_scripts("github-tracker")
    if folder is None or not (script := folder / ISSUE_FORMS).is_file():
        return None
    try:
        done = subprocess.run(
            [sys.executable, str(script), "--check"],
            cwd=root,
            capture_output=True,
            text=True,
            check=False,
            timeout=120,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return f"github-tracker's `{ISSUE_FORMS} --check` could not run: {exc}"
    if done.returncode == 0:
        return None
    said = "; ".join(
        line.strip() for line in (done.stdout + done.stderr).splitlines() if line.strip()
    )
    return (
        f".github/ISSUE_TEMPLATE/ drifted from the policy (github-tracker's `{ISSUE_FORMS} --check` exited"
        f" {done.returncode}{': ' + said if said else ''}): run `{ISSUE_FORMS}` to regenerate the forms"
    )


# `check setup`'s two groups of findings, and policy.md's section "Where each setting lives" lists the same two: a setting
# the repo's GitHub holds, and one .gatekeeper.yml holds. Their names and the allow_auto_merge line are the
# one text both read (tests/test_approvals_setup_groups.py compares them with policy.md).
GITHUB_GROUP, POLICY_GROUP = "on GitHub", "in .gatekeeper.yml"
AUTO_MERGE_OFF = (
    "`land` queues a PR through auto-merge where GitHub refuses it GraphQL (a cloud session), and GitHub refuses that"
    " while Allow auto-merge is off, so `land` exits 1 on the PR: turn on Allow auto-merge in the repo's settings to"
    " let it queue"
)


def policy_check() -> int:
    """`check policy`: whether this pack reads the base's policy, as every loop step reads it (project()), and nothing
    else, so a session started on a pack newer than the repo's pin stops at its start, not at `land` after a build and a
    verifier pass (#4364). Exit 0 naming what it read, else 1 with the refusal (a legacy Markdown layout, a key or value
    off this pack's schema), which `land` would print the same."""
    try:
        policy = project()[1]
    except Refused as refusal:
        print(f"policy: {refusal}")
        return 1
    print(
        f"policy: this pack reads the base's {POLICY}"
        if policy is not None
        else f"policy: the base has no {POLICY}, so the loop's steps judge by the defaults"
    )
    return 0


def setup() -> int:
    """`check setup`, the gate a consumer runs on a pack upgrade: reads the policy as the loop steps do
    (project(): refused when it is the bullet form or off its schema; a removed key there is only an `ignored:` line),
    then the working tree's own policy strictly, refusing a removed key or value there, since that is the copy a pack
    bump edits and CI lints, whatever the base still sets (#3428), then the repo's own invocations (setup_problems).
    Exit 0 when every loop step would start and the tree's policy sets nothing removed, else 1 with one line per
    problem."""
    root = toplevel()
    problems: list[str] = []
    policy_lines: list[str] = []
    try:
        project()
    except Refused as refusal:
        problems.append(str(refusal))
        policy_lines.append(str(refusal))
    # a tree only off its schema adds nothing, since the steps read the base's
    for refusal in tree_removals(root):
        problems.append(refusal)
        policy_lines.append(refusal)
    others = setup_problems(root)
    with contextlib.suppress(Refused):  # the policy's own refusal is already listed above
        loop = project()[1]
        for line in issue_lint_gaps(loop):
            problems.append(line)
            policy_lines.append(line)
        if drift := issue_forms_drift(root, loop):
            others.append(drift)
        for line in pbt_pr_ci_problems(root, tree_policy(root) or loop):
            others.append(line)
    problems += others
    try:
        if drift := mergify_drift(root, tree_policy(root), whole=False):
            problems.append(drift)
            others.append(drift)
    except Refused:
        pass  # the policy's own refusal is already listed above
    github_lines: list[str] = []
    try:
        # a warning, not a problem: the exit stays as it was. Only a setting the forge reads as off warns; one it
        # can't read (None, or a call refused) says nothing, since nothing then shows it off
        if repo_settings().get("allow_auto_merge") is False:
            github_lines.append(AUTO_MERGE_OFF)
    except (Refused, OSError, subprocess.CalledProcessError, ValueError):
        pass
    try:
        loop = project()[1]
        # a warning, not a problem: the exit stays as it was, and a repo learns it before its first high-rated PR
        for level in levels(loop):
            if line := rerun_workflow_gap(root, loop, level):
                policy_lines.append(line)
        if line := loop_refs_workflow_gap(root, loop):  # a warning too (#4152)
            policy_lines.append(line)
        if line := unnarrowed_line():  # a warning too (#4060)
            policy_lines.append(line)
    except (Refused, OSError, subprocess.CalledProcessError):
        pass  # the policy's own refusal is already listed above
    for line in others:
        print(line)
    for group, lines in ((GITHUB_GROUP, github_lines), (POLICY_GROUP, policy_lines)):
        if lines:
            print(f"{group}:")
            for line in lines:
                print(f"  {line}")
    if not problems:
        print("setup: the policy parses and the repo's loop steps run the pack's scripts with uv")
    notice = session_notice()  # advice, never a problem: the field is optional
    for line in notice or record_session_field(root):
        print(line)
    return 1 if problems else 0


def check(point: str, pr: int | None, issue: int | None = None) -> int:
    """`check <point>`: with a PR, under the policy of the base it merges onto (policy_from), else the default
    branch's."""
    toplevel()  # outside a checkout, refused before GitHub is asked
    if point == "stalled":
        return stalled()
    if point == "rerun":
        if pr is None:
            raise Refused("check rerun needs a PR: it reads that PR's rating")
        pull = pull_request(pr)
        with policy_from(pull["baseRefName"]):
            return rerun_state(pull)
    if point == "build":
        full_check_line()
        precommit_hook_line()
    if issue is not None:
        return unbuilt(issue, *project())
    if pr is None and (pr := current_pr()) is None:
        project()  # a policy off its schema is refused here too
        if point == "build":
            if (issue := branch_issue()) is None:
                print(
                    "no PR for this branch yet, and its name holds no issue number: pass --issue <n>, since a build"
                    " needs an approved spec"
                )
                return 1
            return unbuilt(issue, *project())
        print("no PR for this branch yet: nothing to gate")
        return 0
    try:
        pull = pull_request(pr)
    except subprocess.CalledProcessError as exc:
        if point == "build" and any(text in (exc.stderr or "") for text in NO_PULL):
            return unbuilt(
                pr, *project()
            )  # a number no PR has is the issue's, as `--issue` reads it
        raise
    with policy_from(pull["baseRefName"]):
        return checked(point, pull)


JSON_POINTS = ("build", "merge", "session")
IN_JSON: list[bool] = []  # set while check_json runs, so dispatch's inner pass runs the plain verb


def check_json(
    point: str,
    pr: int | None,
    issue: int | None,
    run: Callable[[], int] | None = None,
) -> int:
    """`check <point> --json` (build, merge, session): the verb runs as it always does, its lines kept off stdout, then
    stdout holds one JSON document and the exit code is the verb's, `0` allowed, `1` refused, `3` waiting, `4` outside.
    `session`'s document is session_report's; the others' is {"point", "pr", "ok", "state", "exit", "lines"}.
    `run` is the whole of dispatch's preflight and check (one_repo, policy and PR lookups), so any failure of it,
    a `SystemExit` included, is the document too and nothing else reaches stdout."""
    JSON_STATE.clear()
    printed, code, errors = io.StringIO(), 1, []
    IN_JSON.append(True)
    with contextlib.redirect_stdout(printed):
        try:
            code = run() if run is not None else check(point, pr, issue)
        except Refused as exc:
            errors.append(str(exc))
        except SystemExit as exc:
            errors.append(
                f"SystemExit: {exc.code if isinstance(exc.code, str) else 'exit ' + str(exc.code)}"
            )
        except Exception as exc:  # noqa: BLE001 - a forge or lookup error is the refusal's document, not a traceback
            why = (getattr(exc, "stderr", "") or "").strip() or str(exc) or type(exc).__name__
            errors.append(f"{type(exc).__name__}: {why}")
        finally:
            IN_JSON.pop()
    lines = [line for line in printed.getvalue().splitlines() if line]
    state = {0: "allowed", 1: "refused", WAITING: "waiting", OUTSIDE: "outside"}.get(
        code, "refused"
    )
    report = JSON_STATE.get("session")
    if point == "session" and report is not None and not errors:
        document = {**report, "exit": code, "state": state}
        if code == OUTSIDE:
            document |= {"missing": [], "lines": lines}
    else:
        document = {
            "point": point,
            "pr": JSON_STATE.get("pr", pr),
            "issue": issue,
            "ok": code == 0,
            "state": state,
            "exit": code,
            "lines": lines + errors,
            "errors": errors,
        }
    print(json.dumps(document))
    return code


def full_check_line() -> None:
    """The one line `check build` says, on stderr and never fatal, when .gatekeeper.yml has no `checks.affected`, so a
    project running the full check at every gate sees why. With it, the warning when `checks.steps` keeps it from
    narrowing (unnarrowed_line, #4060)."""
    if line := unnarrowed_line():
        print(line, file=sys.stderr)
    with contextlib.suppress(Refused, OSError, subprocess.CalledProcessError):
        if narrowing() is None:
            print(
                f"{POLICY} has no `checks.affected`, so every gate runs the full check: name the project's"
                " selector there (policy.md, `checks.affected`)",
                file=sys.stderr,
            )


PRECOMMIT_INSTALL = "pre-commit install -t pre-commit -t commit-msg -t pre-push"


def precommit_hook_line() -> None:
    """`check build`'s self-healing hook check (#2422): a repo with a `.pre-commit-config.yaml` whose checkout has no
    pre-commit hook (a fresh cloud clone or a linked worktree, whose hooks dir `git rev-parse --git-path` resolves)
    gets the hooks installed when `pre-commit` is on PATH, one informational line; else one warning naming the
    install command. Never fatal, so an absent `pre-commit` or no network never fails `check build`."""
    try:
        root = toplevel()
        if not (root / ".pre-commit-config.yaml").is_file():
            return
        hook = Path(git("-C", str(root), "rev-parse", "--git-path", "hooks/pre-commit").strip())
        if not hook.is_absolute():
            hook = root / hook
        if hook.exists():
            return
        if shutil.which("pre-commit") is None:
            print(
                f"warning: no git pre-commit hook is installed and `pre-commit` is not on PATH: run `{PRECOMMIT_INSTALL}`",
                file=sys.stderr,
            )
            return
        done = subprocess.run(
            PRECOMMIT_INSTALL.split(), cwd=root, capture_output=True, text=True, check=False
        )
        if done.returncode == 0:
            print(f"installed the git hooks: `{PRECOMMIT_INSTALL}`", file=sys.stderr)
        else:
            print(
                f"warning: `{PRECOMMIT_INSTALL}` failed (exit {done.returncode}): run it by hand",
                file=sys.stderr,
            )
    except (Refused, OSError, subprocess.CalledProcessError):
        return


# what the last `checked` call learned, for `check --json` (check_json): the PR's number and `check session`'s report
JSON_STATE: dict[str, Any] = {}


def checked(point: str, pull: dict[str, Any]) -> int:
    JSON_STATE["pr"] = pull["number"]
    if point == "session":
        # a base policy that is refused refuses the check; one that is absent is loop None
        _, loop = project()
        if why := outside(pull, loop):
            print(why)
            JSON_STATE["session"] = {"pr": pull["number"], "ok": True, "outside": True}
            return OUTSIDE
        report = session_report(pull, closing_issues(pull), loop)
        JSON_STATE["session"] = report
        found = report["missing"]
        print(
            "\n".join(found)
            if found
            else f"PR #{pull['number']}: its `Impl:` line, claims and assignees are in order"
        )
        return 1 if found else 0
    tracker, loop = project()
    if (
        point == "ready"
    ):  # the PR body alone: the author's step before the verifier, when no verdict or gate exists yet
        waived = incubation(pull, adopted(closing_issues(pull), loop), loop)[0] | bot_waives(
            pull, loop
        )
        found = [] if "evidence" in waived else no_evidence(pull) + demo_form(pull)
        print(
            "\n".join(found)
            if found
            else f"PR #{pull['number']}: its body holds the evidence proof"
        )
        return 1 if found else 0
    if point == "merge" and (early := early_gaps(pull, loop)):
        print("\n".join(early))  # land refuses it on the same rule (proof_gaps, #3014)
        return 1
    if point == "merge" and (why := outside(pull, loop)):
        # land refuses this PR on the same rule (proof_gaps), so the check never exits 0 (#2576); a risk rule holds it
        # until a person's `approved:merge` (1), else it exits OUTSIDE, which a team's status maps to success (#3218)
        held = outside_holds(pull, loop)
        print("\n".join([why, *held]))
        return 1 if held else OUTSIDE
    if point == "merge":
        base = pull["baseRefName"]
        judge_with_base(base, fetch=True)
    found, issues = gated(point, pull, tracker, loop)
    if point == "merge":
        found += tracking_gaps(pull, issues, loop)
        if not found:  # land's last gaps, read once every proof holds (proof_gaps, #3014)
            found += late_gaps(pull, loop)
    if point == "build":
        found += [] if spec_exempt(loop) else spec_gate(issues, tracker, loop)
        found += held_claims(
            issues, loop
        )  # before claim(): another session's claim is not overwritten
    # flag() first, since a `risk:high` it takes off no longer holds the merge
    after = (
        flag(pull, issues, loop) if point == "merge" else [] if found else claim(pull, issues, loop)
    )
    if point == "build" and not found:
        found = [line for line in after if isinstance(line, Fatal)]
        after = [line for line in after if not isinstance(line, Fatal)]
        found += owner_record(pull)
    covered = breakglass_cover(pull, loop, ran(pull, loop)) if point == "merge" else Covered([], [])
    waiting = waits(pull, issues, loop, checks=covered.lines) if point == "merge" else []
    rated = rating(pull, issues, loop) if point == "merge" else None
    if rated is not None:
        # on stderr, so the lines a workflow or a lead reads as the gate's answer stay what holds the merge
        print(rated.line(pull, loop), file=sys.stderr)
    used = (
        whose(pull, loop)
        if rated is not None and not found and not waiting and rated.merge != "gates"
        else []
    ) + covered.said
    # advice, so it prints whatever else holds the merge and changes no exit code
    advice = (
        [f"PR #{pull['number']}: {said}"] if point == "merge" and (said := unforced(pull)) else []
    )
    # what land's pre-land check would refuse, after the rest, so check merge never calls clear a PR land leaves out
    waiting += pre_land_holds(pull, loop, bool(found or waiting)) if point == "merge" else []
    red: list[str] = []
    if point == "merge":
        said, red = red_base(pull["baseRefName"], loop)
        advice += said + gate_step_records(pull, loop)
    for line in (
        missing_holds(holds(pull, issues, loop)) + found + waiting + after + used + advice + red
    ):
        print(line)
    return 1 if found or red else WAITING if waiting else 0


def gate_step_records(pull: dict[str, Any], loop: str | None) -> list[str]:
    """`check merge`'s advice for a policy with `gate_steps` (#3745, #4099): one line per step `land`'s record check
    (head_recorded) will need on the PR's head, saying whether origin holds its pass, holds a skip record its
    `select` wrote or its `select` does not pick the head (not selected), or holds neither, read by gate_record, the
    same read `land` makes, so the two never disagree and a PR learns which record is missing before `land` refuses it.
    No `gate_steps`, or one the narrowed run stands in for (unnarrowed_steps), whose record `land` reads instead
    (head_recorded): nothing."""
    if not settings(loop).get("gate_steps") or (
        narrowing() is not None and not unnarrowed_steps(loop)
    ):
        return []
    said = io.StringIO()
    try:
        with contextlib.redirect_stdout(said):
            gate_record(pull["headRefOid"], [])
    except Exception as exc:  # noqa: BLE001
        return [f"PR #{pull['number']}: land's gate step records could not be read: {exc}"]
    return [
        f"PR #{pull['number']}: land's gate steps: {line}"
        for line in said.getvalue().splitlines()
        if line
    ]


def unopened() -> dict[str, Any]:
    """The PR `check build` judges an issue's spec beside before it exists: no labels, and the files the branch has
    changed since it left origin's default branch, as a PR's would be at `check build`; when git can't tell, more files
    than it lists (paths() None), so a `paths` risk rule holds rather than reading as unmatched."""
    try:
        if not (name := loop_events.default_branch(None, forge(), git)):
            raise subprocess.CalledProcessError(
                1, ["git", "ls-remote", "--symref", forge(), "HEAD"]
            )
        base = f"{forge()}/{name}"
        # NUL-separated, since git quotes a non-ASCII name and a name may hold spaces
        # --no-renames: a moved file lists its old name too, since moving it out of a ruled path changes it
        found = git("diff", "--name-only", "--no-renames", "-z", f"{base}...HEAD").split("\0")[:-1]
    except subprocess.CalledProcessError:
        return {"labels": {"nodes": []}, "files": {"nodes": [], "totalCount": 1}}
    return {"labels": {"nodes": []}, "files": {"nodes": [{"path": path} for path in found]}}


def unbuilt(number: int, tracker: str | None, loop: str | None) -> int:
    """check build on one issue before its PR exists: every build proof a PR's issues need (problems, proofs), judged
    on the issue and the files the branch changes so far (unopened); it claims nothing, since there is no PR to give
    the assignee."""
    issues, pull = adopted([issue_node(number)], loop), unopened()
    found = problems(issues, None if tracker is None else label_names(tracker))
    found += proofs("build", pull, issues, loop)
    found += [] if spec_exempt(loop) else spec_gate(issues, tracker, loop)
    found += held_claims(issues, loop)
    for line in missing_holds(holds(pull, issues, loop)) + found:
        print(line)
    if not found:
        print(f"#{number}: every build proof holds; no PR yet")
    return 1 if found else 0


def branch_issue() -> int | None:
    """The issue number the current branch's name starts a segment with (`loop/329-build-issue`), or None."""
    found = re.search(r"(?:^|/)(\d+)(?:-|$)", git("rev-parse", "--abbrev-ref", "HEAD").strip())
    return int(found[1]) if found else None


# seconds a merged PR's `ok` event stays readable before its refs are cleared (land_ended)
EVENT_GRACE = 120
# the branches whose `land` event ended (ok, failed, needs-owner) in this round of land, so no beat of the same round
# rewrites an end as `waiting`; and the branches whose `ok` this process has written, so a wait writes it once
ended: set[str] = set()
landed_ok: set[str] = set()
# the PRs the lock's heartbeat beats `waiting` for while a round holds the lock and runs its gates
beating_for: list[dict[str, Any]] = []
# one writer at a time, so a beat in flight cannot land its `waiting` after the `ok` of the same branch
event_lock = threading.Lock()
# one `gate` event writer at a time: a step's first beat and its repeating beat would otherwise read the same seq
gate_event_lock = threading.Lock()


# events.py beside this script: the loop's event writer, which needs only git
loop_events = sibling("events")


# `land --json`: each PR's outcome as the code that picks its exit left it (mark), one line per PR at the end of the land
OUTCOMES: dict[int, dict[str, Any]] = {}
JUDGED: dict[
    int, dict[str, Any]
] = {}  # the PRs candidates_of judged, for the line of one an error ends first
WANT_JSON = [False]


def mark(pull: dict[str, Any], state: str, cause: str | None = None, url: str = "") -> None:
    """Record PR `pull`'s outcome for `land --json`: `state` (merged, queued, waiting, needs-owner or refused), its
    `cause` (none for merged and queued) and `url`, the comment that carries the detail, else the PR's. Written where each
    exit is picked, so the line and the exit cannot differ."""
    OUTCOMES[pull["number"]] = {
        "pr": pull["number"],
        "head": pull["headRefOid"],
        "state": state,
        "cause": cause,
        "url": url if isinstance(url, str) and url else pull.get("url") or "",
    }


def mark_base_red(named: list[dict[str, Any]], base: str) -> None:
    """A red base holds every PR this land judges (the named ones, else every open ready PR into `base`): waiting on
    `base-red`, the PR not at fault. A PR already judged this round keeps its outcome."""
    if not WANT_JSON[0]:
        return
    for pull in named or ready_pulls(base):
        if pull["number"] not in OUTCOMES:
            mark(pull, "waiting", "base-red")


def ready_pulls(base: str) -> list[dict[str, Any]]:
    """Every open PR into `base` that is no draft, read in full: a bare land's candidates, for an outcome no judging
    reached (a held lock, a red base)."""
    pulls = []
    try:
        listed = [
            each["number"]
            for each in open_pulls()
            if each["baseRefName"] == base and not each["isDraft"]
        ]
    except Exception as exc:  # noqa: BLE001 -- no list of candidates, no lines
        print(f"no outcome lines: {stderr_of(exc)}", file=sys.stderr)
        return []
    for number in listed:
        try:
            pulls.append(pull_request(number))
        except Exception as exc:  # noqa: BLE001 -- one PR that can't be read leaves the others their lines
            print(f"PR #{number}: no outcome line: {stderr_of(exc)}", file=sys.stderr)
    return pulls


def mark_unjudged(pr: int | Sequence[int] | None) -> None:
    """A land that ended in an error names each PR it judged or was asked to land that no step marked as `refused` for
    `github`, the exit the error means for it, so no PR it judged is left without a line. A bare land names the
    candidates it judged (JUDGED), else those it would have: every ready PR into the default branch."""
    pulls = {number: JUDGED.get(number) for number in numbers_of(pr)} | dict(JUDGED)
    if not pulls:
        try:
            pulls = {pull["number"]: pull for pull in ready_pulls(default_branch())}
        except Exception as exc:  # noqa: BLE001 -- the default branch can't be read: no lines
            print(f"no outcome lines: {stderr_of(exc)}", file=sys.stderr)
    for number, pull in pulls.items():
        if number in OUTCOMES:
            continue
        try:
            pull = pull or pull_request(number)
            if pull["state"] == "OPEN":
                mark(pull, "refused", "github")
        except Exception as exc:  # noqa: BLE001 -- a PR that can't be read has no head to name
            print(f"PR #{number}: no outcome line: {stderr_of(exc)}", file=sys.stderr)


def print_outcomes() -> None:
    """`land --json`: one JSON line per PR the land judged, after its usual output."""
    for number in sorted(OUTCOMES):
        print(json.dumps(OUTCOMES[number]))


def land_event(
    pull: dict[str, Any], state: str, url: str = "", question: str | None = None
) -> None:
    """Write PR `pull`'s `land` event (events.md) on its branch. An event reports a step and is not part of it, so
    whatever goes wrong here is one line on stderr and changes no exit code of land."""
    try:
        with event_lock:
            if state == "waiting" and pull["headRefName"] in ended:
                return  # its end is written: no beat of this round rewrites it
            if state != "waiting":
                ended.add(pull["headRefName"])
            loop_events.emit(
                "land",
                pull["headRefName"],
                state,
                url=url or pull.get("url") or "",
                question=question,
                cwd=toplevel(),
            )
    except Exception as exc:  # noqa: BLE001 -- by contract nothing here may end a land
        print(
            f"PR #{pull.get('number')}: land event not written: {stderr_of(exc)}", file=sys.stderr
        )


def land_event_of(
    pr: int | Sequence[int] | None,
    state: str,
    question: str | None = None,
    unless_ended: bool = False,
) -> None:
    """land_event for each PR number a land names (the PR is read again, since the wait holds only its numbers);
    `unless_ended` leaves a PR whose end this process wrote, so a later end keeps the first one's reason."""
    for number in numbers_of(pr):
        try:
            pull = pull_request(number)
            if (
                pull["state"]
                == "OPEN"  # one merged during this wait has its `ok`, which a ceiling must not replace
                and not (unless_ended and pull["headRefName"] in ended)
            ):
                land_event(pull, state, question=question)
        except Exception as exc:  # noqa: BLE001 -- the same: a failed read of the PR ends nothing
            print(f"PR #{number}: land event not written: {stderr_of(exc)}", file=sys.stderr)


def land_ended(pull: dict[str, Any]) -> None:
    """A merged PR's `land` event ends `ok`, written once per process, and its refs go (events.py clear). The refs go
    EVENT_GRACE seconds later, in a process of its own, since a native lead blocked in `wait land <branch>` polls and
    would otherwise find nothing where the end was. The clear runs in the repository's common git dir, which outlives
    the checkout this land runs in (caught_up's fresh worktree is removed when the land exits)."""
    branch = pull["headRefName"]
    if branch in landed_ok:  # a wait reads the same merged PR again each round
        return
    landed_ok.add(branch)
    land_event(pull, "ok")
    setup_env_check(pull)
    try:
        script = Path(loop_events.__file__).resolve()
        common = git("rev-parse", "--path-format=absolute", "--git-common-dir").strip()
        subprocess.Popen(
            [
                sys.executable,
                "-c",
                "import subprocess, sys, time; time.sleep(float(sys.argv[1])); subprocess.run(sys.argv[2:], check=False)",
                str(EVENT_GRACE),
                sys.executable,
                str(script),
                "--repo",
                common,
                "clear",
                branch,
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        # ponytail: a detached sleep, not a sweep on the next land, so a branch's refs go without another land; a host
        # that ends within the grace leaves them, and a scheduled `events.py clear` is the upgrade if that happens
    except Exception as exc:  # noqa: BLE001 -- the PR has landed: the refs stay until a `clear` of the branch is run
        print(
            f"PR #{pull.get('number')}: land event refs not cleared: {stderr_of(exc)}",
            file=sys.stderr,
        )


# the repo's operational loop config (loop_config.py's), where `cloud.setup_script` names another setup script
LOOP_YML = Path(".agents/loop.yml")
# the cloud environment's setup script, where the repo's .agents/loop.yml names none
SETUP_SCRIPT = ".agents/scripts/cloud-setup.sh"
INCUBATING_SETUP_RE = re.compile(r"\(incubating\b|\bincubating:", re.IGNORECASE)


def is_incubating_script(text: str) -> bool:
    """True when the script's leading comment header marks it as an uncustomized incubating template."""
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#!"):
            continue
        if not line.startswith("#"):
            return False
        if INCUBATING_SETUP_RE.search(line):
            return True
    return False


def loop_yml_at(ref: str) -> dict[str, Any]:
    """`ref`'s .agents/loop.yml, parsed as YAML 1.2; {} where it has none or it is no mapping (loop_config.py check
    validates it)."""
    shown = subprocess.run(
        ["git", "show", f"{ref}:{LOOP_YML.as_posix()}"], capture_output=True, text=True, check=False
    )
    if shown.returncode:
        return {}
    try:
        data = yaml.load(shown.stdout, Loader=yaml12())
    except yaml.YAMLError:
        return {}
    return data if isinstance(data, dict) else {}


def active_setup_script(base_ref: str) -> str | None:
    """The setup script the environment runs: `base_ref`'s .agents/loop.yml `cloud.setup_script`, else SETUP_SCRIPT,
    or None when `cloud.setup_script` is explicitly set to null or none (opted out), matching cloud_verifier.py
    env-sync."""
    cloud = loop_yml_at(base_ref).get("cloud")
    if isinstance(cloud, dict) and "setup_script" in cloud:
        named = cloud["setup_script"]
        if named is None or (isinstance(named, str) and named.strip().lower() == "none"):
            return None
        if isinstance(named, str) and named.strip():
            return named.strip()
    return SETUP_SCRIPT


def setup_env_check(pull: dict[str, Any]) -> None:
    """After a landing whose diff touches the cloud environment's setup script, run the engineering-loop's
    `cloud_verifier.py env-sync` against the base the PR merged into, freshly fetched, and print what it says, the
    stale line and its apply command included. The script is the active one only (active_setup_script), a diff the
    forge could not list in full counts as touching it, and a diff that leaves it alone makes no environment call.
    Skips silently when `cloud.setup_script` is explicitly null/none, and skips suggesting `--apply` when the base
    branch's script is marked incubating. Never fatal: the merge has happened, and the environment keeps its own copy
    of the script until someone applies the new one (#989, #4309)."""
    try:
        base = pull.get("baseRefName") or default_branch()
        fetch = subprocess.run(
            ["git", "fetch", "-q", forge(), f"+refs/heads/{base}:refs/remotes/{forge()}/{base}"],
            capture_output=True,
            text=True,
            check=False,
        )
        ref = f"{forge()}/{base}"
        script = active_setup_script(ref)
        if script is None:
            return
        files = pull.get("files") or {}
        listed = {each["path"] for each in files.get("nodes") or []}
        if script not in listed and (files.get("totalCount") or 0) <= len(listed):
            return
        if fetch.returncode:
            print(
                f"PR #{pull['number']} changed {script}: {base} could not be fetched, so the environment's copy was not checked"
            )
            return
        shown = subprocess.run(
            ["git", "show", f"{ref}:{script}"], capture_output=True, text=True, check=False
        )
        if shown.returncode == 0 and is_incubating_script(shown.stdout):
            print(
                f"PR #{pull['number']} changed {script}: skipped env-sync"
                f" ({script} is marked incubating; customize it or set cloud.setup_script: null in {LOOP_YML.as_posix()})"
            )
            return
        folder = installed_scripts("engineering-loop")
        if folder is None or not (folder / "cloud_verifier.py").is_file():
            print(
                f"PR #{pull['number']} changed {script}: the engineering-loop skill is not installed, so the environment's copy was not checked"
            )
            return
        done = subprocess.run(
            [
                sys.executable,
                str(folder / "cloud_verifier.py"),
                "env-sync",
                "--script",
                script,
                "--base",
                ref,
            ],
            capture_output=True,
            text=True,
            check=False,
            timeout=120,
        )
        output = (done.stdout or done.stderr).strip()
        if not output:
            print(f"PR #{pull['number']} changed {script}: env-sync exited {done.returncode}")
        elif "\n" in output:
            print(f"PR #{pull['number']} changed {script}:\n{output}")
        else:
            print(f"PR #{pull['number']} changed {script}: {output}")
    except Exception as exc:  # noqa: BLE001 -- the PR has landed: a failed check only says so
        print(
            f"PR #{pull.get('number')}: setup-script check failed: {stderr_of(exc)}",
            file=sys.stderr,
        )


def land(
    pr: int | Sequence[int] | None,
    wait: bool = False,
    only: bool = False,
    as_json: bool = False,
) -> int:
    """`land_run`, then with `as_json` one JSON line per PR it judged (print_outcomes), whatever ended it."""
    if not as_json:
        return land_run(pr, wait, only)
    WANT_JSON[0] = True
    OUTCOMES.clear()
    JUDGED.clear()
    try:
        code = land_run(pr, wait, only)
    except Refused as exc:  # said as main says it, before the lines
        print(exc)
        code = 1
        mark_unjudged(pr)
    except subprocess.CalledProcessError as exc:
        print(exc.stderr.strip() or exc)
        code = 1
        mark_unjudged(pr)
    finally:
        WANT_JSON[0] = False
    print_outcomes()
    return code


def auto_land(pr: int, dry_run: bool = False) -> int:
    """Opt-in forge auto-land (#4200): evaluate `check merge <pr>` against `origin/<base>`'s `.gatekeeper.yml`
    and squash-merge pinned to the verified head SHA only when `land.auto_land` is true, no merge queue or
    `signed_squash_to` is configured, the PR uses squash merge, is open and not a draft, `check merge` exits 0,
    the evaluated merge action is `gates` (never `go` or `approval`), and the head carries its gate/affected-tests
    pass record (`head_recorded`). Exits 0 when merged or safely skipped."""
    toplevel()
    pull = pull_request(pr)
    state = pull.get("state")
    if state != "OPEN":
        print(f"PR #{pr}: state is {state}, not OPEN; skipping auto-land")
        return 0
    if pull.get("isDraft"):
        print(f"PR #{pr}: draft; skipping auto-land")
        return 0
    with policy_from(pull["baseRefName"]):
        _, loop = project()
        land_cfg = settings(loop).get("land", {})
        if not land_cfg.get("auto_land", False):
            print(f"PR #{pr}: land.auto_land is disabled in {POLICY}; skipping auto-land")
            return 0
        queue_name = held_by(loop, required_checks(pull["baseRefName"]))
        if queue_name != "land":
            print(f"PR #{pr}: base uses merge queue ({queue_name}); skipping direct auto-land")
            return 0
        if land_cfg.get("signed_squash_to"):
            print(f"PR #{pr}: land.signed_squash_to is set; skipping forge auto-land")
            return 0
        if (method := merge_method(pull, loop)) != "squash":
            print(f"PR #{pr}: merge method is {method} (not squash); skipping auto-land")
            return 0
        code = checked("merge", pull)
        if code != 0:
            print(f"PR #{pr}: check merge exited {code}; skipping auto-land")
            return 0
        issues = adopted(closing_issues(pull), loop)
        rated = rating(pull, issues, loop)
        if rated.merge != "gates":
            print(
                f"PR #{pr}: merge policy is {rated.merge} (not gates); requires explicit approval, skipping auto-land"
            )
            return 0
        if not head_recorded(pull):
            print(f"PR #{pr}: head has no recorded gate pass; skipping auto-land")
            return 0
        head = pull["headRefOid"]
        if dry_run:
            print(f"PR #{pr}: dry-run: would squash-merge at {head} (merge: gates)")
            return 0
        port("forge").merge(pr, "squash", head)
        print(f"PR #{pr}: auto-landed (squash) at {head}")
        return 0


def land_run(pr: int | Sequence[int] | None, wait: bool = False, only: bool = False) -> int:
    """landing() once, or with `wait` again every POLL seconds while it waits on something time clears, printing each
    new state once: until it ends, or exit 3 at CEILING."""
    if not wait:
        return landing(pr, only)[0]
    global waiting
    waiting = True  # locked() now stamps this land's place in the waiting order
    if place := os.environ.pop(WAIT_ENV, ""):
        since, ident, base, tip = place.split(":")
        waited.update(since=float(since), id=ident, base=base, tip=tip)
    # a stop (SIGTERM, SIGHUP) unwinds the whole wait, so the finally frees this land's place; landing_here sets the same
    # handler for the lock's own release and puts this one back
    previous = {sig: signal.getsignal(sig) for sig in STOPS}
    for sig, handler in previous.items():
        if handler is not signal.SIG_IGN:
            signal.signal(sig, stopped)
    try:
        return wait_loop(pr, only)
    finally:
        for sig, handler in previous.items():
            if handler is not None:
                signal.signal(sig, handler)
        waiting = False
        github.wait_until = (
            None  # the wait is over: gh() no longer guards, nor waits out a rate limit (#1771)
        )
        unwait(forget=True)


def land_wait() -> int:
    """Seconds `land --wait` waits in all: the ceiling the policy's `timeouts` derive (ceiling_of)."""
    _, loop = project()
    return ceiling_of(loop)


def timeouts(loop: str | None) -> dict[str, int]:
    """The policy's `timeouts` in seconds, each key's default (TIMEOUTS, today's values) where it sets none: `test`,
    one test's limit, which a project maps onto its runner's own per-test option in its `checks.affected` command, and
    `run`, one selection run's, the queue's check included. `file_budget` and `test_budget`, the time one test file and
    one test may take in the nightly's durations (`durations --check`), are there only when the policy sets them."""
    given = {**TIMEOUTS, **settings(loop).get("timeouts", {})}
    return {key: int(span(text).total_seconds()) for key, text in given.items()}  # type: ignore[union-attr]


def ceiling_of(loop: str | None) -> int:
    """`land --wait`'s ceiling in seconds: the queue's checks timeout (`timeouts.run`) plus a margin of one more run,
    for the batch ahead of the PR in the queue or the one retry of a red batch (mergify.yml's `max_checks_retries:
    1`); 2 hours with nothing set. A project's `land.wait`, deprecated, still wins, so a project that set it after
    #2199 keeps its wait. The landing lock's staleness is CEILING, whatever this is."""
    given = settings(loop).get("land", {}).get("wait")
    if given is not None and (found := span(str(given))):
        return int(found.total_seconds())
    return 2 * timeouts(loop)["run"]


def job_minutes(loop: str | None) -> int:
    """A CI job's `timeout-minutes` for the job that runs one selection: `timeouts.run` in whole minutes, rounded up,
    for the templates that render a project's workflows."""
    return -(-timeouts(loop)["run"] // 60)


def said_span(seconds: int) -> str:
    """A wait's length as the stop message says it, and as Mergify reads a duration: `2 hours`, `4 hours 30 minutes`,
    `90 seconds` (seconds only where a length has them)."""
    hours, minutes = divmod(seconds // 60, 60)
    rest = seconds % 60
    parts = [f"{hours} hour{'' if hours == 1 else 's'}"] if hours or not (minutes or rest) else []
    if minutes:
        parts.append(f"{minutes} minute{'' if minutes == 1 else 's'}")
    if rest:
        parts.append(f"{rest} second{'' if rest == 1 else 's'}")
    return " ".join(parts)


# `.mergify.yml`'s queue rule key the policy's `timeouts.run` sets (mergify_rendered)
CHECKS_TIMEOUT = re.compile(r"^([ \t]*checks_timeout:[ \t]*)(.*?)[ \t]*$", re.MULTILINE)
MERGIFY_FILE = ".mergify.yml"


def mergify_drift(root: Path, loop: str | None, whole: bool = True) -> str | None:
    """Why the repo's `.mergify.yml` is out of step with the policy, None where it is in step or there is none: its
    `checks_timeout` other than `timeouts.run` gives (the one line `check setup` reads, `whole` False), else, with
    `whole`, any other difference from mergify_rendered."""
    path = root / MERGIFY_FILE
    if not path.exists():
        return None
    held, wanted = read(path), mergify_rendered(loop)
    found, want = CHECKS_TIMEOUT.search(held), CHECKS_TIMEOUT.search(wanted)
    have = found[2] if found else None
    if have != want[2]:  # type: ignore[index]
        return (
            f"{MERGIFY_FILE}'s `checks_timeout` is {have!r}, but the policy's `timeouts.run` makes it"
            f" {want[2]!r}: write `gatekeeper.py timeouts --mergify > {MERGIFY_FILE}`"  # type: ignore[index]
        )
    if whole and held != wanted:
        return (
            f"{MERGIFY_FILE} differs from this skill's mergify.yml beyond `checks_timeout`: copy it unchanged, with"
            f" `gatekeeper.py timeouts --mergify > {MERGIFY_FILE}`"
        )
    return None


def tree_policy(root: Path) -> str | None:
    """The working tree's own policy, chosen as project() chooses the base's: what this checkout's own config files
    (`.mergify.yml`, a rendered workflow) must agree with, so a PR that changes `timeouts` and the file together is in
    step."""
    return chosen(read(root / POLICY) if (root / POLICY).exists() else None)


def tree_removals(root: Path) -> list[str]:
    """Every removed key, section and value the working tree's .gatekeeper.yml sets (removals), whatever else is off
    its schema there; none where it has none or it is no YAML."""
    try:
        return removals(Policy(read(root / POLICY)) if (root / POLICY).exists() else None)
    except Refused:
        return []  # no YAML: the loop steps read the base's, whose refusal setup lists


WORKFLOWS = Path(".github/workflows")
# a job's `timeout-minutes` that follows `timeouts.run`, marked so the check knows which job is the selection's (#2445)
JOB_MINUTES = re.compile(
    r"^[ \t]*timeout-minutes:[ \t]*(\d+)[ \t]*#[ \t]*timeouts\.run\b", re.MULTILINE
)
# the workflow that is the project's nightly: one comment line says so, and its push paths must be `select.build_inputs`
NIGHTLY_MARK = re.compile(r"^#[ \t]*timeouts:[ \t]*nightly\b", re.MULTILINE)


def push_paths(text: str) -> list[str]:
    """The `paths:` of a workflow's `push:` trigger, in order; empty when it has none (a push of any path)."""
    lines = text.splitlines()
    for at, line in enumerate(lines):
        if re.match(r"^[ \t]+push:[ \t]*$", line):
            indent = len(line) - len(line.lstrip())
            found: list[str] = []
            listing = False
            for row in lines[at + 1 :]:
                if row.strip() and len(row) - len(row.lstrip()) <= indent:
                    break
                if re.match(r"^[ \t]+paths:[ \t]*$", row):
                    listing = True
                elif listing and (item := re.match(r"^[ \t]+-[ \t]*(.+?)[ \t]*$", row)):
                    found.append(item.group(1).strip("\"'"))
                elif listing and row.strip() and not row.lstrip().startswith("#"):
                    listing = False
            return found
    return []


def limit_drift(root: Path, loop: str | None) -> list[str]:
    """One line for each limit out of step with `timeouts.run` (#2445), beside `.mergify.yml` (mergify_drift): a marked
    workflow job's `timeout-minutes`, the variable `checks.wall_clock_variable` names (in seconds), a `land.wait`
    set by hand, and the nightly workflow's push paths against `select.build_inputs`. Each names the file and the
    value the budget gives."""
    out: list[str] = []
    budget, minutes = timeouts(loop)["run"], job_minutes(loop)
    flows = sorted((root / WORKFLOWS).glob("*.y*ml")) if (root / WORKFLOWS).is_dir() else []
    named = settings(loop).get("wall_clock_variable")
    select = settings(loop).get("select", {})
    setting = re.compile(rf"\b{named}\b[\"']?[ \t]*[:=][ \t]*[\"']?(\d+)") if named else None
    files = [(f"{WORKFLOWS}/{flow.name}", read(flow)) for flow in flows]
    if setting and (root / "mise.toml").exists():
        files.append(("mise.toml", read(root / "mise.toml")))
    for where, text in files:
        out += [
            f"{where}: `timeout-minutes` is {found[1]} but `timeouts.run` ({said_span(budget)}) makes it {minutes}"
            for found in JOB_MINUTES.finditer(text)
            if int(found[1]) != minutes
        ]
        if setting and (limit := setting.search(text)) and int(limit[1]) != budget:
            out.append(
                f"{where}: `{named}` is {limit[1]} seconds but `timeouts.run` makes it {budget}"  # type: ignore[index]
            )
        if (
            NIGHTLY_MARK.search(text)
            and "build_inputs" in select
            and sorted(push_paths(text)) != sorted(select["build_inputs"])
        ):
            out.append(
                f"{where}: the nightly's push paths {push_paths(text)} differ from `select.build_inputs`"
                f" {list(select['build_inputs'])}"
            )
    land = settings(loop).get("land", {}).get("wait")
    if land is not None and (given := span(str(land))) and int(given.total_seconds()) != 2 * budget:
        out.append(
            f"{POLICY}: `land.wait` is {said_span(int(given.total_seconds()))} but `timeouts.run` makes it"
            f" {said_span(2 * budget)}: drop `land.wait`"
        )
    return out


def timeouts_verb(render: bool, check_only: bool, as_json: bool) -> int:
    """`timeouts`: every limit the working tree's policy derives from its `timeouts` block; `--mergify` prints the
    repo's `.mergify.yml` as rendered from it; `--check` exits 1 with one line where `.mergify.yml` is out of step."""
    root = toplevel()
    loop = tree_policy(root)
    if render:
        sys.stdout.write(mergify_rendered(loop))
        return 0
    if check_only:
        problems = [problem] if (problem := mergify_drift(root, loop)) else []
        problems += limit_drift(root, loop)
        if problems:
            print("\n".join(problems))
            return 1
        print("timeouts: every limit is in step with the policy's `timeouts`")
        return 0
    limits = timeouts(loop)
    derived = {
        "test": limits["test"],
        "run": limits["run"],
        "checks_timeout": said_span(limits["run"]),
        "job_timeout_minutes": job_minutes(loop),
        "land_wait": ceiling_of(loop),
    }
    if as_json:
        print(json.dumps(derived))
        return 0
    print(f"timeouts.test: {said_span(limits['test'])} (one test)")
    print(
        f"timeouts.run: {said_span(limits['run'])} (one selection run, the queue's check included)"
    )
    for key in ("file_budget", "test_budget"):
        if key in limits:
            print(f"timeouts.{key}: {said_span(limits[key])} (`durations --check`)")
    print(f"queue checks_timeout: {derived['checks_timeout']}")
    print(f"job timeout-minutes: {derived['job_timeout_minutes']}")
    overridden = "wait" in settings(loop).get("land", {})
    why = "land.wait, deprecated" if overridden else "the queue's checks timeout plus one more run"
    print(f"land --wait: {said_span(derived['land_wait'])} ({why})")
    return 0


def numbers_of(pr: int | Sequence[int] | None) -> list[int]:
    """The PR numbers a land names, each once."""
    return [] if pr is None else [pr] if isinstance(pr, int) else list(dict.fromkeys(pr))


def in_flight(number: int) -> bool:
    """Whether the last round left PR `number` to something that ends on its own, which is a land run again and no
    answer of the owner's: held by a merge queue (`watched["queued"]`), or waiting on its checks (a round that waited
    on neither the lock nor a queue, with the PR read: what Probe then watches). No GitHub read."""
    if number in watched["queued"]:
        return True
    return held_tip is None and any(p["number"] == number for p in watched["pulls"])


def wait_loop(pr: int | Sequence[int] | None, only: bool) -> int:
    """land's wait loop."""
    global held_tip
    # a land run again on the base's new code (caught_up) keeps the first run's ceiling; the clock is system-wide
    patience = land_wait()
    deadline = float(os.environ.pop(DEADLINE_ENV, "0")) or time.monotonic() + patience
    if earlier := json.loads(os.environ.pop(WORKTREES_ENV, "[]")):
        made.extend(earlier)  # execv runs no atexit: the next re-exec hands these on (caught_up)
        atexit.register(reap, earlier)
    said, spoke, heard, heard_at = "", 0.0, "", ""
    probe: Probe | None = (
        None  # the last round's probe, whose last CI read the next one starts from
    )
    # rounds in a row whose state did not change: the poll backs off with each (poll_seconds)
    quiet, rounds = 0, 0
    github.wait_until = deadline  # a GitHub rate limit waits, inside the ceiling
    missed = 0  # network failures in a row, of landing() and of the lock poll
    while True:
        held_tip = None
        watched.update(
            base="", pulls=[], required=set(), deferred=False, queued={}
        )  # this round's, never an earlier one's
        out, drifted = io.StringIO(), None
        try:
            with contextlib.redirect_stdout(out):
                code, again = landing(pr, only)
            missed = 0
            # a round that took the lock and landed nothing (its PR is not landable yet) stamps `idle`: waiters behind
            # it take the free lock meanwhile, and it keeps its place for when its PR is ready
            waited["idle"], waited["took"] = waited["took"], False
        except Drifted as exc:
            drifted = exc
        except subprocess.CalledProcessError as exc:
            # one dropped connection is no reason to give up a wait that may have been hours long
            missed += 1
            if missed >= MISSES or not NETWORK.search(stderr_of(exc)):
                raise
            print(
                f"land --wait: network failure {missed}/{MISSES}, trying again: {stderr_of(exc)}",
                flush=True,
            )
            code, again = WAITING, True
        finally:
            # a background command's log: each state once, not every 30 seconds, a held lock's age being no new
            # state; again every SLOT_SAY_SECONDS, so wait-for's stall check never reads a long wait as a hang
            state = re.sub(r"\d+ minutes? ago", "", out.getvalue())
            fresh = rounds == 0 or state != said
            quiet = quiet + 1 if state == said else 0
            rounds += 1
            if state != said or time.monotonic() - spoke >= SLOT_SAY_SECONDS:
                print(out.getvalue(), end="", flush=True)
                spoke = time.monotonic()
            said, heard = state, out.getvalue()
            heard_at = time.strftime("%H:%M:%SZ", time.gmtime())
        if drifted:
            caught_up(drifted, deadline)
        if not again:
            if code:  # a wait that exits with its PR neither merged nor ended (main is red) must not leave `waiting`
                land_event_of(pr, "failed", unless_ended=True)
            return code
        nap = poll_seconds(quiet)
        if time.monotonic() + nap > deadline:
            said_for = said_span(patience)
            print(f"land --wait stopped after {said_for}, still waiting")
            # a PR a queue holds or whose checks run is being moved: it needs no owner, only a land run again
            moving = [n for n in numbers_of(pr) if in_flight(n)]
            land_event_of(moving, "waiting")  # land_event leaves a PR that asked the owner as it is
            for number in numbers_of(pr):
                if (
                    WANT_JSON[0]
                    and number not in moving
                    and (pull := pull_request(number))["state"] == "OPEN"
                ):
                    mark(pull, "needs-owner", "ceiling")
            land_event_of(
                [n for n in numbers_of(pr) if n not in moving],
                "needs-owner",
                f"land --wait stopped after {said_for} with the PR still waiting: land it again or"
                " say what holds it.\n",
            )
            return WAITING
        # the sleep goes in POLL steps, so the log is never silent past wait-for's stall check, and each step probes
        # only what the round waited on (Probe, #1915): a held lock that moved is seen at once, and one held by a live
        # land is never asked of GitHub; CI turned green runs the round at once, another CI move after `nap`, and
        # nothing moving runs it again only after FULL. A land that names no PR
        # and holds no lock has nothing to probe, so its round runs again after `nap`
        seen = {} if probe is None or probe.greened else probe.checks
        probe, asleep, beaten = Probe(fresh=fresh, seen=seen), 0.0, 0.0
        while time.monotonic() + POLL <= deadline:
            time.sleep(POLL)
            github.read_afresh()  # the next read is GitHub's, not this run's memory (#2016)
            asleep += POLL
            if (
                heard and time.monotonic() - spoke >= SLOT_SAY_SECONDS
            ):  # wait-for's stall check reads silence as a hang; stamped, so a repeat never reads as a fresh read
                print(
                    "".join(f"[as read at {heard_at}] {line}" for line in heard.splitlines(True)),
                    end="",
                    flush=True,
                )
                spoke = time.monotonic()
            if (asleep >= FULL and not probe.lock) or (
                (probe.idle or probe.stirred) and asleep >= nap
            ):
                break
            if probe.idle or probe.stirred:
                continue
            # the beats a round writes, which a probe alone would let go stale
            if asleep - beaten >= BEAT:
                beaten = asleep
                probe.beat()
            try:
                moved = probe.moved()
            except subprocess.CalledProcessError as exc:
                if not probe.lock:
                    # a CI or queue probe that failed is no news, never the wait's end: the round, after its poll,
                    # reads all again and has its own network retries
                    print(
                        f"land --wait: the {'queue' if probe.queued else 'CI'} probe failed, the round reads again:"
                        f" {stderr_of(exc)}",
                        flush=True,
                    )
                    probe.stirred = True
                    continue
                missed += 1
                if missed >= MISSES or not NETWORK.search(stderr_of(exc)):
                    raise
                print(
                    f"land --wait: network failure {missed}/{MISSES}, polling again: {stderr_of(exc)}",
                    flush=True,
                )
                continue
            missed = 0
            if moved:
                break


class Probe:
    """What a waiting land reads between two landing() rounds (FULL says what): the held lock the last round waited
    on, else the base, the base's lock and the named PRs' heads and their checks. `idle` when it has neither,
    `stirred` once a CI state moved short of green (the round then runs again after its poll, with nothing more read
    meanwhile), `greened` once it moved to green. Each starts from what the round read (the base's tip and each head as
    the PRs gave them, each head's checks read at once), so a move between the round and the first poll is still a move;
    and checks read green that differ from what the last probe last read (`seen`) moved while the round ran (#3839)."""

    def __init__(
        self, fresh: bool = True, seen: dict[str, tuple[tuple[str, str], ...]] | None = None
    ) -> None:
        self.lock = held_tip
        self.since = time.monotonic()  # when the held lock last moved
        self.base, self.required = watched["base"], set(watched["required"])
        self.pulls = list(watched["pulls"])
        # each named PR's head ref, and the head the round read, which a push moves
        self.heads = {
            f"refs/pull/{p['number']}/head": p.get("headRefOid") or "" for p in self.pulls
        }
        self.base_tip: str | None = next(
            (p["baseRefOid"] for p in self.pulls if p.get("baseRefOid")), None
        )
        self.lock_tip: str | None = None
        self.deferred = bool(watched["deferred"])
        self.checks: dict[str, tuple[tuple[str, str], ...]] = {}
        # the named PRs a merge queue holds, and when their queue state was last read (the round, just now)
        self.queued: dict[int, str] = dict(watched.get("queued") or {})
        self.watched_at = time.monotonic()
        self.idle = not self.lock and not self.heads
        self.stirred = self.greened = False
        self.ready = False
        if not self.lock and not self.queued:
            for head in filter(None, self.heads.values()):
                try:
                    self.checks[head] = ci_state(head, self.required)
                except subprocess.CalledProcessError:
                    pass  # the first poll reads it
            # a green that moved since the last probe's read is news though the round's output is not: the round read
            # before CI finished, or the round after a green the last probe woke on (`greened`, seen empty) read
            # GitHub's lagging rollup; one that did not move is a green PR blocked on something else, which waits
            moved = any(
                self.checks.get(head) != (seen or {}).get(head)
                for head in self.heads.values()
                if head
            )
            self.ready = (
                (fresh or seen is None or moved) and not self.deferred and self._all_green()
            )

    def _all_green(self) -> bool:
        heads = [head for head in self.heads.values() if head]
        return bool(heads) and all(
            head in self.checks and ci_green(self.checks[head]) for head in heads
        )

    def beat(self) -> None:
        """This land's place in the waiting order and each named PR's `waiting` event, as a round writes them, so a
        quiet wait never reads as a dead one: both are git pushes, no GitHub API call."""
        if waited["id"] and waited["base"]:
            try:
                stamp_wait(waited["base"], self.pulls[0]["number"] if self.pulls else None)
            except subprocess.CalledProcessError as exc:
                print(
                    f"land --wait: its place in the waiting order was not stamped: {stderr_of(exc)}",
                    file=sys.stderr,
                )
        for pull in self.pulls:
            if pull["headRefName"] not in ended:
                land_event(pull, "waiting")

    def moved(self) -> bool:
        """Whether landing() should run again now: the held lock moved past a heartbeat, or has not moved for STALE
        seconds; a PR a merge queue holds merged, closed, left the queue or was pushed to (queue_moved); for a wait on
        CI, at once when a CI state moves to every watched head's required checks green (`greened`: the round that can
        land runs now, not after the nap, #3839), or on the first poll when they were already green as the wait began
        and stayed green (so a readied PR whose checks already passed does not wait for a change that never comes); any other move
        sets `stirred`, which runs the round after its poll."""
        if self.lock:
            return self.lock_moved()
        if self.queued:
            return self.queue_moved()
        if self.ci_moved():
            if not self.deferred and self._all_green():
                self.greened = True
                return True
            self.stirred = True
            return False
        return self.ready

    def queue_moved(self) -> bool:
        """At most once per QUEUE_WATCH seconds, one queue_watch read of the PRs a merge queue holds (#2101): True once
        one is no longer open (merged, closed), carries Mergify's DEQUEUED or lost QUEUED, or has a head other than the
        round's (a push, which takes it out of the queue). Mergify's queue is waited on, and GitHub's for a PR it
        already held when the wait began (#4335): a freshly enqueued one is left (#1287). A red check takes a PR out of the queue, so it is seen as a removal; the round then reads
        what happened."""
        if time.monotonic() - self.watched_at < QUEUE_WATCH:
            return False
        self.watched_at = time.monotonic()
        found = queue_watch(sorted(self.queued))
        for number, which in self.queued.items():
            now, head = found[number], self.heads.get(f"refs/pull/{number}/head")
            if now["state"] != "OPEN" or (head and now["headRefOid"] != head):
                return True
            if which == MERGIFY and (DEQUEUED in now["labels"] or QUEUED not in now["labels"]):
                return True
            if which == GITHUB and not now["isInMergeQueue"]:
                return True
        return False

    def lock_moved(self) -> bool:
        assert self.lock
        ref, tip = self.lock
        found = git("ls-remote", forge(), ref).split()[:1]
        if found == [tip]:
            return time.monotonic() - self.since >= STALE
        if found and restamped(ref, found[0], tip):
            global held_tip
            self.lock = held_tip = (ref, found[0])
            self.since = time.monotonic()
            return False
        return True

    def ci_moved(self) -> bool:
        branch, lock = f"refs/heads/{self.base}", LOCK.format(self.base)
        listed: dict[str, str] = {}
        watch = [branch, *([lock] if self.deferred else []), *self.heads]
        for line in git("ls-remote", forge(), *watch).splitlines():
            sha, _, name = line.partition("\t")
            listed[name.strip()] = sha.strip()
        base = listed.get(branch)
        if self.base_tip is None:
            self.base_tip = base
        elif base != self.base_tip:
            return True
        # the base's lock freed, where the round left it to another land: that land is done with it, so this one may
        # take it
        tip = listed.get(lock)
        if tip and self.lock_tip is not None and tip != self.lock_tip and lock_free(lock, tip):
            return True
        self.lock_tip = tip or ""
        # every watched head is read before saying so, since moved() judges whether all of them are green (#3839)
        stirred = False
        for ref, head in list(self.heads.items()):
            now = listed.get(ref) or head
            pushed = bool(head) and now != head
            self.heads[ref] = now
            if not now:
                continue
            state = ci_state(now, self.required)
            prev = self.checks.get(now)
            self.checks[now] = state
            if pushed or (
                prev != state if prev is not None else not self.deferred and ci_green(state)
            ):
                stirred = True
        return stirred


def restamped(ref: str, tip: str, old: str) -> bool:
    """Whether the lock's new `tip` is a HELD child of `old`: its holder's heartbeat, or a land that broke it as stale
    and holds it now, so a waiting land still waits."""
    name = ref.removeprefix("refs/heads/")
    git("fetch", "-q", forge(), f"+{ref}:refs/remotes/{forge()}/{name}")
    title, _, parents = git("log", "-1", "--format=%s%x00%P", tip).strip().partition("\0")
    return title.startswith(HELD) and parents.split()[:1] == [old]


def lock_free(ref: str, tip: str) -> bool:
    """Whether the lock's `tip` says it is free (FREE), fetched first: git only, no API call."""
    name = ref.removeprefix("refs/heads/")
    git("fetch", "-q", forge(), f"+{ref}:refs/remotes/{forge()}/{name}")
    return git("log", "-1", "--format=%s", tip).strip().startswith(FREE)


def ci_green(state: tuple[tuple[str, str], ...]) -> bool:
    """Whether every check in a ci_state() snapshot is green (not missing, pending, red, or a draft's skip)."""
    return bool(state) and all(status.upper() in {"SUCCESS", "NEUTRAL"} for _, status in state)


def ci_state(head: str, required: set[str]) -> tuple[tuple[str, str], ...]:
    """The state of each check on `head` a wait on CI reads: the base's `required` ones, or every check but the
    loop's own (OWN) where it requires none, each `pending` until it completes, from two ETag reads (rest_if_changed),
    which cost no quota while nothing changed. A check run still running moves no required check's state, so it
    runs no round."""
    _, runs = github.rest_if_changed(f"commits/{head}/check-runs?filter=latest&per_page=100")
    _, combined = github.rest_if_changed(f"commits/{head}/status?per_page=100")
    states: dict[str, str] = {}
    for status in combined.get("statuses") or []:  # newest first
        states.setdefault(status["context"], status["state"])
    for run in runs.get("check_runs") or []:
        done = run.get("status") == "completed"
        states[run["name"]] = (run.get("conclusion") or "pending") if done else "pending"
    names = required or set(states) - OWN
    return tuple(sorted((name, states.get(name, "missing")) for name in names))


DEADLINE_ENV = "LOOP_LAND_DEADLINE"
# the worktrees this process's ancestors made (land), handed on by caught_up
made: list[list[str]] = []
WORKTREES_ENV = (
    "LOOP_LAND_WORKTREES"  # JSON [[git dir, path]] of the worktrees caught_up made, removed at exit
)


def caught_up(drifted: Drifted, deadline: float) -> NoReturn:
    """A waiting land whose base moved its code or policy (another land merged a change to them) runs again from the
    base's new code, keeping its ceiling, since the wait was the point and nobody reads its log (#1280, #1314). A clean
    checkout of the base is fast-forwarded to the fetched `origin/<base>` and the land runs again in it (#1280). Any
    other checkout (a linked worktree on a PR branch or a detached head, an edited tracked file, a fast-forward
    refused) is left as it is, and the land runs again from a fresh detached worktree of `origin/<base>`, removed when
    that run ends (#1314), since moving a checkout the caller is using is not ours to do and a PR's own copy must never
    judge it. Nothing newer to run from (this checkout already is the base's tip, or the base lacks the running script)
    keeps the refusal, which would otherwise run again forever."""
    base, root = drifted.base, toplevel()
    ref = f"refs/remotes/{forge()}/{base}"

    def run(where: Path, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["git", "-C", str(where), *args], capture_output=True, text=True, check=False
        )

    def out(where: Path, *args: str) -> str:
        return run(where, *args).stdout.strip()

    before, tip = out(root, "rev-parse", "HEAD"), out(root, "rev-parse", ref)
    if before == tip and not out(root, "status", "--porcelain", "--untracked-files=no"):
        raise drifted
    script = Path(sys.argv[0]).resolve()
    argv, cwd = [sys.executable, *sys.argv], None
    if (
        out(root, "symbolic-ref", "-q", "HEAD") == f"refs/heads/{base}"
        and not out(root, "status", "--porcelain", "--untracked-files=no")
        and not run(root, "merge", "-q", "--ff-only", ref).returncode
        and out(root, "rev-parse", "HEAD") != before
    ):
        where = f"this checkout fast-forwarded to {forge()}/{base}"
    else:
        fresh = Path(tempfile.mkdtemp(prefix=f"land-{base.replace('/', '-')}-")).resolve()
        added = run(root, "worktree", "add", "-q", "--detach", str(fresh), tip)
        if added.returncode:
            fresh.rmdir()
            raise drifted
        gitdir = Path(out(root, "rev-parse", "--path-format=absolute", "--git-common-dir"))
        os.environ[WORKTREES_ENV] = json.dumps([*made, [str(gitdir), str(fresh)]])
        # the running script as the base has it; one outside the checkout is not drift, so it stays as it is
        if script.is_relative_to(root.resolve()):
            argv[1] = str(fresh / script.relative_to(root.resolve()))
            if not Path(argv[1]).exists():  # the base lacks it: nothing to run again from
                reap([[str(gitdir), str(fresh)]])
                raise drifted
        cwd, where = fresh, f"a fresh worktree of {forge()}/{base} ({fresh})"
    print(
        f"{drifted} -- {where} ({tip[:12]}): land runs again from its code",
        flush=True,
    )
    os.environ[DEADLINE_ENV] = repr(deadline)
    if waited["id"]:
        os.environ[WAIT_ENV] = ":".join(
            [repr(waited["since"]), waited["id"], waited["base"], waited["tip"]]
        )
    if cwd:
        os.chdir(cwd)
    os.execv(sys.executable, argv)


def reap(worktrees: Sequence[Sequence[str]]) -> None:
    """Remove the fresh worktrees that caught_up made for a land run again, now that none of them is this process's cwd."""
    os.chdir(tempfile.gettempdir())
    for gitdir, path in worktrees:
        subprocess.run(
            ["git", f"--git-dir={gitdir}", "worktree", "remove", "--force", path],
            capture_output=True,
            check=False,
        )


def poll_seconds(quiet: int = 0) -> float:
    """QUEUE_POLL, doubled for each of the `quiet` rounds in a row whose state did not change up to QUIET_POLL (#1771),
    or LOW_POLL when that is longer and the REST quota left is under LOW_QUOTA, plus up to POLL_JITTER random seconds
    so waiting lands do not poll in the same minute. The quota is the guard's reading (github.quota), from `gh api
    rate_limit`, which is not counted against it; gh shows no response headers, so nothing is read for free. A failed
    read keeps the quiet poll."""
    first = max(POLL, QUEUE_POLL)
    base = min(first * 2 ** min(quiet, 8), max(QUIET_POLL, first))
    found = github.quota("core")
    if found and found[0] < LOW_QUOTA * found[1]:
        base = max(base, LOW_POLL)
    return base + github.random.randint(0, POLL_JITTER)


# the heads of the PRs this land read as merged already (land_base, queue_landed), which no later step names
merged_heads: list[str] = []
# whether drop_records ran in this land already, so the sweep at its end doesn't fetch the records again
RECORDS_DROPPED: list[bool] = [False]


def landing(pr: int | Sequence[int] | None, only: bool = False) -> tuple[int, bool]:
    """landing_run(), then the record sweep of every land, whatever path it took (a local merge, a hand-over to
    Mergify or GitHub's queue, a refusal): the record branches no open PR's head needs, and those of each named PR
    that is merged by now, are deleted from origin (#1869). A failed delete or read is one warning line, never a
    failure of the land."""
    RECORDS_DROPPED[0] = False
    merged_heads.clear()
    OUTCOMES.clear()  # a wait's last round alone says where each PR stands
    JUDGED.clear()
    try:
        code, again = landing_run(pr, only)
    except Exception:
        sweep_records()
        raise
    if not again:  # a round a wait will repeat sweeps once, at its end, not on every poll
        sweep_records()
        sweep_upgrade()
    return code, again


def sweep_upgrade() -> None:
    """upgrade_sweep, at the end of a land that has settled (the first land after an upgrade does the repo's one sweep):
    a failure is one warning line, never a failure of the land."""
    try:
        upgrade_sweep()
    except Exception as exc:  # noqa: BLE001 - a sweep must never fail or mask the land
        print(f"the upgrade sweep after land failed: {' '.join(str(exc).split())}")


def sweep_records() -> None:
    if RECORDS_DROPPED[0]:
        return
    try:
        merged = [
            head
            for pull in watched.get("pulls", [])
            if (head := pull.get("headRefOid")) and pull_status(pull["number"])["state"] == "MERGED"
        ]
        drop_records(list(dict.fromkeys([*merged_heads, *merged])))
    except Exception as exc:  # noqa: BLE001 - a sweep must never fail or mask the land
        print(f"the record sweep after land failed: {' '.join(str(exc).split())}")


def landing_run(pr: int | Sequence[int] | None, only: bool = False) -> tuple[int, bool]:
    """Land every landable PR into the base (the first named PR's, else the default branch) through its merge queue,
    the GitHub merge queue where its rules require one, else the local merge queue, where .gatekeeper.yml lets land run (placed)
    (`only`: the named PRs alone); the exit, and whether a wait would end it (lock, CI on a head, a queue entry), so
    land --wait runs it again. Every decision is the policy of the base the PRs
    merge onto (policy_from): the named PRs' base is read first (land_base, which changes no open PR, and gives one the GitHub merge queue merged its
    `Landed` comment: queue_landed), the base fetched,
    and its policy read to place the land (placed: where it may run and the key it signs with) and to ready drafts,
    then read again after the fetch under the lock for the batch (landing_here)."""
    ended.clear()
    watched.update(base="", pulls=[], required=set(), deferred=False, queued={})
    named, base, worst = land_base(pr)
    if named is None:
        return worst, False
    watched.update(base=base, pulls=list(named))
    own_prs(named)
    # origin's policy now, not the clone's last fetch of it, so no draft is readied under a policy already replaced
    fetch = subprocess.run(
        ["git", "fetch", "-q", forge(), f"+refs/heads/{base}:refs/remotes/{forge()}/{base}"],
        capture_output=True,
        text=True,
        check=False,
    )
    if fetch.returncode:
        print(
            f"land could not fetch {base} from origin, so it readies no draft before the lock:"
            f" {' '.join(fetch.stderr.split()) or f'exit {fetch.returncode}'}"
        )
    with policy_from(base):
        tracker, loop = project()
        host_takes_pre_land(
            loop
        )  # before any lock, draft or step: a host that can't run it refuses up front (#2577)
        # the base's rules pick the merge queue, and with it whether a cloud land signs (placed)
        rules = required_checks(base)
        watched["required"] = (set(rules) - OWN) | listed_checks(loop)
        # Mergify, like GitHub's queue, merges and signs each PR itself, so a cloud land needs no key for it
        with placed(loop, held_by(loop, rules) != "land"), printing() as printed:
            code, again = landing_here(
                named, base, worst, tracker, loop, only, not fetch.returncode, rules
            )
        if code == 1 and not printed[0]:
            # every refusal says why; an exit 1 that printed nothing names what each named PR's outcome recorded (#3014)
            for pull in named:
                seen = OUTCOMES.get(pull["number"], {})
                print(
                    f"PR #{pull['number']}: land refused it ({seen.get('state', 'refused')}"
                    f"{': ' + seen['cause'] if seen.get('cause') else ''}) and no step printed why: run"
                    f" `check merge {pull['number']}` for the gaps it finds"
                )
        if (
            waiting and again
        ):  # the beat of a wait that goes on: each poll rewrites it, but never an end of this round
            for pull in named:
                if pull["headRefName"] not in ended:
                    land_event(pull, "waiting")
        return code, again


class Counting:
    """A stdout that counts what is written to it and passes everything on to the stream it stands in for."""

    def __init__(self, stream: Any, printed: list[int]) -> None:
        self.stream, self.printed = stream, printed

    def write(self, text: str) -> int:
        self.printed[0] += len(text.strip())
        return self.stream.write(text)

    def __getattr__(self, name: str) -> Any:
        return getattr(self.stream, name)


@contextlib.contextmanager
def printing() -> Iterator[list[int]]:
    """How many non-blank characters the block prints to stdout, in a one-item list read after it."""
    printed = [0]
    stream = sys.stdout
    sys.stdout = Counting(stream, printed)  # type: ignore[assignment]
    try:
        yield printed
    finally:
        sys.stdout = stream


def land_base(
    pr: int | Sequence[int] | None,
) -> tuple[list[dict[str, Any]] | None, str, int]:
    """The named PRs that can land together, the base they merge onto (the first one's, else the default branch) and
    the worst exit of those left out (1 or 0); None for the PRs when every named one was left out."""
    numbers = [] if pr is None else [pr] if isinstance(pr, int) else list(dict.fromkeys(pr))
    named: list[dict[str, Any]] = []
    worst = 0  # of the named PRs that end here, 1 over 3 over 0
    for number in numbers:
        pull = pull_request(number)
        if pull["state"] == "MERGED":
            print(f"PR #{number} is merged")
            merged_heads.append(pull["headRefOid"])  # for the sweep that ends this land (#1869)
            mark(pull, "merged")  # before the trail's writes, which may fail
            mark(pull, "merged", url=queue_landed(pull))
        elif pull["state"] != "OPEN":
            if len(numbers) == 1:
                raise Refused(f"PR #{number} is closed: nothing to land")
            print(f"PR #{number} is closed: nothing to land")
            worst = 1
        elif named and pull["baseRefName"] != named[0]["baseRefName"]:
            print(
                f"PR #{number} targets {pull['baseRefName']}, not {named[0]['baseRefName']} like #{named[0]['number']}:"
                " land one base at a time"
            )
            worst = 1
        else:
            named.append(pull)
    if numbers and not named:
        return None, "", worst
    base = named[0]["baseRefName"] if named else default_branch()
    return named, base, worst


def landing_here(
    named: list[dict[str, Any]],
    base: str,
    worst: int,
    tracker: str | None,
    loop: str | None,
    only: bool = False,
    ready: bool = True,
    rules: set[str] | None = None,
) -> tuple[int, bool]:
    """land_base's batch under the lock, `rules` the base's required checks (required_checks, read here when None). `tracker` and `loop`, the policy read before the lock, decide only which
    drafts to mark ready before the wait (none without `ready`: the base's fetch failed, so its policy may be stale),
    so the holder's next batch includes them; after the fetch under the lock the policy is read again, and that copy
    alone decides the batch: the land is placed again under it (placed: refused, the lock released, where it now
    excludes this place, and signed with its key), every PR is judged under it, a draft this land readied that it would
    not have readied goes back to draft (unreadied), and a verdict readied() kept for a draft it refused is reused only
    when the policy is unchanged."""
    # the base's rules and the policy pick the merge queue (held_by), never a mix of two;
    # `loop:approvals`, `gatekeeper` and `land` are the loop's own statuses (OWN), on the proofs land reads itself
    rules = required_checks(base) if rules is None else rules
    required = (rules - OWN) | listed_checks(loop)
    said, red = red_base(base, loop)
    for line in said:
        print(line)
    if red:
        mark_base_red(named, base)
        raise Refused("\n".join(red))
    queue = held_by(loop, rules)  # before readied, so a refused policy touches no PR
    # a draft is ready before the wait for the lock, so the holder's next batch includes it
    if ready:
        named = readied(named, required, tracker, loop)
    if queue == GITHUB:
        return github_queue(named, base, tracker, loop, required, rules.queue, only, worst)
    if queue == MERGIFY:
        return mergify_queue(named, base, tracker, loop, required, only, worst)
    previous = {sig: signal.getsignal(sig) for sig in STOPS}
    stoppable = {sig for sig, handler in previous.items() if handler is not signal.SIG_IGN}
    # every lock commit pushed, each before its push; taken stays None while the last one's push may have reached origin
    held: list[str] = []
    taken = None
    stop = threading.Event()
    try:
        for sig in stoppable:  # a land under nohup still outlives a hangup
            signal.signal(sig, stopped)
        taken = locked(base, held, named[0]["number"] if named else None)
        if not taken:
            if WANT_JSON[0]:
                for pull in named or ready_pulls(base):
                    mark(pull, "waiting", "lock")
            # a named PR left out already is a refusal, which the wait for the lock doesn't clear: 1 over 3
            return (1 if worst else WAITING), True
        beating_for[:] = named
        threading.Thread(target=heartbeat, args=(base, held, stop), daemon=True).start()
        # the base as origin has it once the lock is ours, so no land moved it between this fetch and the batch
        git("fetch", "-q", forge(), f"+refs/heads/{base}:refs/remotes/{forge()}/{base}")
        judge_with_base(base)
        # another land may have changed the base's policy while this one waited: from here on only the fetched one
        fresh = project()
        if fresh != (tracker, loop):
            named = unreadied(
                [{k: v for k, v in pull.items() if k != "verdict"} for pull in named], base, *fresh
            )
        # the fetched policy's listed checks decide the batch, not the ones read before the lock (#3023)
        under_lock = (rules - OWN) | listed_checks(fresh[1])
        with placed(fresh[1]):
            return local_queue(named, base, *fresh, under_lock, only, held, worst)
    finally:
        # a stop from here on waits, blocked, until the lock is released and the handlers are back: raised inside the
        # release it would kill its push and leave the lock. The push runs in a session of its own, since some of its
        # children (ssh, gh as the credential helper) unblock the signals, and a stop of the land's group would end them
        mask = signal.pthread_sigmask(signal.SIG_BLOCK, STOPS)
        stop.set()
        beating_for.clear()
        with (
            beating
        ):  # the beat in flight finishes, so `held` ends on the commit that reached origin
            pass
        if held and taken is not False:
            released = unlock(base, held[-1])
            if released.returncode and taken:
                print(
                    f"the landing lock {lock_name(base)} was not released: {' '.join(released.stderr.split())}"
                )
        for sig, handler in previous.items():
            if handler is not None:  # None: a handler set outside Python, which can't be put back
                signal.signal(sig, handler)
        waiting = signal.sigpending() & stoppable
        # taken here, so a stop that waited ends the land as one caught earlier would, not by the default handler
        for sig in waiting:
            signal.sigwait({sig})
        signal.pthread_sigmask(signal.SIG_SETMASK, mask)
        if waiting:
            sys.exit(128 + min(waiting))


# the script files running here: this one, and the gatekeeper beside it when this is the approvals.py shim that runs
# the gatekeeper's source (the same file, once, when the gatekeeper runs directly)
RUNNING = tuple(dict.fromkeys((__file__, str(Path(__file__).with_name("gatekeeper.py")))))


def base_drift(base: str, rules: bool = True) -> list[str]:
    """The running gatekeeper.py and github_adapter.py and the policy file (.gatekeeper.yml) whose text here differs from
    `origin/<base>`'s, as repo paths, since a PR's own edit of the code or rules that judge it must not judge it. Reads
    the ref as fetched (a land has just fetched it); a script inside the checkout that the base lacks (a PR adds or moves it) differs; only one
    installed outside the checkout, or a ref that is missing, has nothing to compare and counts as equal. A policy file
    is compared as this run reads it (policy_bytes): with no working tree, origin's default branch's, so a land into
    the default branch finds no drift by construction, and one into another base still compares with that base's.
    Without `rules`, the code alone: for a caller that reads every policy file from the base (project()) and writes
    nothing, as `check stalled`, a working tree's edit of them judges nothing."""
    root = toplevel()
    ref = f"refs/remotes/{forge()}/{base}"
    if subprocess.run(
        ["git", "-C", str(root), "rev-parse", "--verify", "-q", ref],
        capture_output=True,
        check=False,
    ).returncode:
        return []
    paths: list[Path] = []
    # the gatekeeper and its GitHub adapter, the code that judges
    for running_file in reversed(dict.fromkeys((*RUNNING, github.__file__ or ""))):
        try:
            paths.insert(0, Path(running_file).resolve().relative_to(root.resolve()))
        except ValueError:
            pass
    differ = []
    for path in [*paths, *((POLICY,) if rules else ())]:
        theirs = shown_at(root, ref, path)
        if path == POLICY:
            ours = policy_bytes(root, path)
        else:
            try:
                ours = (root / path).read_bytes()
            except OSError:
                ours = None
        if ours != theirs:
            differ.append(path.as_posix())
    return differ


def judge_with_base(base: str, fetch: bool = False, rules: bool = True) -> None:
    """Refuse, naming the files, when the code or policy running here is not `origin/<base>`'s, so the caller runs from
    the base's code; under GITHUB_ACTIONS (a workflow that checks out the PR) also when HEAD is not on the base's history.
    Without `rules`, only the code is compared (base_drift)."""
    if fetch:  # a land has fetched it already
        fetched_base = subprocess.run(
            [
                "git",
                "-C",
                str(toplevel()),
                # through `gh`, so GH_TOKEN works where the checkout persisted no credentials
                "-c",
                "credential.helper=",
                "-c",
                "credential.helper=!gh auth git-credential",
                "fetch",
                "-q",
                forge(),
                f"+refs/heads/{base}:refs/remotes/{forge()}/{base}",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        if fetched_base.returncode:
            raise Refused(
                f"could not fetch {forge()}/{base} ({' '.join(fetched_base.stderr.split()) or 'no reason given'}):"
                " a stale ref would judge by another tip's files"
            )
    if os.environ.get("GITHUB_ACTIONS") == "true":
        tip = subprocess.run(
            [
                "git",
                "-C",
                str(toplevel()),
                "rev-parse",
                "--verify",
                "-q",
                f"refs/remotes/{forge()}/{base}^{{commit}}",
            ],
            capture_output=True,
            text=True,
            check=False,
        ).stdout.strip()
        # ponytail: on the base's history, not its tip (#2464): a base that moved during the job leaves an older base
        # commit checked out, which is safe to judge from, since base_drift right after refuses when the script or the
        # rule files differ from the tip's
        if tip and (
            subprocess.run(
                ["git", "-C", str(toplevel()), "merge-base", "--is-ancestor", "HEAD", tip],
                capture_output=True,
                check=False,
            ).returncode
            != 0
        ):
            raise Refused(
                f"the checked-out commit is not {forge()}/{base}'s tip ({tip[:12]}): a workflow that checks out the PR judges"
                " it by its own rules; check out the base"
            )
    if differ := base_drift(base, rules):
        raise Drifted(
            f"{', '.join(differ)} differ{'s' * (len(differ) == 1)} from {forge()}/{base}'s: a PR's own copy would judge it;"
            f" run from a clean checkout of {forge()}/{base}, not the PR's own:"
            f" `git fetch -q {forge()} && git checkout -q --detach {forge()}/{base}`",
            base,
        )


def stopped(signum: int, _frame: Any) -> None:
    """A land stopped by SIGTERM or SIGHUP (a killed process group, a harness timeout) unwinds, so landing's finally
    releases the lock. Further stops are ignored first: `uv run` forwards the same signal again, and a second exit
    raised on the way to the release would cut landing's cleanup short. SIGKILL can't be caught, and leaves the lock to
    be broken as stale."""
    for sig in STOPS:
        signal.signal(sig, signal.SIG_IGN)
    sys.exit(128 + signum)


def wait_push(title: str, base: str, body: str) -> None:
    """Push a `title` child of this land's last waiting commit to its waiting ref: a fast-forward (the first one
    creates the branch), never a force or a delete, so a host that may only create and fast-forward branches (a cloud
    session) takes part. A failed push (the network) leaves the last stamp in place, which stays live for
    WAITER_STALE; one whose answer was lost is found again on origin."""
    ref = WAIT_REF.format(base, waited["id"])
    empty = git("hash-object", "-t", "tree", "-w", os.devnull).strip()
    commit = git(
        "commit-tree",
        *(["-p", waited["tip"]] if waited["tip"] else []),
        "-m",
        f"{title} [skip ci]\n\n{body}, pid {os.getpid()}, nonce {os.urandom(4).hex()}",
        empty,
    ).strip()
    pushed = subprocess.run(
        ["git", "push", "-q", "--no-verify", forge(), f"{commit}:{ref}"],
        capture_output=True,
        text=True,
        check=False,
    )
    if not pushed.returncode or git("ls-remote", forge(), ref).split()[:1] == [commit]:
        waited["tip"] = commit


def stamp_wait(base: str, pr: int | None) -> None:
    """Stamp this waiting land's place: a commit dated now, its body holding when the land began to wait (to the
    millisecond, as `waiter_ahead` compares it, so two lands never read each other's order differently)."""
    waited["since"] = waited["since"] or round(time.time(), 3)
    waited["id"] = waited["id"] or os.urandom(6).hex()
    waited["base"] = base
    wait_push(
        "waiting",
        base,
        f"since {waited['since']:.3f}"
        + (f", PR #{pr}" if pr is not None else "")
        + (", idle" if waited["idle"] else ""),
    )


def waiter_ahead(base: str) -> str | None:
    """The PR text of the longest live waiter that began before this land (None: none does, or origin can't be read).
    A ref marked done, or whose land has not stamped for CEILING (it died), is dropped where origin lets us delete."""
    mine = (waited["since"], waited["id"])
    ahead = None
    try:
        refs = [
            x.split("\t")[1]
            for x in git("ls-remote", forge(), WAIT_REF.format(base, "*")).splitlines()
        ]
        if refs:
            git(
                "fetch",
                "-q",
                forge(),
                *(f"+{r}:{r.replace('refs/heads/', f'refs/remotes/{forge()}/')}" for r in refs),
            )
        for ref in refs:
            stamp, title, body = git(
                "log",
                "-1",
                "--format=%ct%x00%s%x00%b",
                ref.replace("refs/heads/", f"refs/remotes/{forge()}/"),
            ).split("\0")
            age = time.time() - int(stamp)
            if title.startswith("done") or age > CEILING:
                subprocess.run(
                    ["git", "push", "-q", "--no-verify", forge(), "--delete", ref],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                continue
            since = re.search(r"since (\d+(?:\.\d+)?)", body)
            theirs = (float(since[1]) if since else 0.0, ref.rsplit("/", 1)[1])
            if (
                theirs[1] != waited["id"]
                and age <= WAITER_STALE
                and ", idle" not in body
                and theirs < mine
                and (ahead is None or theirs < ahead[0])
            ):
                named = re.search(r"PR #(\d+)", body)
                ahead = (
                    theirs,
                    f"PR #{named[1]}" if named else f"pid {body.split('pid ')[-1].split(',')[0]}",
                )
    except subprocess.CalledProcessError:
        return None
    return ahead[1] if ahead else None


def unwait(forget: bool = False) -> None:
    """This land stops counting as a waiter: a done child of its ref (a fast-forward, which every host may push), then a
    delete where the host may. `forget`: the wait is over, so its place goes too; otherwise (the land took the lock)
    the place is kept, so a land that takes it and lands nothing does not rejoin at the back."""
    if waited["id"] and waited["tip"]:
        wait_push("done", waited["base"], f"since {waited['since']:.3f}")
        subprocess.run(
            [
                "git",
                "push",
                "-q",
                "--no-verify",
                forge(),
                "--delete",
                WAIT_REF.format(waited["base"], waited["id"]),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
    if forget:
        waited.update(since=0.0, id="", base="", tip="", took=False, idle=False)


def lock_name(base: str) -> str:
    """The landing lock's branch for `base`, as messages name it."""
    return LOCK.format(base).removeprefix("refs/heads/")


def lock_commit(title: str, parent: str | None, pr: int | None = None) -> str:
    """A landing lock commit: the empty tree, `title` (HELD or FREE) with [skip ci], `parent` the tip it moves on from,
    and in its body the pid and the PR `pr` it lands last (so a waiting land reads the lock as released once that PR
    merged: released; no hostname goes on the public branch), then a random value, since two lands in the same
    second, under one identity, would otherwise build one commit, and the second push of it would succeed as a no-op.
    Its commit date is its age."""
    empty = git("hash-object", "-t", "tree", "-w", os.devnull).strip()
    landing = f", PR #{pr}" if pr is not None else ""
    return git(
        "commit-tree",
        *(["-p", parent] if parent else []),
        "-m",
        f"{title} [skip ci]\n\npid {os.getpid()}{landing}, {BEATS}, nonce {os.urandom(8).hex()}",
        empty,
    ).strip()


def leased(base: str, ours: str, tip: str | None, **kw: Any) -> subprocess.CompletedProcess[str]:
    """Push `ours`, a child of `tip` (None: the branch is missing), to the base's lock branch, leased on `tip`, so of
    two lands pushing from one tip one wins and nothing is ever rewritten. --no-verify, since a lock commit holds the
    empty tree and a project's pre-push checks have nothing of it to check."""
    ref = LOCK.format(base)
    return subprocess.run(
        [
            "git",
            "push",
            "-q",
            "--no-verify",
            f"--force-with-lease={ref}:{tip or ''}",
            forge(),
            f"{ours}:{ref}",
        ],
        capture_output=True,
        text=True,
        check=False,
        **kw,
    )


def heartbeat(base: str, held: list[str], stop: threading.Event) -> None:
    """While the lock is ours, every BEAT seconds push a HELD child of our newest commit, leased on it, so the lock's
    stamp stays fresh. A refused push means another land took the lock (broke it as stale, or read its PR as merged):
    our commits are dropped from `held`, which nothing then releases, as repointed() does. A push
    that fails for another reason (the network) is tried again at the next beat. A stop signal is left to the main
    thread, which releases the lock."""
    signal.pthread_sigmask(signal.SIG_BLOCK, STOPS)

    # Only a `land --wait` beats `waiting` (events.md): a land that is not waiting ends with no event of its own, and a
    # stale `waiting` would read as a live wait until it went silent. The first beat comes when the lock is taken, since
    # a gate under the lock can outlast a native wait's two beats of silence; the lock's own stamp is fresh from the
    # take, so its first push waits a BEAT.
    def beat() -> None:
        for pull in beating_for if waiting else []:
            if not stop.is_set():
                land_event(pull, "waiting")

    beat()
    while not stop.wait(BEAT):
        beat()
        with beating:
            if stop.is_set() or not held:
                return
            ours = held[-1]
            # the PR our newest commit names, so a land waiting on this lock still reads it as released once that merges
            try:
                named = re.search(r"\bPR #(\d+)\b", git("log", "-1", "--format=%b", ours))
                held.append(lock_commit(HELD, ours, int(named[1]) if named else None))
            except (
                subprocess.CalledProcessError
            ):  # git failed locally: no beat this time, the next one tries again
                continue
            try:
                pushed = leased(
                    base, held[-1], ours, timeout=BEAT_PUSH
                )  # a hung push must not hold `beating` for ever
            except subprocess.TimeoutExpired:
                pushed = subprocess.CompletedProcess([], 1)
            if pushed.returncode:
                tip = lock_tip(base)
                if (
                    tip is None
                ):  # unreadable (the network): the commit may have reached origin, so it stays ours
                    continue
                if (
                    tip in held
                ):  # a push reached origin and only its answer was lost: what came after it did not
                    del held[held.index(tip) + 1 :]
                    continue
                held.clear()  # another land's tip
                return


def lock_tip(base: str) -> str | None:
    """The lock branch's tip on origin, None where it is missing or unreadable."""
    try:
        found = git("ls-remote", forge(), LOCK.format(base)).split()
    except subprocess.CalledProcessError:
        return None
    return found[0] if found else None


def unlock(base: str, ours: str) -> subprocess.CompletedProcess[str]:
    """Release the landing lock: push a FREE child of `ours`, leased on it, so a lock broken as stale and taken by
    another land meanwhile stays theirs. In a session of its own (landing says why)."""
    return leased(base, lock_commit(FREE, ours), ours, start_new_session=True)


def locked(base: str, held: list[str], pr: int | None = None) -> bool:
    """Take the base's landing lock, naming `pr`: push a HELD child of its FREE tip (the first lock commit, with no
    parent, where the branch is missing), leased on that tip. A HELD tip is another land's; one older than CEILING by
    its commit date is stale, and one naming a PR already merged into the base is released (released): either is
    broken and taken by the same push of a HELD child. Each commit is put in `held` before its push, so a stop
    as it reaches origin still releases it. False, after saying who holds it since when, while another land holds it
    or LEGACY, the previous version's lock, is on origin and no older than CEILING."""
    ref, name = LOCK.format(base), lock_name(base)
    if waiting:
        stamp_wait(base, pr)
    tip, refused = (
        "",
        "",
    )  # "": not read yet; a refusal of a push from the tip read again is origin's, not a race's
    for _ in range(3):
        listed = {
            line.split("\t")[1] for line in git("ls-remote", forge(), LEGACY, ref).splitlines()
        }
        if LEGACY in listed:
            try:
                git("fetch", "-q", forge(), f"+{LEGACY}:{LEGACY}")
            except subprocess.CalledProcessError as exc:
                if git(
                    "ls-remote", forge(), LEGACY
                ).strip():  # still there: the fetch itself failed
                    raise Refused(
                        f"could not read the previous version's landing lock {LEGACY}: {' '.join(str(exc.stderr).split())}"
                    ) from exc
                continue  # released since the listing: read origin again
            age = int(time.time()) - int(git("log", "-1", "--format=%ct", LEGACY).strip())
            if age <= CEILING:
                print(
                    f"a land of the previous version holds the landing lock {LEGACY}: land --wait waits for it"
                )
                return False
            # stale, left by a land that died: passed over, never written, as the previous version would break it
        before, tip = tip, None
        if ref in listed:
            git("fetch", "-q", forge(), f"+{ref}:refs/remotes/{forge()}/{name}")
            tip = git("rev-parse", f"refs/remotes/{forge()}/{name}").strip()
        if refused and tip == before:
            raise Refused(f"origin refused the landing lock {name}: {refused}")
        if tip:
            stamp, title, holder = git("log", "-1", "--format=%ct%x00%s%x00%b", tip).split("\0")
            if title.startswith(HELD):
                taken = int(stamp)
                age = int(time.time()) - taken
                holder = holder.strip().split(", nonce ")[0]
                dead = age > STALE and f", {BEATS}" in holder
                if age <= CEILING and not dead and (done := released(base, holder)):
                    print(f"the landing lock {name} ({holder}) is released: {done}: broken")
                elif dead and age <= CEILING:
                    print(
                        f"the landing lock {name} ({holder}) was last stamped {age // 60} minutes ago, past"
                        f" {STALE // 60}: its land is gone, broken as stale"
                    )
                elif age <= CEILING:
                    global held_tip
                    held_tip = (ref, tip)
                    print(
                        f"another land holds the landing lock {name} ({holder}), taken {age // 60} minutes ago"
                        f" ({time.strftime('%Y-%m-%d %H:%M:%S UTC', time.gmtime(taken))}): land --wait waits for it"
                    )
                    return False
                else:
                    print(
                        f"the landing lock {name} is {age // 3600} hours old, past {CEILING // 3600} hours: broken as"
                        " stale"
                    )
        if waiting and (first := waiter_ahead(base)):
            watched["deferred"] = True
            print(
                f"{first} began waiting for the landing lock {name} before this land, so it takes it first"
            )
            return False
        held.append(lock_commit(HELD, tip, pr))
        pushed = leased(base, held[-1], tip)
        if not pushed.returncode:
            unwait()
            waited["took"] = True
            return True
        refused = " ".join(pushed.stderr.split())
    print(
        f"other lands kept taking the landing lock {name} as this one tried to: land --wait waits for it"
    )
    watched["deferred"] = True
    return False


def released(base: str, holder: str) -> str | None:
    """Why a HELD lock whose body is `holder` is released though never freed: the PR it names (the last its land
    merges) is merged and origin's base holds its merge commit, so its land's work is done; None for a lock naming no
    PR (written before #901, waited on until CEILING), an open one, a merge the base lacks, or a PR GitHub can't read
    now (waited on, so a GitHub outage breaks no live land's lock)."""
    if (named := re.search(r"\bPR #(\d+)\b", holder)) is None:
        return None
    number = int(named[1])
    try:
        pull = merged_pull(number)
    except subprocess.CalledProcessError:
        return None
    if pull is None or not (sha := pull.get("merge_commit_sha")):
        return None
    subprocess.run(
        ["git", "fetch", "-q", forge(), f"+refs/heads/{base}:refs/remotes/{forge()}/{base}"],
        capture_output=True,
        check=False,
    )
    contained = subprocess.run(
        ["git", "merge-base", "--is-ancestor", sha, f"refs/remotes/{forge()}/{base}"],
        capture_output=True,
        check=False,
    )
    return f"PR #{number} merged into {base} as {sha}" if contained.returncode == 0 else None


def repointed(base: str, held: list[str], pr: int) -> None:
    """Before the batch's merges, move the lock to a HELD child of ours naming `pr`, the last PR it merges, leased on
    ours: a lock naming an earlier PR would read as released once that one merged, with the rest still to merge. A
    refused push means another land took the lock meanwhile (it read our PR as merged, merged by hand, or our lock as
    stale), so nothing is merged and theirs is left alone: our commits are dropped from `held`, which nothing then
    releases."""
    with beating:
        if not held:  # the heartbeat found the lock taken
            raise Refused(
                f"another land took the landing lock {lock_name(base)} while this one worked, so nothing was merged"
            )
        ours = held[-1]
        held.append(lock_commit(HELD, ours, pr))
        pushed = leased(base, held[-1], ours)
    if pushed.returncode:
        held.clear()
        raise Refused(
            f"another land took the landing lock {lock_name(base)} before this one's merges, so nothing was merged:"
            f" {' '.join(pushed.stderr.split())}"
        )


def proof_gaps(
    pull: dict[str, Any], tracker: str | None, loop: str | None
) -> tuple[list[str], Any]:
    """What keeps the PR from landing before CI is asked about, as lines to print (none: it holds every proof, and a
    draft may be marked ready, since ready starts CI), with the issues its spec links."""
    if early := early_gaps(pull, loop):
        return early, None
    if why := outside(pull, loop):
        # land is the loop's merge: a PR no verifier saw merges its author's way
        return [why], None
    found, issues = gated("merge", pull, tracker, loop)
    found += tracking_gaps(pull, issues, loop)  # check merge reads it too (#3014)
    if found:
        return missing_holds(holds(pull, issues, loop)) + found, issues
    return late_gaps(pull, loop), issues


def early_gaps(pull: dict[str, Any], loop: str | None) -> list[str]:
    """The merge gaps read before any proof: a merge method the policy refuses, a PR from another repository. Shared by
    proof_gaps (land) and check merge, so the two agree on a head (#3014)."""
    try:
        merge_method(pull, loop)
    except Refused as exc:
        return [str(exc)]
    if pull["isCrossRepository"]:
        return [
            f"PR #{pull['number']} comes from another repository: land merges only branches of this one"
        ]
    return []


def late_gaps(pull: dict[str, Any], loop: str | None) -> list[str]:
    """The merge gaps read once every proof holds: the head's `head_proof` status, a squash that can be signed. Shared
    by proof_gaps (land) and check merge (#3014)."""
    where, local = f"PR #{pull['number']}", signed(loop)
    if (proof := head_proof(loop)) and not proved(pull["headRefOid"], proof["status"]):
        names = f", with the tier set in {', '.join(proof['env'])}" if proof["env"] else ""
        gone = (
            f"{where}: its head {pull['headRefOid']} has no green `{proof['status']}` status for its tree (.gatekeeper.yml"
            f" `head_proof`): run `approvals.py local-ci --record --head-proof` on a clean checkout of it{names}"
        )
        return [gone]
    if local and (why := unsignable(pull, *local)):
        return [why]
    return []


def mark_ready(pull: dict[str, Any], required: set[str]) -> tuple[int, bool] | None:
    """Mark a draft ready (a write: `land`'s own path only, never on a PR `landable` refused, since ready starts CI).
    None when its required checks (if any) need no wait; else the exit its start of CI means."""
    where = f"PR #{pull['number']}"
    # CI skips a draft, and a skipped check counts as green: a draft's checks say nothing about the ready PR
    port("forge").ready(pull["number"])
    print(f"{where} is ready now")
    if required:
        print(f"{where}: CI starts on ready, so its required checks are pending")
        return WAITING, True
    return None


class Verdict(NamedTuple):
    """What `landable` found. `exit`: None when the PR may land, else the exit it means for a named PR and whether a wait
    would clear it. `draft`: a draft that holds every proof, ready to mark (a write for `land`'s own path). `issues`: the
    issues its spec links, None while a proof is missing, so `land` flags a PR's risk only once its proofs hold."""

    exit: tuple[int, bool] | None
    draft: bool = False
    issues: list[dict[str, Any]] | None = None
    outcome: tuple[str, str] | None = (
        None  # `land --json`'s state and cause, where the exit is a wait or a refusal
    )


def readied(
    named: list[dict[str, Any]],
    required: set[str],
    tracker: str | None,
    loop: str | None,
) -> list[dict[str, Any]]:
    """The named PRs, each draft `landable` finds ready to mark flagged and marked ready (and read again) before the
    wait for the lock, so the holder's next batch includes it. A draft it refuses is returned with its verdict in
    `verdict`, which `candidates_of` reuses instead of asking again; a readied one with `readied`, and `waiting` for what its
    start of CI means for this pass."""
    drafts = [pull for pull in named if pull["isDraft"]]
    if not drafts:
        return named
    found: dict[int, dict[str, Any]] = {}
    for pull in drafts:
        verdict = landable(pull, tracker, loop, required, named=True)
        if not verdict.draft:
            found[pull["number"]] = {**pull, "verdict": verdict}
            continue
        for line in flag(pull, verdict.issues or [], loop):
            print(line)
        waiting = mark_ready(pull, required)
        found[pull["number"]] = {
            **pull_request(pull["number"]),
            "readied": True,
            "waiting": waiting,
        }
    return [found.get(pull["number"], pull) for pull in named]


def unreadied(
    named: list[dict[str, Any]], base: str, tracker: str | None, loop: str | None
) -> list[dict[str, Any]]:
    """The named PRs once the policy changed while the land waited for the lock: each draft readied() marked ready that
    `landable` under the new policy would not ready goes back to draft, with a line
    saying why, and is returned as a draft with that verdict, so the batch leaves it out; the rest as they were."""
    required = (required_checks(base) - OWN) | listed_checks(loop)
    found = []
    for pull in named:
        if not pull.get("readied"):
            found.append(pull)
            continue
        draft = {k: v for k, v in pull.items() if k not in ("readied", "waiting")} | {
            "isDraft": True
        }
        verdict = landable(draft, tracker, loop, required, named=True)
        if verdict.draft:
            # CI started on ready, so the wait follows the fetched policy's required checks, not the ones readied() saw
            if not required and not pull.get("waiting"):
                found.append(pull)
                continue
            lines = ci(f"PR #{pull['number']}", pull, required) if required else []
            for line in lines:
                print(line)  # the wait names the check that holds it, as landable does
            if required and not lines and not pull.get("waiting"):
                print(
                    f"PR #{pull['number']}: CI starts on ready, so its required checks are pending"
                )
            found.append({**pull, "waiting": (WAITING, True) if required else None})
            continue
        port("forge").ready(pull["number"], undo=True)
        print(
            f"PR #{pull['number']} is a draft again: it was readied under the policy the base had before this land's"
            " wait, and the base's policy now would not ready it"
        )
        found.append({**draft, "verdict": verdict})
    return found


def asks_owner(pull: dict[str, Any], lines: list[str], named: bool) -> None:
    """A named PR a land waits on the owner's go for: its `land` event is `needs-owner`, the lines said as the question."""
    if named:
        land_event(pull, "needs-owner", question="\n".join(lines) + "\n")


def naming(pull: dict[str, Any], line: str) -> str:
    """`line` naming its PR, since land judges every open PR into the base and another's gap must not read as the
    named one's (#3834); a line that already starts with the PR (`PR #7 ...`, `#7 waits ...`) is kept as it is."""
    where = f"PR #{pull['number']}"
    return (
        line
        if line.startswith((f"{where} ", f"{where}:", f"#{pull['number']} "))
        else f"{where}: {line}"
    )


def landable(
    pull: dict[str, Any],
    tracker: str | None,
    loop: str | None,
    required: set[str],
    named: bool = False,
) -> Verdict:
    """A check, which writes nothing to GitHub: whether the PR is a candidate for the batch (every merge proof, gated,
    no local-ci pass asked, since the verifier's record is the proof and no gate runs at land; no owner wait; the base's required
    checks green on its head; a signed squash possible where .gatekeeper.yml asks for one), or a draft that holds all that and is
    ready to mark, or why not, said once on stdout. The PR is judged as `flag` leaves it (a `risk:high` the gate added
    that `unflag` would take off no longer holds it); `land` writes the label and the ready mark itself. The `named` PR
    with a required check missing, red or pending, or a draft, that GitHub reports conflicting prints its CI lines and
    the fix (merge the base in) and ends the wait: no workflow runs on it, so the check never turns green."""
    where = f"PR #{pull['number']}"

    def say(line: str) -> None:
        print(naming(pull, line))

    lines, issues = proof_gaps(pull, tracker, loop)
    if lines:
        for line in lines:
            say(line)
        return Verdict((1, False), outcome=("refused", "proof"))
    pull = flagged_as(pull, issues, loop)
    # GitHub runs no workflow on a conflicting PR, so a required check it lacks or has red or pending from before it
    # conflicted never turns green, nor do a draft's once it is ready: before the draft is marked ready, since that
    # would start nothing
    if (
        named
        and required
        and pull.get("mergeable") == "CONFLICTING"
        and (
            pull["isDraft"]
            or required - {name for name, state in head_checks(pull, required)[0] if state in GREEN}
        )
    ):
        for line in ci(where, pull, required):
            say(line)
        base = pull["baseRefName"]
        say(f"{where} conflicts with {base}: merge `{forge()}/{base}` in")
        return Verdict((1, False), issues=issues, outcome=("refused", "conflict"))
    if pull["isDraft"]:
        if owner := owner_waits(pull, issues, loop):  # ready starts CI, so never before the go
            for line in owner:
                say(line)
            asks_owner(pull, owner, named)
            return Verdict((WAITING, False), issues=issues, outcome=("needs-owner", "go"))
        return Verdict(None, draft=True, issues=issues)
    if pull.get("waiting"):  # readied by this land: its CI has only just started
        return Verdict(pull["waiting"], issues=issues, outcome=("waiting", "checks"))
    if required and (lines := ci(where, pull, required)):
        covered = breakglass_cover(pull, loop, lines)
        if covered.said:  # the owner's own merge: land verifies it and leaves it
            return breakglass_held(pull, covered, issues, named, loop)
        lines = covered.lines
        for line in lines:
            say(line)
        red = {state for _, state in head_checks(pull, required)[0]} & RED
        wait = (1, False) if red or any(line.endswith(PAGED) for line in lines) else (WAITING, True)
        return Verdict(
            wait,
            issues=issues,
            outcome=("refused" if wait[0] == 1 else "waiting", "checks"),
        )
    # after CI, so the owner is never asked about a head CI could still reject
    rated = rating(pull, issues, loop)
    print(rated.line(pull, loop), file=sys.stderr)
    if owner := owner_waits(pull, issues, loop):
        for line in owner:
            say(line)
        asks_owner(pull, owner, named)
        return Verdict(
            (WAITING, False), issues=issues, outcome=("needs-owner", "go")
        )  # the owner is asked, not polled
    if rated.merge != "gates":
        for line in whose(pull, loop):
            say(line)
    return Verdict(None, issues=issues)


# the first line of the comment land leaves on a break-glass PR whose proof it verified, and of the one after the merge
VERIFIED_COMMENT, BREAKGLASS_LAND = "Break-glass verified", "Break-glass land"


def trailer(pull: dict[str, Any], check: str, proof_url: str) -> str:
    """The squash commit's trailer for a break-glass land."""
    return f"Break-glass: owner-approved, {check} red, proof {proof_url}"


def breakglass_held(
    pull: dict[str, Any],
    covered: Covered,
    issues: list[dict[str, Any]],
    named: bool,
    loop: str | None,
) -> Verdict:
    """What land does with a PR whose break-glass proof it verified (breakglass_cover): nothing is merged, since the
    owner merges it in the GitHub UI with the ruleset's bypass. Neither `loop:queued` nor a `land` success stays on it
    (a Mergify queue would merge it on that status: an error replaces it, and the label comes off first); one comment
    carries the verified lines, the proof comment's link and the trailer to paste into the squash message; and the
    owner is asked for the click (the `land` event `needs-owner`)."""
    where, head = f"PR #{pull['number']}", pull["headRefOid"]
    if QUEUED in names(pull):
        label(pull["number"], QUEUED, add=False)
        print(f"{where}: `{QUEUED}` removed: land never queues a break-glass PR")
    try:
        landed = [s for s in statuses(head) if s.get("context") == LAND]
    except (subprocess.CalledProcessError, OSError, ValueError):
        landed = []
    if landed and landed[0].get("state") != "error":
        # refused in a cloud session (#4204): said, and the break-glass comment below still names the owner's merge
        unwritten(
            head, LAND, "Not landed: the owner merges a break-glass PR in the GitHub UI", "error"
        )
    for line in covered.said:
        print(naming(pull, line))
    stand = standing(pull, loop)
    proof_url = (stand.proof or {}).get("url") or pull.get("url", "")
    heading = f"{VERIFIED_COMMENT}"
    if not any(
        machine(note["body"]).strip().splitlines()[:1] == [heading]
        and fields(note["body"]).get("head", "").lower() == head.lower()
        for note in notes(pull)
    ):
        comment(
            pull["number"],
            fold(
                heading,
                f"The proof for {head[:7]} holds, read from the runs. land does not merge it: the owner merges it"
                ' in the GitHub UI with "Merge without waiting for requirements".',
                "\n".join(
                    [
                        f"Head: {head}",
                        f"Proof: {proof_url}",
                        f"Record: {(next((n for n in notes(pull) if parsed(n['body'], BREAKGLASS)), {}) or {}).get('url', '')}",
                        *covered.said[1:],
                        f"Trailer: {trailer(pull, ', '.join(re.findall(r'`([^`]+)`', covered.said[0].split(';')[0])) or 'required', proof_url)}",
                    ]
                ),
            ),
        )
    ask = [
        f"{where}: the break-glass proof holds on {head}: the owner merges it in the GitHub UI (proof {proof_url})"
    ]
    asks_owner(pull, ask, named)
    return Verdict((WAITING, False), issues=issues, outcome=("needs-owner", "go"))


def breakglass_landed(pull: dict[str, Any]) -> None:
    """The `Break-glass land` comment after the owner's merge, from the first land that reads it merged: the head, the
    merge commit, the required checks that were red or missing with their run links, the record and proof links and
    that the owner merged it with the bypass. Nothing for a PR with no break-glass record on its head, or one already
    commented."""
    head = pull["headRefOid"]
    if any(
        machine(note["body"]).strip().splitlines()[:1] == [BREAKGLASS_LAND] for note in notes(pull)
    ):
        return
    records_on = [
        note
        for note in notes(pull)
        if (record := parsed(note["body"], BREAKGLASS))
        and record.get("head", "").lower() == head.lower()
    ]
    if not records_on:
        return
    merged = merged_pull(pull["number"]) or {}
    commit = merged.get("merge_commit_sha") or "unknown"
    red = {name: run for name, run in commit_checks(head).items() if run["conclusion"] in RED}
    required = required_checks(pull["baseRefName"]) - OWN
    lacking = sorted(required - set(commit_checks(head)))
    shown = [f"`{name}` red: {run_link(run['url'])}" for name, run in sorted(red.items())] + [
        f"`{name}` missing" for name in lacking
    ]
    proof = (proofs_on(pull, head) or [{}])[-1].get("url") or pull.get("url", "")
    comment(
        pull["number"],
        fold(
            BREAKGLASS_LAND,
            f"The owner merged {head[:7]} as {commit[:7]} with the ruleset's bypass; land did not merge it.",
            "\n".join(
                [
                    f"Head: {head}",
                    f"Merge: {commit}",
                    f"Checks: {'; '.join(shown) or 'none red or missing now'}",
                    f"Record: {records_on[-1].get('url') or ''}",
                    f"Proof: {proof}",
                    f"Trailer: {trailer(pull, ', '.join(sorted(red) + lacking) or 'required', proof)}",
                ]
            ),
        ),
    )


def candidates_of(
    named: list[dict[str, Any]],
    base: str,
    tracker: str | None,
    loop: str | None,
    required: set[str],
    only: bool,
) -> tuple[list[dict[str, Any]], dict[int, tuple[int, bool]], dict[int, Any]]:
    """Both merge queues' candidates, oldest PR first: every open PR into `base` that is no draft, and the named ones
    (`only`: those alone), each judged by `landable` (its risk flagged once its proofs hold); with the exit each other
    one means for a named PR, and each waiting one's linked issues (batch_wait's owner check)."""
    waits: dict[int, tuple[int, bool]] = {}
    issues: dict[int, Any] = {}  # each waiting PR's linked issues, for batch_wait's owner check
    candidates = []
    listed = {
        other["number"]
        for other in (
            [] if only else open_pulls()
        )  # `only`: no other PR is read, let alone touched
        if other["baseRefName"] == base and not other["isDraft"]
    } | {pull["number"] for pull in named}
    pulls = {pull["number"]: pull for pull in named}
    for number in sorted(listed):
        pull = pulls.get(number) or pull_request(number)
        verdict = pull.get("verdict") or landable(pull, tracker, loop, required, number in pulls)
        JUDGED[number] = pull
        # the board shows why a PR waits: flag its risk once its proofs hold, before it is refused for anything else
        if verdict.issues is not None and not pull.get("readied"):
            for line in flag(pull, verdict.issues, loop):
                print(line)
        if verdict.exit is None:
            candidates.append(pull)
        else:
            waits[number] = verdict.exit
            issues[number] = verdict.issues
            if verdict.outcome:
                mark(pull, *verdict.outcome)
    return candidates, waits, issues


def outcome(
    named: list[dict[str, Any]],
    exits: dict[int, tuple[int, bool]],
    worst: int,
    failed: set[int],
) -> tuple[int, bool]:
    """A land's exit, and whether a wait would change it: with PRs named the worst of theirs (`exits`, else 1), 1 over 3
    over 0; with none 1 when one `failed`, else 3 while a wait would clear one of `exits`, else 0."""
    for pull in named:
        if pull["number"] not in exits and pull["number"] not in OUTCOMES:
            mark(pull, "refused", "github")
            # every refusal says why; one that reached here without a line must not leave land exiting 1 in silence (#3014)
            print(
                f"PR #{pull['number']}: left out of this land, and no step said why: run `check merge {pull['number']}`"
                " for the gaps it finds"
            )
    if named:
        found = [exits.get(pull["number"], (1, False)) for pull in named]
        code = max((c for c, _ in found), key=lambda c: {1: 2, WAITING: 1}.get(c, 0), default=0)
        code = 1 if worst else code
        return code, code == WAITING and any(again for c, again in found if c == WAITING)
    if failed:
        return 1, False
    return (WAITING, True) if any(again for _, again in exits.values()) else (0, False)


def local_queue(
    named: list[dict[str, Any]],
    base: str,
    tracker: str | None,
    loop: str | None,
    required: set[str],
    only: bool = False,
    held: list[str] | None = None,
    worst: int = 0,
) -> tuple[int, bool]:
    """The local merge queue, under the lock (`held`, its commits): merge every candidate's head onto `base` locally,
    oldest PR first, leaving out a PR that conflicts or that `pre_land` refuses, move the lock to name the last PR to
    land (repointed), and merge each through GitHub in that order. No gate runs: the verifier's record on each head is
    the proof, beside the checks the base requires green on it (landable), so nothing reruns at land (#1872). With no
    queue run to test the merge, a candidate whose head has no pass record (head_recorded) is refused (R6)."""
    candidates, waits, issues = candidates_of(named, base, tracker, loop, required, only)
    recorded = [pull for pull in candidates if head_recorded(pull)]
    for pull in candidates:
        if pull not in recorded:
            mark(pull, "refused", "proof")
    candidates = recorded
    waited = ""
    if (
        candidates
        and not only
        and (seconds := settings(loop).get("land", {}).get("batch_wait_seconds", 0))
    ):
        pulls = {pull["number"]: pull for pull in named}
        waited = batch_wait(seconds, pulls, issues, candidates, waits, tracker, loop, required)
    failed: set[int] = set()
    # each PR to land, and the tree it lands
    landed: list[tuple[dict[str, Any], str]] = []
    if candidates and policy_ref(toplevel()) is not None:
        # no working tree here: the batch is computed in objects
        if settings(loop).get("pre_land"):
            raise Refused(
                f".gatekeeper.yml's `pre_land` runs in a checkout of {base}'s tip, and this clone has no working tree:"
                " land where the files are checked out"
            )
        tip = git("rev-parse", f"refs/remotes/{forge()}/{base}").strip()
        landed = merged_trees(candidates, base, tip, failed)
        # []: a lock the heartbeat lost, which repointed() refuses; None: no lock
        if landed and held is not None:
            repointed(base, held, landed[-1][0]["number"])
        if landed:
            merges(landed, base, tip, loop, failed, waited, held)
    elif candidates:
        with batch_tree(base) as work:
            tip = run_in(work, "rev-parse", "HEAD")
            candidates = [pull for pull in candidates if pre_landed(pull, base, work, loop, failed)]
            landed = merge_batch(candidates, base, work, failed)
            # []: a lock the heartbeat lost, which repointed() refuses; None: no lock
            if landed and held is not None:
                repointed(base, held, landed[-1][0]["number"])
            if landed:
                merges(landed, base, tip, loop, failed, waited, held)
    # each named PR's exit: its wait's, else 0 when it merged, else 1
    done = {pull["number"] for pull, *_ in landed} - failed
    return outcome(named, {number: (0, False) for number in done} | waits, worst, failed)


def tests_record_words(point: str, head: str | None = None) -> list[str] | None:
    """The words `gate-record <head> -- <words>` takes for the record of a run of a PR's tests: .gatekeeper.yml's
    `checks.affected` command narrowed against `point` (narrowed_gate under narrowed_to: the PR's merge base with its base
    branch, the base `affected-tests --record` selects against and keys its record by), its last word `(narrowed)`;
    None where no narrowed run exists (no `checks.affected`, or a `checks.steps` with two or more steps without
    `on_demand`: unnarrowed_steps). The one builder of that
    key for `land` (head_recorded) and the merge queue's floor (the project's batch selector), so neither drifts from
    the writer. `head` is the PR's head, so the cut (selected) classifies the PR's change, not the checkout's."""
    with narrowed_to(point, head):
        narrowed = narrowed_gate()
    return None if narrowed is None else shlex.split(narrowed[0])


def head_recorded(pull: dict[str, Any]) -> bool:
    """Whether origin holds the record of a run of the PR's tests on its head (gate_record): the local queue runs no
    test, so a merge with neither a queue run nor a record of each PR is refused (verbs.md, land),
    naming the missing record and the command that makes it; a named PR left out exits 1 (outcome). The record is the
    one `affected-tests --record` writes (tests_record_words), so a record of the gate alone, which may run no test,
    lands nothing. A project with no narrowed run (no `checks.affected`, unnarrowed_steps) has no such
    record, and its gate is the run that tests the PR, so there the gate's record (`local-ci --record`) is read, as
    before. A break-glass PR never gets here: landable holds it for the owner's own merge."""
    head = pull["headRefOid"]
    where = f"PR #{pull['number']}: not landed: no pass record on its head {head[:12]}"
    words, writer = [], "local-ci --record"
    if narrowing() is not None:
        if (point := merge_base_of(pull["baseRefName"], head)) is None:
            print(
                f"{where}: no merge base with {forge()}/{pull['baseRefName']}, so no `checks.affected` record is found"
            )
            return False
        if (narrowed := tests_record_words(point, head)) is not None:
            words, writer = narrowed, "affected-tests --record"
    said = io.StringIO()
    with contextlib.redirect_stdout(said):
        code = gate_record(head, words)
    if code == 0:
        return True
    print(
        f"{where} ({' '.join(said.getvalue().split())}); run `approvals.py {writer}` on that head, which records one,"
        " then land again"
    )
    return False


def check_never_comes(pull: dict[str, Any], required: set[str]) -> bool:
    """Whether a required check of the PR's head will not come on its own, so waiting for it is pointless: GitHub runs no
    workflow on a conflicting PR missing one (landable ends a named PR's wait the same way), and a required check whose
    only run is the draft's skip waits for good where the workflow lacks the `ready_for_review` type (ci()'s line)."""
    checks, _, drafts = head_checks(pull, required)
    conflicting = pull.get("mergeable") == "CONFLICTING"
    return bool(required & drafts) or (
        conflicting and bool(required - {name for name, _ in checks})
    )


def batch_wait(
    seconds: int,
    pulls: dict[int, dict[str, Any]],
    issues: dict[int, Any],
    candidates: list[dict[str, Any]],
    waits: dict[int, tuple[int, bool]],
    tracker: str | None,
    loop: str | None,
    required: set[str],
) -> str:
    """Under the lock, before the batch tree: wait up to `seconds` (.gatekeeper.yml's `batch_wait_seconds`) while another PR is
    held by nothing but its required checks still running (landable's (WAITING, True), no owner wait behind it, and no
    check that never comes: check_never_comes), so
    it lands in this batch instead of waiting for the next land. Each one that turns landable joins `candidates`
    (oldest first) and leaves `waits`; one that turns red, or asks the owner, is dropped from the wait. Returns the
    text for the Landed comment's `Batch:` line, empty when nothing was waited for."""
    near = {
        number
        for number, exit in waits.items()
        if exit == (WAITING, True)
        and not check_never_comes(pulls.get(number) or pull_request(number), required)
        and not owner_waits(pulls.get(number) or pull_request(number), issues[number] or [], loop)
    }
    if not near:
        return ""
    start = time.monotonic()
    deadline = start + seconds
    print(
        f"land waits up to {seconds} s for the required checks of "
        + ", ".join(f"#{n}" for n in sorted(near))
        + " before it lands the batch"
    )
    joined: list[int] = []
    while near and time.monotonic() < deadline:
        time.sleep(min(QUEUE_POLL, max(0.0, deadline - time.monotonic())))
        github.read_afresh()  # the next read is GitHub's, not this run's memory (#2016)
        for number in sorted(near):
            pull = pull_request(number)
            with contextlib.redirect_stdout(
                io.StringIO()
            ):  # why a PR still waits is no news every poll
                verdict = landable(pull, tracker, loop, required, number in pulls)
            if verdict.exit is None:
                candidates.append(pull)
                waits.pop(number)
                OUTCOMES.pop(
                    number, None
                )  # no longer waiting: what it becomes is written by the step that settles it
                joined.append(number)
                near.remove(number)
                print(f"PR #{number} turned landable and joins the batch")
            elif not (
                verdict.exit == (WAITING, True)
                and not check_never_comes(pull, required)
                and not owner_waits(pull, verdict.issues or [], loop)
            ):
                waits[number] = verdict.exit
                if verdict.outcome:
                    mark(pull, *verdict.outcome)  # the exit changed, so the line does too
                near.remove(number)
                print(f"PR #{number} no longer waits only on its checks: left out of the wait")
    candidates.sort(key=lambda pull: pull["number"])
    spent = round(time.monotonic() - start)
    who = ", ".join(f"#{n}" for n in joined) or "none"
    print(f"land waited {spent} s for the batch; joined: {who}")
    return f" (waited {spent} s, joined: {who})"


@contextlib.contextmanager
def batch_tree(base: str) -> Any:
    """A detached worktree of origin's `base` under the git common dir, removed after; its gate logs stay beside it.
    Under the common dir rather than the system's temp dir, so a tool that trusts the clone's path trusts it too."""
    root = (
        Path(git("rev-parse", "--path-format=absolute", "--git-common-dir").strip())
        / "approvals"
        / "landing"
    )
    root.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(dir=root))
    git("worktree", "add", "-q", "--detach", str(work), f"refs/remotes/{forge()}/{base}")
    try:
        yield work
    finally:
        subprocess.run(
            ["git", "worktree", "remove", "--force", str(work)], capture_output=True, check=False
        )
        shutil.rmtree(work, ignore_errors=True)
        subprocess.run(["git", "worktree", "prune"], capture_output=True, check=False)


def merge_batch(
    candidates: list[dict[str, Any]], base: str, work: Path, failed: set[int]
) -> list[tuple[dict[str, Any], str]]:
    """Merge the candidates onto the base in `work`, a PR that conflicts left out (merged_onto); no gate runs on the
    result. Each PR to land, with the tree it lands: the base with it and the PRs before it merged."""
    landed: list[tuple[dict[str, Any], str]] = []
    for pull in candidates:
        if merged_onto(pull, work, base, [other["number"] for other, _ in landed], failed):
            landed.append((pull, run_in(work, "rev-parse", "HEAD^{tree}")))
    return landed


def run_in(work: Path, *args: str) -> str:
    return git("-C", str(work), "-c", "commit.gpgsign=false", *args).strip()


def reset(work: Path, commit: str) -> None:
    """`work` at `commit` with nothing a check (`pre_land`) left behind but ignored files, such as caches, so the batch
    merges onto the commit's tree."""
    run_in(work, "reset", "-q", "--hard", commit)
    run_in(work, "clean", "-fdq")


CONFLICTS = "Conflicts in the landing batch"
PRE_LAND = "Refused by the pre-land check"


def merged_onto(
    pull: dict[str, Any], work: Path, base: str, before: list[int], failed: set[int]
) -> bool:
    """Merge the PR's head into `work` (`git merge --no-ff`); a conflict is aborted and said once per head on the PR,
    since it needs the base merged in. `before` names the PRs merged ahead of it."""
    where, head = f"PR #{pull['number']}", pull["headRefOid"]
    if not fetched(head):
        print(f"{where}: its head {head} is not on origin: push it, then land again")
        failed.add(pull["number"])
        mark(pull, "refused", "github")
        return False
    try:
        run_in(work, "merge", "-q", "--no-ff", "--no-edit", head)
        return True
    except subprocess.CalledProcessError:
        subprocess.run(
            ["git", "-C", str(work), "merge", "--abort"], capture_output=True, check=False
        )
    skip_conflict(pull, base, before, failed)
    return False


def skip_conflict(pull: dict[str, Any], base: str, before: list[int], failed: set[int]) -> None:
    """Leave out a PR whose head conflicts with the batch, saying so once per head on the PR."""
    where = f"PR #{pull['number']}"
    failed.add(pull["number"])
    mark(pull, "refused", "conflict")
    ahead = f" plus {', '.join(f'#{n}' for n in before)} merged before it" if before else ""
    print(f"{where} conflicts with {base}{ahead}: skipped")
    conflict_note(pull, base, ahead)


def conflict_note(pull: dict[str, Any], base: str, ahead: str = "") -> None:
    """Say on the PR, once per head, that it conflicts with `base` (`ahead`: and the PRs merged before it), so it needs
    the base merged in: both merge queues' comment."""
    head = pull["headRefOid"]
    if not any(
        note["body"].startswith(CONFLICTS) and f"Head: {head}" in note["body"]
        for note in notes(pull)
    ):
        comment(
            pull["number"],
            fold(
                CONFLICTS,
                f"It conflicts with {base}{ahead}: merge {forge()}/{base} in, rerun the gates, get a verdict on the"
                " merge (the lead role, step 8), then land again.",
                f"Head: {head}",
            ),
        )


def merged_trees(
    candidates: list[dict[str, Any]], base: str, tip: str, failed: set[int]
) -> list[tuple[dict[str, Any], str]]:
    """merge_batch for a clone with no working tree: each candidate's head merged onto `tip` (origin's `base`) in
    objects alone, `git merge-tree --write-tree` and `git commit-tree`, so no file is checked out."""
    commit, landed = tip, []
    for pull in candidates:
        head = pull["headRefOid"]
        if not fetched(head):
            print(
                f"PR #{pull['number']}: its head {head} is not on origin: push it, then land again"
            )
            failed.add(pull["number"])
            mark(pull, "refused", "github")
            continue
        made = subprocess.run(
            ["git", "merge-tree", "--write-tree", "--no-messages", commit, head],
            capture_output=True,
            text=True,
            check=False,
        )
        if made.returncode == 1:
            skip_conflict(pull, base, [p["number"] for p, _ in landed], failed)
            continue
        if made.returncode:
            raise Refused(
                f"git merge-tree {commit} {head}: {made.stderr.strip() or made.returncode}"
            )
        tree = made.stdout.split()[0]
        commit = git(
            "-c",
            "commit.gpgsign=false",
            "commit-tree",
            tree,
            "-p",
            commit,
            "-p",
            head,
            "-m",
            f"Merge {head}",
        ).strip()
        landed.append((pull, tree))
    return landed


class PreLand(NamedTuple):
    """One run of .gatekeeper.yml's `pre_land` on a PR: the command as written, the base's tip it ran at, its exit and its
    output (stdout and stderr together)."""

    command: str
    tip: str
    exit: int
    output: str

    def tail(self) -> str:
        """Its output's last LOG_TAIL lines, each indented on a line of its own, where a check says why."""
        return "".join(f"\n  {line}" for line in self.output.rstrip("\n").splitlines()[-LOG_TAIL:])


def pre_land_run(pull: dict[str, Any], work: Path, loop: str | None) -> PreLand | None:
    """Run .gatekeeper.yml's `pre_land` on the PR in `work`, a checkout of the base's tip, with LAND_HEAD (the PR's head) and
    LAND_BASE (that tip) set, so the base's tree holds the check that judges a PR, never the PR's own. None when .gatekeeper.yml
    sets none, or the head isn't on origin (the check couldn't read it: the caller says so). The one run `land`
    (pre_landed) and `check merge` (pre_land_holds) share, so they can't disagree on what it passes."""
    if not (written := settings(loop).get("pre_land")):
        return None
    command, words, sets = command_line(written, "pre_land")
    head, tip = pull["headRefOid"], run_in(work, "rev-parse", "HEAD")
    # so the check can read the head
    if not fetched(head):
        return None
    try:
        code, output = run_heavy(
            words,
            cwd=work,
            env=os.environ | sets | {"LAND_HEAD": head, "LAND_BASE": tip},
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            errors="replace",
        )
    except OSError as exc:
        raise Refused(f".gatekeeper.yml's `pre_land` {command!r} can't run: {exc}") from None
    return PreLand(command, tip, code, output or "")


def host_takes_pre_land(loop: str | None) -> None:
    """Refuse, before `land` starts any step, a .gatekeeper.yml `pre_land` this host's policy file forbids (host_forbids, the
    check run_heavy makes at each step): the same rule, said up front as a land run in the wrong place, never as a step's
    refusal midway or a machine fault (`machine_exit`)."""
    if not (written := settings(loop).get("pre_land")):
        return
    command, words, _ = command_line(written, "pre_land")
    if rule := host_forbids(words):
        raise Refused(
            f"land runs .gatekeeper.yml's `pre_land` {command!r}, which is on this host's {HOST_COMMANDS} ({rule!r}), so this"
            " host can't land: run land from a cloud session or a host that can take it"
        )


def pre_landed(
    pull: dict[str, Any], base: str, work: Path, loop: str | None, failed: set[int]
) -> bool:
    """Whether .gatekeeper.yml's `pre_land` passes the PR (pre_land_run), True without one. Non-zero leaves the PR out of this
    batch with its output's end printed on every land and said once per head on the PR; it isn't red, so it stays
    ready."""
    ran = pre_land_run(pull, work, loop)
    if ran is None:
        return True  # a head not on origin is merged_onto's to report
    reset(work, ran.tip)  # the batch merges onto the base as it is, whatever the check left
    if not ran.exit:
        return True
    where, head = f"PR #{pull['number']}", pull["headRefOid"]
    failed.add(pull["number"])
    mark(pull, "refused", "checks")
    # its output's end on every land, not only in the comment, which is once per head: a land again on the same head
    # would otherwise say only the exit code
    print(
        f"{where}: `{ran.command}` refused it against {base} at {ran.tip}, exiting {ran.exit}: left out of this batch"
        + ran.tail()
    )
    if not any(
        note["body"].startswith(PRE_LAND) and f"Head: {head}" in note["body"]
        for note in notes(pull)
    ):
        comment(
            pull["number"],
            fold(
                PRE_LAND,
                f"`{ran.command}` refused it against {base} at {ran.tip}, exiting {ran.exit}: fix what it says, then"
                " land again.",
                f"Head: {head}\n\n````\n"
                # its end, where a check says why, within GitHub's 65536 characters a comment holds
                + ran.output.rstrip("\n")[-60000:]
                + "\n````",
            ),
        )
    return False


def pre_land_holds(pull: dict[str, Any], loop: str | None, rest_holds: bool) -> list[str]:
    """`check merge`'s lines for .gatekeeper.yml's `pre_land`, so it never calls clear a PR `land` would leave out: none
    without one. While something else holds the merge (`rest_holds`), one line that it has not run yet, since land runs
    it only on a candidate; else it runs as land runs it (pre_land_run), in a temporary worktree of the base's tip, and
    a refusal is one line with its output's end. From a clone with no working tree, where land refuses a `pre_land`,
    one line saying so. Each line is a wait, not a failure: land leaves the PR out but keeps it ready (#2063)."""
    if not (written := settings(loop).get("pre_land")):
        return []
    where, base = f"PR #{pull['number']}", pull["baseRefName"]
    command = command_line(written, "pre_land")[0]
    if rest_holds:
        return [
            f"{where}: pre_land not run: `{command}`; land will still run it once nothing else holds the merge, and may refuse the PR then"
        ]
    if policy_ref(toplevel()) is not None:
        return [
            (
                f"{where}: pre_land not run: `{command}` runs in a checkout of {base}'s tip, and this clone has no"
                " working tree, so land refuses it here too: check merge where the files are checked out"
            )
        ]
    if not fetched(pull["headRefOid"]):
        return [
            f"{where}: pre_land not run: its head {pull['headRefOid']} is not on origin: push it"
        ]
    with batch_tree(base) as work:
        ran = pre_land_run(pull, work, loop)
    if ran is None or not ran.exit:
        return []
    return [
        f"{where}: `{ran.command}` refuses it against {base} at {ran.tip}, exiting {ran.exit}: land leaves it out"
        + ran.tail()
    ]


def evicted(
    pull: dict[str, Any], title: str, said: str, why: str, tail: list[str], what: str
) -> None:
    """Take a PR red twice out of either merge queue: back to draft, so the next land leaves it out until `land <pr>`
    marks it ready again, and a comment headed `title` saying `why` it failed, holding `tail`, the last LOG_TAIL lines
    of the log `what` names."""
    where, head, number = f"PR #{pull['number']}", pull["headRefOid"], pull["number"]
    print(f"{where} {said}: evicted")
    mark(pull, "refused", "evicted")  # before the writes, which may fail
    port("forge").ready(number, undo=True)
    posted = comment(
        number,
        fold(title, f"{why}: fix it, then `land {number}` marks it ready again.", f"Head: {head}")
        + "\n"
        + folded(what, tail),
    )
    land_event(pull, "failed", url=posted if isinstance(posted, str) else "")
    mark(pull, "refused", "evicted", posted if isinstance(posted, str) else "")


def folded(what: str, lines: list[str]) -> str:
    """A comment's closing block of log `lines`, folded under `what`."""
    return (
        f"<details><summary>{what}</summary>\n\n````\n" + "\n".join(lines) + "\n````\n</details>\n"
    )


# how long an entry may wait for checks with no check suite on its commit: GitHub lost the merge_group event (#404)
STUCK = 10 * 60
# RemovedFromMergeQueueEvent.reason, a String in GitHub's schema: these values are read off real removals, beside
# `checks_timed_out` and `manual`, which count for nothing
FAILED_CHECKS, MERGE_CONFLICT, QUEUE_MERGED = "failed_checks", "merge_conflict", "merged"
QUEUE_RED = "Red in the merge queue"
QUEUE_EVICTED = "Evicted from the merge queue"
LANDED = "Landed"
# the local merge queue's `Landed` comment's `Gate:` line: no gate runs at land, the verifier's record is the proof
NO_GATE = "none at land, on the verifier's record of the head"
# the label land puts on each PR it enqueues, and takes off once the PR's `Landed` comment is posted (queue_landed)
QUEUED = "loop:queued"


def github_queue(
    named: list[dict[str, Any]],
    base: str,
    tracker: str | None,
    loop: str | None,
    required: set[str],
    method: str,
    only: bool = False,
    worst: int = 0,
) -> tuple[int, bool]:
    """The GitHub merge queue, which `base`'s rules require (merging with `method`): no landing lock, local batch or
    local gate, since GitHub's queue orders the entries, gates each group with its `merge_group` CI run and isolates a
    red one. Every candidate (candidates_of), oldest PR first, goes in pinned to its head (queue_step). A PR in
    the queue is done (exit 0), and land exits, `--wait` or not (#1287): it never loops on the queue, and a later
    `land <pr>` reads a removal. Exit 3
    stays for a PR GitHub is still working out a conflict of, or a base still running its checks, which a later `land`
    reads again."""
    if signed(loop):
        raise Refused(
            f"{base}'s rules require GitHub's merge queue, which merges with GitHub's signature, but .gatekeeper.yml's"
            " `land.signed_squash_to` asks for this checkout's: unset it, or drop the queue from the ruleset"
        )
    git("fetch", "-q", forge(), f"+refs/heads/{base}:refs/remotes/{forge()}/{base}")
    judge_with_base(base)
    # GitHub's queue batches the PRs itself, so no batch_wait
    candidates, exits, _ = candidates_of(named, base, tracker, loop, required, only)
    numbers, failed = {pull["number"] for pull in named}, set()
    for pull in candidates:
        queued = bool(
            pull.get("mergeQueueEntry")
        )  # in the queue before this round: a `--wait` waits it out (#4335)
        try:
            code, holds = queue_step(pull, base, method, loop, required)
        except Refused:
            mark_base_red(
                named, base
            )  # a red base holds every PR this land judges, whoever raised it
            raise
        if code == 1:
            failed.add(pull["number"])
        if waiting and queued and holds and not code and pull["number"] in numbers:
            # a PR already in the queue: `--wait` waits until it merges or leaves (queue_moved), as for Mergify, so a
            # caller never reads the 0 of a PR still queued as merged
            watched["queued"][pull["number"]] = GITHUB
            exits[pull["number"]] = (WAITING, True)
        elif pull["number"] in numbers or code != WAITING:
            # a PR the queue holds is done (exit 0), `--wait` or not: land never loops on the queue (#1287); what
            # candidates_of waits on (a check, an owner's go) keeps its own wait
            exits[pull["number"]] = (code, False)
    if not named:
        queue_trail(base)
    return outcome(named, exits, worst, failed)


def queue_trail(base: str) -> None:
    """A bare land's `Landed` comments (queue_landed) on the merged PRs into `base` that still carry QUEUED, since no
    `land <pr>` may ever read them merged. A PR whose trail fails keeps the label, says why and is tried again on the
    next land; it never fails this one, whose candidates are already in."""
    try:
        listed: list[int] = port("forge").merged_labelled(base, QUEUED)
    except subprocess.CalledProcessError as exc:
        print(f"land could not list the PRs merged into {base}: {stderr_of(exc)}")
        return
    for number in listed:
        try:
            trailed = pull_request(number)
            if trailed.get("state") == "MERGED":
                merged_heads.append(trailed["headRefOid"])
                mark(trailed, "merged")
            mark(trailed, "merged", url=queue_landed(trailed))
        except (Refused, subprocess.CalledProcessError) as exc:
            print(f"PR #{number}: land could not write its `{LANDED}` comment: {stderr_of(exc)}")


# `land.queue: mergify`: the label Mergify's `dequeued_label` puts on a PR it took out of its queue, and what the
# `Landed` comment's `Gate:` line names for a PR it merged
MERGIFY, DEQUEUED, MERGIFY_GATE = "mergify", "loop:dequeued", "Mergify merge queue"
MERGIFY_QUEUED = "Queued for Mergify at {}"


def mergify(loop: str | None) -> bool:
    """Whether the policy names Mergify as the base's merge queue (`land.queue: mergify`); refused with
    `land.signed_squash_to`, since Mergify merges through GitHub, which signs with its own key."""
    land = settings(loop).get("land") or {}
    if land.get("queue") != MERGIFY:
        return False
    if "signed_squash_to" in land:
        raise Refused(
            f"{source(loop)}'s `land.queue: mergify` has Mergify merge each PR through GitHub, which signs with its"
            " own key, but `land.signed_squash_to` asks for this checkout's: set one of them"
        )
    return True


GITHUB = "github"


def held_by(loop: str | None, rules: set[str]) -> str:
    """Which queue merges the base's PRs: GITHUB where its rules carry a `merge_queue` rule (they win over the policy),
    else MERGIFY where the policy names it (mergify), else `land`, which merges each PR itself. A policy naming
    GitHub's queue (`land.queue: github`) on a base whose rules carry none is refused, since `land` would then merge
    directly while the policy says a queue does."""
    if getattr(rules, "queue", None):
        return GITHUB
    if mergify(loop):
        return MERGIFY
    if (settings(loop).get("land") or {}).get("queue") == GITHUB:
        raise Refused(
            f"{source(loop)}'s `land.queue: github` names GitHub's merge queue, but the base's rules require none, so"
            " land would merge each PR itself: add a `merge_queue` rule to the base's ruleset, or drop the setting"
        )
    return "land"


def mergify_queue(
    named: list[dict[str, Any]],
    base: str,
    tracker: str | None,
    loop: str | None,
    required: set[str],
    only: bool = False,
    worst: int = 0,
) -> tuple[int, bool]:
    """The Mergify merge queue the policy names (`land.queue: mergify`), on a base whose rules require no GitHub merge
    queue: as github_queue, no landing lock, local batch or local gate, since Mergify batches the queued PRs, tests
    each batch as a draft PR on top of `base` in CI and squash-merges on green. Every candidate (candidates_of), oldest
    PR first, is handed over with the `land` status on its head and QUEUED (mergify_step), which `.mergify.yml`'s
    queue conditions read, and land exits; `--wait` waits on a named one until Mergify merges it (exit 0) or dequeues it
    (DEQUEUED: the round then evicts it), reading only its state and labels each QUEUE_WATCH (#2101). A bare land
    writes the `Landed` trail of the PRs Mergify merged (queue_trail). Every call of a round is REST."""
    git("fetch", "-q", forge(), f"+refs/heads/{base}:refs/remotes/{forge()}/{base}")
    judge_with_base(base)
    candidates, exits, _ = candidates_of(named, base, tracker, loop, required, only)
    failed = set()
    numbers = {pull["number"] for pull in named}
    for pull in candidates:
        code = mergify_step(pull, loop)
        if code == 1:
            failed.add(pull["number"])
        if waiting and not code and pull["number"] in numbers:
            # land --wait waits on until Mergify merges it or dequeues it (#2101), reading only its state and labels
            watched["queued"][pull["number"]] = MERGIFY
            exits[pull["number"]] = (WAITING, True)
        else:
            exits[pull["number"]] = (code, False)
    if not named:
        queue_trail(base)
    return outcome(named, exits, worst, failed)


def queued_here(pull: dict[str, Any]) -> bool:
    """Whether land's current hand-over to Mergify is at the PR's head (mergify_step): the newest `land` status there is
    a success, written after land's newest eviction at that head (evicted_at). An eviction whose `error` status was
    refused (a cloud session, unwritten) leaves the older success newest, and Mergify labels DEQUEUED after every
    draft of a PR it held, land's own eviction too: read as a hand-over, that success would evict the re-land again."""
    head = pull["headRefOid"]
    found = next((each for each in statuses(head) if each.get("context") == LAND), None)
    if not found or found.get("state") != "success":
        return False
    evicted = evicted_at(pull, head)
    # ISO 8601 in UTC, so it orders as text; a status with no time is read as the hand-over, as before
    return evicted is None or not found.get("created_at") or found["created_at"] > evicted


def evicted_at(pull: dict[str, Any], head: str) -> str | None:
    """When land last evicted the PR from Mergify's queue at `head`: its newest QUEUE_EVICTED comment naming that head,
    which is written even where the `land` `error` status is refused. A `Timed out twice` stop (#2308) leaves the head
    out of the queue as an eviction does, so a hand-over after it asks Mergify to queue the head again."""
    times = [
        note.get("createdAt") or ""
        for note in notes(pull)
        if machine(note["body"]).strip().splitlines()[:1] in ([QUEUE_EVICTED], [TIMED_OUT_TWICE])
        and fields(note["body"]).get("head", "").lower() == head.lower()
    ]
    return max(times) if times else None


def hand_over(number: int) -> None:
    """The end of `approve merge` and `record verdict` under `land.queue: mergify`: when `check merge` passes on the PR's
    head, land it (`land --only`, so the hand-over is mergify_step's, and a PR already queued at its head is left
    alone); when something is still missing, print what it is (checked) and queue nothing. A draft, a closed PR and a
    base with another queue are left to `land`, as before. The record is already written, so a refusal here changes
    no exit code."""
    pull = pull_request(number)
    if pull["state"] != "OPEN" or pull["isDraft"]:
        return
    with policy_from(pull["baseRefName"]):
        if not mergify(project()[1]):
            return
        if checked("merge", pull):
            print(f"PR #{number} is not queued: what is missing is above")
            return
        if landing([number], only=True)[0]:
            print(f"PR #{number} is not queued: what holds it is above")


def stalled() -> int:
    """`check stalled`: each open PR, into any base, that `landable` finds a candidate (its go on its head, every proof,
    a satisfied verdict) and that its base's queue does not hold: under `land.queue: mergify` not queued at its head
    (QUEUED and a `land` success there newer than land's last eviction at it, queued_here); where the base's rules
    require GitHub's merge queue, not in it; on a base `land` merges itself, still open, so not landed. A `land` that was stopped, died or never ran left it.
    Also each one `land` refuses whose newest pass on its head is satisfied (or at the cap) but that lacks the go or
    the gate record it needs and has waited past `loop.stalled_after_hours` with no go, record or new head
    (idle_stall), its line naming what is missing: a hand-back that lived only in a session's prose left it.
    One line each, and exit 1 when any is listed, so a sweep can land it (`land <n> --only`) or flag it; judged as
    `land` judges (by the base's policy, read from `origin/<base>`, and only where the gatekeeper code running here is
    the base's: judge_with_base without its policy-file check, since a checkout's own edit of those files is never
    read), and written nowhere. A PR that can't be judged from this checkout (its base's code differs from what runs
    here, as a PR stacked on another's branch has, or GitHub refused a read) gets one `not judged` line and is skipped; the rest are still judged, a last line counts
    the skipped (`<n> of <m> open PRs not judged here`), and a skip alone changes no exit."""
    bases: dict[str, tuple[str | None, str | None, set[str], str] | str] = {}
    lines, found, skipped, seen = [], False, 0, 0
    for listed in sorted(open_pulls(), key=lambda each: each["number"]):
        if listed["isDraft"]:
            continue
        number, base = listed["number"], listed["baseRefName"]
        try:
            if base not in bases:
                bases[base] = stalled_base(base)
            if isinstance(known := bases[base], str):
                raise Refused(known)
            tracker, loop, required, queue = known
            with policy_from(base):
                # its policy is origin/<base>'s (project()) and it writes nothing: a lead's worktree that edits or lags
                # the policy files still judges, and only the code running here must be the base's
                judge_with_base(base, rules=False)
                pull = pull_request(number)
                with contextlib.redirect_stdout(io.StringIO()):
                    judged = landable(pull, tracker, loop, required)
        except (Refused, subprocess.CalledProcessError) as exc:
            if base in bases and not isinstance(bases[base], str) and isinstance(exc, Drifted):
                bases[base] = str(
                    exc
                )  # the base's code differs for every PR into it: said once per PR, not fetched again
            why = str(exc) if isinstance(exc, Refused) else stderr_of(exc)
            lines.append(f"PR #{number} into {base} is not judged here: {why}")
            skipped += 1
            continue
        seen += 1
        head = pull["headRefOid"]
        if pull["state"] != "OPEN":
            continue
        if judged.exit is not None:
            with policy_from(base), contextlib.redirect_stdout(io.StringIO()):
                idle = idle_stall(pull, loop)
            if idle:
                found = True
                lines.append(idle)
            continue
        if queue == MERGIFY:
            if QUEUED in names(pull) and queued_here(pull):
                continue
            left = "is not queued"
        elif queue == GITHUB:
            if pull.get("mergeQueueEntry") or pull.get("isInMergeQueue"):
                continue
            left = "is not in the merge queue"
        else:
            left = "is not landed"
        found = True
        lines.append(f"PR #{number} has its go and a satisfied verdict at {head} and {left}")
    if skipped:  # so a reader tells a listing that judged nothing from one that found nothing
        lines.append(f"{skipped} of {skipped + seen} open PRs not judged here")
    for line in lines:
        print(line)
    return 1 if found else 0


# `check stalled`'s default for `loop.stalled_after_hours`: how long a PR may hold a satisfied verdict on its head with
# no go, no gate record and no new head before it is listed as waiting on what it lacks
STALLED_HOURS = 4


def idle_stall(pull: dict[str, Any], loop: str | None) -> str | None:
    """`check stalled`'s line for a PR `landable` refuses that waits only on a person or a record: its newest verifier
    pass on the head (passes) is satisfied with no blocker or major (held), or is at the cap or past it (cap), and it
    still lacks the go its rating asks (owner_waits) or the gate record `loop.head_proof` asks on the head (proved), while its
    head was pushed, and its newest verdict there posted, more than `loop.stalled_after_hours` (default STALLED_HOURS)
    ago (head_pushed, the review's `submittedAt`), so no go, record, push or verdict came in that time. None for any other PR: one refused for something else is not stalled on a hand-back."""
    head = pull["headRefOid"]
    found = passes(pull)
    if isinstance(found, str):
        return None
    on_head = [(number, lines) for commit, number, lines in found if commit == head.lower()]
    if not on_head:
        return None
    last = max(number for number, _ in on_head)
    satisfied = all(held(lines) for number, lines in on_head if number == last)
    if not satisfied and last < cap(loop):
        return None
    missing = ["go"] if owner_waits(pull, rated_issues(pull), loop) else []
    if (proof := head_proof(loop)) and not proved(head, proof["status"]):
        missing.append("record")  # the head's gate record `land` reads (proof_gaps), not a batch's
    if not missing:
        return None
    # the later of the head's push and the newest verdict on it: a pass just posted on an old head has had no time yet
    # for its hand-back (a submitted review always has its time; one without, still pending, is no verdict)
    moves = [head_pushed(pull) or ""] + [
        review["submittedAt"]
        for review in pull["reviews"]["nodes"]
        if review.get("submittedAt")
        and PASS.match(review.get("body") or "")
        and ((review.get("commit") or {}).get("oid") or "").lower() == head.lower()
    ]
    if not moves[0]:
        return None
    since = max(datetime.fromisoformat(at.replace("Z", "+00:00")) for at in moves)
    waited = datetime.now(timezone.utc) - since
    hours = waited.total_seconds() / 3600
    if hours <= settings(loop).get("stalled_after_hours", STALLED_HOURS):
        return None
    verdict = "a satisfied verdict" if satisfied else f"its pass {last} verdict, at the cap,"
    return (
        f"PR #{pull['number']} has {verdict} at {head} and no go, gate record or new head for {hours:.0f}h:"
        f" missing: {', '.join(missing)}"
    )


def stalled_base(base: str) -> tuple[str | None, str | None, set[str], str] | str:
    """What `check stalled` judges every PR into `base` by, read once: its tracker and policy, its required checks
    (OWN aside) and which queue holds a candidate (MERGIFY, `github` where its rules require GitHub's merge queue, else
    `land`, which merges it itself); or, when the base can't be fetched or its policy is refused, why, which each PR
    into it is skipped with."""
    try:
        git("fetch", "-q", forge(), f"+refs/heads/{base}:refs/remotes/{forge()}/{base}")
        with policy_from(base):
            tracker, loop = project()
            rules = required_checks(base)
            queue = held_by(loop, rules)
    except subprocess.CalledProcessError as exc:
        return f"could not fetch or read {base}: {stderr_of(exc)}"
    except Refused as exc:
        return str(exc)
    return tracker, loop, rules - OWN, queue


# the label `land` puts on a PR whose test selection is the whole suite, before QUEUED: `.mergify.yml`'s `solo` queue
# rule (batch_size 1) takes a PR with it, and the `default` rule one without it, so a slow run never holds or fails a
# batch of quick PRs while the queue keeps one ordering (#2553)
SOLO = "loop:solo"


def whole_suite(pull: dict[str, Any]) -> str | None:
    """Why the project's own selection makes this PR's test run the whole suite, None when it is an affected-tests
    run: a .gatekeeper.yml with no `checks.affected` selector, or a changed build input under its
    `select.build_inputs_in_queue: full`. Only the project's settings decide, never a path or name the pack knows."""
    if narrowing() is None:
        return f"{POLICY} names no `checks.affected` selector"
    select = None
    with contextlib.suppress(Refused):
        select = settings(project()[1]).get("select")
    if select and "build_inputs" in select and select.get("build_inputs_in_queue") == "full":
        head = pull["headRefOid"]
        point = merge_base_of(pull["baseRefName"], head)
        cut = selected(point, head) if point else None
        if cut and cut[0]:
            return f"build input {cut[0][0]} under `select.build_inputs_in_queue: full`"
    return None


# a GitHub 5xx on a hand-over call is a blip (#1226, #2405): tried again after each of these waits (seconds), then the
# step fails and `land` exits 1
HAND_OVER_BACKOFF = (2, 10, 30)
SERVER_ERROR = re.compile(r"HTTP 5\d\d")


def handing_over(call: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    """`call(*args, **kwargs)`, tried again after each HAND_OVER_BACKOFF wait while GitHub answers it with a 5xx; any
    other failure, and the last 5xx, raises as before, so a hand-over that GitHub never takes is never reported queued."""
    for pause in HAND_OVER_BACKOFF:
        try:
            return call(*args, **kwargs)
        except subprocess.CalledProcessError as exc:
            if not SERVER_ERROR.search(exc.stderr or ""):
                raise
            print(f"hand-over: {stderr_of(exc)}: trying again in {pause} s", flush=True)
            time.sleep(pause)
    return call(*args, **kwargs)


def mergify_step(pull: dict[str, Any], loop: str | None) -> int:
    """One candidate for Mergify, and its exit: dequeued by Mergify at the head land queued (DEQUEUED, Mergify's
    `dequeued_label`, after its own retry of a red batch, or on a conflict), evicted (exit 1), unless its queue check
    run says the dequeue was a timeout (mergify_timeout): that one is no test's failure, so the label comes off and
    REQUEUE takes it back, evicting no one (exit 0), and a `Timed out in the merge queue` record names the head and
    `timeouts.run`; at the head's second timeout under that `timeouts.run` land instead stops (exit 3, a wait on a
    person): `land` `error` on the head, both labels off, a `Timed out twice in the merge queue` record (`Head:`,
    `Run:`) and one line naming `timeouts.run`, held out by the next lands until a new head, a ready-again (which
    starts the count anew) or a changed `timeouts.run` (#2308); already queued at its head
    (QUEUED and a `land` success there since land's last eviction at it, queued_here), left alone (exit 0); else
    queued: the `land` success on its head, which binds the hand-over to that one head, so a push leaves
    `.mergify.yml`'s conditions unmet, and QUEUED (exit 0). Either way, at a head land evicted before, REQUEUE once
    per hand-over (requeue), so a command GitHub refused is posted by the next land. A DEQUEUED label on a head land
    does not hold queued (a push since, or land's own eviction, which Mergify labels too) is stale, and comes off."""
    where, head, number = f"PR #{pull['number']}", pull["headRefOid"], pull["number"]
    labels = {each["name"] for each in pull["labels"]["nodes"]}
    try:
        budget = timeouts(loop)["run"]
        if timed_out_twice(pull, budget):
            # two timeouts at this head under this budget: held out of the queue until the budget moves (#2308)
            for name in (QUEUED, DEQUEUED):
                if name in labels:
                    label(number, name, add=False)
            print(timeout_stop_line(where, head, budget))
            mark(pull, "needs-owner", "queue-timeout")
            return WAITING
        ours = queued_here(pull)
        if DEQUEUED in labels:
            found = mergify_timeout(head) if ours else None
            first = timeout_notes(pull, head, TIMED_OUT_ONCE, budget)
            if found and found[1] and found[1] < timeout_recorded_at(pull, head):
                # the check run's timeout text is older than the head's newest timeout record, under whatever budget
                # and before whatever ready: this dequeue is another's
                found = None
            if found:
                timeout = found[0]
                if first:
                    # the second timeout at this head: stop requeueing, one line, a wait on a person (#2308)
                    unwritten(head, LAND, "Timed out twice in the Mergify merge queue", "error")
                    comment(
                        number,
                        fold(
                            TIMED_OUT_TWICE,
                            timeout_stop_line(where, head, budget),
                            f"Head: {head}\nRun: {said_span(budget)}",
                        ),
                    )
                    for name in (QUEUED, DEQUEUED):
                        if name in labels:
                            label(number, name, add=False)
                    print(timeout_stop_line(where, head, budget))
                    mark(pull, "needs-owner", "queue-timeout")
                    return WAITING
                # a timeout is no test's failure (#2228): queue it again later, evict no one
                # the command first: refused, the label stays for the next land to try again
                comment(number, REQUEUE + "\n")
                # the label off, then the record: a refused step leaves no record, so the next land reads the same
                # first timeout, not a second
                label(number, DEQUEUED, add=False)
                comment(
                    number,
                    fold(
                        TIMED_OUT_ONCE,
                        f"{timeout}: queued again.",
                        f"Head: {head}\nRun: {said_span(budget)}",
                    ),
                )
                print(
                    f"{where}: Mergify dequeued it at {head} on a timeout ({timeout}): queued again, not evicted"
                )
                mark(pull, "queued")
                return 0
            if ours and unreachable_dequeue(pull):
                comment(number, REQUEUE + "\n")
                label(number, DEQUEUED, add=False)
                comment(
                    number,
                    fold(
                        UNREACHABLE_RED,
                        "Dequeued on a red no path the PR changes can reach, or on tests with open `Flaky:` issues: queued again, not counted.",
                        f"Head: {head}",
                    ),
                )
                print(
                    f"{where}: Mergify dequeued it at {head}, but "
                    + (
                        "no path it changes can reach a test"
                        if unreachable(pull)
                        else "every test that failed has an open `Flaky:` issue"
                    )
                    + ": queued again, not evicted"
                )
                mark(pull, "queued")
                return 0
            stale = stale_dequeue(pull) if ours else ""
            if stale == "manual":
                # a person's dequeue is no failure and no one's to undo (#2638): left out until a go follows it
                print(f"{where}: dequeued by hand at {head}: left out of the queue, not evicted")
                mark(pull, "needs-owner", "go")
                return 0
            if stale:
                # an older dequeue at this head is no new failure (#2638): queue it again, evict no one
                comment(number, REQUEUE + "\n")
                label(number, DEQUEUED, add=False)
                print(
                    f"{where}: Mergify's dequeue at {head} is older than land's hand-over: queued again, not evicted"
                )
                mark(pull, "queued")
                return 0
            if ours:
                mergify_evict(pull, labels)
                return 1
            label(number, DEQUEUED, add=False)
        queued = QUEUED in labels and ours
        if not queued:
            # the solo label first: the queue rule that matches QUEUED must already see which rule is the PR's
            alone = whole_suite(pull)
            if alone and SOLO not in labels:
                label(number, SOLO, add=True)
            elif not alone and SOLO in labels:
                label(number, SOLO, add=False)
            if alone:
                print(
                    f"{where}: its selection is the whole suite ({alone}): queued in a batch of its own"
                )
            refused = handing_over(unwritten, head, LAND, MERGIFY_QUEUED.format(head))
            if QUEUED not in labels:
                handing_over(label, number, QUEUED, add=True)
            if refused is not None:
                handing_over(handed_by_record, pull)
    except subprocess.CalledProcessError as exc:
        print(
            f"{where}: GitHub refused its hand-over to Mergify at {head}: {stderr_of(exc)}; not queued, exit 1"
        )
        mark(pull, "refused", "github")
        return 1
    try:
        handing_over(requeue, pull)
    except subprocess.CalledProcessError as exc:
        print(
            f"{where} is handed over to Mergify at {head}, but GitHub refused the `{REQUEUE}` command it needs"
            f" after its eviction there, which the next `land {number}` posts: {stderr_of(exc)}"
        )
        mark(pull, "refused", "github")
        return 1
    mark(pull, "queued")
    print(
        f"{where} is queued for Mergify at {head}"
        if queued
        else f"{where} queued for Mergify at {head}"
    )
    return 0


# the first line of the hand-over record a cloud land comments when the `land` status is refused (#1816); the
# workflow `.github/workflows/land-status.yml` reads it and posts the `land` status on its `Head:`
HANDED = "Queued for Mergify"


def handed_by_record(pull: dict[str, Any]) -> None:
    """The hand-over where the `land` status can't be written (unwritten): a HANDED record naming the head, once per
    head, which the repo's land-status workflow turns into the `land` success on that sha while it is still the PR's
    head and the PR carries QUEUED, so `.mergify.yml` reads the same status and a push still leaves the queue. Once per
    head and hand-over: a land after an eviction at that head (QUEUE_EVICTED) posts a new record."""
    where, head = f"PR #{pull['number']}", pull["headRefOid"]
    # a record still stands until an eviction at the same head follows it: after one (a red batch, a conflict), the
    # head's `land` status may be the host's `error`, so a re-land posts a new record for the workflow to answer
    standing = False
    for note in notes(pull):
        first = machine(note["body"]).strip().splitlines()[:1]
        if fields(note["body"]).get("head", "").lower() != head.lower():
            continue
        if first == [HANDED]:
            standing = True
        elif first in ([QUEUE_EVICTED], [TIMED_OUT_TWICE]):
            standing = False
    if standing:
        print(
            f"{where}: its hand-over record for {head} is already on the PR; with no `land` status on {head} yet,"
            " re-run the land-status workflow's run for that comment, or `land` from a host"
        )
        return
    comment(
        pull["number"],
        fold(
            HANDED,
            f"Queued for Mergify at {head[:7]}: the land-status workflow posts the `land` status on it.",
            f"Head: {head}",
        ),
    )
    print(
        f"{where}: the hand-over record names {head}, for the land-status workflow to post `land` on"
    )


# the command that takes a PR Mergify dequeued (a red batch it found the PR's, a timeout) back into its queue: the
# `queue` action land's `.mergify.yml` runs does not re-embark such a PR at an unchanged head, and Mergify's `requeue`
# command is deprecated for this one (docs.mergify.com, merge-queue/lifecycle and commands/queue)
REQUEUE = "@mergifyio queue"


def requeue(pull: dict[str, Any]) -> None:
    """After a hand-over at a head land evicted from Mergify's queue before (evicted_at): REQUEUE, once per hand-over,
    so Mergify takes the head back once it matches its queue conditions; a hand-over whose command already follows
    that eviction posts none, and a head never evicted needs none."""
    head = pull["headRefOid"]
    evicted = evicted_at(pull, head)
    if evicted is None:
        return
    for note in notes(pull):
        if (
            note["body"].strip().splitlines()[:1] == [REQUEUE]
            and (note.get("createdAt") or "") >= evicted
        ):
            return
    comment(pull["number"], REQUEUE + "\n")
    print(f"PR #{pull['number']}: asked Mergify to queue {head} again, which it evicted before")


# the record of a Mergify dequeue taken back because the diff reaches no test (#2146), once per retry
UNREACHABLE_RED = "Queued again: red on a test no changed path reaches"


def unreachable_dequeue(pull: dict[str, Any]) -> bool:
    """Whether a Mergify dequeue at the head is retried, not counted: unreachable or known flaky (mergify_flaky), and
    fewer than UNREACHABLE_RETRIES earlier retries at this head (their UNREACHABLE_RED records)."""
    head = pull["headRefOid"]
    # since it last went ready, so a ready-again starts the count anew, as the GitHub queue's removals do
    ready = max(
        (
            event.get("createdAt") or ""
            for event in (pull.get("timelineItems") or {}).get("nodes") or []
            if event.get("__typename") == "ReadyForReviewEvent"
        ),
        default="",
    )
    tried = sum(
        note["body"].startswith(UNREACHABLE_RED)
        and f"Head: {head}" in note["body"]
        and (note.get("createdAt") or "") > ready
        for note in notes(pull)
    )
    return tried < UNREACHABLE_RETRIES and (unreachable(pull) or mergify_flaky(pull))


# a failing job in Mergify's queue status comment on the PR, which links each attempt's failed jobs
MERGIFY_JOB = re.compile(r"/actions/runs/\d+/job/(\d+)")


def instant(text: str) -> datetime | None:
    """A GitHub or Mergify timestamp as a time, None where it is not one."""
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None


def mergify_flaky(pull: dict[str, Any]) -> bool:
    """Whether every test that failed in the last attempt of Mergify's newest dequeued status comment on the PR has an
    open `Flaky: <test id>` issue: the failed jobs it links (`/job/<id>`), their logs' `FAILED <id>` lines. Only a
    comment of this dequeue counts: its payload's `left_at` is after the head's push, the PR's last ready and the last
    UNREACHABLE_RED record at this head, so an earlier head's or an already-retried dequeue's comment, which Mergify
    leaves until it posts the next, reads nothing. A comment that links no job, a log with no such line or one GitHub
    can't give is no known flake (#2146)."""
    head = pull["headRefOid"]
    comments = [
        note["body"]
        for note in notes(pull)
        if "Mergify Payload" in note["body"] and '"state": "dequeued"' in note["body"]
    ]
    if not comments or "**Checks failed" not in comments[-1]:
        return False
    try:
        left = instant(
            json.loads(comments[-1].split("-*- Mergify Payload -*-", 1)[1].split("-*-", 1)[0]).get(
                "left_at", ""
            )
        )
    except (IndexError, ValueError, AttributeError):
        return False
    since = [
        *(
            event.get("createdAt") or ""
            for event in (pull.get("timelineItems") or {}).get("nodes") or []
            if event.get("__typename") == "ReadyForReviewEvent"
        ),
        *(
            note.get("createdAt") or ""
            for note in notes(pull)
            if note["body"].startswith(UNREACHABLE_RED) and f"Head: {head}" in note["body"]
        ),
        head_pushed(pull) or "",
    ]
    if left is None or any(
        (when := instant(each)) is not None and when >= left for each in since if each
    ):
        return False
    last = comments[-1].split("**Checks failed")[-1].split("\n- ")[0]
    failed: set[str] = set()
    try:
        for job in dict.fromkeys(MERGIFY_JOB.findall(last)):
            failed |= set(FAILED_TEST.findall(job_log(int(job))))
        return bool(failed) and failed <= flaky_issue_ids()
    except subprocess.CalledProcessError:
        return False


def mergify_evict(pull: dict[str, Any], labels: set[str]) -> None:
    """A PR Mergify dequeued at the head land queued: `land` `error` on that head first, so Mergify can't take it in
    again, both labels off, then back to draft with an `Evicted from the merge queue` comment (evicted) naming Mergify's
    reason where its check run on the head gives one (mergify_reason). Mergify already retried a red batch once
    (`max_checks_retries: 1`), so its dequeue is the second red and land keeps no count."""
    head, number = pull["headRefOid"], pull["number"]
    # refused (unwritten), the label coming off is what leaves the queue, since the land-status workflow posts nothing
    # without it
    unwritten(head, LAND, "Evicted from the Mergify merge queue", "error")
    for name in (QUEUED, DEQUEUED):
        if name in labels:
            label(number, name, add=False)
    why, tail = mergify_reason(head)
    evicted(
        pull, QUEUE_EVICTED, f"was dequeued by Mergify at {head}", why, tail, "Mergify's check run"
    )


# a Mergify queue check run's text for a dequeue a person asked for, which counts for nothing (stale_dequeue)
MANUAL_TITLE = re.compile(r"\bmanually dequeued\b", re.IGNORECASE)
MANUAL_SUMMARY = re.compile(r"dequeued by @\S+ with a `dequeue` command", re.IGNORECASE)


def stale_dequeue(pull: dict[str, Any]) -> str:
    """How Mergify's dequeue at the head is no eviction (#2638), else "": "older" when its queue check run completed
    before land's newest hand-over at the head (its `land` success or a go's status, OWNER_GO), so the dequeue was
    already answered by it, and "manual" when the check run's text says a person dequeued it by hand (whatever its
    conclusion, since Mergify leaves a manual dequeue's `Merge Queue` run neutral) and no hand-over follows it: that
    one stays out, since a person asked for it. A dequeue newer than the hand-over, or one whose time or hand-over
    time GitHub doesn't give, evicts as before."""
    head = pull["headRefOid"]
    try:
        checks = commit_checks(head)
    except subprocess.CalledProcessError:
        return ""
    ran = [run for name, run in checks.items() if re.search(r"mergify|queue", name, re.IGNORECASE)]
    red = [run for run in ran if run["conclusion"] not in ("SUCCESS", "NEUTRAL", "")]
    handed = max(
        (
            each.get("created_at") or ""
            for each in statuses(head)
            if each.get("context") in (LAND, OWNER_GO) and each.get("state") == "success"
        ),
        default="",
    )
    times = [run.get("completed_at") or "" for run in red]
    # ISO 8601 in UTC, so it orders as text
    if handed and times and all(times) and max(times) < handed:
        return "older"
    manual = [
        run
        for run in ran
        if MANUAL_TITLE.search(run.get("title") or "")
        or MANUAL_SUMMARY.search(run.get("summary") or "")
    ]
    if manual:
        done = [run.get("completed_at") or "" for run in manual]
        return "older" if handed and all(done) and max(done) < handed else "manual"
    return ""


# a Mergify queue check run's text for a dequeue on its `checks_timeout`, not on a red check (mergify_timeout)
TIMEOUT_TEXT = re.compile(r"\btim(?:ed|e)[ -]?out\b|\btimeout\b", re.IGNORECASE)


def mergify_timeout(head: str) -> tuple[str, str] | None:
    """Mergify's queue check run on `head`, when it says the dequeue was a timeout (TIMEOUT_TEXT in its title or
    summary): its name and title, and when it completed ("" where GitHub gives no time); None for any other dequeue,
    or a head GitHub can't read."""
    try:
        checks = commit_checks(head)
    except subprocess.CalledProcessError:
        return None
    for name, run in checks.items():
        if (
            re.search(r"mergify|queue", name, re.IGNORECASE)
            and run["conclusion"] not in ("SUCCESS", "NEUTRAL", "")
            and TIMEOUT_TEXT.search(f"{run.get('title', '')}\n{run.get('summary', '')}")
        ):
            title = run.get("title") or run["conclusion"].lower()
            return f"`{name}`: {title}", run.get("completed_at") or ""
    return None


# the records a timeout in Mergify's queue leaves at a head (#2308): the first, with the requeue it makes, and the
# second, which stops requeueing and names the `timeouts.run` it timed out under
TIMED_OUT_ONCE = "Timed out in the merge queue"
TIMED_OUT_TWICE = "Timed out twice in the merge queue"


def timeout_stop_line(where: str, head: str, budget: int) -> str:
    """The one line of a PR that timed out twice at one head: `timeouts.run`, the run's length, and what a person does."""
    return (
        f"{where} timed out twice in the merge queue at {head}, each run over `timeouts.run` ({said_span(budget)}): it"
        " stays out of the queue until the budget is raised (`timeouts.run`) or the suite sharded"
    )


def timeout_notes(pull: dict[str, Any], head: str, title: str, budget: int) -> list[dict[str, Any]]:
    """The PR's comments headed `title` that name `head` and the `timeouts.run` of `budget`, posted since it was last
    marked ready, so a ready-again starts the count anew, as the GitHub queue's removals do (queue_removals)."""
    ready = max(
        (
            event.get("createdAt") or ""
            for event in (pull.get("timelineItems") or {}).get("nodes") or []
            if event.get("__typename") == "ReadyForReviewEvent"
        ),
        default="",
    )
    return [
        note
        for note in notes(pull)
        if machine(note["body"]).strip().splitlines()[:1] == [title]
        and fields(note["body"]).get("head", "").lower() == head.lower()
        and fields(note["body"]).get("run") == said_span(budget)
        and (note.get("createdAt") or "") > ready
    ]


def timeout_stop_lifted_at(pull: dict[str, Any], head: str, budget: int) -> str:
    """When a `Timed out twice` record of `head` was left under another `timeouts.run` than `budget`, the newest such
    record's time, else "": the removals before it were timed out under a budget a person has since changed, so
    queue_step counts only those after it (#2308)."""
    return max(
        (
            note.get("createdAt") or ""
            for note in notes(pull)
            if machine(note["body"]).strip().splitlines()[:1] == [TIMED_OUT_TWICE]
            and fields(note["body"]).get("head", "").lower() == head.lower()
            and fields(note["body"]).get("run") != said_span(budget)
        ),
        default="",
    )


def timeout_recorded_at(pull: dict[str, Any], head: str) -> str:
    """When land last recorded a timeout at `head` (a `Timed out` or `Timed out twice` comment, whatever its budget and
    ready), else "": a timed-out queue check that completed before it is a dequeue's older one."""
    return max(
        (
            note.get("createdAt") or ""
            for title in (TIMED_OUT_ONCE, TIMED_OUT_TWICE)
            for note in notes(pull)
            if machine(note["body"]).strip().splitlines()[:1] == [title]
            and fields(note["body"]).get("head", "").lower() == head.lower()
        ),
        default="",
    )


def timed_out_twice(pull: dict[str, Any], budget: int) -> bool:
    """Whether land stopped the PR's head after its second timeout under this `timeouts.run`: raising the budget lifts
    the stop, since the run it timed out under is gone."""
    return bool(timeout_notes(pull, pull["headRefOid"], TIMED_OUT_TWICE, budget))


def mergify_reason(head: str) -> tuple[str, list[str]]:
    """Why Mergify dequeued `head`, from its queue check run there (`Mergify Merge Queue`, older configurations a
    `Queue:` or `Rule: ... (queue)` one) when it isn't green: its name, title and link; else that Mergify gave none."""
    try:
        checks = commit_checks(head)
    except subprocess.CalledProcessError:
        checks = {}
    for name, run in checks.items():
        if re.search(r"mergify|queue", name, re.IGNORECASE) and run["conclusion"] not in (
            "SUCCESS",
            "NEUTRAL",
            "",
        ):
            title = run.get("title") or run["conclusion"].lower()
            return (
                f"Mergify took it out of its merge queue at {head} (`{name}`: {title}, {run['url']})",
                [f"{name}: {title}", run["url"]],
            )
    return f"Mergify took it out of its merge queue at {head}, naming no reason on the head", []


def stderr_of(exc: Exception) -> str:
    """A failed call's error on one line: a gh call's stderr, else the exception's text."""
    return " ".join((getattr(exc, "stderr", None) or str(exc)).split())


def queue_step(
    pull: dict[str, Any], base: str, method: str, loop: str | None, required: set[str]
) -> tuple[int, bool]:
    """One candidate in the GitHub merge queue: the exit it means for a named PR, and with exit 0 whether the queue
    holds it after the step (nothing waits on it: #1287), with exit 3 whether a wait would clear it. In the queue: left
    alone, or,
    stuck (stuck), dequeued and enqueued again. Out of it, by the queue's last removal of its head (queue_removals):
    merged, done (exit 0); a conflict GitHub still reports (or one it reports with no removal), commented once per head and
    not enqueued; a red group, after a check that `base`'s tip is green (main_red), counted only when built on a green
    commit of `base` (own_reds), then commented once and enqueued again, or evicted on the second red of the head; any
    other removal, or none, enqueued."""
    where, head = f"PR #{pull['number']}", pull["headRefOid"]
    # the queue merges every entry its one way
    if merge_method(pull, loop) == "merge" and method != "MERGE":
        print(
            f"{where}'s head `{pull['headRefName']}` matches `land.merge_commit_heads`, but {base}'s merge queue"
            f" merges every entry with {method}, not a merge commit: set the queue's merge method to MERGE"
        )
        mark(pull, "refused", "github")
        return 1, False
    if entry := pull.get("mergeQueueEntry"):
        if not stuck(entry):
            print(f"{where} is in the merge queue at {head}, position {entry.get('position')}")
            mark(pull, "queued")
            return 0, True
        dequeue_pull(pull["number"], pull["id"])
        print(
            f"{where}: its merge-queue entry waited {STUCK // 60} minutes for checks GitHub never started:"
            " dequeued, to enqueue it again"
        )
        return enqueue(pull, method)
    budget = timeouts(loop)["run"]
    lifted = timeout_stop_lifted_at(pull, head, budget)
    removals = [
        removal for removal in queue_removals(pull) if (removal.get("createdAt") or "") > lifted
    ]
    reason = removals[-1].get("reason") if removals else None
    # GitHub takes a PR out of the queue a moment before it reports the merge: it is merged, nothing to do (exit 0)
    if reason == QUEUE_MERGED:
        print(f"{where} left the merge queue merged at {head}")
        mark(pull, "merged")
        return 0, False
    # the queue tests an entry on top of those ahead of it, so its conflict may be with one of them, not with the base:
    # it holds only while GitHub reports one, and exits 3 (no wait) while GitHub works it out again after the base moved
    mergeable = pull.get("mergeable")
    if reason == MERGE_CONFLICT and mergeable not in ("CONFLICTING", "MERGEABLE"):
        print(f"GitHub is still working out whether {where} conflicts with {base}")
        mark(pull, "waiting", "mergeability")
        return WAITING, True
    if mergeable == "CONFLICTING":
        print(f"{where} conflicts with {base}: merge `{forge()}/{base}` in")
        mark(pull, "refused", "conflict")  # before the comment, whose write may fail
        conflict_note(pull, base)
        return 1, False
    if (
        removals
        and timed_out_removal(removals[-1], required)
        and timeouts_at_head(removals, required) >= 2
    ):
        # the second timeout of this head: the same suite would time out again, each round a full run (#2308)
        print(timeout_stop_line(where, head, budget))
        if not timeout_notes(pull, head, TIMED_OUT_TWICE, budget):
            # the record a changed `timeouts.run` is read against (timeout_stop_lifted_at), once per head and budget
            try:
                comment(
                    pull["number"],
                    fold(
                        TIMED_OUT_TWICE,
                        timeout_stop_line(where, head, budget),
                        f"Head: {head}\nRun: {said_span(budget)}",
                    ),
                )
            except subprocess.CalledProcessError as exc:
                print(f"{where}: its `{TIMED_OUT_TWICE}` record was refused: {stderr_of(exc)}")
        mark(pull, "needs-owner", "queue-timeout")
        return WAITING, False
    if reason == FAILED_CHECKS:
        try:
            main_red(base, required)
        except Refused:
            mark(pull, "waiting", "base-red")
            raise
        spared: list[str] = []
        reds = own_reds(where, base, removals, required, pull, spared)
        if reds is None:
            mark(pull, "waiting", "base-checks")
            return WAITING, True
        group = group_of(removals[-1])
        if group in spared:
            print(
                f"{where} was red in the merge queue at {head}, but "
                + (
                    "no path it changes can reach a test"
                    if unreachable(pull)
                    else "every test that failed has an open `Flaky:` issue"
                )
                + ": it counts for nothing, enqueued again"
            )
            return enqueue(pull, method)
        if not reds or reds[-1] != group:
            print(
                f"{where} was red in the merge queue on a red {base}: it counts for nothing, enqueued again"
            )
            return enqueue(pull, method)
        name, run, tail = failing_check(group, required)
        why = f"`{name}` failed on the merge queue's commit {group} (run {run})"
        if len(reds) > 1:
            evicted(
                pull,
                QUEUE_EVICTED,
                f"is red in the merge queue twice at {head}",
                why + ", its second red on this head",
                tail,
                "The failed job's last lines",
            )
            return 1, False
        print(
            f"{where} is red in the merge queue at {head} ({name}): once more, in case it was a flake"
        )
        if not any(
            note["body"].startswith(QUEUE_RED) and f"Group: {group}" in note["body"]
            for note in notes(pull)
        ):
            comment(
                pull["number"],
                fold(
                    QUEUE_RED,
                    f"{why}: enqueued once more, in case it was a flake. A second red on this head turns it back"
                    " to draft.",
                    f"Head: {head}\nGroup: {group}",
                )
                + "\n"
                + folded("The failed job's last lines", tail),
            )
    return enqueue(pull, method)


def stuck(entry: dict[str, Any]) -> bool:
    """Whether a merge-queue entry has waited STUCK seconds for checks with no check suite on its commit, timed from
    that commit, so an entry long `QUEUED` behind others isn't stuck the moment its group is built. ponytail: takes
    `headCommit` to be the group's commit, which only a live queue proves; were it the PR's head, nothing is stuck."""
    commit = entry.get("headCommit") or {}
    if entry.get("state") != "AWAITING_CHECKS" or not commit.get("committedDate"):
        return False
    suites = (commit.get("checkSuites") or {}).get("totalCount") or 0
    built = datetime.fromisoformat(commit["committedDate"].replace("Z", "+00:00")).timestamp()
    return not suites and time.time() - built >= STUCK


def queue_removals(pull: dict[str, Any]) -> list[dict[str, Any]]:
    """The merge queue's removals of the PR's current head, oldest first: those after its push, since GitHub drops an
    entry whose head moves, and after it last went ready, so a PR evicted and marked ready again starts its count anew.
    ponytail: a head whose push GitHub's activity no longer lists counts each removal since it last went ready; read
    the head commit's date if a long-lived head ever needs it."""
    ready = [
        event.get("createdAt") or ""
        for event in pull["timelineItems"]["nodes"]
        if event.get("__typename") == "ReadyForReviewEvent"
    ]
    since = max([head_pushed(pull) or "", *ready])
    return [removal for removal in queue_events(pull) if (removal.get("createdAt") or "") > since]


def queue_events(pull: dict[str, Any]) -> list[dict[str, Any]]:
    """Every removal of the PR from the merge queue GitHub lists, oldest first."""
    return [removal for removal in (pull.get("removals") or {}).get("nodes") or [] if removal]


def group_of(removal: dict[str, Any]) -> str:
    """The merge queue's commit a removal's group was built as."""
    return (removal.get("beforeCommit") or {}).get("oid") or "unknown"


# how many reds on one head a diff no test can reach is retried for, uncounted: a red that comes again and again is
# the diff's after all (or a suite broken on every machine), so past it the red counts as any other (#2146)
UNREACHABLE_RETRIES = 3


def unreachable(pull: dict[str, Any]) -> bool:
    """Whether no path the PR changes can reach a test, by .gatekeeper.yml's `select` (selected, the cut `affected-tests`
    uses): no build input and no `select.checks` command among its files, so a red test on it is the machine's or a
    flaky test's, not the diff's (#2146). False without `select.build_inputs`, or when the change can't be listed."""
    head = pull["headRefOid"]
    if not fetched(head):
        return False
    point = merge_base_of(pull["baseRefName"], head)
    cut = selected(point, head) if point else None
    return cut is not None and not cut[0] and not cut[1]


# a failed test in a pytest run's short summary, after the Actions log's timestamp
FAILED_TEST = re.compile(r"\bFAILED (\S+)")


def known_flaky(group: str, required: set[str]) -> bool:
    """Whether every test that failed on the queue's commit `group` has an open `Flaky: <test id>` issue: the failed
    ids read from the failing check's whole job log (`FAILED <id>` lines), at least one, none without an issue. A log
    with no such line, one GitHub can't give, or a runner that prints no such line is no known flake (#2146)."""
    try:
        checks = commit_checks(group)
        red = sorted(name for name, run in checks.items() if run["conclusion"] in RED)
        # every red required check, not the first: one failing on a real test must not hide behind another's flake
        names = [name for name in red if name in required] or red[:1]
        if not names:
            return False
        failed: set[str] = set()
        for name in names:
            ids = set(FAILED_TEST.findall(job_log(checks[name]["id"])))
            if not ids:
                return False
            failed |= ids
        return failed <= flaky_issue_ids()
    except subprocess.CalledProcessError:
        return False


def own_reds(
    where: str,
    base: str,
    removals: list[dict[str, Any]],
    required: set[str],
    pull: dict[str, Any] | None = None,
    spared: list[str] | None = None,
) -> list[str] | None:
    """The groups of the `failed_checks` removals that count against the PR: each built on a commit of `base` whose
    required checks are green, since one built on a red commit failed for `base`'s fault, and one GitHub can't place
    counts. A group whose required checks failed only by timing out (`TIMED_OUT`) counts for nothing, as a
    `checks_timed_out` removal does: a timeout is no test's failure (#2228). None while a group's base commit is still
    running them: whose fault it was isn't known yet. With the `pull`, a red on a diff no test can reach (unreachable)
    counts for nothing too, its group added to `spared`, and so does one whose every failed test has an open `Flaky:`
    issue (known_flaky), for UNREACHABLE_RETRIES such reds of the head together (#2146)."""
    reds = []
    free = pull is not None and unreachable(pull)
    for removal in removals:
        if removal.get("reason") != FAILED_CHECKS:
            continue
        group = group_of(removal)
        if timed_out_only(group, required):
            continue
        if under := built_on(base, group):
            red, running = required_state(under, required, MAIN_FAULT)
            if running:
                print(f"{where}: {base}'s checks on {under} are still running")
                return None
            if red:
                continue
        if len(spared or []) < UNREACHABLE_RETRIES and (free or known_flaky(group, required)):
            if spared is not None:
                spared.append(group)
            continue
        reds.append(group)
    return reds


def timed_out_removal(removal: dict[str, Any], required: set[str]) -> bool:
    """Whether a merge-queue removal was a timeout: `checks_timed_out`, or `failed_checks` whose required checks only
    timed out (timed_out_only)."""
    reason = removal.get("reason")
    return reason == "checks_timed_out" or (
        reason == FAILED_CHECKS and timed_out_only(group_of(removal), required)
    )


def timeouts_at_head(removals: list[dict[str, Any]], required: set[str]) -> int:
    """How many of the head's removals (queue_removals) were timeouts: the queue's own record, no state of land's."""
    return sum(timed_out_removal(removal, required) for removal in removals)


def timed_out_only(group: str, required: set[str]) -> bool:
    """Whether the required checks on the queue's commit `group` failed only by timing out: some `TIMED_OUT`, none of
    MAIN_FAULT's other conclusions. A group GitHub can't read is no timeout."""
    try:
        red, _ = required_state(group, required, MAIN_FAULT)
        timed, _ = required_state(group, required, {"TIMED_OUT"})
    except subprocess.CalledProcessError:
        return False
    return bool(red) and red == timed


def built_on(base: str, group: str) -> str | None:
    """The commit of `base` the merge queue built its commit `group` on (their merge base), None where GitHub can't
    compare them."""
    try:
        return merge_base(base, group) or None
    except subprocess.CalledProcessError:
        return None


# the conclusions that make a red group main's fault on the commit it was built on: a run cancelled there (by a newer
# push's cancel-in-progress, say), gone stale or waiting for approval failed nothing, and the queue's own run on it
# went green, or GitHub wouldn't have merged it
MAIN_FAULT = {"FAILURE", "TIMED_OUT", "STARTUP_FAILURE", "ERROR"}


def required_state(
    ref: str, required: set[str], red: set[str] = RED
) -> tuple[list[str], list[str]]:
    """The checks a base requires (every check, where it requires none) on `ref`: those whose conclusion is in `red`,
    and those still running."""
    mine = {
        name: run["conclusion"]
        for name, run in commit_checks(ref).items()
        if not required or name in required
    }
    return sorted(name for name, done in mine.items() if done in red), sorted(
        name for name, done in mine.items() if not done
    )


def enqueue(pull: dict[str, Any], method: str) -> tuple[int, bool]:
    """Put the PR in the GitHub merge queue (merging with `method`) pinned to the head the proofs judged: exit 0 once
    it is in (and True: the queue holds it), 1 when GitHub refuses, or when its head moved as it went in (the forge
    port's REST answer reads it again)."""
    where, head = f"PR #{pull['number']}", pull["headRefOid"]
    # before the enqueue, so no PR the queue merges lacks it: the bare land's trail follows it (queue_trail)
    label(pull["number"], QUEUED, add=True)
    try:
        position = enqueue_pull(pull["number"], pull["id"], head, method)
    except subprocess.CalledProcessError as exc:
        print(f"{where}: GitHub refused to enqueue it at {head}: {stderr_of(exc)}")
        mark(pull, "refused", "github")
        return 1, False
    except Refused as exc:
        print(f"{where}: {exc}")
        mark(pull, "refused", "github")
        return 1, False
    print(f"{where} enqueued at {head}, position {position}")
    mark(pull, "queued")
    return 0, True


def run_link(url: str) -> str:
    """An Actions job's link as its run's."""
    return re.sub(r"/job/\d+$", "", url)


def main_red(base: str, required: set[str]) -> None:
    """Refuse while a check `base` requires (every check, where it requires none) is red on its tip: every queue entry
    would fail on it, so no removal counts as red and nobody is evicted until it is fixed."""
    if red := required_state(base, required)[0]:
        raise Refused(
            f"{base} itself is red ({', '.join(f'`{name}`' for name in red)} on its tip): no merge-queue removal counts"
            " as red and nobody is evicted until it is fixed"
        )


def failing_check(group: str, required: set[str]) -> tuple[str, str, list[str]]:
    """The check that failed on the merge queue's commit `group` (a required one first), its run's link, and its failed
    job log's last LOG_TAIL lines (none where GitHub has no log)."""
    checks = commit_checks(group)
    red = sorted(name for name, run in checks.items() if run["conclusion"] in RED)
    name = next((name for name in red if name in required), red[0] if red else None)
    if name is None:
        return "a required check", "not found", []
    try:
        log = job_log(checks[name]["id"])
    except subprocess.CalledProcessError:
        log = ""
    return name, run_link(checks[name]["url"]), log.splitlines()[-LOG_TAIL:]


def queue_landed(pull: dict[str, Any]) -> str:
    """A PR the GitHub merge queue merged gets its `Landed` comment, from the first land that reads it merged: `Base:`
    its merge commit, `Tree:` that commit's tree, `Gate: merge queue` with the links of the runs on it, the queue's
    `merge_group` CI; and its worker sessions finished. Nothing for a PR it did not merge, or one already commented.
    The comment's link, or "" where none was posted."""
    merged = [removal for removal in queue_events(pull) if removal.get("reason") == QUEUE_MERGED]
    queued = QUEUED in {each["name"] for each in pull["labels"]["nodes"]}
    if pull["state"] == "MERGED":
        breakglass_landed(pull)
    link = ""
    if not any(note["body"].startswith(f"{LANDED}\n") for note in notes(pull)):
        if merged:
            link = landed_comment(pull, merged[-1])
        # Mergify's merges leave no removal: a merged PR land queued for it (QUEUED) was merged by its queue
        elif queued and pull["state"] == "MERGED" and mergify(project()[1]):
            link = mergify_landed(pull)
    # off once the trail is written, or where there is none to write (merged outside the queue)
    if queued:
        label(pull["number"], QUEUED, add=False)
    land_ended(pull)
    return link


def landed_comment(pull: dict[str, Any], merged: dict[str, Any]) -> str:
    """queue_landed's `Landed` comment on the commit the queue's `merged` removal names, and the worker sessions."""
    commit = (merged.get("beforeCommit") or {}).get("oid")
    tree = commit_tree(commit)
    runs = sorted(
        {
            run_link(run["url"])
            for run in commit_checks(commit).values()
            if "/actions/runs/" in run["url"]
        }
    )
    posted = comment(
        pull["number"],
        fold(
            LANDED,
            f"Merged by the merge queue as {commit[:7]}.",
            f"Base: {commit}\nTree: {tree}\nGate: merge queue, {', '.join(runs) or 'no run on the commit'}",
        ),
    )
    archive_workers(pull["number"])
    return posted if isinstance(posted, str) else ""


def mergify_landed(pull: dict[str, Any]) -> str:
    """queue_landed's `Landed` comment on a PR the Mergify queue merged: `Base:` its merge commit, `Tree:` that
    commit's tree and `Gate: Mergify merge queue` with the links of the Actions runs on that commit; and the worker
    sessions. ponytail: the merge commit's runs, not those on Mergify's draft PR, which no REST read of the PR names."""
    found = merged_pull(pull["number"]) or {}
    commit = found.get("merge_commit_sha")
    if not commit:
        raise Refused(f"GitHub names no merge commit of PR #{pull['number']}")
    runs = sorted(
        {
            run_link(run["url"])
            for run in commit_checks(commit).values()
            if "/actions/runs/" in run["url"]
        }
    )
    posted = comment(
        pull["number"],
        fold(
            LANDED,
            f"Merged by the Mergify merge queue as {commit[:7]}.",
            f"Base: {commit}\nTree: {commit_tree(commit)}\nGate: {MERGIFY_GATE}, {', '.join(runs) or 'no run on the commit'}",
        ),
    )
    archive_workers(pull["number"])
    return posted if isinstance(posted, str) else ""


def merged_anyway(number: int, head: str, exc: subprocess.CalledProcessError) -> str:
    """The merge commit of PR #number when `gh pr merge` failed with exc but GitHub merged it at head all the same,
    since a transport error (a response cut off mid-stream) can come after the merge. Anything else is Refused with
    exc's error, and with the re-read's as well when re-reading the PR failed too."""
    why = " ".join(str(exc.stderr or exc).split())
    try:
        found = merged_pull(number)
    except (subprocess.CalledProcessError, ValueError) as again:
        reread = " ".join(str(getattr(again, "stderr", None) or again).split())
        raise Refused(f"{why}; re-reading the PR failed too: {reread}") from exc
    if found is None or (found.get("head") or {}).get("sha") != head:
        raise Refused(why) from exc
    return str(found.get("merge_commit_sha"))


def refuse_red(pull: dict[str, Any], base: str) -> None:
    """Refuse to merge a PR while a check `base` requires is red, pending or missing on its head, whether or not the owner
    approved a break-glass: land's merge, signed squash included, is never the bypass (#1722)."""
    required = required_checks(base) - OWN
    if required and (lines := ci(f"PR #{pull['number']}", pull, required)):
        raise Refused(
            f"PR #{pull['number']}: refusing to merge while a required check is not green: {'; '.join(lines)}"
            " (a break-glass PR is merged by the owner in the GitHub UI, never by land)"
        )


def merges(
    landed: list[tuple[dict[str, Any], str]],
    base: str,
    tip: str,
    loop: str | None,
    failed: set[int],
    waited: str = "",
    held: Sequence[str] | None = None,
) -> None:
    """Merge each PR through GitHub in the batch's order, pinned to its head (or, with .gatekeeper.yml's `land` section, as a
    signed squash of the tree it lands on the commit before it), stopping at the first one GitHub refuses or leaves
    open, or before the next once the heartbeat lost the lock (`held` emptied; None: no lock). No gate runs on the
    base's new tip. Each landed PR gets a `Landed` comment. Right before its merge call a PR's head gets the `land`
    status naming the nonce of the lock commit `held` ends with, which the base's ruleset can require, so only a land
    merges (#1289); a merge GitHub then refuses, or leaves open, turns it to an error. The gate's own statuses the base
    requires (`loop:approvals`, `gatekeeper`) are posted green with it, so a run of the project's workflow from before
    a go holds no merge this land judged (#4443)."""
    local, done = signed(loop), []

    def owned() -> str | None:
        """The lock commit `held` ends with (None: no lock), read under `beating` so the heartbeat can't empty it
        between the check and the read; [] is a lock the heartbeat lost, which stops the batch. Checked again right
        before each merge call, since the steps before it reach GitHub too; a call already made can't be taken back."""
        with beating:
            if held is not None and not held:
                raise Refused(f"another land took the landing lock {lock_name(base)}")
            return held[-1] if held else None

    for pull, tree in landed:
        where, head, posted = f"PR #{pull['number']}", pull["headRefOid"], False
        try:
            refuse_red(pull, base)
            ours = owned()
            nonce = (
                git("log", "-1", "--format=%b", ours).rsplit("nonce ", 1)[-1].strip()
                if ours
                else ""
            )
            method = merge_method(pull, loop)
            if local:
                owned()
                tip = signed_squash(pull, local[1], (tip, tree))
                print(f"{where} lands as a {method}")
                print(f"{where} landed in {base} as {tip}, signed by a key in {local[1]}")
            else:
                # ponytail: no --delete-branch, which also deletes the local branch a worktree has checked out; the
                # repo's delete_branch_on_merge removes the remote one
                print(f"{where} lands as a {method}")
                # a cloud session's proxy refuses the status write (#1816) but passes the merge, so a refusal lands
                # it all the same, with no success to withdraw if the merge fails (#1917)
                posted = (
                    unwritten(
                        head, LAND, f"Landing under the lock {lock_name(base)}, nonce {nonce}"
                    )
                    is None
                )
                # the gate's own statuses the base requires: land just judged this head as `check merge` does, and
                # the project's workflow may still show its run from before the go, which GitHub's merge would wait
                # on (#4443)
                for own in sorted(required_checks(base) & {APPROVALS, GATEKEEPER}):
                    unwritten(head, own, f"check merge passed under the lock {lock_name(base)}")
                try:
                    owned()
                    port("forge").merge(pull["number"], method, head)
                except subprocess.CalledProcessError as exc:
                    merge = merged_anyway(pull["number"], head, exc)
                    print(
                        f"{where}: the merge call failed, but the PR is merged at {head} as {merge}"
                    )
                else:
                    # a merge queue the base's rules don't name (classic branch protection's) only queues it, to
                    # merge later on a tree no land saw
                    if (state := pull_status(pull["number"])["state"]) != "MERGED":
                        raise Refused(f"GitHub left it {state}, not merged")
                    print(f"{where} merged at {head}")
        except (subprocess.CalledProcessError, Refused) as exc:
            why = " ".join(str(getattr(exc, "stderr", None) or exc).split())
            print(
                f"{where}: the merge was refused, so it and every PR after it wait for the next land: {why}"
            )
            if posted:
                # GitHub keeps the newest status per context: an error replaces the success, so a later merge of
                # this head made without land is refused again
                try:
                    post_status(head, LAND, f"Not merged: {why}"[:140], "error")
                except subprocess.CalledProcessError as failure:
                    print(
                        f"{where}: its `land` success could not be withdrawn: {stderr_of(failure)}"
                    )
            failed.update(other["number"] for other, *_ in landed[len(done) :])
            for other, *_ in landed[len(done) :]:
                mark(other, "refused", "github")
            break
        done.append((pull, tree))
    if not done:
        return
    git("fetch", "-q", forge(), f"+refs/heads/{base}:refs/remotes/{forge()}/{base}")
    tip = git("rev-parse", f"refs/remotes/{forge()}/{base}").strip()
    for (
        pull,
        _,
    ) in (
        done
    ):  # before drop_records deletes the record, the status that outlives it names it (#2310)
        unwritten(pull["headRefOid"], LAND, landed_record(pull["headRefOid"]))
    drop_records([pull["headRefOid"] for pull, _ in done])
    numbers = ", ".join(f"#{pull['number']}" for pull, _ in done)
    for pull, tree in done:
        posted = comment(
            pull["number"],
            fold(
                LANDED,
                f"Merged as {tip[:7]}.",
                f"Base: {tip}\nTree: {tree}\nGate: {NO_GATE}\nBatch: {numbers}{waited}",
            ),
        )
        mark(pull, "merged", url=posted if isinstance(posted, str) else "")
        archive_workers(pull["number"])
        land_ended(pull)


def _resolver() -> ModuleType:
    """This folder's `_installed.py`, the one lookup of a skill another package ships, loaded by path under a name of
    this module's: this script is imported from anywhere, and another skill's copy may already be loaded."""
    name = f"{__name__}_installed"
    if name not in sys.modules:
        spec = importlib.util.spec_from_file_location(
            name, Path(__file__).resolve().with_name("_installed.py")
        )
        assert spec and spec.loader
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        sys.modules[name] = module
    return sys.modules[name]


def installed_scripts(skill: str) -> Path | None:
    """The scripts folder of `skill`, which another package ships, from the tree this script runs from, else from
    Claude Code's cache when that tree holds none (`_installed.py`); None when neither holds it."""
    return _resolver().found(skill)


def agent_script() -> Path:
    """The omnigent-agents skill's omnigent_agent.py, run as a command, since skills install separately and neither
    may import the other. A host without the skill gets the sibling path, which does not exist: the caller's own
    `is_file` check refuses."""
    found = installed_scripts("omnigent-agents")
    return (
        found or Path(__file__).resolve().parents[2] / "omnigent-agents" / "scripts"
    ) / "omnigent_agent.py"


own_started: set[str] = (
    set()
)  # the `owner/name#N` refs own_prs has started, so a land --wait starts each once


def own_prs(pulls: Sequence[dict[str, Any]]) -> None:
    """Start, detached, one run of the omnigent-agents skill's `omnigent_agent.py own-pr <owner/name#N>...` for the
    PRs this land names, so the merge queue's dequeue of any reaches this session when it is a followed lead that did
    not start it. One run, one write of the label: runs per PR would each read it and the last would win. Best effort
    and never waited on: a host without the skill or without Omnigent, or a start that fails, is silent, since the land
    is not about the session's labels. Each ref is started once per process, however often the land polls."""
    script = agent_script()
    if not script.is_file():
        return
    refs = [
        ref
        for pull in pulls
        if (repo := (pull.get("baseRepository") or {}).get("nameWithOwner")) and pull.get("number")
        if (ref := f"{repo}#{pull['number']}") not in own_started
    ]
    if not refs:
        return
    try:
        subprocess.Popen(
            [sys.executable, str(script), "own-pr", *refs],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except OSError:
        return
    own_started.update(refs)


def archive_workers(number: int) -> None:
    """Start, detached, the finish of the kept `--pr` worker sessions of PR #number, which merged:
    the omnigent-agents skill's `omnigent_agent.py reap --merged --pr <n>`. It is not waited on, so a slow Omnigent or
    GitHub never holds the land, and its outcome goes to its own log, named in the line printed. A checkout without
    that skill, or a start that fails, is a printed line only: the PR has landed, and a session left open is the
    next `reap`'s."""
    script = agent_script()
    if not script.is_file():
        print(f"PR #{number}: no worker sessions finished: {script.name} is not installed")
        return
    try:
        with tempfile.NamedTemporaryFile(
            "w", prefix=f"reap-pr{number}-", suffix=".log", delete=False
        ) as log:
            subprocess.Popen(
                [sys.executable, str(script), "reap", "--merged", "--pr", str(number)],
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
    except OSError as exc:
        print(f"PR #{number}: worker sessions not finished: {exc}")
        return
    print(f"PR #{number}: finishing its worker sessions in the background, log {log.name}")


def approve(
    point: str,
    number: int,
    seen: str | None = None,
    closing: str | None = None,
    withdraw: bool = False,
) -> int:
    """Record an approver's approval of the issue's current spec or plan, on their word (`By: owner` is its wire
    format): the record, the label, and `needs-owner` removed. With `withdraw`, post a `Withdrawn: <point>` record
    that supersedes earlier approvals, remove `approved:<point>`, and restore `needs-owner` (#3639). Every earlier
    record of the point is superseded and minimized. With `seen`, the version the approver's label was checked against
    (adopted), an edit since is refused: the label never covered it. With `closing` (a spec's `--closes`), the record
    also names the verdict findings this approval closes (`F1 of the pass-2 verdict on <sha>`), which `check merge`
    reads (closing) in place of a new verifier pass."""
    if closing and (point != "spec" or withdraw):
        raise Refused(
            "--closes belongs to `approve spec`: a plan or withdrawal closes no verdict finding"
        )
    issue = issue_node(number)
    # the approver's own verb: an approval adopted from their label (seen) was given on the tracker, not here
    if (
        point == "spec"
        and seen is None
        and not withdraw
        and (refused := spec_gate([issue], *project()))
    ):
        raise Refused(
            "\n".join(
                [
                    f"approve spec #{number}: issue_lint refuses the spec, so nothing is posted",
                    *refused,
                ]
            )
        )
    if withdraw:
        holder = spec_holder(issue) if point == "spec" else headed(issue, "## Plan")
        detail = (
            f"By: owner\n{point.capitalize()}: {texted(holder)}\n"
            if holder is not None
            else "By: owner\n"
        )
        earlier_all = [
            note
            for note in notes(issue)
            if parsed(note["body"], point) is not None
            or parsed_withdrawn(note["body"], point) is not None
        ]
        comment(
            number,
            fold(
                f"Withdrawn: {point}",
                f"An approver withdrew the {point} approval.",
                detail,
            ),
        )
        for note in earlier_all:
            if not note.get("isMinimized") and note.get("viewerCanMinimize"):
                minimize(note["id"])
        label(number, f"approved:{point}", add=False)
        label(number, NEEDS_OWNER, add=True)
        print(f"#{number}: the approver's {point} approval is withdrawn")
        return 0
    holder = spec_holder(issue) if point == "spec" else headed(issue, "## Plan")
    if holder is None:
        raise Refused(f"#{number} has no `## Plan` comment to approve")
    value = texted(holder)
    if seen is not None and value != seen:
        raise Refused(
            f"#{number}: the {point} was edited after the approver's `approved:{point}`: an approver adds it again"
        )
    record = f"{point.capitalize()}: {value}\n" + (f"Closes: {closing}\n" if closing else "")
    earlier = [
        (note, found) for note in notes(issue) if (found := parsed(note["body"], point)) is not None
    ]
    earlier_withdrawals = [
        note for note in notes(issue) if parsed_withdrawn(note["body"], point) is not None
    ]
    if any(
        found.get("by") == "owner" and found.get(point) not in versions(holder, point)
        for _, found in earlier
    ):
        record += CHANGED[point]
    if link := session_link():  # the session that recorded it, the build watch's owner mark (#3970)
        record += f"Session: {link}\n"
    comment(
        number,
        fold(f"Approved: {point}", f"An approver approved the {point}.", f"By: owner\n{record}"),
    )
    for note in [*(n for n, _ in earlier), *earlier_withdrawals]:
        if not note.get("isMinimized") and note.get("viewerCanMinimize"):
            minimize(note["id"])
    # GitHub ignores adding a label an issue already has, so a re-approval after an edit takes it off first: the new
    # `LabeledEvent` is what dates the approval (#4330)
    if seen is None and f"approved:{point}" in names(
        issue
    ):  # an adopted label is the approver's own event
        label(number, f"approved:{point}", add=False)
    label(number, f"approved:{point}", add=True)
    # the issue's `needs-owner` is its spec's or plan's hold, which problems() reads whatever the records say
    label(number, NEEDS_OWNER, add=False)
    return 0


# a report's finding heading: `### <id> (<severity>) <path>:<line>: <title>`, the line a number or a range `<n>-<m>`
FINDING = re.compile(
    r"###[ \t]+(\S+)[ \t]+\((blocker|major|minor)\)[ \t]+`?([^\s`]+?):(\d+(?:-\d+)?)`?:?[ \t]+(.+?)[ \t]*",
    re.IGNORECASE,
)
# a `### ` heading with a severity in parentheses is meant as a finding; any other is a sub-heading, and a finding written
# without one is caught by verdict()'s count check
SEVERITY = re.compile(r"\((blocker|major|minor)\)", re.IGNORECASE)
# the field lines a blocker or major carries in its body (R1, R5): what it breaks, its concrete path when that is a standing bar,
# and, from pass 2, where it came from. A `present at` finding is a minor unless it breaks an Acceptance line.
BREAKS = re.compile(
    r"Breaks:[ \t]*(acceptance|repro|standing bar)\b[ \t:—–-]*(\S.*)", re.IGNORECASE
)
ORIGIN = re.compile(
    r"Origin:[ \t]*(prior F\d+ not fixed|regression of \S+|present at \S+|new)[ \t]*",
    re.IGNORECASE,
)
PATHED = re.compile(r"Path:[ \t]*\S", re.IGNORECASE)


def check_finding(report: Path, number: int, finding: tuple[str, ...]) -> None:
    """A blocker or major states what it breaks (an Acceptance line, a repro in documented use, or a standing bar with a
    concrete path), and from pass 2 where it came from; a finding that can't say so is a minor. Refused, naming the fix."""
    name, severity, _path, _at, _title, body = finding
    lines = [line.strip() for line in body.splitlines()]
    origins = [line for line in lines if line.lower().startswith("origin:")]
    origin = ORIGIN.fullmatch(origins[-1]) if origins else None
    if origins and not origin:
        raise Refused(
            f"{report}: {name}: can't read `{origins[-1]}`: write `Origin: prior F<n> not fixed|regression of "
            "<commit>|present at <head>|new`"
        )
    if severity == "minor":
        return
    broken = [m for line in lines if (m := BREAKS.fullmatch(line))]
    if not broken:
        raise Refused(
            f"{report}: {name} is a {severity} with no `Breaks: Acceptance <line>|repro <command>|standing bar <kind>` "
            "line: a finding that breaks none of them is a minor (the verifier role, Major)"
        )
    kind = broken[-1][1].lower()
    unfenced, fenced = [], False
    for line in lines:  # a `Path:` line counts at the start of a line, outside a code fence
        if line.startswith(("```", "~~~")):
            fenced = not fenced
        elif not fenced:
            unfenced.append(line)
    if kind == "standing bar" and not any(PATHED.match(line) for line in unfenced):
        raise Refused(
            f"{report}: {name} breaks a standing bar with no `Path: <input, steps, impact>` line: without a concrete "
            "path it is a minor"
        )
    if number > 1:
        if not origins:
            raise Refused(
                f"{report}: {name} is a {severity} on a delta pass with no `Origin:` line"
            )
        if origin and origin[1].lower().startswith("present at") and kind != "acceptance":
            raise Refused(
                f"{report}: {name} `{origins[-1]}` breaks no Acceptance line: a finding present at an earlier head "
                "is a minor"
            )


# the verdict's counts, which every finding heading must add up to
COUNTED = re.compile(r"VERDICT:[ \t]*(\d+) blockers?,[ \t]*(\d+) majors?,[ \t]*(\d+) minors?\b.*")


def findings(text: str, report: Path) -> list[tuple[str, str, str, str, str, str]]:
    """Each finding of a report as (id, severity, path, line, title, body): its body up to the next heading of
    levels 1 to 3 or the closing `Head:`/`VERDICT:`/`SATISFIED:` lines, outside a code fence. A `### ` heading with
    a `(<severity>)` that doesn't read as a finding is refused, since the review would leave it out without a word;
    any other is a sub-heading, which posts nothing."""
    found: list[tuple[str, str, str, str, str, list[str]]] = []
    body: list[str] | None = None  # the open finding's lines
    fenced = False
    for line in text.splitlines():
        if re.match(r"[ \t>]*(```|~~~)", line):
            fenced = not fenced
        elif not fenced and re.match(r"#{1,3} |(Head|VERDICT|SATISFIED):", line):
            body = None
            if line.startswith("### ") and SEVERITY.search(line):
                heading = FINDING.fullmatch(line.rstrip())
                if not heading:
                    raise Refused(
                        f"{report}: can't read the finding heading `{line.strip()}`: write it "
                        "`### <id> (<blocker|major|minor>) <path>:<line>: <title>`"
                    )
                name, severity, path, at, title = heading.groups()
                body = []
                found.append((name, severity.lower(), path, at, title, body))
            continue
        if body is not None:
            body.append(line)
    return [(*finding[:5], "\n".join(finding[5]).strip()) for finding in found]


# a manual acceptance line the verifier took on the worker's evidence: `Accepted on evidence: <line> — <proof log>`
ACCEPTED = "Accepted on evidence:"


def criteria(text: str) -> str:
    """A report's `## Criteria` section, the criteria the verifier wrote from the spec before reading the worker's
    evidence (the verifier role, Criteria first), up to the next heading of levels 1 or 2 or the closing lines, outside a
    code fence; '' when it has none or the section is empty."""
    section: list[str] | None = None
    fenced = False
    for line in text.splitlines():
        fence = re.match(r"[ \t>]*(```|~~~)", line)
        if not fenced and not fence and re.match(r"#{1,2} |(Head|VERDICT|SATISFIED):", line):
            if section is not None:
                break
            if line.rstrip() == "## Criteria":
                section = []
            continue
        if fence:
            fenced = not fenced
        if section is not None:
            section.append(line)
    return "\n".join(section or []).strip()


def accepted(lines: list[str], report: Path) -> list[tuple[str, str]]:
    """Each `Accepted on evidence: <line> — <proof log>` line of a report as (line, proof log), refused when one
    names no proof log, since an acceptance taken on evidence nobody can find is no acceptance."""
    found = []
    fenced = False
    for line in lines:
        if line.startswith(("```", "~~~")):
            fenced = not fenced
            continue
        if fenced:  # a quoted report line is no acceptance
            continue
        # a `Manual:` line that takes itself on evidence inline: the high-risk refusal and the posted review would
        # never see it; prose, a quote or a fenced block that only mentions the phrase is no acceptance
        if not line.startswith(ACCEPTED) and re.search(
            rf"Manual:.*{re.escape(ACCEPTED)}", re.sub(r"`[^`]*`|\*", "", line)
        ):
            raise Refused(
                f"{report}: `{ACCEPTED}` inside `{line[:60]}`: write it as a line of its own, "
                f"`{ACCEPTED} <line> — <proof log>`"
            )
        if not line.startswith(ACCEPTED):
            continue
        said = re.fullmatch(r"(\S.*)[ \t]+[—–][ \t]+(\S.*)", line[len(ACCEPTED) :].strip())
        if not said:
            raise Refused(
                f"{report}: can't read `{line}`: write `{ACCEPTED} <line> — <proof log>`, naming the worker's "
                "proof log it rests on"
            )
        found.append((said[1], said[2]))
    return found


def parse_report(
    report: Path,
    prior_mutants: list[str] | None = None,
) -> tuple[str, str, list[tuple[str, str, str, str, str, str]], list[str], str]:
    """A verifier report as `verdict` posts it: its review heading, the head it reviewed, its findings, its closing
    `VERDICT:`, `SATISFIED:`, `Risk:` and any `Logic change:`, `Scope:` and `Rerun:` lines (the last two read after
    the `Head:` line), and the qualifier its `Verifier:` line has after the pass number ('' for
    none). Refused, naming the fix, when `verdict` couldn't post it whole."""
    text = read(report)
    lines = [line.strip() for line in text.splitlines()]
    verdicts = [line for line in lines if line.startswith("VERDICT:")]
    satisfied = [line for line in lines if line.startswith("SATISFIED:")]
    if not satisfied or not verdicts:
        raise Refused(f"{report} has no `VERDICT:` or `SATISFIED:` line: the report is unfinished")
    judgments = [line for line in lines if re.match(r"Risk:[ \t]*\S", line)]
    if not judgments:
        raise Refused(f"{report} has no `Risk: low|high — <reason>` line: the report is unfinished")
    # the head the verifier reviewed, which a push since the review may have moved the PR's head past
    heads = [
        found[1] for line in lines if (found := re.fullmatch(r"Head:[ \t]*([0-9a-fA-F]{40})", line))
    ]
    if not heads:
        raise Refused(f"{report} has no `Head: <sha>` line naming the full commit it reviewed")
    passes = [
        found
        for line in lines
        # free text after the pass number is a qualifier the review's first line carries
        if (
            found := re.fullmatch(
                r"Verifier:[ \t]*(.+?),[ \t]*pass[ \t]+(\d+)\b[ \t]*[:,;]?[ \t]*(.*)", line
            )
        )
    ]
    if not passes:
        raise Refused(f"{report} has no `Verifier: <family>, pass <n>` line")
    counted = COUNTED.fullmatch(verdicts[-1])
    if not counted:
        raise Refused(f"{report}: write the verdict `VERDICT: <n> blocker, <n> major, <n> minor`")
    # a finding whose heading doesn't read as one would be left off the review without a word
    found = findings(text, report)
    tally = tuple(sum(f[1] == kind for f in found) for kind in ("blocker", "major", "minor"))
    if tally != tuple(map(int, counted.groups())):
        raise Refused(
            f"{report}: `{verdicts[-1]}` counts {sum(map(int, counted.groups()))} findings, but {len(found)} "
            f"headings read as one ({tally[0]} blocker, {tally[1]} major, {tally[2]} minor): write each "
            "`### <id> (<blocker|major|minor>) <path>:<line>: <title>`"
        )
    for one in found:
        check_finding(report, int(passes[-1][2]), one)
    check_siblings(report, found, lines)
    if prior_mutants is not None:
        check_mutants(report, found, prior_mutants)
    # the criteria come from the spec before the worker's evidence, so its framing can't narrow the review
    if not criteria(text):
        raise Refused(
            f"{report} has no `## Criteria` section: write, from the spec alone and before reading the worker's "
            "report, the criteria the change must meet, each mapped to a Before merge line and its check "
            "(the verifier role, Criteria first)"
        )
    # a manual line taken on the worker's evidence holds only on a low-risk change; any word but `low` reads as high,
    # as the gate reads it (risk)
    if not re.match(r"low\b", judgments[-1].split(":", 1)[1].strip(), re.IGNORECASE) and (
        taken := [line for line in lines if line.startswith(ACCEPTED)]
    ):
        raise Refused(
            f"{report}: `{judgments[-1]}` with `{taken[0]}`: under a high risk a `Manual:` line is probed by hand, "
            "never accepted on the worker's evidence: run it, or ask for the run in `<report>.question` "
            "(the verifier role, Manual lines)"
        )
    accepted(lines, report)
    # a run not made can't back a satisfied verdict: that ends in a question for the lead's proof run
    if satisfied[-1].lower().split()[1:2] == ["yes"] and any(
        re.match(r"Not run:(?!\s*none\.?\s*$)", line, re.IGNORECASE) for line in lines
    ):
        raise Refused(
            f"{report}: `{satisfied[-1]}` lists a `Not run:` line, so a run it relies on was never made: "
            "end the turn in `<report>.question` (the verifier role, A run the sandbox refuses)"
        )
    # a run not made, as the closing lines keep it (below)
    not_run = [
        line for line in lines if re.match(r"Not run:(?!\s*none\.?\s*$)", line, re.IGNORECASE)
    ]
    # the counts decide (R6): an open blocker or major is unsatisfied, and 0 of both with nothing not run is satisfied, whatever the line says
    if tally[0] or tally[1]:
        satisfied[-1] = "SATISFIED: no"
    elif not not_run:
        satisfied[-1] = "SATISFIED: yes"
    # an unsatisfied pass with nothing found spends a pass on a run the verifier couldn't make: that ends in a question
    if (
        not any(tally)
        and satisfied[-1].lower().split()[1:2] != ["yes"]
        and not any(re.match(r"Not run:.*\bowner action:\s*\S", line) for line in lines)
    ):
        raise Refused(
            f"{report}: `{satisfied[-1]}` with no finding spends a pass on a run the sandbox refused: "
            "end the turn in `<report>.question` (the verifier role, A run the sandbox refuses), or name what "
            "was not run on a `Not run: <step>, owner action: <what>` line"
        )
    family, number, qualifier = passes[-1].groups()
    logic = [line for line in lines if line.startswith(f"{LOGIC}:")]
    # only after the `Head:` line, with the other closing lines: a criteria line saying `Scope: full` is no scope
    last_head = max(
        i for i, line in enumerate(lines) if re.fullmatch(r"Head:[ \t]*[0-9a-fA-F]{40}", line)
    )
    scope = [line for line in lines[last_head:] if re.match(r"Scope:[ \t]*\S", line)]
    # the rerun a fresh session the verifier started pushed, which the gate reads from the posted review (passes)
    reruns_named = [line for line in lines[last_head:] if line.startswith(f"{RERUN_LINE}:")]
    if reruns_named and not re.fullmatch(
        rf"{RERUN_LINE}:[ \t]*[0-9a-fA-F]{{40}}\b.*", reruns_named[-1]
    ):
        raise Refused(
            f"{report}: `{reruns_named[-1]}`: write `{RERUN_LINE}: <commit>`, the full commit of the record branch the"
            " rerun pushed"
        )
    # the candidate record the verifier start wrote beside the report (`<report>.harnesses`), carried into the posted
    # review's closing lines for `verifier.same_family: when_unavailable` (#3132); never read from verifier-authored text
    harnesses_named: list[str] = []
    sidecar = report.with_name(report.name + ".harnesses")
    if sidecar.is_file():
        for line in read(sidecar).splitlines():
            stripped = line.strip()
            if stripped.startswith(f"{HARNESSES_LINE}:"):
                harnesses_named.append(stripped)
                break
    # a `Not run:` line stays in the posted verdict, since the cap decision must not waive a run never made (reviewed)
    closing = [
        verdicts[-1],
        satisfied[-1],
        judgments[-1],
        *logic[-1:],
        *scope[-1:],
        *reruns_named[-1:],
        *harnesses_named[-1:],
        # every step not run, so the gate can tell a pass held only by the owner's own steps (owner_gap)
        *not_run,
    ]
    heading = f"Verifier ({family}), pass {number}"
    return heading, heads[-1].lower(), found, closing, qualifier


def report_check(report: Path, prior: Path | None = None) -> int:
    """Check a verifier report the way `verdict` reads it, posting nothing, so the verifier fixes it before replying.
    With `prior`, the previous pass's report, a delta pass's mutants are checked against its `Mutants:` lines."""
    parse_report(report, mutants_listed([read(prior)]) if prior else None)
    print(f"{report} reads as a verdict")
    return 0


def report_facts(report: Path) -> dict[str, Any]:
    """A verifier report's facts, as `verdict` reads them (parse_report, which refuses an unfinished one): the
    verifier's family, pass and qualifier, the head it reviewed, the tally, whether it is satisfied, the risk and its
    reason, the `Logic change:` and `Scope:` lines, each finding, the `## Criteria` section and each `Accepted on evidence:` line, so
    a flow engine never parses the prose."""
    heading, head, found, closing, qualifier = parse_report(report)
    family, number = PASS.fullmatch(heading).groups()  # type: ignore[union-attr]
    counted = COUNTED.fullmatch(closing[0])
    assert counted  # parse_report refused a report without one
    risk = re.match(r"Risk:[ \t]*(\S+)[ \t]*[—–-]*[ \t]*(.*)", closing[2])
    assert risk  # the same
    logic = [line.partition(":")[2].strip() for line in closing[3:] if line.startswith(f"{LOGIC}:")]
    scope = [line.partition(":")[2].strip() for line in closing[3:] if line.startswith("Scope:")]
    rerun = [
        line.partition(":")[2].split()[0].lower()
        for line in closing[3:]
        if line.startswith(f"{RERUN_LINE}:")
    ]
    harnesses = [
        line.partition(":")[2].strip()
        for line in closing[3:]
        if line.startswith(f"{HARNESSES_LINE}:")
    ]
    text = read(report)
    return {
        "criteria": criteria(text),
        "accepted_on_evidence": [
            {"line": line, "proof": proof}
            for line, proof in accepted([line.strip() for line in text.splitlines()], report)
        ],
        "verifier": {"family": family, "pass": int(number), "qualifier": qualifier},
        "head": head,
        "verdict": dict(
            zip(("blocker", "major", "minor"), map(int, counted.groups()), strict=True)
        ),
        "satisfied": closing[1].lower().split()[1:2] == ["yes"],
        "risk": {"level": risk[1].lower(), "reason": risk[2].strip()},
        "logic_change": logic[0] if logic else None,
        "scope": scope[0] if scope else None,
        "rerun": rerun[0] if rerun else None,
        **({"harnesses": harnesses[0]} if harnesses else {}),
        "findings": [
            dict(zip(("id", "severity", "path", "line", "title", "body"), finding, strict=True))
            for finding in found
        ],
    }


def report_json(report: Path) -> int:
    """`report --json`: the report's facts (report_facts) as one JSON object; an unfinished report is refused as
    `report` refuses it, with its reason and exit 1."""
    print(json.dumps(report_facts(report), indent=2))
    return 0


def _verdict_posted(
    pull: dict[str, Any], head: str, summary: str, comments: list[dict[str, Any]]
) -> bool:
    """Whether an identical verdict (same head, review body and inline findings) is already on `pull`, so a repeated
    `record verdict` posts no duplicate review or threads (#3101)."""
    want = public(summary).replace("\r\n", "\n").strip()
    if not any(
        ((review.get("commit") or {}).get("oid") or "").lower() == head
        and (review.get("body") or "").replace("\r\n", "\n").strip() == want
        for review in (pull.get("reviews") or {}).get("nodes") or []
    ):
        return False
    if not comments:
        return True
    posted = {
        (note.get("body") or "").replace("\r\n", "\n").strip()
        for thread in (pull.get("reviewThreads") or {}).get("nodes") or []
        for note in ((thread.get("comments") or {}).get("nodes") or [])[:1]
    }
    return all(public(note["body"]).replace("\r\n", "\n").strip() in posted for note in comments)


def verdict(pr: int, report: Path) -> int:
    """Post a verifier report as a PR review on the commit it reviewed: one inline comment per finding, at the nearest
    line of the diff when its line is outside it, in the review's body when its file is. Skips posting when an
    identical verdict (same head, review body and inline findings) is already on the PR (#3101)."""
    heading, head, found, closing, qualifier = parse_report(report)
    denied(report.read_text())  # before any read of GitHub, not only at the post
    pull = pull_request(pr)
    if (number := int(PASS.fullmatch(heading)[2])) > 1:  # type: ignore[index]
        check_mutants(report, found, mutants_listed(previous_findings(pull, number - 1)))
    diff = diff_lines(pull["baseRefOid"], head)
    comments, outside = [], []
    for name, severity, path, line, title, body in found:
        said = f"**{heading} · {name}** ({severity}): {title}"
        if not diff.get(path):
            outside.append(f"- {said}, at `{path}:{line}`, a file outside the diff\n\n{body}")
            continue
        last = int(line.rpartition("-")[2])  # a range anchors at its last line
        at = min(diff[path], key=lambda candidate: abs(candidate - last))
        moved = (
            f"At `{path}:{line}`, outside the diff: placed at the nearest diff line.\n\n"
            if at != last
            else ""
        )
        comments.append(
            {"path": path, "line": at, "side": "RIGHT", "body": f"{said}\n\n{moved}{body}"}
        )
    first = f"{heading} on {head[:7]}" + (f": {qualifier}" if qualifier else "") + "."
    text = read(report)
    # the criteria first, as the verifier wrote them before the worker's evidence, and each line taken on that evidence
    taken = [line.strip() for line in text.splitlines() if line.strip().startswith(ACCEPTED)]
    # the verdict lines stay in view, as the gate reads them (passes); the criteria and the rest fold
    summary = fold(
        first,
        "\n".join(closing),
        "\n\n".join(
            [f"## Criteria\n\n{criteria(text)}", *outside, *(["\n".join(taken)] if taken else [])]
        ),
    )
    if _verdict_posted(pull, head, summary, comments):
        print(f"PR #{pr}: identical verdict already on {head[:7]}; nothing posted")
    else:
        post_review(
            pr, {"commit_id": head, "event": "COMMENT", "body": summary, "comments": comments}
        )
    hand_over(pr)
    return 0


def git(*args: str) -> str:
    return subprocess.run(
        ["git", *SIGNING, *args], check=True, capture_output=True, text=True
    ).stdout


LOCAL_CI = ["mise", "run", "check:all"]
# a status description's limit on GitHub, which holds the tree, the commit and the gate command (described)
DESCRIBED = 140


def gate(passed: list[str] | tuple[str, ...] = ()) -> tuple[str, list[str], dict[str, str]]:
    """.gatekeeper.yml's `checks.gate` (default LOCAL_CI): the command as written, its words, and the variables it sets
    in front of them (`GATE_UI_TESTS=0 mise run check:all`). The command alone is the gate: it runs with every name
    `local_ci_env` lists cleared but those it sets, so no host's ambient env changes what it ran. With `passed`, a
    head proof's names (head_proof), each one this process's environment sets is set to that value, over the
    command's own assignment of it, and the command returned names it, so its record and status say so. With
    `gate_steps` (gate_plan), the gate as people read it: `<name>: <command>` for each step, joined by `; `, no words
    (each step runs its own), and the variables every step sets. Under narrowed_to a base in narrowed mode, the
    narrowed gate (narrowed_gate) instead."""
    if (narrow := narrowed_gate(passed)) is not None:
        return narrow
    loop = settings(project()[1])
    if not loop.get("gate_steps"):
        return command_line(loop.get("gate") or shlex.join(LOCAL_CI), "gate", passed)
    plan = gate_plan(passed)
    return (
        "; ".join(f"{step['name']}: {step['command']}" for step in plan),
        [],
        {name: value for step in plan for name, value in step["sets"].items()},
    )


# the name the one step of a gate without `gate_steps` is shown by; it is that gate by its `legacy` flag, never by this
# name, which a project's `gate_steps` may give a step too
WHOLE = "gate"


def gate_plan(
    passed: list[str] | tuple[str, ...] = (), every: bool = False
) -> list[dict[str, Any]]:
    """The gate's steps, in order, each `name`, `command` (as gate() reads one, with `passed`), `words`, `sets` and
    `where` (`any`, or `host`: never run in a cloud session): the base's policy's `gate_steps` (project(), so a PR's own
    edit of its gate is not the one it is gated by), else the one `gate` command as
    the step WHOLE, `any`, flagged `legacy`, which records, publishes and prints as the one gate always did (a plan
    from `gate_steps` is stepped whatever its names or length: its steps are not `legacy`, but for the narrowed run
    below). Each step's pass is recorded and reused by itself, keyed by its tree and command (recorded),
    so a step that passed on a tree anywhere is not run again; a project without `gate_steps` keeps one record. A
    policy setting both is refused, since two sources of the gate would drift. A step `on_demand` marks (#2295) is in
    the plan only with `every` (a lookup of its pass, or run_steps, which says it skipped it) or when ASKED names it:
    the gate's pass never needs it. With ASKED (`--step`), the plan is the steps it names alone. A `gate_steps` whose
    every step is on demand is refused, since its gate would have no step and pass every head with no run. Under
    narrowed_to, where the narrowed gate stands in for the one step without `on_demand` (narrowed_gate, #4060), that
    step is the narrowed gate, flagged `legacy` and keyed as one without `gate_steps` is, so its record is the one
    `land` and the merge queue read (tests_record_words); it keeps the step's `where`."""
    loop = settings(project()[1])
    written = loop.get("gate_steps")
    unkeyed = set(loop.get("select", {}).get("unkeyed", []))
    if not written:
        command, words, sets = gate(passed)
        return [
            {
                "name": WHOLE,
                "command": command,
                "words": words,
                "sets": sets,
                "where": "any",
                "legacy": True,
                "paths": None,
                "setting": None,
                "unkeyed": bool({command, loop.get("gate")} & unkeyed),
                "on_demand": False,
                "select": None,
            }
        ]
    if loop.get("gate"):
        raise Refused(
            f"{source(project()[1])} sets both `checks.gate` and `checks.steps`: keep `checks.steps`, the gate's steps, and"
            " drop `gate`"
        )
    plan = []
    for step in written:
        command, words, sets = command_line(step["command"], f"gate_steps.{step['name']}", passed)
        plan.append(
            {
                "name": step["name"],
                "command": command,
                "words": words,
                "sets": sets,
                "where": step["where"],
                "legacy": False,
                "paths": step.get("paths"),
                "setting": written,
                "unkeyed": bool({step["name"], step["command"], command} & unkeyed),
                "on_demand": bool(step.get("on_demand")),
                "select": step.get("select"),
            }
        )
        if step.get("select"):
            command_line(
                step["select"], f"gate_steps.{step['name']}.select"
            )  # a shell operator is refused here
    if all(step["on_demand"] for step in plan):
        raise Refused(
            f"{source(project()[1])}: every `checks.steps` step sets `on_demand: true`, so the gate would have no step"
            " and pass every head with no run: list the merge check as a step without `on_demand`"
        )
    if (narrowed := narrowed_gate(passed)) is not None:
        command, words, sets = narrowed
        plan = [
            step
            if step["on_demand"]
            else {
                **step,
                "name": WHOLE,
                "command": command,
                "words": words,
                "sets": sets,
                "legacy": True,
                "paths": None,
                "setting": None,
                "select": None,
            }
            for step in plan
        ]
    if asked := ASKED.get():
        return [step for step in plan if step["name"] in asked]
    return [step for step in plan if every or not step["on_demand"]]


def skipped(step: dict[str, Any]) -> str:
    """The line a gate run says for an `on_demand` step it does not run (#2295)."""
    return (
        f"{step['name']}: skipped, on demand (`on_demand: true`): it runs only when named,"
        f" `local-ci --record --step {step['name']}`, and the gate's pass does not need it"
    )


def inputs_key(tree: str, step: dict[str, Any]) -> str | None:
    """A gate step's inputs key on `tree` (#963): a digest of the `gate_steps` setting as read (which holds every
    step's command and `paths`) and the mode, object id and path of each file under the step's `paths` in `tree` (globs
    matched on the full path, case and all, so every host reads the same files), or None, which keys the step on the
    whole tree as #940 did: a step without `paths`, an empty one, one matching no file in `tree`, or a tree git can't
    list. A pass is found by its command (the record's name, recorded) and this key, so any tree with the same key
    reuses it: a change outside the step's paths runs nothing again, while a change to the setting, the command a
    head proof runs (gate) or a file the step reads gives another."""
    globs = step.get("paths")
    if not globs:
        return None
    try:
        listed = git("ls-tree", "-r", "-z", "--full-tree", tree)
    except (subprocess.CalledProcessError, OSError):
        return None
    read = [
        entry
        for entry in listed.split("\0")
        if "\t" in entry
        and any(fnmatch.fnmatchcase(entry.split("\t", 1)[1], glob) for glob in globs)
    ]
    if not read:
        return None
    digest = hashlib.sha256()
    for part in (json.dumps(step["setting"], sort_keys=True), *sorted(read)):
        digest.update(part.encode() + b"\0")
    return digest.hexdigest()


def here(step: dict[str, Any]) -> bool:
    """Whether `step` may run here: a `host` step never runs in a cloud session (in_cloud), a `linux` step only
    where `sys.platform` is Linux (a Linux host or a cloud session), never on macOS."""
    if step["where"] == "linux":
        return sys.platform.startswith("linux")
    return step["where"] != "host" or not in_cloud()


def runs_only(left: list[str]) -> str:
    """`left` steps by the place their `where` limits them to: `a, b runs only on a host (`where: host`)`, one clause per `where`."""
    wheres = {step["name"]: step["where"] for step in gate_plan()}
    places = {"host": "a host", "linux": "Linux"}
    clauses = []
    for where in dict.fromkeys(wheres.get(name, "host") for name in left):
        names = ", ".join(f"`{name}`" for name in left if wheres.get(name, "host") == where)
        clauses.append(f"{names} runs only on {places.get(where, where)} (`where: {where}`)")
    return "; ".join(clauses)


def command_line(
    written: str, key: str, passed: list[str] | tuple[str, ...] = ()
) -> tuple[str, list[str], dict[str, str]]:
    """.gatekeeper.yml's command `key` (`gate`, `pre_land`) as written: its words, and the variables it sets in front of them,
    each of `passed` this process's environment sets taking that value (gate). It runs with no shell, so a shell
    operator (`&&`, `;`, `|`) is refused: the words after it would be arguments, never a command."""
    lexer = shlex.shlex(written, posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    lexer.commenters = ""
    words = list(lexer)
    assigned = len(
        list(
            itertools.takewhile(
                lambda word: re.fullmatch(r"[A-Za-z_]\w*=.*", word, re.DOTALL), words
            )
        )
    )
    if (
        assigned == len(words)
        or any(set(word) <= set("();<>|&") for word in words)
        or re.fullmatch(r"\w*=.*", words[assigned], re.DOTALL)
    ):
        raise Refused(
            f".gatekeeper.yml's `{SAID_AS.get(key, key)}` is {written!r}: variables to set, then one command to run, with no shell operator"
            " (put a chain of checks in one task)"
        )
    sets = {
        name: value
        for name, value in (word.split("=", 1) for word in words[:assigned])
        if name not in GATE_CONTROL_ENV
    }
    if caller := {name: os.environ[name] for name in passed if name in os.environ}:
        sets |= caller
        words = [*(f"{name}={value}" for name, value in sets.items()), *words[assigned:]]
        assigned = len(sets)
    return shlex.join(words), words[assigned:], sets


def refuse_changes() -> None:
    """Refuse a recording run (`local-ci --record`, `affected-tests --record`) on a checkout with changes: it can never
    give the record asked for, so it ends here, naming each changed file, before a detach, a base or plan is read, a
    fetch or any host slot is taken (#3006)."""
    if changes := checkout_state()[1]:
        raise Refused(f"the tree has changes, so the check would not run on the head:\n{changes}")


def heavy(words: list[str], *, check: bool = False, override: str | None = None) -> int:
    """`heavy [--override <reason>] <command> [args...]`: run one command under a host gate slot (heavy_slot) and
    heavy wrapper (run_heavy), exporting SLOT_HELD so nested `heavy` reuses the slot and holding the slot until the
    command's process group exits (job.py). Exits with the command's exit code (128 plus the signal that ended it;
    127 if it can't start). `heavy --plan` prints the host's slot plan; `heavy --check` preflights whether heavy work
    may run on this host (refusing orchestration hosts with `machine_exit` unless `--override <reason>` is passed)."""
    words = list(words)
    plan = False
    while words and words[0] in ("--plan", "--check", "--override"):
        flag = words.pop(0)
        if flag == "--plan":
            plan = True
        elif flag == "--check":
            check = True
        elif flag == "--override":
            if not words:
                raise Refused("heavy --override requires a reason")
            override = words.pop(0)
    if words[:1] == ["--"]:
        words = words[1:]
    if override is not None and not override.strip():
        raise Refused("heavy --override requires a non-empty reason")
    if plan:
        if check or words or override is not None:
            raise Refused(
                "heavy --plan takes no command: it prints the host's slot count and runs nothing"
            )
        print(slot_plan()[1])
        return 0
    if check:
        if words:
            raise Refused("heavy --check takes no command: it preflights the host and runs nothing")
        heavy_wrapper()
        if marked := orchestration_source():
            if override is not None:
                print(
                    f"heavy: orchestration host override: {override.strip()}",
                    file=sys.stderr,
                    flush=True,
                )
                return 0
            print(
                f"heavy: refused on orchestration host ({marked}: capability `{ORCHESTRATION}`); "
                "pass --override <reason> for a one-off run",
                file=sys.stderr,
                flush=True,
            )
            return machine_exit_code()
        return 0
    if not words:
        raise Refused("heavy takes the command to run: `approvals.py heavy <command> [args...]`")
    if rule := host_forbids(words):
        raise Refused(
            f"no gate record for this tree: `{shlex.join(words)}` is on this host's {HOST_COMMANDS} ({rule!r}): "
            "gate it on an allowed host or in claude-cloud"
        )
    if (
        held_slot() is None
        and os.environ.get(HEAVY_ADMITTED) != "1"
        and (marked := orchestration_source())
    ):
        if override is not None:
            print(
                f"heavy: orchestration host override: {override.strip()}",
                file=sys.stderr,
                flush=True,
            )
        else:
            print(
                f"heavy: refused on orchestration host ({marked}: capability `{ORCHESTRATION}`); "
                "pass --override <reason> for a one-off run",
                file=sys.stderr,
                flush=True,
            )
            return machine_exit_code()
    try:
        with heavy_slot(words[0]) as (slot, _waited):
            run_env = {**os.environ, HEAVY_ADMITTED: "1", **({SLOT_HELD: slot} if slot else {})}
            try:
                code = run_heavy(words, env=run_env)[0]
            except OSError as exc:
                print(f"heavy: {words[0]} can't run: {exc}", file=sys.stderr)
                return 127
    except MachineFault as exc:
        print(exc, file=sys.stderr, flush=True)
        return exc.code
    return 128 - code if code < 0 else code


def pr_base_of_head() -> str | None:
    """The base of the open PR whose branch is the checkout's (open_pulls), else None: a detached HEAD, no PR for it
    yet, or a forge that doesn't answer is no PR, and the caller falls back to the default branch."""
    with contextlib.suppress(subprocess.CalledProcessError, OSError, Refused):
        branch = git("branch", "--show-current").strip()
        for pull in open_pulls() if branch else []:
            if pull.get("headRefName") == branch and pull.get("baseRefName"):
                return str(pull["baseRefName"])
    return None


def gate_base_variable(text: str | None = None) -> str:
    """The variable `checks.gate_base` names (of the policy `text`, else the project's), else `GATE_BASE`; refused
    when it is no variable name."""
    text = checks_policy() if text is None else text
    variable = check_setting(text, "gate_base") or "GATE_BASE"
    if not VARIABLE.fullmatch(variable):
        raise Refused(
            f"{POLICY}'s `checks.gate_base` names {variable!r}, which is no variable name"
        )
    return variable


# the narrowed mode (policy.md, `checks.affected`): `checks.affected` is the whole
# narrowed check; without it every gate runs the full check
# the end of a narrowed gate's command (narrowed_gate): `(` is a shell operator command_line refuses, and the command it
# returns is shlex-quoted, so no full gate's command, record or key can ever equal a narrowed one
NARROWED = " (narrowed)"
# the base a narrowed gate selects against, set by narrowed_to; None runs the full gate
NARROW_BASE: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "NARROW_BASE", default=None
)
# the head a narrowed gate is of, set by narrowed_to: a PR's head read from any checkout; None is the checkout itself
NARROW_HEAD: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "NARROW_HEAD", default=None
)
# set by `local-ci --record --rerun` (local_ci): no step's pass is reused (step_pass), here or on origin, since a rerun
# that reused a record would prove only what that record already said
FRESH: contextvars.ContextVar[bool] = contextvars.ContextVar("FRESH", default=False)
# set by `local-ci --record --rerun --no-push`: the rerun's record commit is made and kept as a local branch, not
# pushed (publish), for a CI job whose token can't write: another job, holding no code of the PR, pushes it
KEEP: contextvars.ContextVar[bool] = contextvars.ContextVar("KEEP", default=False)
# set by `local-ci --record --step <name>`: the gate is those named steps alone (gate_plan), an `on_demand` one included,
# and its run is no run of the whole gate, so it writes no `gate` status or event (gate_branch, local_ci)
ASKED: contextvars.ContextVar[tuple[str, ...]] = contextvars.ContextVar("ASKED", default=())
# the line that names a kept record, `<ref> <commit>`, which that job reads
KEPT = "rerun record kept, not pushed: "


def checks_policy() -> str:
    """The policy whose `checks:` the gate's commands come from, as project() reads it; empty without one."""
    return project()[1] or ""


def narrowing(text: str | None = None) -> str | None:
    """`checks.affected`, the narrowed command (of the policy `text`, else checks_policy), or None without one."""
    return check_setting(checks_policy() if text is None else text, "affected_tests")


@contextlib.contextmanager
def narrowed_to(base: str | None, head: str | None = None) -> Any:
    """Within the block, gate() and gate_plan() are the narrowed gate against `base` (narrowed_gate); None: full.
    `head` is the commit the gate is of, when it is not the checkout (a PR's head, from a checkout anywhere)."""
    token, head_token = NARROW_BASE.set(base), NARROW_HEAD.set(head)
    try:
        yield
    finally:
        NARROW_HEAD.reset(head_token)
        NARROW_BASE.reset(token)


def unnarrowed_steps(loop: str | Policy | None) -> list[str]:
    """The names of the `checks.steps` steps that keep the `checks.affected` run from standing in for the gate (#4060):
    every step without `on_demand`, when there are two or more, since the one narrowed run can replace only one step.
    Empty with no `checks.steps` or with exactly one step that is not `on_demand`: an on-demand step is outside the
    gate's pass (gate_plan), so it never blocks narrowing."""
    steps = [
        step["name"] for step in settings(loop).get("gate_steps") or [] if not step.get("on_demand")
    ]
    return steps if len(steps) > 1 else []


def unnarrowed_line() -> str | None:
    """The one line `check setup` and `check build` say when .gatekeeper.yml's `checks.affected` is set but
    `checks.steps` cannot narrow (unnarrowed_steps), else None: the project otherwise learns it from the cost."""
    with contextlib.suppress(Refused, OSError, subprocess.CalledProcessError):
        if narrowing() is not None and (steps := unnarrowed_steps(project()[1])):
            return (
                f"warning: {POLICY} sets `checks.affected` but `checks.steps` has {len(steps)} steps without"
                f" `on_demand` ({', '.join(steps)}), so narrowing is off: `affected-tests --record` records nothing"
                " and the merge queue's floor reruns every PR's tests; keep one step without `on_demand` (the one"
                " the `checks.affected` run replaces) and mark the others `on_demand: true`, or drop `checks.steps`"
            )
    return None


def narrowed_gate(
    passed: list[str] | tuple[str, ...] = (),
) -> tuple[str, list[str], dict[str, str]] | None:
    """Under narrowed_to a base, in narrowed mode (narrowing) and with a gate the narrowed run can stand in for (no
    `checks.steps`, or one step without `on_demand`, which it replaces: unnarrowed_steps, #4060): the `checks.affected`
    command (with `passed`, as gate() reads them), with the `checks.gate_base` variable
    (gate_base_variable) set to the base, as gate() returns a gate; else None. Its command is that variable's
    assignment first, then the rest, then NARROWED, so a record of it is keyed by the command and the base and never
    stands for a full pass. A change .gatekeeper.yml's `select` finds no build input in (selected) runs `affected-tests
    --base <base>` instead, which runs only the checks it touches, and its command names those checks (`select.checks:
    <command>...`, or `none`), so a docs or pack-bump head's record is keyed by what ran."""
    base = NARROW_BASE.get()
    if base is None or unnarrowed_steps(project()[1]):
        return None
    if (written := narrowing()) is None:
        return None
    variable = gate_base_variable()
    cut = selected(base, NARROW_HEAD.get())
    ci_whole = (
        cut is not None and cut[0] and ci_runs_whole_suite(base, NARROW_HEAD.get()) is not None
    )
    if cut is not None and (not cut[0] or ci_whole):
        # no build input changed (select): the run is affected-tests' own cut, keyed by the checks it runs; a whole-suite
        # selection CI runs (#2621) is that cut too, keyed `select.checks: ci`, so its record is the head's tests pass
        said = shlex.join(
            ["select.checks:", *cut[1], *(["ci"] if ci_whole else [])]
            if cut[1] or ci_whole
            else ["select.checks:", "none"]
        )
        words = [
            sys.executable,
            str(Path(__file__).with_name("gatekeeper.py")),
            "affected-tests",
            "--base",
            base,
        ]
        # the env is the command's own assignment, as gate_record reads it back from the key (command_line)
        return f"{variable}={base} {said}{NARROWED}", words, {variable: base}
    _, words, sets = command_line(written, "checks.affected", passed)
    sets = {variable: base, **{name: value for name, value in sets.items() if name != variable}}
    command = shlex.join([*(f"{name}={value}" for name, value in sets.items()), *words])
    return command + NARROWED, words, sets


def narrowed_base(command: str) -> str | None:
    """The base a narrowed gate's command (narrowed_gate) selected against, None for a full gate's command."""
    if not command.endswith(NARROWED):
        return None
    return shlex.split(command[: -len(NARROWED)])[0].split("=", 1)[1]


def selection_base(given: str | None, merge: bool = True) -> str | None:
    """The commit a narrowed run selects against: `given` (`--base`) resolved to its merge base with HEAD, else `git merge-base origin/<base>
    HEAD`, `<base>` being the base of the open PR for the checked-out branch, else the default branch, a shallow clone
    deepened first (deepened). None, with one line saying so, for a `given` git can't resolve (all zeros, the push of
    a new branch)."""
    if given is not None:
        try:
            commit = git("rev-parse", "--verify", "--quiet", f"{given}^{{commit}}").strip()
        except subprocess.CalledProcessError:
            print(f"the base {given} is no commit here", file=sys.stderr)
            return None
        if not merge:  # rerun's red base: the rev as given, for fix_since's own comparison
            return commit
        # the merge base, not the tip: a record is keyed by the base it selected against and the merge queue reads it
        # under the PR's branch point, so `--base origin/main` after main moved must key where the queue looks (#4334)
        try:
            return git("merge-base", commit, "HEAD").strip()
        except subprocess.CalledProcessError:
            return commit
    base = pr_base_of_head() or base_branch(None)
    if base is None:
        raise Refused("no default branch to select the affected tests against: fetch origin")
    with policy_from(base):
        deepened(None)
    try:
        return git("merge-base", f"{forge()}/{base}", "HEAD").strip()
    except subprocess.CalledProcessError as exc:
        raise Refused(
            f"no merge base of {forge()}/{base} and HEAD: fetch {forge()}/{base} deeper"
        ) from exc


# what is non-product by default (overridden by select.build_inputs or a select.checks step's paths): docs, prose,
# an agent's config, vendored skills, the pack's own pin, and the policy file itself (#4244). fnmatch's `*` crosses `/`,
# so `docs/*` is the whole tree under docs.
NON_PRODUCT = ("docs/*", "*.md", ".agents/*", ".claude/*", "apm.yml", "apm.lock.yaml", str(POLICY))


def classify(files: list[str], select: dict[str, Any]) -> tuple[list[str], list[str]]:
    """The narrowed gate's first cut, by .gatekeeper.yml's `select`: the changed `files` that are build inputs, and the
    `checks` commands the rest touch. A file is a build input when it matches `build_inputs`, or matches none of
    NON_PRODUCT, the project's `non_product` globs (#2511) and a check's `paths`: a path whose effect on the build is
    unclear tests. A path in `non_product` (or NON_PRODUCT, including `.gatekeeper.yml`, #4244) is no build input, so a
    docs, config or policy-only diff selects only the checks its files can fail; a path in `build_inputs` or a check's
    `paths` still counts. Without `select` every file is one, as before the setting."""
    if "build_inputs" not in (
        select or {}
    ):  # no declaration: every file tests, as before the setting
        return list(files), []
    checks = select.get("checks", [])
    quiet = (*NON_PRODUCT, *select.get("non_product", []))
    inputs, commands = [], []
    for path in files:
        hit = [
            check["command"]
            for check in checks
            if any(fnmatch.fnmatch(path, g) for g in check["paths"])
        ]
        if any(fnmatch.fnmatch(path, glob) for glob in select["build_inputs"]) or not (
            hit or any(fnmatch.fnmatch(path, glob) for glob in quiet)
        ):
            inputs.append(path)
        commands += [command for command in hit if command not in commands]
    return inputs, commands


def whole_suite_inputs(inputs: list[str], select: dict[str, Any]) -> list[str]:
    """The build inputs among `inputs` the project declares as selecting the whole test root (`select.whole_suite`),
    not the ones its `checks.affected` command narrows (a source dir) or the pack can't judge (classify)."""
    declared = select.get("whole_suite", [])
    return [path for path in inputs if any(fnmatch.fnmatch(path, glob) for glob in declared)]


# `affected-tests --local` sets it, so the run runs a whole-suite selection here though CI runs it, in a child run too
LOCAL_VAR = "AFFECTED_TESTS_LOCAL"


def ci_runs_whole_suite(base: str, head: str | None = None) -> str | None:
    """The first `select.whole_suite` file of the change since `base`, (#2621): the narrowed gate keys its record `select.checks: ... ci` then, and the
    run (non_product_run) runs no test unless `--local` is given: the merge queue or the required check runs the
    whole suite, sharded."""
    cut = selected(base, head)
    if cut is None:
        return None
    select = settings(project()[1]).get("select") or {}
    whole = whole_suite_inputs(cut[0], select)
    return whole[0] if whole else None


def changed_since(base: str, head: str | None = None) -> list[str] | None:
    """The files `head` (else the checkout's HEAD) changes since `base` (a moved file both names), None when git
    can't tell: a diff git can't list, or, for the checkout, uncommitted or untracked changes, which no commit holds."""
    if head is None and checkout_state()[1]:
        return None
    try:
        found = git("diff", "--name-only", "--no-renames", "-z", f"{base}...{head or 'HEAD'}")
    except subprocess.CalledProcessError:
        return None
    return found.split("\0")[:-1]


def selected(base: str, head: str | None = None) -> tuple[list[str], list[str]] | None:
    """classify() of the change from `base` to `head` (else the checkout, changed_since) by .gatekeeper.yml's `select`:
    (its build inputs, the checks the rest touch); None without `select.build_inputs`, under a policy that can't be
    read, or when git can't list the change, since the `checks.affected` command then tests everything it would have."""
    select = None
    with contextlib.suppress(Refused):
        select = settings(project()[1]).get("select")
    if not select or "build_inputs" not in select:
        return None
    files = changed_since(base, head)
    return None if files is None else classify(files, select)


def non_product_run(
    base: str, root: Path, env: dict[str, str], *, list_only: bool = False
) -> int | None:
    """affected-tests' cut by `select` (selected): None when the change since `base` holds a build input, or the cut
    can't tell, so the caller's run goes ahead (the `checks.affected` command, else the full check); else the exit of the `checks` the change touches, each run in
    turn under the gate slot, the first that fails ending the run, 0 when none applies. Under `list_only`, prints each
    selected command on stdout and returns 0 without running anything or taking a slot."""
    if (cut := selected(base)) is None:
        return None
    inputs, commands = cut
    whole = ci_runs_whole_suite(base) if inputs and not os.environ.get(LOCAL_VAR) else None
    if inputs and whole is None:
        print(
            f"affected-tests: build input {inputs[0]}: the cut can't settle it",
            file=sys.stderr,
        )
        return None
    if not commands:
        if whole is not None:
            print(
                f"affected-tests: whole suite selected; CI runs it (build input {whole}; `--local` runs it here)",
                file=sys.stderr,
            )
            return 0
        print("affected-tests: 0 selected: non-product", file=sys.stderr)
        return 0
    budget = 0.0 if list_only else run_budget()
    deadline: float | None = (
        None  # the budget runs from the first check's start, all checks together
    )
    for command in commands:
        rendered, words, sets = command_line(command, "select.checks")
        print(
            f"affected-tests: no build input changed: {shlex.join(words)}",
            file=sys.stderr,
            flush=True,
        )
        if list_only:
            print(rendered)
            continue
        try:
            with heavy_slot("affected-tests") as (slot, _):
                deadline = deadline or time.monotonic() + budget
                code, spent = run_heavy(
                    words,
                    env=env | sets | {SLOT_HELD: slot},
                    budget=max(deadline - time.monotonic(), 0.001),
                    cwd=root,
                )
        except OSError as exc:
            raise Refused(f"`{words[0]}` can't run: {exc}") from None
        if spent is SPENT:
            print(
                f"affected-tests: timed out after `timeouts.run` ({said_span(budget)}) running"
                f" `{shlex.join(words)}`: a timeout, not a check failure; raise `timeouts.run` in"
                " .gatekeeper.yml or fix the check",
                file=sys.stderr,
            )
            return TIMED_OUT
        if code:
            return code
    if whole is not None:  # the checks ran here; the whole suite is CI's
        print(
            f"affected-tests: whole suite selected; CI runs it (build input {whole}; `--local` runs it here)",
            file=sys.stderr,
        )
    return 0


def affected_tests(
    given: str | None = None,
    record: bool = False,
    text: str | None = None,
    list_only: bool = False,
    exact: bool = False,
) -> int:
    """`affected-tests [--base <rev>]`: the worker's test run on a head, from .gatekeeper.yml's `checks.affected`
    command (it selects and runs the tests a change affects against the base it reads from the variable
    `checks.gate_base` names, else `GATE_BASE`). The base is `<rev>`, else the merge base (selection_base). Where it
    can't tell exactly, it runs the narrowest set it can still name (#2217): a `<rev>` git can't resolve (all zeros, a
    new branch) selects against the merge base instead, and a .gatekeeper.yml without `checks.affected` runs its `select`
    cut (non_product_run, whose checks stop at `timeouts.run` together, #2346), then, for a change that cut can't settle, the project's full check, `mise run check`. Zero
    runs only for a change `select` finds only non-product paths in, saying `0 selected: non-product`. Either
    runs under the host gate slot (heavy_slot, run_heavy), as a `local-ci` step does. Its exit passes through: a
    selector that selects nothing exits 0 itself. A run still going at the policy's `timeouts.run` (60 minutes by
    default) is stopped, with its process group, and exits TIMED_OUT (124) with one line naming the budget and the
    selection's size (over_budget): a timeout, never a test's failure. gate_env clears the variable from `land`'s and
    `local-ci`'s environment, apart from a head proof's own `env` names: they set it themselves in narrowed mode
    (narrowed_gate).

    With `record`, a narrowed run is the narrowed gate against that base, run and recorded by local_ci as `local-ci
    --record` runs one (run_local_ci: a clean checkout, a pass recorded by tree and command, pushed as its
    `loop-gate/<tree>-<key>` branch, publish), so its record is the one record kind, read by `gate-record <head> --
    <command>` and by the merge queue's floor (verbs.md, land), and a pass already recorded on the tree
    is reused, not run again (R1). A run with no `checks.affected`, one that fails, the full check and a
    gate whose `checks.steps` hold two or more steps without `on_demand` (unnarrowed_steps: the narrowed gate never
    runs) record nothing: the last says so. A `checks.steps` with one such step records the narrowed run in its place.
    Off by default, as `local-ci` records only with `--record`: a record is a pushed branch, and only
    the worker's final head needs one, not each head the push hook runs.

    `text`, when given, is the .gatekeeper.yml the command and its `checks.gate_base` come from instead of the policy's: a rerun's
    (rerun_tests), the red head's own."""
    if list_only and record:
        raise Refused(
            "`--list` cannot be combined with `--record`: list-only mode runs nothing and writes no record"
        )
    if record:
        refuse_changes()  # whichever path records: narrowed, a fallback's full check or a stepped gate (#3006)
    root = toplevel()
    text = checks_policy() if text is None else text
    written = narrowing(text)
    variable = gate_base_variable(text)
    env = {name: value for name, value in os.environ.items() if name != variable}
    words, sets = [*LOCAL_CI[:-1], "check"], {}
    if (base := selection_base(given, merge=not exact)) is None:
        print(
            f"affected-tests: the base {given} is no commit here: it selects against the merge base",
            file=sys.stderr,
        )
        base = selection_base(None)
    if record and written is not None:
        if steps := unnarrowed_steps(text):
            print(
                f"affected-tests --record: `checks.steps` has {len(steps)} steps without `on_demand`"
                f" ({', '.join(steps)}), which the one narrowed run can't stand in for, so the narrowed gate never"
                " runs: nothing recorded, and `local-ci --record` records the steps",
                file=sys.stderr,
            )
        else:
            with narrowed_to(base):
                return local_ci(None, None, False, None)
    if (code := non_product_run(base, root, env, list_only=list_only)) is not None:
        return code
    if written is None:
        print(
            f"affected-tests: {POLICY} names no `checks.affected` selector, so it can't narrow the change: the"
            " project's full check runs",
            file=sys.stderr,
        )
    else:
        _, words, sets = command_line(written, "checks.affected")
        sets = {
            name: value for name, value in sets.items() if name != variable
        }  # the base is the run's, not the line's
        env[variable] = base
    print(f"affected-tests: {shlex.join(words)}", file=sys.stderr, flush=True)
    if list_only:
        if written is None:
            print(shlex.join(words))
        else:
            print(
                shlex.join(
                    [
                        *(f"{name}={value}" for name, value in sets.items()),
                        f"{variable}={base}",
                        *words,
                    ]
                )
            )
        return 0
    budget = run_budget()
    # ponytail: the pack sees the selection only where it makes it (the whole suite): a project's `checks.affected`
    # command picks its tests internally, so no list-only mode yet (#2445's open question) and no estimate for it
    estimate: float | None = None
    if written is None:
        try:
            shards = shard_count()
        except Refused:
            shards = 1
        estimate, why = read_estimate(root, shards)
        cause = f"{POLICY} names no `checks.affected` selector, so the whole suite"
    else:
        why = "the project's `checks.affected` command picks its tests itself, so the pack has no list to estimate"
    if estimate is None:
        print(
            f"affected-tests: no estimate available ({why}): `timeouts.run` ({said_span(budget)}) is the only limit",
            file=sys.stderr,
        )
    elif estimate > FAIL_FAST_SHARE * budget:
        print(
            f"affected-tests: the estimate {said_span(int(estimate))} is over {FAIL_FAST_SHARE:.0%} of `timeouts.run`"
            f" ({said_span(budget)}): {cause}; raise `timeouts.run`, shard it or narrow the run",
            file=sys.stderr,
        )
        return TIMED_OUT
    else:
        print(
            f"affected-tests: estimate {said_span(int(estimate))} of `timeouts.run` ({said_span(budget)})",
            file=sys.stderr,
        )
    started = time.monotonic()
    try:
        with heavy_slot("affected-tests") as (slot, _):
            started = time.monotonic()
            code, spent = run_heavy(
                words, env=env | sets | {SLOT_HELD: slot}, budget=budget, cwd=root
            )
    except OSError as exc:
        raise Refused(f"`{words[0]}` can't run: {exc}") from None
    if estimate is not None:  # no estimate, nothing to compare, and no file to dirty a checkout
        note_run(root, estimate, time.monotonic() - started, code)
    if spent is SPENT:
        print(
            over_budget(
                budget, root, base if written is not None else None, "no `checks.affected`"
            ),
            file=sys.stderr,
        )
    return code


# the per-test durations the nightly records (`durations --record`), the file `shards --durations` reads, and the
# estimate beside the actual time of each gate run (#2445); under the working tree's `.qualify/`, scratch the repos ignore
DURATIONS_FILE = Path(".qualify/durations.json")
GATE_RUNS_FILE = Path(".qualify/gate-runs.jsonl")
SETUP_FILE = Path(".qualify/setup-seconds")
FAIL_FAST_SHARE = (
    0.8  # the share of `timeouts.run` an estimate may take: runner speed varies from run to run
)
DRIFT_SHARE = 0.25  # how far the actual time may be from its estimate before the nightly report flags it (a start)
DURATION_LINE = re.compile(r"^\s*([\d.]+)s\s+(?:setup|call|teardown)\s+(\S+)", re.MULTILINE)
# a line of the nightly's own durations log (tools/test_map_plugin.py): the node id is the rest of the line, spaces included
TEST_LINE = re.compile(r"^\s*([\d.]+)s\s+(?:setup|call|teardown)\s+(.+?)\s*$", re.MULTILINE)
SLOWEST = 10  # the files and tests `durations --check` lists as the slowest
# a line of the durations log naming a test the budgets exempt: the project's runner writes it, by its own rule (#4087)
EXEMPT_LINE = re.compile(r"^budget-exempt\s+(.+?)\s*$", re.MULTILINE)


def durations_path(root: Path) -> Path:
    """The durations file of the project at `root`: `GATE_DURATIONS`, else `.qualify/durations.json`."""
    return Path(os.environ.get("GATE_DURATIONS") or root / DURATIONS_FILE)


def parse_durations(text: str) -> dict[str, float]:
    """Seconds per test file from a JUnit XML (`testcase` times, by its `file`, else its classname's module) or from
    `pytest --durations=0` output (setup, call and teardown lines, by the node id's file): the JSON `shards
    --durations` reads."""
    found: dict[str, float] = {}
    if text.lstrip().startswith("<"):
        for case in ET.fromstring(text).iter("testcase"):
            file = case.get("file")
            if not file:
                parts = (case.get("classname") or "").split(".")
                while parts and parts[-1][:1].isupper():
                    parts.pop()  # a test class, not a module
                file = "/".join(parts) + ".py" if parts else ""
            if file:
                found[file] = found.get(file, 0.0) + float(case.get("time") or 0)
    else:
        for seconds, node in DURATION_LINE.findall(text):
            file = node.split("::")[0]
            if not file:  # a nested pytest run's `::test` line: no file of this run
                continue
            found[file] = found.get(file, 0.0) + float(seconds)
    return {file: round(seconds, 3) for file, seconds in found.items()}


def parse_test_durations(text: str) -> dict[str, float]:
    """Seconds per test node id (its setup, call and teardown together) from `pytest --durations=0` lines or a JUnit XML:
    `durations --record --tests-out` writes it beside the per-file file, which `durations --check` reads (#1400)."""
    found: dict[str, float] = {}
    if text.lstrip().startswith("<"):
        for case in ET.fromstring(text).iter("testcase"):
            file = case.get("file") or "/".join((case.get("classname") or "").split(".")) + ".py"
            node = f"{file}::{case.get('name')}"
            found[node] = found.get(node, 0.0) + float(case.get("time") or 0)
    else:
        for seconds, node in TEST_LINE.findall(text):
            if node.split("::")[0] and "::" in node:
                found[node] = found.get(node, 0.0) + float(seconds)
    return {node: round(seconds, 3) for node, seconds in found.items()}


def exempt_path(files: str | Path) -> Path:
    """The seconds of each exempt test, which `durations --record` writes beside its per-file `--out` file and `--check`
    reads beside the file it checks, with or without `--tests`: `durations.json` -> `durations.exempt.json`."""
    files = Path(files)
    return files.with_name(f"{files.stem}.exempt.json")


def budget_problems(
    files: dict[str, float],
    tests: dict[str, float],
    file_budget: int | None,
    test_budget: int | None,
) -> list[str]:
    """One line for each test file whose total time is over `file_budget` and each test over `test_budget` (seconds; None:
    no budget set), naming the file, the test, its time and the budget; the slowest first."""
    out = []
    if file_budget is not None:
        for file, seconds in sorted(files.items(), key=lambda kv: -kv[1]):
            if seconds > file_budget:
                out.append(
                    f"durations: file {file} took {seconds:.1f}s, over its budget of {file_budget}s"
                    f" (`timeouts.file_budget`)"
                )
    if test_budget is not None:
        for node, seconds in sorted(tests.items(), key=lambda kv: -kv[1]):
            if seconds > test_budget:
                out.append(
                    f"durations: test {node} (file {node.split('::')[0]}) took {seconds:.1f}s, over its budget of"
                    f" {test_budget}s (`timeouts.test_budget`)"
                )
    return out


def durations_check(root: Path, files_path: str, tests_path: str | None) -> int:
    """`durations --check <durations.json> [--tests <durations-tests.json>]`: print the slowest files and tests, then fail
    (exit 1) with one line for each file or test over the policy's `timeouts.file_budget` or `timeouts.test_budget`. A
    test listed beside the per-file file (exempt_path) is listed among the slowest but judged by neither budget: its
    recorded time leaves its file's total too, so the file budget holds without `--tests` (#4087)."""
    try:
        files = {k: float(v) for k, v in json.loads(Path(files_path).read_text()).items()}
        tests = (
            {k: float(v) for k, v in json.loads(Path(tests_path).read_text()).items()}
            if tests_path
            else {}
        )
        listed = exempt_path(files_path)
        exempt = (
            {k: float(v) for k, v in json.loads(listed.read_text()).items()}
            if listed.exists()
            else {}
        )
    except (OSError, ValueError, AttributeError, TypeError) as error:
        print(f"durations: can't read the durations: {error}", file=sys.stderr)
        return 1
    limits = timeouts(tree_policy(root))
    print(f"durations: the {SLOWEST} slowest of {len(files)} test files:")
    for file, seconds in sorted(files.items(), key=lambda kv: -kv[1])[:SLOWEST]:
        print(f"  {seconds:8.1f}s  {file}")
    if tests:
        print(f"durations: the {SLOWEST} slowest of {len(tests)} tests:")
        for node, seconds in sorted(tests.items(), key=lambda kv: -kv[1])[:SLOWEST]:
            print(f"  {seconds:8.1f}s  {node}")
    budgets = (limits.get("file_budget"), limits.get("test_budget"))
    if budgets == (None, None):
        print(
            "durations: no `timeouts.file_budget` or `timeouts.test_budget` is set: nothing to check"
        )
        return 0
    if exempt:
        print(
            f"durations: {len(exempt)} tests the runner exempts from the budgets ({listed.name}), judged by neither"
        )
    judged = {node: seconds for node, seconds in tests.items() if node not in exempt}
    fast = dict(files)
    for node, seconds in exempt.items():
        file = node.split("::")[0]
        if file in fast:
            fast[file] = round(fast[file] - seconds, 3)
    found = budget_problems(fast, judged, *budgets)
    if found:
        print("\n".join(found))
        return 1
    print("durations: every file and test is within its budget")
    return 0


def estimate_seconds(
    items: Sequence[str],
    durations: dict[str, float],
    workers: int = 1,
    setup: float = 0.0,
    shards: int = 1,
) -> float | None:
    """The expected run time of `items`: their recorded seconds (an unrecorded one at the mean of the recorded) over
    `workers`, the longest shard's when `shards` splits them (shard_selections), plus the measured fixed `setup`
    (install, collection). None with no recorded duration to go on."""
    chosen = list(dict.fromkeys(items))
    known = {item: durations[item] for item in chosen if item in durations}
    if not known:
        return None
    mean = sum(known.values()) / len(known)
    held = shard_selections(chosen, chosen, shards, known, whole=True) if shards > 1 else [chosen]
    longest = max(sum(known.get(item, mean) for item in group) for group in held)
    return longest / max(workers, 1) + setup


def read_estimate(root: Path, shards: int) -> tuple[float | None, str]:
    """The whole suite's estimate from the recorded durations, else None with why there is none."""
    path = durations_path(root)
    try:
        durations = {k: float(v) for k, v in json.loads(path.read_text()).items()}
    except (OSError, ValueError, AttributeError, TypeError):
        return None, f"no recorded durations at {path.name}: the nightly has not recorded any"
    try:
        workers = int(os.environ.get("GATE_WORKERS", "1"))
    except ValueError:
        workers = 1
    try:
        setup = float(os.environ.get("GATE_SETUP_SECONDS") or (root / SETUP_FILE).read_text())
    except (OSError, ValueError):
        setup = 0.0
    # a test file deleted since the nightly recorded it is no part of the run: a stale file must not over-estimate
    durations = {
        item: secs for item, secs in durations.items() if (root / item.split("::")[0]).exists()
    }
    found = estimate_seconds(list(durations), durations, workers, setup, shards)
    return found, "no recorded durations" if found is None else ""


def note_run(root: Path, estimate: float | None, actual: float, code: int) -> None:
    """Append the gate run's estimate beside its actual time to `.qualify/gate-runs.jsonl`, for the nightly report."""
    path = root / GATE_RUNS_FILE
    with contextlib.suppress(OSError):
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a") as out:
            line = {
                "at": int(time.time()),
                "estimate": estimate,
                "actual": round(actual, 2),
                "exit": code,
            }
            out.write(json.dumps(line) + "\n")


def drift_lines(root: Path, share: float = DRIFT_SHARE) -> list[str]:
    """One line for each recorded gate run whose actual time is over `share` away from its estimate."""
    try:
        rows = [
            json.loads(line) for line in (root / GATE_RUNS_FILE).read_text().splitlines() if line
        ]
    except (OSError, ValueError):
        return []
    return [
        f"drift: a gate run at {row['at']} took {said_span(int(row['actual']))} against an estimate of"
        f" {said_span(int(row['estimate']))} ({(row['actual'] - row['estimate']) / row['estimate']:+.0%}): the durations"
        " file is stale or the setup figure is wrong"
        for row in rows
        if row.get("estimate") and abs(row["actual"] - row["estimate"]) / row["estimate"] > share
    ]


def durations_verb(
    record: str | None,
    out: str | None,
    setup: float | None,
    report: bool,
    check: str | None = None,
    tests: str | None = None,
    tests_out: str | None = None,
) -> int:
    """`durations --record <junit.xml | durations.txt> [--out <file>] [--setup <seconds>]` turns one run's JUnit XML or
    `--durations=0` output into the durations file `shards --durations` and `affected-tests` read; `--report` prints a
    line for each recorded gate run whose time is far from its estimate (the nightly report). `--tests-out <file>` also
    writes each test's time (parse_test_durations); the tests a `budget-exempt <node id>` line of the log names go, with
    their seconds, to exempt_path beside the per-file file (none: no file); `--check <durations.json> [--tests <file>]` is durations_check (#1400)."""
    root = toplevel()
    if check:
        return durations_check(root, check, tests)
    if record:
        found = parse_durations(Path(record).read_text())
        if not found:
            print(f"durations: no test times in {record}", file=sys.stderr)
            return 1
        target = Path(out) if out else durations_path(root)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(found, indent=1, sort_keys=True) + "\n")
        per_test = parse_test_durations(Path(record).read_text())
        if tests_out:
            Path(tests_out).parent.mkdir(parents=True, exist_ok=True)
            Path(tests_out).write_text(json.dumps(per_test, indent=1, sort_keys=True) + "\n")
        exempt = {
            node: per_test.get(node, 0.0)
            for node in sorted(set(EXEMPT_LINE.findall(Path(record).read_text())))
        }
        if exempt:
            exempt_path(target).write_text(json.dumps(exempt, indent=1) + "\n")
        else:  # a list an earlier record left exempts nothing this log no longer names
            exempt_path(target).unlink(missing_ok=True)
        if setup is not None:
            (root / SETUP_FILE).parent.mkdir(parents=True, exist_ok=True)
            (root / SETUP_FILE).write_text(f"{setup}\n")
        print(f"durations: {len(found)} test files, {sum(found.values()):.0f} seconds, in {target}")
    if report or not record:
        lines = drift_lines(root)
        print(
            "\n".join(lines)
            if lines
            else "durations: every recorded estimate is near its run's time"
        )
    return 0


def run_budget() -> int:
    """`timeouts.run` in seconds for a selection run: the default where the policy can't be read, with one line saying
    so, since `affected-tests` ran before it read any policy and a project without the block must keep running it."""
    try:
        return timeouts(project()[1])["run"]
    except Refused as refusal:
        fallback = timeouts(None)["run"]
        print(
            f"affected-tests: the policy can't be read ({refusal}), so the run's budget is the default"
            f" {said_span(fallback)}",
            file=sys.stderr,
        )
        return fallback


def over_budget(
    budget: int, root: Path, base: str | None, whole: str = "no `checks.affected`"
) -> str:
    """The one line of a selection run stopped at `timeouts.run`: the budget, the selection's size as far as the verb
    knows it (the whole suite, its cause named by `whole`: a .gatekeeper.yml with no `checks.affected`
    (#2361); else unknown, since the project's own command selects, with the
    count of files the change touches against `base`, the selector's input), and that it ran unsharded: this verb runs
    the project's one command, so with `select.shards` above 1 the line names the `shards` verb that splits a selection
    (#2229)."""
    if base is None:
        size = f"the whole suite ({whole})"
    else:
        try:
            count = str(len(git("-C", str(root), "diff", "--name-only", base, "HEAD").split()))
        except subprocess.CalledProcessError:
            count = "an unknown number of"
        size = (
            f"a selection of unknown size ({count} changed file{'' if count == '1' else 's'} against"
            f" {base[:12]})"
        )
    try:
        shards = shard_count()
    except Refused:
        shards = 1
    unsharded = (
        "unsharded (no `select.shards`)"
        if shards == 1
        else f"unsharded (`select.shards` is {shards}: split the selection with `approvals.py shards`)"
    )
    return (
        f"affected-tests: timed out after `timeouts.run` ({said_span(budget)}) running {size}, {unsharded}: a"
        f" timeout, not a test failure; raise `timeouts.run` in .gatekeeper.yml or narrow the run"
    )


def shard_count() -> int:
    """`select.shards` from .gatekeeper.yml: how many shards a whole-suite selection splits into; 1 when absent. A value
    below 1 is refused, since there is no run with no shard."""
    count = settings(project()[1]).get("select", {}).get("shards", 1)
    if count < 1:  # the schema has refused a value that is no whole number
        raise Refused(f".gatekeeper.yml's select.shards must be at least 1, not {count}")
    return count


def shard_selections(
    selection: list[str],
    suite: list[str],
    count: int,
    durations: dict[str, float] | None = None,
    whole: bool = False,
    limit: float | None = None,
) -> list[list[str]]:
    """`selection` (items of `suite`, one test target each) as `count` disjoint shards whose union is the selection,
    balanced by `durations` (seconds per item, from the last full run): each item, longest first, goes to the
    shard with the least time so far; an item with no recorded duration counts as the mean of the recorded ones (all
    equal, so an even split by count, with none recorded), so it still lands in exactly one shard. Only a whole-suite
    selection splits: `whole` (a build input changed, or the nightly), one over half of `suite`, or one whose estimate (the
    sum of its items' seconds, an unrecorded item at the mean; 0 with no durations) is over `limit` (`timeouts.run`,
    in seconds). A narrow selection (none of those), `count` 1 or less, or an empty one is returned as the one selection, unchanged. `count` is capped at the number of
    items, so no shard is empty. Each shard keeps the selection's order."""
    chosen = list(dict.fromkeys(selection))
    if count <= 1 or not chosen:
        return [selection]
    known = {item: durations[item] for item in chosen if durations and item in durations}
    fallback = sum(known.values()) / len(known) if known else 1.0
    estimate = sum(known.get(item, fallback) for item in chosen) if known else 0.0
    over = limit is not None and estimate > limit
    if not (whole or over or len(chosen) * 2 > len(set(suite))):
        return [selection]
    count = min(count, len(chosen))
    load, shards = [0.0] * count, [[] for _ in range(count)]
    order = sorted(range(len(chosen)), key=lambda i: (-known.get(chosen[i], fallback), i))
    for at in order:
        lightest = min(range(count), key=lambda shard: (load[shard], shard))
        shards[lightest].append(at)
        load[lightest] += known.get(chosen[at], fallback)
    return [[chosen[at] for at in sorted(held)] for held in shards]


def shard_command(command: str, shard: int, count: int, items: list[str]) -> str:
    """The command a shard's pass is recorded under: `command` with `GATE_SHARD=<shard>/<count>:<digest of the
    shard's items>` set in front, so R1's record (record_name: tree and command) holds one pass per shard, and a
    shard whose selection changed is another record. A single shard is keyed the same way, by its items: a run of some
    of the tests must never stand on record for the command's full run."""
    return f"GATE_SHARD={shard_key(shard, count, items)} {command}"


def shard_key(shard: int, count: int, items: list[str]) -> str:
    """`<shard>/<count>:<digest of the shard's items>`: the value of `GATE_SHARD` that a shard's record names (its
    env) and its command sets, so a split that changed (new durations, a changed suite) is another record."""
    return f"{shard}/{count}:{hashlib.sha256(chr(10).join(items).encode()).hexdigest()[:12]}"


def sharded(args: argparse.Namespace) -> int:
    """`shards --suite <file> [--selection <file>] [--whole] [--durations <file>]` prints the selection (default: the
    whole suite) split by `select.shards` (shard_count, shard_selections). With one shard it prints the selection as it
    is; with more it prints, for each shard, a `# shard i/n <key>` line and its items. `--durations` is a JSON file of
    seconds per item; one that is missing or unreadable is said on stderr, and the split is even by count. A count
    above the number of items is capped at it, said on stderr.

    `--command <cmd>` names the check the shards run. With `--passed <head>` it prints, for each shard (gate_record),
    the record branch found or the line `no record of ...: run it`, and exits 0 when every shard has a pass of the
    command on <head>'s tree (origin's record), else 1. With `--record <head> --shard <i>` it runs shard <i>: `<cmd>`
    with the shard's items as its last arguments and `GATE_SHARD` set to the shard's key (shard_key), under the host
    gate slot, in this checkout, which must be at <head>; on exit 0 it pushes R1's record of that run (push_record,
    keyed by the tree and the shard's command, the env `GATE_SHARD`) and exits 0, else it records nothing and exits
    with the command's exit."""
    suite = Path(args.suite).read_text().split()
    selection = Path(args.selection).read_text().split() if args.selection else suite
    durations: dict[str, float] | None = None
    if args.durations:
        try:
            durations = {
                k: float(v) for k, v in json.loads(Path(args.durations).read_text()).items()
            }
        except (OSError, ValueError, AttributeError, TypeError) as exc:
            print(
                f"shards: no durations from {args.durations} ({exc}): even split by count",
                file=sys.stderr,
            )
    wanted = shard_count()
    shards = shard_selections(
        selection,
        suite,
        wanted,
        durations,
        args.whole or not args.selection,
        timeouts(project()[1])["run"],
    )
    if 1 < len(shards) < wanted:
        print(
            f"shards: {wanted} shards asked, but {len(shards)} items: {len(shards)} shards",
            file=sys.stderr,
        )
    if (args.passed or args.record) and not args.gate_command:
        raise Refused("shards --passed and --record take the --command whose shards they read")
    if args.passed:
        missing = sum(
            gate_record(
                args.passed, shlex.split(shard_command(args.gate_command, at, len(shards), items))
            )
            != 0
            for at, items in enumerate(shards, 1)
        )
        return 1 if missing else 0
    if args.record:
        return record_shard(args.record, args.shard, shards, args.gate_command)
    if len(shards) == 1:
        print("\n".join(shards[0]))
        return 0
    for at, items in enumerate(shards, 1):
        print(f"# shard {at}/{len(shards)} {shard_command('', at, len(shards), items).strip()}")
        print("\n".join(items))
    return 0


def record_shard(head: str, shard: int | None, shards: list[list[str]], command: str) -> int:
    """`shards --record <head> --shard <i>`: run shard <i> of `shards` and, when it passes, push R1's record of it
    (see sharded), under the guards `local-ci --record` has (run_local_ci): the checkout must be at `head` and clean
    before the run (checkout_state), and a run that changes it, or moves HEAD (head_moved), records nothing. `command`
    is read as .gatekeeper.yml's gate is (command_line: variables to set, then one command), and runs in gate_env's
    environment, with the variables it sets and `GATE_SHARD`, so the record's env is what `--passed` keys it by."""
    if shard is None or not 1 <= shard <= len(shards):
        raise Refused(f"shards --record takes --shard 1 to {len(shards)}")
    before = checkout_state()
    try:
        at_head = before[0] == git("rev-parse", "--verify", f"{head}^{{commit}}").strip()
    except subprocess.CalledProcessError:  # a head this clone has no commit for
        at_head = False
    if not at_head:
        raise Refused(f"shards --record runs on {head}: this checkout is at another commit")
    if before[1]:
        raise Refused(f"the tree has changes, so the check would not run on the head:\n{before[1]}")
    tree = git("rev-parse", "HEAD^{tree}").strip()
    items = shards[shard - 1]
    keyed = shard_command(command, shard, len(shards), items)
    recorded, words, env = command_line(
        keyed, "shards --command"
    )  # `recorded`: the form `gate()` records
    words = [*words, *items]
    try:
        with heavy_slot("shards") as (slot, waited):
            began = time.monotonic()
            code = run_heavy(
                words, env=gate_env({"sets": env}) | {SLOT_HELD: slot}, cwd=toplevel()
            )[0]
    except OSError as exc:
        raise Refused(f"`{words[0]}` can't run: {exc}") from None
    if code != 0:
        print(f"shard {shard}/{len(shards)} exited {code}: nothing recorded")
        return code
    now_state = checkout_state()
    if moved := head_moved(
        before[0], tree, now_state[0], git("rev-parse", "HEAD^{tree}").strip()
    ) or ("" if now_state == before else now_state[1]):
        raise Refused(
            f"the shard changed the checkout, so it did not run on the head as pushed:\n{moved}"
        )
    ref = push_record(
        {
            "head": before[0],
            "tree": tree,
            "command": recorded,
            "exit": 0,
            "env": env,
            "time": now(),
            "seconds": round(time.monotonic() - began),
            "slot_wait_seconds": waited,
        }
    )
    print(f"shard {shard}/{len(shards)} passed: published in origin as the record branch {ref}")
    return 0


# the subject of a queue's merge commit for one PR: Mergify's batch draft (`Merge of PR <n>`) and GitHub's merge queue
# with the merge method (`Merge pull request #<n> from …`)
QUEUE_MERGE = re.compile(r"Merge (?:of PR |pull request #)(\d+)\b")
# the subject of a squash queue's commit for one PR: GitHub's squash title, `<PR title> (#<n>)`
QUEUE_SQUASH = re.compile(r"\(#(\d+)\)$")


class QueuePull(NamedTuple):
    """One PR of a queue's batch: `#<n>` (else its merge commit's first 12), its branch point (the merge base of the
    merge commit's parents) and its head (the merge commit's second parent)."""

    name: str
    point: str
    head: str


def queue_say(line: str) -> None:
    print(f"queue-select: {line}", file=sys.stderr)


def queue_pulls(base: str) -> list[QueuePull] | str:
    """Each PR of the batch checked out at HEAD, from its first-parent commits on `base..HEAD`, one commit per PR: a
    merge commit whose second parent is the PR's head, or a squash queue's one-parent commit (queue_squashed); else why
    `base..HEAD` doesn't split into PRs (a rebase queue, or a squash whose PR's head it can't confirm)."""

    def soft(*args: str) -> str | None:
        try:
            return git(*args).strip()
        except subprocess.CalledProcessError:
            return None

    commits = (soft("rev-list", "--first-parent", "--reverse", f"{base}..HEAD") or "").split()
    if not commits:
        return f"no commits on {base}..HEAD"
    pulls = []
    for commit in commits:
        parents = (soft("rev-list", "--parents", "-n1", commit) or "").split()[1:]
        if len(parents) == 1:
            if isinstance(pull := queue_squashed(commit, parents[0]), str):
                return pull
            pulls.append(pull)
            continue
        if len(parents) != 2:
            return f"{commit[:12]} is not a merge of one PR onto the batch"
        if (point := soft("merge-base", *parents)) is None:
            return f"{commit[:12]}'s parents have no merge base"
        number = QUEUE_MERGE.match(soft("log", "-1", "--format=%s", commit) or "")
        pulls.append(QueuePull(f"#{number[1]}" if number else commit[:12], point, parents[1]))
    return pulls


def queue_squashed(commit: str, parent: str) -> QueuePull | str:
    """The PR a squash queue's one-parent `commit` (on `parent`) lands: the one its subject ends `(#<n>)` with
    (QUEUE_SQUASH), its head fetched from the forge's `refs/pull/<n>/head` and its branch point that head's merge base
    with `parent`; else why not. The head counts only when merging it onto `parent` makes `commit`'s tree exactly (git
    merge-tree), as a merge queue's merge commit would hold it, so a record on that head is of the change the queue
    landed: a head pushed since, a squash with other content or a merge that conflicts reads no record. A rebase
    queue's commits carry no `(#<n>)` (one PR may be several of them), so no PR's record is read there."""
    subject = git("log", "-1", "--format=%s", commit).strip()
    if (number := QUEUE_SQUASH.search(subject)) is None:
        return (
            f"{commit[:12]} is neither a merge of one PR onto the batch nor a squash naming its PR `(#<n>)`"
            " (a rebase queue's commits never split into PRs, so no PR's record is read there)"
        )
    name = f"#{number[1]}"
    try:
        git("fetch", "-q", "--no-tags", forge(), f"refs/pull/{number[1]}/head")
        head = git("rev-parse", "FETCH_HEAD").strip()  # alone: FETCH_HEAD names the one ref fetched
        if (
            head == commit
        ):  # a PR's own head is the change under test, not a squash of it that landed
            return f"{commit[:12]} is PR {name}'s own head, not a squash of it onto {parent[:12]}"
        point = git("merge-base", parent, head).strip()
        merged = git("merge-tree", "--write-tree", parent, head).split()[0]  # exit 1 on a conflict
        tree = git("rev-parse", f"{commit}^{{tree}}").strip()
    except (subprocess.CalledProcessError, OSError, IndexError) as exc:
        why = getattr(exc, "stderr", "") or exc
        return f"{commit[:12]}: PR {name}'s head can't be merged onto {parent[:12]} here ({str(why).strip()[:200]})"
    if merged != tree:
        return (
            f"{commit[:12]} is not PR {name}'s head {head[:12]} merged onto {parent[:12]} (tree {tree[:12]}, the merge"
            f" makes {merged[:12]}): the head moved or the squash holds other changes"
        )
    return QueuePull(name, point, head)


# the words queue_recorded's reason holds when origin could not be read, as opposed to holding no record (#4340)
UNREADABLE = "could not be read"


def queue_recorded(head: str, point: str) -> tuple[bool, str]:
    """Whether origin holds the pass record of .gatekeeper.yml's `checks.affected` command on `head`'s tree, narrowed against
    `point` (the PR's branch point, the merge base `affected-tests --record` selects against), read as `gate-record
    <head> -- <that command>` reads it (tests_record_words: one key builder for land and the queue); and why. No record
    in origin is no record, so the PR's own tests run; a record that exists but could not be read (a failed fetch, an
    error) says UNREADABLE in its reason, which queue_select refuses rather than hides behind the floor (#4340)."""
    said = io.StringIO()
    try:
        if narrowing() is None:
            return (
                False,
                ".gatekeeper.yml has no `checks.affected`, so no record of a PR's tests exists",
            )
        if (words := tests_record_words(point, head)) is None:
            return False, (
                "the gate's `checks.steps` hold two or more steps without `on_demand`, so the `checks.affected`"
                " command never runs as the gate"
            )
        with contextlib.redirect_stdout(said):
            code = gate_record(head, words)
    except Exception as exc:  # noqa: BLE001
        return False, f"the record {UNREADABLE}: {exc}"
    full = " ".join(said.getvalue().split())
    # detect on the whole line: a long narrowed command pushes UNREADABLE past the display limit (#4340)
    if code != 0 and UNREADABLE in full:
        return False, f"the record {UNREADABLE}: {full}"[:300]
    line = full[:300]
    if code != 0 and (found := queue_other_keys(head, words)):
        wanted, others = found
        line += (
            f" -- BUT origin holds a record of this tree under another key: {others} (looked for {wanted}): the gate"
            " ran another base or another command (#4334)"
        )
    return code == 0, line


def queue_other_keys(head: str, words: list[str]) -> tuple[str, str] | None:
    """(the record name `words` asks for, the records origin holds on `head`'s tree under any other name), for
    queue_recorded to say when it finds none; None where there is none or origin can't be read. Names are compared
    across both ref forms (record_listing), so a record at the asked name is never reported as another."""
    try:
        if (held := tree_of(head)) is None:
            return None
        wanted = record_name(held, shlex.join(words[:-1]) + NARROWED)
        others = [ref for _, ref in record_listing(f"{held}-*") if not ref.endswith(f"/{wanted}")]
    except (subprocess.CalledProcessError, OSError):
        return None
    return (wanted, ", ".join(others)) if others else None


def queue_unkeyed() -> list[str]:
    """The commands of the gate's steps .gatekeeper.yml's `select.unkeyed` lists (gate_plan): their pass is never
    reused, so every batch runs them."""
    return [step["command"] for step in gate_plan() if step["unkeyed"]]


def queue_refusal(selected: bool, missing: list[QueuePull], split: str | None = None) -> str | None:
    """Why a batch that would run nothing (`selected` false: no unkeyed check, no test) may not merge, else None: a
    PR with no record (or, where the commits don't split into PRs (`split`), no record readable at all) means a merge
    with neither a queue run that ran its selection nor a record per PR (R6)."""
    if selected:
        return None
    if split is not None:
        return f"nothing to run, and no PR's record can be read since the commits don't split into PRs ({split})"
    if missing:
        names = ", ".join(pull.name for pull in missing)
        return f"nothing to run, and {names} has no record for its head's tree: no test of it ran"
    return None


def queue_select(
    base: str,
    record: Callable[[str, str], tuple[bool, str]] | None = None,
    unkeyed: Callable[[], list[str]] | None = None,
) -> int:
    """`queue-select [<base>]`: what a merge queue's batch check runs on the batch checked out at HEAD (R6), one shell
    command per line on stdout, each to pass: the `select.unkeyed` checks, then the floor, `affected-tests --base
    <point>` for each PR with no record of its `checks.affected` run (queue_recorded) at that PR's branch point. A PR
    with a record runs nothing: its own tests passed on its head. A PR is a queue's merge commit or a squash queue's
    commit (queue_pulls); where the commits don't split into PRs (a rebase queue, a squash its PR's head doesn't make),
    the batch's `affected-tests --base <base>`. The floor prints with or without a `checks.affected`: without one,
    `affected-tests` runs .gatekeeper.yml's `select` cut, then the project's full check, the narrowest set it can name
    (#2143 D2, #2362). Refused (exit 1, queue_refusal) when there is nothing to run while a PR has no record; nothing
    to run with a record for every PR passes and says so. A record that exists but could not be read (UNREADABLE) is
    refused too, exit 1 with `ERROR:` lines and a `::error` annotation, never the floor in its place (#4340). Each step's reason goes to stderr, prefixed `queue-select:`.

    ponytail: a floor runs in the batch's checkout, so it selects against everything since the PR's branch point, the
    other PRs and the base's newer commits included: a superset of the PR's own tests, run on the merged tree. A
    project with a per-test map narrows the batch to the tests two changes both reach (this repo's
    tools/cross_change_tests.py, which reads queue_pulls, queue_recorded and queue_refusal)."""
    record, unkeyed = record or queue_recorded, unkeyed or queue_unkeyed
    checks = unkeyed()
    queue_say(
        f"{len(checks)} unkeyed checks (select.unkeyed){': ' if checks else ''}{'; '.join(checks)}"
    )
    floor = [sys.executable, str(Path(__file__).resolve()), "affected-tests", "--base"]
    pulls = queue_pulls(base)
    runs: list[str] = []
    missing: list[QueuePull] = []
    unreadable: list[str] = []
    if isinstance(pulls, str):
        queue_say(f"the batch's affected tests: the commits don't split into PRs ({pulls})")
        runs = [shlex.join([*floor, base])]
    else:
        for pull in pulls:
            found, line = record(pull.head, pull.point)
            queue_say(
                f"PR {pull.name} (head {pull.head[:12]}): record {'found' if found else 'none'}: {line}"
            )
            if not found and UNREADABLE in line:
                unreadable.append(f"PR {pull.name}: {line}")
            if not found:
                missing.append(pull)
                if (run := shlex.join([*floor, pull.point])) not in runs:
                    queue_say(
                        f"PR {pull.name}: no record, so its own affected tests run (the floor)"
                    )
                    runs.append(run)
    if unreadable:  # an operational error is no "no record": the floor would hide it behind a green whole-tier run (#4340)
        for line in unreadable:
            queue_say(f"ERROR: {line}")
        queue_say(
            "refused: origin's record(s) could not be read, so the floor is not run in their place; fix the read"
            " (artifact download, record ref) and run the queue again"
        )
        print(
            f"::error title=queue-select::record unreadable: {unreadable[0][:200]}", file=sys.stderr
        )
        return 1
    if why := queue_refusal(
        bool(checks or runs), missing, pulls if isinstance(pulls, str) else None
    ):
        queue_say(f"refused: {why}")
        return 1
    if not checks and not runs:
        queue_say("nothing to run: every PR has a record")
    print("".join(f"{line}\n" for line in [*checks, *runs]), end="")
    return 0


def failed_tests_of(path: str) -> tuple[list[str], list[str]]:
    """The test ids a red run wrote (`{"failed": [...], "selected": [...]}`, as tools/failed_tests.py writes it), its
    failed tests and the tests its report listed (none where the file names no `selected`): the run's own output,
    read before any rerun. Refused for a file that is not there or not that JSON, since a rerun before the red is read
    is never run."""
    try:
        data = json.loads(Path(path).read_text())
        lists = data["failed"], data.get("selected", [])
        for key, ids in zip(("failed", "selected"), lists):
            if not isinstance(ids, list) or not all(isinstance(item, str) for item in ids):
                raise ValueError(f"`{key}` is not a list of test ids")
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        raise Refused(f"rerun-tests: {path} holds no red run's failed tests: {exc}") from None
    return lists


def blob_of(rev: str, name: str) -> str | None:
    """The object id of `name` at `rev`, None where it is absent there."""
    try:
        return git("rev-parse", "--verify", "--quiet", f"{rev}:{name}").strip()
    except subprocess.CalledProcessError:
        return None


def fix_since(red: str, base: str | None) -> set[str]:
    """The files the PR's own change differs in between the red run's head `red` (against the red's own base, its
    merge base with `base`) and HEAD (against its merge base now): a file the base moved and nobody on the PR touched
    is no fix, so a requeue onto a newer base is no change, whether `base` names the red's base or the newer one.
    Without a `base`, every file that differs between `red` and HEAD."""
    here = selection_base(None) if base else None
    if base is None or here is None:
        return set(git("diff", "--name-only", red, "HEAD").splitlines())
    try:
        red_base = git("merge-base", base, red).strip()
    except subprocess.CalledProcessError:
        raise Refused(
            f"rerun-tests: {red} and the base {base} share no history here: fetch the red run's head with its history"
        ) from None
    touched = set(git("diff", "--name-only", red_base, red).splitlines()) | set(
        git("diff", "--name-only", here, "HEAD").splitlines()
    )
    return {name for name in touched if blob_of(red, name) != blob_of("HEAD", name)}


def reselected(test: str, changed: set[str]) -> bool:
    """Whether a changed file is the failed test's own: the id's part before `::` is that path, or the path with
    its extension dropped and `.` for `/`, itself or followed by a class (`pkg.module.Class`)."""
    owner = test.split("::", 1)[0]
    return any(
        owner == name
        or owner == (dotted := name.rsplit(".", 1)[0].replace("/", "."))
        or owner.startswith(f"{dotted}.")
        for name in changed
    )


def rerun_plan(failed: list[str], changed: set[str]) -> tuple[bool, list[str]]:
    """What a red reruns: (True, []) when the change since the red reselects every failed test, so the rerun is those
    tests plus what the change reaches; else (False, the flake candidates), the failed tests nothing reselects, and the
    rerun is the red run's whole selection, in its order. A red with no test id (its tests never started) has
    nothing to reselect: the whole selection."""
    stuck = [test for test in failed if not reselected(test, changed)]
    return (bool(failed) and not stuck), (stuck or list(failed))


# rerun-tests' exit when the rerun ran no test (EX_TEMPFAIL, "try again"): a rerun that never started says nothing about
# the change, so it is neither a red caused by the change (the run's own exit) nor a refusal (1)
DID_NOT_RUN = 75
# the codes a POSIX shell gives a command it could not start: not executable (126), not found (127)
NOT_STARTED = (126, 127)


def did_not_run(why: str) -> None:
    """The one line of a rerun that ran no test, whose exit is DID_NOT_RUN."""
    print(
        f"rerun-tests: rerun did not run: {why}; it says nothing about the change, so the red stays unread: fix that"
        " and rerun",
        file=sys.stderr,
    )


def missing_task(text: str) -> str | None:
    """The task a `mise run <task>` selection in .gatekeeper.yml's `text` names that mise doesn't define here, else None: mise
    exits 1 for an unknown task, as a red test does, so after a red exit `mise tasks info` tells the two apart."""
    # ponytail: only a `mise run` line is checked; another runner's missing task reads as red again, which R5's
    # "a task the head lacks" covers too. Upgrade: ask that runner for its tasks (#2305).
    written = narrowing(text)
    words = command_line(written, "checks.affected")[1] if written else [*LOCAL_CI[:-1], "check"]
    if words[:2] != ["mise", "run"] or len(words) < 3:
        return None
    try:
        known = subprocess.run(
            ["mise", "tasks", "info", words[2]], capture_output=True, cwd=toplevel(), check=False
        )
    except OSError:
        return words[2]
    return None if known.returncode == 0 else words[2]


def tests_in(report: Path) -> int:
    """How many test cases the JUnit XML `report` holds; 0 for one that is missing or unreadable, since a run that
    wrote no report ran no test it can show."""
    try:
        return sum(1 for _ in ET.parse(report).getroot().iter("testcase"))
    except (OSError, ET.ParseError):
        return 0


def rerun(red: str, base: str | None, text: str, red_ran: bool, exact: bool = False) -> int | None:
    """The rerun's selection against `base` with the red head's .gatekeeper.yml `text`: its exit, or None when it ran no test
    (no base, a command that can't start, a `mise run` task that isn't there, or a `checks.report` that shows zero tests
    where the red run ran some, `red_ran`), having said why (did_not_run). The report is removed before the run, so a
    report an earlier run left is never counted as this one's. Zero tests counts only for a green exit or a report the
    run wrote: a red exit with no report failed before its tests ran (a lint step, a check ahead of the runner), and
    that is red again, as any red rerun is."""
    if base is None:
        return did_not_run("no base to select against")
    found = check_setting(text, "test_report")
    report = toplevel() / found if found else None
    if report:
        report.unlink(missing_ok=True)
    try:
        code = affected_tests(base, text=text, exact=exact)
    except Refused as exc:
        return did_not_run(str(exc))
    if code in NOT_STARTED:
        return did_not_run(f"the selection command could not start (exit {code})")
    if code and (task := missing_task(text)):
        return did_not_run(
            f"{red}'s {POLICY} runs `mise run {task}`, a task mise doesn't define here"
        )
    if report and red_ran and (code == 0 or report.exists()) and not tests_in(report):
        return did_not_run("zero tests collected")
    return code


def rerun_tests(path: str, red: str, given: str | None) -> int:
    """`rerun-tests <failed.json> --red <head> [--base <rev>]`: the one rerun of a red run, from the red run's own
    output (failed_tests_of), its head `red` and its base (`--base`, else the merge base now), recomputing the
    selection from those inputs: nothing is stored. Under the project's `checks.affected` (affected_tests),
    which gives the same selection in the same order on the same base:
    - the change since the red reselects every failed test (rerun_plan): the selection against `red`, the failed tests
      plus what the change reaches;
    - otherwise (nothing changed, or a change that misses a failed test): the selection against HEAD's own base now,
      the red run's whole selection (after a rebase, its PR files on the newer base, not the files the base moved). A failed test the change did not reselect (rerun_plan's flake candidates) that passes there is a flake only when
      the whole selection exits green (a `Flaky:` issue, the run counted green); a failed test the change did reselect
      is never named one, and a red whole selection is red again, whichever candidates passed: the change caused it. Never the failed tests alone, and never the whole
      suite. One line says which and why; the exit is the run's.
    The selection is the red run's own, so its command comes from the red head's .gatekeeper.yml, never the base's: a head
    behind its base lacks a task the base's line names (ponytail: the R1 record would name the command too, but only a
    pass writes one, so a red head never has one; read it first if a red run ever records). A rerun that ran no test
    (rerun), its `checks.report` showing zero tests where the red had some included, exits DID_NOT_RUN, never as red
    again or as a flake that passed."""
    failed, selected = failed_tests_of(path)
    red_ran = bool(failed or selected)
    try:
        git("rev-parse", "--verify", "--quiet", f"{red}^{{commit}}")
    except subprocess.CalledProcessError:
        raise Refused(f"rerun-tests: no commit {red} here: fetch the red run's head") from None
    base = selection_base(
        given, merge=False
    )  # fix_since reads the red run's own base, not this branch's
    text = Policy((shown_at(toplevel(), red, POLICY) or b"").decode())
    if narrowing(text) is None:
        did_not_run(f"{red}'s {POLICY} names no `checks.affected` selector")
        return DID_NOT_RUN
    fixed, candidates = rerun_plan(failed, fix_since(red, base))
    # HEAD's own base now, past any rebase: the whole selection is the PR's files, not the ones the base moved
    here = selection_base(None) if given is not None else base
    if fixed:
        print(
            f"rerun-tests: the change since the red reselects {len(failed)} failed test(s), so those and what it"
            " reaches run",
            file=sys.stderr,
        )
        # the red SHA itself, not its merge base with HEAD: after a rewrite red is no longer an ancestor, and a file the
        # fix restored to its old contents would vanish from the diff, so a failed test would go unrun (#4334)
        code = rerun(red, red, text, red_ran, exact=True)
        return DID_NOT_RUN if code is None else code
    for test in candidates:
        print(f"rerun-tests: flake candidate: {test}", file=sys.stderr)
    print(
        f"rerun-tests: nothing changed reselects {len(candidates)} failed test(s), so the red run's whole selection"
        " runs: alone, a test that fails only after others would pass",
        file=sys.stderr,
    )
    code = rerun(red, here or base, text, red_ran)
    if code is None:
        return DID_NOT_RUN
    if code == 0 and candidates:
        print(
            "rerun-tests: green: a flake candidate that passed is a flake: open or update its `Flaky:` issue and"
            " count the run green",
            file=sys.stderr,
        )
    elif code:
        print("rerun-tests: red again on the same selection: the change caused it", file=sys.stderr)
    return code


def ran_step(
    step: dict[str, Any],
    cwd: Path | None = None,
    out: Any = None,
    load: dict[str, Any] | None = None,
    land: bool = False,
    beat: Callable[[], None] | None = None,
) -> tuple[int, int, int]:
    """Run one gate step (gate_plan) in its environment (gate_env) under the host gate slot (heavy_slot), in `cwd`
    with its output to `out` when given: its exit, the seconds it ran and the seconds it waited for the slot; `load`,
    when given, gets the host's load at the step's start, once it holds the slot (host_load). A command that isn't
    there is refused, naming the gate, since .gatekeeper.yml is hand-written. `beat`, when given, is called while the step waits
    for the slot (heavy_slot) and while it runs, every SLOT_SAY_SECONDS (the gate event, gate_beat)."""
    where = {"cwd": cwd, "stdout": out, "stderr": subprocess.STDOUT} if cwd else {}
    with heavy_slot(step["name"], out, land, **({"beat": beat} if beat else {})) as (slot, waited):
        if load is not None:
            load.update(host_load())
        began = time.monotonic()
        try:
            with repeating(beat) if beat else contextlib.nullcontext():
                if beat:
                    beat()
                code = run_heavy(step["words"], env=gate_env(step) | {SLOT_HELD: slot}, **where)[0]
        except OSError as exc:
            what = "gate" if step["legacy"] else f"gate step `{step['name']}`"
            raise Refused(
                f".gatekeeper.yml's {what} {step['command']!r} can't run: {exc}"
            ) from None
        return code, round(time.monotonic() - began), waited


def host_load() -> dict[str, Any]:
    """The host's 1-minute load average and the swap it uses, in whole MiB, each None where the host doesn't say, so a
    step's seconds can be read beside the load it ran under (#963)."""
    try:
        load: float | None = round(os.getloadavg()[0], 2)
    except OSError:
        load = None
    return {"load_1m": load, "swap_used_mb": swap_used_mb()}


MEMINFO = "/proc/meminfo"


def swap_used_mb() -> int | None:
    """Swap in use, in whole MiB: Linux's /proc/meminfo, else macOS's `sysctl vm.swapusage`; None for neither."""
    with contextlib.suppress(OSError, KeyError, ValueError, IndexError):
        with open(MEMINFO) as info:
            kib = {
                name: int(rest.split()[0])
                for name, _, rest in (line.partition(":") for line in info)
                if name in ("SwapTotal", "SwapFree")
            }
        return (kib["SwapTotal"] - kib["SwapFree"]) // 1024
    with contextlib.suppress(OSError, subprocess.SubprocessError, ValueError):
        said = subprocess.run(
            ["sysctl", "-n", "vm.swapusage"], capture_output=True, text=True, check=False
        ).stdout
        if used := re.search(r"used = ([\d.]+)M", said):
            return int(float(used[1]))
    return None


def available_memory_mb() -> int | None:
    """Live available RAM in whole MiB: Linux's /proc/meminfo (`MemAvailable`, fallback `MemFree+Buffers+Cached`),
    else macOS's `vm_stat` (free + inactive + speculative pages); None when unreadable."""
    with contextlib.suppress(OSError, KeyError, ValueError, IndexError):
        with open(MEMINFO) as info:
            kib = {
                name: int(rest.split()[0])
                for name, _, rest in (line.partition(":") for line in info)
                if name in ("MemAvailable", "MemFree", "Buffers", "Cached")
            }
        if "MemAvailable" in kib:
            return kib["MemAvailable"] // 1024
        if "MemFree" in kib:
            return (kib["MemFree"] + kib.get("Buffers", 0) + kib.get("Cached", 0)) // 1024
    with contextlib.suppress(OSError, subprocess.SubprocessError, ValueError):
        said = subprocess.run(["vm_stat"], capture_output=True, text=True, check=False).stdout
        if page_match := re.search(r"page size of (\d+) bytes", said):
            page_size = int(page_match.group(1))
            pages = 0
            found = False
            for label in ("Pages free", "Pages inactive", "Pages speculative"):
                if hit := re.search(rf"^{re.escape(label)}:\s*(\d+)\.", said, re.MULTILINE):
                    pages += int(hit.group(1))
                    found = True
            if found:
                return (pages * page_size) // (1024 * 1024)
    return None


def gate_env(step: dict[str, Any]) -> dict[str, str]:
    """The environment a gate step runs in: this process's, without the names `local_ci_env` lists and without the
    `checks.gate_base` variable (gate_base_variable), unless the step's command sets them, or a head proof's `passed` takes
    them from this process's (gate): a caller's base never narrows a plain pass."""
    # the tier's names too (tier): a shell's own `GATE_INCUBATING` would run a reduced gate whose pass is keyed as a full one
    cleared = set(local_ci_env()) | {"GATE_BASE", *INCUBATING_ENV}
    # the base's policy (project(): origin/<base>, the working tree's only where the base has none yet and this is
    # local-ci or affected-tests), so a PR that drops `checks.gate_base` can't keep a narrowing base set on a full pass;
    # a policy the loader refuses is not swallowed, which would leave a foreign base set: the gate stops on it
    try:
        policy = project()[1]
    except OSError:
        policy = None
    named = check_setting(policy, "gate_base")
    cleared |= {named} if named else set()
    return {name: value for name, value in os.environ.items() if name not in cleared} | step["sets"]


# the variable naming the host gate slot a run holds, so a gate wrapper under it takes no lock of its own (verbs.md,
# heavy; mutate.py sets it the same way)
SLOT_HELD = "LOOP_GATE_SLOT_HELD"
# the folder of the host gate's lock files under the cache (slot_file); omnigent_agent.py's GATE_SLOT_FOLDER matches it
SLOT_FOLDER = "gatekeeper"


def slot_file(name: str) -> str:
    """A lock file of the host's gate, by name, in the cache every worktree and clone of the host shares:
    `${XDG_CACHE_HOME:-~/.cache}/gatekeeper/<name>`."""
    cache = os.environ.get("XDG_CACHE_HOME") or os.path.join(os.environ.get("HOME", "~"), ".cache")
    return os.path.join(cache, SLOT_FOLDER, name)


# .gatekeeper.yml's line stating what one heavy gate run costs, measured on the project's heaviest gate (policy.md,
# `checks.cost`): `checks.cost: {cores: <cores>, gb: <GB>}`, optionally `reserve_gb: <GB>`
GIB = 1 << 30


def slot_rule(
    cores: int,
    memory: Fraction | None,
    cost: tuple[Fraction, Fraction] | None,
    reserve: Fraction | None,
    said: str,
) -> tuple[int, str, Fraction | None]:
    """The host's heavy slot count, the limit that set it (`off`, `GATE_SLOTS`, `cores` or `memory`) and the reserve
    it used, from the host's cores and total memory in GB (None when unread), the gate's cost per run (cores, GB; None
    when .gatekeeper.yml states none), .gatekeeper.yml's reserve (None for the default) and `GATE_SLOTS`. `off` is 0 slots: every run
    goes with no lock. A whole number from 1 is the count. Otherwise the smaller of cores ÷ cost cores and (memory −
    reserve) ÷ cost GB, at least 1, a tie being the cores'; with no cost, a third of the cores, at least 1. The reserve
    defaults to a quarter of the memory, at least 4 GB. The template's `gate-slot` follows the same rule, and the
    table in tests/fixtures/gate-slots.tsv holds both to it."""
    if reserve is None and memory is not None:
        reserve = max(Fraction(4), memory / 4)
    if said == "off":
        return 0, "off", reserve
    if said.isdigit() and int(said) >= 1:
        return int(said), "GATE_SLOTS", reserve
    if cost is None:
        return max(1, cores // 3), "cores", reserve
    by_cores = int(cores // cost[0])
    if memory is None or reserve is None:
        return max(1, by_cores), "cores", reserve
    by_memory = int((memory - reserve) // cost[1])
    if by_memory < by_cores:
        return max(1, by_memory), "memory", reserve
    return max(1, by_cores), "cores", reserve


def total_memory() -> Fraction | None:
    """The host's total memory in whole GB (GiB, rounded), never its available memory, so the count stays put between
    runs and a waiter never waits on a slot that no longer exists: page size × physical pages from `os.sysconf`, which
    macOS and Linux both answer and which runs no command, so a test's stand-in for `subprocess.run` is never asked;
    None where it is not known."""
    with contextlib.suppress(OSError, ValueError, AttributeError):
        found = os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES")
        return Fraction((found + GIB // 2) // GIB) if found > 0 else None
    return None


def gate_cost() -> tuple[tuple[Fraction, Fraction] | None, Fraction | None]:
    """.gatekeeper.yml's `checks.cost` for the checkout this runs in, as project() reads the policy (origin/<base>, so a
    PR's own edit never resizes the host's slots): ((cores, GB), reserve or None), or (None, None) outside a checkout
    or without one. A cost off its form, or of 0, is refused, naming the key, since a stated cost ignored would
    oversubscribe the host."""
    try:
        toplevel()
    except (Refused, OSError):
        return None, None  # outside a checkout: no policy states a cost
    try:
        policy = project()[1]
    except OSError:
        return None, None
    if (cost := check_setting(policy, "gate_cost")) is not None:
        return (cost["cores"], cost["gb"]), cost["reserve_gb"]
    return None, None


def plan_number(value: Fraction | None) -> str:
    """A count of cores or GB as the plan line prints it: `4`, `1.5`, `?` when unread."""
    return "?" if value is None else f"{float(value):g}"


def slot_plan() -> tuple[int, str]:
    """The host's heavy slot count (slot_rule on this host) and the line saying it, the same as the template's
    `gate-slot --plan`: `slots <n>: <limit> (<cores> cores, <GB> GB, cost <c> cores <m> GB, reserve <r> GB)`, with
    `cost none` where .gatekeeper.yml states no cost. Where `host.heavy_wrapper` takes the slot's place
    (wrapper_takes_slot, which runs nothing), 0 and a line naming it."""
    if wrapper_takes_slot():
        return 0, f"slots 0: {MACHINE_FILE}'s host.heavy_wrapper takes the host slot's place"
    cores = os.cpu_count() or 1
    memory = total_memory()
    cost, reserve = gate_cost()
    count, limit, reserve = slot_rule(
        cores, memory, cost, reserve, os.environ.get("GATE_SLOTS", "")
    )
    stated = "none" if cost is None else f"{plan_number(cost[0])} cores {plan_number(cost[1])} GB"
    return count, (
        f"slots {count}: {limit} ({cores} cores, {plan_number(memory)} GB, cost {stated},"
        f" reserve {plan_number(reserve)} GB)"
    )


def gate_slots() -> int:
    """How many heavy gates the host runs at once (slot_plan), 0 under `GATE_SLOTS=off` or a `host.heavy_wrapper`
    that takes the slot's place, when every run goes with no lock. A runner under a slot takes at most the host's cores divided by this number as its `GATE_JOBS`, since this
    many gates load the host at once and a larger share would oversubscribe it."""
    return slot_plan()[0]


def slot_jobs() -> int:
    """The worker count a runner under a heavy gate slot takes as `GATE_JOBS` (#4175): the host's cores divided by
    `gate_slots()`, at least 1, so N concurrent slots on a C-core host stay within C workers. Under `GATE_SLOTS=off`
    (0 slots), returns the host's core count."""
    cores = os.cpu_count() or 1
    slots = gate_slots()
    return max(1, cores // slots) if slots >= 1 else cores


def slots_off() -> bool:
    """Whether the host gate is off, by `GATE_SLOTS=off` or a `host.heavy_wrapper` that takes the slot's place
    (wrapper_takes_slot): every heavy run, the short lane's too, goes with no lock."""
    return os.environ.get("GATE_SLOTS") == "off" or wrapper_takes_slot()


def slot_path(number: int = 1) -> str:
    """The lock file of heavy gate slot `number` (1..gate_slots()), the one SKILL.md, mutate.py and the project's gate
    wrapper name."""
    return slot_file(f"gate.{number}.lock")


def held_slot() -> str | None:
    """The heavy slot this process already runs under (SLOT_HELD names its lock file), else None: any `gate.<n>.lock`
    of the slot directory, whatever `GATE_SLOTS` this process reads, since its parent may have taken a slot under
    another count."""
    held = os.environ.get(SLOT_HELD) or ""
    same = os.path.dirname(held) == os.path.dirname(slot_path())
    return held if same and re.fullmatch(r"gate\.\d+\.lock", os.path.basename(held)) else None


def land_waiting() -> bool:
    """Whether a land's gate step waits for a slot on this host (take_slot's `land`): it holds a shared flock on the
    `gate.land.lock` file while it waits, so an exclusive try on that file fails exactly then."""
    fd = os.open(slot_file("gate.land.lock"), os.O_WRONLY | os.O_CREAT, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    finally:
        os.close(fd)
    return False


SLOT_POLL_SECONDS = 0.2
DEFAULT_LOAD_WAIT_SECONDS = 300.0
SLOT_SAY: contextvars.ContextVar[Callable[[str], None] | None] = contextvars.ContextVar(
    "SLOT_SAY", default=None
)


def _host_number(host: dict[str, Any], key: str) -> float | None:
    """The `host:` map's number `key` (machine_host checked its form), None where unset."""
    value = host.get(key)
    return None if value is None else float(value)


def orchestration_source() -> str | None:
    """Where this host is marked an orchestration host, by the `orchestration` capability: ~/.agents/loop.local.yml's
    `host.capabilities`, else this host's row of the host rows `LOOP_HOSTS_JSON` supplies (Omnigent /v1/hosts); None
    where neither marks it. Every heavy run asks, so it stays cheap: the local file first, and Omnigent only through
    rows already held, never a call to the server; a file or rows that can't be read mark nothing."""
    host = host_settings()
    if ORCHESTRATION in (host.get("capabilities") or []):
        return f"{MACHINE_FILE} host.capabilities"
    if os.environ.get(HOSTS_JSON_VAR, "").strip():
        try:
            rows = host_rows() or []
        except Refused:
            rows = []
        name = local_host_name(host)
        if any(row["name"] == name and ORCHESTRATION in row["capabilities"] for row in rows):
            return OMNIGENT_HOSTS
    return None


def omnigent_max_load(host: dict[str, Any]) -> float | None:
    """This host's `max_load` in its Omnigent host row, for a host whose ~/.agents/loop.local.yml sets none: asked only
    where this process runs with Omnigent by name (`LOOP_HOSTS_JSON` or `OMNIGENT_SERVER`), so a standalone host
    starts no command for it; rows that can't be read, or a host they don't list, give None, since admission must
    never fail for them."""
    if not (
        os.environ.get(HOSTS_JSON_VAR, "").strip()
        or os.environ.get(OMNIGENT_SERVER_VAR, "").strip()
    ):
        return None
    try:
        rows = host_rows() or []
    except Refused:
        return None
    name = local_host_name(host)
    return next((row["max_load"] for row in rows if row["name"] == name), None)


def is_orchestration_host() -> bool:
    """Whether this host coordinates (orchestration_source): `heavy` and `heavy --check` refuse there."""
    return orchestration_source() is not None


def _write_slot_state(fd: int, text: str) -> None:
    with contextlib.suppress(OSError):
        os.ftruncate(fd, 0)
        os.lseek(fd, 0, os.SEEK_SET)
        os.write(fd, text.encode("utf-8"))


def other_slot_active(my_slot: int, count: int) -> bool:
    """Whether another heavy slot (1..count, != my_slot) is currently held by a running job."""
    for slot in range(1, count + 1):
        if slot == my_slot:
            continue
        path = slot_path(slot)
        if not os.path.exists(path):
            continue
        try:
            probe = os.open(path, os.O_RDONLY)
        except OSError:
            continue
        try:
            try:
                fcntl.flock(probe, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                with contextlib.suppress(OSError):
                    state = os.read(probe, 64).decode("utf-8", errors="replace").strip()
                    if state == "waiting" and slot > my_slot:
                        continue
                return True
            else:
                fcntl.flock(probe, fcntl.LOCK_UN)
        finally:
            os.close(probe)
    return False


def _admission_wait_reason(
    my_slot: int,
    count: int,
    max_load: float | None,
    min_avail_mb: float | None,
    max_swap_mb: float | None,
) -> str | None:
    if max_load is not None:
        load_1m = host_load().get("load_1m")
        if load_1m is not None and load_1m > max_load:
            return f"waiting on host load: 1m load {load_1m:.2f} > {max_load:g}"
    if (min_avail_mb is not None or max_swap_mb is not None) and other_slot_active(my_slot, count):
        if min_avail_mb is not None:
            avail = available_memory_mb()
            if avail is not None and avail < min_avail_mb:
                return f"waiting on host memory: available {avail} MiB < {min_avail_mb:g} MiB"
        if max_swap_mb is not None:
            swap = swap_used_mb()
            if swap is not None and swap > max_swap_mb:
                return f"waiting on host swap: used {swap} MiB > {max_swap_mb:g} MiB"
    return None


def _wait_for_host_admission(fd: int, my_slot: int, count: int) -> None:
    """Wait while the 1-minute load exceeds `max_load`, or while another slot is held and live memory/swap
    is outside `min_available_mb` / `max_swap_used_mb` (~/.agents/loop.local.yml's `host:`, host_settings; a
    `max_load` it leaves unset comes from this host's Omnigent row, omnigent_max_load). On
    timeout (`load_wait_seconds`), frees `fd` and raises MachineFault."""
    host = host_settings()
    max_load = _host_number(host, "max_load")
    if max_load is None:
        max_load = omnigent_max_load(host)
    min_avail_mb = _host_number(host, "min_available_mb")
    max_swap_mb = _host_number(host, "max_swap_used_mb")
    if max_load is None and min_avail_mb is None and max_swap_mb is None:
        return
    wait_limit = _host_number(host, "load_wait_seconds")
    if wait_limit is None:
        wait_limit = DEFAULT_LOAD_WAIT_SECONDS
    _write_slot_state(fd, "waiting\n")
    began = time.monotonic()
    said: float | None = None
    reporter = SLOT_SAY.get()
    try:
        while True:
            reason = _admission_wait_reason(my_slot, count, max_load, min_avail_mb, max_swap_mb)
            if reason is None:
                _write_slot_state(fd, f"{os.getpid()}\n")
                return
            if time.monotonic() - began >= wait_limit:
                _write_slot_state(fd, "")
                os.close(fd)
                raise MachineFault(f"heavy slot: gave up after {wait_limit:g} s ({reason})")
            if said is None or time.monotonic() >= said:
                said = time.monotonic() + SLOT_SAY_SECONDS
                if reporter is not None:
                    reporter(reason)
                else:
                    print(f"heavy slot: {reason}", file=sys.stderr, flush=True)
            time.sleep(SLOT_POLL_SECONDS)
    except MachineFault:
        raise
    except BaseException:
        _write_slot_state(fd, "")
        os.close(fd)
        raise


def take_slot(
    waiting: Callable[[], None] = lambda: None, land: bool = False
) -> tuple[int | None, str]:
    """Hold the first free heavy slot's exclusive flock and return (its fd, its path); closing the fd frees the lock,
    as does the process dying. A run already under a holder of a slot (held_slot) takes none: (None, that path), since
    it would wait on its own parent. Under `GATE_SLOTS=off`, or a `host.heavy_wrapper` that takes the slot's place,
    it takes none either and makes no slot folder: (None, ""). With every slot held,
    `waiting` is called, again every SLOT_SAY_SECONDS, and the slots are tried again until one frees. Once a slot is
    acquired, waits while the host's 1-minute load exceeds `max_load` (~/.agents/loop.local.yml's `host:`) or, when another slot is held,
    while live available memory/swap is outside `min_available_mb`/`max_swap_used_mb`; if `load_wait_seconds` runs
    out, frees the slot and raises MachineFault (`machine_exit`). A land's gate step (`land`) takes a freed slot ahead
    of any PR gate via a shared flock on `gate.land.lock`."""
    if (held := held_slot()) is not None:
        return None, held
    count = gate_slots()
    if not count:  # GATE_SLOTS=off or the heavy wrapper's: no lock, and no slot named to the run
        return None, ""
    os.makedirs(os.path.dirname(slot_path()), exist_ok=True)
    mark = os.open(slot_file("gate.land.lock"), os.O_WRONLY | os.O_CREAT, 0o644) if land else None
    if mark is not None:
        fcntl.flock(mark, fcntl.LOCK_SH)
    said = None  # when the wait is next said
    acquired_fd: int | None = None
    acquired_slot = 0
    acquired_path = ""
    try:
        if land and count == 1:
            # one slot: block in the kernel, as a gate wrapper's own flock does, so a land competes evenly with a
            # wrapper waiter instead of losing every race to it by polling; PR gates poll and yield to the mark
            fd = os.open(slot_path(), os.O_WRONLY | os.O_CREAT, 0o644)
            try:
                flock_saying(fd, waiting)
            except BaseException:
                os.close(fd)
                raise
            acquired_fd, acquired_slot, acquired_path = fd, 1, slot_path()
        else:
            while acquired_fd is None:
                if land or not land_waiting():
                    for slot in range(1, count + 1):
                        path = slot_path(slot)
                        fd = os.open(path, os.O_WRONLY | os.O_CREAT, 0o644)
                        try:
                            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        except BlockingIOError:
                            os.close(fd)
                            continue
                        except BaseException:
                            os.close(fd)
                            raise
                        acquired_fd, acquired_slot, acquired_path = fd, slot, path
                        break
                if acquired_fd is not None:
                    break
                if said is None or time.monotonic() >= said:
                    said = time.monotonic() + SLOT_SAY_SECONDS
                    waiting()
                time.sleep(SLOT_POLL_SECONDS)
    finally:
        if mark is not None:
            os.close(mark)
    # the holder's pid in the file is how another host reads the slot as held (omnigent_agent.py's far_gate_slots)
    _write_slot_state(acquired_fd, f"{os.getpid()}\n")
    _wait_for_host_admission(acquired_fd, acquired_slot, count)
    return acquired_fd, acquired_path


# the heavy wrapper (SKILL.md, Host config): ~/.agents/loop.local.yml's `host.heavy_wrapper`, outside every repo. `none`
# runs every heavy step directly with no host slot; a command prefix runs every heavy step under it in the host slot's
# place (wrapper_takes_slot); a wrapped step carries the variable, so a heavy call under it adds no second one
HEAVY_WRAPPED = "LOOP_HEAVY_WRAPPED"
# set by `approvals.py heavy` on its child so nested `heavy` calls keep an outer orchestration override even when
# `host.heavy_wrapper` (or `GATE_SLOTS=off`) leaves no flock slot in `LOOP_GATE_SLOT_HELD` (#4239)
HEAVY_ADMITTED = "LOOP_HEAVY_ADMITTED"
# the `host.heavy_wrapper` value that runs heavy steps directly, with neither a wrapper nor a host slot
WRAPPER_NONE = "none"
# each prefix looked up in this process: (reason why it can't be launched or None, pinned host executable path or None)
heavy_probed: dict[tuple[str, ...], tuple[str | None, str | None]] = {}


# the machine layer's file (Layer 0 without Omnigent): ~/.agents/loop.local.yml, whose `host:` map only this machine's
# copy may set (loop_config.py refuses it in every other layer); its keys and what each holds (machine_host)
MACHINE_FILE = "~/.agents/loop.local.yml"
OMNIGENT_HOSTS = "Omnigent /v1/hosts"
# host rows supplied as a file ({"hosts": [...]}, as `omnigent_agent.py hosts --json` prints them), by a test or by a
# caller that already holds them: running with Omnigent without asking it
HOSTS_JSON_VAR = "LOOP_HOSTS_JSON"
# the Omnigent server a run talks to; set, or ~/.omnigent/config.yaml present, the run is with Omnigent
OMNIGENT_SERVER_VAR = "OMNIGENT_SERVER"
# the capability marking a host that coordinates: `heavy` refuses there, and no automatic match picks it
ORCHESTRATION = "orchestration"
PLACEMENTS = ("auto", "manual")
HOSTS_SECONDS = 60  # how long `omnigent_agent.py hosts --json` may take
POSITIVE_HOST_KEYS = ("max_load", "min_available_mb")
NON_NEGATIVE_HOST_KEYS = ("max_swap_used_mb", "load_wait_seconds")
HOST_KEYS = (
    "name",
    "capabilities",
    "placement",
    *POSITIVE_HOST_KEYS,
    *NON_NEGATIVE_HOST_KEYS,
    "heavy_wrapper",
)


def machine_file() -> Path:
    """The machine layer's file, ~/.agents/loop.local.yml under this account's home."""
    return Path.home() / ".agents" / "loop.local.yml"


def omnigent_config() -> Path:
    """Omnigent's client config, ~/.omnigent/config.yaml: present, this machine runs with Omnigent."""
    return Path.home() / ".omnigent" / "config.yaml"


def _check_raw_wrapper(text: str, path: Path) -> None:
    """When `block(text)` refused a duplicate key (e.g. a duplicate sibling key or duplicate `host:` section), still
    raise `WrapperRefused` if any `host:` mapping carries an invalid `host.heavy_wrapper`, sets it twice, or appears
    in an ambiguous duplicate `host:` section."""
    try:
        root = yaml.compose(text, Loader=yaml12())
    except yaml.YAMLError:
        return
    if not isinstance(root, yaml.MappingNode):
        return
    loader = yaml12()("")
    host_nodes = [val for key, val in root.value if key.value == "host"]
    wrapper_values: list[Any] = []
    for hnode in host_nodes:
        if isinstance(hnode, yaml.MappingNode):
            for k, v in hnode.value:
                if k.value == "heavy_wrapper":
                    wrapper_values.append(loader.construct_object(v, deep=True))
    if not wrapper_values:
        return
    where = f"{path}'s `host.heavy_wrapper`"
    if len(host_nodes) > 1:
        raise WrapperRefused(f"{path}'s `host` is set twice (with `host.heavy_wrapper`)")
    if len(wrapper_values) > 1:
        raise WrapperRefused(f"{where} is set twice")
    wrapper_words(wrapper_values[0], where)


def machine_host() -> dict[str, Any]:
    """~/.agents/loop.local.yml's `host:` map, checked: {} where the file or the map is absent. Refused, naming the file,
    where it can't be read, is not YAML, or the map holds an unknown key or a value off its form: `name` a non-empty
    string, `heavy_wrapper` `none` or a command a shell splits into words (WrapperRefused, checked first, so it is
    never hidden behind another key), `capabilities` a list of capabilities (TAG), `placement` auto or manual,
    `max_load` and `min_available_mb` positive numbers, `max_swap_used_mb` and `load_wait_seconds` numbers from 0. A key
    other than `heavy_wrapper` with no value (`max_load:`, `null`) is left out, as `loop_config.py check` reads it."""
    path = machine_file()
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    except (OSError, UnicodeDecodeError) as exc:
        raise Refused(f"{path} can't be read ({getattr(exc, 'strerror', None) or exc})") from None
    try:
        data = block(text, str(path))
    except Refused as exc:
        # Check `host.heavy_wrapper` even when another duplicate key rejected the file, so a malformed wrapper or
        # ambiguous duplicate `host:` section is never silently hidden behind a sibling duplicate
        if "`host.heavy_wrapper`" in str(exc):
            raise WrapperRefused(str(exc)) from None
        _check_raw_wrapper(text, path)
        raise
    host = data.get("host")
    if host is None:
        return {}
    if not isinstance(host, dict):
        raise Refused(f"{path}'s `host` must be a map of {', '.join(HOST_KEYS)}, not {host!r}")
    if "heavy_wrapper" in host:
        wrapper_words(host["heavy_wrapper"], f"{path}'s `host.heavy_wrapper`")
    for key, value in host.items():
        where = f"{path}'s `host.{key}`"
        if key == "heavy_wrapper":
            continue
        if key not in HOST_KEYS:
            raise Refused(
                f"{path}'s `host` has an unknown key `{key}`: it takes {', '.join(HOST_KEYS)}"
            )
        # `max_load:` with nothing after it sets nothing, as loop_config.py reads it
        if value is None:
            continue
        if key == "capabilities":
            if not isinstance(value, list):
                raise Refused(f"{where} must be a list of capabilities, not {value!r}")
            host[key] = parse_tags(value, where, noun="capability")
        elif key == "placement":
            if value not in PLACEMENTS:
                raise Refused(f"{where} must be one of {', '.join(PLACEMENTS)}, not {value!r}")
        elif key == "name":
            if not isinstance(value, str) or not value.strip():
                raise Refused(f"{where} must be a non-empty string, not {value!r}")
        elif type(value) not in (int, float) or not math.isfinite(value):
            raise Refused(f"{where} must be a number, not {value!r}")
        elif key in POSITIVE_HOST_KEYS and value <= 0:
            raise Refused(f"{where} must be a positive number, not {value!r}")
        elif value < 0:
            raise Refused(f"{where} must be a number from 0, not {value!r}")
    return {key: value for key, value in host.items() if value is not None}


def wrapper_words(value: Any, where: str) -> list[str]:
    """`host.heavy_wrapper`'s words, split as a shell splits them and never run through one; WrapperRefused naming
    `where` for a value that is no string, is blank, holds a NUL byte, can't be split (an unclosed quote) or names no
    command (`''`)."""
    if not isinstance(value, str) or not value.strip():
        raise WrapperRefused(f"{where} must be `{WRAPPER_NONE}` or a command prefix, not {value!r}")
    if "\0" in value:
        raise WrapperRefused(f"{where} holds a NUL byte, which no command takes: {value!r}")
    try:
        words = shlex.split(value)
    except ValueError as exc:
        raise WrapperRefused(f"{where} can't be split as a command ({exc}): {value!r}") from None
    if not words or not words[0]:
        raise WrapperRefused(f"{where} names no command to run: {value!r}")
    return words


def heavy_wrapper() -> list[str] | None:
    """~/.agents/loop.local.yml's `host.heavy_wrapper`: None where unset (the host slot as before), [] for `none` (no
    wrapper and no host slot: a pod or a VM of its own), else the prefix's words. Refused naming the file where the
    key itself is off its form, since a heavy step must not run outside the slot the host meant; the rest of the file
    off its form reads as absent, as host_settings reads it."""
    try:
        host = machine_host()
    except WrapperRefused:
        raise
    except Refused:
        host = host_settings()
    if "heavy_wrapper" not in host:
        return None
    words = wrapper_words(host["heavy_wrapper"], f"{machine_file()}'s `host.heavy_wrapper`")
    return [] if words == [WRAPPER_NONE] else words


# Resolved (takes_slot, prefix, executable) for the current admitted heavy step: set once by pinned_wrapper()
# (heavy_slot, mutate.py's run_test) so neither a mid-step edit to ~/.agents/loop.local.yml nor a gate step's own
# PATH override can bypass or replace the admitted wrapper.
ACTIVE_WRAPPER: contextvars.ContextVar[tuple[bool, list[str], str | None] | None] = (
    contextvars.ContextVar("ACTIVE_WRAPPER", default=None)
)


def resolve_wrapper() -> tuple[bool, list[str], str | None]:
    """Resolve `host.heavy_wrapper` once as `(takes_slot, prefix, executable)`: `(False, [], None)` when unset or
    when the configured command isn't on the host's PATH (normal host slot settings apply), `(True, [], None)` for
    `none`, else `(True, words, resolved_executable)` where `resolved_executable` is the host-PATH absolute binary
    cached on first resolution so neither a step's PATH nor a mid-run disappearance can substitute another executable
    at launch."""
    words = heavy_wrapper()
    if words is None:
        return False, [], None
    if not words:
        return True, [], None
    resolved = resolve_prefix_executable(words)
    if resolved is None:
        return False, [], None
    return True, words, resolved


@contextlib.contextmanager
def pinned_wrapper() -> Any:
    """Resolve `host.heavy_wrapper` once for one admission + launch cycle (heavy_slot, mutate.py's run_test) so a
    mid-step edit to ~/.agents/loop.local.yml can't bypass both the host slot and the wrapper."""
    if ACTIVE_WRAPPER.get() is not None:
        yield
        return
    token = ACTIVE_WRAPPER.set(resolve_wrapper())
    try:
        yield
    finally:
        ACTIVE_WRAPPER.reset(token)


def wrapper_takes_slot() -> bool:
    """Whether `host.heavy_wrapper` takes the host slot's place: `none`, or a prefix whose command can be launched
    (usable_prefix, which runs nothing). A prefix whose command isn't there says so once and leaves the step to the
    normal host slot settings: the slot as without the key, or none under `GATE_SLOTS=off`. Uses the pinned decision
    inside `pinned_wrapper()`."""
    active = ACTIVE_WRAPPER.get()
    return active[0] if active is not None else resolve_wrapper()[0]


# a host file already said broken in this process (host_settings)
host_said: set[str] = set()


def host_settings() -> dict[str, Any]:
    """machine_host() for what only tunes a run (the heavy wrapper, admission, the orchestration check): a file that
    can't be read or is off its form reads as absent, said once per process on stderr, since the gate must never
    fail because of the wrapper. What a step needs of its host (require_offers, match-hosts) reads it strictly."""
    try:
        return machine_host()
    except Refused as exc:
        if str(exc) not in host_said:
            host_said.add(str(exc))
            print(f"{exc}: read as no host settings", file=sys.stderr, flush=True)
        return {}


# a capability (`land.needs`, a host's capabilities): `<namespace>:<name>` (an open vocabulary whose standard namespaces
# are os, tool, device, login, secret, net and env, policy.md) or a plain name, such as `orchestration`
TAG = re.compile(r"^[a-z][a-z0-9._-]*(?::[A-Za-z0-9._-]+)?$")
HOST_NAME_VAR, CLOUD_KIND_VAR, DEFAULT_CLOUD_KIND = (
    "LOOP_HOST_NAME",
    "LOOP_CLOUD_KIND",
    "claude-cloud",
)
# what a host and a cloud route offer by default, beside the `os:` tag the platform adds: a host offers
# `net:forge-direct` and its `host.capabilities`, so a host that lists none does not offer `env:loop-work` and fails
# closed for a repo that needs it; a cloud session's proxy refuses forge writes, so it does not offer `net:forge-direct`
HOST_DEFAULT_OFFERS = ("net:forge-direct",)
CLOUD_DEFAULT_OFFERS = ("env:loop-work",)


def parse_tags(raw: Any, where: str, noun: str = "capability tag") -> list[str]:
    """The deduplicated tags of `raw`, a list of strings or a comma- or space-separated string (a `#` ends it), each
    checked against TAG, else refused naming `where`, the tag and both forms."""
    if isinstance(raw, str):
        raw = [item for item in re.split(r"[\s,]+", raw.split("#", 1)[0].strip()) if item]
    tags: list[str] = []
    for tag in raw:
        if not isinstance(tag, str) or not TAG.fullmatch(tag):
            raise Refused(
                f"{where}: {tag!r} is no {noun}; write it as `<namespace>:<name>`, such as `env:loop-work`, or as a"
                " plain name, such as `orchestration` (a lowercase letter, then lowercase letters, digits, `.`, `_`"
                " and `-`; a name after `:` in letters, digits, `.`, `_` and `-`)"
            )
        if tag not in tags:
            tags.append(tag)
    return tags


def platform_tag() -> str:
    """The `os:` tag of the platform running here: every environment offers its own."""
    return "os:macos" if sys.platform == "darwin" else f"os:{sys.platform.rstrip('0123456789')}"


class Environment(NamedTuple):
    """Somewhere a step may run, and what it offers: a host or a cloud route, by name, with where the offers came from;
    `automatic` is whether a match may pick it unasked (an online host that is neither `placement: manual` nor an
    orchestration host)."""

    name: str
    kind: str  # "host" or "cloud"
    offers: list[str]
    source: str
    automatic: bool = True


def local_host_name(host: dict[str, Any]) -> str:
    """This host's name: `LOOP_HOST_NAME`, else `host.name` of ~/.agents/loop.local.yml, else the machine's short
    hostname."""
    return (
        os.environ.get(HOST_NAME_VAR, "").strip()
        or str(host.get("name") or "").strip()
        or socket.gethostname().split(".")[0]
    )


def cloud_kind() -> str:
    return os.environ.get(CLOUD_KIND_VAR, "").strip() or DEFAULT_CLOUD_KIND


def host_rows() -> list[dict[str, Any]] | None:
    """The Omnigent host rows (name, status, capabilities, placement) when running with Omnigent, None when standalone:
    from the file `LOOP_HOSTS_JSON` names, else, where `OMNIGENT_SERVER` is set or ~/.omnigent/config.yaml exists and
    the omnigent-agents skill is installed, from its `omnigent_agent.py hosts --json` (run as a command, since skills
    install separately and neither may import the other). Refused, naming where, when they can't be read or a row is
    off its form, since what a step needs of its host fails closed."""
    supplied = os.environ.get(HOSTS_JSON_VAR, "").strip()
    if supplied:
        where = f"{HOSTS_JSON_VAR}={supplied}"
        try:
            data = json.loads(Path(supplied).read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise Refused(f"{where}: the host rows can't be read ({exc})") from None
    else:
        script = agent_script()
        server = os.environ.get(OMNIGENT_SERVER_VAR, "").strip()
        if not ((server or omnigent_config().is_file()) and script.is_file()):
            return None
        where = OMNIGENT_HOSTS
        try:
            out = subprocess.run(
                [
                    sys.executable,
                    str(script),
                    *(["--server", server] if server else []),
                    "hosts",
                    "--json",
                ],
                capture_output=True,
                text=True,
                check=False,
                timeout=HOSTS_SECONDS,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise Refused(f"{where} can't be read: {exc}") from None
        if out.returncode != 0:
            said = (out.stderr.strip().splitlines() or [f"exit {out.returncode}"])[-1]
            raise Refused(f"{where} can't be read: {said}")
        try:
            data = json.loads(out.stdout)
        except ValueError as exc:
            raise Refused(f"{where} can't be read: no JSON ({exc})") from None
    hosts = data.get("hosts") if isinstance(data, dict) else None
    if not isinstance(hosts, list):
        raise Refused(f'{where}: the host rows are no {{"hosts": [...]}}')
    rows: list[dict[str, Any]] = []
    for row in hosts:
        if not (isinstance(row, dict) and isinstance(row.get("name"), str) and row["name"]):
            raise Refused(f"{where}: a host row has no name: {row!r}")
        name = row["name"]
        # missing (an older server): auto, no capabilities, no load limit; present but off its form: refused, never
        # read as another value, since a typo there would place work where the host's owner said not to
        placement = row.get("placement")
        if placement is None:
            placement = "auto"
        elif not (isinstance(placement, str) and placement in PLACEMENTS):
            raise Refused(
                f"{where}: host {name}'s placement is {placement!r}, not one of {', '.join(PLACEMENTS)}"
            )
        caps = row.get("capabilities")
        if caps is None:
            caps = []
        elif not isinstance(caps, list):
            raise Refused(
                f"{where}: host {name}'s capabilities are no list of capabilities: {caps!r}"
            )
        limit = row.get("max_load")
        if limit is not None and (
            type(limit) not in (int, float) or not math.isfinite(limit) or limit <= 0
        ):
            raise Refused(f"{where}: host {name}'s max_load is {limit!r}, not a positive number")
        rows.append(
            {
                "name": name,
                "status": row.get("status"),
                "capabilities": parse_tags(caps, f"{where} (host {name})", noun="capability"),
                "placement": placement,
                "max_load": limit,
            }
        )
    return rows


def row_environment(row: dict[str, Any], local: bool) -> Environment:
    """A host row's environment: its capabilities, and the platform's `os:` tag for the host running here; picked
    automatically only online, not `placement: manual` and not an orchestration host."""
    own = [platform_tag()] if local else []
    caps = row["capabilities"]
    automatic = (
        row["status"] == "online" and row["placement"] != "manual" and ORCHESTRATION not in caps
    )
    return Environment(
        row["name"], "host", [*own, *(c for c in caps if c not in own)], OMNIGENT_HOSTS, automatic
    )


def standalone_environment(host: dict[str, Any]) -> Environment:
    """This host without Omnigent: its platform's `os:` tag, HOST_DEFAULT_OFFERS and ~/.agents/loop.local.yml's
    `host.capabilities`."""
    own = [platform_tag(), *HOST_DEFAULT_OFFERS]
    caps = host.get("capabilities")
    automatic = host.get("placement", "auto") != "manual" and ORCHESTRATION not in (caps or [])
    if caps is None:
        return Environment(local_host_name(host), "host", own, "runtime defaults", automatic)
    return Environment(
        local_host_name(host),
        "host",
        [*own, *(c for c in caps if c not in own)],
        f"{MACHINE_FILE} host.capabilities",
        automatic,
    )


def cloud_environment(kind: str) -> Environment:
    """The cloud route `kind`: `os:linux` (a cloud session is a Linux VM) and CLOUD_DEFAULT_OFFERS."""
    return Environment(kind, "cloud", ["os:linux", *CLOUD_DEFAULT_OFFERS], "runtime defaults")


def running_environment(host: dict[str, Any], rows: list[dict[str, Any]] | None) -> Environment:
    """The environment this process runs in, with its offers: a cloud session (in_cloud) as its route; with Omnigent
    (`rows`), this host's row by name; else, or where no row names it, this host as ~/.agents/loop.local.yml says."""
    if in_cloud():
        return cloud_environment(cloud_kind())
    name = local_host_name(host)
    for row in rows or []:
        if row["name"] == name:
            return row_environment(row, True)
    return standalone_environment(host)


def fleet(host: dict[str, Any], rows: list[dict[str, Any]] | None) -> list[Environment]:
    """Every environment a step may go to: with Omnigent (`rows`) each host row in its order, without it this host
    (outside a cloud session), then the cloud routes (`claude-cloud`, and `LOOP_CLOUD_KIND`'s)."""
    if rows is not None:
        here = None if in_cloud() else local_host_name(host)
        hosts = [row_environment(row, row["name"] == here) for row in rows]
    else:
        hosts = [] if in_cloud() else [standalone_environment(host)]
    kinds = list(dict.fromkeys((DEFAULT_CLOUD_KIND, cloud_kind())))
    return [*hosts, *(cloud_environment(kind) for kind in kinds)]


def matching(envs: list[Environment], needs: list[str]) -> list[Environment]:
    """The environments a match may pick unasked (`automatic`) whose offers hold every need."""
    return [env for env in envs if env.automatic and all(tag in env.offers for tag in needs)]


def repo_slug() -> str | None:
    """The `owner/repo` this checkout's forge remote names, lowercased, None outside a checkout or for an odd URL."""
    try:
        url = git("config", "--get", f"remote.{forge()}.url").strip()
    except (subprocess.CalledProcessError, Refused):
        return None
    return github_repo(url)


def require_offers(step: str, needs: list[str]) -> None:
    """Refuse `step` where the environment running it lacks a capability of `needs` (an empty list matches every one,
    and reads no config), naming the step, the missing capabilities, the environment, where its capabilities came from
    (~/.agents/loop.local.yml or Omnigent /v1/hosts) and the environments that do match. A host file or host rows that
    can't be read are refused too: what a step needs of its host fails closed."""
    if not needs:
        return
    host, rows = machine_host(), host_rows()
    here = running_environment(host, rows)
    if not (missing := [tag for tag in needs if tag not in here.offers]):
        return
    others = [
        e.name
        for e in matching(fleet(host, rows), needs)
        if (e.name, e.kind) != (here.name, here.kind)
    ]
    label = "cloud route" if here.kind == "cloud" else "host"
    if here.source != "runtime defaults":
        source = here.source
    elif here.kind == "cloud":
        source = f"runtime defaults; a cloud route offers {', '.join(here.offers)}"
    else:
        source = f"runtime defaults; no host.capabilities in {MACHINE_FILE}"
    raise Refused(
        f"{step} needs {', '.join(needs)}: {label} {here.name} lacks {', '.join(missing)} ({source});"
        f" matching environments: {', '.join(others) or 'none configured'}"
    )


def match_hosts(repo: str | None, needs: list[str] | None, as_json: bool) -> int:
    """`match-hosts`: the environments a match may pick (fleet, matching) whose capabilities hold every need (the
    explicit `needs`, else the policy's `land.needs`), one name a line or as JSON; read-only, exit 1 where none
    matches or the needs, policy, host file or host rows are invalid."""
    try:
        repo = (repo or repo_slug() or "").lower() or None
        if needs is None:
            needs = settings(project()[1]).get("land", {}).get("needs", [])
        else:
            needs = parse_tags(
                [t for item in needs for t in re.split(r"[\s,]+", item) if t], "--needs"
            )
        found = matching(fleet(machine_host(), host_rows()), needs)
    except Refused as exc:
        print(exc, file=sys.stderr)
        return 1
    if as_json:
        print(
            json.dumps(
                {
                    "repo": repo,
                    "needs": needs,
                    "matches": [
                        {"name": e.name, "kind": e.kind, "offers": e.offers} for e in found
                    ],
                }
            )
        )
    else:
        for env in found:
            print(env.name)
    if not found:
        print(
            f"match-hosts: no environment offers {', '.join(needs)}{f' for {repo}' if repo else ''}",
            file=sys.stderr,
        )
    return 0 if found else 1


def heavy_prefix(env: Any = None) -> list[str]:
    """The heavy wrapper's words (heavy_wrapper); none where it is unset or `none`, under a wrapped step (HEAVY_WRAPPED
    in `env`, else this process's), or where the prefix can't run (usable_prefix), which runs the step unwrapped
    under the normal host slot settings instead. Uses the pinned decision inside `pinned_wrapper()`."""
    if (os.environ if env is None else env).get(HEAVY_WRAPPED) == "1":
        return []
    active = ACTIVE_WRAPPER.get()
    return list(active[1]) if active is not None else resolve_wrapper()[1]


def resolve_prefix_executable(words: list[str]) -> str | None:
    """Resolve and cache the host-PATH absolute executable for `words` once per process; returns None (printing once
    on stderr) when the command isn't executable on PATH so the step runs unwrapped under the normal host slot
    settings (a slot, none under `GATE_SLOTS=off`). The prefix is never run to find out: a busy wrapper would read as
    missing and let the step run beside the job holding it. Caching the resolved path ensures a wrapper that vanishes
    between steps in the same process fails closed at launch rather than falling back to a step's PATH."""
    key = tuple(words)
    if key not in heavy_probed:
        found = shutil.which(words[0])
        if found:
            heavy_probed[key] = (None, os.path.abspath(found))
        else:
            reason = f"`{words[0]}` is no executable on PATH"
            heavy_probed[key] = (reason, None)
            print(
                f"heavy wrapper unavailable: {reason}; running unwrapped under the normal host slot settings",
                file=sys.stderr,
                flush=True,
            )
    return heavy_probed[key][1]


def usable_prefix(words: list[str]) -> bool:
    """Whether the prefix `words` can be launched (resolve_prefix_executable), looked up once per process."""
    return resolve_prefix_executable(words) is not None


def heavy_argv(words: Sequence[str], env: Any = None) -> list[str]:
    """A heavy step's argv: `words` behind the host's heavy wrapper (heavy_prefix), or `words` unchanged."""
    return [*heavy_prefix(env), *words]


def stop_exit(signum: int, _frame: Any) -> None:
    """A stop that nothing handled ends the run as the default would, but as an exception, so run_heavy kills the
    step's group first. Further stops are ignored, since `uv run` forwards the same signal again and a second exit
    would cut that kill short."""
    for sig in STOPS:
        signal.signal(sig, signal.SIG_IGN)
    sys.exit(128 + signum)


@contextlib.contextmanager
def stops_raise() -> Any:
    """While a heavy step runs, SIGTERM and SIGHUP still on their default handler raise SystemExit (stop_exit); one
    ignored (nohup) or handled in Python (land's `stopped`, mutate.py's) is left alone, and each is put back after.
    Outside the main thread no handler can be set, so none is."""
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    previous = {}
    for sig in STOPS:
        if signal.getsignal(sig) is signal.SIG_DFL:
            previous[sig] = signal.signal(sig, stop_exit)
    try:
        yield
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


HOST_COMMANDS = "~/.agents/host-commands"
# what the Claude Code hook that reads the same file strips before it matches: launchers, wrappers, shells
LAUNCHERS = (["swiftly", "run"], ["uv", "run"], ["python3"], ["python"])
WRAPPERS = {
    "env",
    "exec",
    "command",
    "nohup",
    "time",
    "sudo",
    "nice",
    "setsid",
    "timeout",
    "xargs",
    "stdbuf",
}
SHELLS = {"sh", "bash", "zsh", "dash"}


def host_forbids(words: Sequence[str]) -> str | None:
    """The line of the host's policy file (HOST_COMMANDS, or the file `AGENT_HOST_COMMANDS` names; one command per
    line, text after `#` is a comment) whose words begin `words`, as the Claude Code hook that reads the same file
    matches a typed command: path words by their basename, `VAR=` words and wrappers (WRAPPERS, with their options and
    a count) dropped, then launchers (LAUNCHERS) stripped as often as they lead. A shell's `-c <script>` is read
    segment by segment (`&&`, `;`, `|`). None where the file is absent or lists no such command, so a host without a
    policy runs everything."""
    path = os.path.expanduser(os.environ.get("AGENT_HOST_COMMANDS") or HOST_COMMANDS)
    try:
        with open(path, encoding="utf-8", errors="replace") as text:
            rules = [r for r in (line.split("#")[0].split() for line in text) if r]
    except OSError:
        return None

    def forbidden(command: list[str]) -> str | None:
        command = [os.path.basename(w) if "/" in w else w for w in command]
        while command and (re.match(r"\w+=", command[0]) or command[0] in WRAPPERS):
            wrapper = command[0] in WRAPPERS
            command = command[1:]
            while (
                wrapper
                and command
                and (command[0].startswith("-") or re.fullmatch(r"[\d.]+[smhd]?", command[0]))
            ):
                command = command[1:]
        if len(command) > 2 and command[0] in SHELLS and re.fullmatch(r"-\w*c\w*", command[1]):
            lexer = shlex.shlex(command[2], posix=True, punctuation_chars=True)
            lexer.whitespace_split, lexer.commenters = True, ""
            try:
                parts = list(lexer)
            except ValueError:
                parts = []
            segments, now = [], []
            for part in parts:
                if set(part) <= set("();<>|&"):
                    segments, now = [*segments, now], []
                else:
                    now.append(part)
            return next((hit for seg in [*segments, now] if seg and (hit := forbidden(seg))), None)
        while launcher := next((x for x in LAUNCHERS if command[: len(x)] == x), None):
            command = command[len(launcher) :]
        return next((" ".join(r) for r in rules if command[: len(r)] == r), None)

    return forbidden(list(words))


def run_heavy(
    words: Sequence[str], env: Any = None, budget: float | None = None, **popen: Any
) -> tuple[int, Any]:
    """Run one heavy step (a gate step, a `pre_land` check, a mutate.py test run, `heavy`) under the host's heavy
    wrapper (heavy_argv), with `popen` as Popen's other arguments: its exit code and what communicate() read from its
    stdout (None unless piped). Tracks the process group and any `setsid`-detached descendants through `job.py` so the
    caller's slot stays held until every process of the job has exited, and on timeout (`budget`), stop or exception
    stops the whole group and tracked descendants through `job.py` before returning/raising. A wrapped step's
    environment carries HEAVY_WRAPPED, and a step whose throttling the wrapper owns (wrapper_takes_slot) carries
    `GATE_SLOTS=off`. The wrapper's own exit is the step's: one that refuses or is busy never lets the step run
    unwrapped, and one that can't be started at all (an OSError launching it) is refused, the step not run."""
    if rule := host_forbids(words):
        raise Refused(
            f"no gate record for this tree: `{shlex.join(words)}` is on this host's {HOST_COMMANDS} ({rule!r}): "
            "gate it on an allowed host or in claude-cloud"
        )
    active = ACTIVE_WRAPPER.get()
    takes_slot, resolved_prefix, resolved_exe = active if active is not None else resolve_wrapper()
    prefix = (
        []
        if (os.environ if env is None else env).get(HEAVY_WRAPPED) == "1"
        else list(resolved_prefix)
    )
    job_id = job_helper.make_job_id()
    run_env = {**(os.environ if env is None else env), job_helper.JOB_ID_ENV: job_id}
    # held by heavy_slot, which drops it from os.environ: a step nested in it must not wait on its parent's lock
    if LEAD_LOCK not in os.environ:
        run_env.pop(LEAD_LOCK, None)
    # export GATE_JOBS under a held heavy slot unless the caller already set a positive count (#4175);
    # under GATE_SLOTS=off (no slot held, SLOT_HELD empty/unset) heavy slots stay completely out of the way
    jobs = str(run_env.get("GATE_JOBS", ""))
    if run_env.get(SLOT_HELD) and not (jobs.isdigit() and int(jobs) >= 1):
        run_env["GATE_JOBS"] = str(slot_jobs())
    if prefix:
        run_env[HEAVY_WRAPPED] = "1"
    # the wrapper owns throttling (`none` or a prefix that runs): a slot taker inside the step (`approvals.py heavy`,
    # the template's gate-slot, mutate.py) takes no slot and makes no slot folder either
    if takes_slot:
        run_env["GATE_SLOTS"] = "off"
    argv = [*prefix, *words]
    deadline = None if budget is None else time.monotonic() + budget
    with stops_raise():
        step = None
        record: dict[str, Any] | None = None
        try:
            try:
                step = subprocess.Popen(
                    argv,
                    env=run_env,
                    start_new_session=True,
                    **({"executable": resolved_exe} if prefix and resolved_exe else {}),
                    **popen,
                )
            except OSError as exc:
                if not prefix:
                    raise
                # the wrapper decides whether the step runs; one that can't even start never hands it over unwrapped
                raise Refused(
                    f"{MACHINE_FILE}'s host.heavy_wrapper `{shlex.join(prefix)}` can't be started ({exc}):"
                    f" `{shlex.join(words)}` did not run"
                ) from None
            record = job_helper.make_record(
                step.pid,
                argv,
                job_id=job_id,
                guardian_pid=os.getpid(),
                guardian_pgid=os.getpgrp(),
                guardian_start_id=job_helper.process_start_id(os.getpid()),
                leader_start_id=job_helper.process_start_id(step.pid),
                subreaper=False,
            )
            try:
                remaining = None if deadline is None else max(0.0, deadline - time.monotonic())
                output, _ = step.communicate(timeout=remaining)
            except subprocess.TimeoutExpired:
                job_helper.stop_job_processes(record, kill_only=True)
                step.wait()
                return TIMED_OUT, SPENT
            if not job_helper.wait_for_group_exit(record, deadline=deadline, reap=False):
                job_helper.stop_job_processes(record, kill_only=True)
                return TIMED_OUT, SPENT
        except BaseException:
            if record is not None:
                job_helper.stop_job_processes(record, kill_only=True)
            elif step is not None:
                with contextlib.suppress(OSError):
                    os.killpg(step.pid, signal.SIGKILL)
            if step is not None:
                step.wait()
            raise
    return step.returncode, output


# a host child's lead lock (heavy_slot): one heavy step at a time across a lead's parallel workers
LEAD_LOCK = "LOOP_HEAVY_LOCK"
# gatekeeper admission/nesting env vars that a repository's .gatekeeper.yml command may never forge via leading VAR=val
GATE_CONTROL_ENV = frozenset({HEAVY_WRAPPED, HEAVY_ADMITTED, SLOT_HELD, LEAD_LOCK})

# how often a run queued on a host gate slot says it still waits: wait-for kills a run whose log is silent for 300 s
SLOT_SAY_SECONDS = 60.0


def flock_saying(fd: int, said: Callable[[], None]) -> None:
    """Take fd's exclusive flock, blocking in the kernel. A wait calls `said` when it begins and again every
    SLOT_SAY_SECONDS, so a log that shows the wait never goes silent long enough for wait-for's stall check to read
    the queue as a hang."""
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        said()
        with repeating(said):
            fcntl.flock(fd, fcntl.LOCK_EX)


@contextlib.contextmanager
def repeating(call: Callable[[], None]) -> Any:
    """Call `call` every SLOT_SAY_SECONDS from a thread of its own while the block runs."""
    stop = threading.Event()

    def again() -> None:
        while not stop.wait(SLOT_SAY_SECONDS):
            call()

    caller = threading.Thread(target=again, daemon=True)
    caller.start()
    try:
        yield
    finally:
        stop.set()
        caller.join()


def saying(text: str) -> Any:
    """Print `text` every SLOT_SAY_SECONDS while the block runs, to the process's own stdout, since `land --wait`
    captures sys.stdout until landing returns: a run whose output goes to a log of its own (a batch gate) then never
    reads as a hang to wait-for's stall check."""
    return repeating(lambda: print(text, file=sys.__stdout__, flush=True))


@contextlib.contextmanager
def heavy_slot(
    name: str, out: Any = None, land: bool = False, beat: Callable[[], None] | None = None
) -> Any:
    """Hold a host gate slot (take_slot, `land` as it takes it) for one gate step: (its path, the whole seconds
    waited for it). A wait is said as `local-ci: <step>: waiting for the host gate slot: <slot_plan's line>`, again
    every SLOT_SAY_SECONDS, so the log shows how many slots the host has and which limit set that. `beat`, when given,
    is called at each of those, so the gate event is rewritten while the step waits."""
    began = time.monotonic()
    waited_any = False

    def say() -> None:
        nonlocal waited_any
        waited_any = True
        print(
            f"local-ci: {name}: waiting for the host gate slot: {slot_plan()[1]}",
            file=out or sys.stderr,
            flush=True,
        )
        if beat:
            beat()

    def say_reason(reason: str) -> None:
        nonlocal waited_any
        waited_any = True
        print(f"local-ci: {name}: {reason}", file=out or sys.stderr, flush=True)
        if beat:
            beat()

    # A host child's brief opens LOOP_HEAVY_LOCK=<path>, one lock per lead, so the lead's parallel workers run one heavy
    # step at a time: taken before the slot, saying its wait as the slot's does, and dropped from the environment while
    # held, so a nested heavy step can't wait on it (run_heavy drops it from a passed env too); restored after, so this
    # process's next heavy step takes it again.
    lead = None
    if lock := os.environ.pop(LEAD_LOCK, ""):
        try:
            Path(lock).parent.mkdir(parents=True, exist_ok=True)
            lead = os.open(lock, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
            flock_saying(lead, lambda: say_reason(f"waiting for the lead's heavy lock {lock}"))
        except BaseException:
            if lead is not None:
                os.close(lead)
            os.environ[LEAD_LOCK] = lock
            raise
    try:
        with pinned_wrapper():
            token = SLOT_SAY.set(say_reason)
            try:
                fd, path = take_slot(say, land)
            finally:
                SLOT_SAY.reset(token)
            try:
                yield path, 0 if (fd is None or not waited_any) else round(time.monotonic() - began)
            finally:
                if fd is not None:
                    os.close(fd)
    finally:
        if lead is not None:
            os.close(lead)
        if lock:
            os.environ[LEAD_LOCK] = lock


def local_ci_dir() -> Path:
    """Where local-ci keeps its records and runs: the git common dir, which every worktree of the clone shares and no
    commit carries."""
    common = Path(git("rev-parse", "--path-format=absolute", "--git-common-dir").strip())
    return common / "approvals" / "local-ci"


def recorded(tree: str, command: str) -> Path:
    """Where a local-ci pass of `command` on `tree` is recorded."""
    return local_ci_dir() / f"{tree}-{gate_key(command)}.json"


def gate_key(command: str) -> str:
    """A digest of the gate command, which names a record and stands for a command too long to publish (described)."""
    return hashlib.sha256(command.encode()).hexdigest()[:12]


def described(tree: str, commit: str, command: str) -> str:
    """A published pass's status description: the tree, the commit it ran on, and the command, or its digest when the
    command doesn't fit, so another host reads what ran and a refusal can name it; a narrowed pass's (narrowed_gate)
    says `narrowed vs <base's first 12>` first."""
    said = command
    if (base := narrowed_base(command)) is not None:
        # the base is said once, by its first 12, so the command after it fits more often
        said = f"narrowed vs {base[:12]}: {shlex.join(shlex.split(command[: -len(NARROWED)])[1:])}"
    line = f"Tree {tree} on {commit[:12]}: {said}"
    if len(line) <= DESCRIBED:
        return line
    narrowed = f"narrowed vs {base[:12]}, " if base is not None else ""
    return f"Tree {tree} on {commit[:12]}: {narrowed}sha256 {gate_key(command)}"


# how long tree_of waits for one commit's fetch, so a check never hangs on the network
TREE_FETCH_SECONDS = 60
# each (checkout, commit) tree_of already asked origin for in this run, so a missing one costs one fetch, not one per call
TREE_FETCHED: set[tuple[str, str]] = set()


def tree_of(commit: str) -> str | None:
    """The tree `commit` holds, else None. A commit the clone lacks is fetched from `origin` by itself (GitHub serves
    any commit reachable from a branch or a PR), once per run and within TREE_FETCH_SECONDS, since a bare fetch brings
    every branch and may wait on the network for ever; a failed or timed-out fetch is None."""
    with contextlib.suppress(subprocess.CalledProcessError):
        return git("rev-parse", f"{commit}^{{tree}}").strip()
    asked = (os.getcwd(), commit)
    if asked in TREE_FETCHED:
        return None
    TREE_FETCHED.add(asked)
    fetch = ["git", *SIGNING, "fetch", "--quiet", "--no-tags", forge(), commit]
    try:
        # its own process group with no pipes, so a timeout kills the transport (ssh, a credential helper) too
        run = subprocess.Popen(
            fetch, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True
        )
    except OSError:
        return None
    try:
        if run.wait(timeout=TREE_FETCH_SECONDS):
            return None
    except subprocess.TimeoutExpired:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(run.pid, signal.SIGKILL)
        run.wait()
        return None
    with contextlib.suppress(subprocess.CalledProcessError):
        return git("rev-parse", f"{commit}^{{tree}}").strip()
    return None


def checkout_state() -> tuple[str, str]:
    """HEAD and every change in the checkout, empty when it is clean."""
    # untracked files and submodule edits listed whatever status.showUntrackedFiles or submodule.*.ignore say
    status = git("status", "--porcelain", "--untracked-files=all", "--ignore-submodules=none")
    # status skips files whose index flag says so (assume-unchanged, set by core.ignoreStat; skip-worktree)
    hidden = [
        f"{line[2:]} (index flag hides its changes)\n"
        for line in git("ls-files", "-v").splitlines()
        if line[:1].islower() or line[:1] == "S"
    ]
    return git("rev-parse", "HEAD").strip(), status + "".join(hidden)


def base_branch(pr: int | None) -> str | None:
    """The branch `local-ci` diffs against: PR `pr`'s base, else the default branch (loop_events.default_branch: what
    the forge's remote says now, else the clone's recorded HEAD); None when neither answers."""
    if pr is not None:
        return str(pull_status(pr)["baseRefName"])
    return loop_events.default_branch(None, forge(), git)


DEEPEN_STEPS = 3
DEEPEN_BY = 50


def deepened(pr: int | None) -> None:
    """In a shallow clone, fetch the base (base_branch) into `refs/remotes/origin/<base>` and deepen until `git
    merge-base origin/<base> HEAD` answers (`--deepen 50` up to DEEPEN_STEPS times, then `--unshallow`), so a gate
    step that diffs against the merge base gets a ref; each step's outcome is a line on stderr. A full clone runs
    nothing, and no tracked file changes, so the tree a pass records is the same."""
    if git("rev-parse", "--is-shallow-repository").strip() != "true":
        return
    # a `local-ci <pr>` resolved its base already (policy_from)
    base = POLICY_BASE.get() or base_branch(pr)
    if base is None:
        print(
            "local-ci: shallow clone, but no base branch is known: not deepening", file=sys.stderr
        )
        return
    ref = f"{forge()}/{base}"
    spec = f"+refs/heads/{base}:refs/remotes/{ref}"

    def fetch(*flags: str) -> bool:
        done = subprocess.run(
            ["git", "fetch", "--quiet", *flags, forge(), spec],
            capture_output=True,
            text=True,
            check=False,
        )
        what = " ".join(flags) or "fetch"
        outcome = (
            "ok" if done.returncode == 0 else f"failed: {done.stderr.strip() or done.returncode}"
        )
        print(
            f"local-ci: shallow clone, git fetch {what} origin {base}: {outcome}", file=sys.stderr
        )
        return done.returncode == 0

    def found() -> bool:
        return (
            subprocess.run(
                ["git", "merge-base", ref, "HEAD"], capture_output=True, check=False
            ).returncode
            == 0
        )

    if fetch() and found():
        return
    for _ in range(DEEPEN_STEPS):
        if fetch("--deepen", str(DEEPEN_BY)) and found():
            return
    if fetch("--unshallow") and found():
        return
    print(f"local-ci: no merge base of {ref} and HEAD after deepening", file=sys.stderr)


loop_events = sibling("events")


def gate_branch() -> str | None:
    """The branch the gate gates, which names its `gate` event (events.md): the checked-out one, since a run is on the
    head it gates; none for a detached head, which has no event."""
    # ponytail: not the PR's head branch (a REST read `local-ci <pr>` does not make otherwise), so a checkout on another
    # local name than the PR's branch writes the event under its own
    # a run of named steps (`--step`) is no run of the gate, so it ends no gate event
    if ASKED.get():
        return None
    with contextlib.suppress(Exception):
        return git("symbolic-ref", "-q", "--short", "HEAD").strip() or None
    return None


def gate_url(record: dict[str, Any]) -> str:
    """Where a pass is recorded, as a gate event's `url`: the record file, or with `gate_steps` the records' directory."""
    return str(local_ci_dir() if "steps" in record else recorded(record["tree"], record["command"]))


def gate_event(branch: str | None, state: str, url: str | Callable[[], str] = "") -> None:
    """Write the `gate` event of `branch` (events.emit). It reports the gate and is no part of it, so whatever goes wrong
    in writing it is dropped and the gate's exit stays its own. `url` may be a function, called inside that guard, so a
    record that lacks a field costs the event and nothing else."""
    if branch is None:
        return
    if state != "waiting":
        ENDED["state"] = state
    # ponytail: emit's one "not pushed" warning is dropped here, since publish() already says when origin is unreachable
    with gate_event_lock, contextlib.suppress(Exception), contextlib.redirect_stderr(io.StringIO()):
        loop_events.emit("gate", branch, state, url=url() if callable(url) else url)


def run_local_ci(
    pr: int | None, head: str | None, passed: list[str] | tuple[str, ...] = ()
) -> dict[str, Any]:
    """Run the gate (with `passed`, gate) on a clean checkout (at PR `pr`'s `head`, when given) and record the pass by
    tree and command, one record per step (run_steps), each step with a pass on the tree reused; refuse a check off
    the head, on a changed tree, failing, or changing the tree, recording nothing for the step that did. The pass
    (whole): with a `host` step left in a cloud session, its `left` names it, and it is no pass on the whole gate."""
    before = checkout_state()
    if head and before[0] != head:
        raise Refused(
            f"the checkout is at {before[0]}, PR #{pr}'s head is {head}: push, or check out the head"
        )
    if before[1]:
        raise Refused(f"the tree has changes, so the check would not run on the head:\n{before[1]}")
    deepened(pr)
    tree = git("rev-parse", "HEAD^{tree}").strip()

    def changes() -> str:
        now = checkout_state()
        return head_moved(before[0], tree, now[0], git("rev-parse", "HEAD^{tree}").strip()) or (
            "" if now == before else now[1]
        )

    branch = gate_branch()
    try:
        done = run_steps(
            before[0], tree, changes, passed=passed, beat=lambda: gate_event(branch, "waiting")
        )
    except BaseException:
        # a refusal or an interrupt ends the run too: a reader must not find `waiting` left to go silent
        gate_event(branch, "failed")
        raise
    code, step = done["code"], done["step"]
    if step is not None:
        command = step["command"]
        # a failed step records nothing, so its url is the detached run's log when there is one, else empty
        log = run_files(before[0], ASKED.get())[0]
        gate_event(branch, "failed", str(log) if log.exists() else "")
        nothing = "nothing recorded" if step["legacy"] else f"nothing recorded for `{step['name']}`"
        machine = code == settings(project()[1]).get("machine_exit")
        # the lead's `wait-for --until gate` reads the run's end off the head (failed), said after the refusal
        told = (
            f"\n{failed(before[0], tree, command, code, machine)}"
            if code and not ASKED.get()
            else ""
        )
        if machine:
            raise Refused(
                f"{command} hit a machine fault (exit {code}, .gatekeeper.yml's `checks.machine_exit`): {nothing}; fix the machine,"
                f" then run it again{told}"
            )
        if code:
            raise Refused(f"{command} exited {code}: {nothing}{told}")
        raise Refused(
            f"{command} changed the checkout, so it did not run on the head as pushed:\n{done['changed']}"
        )
    result = whole(done["records"], passed, tree)
    # ponytail: with a step left for a host the gate has no result here, so it ends no event: the `waiting` one goes
    # silent (wait exit 4) rather than saying `ok` for a gate that passed in part
    if done["left"]:
        ENDED["state"] = "left"  # told apart by detach() from a run that ended without writing one
    else:
        gate_event(branch, "ok", lambda: gate_url(result))
    return result | ({"left": done["left"]} if done["left"] else {})


def run_steps(
    commit: str,
    tree: str,
    changes: Callable[[], str],
    cwd: Path | None = None,
    out: Any = None,
    passed: list[str] | tuple[str, ...] = (),
    land: bool = False,
    beat: Callable[[], None] | None = None,
) -> dict[str, Any]:
    """Run each gate step (gate_plan, with `passed`) that has no pass on `tree` (step_pass) and may run here (here),
    in order, each under the host gate slot (ran_step), and record each that passes as run on `commit`, with the
    seconds it ran and the seconds it waited for the slot (stored). A step with a pass is reused and a `host` step in a
    cloud session left, each said on one line naming where the reused pass was recorded, so the log says which steps
    ran; one reused by its inputs from another tree is recorded as `tree`'s on `commit` (rehomed). It stops at the first step that fails or changes the checkout (`changes`: what changed, empty when nothing
    did), recording nothing for it. Returns `code` (that step's exit, else 0), `step` (that step, else None),
    `changed`, `records` (each passed step's record, in order), `ran` and `left` (step names)."""
    done: dict[str, Any] = {
        "code": 0,
        "step": None,
        "changed": "",
        "records": [],
        "ran": [],
        "left": [],
    }
    for step in gate_plan(passed, every=True):
        # a gate without `gate_steps` says nothing more than it did: its one step is the gate
        say = print if not step["legacy"] else (lambda *_a, **_k: None)
        if step["on_demand"] and not ASKED.get():
            say(skipped(step))  # neither run nor left: the gate's pass does not need it
            continue
        if (found := step_pass(commit, tree, step)) is not None:
            if found.get("skipped"):
                say(
                    f"{step['name']}: not selected against {found['skipped'][:12]} before, skip record reused from"
                    f" {origin_of(found)}"
                )
            elif found["tree"] == tree:
                say(f"{step['name']}: passed on tree {tree} before, reused from {origin_of(found)}")
            else:
                say(
                    f"{step['name']}: reused, inputs unchanged since {found['tree']} (from {origin_of(found)})"
                )
                found = rehomed(found, commit, tree)
            done["records"].append(found)
            continue
        if (skip := skipped_record(commit, tree, step)) is not None:
            done["records"].append(skip)  # a skip is no run: neither `ran` nor `left`
            continue
        if not here(step):
            say(
                f"{step['name']}: no pass on tree {tree}, and it runs only where `where: {step['where']}` allows"
            )
            done["left"].append(step["name"])
            continue
        load: dict[str, Any] = {}
        code, seconds, waited = ran_step(
            step, cwd, out, load, land, **({"beat": beat} if beat else {})
        )
        done["ran"].append(step["name"])
        if code or (changed := changes()):
            return done | {"code": code, "step": step, "changed": "" if code else changed}
        record = (
            {
                "head": commit,
                "tree": tree,
                "command": step["command"],
                "exit": 0,
                "env": step["sets"],
                "time": now(),
                "host": socket.gethostname(),
                "seconds": seconds,
                "slot_wait_seconds": waited,
                **{key: load.get(key) for key in LOADED},
            }
            | step_field(step)
            | inputs_field(tree, step)
        )
        stored(record)
        say(
            f"{step['name']}: passed in {seconds} s, after {waited} s waiting for the host gate slot"
        )
        done["records"].append(record)
    return done


def rehomed(found: dict[str, Any], commit: str, tree: str) -> dict[str, Any]:
    """A pass `found` of a step on `tree` at `commit`, as the record publish pushes (#3749): one reused by its inputs
    (input_pass) from another tree becomes `tree`'s on `commit`, since under the old tree's name it reaches origin
    only where this clone pushes there itself, so a host whose pushes are brought back as the head tree's records left
    `land` none. Its inputs key, time and seconds are kept, `reused_from` names the tree and commit it ran on
    (record_message's `Reused from:` line), and it is no longer the old record branch, so publish pushes it whether or
    not that one is in origin. Where origin already holds a pass on `tree` (record_ref), that one is the record, so no
    second commit is pushed over it. A pass on `tree` itself is `found` as it is."""
    if found["tree"] == tree:
        return found
    held = record_ref(tree, found["command"], found["env"])
    if held is not None:
        return held | {key: found[key] for key in ("step",) if key in found}
    kept = {key: value for key, value in found.items() if key not in ("published", "ref")}
    return kept | {
        "head": commit,
        "tree": tree,
        "reused_from": f"tree {found['tree']} on {found['head']}",
    }


def rehomed_pass(record: dict[str, Any], commit: str) -> dict[str, Any]:
    """The gate's pass `record` (whole) on `commit`, each step reused by its inputs from another tree made the record
    of the pass's tree on `commit` (rehomed), so `local-ci` reusing a whole pass (reusable) publishes what
    `local-ci --record` running the steps would; `published` holds again only when every step's record is in origin."""
    if "steps" not in record:
        return record
    steps = [rehomed(one, commit, record["tree"]) for one in record["steps"]]
    return record | {"steps": steps, "published": all(one.get("published") for one in steps)}


def head_moved(commit: str, tree: str, now: str, now_tree: str) -> str:
    """What a gate step did to where the run stands, empty when nothing: HEAD at another commit, or another tree, clean
    or not, means the step's pass would be recorded for `tree` though the steps after it run on another (run_steps)."""
    if (now, now_tree) == (commit, tree):
        return ""
    return f"HEAD moved during the gate: it is {now} (tree {now_tree}), not {commit} (tree {tree})"


def stored(record: dict[str, Any]) -> None:
    """Write a pass this clone ran to its record file (recorded), whole or not at all: two gates on one tree and command
    run at once on two slots (gate_slots), and a plain write truncates the file first, so a reader between the two
    would find it empty. The record goes to a file of this writer's own, then replaces the shared one in one step: named
    by process and thread, since two gates in one process (threads) sharing one file would have the second's replace
    find it gone."""
    where = recorded(record["tree"], record["command"])
    where.parent.mkdir(parents=True, exist_ok=True)
    partial = where.with_name(f"{where.name}.{os.getpid()}.{threading.get_ident()}.partial")
    try:
        partial.write_text(json.dumps(record, indent=2) + "\n")
        os.replace(partial, where)
    except BaseException:
        partial.unlink(missing_ok=True)
        raise


def origin_of(record: dict[str, Any]) -> str:
    """Where a reused pass was recorded: its record branch on origin, else this clone's record of the run on a
    commit."""
    return record.get("ref") or f"this clone's record of its run on {record['head']}"


def whole(
    found: list[dict[str, Any]], passed: list[str] | tuple[str, ...] = (), tree: str | None = None
) -> dict[str, Any]:
    """The gate's pass made of its steps' passes `found`, in plan order (gate_plan): without `gate_steps`, the one
    record itself; else one built from them, as a pass is read (head, tree, command and env as gate() names them,
    exit, time, seconds and slot_wait_seconds), the newest step's commit and time, the seconds summed, and `steps`,
    each step's record. Its tree is `tree`, the one gated, when given, since a step reused by its inputs (#963)
    passed on another. Nothing writes it: each step's record is the stored and published pass."""
    plan = gate_plan(passed)
    if plan[0]["legacy"]:
        return found[0] if found else {}
    command, _, env = gate(passed)
    newest = max(found, key=lambda record: record["time"]) if found else {}
    return {
        "head": newest.get("head"),
        "tree": tree or newest.get("tree"),
        "command": command,
        "exit": 0,
        "env": env,
        "time": newest.get("time"),
        "seconds": sum(record.get("seconds", 0) for record in found),
        "slot_wait_seconds": sum(record.get("slot_wait_seconds", 0) for record in found),
        "steps": found,
        "published": all(record.get("published") for record in found),
    }


DETACHED = "APPROVALS_LOCAL_CI_HEAD"
RAN: dict[
    str, str
] = {}  # the gate command this process's local-ci ran, for the detached run to record (finished)
ENDED: dict[
    str, str
] = {}  # `state`: the end event this process wrote (`ok`, `failed`), or `left` for a host step's


def leads_its_session() -> bool:
    """Whether this process leads its own session, so no caller's process group or terminal takes it down."""
    return os.getsid(0) == os.getpid()


def run_key(head: str, steps: tuple[str, ...] = ()) -> str:
    """State-file stem for a detached local-ci run: `head` for the whole gate, or
    `<head>-step-<slug>-<hash>` when `--step` selects named steps so one hung step does not block
    another (#3620). Contains no dots so `Path.with_suffix` appends cleanly."""
    if not steps:
        return head
    ordered = tuple(dict.fromkeys(steps))
    slug = "-".join(re.sub(r"[^A-Za-z0-9_]+", "_", name).strip("_") or "step" for name in ordered)
    digest = hashlib.sha256("\0".join(ordered).encode()).hexdigest()[:8]
    return f"{head}-step-{slug[:40]}-{digest}"


def run_files(head: str, steps: tuple[str, ...] = ()) -> tuple[Path, Path, Path]:
    """The detached local-ci run's log, pid and exit files on `head` (and `steps` when `--step` is given),
    beside the records: a run is keyed by the commit (and named steps) it was started on, since its tree
    and env are known only once it runs."""
    where = local_ci_dir() / run_key(head, steps)
    return where.with_suffix(".log"), where.with_suffix(".pid"), where.with_suffix(".exit")


def since(pid: int) -> str | None:
    """When process `pid` started, as ps prints it in the C locale (so the write and every check read the same
    text), or None for no such process or a zombie (STAT starting with Z, #3620)."""
    shown = subprocess.run(
        ["ps", "-o", "stat=,lstart=", "-p", str(pid)],
        capture_output=True,
        text=True,
        check=False,
        env={**os.environ, "LC_ALL": "C"},
    )
    line = shown.stdout.strip()
    if not line:
        return None
    parts = line.split(None, 1)
    if len(parts) < 2 or parts[0].startswith("Z"):
        return None
    return parts[1].strip() or None


def lives(run: dict[str, Any]) -> bool:
    """Whether the pid file's run still lives: its pid and that process's start time, since the system hands a dead
    run's pid to the next process it starts."""
    now = since(run["pid"])
    return now is not None and now == run.get("since")


def going(started: str, exit_file: Path) -> dict[str, Any] | None:
    """The pid file's run, while it has written no exit code and its process lives; else None."""
    try:
        run = json.loads(started)
        return run if not exit_file.exists() and lives(run) else None
    except (ValueError, TypeError, KeyError):
        return None


def detach(argv: list[str]) -> int:
    """Run `local-ci` again in a session of its own, stdin from /dev/null and output to the log, and follow the log,
    exiting with its exit code, so a caller killed with its process group leaves the check to finish and record. A run
    already going on the head (and named `--step`s, #3620) is followed instead, printing its arguments, pid and how to
    stop its process group; one started with other arguments is followed to its end, then this one starts."""
    head = git("rev-parse", "HEAD").strip()
    steps = ASKED.get()
    key = run_key(head, steps)
    log, pid, exit_file = run_files(key)
    log.parent.mkdir(parents=True, exist_ok=True)
    # `waiting` before the run starts or any slow step, so a reader that waits once this returns never takes the previous
    # head's end for this one's; a pass reused on this head writes `ok` over it at once. Named-step runs write no gate event.
    if not steps:
        gate_event(gate_branch(), "waiting")
    while True:
        with open(pid, "a+") as claim:
            fcntl.flock(claim, fcntl.LOCK_EX)  # two callers at once start one run
            claim.seek(0)
            run, started = None, going(claim.read(), exit_file)
            if started is None:
                exit_file.unlink(missing_ok=True)
                ended_file(key).unlink(missing_ok=True)
                with open(log, "wb") as out, open(os.devnull) as nothing:
                    run = subprocess.Popen(
                        [sys.executable, os.path.abspath(__file__), *argv],
                        stdin=nothing,
                        stdout=out,
                        stderr=subprocess.STDOUT,
                        start_new_session=True,
                        env={**os.environ, DETACHED: key},
                    )
                started = {"pid": run.pid, "since": since(run.pid), "argv": argv}
                claim.truncate(0)
                claim.write(json.dumps(started))
        if run is None and started is not None:
            old_args = shlex.join(started.get("argv") or [])
            old_pid = started["pid"]
            verb = "waiting behind" if started.get("argv") != argv else "following"
            print(
                f"local-ci: {verb} running `approvals.py {old_args}` (pid {old_pid}); "
                f"to stop its whole process group: `kill -- -{old_pid}`",
                flush=True,
            )
        code = follow(log, exit_file, started, run)
        if not steps and not ended_file(key).exists():
            # the run wrote no end event (a refusal before the gate, `--record` on a changed tree, a child killed or
            # crashed): end it here, so a `wait` reports the end and `waiting` does not go silent. A step left for a
            # host writes `left` and keeps its `waiting` on purpose (run_local_ci).
            gate_event(gate_branch(), "failed" if code else "ok", str(log) if code else "")
        if started["argv"] == argv:
            return code


def follow(
    log: Path, exit_file: Path, started: dict[str, Any], child: subprocess.Popen[bytes] | None
) -> int:
    """Print the log as it grows until the run ends; its exit code, or 1 for a run that ended without writing one."""
    with open(log, "rb") as lines:
        while True:
            # a run this call started is its child: poll reaps it, where a zombie would still show in ps
            running = child.poll() is None if child else lives(started)
            # checked before the read, so the last read holds everything
            ended = exit_file.exists() or not running
            sys.stdout.buffer.write(lines.read())
            sys.stdout.flush()
            if ended:
                break
            time.sleep(0.2)
    try:
        return int(exit_file.read_text())
    except (OSError, ValueError):
        print(f"the detached local-ci run ended without an exit code: its log is {log}")
        return 1


def ended_file(head: str, steps: tuple[str, ...] = ()) -> Path:
    """Where the detached run on `head` records the end event it wrote (ENDED), beside its exit code."""
    return run_files(head, steps)[2].with_suffix(".event")


def ran_command_file(head: str, steps: tuple[str, ...] = ()) -> Path:
    """Where the detached run on `head` records the gate command it ran, beside its exit code."""
    return run_files(head, steps)[2].with_suffix(".command")


def finished(head: str, code: int, command: str | None = None) -> None:
    """The detached run's last step: the gate command it ran (with a head proof, under the caller's tier), then its
    exit code, written whole, after all its output."""
    sys.stdout.flush()
    sys.stderr.flush()
    _, _, exit_file = run_files(head)
    if command:
        ran_command_file(head).write_text(command + "\n")
    if ENDED.get("state"):
        ended_file(head).write_text(ENDED["state"] + "\n")
    partial = exit_file.with_suffix(".exit-partial")
    partial.write_text(f"{code}\n")
    os.replace(partial, exit_file)


# the Mergify config the pack ships, which queue_config renders with the policy's `land` batching keys
MERGIFY_TEMPLATE = Path(__file__).resolve().parents[1] / "mergify.yml"


def duration(seconds: int) -> str:
    """`seconds` as a Mergify duration: whole hours or minutes where it divides, else seconds."""
    size, unit = next(
        (s, u) for s, u in ((3600, "hour"), (60, "minute"), (1, "second")) if seconds % s == 0
    )
    count = seconds // size
    return f"{count} {unit}{'' if count == 1 else 's'}"


def queue_config(policy: str | None = None) -> str:
    """`queue-config`: the Mergify config a repo under `land.queue: mergify` commits as `.mergify.yml`, the pack's
    template (mergify.yml) with .gatekeeper.yml's `land` batching: `batch_size` (1 is one PR per entry) as the queue
    rule's `batch_size`, `batch_wait_seconds` as its `batch_max_wait_time`; a key the policy leaves out keeps the
    template's value. The policy is the checkout's own .gatekeeper.yml, not the base's, since the file it renders is
    the checkout's too."""
    if policy is None:
        policy = tree_policy(toplevel())
    return mergify_rendered(policy)


def mergify_rendered(policy: str | None) -> str:
    """queue_config's render of the policy text `policy` (None: no policy, every default): the template with the
    `land` batch keys, and its queue's `checks_timeout` set to `timeouts.run` (#2228), 1 hour as the template's with
    nothing set, so with neither the file is the template byte for byte."""
    land = settings(policy).get("land") or {}
    text = MERGIFY_TEMPLATE.read_text()
    for key, value in (
        ("batch_size", land.get("batch_size")),
        (
            "batch_max_wait_time",
            None if "batch_wait_seconds" not in land else duration(land["batch_wait_seconds"]),
        ),
        ("checks_timeout", said_span(timeouts(policy)["run"])),
    ):
        if value is not None:
            # the default rule is the first; `checks_timeout` is every queue rule's (the solo one too)
            text, found = re.subn(
                rf"^(\s+{key}:) .*$",
                rf"\g<1> {value}",
                text,
                count=0 if key == "checks_timeout" else 1,
                flags=re.MULTILINE,
            )
            if not found:
                raise Refused(f"{MERGIFY_TEMPLATE} has no `{key}` line to render")
    return text


# the host command that writes what a cloud session's proxy refuses it (#3053)
WRITE_PENDING = "`approvals.py write-pending <PR>` on the host that lands"
# the verifier's event, which cloud_verifier.py writes and a cloud session can only push as a branch
PENDING_EVENTS = ("verifier",)


def gate_refused(why: str) -> bool:
    """Whether the text of a failed write says a 403, status_refused's reading of a status write's stderr."""
    return STATUS_REFUSED in why


def origin_pass(held: str, step: dict[str, Any]) -> dict[str, Any] | None:
    """Gate step `step`'s pass on tree `held` as origin's record branch holds it, or None: never this clone's own record
    (step_pass reads that first), since a status is written only for what origin proves."""
    if step.get("unkeyed"):
        return None
    if (key := inputs_key(held, step)) is not None:
        found = origin_input_pass(key, step)
    else:
        found = record_ref(held, step["command"], step["sets"])
    return found | step_field(step) if found is not None else None


def pending_gate(number: int, head: str) -> bool:
    """Write the `gate` status on `head` of PR `number` when origin holds a pass of each step of its gate (origin_pass) and
    the head has no green `gate` status for its tree; whether it wrote one. It never runs the gate, writes nothing
    without a record, and a refused write is said and left (no retry)."""
    if (held := tree_of(head)) is None:
        print(f"PR #{number}: no tree for {head} here, so no `gate` status")
        return False
    if stated(head, PUBLISHED, lambda _status, named: named[1] == held):
        return False
    found = []
    for step in gate_plan(passed := gate_tier(number, project()[1])):
        if (record := origin_pass(held, step)) is None:
            print(
                f"PR #{number}: origin holds no pass of {step['command']} on tree {held}: no `gate` status"
            )
            return False
        found.append(record)
    if why := shown(head, whole(found, passed, held)):
        print(f"PR #{number}: the `gate` status on {head} was not written: {why}")
        return False
    print(f"PR #{number}: wrote the `gate` status on {head} from origin's pass record")
    return True


def pending_events(branch: str) -> int:
    """Push the events of `branch` (PENDING_EVENTS) that a cloud session could only push as a branch to their
    `refs/loop/<kind>/<branch>` ref, when the branch's event is newer than the ref's (seq); the number pushed.
    A push that fails (a lost race, origin unreachable) is said and left."""
    pushed = 0
    for kind in PENDING_EVENTS:
        ref = loop_events.ref_of(kind, branch)
        via = None
        try:
            held = loop_events.remote_refs(None, ref, *loop_events.branch_refs(kind, branch))
            via = next((r for r in loop_events.branch_refs(kind, branch) if r in held), None)
            if via is None:
                continue
            new = loop_events.fetch_event(None, via)
            old = loop_events.fetch_event(None, ref) if ref in held else {}
            if new.get("state") == "unknown" or new.get("seq", 0) <= old.get("seq", 0):
                continue
            loop_events.push(None, f"{new['sha']}:{ref}", lease=f"{ref}:{held.get(ref, '')}")
        except loop_events.UNREACHABLE as exc:
            loop_events.warn(f"{ref} not pushed" + (f" from {via}" if via else ""), exc)
            continue
        print(f"{branch}: pushed the {kind} event to {ref}")
        pushed += 1
    return pushed


def write_pending(numbers: Sequence[int] = ()) -> int:
    """`write-pending [N ...]`: for each named PR, else each open one, the `gate` status its head lacks where origin
    holds the pass records (pending_gate), and the events a cloud session left as branches (pending_events). A named
    PR costs one read, and the walk reads only the open-PR list (#3965). Run twice, it writes nothing the second time.
    It runs no gate; exit 0."""
    wrote = 0
    for pull in [pull_status(n) for n in numbers] or open_pulls():
        with policy_from(pull["baseRefName"]):
            wrote += pending_gate(pull["number"], pull["headRefOid"])
        wrote += pending_events(pull["headRefName"])
    print(f"write-pending: wrote {wrote}")
    return 0


def gate_record(head: str, words: list[str]) -> int:
    """`gate-record <head> [-- <command>]`: whether origin holds a pass record (record_ref) of the gate (with no command under
    `checks.affected`, of the narrowed run the selector picks, naming its exact command, #4338), each step of
    `gate_steps` (gate_plan), or of `<command>`, on `head`'s tree, so the verifier reads it instead of running the
    same tests again. A step its `select` did not pick for the head counts by its skip record, or by asking its
    `select` directly against `skip_base` when neither a pass nor a skip record exists (origin_skip, #3745, #4099).
    Exit 0 names each record branch; exit 1 names each command with
    no record and why, which the verifier then runs. A record is keyed by the tree and the command's digest
    (record_name), so another tree, another command or another test list in it is another record and never reused;
    a step whose `paths` key it by its inputs (inputs_key) is found by that key on any tree instead, naming the tree
    and key it was found by (origin_input_pass). Only origin counts, the branch `local-ci --record` pushes: never this clone's own record file, which a worker
    sharing the clone may have written, and never a worker's log or report."""
    # tree_of fetches a head this clone lacks from origin, as reusable() does
    if (held := tree_of(head)) is None:
        print(f"no tree for {head}: run the tests")
        return 1
    # a command the gate's steps (gate_plan) name is read as that step, so one keyed by its inputs (inputs_key) is
    # found by that key on any tree (origin_input_pass); any other command is keyed by the tree alone
    # (every step, so an `on_demand` one's pass is found by its key when its command is asked; the gate alone is the
    # steps it needs)
    steps = {step["command"]: step for step in gate_plan(every=True)}
    # a narrowed command (narrowed_gate) is the words of its run, then NARROWED, which shlex.join would quote
    if not words and narrowing() is not None and (base := base_branch(None)) is not None:
        # no command: the narrowed run the selector picks, the record `affected-tests --record` writes and `land` reads
        # (head_recorded), never the whole gate, which no narrowed pass records (#4338)
        point = merge_base_of(base, head)
        if point is not None and (narrowed := tests_record_words(point, head)) is not None:
            words = narrowed
            print(f"reading the narrowed record: gate-record {head} -- {shlex.join(words)}")
    if words[-1:] == [NARROWED.strip()]:
        commands = [shlex.join(words[:-1]) + NARROWED]
    else:
        commands = [shlex.join(words)] if words else [step["command"] for step in gate_plan()]
    missing = 0
    for command in commands:
        why: list[str] = []
        step = steps.get(command)
        if step is not None and (key := inputs_key(held, step)) is not None:
            record = origin_input_pass(key, step, why)
            if record is None and origin_skip(head, held, step):
                continue
            if record is None:
                missing += 1
                reason = (
                    "; ".join(why)
                    or f"origin holds no record branch of it with the inputs key {key}"
                )
                print(
                    f"no record of `{command}` with inputs {key} on tree {held}: run it ({reason})"
                )
            else:
                print(
                    f"recorded by inputs: {described(record['tree'], record['head'], command)}, as {record['ref']}"
                    f" at {record['time']}, reused on tree {held}, inputs key {key}"
                )
            continue
        written = command[: -len(NARROWED)] if narrowed_base(command) is not None else command
        record = record_ref(held, command, command_line(written, "gate")[2], why)
        if record is None and step is not None and origin_skip(head, held, step):
            continue
        if record is None:
            missing += 1
            reason = (
                "; ".join(why)
                or f"origin holds no record {RECORD_REF.format(record_name(held, command))}"
            )
            print(f"no record of `{command}` on tree {held}: run it ({reason})")
        else:
            print(
                f"recorded: {described(held, record['head'], command)}, as {record['ref']} at {record['time']}"
            )
    return 1 if missing else 0


def origin_skip(head: str, held: str, step: dict[str, Any]) -> bool:
    """gate_record's read of a skip record (#3745) and fallback to the step's selector (#4099): whether origin holds a
    skip record for gate step `step` on tree `held`, keyed as skip_pass keys it (the tree, `head`'s skip base and the
    setting), said in one line when it does. With no skip record, asks the step's `select` itself against `skip_base`
    (select_picks, run from the base, never the head): exit SELECT_SKIP_EXIT counts the step as not needed and says so;
    every other answer, an `unkeyed` step, and no skip base keep the refusal."""
    if not step.get("select") or step.get("unkeyed") or (base := skip_base(head)) is None:
        return False
    skip = record_ref(held, skip_command(step, base), step["sets"])
    if skip is not None:
        print(
            f"not selected: `{step['command']}` by its `select` against {base}, skip record {skip['ref']} at"
            f" {skip['time']}, on tree {held}"
        )
        return True
    picked, line = select_picks(head, base, step)
    if picked:
        return False
    print(f"not selected: `{step['command']}` ({line})")
    return True


def local_ci_status(head: str, steps: tuple[str, ...] = ()) -> int:
    """Say whether the detached local-ci run on `head` (and optional `steps`) is running (exit 3), passed (0) or
    failed (1), with its log; passed only when a pass on `head`'s tree under this environment is recorded: with
    `gate_steps`, of each step the run had to pass (ran_command_file), here or, for a step it reused, on origin
    (record_ref)."""
    head = git("rev-parse", "--verify", f"{head}^{{commit}}").strip()
    key = run_key(head, steps)
    log, pid, exit_file = run_files(key)
    try:
        code = int(exit_file.read_text())
    except (OSError, ValueError):
        code = None
    plain = [step["command"] for step in gate_plan() if here(step)]
    try:
        # what the run ran, one command per line, else the plain gate
        commands = ran_command_file(key).read_text().strip().splitlines() or plain
    except OSError:
        commands = plain
    command, held = "; ".join(commands), str(tree_of(head))
    single = len(commands) == 1
    # a step keyed by its inputs (inputs_key) may have passed on another tree with the same inputs
    keyed = {
        step["command"]: step
        for step in gate_plan(every=True)
        if inputs_key(held, step) is not None or step.get("select")
    }
    if code == 0 and not all(
        recorded(held, one).exists()
        or not single
        and record_ref(held, one, command_line(one, "gate")[2]) is not None
        or one in keyed
        and step_pass(head, held, keyed[one], show=False) is not None
        for one in commands
    ):
        # a run on a checkout with changes, or on another PR's head, exits 0 with no pass on this one
        print(f"exited 0 without recording a pass on {head} under the gate's command: log {log}")
        return 1
    if code is not None:
        under = f" under `{command}`" if commands != plain else ""
        if bases := sorted({base for one in commands if (base := narrowed_base(one))}):
            under += f", narrowed against {', '.join(bases)}"
        print(f"{'passed' if code == 0 else f'failed (exit {code})'} on {head}{under}: log {log}")
        return 0 if code == 0 else 1
    started = going(pid.read_text() if pid.exists() else "", exit_file)
    if started:
        print(
            f"running on {head} (pid {started['pid']}, stop with `kill -- -{started['pid']}`): log {log}"
        )
        return 3
    if log.exists():
        print(f"ended without an exit code on {head}: log {log}")
    else:
        print(f"no detached local-ci run on {head}")
    return 1


def local_ci_env() -> dict[str, str | None]:
    """The value of each variable the policy's `local_ci_env` names, None for one unset; {} without the setting."""
    policy = project()[1]
    names = settings(policy).get("local_ci_env", [])
    if bad := [name for name in names if not re.fullmatch(r"[A-Za-z_]\w*", name)]:
        raise Refused(
            f"{source(policy)}'s setting `local_ci_env` names {bad[0]!r}, which is no variable name"
        )
    return {name: os.environ.get(name) for name in sorted(names)}


def env_line(env: dict[str, str | None]) -> str:
    """The comment's line naming the environment the check ran under; unset names are left out."""
    named = [f"{name}={value}" for name, value in env.items() if value is not None]
    return f"Env: {' '.join(named) or 'default'}\n"


def reusable(
    head: str, passed: list[str] | tuple[str, ...] = (), why: list[str] | None = None
) -> dict[str, Any] | None:
    """A green pass on `head`'s tree under today's gate (with `passed`, gate), or None: a pass of each of its steps
    (gate_plan, step_pass), put together (whole). The record's `head` is the commit the pass ran on. With `why`, the
    reason origin's record branch, found, was rejected is appended to it (record_ref), and with `gate_steps` each step
    with no pass is named."""
    if (held := tree_of(head)) is None:
        return None
    found = []
    for step in gate_plan(passed):
        if (record := step_pass(head, held, step, why)) is None:
            if why is not None and not step["legacy"]:
                why.append(
                    f"the gate step `{step['name']}` ({step['command']}) has no pass on tree {held}"
                )
            return None
        found.append(record)
    return whole(found, passed, held)


def step_pass(
    head: str, held: str, step: dict[str, Any], why: list[str] | None = None, show: bool = True
) -> dict[str, Any] | None:
    """A green pass of gate step `step` (gate_plan) on tree `held` (`head`'s), or None: this clone's record, made on
    any commit with that tree, else one another clone pushed to origin for that tree (published). A record without
    `env` (0.23.1 wrote none) never matches, since nothing says what tier it ran; nor does a failed one, which is never
    recorded. With `why`, the reason origin's record branch, found, was rejected is appended to it (record_ref).
    Without `show`, origin's record is read without writing the `gate` status on `head` (published). A step whose
    `paths` give it an inputs key on `held` (inputs_key) is found by that key alone (input_pass), on any tree. A step
    `select.unkeyed` lists has none: it reads what no key covers (a live service, a rotating credential, the host), so
    the same tree can give another result, and every run decision (run_steps, reusable) runs it again. Nor does any
    step under FRESH (`local-ci --record --rerun`), which runs every step afresh. With no pass of a run, a step whose
    `select` did not pick it for the head is found by its skip record (skip_pass, #3745)."""
    if step.get("unkeyed") or FRESH.get():
        return None
    found = ran_pass(head, held, step, why, show)
    return found if found is not None else skip_pass(head, held, step, why)


def ran_pass(
    head: str, held: str, step: dict[str, Any], why: list[str] | None = None, show: bool = True
) -> dict[str, Any] | None:
    """step_pass's pass of a run of the step, never a skip record (skip_pass)."""
    if (key := inputs_key(held, step)) is not None:
        return input_pass(head, key, step, why, show)
    command, env = step["command"], step["sets"]
    try:
        record = json.loads(recorded(held, command).read_text())
    except (OSError, ValueError):
        record = None
    # the posting path reads the commit and time too: a record without them is a miss, not a crash
    if (
        isinstance(record, dict)
        and all(isinstance(record.get(key), str) for key in ("head", "time"))
        and (record.get("tree"), record.get("command"), record.get("exit"), record.get("env"))
        == (held, command, 0, env)
    ):
        return record | step_field(step)
    found = (
        published(head, held, command, env, why) if show else record_ref(held, command, env, why)
    )
    return found | step_field(step) if found is not None else None


# gate_steps' `select` (#3745): the exit by which a step's selector says the head needs no run of the step; any other
# exit but 0 (it picks the step) is a selector that could not tell, so the step runs
SELECT_SKIP_EXIT = 10
# how long a selector may take before it counts as one that could not tell
SELECT_SECONDS = 600
# a skip record's command: the step's, then what keys the skip beside the tree, so a record name never meets a pass's
SKIPPED_BY = " (not selected vs {base}, setting {setting})"
# each (base branch, head) skip_base already asked git about in this run
SKIP_BASES: dict[tuple[str, str], str | None] = {}


def skip_base(head: str) -> str | None:
    """The commit a step's `select` judges `head` against, and its skip record is keyed by: the merge base of `head`
    with the policy's base branch (policy_from, else the default branch), so a base that moves on leaves it as it
    was, while a merge of the base into the PR, which changes the tree, gives another. None where git can't answer."""
    branch = POLICY_BASE.get() or base_branch(None)
    if branch is None:
        return None
    if (branch, head) not in SKIP_BASES:
        # a None (a head not fetched yet) is asked again, so a long `land --wait` never keeps a miss
        if (found := merge_base_of(branch, head)) is None:
            return None
        SKIP_BASES[(branch, head)] = found
    return SKIP_BASES[(branch, head)]


def skip_command(step: dict[str, Any], base: str) -> str:
    """The command a skip record of `step` is recorded and published under (record_name): the step's command, the base
    its selector judged against and a digest of the `gate_steps` setting (which holds every step's command and
    `select`), so a skip counts only for that tree, that base and that setting, never as a pass of a run."""
    setting = hashlib.sha256(json.dumps(step["setting"], sort_keys=True).encode()).hexdigest()[:12]
    return step["command"] + SKIPPED_BY.format(base=base, setting=setting)


def skip_pass(
    head: str, held: str, step: dict[str, Any], why: list[str] | None = None
) -> dict[str, Any] | None:
    """A skip record of gate step `step` on tree `held` (`head`'s) whose key still matches (skip_command: the tree,
    `head`'s skip base and the setting), or None: this clone's, else origin's record branch, read as record_ref reads
    a pass. Only a step with `select` has one, never one `select.unkeyed` lists (whose every run decision runs it) or
    under FRESH; its `skipped` field is the base it was judged against."""
    if (
        not step.get("select")
        or step.get("unkeyed")
        or FRESH.get()
        or (base := skip_base(head)) is None
    ):
        return None
    command, env = skip_command(step, base), step["sets"]
    try:
        record = json.loads(recorded(held, command).read_text())
    except (OSError, ValueError):
        record = None
    if not (
        isinstance(record, dict)
        and all(isinstance(record.get(key), str) for key in ("head", "time"))
        and (record.get("tree"), record.get("command"), record.get("exit"), record.get("env"))
        == (held, command, 0, env)
    ):
        record = record_ref(held, command, env, why)
    return None if record is None else record | step_field(step) | {"skipped": base}


def select_picks(commit: str, base: str, step: dict[str, Any]) -> tuple[bool, str]:
    """Whether gate step `step`'s `select` picks `commit` against `base`, and the line that says why. The selector
    runs from a detached worktree of `base`, never from the head, so a PR can't pick its own judge, with no shell,
    `GATE_BASE`, `GATE_HEAD` and `GATE_STEP` set; exit 0 picks the step, SELECT_SKIP_EXIT does not, and anything
    else (another exit, no worktree, no start, over SELECT_SECONDS) picks it, since the step's inputs may have
    changed."""
    name = step["name"]
    _, words, sets = command_line(step["select"], f"gate_steps.{name}.select")
    # under the git common dir, as batch_tree's, so a tool that trusts the clone's path (mise) trusts it too
    root = (
        Path(git("rev-parse", "--path-format=absolute", "--git-common-dir").strip())
        / "approvals"
        / "select"
    )
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="gate-select-", dir=root) as scratch:
        where = Path(scratch) / "base"
        try:
            git("worktree", "add", "-q", "--detach", str(where), base)
        except (subprocess.CalledProcessError, OSError) as exc:
            cause = " ".join((getattr(exc, "stderr", None) or str(exc)).split())
            return (
                True,
                f"{name}: its `select` could not run from the base {base[:12]} ({cause}), so the step runs",
            )
        try:
            ran = subprocess.run(
                words,
                cwd=where,
                env=os.environ | sets | {"GATE_BASE": base, "GATE_HEAD": commit, "GATE_STEP": name},
                capture_output=True,
                text=True,
                timeout=SELECT_SECONDS,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            return True, f"{name}: its `select` did not answer ({exc}), so the step runs"
        finally:
            with contextlib.suppress(subprocess.CalledProcessError, OSError):
                git("worktree", "remove", "--force", str(where))
            with contextlib.suppress(subprocess.CalledProcessError, OSError):
                git("worktree", "prune")
    said = " ".join((ran.stdout + ran.stderr).split())[:300]
    said = f": {said}" if said else ""
    if ran.returncode == SELECT_SKIP_EXIT:
        return False, f"{name}: not selected for {commit[:12]} against {base[:12]}{said}"
    if ran.returncode == 0:
        return True, f"{name}: selected for {commit[:12]} against {base[:12]}{said}"
    return True, f"{name}: its `select` exited {ran.returncode}{said}, so the step runs"


def skipped_record(commit: str, tree: str, step: dict[str, Any]) -> dict[str, Any] | None:
    """run_steps' skip record of `step` on `commit`'s `tree` when its `select` does not pick it (select_picks), said in one
    line either way, or None: a step with no `select`, a run under FRESH, no skip base, or a selector that picks it.
    Stored here; published as any step's pass is, under its own command (skip_command)."""
    if not step.get("select") or step.get("unkeyed") or FRESH.get():
        return None
    if (base := skip_base(commit)) is None:
        print(f"{step['name']}: no merge base to judge its `select` against, so the step runs")
        return None
    picked, line = select_picks(commit, base, step)
    print(line)
    if picked:
        return None
    record = {
        "head": commit,
        "tree": tree,
        "command": skip_command(step, base),
        "exit": 0,
        "env": step["sets"],
        "time": now(),
        "host": socket.gethostname(),
        "seconds": 0,
        "slot_wait_seconds": 0,
    } | step_field(step)
    stored(record)
    return record | {"skipped": base}


def input_pass(
    head: str,
    key: str,
    step: dict[str, Any],
    why: list[str] | None = None,
    show: bool = True,
) -> dict[str, Any] | None:
    """A green pass of gate step `step` on any tree whose inputs key (inputs_key) is `key`, or None: this
    clone's record of the step's command holding `key`, else origin's record branch for a tree whose `Inputs:` line
    says it (input_candidates), sound as record_ref reads one. Either counts only when today's `paths` give its own
    tree the same key, so a record saying a key its tree doesn't hold counts for nothing; of this clone's, the newest.
    With `why` and `show` as step_pass's."""
    command, env, name = step["command"], step["sets"], step["name"]
    found = []
    with contextlib.suppress(OSError):
        for path in local_ci_dir().glob(f"*-{gate_key(command)}.json"):
            try:
                record = json.loads(path.read_text())
            except (OSError, ValueError):
                continue
            if (
                isinstance(record, dict)
                and all(isinstance(record.get(field), str) for field in ("head", "time", "tree"))
                and (
                    record.get("command"),
                    record.get("exit"),
                    record.get("env"),
                    record.get("step"),
                    record.get("inputs"),
                )
                == (command, 0, env, name, key)
                and inputs_key(record["tree"], step) == key
            ):
                found.append(record)
    if found:
        return max(found, key=lambda record: record["time"])
    record = origin_input_pass(key, step, why)
    if record is not None and show:
        shown(head, record)
    return record


def origin_input_pass(
    key: str, step: dict[str, Any], why: list[str] | None = None
) -> dict[str, Any] | None:
    """input_pass's read of origin alone: the record branch of gate step `step`'s command, on a tree whose `Inputs:`
    line says `key` (input_candidates) and whose own tree today's `paths` give that key, sound as record_ref reads
    one, or None. With `why` as record_ref's."""
    command, env = step["command"], step["sets"]
    for tree in input_candidates(command, key, why):
        record = record_ref(tree, command, env, why, inputs=key)
        if record is not None and inputs_key(tree, step) == key:
            return record | step_field(step)
    return None


def input_candidates(command: str, key: str, why: list[str] | None = None) -> list[str]:
    """The trees of origin's record branches of `command` whose message says the inputs key `key` (record_message),
    each still to be read as record_ref reads one; origin unreachable: none, with the reason appended to `why`."""
    trees = []
    try:
        # an inputs-keyed pass a cloud session pushed holds `-<inputs>` after the key (fallback_name, #4373)
        key_of = gate_key(command)
        listed = [[commit, ref] for commit, ref in record_listing(f"*-{key_of}", f"*-{key_of}-*")]
        if not listed:
            return []
        names = {ref: ref.rsplit("/", 1)[1] for _, ref in listed}
        git(
            "fetch",
            "-q",
            "--no-tags",
            forge(),
            *(f"+{ref}:refs/loop/records/{name}" for ref, name in names.items()),
        )
        for commit, ref in listed:
            message = git("cat-file", "commit", commit).partition("\n\n")[2]
            tree = names[ref].split("-", 1)[0]
            if f"{INPUTS}{key}" in message.splitlines()[1:] and tree not in trees:
                trees.append(tree)
    except (subprocess.CalledProcessError, OSError, ValueError) as exc:
        if why is not None:
            cause = " ".join((getattr(exc, "stderr", None) or str(exc)).split())
            why.append(f"origin's record branches for `{command}` could not be read: {cause}")
        return []
    return trees


def inputs_field(tree: str, step: dict[str, Any]) -> dict[str, str]:
    """A gate step's record's `inputs` field, its inputs key on `tree` (inputs_key); none for a step keyed by tree."""
    key = inputs_key(tree, step)
    return {"inputs": key} if key else {}


def step_field(step: dict[str, Any]) -> dict[str, str]:
    """A gate step's record's `step` field, its name; none for the one step of a gate without `gate_steps`."""
    return {} if step["legacy"] else {"step": step["name"]}


def published(
    head: str,
    held: str,
    command: str,
    env: dict[str, str] | None = None,
    why: list[str] | None = None,
) -> dict[str, Any] | None:
    """A pass of `command` (setting `env`, default the gate's) on `head`'s tree `held` that a clone pushed to origin
    as its record branch (publish, record_ref), as a record, or None. It is the one route another clone's pass is read
    by: a `gate` status is only shown, never read, since anyone who can write one may type it. A reader that finds the
    record writes the `gate` status on `head`, so the PR shows the pass, where the token allows."""
    record = record_ref(held, command, env if env is not None else gate()[2], why)
    if record is not None:
        shown(head, record)
    return record


def record_name(tree: str, command: str) -> str:
    """A pushed record's name: the tree it passed on and the gate command's digest (gate_key)."""
    return f"{tree}-{gate_key(command)}"


# a pushed record's lines for the seconds its run took and waited for the host gate slot (record_message)
TIMED = {"seconds": "Seconds: ", "slot_wait_seconds": "Slot wait seconds: "}
# a record's fields and a pushed record's lines for the host's load at the step's start (host_load), and the line for
# its inputs key (inputs_key)
LOADED = {"load_1m": "Load 1m: ", "swap_used_mb": "Swap used MB: "}
INPUTS = "Inputs: "
# a pushed record's line for the tree and commit a pass reused by its inputs ran on (rehomed)
REUSED_FROM = "Reused from: "


def record_message(record: dict[str, Any]) -> str:
    """A pushed record's commit message: the status description (described), then the env the gate ran under, and
    the seconds it ran and waited for the slot where the record holds them (TIMED)."""
    env = record.get("env", gate()[2])
    timed = "".join(
        f"{line}{record[key]}\n" for key, line in TIMED.items() if isinstance(record.get(key), int)
    )
    loaded = "".join(
        f"{line}{record[key]}\n"
        for key, line in LOADED.items()
        if type(record.get(key)) in (int, float)
    )
    inputs = f"{INPUTS}{record['inputs']}\n" if record.get("inputs") else ""
    source = f"{REUSED_FROM}{record['reused_from']}\n" if record.get("reused_from") else ""
    return (
        f"{described(record['tree'], record['head'], record['command'])}\n\n"
        f"Env: {json.dumps(env, sort_keys=True)}\n{timed}{loaded}{inputs}{source}"
    )


def record_ref(
    held: str,
    command: str,
    env: dict[str, str],
    why: list[str] | None = None,
    inputs: str | None = None,
) -> dict[str, Any] | None:
    """A pass of `command` under `env` on tree `held` pushed to origin as its record branch (push_record), as a
    record, or None. Only origin is read, the repo `land` pushes its lock to, so a branch on a PR's fork never counts:
    one in the base repo is its write access. The branch's commit must hold `held` as its tree, its parent the commit
    its description names, and the env line `env`, so a record whose content is not what its name says counts for
    nothing. origin unreachable: None, so `local-ci <pr>` refuses unless it is given `--run`. With `why`, a line
    naming the branch found and why it was rejected (or that origin could not be read) is appended to it, so the
    refusal says what to push. Its names: `<tree>-<key>` under refs/loop/gate/ and as a branch, and the branch a cloud
    session's push falls back to for an inputs-keyed pass, `<tree>-<key>-<inputs>` (fallback_name), or that name
    under refs/loop/gate/ once the record workflow moves it, whose `Inputs:` line must start with that tail (#4373).
    Of the sound ones, the newest; with `inputs`, the newest whose `Inputs:` line says it, so a newer pass of the
    command on `held` with other inputs does not hide it."""
    name = record_name(held, command)
    patterns = [
        form.format(tail) for tail in (name, f"{name}-*") for form in (RECORD_REF, RECORD_BRANCH)
    ]
    try:
        listed = git("ls-remote", forge(), *patterns).split()
    except (subprocess.CalledProcessError, OSError) as exc:
        if why is not None:
            cause = " ".join((getattr(exc, "stderr", None) or str(exc)).split())
            why.append(
                f"origin's record branch {RECORD_REF.format(name)} could not be read: {cause}"
            )
        return None
    held_refs = dict(zip(listed[1::2], listed[0::2]))
    # the exact names first, as before #4373, then the inputs-tailed ones; a rerun's tail is not this pass
    candidates = [form.format(name) for form in (RECORD_REF, RECORD_BRANCH)]
    candidates += sorted(
        ref
        for ref in held_refs
        if ref not in candidates and INPUTS_TAIL.fullmatch(ref.rsplit("/", 1)[1][len(name) :])
    )
    found: list[dict[str, Any]] = []
    rejected: list[str] = []
    for ref in (ref for ref in candidates if ref in held_refs):
        record, cause = read_record(ref, held_refs[ref], held, command, env)
        if record is not None and inputs is not None and record.get("inputs") != inputs:
            rejected.append(
                f"origin holds the record branch {ref}, but its inputs key is not {inputs}"
            )
        elif record is not None:
            found.append(record)
        else:
            rejected.append(cause)
    if found:
        return max(found, key=lambda record: record["time"])
    if why is not None:
        why.extend(rejected)
    return None


def read_record(
    ref: str, commit: str, held: str, command: str, env: dict[str, str]
) -> tuple[dict[str, Any] | None, str]:
    """record_ref's reading of origin's `ref` at `commit`: the record, or None and the line saying why it is not
    this pass of `command` under `env` on `held` (or that it could not be read)."""
    tail = ref.rsplit("/", 1)[1]
    try:
        git("fetch", "-q", "--no-tags", forge(), f"+{ref}:refs/loop/records/{tail}")
        body = git("cat-file", "commit", commit)
    except (subprocess.CalledProcessError, OSError) as exc:
        cause = " ".join((getattr(exc, "stderr", None) or str(exc)).split())
        return None, f"origin's record branch {ref} could not be read: {cause}"
    header, _, message = body.partition("\n\n")
    fields = [line.split(" ", 1) for line in header.splitlines()]
    trees = [value for key, value in fields if key == "tree"]
    parents = [value for key, value in fields if key == "parent"]
    committed = [value for key, value in fields if key == "committer"]
    lines = message.splitlines()
    env_wanted = f"Env: {json.dumps(env, sort_keys=True)}"
    if trees != [held]:
        rejected = f"its commit holds the tree {' '.join(trees) or 'none'}, not {held}"
    elif len(parents) != 1:
        rejected = f"its commit has {len(parents)} parents, not the one commit the pass ran on"
    elif not lines or lines[0] != described(held, parents[0], command):
        found = repr(lines[0]) if lines else "nothing"
        rejected = f"its description reads {found}, not {described(held, parents[0], command)!r}"
    elif env_wanted not in lines[1:]:
        rejected = f"its message lacks the line {env_wanted!r}, the env the gate runs under now"
    elif not committed:
        rejected = "its commit names no committer, so its time is unknown"
    else:
        rejected = ""
    inputs = [line[len(INPUTS) :] for line in lines[1:] if line.startswith(INPUTS)]
    inputs_tail = tail[len(record_name(held, command)) + 1 :]
    if not rejected and inputs_tail and not (inputs and inputs[0].startswith(inputs_tail)):
        rejected = (
            f"its name ends in the inputs key {inputs_tail}, which its `Inputs:` line does not say"
        )
    if rejected:
        return None, f"origin holds the record branch {ref}, but it is not this pass: {rejected}"
    when = int(committed[0].rsplit(" ", 2)[1])
    # a record pushed before #940 names no seconds: still a pass, with its seconds unknown
    timed = {
        key: int(line[len(prefix) :])
        for key, prefix in TIMED.items()
        for line in lines[1:]
        if line.startswith(prefix) and line[len(prefix) :].isdigit()
    }
    loaded: dict[str, Any] = {}
    for key, prefix in LOADED.items():
        for line in lines[1:]:
            if line.startswith(prefix):
                with contextlib.suppress(ValueError):
                    value = float(line[len(prefix) :])
                    loaded[key] = int(value) if key == "swap_used_mb" else value
    return {
        "head": parents[0],
        "tree": held,
        "command": command,
        "exit": 0,
        "env": env,
        "time": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(when)),
        **timed,
        **loaded,
        **({"inputs": inputs[0]} if inputs else {}),
        "published": True,
        "ref": ref,
    }, ""


# where a checkout carries the gatekeeper, which main's `gate-record` reads records with (the pack's own repo, a vendored copy)
GATEKEEPER_COPIES = (
    "gatekeeper/skills/gatekeeper/scripts/gatekeeper.py",
    ".agents/skills/gatekeeper/scripts/gatekeeper.py",
    ".claude/skills/gatekeeper/scripts/gatekeeper.py",
    ".agents/plugins/gatekeeper/skills/gatekeeper/scripts/gatekeeper.py",
)
RECORD_NAMES = re.compile(r'^(RECORD_BRANCH|RECORD_REF) = "([^"\n]*)"', re.MULTILINE)


def stale_copy() -> str | None:
    """Why this running copy must not write a record: the gatekeeper `origin/main` carries names its records
    (RECORD_REF, RECORD_BRANCH) differently, so a pass written here lands where main's `gate-record` does not read it
    and a green run is lost without a word (#4329). A cloud VM may hold an older copy preinstalled in its image.
    None when no copy is in origin/main's tree, none can be read, or the names agree: the check refuses only on a
    difference it read. ponytail: it compares names, not versions, so a copy that differs in anything else passes."""
    try:
        top = toplevel()
        # its own globals, not __file__: approvals.py runs this source in its namespace, where __file__ is the shim
        mine = {"RECORD_BRANCH": RECORD_BRANCH, "RECORD_REF": RECORD_REF}
        for path in GATEKEEPER_COPIES:
            try:
                theirs = dict(
                    RECORD_NAMES.findall(
                        git("-C", str(top), "show", f"{forge()}/{default_branch()}:{path}")
                    )
                )
            except subprocess.CalledProcessError:
                continue
            if theirs and any(mine.get(key) != value for key, value in theirs.items()):
                return (
                    f"this copy of the gatekeeper names its records {mine}, but the default branch's {path} names them"
                    f" {theirs}: a record written here would not be read by main's gate-record. Run the checkout's"
                    " own copy (or a current pack clone) instead of an older preinstalled one"
                )
    except (OSError, subprocess.CalledProcessError, Refused):
        return None
    return None


def record_held(ref: str, record: dict[str, Any]) -> bool:
    """Whether origin's `ref` already holds `record`: a commit on the record's tree, its parent the commit the pass
    ran on, its message the same status description and Env line. The commit's time may differ (a second pass's
    `now()`), which is why a plain push of it is refused as non-fast-forward though nothing differs (#4336). Its
    `Inputs:` line must match too, since a pass with other inputs is another record (#4373)."""
    try:
        listed = git("ls-remote", forge(), ref).split()
        if ref not in listed[1::2]:
            return False
        git("fetch", "-q", "--no-tags", forge(), f"+{ref}:refs/loop/records/held")
        body = git("cat-file", "commit", listed[listed.index(ref) - 1])
    except (subprocess.CalledProcessError, OSError):
        return False
    header, _, message = body.partition("\n\n")
    fields = [line.split(" ", 1) for line in header.splitlines() if " " in line]
    lines = message.splitlines()
    wanted = record_message(record).splitlines()
    return (
        [v for k, v in fields if k == "tree"] == [record["tree"]]
        and [v for k, v in fields if k == "parent"] == [record["head"]]
        and bool(lines)
        and lines[0] == wanted[0]
        and f"Env: {json.dumps(record.get('env', gate()[2]), sort_keys=True)}" in lines[1:]
        # a pass with other inputs on the same tree and head is another record (#4373)
        and [line for line in lines[1:] if line.startswith(INPUTS)]
        == [line for line in wanted[1:] if line.startswith(INPUTS)]
    )


def push_record(record: dict[str, Any]) -> str:
    """Push a pass to origin as its record branch (RECORD_BRANCH) on a commit holding its tree, its parent the commit
    it ran on, its message the status description and env (record_message), and return the ref. The commit's author,
    committer and dates are fixed, so pushing a pass again pushes the same commit. A ref origin already holds with the
    same tree, parent, description and env is success, said in a line, though its time differs (#4336); one holding
    anything else stays refused. Refused: CalledProcessError."""
    if why := stale_copy():
        raise Refused(why)
    name = record_name(record["tree"], record["command"])
    if RERUN_VAR in (
        record.get("env") or {}
    ):  # a rerun's name ends in a run id, so reruns of a tree pile up (#3256)
        name = f"{name}-{secrets.token_hex(4)}"
    commit = record_commit(record)
    ref = RECORD_REF.format(name)
    try:
        git("push", "-q", "--no-verify", forge(), f"{commit}:{ref}")
    except (
        subprocess.CalledProcessError
    ):  # a cloud session's proxy refuses a ref outside refs/heads/ (#2821)
        if record_held(ref, record):
            print(f"record already in origin as {ref}: nothing to push")
            return ref
        fallback = fallback_name(name, record)
        if fallback == name and ref in git("ls-remote", forge(), ref).split()[1::2]:
            raise  # origin holds the ref with other content and the branch has its name: no way round it
        ref = RECORD_BRANCH.format(fallback)
        try:
            git("push", "-q", "--no-verify", forge(), f"{commit}:{ref}")
        except subprocess.CalledProcessError:
            if record_held(ref, record):
                print(f"record already in origin as {ref}: nothing to push")
                return ref
            raise
    return ref


def fallback_name(name: str, record: dict[str, Any]) -> str:
    """The name push_record's fallback branch (RECORD_BRANCH) takes for `record` named `name`: with an inputs key
    (inputs_key) and no rerun tail, `name` plus `-<the key's first 12 digits>` (INPUTS_TAIL), so two passes of one
    command on one tree with other inputs are two branches, not a non-fast-forward refusal (#4373); else `name`."""
    inputs = record.get("inputs")
    if isinstance(inputs, str) and re.fullmatch(r"[0-9a-f]{12,}", inputs) and name.count("-") == 1:
        return f"{name}-{inputs[:12]}"
    return name


def record_commit(record: dict[str, Any]) -> str:
    """The commit push_record pushes for a pass: its tree, its parent the commit the pass ran on, its message
    record_message, with fixed author, committer and dates, so the same pass always makes the same commit."""
    when = {"GIT_COMMITTER_DATE": record["time"], "GIT_AUTHOR_DATE": record["time"]}
    return subprocess.run(
        [
            "git",
            "commit-tree",
            record["tree"],
            "-p",
            record["head"],
            "-m",
            record_message(record),
        ],
        check=True,
        capture_output=True,
        text=True,
        env=os.environ | RECORDER | (when if record.get("time") else {}),
    ).stdout.strip()


LANDED_RECORD = "Landed: record "
LANDED_NO_RECORD = "Landed: no record"


def landed_record(head: str) -> str:
    """The `land` status description a landed head keeps once drop_records has deleted its record refs (#2310): `Landed:
    record <name>[, <name>...]`, each name the tail of a `loop-gate/` record branch on the head's tree (`<tree>-<key>`),
    or `Landed: no record` where origin holds none (or can't be read), so `loop_metrics.py` counts the merges that had
    none."""
    held = tree_of(head)
    try:
        listed = record_listing(f"{held}-*") if held else []
    except (subprocess.CalledProcessError, OSError):
        listed = []
    names = sorted(ref.rsplit("/", 1)[1] for _, ref in listed)
    return (LANDED_RECORD + ", ".join(names))[:140] if names else LANDED_NO_RECORD


# origin's marker that the upgrade sweep (upgrade_sweep) ran in full: a host pushes it, a cloud session can't
SWEPT = "refs/loop/swept"
# the loop events' old branch forms, and where each belongs (events.py's BRANCH_PREFIXES)
EVENT_BRANCHES = ("refs/heads/loop-event/", "refs/heads/claude/loop-event/")


def upgrade_sweep(force: bool = False) -> None:
    """The one sweep an existing repo needs after the move of records and events off `refs/heads/` (#2821), run by the
    first `land` that finds no `SWEPT` marker on origin, and by `prune-records` at any time (`force`):
    1. every `loop-gate/` and `loop-event/` branch moves to its `refs/loop/` name and is deleted (a branch whose name
       is already held there is only deleted);
    2. every `claude/*` branch that is no open PR's head and whose PR, found by its head branch, is merged or closed is
       deleted. A branch that never had a PR may be unlanded work: it stays, and the line says how many.
    Only a host deletes: a refusal is said and the branch stays for the next sweep, which the marker is not written
    before. Origin or GitHub unreadable: nothing is done, silently, since a land must never fail on it."""
    try:
        listed = sha_by_ref_of(
            git(
                "ls-remote",
                forge(),
                SWEPT,
                "refs/heads/loop-gate/*",
                *(f"{p}*" for p in EVENT_BRANCHES),
                "refs/heads/claude/*",
                "refs/loop/*",
            )
        )
    except (subprocess.CalledProcessError, OSError):
        return
    if SWEPT in listed and not force:
        return
    moves: dict[str, str] = {}  # branch ref -> the refs/loop/ name it becomes
    # an open PR's record branch stays a branch: the independent rerun's check asks the forge who pushed that branch
    # (rerun_gap, pusher), which the forge's activity list answers for `refs/heads/` alone. drop_records deletes it by
    # its own rule once the PR is closed. With the open PRs unreadable, none of them moves.
    held_open: set[str | None] | None = None
    if any(ref.startswith("refs/heads/loop-gate/") for ref in listed):
        try:
            held_open = {tree_of(head) for head in open_heads()}
        except (subprocess.CalledProcessError, OSError, ValueError):
            held_open = None
    for ref in listed:
        if ref.startswith("refs/heads/loop-gate/"):
            name = ref.removeprefix("refs/heads/loop-gate/")
            if held_open is None or None in held_open or name.split("-", 1)[0] in held_open:
                continue
            moves[ref] = RECORD_REF.format(name)
        for prefix in EVENT_BRANCHES:
            if ref.startswith(prefix):
                moves[ref] = f"refs/loop/{ref.removeprefix(prefix)}"
    gone: list[str] = []
    refused = False
    for ref, dest in sorted(moves.items()):
        try:
            if dest not in listed:
                git("fetch", "-q", "--no-tags", forge(), f"+{ref}:refs/loop/upgrading")
                git("push", "-q", "--no-verify", forge(), f"refs/loop/upgrading:{dest}")
            git("push", "-q", "--no-verify", forge(), f":{ref}")
            gone.append(ref)
        except subprocess.CalledProcessError as exc:
            refused = True
            print(f"{ref} was not moved to {dest}: {' '.join((exc.stderr or '').split())}")
    with contextlib.suppress(subprocess.CalledProcessError):
        git("update-ref", "-d", "refs/loop/upgrading")
    branches = sorted(
        ref
        for ref in listed
        if ref.startswith("refs/heads/claude/")
        and not ref.startswith(EVENT_BRANCHES[1])
        and ref not in moves
    )
    deleted, kept = 0, 0
    if branches:
        try:
            pulls = github.rest_pages(
                "pulls?state=all&per_page=100",
                ".[] | select(.head.repo.full_name == .base.repo.full_name) | {state, ref: .head.ref}",
            )
        except (subprocess.CalledProcessError, OSError, ValueError):
            return  # whether a PR is open is unknown: no claude/ branch is touched
        opened = {p["ref"] for p in pulls if p["state"] == "open"}
        done = {p["ref"] for p in pulls if p["state"] != "open"} - opened
        for ref in branches:
            name = ref.removeprefix("refs/heads/")
            if name not in done:
                kept += name not in opened
                continue
            try:
                git("push", "-q", "--no-verify", forge(), f":{ref}")
                deleted += 1
            except subprocess.CalledProcessError as exc:
                refused = True
                print(f"{ref} was not deleted: {' '.join((exc.stderr or '').split())}")
    if gone or deleted or kept:
        print(
            f"upgrade sweep: {len(gone)} loop-gate/loop-event branches moved, {deleted} merged or closed claude/ "
            f"branches deleted, {kept} claude/ branches kept (no PR of their own)"
        )
    if (gone or branches) and not refused and SWEPT not in listed:
        with contextlib.suppress(subprocess.CalledProcessError, OSError):
            marker = subprocess.run(
                [
                    "git",
                    "commit-tree",
                    git("hash-object", "-t", "tree", os.devnull).strip(),
                    "-m",
                    "upgrade sweep done [skip ci]",
                ],
                check=True,
                capture_output=True,
                text=True,
                env=os.environ | RECORDER,
            ).stdout.strip()
            git("push", "-q", "--no-verify", forge(), f"{marker}:{SWEPT}")


def sha_by_ref_of(listing: str) -> dict[str, str]:
    """`ls-remote`'s lines as {ref: commit}."""
    return {
        ref: commit
        for commit, _, ref in (line.partition("\t") for line in listing.splitlines())
        if ref
    }


def live_input_keys(open_trees: set[str | None] | None) -> set[str] | None:
    """The `inputs_key` values of every gate step declaring `paths` across the default branch and readable open PRs
    (#4162, #4176): a record carrying one of these `Inputs:` keys remains reusable while within INPUTS_RECORD_AGE.
    Returns None (fail closed) whenever `gate_plan()`, `origin/<default_branch>`, or its `inputs_key` cannot be read
    for a policy that declares `paths` steps, so `drop_records()` deletes nothing rather than risking data loss."""
    try:
        steps = [step for step in gate_plan() if step.get("paths")]
    except (Refused, subprocess.CalledProcessError, OSError, ValueError):
        return None
    if not steps:
        return set()
    try:
        base_tree = tree_of(f"{forge()}/{default_branch()}")
    except (subprocess.CalledProcessError, OSError, ValueError):
        return None
    if not base_tree:
        return None
    trees: set[str] = {base_tree} | {tree for tree in (open_trees or set()) if tree}
    try:
        return {
            key for tree in trees for step in steps if (key := inputs_key(tree, step)) is not None
        }
    except (subprocess.CalledProcessError, OSError, ValueError):
        return None


def _record_meta(mirror: str, rest: str) -> tuple[bool, str | None, bool]:
    """Read a record commit's `(is_rerun, inputs_key, readable)` from `mirror` (#4176). Rerun records (identified by
    a rerun ref suffix or `RERUN_VAR` in `Env:`) are excluded from inputs-keyed retention overrides."""
    if "-" in rest and not INPUTS_TAIL.fullmatch(rest[rest.index("-") :]):
        return (
            True,
            None,
            True,
        )  # a rerun's name ends in a run id; an inputs tail (#4373) is no rerun
    try:
        msg = git("show", "-s", "--format=%B", mirror)
    except (subprocess.CalledProcessError, OSError):
        return False, None, False
    lines = msg.splitlines()[1:]
    for line in lines:
        if line.startswith("Env: "):
            with contextlib.suppress(json.JSONDecodeError, TypeError):
                env = json.loads(line[5:])
                if isinstance(env, dict) and RERUN_VAR in env:
                    return True, None, True
    rec_inputs = [line[len(INPUTS) :] for line in lines if line.startswith(INPUTS)]
    return False, (rec_inputs[0] if rec_inputs else None), True


# a ref delete refused for want of permission, as a cloud session's GitHub proxy answers it, not a race or a hook's
# refusal (#4204), and the host command that deletes what it leaves
DELETE_REFUSED = re.compile(r"\b403\b|not permitted|permission", re.IGNORECASE)
PRUNE_RECORDS = "`approvals.py prune-records`, or the next `land`, on the host that lands"


def drop_records(heads: list[str]) -> None:
    """Delete from origin the record branches no head needs any more: each of the trees of `heads`, landed now, and
    each whose tree is no open PR's head tree and whose record is over a day old (RECORD_AGE), a head that was
    replaced or never landed. The day spares a record pushed before its PR was opened. For steps declaring `paths`,
    the single newest non-rerun record per `(step, inputs_key)` within INPUTS_RECORD_AGE whose `Inputs:` key still
    matches the default branch or an open PR is kept; superseded duplicates and expired records are pruned (#4162,
    #4176). If the default branch's inputs cannot be read, fail closed and delete nothing. Only a host deletes, since
    a cloud session can't delete a ref; a refusal is said, and the branch stays for the next land. The open PRs
    unreadable, or an open PR's head tree unknown here (a fork's head this clone can't fetch): only the landed trees'
    branches go, since the unknown tree may be one an old record holds."""
    RECORDS_DROPPED[0] = True
    landed = {held for head in heads if (held := tree_of(head))}
    try:
        open_trees: set[str | None] | None = {tree_of(head) for head in open_heads()}
    except (subprocess.CalledProcessError, OSError, ValueError):
        open_trees = None
    if open_trees is not None and None in open_trees:
        open_trees = None
    live_inputs = live_input_keys(open_trees)
    if live_inputs is None:
        return  # fail closed when origin/<default_branch> or gate_plan cannot be read (#4176)
    try:
        # both names, each mirrored under its own prefix: a record may be held under either (#2821)
        git(
            "fetch",
            "-q",
            "--prune",
            "--no-tags",
            forge(),
            f"+{RECORD_BRANCH.format('*')}:refs/loop/records/*",
            f"+{RECORD_REF.format('*')}:refs/loop/records-ref/*",
        )
        listed = git(
            "for-each-ref",
            "--format=%(refname) %(committerdate:unix)",
            "refs/loop/records/",
            "refs/loop/records-ref/",
        )
    except (subprocess.CalledProcessError, OSError):
        return
    now = time.time()
    old = now - RECORD_AGE
    inputs_cutoff = now - INPUTS_RECORD_AGE
    entries: list[tuple[str, str, str, str, int, bool, str | None, bool]] = []
    newest_by_key: dict[tuple[str, str], tuple[int, str]] = {}
    for mirror, when_s in (line.split() for line in listed.splitlines() if len(line.split()) == 2):
        by_ref = mirror.startswith("refs/loop/records-ref/")
        name = mirror.removeprefix("refs/loop/records-ref/" if by_ref else "refs/loop/records/")
        if by_ref and not RECORD_NAME.fullmatch(name):
            continue  # refs/loop/gate/ also holds the gate's loop events, named by their branch
        target = (RECORD_REF if by_ref else RECORD_BRANCH).format(name)
        held, _, rest = name.partition("-")
        step_key = rest.split("-", 1)[0]
        when = int(when_s)
        is_rerun, rec_input, readable = (
            _record_meta(mirror, rest) if live_inputs else (False, None, True)
        )
        if not is_rerun and rec_input and rec_input in live_inputs and when >= inputs_cutoff:
            slot = (step_key, rec_input)
            candidate = (when, mirror)
            if slot not in newest_by_key or candidate > newest_by_key[slot]:
                newest_by_key[slot] = candidate
        entries.append((mirror, target, held, step_key, when, is_rerun, rec_input, readable))
    for mirror, target, held, step_key, when, is_rerun, rec_input, readable in entries:
        stale = open_trees is not None and held not in open_trees and when < old
        if held not in landed and not stale:
            continue
        if not readable:
            continue
        if (
            not is_rerun
            and rec_input
            and newest_by_key.get((step_key, rec_input)) == (when, mirror)
        ):
            continue
        try:
            git("push", "-q", "--no-verify", forge(), f":{target}")
        except subprocess.CalledProcessError as exc:
            why = " ".join((exc.stderr or "").split())
            if DELETE_REFUSED.search(why):
                # a cloud session's proxy refuses every ref delete (#4204): one line naming the host fallback, and no
                # push per branch that would fail the same way
                print(
                    f"the record branches were not deleted, origin refused this session the delete ({why}): they"
                    f" stay for {PRUNE_RECORDS}"
                )
                return
            print(f"the record branch {target} was not deleted: {why}")


def stated(
    head: str, context: str, wanted: Callable[[dict[str, Any], re.Match[str]], bool]
) -> tuple[dict[str, Any], re.Match[str]] | None:
    """The newest green status `context` on `head` whose description reads as a pass (PASSED) and is `wanted`, with
    that reading, or None. It counts only from the account running this or a writer, since a status is the repo's to
    write and a PR's author may hold no more than a fork. GitHub unreachable: None, so the check runs."""
    try:
        found = statuses(head)
    except (subprocess.CalledProcessError, OSError, ValueError):
        return None
    for status in found:  # newest first
        named = PASSED.fullmatch(status.get("description") or "")
        login = (status.get("creator") or {}).get("login")
        if (status.get("context"), status.get("state")) != (context, "success") or not named:
            continue
        if wanted(status, named) and login is not None and (login == viewer() or writer(login)):
            return status, named
    return None


def head_proof(loop: str | None) -> dict[str, Any] | None:
    """.gatekeeper.yml's `head_proof` (`status`, the commit status `land` requires on each head, and `env`, the names
    `local-ci --record --head-proof` takes from the caller), or None without it."""
    proof: dict[str, Any] | None = settings(loop).get("head_proof")
    if proof and (
        bad := [name for name in proof["env"] if not re.fullmatch(r"[A-Za-z_]\w*", name)]
    ):
        raise Refused(
            f".gatekeeper.yml's `head_proof.env` names {bad[0]!r}, which is no variable name"
        )
    # a context this script or the approvals workflow posts would let a plain gate pass or a go prove the head
    if proof and proof["status"] in {PUBLISHED, OWNER_GO, *OWN}:
        raise Refused(
            f".gatekeeper.yml's `head_proof.status` is {proof['status']!r}, a status the loop already posts for another proof"
        )
    return proof


def proof_line(record: dict[str, Any], names: list[str]) -> str:
    """A head proof's status description: the tree, the commit the pass ran on, and the value of each of `names` it
    ran under (`default` for none), so the verifier reads the values off the head."""
    values = " ".join(
        f"{name}={public(record['env'][name])}" for name in names if name in record["env"]
    )
    # ponytail: cut at GitHub's limit, which values past 77 characters reach; a digest if a tier ever gets that long
    return f"Tree {record['tree']} on {record['head'][:12]}: {values or 'default'}"[:DESCRIBED]


def proved(head: str, status: str) -> bool:
    """Whether `head` itself carries a green `status`, the head proof, naming its own tree (stated): a status on an
    older head never counts, since a status belongs to one commit."""
    held = tree_of(head)
    return (
        held is not None
        and stated(head, status, lambda _status, named: named[1] == held) is not None
    )


def shown(head: str, record: dict[str, Any]) -> str | None:
    """Write the `gate` status for `record` on `head`, which the PR page shows and nothing reads; refused or
    unreachable: why, which is no error, since the record branch is the pass."""
    try:
        post_status(head, PUBLISHED, described(record["tree"], record["head"], record["command"]))
    except (subprocess.CalledProcessError, OSError) as exc:
        return (getattr(exc, "stderr", None) or str(exc)).strip()
    return None


def failed(head: str, tree: str, command: str, code: int, machine: bool) -> str:
    """Write a failed run's `gate` status on `head`, `failure` (`error` for a machine fault, which says nothing of the
    change), so a lead waiting on the head (the omnigent-agents skill's `wait-for --until gate`) learns the run ended without a
    pass; returns the line saying so, or, refused or unreachable, why, which is no error, as a pass's is (shown)."""
    line = f"Failed: {command} exited {code} on tree {tree[:12]} at {head[:12]}"[:DESCRIBED]
    try:
        post_status(head, PUBLISHED, line, "error" if machine else "failure")
    except (subprocess.CalledProcessError, OSError) as exc:
        why = (getattr(exc, "stderr", None) or str(exc)).strip()
        return f"the `gate` failure status, which tells a waiting lead the run failed, was not written: {why}"
    return f"wrote the `gate` {'error' if machine else 'failure'} status on {head}"


def publish(
    head: str, record: dict[str, Any], proof: dict[str, Any] | None = None, show: bool = True
) -> None:
    """Publish a pass this clone holds. Without `proof`: push it to origin as its record branch (push_record), the one
    route by which another clone reuses it (published), then show it as the `gate` status on `head` (shown); each
    refusal is said, and a refused push leaves the pass in this clone only and ends in Refused (exit 1, #3783), unless KEEP. With `proof`, .gatekeeper.yml's `head_proof`: post
    it as the commit status of the proof's `status`, the description naming the values of its `env` (proof_line),
    which `land` reads (proved), unless one already does. Without `show` (a run of named steps, `--step`), the record
    branches are pushed and no `gate` status written."""
    if proof is not None:
        context, line = proof["status"], proof_line(record, proof["env"])
        if stated(head, context, lambda status, _named: status["description"] == line):
            return
        try:
            post_status(head, context, line)
        except (subprocess.CalledProcessError, OSError) as exc:
            why = (getattr(exc, "stderr", None) or str(exc)).strip()
            print(f"not published on GitHub, so only this clone reuses it: {why}")
            return
        print(f"published on {head} as the commit status `{context}`")
        return
    # with `gate_steps`, each step's record is pushed by itself; one already in origin, read back from it
    # (record_ref), is left as it is, since pushing it again only fails and would say origin lacks it
    unpushed: list[str] = []
    for one in record.get("steps", [record]):
        if KEEP.get():
            ref = RECORD_BRANCH.format(record_name(one["tree"], one["command"]))
            commit = record_commit(one | {"time": one.get("time") or now()})
            git("update-ref", ref, commit)
            print(f"{KEPT}{ref} {commit}")
            continue
        if one.get("published"):
            name = one.get("ref") or RECORD_REF.format(record_name(one["tree"], one["command"]))
            print(f"already in origin as the record branch {name}, so it is not pushed again")
            continue
        try:
            ref = push_record(one | {"time": one.get("time") or now()})
        except (subprocess.CalledProcessError, OSError) as exc:
            why = (getattr(exc, "stderr", None) or str(exc)).strip()
            if FRESH.get():  # a rerun's record counts only on origin (rerun_gap): a branch already there is someone else's
                raise Refused(
                    f"the rerun's record was not pushed to origin, so no gate reads it: {why}"
                ) from None
            print(f"not pushed to origin, so only this clone reuses it: {why}")
            unpushed.append(why)
        else:
            print(f"published in origin as the record branch {ref}")
    # the record stays in this clone, but no other clone or gate can read it: that is a failed run (#3783); the explicit
    # local-only route is KEEP (`--rerun --no-push`), which never pushes
    if unpushed:
        raise Refused(
            f"the record was not pushed to origin, so only this clone reuses it and no other gate reads it: {unpushed[0]}"
        )
    # a job that can't write keeps the record, and a run of named steps is no pass of the gate: neither writes a status
    if KEEP.get() or not show:
        return
    if why := shown(head, record):
        hint = refused_carry(PUBLISHED) if gate_refused(why) else ""
        print(
            f"the `gate` status, which only shows the pass on the PR, was not written: {why}{hint}"
        )


def now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def reused(record: dict[str, Any]) -> str:
    """How a reused pass is said: the commit it ran on, when, and its record branch; with `gate_steps`, each step's."""
    if "steps" in record:
        each = "; ".join(
            f"`{one['step']}` from the pass recorded on {one['head']} at {one['time']}"
            + (f" and pushed as {one['ref']}" if one.get("ref") else "")
            for one in record["steps"]
        )
        return f"Reused by tree, step by step: {each}; none run again."
    pushed = f" and pushed as {record['ref']}" if record.get("ref") else ""
    return f"Reused by tree from the pass recorded on {record['head']} at {record['time']}{pushed}, not run again."


def no_pass(head: str, why: list[str] | tuple[str, ...] = ()) -> str:
    """Why `local-ci <pr>` found no usable pass for `head`: the head, its tree, the record branch looked for, what
    was wrong with this clone's record (a missing field, another command or env), and `why`, the reasons reusable()
    gave for rejecting origin's record branch, one line each. With `gate_steps`, each line names its step, and a step
    whose record here is sound gets none."""
    held = tree_of(head)
    if held is None:
        return f"no pass for {head}: its tree is unknown here (fetch the head)"
    lines = []
    for step in gate_plan():
        command, env = step["command"], step["sets"]
        said = "" if step["legacy"] else f"step `{step['name']}`: "
        if step["unkeyed"]:
            lines.append(f"{said}`select.unkeyed` lists it, so its pass is never reused: run it")
            continue
        if (key := inputs_key(held, step)) is not None:
            if step_pass(head, held, step, show=False) is None:
                lines.append(
                    f"{said}no pass on its inputs in tree {held} (key {key[:12]}, the files under its `paths`):"
                    f" looked in this clone's records and origin's record branches of {command}"
                )
            continue
        if skip_pass(head, held, step) is not None:
            continue  # its `select` did not pick the head, and its skip record still holds (#3745)
        ref = RECORD_REF.format(record_name(held, command))
        found = []
        try:
            record = json.loads(recorded(held, command).read_text())
        except OSError:
            found.append("this clone holds no record for that tree and gate command")
        except ValueError:
            found.append("this clone's record is not JSON")
        else:
            if not isinstance(record, dict):
                found.append("this clone's record is not an object")
            else:
                for key in ("head", "time"):
                    if not isinstance(record.get(key), str):
                        found.append(f"this clone's record lacks its `{key}` field")
                for key, want in (("tree", held), ("command", command), ("exit", 0), ("env", env)):
                    if record.get(key) != want:
                        found.append(
                            f"this clone's record has {key} {record.get(key)!r}, not {want!r}"
                        )
        if said and not found:
            continue
        lines.append(
            f"{said}no pass for the head {head}, tree {held}: looked for the record branch {ref} on origin"
        )
        lines.extend(f"{said}{line}" for line in found)
    lines.extend(why)
    lines.append(
        "push the record (`local-ci --record` on the head) or run the gate here with `local-ci <pr> --run`"
    )
    return "\n".join(lines)


# `local-ci <pr> --head`: how many times the PR's head is read, and the seconds between reads (about 30 s in all)
HEAD_READS, HEAD_WAIT = 4, 10


def settled_head(pr: int, want: str | None) -> str:
    """The PR's head from GitHub. With `want` (the commit just pushed, in full), GitHub may still answer the previous
    head for a moment after a push, so a different head is read again, HEAD_READS times in all, HEAD_WAIT seconds apart;
    one still different is refused, naming both, before anything is read or posted on it. `want` is compared whole,
    never as a prefix, so a short or non-hex one is refused."""
    if want is not None and not re.fullmatch(r"[0-9a-fA-F]{40}|[0-9a-fA-F]{64}", want):
        raise Refused(
            f"--head {want}: the whole commit hash (40 hex digits), not a prefix or a ref"
        )
    for read in range(HEAD_READS):
        head = pull_status(pr)["headRefOid"]
        if want is None or head.lower() == want.lower():
            return head
        if read < HEAD_READS - 1:
            time.sleep(HEAD_WAIT)
            github.read_afresh()  # the next read is GitHub's, not this run's memory (#2016)
    raise Refused(
        f"PR #{pr}'s head on GitHub is {head}, not {want} after {HEAD_READS} reads over"
        f" {(HEAD_READS - 1) * HEAD_WAIT} s: nothing posted; run it again once GitHub shows the push"
    )


CLOUD_RUN_FAILED = (
    125  # omnigent_agent.py's own exit when a placed run gave no result (its CLOUD_RUN_FAILED)
)


def placed_gate(argv: list[str]) -> int | None:
    """`local-ci --place`: where the gate goes among the Omnigent hosts, asked of the omnigent-agents skill's
    `omnigent_agent.py gate-host` (the chooser `start` uses: `host_capacity`, with the slot state of each host), which
    picks by each host's capabilities, never a `placement: manual` or an orchestration host; run as a command since
    skills install separately and neither may import the other. Another host's pick runs this command there (`gate-run`, with no
    `--place`), which reads and writes its record as a local run does, and its exit code is returned; None runs the gate
    here, saying why (no host readable, the chooser missing, the dispatch failing) in one line."""
    script = agent_script()
    stay = "local-ci: gate stays here"
    if not script.is_file():
        print(f"{stay}: no omnigent-agents skill to choose a host", file=sys.stderr)
        return None
    chooser = [sys.executable, str(script), "gate-host"]
    try:
        out = subprocess.run(chooser, capture_output=True, text=True, check=True, timeout=120)
        line = (out.stdout.strip().splitlines() or [""])[0]
    except (OSError, subprocess.SubprocessError) as e:
        print(f"{stay}: the host chooser failed: {e}", file=sys.stderr)
        return None
    found = re.fullmatch(r"PICK (\S+) (here|far)", line)
    if not found:
        print(f"{stay}: {line.removeprefix('STAY ') or 'no host chosen'}", file=sys.stderr)
        return None
    if found[2] == "here":
        print(f"local-ci: gate placed on {found[1]}, this host", file=sys.stderr)
        return None
    print(f"local-ci: gate placed on {found[1]}", file=sys.stderr)
    root = toplevel()
    entry = Path(sys.argv[0]).resolve()
    where = str(entry.relative_to(root)) if entry.is_relative_to(root) else str(entry)
    words = ["uv", "run", where, *(w for w in argv if w != "--place")]
    run = [
        sys.executable,
        str(script),
        "gate-run",
        "--host",
        found[1],
        "--checkout",
        str(root),
        "--",
        *words,
    ]
    code = subprocess.run(run, cwd=root, check=False).returncode
    if code == CLOUD_RUN_FAILED:
        print(f"{stay}: the run on {found[1]} gave no result", file=sys.stderr)
        return None
    return code


def local_ci(
    pr: int | None,
    proof: dict[str, Any] | None = None,
    run: bool = False,
    want: str | None = None,
    given: str | None = None,
    rerun: bool = False,
) -> int:
    """With a PR: post a pass on its head, from a recorded pass on its tree; with `run`, from a run now when there is
    none, and without it refuse then (no_pass). Without a PR: on a
    clean checkout, reuse or run and record a pass on HEAD, for `local-ci <pr>` to reuse; on one with changes, refuse
    at once (Refused, listing the changed files), before the gate plan is read or a host slot taken, since such a run
    could record nothing (#3006). Either publishes a pass this clone holds (publish). With `proof`, .gatekeeper.yml's
    `head_proof` (`--head-proof`, no PR), the gate takes its `env` names from this process (gate), and the pass is
    published as the head proof instead. With `gate_steps`, a step with a pass on the tree is reused and only the
    others run; in a cloud session a `host` step is left for a host, said, and the steps that passed are published,
    but no head proof, nor a pass for a PR, since the gate as a whole has none. With a PR the gate is the policy of the
    base it merges onto (policy_from); without one, the default branch's. With a PR it prints one line naming the
    head it posted on; `want` (`--head <sha>`) is the head the caller just pushed (settled_head). Without a PR or
    `proof`, in narrowed mode (narrowing) with `given` (`--base <rev>`), the gate is the narrowed
    one against `given`, else the merge base (selection_base, narrowed_gate). With `rerun` (`--record --rerun`, an
    independent rerun of the head's selection, which levels' `rerun` asks and rerun_gap reads), narrowed in narrowed
    mode, no pass is reused (FRESH), here or on origin, and the command runs with RERUN_VAR set in
    front of it, so its record is keyed apart from the worker's and says in its `Env:` line that it is a rerun."""
    if rerun:
        os.environ[RERUN_VAR] = "1"
        FRESH.set(True)
    if (
        pr is None
        and proof is None
        and NARROW_BASE.get() is None
        and narrowing() is not None
        and (given is not None or rerun)
    ):
        if (base := selection_base(given)) is not None:
            with narrowed_to(base):
                return local_ci(None, None, run, want, rerun=rerun)
        print("local-ci: no base to narrow against: running the full check", file=sys.stderr)
    if pr is None:
        passed = proof["env"] if proof else (RERUN_VAR,) if rerun else ()
        # a checkout with changes can never give the record asked for, so it is refused before the gate plan is read
        # or any host slot is taken (#3006)
        head = checkout_state()[0]
        refuse_changes()
        # the commands this run must leave a pass of, one per line, for `--status` (ran_command_file)
        RAN["command"] = "\n".join(step["command"] for step in gate_plan(passed) if here(step))
        # a run of named steps (`--step`) says which, never that the gate passed
        said = f"Step {', '.join(ASKED.get())} passed" if ASKED.get() else CHECKED
        # a run of named steps goes through run_steps, which says by each step whether it reused a pass and from where
        if not ASKED.get() and (record := reusable(head, passed)):
            print(f"{said} on {head}: {reused(record)}")
            record = rehomed_pass(record, head)
            gate_event(gate_branch(), "ok", lambda: gate_url(record))
        else:
            record = run_local_ci(None, None, passed)
            # no tree: the one step of a gate without steps, or the narrowed run standing in for a `host` step (#4064),
            # left for a host (whole), so nothing was recorded
            if "tree" in record:
                where = (
                    local_ci_dir()
                    if "steps" in record
                    else recorded(record["tree"], record["command"])
                )
                print(f"{said} on {head}: recorded in {where}")
        if ASKED.get():
            # each step's record pushed, with no `gate` status, which shows the gate's pass and this is none
            publish(
                head,
                {"steps": [one for one in record["steps"] if not one.get("published")]},
                show=False,
            )
            if left := record.get("left"):
                print(f"{head} has no pass of {runs_only(left)}, where `local-ci` runs it alone")
            return 0
        if left := record.get("left"):
            print(
                f"{head} has no pass on the whole gate yet: {runs_only(left)}, where `local-ci` runs it alone"
            )
            # each step by itself, so the `gate` status shows a step's pass, never the whole gate's
            for one in record.get("steps", []):
                if not one.get("published"):
                    publish(head, one)
            return 0
        if proof:
            publish(head, record, proof)
        elif not record.get("published"):
            publish(head, record)
        return 0
    with policy_from(base_branch(pr)):
        return pr_local_ci(pr, run, want)


def gate_tier(pr: int, loop: str | None) -> list[str]:
    """The tier names PR `pr`'s gate runs under (tier): the PR is read only for a policy with an `incubating` section, so
    no other project pays the read."""
    return tier(pull_request(pr), loop) if INCUBATING in settings(loop) else []


def pr_local_ci(pr: int, run: bool, want: str | None = None) -> int:
    """local_ci for PR `pr`, under its base's policy."""
    head = settled_head(pr, want)
    why: list[str] = []
    loop = project()[1]
    # the PR is read only for a policy with an `incubating` section: no other project pays the read
    passed = gate_tier(pr, loop)
    if record := reusable(head, passed, why=why):
        source = f"{reused(record)}\n"
        record = rehomed_pass(record, head)
        gate_event(gate_branch(), "ok", lambda: gate_url(record))
    elif run:
        record = run_local_ci(pr, head, passed)
        source = ""
        if left := record.get("left"):
            raise Refused(
                f"no pass on the whole gate for {head}: {runs_only(left)}; the steps that passed here are recorded"
            )
    else:
        raise Refused(no_pass(head, why))
    if not record.get("published"):
        publish(head, record)
    comment(
        pr,
        fold(
            CHECKED,
            f"The gate passed on {head[:7]}.",
            f"Head: {head}\nCommand: {record['command']}\n{env_line(record['env'])}{source}",
        ),
    )
    print(f"{CHECKED} on {head}: posted on PR #{pr}")
    return 0


def fetch_for_merge(base: str, prs: Sequence[int]) -> None:
    """Fetches origin/<base> and each PR's head, so a stale or missing ref is never read as a clean merge; a failure is
    a Refused."""
    try:
        git("fetch", "-q", forge(), f"+refs/heads/{base}:refs/remotes/{forge()}/{base}")
        for pr in prs:
            git("fetch", "-q", forge(), f"refs/pull/{pr}/head")
    except subprocess.CalledProcessError as exc:
        raise Refused(
            f"{' and '.join(f'PR #{pr}' for pr in prs)}: cannot fetch {forge()}/{base} and the head to check the merge: "
            f"{exc.stderr.strip() or exc}"
        ) from exc


def merge_conflicts(first: str, second: str, what: str) -> list[str]:
    """The files `git merge-tree --write-tree first second` conflicts in (empty when it merges cleanly). A conflict whose
    files git doesn't name still returns one entry, and a git failure is a Refused naming `what`: never a clean."""
    merge = subprocess.run(
        ["git", "merge-tree", "--write-tree", "--name-only", "--no-messages", first, second],
        capture_output=True,
        text=True,
        check=False,
    )
    if merge.returncode == 0:
        return []
    # exit 1 is a conflict only with its tree on the first line: a commit git doesn't have exits 1 with nothing
    if merge.returncode != 1 or not re.fullmatch(
        r"[0-9a-f]{40,64}", merge.stdout.split("\n", 1)[0]
    ):
        raise Refused(f"{what}: git merge-tree failed: {merge.stderr.strip() or merge.returncode}")
    return list(dict.fromkeys(merge.stdout.splitlines()[1:])) or ["(files not named by git)"]


def conflicted(pr: int, base: str, head: str) -> list[str]:
    """The files a PR's head conflicts with its own base in, from `git merge-tree --write-tree origin/<base> <head>`
    (empty when it merges cleanly), after fetching both (fetch_for_merge), so a stale or missing origin/<base> is never
    read as clean. A conflict whose files git doesn't name still returns one entry, and a fetch or git failure is a
    Refused: never a clean."""
    fetch_for_merge(base, [pr])
    return merge_conflicts(f"{forge()}/{base}", head, f"PR #{pr}")


def hunks(base: str, head: str, path: str) -> str:
    """The lines `head` changes in `path` since `base` (a merge-base), numbered on `base`, as `3-5, 9` from
    `git diff -U0`; a pure insertion is the one line it follows."""
    out = git("diff", "-U0", "--no-color", base, head, "--", path)
    spans = []
    for old, count in re.findall(r"^@@ -(\d+)(?:,(\d+))? \+", out, re.MULTILINE):
        start, length = int(old), int(count) if count else 1
        spans.append(f"{start}-{start + length - 1}" if length > 1 else str(start))
    return ", ".join(spans) or "(no lines)"


def overlaps(pr: int | None, files: Sequence[str] = (), base: str | None = None) -> list[str]:
    """What `overlap` prints: for each other open PR into the same base that changes a file of PR `pr` (or one of
    `files`, for a story with no PR yet, into `base`, default the default branch), its files with both sides' hunks and,
    with a PR, whether the two heads merge cleanly. The PRs and their files come from one call; only a PR that shares a
    file is fetched. Empty with no overlap; a fetch or git failure is a Refused, never a clean."""
    found = open_pull_files(OPEN_LIMIT)
    if pr is not None:
        mine = next((p for p in found if p["number"] == pr), None)
        if mine is None:
            raise Refused(f"PR #{pr} is not open")
        base, files = mine["baseRefName"], mine["files"]
    base = base or default_branch()
    sharing = [
        (p, [f for f in p["files"] if f in files])
        for p in found
        if p["number"] != pr and p["baseRefName"] == base
    ]
    sharing = [(p, shared) for p, shared in sharing if shared]
    if not sharing:
        return []
    fetch_for_merge(base, [*([pr] if pr is not None else []), *(p["number"] for p, _ in sharing)])

    def span(head: str, path: str) -> str:
        return hunks(git("merge-base", f"{forge()}/{base}", head).strip(), head, path)

    def behind(number: int, head: str) -> str:
        # merge-tree of two heads replays the base's commits one of them lacks, so a head that conflicts with the base
        # alone shows that as a clash with the other PR too; say so, or the lead reorders PRs when the base is the cause
        clash = merge_conflicts(f"{forge()}/{base}", head, f"PR #{number}")
        return (
            f"; PR #{number} conflicts with {base} itself in {', '.join(clash)}: merge {base} into it and rerun"
            if clash
            else ""
        )

    lines = []
    own = None  # this PR's base note, read on its first clash only, so a clean list runs no base check
    for other, shared in sharing:
        number = other["number"]
        verdict = ""
        if pr is not None:
            clash = merge_conflicts(
                mine["headRefOid"], other["headRefOid"], f"PRs #{pr} and #{number}"
            )
            if clash and own is None:
                own = behind(pr, mine["headRefOid"])
            verdict = (
                f": conflicts in {', '.join(clash)}{own}{behind(number, other['headRefOid'])}"
                if clash
                else ": merges cleanly"
            )
        lines.append(f"PR #{number} also changes {len(shared)} file(s) here{verdict}")
        for path in shared:
            ours = f"PR #{pr} {span(mine['headRefOid'], path)}; " if pr is not None else ""
            lines.append(f"  {path}: {ours}PR #{number} {span(other['headRefOid'], path)}")
    return lines


def overlap(pr: int | None, files: Sequence[str], base: str | None) -> int:
    if lines := overlaps(pr, files, base):
        print("\n".join(lines))
    return 0


def leave_own_environment() -> None:
    """Hand every command this script starts the caller's environment, not the script's own. uv puts the script's
    environment in VIRTUAL_ENV, its bin first on PATH and counts the run in UV_RUN_RECURSION_DEPTH, and a tool that
    follows VIRTUAL_ENV (a type checker) would check the project against the script's packages. A VIRTUAL_ENV equal
    to this script's own is dropped with its bin on PATH, and one that points elsewhere (the script started by an
    interpreter directly) is passed on unchanged; no value is reconstructed, so under `uv run`, which replaces the
    caller's VIRTUAL_ENV before the script starts, the caller's own value does not reach the commands."""
    own = os.path.normpath(sys.prefix)
    if os.path.normpath(os.environ.get("VIRTUAL_ENV", "\0")) != own:
        return
    del os.environ["VIRTUAL_ENV"]
    bin_dir = os.path.join(own, "bin")
    os.environ["PATH"] = os.pathsep.join(
        e for e in os.environ.get("PATH", "").split(os.pathsep) if os.path.normpath(e) != bin_dir
    )
    if (depth := os.environ.get("UV_RUN_RECURSION_DEPTH", "")).isdigit():
        if int(depth) > 1:
            os.environ["UV_RUN_RECURSION_DEPTH"] = str(int(depth) - 1)
        else:
            del os.environ["UV_RUN_RECURSION_DEPTH"]


def pack_behind(script: Path | str) -> str | None:
    """One line, or None: how many commits its upstream's last fetched tip holds that the checkout lacks and that
    changed ``script``, counted since the merge base, so a local commit to it, or upstream changes elsewhere, say
    nothing. Never fetches, so it stays fast and offline-safe; a checkout with no upstream,
    one not behind, or one whose script is unchanged upstream is None. A short copy of this lives in
    the omnigent-agents skill's omnigent_agent.py (`pack_behind`), since skills install separately and neither may import
    the other: change both together."""
    here = Path(script).resolve()

    def ask(*args: str) -> str | None:
        try:  # a probe that fails for any reason says nothing, since it must never stop a command
            done = subprocess.run(
                ["git", "-C", str(here.parent), *args], capture_output=True, text=True, check=False
            )
        except Exception:  # noqa: BLE001
            return None
        return done.stdout.strip() if done.returncode == 0 else None

    behind = ask("rev-list", "--count", "HEAD..@{upstream}", "--", str(here))
    if behind is None or int(behind) == 0:
        return None
    return (
        f"{here.name}: this checkout is behind its upstream, where {behind} commit(s) changed this script: "
        "run `git pull`"
    )


def refuses_stale() -> bool:
    """Whether the project's `pack_staleness: refuse` (.gatekeeper.yml's `loop` section) makes a stale pack a refusal; a
    project without settings, or outside a checkout, only gets the warning."""
    try:
        return settings(project()[1]).get("pack_staleness") == "refuse"
    except (Refused, subprocess.CalledProcessError):
        return False


# `record <kind>`: the verb each kind was before #614, which the code below names
RECORDS = {"approval": "approve", "verdict": "verdict", "checks": "local-ci", "waiting": "wait-on"}
# today's verbs, kept for one release line (approvals.py's), and the gatekeeper's words for each
ALIASES = {verb: ["record", kind] for kind, verb in RECORDS.items()}


def aliased(argv: list[str]) -> list[str]:
    """`argv` with a verb of before #614 (ALIASES) as the gatekeeper names it; any other argv as it is."""
    if argv and argv[0] in ALIASES:
        return [*ALIASES[argv[0]], *argv[1:]]
    return argv


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    commands = parser.add_subparsers(dest="command", required=True)
    checking = commands.add_parser(
        "check",
        help="Check that a point's proofs are on GitHub: one line per missing proof, exit 1 (waiting: exit 3; `rerun`: exit 0 once it has printed a state, 1 for a missing PR or an unloadable policy).",
        description="Check the proofs a point needs. Points: build (the issue's spec approval, labels and claim; --issue <n> before the PR exists), merge (the PR's verdict, evidence, keyword and landing rules), ready (the PR body's evidence only), session (the Impl: line's session link), setup (a pack upgrade's gate), policy (whether this pack reads the base's policy at all: a session's first check, exit 1 with the refusal `land` would print), stalled (open PRs land would take that its queue does not hold and that are eligible to land, or verified and idle past loop.stalled_after_hours with no go or gate record, where verified is a satisfied verdict on the head, or an unsatisfied one once the cap is reached) and rerun (prints `rerun: needed`, `rerun: done` or `rerun: not needed (<why>)`, and exits 0 once it has printed a state; a missing PR or an unloadable policy exits 1). For the other points it prints one line per missing proof: exit 0 when none, 1 when a proof is missing, 3 when it only waits.",
    )
    checking.add_argument(
        "point",
        choices=("build", "merge", "ready", "session", "rerun", "setup", "policy", "stalled"),
    )
    checking.add_argument("pr", type=int, nargs="?")
    checking.add_argument("--issue", type=int)
    checking.add_argument(
        "--json",
        action="store_true",
        help="build, merge and session only: print one JSON document instead of the lines, with the same exit code",
    )
    claiming = commands.add_parser(
        "claim",
        help="Claim an issue early (an `Assigned:` record on it); --takeover or --release changes the claim.",
        description="Record an early claim on an issue as an `Assigned: @` record. --takeover writes `Handover:`, --release writes `Released:`.",
    )
    claiming.add_argument("issue", type=int)
    claiming.add_argument("--takeover", action="store_true")
    claiming.add_argument("--release", action="store_true")
    holding = commands.add_parser(
        "hold",
        help="Hold an issue or PR with the `loop:hold` label, which refuses a lead's push and PR; --release lifts it.",
        description="Set the `loop:hold` label on an issue or PR with a comment naming who and why. The pre-push hook and the PR-create check refuse a held number's push or PR. --release removes the label and lifts both.",
    )
    holding.add_argument("number", type=int)
    holding.add_argument("--release", action="store_true")
    holding.add_argument("--why", default="")
    linting = commands.add_parser(
        "lint-issue",
        help="Lint an issue or its spec (issue_lint.py): one line per violation; exit 1 on an error.",
        description="Lint an issue by number (read through the tracker port), or a text from --file or --stdin, with issue_lint.py's rules (HYG, LBL, INT, SPEC). --stage picks intent or spec (auto infers it). --json prints the Stage 2 payload, whose spec_sha256 is the digest approve spec names the spec by. --strict makes a warning fail and LBL-001 an error. --post-comment keeps one sticky `<!-- issue-lint -->` comment on the issue. A text's first `# ` line is its title unless --title is given; --labels replaces the labels read. --creating adds the creation check (LBL-003).",
    )
    linting.add_argument("number", type=int, nargs="?")
    linting.add_argument("--file", metavar="PATH")
    linting.add_argument("--stdin", action="store_true")
    linting.add_argument("--stage", choices=("intent", "spec", "auto"), default="auto")
    linting.add_argument("--json", action="store_true")
    linting.add_argument("--strict", action="store_true")
    linting.add_argument("--post-comment", action="store_true")
    linting.add_argument("--title")
    linting.add_argument("--labels", metavar="L1,L2")
    linting.add_argument("--creating", action="store_true")
    # `record`: the evidence the gate reads, written: an approval, a verdict, a check pass
    records = commands.add_parser(
        "record",
        help="Write the evidence the gate reads: an approval, a verdict, a check pass, a wait.",
    ).add_subparsers(dest="kind", required=True)
    approving = records.add_parser(
        "approval",
        help="Record a person's approval of a spec, plan, merge or breakglass (their word, whoever gives it).",
        description="Record an approval of a spec, plan, merge or breakglass. An agent never approves on its own judgment: the record is a person's word (the label is the approval). --withdraw takes any approval back. Merge approvals name the head with --head; `breakglass` needs --head, plus --reason unless --withdraw (see breakglass.md).",
    )
    approving.add_argument("point", choices=(*POINTS, "merge", BREAKGLASS))
    approving.add_argument("number", type=int)
    # an agent never approves: a record is a person's word, written as `By: owner`
    # gone (#3181): the record is always written the same (`By: owner` stays its wire format); a script still passing it
    # is refused, naming the fix
    approving.add_argument("--by", help=argparse.SUPPRESS)
    # merge only: the head the approver was shown, and their go taken back
    approving.add_argument("--head")
    approving.add_argument("--withdraw", action="store_true")
    # merge only: the Omnigent question card the owner answered, verified `answered` before the go is written (#4454)
    approving.add_argument("--question-id")
    # spec only: the verdict findings this approval closes, `F1 of the pass-2 verdict on <sha>` (closing)
    approving.add_argument("--closes")
    # breakglass only: why, and when the approval lapses (ISO 8601; default two days on)
    approving.add_argument("--reason")
    approving.add_argument("--expires")
    proving = commands.add_parser(
        "breakglass-proof",
        help="Record the proof a breakglass approval needs: the failed run and its rerun.",
        description="Record the proof a breakglass approval needs for a PR head: the failed run, an optional rerun and smoke run, and any earlier failures (see breakglass.md).",
    )
    proving.add_argument("pr", type=int)
    proving.add_argument("--head", required=True)
    proving.add_argument("--failed-run", type=int, required=True)
    proving.add_argument("--rerun", type=int)
    proving.add_argument("--smoke", type=int)
    proving.add_argument("--earlier", type=int, nargs="*", default=[])
    waiting_on = records.add_parser(
        "waiting",
        help="Record that a PR waits on another agent tree's go (`--clear` ends it).",
        description="Record a `Waiting on:` note with its `Deadline:` on a PR; --clear ends the wait.",
    )
    waiting_on.add_argument("pr", type=int)
    waiting_on.add_argument(
        "--on", metavar="WHAT", help="what the PR waits on, e.g. another agent tree's go"
    )
    waiting_on.add_argument(
        "--within", metavar="SPAN", help=f"the deadline, as `4h`, `2d`: default {WAIT_SPAN}"
    )
    waiting_on.add_argument("--clear", action="store_true", help="the wait is over")
    posting = records.add_parser(
        "verdict",
        help="Post a verifier report as a PR review.",
        description="Post a verifier report as one PR review on the commit its Head: line names.",
    )
    posting.add_argument("pr", type=int)
    posting.add_argument("report", type=Path)
    reading = commands.add_parser(
        "report",
        help="Check a verifier report as `record verdict` reads it; posts nothing.",
        description="Parse a verifier report the way `record verdict` reads it and print the result; --json prints its facts (verifier, head, verdict) as JSON. Posts nothing.",
    )
    reading.add_argument("report", type=Path)
    reading.add_argument("--json", action="store_true")
    reading.add_argument(
        "--prior",
        type=Path,
        help="the previous pass's report, whose `Mutants:` lines a delta pass may name",
    )
    recording = records.add_parser(
        "checks",
        help="Record or read the gate's pass on a head (`local-ci`).",
        description="Run, record or read the gate's pass on a head: --record on HEAD, --run, --status <head>, --head-proof, --rerun for an independent rerun.",
    )
    recording.add_argument("pr", type=int, nargs="?")
    recording.add_argument("--record", action="store_true")
    recording.add_argument("--run", action="store_true")
    recording.add_argument("--status", metavar="HEAD")
    recording.add_argument("--head-proof", action="store_true")
    # --rerun: an independent rerun of the head's selection (levels' `rerun`): no pass reused, its record its own
    recording.add_argument("--rerun", action="store_true")
    # --no-push: with --rerun, keep the record as a local branch and name it (KEPT), for a CI job without a write token
    recording.add_argument("--no-push", action="store_true")
    # --place: run the gate on the Omnigent host with a free slot and the lowest load (placed_gate)
    recording.add_argument("--place", action="store_true")
    recording.add_argument("--head", metavar="SHA")
    # --base: in narrowed mode, the commit `--record` selects against (land's cloud gate passes its batch's base tip)
    recording.add_argument("--base", metavar="REV")
    # --step: run and record only the named `gate_steps` step(s), an `on_demand` one included (#2295)
    recording.add_argument("--step", action="append", metavar="NAME")
    merging = commands.add_parser(
        "land",
        help="Land named PR(s) (or every landable PR when none are named or --all is passed) through the base's merge queue; exit 0, 1 or 3.",
        description="Land PRs through the base's merge queue. Naming PRs marks drafts ready and defaults to landing only those PRs (equivalent to --only); omit PRs or pass --all to batch-land every landable PR; --wait waits for the queue. Exit 0 merged (or enqueued), 1 refused, 3 waiting.",
    )
    merging.add_argument("pr", type=int, nargs="*")
    merging.add_argument("--wait", action="store_true")
    merging.add_argument(
        "--only",
        action="store_true",
        help="restrict candidates to the named PRs (default when PRs are named; kept for compatibility)",
    )
    merging.add_argument(
        "--all",
        action="store_true",
        help="batch-land every landable PR even when specific PRs are named",
    )
    merging.add_argument(
        "--json", action="store_true", help="after the usual output, one JSON line per PR judged"
    )
    auto_landing = commands.add_parser(
        "auto-land",
        help="Opt-in forge auto-land: squash-merge <pr> pinned to its head when origin/<base>'s land.auto_land is true and check merge passes with merge: gates.",
        description="Evaluate check merge <pr> against origin/<base>'s .gatekeeper.yml and squash-merge pinned to the verified head SHA only when land.auto_land is true, no land.queue is set, the PR is open and ready, check merge exits 0, and merge: gates holds. Exits 0 when merged or safely skipped.",
    )
    auto_landing.add_argument("pr", type=int)
    auto_landing.add_argument(
        "--dry-run",
        action="store_true",
        help="evaluate gates and print what would merge without merging",
    )
    overlapping = commands.add_parser(
        "overlap",
        help="List other open PRs that change the same files, and whether the heads merge.",
        description="List the other open PRs changing the same files as a PR (or as the given --files), with the hunks and whether the heads merge.",
    )
    overlapping.add_argument("pr", type=int, nargs="?")
    overlapping.add_argument("--files", nargs="+", metavar="path")
    overlapping.add_argument("--base")
    graduating = commands.add_parser(
        "graduate",
        help="Graduate an incubating epic: label off, then close.",
        description="Graduate an incubating epic: remove its label, then close it, through the given PR.",
    )
    graduating.add_argument("epic", type=int)
    graduating.add_argument("--pr", type=int, required=True)
    # --base: the commit to select against (a PR's base SHA, a push's previous tip), over the merge base
    selecting = commands.add_parser(
        "affected-tests",
        help="Select, run and optionally record the tests a PR head affects.",
        description="Run the tests a head affects: .gatekeeper.yml's `checks.affected` command against --base (else the merge base), the narrowest set when it cannot tell. --list prints the selected command(s) and fallback reason without running tests or writing records; --record pushes the pass as `record checks --record` does; --local runs a whole-suite selection here.",
    )
    selecting.add_argument("--base", metavar="REV")
    # --record: a pass is recorded and pushed as narrowed `local-ci --record` records one (the worker's final head)
    selecting.add_argument("--record", action="store_true")
    # --local: run a whole-suite selection here though CI runs it (#2621)
    selecting.add_argument("--local", action="store_true")
    # --list: print the selected command(s) and fallback reason without running tests or writing records (#4245)
    selecting.add_argument("--list", dest="list_only", action="store_true")
    commands.add_parser(
        "queue-config",
        help="Print the Mergify config `.mergify.yml` should hold.",
        description="Print the Mergify config: the pack's mergify.yml with .gatekeeper.yml's `land` batch_size and batch_wait_seconds.",
    )
    # the batch's base: the queue's target branch tip the batch merges onto
    queueing = commands.add_parser(
        "queue-select",
        help="Print the commands a merge queue's batch check runs (R6).",
        description="Print one command per line for a merge queue's batch check to run on the batch: the select.unkeyed checks and `affected-tests --base <point>` for each PR with no record. Exit 1 when that is nothing while a PR has no record.",
    )
    queueing.add_argument("base", nargs="?", default="origin/main")
    rerunning = commands.add_parser(
        "rerun-tests",
        help="Rerun a red run once (R5): the failed tests plus what the change reaches when the change since the red reselects every failed test, else the red run's whole selection in its order; on a green whole-selection rerun, only a failed test the change did not reselect is a flake (none, when the red run listed no failed test id).",
        description="Rerun a red run once: the failed tests plus what the change reaches when the change since the red reselects every failed test, else the red run's whole selection in its order. On a green whole-selection rerun, only a failed test the change did not reselect is a flake (none, when the red run listed no failed test id). Exit 75 when the rerun ran no test.",
    )
    rerunning.add_argument("failed", metavar="failed-tests.json")
    rerunning.add_argument("--red", required=True, metavar="HEAD")
    rerunning.add_argument("--base", metavar="REV")
    pruning = commands.add_parser(
        "prune-records",
        help="Delete origin's gate records no open PR head needs.",
        description="Delete origin's gate records (refs/loop/gate/ and loop-gate/ branches) that no open PR head needs, then run the upgrade sweep. Every `land` ends with it; needs a token that can delete refs.",
    )
    pruning.add_argument("--head", action="append", default=[], metavar="SHA")
    sharding = commands.add_parser(
        "shards",
        help="Split a whole-suite selection into disjoint shards; check or record each shard's pass.",
        description="Split a whole-suite selection into `select.shards` disjoint shards. --passed reports whether each shard has a pass on a head's tree; --record runs shard <i> and records its pass.",
    )
    sharding.add_argument("--suite", required=True)
    sharding.add_argument("--selection")
    sharding.add_argument("--whole", action="store_true")
    sharding.add_argument("--durations")
    sharding.add_argument("--passed", metavar="HEAD")
    sharding.add_argument("--command", dest="gate_command")
    sharding.add_argument("--record", metavar="HEAD")
    sharding.add_argument("--shard", type=int)
    recording_read = commands.add_parser(
        "gate-record",
        help="Read origin's pass record of the gate on a head's tree, or of a step on another tree whose configured inputs match: exit 1 names what to run (a head with no tree or a policy refusal prints that problem alone).",
        description="The verifier's read of origin's pass record of the gate (or of the given command) on a head's tree, or of a step on another tree whose configured inputs match: exit 0, else 1 naming what to run (a head with no tree or a policy refusal prints that problem alone).",
    )
    recording_read.add_argument("head")
    recording_read.add_argument("words", nargs=argparse.REMAINDER, metavar="command")
    pending = commands.add_parser(
        "write-pending",
        help="On the host: write the `gate` status of each named, else each open, PR head whose pass record is on origin, and push cloud verifiers' events to their refs; runs no gate, writes nothing a record does not back.",
        description="For each open PR head with a pass record of its gate on origin and no `gate` status, write the status the record proves, and push each verifier event a cloud session left as a branch to its refs/loop/ ref. It never runs the gate; run twice, it writes nothing the second time.",
    )
    pending.add_argument(
        "numbers", nargs="*", type=int, metavar="PR", help="only these PRs (default: every open PR)"
    )
    # every limit the policy's `timeouts` derive; --mergify renders .mergify.yml, --check refuses one out of step
    recording = commands.add_parser(
        "durations",
        help="Record or report the nightly's per-test durations.",
        description="Record the nightly's per-test durations file (what `shards --durations` and `affected-tests` read), or --report the gate runs whose time is over 25% from the estimate.",
    )
    recording.add_argument("--record", metavar="FILE")
    recording.add_argument("--out", metavar="FILE")
    recording.add_argument("--setup", type=float, metavar="SECONDS")
    recording.add_argument("--report", action="store_true")
    recording.add_argument("--check", metavar="DURATIONS_JSON")
    recording.add_argument("--tests", metavar="FILE")
    recording.add_argument("--tests-out", metavar="FILE")
    timing = commands.add_parser(
        "timeouts",
        help="Print or check every limit the policy's `timeouts` derive.",
        description="Print every limit the working tree's `timeouts` derive. --mergify prints .mergify.yml from it; --check exits 1 with a line each for anything out of step; --json prints JSON.",
    )
    timing_how = timing.add_mutually_exclusive_group()
    timing_how.add_argument("--mergify", action="store_true")
    timing_how.add_argument("--check", action="store_true")
    timing_how.add_argument("--json", action="store_true")
    matching_hosts = commands.add_parser(
        "match-hosts",
        help="List the environments (hosts, cloud routes) whose capabilities hold every need of `land.needs` or --needs; read-only.",
        description="Read-only: print the environments whose capabilities hold every need, one name a line (--json: {repo, needs, matches}): with Omnigent (LOOP_HOSTS_JSON's rows, else `omnigent_agent.py hosts --json`) its online hosts that are neither `placement: manual` nor orchestration hosts, else this host as ~/.agents/loop.local.yml's `host:` says, then the built-in claude-cloud route. Needs are --needs capabilities, else the repo policy's `land.needs`. Exit 0 when at least one matches, 1 when none does or the policy, a capability, the host file or the host rows are invalid.",
    )
    matching_hosts.add_argument("--repo", metavar="OWNER/REPO")
    matching_hosts.add_argument("--needs", nargs="+", action="append", metavar="TAG")
    matching_hosts.add_argument("--json", action="store_true")
    wrapping = commands.add_parser(
        "heavy",
        help="Run one heavy command under a host gate slot and heavy wrapper; --plan shows the slots; --check preflights the host.",
        description="Run one heavy command under a host gate slot and the host's heavy wrapper, holding the slot until its process group exits and passing its exit code through. --plan prints the host's gate slot count and the limit that set it. --check preflights whether heavy work may run on this host (refusing orchestration hosts with machine_exit unless --override <reason> is given).",
    )
    wrapping.add_argument("--plan", action="store_true")
    wrapping.add_argument("--check", action="store_true")
    wrapping.add_argument("--override", metavar="reason", default=None)
    wrapping.add_argument("words", nargs=argparse.REMAINDER, metavar="command")
    args = parser.parse_args(aliased(argv))
    if args.command == "record":  # each kind runs as the verb it was before #614
        args.command = RECORDS[args.kind]
    global running, using
    running, using = True, None
    try:
        return dispatch(args, argv, parser)
    except MachineFault as exc:
        print(exc, file=sys.stderr, flush=True)
        return exc.code
    except Refused as exc:
        print(exc)
        return 1
    except subprocess.CalledProcessError as exc:
        # gh's reason, e.g. a closing line that names a number with no issue
        print(exc.stderr.strip() or exc)
        return 1
    finally:
        running, using = False, None
        # a rerun's state is this command's alone: a caller that runs main() again (loop.py, a test) starts clean
        if FRESH.get():
            os.environ.pop(RERUN_VAR, None)
        FRESH.set(False)
        KEEP.set(False)


def dispatch(args: argparse.Namespace, argv: list[str], parser: argparse.ArgumentParser) -> int:
    """The verb `args` names; a refusal raises."""
    if (
        args.command == "check" and args.json and args.point in JSON_POINTS and not IN_JSON
    ):  # the whole preflight sits inside the one JSON boundary, never ahead of it
        return check_json(args.point, args.pr, args.issue, run=lambda: dispatch(args, argv, parser))
    if args.command in BOOTSTRAPPING and not BOOTSTRAP.get():
        with (
            bootstrap()
        ):  # a base with no .gatekeeper.yml yet: the PR that adds it runs its own checks
            return dispatch(args, argv, parser)
    if stale := next(filter(None, map(pack_behind, RUNNING)), None):
        print(stale, file=sys.stderr)
        if refuses_stale():
            return 1
    if args.command == "report":  # reads a local file only, so no remote needs choosing
        return report_json(args.report) if args.json else report_check(args.report, args.prior)
    if args.command == "affected-tests":
        if args.local:
            os.environ[LOCAL_VAR] = "1"
        try:
            return affected_tests(args.base, args.record, list_only=args.list_only)
        finally:
            if args.local:
                os.environ.pop(LOCAL_VAR, None)
    if args.command == "shards":
        return sharded(args)
    if (
        args.command == "queue-config"
    ):  # the checkout's own policy, so a PR's change to `land` renders with it
        print(queue_config(), end="")
        return 0
    if args.command == "prune-records":
        drop_records(args.head)
        upgrade_sweep(force=True)
        return 0
    if args.command == "rerun-tests":
        return rerun_tests(args.failed, args.red, args.base)
    if args.command == "durations":
        return durations_verb(
            args.record, args.out, args.setup, args.report, args.check, args.tests, args.tests_out
        )
    if args.command == "timeouts":  # the working tree's files only: no forge, no remote
        return timeouts_verb(args.mergify, args.check, args.json)
    if args.command == "queue-select":
        return queue_select(args.base)
    if (
        args.command == "match-hosts"
    ):  # the host file, the host rows and the policy's needs only: no forge, no lock
        return match_hosts(
            args.repo, [t for group in args.needs for t in group] if args.needs else None, args.json
        )
    if args.command == "heavy":  # a host's command, run in any directory: no repo or project needed
        if args.plan and (args.words or args.check or args.override is not None):
            raise Refused(
                "heavy --plan takes no command: it prints the host's slot count and runs nothing"
            )
        if args.plan:
            return heavy(["--plan"])
        return heavy(args.words, check=args.check, override=args.override)
    if (
        args.command == "check" and args.point == "setup"
    ):  # reads the policy itself, to list it beside the rest
        return setup()
    if args.command == "check" and args.point == "policy":  # reads the policy alone, needing no PR
        return policy_check()
    if (
        args.command == "lint-issue"
    ):  # a file needs no forge; an issue number reaches it itself (one_repo)
        return lint_issue(args)
    one_repo()
    if args.command == "check":
        if args.point == "stalled" and (args.pr is not None or args.issue is not None):
            raise Refused("check stalled takes no PR: it lists every open PR")
        if args.issue is not None and (args.point != "build" or args.pr is not None):
            raise Refused("--issue goes with check build and no PR number")
        if args.json:
            if args.point not in ("build", "merge", "session"):
                raise Refused("check --json goes with the build, merge and session points")
            return check(args.point, args.pr, args.issue)  # inside check_json's boundary
        return check(args.point, args.pr, args.issue)
    if args.command == "claim":
        if args.takeover and args.release:
            raise Refused("claim --takeover and --release are two verbs: pass one")
        return claim_verb(args.issue, args.takeover, args.release)
    if args.command == "hold":
        return hold_verb(args.number, args.release, args.why)
    if args.command == "breakglass-proof":
        return breakglass_proof(
            args.pr, args.head, args.failed_run, args.rerun, args.smoke, args.earlier
        )
    if args.command == "approve":
        if args.by is not None:
            raise Refused(
                f"approve no longer takes `--by {args.by}` (#3181): drop it, since the record is written the same"
                " whoever gives it, and an approval by a bot counts for nothing"
            )
        role = os.environ.get(AGENT_ROLE_ENV, "").strip()
        if role.lower() in APPROVE_REFUSED_ROLES:
            raise Refused(
                f"approve {args.point} is refused for {AGENT_ROLE_ENV}={role}:"
                f" a {role.lower()} session must not record approvals"
            )
        if args.point == BREAKGLASS:
            if not args.head:
                raise Refused(
                    "approve breakglass needs --head <full-sha>: the head the owner was shown"
                )
            if not args.withdraw and not args.reason:
                raise Refused("approve breakglass needs --reason <one line>")
            return breakglass(
                args.number, args.head, args.reason or "", args.expires, args.withdraw
            )
        if args.point != "merge" and args.head:
            raise Refused("--head belongs to `approve merge` and `approve breakglass`")
        if args.closes and args.point != "spec":
            raise Refused("--closes belongs to `approve spec`")
        if args.point == "merge" and not args.head:
            raise Refused("approve merge needs --head <sha>: the head the approver was shown")
        if args.question_id is not None and (args.point != "merge" or args.withdraw):
            raise Refused(
                "--question-id belongs to `approve merge` without --withdraw: the card a go is verified by"
            )
        return (
            go(args.number, args.head, args.withdraw, args.question_id)
            if args.point == "merge"
            else approve(args.point, args.number, None, args.closes, withdraw=args.withdraw)
        )
    if args.command == "wait-on":
        return wait_on(args.pr, args.on, args.within, args.clear)
    if args.command == "write-pending":
        return write_pending(args.numbers)
    if args.command == "gate-record":
        return gate_record(args.head, args.words[1:] if args.words[:1] == ["--"] else args.words)
    if args.command == "local-ci":
        if args.status is not None:
            if args.pr is not None or args.record:
                raise Refused("local-ci --status takes a head alone")
            return local_ci_status(args.status, tuple(dict.fromkeys(args.step or ())))
        if args.run and args.pr is None:
            raise Refused("local-ci --run goes with a PR: --record already runs the gate")
        if (args.pr is None) != args.record:
            raise Refused(
                "local-ci takes a PR number, or --record to record a run on HEAD before one exists"
            )
        if args.head and args.pr is None:
            raise Refused("local-ci --head goes with a PR: --record gates HEAD itself")
        if args.base and not args.record:
            raise Refused(
                "local-ci --base goes with --record: the base a narrowed run on HEAD selects against"
            )
        proof = None
        if args.head_proof and (proof := head_proof(project()[1])) is None:
            raise Refused(
                f"{POLICY} sets no `loop.head_proof`: --head-proof has no status to publish"
            )
        if args.head_proof and not args.record:
            raise Refused("--head-proof goes with --record: the head proof is the checkout's")
        if args.rerun and (not args.record or args.head_proof):
            raise Refused(
                "--rerun goes with --record alone: it reruns the selection on the checkout's HEAD and records it"
            )
        if args.no_push and not args.rerun:
            raise Refused(
                "--no-push goes with --rerun: only a rerun's record is kept for another job to push"
            )
        if args.record:
            refuse_changes()  # before the detach, a step name's plan or a narrowed base is read (#3006)
        if (
            args.place
            and (args.record or args.run)
            and not os.environ.get(DETACHED)
            and (code := placed_gate(argv)) is not None
        ):
            return code
        KEEP.set(args.no_push)
        if args.step:
            asked_steps(args)
        held = ASKED.set(tuple(dict.fromkeys(args.step or ())))
        try:
            return (
                local_ci(args.pr, proof, args.run, args.head, args.base, args.rerun)
                if leads_its_session()
                else detach(argv)
            )
        finally:
            ASKED.reset(held)
    if args.command == "land":
        if args.only and not args.pr:
            parser.error("land --only needs a PR: there is nothing to restrict to")
        if args.only and args.all:
            parser.error("land --only and --all cannot be combined")
        only = bool(args.pr) and not args.all
        return land(args.pr or None, args.wait, only, args.json)
    if args.command == "auto-land":
        return auto_land(args.pr, args.dry_run)
    if args.command == "overlap":
        if (args.pr is None) == (args.files is None):
            raise Refused("overlap takes a PR number, or --files <path>... for a story with no PR")
        if args.base and args.pr is not None:
            raise Refused("--base goes with --files: a PR's own base is the one compared")
        return overlap(args.pr, args.files or [], args.base)
    if args.command == "graduate":
        return graduate(args.epic, args.pr)
    return verdict(args.pr, args.report)


def asked_steps(args: argparse.Namespace) -> None:
    """Refuse a `local-ci --step` that the gate can't run by name: it goes with `--record` alone (no PR, head proof,
    rerun or base), and each name must be a step of .gatekeeper.yml's `checks.steps` (#2295)."""
    if not args.record or args.head_proof or args.rerun or args.base:
        raise Refused(
            "local-ci --step goes with --record alone: it runs and records the named gate steps on HEAD"
        )
    names = [step["name"] for step in gate_plan(every=True) if not step["legacy"]]
    if unknown := [name for name in args.step if name not in names]:
        raise Refused(
            f"local-ci --step {unknown[0]}: .gatekeeper.yml's `checks.steps` has no step of that name"
            + (f" (its steps: {', '.join(names)})" if names else " (it sets no `checks.steps`)")
        )


def cli(argv: list[str]) -> int:
    """The command line's run: main(), after leaving this script's own environment, recording a detached run's end."""
    leave_own_environment()  # before any command it starts
    detached = os.environ.pop(
        DETACHED, None
    )  # set by detach() for the run it starts, and for no process under it
    code = main(argv)
    if detached:
        finished(detached, code, RAN.get("command"))
    return code


if __name__ == "__main__":
    sys.exit(cli(sys.argv[1:]))
