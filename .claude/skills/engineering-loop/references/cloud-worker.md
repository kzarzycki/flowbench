# Cloud workers

## Cloud worker

With `.agents/loop.yml`'s `cloud.worker: <agent>` (and optionally `cloud.gate: <task>`), the lead runs on
the host and the workers run in the cloud, with the verifier in the worker's VM unless `placement` says otherwise (SKILL.md, Where work runs), as sessions of `<agent>`, a registered
Omnigent agent whose tools run in a cloud VM, which the lead starts. Without `cloud.worker` the
same holds with `claude-cloud` as the agent and the policy's `checks.full` as the gate, so a project
needs no setup before its heavy runs leave the host. The cloud worker's test run is one rule: `affected-tests` when `.gatekeeper.yml` has `checks.changed`, else `cloud.gate`, else the policy's `checks.full`. `cloud.worker: none`,
with the project's reason in a comment beside it, keeps workers on hosts: nothing in this section applies
and every role file reads as written. `cloud.env: <name>` names the project's cloud environment, the one
whose setup installs its tools: `start` and `launch-dir` resolve the name on the host's claude
login to that environment's id, so the config holds no id of one account; with no `cloud.env`,
a `start` refuses a checkout that names none, and `launch-dir` pins the environment named after the repository, never the account's `Default` (#3751). orchestrating-agents'
`omnigent_agent.py cloud-env <checkout>` (also `claude-cloud-env`) creates the environment, or updates it,
from the checkout's committed `.agents/scripts/cloud-setup.sh` (or the script `cloud.setup_script` names) and `.claude/claude-cloud-environment.json`, with no secrets; a colleague without Omnigent runs `claude_cloud.py setup` (a project's `mise run claude-cloud:setup`), which adds the private registries' network secrets and a proof run. The split takes coding,
compiling and unit tests off the host. What stays there is what the VM can't do: every
thread resolution, since GitHub's GraphQL API answers 403 in the VM (`approvals.py` reads REST
there, so its `check`, `local-ci`, `verdict` and `land` also run in the VM, `land` on a base that requires GitHub's merge queue with no key, and on a signed-squash repo only with its `signing_key_env`); the signed land without that key, since the VM holds none; a verifier of the other family, since Codex
has no cloud bridge, unless it runs in the worker's VM, the default (Verifier in the worker's VM, below); anything that needs a device, a simulator, an emulator, a browser login
or the owner's private network.

- **Who does what.** The lead runs intent, spec, the branch and draft PR, `check build`,
  triage, the fetch and merge (or fast-forward) of each worker's reported branch into the
  PR branch, the instance, the verdict's post, thread
  resolution, `land` and acceptance. The worker's affected-test run (worker.md, Gates and push; on a fix round too)
  runs in the worker's VM, on its checkout and build; `placement` never moves it, since it places the verifier only; a `local-ci --record` pass it makes (its one run on its final head, worker.md, Report, and where references/check-rules.md, Records a head still needs, needs one: a `head_proof`, a `host` step) is reused by the host's
  `local-ci <pr>`, `check merge` and `land`, and its `affected-tests --record` run is the record R6's floor reads. The worker codes and compiles, runs `mise run <task>`,
  its affected tests (what the VM can run: compile, unit tests, headless web tests on its
  Chromium), before each push, and pushes to the `claude/…` branch its session was given,
  since a cloud session declines any other branch without its own user's permission and a
  peer's brief is not that; no brief names another push target. A worker's `local-ci --record`
  pass is pushed as its record branch as a host's is, and the host's `local-ci <pr>`,
  `check merge` and `land` reuse it from there, so nobody pastes or copies the record. Its brief names the role
  file by its path in the repo, since the host's worktrees and paths don't exist in the VM. The verifier runs in the worker's VM by default (SKILL.md, Where work runs), else on a host in a detached worktree at the head, or on another eligible Omnigent host (`placement: auto`), as lead.md step 7 says.
- **The PR is the interface for content.** The code is the worker's pushed branch; reports, logs and verifier output are never pushed, only posted as comments (a file too large for one goes in a follow-up comment, or is trimmed with its path named). Its
  report is one comment on the PR: its branch and head SHA, each light-gate command with its
  exit code, what it left out and why. If the post fails, since the session's proxy-injected
  `GH_TOKEN` can expire 10 to 20 min in, its reply is `UNPOSTED REPORT` and then the body
  verbatim, and the backend's `wait --pr` posts it from the host. omnigent-agents' `--pr` (Cloud
  workers) has the worker post it and writes it to the report path on the host, so the lead
  reads a file as for any worker. The verdict is the review `approvals.py verdict` posts.
  The verifier names its evidence (screenshots, logs, result bundles) in its report, and the
  lead attaches its media to the verdict comment with `gh pr comment --attach` (gh 2.99.0 or
  later, as the `demo` skill does), giving alt text for an image only (`--attach
  './shot.png#The error state'`), since gh refuses it for a video and `approvals.py` refuses
  a screenshot posted as a release asset; logs and bundles too large for a comment stay
  named files in the report. So the worker fixes a failure from its diagnostics without the
  host.
- **Control flow is the lead's own.** It starts the worker with `run --pr` (from a
  host without the worker's harness, `start --top-level --host <host> --pr`, then
  `wait --pr`), which keeps the session, and `--no-keep` where it won't be sent to again, follows its turn end, and sends a fix list or a failing log, naming the
  review or comment to read, to that kept worker with `send --pr --wait` while it is still there,
  since a fresh session is a fresh VM, clone and build and a kept one revives with its clone;
  else as a fresh `run --pr`. Nothing in
  the cloud calls the host, through MCP or otherwise, since such a tool can drop mid-run and
  stall the work, and nothing new watches the PR.
- **Wait on the signal, not the turn.** A cloud worker's gate (its one run on its final head, and where references/check-rules.md, Records a head still needs, needs a record) and verifier post their own
  end on the PR, so wait on that rather than on the worker's turn, which may end before its run
  does: orchestrating-agents' `omnigent_agent.py wait-for --pr <n> --until gate` settles when
  the PR's current head has a pass (the record branch `local-ci --record` pushes, or a green
  `gate` status; exit 1 on the `gate` failure status a failed `--record` run writes), and
  `--until verdict` when a comment or review naming the head on its `Head:` line holds a
  `SATISFIED:` line (exit 1 for `no`, or for a `## Verifier question` posted after the head's
  commit), printing the URL it read. Both read REST only, so they run from a launch dir with no
  working tree. The newest gate signal wins, so a failure after a recorded pass is exit 1, and
  `--since <ISO time>` ignores signals older than a run restarted on the same head. Exit 6 is the
  budget: call it again. Where the failure status cannot be written (a cloud VM's proxy refuses
  status writes), a failed run reads as exit 6 until the budget; with `checks.steps`, exit 0 is one
  step's pass, and `local-ci <pr>` says whether the whole gate has one.
- **Proof.** The worker proves what the VM runs. The host-only tests the change needs (emulator,
  simulator and device tests), the instance, the acceptance examples and the evidence are
  the lead's and the verifier's, on the host. A failure there costs a round trip (relay,
  fix, push) instead of a local rerun, so it goes back with its diagnostics on the PR.
- **Host builds.** The host compiles at most once per verifier pass, for the host-only tests and the
  instance build together, plus at most one compile for the verifier's mutation check, since
  taking builds off the host is the split's point; a worker's iterations compile only in the
  cloud.
- **Nothing on GitHub names a host or a path, except an Omnigent session link**: not the report,
  the verdict, the evidence or a brief's text quoted there, since a public repo publishes them. A
  session link (`<scheme>://<host>[:port]/c/<32 hex id>`) may go in issues, PRs and comments, and the
  deny-list check lets a term inside one through; the same host name outside a link, and any
  filesystem path, still stay off GitHub.
- **Verifier in the worker's VM.** With `placement: same machine` (the default) and `cloud.verifier: worker session`, the verifier of a
  Claude-written PR is Codex run in the kept worker's VM, in its checkout, so a pass reuses the clone, the
  installed tools, the build and the running containers instead of paying for them again on a host; the sharing a
  host verifier gets from lead.md step 7's shared worktree.
  A Codex-written PR gets Claude there (`verify --harness claude`), as does a Claude-written one when Codex can't
  run (same-family, named so in the verdict); it runs on the session's own Claude login, so `seed` stays Codex-only.
  `scripts/cloud_verifier.py` does it, and its docstring has each command. On the host, `login` once, then
  `seed` before starting the worker: it stores a copy without the refresh token in the cloud environment,
  of the host's own Codex login when that has a day left, else of a login of its own that it keeps fresh, so no VM
  can break a login for the others. A host login with under `--host-refresh-days` left (default 3) is refreshed in
  place, the way the Codex CLI does it, in one atomic replace of the host's `auth.json`; a refused refresh exits 2
  and names `codex login`. `--env` repeats, to seed every environment in one run. To keep them fresh without the
  owner, run `seed` every 2 days as an Omnigent scheduled task on the host that holds the login, on a small model,
  keeping the run (`sys_session_keep`) when it exits non-zero. The script never prints a secret's value, in its own output, a
  traceback or the verifier's, and a refused seed is described by its length, hash and days left, which is how to check one. A proof run of the verifier itself (a smoke brief that only checks the harness receives the brief) adds `--no-post`: the report and the JSON line print and no comment is posted, so no `SATISFIED:` comment that looks like a verdict is left on the PR. In the VM, `verify --pr <n> --brief <file>` refuses a tree with uncommitted changes outside the report's folder, checks out the
  PR's head, runs Codex on the brief and posts the report as a PR comment. The worker's session only carries
  the pass: the lead sends it the brief `loop.py brief` prints, with `send --pr --wait`, asking it to save the
  brief to a file, run that command detached, poll it and end its turn with the URL it prints, changing and
  reviewing nothing itself. `wait --pr` writes the comment to the report path, and the lead posts the verdict
  from it as for a host verifier. The VM has no Codex configuration: `cloud_verifier.py` reads the loop config's
  `agents.verifier` itself (the VM's `~/.agents/loop.yml`, which `seed` exports from the host's setup, and the checkout's
  `.agents/loop.yml`; `by_risk` by the PR's rating, the `fallback` entry on the pass's harness), and `--model` and
  `--effort` outrank it; with no model resolved, or a config that does not validate, the pass exits 2 before any CLI
  runs, never on the CLI's own default. It also passes `--requested <unix seconds>`, the time the lead asked for
  the pass (`date +%s` when it sends the brief), so the comment's `Seconds:` footer and the run's JSON line can
  show how long the pass waited to start. Exit 3 means the verifier stopped on a question, posted as that
  comment: answer it and send the pass again. Exit 4 means the pass left the checkout changed, whatever else it did (the
  verifier's leftovers, or a checkout that failed part way): the script deletes and restores nothing, since git
  can't say which leftover hides an older file, so the checkout stays as it is, named in the output, and the
  worker puts it back before the next pass, which refuses a tree with changes. Exit 1 is a failed pass: Codex failed (a login that ran out shows here, in its output),
  wrote no report, or the comment could not be posted. Exit 2 names a missing precondition, such as a session
  without a login: seed again and start a fresh session, since a session gets the login when it starts. The project accepts
  three things with the line: the author's session starts its own verifier, though the script, not the
  session, picks the head and posts the report; the environment holds a ChatGPT login that every process in
  the VM can read, good for up to 10 days, so it suits PRs the owner's own agents wrote and not ones from
  forks; and the carrier spends its quota while it waits.
- **agy verifier in the worker's VM.** When Codex has no quota, `scripts/cloud_verifier.py verify --harness agy`
  runs Antigravity's `agy` (installed in the VM with its public install script when missing) on the same brief,
  checkout, report and PR comment as the Codex pass, on the owner's Google subscription login and no API key, headless
  as `agy -p` with `--model` (the loop config's model for agy: its `agents.verifier` entry or `fallback` entry on
  `agy`, never another harness's), `--effort` and a `--print-timeout` (a run with no login prints nothing and waits
  until killed, so the pass checks for the login first and always bounds the run). The one placement choice is
  `agy_route` in that script: a cloud VM whose environment opts in to proxy auth, or that already holds a login file,
  runs the pass there; a cloud VM with neither prints one line (`no agy login in this environment`) and exits 5, and a
  worker on a host runs no pass here (exit 5, no line): in both, start it on a host (`omnigent_agent.py start
  --harness agy --host <name>`, lead.md step 7). Never fall back to a Claude verifier silently.
  - *Proxy auth (#4655):* the VM never holds a Google credential. The project opts its environment in with
    `"agy_proxy_auth": true` in `.claude/claude-cloud-environment.json`, which also lists agy's install hosts
    (`antigravity.google` and the auto-updater's `run.app` host its `install.sh` calls); applying the definition
    allows agy's two Google hosts and drops the old route's login variable from the environment. In the VM,
    `ensure_agy` writes a placeholder login to `~/.gemini/antigravity-cli/antigravity-oauth-token` in the shape agy
    writes (`auth_method`, `id_token_email` and a `token` object): a placeholder access token, no `refresh_token` key
    (a placeholder one makes agy refresh first and fail with `invalid_grant`) and an `expiry` decades out, so agy makes
    no refresh call; and `~/.config/antigravity/credential-user-scope` holding `00000000000000000`. Both files are
    mode 0600 in 0700 directories, the configuration a live probe with agy 1.6.0 got a model reply with. With `AGY_CLI_FORCE_FILE_TOKEN_STORAGE=1` (which the script sets for `agy`) agy reads that file and
    tries no keyring. The Claude cloud proxy adds the real `Authorization: Bearer <access token>` outside the VM, from
    the environment's network secrets on `daily-cloudcode-pa.googleapis.com` (model calls) and `www.googleapis.com`
    (agy's user-info call).
  - *Host refresher:* on the host that holds the owner's agy login, omnigent-agents' `scripts/agy_cloud_token.py
    --checkout <checkout>...` reads that login, refreshes it first through `agy models` when its access token (an
    hour long) has under 40 minutes left (it marks the token's `expiry` past, since agy refreshes only an expired
    login, and puts the login's own expiry back when no refresh happened), and replaces the bearer secret on both hosts
    in each opted-in environment, one secret per host; a checkout whose definition does not opt in is skipped and its
    environment untouched. Each checkout's environment is the one `omnigent_agent.py claude-cloud-env` resolves for it
    (the loop config's `cloud.envs.<owner/repo>` or `cloud.env`, else the definition's `name`, else the repository's).
    It never pushes a token with under 10 minutes left: a login it can't refresh, or one that comes back unchanged or
    that short, exits 1 and changes no secret, so cloud agy calls fail within the hour until the owner signs in to
    agy on the host again; nothing outside the VM stays authorised. Exit 2 means no checkout given opts in, nothing
    was sent. Run it every 30 minutes as an Omnigent scheduled task on that host, on a small model, keeping the run
    (`sys_session_keep`) when it exits non-zero, as `seed` runs.
  - *What it leaves:* code in the VM can still make Google calls as the owner through the proxy while the token lives,
    to any Google API its scopes reach on `www.googleapis.com` (a network secret covers a whole host: the API refuses a
    path), but it can't read or copy the token. A login file already in a VM that has not opted in still counts, and
    is redacted from all output.
  - *Model and effort:* `--model` and `--effort` go to `agy` as given (an id from a host's `agy models`).
    `agy -p` ignores stdin, so the brief is its prompt argument. **Open:** that a host's id works in a VM,
    which one pass with a login shows.
- **Verifier on a Codex Cloud thread.** With `placement: same machine` and `cloud.verifier: worker session, else codex thread`, a
  pass with no worker VM to carry it (the PR has no Claude cloud worker, or Claude tokens are short) runs on a Codex Cloud
  thread, driven from the host: `scripts/cloud_verifier.py thread --pr <n> --brief <file> --model M --effort E`. The
  host's own Codex login goes to OpenAI's endpoint only, never to a VM. It starts a thread (a VM that keeps its files and
  Docker images), checks out the PR's head there, writes into that checkout each `- Proof log:` file the brief names by a relative path
  inside the lead's checkout (a fresh clone has no `tmp/loop/`), sends the brief as a turn, reads the report back from the thread's
  checkout (else the final message) and writes it at the brief's `- Report:` path on the host; the lead posts the
  verdict from it as for a host verifier. It prints the weekly Codex quota before and after, the thread id and its
  environment id; a later pass passes `--thread` and `--env` to run on the same machine. Use the routes in this order:
  the worker's VM when a Claude cloud worker holds the build, the thread otherwise, a host verifier last. Never for a
  Codex-written PR: it needs a Claude verifier. The endpoint is undocumented and may change, so every surprise ends
  in exit 2 ("use route 2 or the host verifier"): take that exit as the cue to use the next route, never to skip the
  verifier. Exit 1 is a pass that wrote no report with a `SATISFIED:` line.
- **Auto-fix stays off on loop PRs** (a cloud session that subscribes to its own PR), since it
  pushes fixes and replies on threads by its own judgment, which is the lead's triage, and the
  lead already briefs the worker on each fix.
