"""Activity-level telemetry classifier, time/cost attributor, item cache, and renderer.

Imported by ``omnigent_telemetry.py --activities``; see ``SKILL.md`` for the taxonomy,
scope filters, caching rules, and flag thresholds. Stdlib only.
"""

from __future__ import annotations

import html
import json
import os
import re
import shlex
import sys
import tempfile
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from statistics import median
from typing import Any, NamedTuple

sys.dont_write_bytecode = True

# --- limits and flag thresholds --------------------------------------------------------------

MAX_ACTIVITY_SESSIONS = 100  # default highest-cost sessions analyzed (0 = all)
IDLE_GAP_SECONDS = 300.0  # inter-turn/user gaps past this count as idle, not active
SIGNIFICANT_IDLE_GAP_SECONDS = 900.0  # >= 15m idle gaps surfaced in the idle-gap breakdown
MAX_STEP_SECONDS = 1800.0  # cap on one single tool/step wall duration
FETCH_WORKERS = 8  # concurrent session-item requests on cache miss
ITEMS_PAGE_LIMIT = 1000
ITEMS_MAX_PAGES = 200
ITEMS_TIMEOUT = 60.0

TIMELINE_CATEGORIES = (
    "coding",
    "exploring",
    "building",
    "testing",
    "verifying",
    "overhead",
    "waiting",
    "unclassified",
)
MAX_CONTEXT_BARS = 24  # max downsampled bars per session in offline HTML context-growth chart
_PASS_RE = re.compile(r"(?:-p|\bpass\s*)(\d+)\b", re.IGNORECASE)
_RETRY_RE = re.compile(r"-r(\d+)\b", re.IGNORECASE)

HIGH_OVERHEAD_SHARE = 0.25  # overhead >= 25% of active time
HIGH_BLOCKING_WAIT_SHARE = 0.20  # blocking wait >= 20% of (active + blocking wait)
TEST_BOTTLENECK_SHARE = 0.25  # testing >= 25% of active time
HIGH_UNCLASSIFIED_SHARE = 0.10  # unclassified calls >= 10% of total tool calls
LOW_CONFIDENCE_CUTOFF = 0.5
TOP_SINKS = 15
TOP_SUBACTIVITIES = 20
TOP_LOW_CONF_SAMPLES = 10

LOOP_ROLES = ("lead", "worker", "verifier", "land")
ROLE_WORDS = ("verifier", "worker", "lead", "land", "pm")

BOILERPLATE_CMDS = frozenset(
    {
        "cd",
        "export",
        "set",
        "unset",
        "echo",
        "printf",
        "true",
        "false",
        "pwd",
        "mkdir",
        "touch",
        "chmod",
        "source",
        ".",
        "local",
        "declare",
        "readonly",
        "shift",
        "trap",
        "ulimit",
        "umask",
        "exit",
        "return",
        "fi",
        "done",
        "esac",
        "then",
        "else",
        "elif",
        "do",
        "in",
        "{",
        "}",
        "for",
        "while",
        "if",
        "case",
        "test",
        "[",
    }
)


# --- scope filtering and role inference ------------------------------------------------------


def infer_role(s: dict[str, Any]) -> str:
    """Infer session role from ``omni.role`` label, sub-agent marker, or title keywords."""
    labels = s.get("labels") or {}
    named = labels.get("omni.role")
    if named:
        return str(named).strip().lower()
    if s.get("sub_agent_name"):
        return f"subagent:{str(s['sub_agent_name']).strip().lower()}"
    title = (s.get("title") or "").lower()
    words = re.findall(r"[a-z]+", title)
    if "verifier" in words:
        return "verifier"
    if (
        any(w in words for w in ("lead", "lane", "coordinator"))
        or re.search(r"\bweekend\s*:", title) is not None
        or "chief of staff" in title
    ):
        return "lead"
    if "pm" in words:
        return "pm"
    if "worker" in words or title.startswith(("build ", "fix ", "spike:", "implement ", "feat:")):
        return "worker"
    if any(tok in title for tok in ("security audit", "pass-", "pass ", "review")) or (
        "verify" in words
    ):
        return "verifier"
    if "land" in words:
        return "land"
    return "interactive"


def is_loop_session(s: dict[str, Any]) -> bool:
    """Whether a session belongs to an engineering workflow (role/PR label or loop role)."""
    labels = s.get("labels") or {}
    if labels.get("omni.role") or labels.get("omni.pr"):
        return True
    return infer_role(s) in LOOP_ROLES


def matches_pr(s: dict[str, Any], pr_num: int) -> bool:
    labels = s.get("labels") or {}
    if str(labels.get("omni.pr") or "").strip().lstrip("#") == str(pr_num):
        return True
    title = s.get("title") or ""
    return bool(re.search(rf"(?:(?:#|\bpr[- ]?){pr_num}\b)", title, re.IGNORECASE))


def filter_sessions(
    sessions: list[dict[str, Any]],
    *,
    loop_only: bool = False,
    role: str | None = None,
    pr_num: int | None = None,
    workspace: str | None = None,
    max_sessions: int = MAX_ACTIVITY_SESSIONS,
) -> tuple[list[dict[str, Any]], int]:
    """Filter sessions by scope flags, sort costliest first, and apply ``max_sessions`` cap.

    Returns ``(selected_sessions, total_matched_before_cap)``.
    """
    matched = []
    role_want = role.strip().lower() if role else None
    ws_want = workspace.strip().lower() if workspace else None
    for s in sessions:
        if loop_only and not is_loop_session(s):
            continue
        if role_want and infer_role(s) != role_want:
            continue
        if pr_num is not None and not matches_pr(s, pr_num):
            continue
        if ws_want and ws_want not in (s.get("workspace") or "").lower():
            continue
        matched.append(s)

    matched.sort(
        key=lambda s: (
            -float((s.get("usage") or {}).get("cost_usd") or 0.0),
            -(s.get("updated_at") or 0),
            s.get("id") or "",
        )
    )
    total_matched = len(matched)
    if max_sessions > 0 and len(matched) > max_sessions:
        return matched[:max_sessions], total_matched
    return matched, total_matched


# --- local read-through item cache and concurrent fetch --------------------------------------


def default_cache_dir() -> Path:
    base = os.environ.get("XDG_CACHE_HOME")
    root = Path(base) if base else (Path.home() / ".cache")
    return root / "omnigent-telemetry" / "items"


def _safe_cache_path(cache_dir: Path, sid: str) -> Path:
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", sid)
    return cache_dir / f"{safe}.json"


def _read_cached_items(cache_dir: Path, sid: str, updated_at: Any) -> list[dict[str, Any]] | None:
    path = _safe_cache_path(cache_dir, sid)
    if not path.is_file():
        return None
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if (
        isinstance(doc, dict)
        and doc.get("updated_at") == updated_at
        and isinstance(doc.get("items"), list)
    ):
        return doc["items"]
    return None


def _write_cached_items(
    cache_dir: Path, sid: str, updated_at: Any, items: list[dict[str, Any]]
) -> None:
    try:
        cache_dir.mkdir(parents=True, exist_ok=True)
        target = _safe_cache_path(cache_dir, sid)
        payload = json.dumps({"updated_at": updated_at, "items": items}, separators=(",", ":"))
        fd, tmp_name = tempfile.mkstemp(prefix=".tmp-", suffix=".json", dir=str(cache_dir))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(payload)
            os.replace(tmp_name, target)
        except OSError:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
    except OSError:
        pass


def _fetch_one_session_items(
    client: Any, sid: str, *, max_pages: int = ITEMS_MAX_PAGES
) -> tuple[list[dict[str, Any]], bool]:
    """Fetch a session's items via ``GET /v1/sessions/{id}/items`` until exhausted.

    Returns ``(items, complete)``. ``complete`` is ``False`` if pagination hits
    *max_pages* or stops advancing while ``has_more`` is still true; callers must
    never cache an incomplete fetch as complete.
    """
    all_items: list[dict[str, Any]] = []
    after: str | None = None
    seen_cursors: set[str] = set()
    for _ in range(max_pages):
        query = f"/v1/sessions/{sid}/items?limit={ITEMS_PAGE_LIMIT}"
        if after:
            query += f"&after={after}"
        doc = client.call("GET", query, timeout=ITEMS_TIMEOUT)
        if isinstance(doc, list):
            all_items.extend(x for x in doc if isinstance(x, dict))
            return all_items, True
        if not isinstance(doc, dict):
            return all_items, False
        page = doc.get("items") or doc.get("data") or []
        if not isinstance(page, list):
            return all_items, False
        all_items.extend(x for x in page if isinstance(x, dict))
        has_more = bool(doc.get("has_more"))
        if not has_more:
            return all_items, True
        next_cursor = doc.get("next_cursor") or doc.get("last_id")
        if not page or not next_cursor or str(next_cursor) in seen_cursors:
            return all_items, False
        seen_cursors.add(str(next_cursor))
        after = str(next_cursor)
    return all_items, False


def fetch_session_items(
    client: Any,
    sessions: list[dict[str, Any]],
    *,
    use_cache: bool = True,
    cache_dir: Path | None = None,
    max_workers: int = FETCH_WORKERS,
    max_pages: int = ITEMS_MAX_PAGES,
    error_types: tuple[type[BaseException], ...] = (OSError, ValueError, RuntimeError),
) -> tuple[dict[str, list[dict[str, Any]]], dict[str, int]]:
    """Load items for each session using a read-through cache keyed by ``(id, updated_at)``."""
    cdir = cache_dir if cache_dir is not None else default_cache_dir()
    items_by_sid: dict[str, list[dict[str, Any]]] = {}
    misses: list[dict[str, Any]] = []
    hits = 0
    errors = 0
    incomplete = 0

    for s in sessions:
        sid = s.get("id")
        if not sid:
            continue
        if use_cache:
            cached = _read_cached_items(cdir, sid, s.get("updated_at"))
            if cached is not None:
                items_by_sid[sid] = cached
                hits += 1
                continue
        misses.append(s)

    def _record(s: dict[str, Any], fetched: list[dict[str, Any]], complete: bool) -> None:
        nonlocal incomplete
        sid = s["id"]
        items_by_sid[sid] = fetched
        if complete:
            if use_cache:
                _write_cached_items(cdir, sid, s.get("updated_at"), fetched)
        else:
            incomplete += 1

    if misses:
        workers = max(1, min(max_workers, len(misses)))
        if workers == 1:
            for s in misses:
                try:
                    fetched, complete = _fetch_one_session_items(
                        client, s["id"], max_pages=max_pages
                    )
                    _record(s, fetched, complete)
                except error_types:
                    errors += 1
        else:
            with ThreadPoolExecutor(max_workers=workers) as pool:
                fut_map = {
                    pool.submit(_fetch_one_session_items, client, s["id"], max_pages=max_pages): s
                    for s in misses
                }
                for fut in as_completed(fut_map):
                    s = fut_map[fut]
                    try:
                        fetched, complete = fut.result()
                        _record(s, fetched, complete)
                    except error_types:
                        errors += 1

    return items_by_sid, {
        "hits": hits,
        "misses": len(misses),
        "errors": errors,
        "incomplete": incomplete,
    }


def fetch_usage_timelines(
    client: Any,
    sessions: list[dict[str, Any]],
    *,
    max_workers: int = FETCH_WORKERS,
    error_types: tuple[type[BaseException], ...] = (OSError, ValueError, RuntimeError),
) -> dict[str, list[dict[str, Any]]]:
    """Fetch ``GET /v1/sessions/{id}/usage-timeline`` for sessions advertising ``has_usage_timeline``."""
    timelines: dict[str, list[dict[str, Any]]] = {}
    targets: list[dict[str, Any]] = []
    for s in sessions:
        sid = s.get("id")
        if not sid:
            continue
        embedded = s.get("usage_timeline")
        if isinstance(embedded, list) and embedded:
            timelines[sid] = [x for x in embedded if isinstance(x, dict)]
        elif s.get("has_usage_timeline"):
            targets.append(s)
    if not targets:
        return timelines

    def _fetch_one(sid: str) -> list[dict[str, Any]]:
        doc = client.call("GET", f"/v1/sessions/{sid}/usage-timeline", timeout=ITEMS_TIMEOUT)
        if isinstance(doc, list):
            return [x for x in doc if isinstance(x, dict)]
        if isinstance(doc, dict):
            rows = doc.get("turns") or doc.get("items") or doc.get("data") or []
            if isinstance(rows, list):
                return [x for x in rows if isinstance(x, dict)]
        return []

    workers = max(1, min(max_workers, len(targets)))
    if workers == 1:
        for s in targets:
            try:
                rows = _fetch_one(s["id"])
                if rows:
                    timelines[s["id"]] = rows
            except error_types:
                pass
    else:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            fut_map = {pool.submit(_fetch_one, s["id"]): s["id"] for s in targets}
            for fut in as_completed(fut_map):
                sid = fut_map[fut]
                try:
                    rows = fut.result()
                    if rows:
                        timelines[sid] = rows
                except error_types:
                    pass
    return timelines


# --- hierarchical deterministic classifier ---------------------------------------------------


def coding_sub_for_path(path: str) -> str:
    p = (path or "").lower()
    if any(
        tok in p
        for tok in (
            "tmp/loop/",
            ".brief",
            "journal.md",
            "scratchpad",
            "/archive/board-",
            "report.md",
            "/tmp/",
        )
    ):
        return "overhead.orchestration"
    if p.endswith(".ipynb"):
        return "coding.notebook"
    if p.endswith((".md", ".mdx", ".rst", ".txt")) or "/docs/" in p or "changelog" in p:
        return "coding.docs"
    return "coding.edit"


def statement_dominance_weight(bucket: str, tag: str) -> float:
    """Dominance weight for packed multi-command calls so heavy work outweighs setup/checks."""
    t = tag.lower()
    if bucket.startswith(("testing.", "building.", "verifying.")):
        return 10.0
    if bucket == "waiting.sync_poll":
        return 8.0
    if bucket.startswith("coding."):
        return 4.0
    if bucket in ("overhead.orchestration", "overhead.forge", "overhead.tracker"):
        return 3.0
    if bucket == "overhead.git":
        if any(k in t for k in ("status", "rev-parse", "fs:cp", "fs:rm", "fs:mv")):
            return 0.5
        return 2.5
    if bucket == "exploring.read":
        if any(k in t for k in ("tail", "head", "wc", "pgrep", "noop", "ls")):
            return 0.5
        return 1.5
    if bucket == "exploring.search":
        return 1.5
    if bucket == "exploring.inspect":
        if "rev-parse" in t:
            return 0.5
        return 1.5
    if bucket == "overhead.env":
        if any(k in t for k in ("fs:cp", "fs:rm", "fs:mv", "fs:ln")):
            return 0.5
        return 2.0
    return 1.0


def split_shell_statements_with_heredocs(cmd: str) -> list[tuple[str, str]]:
    """Split shell text into ``(statement, heredoc_body)`` respecting quotes and continuations."""
    if not cmd:
        return []
    raw_lines = cmd.splitlines()
    logical_lines: list[tuple[str, str]] = []
    heredoc_end: str | None = None
    heredoc_buf: list[str] = []
    cur_line = ""
    acc_line = ""
    in_sq = False
    in_dq = False

    def strip_line_comment(text: str, sq: bool, dq: bool) -> tuple[str, bool, bool]:
        out_chars: list[str] = []
        i = 0
        n = len(text)
        while i < n:
            ch = text[i]
            if ch == "\\" and not sq and i + 1 < n:
                out_chars.append(ch)
                out_chars.append(text[i + 1])
                i += 2
                continue
            if ch == "'" and not dq:
                sq = not sq
                out_chars.append(ch)
                i += 1
                continue
            if ch == '"' and not sq:
                dq = not dq
                out_chars.append(ch)
                i += 1
                continue
            if (
                ch == "#"
                and not sq
                and not dq
                and (i == 0 or text[i - 1].isspace() or text[i - 1] in ";&|()")
            ):
                break
            out_chars.append(ch)
            i += 1
        return "".join(out_chars), sq, dq

    def _has_line_continuation(text: str) -> bool:
        stripped_r = text.rstrip()
        if not stripped_r.endswith("\\"):
            return False
        trailing = len(stripped_r) - len(stripped_r.rstrip("\\"))
        return trailing % 2 == 1

    for line in raw_lines:
        if heredoc_end is not None:
            if line.strip() == heredoc_end:
                logical_lines.append((cur_line, "\n".join(heredoc_buf)))
                heredoc_end = None
                heredoc_buf = []
                cur_line = ""
            else:
                heredoc_buf.append(line)
            continue

        cleaned, in_sq, in_dq = strip_line_comment(line, in_sq, in_dq)
        if acc_line:
            acc_line = acc_line + "\n" + cleaned
        else:
            if not cleaned.strip():
                continue
            acc_line = cleaned

        if in_sq or in_dq or _has_line_continuation(cleaned):
            if not in_sq and not in_dq and _has_line_continuation(acc_line):
                acc_line = acc_line.rstrip()[:-1] + " "
            continue

        m = re.search(r"<<-?\s*['\"]?([A-Za-z_][A-Za-z0-9_]*)['\"]?", acc_line)
        if m:
            heredoc_end = m.group(1)
            cur_line = acc_line
            heredoc_buf = []
            acc_line = ""
        else:
            logical_lines.append((acc_line, ""))
            acc_line = ""

    if acc_line:
        logical_lines.append((acc_line, ""))
    if heredoc_end is not None and cur_line:
        logical_lines.append((cur_line, "\n".join(heredoc_buf)))

    out: list[tuple[str, str]] = []
    for line, hbody in logical_lines:
        buf: list[str] = []
        sq = dq = False
        i = 0
        n = len(line)
        stmts: list[str] = []
        while i < n:
            ch = line[i]
            if ch == "\\" and not sq and i + 1 < n:
                buf.append(ch)
                buf.append(line[i + 1])
                i += 2
                continue
            if ch == "'" and not dq:
                sq = not sq
                buf.append(ch)
                i += 1
                continue
            if ch == '"' and not sq:
                dq = not dq
                buf.append(ch)
                i += 1
                continue
            if not sq and not dq:
                if ch == ";":
                    st = "".join(buf).strip()
                    if st:
                        stmts.append(st)
                    buf = []
                    i += 1
                    continue
                if line[i : i + 2] in ("&&", "||"):
                    st = "".join(buf).strip()
                    if st:
                        stmts.append(st)
                    buf = []
                    i += 2
                    continue
            buf.append(ch)
            i += 1
        tail = "".join(buf).strip()
        if tail:
            stmts.append(tail)
        for j, st in enumerate(stmts):
            out.append((st, hbody if j == len(stmts) - 1 else ""))
    return out


def classify_python_body(body: str) -> tuple[str, str, float]:
    low = body.lower()
    if any(k in low for k in ("pytest", "unittest")) and any(
        k in low for k in ("test_", "unittest", "pytest")
    ):
        return ("testing.unit", "python:test", 0.85)
    if any(
        k in low for k in ("tmp/loop", ".brief", "journal.md", "omnigent_agent", "/v1/sessions")
    ):
        return ("overhead.orchestration", "python:loop-op", 0.8)
    if any(k in low for k in ("gh ", "api.github.com", "pulls/", "issues/")):
        return ("overhead.forge", "python:gh-api", 0.8)
    if any(k in low for k in ("write_text", ".write(", "replace(")) and any(
        k in low for k in ("'w'", '"w"', "write_text", "overwrite")
    ):
        if any(k in low for k in ("test_", "/tests/")):
            return ("coding.edit", "python:edit-test", 0.8)
        return ("coding.edit", "python:edit", 0.8)
    if any(
        k in low for k in ("read_text", "json.load", "glob", "re.search", "re.findall", "open(")
    ):
        return ("exploring.read", "python:inspect", 0.75)
    return ("exploring.read", "python:inline", 0.6)


def classify_task_runner(task: str, prefix: str = "mise:") -> tuple[str, str, float]:
    t = task.lower()
    if "smoke" in t:
        return ("testing.smoke", f"{prefix}{task}", 0.95)
    if any(k in t for k in ("e2e", "accept", "browser")):
        return ("testing.e2e", f"{prefix}{task}", 0.95)
    if any(k in t for k in ("integration", "int-test", "test", "pytest", "spec", "unit")):
        return ("testing.unit", f"{prefix}{task}", 0.95)
    if any(k in t for k in ("lint", "fmt", "format", "ruff", "style", "clippy")):
        return ("building.lint", f"{prefix}{task}", 0.95)
    if any(k in t for k in ("type", "mypy", "pyrefly", "tsc", "pyright")):
        return ("building.typecheck", f"{prefix}{task}", 0.95)
    if any(
        k in t
        for k in ("build", "compile", "bundle", "vendor", "gen", "codegen", "check", "ci", "gate")
    ):
        return ("building.compile", f"{prefix}{task}", 0.9)
    if any(k in t for k in ("install", "sync", "deps", "setup", "bootstrap")):
        return ("building.deps", f"{prefix}{task}", 0.9)
    if "mutat" in t:
        return ("verifying.mutation", f"{prefix}{task}", 0.95)
    return ("unclassified.unknown", f"{prefix}{task}", 0.3)


def _classify_known_script(base: str, rest: list[str]) -> tuple[str, str, float] | None:
    if base == "omnigent_agent.py":
        subcmd = next(
            (
                r
                for r in rest
                if r
                in (
                    "wait",
                    "wait-for",
                    "start",
                    "send",
                    "status",
                    "list",
                    "close",
                    "read",
                    "watch",
                    "approve",
                    "broadcast",
                    "archive",
                    "adopt",
                    "reap",
                    "run",
                )
            ),
            "other",
        )
        if subcmd in ("wait", "wait-for"):
            return ("waiting.sync_poll", f"omnigent_agent:{subcmd}", 0.98)
        return ("overhead.orchestration", f"omnigent_agent:{subcmd}", 0.98)
    if base == "mutate.py":
        return ("verifying.mutation", "mutate.py", 0.98)
    if base == "gatekeeper.py":
        return ("verifying.gate", "gatekeeper.py", 0.98)
    if base == "approvals.py":
        if any(x in rest for x in ("check", "status", "verify", "gate-record", "local-ci")):
            return ("verifying.gate", "approvals:check", 0.95)
        if "affected-tests" in rest:
            return ("testing.unit", "approvals:affected-tests", 0.95)
        return ("overhead.tracker", "approvals:op", 0.95)
    if base in (
        "board.py",
        "labels.py",
        "rulesets.py",
        "omnigent_telemetry.py",
        "loop_metrics.py",
        "verifier_metrics.py",
        "gh_quota.py",
    ):
        return ("overhead.tracker", base, 0.95)
    if base in ("events.py", "start-lead.py", "loop.py", "job.py"):
        return ("overhead.orchestration", base, 0.95)
    if base in ("cloud_verifier.py", "one_shot.py"):
        return ("verifying.evidence", base, 0.98)
    if base in ("browse.py", "acceptance.py"):
        return ("testing.e2e", base, 0.95)
    return None


_SSH_VAL_OPTS = frozenset(
    {
        "-b",
        "-c",
        "-D",
        "-E",
        "-e",
        "-F",
        "-I",
        "-i",
        "-J",
        "-L",
        "-l",
        "-m",
        "-O",
        "-o",
        "-p",
        "-Q",
        "-R",
        "-S",
        "-W",
        "-w",
    }
)


def _first_pipeline_stage(cmd_line: str) -> str:
    """Return the first unquoted pipeline stage (before an unquoted ``|``)."""
    sq = dq = False
    i = 0
    n = len(cmd_line)
    while i < n:
        ch = cmd_line[i]
        if ch == "\\" and not sq and i + 1 < n:
            i += 2
            continue
        if ch == "'" and not dq:
            sq = not sq
        elif ch == '"' and not sq:
            dq = not dq
        elif ch == "|" and not sq and not dq:
            return cmd_line[:i].strip()
        i += 1
    return cmd_line.strip()


class _StmtItem(NamedTuple):
    bucket: str
    tag: str
    conf: float
    is_test_probe: bool = False


def _classify_shell_stmt_items(
    stmt: str, hbody: str, role: str, *, _depth: int = 0
) -> list[_StmtItem]:
    """Unwrap launchers/wrappers and return all weighted statement items (preserving compound splits)."""
    s = stmt.strip()
    if not s or s.startswith("#"):
        return []
    s = re.sub(r"^(?:then|else|do|!|\()\s+", "", s)
    while True:
        m = re.match(
            r"^[A-Za-z_][A-Za-z0-9_]*=(?:\$\([^)]*\)|'[^']*'|\"[^\"]*\"|\S*)\s+(.*)$",
            s,
            re.DOTALL,
        )
        if not m:
            break
        s = m.group(1).strip()
    if re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", s):
        return []
    cmd_line = re.sub(r"<<-?\s*['\"]?[A-Za-z_][A-Za-z0-9_]*['\"]?.*$", "", s).strip()
    first_pipe = _first_pipeline_stage(cmd_line)
    try:
        tokens = shlex.split(first_pipe)
    except ValueError:
        tokens = first_pipe.split()
    if not tokens:
        return []

    wrapper_tag = ""
    idx = 0
    while idx < len(tokens):
        t = Path(tokens[idx]).name
        if t == "env":
            idx += 1
            while idx < len(tokens):
                if tokens[idx] in ("-u", "-C", "-S") and idx + 1 < len(tokens):
                    idx += 2
                elif tokens[idx].startswith("-") or "=" in tokens[idx]:
                    idx += 1
                else:
                    break
            continue
        if t in ("command", "time", "nohup"):
            idx += 1
            while idx < len(tokens) and tokens[idx].startswith("-"):
                if tokens[idx] == "--":
                    idx += 1
                    break
                idx += 1
            continue
        if t == "sudo":
            idx += 1
            while idx < len(tokens):
                if tokens[idx] in (
                    "-u",
                    "-g",
                    "-C",
                    "-h",
                    "-p",
                    "-r",
                    "-t",
                    "-U",
                ) and idx + 1 < len(tokens):
                    idx += 2
                elif tokens[idx].startswith("-") or "=" in tokens[idx]:
                    idx += 1
                else:
                    break
            continue
        if t == "timeout":
            idx += 1
            while idx < len(tokens) and tokens[idx].startswith("-"):
                if tokens[idx] in ("-k", "--kill-after", "-s", "--signal") and idx + 1 < len(
                    tokens
                ):
                    idx += 2
                else:
                    idx += 1
            if idx < len(tokens):
                idx += 1
            continue
        if t == "mise" and idx + 1 < len(tokens):
            sub = tokens[idx + 1]
            if sub in ("run", "r"):
                ti = idx + 2
                while ti < len(tokens) and tokens[ti].startswith("-"):
                    ti += 1
                task = tokens[ti] if ti < len(tokens) else "run"
                return [_StmtItem(*classify_task_runner(task, prefix="mise:"))]
            if sub in ("x", "exec"):
                wrapper_tag = "mise:"
                if "--" in tokens[idx + 2 :]:
                    idx = tokens.index("--", idx + 2) + 1
                else:
                    idx += 2
                    while idx < len(tokens) and tokens[idx].startswith("-"):
                        idx += 1
                continue
            if sub in ("use", "trust", "prune"):
                return [_StmtItem("overhead.env", f"mise:{sub}", 0.95)]
            if sub in ("install", "upgrade", "sync"):
                return [_StmtItem("building.deps", f"mise:{sub}", 0.95)]
            if sub in ("ls", "tasks", "doctor", "env", "which", "current", "version"):
                return [_StmtItem("exploring.inspect", f"mise:{sub}", 0.9)]
        if t == "uv" and idx + 1 < len(tokens):
            sub = tokens[idx + 1]
            if sub == "run":
                wrapper_tag = "uv:"
                idx += 2
                while idx < len(tokens) and tokens[idx].startswith("-"):
                    if tokens[idx] in (
                        "--with",
                        "-p",
                        "--python",
                        "--directory",
                        "--project",
                        "--group",
                        "--extra",
                    ) and idx + 1 < len(tokens):
                        idx += 2
                    else:
                        idx += 1
                continue
            if sub == "venv":
                return [_StmtItem("overhead.env", "uv:venv", 0.95)]
            if sub in ("sync", "pip", "add", "lock", "tool"):
                return [_StmtItem("building.deps", f"uv:{sub}", 0.95)]
        if t in ("npx", "bunx"):
            wrapper_tag = f"{t}:"
            idx += 1
            while idx < len(tokens) and tokens[idx].startswith("-"):
                idx += 1
            continue
        if t == "pnpm" and idx + 1 < len(tokens):
            sub = tokens[idx + 1]
            if sub in ("exec", "dlx"):
                wrapper_tag = "pnpm:"
                idx += 2
                continue
            if sub == "run" and idx + 2 < len(tokens):
                return [_StmtItem(*classify_task_runner(tokens[idx + 2], prefix="pnpm:"))]
            if sub in ("install", "add", "remove", "up", "update"):
                return [_StmtItem("building.deps", f"pnpm:{sub}", 0.95)]
            return [_StmtItem(*classify_task_runner(sub, prefix="pnpm:"))]
        if t == "just" and idx + 1 < len(tokens):
            return [_StmtItem(*classify_task_runner(tokens[idx + 1], prefix="just:"))]
        break

    if idx >= len(tokens):
        return []
    raw_cmd = tokens[idx]
    cmd = Path(raw_cmd).name
    rest = tokens[idx + 1 :]
    full_low = (s + "\n" + hbody).lower()

    if cmd in ("bash", "sh", "zsh"):
        if "-n" in rest:
            return [_StmtItem("building.lint", f"{cmd}:syntax-check", 0.95)]
        shell_c_idx = next((i for i, tok in enumerate(rest) if tok in ("-c", "-lc", "-cl")), None)
        if shell_c_idx is not None and shell_c_idx + 1 < len(rest):
            if _depth < 4:
                sub_items = _collect_shell_stmt_items(
                    rest[shell_c_idx + 1], role, _depth=_depth + 1
                )
                if sub_items:
                    return [
                        _StmtItem(it.bucket, f"{wrapper_tag}{it.tag}", it.conf, it.is_test_probe)
                        for it in sub_items
                    ]
            return [_StmtItem("exploring.read", f"{wrapper_tag}{cmd}:inline", 0.5)]
        if rest:
            target = Path(rest[0]).name.lower()
            if "proof" in target:
                return [_StmtItem("verifying.evidence", f"sh:{target}", 0.95)]
            if "smoke" in target:
                return [_StmtItem("testing.smoke", f"sh:{target}", 0.9)]
            if "gate" in target or "check" in target:
                return [_StmtItem("verifying.gate", f"sh:{target}", 0.9)]
            if "test" in target or "accept" in target:
                return [_StmtItem("testing.unit", f"sh:{target}", 0.9)]
            if "setup" in target or "install" in target or "deploy" in target:
                return [_StmtItem("building.deps", f"sh:{target}", 0.85)]
            if "changelog" in target:
                return [_StmtItem("overhead.forge", f"sh:{target}", 0.85)]
            return [_StmtItem("overhead.orchestration", f"sh:{target}", 0.65)]
        return [_StmtItem("exploring.read", f"{cmd}:inline", 0.5)]

    if cmd == "ssh":
        si = 0
        while si < len(rest):
            tok = rest[si]
            if tok == "--":
                si += 1
                break
            if tok in _SSH_VAL_OPTS and si + 1 < len(rest):
                si += 2
            elif tok.startswith("-"):
                si += 1
            else:
                break
        if si + 1 < len(rest):
            remote = " ".join(rest[si + 1 :])
            if _depth < 4:
                sub_items = _collect_shell_stmt_items(remote, role, _depth=_depth + 1)
                if sub_items:
                    return [
                        _StmtItem(
                            it.bucket, f"{wrapper_tag}ssh:{it.tag}", it.conf, it.is_test_probe
                        )
                        for it in sub_items
                    ]
        return [_StmtItem("exploring.read", f"{wrapper_tag}ssh:remote", 0.65)]

    leaf = _classify_leaf_shell_stmt(raw_cmd, cmd, rest, s, hbody, full_low, wrapper_tag, role)
    if leaf is None:
        return []
    return [_StmtItem(leaf[0], leaf[1], leaf[2], _is_test_poll_probe_leaf(s, leaf[0], leaf[1]))]


def _classify_leaf_shell_stmt(
    raw_cmd: str,
    cmd: str,
    rest: list[str],
    s: str,
    hbody: str,
    full_low: str,
    wrapper_tag: str,
    role: str,
) -> tuple[str, str, float] | None:

    if raw_cmd.startswith("$"):
        if any(x in rest for x in ("wait", "wait-for")):
            return ("waiting.sync_poll", "var:wait-for", 0.85)
        if any(x in rest for x in ("check", "gate-record", "claim", "land", "verify")):
            return ("verifying.gate", "var:approvals", 0.8)
        if any(
            x in rest for x in ("start", "send", "status", "reap", "list", "read", "close", "adopt")
        ):
            return ("overhead.orchestration", "var:agent-cli", 0.8)
        return ("overhead.orchestration", "var:script", 0.6)

    if cmd in BOILERPLATE_CMDS:
        if ">" in s and not re.search(r">\s*/dev/null", s) and not re.search(r"2>&1", s):
            m = re.search(r">{1,2}\s*([^\s;&|]+)", s)
            if m:
                return (coding_sub_for_path(m.group(1)), f"{cmd}:redirect", 0.8)
        return None

    known = _classify_known_script(cmd, rest)
    if known:
        return known
    if cmd in ("omnigent-update", "apm-deploy"):
        return ("building.deps", cmd, 0.9)
    if cmd == "sleep":
        return ("waiting.sync_poll", "sleep", 0.98)

    if cmd in ("python", "python3"):
        for tok in rest:
            base = Path(tok).name
            known_py = _classify_known_script(base, rest)
            if known_py:
                return known_py
            if "/acceptance/" in tok:
                return ("testing.e2e", base, 0.95)
        if "-m" in rest:
            mi = rest.index("-m")
            if mi + 1 < len(rest):
                mod = rest[mi + 1]
                if "pytest" in mod or "unittest" in mod:
                    return ("testing.unit", f"py:{mod}", 0.95)
                if mod in ("ruff", "black", "isort", "flake8"):
                    return ("building.lint", f"py:{mod}", 0.95)
                if mod in ("py_compile", "compileall"):
                    return ("building.compile", f"py:{mod}", 0.95)
                if mod in ("mypy", "pyrefly", "pyright"):
                    return ("building.typecheck", f"py:{mod}", 0.95)
                if mod in ("pip", "venv", "build"):
                    return ("building.deps", f"py:{mod}", 0.9)
        if hbody or "-c" in rest or "-" in rest:
            return classify_python_body(hbody or s)
        if rest and rest[0].endswith(".py"):
            base = Path(rest[0]).name
            if "test" in base.lower():
                return ("testing.unit", f"py:{base}", 0.85)
            return ("exploring.read", f"py:{base}", 0.65)
        return ("exploring.read", "python3", 0.5)

    # Testing
    if cmd in ("pytest", "py.test", "vitest", "jest", "mocha", "xcodebuild", "swift") or (
        cmd == "go" and rest and rest[0] == "test"
    ):
        if cmd == "swift" and rest and rest[0] == "build":
            return ("building.compile", "swift:build", 0.98)
        if cmd == "xcodebuild" and "test" not in full_low:
            return ("building.compile", "xcodebuild:build", 0.95)
        if any(k in full_low for k in ("e2e", "acceptance", "uitest")):
            return ("testing.e2e", f"{wrapper_tag}{cmd}:e2e", 0.95)
        if "smoke" in full_low:
            return ("testing.smoke", f"{wrapper_tag}{cmd}:smoke", 0.95)
        if "integration" in full_low:
            return ("testing.unit", f"{wrapper_tag}{cmd}:int", 0.9)
        return ("testing.unit", f"{wrapper_tag}{cmd}", 0.98)
    if cmd == "cypress":
        return ("testing.e2e", f"{wrapper_tag}{cmd}", 0.95)
    if cmd == "cargo" and rest:
        sub = rest[0]
        if sub == "test":
            return ("testing.unit", "cargo:test", 0.98)
        if sub in ("build", "check", "rustc"):
            return ("building.compile", f"cargo:{sub}", 0.98)
        if sub in ("clippy", "fmt"):
            return ("building.lint", f"cargo:{sub}", 0.98)
        if sub in ("fetch", "update", "add"):
            return ("building.deps", f"cargo:{sub}", 0.95)

    # Building / Typechecking / Linting / Deps
    if cmd in (
        "ruff",
        "eslint",
        "prettier",
        "black",
        "biome",
        "shfmt",
        "shellcheck",
        "pre-commit",
        "yamllint",
        "hadolint",
    ):
        return ("building.lint", f"{wrapper_tag}{cmd}", 0.98)
    if cmd in ("pyrefly", "mypy", "pyright", "tsc", "basedpyright", "ty"):
        return ("building.typecheck", f"{wrapper_tag}{cmd}", 0.98)
    if cmd in ("make", "cmake", "ninja", "bazel", "buf", "podman", "helm", "terraform", "tofu"):
        if cmd == "podman" and any(x in rest for x in ("ps", "logs", "inspect", "images")):
            return ("exploring.read", f"{cmd}:inspect", 0.85)
        return ("building.compile", f"{wrapper_tag}{cmd}", 0.85)
    if cmd in ("pip", "pip3", "npm", "yarn", "bun", "brew", "apt", "apt-get", "apm", "chezmoi"):
        if cmd == "bun" and rest and rest[0] == "test":
            return ("testing.unit", "bun:test", 0.95)
        if cmd == "npm" and len(rest) >= 2 and rest[0] == "run":
            return classify_task_runner(rest[1], prefix="npm:")
        if cmd == "npm" and rest and rest[0] == "test":
            return ("testing.unit", "npm:test", 0.95)
        return ("building.deps", f"{wrapper_tag}{cmd}", 0.85)

    # Git
    if cmd == "git":
        gi = 0
        while gi < len(rest):
            if rest[gi] in ("-C", "-c", "--git-dir", "--work-tree") and gi + 1 < len(rest):
                gi += 2
            elif rest[gi].startswith("-"):
                gi += 1
            else:
                break
        gsub = rest[gi] if gi < len(rest) else ""
        if gsub in (
            "log",
            "diff",
            "show",
            "blame",
            "grep",
            "rev-parse",
            "ls-files",
            "ls-tree",
            "cat-file",
            "describe",
            "shortlog",
            "merge-base",
            "for-each-ref",
            "branch",
            "tag",
            "remote",
        ):
            if gsub == "diff" and role == "verifier":
                return ("verifying.review", "git:diff", 0.9)
            if gsub in ("branch", "tag") and any(
                f in rest[gi + 1 :] for f in ("-d", "-D", "-m", "-f")
            ):
                return ("overhead.git", f"git:{gsub}", 0.95)
            return ("exploring.inspect", f"git:{gsub}", 0.95)
        return ("overhead.git", f"git:{gsub or 'other'}", 0.95)

    if cmd == "gh":
        gsub = rest[0] if rest else ""
        gsub2 = rest[1] if len(rest) > 1 else ""
        if gsub == "pr" and gsub2 in ("diff", "view", "checks", "status") and role == "verifier":
            return ("verifying.review", f"gh:pr-{gsub2}", 0.9)
        return ("overhead.forge", f"gh:{gsub or 'other'}", 0.95)

    if cmd in ("omnigent", "omni", "claude", "codex", "agy"):
        if cmd == "claude" and "validate" in rest:
            return ("building.lint", "claude:validate", 0.95)
        if cmd in ("claude", "codex", "agy") and any(
            x in rest for x in ("--version", "-V", "auth", "status", "mcp")
        ):
            return ("exploring.read", f"{cmd}:check", 0.85)
        return ("overhead.orchestration", f"{cmd}:{rest[0] if rest else 'cli'}", 0.85)

    if cmd in ("sqlite3", "duckdb"):
        return ("exploring.read", f"db:{cmd}", 0.85)

    if cmd in (
        "cat",
        "head",
        "tail",
        "less",
        "more",
        "wc",
        "stat",
        "file",
        "ls",
        "ll",
        "tree",
        "du",
        "df",
        "find",
        "fd",
        "rg",
        "grep",
        "egrep",
        "fgrep",
        "ag",
        "awk",
        "jq",
        "yq",
        "cut",
        "sort",
        "uniq",
        "tr",
        "diff",
        "comm",
        "readlink",
        "realpath",
        "which",
        "whereis",
        "type",
        "hostname",
        "whoami",
        "uname",
        "id",
        "printenv",
        "ps",
        "pgrep",
        "lsof",
        "ss",
        "netstat",
        "free",
        "uptime",
        "date",
        "lsblk",
        "journalctl",
        "systemctl",
        "launchctl",
        "tmux",
        "crontab",
        "system_profiler",
        "sw_vers",
        "mdfind",
        "xargs",
    ):
        if cmd == "pgrep" and any(
            k in full_low for k in ("pytest", "xcodebuild", "cargo", "vitest", "unittest")
        ):
            return ("testing.unit", "pgrep:test-poll", 0.9)
        if cmd in ("rg", "grep", "egrep", "fgrep", "ag", "find", "fd"):
            return ("exploring.search", cmd, 0.95)
        if cmd == "cat" and ">" in s and not re.search(r">\s*/dev/null", s):
            m = re.search(r">{1,2}\s*([^\s;&|]+)", s)
            if m:
                return (coding_sub_for_path(m.group(1)), "cat:write", 0.9)
        if "skill.md" in full_low or "/skills/" in full_low:
            return ("overhead.orchestration", f"{cmd}:skill", 0.9)
        label = (
            cmd
            if cmd in ("cat", "head", "tail", "ls", "jq", "diff", "awk", "pgrep", "wc")
            else f"sys:{cmd}"
        )
        return ("exploring.read", label, 0.88)

    if cmd in ("sed", "perl", "patch", "tee"):
        if cmd == "sed" and not any(f.startswith("-i") for f in rest):
            return ("exploring.read", "sed:view", 0.9)
        return ("coding.edit", cmd, 0.85)
    if cmd in ("cp", "mv", "rm", "ln"):
        return ("overhead.env", f"fs:{cmd}", 0.75)

    if cmd in ("curl", "wget", "http"):
        if "api.github.com" in full_low:
            return ("overhead.forge", "curl:github-api", 0.95)
        if any(k in full_low for k in ("localhost", "127.0.0.1", ":6767", ":8000")):
            return ("testing.smoke", "curl:local", 0.75)
        return ("exploring.inspect", cmd, 0.8)
    if cmd in ("scp", "rsync"):
        return ("overhead.orchestration", cmd, 0.8)

    if "/" in raw_cmd:
        cl = cmd.lower()
        if "proof" in cl:
            return ("verifying.evidence", f"script:{cmd}", 0.9)
        if "smoke" in cl:
            return ("testing.smoke", f"script:{cmd}", 0.85)
        if any(k in full_low for k in ("acceptance", "e2e", "live")):
            return ("testing.e2e", f"script:{cmd}", 0.85)
        if "test" in cl:
            return ("testing.unit", f"script:{cmd}", 0.8)
        if "gate" in cl or "check" in cl:
            return ("verifying.gate", f"script:{cmd}", 0.85)
        if "build" in cl or "compile" in cl:
            return ("building.compile", f"script:{cmd}", 0.8)
        if "hygiene" in cl or "clean" in cl:
            return ("overhead.tracker", f"script:{cmd}", 0.8)

    return ("unclassified.unknown", cmd, 0.2)


def aggregate_weighted_results(
    results: list[tuple[str, str, float]],
) -> tuple[list[tuple[str, float, str]], float, bool]:
    if not results:
        return ([("exploring.read", 1.0, "shell:noop")], 0.5, False)
    bucket_w: Counter[str] = Counter()
    tags: dict[str, str] = {}
    min_conf = 1.0
    for b, tag, conf in results:
        bucket_w[b] += statement_dominance_weight(b, tag)
        tags.setdefault(b, tag)
        min_conf = min(min_conf, conf)
    if len(bucket_w) > 1 and "unclassified.unknown" in bucket_w:
        non_unc = sum(v for k, v in bucket_w.items() if k != "unclassified.unknown")
        if non_unc >= bucket_w["unclassified.unknown"]:
            del bucket_w["unclassified.unknown"]
    total = sum(bucket_w.values())
    out = [
        (b, w / total, tags[b]) for b, w in sorted(bucket_w.items(), key=lambda kv: (-kv[1], kv[0]))
    ]
    packed = len(results) > 1 and len(bucket_w) > 1
    return (out, min_conf, packed)


_POLL_PROBE_TAGS = frozenset(
    {"tail", "cat", "head", "pgrep", "ps", "sys:ps", "grep", "pgrep:test-poll"}
)
_TEST_PROC_MARKERS = (
    "pytest",
    "unittest",
    "vitest",
    "cargo test",
    "xcodebuild",
    "acceptance",
    "jest",
    "mocha",
)
_TEST_LOG_RE = re.compile(
    r"(?:^|[/\s\"'=._-])(?:test[a-z0-9._-]*|tests|pytest|unittest|vitest|acceptance|gate)[a-z0-9._-]*\.(?:log|out|txt)\b"
)


def _is_test_poll_probe_leaf(leaf_stmt: str, bucket: str, tag: str) -> bool:
    """Return True only when a comment-stripped leaf statement probes a test process or test log."""
    if tag not in _POLL_PROBE_TAGS or bucket not in (
        "exploring.read",
        "exploring.search",
        "testing.unit",
    ):
        return False
    if tag == "pgrep:test-poll":
        return True
    low = leaf_stmt.lower()
    if tag in ("pgrep", "ps", "sys:ps", "grep") and any(k in low for k in _TEST_PROC_MARKERS):
        return True
    return bool(_TEST_LOG_RE.search(low))


def _rewrite_detached_test_poll_entries(entries: list[list[_StmtItem]]) -> list[_StmtItem]:
    """Pair each ``sleep`` only with immediately following test-poll probe entries."""
    out: list[_StmtItem] = []
    i = 0
    n = len(entries)
    while i < n:
        items = entries[i]
        is_sleep = (
            len(items) == 1 and items[0].bucket == "waiting.sync_poll" and items[0].tag == "sleep"
        )
        if is_sleep and i + 1 < n and all(it.is_test_probe for it in entries[i + 1]):
            out.append(_StmtItem("testing.unit", "shell:detached-test-wait", 0.92, False))
            j = i + 1
            while j < n and all(it.is_test_probe for it in entries[j]):
                j += 1
            i = j
            continue
        out.extend(items)
        i += 1
    return out


def _collect_shell_stmt_items(cmd_str: str, role: str, *, _depth: int = 0) -> list[_StmtItem]:
    stmts = split_shell_statements_with_heredocs(cmd_str)
    entries: list[list[_StmtItem]] = []
    for st, hbody in stmts:
        items = _classify_shell_stmt_items(st, hbody, role, _depth=_depth)
        if items:
            entries.append(items)
    return _rewrite_detached_test_poll_entries(entries)


def _collect_shell_stmt_results(
    cmd_str: str, role: str, *, _depth: int = 0
) -> list[tuple[str, str, float]]:
    return [
        (it.bucket, it.tag, it.conf)
        for it in _collect_shell_stmt_items(cmd_str, role, _depth=_depth)
    ]


def classify_shell_command(
    cmd_str: str, role: str
) -> tuple[list[tuple[str, float, str]], float, bool]:
    results = _collect_shell_stmt_results(cmd_str, role)
    return aggregate_weighted_results(results)


def extract_repl_source(raw_args: str | None) -> str:
    """Extract script source from a generic REPL tool call, with truncated-JSON fallback."""
    if not raw_args:
        return ""
    try:
        v = json.loads(raw_args)
        if isinstance(v, dict):
            return str(v.get("code") or v.get("script") or v.get("input") or "")
    except ValueError:
        pass
    m = re.search(r'"(?:code|script|input)"\s*:\s*"(.*)$', raw_args, re.DOTALL)
    if m:
        s = m.group(1)
        return s.replace("\\n", "\n").replace("\\t", "\t").replace('\\"', '"').replace("\\\\", "\\")
    return ""


def classify_repl_script(code: str, role: str) -> tuple[list[tuple[str, float, str]], float, bool]:
    """Classify a script-execution REPL call by inspecting embedded shell, file, and MCP calls."""
    if not code:
        return ([("unclassified.unknown", 1.0, "repl:empty")], 0.1, False)
    results: list[tuple[str, str, float]] = []
    code_low = code.lower()

    if ("sleep(" in code_low or "date.now()+" in code_low) and any(
        k in code_low
        for k in ("pytest", "unittest", "xcodebuild", "vitest", "cargo test", "gate", ".log")
    ):
        results.append(("testing.unit", "repl:detached-test-wait", 0.92))
    elif "sleep(" in code_low and not any(k in code_low for k in ("pytest", "build", "mise")):
        results.append(("waiting.sync_poll", "repl:sleep", 0.9))

    for m in re.finditer(r"(?:\$|sh\s*\()\s*`((?:\\.|[^`\\])*)`", code, re.DOTALL):
        shell_snippet = m.group(1).replace("\\n", "\n").replace('\\"', '"')
        shell_snippet = re.sub(r"\$\{[^}]*\}", "ARG", shell_snippet)
        for b, tag, conf in _collect_shell_stmt_results(shell_snippet, role):
            results.append((b, f"repl:${tag}", conf))
    for m in re.finditer(r"sh\s*\(\s*(['\"])((?:\\.|(?!\1).)*)\1", code, re.DOTALL):
        shell_snippet = m.group(2).replace("\\n", "\n").replace('\\"', '"')
        for b, tag, conf in _collect_shell_stmt_results(shell_snippet, role):
            results.append((b, f"repl:sh:{tag}", conf))

    for m in re.finditer(r"String\.raw`((?:\\.|[^`\\])*)`", code, re.DOTALL):
        body = m.group(1).lower()
        if any(k in body for k in ("mise run", "pytest", "claude plugin validate")):
            results.append(("verifying.evidence", "repl:proof-script", 0.9))

    for m in re.finditer(r"(?:spawn|execSync|spawnSync|exec)\s*\(\s*\[([^\]]+)\]", code):
        toks = re.findall(r"['\"]([^'\"]+)['\"]", m.group(1))
        if toks:
            for it in _classify_shell_stmt_items(shlex.join(toks), "", role):
                results.append((it.bucket, f"repl:{it.tag}", it.conf))

    for m in re.finditer(
        r"\b(?:write|edit|writeFileSync|writeFile|Bun\.write)\s*\(\s*([^,\)]+)", code
    ):
        results.append((coding_sub_for_path(m.group(1)), "repl:edit-write", 0.9))
    if re.search(
        r"\b(?:file|readFileSync|readFile|readdirSync|readdir|statSync|Bun\.file)\s*\(", code
    ):
        results.append(("exploring.read", "repl:file-read", 0.85))
    if re.search(r"\b(?:glob|grep)\s*\(", code):
        results.append(("exploring.search", "repl:glob-grep", 0.85))
    if re.search(r"\bfetch\s*\(", code):
        if "api.github.com" in code_low:
            results.append(("overhead.forge", "repl:github-fetch", 0.9))
        else:
            results.append(("exploring.inspect", "repl:fetch", 0.75))
    if re.search(r"sys_session_|sys_ask_user|sys_read_answer|sys_scheduled_task|agent_name", code):
        results.append(("overhead.orchestration", "repl:omnigent-mcp", 0.85))
    if re.search(r"browser_", code):
        results.append(("testing.e2e", "repl:browser", 0.85))

    if not results:
        if any(
            k in code
            for k in ("JSON.parse", "JSON.stringify", ".filter(", ".map(", ".slice(", ".split(")
        ):
            return ([("exploring.read", 1.0, "repl:js-transform")], 0.65, False)
        return ([("unclassified.unknown", 1.0, "repl:js")], 0.25, False)

    return aggregate_weighted_results(results)


def _parse_args(raw: str | None) -> dict[str, Any]:
    if not raw:
        return {}
    try:
        v = json.loads(raw)
        return v if isinstance(v, dict) else {}
    except ValueError:
        return {}


def classify_tool_call(
    name: str, raw_args: str | None, role: str
) -> tuple[list[tuple[str, float, str]], float, str, bool]:
    """Classify one tool call into ``([(bucket, weight, cmd), ...], confidence, source, packed)``."""
    tool = name or ""
    if tool == "repl" or tool.endswith("__repl"):
        code = extract_repl_source(raw_args)
        out, conf, packed = classify_repl_script(code, role)
        return (out, conf, "repl", packed)

    args = _parse_args(raw_args)
    if tool == "call_mcp_tool" and args.get("ToolName"):
        inner_name = str(args["ToolName"])
        inner_args = args.get("Arguments")
        inner_raw = (
            json.dumps(inner_args) if isinstance(inner_args, dict) else str(inner_args or "")
        )
        return classify_tool_call(inner_name, inner_raw, role)

    if tool in ("Bash", "bash", "shell", "run_command", "shell_command"):
        cmd = str(args.get("command") or args.get("CommandLine") or args.get("cmd") or "")
        if not cmd and raw_args:
            m = re.search(r'"(?:command|CommandLine|cmd)"\s*:\s*"(.*)$', raw_args, re.DOTALL)
            if m:
                cmd = m.group(1).replace("\\n", "\n").replace('\\"', '"')
        out, conf, packed = classify_shell_command(cmd, role)
        return (out, conf, "shell", packed)

    if tool in (
        "Edit",
        "Write",
        "MultiEdit",
        "NotebookEdit",
        "edit_file",
        "write_file",
        "replace_file_content",
        "multi_replace_file_content",
        "write_to_file",
        "apply_patch",
        "code_action",
    ):
        path = str(
            args.get("file_path")
            or args.get("notebook_path")
            or args.get("Path")
            or args.get("TargetFile")
            or args.get("path")
            or ""
        )
        sub = coding_sub_for_path(path)
        if tool == "NotebookEdit" and sub != "overhead.orchestration":
            sub = "coding.notebook"
        return ([(sub, 1.0, tool)], 0.98, "direct", False)

    if tool in ("Read", "read_file", "view_file", "view_file_outline", "view_code_item"):
        path = str(
            args.get("file_path")
            or args.get("Path")
            or args.get("AbsolutePath")
            or args.get("path")
            or ""
        )
        if "skill.md" in path.lower():
            return ([("overhead.orchestration", 1.0, f"{tool}:skill")], 0.95, "direct", False)
        return ([("exploring.read", 1.0, tool)], 0.98, "direct", False)

    if tool in (
        "Glob",
        "Grep",
        "grep_search",
        "find_by_name",
        "list_dir",
        "ToolSearch",
        "lookup_skill",
        "get_skill_resources",
    ):
        if tool in ("ToolSearch", "lookup_skill", "get_skill_resources"):
            return ([("overhead.orchestration", 1.0, tool)], 0.95, "direct", False)
        return ([("exploring.search", 1.0, tool)], 0.98, "direct", False)

    if tool in ("WebFetch", "WebSearch", "search_web", "read_url_content"):
        return ([("exploring.inspect", 1.0, tool)], 0.98, "direct", False)

    if "browser_" in tool:
        return ([("testing.e2e", 1.0, tool.split("__")[-1])], 0.98, "direct", False)

    if tool in ("schedule", "Monitor"):
        return ([("waiting.sync_poll", 1.0, tool)], 0.95, "direct", False)
    if tool == "manage_task":
        act = str(args.get("Action") or "status")
        return ([("overhead.orchestration", 1.0, f"manage_task:{act}")], 0.9, "direct", False)

    short = tool.split("__")[-1]
    if any(
        k in tool
        for k in (
            "sys_session_",
            "sys_ask_user",
            "sys_read_answer",
            "sys_resolve_question",
            "sys_scheduled_task",
            "sys_host_",
            "sys_project_",
            "sys_agent_",
            "sys_terminal_",
            "sys_policy",
            "sys_add_policy",
            "sys_call_async",
            "sys_read_inbox",
            "sys_cancel_",
            "sys_reminder_set",
            "sys_list_models",
            "invoke_subagent",
            "define_subagent",
            "manage_subagents",
            "send_message",
            "SendMessage",
            "Agent",
            "swarm",
            "run_workflow",
            "compact_after_turn",
            "update_steps",
            "TodoWrite",
            "Skill",
            "ask_question",
            "Artifact",
            "ui_open_file",
            "system_message",
            "turn_diff",
            "PushNotification",
            "TaskStop",
            "CronCreate",
        )
    ):
        if short in ("compact_after_turn", "update_steps", "TodoWrite", "Skill", "Artifact"):
            return ([("overhead.orchestration", 1.0, short)], 0.95, "direct", False)
        if short == "turn_diff":
            return ([("exploring.inspect", 1.0, short)], 0.9, "direct", False)
        return ([("overhead.orchestration", 1.0, short)], 0.95, "direct", False)

    return ([("unclassified.unknown", 1.0, tool)], 0.1, "direct", False)


# --- time, cost, and distinct token attribution ----------------------------------------------


def _has_exact_pair_timestamps(items: list[dict[str, Any]]) -> bool:
    """Structurally detect whether a session records real tool start->output wall durations."""
    out_ts = {
        it["call_id"]: it["created_at"]
        for it in items
        if it.get("type") == "function_call_output"
        and it.get("call_id")
        and it.get("created_at") is not None
    }
    for it in items:
        if it.get("type") == "function_call":
            cid = it.get("call_id") or it.get("id")
            cts = it.get("created_at")
            ots = out_ts.get(cid)
            if cts is not None and ots is not None and float(ots - cts) > 1.0:
                return True
    return False


def _add_metrics(
    target: dict[str, float],
    active_s: float,
    cost_usd: float,
    uncached_tok: float,
    cache_read_tok: float,
    calls: float = 0.0,
    llm_s: float = 0.0,
    tool_s: float = 0.0,
) -> None:
    target["active_seconds"] += active_s
    target["cost_usd"] += cost_usd
    target["uncached_tokens"] += uncached_tok
    target["cache_read_tokens"] += cache_read_tok
    target["calls"] += calls
    target["llm_seconds"] += llm_s
    target["tool_seconds"] += tool_s


def _empty_metrics() -> dict[str, float]:
    return {
        "active_seconds": 0.0,
        "cost_usd": 0.0,
        "uncached_tokens": 0.0,
        "cache_read_tokens": 0.0,
        "calls": 0.0,
        "llm_seconds": 0.0,
        "tool_seconds": 0.0,
    }


def _extract_item_text(it: dict[str, Any] | None) -> str:
    """Extract concise human-readable text from an item (message, tool call, or event)."""
    if not isinstance(it, dict):
        return ""
    for key in ("text", "message", "summary", "reason"):
        val = it.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    content = it.get("content")
    if isinstance(content, str) and content.strip():
        return content.strip()
    if isinstance(content, list):
        parts: list[str] = []
        for blk in content:
            if isinstance(blk, str) and blk.strip():
                parts.append(blk.strip())
            elif isinstance(blk, dict):
                txt = blk.get("text") or blk.get("content")
                if isinstance(txt, str) and txt.strip():
                    parts.append(txt.strip())
        if parts:
            return " ".join(parts)
    if it.get("type") == "function_call":
        name = str(it.get("name") or "")
        args = str(it.get("arguments") or "")
        return f"tool:{name} {args}".strip()
    if it.get("type") == "function_call_output":
        out = it.get("output")
        if isinstance(out, str) and out.strip():
            return f"tool_output: {out.strip()}"
        return "tool_output"
    return ""


def _short_preview(text: str, limit: int = 80) -> str:
    flat = " ".join((text or "").split())
    if len(flat) <= limit:
        return flat
    return flat[: max(1, limit - 1)].rstrip() + "…"


def _format_item_label(it: dict[str, Any] | None) -> str:
    if not isinstance(it, dict):
        return "-"
    t = str(it.get("type") or "")
    role = str(it.get("role") or "")
    txt = _extract_item_text(it)
    if t == "message":
        prefix = f"{role}: " if role else ""
        return _short_preview(f"{prefix}{txt}" if txt else (role or "message"))
    if t == "function_call":
        name = str(it.get("name") or "tool")
        return _short_preview(f"call {name}: {txt[len(f'tool:{name}') :].strip()}" if txt else name)
    if t == "function_call_output":
        return _short_preview(txt or "tool_output")
    if txt:
        return _short_preview(f"{t}: {txt}" if t else txt)
    return _short_preview(t or "-")


def _extract_structured_wait(
    items_window: list[dict[str, Any] | None],
) -> tuple[str | None, str | None, str | None]:
    """Read structured wait_kind/wait_target/wake_trigger fields when recorded by the server."""
    wait_kind: str | None = None
    wait_target: str | None = None
    wake_trigger: str | None = None
    for it in items_window:
        if not isinstance(it, dict):
            continue
        sources = [it]
        for subkey in ("wait", "metadata", "wait_state", "idle_reason"):
            sub = it.get(subkey)
            if isinstance(sub, dict):
                sources.append(sub)
        for src in sources:
            if wait_kind is None:
                wk = src.get("wait_kind") or src.get("idle_kind")
                if isinstance(wk, str) and wk.strip():
                    wait_kind = wk.strip().lower()
            if wait_target is None:
                wt = src.get("wait_target") or src.get("target_id") or src.get("wait_target_id")
                if isinstance(wt, str) and wt.strip():
                    wait_target = wt.strip()
            if wake_trigger is None:
                wg = src.get("wake_trigger")
                if isinstance(wg, str) and wg.strip():
                    wake_trigger = wg.strip()
    return wait_kind, wait_target, wake_trigger


def _infer_wait_kind(
    preceding_text: str,
    wake_text: str,
    *,
    gap_kind: str = "between_turns",
    wake_is_user: bool | None = None,
) -> str:
    """Deterministically infer an idle gap's cause when structured ``wait_kind`` is absent."""
    pre = (preceding_text or "").lower()
    wake = (wake_text or "").lower()
    both = f"{pre}\n{wake}"
    if any(
        tok in both
        for tok in ("usage limit", "rate limit", "rate_limit", "hit your", "quota", "resets ")
    ):
        return "quota_wall"
    if any(
        tok in both
        for tok in (
            "runner_relaunched",
            "no live runner",
            "host_offline",
            "session was restarted",
            "runner went away",
            "revived",
        )
    ):
        return "runner_offline"
    if any(
        tok in both
        for tok in (
            ".lock",
            "flock",
            "gate slot",
            "host slot",
            "host build",
            "mac build",
            "build lock",
            "lock contention",
            "waiting on lock",
        )
    ):
        return "host_lock"
    if any(
        tok in both
        for tok in (
            "mergify",
            "merge queue",
            "loop:queued",
            "waiting on ci",
            "ci checks",
            "actions/runs",
            "queue check",
            "waits: ci",
        )
    ):
        return "ci_queue"
    if any(
        tok in both
        for tok in (
            "sub-agent",
            "[system: session",
            "omnigent_agent.py wait",
            "omnigent_agent:wait",
            "waiting on verifier",
            "waiting on worker",
            "waiting on lead",
            "waits: session",
            "verifier pass",
        )
    ):
        return "child_session"
    if any(
        tok in wake
        for tok in (
            "resume line",
            "no progress",
            "your turn ended with no ending",
            "unwatched",
            "nudge",
        )
    ):
        return "silent_stall"
    is_user_wake = wake_is_user if wake_is_user is not None else (gap_kind == "between_turns")
    if (
        any(
            tok in wake
            for tok in (
                "[answer to ",
                "[relayed by ",
                "[message from session",
                "supervisor:",
            )
        )
        or any(tok in pre for tok in ("user needed", "done:", "parked:", "sys_ask_user"))
        or (is_user_wake and bool(wake.strip()))
    ):
        return "user_or_pm"
    return "unknown"


def _make_usage_snapshot(
    inp: float,
    out: float,
    cache: float,
    cost_val: float,
    ctx: float,
    *,
    has_cost: bool,
    has_uncached: bool,
    has_cache: bool,
) -> dict[str, Any]:
    return {
        "input_tokens": inp,
        "output_tokens": out,
        "uncached_tokens": inp + out,
        "cache_read_tokens": cache,
        "cost_usd": cost_val,
        "context_tokens": ctx,
        "has_cost": has_cost,
        "has_uncached": has_uncached,
        "has_cache": has_cache,
    }


def _extract_usage_dict(obj: Any) -> dict[str, Any] | None:
    """Normalize a per-turn usage snapshot dict if it contains at least one token/cost metric."""
    if not isinstance(obj, dict):
        return None
    has_any = any(
        obj.get(k) is not None
        for k in (
            "input_tokens",
            "output_tokens",
            "cache_read_input_tokens",
            "cache_read_tokens",
            "cost_usd",
            "context_tokens",
        )
    )
    if not has_any:
        return None
    has_uncached = obj.get("input_tokens") is not None or obj.get("output_tokens") is not None
    inp = float(obj.get("input_tokens") or 0.0)
    out = float(obj.get("output_tokens") or 0.0)
    cache_raw = obj.get("cache_read_input_tokens")
    if cache_raw is None:
        cache_raw = obj.get("cache_read_tokens")
    has_cache = cache_raw is not None
    cache = float(cache_raw or 0.0)
    has_cost = obj.get("cost_usd") is not None
    cost_val = float(obj.get("cost_usd") or 0.0)
    ctx_raw = obj.get("context_tokens")
    ctx = float(ctx_raw) if ctx_raw is not None else (inp + cache)
    return _make_usage_snapshot(
        inp,
        out,
        cache,
        cost_val,
        ctx,
        has_cost=has_cost,
        has_uncached=has_uncached,
        has_cache=has_cache,
    )


def _extract_turn_usage_from_items(t_items: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Aggregate per-turn usage snapshots embedded on items within one turn."""
    found = False
    has_cost = has_uncached = has_cache = False
    inp = out = cache = cost_val = ctx = 0.0
    for it in t_items:
        u = _extract_usage_dict(it.get("usage"))
        if u is None and it.get("type") in ("usage", "turn_usage", "turn_complete"):
            u = _extract_usage_dict(it)
        if u is None:
            continue
        found = True
        has_cost = has_cost or bool(u["has_cost"])
        has_uncached = has_uncached or bool(u["has_uncached"])
        has_cache = has_cache or bool(u["has_cache"])
        inp += u["input_tokens"]
        out += u["output_tokens"]
        cache += u["cache_read_tokens"]
        cost_val += u["cost_usd"]
        ctx = max(ctx, u["context_tokens"])
    if not found:
        return None
    return _make_usage_snapshot(
        inp,
        out,
        cache,
        cost_val,
        ctx,
        has_cost=has_cost,
        has_uncached=has_uncached,
        has_cache=has_cache,
    )


def _allocate_turn_metric(
    active_turns: list[dict[str, Any]],
    sess_total: float,
    *,
    snap_key: str,
    has_key: str,
    use_token_weights: bool = False,
) -> list[float]:
    """Allocate a session metric across active turns, honoring snapshots and conserving total."""
    known_flags = [
        tr["usage_snapshot"] is not None and bool(tr["usage_snapshot"].get(has_key))
        for tr in active_turns
    ]
    if not any(known_flags):
        if use_token_weights:
            tok_weights = [
                float(
                    tr["usage_snapshot"]["uncached_tokens"]
                    + tr["usage_snapshot"]["cache_read_tokens"]
                )
                if tr["usage_snapshot"] is not None
                else 0.0
                for tr in active_turns
            ]
            w_tok = sum(tok_weights)
            if w_tok > 0:
                return [sess_total * (wt / w_tok) for wt in tok_weights]
        sum_active = sum(tr["active_s"] for tr in active_turns)
        if sum_active > 0:
            weights = [tr["active_s"] for tr in active_turns]
        else:
            weights = [
                float(sum(tr["cmd_calls"].values()) or len(tr["buckets_s"])) for tr in active_turns
            ]
        w_sum = sum(weights)
        return [sess_total * (wt / w_sum) if w_sum > 0 else 0.0 for wt in weights]

    used = sum(
        float(tr["usage_snapshot"][snap_key])
        for tr, is_known in zip(active_turns, known_flags)
        if is_known
    )
    rem = max(0.0, sess_total - used)
    missing_idx = [i for i, is_known in enumerate(known_flags) if not is_known]
    if not missing_idx:
        if rem > 0.0 and used > 0.0:
            return [
                float(tr["usage_snapshot"][snap_key]) * (1.0 + rem / used) for tr in active_turns
            ]
        return [float(tr["usage_snapshot"][snap_key]) for tr in active_turns]

    m_weights: dict[int, float] = {}
    if use_token_weights:
        cand = {
            i: float(
                active_turns[i]["usage_snapshot"]["uncached_tokens"]
                + active_turns[i]["usage_snapshot"]["cache_read_tokens"]
            )
            if active_turns[i]["usage_snapshot"] is not None
            else 0.0
            for i in missing_idx
        }
        if sum(cand.values()) > 0.0:
            m_weights = cand
    if not m_weights:
        m_active = sum(active_turns[i]["active_s"] for i in missing_idx)
        if m_active > 0:
            m_weights = {i: active_turns[i]["active_s"] for i in missing_idx}
        else:
            m_weights = {
                i: float(
                    sum(active_turns[i]["cmd_calls"].values()) or len(active_turns[i]["buckets_s"])
                )
                for i in missing_idx
            }
    m_wsum = sum(m_weights.values())
    out: list[float] = []
    for i, (tr, is_known) in enumerate(zip(active_turns, known_flags)):
        if is_known:
            out.append(float(tr["usage_snapshot"][snap_key]))
        elif m_wsum > 0:
            out.append(rem * (m_weights[i] / m_wsum))
        else:
            out.append(0.0)
    return out


def _align_usage_timeline(
    turn_records: list[dict[str, Any]],
    timeline_rows: list[dict[str, Any]] | None,
) -> None:
    """Attach optional ``GET /v1/sessions/{id}/usage-timeline`` snapshots to turns lacking item usage."""
    if not timeline_rows or not turn_records:
        return
    by_turn: dict[int, dict[str, float]] = {}
    positional: list[dict[str, float]] = []
    for row in timeline_rows:
        snap = _extract_usage_dict(row.get("usage") if isinstance(row.get("usage"), dict) else row)
        if snap is None:
            continue
        idx_raw = row.get("turn_index")
        if idx_raw is None:
            idx_raw = row.get("turn")
        if isinstance(idx_raw, int) and idx_raw >= 1:
            by_turn[idx_raw] = snap
        else:
            positional.append(snap)
    for pos, tr in enumerate(turn_records, start=1):
        if tr["usage_snapshot"] is not None:
            continue
        if pos in by_turn:
            tr["usage_snapshot"] = by_turn[pos]
        elif pos - 1 < len(positional):
            tr["usage_snapshot"] = positional[pos - 1]


def _choose_bucket_seconds(span_seconds: float) -> int:
    """Pick a readable UTC-aligned timeline bucket width for the observed span."""
    if span_seconds <= 2 * 3600:
        return 900  # 15m
    if span_seconds <= 6 * 3600:
        return 1800  # 30m
    if span_seconds <= 18 * 3600:
        return 3600  # 1h
    if span_seconds <= 48 * 3600:
        return 7200  # 2h
    if span_seconds <= 96 * 3600:
        return 14400  # 4h
    if span_seconds <= 7 * 86400:
        return 21600  # 6h
    return 86400  # 24h


def _format_bucket_label(start_ts: float, end_ts: float, bucket_s: int) -> str:
    st = datetime.fromtimestamp(start_ts, tz=timezone.utc)
    en = datetime.fromtimestamp(end_ts, tz=timezone.utc)
    if bucket_s >= 86400:
        return st.strftime("%Y-%m-%d")
    if st.date() == en.date():
        return f"{st.strftime('%m-%d %H:%M')}-{en.strftime('%H:%M')}"
    return f"{st.strftime('%m-%d %H:%M')}..{en.strftime('%m-%d %H:%M')}"


def _fmt_utc_ts(ts: float | None) -> str:
    if ts is None:
        return "-"
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%m-%d %H:%M")


def _build_timeline(
    events: list[tuple[float, str, float, float, float, float]],
    *,
    bucket_seconds: int | None = None,
) -> dict[str, Any]:
    """Bucket timestamped ``(ts, category, active_s, wait_s, calls, cost_usd)`` chronologically."""
    if not events:
        return {"bucket_seconds": int(bucket_seconds or 3600), "buckets": []}
    ts_vals = [ev[0] for ev in events]
    span = max(ts_vals) - min(ts_vals)
    bs = (
        int(bucket_seconds)
        if bucket_seconds and bucket_seconds > 0
        else _choose_bucket_seconds(span)
    )
    grouped: dict[int, dict[str, Any]] = {}
    for ts, cat, active_s, wait_s, calls, cost_usd in events:
        b_start = int(ts // bs) * bs
        slot = grouped.setdefault(
            b_start,
            {
                "active_seconds": 0.0,
                "blocking_wait_seconds": 0.0,
                "calls": 0.0,
                "cost_usd": 0.0,
                "cat_s": Counter(),
                "cat_calls": Counter(),
            },
        )
        slot["active_seconds"] += active_s
        slot["blocking_wait_seconds"] += wait_s
        slot["calls"] += calls
        slot["cost_usd"] += cost_usd
        slot["cat_s"][cat] += wait_s if cat == "waiting" else active_s
        slot["cat_calls"][cat] += calls

    buckets_out: list[dict[str, Any]] = []
    for b_start in sorted(grouped):
        slot = grouped[b_start]
        b_end = b_start + bs
        engaged = slot["active_seconds"] + slot["blocking_wait_seconds"]
        tot_calls = slot["calls"]
        cats_out: dict[str, dict[str, float]] = {}
        for cat in TIMELINE_CATEGORIES:
            sec = float(slot["cat_s"].get(cat, 0.0))
            c_calls = float(slot["cat_calls"].get(cat, 0.0))
            if engaged > 0:
                share = sec / engaged
            elif tot_calls > 0:
                share = c_calls / tot_calls
            else:
                share = 0.0
            cats_out[cat] = {
                "seconds": round(sec, 1),
                "share": round(share, 4),
                "calls": round(c_calls, 1),
            }
        dominant = max(
            TIMELINE_CATEGORIES,
            key=lambda c: (cats_out[c]["seconds"], cats_out[c]["calls"], c),
        )
        buckets_out.append(
            {
                "start_ts": float(b_start),
                "end_ts": float(b_end),
                "label": _format_bucket_label(float(b_start), float(b_end), bs),
                "active_seconds": round(slot["active_seconds"], 1),
                "blocking_wait_seconds": round(slot["blocking_wait_seconds"], 1),
                "calls": round(slot["calls"], 1),
                "cost_usd": round(slot["cost_usd"], 4),
                "dominant_category": dominant,
                "categories": cats_out,
            }
        )
    return {"bucket_seconds": bs, "buckets": buckets_out}


def _downsample_points(
    points: list[dict[str, Any]], max_bars: int = MAX_CONTEXT_BARS
) -> list[dict[str, Any]]:
    """Downsample a long turn curve to at most ``max_bars`` representative points while keeping first, peak, and last."""
    if len(points) <= max_bars:
        return points
    peak_idx = max(range(len(points)), key=lambda i: points[i]["context_tokens"])
    step = (len(points) - 1) / float(max_bars - 1)
    idxs = {round(i * step) for i in range(max_bars)}
    idxs.add(0)
    idxs.add(len(points) - 1)
    idxs.add(peak_idx)
    ordered = sorted(idxs)
    while len(ordered) > max_bars:
        # Drop an interior non-peak index closest to its neighbors
        cand = next(
            (i for i in ordered[1:-1] if i != peak_idx),
            ordered[1],
        )
        ordered.remove(cand)
    return [points[i] for i in ordered]


def analyze_activities(
    sessions: list[dict[str, Any]],
    items_by_sid: dict[str, list[dict[str, Any]]],
    *,
    total_matched: int | None = None,
    cache_stats: dict[str, int] | None = None,
    scope_desc: str = "all sessions",
    bucket_seconds: int | None = None,
    usage_timeline_by_sid: dict[str, list[dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    """Build hierarchical activity telemetry over selected sessions and their items."""
    sub_metrics: dict[str, dict[str, float]] = defaultdict(_empty_metrics)
    role_totals: dict[str, dict[str, Any]] = {}
    role_subs: dict[str, dict[str, dict[str, float]]] = defaultdict(
        lambda: defaultdict(_empty_metrics)
    )
    cmd_metrics: dict[tuple[str, str], dict[str, float]] = defaultdict(_empty_metrics)

    total_active_s = 0.0
    total_blocking_wait_s = 0.0
    total_idle_s = 0.0
    total_calendar_s = 0.0
    total_llm_s = 0.0
    total_tool_s = 0.0
    total_cost = 0.0
    total_uncached = 0
    total_cache_read = 0

    analyzed = 0
    exact_pair_sessions = 0
    per_turn_usage_sessions = 0
    total_calls = 0
    packed_calls = 0
    low_conf_calls = 0
    unclassified_calls = 0.0
    unknown_cmds: Counter[str] = Counter()
    low_conf_samples: Counter[str] = Counter()

    timeline_events: list[tuple[float, str, float, float, float, float]] = []
    session_rows: list[dict[str, Any]] = []
    idle_gaps: list[dict[str, Any]] = []
    turn_usage_sessions: list[dict[str, Any]] = []
    ttfc_values: list[float] = []
    min_created_at: float | None = None
    min_first_code_at: float | None = None

    for s in sessions:
        sid = s.get("id")
        if not sid or sid not in items_by_sid:
            continue
        items = items_by_sid[sid]
        if not items:
            continue
        analyzed += 1
        role = infer_role(s)
        title = str(s.get("title") or "")
        u = s.get("usage") or {}
        sess_cost = float(u.get("cost_usd") or 0.0)
        sess_uncached = int((u.get("input_tokens") or 0) + (u.get("output_tokens") or 0))
        sess_cache_read = int(u.get("cache_read_input_tokens") or 0)
        created_raw = s.get("created_at")
        updated_raw = s.get("updated_at")
        created_at = float(created_raw) if created_raw is not None else None
        updated_at = float(updated_raw) if updated_raw is not None else None
        cal_span = (
            max(0.0, updated_at - created_at)
            if created_at is not None and updated_at is not None
            else 0.0
        )
        if created_at is not None:
            min_created_at = (
                created_at if min_created_at is None else min(min_created_at, created_at)
            )

        total_calendar_s += cal_span

        rt = role_totals.setdefault(
            role,
            {
                "role": role,
                "sessions": 0,
                "active_seconds": 0.0,
                "blocking_wait_seconds": 0.0,
                "cost_usd": 0.0,
                "uncached_tokens": 0.0,
                "cache_read_tokens": 0.0,
            },
        )
        rt["sessions"] += 1

        has_exact_pairs = _has_exact_pair_timestamps(items)
        if has_exact_pairs:
            exact_pair_sessions += 1

        # Partition items into turns on user messages and measure inter-turn idle gaps
        turns: list[list[dict[str, Any]]] = []
        cur: list[dict[str, Any]] = []
        for it in items:
            if it.get("type") == "message" and it.get("role") == "user":
                if cur:
                    turns.append(cur)
                cur = [it]
            else:
                cur.append(it)
        if cur:
            turns.append(cur)

        prev_turn_end: float | None = None
        prev_turn_tail_items: list[dict[str, Any]] = []
        turn_records: list[dict[str, Any]] = []
        sess_active_s = 0.0
        sess_wait_s = 0.0
        sess_idle_s = 0.0
        first_code_at: float | None = None
        error_item_count = sum(1 for it in items if it.get("type") == "error")

        def _maybe_record_gap(
            gap_s: float,
            start_ts: float,
            end_ts: float,
            kind: str,
            pre_item: dict[str, Any] | None,
            wake_item: dict[str, Any] | None,
            *,
            extra_items: list[dict[str, Any]] | None = None,
            _sid: str = sid,
            _title: str = title,
            _role: str = role,
        ) -> None:
            if gap_s < SIGNIFICANT_IDLE_GAP_SECONDS:
                return
            struct_kind, struct_target, struct_wake = _extract_structured_wait(
                [pre_item, *(extra_items or []), wake_item]
            )
            pre_text = _extract_item_text(pre_item)
            wake_text = _extract_item_text(wake_item)
            if struct_kind:
                wk = struct_kind
                wk_src = "structured"
            else:
                wake_is_user = bool(
                    isinstance(wake_item, dict)
                    and wake_item.get("type") == "message"
                    and wake_item.get("role") == "user"
                )
                wk = _infer_wait_kind(
                    pre_text,
                    wake_text,
                    gap_kind=kind,
                    wake_is_user=wake_is_user,
                )
                wk_src = "inferred"
            gap_entry: dict[str, Any] = {
                "session_id": _sid,
                "session_title": _title,
                "role": _role,
                "start_ts": round(start_ts, 1),
                "end_ts": round(end_ts, 1),
                "duration_seconds": round(gap_s, 1),
                "kind": kind,
                "wait_kind": wk,
                "wait_kind_source": wk_src,
                "preceding_state": _format_item_label(pre_item),
                "wake_trigger": _short_preview(struct_wake)
                if struct_wake
                else _format_item_label(wake_item),
            }
            if struct_target:
                gap_entry["wait_target"] = struct_target
            idle_gaps.append(gap_entry)

        for t_items in turns:
            timestamps = [
                float(it["created_at"]) for it in t_items if it.get("created_at") is not None
            ]
            if not timestamps:
                continue
            turn_start = timestamps[0]
            first_item_in_turn = next(
                (it for it in t_items if it.get("created_at") is not None), t_items[0]
            )
            if prev_turn_end is not None:
                gap = max(0.0, turn_start - prev_turn_end)
                if gap > IDLE_GAP_SECONDS:
                    total_idle_s += gap
                    sess_idle_s += gap
                    _maybe_record_gap(
                        gap,
                        prev_turn_end,
                        turn_start,
                        "between_turns",
                        prev_turn_tail_items[-1] if prev_turn_tail_items else None,
                        first_item_in_turn,
                        extra_items=prev_turn_tail_items[:-1],
                    )
            prev_turn_end = max(timestamps)
            meaningful = [
                it
                for it in t_items
                if it.get("type")
                in ("message", "function_call", "error", "wait_state", "resource_event")
            ]
            tail_items_for_next = meaningful[-3:] if meaningful else t_items[-1:]

            out_by_id = {
                it["call_id"]: it
                for it in t_items
                if it.get("type") == "function_call_output" and it.get("call_id")
            }
            turn_bucket_s: Counter[str] = Counter()
            turn_llm_s: Counter[str] = Counter()
            turn_tool_s: Counter[str] = Counter()
            turn_cmd_s: Counter[tuple[str, str]] = Counter()
            turn_cmd_llm: Counter[tuple[str, str]] = Counter()
            turn_cmd_tool: Counter[tuple[str, str]] = Counter()
            turn_cmd_calls: Counter[tuple[str, str]] = Counter()
            # (ts, top_category, active_s, wait_s, calls)
            turn_events: list[tuple[float, str, float, float, float]] = []
            prev_ts = turn_start
            prev_item: dict[str, Any] | None = first_item_in_turn
            seen_calls: set[str] = set()

            for it in t_items:
                t = it.get("type")
                ts_raw = it.get("created_at")
                if ts_raw is None:
                    continue
                ts = float(ts_raw)

                if t == "function_call":
                    cid = str(it.get("call_id") or it.get("id") or "")
                    if cid and cid in seen_calls:
                        continue
                    if cid:
                        seen_calls.add(cid)
                    total_calls += 1
                    buckets, conf, _src, is_packed = classify_tool_call(
                        it.get("name") or "", it.get("arguments"), role
                    )
                    if is_packed:
                        packed_calls += 1
                    if conf < LOW_CONFIDENCE_CUTOFF:
                        low_conf_calls += 1
                        low_conf_samples[f"{buckets[0][0]}:{buckets[0][2]}"] += 1
                    if any(b == "coding.edit" and w > 0 for b, w, _ in buckets) and (
                        first_code_at is None or ts < first_code_at
                    ):
                        first_code_at = ts

                    out_item = out_by_id.get(cid)
                    out_ts = (
                        float(out_item["created_at"])
                        if out_item and out_item.get("created_at") is not None
                        else ts
                    )
                    has_wait = any(b == "waiting.sync_poll" for b, _, _ in buckets)

                    if has_exact_pairs:
                        raw_llm_gap = max(0.0, ts - prev_ts)
                        if raw_llm_gap > IDLE_GAP_SECONDS:
                            total_idle_s += raw_llm_gap
                            sess_idle_s += raw_llm_gap
                            _maybe_record_gap(raw_llm_gap, prev_ts, ts, "intra_turn", prev_item, it)
                            llm_dt = 0.0
                        else:
                            llm_dt = min(MAX_STEP_SECONDS, raw_llm_gap)
                        tool_dt = min(MAX_STEP_SECONDS, max(0.0, out_ts - ts))
                        step_dt = llm_dt + tool_dt
                        prev_ts = max(prev_ts, out_ts)
                    else:
                        end_ts = max(ts, out_ts)
                        raw_step = max(0.0, end_ts - prev_ts)
                        if raw_step > IDLE_GAP_SECONDS and not has_wait:
                            total_idle_s += raw_step
                            sess_idle_s += raw_step
                            _maybe_record_gap(
                                raw_step, prev_ts, end_ts, "intra_turn", prev_item, it
                            )
                            step_dt = 0.0
                        else:
                            step_dt = min(MAX_STEP_SECONDS, raw_step)
                        llm_dt = tool_dt = 0.0
                        prev_ts = max(prev_ts, end_ts)
                    prev_item = it

                    for b, w, tag in buckets:
                        if b.startswith("unclassified."):
                            unclassified_calls += w
                            unknown_cmds[tag] += 1
                        if b == "waiting.sync_poll":
                            if has_exact_pairs:
                                wait_s = tool_dt * w
                                total_blocking_wait_s += wait_s
                                sess_wait_s += wait_s
                                rt["blocking_wait_seconds"] += wait_s
                                turn_events.append((ts, "waiting", 0.0, wait_s, w))
                                pre_llm = llm_dt * w
                                if pre_llm > 0:
                                    turn_bucket_s["overhead.orchestration"] += pre_llm
                                    turn_llm_s["overhead.orchestration"] += pre_llm
                                    turn_events.append((ts, "overhead", pre_llm, 0.0, 0.0))
                            else:
                                wait_s = step_dt * w
                                total_blocking_wait_s += wait_s
                                sess_wait_s += wait_s
                                rt["blocking_wait_seconds"] += wait_s
                                turn_events.append((ts, "waiting", 0.0, wait_s, w))
                        else:
                            sub_metrics[b]["calls"] += w
                            part_s = step_dt * w
                            turn_bucket_s[b] += part_s
                            turn_cmd_s[(tag, b)] += part_s
                            turn_cmd_calls[(tag, b)] += w
                            turn_events.append((ts, b.split(".")[0], part_s, 0.0, w))
                            if has_exact_pairs:
                                turn_llm_s[b] += llm_dt * w
                                turn_tool_s[b] += tool_dt * w
                                turn_cmd_llm[(tag, b)] += llm_dt * w
                                turn_cmd_tool[(tag, b)] += tool_dt * w

                elif t == "message" and it.get("role") == "assistant":
                    raw_dt = max(0.0, ts - prev_ts)
                    gap_start = prev_ts
                    prev_ts = max(prev_ts, ts)
                    if raw_dt > IDLE_GAP_SECONDS:
                        total_idle_s += raw_dt
                        sess_idle_s += raw_dt
                        _maybe_record_gap(raw_dt, gap_start, ts, "intra_turn", prev_item, it)
                        prev_item = it
                        continue
                    prev_item = it
                    dt = min(MAX_STEP_SECONDS, raw_dt)
                    if dt > 0:
                        if turn_bucket_s:
                            tot_b = sum(turn_bucket_s.values())
                            n_b = len(turn_bucket_s)
                            for b, v in list(turn_bucket_s.items()):
                                share = dt * (v / tot_b) if tot_b > 0 else dt / n_b
                                turn_bucket_s[b] += share
                                turn_events.append((ts, b.split(".")[0], share, 0.0, 0.0))
                                if has_exact_pairs:
                                    turn_llm_s[b] += share
                        else:
                            default_b = (
                                "verifying.review"
                                if role == "verifier"
                                else "overhead.orchestration"
                                if role in ("lead", "pm")
                                else "coding.edit"
                            )
                            turn_bucket_s[default_b] += dt
                            turn_events.append((ts, default_b.split(".")[0], dt, 0.0, 0.0))
                            if has_exact_pairs:
                                turn_llm_s[default_b] += dt

            prev_turn_tail_items = tail_items_for_next
            t_active = sum(turn_bucket_s.values())
            total_active_s += t_active
            sess_active_s += t_active
            rt["active_seconds"] += t_active
            turn_records.append(
                {
                    "ts": prev_turn_end,
                    "buckets_s": turn_bucket_s,
                    "llm": turn_llm_s,
                    "tool": turn_tool_s,
                    "cmd_s": turn_cmd_s,
                    "cmd_llm": turn_cmd_llm,
                    "cmd_tool": turn_cmd_tool,
                    "cmd_calls": turn_cmd_calls,
                    "active_s": t_active,
                    "events": turn_events,
                    "usage_snapshot": _extract_turn_usage_from_items(t_items),
                }
            )

        # Attach optional per-session usage_timeline rows (from server API or session payload)
        ext_timeline = (usage_timeline_by_sid or {}).get(sid) or (
            s.get("usage_timeline") if isinstance(s.get("usage_timeline"), list) else None
        )
        _align_usage_timeline(turn_records, ext_timeline)

        # Record context-growth curve if any turn carries a usage snapshot
        snapped_turns = [
            (i, tr)
            for i, tr in enumerate(turn_records, start=1)
            if tr["usage_snapshot"] is not None
        ]
        if snapped_turns:
            per_turn_usage_sessions += 1
            points = [
                {
                    "turn": idx,
                    "ts": round(float(tr["ts"]), 1),
                    "cost_usd": round(tr["usage_snapshot"]["cost_usd"], 4),
                    "uncached_tokens": round(tr["usage_snapshot"]["uncached_tokens"]),
                    "cache_read_tokens": round(tr["usage_snapshot"]["cache_read_tokens"]),
                    "context_tokens": round(tr["usage_snapshot"]["context_tokens"]),
                }
                for idx, tr in snapped_turns
            ]
            turn_usage_sessions.append(
                {
                    "session_id": sid,
                    "session_title": title,
                    "role": role,
                    "turns_recorded": len(points),
                    "start_context_tokens": points[0]["context_tokens"],
                    "peak_context_tokens": max(p["context_tokens"] for p in points),
                    "end_context_tokens": points[-1]["context_tokens"],
                    "total_cost_usd": round(sum(p["cost_usd"] for p in points), 4),
                    "points": points,
                }
            )
            snap_cost_sum = sum(tr["usage_snapshot"]["cost_usd"] for _, tr in snapped_turns)
            snap_unc_sum = sum(tr["usage_snapshot"]["uncached_tokens"] for _, tr in snapped_turns)
            snap_cache_sum = sum(
                tr["usage_snapshot"]["cache_read_tokens"] for _, tr in snapped_turns
            )
            if sess_cost <= 0.0 and snap_cost_sum > 0.0:
                sess_cost = snap_cost_sum
            if sess_uncached <= 0 and snap_unc_sum > 0.0:
                sess_uncached = round(snap_unc_sum)
            if sess_cache_read <= 0 and snap_cache_sum > 0.0:
                sess_cache_read = round(snap_cache_sum)

        total_cost += sess_cost
        total_uncached += sess_uncached
        total_cache_read += sess_cache_read
        rt["cost_usd"] += sess_cost
        rt["uncached_tokens"] += sess_uncached
        rt["cache_read_tokens"] += sess_cache_read

        # Pure wait turns still emit waiting events into the chronological timeline
        for tr in turn_records:
            if not tr["buckets_s"] and tr["events"]:
                for ev_ts, ev_cat, ev_act, ev_wait, ev_calls in tr["events"]:
                    timeline_events.append((ev_ts, ev_cat, ev_act, ev_wait, ev_calls, 0.0))

        active_turns = [tr for tr in turn_records if tr["buckets_s"]]
        if active_turns:
            turn_costs = _allocate_turn_metric(
                active_turns,
                sess_cost,
                snap_key="cost_usd",
                has_key="has_cost",
                use_token_weights=True,
            )
            turn_uncs = _allocate_turn_metric(
                active_turns,
                float(sess_uncached),
                snap_key="uncached_tokens",
                has_key="has_uncached",
            )
            turn_caches = _allocate_turn_metric(
                active_turns,
                float(sess_cache_read),
                snap_key="cache_read_tokens",
                has_key="has_cache",
            )
            turn_allocs = list(zip(turn_costs, turn_uncs, turn_caches))

            for tr, (t_cost, t_unc, t_cache) in zip(active_turns, turn_allocs):
                tot_b = sum(tr["buckets_s"].values())
                n_b = len(tr["buckets_s"])

                for b, v in tr["buckets_s"].items():
                    frac = v / tot_b if tot_b > 0 else (1.0 / n_b if n_b else 0.0)
                    llm_v = tr["llm"][b]
                    tool_v = tr["tool"][b]
                    total_llm_s += llm_v
                    total_tool_s += tool_v
                    _add_metrics(
                        sub_metrics[b],
                        v,
                        t_cost * frac,
                        t_unc * frac,
                        t_cache * frac,
                        llm_s=llm_v,
                        tool_s=tool_v,
                    )
                    _add_metrics(
                        role_subs[role][b],
                        v,
                        t_cost * frac,
                        t_unc * frac,
                        t_cache * frac,
                        llm_s=llm_v,
                        tool_s=tool_v,
                    )

                # Feed timestamped timeline events with each active event's share of turn cost
                ev_act_sum = sum(ev[2] for ev in tr["events"])
                ev_nonwait_calls = sum(ev[4] for ev in tr["events"] if ev[1] != "waiting")
                for ev_ts, ev_cat, ev_act, ev_wait, ev_calls in tr["events"]:
                    if ev_cat == "waiting":
                        ev_cost = 0.0
                    elif ev_act_sum > 0:
                        ev_cost = t_cost * (ev_act / ev_act_sum)
                    elif ev_nonwait_calls > 0:
                        ev_cost = t_cost * (ev_calls / ev_nonwait_calls)
                    else:
                        ev_cost = 0.0
                    timeline_events.append((ev_ts, ev_cat, ev_act, ev_wait, ev_calls, ev_cost))

                tot_cmd = sum(tr["cmd_s"].values())
                cmd_denom = max(tot_b, tot_cmd)
                tot_cmd_calls = sum(tr["cmd_calls"].values())
                n_cmd = len(tr["cmd_s"])
                for key, v in tr["cmd_s"].items():
                    if cmd_denom > 0:
                        frac = v / cmd_denom
                    elif tot_cmd_calls > 0:
                        frac = tr["cmd_calls"][key] / tot_cmd_calls
                    else:
                        frac = 1.0 / n_cmd if n_cmd else 0.0
                    _add_metrics(
                        cmd_metrics[key],
                        v,
                        t_cost * frac,
                        t_unc * frac,
                        t_cache * frac,
                        calls=tr["cmd_calls"][key],
                        llm_s=tr["cmd_llm"][key],
                        tool_s=tr["cmd_tool"][key],
                    )
        elif sess_cost > 0 or sess_uncached > 0 or sess_cache_read > 0:
            fallback_b = (
                "verifying.review"
                if role == "verifier"
                else "overhead.orchestration"
                if role in ("lead", "pm")
                else "coding.edit"
            )
            _add_metrics(sub_metrics[fallback_b], 0.0, sess_cost, sess_uncached, sess_cache_read)
            _add_metrics(
                role_subs[role][fallback_b], 0.0, sess_cost, sess_uncached, sess_cache_read
            )

        # Per-session summary row + time_to_first_code
        ttfc_s: float | None = None
        if first_code_at is not None:
            min_first_code_at = (
                first_code_at
                if min_first_code_at is None
                else min(min_first_code_at, first_code_at)
            )
            if created_at is not None:
                ttfc_s = round(max(0.0, first_code_at - created_at), 1)
                ttfc_values.append(ttfc_s)
        pass_matches = [int(m) for m in _PASS_RE.findall(title)]
        retry_matches = [int(m) for m in _RETRY_RE.findall(title)]
        session_rows.append(
            {
                "id": sid,
                "title": title,
                "role": role,
                "created_at": created_at,
                "updated_at": updated_at,
                "first_code_at": first_code_at,
                "time_to_first_code_seconds": ttfc_s,
                "active_seconds": round(sess_active_s, 1),
                "blocking_wait_seconds": round(sess_wait_s, 1),
                "idle_seconds": round(sess_idle_s, 1),
                "calendar_span_seconds": round(cal_span, 1),
                "turns": len(turn_records) or int(s.get("turns") or 0),
                "cost_usd": round(sess_cost, 4),
                "uncached_tokens": sess_uncached,
                "cache_read_tokens": sess_cache_read,
                "pass_num": max(pass_matches) if pass_matches else None,
                "retry_count": (max(retry_matches) if retry_matches else 0) + error_item_count,
            }
        )

    session_rows.sort(
        key=lambda r: (
            r["created_at"] if r["created_at"] is not None else float("inf"),
            r["id"],
        )
    )
    idle_gaps.sort(key=lambda g: (g["start_ts"], -g["duration_seconds"], g["session_id"]))
    turn_usage_sessions.sort(key=lambda u: (-u["peak_context_tokens"], u["session_id"]))

    gap_by_kind: dict[str, dict[str, Any]] = {}
    total_sig_gap_s = sum(g["duration_seconds"] for g in idle_gaps)
    for g in idle_gaps:
        row = gap_by_kind.setdefault(
            g["wait_kind"], {"wait_kind": g["wait_kind"], "count": 0, "total_seconds": 0.0}
        )
        row["count"] += 1
        row["total_seconds"] += g["duration_seconds"]
    idle_gap_summary = [
        {
            "wait_kind": row["wait_kind"],
            "count": row["count"],
            "total_seconds": round(row["total_seconds"], 1),
            "share": round(row["total_seconds"] / total_sig_gap_s, 4)
            if total_sig_gap_s > 0
            else 0.0,
        }
        for row in sorted(gap_by_kind.values(), key=lambda x: (-x["total_seconds"], x["wait_kind"]))
    ]

    timeline = _build_timeline(timeline_events, bucket_seconds=bucket_seconds)
    median_ttfc = round(float(median(ttfc_values)), 1) if ttfc_values else None
    epic_ttfc = (
        round(max(0.0, min_first_code_at - min_created_at), 1)
        if min_first_code_at is not None and min_created_at is not None
        else None
    )

    # Roll up top-level categories
    cat_map: dict[str, dict[str, float]] = defaultdict(_empty_metrics)
    for b, m in sub_metrics.items():
        top = b.split(".")[0]
        _add_metrics(
            cat_map[top],
            m["active_seconds"],
            m["cost_usd"],
            m["uncached_tokens"],
            m["cache_read_tokens"],
            calls=m["calls"],
            llm_s=m["llm_seconds"],
            tool_s=m["tool_seconds"],
        )

    def _row(name_key: str, name_val: str, m: dict[str, float]) -> dict[str, Any]:
        return {
            name_key: name_val,
            "active_seconds": round(m["active_seconds"], 1),
            "time_share": (m["active_seconds"] / total_active_s) if total_active_s > 0 else 0.0,
            "cost_usd": round(m["cost_usd"], 4),
            "cost_share": (m["cost_usd"] / total_cost) if total_cost > 0 else 0.0,
            "uncached_tokens": round(m["uncached_tokens"]),
            "cache_read_tokens": round(m["cache_read_tokens"]),
            "calls": round(m["calls"], 1),
            "llm_seconds": round(m["llm_seconds"], 1),
            "tool_seconds": round(m["tool_seconds"], 1),
        }

    categories = [
        _row("category", k, m)
        for k, m in sorted(cat_map.items(), key=lambda kv: (-kv[1]["active_seconds"], kv[0]))
    ]
    subactivities = [
        _row("activity", k, m)
        for k, m in sorted(sub_metrics.items(), key=lambda kv: (-kv[1]["active_seconds"], kv[0]))
    ]
    command_sinks = [
        {
            "cmd": cmd,
            "activity": bucket,
            "active_seconds": round(m["active_seconds"], 1),
            "time_share": (m["active_seconds"] / total_active_s) if total_active_s > 0 else 0.0,
            "cost_usd": round(m["cost_usd"], 4),
            "uncached_tokens": round(m["uncached_tokens"]),
            "cache_read_tokens": round(m["cache_read_tokens"]),
            "calls": round(m["calls"], 1),
            "llm_seconds": round(m["llm_seconds"], 1),
            "tool_seconds": round(m["tool_seconds"], 1),
        }
        for (cmd, bucket), m in sorted(
            cmd_metrics.items(), key=lambda kv: (-kv[1]["active_seconds"], -kv[1]["cost_usd"])
        )[:TOP_SINKS]
    ]

    by_role = []
    for role_name, rt in sorted(
        role_totals.items(), key=lambda kv: (-kv[1]["active_seconds"], -kv[1]["cost_usd"])
    ):
        r_active = rt["active_seconds"]
        r_subs = [
            {
                "activity": b,
                "active_seconds": round(m["active_seconds"], 1),
                "time_share": (m["active_seconds"] / r_active) if r_active > 0 else 0.0,
                "cost_usd": round(m["cost_usd"], 4),
                "uncached_tokens": round(m["uncached_tokens"]),
                "cache_read_tokens": round(m["cache_read_tokens"]),
                "llm_seconds": round(m["llm_seconds"], 1),
                "tool_seconds": round(m["tool_seconds"], 1),
            }
            for b, m in sorted(
                role_subs[role_name].items(), key=lambda kv: (-kv[1]["active_seconds"], kv[0])
            )
        ]
        by_role.append(
            {
                "role": role_name,
                "sessions": rt["sessions"],
                "active_seconds": round(rt["active_seconds"], 1),
                "blocking_wait_seconds": round(rt["blocking_wait_seconds"], 1),
                "cost_usd": round(rt["cost_usd"], 4),
                "uncached_tokens": round(rt["uncached_tokens"]),
                "cache_read_tokens": round(rt["cache_read_tokens"]),
                "subactivities": r_subs,
            }
        )

    # Actionable Activity Flags
    flags: list[str] = []
    overhead_share = (
        cat_map["overhead"]["active_seconds"] / total_active_s if total_active_s > 0 else 0.0
    )
    if overhead_share >= HIGH_OVERHEAD_SHARE:
        top_oh = [s for s in subactivities if s["activity"].startswith("overhead.")][:2]
        detail = ", ".join(f"{x['activity']} {100 * x['time_share']:.0f}%" for x in top_oh)
        flags.append(
            f"HIGH_OVERHEAD: overhead is {100 * overhead_share:.0f}% of active time"
            f" ({_fmt_hours(cat_map['overhead']['active_seconds'])}, ${_fmt_cost(cat_map['overhead']['cost_usd'])})"
            + (f" — led by {detail}" if detail else "")
        )

    wait_denom = total_active_s + total_blocking_wait_s
    wait_share = (total_blocking_wait_s / wait_denom) if wait_denom > 0 else 0.0
    if wait_share >= HIGH_BLOCKING_WAIT_SHARE:
        flags.append(
            f"HIGH_BLOCKING_WAIT: blocking wait is {100 * wait_share:.0f}% of agent-engaged time"
            f" ({_fmt_hours(total_blocking_wait_s)} waiting vs {_fmt_hours(total_active_s)} active)"
        )

    testing_share = (
        cat_map["testing"]["active_seconds"] / total_active_s if total_active_s > 0 else 0.0
    )
    if testing_share >= TEST_BOTTLENECK_SHARE:
        t_llm = cat_map["testing"]["llm_seconds"]
        t_tool = cat_map["testing"]["tool_seconds"]
        split_note = ""
        if (t_llm + t_tool) > 0:
            split_note = (
                f" (exact-pair split: LLM {100 * t_llm / (t_llm + t_tool):.0f}%"
                f" / Tool {100 * t_tool / (t_llm + t_tool):.0f}%)"
            )
        flags.append(
            f"TEST_THINK_BOTTLENECK: testing is {100 * testing_share:.0f}% of active time"
            f" ({_fmt_hours(cat_map['testing']['active_seconds'])}, ${_fmt_cost(cat_map['testing']['cost_usd'])}){split_note}"
        )

    unc_call_share = (unclassified_calls / total_calls) if total_calls > 0 else 0.0
    if unc_call_share >= HIGH_UNCLASSIFIED_SHARE:
        top_u = ", ".join(f"{cmd} ({n})" for cmd, n in unknown_cmds.most_common(5))
        flags.append(
            f"HIGH_UNCLASSIFIED: {100 * unc_call_share:.1f}% of calls ({round(unclassified_calls)}/{total_calls})"
            f" unclassified — top unknown: {top_u}"
        )

    # Concise executive insights
    insights: list[str] = []
    if categories:
        top_cat = categories[0]
        insights.append(
            f"Top time sink: {top_cat['category']} ({100 * top_cat['time_share']:.0f}% active time,"
            f" {_fmt_hours(top_cat['active_seconds'])}, ${_fmt_cost(top_cat['cost_usd'])})."
        )
    if command_sinks:
        top_cmd = command_sinks[0]
        insights.append(
            f"Top command sink: {top_cmd['cmd']} [{top_cmd['activity']}]"
            f" ({_fmt_hours(top_cmd['active_seconds'])}, ${_fmt_cost(top_cmd['cost_usd'])},"
            f" {top_cmd['calls']:.0f} calls)."
        )
    if (total_llm_s + total_tool_s) > 0:
        llm_pct = 100 * total_llm_s / (total_llm_s + total_tool_s)
        insights.append(
            f"Exact-pair LLM vs Tool ({exact_pair_sessions}/{analyzed} sessions):"
            f" LLM {llm_pct:.0f}% ({_fmt_hours(total_llm_s)}) / Tool {100 - llm_pct:.0f}% ({_fmt_hours(total_tool_s)})."
        )
    if total_blocking_wait_s > 0 or total_idle_s > 0:
        insights.append(
            f"Time outside active work: {_fmt_hours(total_blocking_wait_s)} blocking wait,"
            f" {_fmt_hours(total_idle_s)} between-turns idle (calendar span {_fmt_hours(total_calendar_s)})."
        )
    if median_ttfc is not None:
        epic_note = (
            f"; epic first code {_fmt_hours(epic_ttfc)} after earliest launch"
            if epic_ttfc is not None
            else ""
        )
        insights.append(
            f"Time to first code ({len(ttfc_values)}/{analyzed} sessions edited code):"
            f" median {_fmt_hours(median_ttfc)}{epic_note}."
        )
    if idle_gaps:
        top_gap_causes = ", ".join(
            f"{g['wait_kind']} {_fmt_hours(g['total_seconds'])} ({g['count']}x)"
            for g in idle_gap_summary[:3]
        )
        insights.append(
            f"Significant idle gaps (>= 15m): {len(idle_gaps)} totaling {_fmt_hours(total_sig_gap_s)}"
            f" — {top_gap_causes}."
        )

    matched_n = total_matched if total_matched is not None else len(sessions)
    cstats = cache_stats or {"hits": 0, "misses": 0, "errors": 0}
    return {
        "scope": scope_desc,
        "summary": {
            "sessions_analyzed": analyzed,
            "active_seconds": round(total_active_s, 1),
            "blocking_wait_seconds": round(total_blocking_wait_s, 1),
            "idle_seconds": round(total_idle_s, 1),
            "calendar_span_seconds": round(total_calendar_s, 1),
            "llm_seconds": round(total_llm_s, 1),
            "tool_seconds": round(total_tool_s, 1),
            "cost_usd": round(total_cost, 4),
            "uncached_tokens": total_uncached,
            "cache_read_tokens": total_cache_read,
            "sessions_with_code": len(ttfc_values),
            "median_time_to_first_code_seconds": median_ttfc,
            "epic_time_to_first_code_seconds": epic_ttfc,
            "significant_idle_gap_count": len(idle_gaps),
            "significant_idle_gap_seconds": round(total_sig_gap_s, 1),
        },
        "insights": insights,
        "flags": flags,
        "timeline": timeline,
        "categories": categories,
        "subactivities": subactivities[:TOP_SUBACTIVITIES],
        "command_sinks": command_sinks,
        "sessions": session_rows,
        "idle_gaps": idle_gaps,
        "idle_gap_summary": idle_gap_summary,
        "turn_usage": {
            "sessions_with_per_turn_usage": per_turn_usage_sessions,
            "sessions": turn_usage_sessions,
        },
        "by_role": by_role,
        "coverage": {
            "total_matched": matched_n,
            "analyzed_sessions": analyzed,
            "capped": matched_n > len(sessions),
            "exact_pair_sessions": exact_pair_sessions,
            "per_turn_usage_sessions": per_turn_usage_sessions,
            "total_calls": total_calls,
            "packed_calls": packed_calls,
            "classified_pct": round(100 * (1.0 - unc_call_share), 1) if total_calls else 100.0,
            "low_confidence_pct": round(100 * low_conf_calls / total_calls, 1)
            if total_calls
            else 0.0,
            "unclassified_pct": round(100 * unc_call_share, 1) if total_calls else 0.0,
            "cache_hits": cstats.get("hits", 0),
            "cache_misses": cstats.get("misses", 0),
            "fetch_errors": cstats.get("errors", 0),
            "incomplete_sessions": cstats.get("incomplete", 0),
            "low_confidence_samples": [
                {"signature": sig, "count": cnt}
                for sig, cnt in low_conf_samples.most_common(TOP_LOW_CONF_SAMPLES)
            ],
        },
    }


# --- rendering (text and zero-JS offline HTML) -----------------------------------------------


def _fmt_hours(sec: float) -> str:
    if sec >= 3600:
        return f"{sec / 3600:.2f}h"
    if sec >= 60:
        return f"{sec / 60:.1f}m"
    return f"{sec:.0f}s"


def _fmt_cost(val: float) -> str:
    return f"{val:,.2f}"


def _fmt_mtok(n: float) -> str:
    if n >= 1_000_000:
        return f"{n / 1e6:,.1f}M"
    if n >= 1_000:
        return f"{n / 1e3:,.1f}k"
    return str(int(n))


def _llm_tool_str(llm_s: float, tool_s: float) -> str:
    tot = llm_s + tool_s
    if tot <= 0:
        return "-"
    return f"LLM {100 * llm_s / tot:.0f}% / Tool {100 * tool_s / tot:.0f}%"


_CATEGORY_HEAD = [
    "category",
    "active",
    "time%",
    "cost",
    "cost%",
    "uncached",
    "cache read",
    "calls",
    "LLM/Tool",
]


def _category_rows(act: dict[str, Any]) -> list[list[str]]:
    return [
        [
            c["category"],
            _fmt_hours(c["active_seconds"]),
            f"{100 * c['time_share']:.1f}%",
            f"${_fmt_cost(c['cost_usd'])}",
            f"{100 * c['cost_share']:.1f}%",
            _fmt_mtok(c["uncached_tokens"]),
            _fmt_mtok(c["cache_read_tokens"]),
            f"{c['calls']:.0f}",
            _llm_tool_str(c["llm_seconds"], c["tool_seconds"]),
        ]
        for c in act["categories"]
    ]


_TIMELINE_COLS = ("coding", "exploring", "building", "testing", "verifying", "overhead", "waiting")
_TIMELINE_HEAD = [
    "window (UTC)",
    "active",
    "wait",
    "calls",
    "cost",
    *_TIMELINE_COLS,
]
_SESSION_HEAD = [
    "session",
    "role",
    "created -> updated",
    "1st code",
    "active",
    "wait",
    "idle",
    "span",
    "turns",
    "cost",
    "uncached / cache",
    "pass/retry",
    "title",
]
_GAP_HEAD = [
    "session",
    "window (UTC)",
    "duration",
    "wait_kind",
    "preceding state",
    "wake trigger",
]
_CAT_COLORS = {
    "coding": "#2e7d32",
    "exploring": "#3a6ea5",
    "building": "#7b5ea7",
    "testing": "#d48806",
    "verifying": "#00838f",
    "overhead": "#c62828",
    "waiting": "#757575",
    "unclassified": "#9e9e9e",
}


def _timeline_rows(act: dict[str, Any]) -> list[list[str]]:
    tl = act.get("timeline") or {}
    rows: list[list[str]] = []
    for b in tl.get("buckets") or []:
        cats = b.get("categories") or {}
        row = [
            b["label"],
            _fmt_hours(b["active_seconds"]),
            _fmt_hours(b["blocking_wait_seconds"]),
            f"{b['calls']:.0f}",
            f"${_fmt_cost(b['cost_usd'])}",
        ]
        for col in _TIMELINE_COLS:
            sh = (cats.get(col) or {}).get("share", 0.0)
            row.append(f"{100 * sh:.0f}%" if sh > 0 else "-")
        rows.append(row)
    return rows


def _pass_retry_str(row: dict[str, Any]) -> str:
    parts: list[str] = []
    if row.get("pass_num") is not None:
        parts.append(f"p{row['pass_num']}")
    if row.get("retry_count"):
        parts.append(f"r{row['retry_count']}")
    return "/".join(parts) if parts else "-"


def _session_summary_rows(act: dict[str, Any]) -> list[list[str]]:
    rows: list[list[str]] = []
    for s in act.get("sessions") or []:
        ttfc = s.get("time_to_first_code_seconds")
        win = f"{_fmt_utc_ts(s.get('created_at'))} -> {_fmt_utc_ts(s.get('updated_at'))}"
        rows.append(
            [
                s["id"][:8],
                s["role"],
                win,
                _fmt_hours(ttfc) if ttfc is not None else "-",
                _fmt_hours(s["active_seconds"]),
                _fmt_hours(s["blocking_wait_seconds"]),
                _fmt_hours(s["idle_seconds"]),
                _fmt_hours(s["calendar_span_seconds"]),
                str(s["turns"]),
                f"${_fmt_cost(s['cost_usd'])}",
                f"{_fmt_mtok(s['uncached_tokens'])} / {_fmt_mtok(s['cache_read_tokens'])}",
                _pass_retry_str(s),
                _short_preview(s["title"], 48),
            ]
        )
    return rows


def _idle_gap_rows(act: dict[str, Any]) -> list[list[str]]:
    rows: list[list[str]] = []
    for g in act.get("idle_gaps") or []:
        wk = g["wait_kind"]
        if g.get("wait_kind_source") == "structured":
            wk += " [server]"
        if g.get("wait_target"):
            wk += f" ({g['wait_target'][:16]})"
        win = f"{_fmt_utc_ts(g['start_ts'])}-{_fmt_utc_ts(g['end_ts'])}"
        rows.append(
            [
                f"{g['session_id'][:8]} ({g['role']})",
                win,
                _fmt_hours(g["duration_seconds"]),
                wk,
                g["preceding_state"],
                g["wake_trigger"],
            ]
        )
    return rows


def _coverage_summary(cov: dict[str, Any]) -> str:
    notes = ""
    if cov.get("fetch_errors"):
        notes += f" ({cov['fetch_errors']} fetch errors)"
    if cov.get("incomplete_sessions"):
        notes += f" ({cov['incomplete_sessions']} incomplete)"
    ptu = cov.get("per_turn_usage_sessions", 0)
    return (
        f"Coverage: {cov['total_calls']} calls ({cov['packed_calls']} packed),"
        f" {cov['classified_pct']:.1f}% classified, {cov['low_confidence_pct']:.1f}% low-confidence,"
        f" {cov['unclassified_pct']:.1f}% unclassified,"
        f" exact LLM/Tool on {cov['exact_pair_sessions']}/{cov['analyzed_sessions']} sessions,"
        f" per-turn usage on {ptu}/{cov['analyzed_sessions']} sessions;"
        f" cache {cov['cache_hits']} hit / {cov['cache_misses']} miss{notes}"
    )


def render_activities_text(act: dict[str, Any]) -> list[str]:
    """Render the activity-level report as plain-text lines for ``omnigent_telemetry.text()``."""
    s = act["summary"]
    cov = act["coverage"]
    out = [
        "",
        f"Activities ({act['scope']}): {s['sessions_analyzed']} of {cov['total_matched']} matched sessions"
        + (" (capped by --max-activity-sessions)" if cov["capped"] else ""),
        (
            f"  Active {_fmt_hours(s['active_seconds'])} | Blocking wait {_fmt_hours(s['blocking_wait_seconds'])}"
            f" | Between-turns idle {_fmt_hours(s['idle_seconds'])} | Calendar span {_fmt_hours(s['calendar_span_seconds'])}"
        ),
        (
            f"  Cost ${_fmt_cost(s['cost_usd'])} | Uncached {_fmt_mtok(s['uncached_tokens'])}"
            f" | Cache read {_fmt_mtok(s['cache_read_tokens'])}"
            + (
                f" | Median 1st code {_fmt_hours(s['median_time_to_first_code_seconds'])}"
                if s.get("median_time_to_first_code_seconds") is not None
                else ""
            )
        ),
    ]
    if act["insights"]:
        out.append("  Insights:")
        out.extend(f"    - {line}" for line in act["insights"])
    if act["flags"]:
        out.append(f"  Activity flags ({len(act['flags'])}):")
        out.extend(f"    ! {f}" for f in act["flags"])

    def table(title: str, head: list[str], rows: list[list[str]]) -> None:
        out.extend(["", title, "  " + " | ".join(head)])
        out.extend("  " + " | ".join(row) for row in rows)

    tl = act.get("timeline") or {}
    if tl.get("buckets"):
        table(
            f"Chronological timeline (bucket {_fmt_hours(tl['bucket_seconds'])})",
            _TIMELINE_HEAD,
            _timeline_rows(act),
        )

    table("Activity categories", _CATEGORY_HEAD, _category_rows(act))
    if act["command_sinks"]:
        table(
            f"Top command sinks (top {len(act['command_sinks'])})",
            ["command", "activity", "active", "cost", "uncached", "cache read", "calls"],
            [
                [
                    c["cmd"],
                    c["activity"],
                    _fmt_hours(c["active_seconds"]),
                    f"${_fmt_cost(c['cost_usd'])}",
                    _fmt_mtok(c["uncached_tokens"]),
                    _fmt_mtok(c["cache_read_tokens"]),
                    f"{c['calls']:.0f}",
                ]
                for c in act["command_sinks"]
            ],
        )

    if act.get("sessions"):
        table(
            f"Per-session summary ({len(act['sessions'])} sessions, chronological)",
            _SESSION_HEAD,
            _session_summary_rows(act),
        )

    if act.get("idle_gaps"):
        cause_line = ", ".join(
            f"{g['wait_kind']}: {_fmt_hours(g['total_seconds'])} ({g['count']}x, {100 * g['share']:.0f}%)"
            for g in act.get("idle_gap_summary") or []
        )
        table(
            f"Idle gaps >= 15m ({len(act['idle_gaps'])} gaps)",
            _GAP_HEAD,
            _idle_gap_rows(act),
        )
        if cause_line:
            out.append(f"  Causes: {cause_line}")

    tu = act.get("turn_usage") or {}
    if tu.get("sessions"):
        table(
            f"Per-turn usage & context growth ({tu['sessions_with_per_turn_usage']} sessions)",
            ["session", "role", "turns", "start ctx", "peak ctx", "end ctx", "cost", "title"],
            [
                [
                    u["session_id"][:8],
                    u["role"],
                    str(u["turns_recorded"]),
                    _fmt_mtok(u["start_context_tokens"]),
                    _fmt_mtok(u["peak_context_tokens"]),
                    _fmt_mtok(u["end_context_tokens"]),
                    f"${_fmt_cost(u['total_cost_usd'])}",
                    _short_preview(u["session_title"], 48),
                ]
                for u in tu["sessions"]
            ],
        )

    if act["by_role"]:
        out.extend(["", "Role x sub-activity"])
        for r in act["by_role"]:
            out.append(
                f"  {r['role']} ({r['sessions']} sessions): active {_fmt_hours(r['active_seconds'])}"
                f" | wait {_fmt_hours(r['blocking_wait_seconds'])}"
                f" | ${_fmt_cost(r['cost_usd'])}"
                f" | uncached {_fmt_mtok(r['uncached_tokens'])}"
                f" | cache read {_fmt_mtok(r['cache_read_tokens'])}"
            )
            if r["subactivities"]:
                out.append(
                    "    activity | active | time% | cost | uncached | cache read | LLM/Tool"
                )
                for sub in r["subactivities"]:
                    out.append(
                        "    "
                        + " | ".join(
                            [
                                sub["activity"],
                                _fmt_hours(sub["active_seconds"]),
                                f"{100 * sub['time_share']:.1f}%",
                                f"${_fmt_cost(sub['cost_usd'])}",
                                _fmt_mtok(sub["uncached_tokens"]),
                                _fmt_mtok(sub["cache_read_tokens"]),
                                _llm_tool_str(sub["llm_seconds"], sub["tool_seconds"]),
                            ]
                        )
                    )

    out.append("\n  " + _coverage_summary(cov))
    return out


def render_activities_html(act: dict[str, Any]) -> list[str]:
    """Render the activity-level section as zero-JS HTML with CSS bars and ``<details>`` drill-down."""
    e = html.escape
    s = act["summary"]
    cov = act["coverage"]
    cap_note = " (capped by --max-activity-sessions)" if cov["capped"] else ""
    cards = [
        ("Active time", _fmt_hours(s["active_seconds"])),
        ("Blocking wait", _fmt_hours(s["blocking_wait_seconds"])),
        ("Between-turns idle", _fmt_hours(s["idle_seconds"])),
        ("Calendar span", _fmt_hours(s["calendar_span_seconds"])),
        ("Uncached tok", _fmt_mtok(s["uncached_tokens"])),
        ("Cache read", _fmt_mtok(s["cache_read_tokens"])),
    ]
    if s.get("median_time_to_first_code_seconds") is not None:
        cards.append(("Median 1st code", _fmt_hours(s["median_time_to_first_code_seconds"])))
    out = [
        f"<h2>Activities ({e(act['scope'])})</h2>",
        f"<div class=muted>{s['sessions_analyzed']} of {cov['total_matched']} matched sessions{e(cap_note)}</div>",
        "<div class=cards>"
        + "".join(
            f"<div class=card><span class=muted>{e(label)}</span><b>{e(val)}</b></div>"
            for label, val in cards
        )
        + "</div>",
    ]
    if act["insights"]:
        out.append("<ul>" + "".join(f"<li>{e(line)}</li>" for line in act["insights"]) + "</ul>")
    if act["flags"]:
        out.append(
            f"<h3>Activity flags ({len(act['flags'])})</h3><ul class=flags>"
            + "".join(f"<li>{e(f)}</li>" for f in act["flags"])
            + "</ul>"
        )

    def table(title: str, head: list[str], rows: list[list[str]]) -> None:
        out.append(f"<h3>{e(title)}</h3><div class=scroll><table><tr>")
        out.append("".join(f"<th>{e(h)}</th>" for h in head) + "</tr>")
        out.extend(
            "<tr>" + "".join(f"<td>{e(cell)}</td>" for cell in row) + "</tr>" for row in rows
        )
        out.append("</table></div>")

    tl = act.get("timeline") or {}
    if tl.get("buckets"):
        legend = " ".join(
            f"<span class=swatch><i style='background:{_CAT_COLORS[c]}'></i>{e(c)}</span>"
            for c in TIMELINE_CATEGORIES
            if any((b["categories"].get(c) or {}).get("share", 0.0) > 0 for b in tl["buckets"])
        )
        out.append(
            f"<h3>Chronological timeline (bucket {e(_fmt_hours(tl['bucket_seconds']))})</h3>"
            f"<div class='muted legend'>{legend}</div><div class=timeline>"
        )
        for b in tl["buckets"]:
            segs = []
            for cat in TIMELINE_CATEGORIES:
                sh = (b["categories"].get(cat) or {}).get("share", 0.0)
                if sh <= 0:
                    continue
                sec = (b["categories"].get(cat) or {}).get("seconds", 0.0)
                tip = f"{cat}: {100 * sh:.0f}% ({_fmt_hours(sec)})"
                segs.append(
                    f"<span class=seg style='width:{100 * sh:.2f}%;background:{_CAT_COLORS[cat]}'"
                    f" title='{e(tip)}'></span>"
                )
            meta = (
                f"{_fmt_hours(b['active_seconds'])} act"
                + (
                    f" / {_fmt_hours(b['blocking_wait_seconds'])} wait"
                    if b["blocking_wait_seconds"] > 0
                    else ""
                )
                + f", {b['calls']:.0f} calls"
            )
            out.append(
                f"<span class=tl-lbl>{e(b['label'])}</span>"
                f"<div class=stack>{''.join(segs)}</div>"
                f"<span class=tl-meta>{e(meta)}</span>"
            )
        out.append("</div>")
        table("Timeline mix by window", _TIMELINE_HEAD, _timeline_rows(act))

    if act["categories"]:
        top_s = max(c["active_seconds"] for c in act["categories"]) or 1.0
        out.append("<h3>Time by category</h3><div class=bars>")
        for c in act["categories"]:
            pct = 100.0 * c["active_seconds"] / top_s
            out.append(
                f"<span>{e(c['category'])}</span>"
                f"<div class=bar style='width:{pct:.1f}%'></div>"
                f"<span>{e(_fmt_hours(c['active_seconds']))} ({100 * c['time_share']:.0f}%, ${_fmt_cost(c['cost_usd'])})</span>"
            )
        out.append("</div>")
        table("Activity categories", _CATEGORY_HEAD, _category_rows(act))

    if act["command_sinks"]:
        table(
            "Top command sinks",
            ["command", "activity", "active", "cost", "uncached", "cache read", "calls"],
            [
                [
                    c["cmd"],
                    c["activity"],
                    _fmt_hours(c["active_seconds"]),
                    f"${_fmt_cost(c['cost_usd'])}",
                    _fmt_mtok(c["uncached_tokens"]),
                    _fmt_mtok(c["cache_read_tokens"]),
                    f"{c['calls']:.0f}",
                ]
                for c in act["command_sinks"]
            ],
        )

    if act.get("sessions"):
        table(
            f"Per-session summary ({len(act['sessions'])} sessions)",
            _SESSION_HEAD,
            _session_summary_rows(act),
        )

    if act.get("idle_gaps"):
        if act.get("idle_gap_summary"):
            top_g = max(g["total_seconds"] for g in act["idle_gap_summary"]) or 1.0
            out.append(
                f"<h3>Idle gaps &gt;= 15m ({len(act['idle_gaps'])} gaps)</h3><div class=bars>"
            )
            for g in act["idle_gap_summary"]:
                pct = 100.0 * g["total_seconds"] / top_g
                out.append(
                    f"<span>{e(g['wait_kind'])}</span>"
                    f"<div class=bar style='width:{pct:.1f}%'></div>"
                    f"<span>{e(_fmt_hours(g['total_seconds']))} ({g['count']}x, {100 * g['share']:.0f}%)</span>"
                )
            out.append("</div>")
        table("Idle-gap breakdown (>= 15m)", _GAP_HEAD, _idle_gap_rows(act))

    tu = act.get("turn_usage") or {}
    if tu.get("sessions"):
        out.append(
            f"<h3>Per-turn usage &amp; context growth ({tu['sessions_with_per_turn_usage']} sessions)</h3>"
        )
        for u in tu["sessions"]:
            pts = _downsample_points(u["points"])
            peak = max((p["context_tokens"] for p in pts), default=1) or 1
            summary_txt = (
                f"{u['session_id'][:8]} ({u['role']}) {u['session_title'][:48]} — "
                f"{u['turns_recorded']} turns, ctx {_fmt_mtok(u['start_context_tokens'])} -> "
                f"peak {_fmt_mtok(u['peak_context_tokens'])} (end {_fmt_mtok(u['end_context_tokens'])}), "
                f"${_fmt_cost(u['total_cost_usd'])}"
            )
            bar_parts: list[str] = []
            for p in pts:
                tip = f"T{p['turn']}: ctx {_fmt_mtok(p['context_tokens'])}, ${_fmt_cost(p['cost_usd'])}"
                h_pct = max(2.0, 100.0 * p["context_tokens"] / peak)
                bar_parts.append(
                    f"<div class=ctx-col title='{e(tip)}'>"
                    f"<div class=ctx-fill style='height:{h_pct:.1f}%'></div>"
                    f"<span>T{p['turn']}</span></div>"
                )
            bars_html = "".join(bar_parts)
            out.append(
                f"<details open><summary>{e(summary_txt)}</summary>"
                f"<div class=ctx-chart>{bars_html}</div></details>"
            )

    if act["by_role"]:
        out.append("<h3>Role drill-down</h3>")
        for r in act["by_role"]:
            summary = (
                f"{r['role']} — {r['sessions']} sessions, {_fmt_hours(r['active_seconds'])} active,"
                f" ${_fmt_cost(r['cost_usd'])}, {_fmt_mtok(r['uncached_tokens'])} uncached /"
                f" {_fmt_mtok(r['cache_read_tokens'])} cache read"
            )
            out.append(f"<details><summary>{e(summary)}</summary><div class=scroll><table><tr>")
            out.append(
                "".join(
                    f"<th>{e(h)}</th>"
                    for h in (
                        "activity",
                        "active",
                        "time%",
                        "cost",
                        "uncached",
                        "cache read",
                        "LLM/Tool",
                    )
                )
                + "</tr>"
            )
            for sub in r["subactivities"]:
                cells = [
                    sub["activity"],
                    _fmt_hours(sub["active_seconds"]),
                    f"{100 * sub['time_share']:.1f}%",
                    f"${_fmt_cost(sub['cost_usd'])}",
                    _fmt_mtok(sub["uncached_tokens"]),
                    _fmt_mtok(sub["cache_read_tokens"]),
                    _llm_tool_str(sub["llm_seconds"], sub["tool_seconds"]),
                ]
                out.append("<tr>" + "".join(f"<td>{e(c)}</td>" for c in cells) + "</tr>")
            out.append("</table></div></details>")

    out.append(f"<p class=muted>{e(_coverage_summary(cov))}.</p>")
    return out
