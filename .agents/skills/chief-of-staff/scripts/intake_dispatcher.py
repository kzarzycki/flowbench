#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = ["pyyaml"]
# ///
"""Stateless, forge-driven GitHub Intake & Event Dispatcher (Seam 3).

Queries configured repositories directly from GitHub (never using a local ``leads.registry`` file as
source of truth), resolves live session states through a swappable Seam 2 runtime port
(``status`` / ``send(..., delivery="queue_on_idle")`` / ``spawn``), and routes actionable work to
the owning Lead or Project Manager with deterministic cooldown deduplication and ``--dry-run --json``
inspection.

    intake_dispatcher.py [--file <cos.yml>] [--home <dir>] [--repo <owner/name> ...]
                         [--route <repo>=<session> ...] [--cos-session <id>] [--server <url>]
                         [--snapshot-json <file> | --fetch-cmd <cmd>]
                         [--state-file <path>] [--cooldown-seconds <n>] [--bootstrap]
                         [--dry-run] [--json]

Actionable intake classes:
* ``unclaimed-bug``: open ``kind:bug`` issue (not an ``epic`` container, not ``needs-owner`` or
  ``loop:hold``, no open linked PR, no active ``Session`` claim).
* ``approved-spec``: open ``approved:spec`` issue (not an ``epic`` container, not ``needs-owner`` or
  ``loop:hold``, no open linked PR, no active ``Session`` claim).
* ``stalled-pr``: open PR carrying ``loop:dequeued`` or failing checks (not ``loop:hold`` or
  ``needs-owner``) whose owning ``Session`` is idle/stopped (routed directly to that Lead) or
  missing/archived (routed to the repo's owning PM or ``cos_session``).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
import time
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable, Protocol, runtime_checkable

sys.path.insert(0, str(Path(__file__).resolve().parent))
import cos_values

DEFAULT_COOLDOWN_SECONDS = 1800.0
DELIVERY_MODES = ("steer", "queue_on_idle")
DEFAULT_DELIVERY = "queue_on_idle"

BUG_LABEL = "kind:bug"
APPROVED_SPEC_LABEL = "approved:spec"
EPIC_LABEL = "epic"
DEQUEUED_LABEL = "loop:dequeued"
SKIP_LABELS = frozenset({"needs-owner", "loop:hold"})

RUNNING_STATES = frozenset({"running", "launching", "queued", "starting"})
STOPPED_STATES = frozenset({"stopped", "cancelled", "failed"})
FAILING_CONCLUSIONS = frozenset(
    {"FAILURE", "TIMED_OUT", "ACTION_REQUIRED", "STARTUP_FAILURE", "ERROR"}
)

SESSION_URL_RE = re.compile(r"/c/([0-9a-fA-F]{8,64})(?![0-9A-Za-z_-])")
RECORD_SESSION_RE = re.compile(
    r"^Session:[ \t]*(\S+)",
    re.MULTILINE,
)
IMPL_SESSION_RE = re.compile(
    r"^Impl:[^\n]*?\bSession:[ \t]*(\S+)",
    re.MULTILINE,
)
ISSUE_REF_RE = re.compile(
    r"(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?|part\s+of|implements?)\s+(?:([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+))?#(\d+)"
    r"|github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/issues/(\d+)"
    r"|([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)#(\d+)",
    re.IGNORECASE,
)
BARE_ISSUE_REF_RE = re.compile(r"(?<![\w/])#(\d+)(?!\d)")

# Note: GitHub GraphQL rejects `CheckRun.isRequired` and `StatusContext.isRequired` without a
# per-PR `pullRequestNumber`/`pullRequestId` argument, so batched list queries fetch rollup state
# plus up to 100 contexts with `totalCount` (falling back to `rollup:failure` when truncated).
INTAKE_GRAPHQL = """
query($owner: String!, $name: String!, $prCursor: String, $issueCursor: String) {
  repository(owner: $owner, name: $name) {
    pullRequests(states: OPEN, first: 100, after: $prCursor, orderBy: {field: UPDATED_AT, direction: DESC}) {
      pageInfo { hasNextPage endCursor }
      nodes {
        number title url isDraft updatedAt headRefName headRefOid body
        labels(first: 20) { nodes { name } }
        closingIssuesReferences(first: 20) { nodes { number } }
        comments(last: 100) { nodes { body createdAt } }
        commits(last: 1) {
          nodes {
            commit {
              oid
              statusCheckRollup {
                state
                contexts(first: 100) {
                  totalCount
                  nodes {
                    __typename
                    ... on CheckRun { name status conclusion }
                    ... on StatusContext { context state }
                  }
                }
              }
            }
          }
        }
      }
    }
    issues(states: OPEN, first: 100, after: $issueCursor, orderBy: {field: UPDATED_AT, direction: DESC}) {
      pageInfo { hasNextPage endCursor }
      nodes {
        number title url updatedAt body
        issueFieldValues(first: 10) {
          nodes {
            ... on IssueFieldTextValue {
              value
              field { ... on IssueFieldText { name } }
            }
          }
        }
        labels(first: 20) { nodes { name } }
        assignees(first: 5) { nodes { login } }
        comments(last: 100) { nodes { body createdAt } }
        subIssuesSummary { total completed }
      }
    }
  }
}
"""


# ---- Seam 2 runtime port ----------------------------------------------------------------------


@dataclass(frozen=True)
class SessionStatus:
    """Normalized live status of a runtime session."""

    session_id: str
    state: str  # running | idle | stopped | archived | missing | unknown
    raw_status: str = ""
    archived: bool = False
    runner_online: bool | None = None
    pending_elicitations: int = 0
    error: str | None = None

    @property
    def holds_issue_claim(self) -> bool:
        """Whether this session actively holds an issue claim (fail-closed on unknown)."""
        return self.state in ("running", "idle", "unknown")


@dataclass(frozen=True)
class DispatchResult:
    """Outcome of a single runtime dispatch (send or spawn)."""

    ok: bool
    action: str  # send | spawn | dry_run | error
    target: str
    delivery: str | None = None
    detail: str = ""


@runtime_checkable
class RuntimeAdapter(Protocol):
    """Swappable Seam 2 runtime port used by the stateless intake dispatcher."""

    def status(self, session_id: str) -> SessionStatus: ...

    def send(
        self,
        session_id: str,
        message: str,
        *,
        delivery: str = DEFAULT_DELIVERY,
    ) -> DispatchResult: ...

    def spawn(
        self,
        repo: str,
        title: str,
        brief: str,
        *,
        role: str | None = None,
    ) -> DispatchResult: ...


def normalize_omnigent_status(session_id: str, payload: dict[str, Any]) -> SessionStatus:
    """Map an Omnigent ``GET /v1/sessions/{sid}`` JSON object into ``SessionStatus``."""
    archived = bool(payload.get("archived"))
    raw_status = str(payload.get("status") or "").strip().lower()
    runner_online = payload.get("runner_online")
    if not isinstance(runner_online, bool):
        runner_online = None
    pending = payload.get("pending_elicitations") or []
    pending_count = len(pending) if isinstance(pending, list) else 0
    if archived:
        state = "archived"
    elif raw_status in RUNNING_STATES:
        state = "running"
    elif raw_status in STOPPED_STATES or runner_online is False:
        state = "stopped"
    else:
        state = "idle"
    return SessionStatus(
        session_id=session_id,
        state=state,
        raw_status=raw_status,
        archived=archived,
        runner_online=runner_online,
        pending_elicitations=pending_count,
    )


def _read_omnigent_token(server: str) -> str | None:
    """Best-effort bearer token lookup from ``OMNIGENT_RUNNER_TOKEN`` or ``~/.omnigent/auth_tokens.json``."""
    env_tok = os.environ.get("OMNIGENT_RUNNER_TOKEN")
    if env_tok:
        return env_tok.strip()
    auth_file = Path.home() / ".omnigent" / "auth_tokens.json"
    if not auth_file.is_file():
        return None
    try:
        data = json.loads(auth_file.read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    norm = server.rstrip("/")
    entry = data.get(norm) or data.get(server)
    if isinstance(entry, str) and entry.strip():
        return entry.strip()
    if isinstance(entry, dict):
        tok = entry.get("access_token") or entry.get("token")
        if isinstance(tok, str) and tok.strip():
            return tok.strip()
    return None


class OmnigentRuntimeAdapter:
    """Concrete Seam 2 runtime adapter speaking Omnigent's HTTP API."""

    def __init__(
        self,
        server: str,
        *,
        token: str | None = None,
        timeout: float = 15.0,
        http_call: Callable[[str, str, dict[str, Any] | None], tuple[int, dict[str, Any]]]
        | None = None,
    ) -> None:
        self.server = server.rstrip("/")
        self.token = token if token is not None else _read_omnigent_token(self.server)
        self.timeout = timeout
        self._http_call = http_call

    def _call(
        self, method: str, path: str, body: dict[str, Any] | None = None
    ) -> tuple[int, dict[str, Any]]:
        if self._http_call is not None:
            return self._http_call(method, path, body)
        url = f"{self.server}{path}"
        headers = {"Accept": "application/json"}
        data: bytes | None = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read().decode("utf-8")
                parsed = json.loads(raw) if raw.strip() else {}
                return int(resp.status), parsed if isinstance(parsed, dict) else {}
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", errors="replace")
            try:
                parsed = json.loads(raw) if raw.strip() else {}
            except ValueError:
                parsed = {"error": raw.strip()}
            return int(exc.code), parsed if isinstance(parsed, dict) else {"error": raw.strip()}

    def status(self, session_id: str) -> SessionStatus:
        try:
            code, payload = self._call("GET", f"/v1/sessions/{session_id}", None)
        except Exception as exc:  # noqa: BLE001 - fail closed on transport errors
            return SessionStatus(session_id=session_id, state="unknown", error=str(exc))
        if code == 404:
            return SessionStatus(session_id=session_id, state="missing", raw_status="404")
        if code >= 400:
            return SessionStatus(
                session_id=session_id,
                state="unknown",
                error=f"HTTP {code}: {payload.get('error') or payload}",
            )
        return normalize_omnigent_status(session_id, payload)

    def send(
        self,
        session_id: str,
        message: str,
        *,
        delivery: str = DEFAULT_DELIVERY,
    ) -> DispatchResult:
        if delivery not in DELIVERY_MODES:
            return DispatchResult(
                ok=False,
                action="error",
                target=session_id,
                delivery=delivery,
                detail=f"unsupported delivery mode: {delivery!r}",
            )
        body: dict[str, Any] = {
            "type": "message",
            "data": {
                "role": "user",
                "content": [{"type": "input_text", "text": message}],
                "delivery": delivery,
            },
        }
        try:
            code, payload = self._call("POST", f"/v1/sessions/{session_id}/events", body)
        except Exception as exc:  # noqa: BLE001
            return DispatchResult(
                ok=False,
                action="error",
                target=session_id,
                delivery=delivery,
                detail=str(exc),
            )
        if code >= 400:
            return DispatchResult(
                ok=False,
                action="error",
                target=session_id,
                delivery=delivery,
                detail=f"HTTP {code}: {payload.get('error') or payload}",
            )
        return DispatchResult(
            ok=True,
            action="send",
            target=session_id,
            delivery=delivery,
            detail=f"HTTP {code}",
        )

    def spawn(
        self,
        repo: str,
        title: str,
        brief: str,
        *,
        role: str | None = None,
    ) -> DispatchResult:
        body: dict[str, Any] = {
            "title": title,
            "input": brief,
            "labels": {"intake.repo": repo, **({"intake.role": role} if role else {})},
        }
        try:
            code, payload = self._call("POST", "/v1/sessions", body)
        except Exception as exc:  # noqa: BLE001
            return DispatchResult(ok=False, action="error", target=repo, detail=str(exc))
        if code >= 400:
            return DispatchResult(
                ok=False,
                action="error",
                target=repo,
                detail=f"HTTP {code}: {payload.get('error') or payload}",
            )
        sid = str(payload.get("id") or repo)
        return DispatchResult(ok=True, action="spawn", target=sid, detail=f"HTTP {code}")


class StaticRuntimeAdapter:
    """Offline / test adapter serving fixed session states with zero network calls."""

    def __init__(self, statuses: dict[str, str] | None = None) -> None:
        self._statuses = dict(statuses or {})
        self.sent: list[dict[str, Any]] = []
        self.spawned: list[dict[str, Any]] = []

    def status(self, session_id: str) -> SessionStatus:
        state = self._statuses.get(session_id, "unknown")
        return SessionStatus(
            session_id=session_id,
            state=state,
            raw_status=state,
            archived=(state == "archived"),
        )

    def send(
        self,
        session_id: str,
        message: str,
        *,
        delivery: str = DEFAULT_DELIVERY,
    ) -> DispatchResult:
        if delivery not in DELIVERY_MODES:
            return DispatchResult(
                ok=False,
                action="error",
                target=session_id,
                delivery=delivery,
                detail=f"unsupported delivery mode: {delivery!r}",
            )
        self.sent.append({"session_id": session_id, "message": message, "delivery": delivery})
        return DispatchResult(
            ok=True, action="send", target=session_id, delivery=delivery, detail="recorded"
        )

    def spawn(
        self,
        repo: str,
        title: str,
        brief: str,
        *,
        role: str | None = None,
    ) -> DispatchResult:
        self.spawned.append({"repo": repo, "title": title, "brief": brief, "role": role})
        return DispatchResult(ok=True, action="spawn", target=f"spawned:{repo}", detail="recorded")


# ---- GitHub snapshot normalization & extraction -----------------------------------------------


def extract_session_id(value: str | None) -> str | None:
    """Extract a session id from a ``.../c/<id>`` URL or a bare hex/alphanumeric id."""
    if not value:
        return None
    text = str(value).strip()
    if not text:
        return None
    m = SESSION_URL_RE.search(text)
    if m:
        return m.group(1)
    if re.fullmatch(r"[0-9a-fA-F]{8,64}", text):
        return text
    return None


def _label_names(raw_labels: Any) -> list[str]:
    if isinstance(raw_labels, dict) and "nodes" in raw_labels:
        raw_labels = raw_labels.get("nodes") or []
    out: list[str] = []
    for item in raw_labels or ():
        if isinstance(item, dict) and item.get("name"):
            out.append(str(item["name"]))
        elif isinstance(item, str) and item.strip():
            out.append(item.strip())
    return out


def _normalize_checks(pr_node: dict[str, Any]) -> tuple[str, list[dict[str, Any]]]:
    """Extract ``(rollup_state, checks)`` from either GraphQL or pre-normalized PR dicts."""
    if "checks" in pr_node and isinstance(pr_node["checks"], list):
        rollup = str(pr_node.get("rollup_state") or "").upper()
        norm_checks: list[dict[str, Any]] = []
        for c in pr_node["checks"]:
            if not isinstance(c, dict):
                continue
            norm_checks.append(
                {
                    "name": str(c.get("name") or c.get("context") or ""),
                    "status": str(c.get("status") or "COMPLETED").upper(),
                    "conclusion": str(c.get("conclusion") or c.get("state") or "").upper(),
                    "required": c.get("required"),
                }
            )
        return rollup, norm_checks

    commits = (
        ((pr_node.get("commits") or {}).get("nodes") or []) if isinstance(pr_node, dict) else []
    )
    commit = (commits[-1].get("commit") or {}) if commits and isinstance(commits[-1], dict) else {}
    rollup_obj = commit.get("statusCheckRollup") or {}
    rollup_state = str(rollup_obj.get("state") or "").upper()
    contexts = (rollup_obj.get("contexts") or {}).get("nodes") or []
    checks: list[dict[str, Any]] = []
    for ctx in contexts:
        if not isinstance(ctx, dict):
            continue
        typename = ctx.get("__typename")
        if typename == "StatusContext" or ("context" in ctx and "name" not in ctx):
            checks.append(
                {
                    "name": str(ctx.get("context") or ""),
                    "status": "COMPLETED",
                    "conclusion": str(ctx.get("state") or "").upper(),
                    "required": ctx.get("isRequired"),
                }
            )
        else:
            checks.append(
                {
                    "name": str(ctx.get("name") or ""),
                    "status": str(ctx.get("status") or "").upper(),
                    "conclusion": str(ctx.get("conclusion") or "").upper(),
                    "required": ctx.get("isRequired"),
                }
            )
    return rollup_state, checks


def _extract_session_field(node: dict[str, Any]) -> str | None:
    """Extract the GitHub `Session` issue field text value from a GraphQL or fixture node."""
    direct = node.get("session_field")
    if isinstance(direct, str) and direct.strip():
        return direct.strip()
    ifv = node.get("issueFieldValues")
    nodes = ifv.get("nodes") if isinstance(ifv, dict) else ifv
    if isinstance(nodes, list):
        for entry in nodes:
            if not isinstance(entry, dict):
                continue
            field = entry.get("field")
            fname = str(field.get("name") or "").strip().lower() if isinstance(field, dict) else ""
            val = entry.get("value")
            if fname == "session" and isinstance(val, str) and val.strip():
                return val.strip()
    return None


def normalize_repo_snapshot(raw: dict[str, Any]) -> dict[str, Any]:
    """Normalize raw GitHub GraphQL ``data.repository`` (or pre-normalized dict) into one schema."""
    if "pullRequests" not in raw and "pull_requests" in raw:
        # Already normalized: ensure standard defaults.
        return {
            "pull_requests": list(raw.get("pull_requests") or []),
            "issues": list(raw.get("issues") or []),
            "truncated": list(raw.get("truncated") or []),
        }

    truncated: list[str] = []
    pr_conn = raw.get("pullRequests") or {}
    if (pr_conn.get("pageInfo") or {}).get("hasNextPage"):
        truncated.append("pullRequests")
    prs: list[dict[str, Any]] = []
    for node in pr_conn.get("nodes") or []:
        if not isinstance(node, dict) or node.get("number") is None:
            continue
        closing = [
            int(c["number"])
            for c in ((node.get("closingIssuesReferences") or {}).get("nodes") or [])
            if isinstance(c, dict) and c.get("number") is not None
        ]
        comments = [
            {"body": c.get("body") or "", "created_at": c.get("createdAt")}
            for c in ((node.get("comments") or {}).get("nodes") or [])
            if isinstance(c, dict)
        ]
        rollup_state, checks = _normalize_checks(node)
        commits = (node.get("commits") or {}).get("nodes") or []
        commit_obj = (
            (commits[-1].get("commit") or {}) if commits and isinstance(commits[-1], dict) else {}
        )
        commit_oid = str(commit_obj.get("oid") or "")
        contexts_obj = (commit_obj.get("statusCheckRollup") or {}).get("contexts") or {}
        total_contexts = contexts_obj.get("totalCount")
        checks_truncated = isinstance(total_contexts, int) and total_contexts > len(checks)
        prs.append(
            {
                "number": int(node["number"]),
                "title": str(node.get("title") or ""),
                "url": str(node.get("url") or ""),
                "is_draft": bool(node.get("isDraft")),
                "updated_at": str(node.get("updatedAt") or ""),
                "head_ref": str(node.get("headRefName") or ""),
                "head_sha": str(node.get("headRefOid") or commit_oid or ""),
                "body": str(node.get("body") or ""),
                "labels": _label_names(node.get("labels")),
                "closing_issues": closing,
                "comments": comments,
                "rollup_state": rollup_state,
                "checks": checks,
                "checks_truncated": checks_truncated,
            }
        )

    issue_conn = raw.get("issues") or {}
    if (issue_conn.get("pageInfo") or {}).get("hasNextPage"):
        truncated.append("issues")
    issues: list[dict[str, Any]] = []
    for node in issue_conn.get("nodes") or []:
        if not isinstance(node, dict) or node.get("number") is None:
            continue
        assignees = [
            str(a["login"])
            for a in ((node.get("assignees") or {}).get("nodes") or [])
            if isinstance(a, dict) and a.get("login")
        ]
        comments = [
            {"body": c.get("body") or "", "created_at": c.get("createdAt")}
            for c in ((node.get("comments") or {}).get("nodes") or [])
            if isinstance(c, dict)
        ]
        issues.append(
            {
                "number": int(node["number"]),
                "title": str(node.get("title") or ""),
                "url": str(node.get("url") or ""),
                "updated_at": str(node.get("updatedAt") or ""),
                "body": str(node.get("body") or ""),
                "labels": _label_names(node.get("labels")),
                "assignees": assignees,
                "comments": comments,
                "sub_issues": node.get("subIssuesSummary") or {},
                "session_field": _extract_session_field(node),
            }
        )
    return {"pull_requests": prs, "issues": issues, "truncated": truncated}


def fetch_repo_gh(repo: str, *, max_pages: int = 10) -> dict[str, Any]:
    """Fetch all open issues and open PRs for ``repo`` via paginated GitHub GraphQL."""
    if "/" not in repo:
        raise ValueError(f"invalid repo slug {repo!r}: expected owner/name")
    owner, name = repo.split("/", 1)
    all_prs: list[dict[str, Any]] = []
    all_issues: list[dict[str, Any]] = []
    pr_cursor: str | None = None
    issue_cursor: str | None = None
    need_prs = True
    need_issues = True
    truncated: list[str] = []

    for _ in range(max_pages):
        cmd = [
            "gh",
            "api",
            "graphql",
            "-f",
            f"query={INTAKE_GRAPHQL}",
            "-f",
            f"owner={owner}",
            "-f",
            f"name={name}",
        ]
        if pr_cursor:
            cmd += ["-f", f"prCursor={pr_cursor}"]
        if issue_cursor:
            cmd += ["-f", f"issueCursor={issue_cursor}"]
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=60, check=False)
        if r.returncode != 0:
            raise RuntimeError(r.stderr.strip() or f"gh api graphql exited {r.returncode}")
        payload = json.loads(r.stdout)
        repo_node = (payload.get("data") or {}).get("repository")
        if not isinstance(repo_node, dict):
            raise TypeError("missing data.repository in GraphQL response")
        page = normalize_repo_snapshot(repo_node)
        if need_prs:
            all_prs.extend(page["pull_requests"])
            pr_info = (repo_node.get("pullRequests") or {}).get("pageInfo") or {}
            if pr_info.get("hasNextPage") and pr_info.get("endCursor"):
                pr_cursor = str(pr_info["endCursor"])
            else:
                need_prs = False
        if need_issues:
            all_issues.extend(page["issues"])
            iss_info = (repo_node.get("issues") or {}).get("pageInfo") or {}
            if iss_info.get("hasNextPage") and iss_info.get("endCursor"):
                issue_cursor = str(iss_info["endCursor"])
            else:
                need_issues = False
        if not need_prs and not need_issues:
            break
    else:
        if need_prs:
            truncated.append("pullRequests")
        if need_issues:
            truncated.append("issues")

    return {"pull_requests": all_prs, "issues": all_issues, "truncated": truncated}


def fetch_repo_cmd(repo: str, cmd: str) -> dict[str, Any]:
    """Fetch a repo snapshot by running ``cmd`` with ``{repo}`` substituted."""
    r = subprocess.run(
        shlex.split(cmd.replace("{repo}", shlex.quote(repo))),
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    if r.returncode != 0:
        raise RuntimeError(r.stderr.strip() or f"fetch-cmd exited {r.returncode}")
    data = json.loads(r.stdout)
    if not isinstance(data, dict):
        raise TypeError("fetch-cmd did not print a JSON object")
    return normalize_repo_snapshot(data)


# ---- Pure classification, session extraction & routing ----------------------------------------


def is_epic_container(issue: dict[str, Any]) -> bool:
    """Whether ``issue`` is an epic container (carries ``epic`` label or has sub-issues)."""
    labels = {lbl.lower() for lbl in _label_names(issue.get("labels"))}
    if EPIC_LABEL in labels:
        return True
    sub = (
        issue.get("sub_issues")
        or issue.get("sub_issues_summary")
        or issue.get("subIssuesSummary")
        or {}
    )
    if isinstance(sub, dict):
        try:
            if int(sub.get("total") or 0) > 0:
                return True
        except (TypeError, ValueError):
            pass
    return False


def pr_linked_issue_numbers(pr: dict[str, Any], repo: str) -> set[int]:
    """Issue numbers in ``repo`` linked to ``pr`` via closing refs, keywords, or URLs."""
    linked: set[int] = set()
    for n in pr.get("closing_issues") or ():
        if isinstance(n, int):
            linked.add(n)
    text = f"{pr.get('title') or ''}\n{pr.get('body') or ''}"
    repo_low = repo.lower()
    for m in ISSUE_REF_RE.finditer(text):
        r1, n1, r2, n2, r3, n3 = m.groups()
        if n1:
            if not r1 or r1.lower() == repo_low:
                linked.add(int(n1))
        elif n2 and r2 and r2.lower() == repo_low:
            linked.add(int(n2))
        elif n3 and r3 and r3.lower() == repo_low:
            linked.add(int(n3))
    for m in BARE_ISSUE_REF_RE.finditer(text):
        linked.add(int(m.group(1)))
    return linked


def extract_issue_session(issue: dict[str, Any]) -> str | None:
    """Active ``Session`` claim id for ``issue``, from its ``Session`` field or claim records.

    Reads ``Assigned: @...`` / ``Handover: @...`` / ``Released: @...`` comments in chronological
    order (matching engineering-loop's ``loop.claim_holder``), plus an explicit ``session_field`` if set.
    A session-less ``Assigned:``/``Handover:`` comment does not erase an earlier session claim.
    """
    claim_sid: str | None = None
    released_last = False
    for comment in issue.get("comments") or ():
        body = comment.get("body") or "" if isinstance(comment, dict) else str(comment)
        first = body.strip().split("\n", 1)[0].strip()
        if first.startswith(("Assigned: @", "Handover: @")):
            m = RECORD_SESSION_RE.search(body)
            if m and (sid := extract_session_id(m.group(1))):
                claim_sid = sid
                released_last = False
        elif first.startswith("Released: @"):
            claim_sid = None
            released_last = True
    if claim_sid:
        return claim_sid
    # Explicit GitHub `Session` issue field (unless explicitly released after the fact via comments)
    field_sid = extract_session_id(_extract_session_field(issue))
    if field_sid and not released_last:
        return field_sid
    return None


def extract_pr_session(
    pr: dict[str, Any],
    issue_sessions: dict[int, str],
    repo: str,
) -> str | None:
    """Owning ``Session`` id for ``pr``: explicit field -> ``Owner:`` comment -> ``Impl:`` line -> linked issue."""
    if direct := extract_session_id(pr.get("session_field") or pr.get("owner_session")):
        return direct
    owner_sid: str | None = None
    for comment in pr.get("comments") or ():
        body = comment.get("body") or "" if isinstance(comment, dict) else str(comment)
        first = body.strip().split("\n", 1)[0].strip()
        if first.startswith(("Owner:", "Assigned: @", "Handover: @")):
            m = RECORD_SESSION_RE.search(body)
            if m and (sid := extract_session_id(m.group(1))):
                owner_sid = sid
    if owner_sid:
        return owner_sid
    body = str(pr.get("body") or "")
    if (m := IMPL_SESSION_RE.search(body)) and (sid := extract_session_id(m.group(1))):
        return sid
    if (m := RECORD_SESSION_RE.search(body)) and (sid := extract_session_id(m.group(1))):
        return sid
    for num in sorted(pr_linked_issue_numbers(pr, repo)):
        if num in issue_sessions:
            return issue_sessions[num]
    return None


def pr_failing_checks(pr: dict[str, Any]) -> list[str]:
    """Sorted failing check names on ``pr``.

    When any check explicitly marks ``required`` (True/False), only required failing checks are
    counted; otherwise all completed checks with a failing conclusion count (with a rollup fallback
    when individual check contexts are absent).
    """
    _, checks = _normalize_checks(pr)
    has_required_flag = any(c.get("required") is not None for c in checks)
    failing: set[str] = set()
    for c in checks:
        if has_required_flag and not c.get("required"):
            continue
        status = str(c.get("status") or "").upper()
        conclusion = str(c.get("conclusion") or "").upper()
        if status in ("", "COMPLETED") and conclusion in FAILING_CONCLUSIONS:
            failing.add(str(c.get("name") or "unnamed-check"))
    if not failing and (not checks or pr.get("checks_truncated")):
        rollup = str(pr.get("rollup_state") or "").upper()
        if rollup in ("FAILURE", "ERROR"):
            failing.add("rollup:failure")
    return sorted(failing)


@dataclass(frozen=True)
class RouteTarget:
    session_id: str | None
    role: str  # lead | pm | cos | none


def resolve_repo_route(
    repo: str,
    managers: list[dict[str, Any]],
    cli_routes: dict[str, str],
    cos_session: str | None,
) -> RouteTarget:
    """Resolve the owning PM or CoS session for ``repo``."""
    short = repo.rsplit("/", 1)[-1]
    for key in (repo, repo.lower(), short, short.lower()):
        if route_sid := cli_routes.get(key):
            return RouteTarget(session_id=route_sid, role="pm")
    for m in managers:
        if not isinstance(m, dict):
            continue
        scope = [str(s).strip().lower() for s in (m.get("scope") or ())]
        if repo.lower() in scope or short.lower() in scope:
            sid = str(m.get("session") or "").strip()
            if sid:
                return RouteTarget(session_id=sid, role="pm")
    if cos_session and cos_session.strip():
        return RouteTarget(session_id=cos_session.strip(), role="cos")
    return RouteTarget(session_id=None, role="none")


def compute_state_hash(
    *,
    repo: str,
    item_key: str,
    kind: str,
    target_session: str | None,
    fingerprint: dict[str, Any],
) -> str:
    """Deterministic 16-hex digest over an actionable item's routing & forge state."""
    payload = {
        "repo": repo,
        "item": item_key,
        "kind": kind,
        "target": target_session or "",
        "fingerprint": fingerprint,
    }
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:16]


# ---- Idempotent cooldown dedupe store ---------------------------------------------------------


class DedupeStore:
    """Lightweight optional cooldown cache keyed by ``(repo, item, state_hash)``.

    Never holds workflow truth — only suppresses identical alerts within ``cooldown_seconds`` and
    supports ``--bootstrap`` seeding so restarts never replay pre-existing backlog alerts.
    """

    def __init__(self, entries: dict[str, dict[str, Any]] | None = None) -> None:
        self.entries: dict[str, dict[str, Any]] = dict(entries or {})

    @classmethod
    def load(cls, path: Path | None) -> DedupeStore:
        if path is None or not path.is_file():
            return cls()
        try:
            data = json.loads(path.read_text())
        except (OSError, ValueError):
            return cls()
        raw = data.get("entries") if isinstance(data, dict) else None
        if not isinstance(raw, dict):
            return cls()
        return cls({str(k): v for k, v in raw.items() if isinstance(v, dict)})

    @staticmethod
    def make_key(repo: str, item_key: str, state_hash: str) -> str:
        return f"{repo}|{item_key}|{state_hash}"

    def is_suppressed(
        self,
        repo: str,
        item_key: str,
        state_hash: str,
        *,
        now: float,
        cooldown_seconds: float,
    ) -> bool:
        entry = self.entries.get(self.make_key(repo, item_key, state_hash))
        if not entry:
            return False
        recorded = float(entry.get("recorded_at") or 0.0)
        if entry.get("bootstrapped"):
            # A bootstrapped state stays suppressed until the state_hash changes.
            return True
        if cooldown_seconds <= 0:
            return False
        return (now - recorded) < cooldown_seconds

    def record(
        self,
        repo: str,
        item_key: str,
        state_hash: str,
        *,
        now: float,
        kind: str,
        target: str,
        bootstrapped: bool = False,
    ) -> None:
        self.entries[self.make_key(repo, item_key, state_hash)] = {
            "recorded_at": now,
            "kind": kind,
            "target": target,
            "bootstrapped": bootstrapped,
        }

    def prune(self, *, now: float, cooldown_seconds: float) -> None:
        horizon = max(cooldown_seconds * 4.0, 86400.0)
        self.entries = {
            k: v
            for k, v in self.entries.items()
            if v.get("bootstrapped") or (now - float(v.get("recorded_at") or 0.0)) <= horizon
        }

    def save(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f"{path.name}.tmp.{os.getpid()}")
        payload = {"version": 1, "entries": self.entries}
        tmp.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n")
        os.replace(tmp, path)


# ---- Dispatcher core --------------------------------------------------------------------------


@dataclass(frozen=True)
class DispatchDecision:
    repo: str
    item: str  # e.g. "issue#42" or "pr#99"
    number: int
    kind: str  # unclaimed-bug | approved-spec | stalled-pr
    action: str  # dispatch | dry_run | deduped | bootstrapped | skip | unroutable | error
    reason: str
    target_session: str | None = None
    target_role: str = "none"
    delivery: str | None = None
    state_hash: str = ""
    title: str = ""
    url: str = ""
    message: str = ""
    details: dict[str, Any] = field(default_factory=dict)


def _format_dispatch_message(
    *,
    kind: str,
    repo: str,
    number: int,
    title: str,
    url: str,
    details: dict[str, Any],
) -> str:
    ref = f"{repo}#{number}"
    link = f" ({url})" if url else ""
    if kind == "unclaimed-bug":
        return (
            f"[Intake] Unclaimed bug {ref}{link}: {title}\n"
            f"Action: triage and start a lead (or park with `needs-owner` if owner input is required)."
        )
    if kind == "approved-spec":
        return (
            f"[Intake] Approved spec {ref}{link}: {title}\n"
            f"Action: dispatch a lead to build this approved spec (no open PR or active Session claim)."
        )
    reasons: list[str] = []
    if details.get("dequeued"):
        reasons.append("`loop:dequeued`")
    failing = details.get("failing_checks") or []
    if failing:
        reasons.append(f"failing checks: {', '.join(failing)}")
    why = " and ".join(reasons) or "stalled"
    owner_state = details.get("owner_state") or "none"
    return (
        f"[Intake] Stalled PR {ref}{link}: {title}\n"
        f"Trigger: {why} (head {details.get('head_sha', '')[:12] or '?'}, owning session state: {owner_state}).\n"
        f"Action: inspect the failure/eviction, fix on the PR branch, and re-verify."
    )


def evaluate_repo(
    repo: str,
    snapshot: dict[str, Any],
    *,
    adapter: RuntimeAdapter,
    repo_route: RouteTarget,
    dedupe: DedupeStore,
    now: float,
    cooldown_seconds: float = DEFAULT_COOLDOWN_SECONDS,
    delivery: str = DEFAULT_DELIVERY,
    dry_run: bool = False,
    bootstrap: bool = False,
) -> list[DispatchDecision]:
    """Evaluate one repo snapshot and execute (or plan, under ``dry_run``) dispatches."""
    norm = normalize_repo_snapshot(snapshot)
    prs = norm["pull_requests"]
    issues = norm["issues"]

    status_cache: dict[str, SessionStatus] = {}

    def get_status(sid: str) -> SessionStatus:
        if sid not in status_cache:
            status_cache[sid] = adapter.status(sid)
        return status_cache[sid]

    linked_issues: set[int] = set()
    for pr in prs:
        linked_issues |= pr_linked_issue_numbers(pr, repo)

    issue_sessions: dict[int, str] = {}
    for issue in issues:
        num = int(issue["number"])
        if sid := extract_issue_session(issue):
            issue_sessions[num] = sid

    decisions: list[DispatchDecision] = []

    def _emit_or_suppress(
        *,
        item_key: str,
        number: int,
        kind: str,
        target: RouteTarget,
        fingerprint: dict[str, Any],
        title: str,
        url: str,
        details: dict[str, Any],
    ) -> None:
        state_hash = compute_state_hash(
            repo=repo,
            item_key=item_key,
            kind=kind,
            target_session=target.session_id,
            fingerprint=fingerprint,
        )
        if not target.session_id:
            decisions.append(
                DispatchDecision(
                    repo=repo,
                    item=item_key,
                    number=number,
                    kind=kind,
                    action="unroutable",
                    reason="no PM or cos_session configured for repo",
                    target_session=None,
                    target_role="none",
                    state_hash=state_hash,
                    title=title,
                    url=url,
                    details=details,
                )
            )
            return

        if dedupe.is_suppressed(
            repo, item_key, state_hash, now=now, cooldown_seconds=cooldown_seconds
        ):
            decisions.append(
                DispatchDecision(
                    repo=repo,
                    item=item_key,
                    number=number,
                    kind=kind,
                    action="deduped",
                    reason="suppressed by cooldown/bootstrap dedupe",
                    target_session=target.session_id,
                    target_role=target.role,
                    delivery=delivery,
                    state_hash=state_hash,
                    title=title,
                    url=url,
                    details=details,
                )
            )
            return

        message = _format_dispatch_message(
            kind=kind, repo=repo, number=number, title=title, url=url, details=details
        )

        if bootstrap:
            if not dry_run:
                dedupe.record(
                    repo,
                    item_key,
                    state_hash,
                    now=now,
                    kind=kind,
                    target=target.session_id,
                    bootstrapped=True,
                )
            decisions.append(
                DispatchDecision(
                    repo=repo,
                    item=item_key,
                    number=number,
                    kind=kind,
                    action="bootstrapped",
                    reason="seeded dedupe state without sending",
                    target_session=target.session_id,
                    target_role=target.role,
                    delivery=delivery,
                    state_hash=state_hash,
                    title=title,
                    url=url,
                    message=message,
                    details=details,
                )
            )
            return

        if dry_run:
            decisions.append(
                DispatchDecision(
                    repo=repo,
                    item=item_key,
                    number=number,
                    kind=kind,
                    action="dry_run",
                    reason="would dispatch via Seam 2 runtime adapter",
                    target_session=target.session_id,
                    target_role=target.role,
                    delivery=delivery,
                    state_hash=state_hash,
                    title=title,
                    url=url,
                    message=message,
                    details=details,
                )
            )
            return

        res = adapter.send(target.session_id, message, delivery=delivery)
        if res.ok:
            dedupe.record(
                repo,
                item_key,
                state_hash,
                now=now,
                kind=kind,
                target=target.session_id,
                bootstrapped=False,
            )
            decisions.append(
                DispatchDecision(
                    repo=repo,
                    item=item_key,
                    number=number,
                    kind=kind,
                    action="dispatch",
                    reason=res.detail or "dispatched",
                    target_session=target.session_id,
                    target_role=target.role,
                    delivery=res.delivery or delivery,
                    state_hash=state_hash,
                    title=title,
                    url=url,
                    message=message,
                    details=details,
                )
            )
        else:
            decisions.append(
                DispatchDecision(
                    repo=repo,
                    item=item_key,
                    number=number,
                    kind=kind,
                    action="error",
                    reason=res.detail or "runtime send failed",
                    target_session=target.session_id,
                    target_role=target.role,
                    delivery=delivery,
                    state_hash=state_hash,
                    title=title,
                    url=url,
                    message=message,
                    details=details,
                )
            )

    # 1. Open issues: approved:spec and kind:bug (sorted deterministically by issue number)
    for issue in sorted(issues, key=lambda x: int(x["number"])):
        num = int(issue["number"])
        title = str(issue.get("title") or "")
        url = str(issue.get("url") or "")
        labels = _label_names(issue.get("labels"))
        low_labels = {lbl.lower() for lbl in labels}

        if APPROVED_SPEC_LABEL in low_labels:
            kind = "approved-spec"
        elif BUG_LABEL in low_labels:
            kind = "unclaimed-bug"
        else:
            continue

        if is_epic_container(issue):
            decisions.append(
                DispatchDecision(
                    repo=repo,
                    item=f"issue#{num}",
                    number=num,
                    kind=kind,
                    action="skip",
                    reason="epic_container",
                    title=title,
                    url=url,
                )
            )
            continue

        if low_labels & SKIP_LABELS:
            blocked = sorted(low_labels & SKIP_LABELS)
            decisions.append(
                DispatchDecision(
                    repo=repo,
                    item=f"issue#{num}",
                    number=num,
                    kind=kind,
                    action="skip",
                    reason=f"excluded_label:{','.join(blocked)}",
                    title=title,
                    url=url,
                )
            )
            continue

        if num in linked_issues:
            decisions.append(
                DispatchDecision(
                    repo=repo,
                    item=f"issue#{num}",
                    number=num,
                    kind=kind,
                    action="skip",
                    reason="open_pr_linked",
                    title=title,
                    url=url,
                )
            )
            continue

        claim_sid = issue_sessions.get(num)
        owner_state = "unclaimed"
        if claim_sid:
            st = get_status(claim_sid)
            owner_state = f"{st.state}:{claim_sid}"
            if st.holds_issue_claim:
                decisions.append(
                    DispatchDecision(
                        repo=repo,
                        item=f"issue#{num}",
                        number=num,
                        kind=kind,
                        action="skip",
                        reason=f"active_session_claim:{st.state}",
                        target_session=claim_sid,
                        target_role="lead",
                        title=title,
                        url=url,
                        details={"claim_session": claim_sid, "session_state": st.state},
                    )
                )
                continue

        _emit_or_suppress(
            item_key=f"issue#{num}",
            number=num,
            kind=kind,
            target=repo_route,
            fingerprint={
                "labels": sorted(low_labels),
                "owner_state": owner_state,
            },
            title=title,
            url=url,
            details={"labels": sorted(labels), "owner_state": owner_state},
        )

    # 2. Open PRs: loop:dequeued or failing checks with idle/stopped/missing owning Session
    for pr in sorted(prs, key=lambda x: int(x["number"])):
        num = int(pr["number"])
        title = str(pr.get("title") or "")
        url = str(pr.get("url") or "")
        labels = _label_names(pr.get("labels"))
        low_labels = {lbl.lower() for lbl in labels}
        dequeued = DEQUEUED_LABEL in low_labels
        failing = pr_failing_checks(pr)
        if not dequeued and not failing:
            continue

        if low_labels & SKIP_LABELS:
            blocked = sorted(low_labels & SKIP_LABELS)
            decisions.append(
                DispatchDecision(
                    repo=repo,
                    item=f"pr#{num}",
                    number=num,
                    kind="stalled-pr",
                    action="skip",
                    reason=f"excluded_label:{','.join(blocked)}",
                    title=title,
                    url=url,
                )
            )
            continue

        head_sha = str(pr.get("head_sha") or "")
        owner_sid = extract_pr_session(pr, issue_sessions, repo)
        owner_state = "none"
        target = repo_route

        if owner_sid:
            st = get_status(owner_sid)
            owner_state = st.state
            if st.state == "running":
                decisions.append(
                    DispatchDecision(
                        repo=repo,
                        item=f"pr#{num}",
                        number=num,
                        kind="stalled-pr",
                        action="skip",
                        reason="owning_session_running",
                        target_session=owner_sid,
                        target_role="lead",
                        title=title,
                        url=url,
                        details={
                            "owner_session": owner_sid,
                            "owner_state": st.state,
                            "dequeued": dequeued,
                            "failing_checks": failing,
                            "head_sha": head_sha,
                        },
                    )
                )
                continue
            if st.state == "unknown":
                decisions.append(
                    DispatchDecision(
                        repo=repo,
                        item=f"pr#{num}",
                        number=num,
                        kind="stalled-pr",
                        action="skip",
                        reason="owning_session_unreadable",
                        target_session=owner_sid,
                        target_role="lead",
                        title=title,
                        url=url,
                        details={
                            "owner_session": owner_sid,
                            "owner_state": st.state,
                            "error": st.error,
                        },
                    )
                )
                continue
            if st.state in ("idle", "stopped"):
                target = RouteTarget(session_id=owner_sid, role="lead")
            # else: archived / missing -> falls back to repo_route (PM or CoS)

        _emit_or_suppress(
            item_key=f"pr#{num}",
            number=num,
            kind="stalled-pr",
            target=target,
            fingerprint={
                "head_sha": head_sha,
                "dequeued": dequeued,
                "failing_checks": failing,
                "owner_state": owner_state,
            },
            title=title,
            url=url,
            details={
                "head_sha": head_sha,
                "dequeued": dequeued,
                "failing_checks": failing,
                "owner_session": owner_sid,
                "owner_state": owner_state,
            },
        )

    return decisions


def sweep(
    repos: list[str],
    *,
    fetch: Callable[[str], dict[str, Any]],
    adapter: RuntimeAdapter,
    managers: list[dict[str, Any]] | None = None,
    cli_routes: dict[str, str] | None = None,
    cos_session: str | None = None,
    state_file: Path | None = None,
    now: float | None = None,
    cooldown_seconds: float = DEFAULT_COOLDOWN_SECONDS,
    delivery: str = DEFAULT_DELIVERY,
    dry_run: bool = False,
    bootstrap: bool = False,
) -> dict[str, Any]:
    """Run one stateless intake sweep across ``repos`` and return a JSON-serializable report."""
    ts = time.time() if now is None else float(now)
    dedupe = DedupeStore.load(state_file)
    all_decisions: list[DispatchDecision] = []
    errors: list[dict[str, str]] = []

    for repo in repos:
        try:
            snap = fetch(repo)
        except Exception as exc:  # noqa: BLE001
            errors.append({"repo": repo, "error": str(exc)})
            continue
        truncated = snap.get("truncated") or []
        if truncated:
            errors.append(
                {
                    "repo": repo,
                    "error": f"truncated GraphQL pages: {', '.join(str(t) for t in truncated)}",
                }
            )
        route = resolve_repo_route(repo, managers or [], cli_routes or {}, cos_session)
        all_decisions.extend(
            evaluate_repo(
                repo,
                snap,
                adapter=adapter,
                repo_route=route,
                dedupe=dedupe,
                now=ts,
                cooldown_seconds=cooldown_seconds,
                delivery=delivery,
                dry_run=dry_run,
                bootstrap=bootstrap,
            )
        )

    if state_file is not None and not dry_run:
        dedupe.prune(now=ts, cooldown_seconds=cooldown_seconds)
        dedupe.save(state_file)

    counts: dict[str, int] = {}
    for d in all_decisions:
        counts[d.action] = counts.get(d.action, 0) + 1

    return {
        "dry_run": dry_run,
        "bootstrap": bootstrap,
        "timestamp": ts,
        "repos": list(repos),
        "summary": counts,
        "decisions": [asdict(d) for d in all_decisions],
        "errors": errors,
    }


# ---- CLI --------------------------------------------------------------------------------------


def _parse_routes(raw_routes: list[str] | None) -> dict[str, str]:
    out: dict[str, str] = {}
    for item in raw_routes or ():
        if "=" not in item:
            raise ValueError(f"invalid --route {item!r}: expected <repo>=<session>")
        repo, sid = item.split("=", 1)
        repo, sid = repo.strip(), sid.strip()
        if not repo or not sid:
            raise ValueError(f"invalid --route {item!r}: expected non-empty <repo>=<session>")
        out[repo] = sid
    return out


def _configured_repos(values: cos_values.Values, cli_repos: list[str] | None) -> list[str]:
    if cli_repos:
        return list(dict.fromkeys(r.strip() for r in cli_repos if r.strip()))
    repos: list[str] = []
    for key in ("queue_duty", "hygiene.repos"):
        val = values.get(key)
        if isinstance(val, list):
            repos.extend(str(r).strip() for r in val if str(r).strip())
    for m in values.get("managers") or ():
        if isinstance(m, dict):
            repos.extend(
                str(r).strip() for r in (m.get("scope") or ()) if "/" in str(r) and str(r).strip()
            )
    return list(dict.fromkeys(repos))


def render_text(report: dict[str, Any]) -> str:
    mode = "dry-run" if report["dry_run"] else ("bootstrap" if report["bootstrap"] else "live")
    lines = [f"Intake sweep ({mode}) across {len(report['repos'])} repo(s):"]
    for d in report["decisions"]:
        target = f" -> {d['target_role']}:{d['target_session']}" if d.get("target_session") else ""
        lines.append(
            f"- [{d['action']}] {d['repo']} {d['item']} ({d['kind']}){target}: {d['reason']}"
        )
    if not report["decisions"]:
        lines.append("- no actionable items")
    for err in report["errors"]:
        lines.append(f"- [error] {err['repo']}: {err['error']}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="Stateless, forge-driven GitHub Intake & Event Dispatcher."
    )
    ap.add_argument("--file", help="path to cos.yml")
    ap.add_argument("--home", help="coordinator home folder holding cos.yml")
    ap.add_argument(
        "--repo",
        action="append",
        dest="repos",
        help="repository owner/name to sweep (repeatable; default: from cos.yml)",
    )
    ap.add_argument(
        "--route",
        action="append",
        dest="routes",
        help="explicit repo=session PM route override (repeatable)",
    )
    ap.add_argument("--cos-session", help="fallback CoS session id (default: cos.yml cos_session)")
    ap.add_argument(
        "--server", help="Omnigent server URL (default: cos.yml server or $RUNNER_SERVER_URL)"
    )
    ap.add_argument("--snapshot-json", help="pre-fetched JSON file mapping repo -> snapshot")
    ap.add_argument(
        "--fetch-cmd", help="command printing one repo snapshot JSON ({repo} substituted)"
    )
    ap.add_argument(
        "--session-status-json",
        help="optional JSON file mapping session_id -> state (running|idle|stopped|archived|missing)",
    )
    ap.add_argument("--state-file", type=Path, help="optional JSON cooldown dedupe state file")
    ap.add_argument(
        "--cooldown-seconds",
        type=float,
        default=DEFAULT_COOLDOWN_SECONDS,
        help=f"seconds to suppress identical (repo, item, state_hash) dispatches (default {int(DEFAULT_COOLDOWN_SECONDS)})",
    )
    ap.add_argument(
        "--delivery",
        choices=DELIVERY_MODES,
        default=DEFAULT_DELIVERY,
        help=f"Seam 2 send delivery mode (default {DEFAULT_DELIVERY})",
    )
    ap.add_argument(
        "--bootstrap",
        action="store_true",
        help="seed dedupe store with current actionable items without sending messages",
    )
    ap.add_argument(
        "--dry-run",
        action="store_true",
        help="compute decisions without sending messages or modifying --state-file",
    )
    ap.add_argument("--json", action="store_true", help="print structured JSON output")
    args = ap.parse_args(argv)

    if args.cooldown_seconds < 0:
        print("error: --cooldown-seconds must be >= 0", file=sys.stderr)
        return 2
    try:
        values = cos_values.load(args.file, home=args.home)
        cli_routes = _parse_routes(args.routes)
    except (cos_values.ValuesError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    repos = _configured_repos(values, args.repos)
    if not repos:
        print(
            "error: no repositories configured (pass --repo or set queue_duty/hygiene.repos)",
            file=sys.stderr,
        )
        return 2

    preloaded: dict[str, Any] | None = None
    if args.snapshot_json:
        try:
            loaded = json.loads(Path(args.snapshot_json).expanduser().read_text())
            if not isinstance(loaded, dict):
                raise TypeError("--snapshot-json must be a JSON object mapping repo -> snapshot")
            preloaded = loaded
        except (OSError, ValueError, TypeError) as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2

    def fetch(repo: str) -> dict[str, Any]:
        if preloaded is not None:
            if repo not in preloaded or not isinstance(preloaded[repo], dict):
                raise KeyError(f"{repo} missing from snapshot JSON")
            return normalize_repo_snapshot(preloaded[repo])
        if args.fetch_cmd:
            return fetch_repo_cmd(repo, args.fetch_cmd)
        return fetch_repo_gh(repo)

    adapter: RuntimeAdapter
    if args.session_status_json:
        try:
            st_map = json.loads(Path(args.session_status_json).expanduser().read_text())
            if not isinstance(st_map, dict):
                raise TypeError("--session-status-json must be a JSON object")
            adapter = StaticRuntimeAdapter({str(k): str(v) for k, v in st_map.items()})
        except (OSError, ValueError, TypeError) as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
    else:
        server = (
            args.server
            or values.get("server")
            or os.environ.get("RUNNER_SERVER_URL")
            or os.environ.get("OMNIGENT_SERVER")
            or ""
        ).strip()
        if server:
            adapter = OmnigentRuntimeAdapter(server)
        else:
            print(
                "error: no runtime server configured (pass --server, set cos.yml server, or pass --session-status-json for offline dry-run/bootstrap)",
                file=sys.stderr,
            )
            return 2

    cos_session = args.cos_session or values.get("cos_session")
    report = sweep(
        repos,
        fetch=fetch,
        adapter=adapter,
        managers=values.get("managers"),
        cli_routes=cli_routes,
        cos_session=cos_session,
        state_file=args.state_file,
        cooldown_seconds=args.cooldown_seconds,
        delivery=args.delivery,
        dry_run=args.dry_run,
        bootstrap=args.bootstrap,
    )
    print(json.dumps(report, indent=2, sort_keys=True) if args.json else render_text(report))
    has_dispatch_errors = any(d["action"] == "error" for d in report["decisions"])
    return 1 if (report["errors"] or has_dispatch_errors) else 0


if __name__ == "__main__":
    sys.exit(main())
