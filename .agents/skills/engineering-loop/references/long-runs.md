# Host slots

- **One heavy gate per host slot.** Leads on one host share its cores, and gates run at
  once slow every one of them several times over and starve new sessions of the capacity
  to start. So the project's test part runs behind a host-wide slot that every worktree
  shares: the template's `scripts/gate-slot`, or, in a project without it, a lock on a file
  of the same set, `${XDG_CACHE_HOME:-~/.cache}/gatekeeper/gate.<n>.lock`, around its heavy check (a lock
  frees itself however the run exits). The host has `<N>` slots, `gate.1.lock` to `gate.<N>.lock`: `GATE_SLOTS`
  when it is a whole number from 1; else, where `.gatekeeper.yml`'s `checks.cost` states what one run of its heaviest gate costs (`cores`,
  `gb` and optional `reserve_gb`, by default a quarter of the host's total memory, at least
  4 GB), the smaller of the cores ÷ the cost's cores and (total memory − reserve) ÷ the cost's GB, at least 1, since
  a gate that starts a database runs out of memory before cores; without it, a third of the cores, at least 1.
  Total memory, never available memory, so the count never moves between runs and a waiter never waits on a slot
  that no longer exists. `approvals.py heavy --plan` (the template's `gate-slot --plan`) prints the count and the
  limit that set it, and a wait for a slot says the same line. A run takes the first
  free one and waits, saying so once, only when every one is held; `GATE_SLOTS=1` keeps one heavy gate on the host
  at a time, for a project whose gate needs the whole host, and `GATE_SLOTS=off`, for a person alone on a machine
  of their own, runs every command with no lock. A parallel runner takes the `GATE_JOBS` it exports (the
  cores free at start), never `-n auto` or a fixed count, and never more than the host's cores divided by `<N>`,
  since `<N>` gates load the host at once and a larger share each would oversubscribe it.
  A land's gate step holds the landing lock while it waits, which stops every other land, so it takes a freed slot
  ahead of a waiting PR gate (a shared lock on `gate.land.lock`: `approvals.take_slot`'s docstring).
  `approvals.py`'s `local-ci` and `land` take a slot around each gate step they run and set `LOOP_GATE_SLOT_HELD`
  to its path, as `mutate.py` and `heavy` do, so a project's own wrapper under them skips its lock when that
  variable names any `gate.<n>.lock` of the directory, not only `gate.1.lock`, since it would otherwise wait on its
  own parent or hold two slots. A wrapper that waits in a plain blocking `flock` is woken by the kernel ahead of a
  polling gate, so a project that wants a land to go first takes its slot through `approvals.take_slot` (this repo's
  `tools/gate_slot.py`). Lint stays outside the slot.
  Beside it runs a short lane, a lock on `${XDG_CACHE_HOME:-~/.cache}/gatekeeper/gate.short.lock`, which
  a job expected to finish within the policy's `short_seconds` (SKILL.md, Settings; default 120) takes instead of the
  heavy one, so a two-minute job waits only for another short job, never behind a long gate: at most one heavy
  and one short job load a host at once. A short-lane run past `short_seconds` prints one overrun line, so a job
  wrongly declared short shows in its log; `short_seconds: 0` turns the lane off. `mutate.py` measures rather
  than declares (its docstring).
  A host whose heavy steps are throttled elsewhere replaces the slot with `heavy_wrapper` in the `host:` block of
  `~/.agents/loop.local.yml`. `heavy_wrapper: none` (a pod or a VM of its own, where the platform caps CPU and memory)
  runs every heavy step directly, with no slot and no slot folder. A command prefix
  (`systemd-run --user --scope --quiet --slice=loop-heavy.slice -p CPUQuota=400% -p MemoryMax=6G --`, or the host's
  own slot runner) runs every heavy step under it in the slot's place: each gate step of `local-ci` and `land`, the
  `pre_land` check, `mutate.py`'s test runs, and any command run as `uv run <gatekeeper>/scripts/approvals.py heavy
  <cmd>`, each in a call of its own (a lint step listed in `checks.steps` too), while lint run outside the gate
  (`lint-changed`, pre-commit) stays unwrapped; the step carries `GATE_SLOTS=off`, so a `gate-slot` inside it takes
  no slot either. Without the key every step takes the slot as before; a prefix whose
  command is missing (no executable on `PATH`) prints one line and runs the step unwrapped under the normal host slot settings, so the gate
  never fails for it: the host slot as without the key, or, under `GATE_SLOTS=off`, neither the wrapper nor a slot.
  Otherwise the prefix decides and is never run to probe it:
  its exit is the step's, so a busy wrapper (`flock -n <lock>` while another job holds it) or one that refuses never
  lets the step run, and one that can't be started at all (an exec error) is refused, the step not run. A prefix
  that can't be split as a command is refused naming the file. A wrapped step carries `LOOP_HEAVY_WRAPPED=1`, so a heavy call under it adds no scope of
  its own. Limits given on the scope cap each step alone; `systemctl --user set-property
  loop-heavy.slice CPUQuota=… MemoryMax=…` caps all of them together. A database server's backend runs in the
  server's own cgroup, so wrapping its client caps only the client. The block's other keys (the `orchestration`
  capability, `max_load`, `min_available_mb`, `max_swap_used_mb`, `load_wait_seconds`), which admit or refuse a heavy
  step by the host's role, load and memory: the `gatekeeper` skill, Host config (its SKILL.md).
