#!/usr/bin/env -S uv run -q --script
# /// script
# requires-python = ">=3.9"
# dependencies = []
# ///
"""verifier-metrics: how good the verifier's review was over a period, per verifier family and tier (#1252, #3521).
Read-only: it prints and posts nothing. Data lives on GitHub (beside loop_metrics.py).

    uv run scripts/verifier_metrics.py <owner/repo> [<owner/repo> ...] --since <YYYY-MM-DD> [--days 7] [--breakdown] [--json]

Default output prints one table per repo for PRs merged in `--days` from `--since`, a row per verifier
(`<family>/<tier>`) and `total`: findings by resolution (`ADDRESSED`/`WONT_FIX`/`INVALID`/unlabelled),
`invalid%` (noise), `misses` (reverts of PRs whose final head had a satisfied verdict), and `passes/PR`.

With `--breakdown`, appends four summary sections from the same fetched comments (zero extra API calls):
- ROI: verified PRs with >=1 addressed blocker or major, plus addressed counts by severity.
- Severity x resolution (`blocker`, `major`, `minor`, `unknown`).
- Pass-by-pass (`pass 1`, `pass 2`, `pass 3+`) and Pass 2+ `Origin:` (`missed`, `regression`, `repeat`, `new`, `unspecified`).
- Detection source (`review`, `repro`, `mutation`, `acceptance`, `proof`), reading explicit `Caught by:` with keyword fallback.

With `--json`, prints the full structured metrics object keyed by repo.

Quota, per repo: one search for merged PRs, one `pulls/<n>/reviews` and one `pulls/<n>/comments` call per merged PR
(a page per 100), plus `pulls/<target>` and `pulls/<target>/reviews` per revert. Needs `gh`.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import re
import statistics
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
from loop_metrics import Gh, pages, parse_time, real_gh

PASS = re.compile(r"Verifier \((.+?)\), pass (\d+)")
SEVERITY = re.compile(
    r"Verifier \(.+?\), pass \d+[^\n]*?\(\s*(blocker|major|minor)\s*\)", re.IGNORECASE
)
SATISFIED = re.compile(r"^\W*SATISFIED:\W*(yes|no)\b", re.IGNORECASE | re.MULTILINE)
REVERTS = re.compile(r"^\W*Reverts #(\d+)", re.IGNORECASE | re.MULTILINE)
REASON = re.compile(r"^\W*(ADDRESSED|WONT_FIX|INVALID)\b", re.IGNORECASE)
ORIGIN = re.compile(r"^\s*Origin:\s*(.+)$", re.IGNORECASE | re.MULTILINE)
REPEAT = re.compile(r"^\s*Repeat count:\s*(\d+)\b", re.IGNORECASE | re.MULTILINE)
CAUGHT_BY = re.compile(
    r"^\s*Caught by:\s*`?(review|repro|test|mutation|acceptance|proof)\b",
    re.IGNORECASE | re.MULTILINE,
)
REASONS = ("ADDRESSED", "WONT_FIX", "INVALID")
SEVERITIES = ("blocker", "major", "minor", "unknown")
PASS_BUCKETS = ("pass 1", "pass 2", "pass 3+")
ORIGINS = ("missed", "regression", "repeat", "new", "unspecified")
SOURCES = ("review", "repro", "test", "mutation", "acceptance", "proof")
NONE = "no verifier"

_MUTATION_RE = re.compile(r"\b(?:mutate\.py|mutants?|mutation)\b", re.IGNORECASE)
_ACCEPTANCE_RE = re.compile(
    r"Breaks:\s*Acceptance\b|\bacceptance/[A-Za-z0-9._/-]+|\bacceptance\.(?:py|sh)\b",
    re.IGNORECASE,
)
_PROOF_RE = re.compile(
    r"\b(?:e2e|proofs?|smoke|headless browser|playwright)\b",
    re.IGNORECASE,
)
_REPRO_RE = re.compile(r"\b(?:repros?|independent repro|reproducer)\b", re.IGNORECASE)


def verifier_of(label: str) -> str:
    """`codex/m1/med` for a signature; `claude` for `claude, same-family` (a qualifier is no tier)."""
    return label.split(",")[0].strip()


def family_tier(verifier: str) -> tuple[str, str]:
    family, _, tier = verifier.partition("/")
    return family, tier or "-"


def parse_severity(body: str) -> str:
    match = SEVERITY.search(body)
    return match.group(1).lower() if match else "unknown"


def parse_origin(body: str) -> str:
    match = ORIGIN.search(body)
    if match:
        text = match.group(1).strip().lower()
        if text.startswith("present at"):
            return "missed"
        if text.startswith(("regression of", "introduced by")):
            return "regression"
        if text.startswith("prior ") and "not fixed" in text:
            return "repeat"
        if re.match(r"^new\b", text):
            return "new"
    rep = REPEAT.search(body)
    if rep and int(rep.group(1)) >= 2:
        return "repeat"
    return "unspecified"


def parse_source(body: str) -> str:
    explicit = CAUGHT_BY.search(body)
    if explicit:
        return explicit.group(1).lower()
    if _MUTATION_RE.search(body):
        return "mutation"
    if _ACCEPTANCE_RE.search(body):
        return "acceptance"
    if _PROOF_RE.search(body):
        return "proof"
    if _REPRO_RE.search(body):
        return "repro"
    return "review"


def pass_bucket(pass_num: int) -> str:
    if pass_num <= 1:
        return "pass 1"
    if pass_num == 2:
        return "pass 2"
    return "pass 3+"


def merged_prs(gh: Gh, repo: str, first: dt.date, last: dt.date) -> dict[int, dict[str, Any]]:
    query = f"repo:{repo} is:pr is:merged merged:{first}..{last}"
    found = pages(gh, "search/issues?q=" + query.replace(" ", "+"), "items")
    return {
        item["number"]: {
            "body": item.get("body") or "",
            "merged": parse_time(item["pull_request"]["merged_at"]),
        }
        for item in found
        if (item.get("pull_request") or {}).get("merged_at")
    }


def passes_of(gh: Gh, repo: str, number: int) -> list[dict[str, Any]]:
    """The PR's verifier reviews, oldest first: verifier, pass, head and whether satisfied."""
    out = []
    for review in pages(gh, f"repos/{repo}/pulls/{number}/reviews"):
        body = review.get("body") or ""
        found = PASS.search(body)
        if not found:
            continue
        verdict = SATISFIED.findall(body)
        out.append(
            {
                "verifier": verifier_of(found.group(1)),
                "pass": int(found.group(2)),
                "head": review.get("commit_id") or "",
                "satisfied": bool(verdict) and verdict[-1].lower() == "yes",
            }
        )
    return out


def findings_of(gh: Gh, repo: str, number: int) -> list[dict[str, Any]]:
    """Each verifier finding on the PR with pass, severity, origin, detection source and resolution."""
    comments = pages(gh, f"repos/{repo}/pulls/{number}/comments")
    replies: dict[int, list[str]] = {}
    for comment in comments:
        if comment.get("in_reply_to_id"):
            replies.setdefault(comment["in_reply_to_id"], []).append(comment.get("body") or "")
    found: list[dict[str, Any]] = []
    for comment in comments:
        body = comment.get("body") or ""
        label = PASS.search(body)
        if comment.get("in_reply_to_id") or not label:
            continue
        reason = ""
        for text in reversed(replies.get(comment["id"], [])):
            match = REASON.match(text)
            if match:
                reason = match.group(1).upper()
                break
        found.append(
            {
                "verifier": verifier_of(label.group(1)),
                "pass": int(label.group(2)),
                "severity": parse_severity(body),
                "origin": parse_origin(body),
                "source": parse_source(body),
                "reason": reason,
            }
        )
    return found


def resolutions(gh: Gh, repo: str, number: int) -> list[tuple[str, str]]:
    """Each verifier finding on the PR as (verifier, reason): the word its thread's last reply leads with, else ''."""
    return [(f["verifier"], f["reason"]) for f in findings_of(gh, repo, number)]


def _reason_counts() -> dict[str, int]:
    return {"total": 0, **{r: 0 for r in REASONS}, "": 0}


def _severity_counts() -> dict[str, int]:
    return {"total": 0, **{s: 0 for s in SEVERITIES}}


def _origin_counts() -> dict[str, int]:
    return {"total": 0, "majors_plus": 0, **{s: 0 for s in SEVERITIES}}


def collect(gh: Gh, repo: str, first: dt.date, last: dt.date) -> dict[str, Any]:
    prs = merged_prs(gh, repo, first, last)
    rows: dict[str, dict[str, Any]] = {}
    by_severity = {s: _reason_counts() for s in SEVERITIES}
    by_pass = {b: _severity_counts() for b in PASS_BUCKETS}
    pass2plus_origin = {o: _origin_counts() for o in ORIGINS}
    by_source = {src: _reason_counts() for src in SOURCES}
    roi = {
        "prs_verified": 0,
        "prs_with_addressed_blocker_or_major": 0,
        "addressed_blockers": 0,
        "addressed_majors": 0,
        "addressed_minors": 0,
    }

    def row(verifier: str) -> dict[str, Any]:
        return rows.setdefault(
            verifier,
            {"prs": 0, "passes": [], "findings": 0, "misses": 0, **{r: 0 for r in REASONS}, "": 0},
        )

    unmatched = 0
    for number, pr in sorted(prs.items()):
        reviews = passes_of(gh, repo, number)
        owner = reviews[-1]["verifier"] if reviews else NONE
        row(owner)["prs"] += 1
        row(owner)["passes"].append(len({r["pass"] for r in reviews}))
        if reviews:
            roi["prs_verified"] += 1
        pr_caught_severe = False
        for item in findings_of(gh, repo, number):
            entry = row(item["verifier"])
            entry["findings"] += 1
            entry[item["reason"]] += 1

            sev = item["severity"]
            reason = item["reason"]
            by_severity[sev]["total"] += 1
            by_severity[sev][reason] += 1

            pb = pass_bucket(item["pass"])
            by_pass[pb]["total"] += 1
            by_pass[pb][sev] += 1

            if item["pass"] >= 2:
                orig = item["origin"]
                pass2plus_origin[orig]["total"] += 1
                pass2plus_origin[orig][sev] += 1
                if sev in ("blocker", "major"):
                    pass2plus_origin[orig]["majors_plus"] += 1

            src = item["source"]
            by_source[src]["total"] += 1
            by_source[src][reason] += 1

            if reason == "ADDRESSED":
                if sev == "blocker":
                    roi["addressed_blockers"] += 1
                    pr_caught_severe = True
                elif sev == "major":
                    roi["addressed_majors"] += 1
                    pr_caught_severe = True
                elif sev == "minor":
                    roi["addressed_minors"] += 1
        if pr_caught_severe:
            roi["prs_with_addressed_blocker_or_major"] += 1

        for target in {int(n) for n in REVERTS.findall(pr["body"])} - {number}:
            head = gh(f"repos/{repo}/pulls/{target}")["head"]["sha"]
            satisfied = [
                r for r in passes_of(gh, repo, target) if r["satisfied"] and r["head"] == head
            ]
            if satisfied:
                row(satisfied[-1]["verifier"])["misses"] += 1
            else:
                unmatched += 1
    return {
        "rows": rows,
        "merged": len(prs),
        "unmatched_reverts": unmatched,
        "roi": roi,
        "by_severity": by_severity,
        "by_pass": by_pass,
        "pass2plus_origin": pass2plus_origin,
        "by_source": by_source,
    }


def share(entry: dict[str, Any]) -> str:
    judged = sum(entry[r] for r in REASONS)
    return f"{round(100 * entry['INVALID'] / judged)}%" if judged else "-"


def _align(lines: list[list[str]]) -> list[str]:
    widths = [max(len(r[i]) for r in lines) for i in range(len(lines[0]))]
    return [
        "  ".join(
            cell.ljust(w) if i == 0 else cell.rjust(w) for i, (cell, w) in enumerate(zip(r, widths))
        ).rstrip()
        for r in lines
    ]


def table(rows: dict[str, dict[str, Any]]) -> list[str]:
    total: dict[str, Any] = {
        "prs": 0,
        "passes": [],
        "findings": 0,
        "misses": 0,
        **{r: 0 for r in REASONS},
        "": 0,
    }
    for entry in rows.values():
        for key in ("prs", "findings", "misses", *REASONS, ""):
            total[key] += entry[key]
        total["passes"] += entry["passes"]
    head = [
        "verifier",
        "PRs",
        "findings",
        "addressed",
        "wont_fix",
        "invalid",
        "unlabelled",
        "invalid%",
        "misses",
        "passes/PR",
    ]
    lines = [head]
    for name, entry in [*sorted(rows.items()), ("total", total)]:
        family, tier = family_tier(name) if name not in ("total", NONE) else (name, "")
        label = name if name in ("total", NONE) else f"{family}/{tier}" if tier != "-" else family
        mean = f"{statistics.mean(entry['passes']):.1f}" if entry["passes"] else "-"
        lines.append(
            [
                label,
                str(entry["prs"]),
                str(entry["findings"]),
                str(entry["ADDRESSED"]),
                str(entry["WONT_FIX"]),
                str(entry["INVALID"]),
                str(entry[""]),
                share(entry),
                str(entry["misses"]),
                mean,
            ]
        )
    return _align(lines)


def breakdown_lines(data: dict[str, Any]) -> list[str]:
    """Render ROI, severity, pass-by-pass, pass-2+ origin, and detection-source tables."""
    roi = data["roi"]
    verified = roi["prs_verified"]
    caught = roi["prs_with_addressed_blocker_or_major"]
    pct = f"{round(100 * caught / verified)}%" if verified else "-"
    out = [
        "",
        (
            f"ROI: {caught}/{verified} verified PRs ({pct}) had an addressed blocker/major "
            f"(addressed: {roi['addressed_blockers']} blocker, {roi['addressed_majors']} major, "
            f"{roi['addressed_minors']} minor)"
        ),
        "",
        "Severity:",
        *_align(
            [
                ["severity", "total", "addressed", "wont_fix", "invalid", "unlabelled"],
                *[
                    [
                        sev,
                        str(data["by_severity"][sev]["total"]),
                        str(data["by_severity"][sev]["ADDRESSED"]),
                        str(data["by_severity"][sev]["WONT_FIX"]),
                        str(data["by_severity"][sev]["INVALID"]),
                        str(data["by_severity"][sev][""]),
                    ]
                    for sev in SEVERITIES
                ],
            ]
        ),
        "",
        "By pass:",
        *_align(
            [
                ["pass", "total", "blocker", "major", "minor", "unknown"],
                *[
                    [
                        pb,
                        str(data["by_pass"][pb]["total"]),
                        str(data["by_pass"][pb]["blocker"]),
                        str(data["by_pass"][pb]["major"]),
                        str(data["by_pass"][pb]["minor"]),
                        str(data["by_pass"][pb]["unknown"]),
                    ]
                    for pb in PASS_BUCKETS
                ],
            ]
        ),
        "",
        "Pass 2+ origin:",
        *_align(
            [
                ["origin", "total", "majors+", "blocker", "major", "minor", "unknown"],
                *[
                    [
                        orig,
                        str(data["pass2plus_origin"][orig]["total"]),
                        str(data["pass2plus_origin"][orig]["majors_plus"]),
                        str(data["pass2plus_origin"][orig]["blocker"]),
                        str(data["pass2plus_origin"][orig]["major"]),
                        str(data["pass2plus_origin"][orig]["minor"]),
                        str(data["pass2plus_origin"][orig]["unknown"]),
                    ]
                    for orig in ORIGINS
                ],
            ]
        ),
        "",
        "Caught by:",
        *_align(
            [
                ["source", "total", "addressed", "wont_fix", "invalid", "unlabelled"],
                *[
                    [
                        src,
                        str(data["by_source"][src]["total"]),
                        str(data["by_source"][src]["ADDRESSED"]),
                        str(data["by_source"][src]["WONT_FIX"]),
                        str(data["by_source"][src]["INVALID"]),
                        str(data["by_source"][src][""]),
                    ]
                    for src in SOURCES
                ],
            ]
        ),
    ]
    return out


def report(gh: Gh, repo: str, since: dt.date, days: int, *, breakdown: bool = False) -> str:
    last = since + dt.timedelta(days=days - 1)
    data = collect(gh, repo, since, last)
    head = f"{repo} {since}..{last}: merged {data['merged']}"
    if not data["merged"]:
        if not breakdown:
            return head
        return "\n".join([head, *breakdown_lines(data)])
    lines = [
        head,
        *table(data["rows"]),
        f"reverts after no satisfied verdict {data['unmatched_reverts']}",
    ]
    if breakdown:
        lines.extend(breakdown_lines(data))
    return "\n".join(lines)


def main(argv: list[str] | None = None, gh: Gh = real_gh) -> int:
    parser = argparse.ArgumentParser(
        prog="verifier-metrics",
        description="Rejected-finding share, misses after a satisfied verdict and passes per landed PR, per verifier.",
    )
    parser.add_argument("repos", nargs="+", metavar="owner/repo")
    parser.add_argument(
        "--since", required=True, type=dt.date.fromisoformat, help="first day, YYYY-MM-DD"
    )
    parser.add_argument("--days", type=int, default=7, help="days in the period (default 7)")
    parser.add_argument(
        "--breakdown",
        action="store_true",
        help="append ROI, severity, pass-by-pass, pass-2+ origin and detection-source tables",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="emit structured JSON metrics per repo instead of plain text",
    )
    args = parser.parse_args(argv)
    code = 0
    if args.json:
        last = args.since + dt.timedelta(days=args.days - 1)
        payload: dict[str, Any] = {}
        for repo in args.repos:
            try:
                payload[repo] = {
                    "since": args.since.isoformat(),
                    "last": last.isoformat(),
                    **collect(gh, repo, args.since, last),
                }
            except RuntimeError as error:
                print(f"{repo}: error, {error}", file=sys.stderr)
                code = 1
        if payload:
            print(json.dumps(payload, indent=2, sort_keys=True))
        return code
    for repo in args.repos:
        try:
            print(report(gh, repo, args.since, args.days, breakdown=args.breakdown))
        except RuntimeError as error:
            print(f"{repo}: error, {error}", file=sys.stderr)
            code = 1
    return code


if __name__ == "__main__":
    sys.exit(main())
