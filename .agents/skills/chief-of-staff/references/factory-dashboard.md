# Factory Dashboard

One page for what runs across the factory: what needs the owner, the owner's own threads, every repo's epics and PRs with their stage and who holds them, the claim gaps, the backlog, what was completed in the last 48 h, the session tree, spend and the circuit breaker, and which sessions and hosts are busy. `factory.py` collects and serves it, so nothing but that process keeps it fresh: no agent, no LLM tokens.

    uv run scripts/factory.py --home <setup>           # serve on dashboard.bind:dashboard.port
    uv run scripts/factory.py --home <setup> --once    # collect once, print the JSON
    uv run scripts/factory.py --check                  # offline self-check of the stage rules

## Values

The setup's `cos.yml` configures it, so every setup runs the same page:

| Key | What |
|---|---|
| `server` | the Omnigent server; else the session's own (`RUNNER_SERVER_URL`) |
| `board` | the board whose "Needs the owner" bullets the page shows |
| `dashboard.repos` | `owner/name: short-name` of each repo on the page; required |
| `dashboard.aliases` | older repo names: a workspace folder name maps to a short name (`old: app`), an `owner/name` to an `owner/name` (`me/old: me/app`) |
| `dashboard.projects` | Omnigent project ids and the repo name of each |
| `dashboard.redact` | words (regular expressions) shown as `[private]` in every title |
| `dashboard.prometheus` | Prometheus API URL for the spend tables; unset: no Prometheus calls and no such tables |
| `dashboard.bind`, `dashboard.port` | where it serves, `127.0.0.1:8765` by default; a setup whose titles name private repos keeps 127.0.0.1 |

## Sources

| Source | What | How often |
|---|---|---|
| Omnigent API (`server`) | live sessions, the newest 1,000 sessions with archived ones (about 3 days), hosts, open question cards, `/v1/circuit-breaker/status`, `/v1/usage` | every 60 s |
| GitHub GraphQL (`gh`) | issues, PRs, checks, tags of `dashboard.repos`: the newest 100 open issues plus every open epic and approved spec, however old. About 12 points a repo each refresh, of GitHub's 5,000 an hour | every 5 min while the page was opened in the last 30 min, hourly otherwise; opening the page with GitHub data older than 5 min refreshes it at once |
| Prometheus (`dashboard.prometheus`) | Omnigent's `omnigent_usage_*`: cost and tokens by harness, model, host, project and role (24 h, 7 d) and cost per PR (7 d); burn rate per harness (15 min) and the breaker's own gauges; breaker events (24 h); `omnigent_rate_limit_used_percent` | every 60 s when set, skipped when unreachable |
| the board (`board`) | the board's "Needs the owner" bullets | every 60 s |

The Omnigent client is the installed `omnigent-agents` skill's `omnigent_agent.py`, so the collector needs an `omnigent login` on its host. `gh` needs a login too.

## Stages

Each item's stage comes from what GitHub shows, so nobody keeps a label up to date:

- **Idea**: an open issue without an approved spec.
- **Spec approved**: `approved:spec`, `spec:paths` or `approved:plan`, and no open PR yet. These form the backlog.
- **Building**: a draft PR.
- **Verifying**: a PR out of draft, or a verifier session running on it.
- **Queued**: `queued`/`loop:queued`, `approved:merge`, an approving review, or Mergify's merge-queue check in progress.
- **Shipped**: merged. *Recently completed* lists the stories closed as completed and the PRs merged in the last 48 h, newest first.

An issue takes the stage of its most advanced open PR. An epic takes the stage of its least advanced open story. An epic someone has started shows whether anyone moves it instead: **Needs owner** when an open story carries `needs-owner`, **Active** when an open story is building, verifying or queued or has a running session, **Waiting** when stories shipped but nobody works on the rest (a sub-epic passes its status up). Its line names the next step: how many stories need a spec and how many are ready to build, or closing the epic once every story is done. A session belongs to every item it records: the refs in its `inherit.work_items` label (Omnigent copies `inherit.*` labels to the sessions a session starts), the PR Omnigent links to it, and its `omni.pr` label. A session that records none falls back to a PR or issue number in its title. A lead's own GitHub records also count, because every lead writes them, cloud VMs included: an issue shows the session its `Session` field names, and a PR the session its last `Owner: <link>` comment names. Either way the item also gets every session started under that lead (by `parent_session_id` or the creator label), so its workers and verifiers show without any label. Its role is its `omni.role` label, else a guess from its title; a lead found this way reads "lead".

## Claims and lineage

Each PR and issue in flight (building, verifying or queued) is **claimed** while a live session works on it, **orphaned** when only archived sessions did, and **unclaimed** when no session ever recorded it. An issue also counts the sessions on its open PRs. *Claim gaps* lists the orphaned and unclaimed ones, so work nobody holds shows up. Archived sessions show as struck-through chips that still link to the session.

*Session tree* nests every live session under the one that started it (`parent_session_id`, else the creator label) and names the PRs and issues each records.

## Spend and limits

Omnigent's spend today, over 7 and 30 days; the circuit breaker's mode, thresholds, trips and snoozes; its warn and trip events in 24 h; the burn rate per harness; any rate-limit use; spend grouped by harness, model, host, project or role (a chip picks which); and the costliest PRs over 7 days. A PR's cost is the cost of the sessions Omnigent links to it; a session on several PRs splits its cost evenly.

Every row starts with its kind (Epic, Issue, PR, Draft) before its number, since GitHub numbers issues and PRs in one sequence. The header says how old the session and GitHub data are, and turns amber when either is stale. The page re-reads the data every 60 s.

Token-shaped strings and the `dashboard.redact` words are redacted from every title.

## Hosting

Run it as a service of the account that owns the setup, with `omnigent login` and `gh auth login` done for that account. It binds 127.0.0.1 by default; reach it from elsewhere through something that adds its own login (a tailnet-only proxy), never a public address.
