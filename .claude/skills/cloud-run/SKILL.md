---
name: cloud-run
description: Run a command in a Claude cloud session on a pushed head and get its exit code, and set up and check a repo's own cloud environment, with no loop or Omnigent - claude_cloud.py run, check, setup and start, plus the hook that sends a heavy test run there. Use when a test suite, build or check should run in a Claude cloud session instead of this host, when setting up a project's cloud environment, or when a heavy run was refused on the host.
metadata:
  requires: "python3 git gh claude"
---

# cloud-run

Run one command in a Claude cloud session and get its exit code back. It needs this host's Claude Code login, `git`, `gh` and
`claude`; the loop and Omnigent are not involved (they use this package, not the other way round).

| Command | Does |
|---|---|
| `python3 scripts/claude_cloud.py check [--checkout DIR]` | says whether `run` can run here: a pinned environment, a clean pushed HEAD; exits 0 when it can |
| `python3 scripts/claude_cloud.py run [--checkout DIR] [--timeout S] -- <command...>` | runs the command in a cloud session on HEAD, prints the last 30 lines of its output and exits with its code; **125** when the cloud route itself failed or was refused (a command's own code is never 125 here) |
| `python3 scripts/claude_cloud.py setup [--secret-as-variable] [--no-proof]` | makes or updates the project's cloud environment from the committed `.claude/claude-cloud-environment.json`, pins the checkout to it (the untracked `.claude/settings.local.json`) and proves it with one run |
| `python3 scripts/claude_cloud.py start <task file> [--branch <b>]` | starts a cloud session on a task with no terminal; its results come back through the branch and its PR |

`run` refuses before any session exists, naming the way out, and never pushes for you: a checkout with no pinned environment
(an unpinned `claude --cloud` starts in another project's environment, without the project's tools), tracked changes, a
detached HEAD, or a HEAD its branch's remote does not hold, since the session clones from the remote. Commit and `git push`,
then run again. On a 125 run the command on this host and say why; `--timeout` stops only the local wait, so the session can
still push its handoff branch later (`claude-cloud-run/<user>/...`, safe to delete).

## The hook

The `cloud-run-hooks` package (Claude Code only) ships `cloud_run_guard`, a PreToolUse hook on Bash that refuses a heavy test
or check run on the host (`pytest` with no test file named, `mise run test*` or `check*`, `make test`, `npm test`, `cargo
test`, `go test`, `tox`, and the like) and names the exact `claude_cloud.py run` call. A command prefixed
`LOOP_HOST_RUN=<reason>` is the host fallback and always runs, and a cloud session is never refused. It acts only in a checkout
whose environment is pinned; with no pin it lets the run through with one line naming `setup`. Its switch is this package's
own setting, `.agents/cloud-run.yml` (a `cloud-run.local.yml` beside it for this checkout, then the same two files under
`~/.agents/`; the highest layer that sets a key wins):

```yaml
guard: off                  # on when absent
ignore_branches: [spike/*]  # fnmatch globs of branches whose heavy runs stay on the host
```

It reads no loop config and no Omnigent setting, so a project without the loop gets its heavy runs sent to the cloud too.
