---
name: omnigent-agents
description: The Omnigent backend of orchestrating-agents - start, message, wait on, watch, approve, broadcast, list and close Omnigent sessions with omnigent_agent.py, with reports and questions as files. Use when orchestrating-agents' backend is omnigent, or when a script needs omnigent_agent.py's signature, wait-until or capacity.
---

# Orchestrating with Omnigent

The Omnigent backend of the `orchestrating-agents` skill, whose rules hold here. A `scripts/`
path is relative to this skill's folder; run it with `python3` (standard library only).

Start each worker or verifier with its own background command, whose exit wakes you; keep
working meanwhile:

```bash
python3 scripts/omnigent_agent.py run <claude|codex|AGENT> <title> <brief-file> <report-path> --role <role-file>
```

Run it from the worktree the child works in, because the script makes its current
directory the session's workspace; `--workspace <dir>` names another, such as the parent of
several repos for a lead whose change spans them. Give each child its own: a `--role` start on a
host harness is refused, naming the session, when a live session on that host (its parent
included) already uses that workspace, since two children there move the tree under each other. The report path goes in a gitignored directory of that
workspace (under the engineering loop, `tmp/loop/`): outside its workspace a Codex child under `--permission-mode default` has a sandbox that refuses the write and a Claude Code
child is prompted for a read (denied in auto mode), which nobody answers, so the script refuses
such a path. Titles look like `s120-parser-worker`,
`pr182-verifier-p1`: the issue or PR, then the role. The brief (a file, or the text itself, as
every brief and message argument here takes) holds only the task specifics; the script writes it, under a fixed preamble (owner-authorized imperative, the
role file, a pointer to its long-run rule, write the report to the path; a lead replies with its ending line carrying the path, any other child with only
the path), to `<report>.brief` and sends the child one line naming the title and that file.
Omnigent labels a child in the UI by a summary of that line, not by its title, so a title
that names the issue or PR is what makes the label say what the child works on. Build the brief with a quoted heredoc
(`<<'EOF'`): an unquoted one runs each backticked name as a command, and the script
refuses a brief left with an empty `` `` `` span. Exit 0 prints the report path. Exit 1
prints the reason and the child's last message; for a session that failed, also its
`last_task_error` and its runner log. With a verifier's role file, the report
counts only once it has its `SATISFIED:` line, so a report written in stages does not end
the wait early. `wait` takes only a report written after the newest message the session was given (its brief, a `send` or relay), so a file left by an earlier run is not returned at once. Any report counts only once the child's turn has ended and the file is
unchanged since, which takes 30 seconds out of its turn at every look (a session can read idle
mid-turn), and is read again before `run` returns it: until then a child can rewrite it (a
verifier revising its verdict). Omnigent can lose a turn end and leave the session
`running` (kzarzycki/omnigent#4), so a report that is quiet, with its session's history,
for 10 minutes counts too. The report path is the final report, written once at the end:
a child keeps progress in another file, since the first report the waiter takes is its
answer. A session is filed under the Omnigent project `OMNIGENT_PROJECT` names, else the
calling session's (its own, then its primary's), since a scheduled run is filed in its task's
project whatever its repo is called, else the project named like the repo, when one exists.
Names match loosely: case, spaces and punctuation don't count, so `voice_note` files under
"Voice note". An exact name wins, and two loose matches with no exact one fail until
`OMNIGENT_PROJECT` names one. A top-level session none of these finds is left unfiled, with a
stderr line saying so.

**Questions.** A child never asks the owner. It writes `<report>.question` and stops;
exit 3 prints that path. Answer from the spec and the owner's stated intent, or ask the
owner only when neither settles it, then run
`python3 scripts/omnigent_agent.py send <session> <answer-file> <report>` in the
background (a bare `&` is not woken by its exit: set `LOOP_NOTIFY` and add `--notify`, or use the
harness's own background-run support). It continues the same session while its cache is warm. `send`
returns as soon as the message is accepted, with a delivery line and exit 0, and does not wait for
the report: `wait <session> <report>` does, or add `--wait` to `send` to wait as `run` does (`--notify`
and `--verdict` imply it; add `--verdict` when the child is a verifier, because `send` and `wait` are not
given the role). A child still in a turn gets the answer at its next tool boundary; until
then `send` reports it queued, and a rerun of the same `send` finds the first copy instead of
delivering a second. With `--wait`, a report left from the earlier turn does not
end the wait: only one written after the send counts. A session whose runner Omnigent
reaped (idle over an hour) is revived in place first (`retry_session`, operating-omnigent
skill), keeping its conversation. Exit 4 means the revive failed or the answer did not
land: the line says which. An answer that did not land is sent again (`relay --unarchive <session>`
resumes the session in place); only once that resume fails, start a fresh run whose brief carries
the question and the answer.

**A dead child is resumed, not replaced (#3360).** A child that died from a crash or a closed
terminal (`last_task_error` code `required_terminal_exited`, its terminal exited, or its runner
went away) still holds its context, its worktree and its half-done work, the cheapest way to
finish. `run` and `wait` resume their own child once in place: a revive (`retry_session`) and one
continue message, named on stderr, as they continue a stalled cloud child once. A failed revive or
a second crash fails the run, and so does any other failure; the failure line names
`relay --unarchive <session> <message>` with the session's id, the resume to take first (the run
archived it). Every other line that finds a dead or archived child names that resume first, too: a
fresh run is the fallback once the resume fails, and a fresh session is right on its own only for a
failure before the first turn (a cloud setup failure), which holds nothing to resume.

**Follow-ups** (a fix pass, a merge of the base) are a fresh run whose brief points at the earlier
report: after an idle hour the cache is cold, so the report is cheaper than the old
transcript. That is a new pass with a new brief, not a dead child: a child that died before its
report is resumed (above). A `run` may reuse the report path: a report already there counts only once
rewritten after the launch. `start` refuses one, since the `wait` after it has no launch
time to compare.

**Model and effort.** Every start takes its model, effort and agent from configuration, never from code:
`scripts/loop_config.py` is the one resolver, read it before changing what a start runs or where a value comes from.
It reads up to four YAML files of one format, lowest first: the setup's `~/.agents/loop.yml` (the person's setup repo
links it into every host, or Omnigent or dotfiles deliver it), this machine's `~/.agents/loop.local.yml`, the repo's
committed `.agents/loop.yml` and the checkout's gitignored `.agents/loop.local.yml`; then the flags (`--model`,
`--effort`, `--harness`, `--env` alias `--cloud-env`, `--setup`, on `start` and `run`; `claude-cloud-run` takes all but
`--harness`). `setup: <file>` in the checkout's file (or `--setup <file>`) replaces
`~/.agents/loop.yml` for that checkout, one level, never a chain. With nothing set, the harness's own config decides
(Codex's `~/.codex/config.toml`, Claude Code's settings): `start` passes no model or effort, and the built-in defaults
name no model. No environment variable is read. YAML 1.2: a bare `on`, `off`, `yes` or `no` stays a string.

```yaml
backend: omnigent                  # orchestrating-agents' backend: native (default), omnigent or herdr-link
agents:
  autocompact: 300k                # every role; a role, or a higher file, narrows it
  effort: <level>
  lead:     {harness: claude, model: <id>, by_size: {XS: {model: <id>, effort: low}}}
  worker:   {harness: claude, model: <id>, tools: full, by_risk: {low: {model: <id>}}}
  helper:   {model: <id>, effort: low}   # the supervisor's router, claude-cloud-run and gate-run
  verifier:
    harness: codex                 # its first candidate; a fallback entry pairs a harness with its own model
    model: <id>
    session: fresh
    by_risk: {low: {effort: low}}
    fallback: [{harness: agy, model: <id>}, {harness: claude, model: <id>}]
placement: same machine           # where a gate or verifier runs: same machine (default), CI, or auto (an eligible host)
cloud:
  worker: <agent>                  # the cloud agent workers run as (default claude-cloud); none: host workers
  gate: <task>                     # the gate task a cloud worker runs (default: .gatekeeper.yml's checks.full)
  verifier: worker session, else codex thread   # where a cloud worker's PR is verified, in order
  env: <name or env_ id>           # the environment of every repo's cloud sessions
  envs: {<owner/repo>: <name or env_ id>}
  setup_script: <path>             # claude-cloud-env's script, else .agents/scripts/cloud-setup.sh
ledger:
  path: <path>                     # the loop's ledger, else docs/ledger.md
workflow:
  stage_skills:                    # the skill that fills a loop stage (engineering-loop's SKILL.md, Practice; #4681)
    plan: writing-plans            # intent, spec, plan, build, review, land: a skill name each
    test: [tdd, my-pbt-skill]      # a skill name, a list of them, or `none`
  stalled_after_hours: 4           # the supervisor's `check stalled --stalled-after-hours`
  max_passes: 3                    # the verifier pass budget `loop.py brief` enforces, one scoped pass past it (#4832)
  session_required: true           # loop.py's claim refuses a run with no session URL
  session_field_id: <id>           # the `Session` issue field's REST id, which `loop.py session-field` records
```

`workflow.stage_skills` was `.gatekeeper.yml`'s `practice:` (#4681), with the same stages and values; `check` refuses
`practice:` in the policy file, naming this key. Per stage the highest layer wins (`stage_skills(config)`). Where
`test` names a property-based testing skill, `check` also fails a PR CI workflow that overrides its deterministic `pr`
profile (a `--hypothesis-profile`, a `*_PROFILE` variable or `--hypothesis-seed=random` that can run on a
`pull_request`, `pull_request_target` or `merge_group` event), naming the file and the job, since a PR's tests must
replay (#4225). Where `plan` names a skill, engineering-loop's `loop.py claim --pr` refuses to start a build before its
`## Plan` comment.

`loop:` holds no key here: its keys are the repo policy's (`.gatekeeper.yml`), and `check` refuses one here, naming it.
`loop.ignore_branches` moved to the `guards` package's `.agents/guards.yml` (#4756), and `check` refuses it in either
file, naming that one. `workflow:` is refused in `.gatekeeper.yml`. `target_policy(data, base)` resolves a parsed `.gatekeeper.yml`'s `branches:` for a base branch
as the gatekeeper does.

This machine's own facts go in a `host:` block of `~/.agents/loop.local.yml` and nowhere else (`check` refuses it in
the setup, repo or checkout file; `export` never carries it): what the gatekeeper's `land.needs` reads for this host,
with Omnigent or without (#4683). With Omnigent, placement (`match-hosts`, `start --needs`) reads the host's generic
record on `GET /v1/hosts`, so a host that needs a capability for `land` lists it in both.

```yaml
host:
  name: <name>                     # in place of the hostname
  capabilities: [os:macos, tool:xcode, orchestration]   # <namespace>:<name>, or a plain lower-case name
  placement: auto                  # auto (default), or manual: only a run that names this host
  max_load: 8                      # the 1-minute load average ceiling
```

How many heavy runs this host takes at once is not here: it is the resources package's optional queue
(`~/.agents/resources.yml`, its `agent-limits` skill), which the gatekeeper reaches through
`GATEKEEPER_RUN_PREFIX`; `gate-host` reads the slot files that queue holds, in the gatekeeper folder of
`${XDG_CACHE_HOME:-~/.cache}`. The keys that queue replaced (`heavy_wrapper`, `min_available_mb`,
`max_swap_used_mb`, `load_wait_seconds`) are refused here with one line naming their new home (MIGRATING.md).

A `placement: {hosts: [...]}` list is refused, naming what replaced it: each host's capabilities and the repo's
`land.needs` in `.gatekeeper.yml`, with `placement: auto`. So is `.gatekeeper.yml`'s `loop.gate_exclude_hosts` on a
strict check (pre-commit): a host kept for other work is `placement: manual`, the orchestration host carries the
`orchestration` capability.

Each attribute (`harness`, `model`, `effort`, `autocompact`, `tools`, `session`, `fallback`) resolves layer first: the
highest file that sets it anywhere that applies wins, and within one file the deepest scope does (a `by_risk` or
`by_size` entry, then the role's block, then the top of `agents:`), so a lower file's `by_risk` entry never beats a
higher file's role value. The role is the `--role` file's name, else `lead` for `--top-level`; a start with no role reads
the top level only. `by_size` matches the largest `size:<S>` label on the issues the brief names (`#N` or an issue URL,
read with `gh`); `by_risk` matches a worker's highest `risk:<level>` label on them, and a verifier's `check rerun` rating
of its `--pr`, so a PR rated high never gets the low entry. Harnesses are `claude`, `claude-cloud`, `codex` and `agy`:
the agent `auto` (`start auto ...`) starts the one the role's `harness` names, `--harness` beats both it and a
named agent (a verifier's runs that one candidate), a verifier's `harness` with its `model` and `effort` is its first
candidate and its `fallback` entries the candidates after it, each run on its own entry's `model` and `effort`, never
another harness's (none where the entry names none: the harness's own config decides). `agents.lead.autocompact` (else the top's) is the lead's
`--autocompact`, and `agents.<role>.tools` a lean child's tools. Repo policy keys (`spec`,
`land`, `risk`, `checks` and the like) belong in the repo's `.gatekeeper.yml`, and a loop.yml holding one is refused on every read, as is any
removed or moved key, a wrong value and a file that does not parse: a start fails naming the file, never runs as if
unset. A key this pack has never heard of (a newer pack's) is skipped on an ordinary read with one stderr line naming
the file and the key; `check` refuses it, naming the nearest known one (#4790).
`loop_config.py show [--role R --size S --risk R]` prints every leaf with the file it came from, `check` validates every
file and the repo's `.gatekeeper.yml` against its schema, refusing an operational key there as a policy key is refused
here (exit 1; pre-commit runs it as `lint:loop-config`), `export` prints the setup file for a cloud VM, without `host` keys or a value that looks like a token,
and `watched_files()` names the two setup files `supervise` restarts on, an edit that does not validate keeping the
running supervisor. `load_gatekeeper(repo, base)` is the one Python reader of `.gatekeeper.yml`: parsed (YAML 1.2) and
validated from `origin/<base>` (else the default branch), never the working tree, so a branch can't loosen the policy
it is judged by; the working tree's copy only with `working_tree=True` (a pre-commit check, `check setup`) or with no such
ref. Each start prints `model: <id> (from flag|setup|machine|repo|checkout|harness), effort: ...` on
stderr, beside a verifier's harness and `Harnesses:` lines; the brief's
`AGENT_SIGNATURE` still names the model and effort the server recorded. `start` refuses a model the agent's harness doesn't
list on the host the child runs on (`GET /v1/hosts/<host>/harnesses/<harness>/model-options`: each row's `id` and `model`, so
`sonnet` and `claude-sonnet-5-5` both pass), naming the ids it does, refuses a Codex model (`gpt-<generation>-<tier>`) when
the list has a newer generation, naming it (`--allow-older-model` for a deliberate pin), and one it can't check because the
list doesn't load (an ACP harness has no host list: `start` passes the id on, saying so): Omnigent launches an unlisted id on
the harness default with no error. A launch that fails on capacity (`server_overloaded`, a rate limit) is retried later
with backoff on the same model, never on another, which would leave the work on a model nobody chose.

**Permission mode.** A Claude child starts in `--permission-mode <mode>`, else
`OMNIGENT_PERMISSION_MODE`, else the `--permission-mode` its Claude starter was launched with
(named on stderr; none there, none here), else the harness default; the mode is the project's or owner's
choice, set in the environment once. Omnigent applies it as the session's
`terminal_launch_args` when it launches the terminal, so `info` shows it. A Codex child never
takes a Claude mode (codex-native hands launch args to the `codex` CLI, whose terminal then never starts), so
`start` refuses `--permission-mode` words for it other than `bypassPermissions` and `default`. It starts with
`--dangerously-bypass-approvals-and-sandbox` (approval policy `never`, full-access sandbox), since a prompt
nobody answers blocks an unattended session; `--permission-mode default` keeps Codex's own stance.
A claude-cloud child takes `auto` or `bypassPermissions`, sent as the session create's
`permission_mode` (the server answers the VM's tool requests itself under bypass), from the flag, else from
`OMNIGENT_PERMISSION_MODE` when it names one of them, else from its starter's mode as the starter's record names it (named on stderr): `bypassPermissions` stays, any other
named mode gives `auto`, since in the cloud `auto` still prompts and a child never gets more than its starter.
With neither, `start` sends no mode and the host's agent default applies. A variable naming any other mode
is not applied to it, and `start` says so on stderr. `start` refuses a flag naming any other mode for it.
Omnigent hands bypass on only from a session that runs in it itself and answers any other creator's
bypass request with HTTP 400, which `start` reports as the create's failure. Either way `start` prints the mode
the session got, read back from its record (`session <id>: permission mode <mode>`, `unknown` when
the record can't be read). Start every child through `start` or `run`, never a raw
`sys_session_create` with a mode of its own, since only these pick the mode and report it.

**No prompts.** Every Claude session `start` or `run` creates on a host, top-level lead included, also launches with
`--settings {"permissions":{"denyInsteadOfPrompting":true}}` (`NO_PROMPTS`). The exception is a `--direct` lead,
which the owner drives in person. Nobody sits at a started session's terminal, so a dialog there reaches the owner's
UI through Omnigent's `PermissionRequest` hook. With the setting, a check that would open one denies the call instead,
and the agent reads the reason and changes its approach. Its mode stays the one chosen above, and auto mode's
classifier still decides everything it decides. One case that needs this in `auto`: Claude Code's built-in removal check
(`dangerousRemoval`), which no classifier verdict clears, fires on a Bash call that defines a shell function and runs
`rm` on a variable path. Claude Code reads the setting from the flag, user and policy settings, never from a repo's
own settings, and Omnigent's bridge merges a caller's `--settings` into its own settings file with its hooks kept.

**Effort.** `--effort <level>` sets the child's reasoning effort, as its harness names the levels
(Claude, native or cloud: `low` to `max`). Without it the level comes from the loop config (Model and effort), else the harness default runs. Omnigent records
it as the session's `reasoning_effort` and turns it into the harness's own setting at launch, and the
brief's `AGENT_SIGNATURE` names the level the server recorded. A harness drops an effort it can't
apply, with no error, so `start` refuses one rather than sign an effort the child doesn't run: any
effort for a harness other than claude-native, claude-cloud and codex-native (antigravity), and a
Claude level (claude-native or claude-cloud) outside `low` to `max`, and a Codex level the chosen model's row in the host's model
list doesn't name (Codex launches that one as another level). A Codex model whose row names no
levels passes unchecked.

**MCP registry services.** `--mcp-registry-service NAME` (repeatable) and comma-separated
`OMNIGENT_MCP_REGISTRY_SERVICES` attach registered MCP gateway services to a started session
(`mcp_registry_services` in `POST /v1/sessions`, merged and deduplicated; omitted when empty).

**Lean children.** A Claude child started with `--role` naming `worker.md` or `verifier.md`
gets only the built-in tools those roles call (`LEAN_TOOLS`: Bash, Read, Edit, Write, Agent,
Skill, ToolSearch, WebFetch, WebSearch) and none of the user's or project's MCP servers
(`--strict-mcp-config`, `--tools`), since every turn re-reads each loaded tool's schema and
listing; Omnigent's own server and plugins' servers stay. That roughly halves the first turn (49k to
25k input tokens on a host with a full user configuration). A role that needs more names it in the
loop config's `agents.worker.tools` or `agents.verifier.tools` (Model and effort), which `start` resolves for the
child's checkout: each entry is a tool added to the set, or an MCP server configured for the checkout (the user's,
the project's `.mcp.json` or the checkout's local one), which the child gets in its own
`--mcp-config`; `full` starts the role with every configured tool and server. Leads, the chief of
staff and other children start as configured.

**Lead window.** A Claude session started with `--top-level` compacts at the loop config's
`agents.lead.autocompact` (else `agents.autocompact`; 100k to 1M, such as
`150k`), passed as Claude Code's `--autocompact`, since every turn re-reads the whole context and a
lead's turns otherwise grow to the user's window. Without it the session starts as configured.
`CLAUDE_CODE_AUTO_COMPACT_WINDOW` outranks the flag, so a host whose user settings set the window
that way keeps it, and `start` says so: set it as the `autoCompactWindow` setting instead, which the
flag overrides. `start`'s own environment never reaches the lead, which gets the runner's, so it is
not checked. A chief of staff the owner starts in the UI gets no flag. To give it a smaller window, set
`autoCompactWindow` in its project's `.claude/settings.json`: it outranks the user's
`autoCompactWindow`, though not the environment variable.

**Other agents.** `claude` and `codex` are aliases for the native agents; any other registered
agent's name or id starts that agent, found among the server's agents, then the caller's own
(`scope=user`). `claude` and `codex` take the server's native agent, though the UI may register a
user copy of it. Several user agents can share a name, since each upload of one spec registers
another agent under it. When their records and configs (`GET /v1/agents/{id}/config`) match apart from
identity and bookkeeping (`id`, `version`, `created_at`, `updated_at`, `object`), the name starts the newest by `created_at`: copies of one spec can't be told
apart, and an agent record has no host (`--host` picks that per session), so an id in project
config would only be wrong on another server. Both are compared since each holds fields the other
lacks: the record policies, skills and terminals, the config instructions and model. When they
differ, or a server agent shares the name (only a user agent has a config to compare), the name
fails, listing their ids: pass the id. A native harness (`*-native`) runs in a pane on this host, so it reads its brief
from a file as the aliases do; any other may run its tools on another machine, so its brief goes
inline in the first message. Permission mode applies to the aliases only, except Antigravity: it asks for approval of every
command, and its only other mode skips them all, so `start` refuses it a `--role` unless
`--permission-mode bypassPermissions` (or the variable) opts into that, which it launches with
`--dangerously-skip-permissions`. Antigravity's effort is the user's configuration: agy names it
in the model id it runs (an agy verifier on `gemini-helium-medium` runs effort `medium`), which Omnigent copies into each
session, so the launcher passes none and signs the verifier with the effort in that model.
Every harness's `Verifier:` signature takes its effort from the start's `--effort`, else from the model's name, else from the harness's own config (Codex's `model_reasoning_effort` in `config.toml`, Claude Code's `effortLevel` in `settings.json`); a verifier start whose effort none of these gives is refused, naming the harness and each place looked. On another host agy takes the brief as a file there too, written through the host's file API: the render check it makes of a pasted first line fails on a long inline paste, which scrolls the line away. Every harness's verdict is recorded the same way: `run` with `--pr N` on a verifier, and `wait --verdict --record-pr N`, post the collected report through the gatekeeper's `record verdict` (a review on the head it names), and when that fails they append a `record verdict BLOCKED: <reason>` line to the report and exit 1 with the same line on stderr. A verifier start's candidates are the loop config's `agents.verifier` (Model and effort): its `harness`, model and effort first, then each `fallback` entry, a concrete harness (`codex`, `agy`, `claude`, `claude-cloud`) with its own model and effort, so a model only ever runs on the harness its entry names; with no harness set, `codex`, `agy`, `claude` on their harnesses' own models. It tries them in order, the `--author`'s family last, skipping one recorded unavailable in `${XDG_CACHE_HOME:-~/.cache}/engineering-loop/verifier-harnesses.json` (or, for agy, `agy-quota.json`'s bucket for its model: it keeps its record per model group, `gemini` and `partner`, and an agy candidate on a `gemini-*` model or none reads the `gemini` key only; `omnigent_agent.py agy-quota show` prints each group's `until`, and `agy-quota clear` lifts the record after a plan upgrade), and an agy one where this host offers no agy and no `--host` is given, each with its reason; none left fails naming every candidate's. `--harness <h>` (or a positional agent of another harness than Codex's) runs that one candidate, refused while it is recorded unavailable: agy in bypass mode (on a `--host` that has it logged in), `claude` a same-family Claude of any `--model`: engineering-loop's lead.md, Verifier harness, says when. From a cloud VM whose environment opts in to agy proxy auth, or that holds an agy login file (the check `cloud_verifier.py`'s `agy_route()` makes) `--harness agy` starts no session and exits 1 naming the one line that runs the agy pass in the VM, `cloud_verifier.py verify --pr N --brief FILE --harness agy`; from one with neither it is refused at once (exit 1) naming `agy_proxy_auth` and a host start by the coordinator, never falling back to a Claude verifier silently. When a verifier start or turn fails for a usage limit or login problem, the launcher records that harness unavailable until the provider's reset time where given (or a cooldown), and uses it again automatically once that time passes. Each verifier start writes its `Harnesses:` record beside the report (`<report>.harnesses`, each candidate `<harness>[/<model>]=selected|available|unavailable (<reason>)`; one skipped only because this host can't run it stays `available`), never in the brief, so `record verdict` carries which other-family candidates could not run into the posted review. A start with `--pr` that reads as a verifier's (`--same-family`, or a title or report name with `verifier` in it) and no verifier `--role` is refused, so a fallback never skips the report format.

**Cloud workers.** A worker whose tools run in a cloud VM can't write a file on this host,
so `run` and `start` take `--pr <n>` (or `--pr owner/repo#<n>` from a directory that isn't a checkout; a bare `<n>` reads a checkout `--workspace`, else the current directory, and an unresolvable repository is refused before any session exists; `wait`, `send` and `reap --pr` take the same form): the preamble then has it post its report as one comment
on PR n through REST (`gh api repos/{owner}/{repo}/issues/<n>/comments`, since GitHub's
GraphQL API, and so `gh pr comment`, answers 403 in the VM), naming no host or path outside a full Omnigent session link (`https://<server>/c/<id>`, which it may post),
and end its turn with only the comment's URL. A cloud session can't create a release or upload any binary through GitHub (creating a release answers HTTP 403, and its GitHub proxy answers HTTP 415 to any body that isn't `application/json`), but it can push branches, so a build output it must hand over goes on a branch or is built where it's used. `run` and `start` refuse `--pr` to an agent whose harness isn't
`acp:claude-cloud`, naming `claude-cloud`, before any session exists: a native worker given it
would run its build on this host, where a heavy one starves every other session. A cloud session (harness `acp:claude-cloud`) is made by the server from three fields of `POST /v1/sessions`: `remote_url` (the repository to clone), `cloud_ref` (its branch) and `cloud_environment_id`. `start` and `run` take them from `--remote-url`, `--cloud-ref` (alias `--ref`) and `--cloud-env <id|name>` (an `env_...` id as is, else a name resolved on this host's claude login), else from the workspace when it is a checkout: its forge remote's URL, its current branch, and the environment the loop config names (`cloud.envs.<owner/repo>`, else `cloud.env`; Model and effort), else Cloud environments' line, below. Its `.claude/settings.local.json` is the claude CLI's pin, written for it and never read back as config. A checkout that names no environment (no `--cloud-env`, no `cloud.env` or `cloud.envs` entry, no line's `env`) is refused before any session exists (#3751), never landing in the account's `Default`; a remote or ref with no source is left out for the server's default, and a workspace that is no checkout works with the three flags. Nothing is written to the workspace, and no launch dir, folder trust, `~/.claude.json` read or alternates check applies to a cloud start. An unknown `--cloud-env` name (listing the names there and pointing at `claude-code-mode --cloud-env <base>` for a `-code-mode` variant), or a host agent is refused before any session exists. The three flags also go to a start on another host (`--host`), whose server forwards them; a workspace there is only checked as before. A `--pr` start sends the PR's branch, and a launch dir's own `launch/…` branch is never sent. They refuse a local agent in a main checkout whose own file names the pin, naming
`claude-cloud` and a worktree as the routes: that checkout is where cloud sessions launch from,
and a local agent working there switches its branch under every later start. A worktree is not that
checkout, so a local agent there is accepted. For a workspace on another host `start` finds the checkout root through the host's listing and reads the same two files (`.claude/settings.local.json`, `.git`) through a live session there, and refuses a pinned main checkout the same way; a file the listing shows but the read can't give (a 404 from an older host, no live session, not JSON, a failed listing) prints one stderr line and the start goes on. `launch-dir <remote> <branch> [<env-id>] <path>` still makes a directory with no checked-out files, holding the pin and a `tmp/loop/`: a `git worktree add --no-checkout` of a checkout of the same repository (on a branch of its own, `launch/<folder>`), else, or with `--clone`, a blobless `--no-checkout` clone. It prints whether Claude Code trusts the folder; `--trust` writes that entry in the user's Claude config, which is the user's call and never done otherwise. A cloud `start` no longer needs it. `start --pr <n>` on a `claude-cloud` agent points the launch dir's HEAD at the PR's branch (fetching it) without checking files out, and leaves a directory with a working tree alone. It fetches the PR's own ref (`refs/pull/<n>/head`, so a fork's branch works), reads the PR from the launch dir's repository, and runs git where the launch dir is: a `start` for a workspace on another host leaves its HEAD to that host's own `start`.
`claude-cloud-run [--checkout DIR] [--pr N] [--model ID] [--effort E] [--timeout S] -- <command...>` is a lead's own heavy run in one call (engineering-loop's SKILL.md, Where work runs): it runs one shell command in a Claude cloud session on the checkout's HEAD (default: this directory) and exits with the command's own code, printing the report path and a proof log's: beside the report, `<report>.proof.log` holds the head the session checked out on line 1 (the bare `git rev-parse HEAD` SHA), the command on line 2, then its `EXIT:` line and the log tail, so `loop.py brief --proof <proof log>` takes it as it stands, while the report keeps opening with `EXIT:` (#4426). One word after `--` is a shell command as written; several are joined as argv. Before any session exists it refuses (exit 125) a checkout with tracked changes, or a HEAD its branch's remote doesn't hold, naming `git push`, since the session clones from the remote. A detached HEAD (a verifier's worktree) runs on the remote branch that contains it: PR N's head branch with `--pr N`, else the single remote branch holding HEAD, read as full ref names under `refs/remotes/<forge remote>/` (`git for-each-ref --contains HEAD`) after refreshing them with a pruning fetch; it is refused only when no branch or more than one holds it. It takes the forge's remote from the branch's upstream (`git rev-parse --abbrev-ref @{u}`), else `forge_remote` in `.gatekeeper.yml`'s `loop` section, else `origin`, the rule the gatekeeper reads too, and refuses a `--reference` or `--shared` clone (`objects/info/alternates`) before any session exists. It keeps one launch dir per repository and branch, `claude-cloud-run-<repo>-<branch>` beside the worktree it serves (checked against the remote before reuse, adding a repo-id digest suffix when another repository already holds that name): `launch-dir` makes it the first time (the environment resolved as `launch-dir` resolves it), and later runs fetch the branch and point its HEAD there, as `start --pr` does. It writes the brief itself (check out the exact commit, run the command detached, report an `EXIT: <n>` line, then the log's last 200 lines verbatim between `LOG-TAIL-BEGIN` and `LOG-TAIL-END`, which the call prints before its result line so no summary stands between the command and its reader, #4337; a report with no such block says so on stderr) and runs `run <the loop config's cloud.worker, else claude-cloud> ... --workspace <launch dir> --no-keep --permission-mode bypassPermissions`, with its own `--model` and `--effort`, else those the loop config's `agents.helper` names (no model at all is refused before anything moves, since a server with `blocked_models` refuses a session that names none, #3757); a command that writes a gate record (`--record`, a gatekeeper `record`) takes `agents.worker`'s Claude model instead, since a setup may make the helper its small model, which refuses a record, and keeps a `--model` unless it is the helper's own (#4377, #4482), taking the exit code from the report's `EXIT:` line. On a host that does not offer `acp:claude-cloud` (its `configured_harnesses` on `GET /v1/hosts`, else on the caller's own session record) it starts the session where the project's cloud sessions run instead: the host and workspace of the newest `claude-cloud` session in its Omnigent project (`GET /v1/sessions?project=<name>`) on another online host whose workspace there holds `.git` and `.claude/settings.local.json`, read from the server, so no host or path is configured. That is `run ... --host <that host> --workspace <its workspace>`: `run --host` without `--top-level` is for a cloud agent only, which starts with no parent (a child takes its parent's runner) under the child preamble, and its report is written here, under the checkout's `tmp/loop/`. With no such session it starts here, as before. When the cloud route fails (the launch refused, setup failing, out of quota, no report, no `EXIT:` line) it exits 125, its own code and never the command's, and prints the reason and the host fallback, `LOOP_HOST_RUN=<reason> <command>`. The engineering pack's hook (`hooks/heavy_run_guard.py`) refuses a heavy run on a host with this call for that exact command, where `RUNNER_SERVER_URL` names an Omnigent server (without one it allows the run with a one-line notice); a child started on a host (any harness but the cloud one, never a top-level lead) gets one preamble line telling it to prefix its heavy runs with `LOOP_HOST_RUN=placed`, since its placement already chose the host.

`gate-host [--needs CAPABILITY...] [--exclude HOST]...` prints where a gate goes when the loop config's `placement` is `auto` (any other placement prints `STAY the loop config's placement is ..., not auto`): among the hosts automatic placement may pick (online, not `placement: manual`, without the `orchestration` capability, offering every capability `--needs` names, else the policy's `land.needs`), `PICK <host> here|far` for the one with a free gate slot (its `gate.<k>.lock` files, a far host's read by the holder pid each names) and the lowest load per core, judged by the same `host_capacity` a `start` uses, else `STAY <why>`, naming why each host was passed over (the gate stays where it started). A host on `--exclude` (name or id) is never chosen. `hosts [--json]` prints Omnigent's hosts with their generic metadata: with `--json`, `{"hosts": [{"name", "host_id", "status", "capabilities", "placement", "max_load"}, ...]}` (a missing `capabilities` reads `[]`, `placement` `auto`, `max_load` null), else one line a host; it exits 1 with one line on stderr when the server can't be read. `gate-run --host H [--checkout DIR] [--timeout S] -- <command...>` runs one command in that checkout's path on host H as a top-level session and exits with the command's `EXIT:` code (125 when it gave none); `approvals.py local-ci --record --place` calls both (#1139). `place-gate -- <command...>` (the gatekeeper's `local-ci --place` until #4680) runs a gate command where `gate-host` picks: on a far pick through `gate-run --host <pick> --checkout <this checkout>`, and its exit is returned; on this host, on `STAY`, a failed chooser or a far run that gave no result (exit 125), here, saying why in one `local-ci:` line. A lead passes the gatekeeper's `uv run <gatekeeper>/scripts/approvals.py local-ci --record`, which takes this host's gate slot when it stays here. `host-rows` prints Omnigent's host rows, checked as `match-hosts` and the heavy runs read them (`{"hosts": [...]}`, null when standalone): the file `LOOP_HOSTS_JSON` names, else `GET /v1/hosts` where `OMNIGENT_SERVER` is set or `~/.omnigent/config.yaml` exists; a row off its form (placement not `auto`/`manual`, capabilities no list, `max_load` not positive) exits 1 naming it, never read as a default. The gatekeeper reads no host rows: its `land.needs` checks only the environment it runs in (#4683). `match-hosts [--repo <owner/repo>] [--needs <tag>...] [--json]` (the gatekeeper's until #4680) is read-only: the environments whose capabilities hold every need (`--needs`, else the policy's `land.needs`), one name a line (`--json`: `{"repo", "needs", "matches": [{"name", "kind", "offers"}]}`): with Omnigent every host row in its order, else this host as `~/.agents/loop.local.yml`'s `host:` says, then `claude-cloud` (and `LOOP_CLOUD_KIND`'s route); a host offline, `placement: manual` or with the `orchestration` capability is never matched. Exit 0 when one matches; 1 naming the unmet needs, or the refusal when a capability, the policy, the host file or the host rows are invalid.
`wait` (and so `run`) with `--pr <n>` fetches
the comment on PR n that the turn's last message links (`gh api`) and writes its body to the
report path, so whatever reads the report reads a file as for any child. The worker pushes
only to the `claude/…` branch its session started on and names it, with its head SHA, in the
report; the lead merges that branch into the PR. A worker whose post fails (the session's token
expires after a while) replies with an `UNPOSTED REPORT` line and the body; `wait` posts that
body on PR n from this host and writes it to the report path. The VM's files never reach this
host either, so a file under `tmp/loop/` the report names (a repro, a log) rides in the comment
as a `<!-- file: tmp/loop/<name> -->` line and a fenced block (a file past GitHub's 65,536
characters goes as its last lines, marked so, and lands as `<name>.tail` with `<name>` listed
missing, since a cut repro would run as the whole one); `wait` writes each beside the report, never through a symlink,
prints where it landed, and lists as missing a named file the comment does not carry (even when
this host has one by that name, which may be another) or that can't be written here, with no
change to the exit code. A question goes in
that report, since `<report>.question` is a path here too. Only a comment GitHub files on
PR n of the session's repository (a bare `<n>` reads the waited session's workspace, as `start` does, never the
current directory's; checked against the comment's `issue_url`) counts, since the link is only what the worker typed:
another PR's counts for nothing, and a link to PR n of another repository is named on stderr, not taken. The nudge asks for the comment, and a second turn ending
without one fails. `run` and `wait` with `--pr` keep the worker once its report is in (`--no-keep` finishes it;
`--keep` is still accepted), and `reap` finishes it once its PR is merged or closed (Finished sessions): a fresh cloud session is a fresh VM, clone and build, while a kept one, even idle
past its VM's reclaim, revives on the next message with its clone and conversation, so a fix
round goes to it with `send --pr <n> --wait`, else to a fresh `run --pr` (Follow-ups). A cloud
child that fails in setup, before its first turn (`cloud session setup failed` and no assistant
message), `run` starts once more in a fresh session with the same brief, and one that stalls
(`made no progress`, the bridge's `CLAUDE_CLOUD_STALL_TIMEOUT_S`) `wait` sends one continue
message, and one that crashed (its terminal exited, its runner gone) `wait` revives in place and
sends one continue message (A dead child is resumed); each is named on stderr, and a second of any
fails, naming the first. `send --pr <n> --wait`
reaches a worker still open (kept, or one whose turn ended without a report), wherever its
workspace is, since the report is the file `wait` writes here (for a path on another host, `tmp/loop/<its name>`, as `wait --pr` writes it), and takes only a comment
created after the report already there, so a turn that ends on the old comment's link, or on
none, gets the nudge and then fails. `--pr` arms no supervisor registry, since the supervisor reads the report file and
would revive and nudge the worker toward a path it can't write: re-attach a `run` that died
with `wait <session> <report> --pr <n>`. The preamble also tells the
worker that its checkout is the branch checked out in the workspace the session started from,
not necessarily the PR's; that a foreground command there stops at 10 minutes, so a long one
runs detached and is polled within the same turn, is the role file's long-run rule. It forbids an interactive
question tool and a published page, since each waits on a prompt nobody in the cloud answers.
A host without the cloud
harness starts the worker on one that has it, with `start --top-level --host <host> --pr <n>`
(Top-level leads, `--host`): `--pr` gives the PR preamble to a top-level session too.
`--role` also takes a bare `lead`, `worker` or `verifier`, which names engineering-loop's role file beside this skill, so a launch dir needs no copy of it, or a bare `land`, which labels the session `omni.role=land` with no role file. A cloud child given `--role` gets the role file's text in its brief, inside a `<role-file>` block, not its path: the VM has none of this host's paths, and a target repo without the pack installed holds no copy, so a path would read nothing. The skill's other files that the role names may not be in the checkout either; the brief says so.
Every `acp:claude-cloud` session's preamble, lead or worker, with or without `--pr`, says how to open a
PR when its brief or role asks for one: `curl` to `https://api.github.com/repos/<owner>/<repo>/pulls` with a
`Content-Type: application/json` header. The VM's HTTPS proxy authenticates that host as the GitHub App, so no
token is set, while the GitHub connector's host is not allowed there. It also says
never to write under `.git/`, since a write there waits on a permission prompt nobody in the
cloud answers, and that `tmp/loop/` is scratch, never committed: a fresh clone lacks the host's
`.git/info/exclude`, so the project's own `.gitignore` names `tmp/loop/`, and a session that
sees its report untracked has nothing to "fix".
A cloud lead needs the target repo attached to its session with push access: the proxy binds a session to its configured repos, so any call to another repo, a read included, answers HTTP 403 `GitHub access to this repository is not enabled for this session`, until the repo is added to the environment's repositories. Separately, the proxy refuses writes to commit statuses (`statuses/<sha>`) and `check-runs` on every repo, an attached one too, with HTTP 403 `Write access to this GitHub API path is not permitted through this proxy` (no GitHub headers on it, so it is the proxy's, not GitHub's). A cloud session therefore never relies on either: it records gate or approval state in a PR comment or a pushed ref, and a host writes any status it needs. Issue and PR comments, labels and issue edits pass.
It closes with the owner's standing branch grant (`CLOUD_BRANCHES`): new `claude/ready-*` branches, one
per PR, besides the one the session started on; no force-push, no deleting a branch it didn't create, nothing
pushed to `main` or outside `claude/`. A cloud session takes a push grant only from its first user message and
refuses a later relayed one, so a lead building several PRs gets its branches only this way.
It ends with the no-push rule (`CLOUD_NO_PUSH`): reports, logs and verifier output are never committed or pushed, since a commit on the PR's branch moves the head under review and the branch grant is for code and a PR's `claude/ready-demo-<pr>` media branch; the gate record that `approvals.py local-ci --record` pushes itself is the one exception; they travel in the report comment (or the final message with no PR), a file too large for one comment goes in a short follow-up comment or is trimmed with its path named, and a push target or branch question never goes to the owner. It also says where code goes: the `claude/…` branch the session started on (or a `claude/ready-*` branch its grant lets it create), whatever other branch the brief names, reported with its head SHA for the lead to open the PR from or retarget.

**Cloud environments.** Which agent a cloud worker runs as and which claude.ai environment a cloud session runs in is
the loop config's (Model and effort): `cloud.worker` (unset: `claude-cloud` with the policy's gate, else `cloud.gate`;
`none`: host workers), and `cloud.envs.<owner/repo>` or `cloud.env`, the environment's one source; an environment id
belongs to one claude.ai account, so the config names it and each host resolves the name, and `--cloud-env` beats both. A cloud `start` resolves a name on this host's Claude Code login (`GET /v1/environment_providers`) and sends its id as `cloud_environment_id`, writing no pin; a checkout whose config names none is refused before any session exists, naming `cloud.env` and `--cloud-env`, never landing in the account's `Default` (#3751), and no `.claude/settings.local.json` pin is read back as the environment. `launch-dir` given no id resolves the same (a worktree launch dir first takes a copy of its checkout's `.agents/loop.local.yml`), else the environment named after the remote's repository (never `Default`), from the branch's committed
`.agents/loop.yml` and the remote's name, and takes back what it made when nothing resolves. A name with no
environment is refused before any session exists, naming `claude-cloud:setup` and `claude-cloud-env`. `claude-cloud-env <checkout>` (alias `cloud-env`) makes
that environment (the config's `cloud.env`, else the repository's name) with the checkout's committed
`.agents/scripts/cloud-setup.sh` (or the script `cloud.setup_script` names) as its setup script and the committed
`.claude/claude-cloud-environment.json`'s network and variables, or, when it exists, replaces only those (the cloud-run skill's `claude_cloud.py setup` is the same step with secrets and a proof)
(`POST /v1/environment_providers/<id>` with the config it read and `config.init_script` changed,
no `kind`), so its variables, a seeded login among them, stay as they are; it also sets `AGENTS_LOOP_YML`, the setup's `loop_config.py export` in base64, which a pass in the VM writes to its `~/.agents/loop.yml`. It sends no secret,
and the login's token goes into request headers only, never an argument list, a log or the
output, which masks the environment's variables in a refusal the server echoes. Run it once on a
host whose login has no environment for the project, and again after the setup script changes.
The client is the cloud-run skill's `scripts/claude_environments.py` (the `cloud-run` package, which this one depends on, with `claude_cloud.py`: `setup`, `start` and `run`, the route with no Omnigent), which engineering-loop's `cloud_verifier.py seed`
also uses.

**agy proxy auth.** A definition with `"agy_proxy_auth": true` gets agy's two Google hosts allowed, and its VM's agy
verifier logs in through the cloud proxy with no Google token inside the VM (engineering-loop's cloud-worker.md,
agy verifier in the worker's VM). `scripts/agy_cloud_token.py --checkout <checkout>...`, run every 30 minutes as an
Omnigent scheduled task on the host that holds the owner's agy login, refreshes that login when it nears expiry and
replaces the bearer network secret on each host in every opted-in environment, which it resolves as `claude-cloud-env`
does (`claude_environments.environment_name`); cloud-worker.md (agy verifier in the worker's VM) states when it
refreshes, what it pushes and its exit codes. Applying an opted-in
definition drops the old route's `AGY_OAUTH_JSON` variable.

**Author family.** `--author <claude|codex>` names the family that wrote what the child
reviews. When it matches the child's own family the script refuses unless `--same-family`
is given, so a reviewer of the author's family is always a deliberate choice. Whether a
reviewer must be of the other family is the caller's policy.

`start` and `wait <session> <report>` are the two halves, for a start whose wait runs
elsewhere.

**Cold start.** `start` (after waiting up to `COLD_START_SECONDS`, 20 s, for a first turn), `wait` and
`run` print on stderr `cold start: <n|unknown> s to first turn`: the seconds from the session record's
`created_at` (set by the create call) to the `created_at` of its first assistant item (a message or
tool call of the assistant), read from the session's oldest items so a long session still times it.
A time the API does not give, or a session with no turn yet, prints
`unknown`, never 0; `wait` prints it again once the turn exists. The lead's log keeps the line.

**Signature.** `python3 scripts/omnigent_agent.py signature` prints `<harness>/<model>/<effort>` of the session it
runs in, read at runtime (Codex's rollout, Claude Code's `$CLAUDE_EFFORT` and transcript), so it holds
however the session started. It reads the session's Omnigent record first (`llm_model` once the harness has
reported it, and `reasoning_effort`), since a Codex child's rollout sits under a private `CODEX_HOME`. The
`AGENT_SIGNATURE=` line `start` puts atop a brief names the model the server took for the session (its
`model_override`, `?` for the harness default), never the id asked for. A lead's line ends `· Session: <its link>`, so the
`Impl:` line it copies into its PR body names its session (#2825), a convention nothing gates on (#4679).

**Host steps over SSH.** Run a short read-only check or setup step on another host (a log, a status, a load
check; never what orchestrating-agents' rule *Host work* lists) as `python3 scripts/omnigent_agent.py ssh <host>
--why <purpose> -- <command...>`. Use this call, never a bare `ssh`, since a host whose SSH layer asks the owner to approve each
connection (an SSH check) shows the owner a login link with no word of who asks or why. It runs `ssh -o
BatchMode=yes <host> <command>` (one word after `--` is a shell command as written; several are joined as
argv, quoted for the remote shell) and passes its output and exit code through. When ssh prints the check's
`To authenticate, visit:` line it stops ssh, which otherwise waits there however long the approval takes, prints a
question card's text on stdout (the session asking, the host, the command, `--why` and the link, with a **Done**
option) and exits 75. Post that text as an owner card (`sys_ask_user_question`), or, in a child, as its
`<report>.question` (Questions), wait for **Done**, then run the same command again. It answers no card and opens
no link itself: the approval is the owner's.

**Usage.** `python3 scripts/omnigent_agent.py usage [<session>...]` prints the tokens and cost of the session it
runs in and of each session named, one line each, read from each session's record (`usage_by_model`,
`total_cost_usd`), which totals its whole spawn tree, archived children included; then a `Tokens spent:
<tokens>, $<cost> (<n> session trees)` line for a PR body. Name only top-level sessions (a verifier on another
host, a cloud worker): a named session inside another named one's tree is skipped, not counted twice. A
session with no usage recorded, or one not read, is named `uncounted` and adds nothing. `GET /v1/usage`
gives the same tree cost per top-level session, but no tokens.
Below it, a child on this host that is not a top-level lead gets `LOOP_HEAVY_LOCK=<path>`, one
lock per lead (the runner's primary session, which a lead's workers and their children share;
`$LOOP_HEAVY_LOCK` when the caller has it), so a lead's parallel workers
take one heavy slot between them (the brief's host-run note says how a worker uses it); a session gets no environment from
its starter, so the path rides in the brief.

**A queue failure on the PR.** `scripts/queue_failure.py` reads a Mergify status comment and the failing jobs' logs: the supervisor's dequeue message to a lead and the `Queue failure` record on the PR come from it, so they list the same checks and tests (#2497). A project that wants the record copies the pack's `.github/workflows/queue-failure.yml` with its setup step and sets, in that file, `SCRIPT` to where `queue_failure.py` sits on its default branch; the job needs `actions: read` (the job logs) and `pull-requests: write` (the record). It runs only for a comment of `mergify[bot]` on a PR, writes one record per comment for a dequeue over failing checks (`CHECKS_*`; a merge, a requeue and a dequeue for another reason write nothing), and runs the default branch's copy with no PR code. The record's first line is `Queue failure`; it holds the code, each failing check with its job link, the failing tests, and the comment it reports. A project with no Mergify queue never triggers it, and the job changes nothing there. Mergify's queue only: GitHub's own merge queue is not read.

**Waiting on a run or a PR.** `python3 scripts/omnigent_agent.py wait-for --log <log> [--pid
<n|file>]`, `--pid <n|file>` or `--pr N [--until checks|merged|closed|gate|verdict]` blocks up to `--budget`
seconds (default 570, under a 10-minute tool call; pass the run's expected length only where a finished background call wakes the session (a host's Claude Code or Codex), so it wakes you once, never a loop of short calls; a claude-cloud session is not woken by a finished background task, so it waits in the foreground, each call under 10 minutes, and never ends a turn on one), printing nothing until it ends: on the log's
`exit <n>` line with that code, the line before it and, on red, the last 30 lines (with `--pid`,
only an `exit` line after the `run <pid>` line naming that run, which the detached recipe writes
first, since a reused log path still holds the previous run's line; a log alone is trusted as
the caller's run); on the pid gone; on the PR's condition settled (red checks named, exit 1; `gate`: the current head's newest signal, a record branch (its commit's date) or `gate` status, exit 1 on a failure one; `verdict`: a report naming the head with its `SATISFIED:` line, exit 1 for `no` or a later `## Verifier question`, its URL printed; both through REST alone, and `--since <ISO time>` ignores a signal older than it, for a run restarted on the same head); else `still running`, exit 6 (a run that itself
exits 6 prints `exit 6`, and that is its end).
It needs no session, so it serves every backend. Its `--notify` runs `$LOOP_NOTIFY <outcome>`
once the run ends, as a merge queue tells a lane, so a detached run's wrapper ends with
`omnigent_agent.py wait-for --log <log> --notify` and the session that set `LOOP_NOTIFY="python3
<this skill>/scripts/omnigent_agent.py relay --from gate <its session id>"` gets one message
when it ends; unset, the line goes to the session the command runs in (`OMNIGENT_SESSION_ID`, or
`OMNIGENT_TERMINAL_LAUNCH_SESSION_ID` in a Claude pane), which a detached run's on-exit hook inherits, and
outside a session nothing is sent (#3872). `run`, `send` and `wait`, which can wait hours on a child,
take the same `--notify`: once they end, however they end, `$LOOP_NOTIFY` gets one line, `exit <code>:`
and the report path, or the failure's first line.

In a `code-mode` session, as in a claude-cloud one, a finished background shell does not re-invoke the session, so `wait-for` tells `$LOOP_NOTIFY` (or, unset, the session itself) at its end even without `--notify` (#3453).

**One wake per child.** Omnigent wakes a session when a child's turn ends in two cases: the child is
a sub-agent of that session (always, and no field turns it off), or that session subscribes to it
(`start --top-level` subscribes the root of its starter's tree). `$LOOP_NOTIFY` names the session
that ran the command, so a `run`, `send` or `wait` with `--notify` skips its line only when that
very session is the one Omnigent tells and the command ends on the child's own turn end (exit 0,
report in); it says `not telling $LOOP_NOTIFY` on stderr. Every other ending (a timeout, a send
that never lands, a crash, a signal) sends the line, since Omnigent says nothing of it, and so does
a child that tells another session (a sub-agent of your primary session while you are its own
sub-agent, a subscription held by your root). Without `--notify` the command's exit is a second
wake beside Omnigent's notice. Don't poll or `watch` a child for the wake you were not given.

**Waiting on a condition.** `python3 scripts/omnigent_agent.py wait-until --every <s> --limit
<s> -- <cmd>` runs `<cmd>` (no shell unless it is one) every `--every` seconds, at most 60 so
each sleep stays short of any tool timeout, and exits 0 once it exits 0, or 6 once `--limit`
passes; keep a call's `--limit` under the harness's tool timeout, so the call returns rather
than being cut off, and call it again while the budget lasts. It refuses a command that reads one PR through gh
(`gh pr view|checks|status`, `gh api .../pulls/<n>`) with exit 2: `wait-for --pr <n>` reads the
PR through ETags, which cost no quota while it doesn't move.

**Host capacity.** `python3 scripts/omnigent_agent.py capacity` prints this host's idle CPU
share over about a second and its available memory, and exits 0 when it has room for another
session, 1 when not. It reads idle CPU, not the load average, which on macOS also counts threads
waiting on I/O and memory and reads several times too high; load per core decides only when idle
cannot be measured. `start` and `run` wait while the host the new session's load lands on has
none: the host `--host` names, else this one. A `claude-cloud` start is judged there on memory
alone (no `max_sessions` cap, and it isn't counted toward one), since its bridge is all that runs on the host and its work runs
in the VM: its line reads `cloud start, cpu not judged, …`, and on another host only
`/proc/meminfo` is read. Its memory floor is its own, `OMNIGENT_CLOUD_MIN_AVAILABLE_MB` (default
1200), since the bridge adds about 150 MB, unless a host's row sets `cloud_min_mb` (a `bridge-` host, 909 MB, has 250) and the variable is unset: no row's `min_mb` and no
`OMNIGENT_MIN_AVAILABLE_MB[_<HOST>]` applies to it. `capacity --cloud` judges a cloud start. They print `<host> over capacity, waiting: …` and fail after
`OMNIGENT_CAPACITY_WAIT_SECONDS` (default 600), since sessions on an overloaded host time out and
fail; a queue that would rather wait sets it longer. A host that had to wait has room only on two readings in a row,
printed as `<host> has room again: …`, and `start`'s retry after a brief that missed its confirm window waits the same
way first, so a saturated host is refused rather than given a second session that misses its brief too; a reading
that can't be read once the host was over is no room (#4778). Another host's `/proc/meminfo`
(`MemAvailable`) and `/proc/loadavg` are read through a live session on it (not archived, not
failed), newest first, up to 3; a host that can't be read (no live session, failed reads, or no
`/proc`, as on a Mac) starts unchecked with the line `<host>: load and memory not readable
(<why>); starting unchecked`. `capacity --host NAME|ID` judges another host the same way.
The limits are knobs set for the hardware: `OMNIGENT_MIN_CPU_IDLE` (percent, default 10),
`OMNIGENT_MAX_LOAD_PER_CORE` (default 4, the fallback) and `OMNIGENT_MIN_AVAILABLE_MB` (default
1536, a host start's), and per host the `HOST_LIMITS` table in the script, keyed by Omnigent host name, whose row
gives `min_mb` and `max_load` (the 1-minute load average, absolute, not per core; a missing
field takes the default): `cc-experiments` 2500 MB and load 40, `oz` load 10. Any host named `epic-*` (a burst box, 4 vCPU and 8 GB) has the `HOST_PREFIX_LIMITS` row
1500 MB, load 6 and `max_sessions` 12: a start is refused once the box has that many live sessions with a turn running or queued (idle and archived ones hold no slot),
counted from the session list (bridged `claude-cloud` sessions excluded), so it holds where load and memory can't be read. A row's
`max_load` decides another host's load in place of load per core, and on this host refuses on
top of the idle-CPU judgement. `OMNIGENT_MIN_AVAILABLE_MB_<HOST>` and `OMNIGENT_MAX_LOAD_<HOST>`
(the name upper-cased, `-` as `_`) override one row for a host start. A host's Omnigent record (`GET /v1/hosts`) that sets `max_load` beats both the variable and the row. On an orchestration host (one whose Omnigent `capabilities` include `orchestration`), `start` refuses any verifier and refuses an `antigravity-native` (`agy`) session unless it is a manager (`--leads` or a manager role file); on any other host that offers it, `agy` starts under the host's usual capacity guards. A
message `start`, `send` or `relay` posts is not failed when its POST times out on a slow
server: the history decides whether it landed, within `--confirm-seconds`. The supervisor's
own posts, which read no history, still count a timeout as a failure and try again.
`relay`, `send`, `status` and `report` take a session id or a unique prefix of one (the six
characters other tools print), looked up among every session you can see, archived ones
included; a prefix several sessions share fails, listing them.

**A child that leaves its tree dirty fails the wait.** When a child on this host reports, `run`
and `wait` fail, naming each path, while its workspace has a tracked change (`git status
--porcelain --untracked-files=no`, with each file's content hash, so a further edit to a file
already changed shows) that was not there when `run` started it or `send` sent it its
follow-up; a standalone `wait` has no start listing, so any tracked change counts. The failure
says the change may be another edit in that tree since the child started, a lead's own in a
shared worktree among them. Untracked files (a verifier's
repros, gate staging) don't count, nor does a cloud child (`--pr`) or one on another host,
whose report says whether its tree was clean.

**A failed `run` or `wait` is not a failed child.** Its exit 1 can be the launcher's own
failure (a timeout on a loaded server, a killed background command) while the child works
on. A `run` that ends without a report, or a `start` whose launch fails, failed or stopped by
SIGTERM, SIGINT or SIGHUP, writes `FAILED: <code>: <message>` to the report path when no report is
there: one the child wrote, or an earlier pass's that a fix pass reuses the path of, stays, and
a later launch's line replaces an earlier one's (`<code>` is
the child's state and its `last_task_error` code, else `interrupted`, `timeout`, `blocked` or
`not-started`), so a wait on that file wakes (a wait on a reused path, on status); `wait`, `send`, `start` and the supervisor never
take that line as a report. Read the child's status first (the session id is the first line `run` printed, else
its title under your session's children); while it is running, or idle with its report
still to come, re-attach with `wait <session> <report>`, adding `--verdict` for a verifier
so a report written in stages does not end it early. `wait` has no launch time, so on a
path a pass before already wrote it returns that report at once: check the report's time
against the run's start before taking it. Start a second only for a child that failed or
is gone: two children on one item write the same branch.
An HTTP failure names the server's reason after its status (`HTTP 400 Bad Request: <message>`),
from at most 2 KB of the body read within 2 s, so a 400 tells a bad brief from a refusal.

**Whoever starts a worker collects it.** Omnigent files every child under the runner's
primary session, so a fork's or a worker's own children notify the lead, not the
session that started them. A session that starts workers keeps each one's background
`run`, or a `watch <session>...` on them, and reads their reports before it reports
itself; it does not end its work while one is still out.

What the script guards against, so do not hand-roll it with `sys_session_*`:

- A child created with a queued first message can stay idle for good (history holds only
  a `resource_event`, later sends don't reach it). The script creates the session empty,
  then sends.
- A send answers `queued`/`launching` even when the brief never arrives. The script
  counts a start only once that one line is a user message in the history, and otherwise
  abandons the session and retries once with a fresh one, titled `<title>-r<n>`.
  Before abandoning it, it polls one more `HTTP_SECONDS` (a slow server takes a POST that timed out client-side later, so at the deadline the brief is often neither an item nor pending yet) and keeps the session if the brief, or any item other than `resource_event` and `error`, shows up; one still empty after that is abandoned. While the brief sits in the session's pending inputs the grace restarts, so a pending brief holds the session. `start`'s `--confirm-seconds` defaults to 300 s (`send`'s stays 60): a busy host can take that long to show the brief.
  A signal (a caller's `timeout`) while it confirms leaves the session unarchived, since the
  brief may be in: it prints the session id on stdout and exits with the signal's code, and
  `status <sid>` says whether to wait on that session or start another.
- Omnigent refuses (409) a title an earlier child of the same parent holds, archived or
  not, such as a rerun `s120-verifier-p1`. The create then tries the next free
  `<title>-r<n>`, the same sequence the retry above uses, and prints the title it used. A create that fails (a timeout
  on a loaded server) may still have made the session, so the script looks for its title
  among the parent's children made since, and briefs that one instead of a second.
- A second `run` or `start` of a brief a live child of the same parent already holds (titled
  `<title>` or `<title>-r<n>`, and the one the last start for that report briefed with the
  same text, as `<report>.held` records) attaches to that child instead of starting another: one pass is paid for once. A
  failed or archived child doesn't count; one that already wrote the report since it was made
  is refused with the report's path, to read rather than wait on.
- A loaded or restarting server times out reads, drops TLS connections (an SSL EOF), refuses
  them or answers 502/503/504 while the child works on. Every `GET` is retried on those, with
  backoff over about two minutes; a `POST` never is, since it may have taken effect.
- A child that reads its brief as pasted text asks for a go-ahead, so the brief is a file
  and the message is one line. One that runs a command in the background ends its turn
  "waiting" and never reports; the preamble covers that, and the first turn that ends
  without a report or a question gets one nudge to poll its detached runs and write the
  report (a cloud child's says its background run may not have outlived the turn: check whether
  it posted its result, restart it only if not, and keep the turn open until it ends, #1002). `wait` fails when a second turn ends without a report, or after `--timeout` (default 3h), so the lead still wakes. A
  prompt holding the child's input (one a setting didn't turn into a denial, such as from an Omnigent that drops the flag) is
  declined, with a reason the child reads as its denial (nobody answers an unattended session's prompts), and `wait`
  says so on stderr and goes on. It fails only on a prompt whose decline is refused, or one still pending after its decline.

**Children are your sub-agents.** Run from an Omnigent session, the script creates each
child under that runner's primary session (the lead), so the owner's sidebar shows
only leads. When a child's turn ends, Omnigent wakes you with "sub-agent …
finished … Call sys_read_inbox". Don't read the inbox; end your turn. The background
command's exit carries the result, with its checks. A child no `run`, `send` or `wait` is
waiting on (its command died, or it was started elsewhere) still wakes only that untitled
notice. One that still owes its report is covered by your supervisor's registry, which `run`
and `send` armed (Supervising sessions, below); for one that owes none, keep
`watch --children "$OMNIGENT_RUNNER_PRIMARY_SESSION_ID"` running in the background.

**A child's message without a server.** `python3 scripts/omnigent_agent.py brief <brief> <report> [--cloud]
[--role FILE] [--top-level] [--pr N]` prints, reading no server, the body of the first message `start` would
send that child: its preamble (with the role line or, with `--cloud`, the role file's text), then the brief, with
no trailing newline. It leaves out the lines `start` adds once the session exists: the `AGENT_SIGNATURE` line,
the `LOOP_HEAVY_LOCK` line and the `Work on <title>` wrapper, or the pointer to a brief file. A `claude-cloud`
session reaches Omnigent only through its `omnigent` MCP tools, which the cloud bridge serves over the
claude.ai events API (the VM has no route to the server), so a cloud lead passes this text as
`sys_session_create`'s `message`.

**Top-level leads.** `python3 scripts/omnigent_agent.py start --top-level <claude|codex|AGENT>
<title> <brief-file> <report-path>` starts a lead with no parent session, still filed under
the repo's project: the owner opens it from the sidebar and talks to it, its own children
report to it, and archiving it ends only its own runner. Its brief opens with the lead
preamble: only the owner's own words, quoted with where they were said, approve, the rest
of the brief is a colleague's guidance, the lead asks the owner its own questions on its own
question card rather than in a question file, and it writes its final report to the path. The lead settles no spec and gives no merge go on its own account: an approver's word is recorded as `approve ...`, as engineering-loop's lead.md says. A followed lead whose turn ends `USER NEEDED` with a question card open posts nothing, since
the card already reaches the owner; with no card open it is reported as an `unasked` event, routed `act`, which
tells the session that started it to put a question that spans projects to the owner on its own card, or else to
send the lead back to its card. How it asks and where
it parks a question is its role's (`--role`; under the engineering loop, `lead.md`). `run --top-level` exits 1, since a lead writes no
question for `run` to return: follow it with `watch <session>`, and once its report is in,
archive it with `reap <session>`. `start --top-level --role lead` with neither `--registry` nor
`$OMNIGENT_SUPERVISE_REGISTRY` exits 2 before any session exists, since no supervisor would follow it
and a stalled turn would go unseen. Nor does it start while no supervisor polls that registry: each poll of
`supervise --registry` rewrites `<registry>.heartbeat` (the full registry file name plus `.heartbeat`, so `leads.test` and `leads.prod` keep their own; written beside it through a temp file and
`os.replace`: JSON `pid`, `written_at`, `script_sha256`, `poll_seconds`, `host`; a poll still running rewrites it each minute, up to 30 minutes, so a slow sweep keeps it fresh and a wedged one does not), and a lead start finds it missing,
unreadable, older than `max(3 * poll_seconds, 180 s)`, or naming a dead pid on this host and exits 2 with the
`supervise --registry <registry> --console` line to run. `--no-heartbeat-check` starts anyway, for tests and
debugging; the lead is then unwatched. Only a lead (`--role lead`) is checked.
A followed lead that moves its report (a new worktree) needs no registry edit: when its last message names
another `Report: <path>` that exists on this host, the `--console` supervisor rewrites that lead's line to it and
its `.brief` (copying the old brief there when none exists), keeps every other line as it was, and posts one
`report-moved` fyi naming both paths. A path this host lacks, such as a cloud lead's, changes nothing.

A cloud session started without `--pr` (`claude-cloud`, a lead or not) keeps its report file
in its VM, which no file API here reaches, so its preamble has it reply with the full report as
its last message, marked: a lead's opens with its ending line (`DONE:`, `USER NEEDED:`,
`STILL WORKING:`, `PARKED:`), a child's with a first line `REPORT`, and a child's question with a
first line `QUESTION`. A turn can end on a progress line ("Committing the fix...") or an unmarked
question, so only a marked last message counts. `wait` writes a marked report to the report path
(on the session's host), a file already there never counting, and a marked question to
`<report>.question`, exiting 3 as for a host child's question; any other turn end gets a nudge to
reply with the marked report. `report <session> [<path>]` prints a marked report and writes it to
the path, else reads the file as for a host session. The supervisor's per-child look takes a
cloud child's report or question from its marked last message by the same rule, reads no file
for it, and sends it a resume and revive line that names no file path. It takes a followed cloud
lead's ending and wait from the `report_head` of its last message and reads no file, and its post
shows that head as the report's. A session is a cloud one when its agent's harness is
`acp:claude-cloud` (its record's `agent_name`, else `agent_id`; looked up once per agent), since
the record's own `harness` is the transport, `acp`. A host session keeps the file.

**Placement by needs (#3133, #4040).** A repo declares only what a step needs: `land.needs`, capabilities such as
`env:loop-work` or `net:forge-direct` in `.gatekeeper.yml` (read through `loop_config.py` from origin's base branch),
matched against each Omnigent host's generic `capabilities` (`GET /v1/hosts`; the gatekeeper's policy.md lists the
namespaces). `start` and `run` of a session that may land place it: a lead (`--role .../lead.md`), by the policy's `land.needs`,
or any session given `--needs <capability>...` (which replaces the policy's), so in normal flow `land` is never refused
for placement. Any other child, a verifier or a worker, starts where it would without the policy (#4778), and no
`land.needs` leaves the start as it was. A cloud
agent's route must offer them: the built-in `claude-cloud` route offers `os:linux` and `env:loop-work`, and any other
route (`LOOP_CLOUD_KIND`) nothing, so a cloud agent needing more fails closed. A host session stays on this host when
it offers them; else a lead goes to the host automatic placement may pick (online, not `placement: manual`, without the
`orchestration` capability, offering every need) with the most `memory_available_mb`, named on stderr (a child, which
runs on its parent's runner, is refused naming the hosts to pass to `--top-level --host`). An explicit `--host` is taken
whatever its placement, but one that lacks a need is refused naming it and the hosts that offer it. Where no host
qualifies it fails before any session exists, naming the needs, where they were read and why each host was passed over.
No gatekeeper runs: `match-hosts` is this script's own (#4680). A `start --top-level` in a cloud session without
`--host` goes the same way to the qualifying host with the most `memory_available_mb`, never the bridge's own host;
with none it is refused naming why each host was passed over and `--host`.

`--host <name|id>` starts the lead on another Omnigent host (`GET /v1/hosts` lists them).
It needs `--top-level`, since Omnigent runs a child on its parent's runner. On a host other
than this one, `--workspace` is required, and it and the report are absolute paths on that host, never resolved or checked here; the brief goes inline
in the first message, because its file would be on this host, so a Claude lead may read it as
pasted text and ask for a go-ahead; and the report is written there, so `wait` takes its path
as given and reads it, and its `.question`, through the session's file API on that host; the supervisor's `check` and `send` do the same, and `send` deletes an answered question and writes its `.followup` file there. With `--pr <n>` (a cloud worker) the same rule holds: the report is
that host's absolute path, never made here, and `wait --pr <n>` writes the PR comment to
`tmp/loop/<its name>` here, where a report from another host is copied home (#2028).

**Verifiers on another host.** A verifier (a `--role` whose file is `verifier.md`) starts on another host
the same way, `start --top-level --host <name> --pr <n> --role <verifier.md> --workspace <clone>
<report>`, where `<clone>` is an absolute path there holding a clone of the repo and the report
is under its `tmp/loop/`. Its `--pr` names the PR it reviews, not a report channel: it writes its
report file as any child does. It starts on the host `--host` names, whatever that host's `placement`, except an
orchestration host, which takes no verifier. Other sessions holding that clone don't stop it, since it works in a detached
worktree of its own under the clone's `tmp/loop/` and never switches the clone's branch; every
other start keeps the in-use refusal. Each `--file <local>` (a proof log, the previous report) is written beside the
report there through the file API before the brief lands. `wait --verdict` reads the report
there and copies it to `tmp/loop/<name>` here, printing that path for `approvals.py verdict`;
the check that a child left no tracked change is skipped, with a line saying so, since the file
API runs no git and the verifier's worktree is its own.

A verifier `start` (`--role verifier.md`) whose brief has a `- Reviewed head: <sha>` line refuses, before any session exists, a `--workspace` whose HEAD is another commit, naming both and `git -C <ws> checkout --detach <sha>`. On another host the HEAD is read through the file API of a live session on that host; a HEAD that can't be read there or here (no live session, not a checkout) prints one stderr line saying the check was skipped, never a silent pass. With `--pr` the workspace was already moved to the PR's current head, so a mismatch asks for a new brief (`approvals.py brief <pr>`) instead. A brief with no such line, or a `--far` brief (it makes its own worktree), starts as before. A verifier start on another `--host`, or with `--self-worktree`, skips that check and starts in the workspace as it is (a remote main checkout needs no worktree made over SSH beforehand): the brief gets a `Self-worktree (zero-SSH start)` note first, telling the verifier to `git worktree add --detach` a worktree at `Reviewed head:`, run every check there so the main checkout stays clean, and remove it when done. A local start without `--self-worktree` keeps the strict check.

**Relaying to a lead.** `python3 scripts/omnigent_agent.py relay <session> <message-file>`
posts a message that owes no report, such as the owner's words for a top-level lead, and
returns at once. It reads no file but the message, so the lead may run on another host.
Exit 0: the message is in the lead's history, or a copy it has not replied to already is, so a
rerun sends no second one. A message held only by the lead's current step (a long
foreground command) is exit 0 too: the line says `queued until the session's current step
ends` and it lands then, with no further call, and a rerun sends no second copy. Exit 5: queued
behind an approval prompt it prints, until a person answers it; it lands then. Exit 4: not deliverable, and why (archived, a revive that failed, or
neither pending nor in the history within `--confirm-seconds`, default 60). Exit 7: `SENT_UNCONFIRMED`, the message was posted and a later read (the poll that confirms it) failed, so it is out and unconfirmed; run the command again, it finds the copy and posts no second one (a failure before the post stays exit 1). Exit 8: `HOST_OFFLINE`, the lead's host is offline and cannot be woken, so nothing was sent and Omnigent keeps nothing for it; relay again once the host is back (`host_online` in its info). A reaped runner is
revived in place first, as `send` does. `--unarchive` unarchives an archived lead first, so it resumes with its history (Claude's same transcript, Codex's same thread, a cloud session's same claude.ai session); without it an archived lead is exit 4. `send` does the same for an archived session the supervisor registry (`--registry`, else `$OMNIGENT_SUPERVISE_REGISTRY`) still lists, then delivers (with `--wait`, waits for the report); for one it does not list, `send` is exit 4 unless you pass `send --unarchive`. A question card (`sys_ask_user_question`)
leaves the lead free: a plain `relay` is delivered beside it (exit 0), its line names the card
still open (`send` prints the same line before it waits), and the message never answers it. A message with a line that is a question for the owner (opening `USER NEEDED:`, `needs owner:` or `question for the owner:`; quoted and bullet lines, a bare mention, `--answer` and `--from` never count) is refused with exit 1: the owner's question is a card, never a relayed line, so post it with `sys_ask_user_question` and relay only the fact and the action wanted.
**Settle it, withdraw the card.** Whoever settles a question a lead put on a card (a manager answering it, a decision made elsewhere) withdraws the card, so the owner never answers a moot one later: `python3 scripts/omnigent_agent.py withdraw <session> [<question id>]` cancels the session's open cards (or that one). The supervisor does not forward a turn end that waits on an open card (`USER NEEDED`, `needs owner`, `waiting on a card`), nor an end the lead's history already holds an item after that names the child, nor the end of an archived session, nor a failure of a worker a newer worker of its PR replaced; `reap --force` finishes such a replaced worker while its PR is open.
A question the harness blocks on (Claude's
AskUserQuestion, Codex's requestUserInput, both marked `ask_user_question` in its pending
prompts) holds every message until it is answered, so a plain `relay` waits behind it
(exit 5) and lands once it is answered: a relay that arrives while it is open must not
become its answer. `relay --answer` answers each question with the message
instead (exit 0), through Omnigent's resolve route: the turn carries on with it as the
answer. An interrupt would drop the inputs pending and, on a Claude lead, hold the message up
to 7 minutes more (kzarzycki/omnigent#14). It never answers an approval prompt.
`relay --from <name>` is a notice from a task or an agent rather than the owner's words
(a scheduled job's status line to a chief of staff): its first line says so, and it never
answers a question, even with `--answer`. A plain
`relay` sent as a message, every `broadcast` message and every `send` follow-up open with `[relayed by <the relaying session>]`.

To a lead (`omni.role=lead`), `relay` and `send` print a warning on stderr, and still deliver, when the
message names an issue (`#N`, `owner/name#N` or its URL, in the lead's own repository) outside the
lead's request: the issues its brief names, their epic, their sub-issues and the epic's other
sub-issues. A lead takes one request or epic, so an unrelated item belongs to a fresh lead. A PR
number, another repository's issue and a GitHub read that fails say nothing, since a false warning
costs more than a missed one; it costs one GraphQL call, made only when the message names a number
the brief does not.

**Checking an owner's words.** `python3 scripts/omnigent_agent.py owner-said <session>
<quote or quote-file>` pages through the session's whole history for the newest message holding the
quote (whitespace collapsed) that the owner typed: `role: user` with a `created_by`, not
`is_meta`, and opening with none of the markers an agent or Omnigent posts with (a brief's exact
first line, `Supervisor: ` and `Supervisor [`, the two relay headers, `[System:`, the revive and
nudge lines). Exit 0 prints `owner said it: <server>/c/<session> item <id> at <UTC time> by
<author>` and, on a `> ` line, the whole message, so a fragment of "no, don't …" reads as what it
is; exit 1 says the quote
is only in a posted message, or nowhere. The server stamps an API post with the same
`created_by` as a typed message, so this catches a quote taken from a relay or a post, not an
agent that posts an unmarked message into the session on purpose; that needs the server to stamp
each item's origin.

**Broadcasting.** Only a stop order is posted live: a rule change is added with `broadcast <message-file> --decisions FILE` as a bullet under `## Chief of staff decisions` in that file (the project file `.agents/loop.md`'s `Standing decisions:` line names, which leads read each turn) and posted to no session, since each live post is a wake turn re-reading about 150k tokens of context per lead; `--stop` and `--decisions` exclude each other. `python3 scripts/omnigent_agent.py broadcast <message-file> --stop [--registry FILE]
[--active-hours N] [--project NAME ...] [--host NAME ...] [--include ID ...] [--exclude ID ...]
[--dry-run]` relays one message to every followed lead in the registry (default
`$OMNIGENT_SUPERVISE_REGISTRY`), each `--include` session and, with `--active-hours`, every
top-level session of yours (not one shared with you) updated within N hours, all at once rather than one `relay` after another,
each waiting on its own delivery. It never sends to its own session, an archived one or one in a
project whose name contains "automations", nor to one with a question or approval prompt
pending (`skipped: waiting on a question`): the message would wait unread behind it. Answer
that question with `relay --answer`, or send the message with a plain `relay`, which waits behind
it (exit 5) and lands once it is answered. `--project` (matched as `start` matches a
project: exact, else ignoring case and punctuation, two loose matches an error), `--host` and `--exclude` narrow the set. One
line per target: `delivered`, `queued …`, `skipped: <why>` or `failed: <why>` (also a session it could
not read); exit 1 when one failed, `--dry-run` included, which lists the targets and sends
nothing.

**Approving a prompt.** `python3 scripts/omnigent_agent.py approve <session> [--decline]`
accepts, or declines, every approval prompt the session has pending, never a question, and
prints each tool call it answered; exit 1 when none was pending or a resolve failed. It posts
`{"action": "accept"|"decline"}` to `POST /v1/sessions/<id>/elicitations/<elicitation_id>/resolve`,
the call the UI makes. Whether an agent may approve, and on whose word, is the project's
policy.

**Reading a session.** `python3 scripts/omnigent_agent.py status <session>...` prints, per
session, its state (`turn ended`, its running status, `blocked on a prompt: <what it asks>`,
`failed: <error>`, `archived`), how many inputs wait queued, and its last assistant message (`(none)` before its first, never
the brief or an injected reminder): one call
for what a subscription notice names, in place of session info plus history. It is a
snapshot: a native Claude session reads idle while quiet mid-turn, so an idle look reads as
`turn ended`, which a notice has already confirmed. A session Omnigent reports running whose only
live background tasks are `monitor`s (a published Artifact's live updates), its last item a
finished reply at least 30 s old (a running turn persists its narration just before the tool
call that follows), reads `turn ended` here and idle to the supervisor; a shell task keeps it
running. A tool call is persisted only once it returns, so a foreground one past 30 s reads so
too; `wait` and `reap` therefore keep the server's `running`, since there a misread would end
a wait or archive a working session.

**Reading a report.** `python3 scripts/omnigent_agent.py report <session> [<path>]` prints a
file of a session's workspace through Omnigent's file API, from any host, so a lead's report on
another host costs no session. An absolute path is read on the session's host, a relative one in
its workspace; no path is the report in the session's registry line (`--registry`, else
`$OMNIGENT_SUPERVISE_REGISTRY`; neither: exit 2). A directory prints its entries one per line.
Exit 4 is a missing file (a report not yet written), 1 an offline host or any other HTTP status.

**Watching sessions.** `python3 scripts/omnigent_agent.py watch [<session>...] [--children <parent>]`,
run as a background command, exits 0 as soon as one of them ends a turn (an end that has
held for 30s, since a native Claude session reads idle while quiet mid-turn), blocks on an
approval prompt or fails, printing for each the id, title, `turn ended`,
`blocked on a prompt: <the tool call>` or `failed: <error>`, and its last assistant message. A top-level
session tells no parent when its turn ends or it blocks, and the UI's "Completed" reaches
no agent, so a session that follows one without a subscription (below) learns it this way. Handle what it printed, then start `watch` again. States a session is already in when `watch` starts are not news,
except a prompt, which is reported at once; exit 1 after `--timeout` (default 3h). It polls
every few seconds; the session stream pushes the same changes faster but per session and
without replay, which a wake does not need. A watched prompt waits for its answer: a
person's in the UI, or `approve` (Approving a prompt).

**Subscribing to sessions.** A session subscribes to another (Omnigent's
`sys_session_subscribe` tool, or `POST /v1/sessions/<subscriber>/subscriptions` with
`{"session_id": <target>}`) to have Omnigent post `[System: session <title> (<id>) ended its
turn (completed|cancelled|failed). Read it with sys_session_get_history.]` or `[System: session
<title> (<id>) is waiting on a prompt. Read it with sys_session_get_info.]` into it, once per
turn or prompt, reviving the subscriber's runner when it was reaped. A notice carries no text
of the target's, so read what it names. It is how a top-level lead's starter hears it, since
only a sub-agent's parent is told; `start --top-level` subscribes the root of its session's tree, its lead
(`not subscribed` on stderr when the subscribe fails: a server without subscriptions answers
404, a cycle or the 1,000-per-session cap 409, and a shell that does not name its session
(`OMNIGENT_SESSION_ID`, `OMNIGENT_TERMINAL_LAUNCH_SESSION_ID` or
`OMNIGENT_RUNNER_PRIMARY_SESSION_ID`; a native Codex one names none before Omnigent 567625d35)
subscribes nobody;
follow that lead with `watch`). With a registry (`--registry` or `$OMNIGENT_SUPERVISE_REGISTRY`)
it subscribes nobody and arms the lead's line with `follow` instead (Supervising sessions): a
subscription wakes its session with a full-context turn on every turn end, and most of those
change nothing. It says nothing of a session silent
mid-turn, which `supervise` still catches. Archiving or deleting either side drops it.

**Supervising sessions.** A turn end can be lost: a lead that is a sub-agent of a
chief of staff on another runner has its idle status refused (HTTP 503, the runner logging
"parent inbox is missing") until something else wakes it, so its status stays `running`
and nobody hears that it stopped, and Omnigent reaps a runner idle for an hour
(`runner.idle_timeout_s`). `python3 scripts/omnigent_agent.py supervise <session>=<report>...`
checks liveness, not only outcomes, for sessions that each owe a report. A session with no
live runner it revives in place (`revived`), then sends it the revive line, since a revive can
relaunch it with its context dropped: "Your session was restarted and may have lost its
context. Read your brief: <files>. Write your report to <report>." The files are the
registry's brief files in order, else `<report>.brief` when it exists (what `start` writes);
with neither, the line names only the report. A send of it that fails is tried again at the
session's next look. Like the resume line, it is no instruction, so a
report written for the brief still counts after it. One with no history item for
`--silent-seconds` (default 1800, three times the 10-minute limit of one tool call)
it sends the `wait` nudge once as its resume line, whatever its status says
(`resume line sent`). A session waiting on its own worker or verifier writes nothing meanwhile,
so a child of it updated within that window (`child_sessions`' `updated_at`), or a live session it
subscribes to (a top-level helper such as a cloud worker), keeps it live: silence means the whole
subtree and its helpers are quiet. It prints each of those at once and goes on. It exits 0 with one line
as soon as a session wrote its report (`report written: <path>`) or a question
(`asked: <path>`), blocks on a prompt, fails, or is given up on (`gave up`: silent again after
its resume line, which may sit undelivered behind a stuck step; silent with an input already
undelivered; or a failed revive). A report counts once newer than the session's last
instruction, so one written before `supervise` started counts at once and an earlier
phase's at the same path does not, and it counts only once the session's turn has ended,
as `run` counts it. A resume line already in the history counts as sent, so a
supervisor started again gives up on a session still silent after it instead of sending a
second. Exit 1 after `--timeout` (default 3h) with no event.

`supervise --registry <file> [--notify <session>]` runs the same check until it is stopped.
Each poll it re-reads the file: one `<session>=<report>` per line, optionally followed by the
session's brief files, each after a tab, blank lines and `#` comments skipped, a malformed line logged and skipped, the last line winning for a session listed
twice, and a missing file empty. Pairs on its command line are added to the file first. It
prints every line with the local time and, with `--notify`, posts it into that session as
`Supervisor: <line>`, which wakes the session even with no command of its own running; a
notify session whose runner was reaped is revived first, since a message to it would never
arrive. Lines wait in order until posted, and each poll posts them first, so a failed post
delays a line but loses none. A terminal event (report written, asked, blocked, failed, gave
up) drops the session's line once its own line is posted; until then the session is not checked
again. A line still waiting when the supervisor re-executes itself is kept in `<registry>.state.json` (`outboxes`, a map from the registry's full path to its lines, so registries
that share a stem never read or clear each other's) and posted
by the restarted run, so a stuck post never holds up new code: the restart follows a change of the script's content
hash as well as its mtime. A restart that is not a re-execution (a crash) finds a terminal event again, since its
registry line is still there. A restart replays no history: a `dequeued` comment of a PR that is no longer open is
not told (one issue read per candidate PR per `PR_POLL_SECONDS`; a read that fails or gives no state defers the dequeue to the next sweep), a followed lead's progress and idle clocks start from its live
history, not from the state a stale run wrote, and a worker that ended over a day before the run began is no news. An error reading the registry or a session, or
posting, goes to stderr once until it clears, and a `--timeout` window with no event logs
`no event in <n>s: <sessions>`; neither stops it, and one session's error skips no other.

`run`, `start` and `send` arm the registry named by `--registry`, else
`$OMNIGENT_SUPERVISE_REGISTRY`, writing `<session>=<report>`, replacing any line for that session.
`start` (and so `run`) writes it as soon as the session exists, before the brief is sent, since confirming
the brief can outlast the console's 60 s adoption grace (#2319); the line goes if the session is
abandoned and archived. `send` writes it once its message is in the history. `start` (and so `run`) puts its
brief file `<report>.brief` on the line; `send` appends its message file to the line's brief
files (else to `<report>.brief` when it exists), so a revived session reads its brief and then
each follow-up in order. `send` waits for its message, because until it
lands the turn before's report or question reads as newer than the last instruction,
a false event. `run`, `send` and `wait` remove the line once they return the report or a
question, since their caller has it; a race can still deliver both, and the second line is no
news. `reap` with the registry drops the line of each session it finishes, before finishing it,
so the supervisor posts `archived` only for a session someone else archived. A failed wait keeps it, so the supervisor watches on. A failed arm is a warning, since
the command's own wait still covers the session. Every edit locks the file (`fcntl.flock`), so
an arm and a drop of two sessions at once lose neither line. A drop of the same session keeps
the line when the session was instructed after the event's own instruction (the resume and
revive lines are no instruction): a `send` that
armed it again for the next brief while the event was being posted, which it does only once
that brief is in the history.

A line ending in the field `follow` (`<session>=<report>`, the brief file, `follow`: what `start
--top-level` writes with a registry) is a lead the supervisor follows, which owes no report and is
never given up on, nor revived or sent the resume line as a session owing a report is (with
`--console` its routing may nudge or revive it). Its lines go to `--notify` as the others do, but only
when they are news, so the notified session is not woken for a turn that changed nothing:
a turn end whose last message starts a line with `DONE`, `USER NEEDED` or `PARKED` (a `USER NEEDED`
line wins over an earlier `DONE` or `PARKED` one, since an ask after a `DONE` still needs its answer), once it holds
as `watch` counts an end; any other turn end only once the lead, its live children and the live sessions it
subscribes to wrote nothing for 300 s since it (`turn ended, quiet <n>s`, which covers a stall, a lead waiting on
another's merge and a question with no ending), since a lead briefed or active again within that
time was not stuck; a prompt once it has been pending 120 s across looks, since Omnigent shows each
child's prompt on its parent too and the lead answers it itself, usually within a minute (Omnigent
shows a `--top-level` session's prompt on no one, since it has no parent, so a prompt on a live
session the lead created counts as the lead's own, every such session's in one line
(`<lead> (in <n> session(s) it created): blocked on a prompt: <id>: <text> (in <session> <title>)`),
while the lead runs or its turn has ended. The creator is read from Omnigent's
`omnigent.created_by_session_id` label, which its session tool stamps, or the pack's own
`omni.created_by`, which `start --top-level` stamps with the starting session, since a REST create
records none; one listing of every session serves all leads for 30 s); a failure
at once; each once per occurrence; and `archived`, which is the
only event that drops the line, so a relay needs no re-arm. Each is posted once per message.
A restart posts an end it finds again.

The supervisor also watches the default branch of each repo the workspace of a followed lead not
marked `direct` is a checkout of (a direct lead's owner reads its landings in its session), since a lead that lands a PR between two turn ends, or writes the landing under a
`STILL WORKING` wait, tells no one, and a step owed after a landing (a restart, a rebuild, a board
update) then waits. It reads each lead's origin once through the file API (`.git/config`, or a
worktree's common dir), so on any host, and the head with `gh api repos/<owner>/<name>/commits/HEAD`
at most once a minute per repo. A head that moved is told only to a lead whose wait names a merged PR or whose `omni.pr` label is one (a `news` event the
lead acts on; a `landed` act event to the supervisor when that lead waits on it), and is otherwise only logged and
stored, so the chief of staff gets no empty turn. The line reads: `<owner>/<name>: its default branch moved to <sha>; merged
since <old sha>: #12, #13` (the `(#N)` ending each commit's subject, or a `Merge pull request #N`), naming
only the PRs the GitHub login the supervisor runs as opened, the one leads open theirs with. A move with
none (a release bot's bump, a teammate's merge, a commit naming no PR) only stores the head; a PR whose
author can't be read counts, named so, since a missed landing costs more than one extra post.
The first head seen for a repo is only stored, so a start reports no old merge; with `--console` it
is kept in the state (`heads`), so a restart reports a landing made while it was down, and only
that one. A workspace outside a checkout is not watched; a failed read is logged once and tried
again. The event is for whoever owes the step after a landing (the chief of staff under `--console`), not for other leads: they read the new base on their next fetch, since a notice wakes each with its whole context. The lead's words play no part, so `route` and `lead.md` stay as they are.
**Queue duty (#3180).** `--queue-duty <owner/name>` (repeatable) or `queue_duty` in the setup's values file `cos.yml` (`$COS_VALUES` names another; `omnigent_agent.py` reads it with one YAML reader, `values_data`) names the repos this coordinator watches repo-wide: queue and PR stalls, a red nightly, an `approved:spec` issue with no build, a dequeue no lead owns, and `queue-flake` and `queue-rejects`. The flag wins over the file; a `--stall-repo` repo counts as named. For any other repo a followed lead works in, only the PRs a lead of this setup owns (`pr_lead`) raise a stall or a dequeue; the rest is not watched, so two coordinators sharing one repo don't each hear every flag. Unset, every watched repo has duty, as before; `queue_duty: []` is set and names none.

It also watches every open, non-draft PR of those repos and of each `--stall-repo <owner/name>` (#1819): a PR
that has not moved toward landing for `--stall-minutes` (default 60; 0 turns the watch off) raises one `pr-stall`
event, which routes `act` to the notified session, the manager, who clears the blocker or cards the owner the fix it
proposes. Moving is a push (a commit, a force-push, the PR marked ready; a plain push, which GitHub gives no time, is dated no
earlier than the head's first status or check run, or the sweep that first saw the head), a verifier report (`SATISFIED:`), a go (a
green `owner` or `land` status) or a merge-queue step (`loop:queued` or `loop:dequeued` added or removed, a queue
status or check run). A PR the merge queue holds (`loop:queued` on, and a queue check on its head still running or a
queue status there pending) is waiting, not stalled, however long the queue takes (#2100). A PR carrying `loop:hold` is parked on purpose: it raises no stall, and the queue's drop of it is told to no lead and no manager, until the label comes off, when both resume as for any PR (#2316). A PR comment or review with a line `Waiting: <what> until <ISO-8601 UTC time>` declares a wait: the newest such line holds the PR quiet while its time is in the future and, once expired past the threshold, names `a declared wait expired: <what>` as a blocker (#3126). The line names each blocker it finds: a red required check (the base's ruleset; any red check
when unread), a conflict, a verdict on the head without a go (or a fix round asked with no push since), a card waiting
(a loop event on the PR's branch at `needs-owner`, a verifier question newer than the push), else `none found on
GitHub`: `o/r: PR #12 <title>: no push, verdict, go or queue step for 75m; blocker: a conflict with main: <url>`. It
reads GitHub only (`pr_stalls`): the repo's open PRs at most once in 15 minutes, and a PR's timeline, statuses, check
runs and pull only once it may have stalled (its last move plus the threshold), or again once its listing changed. It
keeps only what stops a second wake for the same stall (each PR's newest move told, in the state's `pr_stalls`), so
the same stall wakes no one twice and a new move starts a new one.

For the same repos it also runs `check stalled`, the landing checks' listing (from their copy installed beside this
skill, so it judges by the base's code), at most once an hour per repo (`STALLED_SECONDS`), in the first of their leads' workspaces that is
a checkout on this host, detached so the poll goes on, and stopped past 15 minutes (`STALLED_TIMEOUT`). Each PR it
lists (an approved, verified PR no `land` took) is said once per head and kind of line (so a go on an idle PR makes its landable line news at the same head), `<owner>/<name>: PR #N has its go and a
satisfied verdict at <sha> and is not landed: land it (`land N --only`) or flag it`, or for a verified PR idle on a go or
record it lacks, its line (`... missing: go`) and `: ask its approver for what it is missing`, a `stalled` event on that lead;
the repo's last listing is kept (`stalled` in the state with `--console`), so the next hour's sweep says nothing new
for it, and a PR is said again only once its head moved or it left the listing and came back. Since one sweep may
read a PR 15 minutes before its line is acted on, each line is first checked against the PR's live pull, check runs and
statuses (`stalled_gone`): one merged, closed, moved to a new head or held by the merge queue since is logged and not
said, nor kept as said, so a later sweep that lists it again says it; a failed read says the line as the sweep read it
(#2100). A PR a sweep could not
judge keeps what was listed for it. A PR the sweep could not judge, a failed sweep and a lead on another host are logged,
never posted, except a sweep that judged none of the repo's PRs (its last line, `<n> of <n> open PRs not judged here`):
that is said once per reason, `<owner>/<name>: check stalled judged none of its <n> open PRs: <why>`, since its silence
would read as nothing stalled.

**`--console`**, the chief of staff's console, adds what its supervisor needs and no other: a
state file, an events log, status labels, a progress deadline, settled events kept across
restarts, and routing (below). Without it `supervise --registry` writes none of them, and the paragraphs above are
all it does. With it, each event is routed once, also across a restart, and posted only when its
route sends it to the notified session (Routing, below): a terminal event found again after one
only drops the line it already settled, and a followed lead's failure or prompt is
one event per occurrence (`occurrences` in the state counts each entry into one), so the same
error again after a recovery is news and the one a restart finds again is not.

The chief of staff's console (not a manager's `<repo>-leads.registry` one) also adopts leads no
registry holds, since a lead started without one stalls unseen: each poll it reads the server's
session listing and follows every live, unarchived, top-level session labelled `omni.role=lead`
that is on neither its own registry, nor any `*.registry` beside it, nor a `leads=` file its lines
name, and that no followed lead created (`omni.created_by`, as above). It writes the session a
`follow` line and posts one `adopted` event, routed to `act`: the lead is followed from then on,
and the waiter fixes whatever started it unwatched.

A followed lead also has a progress deadline, since a lead that reads running for good, or goes
quiet a second time with the same last message, makes none of those events. Its progress,
`progress_at`, is the latest of its own history (any item but a message to it, so a nudge is
none), once it has any, a message to it that is not the supervisor's own (a relay or the owner
typing, which starts a new chain), and the activity of its live children and of the live sessions it subscribes to (its
top-level helpers, a cloud worker for one, which are no children), read on first sight, then once a minute and again when
the deadline falls due, and, once the deadline falls due, its report's last write (from its
folder's listing), so a lead already stuck when the supervisor starts is overdue at once; a
lead with neither counts from first sight. With
no progress for 20 minutes it posts `<session> <title>: no progress <n>m (<wait>)` and the
lead's first line, whatever its status reads; a lead whose wait is unknown and that was nudged
on this chain (`nudged_at`, the `progress_at` its nudge was sent at) gets a second, `no progress
<n>m after a nudge`, 10 minutes later. The
wait comes from the lead's last message: `parked` for a `PARKED` ending, the thing a `STILL
WORKING` names (`verifier`, `CI`, `worker`, `lead`, `merge`, a child's session id, or a
background task id such as `bz3jp5aod`, `b` and 8 lowercase letters and digits with one digit at
least, opening it or after `on`/`for`), else
`unknown`. A last line `Waits: supervisor|own supervisor|session <id>|#<pr>|CI|card question_<id>|until <UTC>|<Actions run URL>` (printed by `omnigent_agent.py wait-on`, which refuses any other form, and a bare `#<pr>` that this repo has no PR or issue for; a run's end is news once, and a line that does not parse is told to its lead once, with these forms) is read first and exactly (`own supervisor` is for a manager whose own supervisor wakes it: the turn is recorded and no wait on its parent, which `supervisor` is; a turn's ending is its first line that opens with `DONE`, `USER NEEDED`, `PARKED` or `STILL WORKING`, `USER NEEDED` anywhere winning, so a status block that opens `STILL WORKING` and lists a `DONE:` section is still working, not done), and a line that does not parse still decides alone: a wait on the supervisor only when it names it (supervisor, CoS or chief of staff), else none, so prose and a `CoS:` footer decide nothing; without one, prose decides: any single 32-hex id in the wait paragraph is a named wait, and `CoS`, `chief of staff` or a `CoS:` line count as waiting on the supervisor like `pm`. A `STILL WORKING` naming a UTC time (`until 2026-10-21T23:17Z`, `2026-10-21 23:17
UTC`) is a timed wait, `until <time>`: no deadline before that time plus 20 minutes, then the
named-wait rule. A last message that
is only a report's path takes its ending and wait from the report's first line, read once per
last message (a failed read is logged once and leaves them as the message gave them). None for a
parked lead, which waits on capacity, also while a lost turn end leaves it reading running; and
none while the lead is out of its turn with `DONE` or `USER NEEDED`, blocked or failed, since it
then waits on its follower, who was told. None either while every session the wait names shows
life, since the lead is waiting, not stalled: not archived, failed or gone, no question or
permission waiting on it, and a running turn (a long tool call is persisted only once it
returns), a declared background job (a monitor is none), or a last item, its own or its live
children's, within 20 minutes. A wait names a session by its full id among the lead's live
children and subscriptions or its leads (never the `--notify` session's, the chief of staff,
which is outside its follow set); for a project manager started with `start --top-level --leads
<file>` (a `leads=<file>` field on its registry line, kept on a re-arm), `lead` names every lead
that registry follows; any other word, a kind (`worker`, `verifier`) or a title word, names each
of the lead's live children and subscriptions whose title holds it as a word, and a short id
(8 hex or more) the one whose id opens with it; a background task id names the lead's own job,
alive while it declares a live background task. A named session that shows no life or is not
read, a registry or children not read, and a wait no session answers (the owner, `CI` with no
session titled so) leave the deadline as above. Each deadline is one event per
lead and `progress_at`, so new progress starts a new chain. A lead whose registry line has the
`direct` field (`start --top-level --direct` writes it at launch, `omnigent_agent.py direct <session>`
later, `--off` clears it; an owner message in a followed lead only suppresses that single turn's
relay without marking it `direct`), one the owner drives in
its own session, has no deadline at all, and nothing about it is posted: its turn ends, `DONE`
included, its questions, prompts and failures are recorded, since the owner sees them there, and
the `no event in <n>s` log line leaves it out. Its `DONE` still tells the leads registered `after=`
it, and a failed turn that lost its runner (offline, or an error naming a lost runner or host)
routes as any lead's, since the owner can't see why in that session. A direct lead that goes
offline while idle raises nothing.

`wait-on pr <n> --story <m>` also records `#<n>` as GitHub's own "blocked by" link of issue `#<m>` (REST `issues/<m>/dependencies/blocked_by`) and refuses when that link cannot be read, as where the feature is off for the repo: a blocker the supervisor cannot watch is no wait. When `#<n>` then closes or merges, the one "your wait names it" message to the waiting lead ends `#<m> is blocked by it: you can queue now`; a wait with no recorded link is told as before, and `wait-on` without `--story` reads no link.

**Routing.** With `--console` an event is not posted as a line: the supervisor routes it, by
`route`'s table (the design's § Routing an event), and settles what needs no decision itself.

| Event | Settled by | What happens |
|---|---|---|
| a default branch of a repo the followed, non-direct leads work in moved with a PR a lead's wait names or owns | rule | tell that lead (act, to the supervisor, when the lead waits on it), naming the new sha and the PRs merged since; no other lead and not the chief of staff |
| `pr-stall`: an open PR of a watched repo with no push, verdict, go or queue step for `--stall-minutes` (#1819) | rule | act, to the manager, naming its blocker; the same stall once |
| `approved-spec`: an open issue of a watched repo carrying `approved:spec` with no linked open PR and no active non-direct lead in the registry (#3195): none names it, and the session its newest spec approval or standing claim names (`Session:`) is no such lead nor in one's tree (#3970) | rule | act, to the manager, once per issue so newly approved specs are dispatched without waiting for hygiene |
| `direct-idle`: a `direct` session, or a followed lead the owner's newest message still drives or whose last turn end was recorded for the owner, that sits idle, failed or blocked for `--direct-idle-minutes` (`direct_idle_minutes` in `cos.yml`, default 240, i.e. 4 hours; 0 disables) (#3195, #3580, #3719) | rule | act, to the manager, once per idle stretch (resetting only on a new turn): the event names the session, quotes its last turn's ending and tells the manager to push it forward (read the turn, nudge the lead with the next step, card the owner only when the next step is theirs); Archive or Snooze only when its work is finished. An owner back-and-forth with shorter gaps sends none |
| `dead-runner`: `notify`, a followed coordinator/PM (`leads=` or `omni.role` in `MANAGER_ROLES`, even when `idle`/`DONE`), or an active followed lead whose `runner_online` stays `false` (while `host_online` is not `false`) past bounded auto-revive backoff retries (60 s, 180 s, 600 s; 3 attempts) (#3697) | rule | auto-revived via `retry` in place with bounded backoff; `act` escalation if revival fails after the cap |
| `host-wait-clear`: a non-direct followed lead idle past 15 m on a `STILL WORKING` host run or lock wait whose lock file is absent/flock-free (or far-host holder pid exited / zero host gate slots held) (#3697) | rule | tell that lead once per progress chain with the probe reason so it verifies completion and resumes |
| `archived-parent-child-done`: a non-archived child finishes (`DONE`, `failed`, or idle turn end) while its parent lead is already `archived` (#3697) | rule | act, to the manager, once per child end with `relay --unarchive <parent>` guidance instead of silently dropping the completion; `finish_delivered` and `sweep` also keep sessions with running children or active `STILL WORKING` leads unless explicitly force-reaped by name (`reap --force <id>`) |
| `wedged-turn`: a followed session with non-empty `pending_inputs` and zero agent progress for >= 15 m (confirmed by `running` status, pending input age, or continuous observation) (#3697) | rule | act, to the manager, once per wedged stretch with `reap --force <id>` handoff guidance |
| `retry-storm`: >= 3 finished `claude-cloud-run` sessions within 30 m for the same PR or branch whose report names no `EXIT: <n>` (#3697, #3944) | rule | act, to the manager, once per 30 m window per PR/branch |
| `start-failure`: two or more sessions on one host whose `last_task_error` is a terminal start failure (`native_terminal_start_failed`, `native_terminal_ensure_failed`) within 15 m, read from the session listing (#3805) | rule | act, to the manager, once per outage, naming the host, the sessions and the newest error line; a new burst after 15 m without one alarms again |
| `context-bloat`: an idle non-direct, non-coordinator followed lead crosses 100 assistant turns (#3697) or fills 60% of its live context window, by its `omnigent.last_context_tokens` and `omnigent.last_context_window` labels (#3995) | rule | act, to the manager, once per lead recommending rotation to a fresh session between PRs |
| a PR or session a lead's wait names settled, or a session it started reached a final state | rule | tell that lead within a minute, read from GitHub and the session; a set tells on its first failure or its last end |
| `stalled`: a PR `check stalled` lists, once per head | rule | act: the chief of staff lands it (`land N --only`) or flags it |
| `archived` | rule | its line and state entry dropped; no post |
| `adopted`: a live top-level lead no registry held, read from the server's listing, and at least 60 seconds old so its launcher has written its registry (#2181, #2313) | rule | act: followed from now on; fix what started it unwatched |
| `PARKED` after a `Park: ` message from the manager (without one: act, since the lead parked itself), a `STILL WORKING` naming its wait, an exact repeat of the lead's last event | rule | recorded; no post |
| a `STILL WORKING` that hands back to its manager: a `Handback: #<n> <what>` line, else prose saying a PR is ready (`#12 READY`, `READY FOR VERIFY`) or a PR's step is the manager's (`#12 ... is yours`, `#12 ... over to you`) (#1753) | rule | act, to the session it notifies, with what it hands back; an exact repeat: recorded |
| a `STILL WORKING` whose wait does not wake it (#1753): a wait word and a pid, a pid file or a log, output or pid path anywhere in it, naming no `--notify` or `LOOP_NOTIFY`, no child or CI; or, in a cloud session, a background subagent; no `Waits:` line either way | rule | the untracked-wait nudge (`LEAD_UNTRACKED`: wait on it in the foreground in the turn, each call under 10 minutes, since a claude-cloud session is not woken by a finished background task, or restart it detached with `LOOP_NOTIFY`); the same wait again after it: act |
| a quiet end (no ending, no named wait) | small model | mid-work: recorded; stalled: the nudge; for the owner: queued for them; no answer (a failure, no allowance left): act |
| a quiet end again with no progress since the nudge | rule | act |
| `deadline` | rule | a named wait: act, or with no live runner (nothing can end its wait) the revive, which acts only when it fails; a `card question_<id>` wait while that card is open on the lead or up its manager chain: record, and act at the deadline after it closes (#3225); unknown: the nudge, then act at the deadline after it; parked: none |
| failed | rule | the first time a revive, after it act; a transient provider error (`authentication_failed`, a Cloudflare `Attention Required` page, any 5xx such as a cloud create's 503, `overloaded`: one table, `TRANSIENT_ERRORS`) instead a revive after a backoff of 2, 5, 10, 20 minutes, then every 20, and act once the next revive would fall more than 2 hours after the chain's first failure (`rate_limit` with no reset time too); a usage limit (`hit your … limit`, `usage limit`: `USAGE_LIMIT_ERRORS`, or a `rate_limit` printing its reset) is account-wide, so it parks instead: one post `usage limit: N sessions parked, resets <time>` (or `resets unknown`) for every lead parked on it, later ones joining unreported; one parked lead revived as a probe after the same backoff, or at once at the printed reset (`resets Nov 16, 6am (UTC)`, any IANA zone); one probe runs at a time; a probe failing on the limit again parks once more, and once a parked lead ends any other way (its turn ends, a prompt, another failure, which then routes as any other) every parked lead is revived and one post says how many resumed; act once an hour past the printed reset has passed (the reset is read once, when first parked), or with none once the next probe would fall 2 hours after the chain's first failure, and no parked lead is probed after. The parked state is each lead's `retrying` (`limit`, `resets`, `told`, `probe`), so a restart keeps it |
| `DONE` with no result on its line (a bare `DONE`, even below prose), from a followed session that has its own leads registry, a manager (#2309) | rule | `done`, but the notified session is not woken: only the leads waiting on it are told, and the session stays followed. A manager with a result ends `DONE: <result>`; a turn that reports nothing may end on a bare `DONE` |
| `DONE` | rule | act, and each lead registered `after=` it is told `Supervisor: <lead>, the lead you wait on, ended: <its first line>` |
| a last message that is only a report path | rule | the report's first line read (`report`'s file API) and routed as the message; no ending: act |
| `USER NEEDED`, also below an earlier `DONE` or `PARKED` line, which it wins over, with no question card open (`unasked`) | rule | act, with or without `--decisions`: the manager puts a question that spans projects on its own card, or sends the lead back to its card; with a card open, nothing is posted |
| a question card the lead posted (`asked`) | rule | recorded; the owner answers it in their Inbox |
| a card still open `CARD_REMIND_SECONDS` (4 h) after the supervisor first saw it (`card-waiting`), once per card | rule | act, so a manager the owner told to act in their name can answer it; a lead the owner drives directly: recorded |
| an approval prompt | rule | the owner; nothing in the supervisor approves |
| a question | rule | act, for one `relay --answer` |
| a session owing a report: its outcome; its revive or resume line | rule | act (a prompt: the owner); recorded |

`archived-parent-child-done`, `retry-storm` and `start-failure` read the account's whole session list, so with two supervisors on one account each raises only the sessions its own registry holds (#3945): its `--notify` coordinator, a session on the registry, on a `leads=` registry one of its lines names, or a lead it followed until archived, or one whose `parent_session_id` chain reaches one. A session whose chain reaches none, or a parent the list lacks, raises nothing here and is logged once, since it is the other supervisor's.

The small model only routes, since its input holds a lead's own words: one `claude -p --model
<model> --tools "" --setting-sources "" --strict-mcp-config --no-session-persistence
--system-prompt <routing prompt>` call, the model and effort the loop config's `agents.helper` names (none: `claude`'s own), the event (cut to 4,000 characters) on stdin, 200 output tokens
(`CLAUDE_CODE_MAX_OUTPUT_TOKENS`), 20 s. Its answer is one JSON line, `{"route":
"none"|"act"|"owner", "why": …}`; anything else, a missing `claude`, a non-zero exit or the
timeout routes act, never the nudge, which only the model's own `act` on a quiet end sends. The standing decisions it weighs are `--decisions <file>`'s section under a
`## Standing decisions` heading, else the whole file, read at each call. At most 30 calls in a
rolling hour (`rate.model_calls`, written before each call); past them, an event routes act with
no model, a quiet end too.

The supervisor's own actions, the nudge (`Supervisor: your turn ended with no ending and no named
wait. Carry on to your next step, and end your turn with DONE, STILL WORKING naming what you wait
on, or USER NEEDED.`), the revive and telling a waiting lead, go through `relay`, which
revives a reaped runner and sends no second copy. Each is an intent in the state, written with its
budget counted (`nudges` and `nudged_at`, one nudge per progress chain; `revives`, one per lead;
`retrying`, a transient failure's chain)
before the first send (every waiting lead's tell at once) and marked done after each; one to a lead waiting on a prompt is not sent, since
it would wait unread behind the prompt, and a failed send goes to the chief of staff as act. On
a restart an intent still open is looked up in the lead's history: its text there, no older than
the intent less a minute's margin for clock skew, or still pending in its `pending_inputs`, marks
it done,
else it is escalated as act, never sent again. A state write that fails before a small-model call, an
action or a post stops it: nothing is asked or sent, what the event had settled is undone, and it
is settled again at the next poll. A budget already spent stays spent: a model call made before
a later write failed keeps its place in the hour, and the retry acts on its answer.

What needs the notified session waits in the state's `attention` queue and goes out as one post,
at most one per 5 minutes (`rate.next_post_at`, written before the post), so a restart or a
successor keeps the window: `Supervisor [act] b-<id>: <n> events`, or `[owner]` when one is the
owner's (an owner item with the same request, a prompt's text or a turn end's last message, as the last one raised for that session, kept in the
lead's `owner_item`, is `[info]`, which wakes no one), one line per event with why, then each lead's status row and the first 5 lines of its
report (read through the file API, from any host; a failed read is noted). A row gives a turn end
(`turn ended: <last line>`) once per turn, keyed on its last message's id (else its time) in the
lead's `told_turn`, and never one written before the run that first saw the lead (`seen_from`), so
a lead that never settles is not news in every post; the row then reads `idle`. The post is pending in
the state with its batch id before the send and delivered after, and its events leave the queue
only then, so nothing waiting for the owner is dropped; a session owing a report has its event
written to the queue before its registry line is dropped. A pending post (a crash or a failed send
left it) is looked up in the notified session's history by its id, a page of 100 at a time back
to its pending time, and in its `pending_inputs`: found, it was delivered; not found, it is sent again with its id, and that
retry reserves the next 5 minutes as a new post would. The
notified session's own `status.line` reads `needs you: <n>` while owner events wait. Without
`--notify` the post is printed (`would post:`), so a run on a copy of the registry shows the
routing. `--fyi post` posts every line as without `--console` too; the default, `skip`, posts
only what is routed.

A lead that waits on another is started with `start --top-level --after <session>`, which adds
`after=<session>` to its registry line; the state mirrors it as `waits_on`.

`--console` keeps its state next to the registry, named from it (`leads.registry`:
`leads.state.json`, `leads.events.jsonl`), so two supervisors in one directory never share one.

- `<name>.state.json`, schema `cos-state/1`, rewritten every poll through a temp file and a
  rename, so a reader never sees half of one, with `written_at`: under `leads` an entry per
  registry session (title, host, report, brief files, whether it is followed, `waits_on`,
  state, wait, error, ending, first line of its last message, `progress_at`, `nudges`,
  `revives`, `retrying` (a transient failure's chain: revives sent, its first failure's time, when
  the next revive is due and the event it answers; dropped once a turn ends idle), `nudged_at`, `occurrences`, the last event, the labels last written); under
  `settled` the ids of the events routed, the newest 20 per session; `intents` (each open, done,
  failed or escalated; the newest 50 closed ones), `attention`, `pending_posts`, `rate`
  (`next_post_at`, `model_calls`: the times of this hour's calls), `notify_label` and `heads`
  (each watched repo's last default-branch head). It is
  loaded on start, so a restart re-raises no settled event and keeps `progress_at`, budgets,
  open intents, the queue, a pending post, the rate windows and labels. A session gone from the registry leaves it; an unreadable file or another
  schema is a warning and a fresh start.
- `<name>.events.jsonl`: one JSON line per routed event (`at`, `id`, `session`, `kind`,
  `line`, `settled`: `rule` or `model`, `action`, `why`), so a wrong call can be found and the
  rules tuned.
- Two labels on each session, for the web UI: `status.line`, its state in under 200
  characters (`running · waits on verifier`, `turn ended: DONE …`, `blocked on a prompt`,
  `failed: …`), since Omnigent cuts a label value to its first 256 without an error, and
  `status.at`, the Unix seconds it was observed. They are written (`PATCH /v1/sessions/{id}`
  `labels`) only when the line changed or the last write is a minute old, so `status.at` stays
  fresh while the supervisor runs and the browser can mark a line from a dead one stale past 10
  minutes. Display only: never read back. A failed write is logged once and the poll goes on.

A lead supervises this way a child no `run`, `send` or `wait` waits on any more: one detached supervisor per supervising session (`--notify`
names one), with its own registry, set as `OMNIGENT_SUPERVISE_REGISTRY` for its `run` and
`send`. An in-session background command or a session cron dies when the session restarts,
and with it every wake it owed. The one-shot form serves a single check in the foreground.

**Running the supervisor detached.** A service manager keeps the supervisor running past
the session it wakes, and past a reboot. Install it as a user service with the command line
it would run, plus `--install` and the log it appends to:

```bash
python3 <abs-path>/scripts/omnigent_agent.py --server "$RUNNER_SERVER_URL" supervise \
  --registry <file> --notify <session> --install --log <log>
```

It writes a service running that same command line less `--install` and `--log`, from this
directory (an installed copy: from a developer checkout of the pack, which never sees a release, `--install`
refuses and names the installed script to run it from, #2761), then enables and starts it. On Linux that is a systemd user unit
`~/.config/systemd/user/omnigent-supervise-<hash>.service` with `Restart=always` (`systemctl
--user status omnigent-supervise-<hash>` shows it); on macOS a LaunchAgent
`~/Library/LaunchAgents/omnigent.supervise.<hash>.plist` with `KeepAlive` and `RunAtLoad`
(`launchctl print gui/$(id -u)/omnigent.supervise.<hash>`). The hash is of the registry's
resolved path, so each registry gets its own service and installing again for the same one
replaces and restarts it. `supervise --registry <file> --uninstall` stops and removes it.
`<session>=<report>` pairs on the install line are armed in the registry first, not baked
into the service, so a restart reposts none.

A job starts with a bare environment (launchd's `PATH` is `/usr/bin:/bin:/usr/sbin:/sbin`)
and without the session's `RUNNER_SERVER_URL`, so the service carries over, from the install's
environment, only what the script reads: `RUNNER_SERVER_URL`, `OMNIGENT_USER_ID`, its
`OMNIGENT_*` settings (`OMNIGENT_SUPERVISE_*`, `OMNIGENT_STUCK_SECONDS`
and the like, listed as `SERVICE_VARIABLES` and `SERVICE_PREFIXES` in the script) and `PATH`,
which finds `omnigent`, whose interpreter refreshes the token, less its entries under a temp
directory. The rest of a session's environment is its runner's state (ids, tokens, pids, log
files), which the service outlives. Naming the server with
`--server` keeps the command explicit. `omnigent_agent.py` acts on the first of `--server`,
`$RUNNER_SERVER_URL` (set by the runner in every session), and the one login in
`auth_tokens.json`. `config.yaml`'s `server:` is not read, because one account runs workloads on
several servers and a single default sends some of them to the wrong one. Outside a session with
several logins and no `--server`, the script refuses rather than guess.

On Linux a user unit starts at boot only with lingering on: the install prints
`loginctl show-user`'s `Linger` value and leaves `loginctl enable-linger $USER` to the owner,
since it changes what runs on the host while nobody is logged in.

A kill is not a stop: the service restarts the supervisor within seconds, on whatever code the checkout then holds. To pause it, stop the service (`systemctl --user stop omnigent-supervise-<hash>`, or `launchctl bootout gui/$(id -u)/omnigent.supervise.<hash>`); to pick up new code, restart it (`systemctl --user restart omnigent-supervise-<hash>`, or `launchctl kickstart -k gui/$(id -u)/omnigent.supervise.<hash>`). A supervisor its service started logs these commands, named for its unit, as its first line; one run by hand logs no such line.

An update needs no restart: when `omnigent_agent.py` is replaced on disk (a skills sync
installing a new one), `supervise --registry` re-executes itself in place with the same
arguments, at the top of a poll with nothing waiting to be posted and its state written first,
logging `restarting: <script> changed`. It waits until the file is unchanged for one poll, so a
half-written file is not taken, and a new file that does not compile is logged once while the
running copy carries on.

**Finished sessions.** `run` and `wait` finish the session whose report or verdict they
return, unless given `--keep` or, with `--pr`, not given `--no-keep` (Cloud workers: a kept
worker is finished by `reap` or `land`, below); a session that asked a question stays, since
the answer goes to it. Finishing ends the session's agent process and keeps its transcript.
It archives the session, a sub-agent too: Omnigent leaves the runner it shares with its parent up, on a build with
kzarzycki/omnigent 4dd0af32; an older build stops that runner and the parent with it.
`python3 scripts/omnigent_agent.py reap [<session>...] [--children <parent>] [--registry <file>]` finishes each
session that is done (not running, no prompt or input waiting), printing `archived` for
each and `already archived` for one finished before, and prints which it kept. It keeps an idle `--pr` worker, `--force` included, until its PR is merged or closed, saying why: `start --pr`
labels the session `omni.pr=<owner>/<name>#<n>` (a start whose label fails archives the session and fails), and
`reap` looks the PR up in that repository, never the caller's checkout; a PR it can't read keeps the worker. A verifier
started with `--pr` carries the same label, so its spend groups by PR, but neither `reap` nor `reap --merged` holds or finds one
on it: a verifier ends with its verdict. A lead's own `omni.pr` label may list several PRs, comma-joined: `python3 scripts/omnigent_agent.py own-pr <owner>/<name>#<n> [--session <id>]` adds them, in one write, to this session's (or the named one's), once, and the `--console` supervisor runs it in-process on each `waiting` `land` event it reads (gatekeeper's events.md), for the PR's lead (the one its dequeue goes to), so a merge-queue dequeue of a PR the lead lands or took over reaches it; a PR no lead owns is said and labelled nowhere (#4682). A PR that carries an `Owner:` record (engineering-loop's `loop.py claim --pr` writes it: `Owner:` and the lead's session link, nothing else) goes by the record first: a dequeue is relayed to the session it names, and for a session this server does not list (another agent tree's PR) the supervisor prints one `owned elsewhere` line and raises no event; a PR with no record is found by the label, as before. `reap` holds a labelled session until every PR it lists is merged or closed. `own-pr` checks the ref's format only, with no GitHub call per ref, so a mistyped PR number keeps the session held by `reap` until the label is fixed. A PR that waits on another agent tree carries a `Waiting on:` record with a `Deadline:` (engineering-loop's `loop.py record waiting`, #2501): past the deadline with no clearing record, the supervisor raises one `wait-due` event to the session the PR's `Owner:` record names (the lead found by label when the PR has no record), never twice for one record; for a session this server does not list it prints one `owned elsewhere` line and raises none, and a repo with no such record costs no extra call. The supervisor also sets an issue's `Session` field (the account's text issue field) from the `Session:` line of the issue's newest `Assigned:` claim record when the field is empty or differs, through the gatekeeper's GitHub adapter's GraphQL calls, which a cloud lead's claim cannot make; an account without the field is said once, a pull request has none, and a repo whose claims name no session costs no extra call (#2677). `reap` holds a labelled session until every PR it lists is merged or closed. `own-pr` checks the ref's format only, with no GitHub call per ref, so a mistyped PR number keeps the session held by `reap` until the label is fixed. A
verdict does not release a worker, since the landing gate alone judges a verdict. `reap --merged [--pr <n>]` also
finishes every live `--pr` worker whose PR is merged or closed, leaving an open PR's; the `--console`
supervisor runs it, with `--pr`, on each `ok` `land` event it reads (the PR merged), once per event, and prints its lines; `land` starts no Omnigent command (#4682). A finish that fails is printed and the rest still run, and
`reap` then exits 1. It cannot tell an idle child whose report is still
to come from a finished one, so a child whose `run` died is re-attached with `wait` (above),
which finishes it on return, never reaped. Run `reap --children
"$OMNIGENT_RUNNER_PRIMARY_SESSION_ID"` only once every child's report is in or the child is
given up, as the last step before your own report. Never `DELETE` a session: it erases the
transcript. A verifier session carries `omni.head=<sha>`, the PR head it was started on; `start` refuses a Codex verifier when any earlier verifier session of that repo, PR and head exists (running, finished or archived, not a failed one, nor an archived one whose history shows it never got its brief, #4778), linking the first session and naming the harness it ran, and a start that loses a same-second race to it is abandoned (#2987). `start` refuses a second worker or verifier of a PR while one with the same `omni.role` and `omni.pr` runs, naming it,
since a twin repeats the first's whole run on the same head; `reap --force <that session>` stops and finishes the running
one, its open PR included, and the start then goes on. An idle kept `--pr` worker is no twin: `start --pr` replaces it.

**Permission prompts.** An agent's workspace is the directory it was started in, so its
reads there, its children's checkouts included, never prompt, in any harness; its writes
there follow the permission mode (a Codex child under `--permission-mode default` has workspace-write, which allows them). So put each child's
checkout inside the workspace of the agent that starts it, in a directory the project
gitignores (where and how is the project's: under the engineering loop, `.agents/loop.md` § Worktree),
and run the child's command from there. Outside it, Claude Code prompts for a read, or denies it in auto mode (`cd <sibling>; grep ...` or a plain
`cat <sibling>/f`), which nobody answers, and a Codex child under `--permission-mode default` has a workspace-write sandbox that refuses a write.
No allow rule stands in for the layout: a project rule `Read(/../**)` or `Read(../**)` never
matches a sibling, an absolute `//…` or `~/…` rule names one machine's layout, and a project's
rules are ignored in a workspace nobody has trusted. Nor does an Omnigent policy: its native
hook maps ALLOW to no opinion, so Claude Code's own prompt still runs.

**List:** `sys_session_list`. **Close:** `sys_session_close`; where it refuses with
`session_not_a_sub_agent`, leave the finished session idle.
