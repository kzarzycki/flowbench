# Orchestrating with native subagents

The default backend for plain Claude Code, T3code, and any harness with built-in
subagents: zero external server or setup required.

- **`spawn` (start / message / list / close):** start your harness's own subagent tool in
  the background, working in the item's worktree. The first message is the role file's path
  plus the specifics (spec and item, worktree, branch, base, report path). Name agents by
  spec, item and role (`s120-parser-worker`, `s120-verifier-p1`: one verifier per pass).
  Message via the harness's send-to-agent operation while live (otherwise start a fresh
  subagent pointing at the earlier report), inspect live agents through the harness's
  background-task list, and close each agent once its final reply arrives.
- **`await`:** end your turn while background subagents are live. The harness wakes you
  with each subagent's final reply (the report path); read the report then. Because there
  is no external server, pending children do not wake you if the parent CLI exits.
- **`watch`:** no always-on daemon runs once your CLI closes, so external waits (CI runs,
  PR merges, timers) run as foreground/background checks inside the active session or
  resume when the user returns.
- **`place`:** single local host; match capability requirements against the `host:` block
  of `~/.agents/loop.local.yml`.
- **`session_url`:** none (unset). A native subagent session exposes no session URL and
  therefore cannot satisfy a project policy that requires one; whether a session URL is
  required is the consuming project's own policy decision.

## A child of another model family

This backend starts only native subagents of your own harness. A child of another model
family (which role does is the caller's policy: under the engineering loop, its
SKILL.md, Independent verification) is the Omnigent backend's
(the `omnigent-agents` skill); never start it with a bare CLI (`claude -p`, `codex exec`,
`omp`, `gemini -p`, `agy -p`) from a tool call, since nothing then lists, watches or
closes it. Without Omnigent, a fresh native subagent of your own harness is the only
child to start.

## A heavy run in the Claude cloud, with no Omnigent

A native subagent's Bash has no terminal, so a bare `claude --cloud "<task>"` exits 1 at once with
`--cloud requires an interactive terminal`. `scripts/claude_cloud.py` (the cloud-run skill's, which this skill's forwarder runs; `run -- <command>` returns a command's exit code) is the route that needs
only the host's Claude Code login, `git` and `gh`:

- **`start <task file> [--branch <b>]`** pushes the branch, runs `claude --cloud` under a pseudo-terminal
  (`script`), prints `session <id>` and `url <url>` from the recorded output and exits with claude's exit
  code. The task text asks the session to push its commits and post one comment on the branch's PR holding
  each command's exit code and failures: wait on that with `gh api repos/<owner>/<repo>/issues/<n>/comments`
  or `gh pr checks`, since nothing here reads a cloud session's output. With no cloud environment for the
  project it prints one line, naming `mise run claude-cloud:setup` (the project's wrapper of `claude_cloud.py
  setup`), and exits 2; run the step locally then and say so in one line.
- **`setup [--secret-as-variable] [--no-proof]`** is what a colleague runs once, and again after the
  definition changes. It makes or updates their own cloud environment from the committed
  `.claude/claude-cloud-environment.json` (`name`, `setup_script`, `network`, `variables`, `registries`, `proof`) and
  setup script `.agents/scripts/cloud-setup.sh` (or the definition's `setup_script`), adds each registry's token as a
  network secret (replacing the host's), pins the checkout and proves the result with one cloud run. A registry's token
  is read from `fnox -P claude-cloud get <secret>`, else a hidden prompt, and never printed or written to disk. When
  the network-secret endpoint, which is undocumented, fails, setup stops and names `--secret-as-variable`, which
  stores the token as an environment variable instead, inside the VM. `variables` holds no secret: a value that looks
  like a token is refused before any request.

`omnigent_agent.py claude-cloud-env <checkout>` (alias `cloud-env`) is the same environment step without the
secrets and the proof; both go through `scripts/claude_environments.py`.
