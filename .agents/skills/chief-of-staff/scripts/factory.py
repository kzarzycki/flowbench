#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = ["pyyaml"]
# ///
"""Factory Dashboard: one page for what runs across the factory, kept fresh by this process alone (no LLM).

    uv run factory.py [--home <setup>]          # serve on dashboard.bind:dashboard.port (127.0.0.1:8765)
    uv run factory.py [--home <setup>] --once   # collect once, print the JSON
    uv run factory.py --check                   # offline self-check of the stage rules

The setup's cos.yml names the Omnigent `server`, the `board` and the `dashboard.*` keys: the repos and
their short names, older names and Omnigent project ids that map to them, words kept off the page, Prometheus
(optional) and the address it binds. A setup whose titles name private repos keeps the default 127.0.0.1.

Sources, each read-only: the Omnigent API (live sessions, the newest 1,000 with archived ones, hosts, question
cards, the circuit breaker's status, usage totals) every 60 s; GitHub GraphQL
(issues, PRs, checks, tags of dashboard.repos; about 12 points a repo) every 5 min while someone has the page open, hourly
otherwise; Prometheus (Omnigent's spend by attribute and per PR, burn rate, breaker events and rate limits, when
dashboard.prometheus is set) every 60 s; board.md's "Needs the owner" on each pass.
"""

import datetime as dt
import json
import os
import re
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import cos_values

# Set from the setup's values by configure(); the pack holds no repo, project or private word of its own.
SERVER, LINK, PROM, BOARD = "", "/c/", None, Path("board.md")
REPOS, PROJECTS, ALIASES = {}, {}, {}
PRIVATE = None  # words a setup keeps off the page (dashboard.redact)
STAGES = ["Idea", "Spec approved", "Building", "Verifying", "Queued", "Shipped"]
SPEC_OK = {"approved:spec", "spec:paths", "approved:plan"}
QUEUE_LABELS = {"queued", "loop:queued", "queue"}
GH_FAST, GH_SLOW, VIEWED = 300, 3600, 1800
WAKE = (
    threading.Event()
)  # a view of stale GitHub data wakes the collector instead of waiting for its next pass
# Token-looking strings never reach the page.
SECRET = re.compile(r"\b(gh[pousr]_|github_pat_|sk-|xox[bpa]-|eyJ|AKIA)[A-Za-z0-9_\-.]{8,}")


def configure(values):
    """Read the setup's `server`, `board` and `dashboard.*` values (cos.yml) into the module."""
    global SERVER, LINK, PROM, BOARD, REPOS, PROJECTS, ALIASES, PRIVATE
    SERVER = (values.get("server") or os.environ.get("RUNNER_SERVER_URL") or "").rstrip("/")
    PROM = (values.get("dashboard.prometheus") or "").rstrip("/") or None
    LINK, BOARD = SERVER + "/c/", values.path("board")
    REPOS, PROJECTS, ALIASES = (
        values.get("dashboard.repos"),
        values.get("dashboard.projects"),
        values.get("dashboard.aliases"),
    )
    words = values.get("dashboard.redact")
    PRIVATE = re.compile(r"\b(" + "|".join(words) + r")\b", re.IGNORECASE) if words else None


def address(values):
    """Where the page serves: `dashboard.bind` (127.0.0.1 unless the setup opens it) and `dashboard.port`."""
    return values.get("dashboard.bind"), values.get("dashboard.port")


def clean(text, n=160):
    t = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", text or "")
    t = SECRET.sub("[redacted]", " ".join(t.split()))
    t = PRIVATE.sub("[private]", t) if PRIVATE else t
    return t if len(t) <= n else t[: n - 1] + "…"


def ts(s):
    return dt.datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp() if s else 0


# ---- stage rules (pure; --check covers them) -----------------------------------------------------------
def pr_stage(pr, verifying=False):
    """Stage of an open or merged PR from what GitHub shows, plus the CI state and a hold flag."""
    labels = {l["name"] for l in pr["labels"]["nodes"]}
    roll = ((pr.get("commits") or {}).get("nodes") or [{}])[0].get("commit", {}).get(
        "statusCheckRollup"
    ) or {}
    checks = (roll.get("contexts") or {}).get("nodes") or []
    in_queue = any(
        c.get("name") == "Mergify Merge Queue" and c.get("status") in ("QUEUED", "IN_PROGRESS")
        for c in checks
    )
    ci = {
        "SUCCESS": "pass",
        "FAILURE": "fail",
        "ERROR": "fail",
        "PENDING": "running",
        "EXPECTED": "running",
    }.get(roll.get("state"), "none")
    if pr.get("mergedAt"):
        stage = "Shipped"
    elif (
        labels & QUEUE_LABELS
        or in_queue
        or "approved:merge" in labels
        or pr.get("reviewDecision") == "APPROVED"
    ):
        stage = "Queued"
    elif verifying or not pr.get("isDraft"):
        stage = "Verifying"
    else:
        stage = "Building"
    return stage, ci, "loop:hold" in labels


def issue_stage(issue, pr_stages):
    """An issue sits at its most advanced open PR's stage; without one, at its spec state."""
    linked = [
        pr_stages[n]
        for n in (p["number"] for p in issue["closedByPullRequestsReferences"]["nodes"])
        if n in pr_stages
    ]
    if linked:
        return max(linked, key=STAGES.index)
    return "Spec approved" if {l["name"] for l in issue["labels"]["nodes"]} & SPEC_OK else "Idea"


def roll_up(own, children):
    """An epic is as far along as its least advanced open story; with none open, its own stage."""
    return min(children, key=STAGES.index) if children else own


def next_step(children):
    """What an epic's open stories wait on before anyone can build them, e.g. '2 stories need a spec'."""
    idea, ready = children.count("Idea"), children.count("Spec approved")
    return " · ".join(
        ([f"{idea} {'story needs' if idea == 1 else 'stories need'} a spec"] if idea else [])
        + ([f"{ready} ready to build"] if ready else [])
    )


def epic_status(kids, done):
    """Whether anyone moves an epic: "Needs owner" when an open story waits on the owner, "Active" when one is being
    built, verified or landed or has a running session, "Waiting" when stories shipped but nobody works on the rest.
    None (show the stage) for an epic nothing has started. A sub-epic passes its own status up."""
    if any(k["needs_owner"] or k.get("status") == "Needs owner" for k in kids):
        return "Needs owner"
    if any(
        STAGES.index(k["stage"]) in (2, 3, 4)
        or k.get("status") == "Active"
        or any(s["status"] == "running" for s in k["sessions"])
        for k in kids
    ):
        return "Active"
    return "Waiting" if done or any(k.get("status") == "Waiting" for k in kids) else None


RECENT = 2 * 86400  # "recently completed": the last 48 h


# ---- GitHub ------------------------------------------------------------------------------------------------
# The newest 100 open issues, plus every open epic and approved spec however old (`tracked`): a repo with
# hundreds of open ideas would otherwise push a quiet epic or a backlog item off the page.
ISSUE = "number title url updatedAt issueFieldValues(first:5){nodes{... on IssueFieldTextValue{value field{... on IssueFieldText{name}}}}} labels(first:20){nodes{name}} parent{number} subIssuesSummary{total completed} closedByPullRequestsReferences(first:5, includeClosedPrs:false){nodes{number}}"
GQL = """query($o:String!,$n:String!,$q:String!){
 tracked: search(type:ISSUE, query:$q, first:100){ nodes{ ... on Issue{ @ISSUE@ } } }
 repository(owner:$o,name:$n){
 issues(states:OPEN, first:100, orderBy:{field:UPDATED_AT,direction:DESC}){ nodes{ @ISSUE@ } }
 open: pullRequests(states:OPEN, first:60, orderBy:{field:UPDATED_AT,direction:DESC}){ nodes{ number title url isDraft createdAt updatedAt reviewDecision comments(last:30){nodes{body}} labels(first:20){nodes{name}} closingIssuesReferences(first:5){nodes{number}} commits(last:1){nodes{commit{statusCheckRollup{state contexts(first:40){nodes{__typename ... on CheckRun{name status conclusion} ... on StatusContext{context state}}}}}}} } }
 done: issues(states:CLOSED, first:100, orderBy:{field:UPDATED_AT,direction:DESC}){ nodes{ number title url closedAt stateReason labels(first:20){nodes{name}} subIssuesSummary{total} } }
 merged: pullRequests(states:MERGED, first:100, orderBy:{field:UPDATED_AT,direction:DESC}){ nodes{ number title url mergedAt labels(first:5){nodes{name}} closingIssuesReferences(first:5){nodes{number}} } }
 refs(refPrefix:"refs/tags/", first:10, orderBy:{field:TAG_COMMIT_DATE,direction:DESC}){ nodes{ name target{ ... on Tag{tagger{date}} ... on Commit{committedDate} } } }
}}""".replace("@ISSUE@", ISSUE)


def gh_repo(full):
    o, n = full.split("/")
    q = f"repo:{full} is:issue is:open label:{','.join(sorted(SPEC_OK))},epic"
    out = subprocess.run(
        [
            "gh",
            "api",
            "graphql",
            "-f",
            "query=" + GQL,
            "-F",
            f"o={o}",
            "-F",
            f"n={n}",
            "-f",
            f"q={q}",
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )
    if out.returncode:
        raise RuntimeError(out.stderr.strip()[:200])
    data = json.loads(out.stdout)["data"]
    return {**data["repository"], "tracked": data["tracked"]}


SESSION_ID = re.compile(r"/c/([0-9a-f]{32})\b")


def lead_of(texts):
    """The lead session a GitHub record names: the issue's `Session` field, or a PR's last `Owner: <link>` comment,
    which engineering-loop's `loop.py claim` and `claim --pr` write in every environment, cloud VMs included."""
    ids = [m.group(1) for t in texts if (m := SESSION_ID.search(t or ""))]
    return ids[-1] if ids else None


def with_team(own, team):
    """The sessions on an item: those linked to it, then its lead and every session under the lead, once each."""
    seen = {s["id"] for s in own}
    return own + [s for s in team if s["id"] not in seen]


def shape_repo(full, r, sessions_by_pr, now):
    """One repo's PRs, issues (epics with their stories) and shipped items, each with its stage. `sessions_by_pr` maps
    (repo, number) to the sessions linked to an item and ("team", lead id) to a lead's session tree."""
    name, red = REPOS[full], (lambda t: clean(t, 140))
    prs, pr_stages, pr_sessions = [], {}, {}
    for p in r["open"]["nodes"]:
        owner = lead_of(
            c["body"]
            for c in p.get("comments", {}).get("nodes", [])
            if c["body"].startswith("Owner: ")
        )
        sess = with_team(
            sessions_by_pr.get((full, p["number"]), []), sessions_by_pr.get(("team", owner), [])
        )
        stage, ci, hold = pr_stage(
            p, any(s["role"] == "verifier" and s["status"] == "running" for s in sess)
        )
        pr_stages[p["number"]], pr_sessions[p["number"]] = stage, sess
        prs.append(
            {
                "number": p["number"],
                "title": red(p["title"]),
                "url": p["url"],
                "stage": stage,
                "ci": ci,
                "hold": hold,
                "draft": p["isDraft"],
                "age_h": round((now - ts(p["createdAt"])) / 3600, 1),
                "updated": p["updatedAt"],
                "issues": [i["number"] for i in p["closingIssuesReferences"]["nodes"]],
                "sessions": sess,
                "claim": claim(sess),
            }
        )
    issues = {}
    for i in r["issues"]["nodes"] + [t for t in (r.get("tracked") or {}).get("nodes", []) if t]:
        if i["number"] in issues:
            continue
        labels = [l["name"] for l in i["labels"]["nodes"]]
        issues[i["number"]] = {
            "number": i["number"],
            "title": red(i["title"]),
            "url": i["url"],
            "labels": labels,
            "epic": "epic" in labels or i["subIssuesSummary"]["total"] > 0,
            "parent": (i["parent"] or {}).get("number"),
            "stage": issue_stage(i, pr_stages),
            "progress": [i["subIssuesSummary"]["completed"], i["subIssuesSummary"]["total"]],
            "prs": [
                p["number"]
                for p in i["closedByPullRequestsReferences"]["nodes"]
                if p["number"] in pr_stages
            ],
            "needs_owner": "needs-owner" in labels,
            "updated": i["updatedAt"],
            "children": [],
            "sessions": with_team(
                sessions_by_pr.get(
                    (full, i["number"]), []
                ),  # issue and PR numbers share one sequence
                sessions_by_pr.get(
                    (
                        "team",
                        lead_of(
                            v.get("value")
                            for v in (i.get("issueFieldValues") or {}).get("nodes", [])
                            if (v.get("field") or {}).get("name") == "Session"
                        ),
                    ),
                    [],
                ),
            ),
        }
    for i in issues.values():
        if i["parent"] in issues:
            issues[i["parent"]]["children"].append(i["number"])
        for n in i["prs"]:  # the sessions on an issue's open PRs work on the issue too
            i["sessions"] = with_team(i["sessions"], pr_sessions[n])
        i["claim"] = claim(i["sessions"])
    settled = set()

    def settle(
        n, seen=()
    ):  # post-order, so a sub-epic is rolled up before its parent reads it; once each,
        i = issues[n]  # since a second pass would read the rolled-up stage as the epic's own
        if n in settled or n in seen:
            return i
        settled.add(n)
        own = {
            "stage": i["stage"],
            "needs_owner": i["needs_owner"],
            "sessions": i["sessions"],
        }  # the epic's own PR, label, sessions
        if i["children"]:
            kids = [settle(c, (*seen, n)) for c in i["children"]]
            stages = [k["stage"] for k in kids]
            i["stage"], i["next"] = roll_up(i["stage"], stages), next_step(stages)
            i["status"] = epic_status([own, *kids], i["progress"][0])
        elif i[
            "epic"
        ]:  # every story closed, or its open ones past the newest 100: shipped ones still count
            i["status"] = epic_status([own], i["progress"][0])
        return i

    for n in issues:
        settle(n)
    merged = [
        {
            "repo": name,
            "number": p["number"],
            "title": red(p["title"]),
            "url": p["url"],
            "at": p["mergedAt"],
        }
        for p in r["merged"]["nodes"]
        if now - ts(p["mergedAt"]) < RECENT
    ]
    completed = [
        {
            "repo": name,
            "number": i["number"],
            "title": red(i["title"]),
            "url": i["url"],
            "at": i["closedAt"],
            "epic": "epic" in [l["name"] for l in i["labels"]["nodes"]]
            or i["subIssuesSummary"]["total"] > 0,
        }
        for i in (r.get("done") or {}).get("nodes", [])
        if i["stateReason"] == "COMPLETED" and now - ts(i["closedAt"]) < RECENT
    ]
    tags = []
    for t in r["refs"]["nodes"]:
        at = (t["target"].get("tagger") or {}).get("date") or t["target"].get("committedDate")
        if at and now - ts(at) < 86400:
            tags.append(
                {
                    "repo": name,
                    "name": clean(t["name"], 80),
                    "at": at,
                    "url": f"https://github.com/{full}/releases/tag/{t['name']}",
                }
            )
    return {
        "repo": name,
        "full": full,
        "prs": prs,
        "issues": list(issues.values()),
        "merged": merged,
        "completed": completed,
        "tags": tags,
        "issues_capped": len(r["issues"]["nodes"]) >= 100,
    }


# ---- Omnigent ----------------------------------------------------------------------------------------------
def omnigent():
    from cos_page import OA  # the installed omnigent-agents client: token refresh and retries

    return OA.Omnigent(SERVER), OA._asks


def repo_of(s):
    if s.get("project_id") in PROJECTS:
        return PROJECTS[s["project_id"]]
    base = (s.get("workspace") or "").rstrip("/").rsplit("/", 1)[-1]
    name = next((n for n in [*REPOS.values(), *ALIASES] if n in base), None)
    return ALIASES.get(name, name)


def role_of(s):
    lab, t = (s.get("labels") or {}).get("omni.role"), (s.get("title") or "").lower()
    if lab in ("pm", "cos"):
        return "manager"
    if lab:
        return lab
    if "verif" in t:
        return "verifier"
    if re.search(r"\b(worker|finish\w*)\b|^(fix|build)\b", t):
        return "worker"
    return "lead" if re.search(r"\blead\b", t) else "other"


def pr_of(s, repo):
    """(owner/repo, number) a session works on: its omni.pr label, else a PR number in its title."""
    lab = (s.get("labels") or {}).get("omni.pr", "")
    m = re.match(r"([\w.-]+/[\w.-]+)#(\d+)$", lab)
    if m:
        return ALIASES.get(m.group(1), m.group(1)), int(m.group(2))
    title = s.get("title") or ""
    for m in re.finditer(r"([\w.-]+/)?([\w.-]+)#(\d+)\b", title):
        named = ALIASES.get(m.group(2), m.group(2))
        full = next(
            (f for f, n in REPOS.items() if n == named or f == (m.group(1) or "") + m.group(2)),
            None,
        )
        if full:
            return full, int(m.group(3))
    full = next((f for f, n in REPOS.items() if n == repo), None)
    m = full and re.search(r"(?:PR\s*#?|#)(\d{2,5})\b", s.get("title") or "")
    return (full, int(m.group(1))) if m else None


def items_of(s, repo):
    """Every (owner/repo, number) a session works on. Recorded first: its `inherit.work_items` label
    (space-separated refs, inherited from the session that started it), the PR Omnigent links to it, and its
    omni.pr label. ponytail: falls back to pr_of's title guess while sessions predate the label; drop the
    fallback once leads and the gatekeeper write it."""
    labels, found = s.get("labels") or {}, []
    refs = labels.get("inherit.work_items", "").split() + [labels.get("omni.pr", "")]
    if pr := s.get("pull_request"):
        refs.append(f"{pr.get('repository')}#{pr.get('number')}")
    for ref in refs:
        if m := re.match(r"([\w.-]+/[\w.-]+)#(\d+)$", ref):
            item = (ALIASES.get(m.group(1), m.group(1)), int(m.group(2)))
            if item not in found:
                found.append(item)
    return found or [p for p in [pr_of(s, repo)] if p]


def up_of(s):
    """The session that started this one: Omnigent's parent, else the creator its launcher recorded."""
    labels = s.get("labels") or {}
    up = (
        s.get("parent_session_id")
        or labels.get("omnigent.created_by_session_id")
        or labels.get("omni.created_by")
    )
    return up if up != s["id"] else None


def claim(sessions):
    """Who holds an item: claimed while a live session works on it, orphaned when only archived ones did, else
    unclaimed."""
    if any(s["status"] != "archived" for s in sessions):
        return "claimed"
    return "orphaned" if sessions else "unclaimed"


def collect_omnigent(og, asks, now):
    sessions = og.call("GET", "/v1/sessions?kind=any&include_archived=false&limit=1000")["data"]
    live = {s["id"] for s in sessions}
    try:  # the newest 1000 with archived ones (about 3 days): who last worked on an item whose sessions ended
        recent = og.call("GET", "/v1/sessions?kind=any&include_archived=true&limit=1000")["data"]
    except Exception as e:  # noqa: BLE001 — live sessions still fill the page; only orphan detection waits
        print("archived", str(e)[:80], file=sys.stderr)
        recent = []
    ended = [s for s in recent if s["id"] not in live and s.get("archived")]
    hosts = og.call("GET", "/v1/hosts")["hosts"]
    hname = {h["host_id"]: h["name"] for h in hosts}
    rows, cards, by_pr, gone = [], [], {}, []
    for s in sessions + ended:
        labels = s.get("labels") or {}
        repo = repo_of(s)
        items = items_of(s, repo)
        row = {
            "id": s["id"],
            "link": LINK + s["id"],
            "title": clean(s.get("title") or "(untitled)", 100),
            "repo": repo,
            "role": role_of(s),
            "status": "archived" if s["id"] not in live else s.get("status"),
            "parent": up_of(s),
            "items": [f"{full}#{n}" for full, n in items],
            "harness": s.get("harness"),
            "host": hname.get(s.get("host_id"), "?"),
            "updated": s.get("updated_at"),
            "created": s.get("created_at"),
            "line": clean(labels.get("status.line", ""), 140),
            "mine": not (
                labels.get("omni.created_by")
                or labels.get("omnigent.created_by_session_id")
                or labels.get("omnigent.scheduled_task_origin")
            ),
            "scheduled": bool(labels.get("omnigent.scheduled_task_origin")),
            "cards": s.get("pending_elicitations_count") or 0,
            "model": None,
        }
        if row["status"] == "running" or (row["cards"] and row["status"] != "archived"):
            try:
                d = og.info(s["id"])
                row["model"] = d.get("llm_model") or d.get("model_override")
                for e in d.get("pending_elicitations") or []:
                    cards.append(
                        {
                            "session": s["id"],
                            "link": row["link"],
                            "title": row["title"],
                            "repo": repo,
                            "ask": clean(re.sub(r"^\w+: ", "", asks(e)), 220),
                            "source": "inbox",
                        }
                    )
            except Exception as e:  # noqa: BLE001 — one unreadable session must not stop the page
                print("info", s["id"][:8], str(e)[:80], file=sys.stderr)
        for item in items:
            by_pr.setdefault(item, []).append(
                {k: row[k] for k in ("id", "link", "role", "status", "title")}
            )
        (gone if row["status"] == "archived" else rows).append(row)
    hosts_out = [
        {
            "name": h["name"],
            "status": h.get("status"),
            "running": sum(1 for r in rows if r["host"] == h["name"] and r["status"] == "running"),
        }
        for h in hosts
    ]
    by_pr.update(teams(sessions + ended, rows + gone))
    return rows, cards, by_pr, hosts_out


def teams(sessions, rows):
    """("team", id) -> that session as lead, then every session started under it (its parent or its creator), so a
    worker or verifier shows wherever its lead's GitHub record puts the lead."""
    under, row = {}, {r["id"]: r for r in rows}
    for s in sessions:
        if up := up_of(s):
            under.setdefault(up, []).append(s["id"])
    pick = lambda r, role=None: {
        "id": r["id"],
        "link": r["link"],
        "role": role or r["role"],
        "status": r["status"],
        "title": r["title"],
    }
    out = {}
    for lead in (
        set(row) | set(under)
    ):  # a lead older than the archived sessions read is not in rows, but its live workers still are
        team = (
            [pick(row[lead], "lead" if row[lead]["role"] == "other" else None)]
            if lead in row
            else []
        )
        todo, seen = list(under.get(lead, [])), {lead}
        while todo:
            n = todo.pop(0)
            if n in seen or n not in row:
                continue
            seen.add(n)
            team.append(pick(row[n]))
            todo += under.get(n, [])
        out[("team", lead)] = team
    return out


def board_needs():
    """The board's "Needs the owner" bullets, 🔴 first."""
    if not BOARD.exists():
        return []
    m = re.search(
        r"^## Needs the owner\n(.*?)(?=^## |\Z)", BOARD.read_text(), re.DOTALL | re.MULTILINE
    )
    out = []
    for line in (m.group(1) if m else "").splitlines():
        if line.startswith("- "):
            red = "🔴" in line[:6]
            text = re.sub(r"^- [🔴🟡🟢]?\s*", "", line)
            out.append(
                {"source": "board", "urgent": red, "ask": clean(text.replace("**", ""), 260)}
            )
    return sorted(out, key=lambda c: not c["urgent"])


# ---- Prometheus --------------------------------------------------------------------------------------------
# The attributes Omnigent's usage metrics carry, as the page names them.
ATTRS = {
    "harness": "omnigent_harness",
    "model": "model",
    "host": "omnigent_host_name",
    "project": "omnigent_project_name",
    "role": "omnigent_role",
}
REF = re.compile(r"[\w.-]+/[\w.-]+#\d+$")


def prom(expr):
    url = f"{PROM}/query?" + urllib.parse.urlencode({"query": expr})
    with urllib.request.urlopen(url, timeout=15) as r:
        return [(s["metric"], float(s["value"][1])) for s in json.load(r)["data"]["result"]]


def spend():
    """Omnigent's spend from Prometheus: cost and tokens per harness, model, host, project and role (24 h and 7 d),
    cost per PR (7 d), burn rate per harness now, circuit-breaker events (24 h) and rate-limit use. None with no
    `dashboard.prometheus` or when it is not reachable."""
    if not PROM:
        return None
    by, keys = ",".join(ATTRS.values()), tuple(ATTRS.values())
    try:
        rows = {}
        for key, expr in (
            ("cost", f"sum by ({by})(increase(omnigent_usage_cost_USD_total[24h]))"),
            ("tokens", f"sum by ({by})(increase(omnigent_usage_tokens_total[24h]))"),
            ("cost7d", f"sum by ({by})(increase(omnigent_usage_cost_USD_total[7d]))"),
        ):
            for m, v in prom(expr):
                row = rows.setdefault(
                    tuple(m.get(k, "?") for k in keys), {"cost": 0, "tokens": 0, "cost7d": 0}
                )
                row[key] = round(v, 4)
        burn = {}
        for (
            key,
            expr,
        ) in (  # per harness: the last 15 minutes of spend; "all": the breaker's own gauges
            ("usd_min", "sum by (omnigent_harness)(rate(omnigent_usage_cost_USD_total[15m]))*60"),
            ("tok_min", "sum by (omnigent_harness)(rate(omnigent_usage_tokens_total[15m]))*60"),
            ("usd_min", 'omnigent_burn_rate_cost_per_minute_USD_per_min{scope="user"}'),
            (
                "tok_min",
                'omnigent_burn_rate_tokens_per_minute_per_min{scope="user",token_mode="weighted"}',
            ),
            (
                "raw_min",
                'omnigent_burn_rate_tokens_per_minute_per_min{scope="user",token_mode="raw"}',
            ),
            (
                "top_session_usd_min",
                'max by (omnigent_harness)(omnigent_burn_rate_cost_per_minute_USD_per_min{scope="session"})',
            ),
        ):
            for m, v in prom(expr):
                burn.setdefault(m.get("omnigent_harness", "?"), {})[key] = round(v, 4)
        prs = {}
        for m, v in prom("sum by (omnigent_pr)(increase(omnigent_usage_cost_USD_total[7d])) > 0"):
            # ponytail: a session on several PRs splits its cost evenly, and Omnigent truncates long lists, whose
            # cut-off last ref is dropped; exact per-PR cost needs Omnigent to emit one series per PR
            refs = [x for x in m.get("omnigent_pr", "").split(",") if REF.match(x)]
            for ref in refs:
                ref = ALIASES.get(ref.split("#")[0], ref.split("#")[0]) + "#" + ref.split("#")[1]
                prs[ref] = round(prs.get(ref, 0) + v / len(refs), 4)
        events = [
            {
                "action": m.get("action"),
                "scope": m.get("scope"),
                "signal": m.get("signal"),
                "n": round(v),
            }
            for m, v in prom(
                "sum by (action,scope,signal)(increase(omnigent_circuit_breaker_events_total[24h]))"
            )
            if round(v)
        ]
        limits = [
            {
                "labels": {
                    k: x
                    for k, x in m.items()
                    if k.startswith(("omnigent_", "model", "window", "limit"))
                },
                "used": round(v, 1),
            }
            for m, v in prom("omnigent_rate_limit_used_percent")
        ]
    except (OSError, ValueError, KeyError, IndexError):
        return None
    return {
        "attrs": list(ATTRS),
        "rows": [{**dict(zip(ATTRS, k)), **v} for k, v in rows.items()],
        "burn": [{"harness": h, **v} for h, v in sorted(burn.items())],
        "prs": prs,
        "events": events,
        "limits": limits,
    }


def limits(og, errors):
    """The circuit breaker's mode, thresholds, trips and snoozes, and today's, 7 days' and 30 days' cost, from
    Omnigent itself. Each keeps its last good value, with its error shown, when its call fails."""
    out = {}
    for key, path in (("breaker", "/v1/circuit-breaker/status"), ("usage", "/v1/usage")):
        try:
            got = og.call("GET", path)
            out[key] = (
                {
                    k: round(got.get(k) or 0, 2)
                    for k in ("cost_today", "cost_last_7d", "cost_last_30d")
                }
                if key == "usage"
                else got
            )
        except Exception as e:  # noqa: BLE001 — the rest of the page does not wait on either
            errors[key], out[key] = clean(str(e), 200), STATE.get(key)
    return out


# ---- the loop ----------------------------------------------------------------------------------------------
STATE = {"asof": None, "errors": {}}
LOCK = threading.Lock()
LAST_VIEW = [0.0]
LAST_BY_PR = [{}]


def collect(og, asks, gh_cache, now):
    errors = {}
    try:
        sessions, cards, by_pr, hosts = collect_omnigent(og, asks, now)
    except Exception as e:  # noqa: BLE001 — keep the last good Omnigent view, cards and PR links included
        errors["omnigent"] = clean(str(e), 200)
        sessions, hosts = STATE.get("sessions", []), STATE.get("hosts", [])
        cards, by_pr = [n for n in STATE.get("needs", []) if n["source"] == "inbox"], LAST_BY_PR[0]
    LAST_BY_PR[0] = by_pr
    guard = limits(og, errors)
    due = now - gh_cache.get("at", 0) >= (GH_FAST if now - LAST_VIEW[0] < VIEWED else GH_SLOW)
    if due:  # stamped even when a repo fails: a failing repo is retried on the normal cadence, not every pass
        gh_cache["at"], gh_cache["errors"] = now, {}
        for full in REPOS:
            try:
                gh_cache[full] = gh_repo(full)
            except Exception as e:  # noqa: BLE001 — that repo keeps its last good data and shows its error until it next succeeds
                gh_cache["errors"][f"github {full}"] = clean(str(e), 200)
    errors.update(gh_cache.get("errors", {}))
    repos = [shape_repo(f, gh_cache[f], by_pr, now) for f in REPOS if f in gh_cache]
    money = spend()
    for r in repos:  # each PR's cost, from the sessions Omnigent links to it
        for p in r["prs"]:
            p["cost"] = (money or {}).get("prs", {}).get(f"{r['full']}#{p['number']}")
    return {
        "asof": now,
        "github_asof": gh_cache.get("at"),
        "server": SERVER,
        "stages": STAGES,
        "needs": cards + board_needs(),
        "sessions": sessions,
        "hosts": hosts,
        "spend": money,
        "prometheus": bool(PROM),  # unset: the page shows no Prometheus panels at all
        **guard,
        "repos": repos,
        "errors": errors,
    }


def loop(interval=60):
    client, gh_cache = None, {}
    while True:
        try:
            client = (
                client or omnigent()
            )  # retried each pass: a missing login must show, not kill the thread
            snap = collect(*client, gh_cache, time.time())
            with LOCK:
                STATE.clear()
                STATE.update(snap)
        except Exception as e:  # noqa: BLE001 — keep serving the last good snapshot, and say why it is stale
            print("collect", e, file=sys.stderr)
            with LOCK:
                STATE.setdefault("errors", {})["collector"] = clean(str(e), 200)
        WAKE.wait(interval)
        WAKE.clear()


def route(raw):
    """What a request path serves: "data", "page" or None (404); GET and HEAD share it."""
    path = urllib.parse.urlsplit(raw).path.rstrip("/") or "/"
    last = path.rsplit("/", 1)[-1]
    return (
        "data"
        if last == "data.json"
        else "page"
        if last == "index.html" or "." not in last
        else None
    )


class Page(BaseHTTPRequestHandler):
    def do_GET(self):
        what = route(self.path)
        if what == "data":
            now = LAST_VIEW[0] = time.time()
            with LOCK:
                if (
                    now - (STATE.get("github_asof") or 0) >= GH_FAST
                ):  # opened after a quiet spell: refresh now
                    WAKE.set()
                body, kind = json.dumps(STATE, separators=(",", ":")).encode(), "application/json"
        elif what == "page":
            body, kind = (HERE / "factory.html").read_bytes(), "text/html; charset=utf-8"
        else:
            return self.send_error(404)
        self.send_response(200)
        self.send_header("Content-Type", kind)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_HEAD(self):
        self.send_response(404 if route(self.path) is None else 200)
        self.end_headers()

    def log_message(self, *a):
        pass


def check():
    assert (
        "search(type:ISSUE," in GQL and GQL.count("closedByPullRequestsReferences") == 2
    )  # both issue lists ask the issue fields
    configure(
        cos_values.Values(
            {
                "server": "https://agents.example.invalid",
                "dashboard.repos": {
                    "owner-a/app": "app",
                    "owner-a/skills": "skills",
                    "owner-b/product": "product",
                    "owner-a/infra": "infra",
                },
                "dashboard.aliases": {"old": "product", "owner-c/old": "owner-b/product"},
                "dashboard.redact": ["secretplan\\w*"],
            },
            None,
            HERE,
        )
    )
    assert (
        clean("ship secretplan_v2 now") == "ship [private] now" and spend() is None
    )  # no Prometheus configured
    pr = lambda **k: {
        "labels": {"nodes": [{"name": n} for n in k.pop("labels", [])]},
        "isDraft": True,
        **k,
    }
    assert pr_stage(pr())[0] == "Building"
    assert [
        route(p) for p in ("/factory/", "/factory/index.html", "/factory/data.json", "/x.css")
    ] == ["page", "page", "data", None]
    assert pr_stage(pr(isDraft=False))[0] == "Verifying"
    assert pr_stage(pr(), verifying=True)[0] == "Verifying"
    assert pr_stage(pr(labels=["loop:queued"]))[0] == "Queued"
    assert pr_stage(pr(labels=["loop:hold"]))[2] is True
    assert pr_stage(pr(mergedAt="2026-01-01T00:00:00Z"))[0] == "Shipped"
    roll = {
        "nodes": [
            {
                "commit": {
                    "statusCheckRollup": {
                        "state": "FAILURE",
                        "contexts": {
                            "nodes": [{"name": "Mergify Merge Queue", "status": "QUEUED"}]
                        },
                    }
                }
            }
        ]
    }
    assert pr_stage(pr(commits=roll)) == ("Queued", "fail", False)
    iss = lambda labels=(), prs=(): {
        "labels": {"nodes": [{"name": n} for n in labels]},
        "closedByPullRequestsReferences": {"nodes": [{"number": n} for n in prs]},
    }
    assert issue_stage(iss(), {}) == "Idea"
    assert issue_stage(iss(["approved:spec"]), {}) == "Spec approved"
    assert issue_stage(iss(["approved:spec"], [1, 2]), {1: "Building", 2: "Queued"}) == "Queued"
    assert (
        roll_up("Spec approved", ["Queued", "Building"]) == "Building"
        and roll_up("Idea", []) == "Idea"
    )
    assert (
        next_step(["Idea", "Idea", "Spec approved", "Building"])
        == "2 stories need a spec · 1 ready to build"
    )
    assert next_step(["Idea"]) == "1 story needs a spec" and next_step(["Building"]) == ""
    assert clean("secretplan spx ghp_abcdefghijkl") == "[private] spx [redacted]"
    assert pr_of({"labels": {"omni.pr": "owner-c/old#12"}}, None) == ("owner-b/product", 12)
    assert items_of(
        {
            "title": "Build app#1",
            "labels": {"inherit.work_items": "owner-a/app#7 owner-c/old#3"},
            "pull_request": {"repository": "owner-a/app", "number": 9},
        },
        None,
    ) == [("owner-a/app", 7), ("owner-b/product", 3), ("owner-a/app", 9)]
    assert items_of({"title": "Build app#1", "labels": {}}, None) == [("owner-a/app", 1)]
    assert items_of(
        {
            "title": "x",
            "labels": {
                "omni.pr": "owner-c/old#4",
                "inherit.work_items": "owner-b/product#3 owner-c/old#3",
            },
            "pull_request": {"repository": "owner-a/app", "number": 9},
        },
        None,
    ) == [
        ("owner-b/product", 3),
        ("owner-b/product", 4),
        ("owner-a/app", 9),
    ]  # omni.pr read beside a PR link; alias and canonical are one item
    assert items_of({"title": "no number", "labels": {}}, None) == []
    assert pr_of({"title": "verify PR 1611", "labels": {}}, "skills") == ("owner-a/skills", 1611)
    assert (
        role_of({"title": "w1 worker", "labels": {}}) == "worker"
        and role_of({"labels": {"omni.role": "pm"}}) == "manager"
    )
    assert roll_up("Idea", [roll_up("Spec approved", ["Spec approved"])]) == "Spec approved"
    assert pr_of({"title": "Build skills#2493 x", "labels": {}}, "app") == ("owner-a/skills", 2493)
    assert pr_of({"title": "Build app#2389", "labels": {}}, None) == ("owner-a/app", 2389)
    i = lambda n, **k: {
        "number": n,
        "title": "t",
        "url": "u",
        "updatedAt": None,
        "labels": {"nodes": []},
        "parent": None,
        "subIssuesSummary": {"total": 0, "completed": 0},
        "closedByPullRequestsReferences": {"nodes": []},
        **k,
    }
    k = lambda stage, run=False, owner=False, status=None: {
        "stage": stage,
        "needs_owner": owner,
        "status": status,
        "sessions": [{"status": "running" if run else "idle"}],
    }
    assert (
        epic_status([k("Idea"), k("Idea")], 2) == "Waiting" and epic_status([k("Idea")], 0) is None
    )
    assert (
        epic_status([k("Idea"), k("Building")], 2) == "Active"
        and epic_status([k("Idea", run=True)], 0) == "Active"
    )
    assert epic_status([k("Building"), k("Idea", owner=True)], 1) == "Needs owner"
    assert (
        epic_status([k("Idea", status="Active")], 0) == "Active"
        and epic_status([k("Idea", status="Waiting")], 0) == "Waiting"
    )
    assert [
        c["number"]
        for c in shape_repo(
            "owner-a/infra",
            {
                "open": {"nodes": []},
                "merged": {"nodes": []},
                "refs": {"nodes": []},
                "issues": {"nodes": []},
                "done": {
                    "nodes": [
                        {
                            "number": n,
                            "title": "t",
                            "url": "u",
                            "closedAt": at,
                            "stateReason": why,
                            "labels": {"nodes": []},
                            "subIssuesSummary": {"total": 0},
                        }
                        for n, at, why in (
                            (1, "1970-01-02T00:00:00Z", "COMPLETED"),
                            (2, "1970-01-02T00:00:00Z", "NOT_PLANNED"),
                            (3, "1970-01-01T00:00:00Z", "COMPLETED"),
                        )
                    ]
                },
            },
            {},
            2 * 86400 + 3600,
        )["completed"]
    ] == [1]  # completed in 48 h; not planned and older are left out
    r = {
        "open": {"nodes": []},
        "merged": {"nodes": []},
        "refs": {"nodes": []},
        "issues": {"nodes": [i(1)]},
        "tracked": {"nodes": [i(1), i(2, labels={"nodes": [{"name": "epic"}]}), {}]},
    }  # an old epic the newest 100 missed
    shaped = shape_repo("owner-a/infra", r, {}, 0)["issues"]
    assert [(x["number"], x["epic"]) for x in shaped] == [(1, False), (2, True)]
    lead, worker = "a" * 32, "b" * 32
    t = teams(
        [
            {"id": lead, "labels": {}},
            {
                "id": worker,
                "parent_session_id": None,
                "labels": {"omnigent.created_by_session_id": lead},
            },
            {"id": "c" * 32, "labels": {"omni.created_by": worker}},
        ],
        [
            {"id": x, "link": x, "role": r, "status": "idle", "title": x}
            for x, r in ((lead, "other"), (worker, "worker"), ("c" * 32, "verifier"))
        ],
    )
    assert [(s["id"][0], s["role"]) for s in t[("team", lead)]] == [
        ("a", "lead"),
        ("b", "worker"),
        ("c", "verifier"),
    ]
    assert (
        lead_of(["Owner: https://h/c/" + "d" * 32, "Owner: https://h/c/" + lead]) == lead
        and lead_of(["x"]) is None
    )
    assert [s["id"] for s in with_team([{"id": worker}], t[("team", lead)])] == [
        worker,
        lead,
        "c" * 32,
    ]
    gone = teams(
        [
            {"id": worker, "parent_session_id": "e" * 32},
            {"id": lead, "parent_session_id": worker},
            {"id": "e" * 32, "parent_session_id": lead},
        ],
        [
            {"id": x, "link": x, "role": "worker", "status": "idle", "title": x}
            for x in (worker, lead)
        ],
    )
    assert [s["id"] for s in gone[("team", "e" * 32)]] == [
        worker,
        lead,
    ]  # archived lead keeps its live team; the cycle ends
    shaped = shape_repo(
        "owner-a/skills",
        {
            **r,
            "issues": {
                "nodes": [
                    i(
                        9,
                        issueFieldValues={
                            "nodes": [
                                {"value": "https://h/c/" + lead, "field": {"name": "Session"}},
                                {"value": "https://h/c/" + worker, "field": {"name": "Notes"}},
                            ]
                        },
                    )
                ]
            },
            "open": {
                "nodes": [
                    {
                        "number": 5,
                        "title": "t",
                        "url": "u",
                        "isDraft": True,
                        "createdAt": "2026-01-01T00:00:00Z",
                        "updatedAt": None,
                        "reviewDecision": None,
                        "labels": {"nodes": []},
                        "closingIssuesReferences": {"nodes": []},
                        "commits": {"nodes": []},
                        "comments": {
                            "nodes": [
                                {"body": "Owner: https://h/c/" + lead},
                                {"body": "see https://h/c/" + worker},
                            ]
                        },
                    }
                ]
            },
        },
        {**t, **gone},
        0,
    )
    assert [s["id"] for x in shaped["issues"] if x["number"] == 9 for s in x["sessions"]][:1] == [
        lead
    ]  # Session field only
    assert [s["id"] for p in shaped["prs"] for s in p["sessions"]][:1] == [
        lead
    ]  # the Owner: comment, not any link
    assert (
        "issueFieldValues" in ISSUE and "comments(last:30)" in GQL
    )  # the records reach the collector
    loop_ = teams(
        [{"id": lead, "parent_session_id": worker}, {"id": worker, "parent_session_id": lead}],
        [
            {"id": x, "link": x, "role": "worker", "status": "idle", "title": x}
            for x in (lead, worker)
        ],
    )
    assert [s["id"] for s in loop_[("team", lead)]] == [
        lead,
        worker,
    ]  # a cycle among live sessions ends

    class Og:
        def call(self, method, path):
            return (
                {
                    "data": [
                        {"id": lead, "labels": {}, "title": "x"},
                        {"id": worker, "parent_session_id": lead, "labels": {}, "title": "y"},
                    ]
                }
                if path.startswith("/v1/sessions")
                else {"hosts": []}
            )

    assert [s["id"] for s in collect_omnigent(Og(), str, 0)[2][("team", lead)]] == [lead, worker]
    r["issues"]["nodes"].append(
        i(3, parent={"number": 2})
    )  # an open story under the epic: settle() names its next step
    epic = next(x for x in shape_repo("owner-a/infra", r, {}, 0)["issues"] if x["number"] == 2)
    assert (epic["stage"], epic["next"]) == ("Idea", "1 story needs a spec")
    assert (
        "done: issues(states:CLOSED, first:100" in GQL
        and "merged: pullRequests(states:MERGED, first:100" in GQL
    )  # 48 h on a busy repo
    assert epic_status([k("Verifying")], 0) == epic_status([k("Queued")], 0) == "Active"
    assert epic_status([k("Idea", status="Needs owner")], 0) == "Needs owner"
    # settle() wires the status onto epics and passes a sub-epic's up; an epic with only shipped stories reads Waiting
    tree = {
        **r,
        "issues": {
            "nodes": [
                i(
                    10,
                    labels={"nodes": [{"name": "epic"}]},
                    subIssuesSummary={"total": 3, "completed": 1},
                ),
                i(11, parent={"number": 10}, labels={"nodes": [{"name": "epic"}]}),
                i(12, parent={"number": 11}, labels={"nodes": [{"name": "needs-owner"}]}),
                i(
                    13,
                    labels={"nodes": [{"name": "epic"}]},
                    subIssuesSummary={"total": 2, "completed": 2},
                ),
            ]
        },
    }
    st = {x["number"]: x.get("status") for x in shape_repo("owner-a/infra", tree, {}, 0)["issues"]}
    assert (st[10], st[11], st[13]) == ("Needs owner", "Needs owner", "Waiting")
    done_epic = lambda n, **x: i(n, subIssuesSummary={"total": 2, "completed": 2}, **x)
    st = {
        x["number"]: x.get("status")
        for x in shape_repo(
            "owner-a/infra",
            {
                **r,
                "issues": {
                    "nodes": [
                        done_epic(
                            20, labels={"nodes": [{"name": "epic"}, {"name": "needs-owner"}]}
                        ),
                        done_epic(21, labels={"nodes": [{"name": "epic"}]}),
                        i(
                            22,
                            labels={"nodes": [{"name": "epic"}]},
                            subIssuesSummary={"total": 2, "completed": 1},
                        ),
                        i(23, parent={"number": 22}),
                    ]
                },
            },
            {
                ("owner-a/infra", 21): [{"id": "x", "status": "running"}],
                ("owner-a/infra", 22): [{"id": "y", "status": "running"}],
            },
            0,
        )["issues"]
    }
    assert (st[20], st[21], st[22]) == (
        "Needs owner",
        "Active",
        "Active",
    )  # the epic's own label and sessions count, with or without open stories
    pr5 = {
        "number": 5,
        "title": "t",
        "url": "u",
        "isDraft": True,
        "createdAt": "1970-01-01T00:00:00Z",
        "updatedAt": None,
        "reviewDecision": None,
        "labels": {"nodes": []},
        "closingIssuesReferences": {"nodes": []},
        "commits": {"nodes": []},
        "comments": {"nodes": []},
    }
    closes5 = {"closedByPullRequestsReferences": {"nodes": [{"number": 5}]}}
    st = {
        x["number"]: (x["stage"], x.get("status"))
        for x in shape_repo(
            "owner-a/infra",
            {
                **r,
                "open": {"nodes": [pr5]},
                "issues": {
                    "nodes": [
                        done_epic(40, labels={"nodes": [{"name": "epic"}]}, **closes5),
                        i(30, labels={"nodes": [{"name": "epic"}]}),
                        i(
                            31,
                            parent={"number": 30},
                            labels={"nodes": [{"name": "epic"}]},
                            **closes5,
                        ),
                        i(32, parent={"number": 31}),
                    ]
                },
            },
            {},
            0,
        )["issues"]
    }
    assert (
        st[40][1] == "Active" and st[31] == ("Idea", "Active") and st[30][1] == "Active"
    )  # the epic's own open PR; settled once, not clobbered
    old = lambda h: {
        "number": h,
        "title": "t",
        "url": "u",
        "mergedAt": f"1970-01-0{1 + h // 24}T{h % 24:02d}:00:00Z",
        "labels": {"nodes": []},
        "closingIssuesReferences": {"nodes": []},
    }
    shaped = shape_repo(
        "owner-a/infra",
        {
            **r,
            "merged": {"nodes": [old(0), old(20)]},
            "done": {
                "nodes": [
                    {
                        "number": 5,
                        "title": "t",
                        "url": "u",
                        "closedAt": "1970-01-02T00:00:00Z",
                        "stateReason": "COMPLETED",
                        "labels": {"nodes": [{"name": "epic"}]},
                        "subIssuesSummary": {"total": 1},
                    }
                ]
            },
        },
        {},
        2 * 86400 + 3600,
    )
    assert [p["number"] for p in shaped["merged"]] == [20] and shaped["completed"][0][
        "epic"
    ]  # 48 h, not 24 h
    print("ok")


def main(argv=None):
    import argparse

    p = argparse.ArgumentParser(
        description="Factory Dashboard: serve the page, collect once, or run the offline self-check."
    )
    p.add_argument("--file", help="the values file (default: $COS_VALUES, else cos.yml in --home)")
    p.add_argument("--home", help="the setup's home folder (default: the current folder)")
    p.add_argument("--once", action="store_true", help="collect once and print the JSON")
    p.add_argument("--check", action="store_true", help="offline self-check of the stage rules")
    a = p.parse_args(argv)
    if a.check:
        return check()
    try:
        values = cos_values.load(a.file, home=a.home)
    except cos_values.ValuesError as e:
        sys.exit(f"error: {e}")
    configure(values)
    if not SERVER or not REPOS:
        sys.exit("factory.py needs `server` and `dashboard.repos` in the setup's cos.yml")
    # a missing omnigent-agents skill exits here with its message, not later inside the collector thread,
    # where the SystemExit would end the thread silently and leave an empty page
    import cos_page  # noqa: F401

    if a.once:
        og, asks = omnigent()
        print(json.dumps(collect(og, asks, {}, time.time()), indent=1))
        return
    threading.Thread(target=loop, daemon=True).start()
    addr = address(values)
    print(f"factory dashboard on http://{addr[0]}:{addr[1]}", file=sys.stderr)
    ThreadingHTTPServer(addr, Page).serve_forever()


if __name__ == "__main__":
    main()
