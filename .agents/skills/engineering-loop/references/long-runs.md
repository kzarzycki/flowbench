# Host queue

- **Heavy runs queue.** Leads on one host share its cores and memory, and gates
  run at once slow every one of them several times over, or get the host OOM-killed. How much a host
  runs at once is each developer's own choice for their machine, not the loop's or the repo's: every
  check the gatekeeper runs (each `local-ci` and `land` step, `pre_land`, `affected-tests`, `shards
  --record`) and each of `mutate.py`'s test runs goes behind the caller's `GATEKEEPER_RUN_PREFIX` when
  it is set, a command prefix the gatekeeper never reads into (its skill's verbs.md, `local-ci`).
  Unset, every check runs at once.
- The resources package's `heavy` (its `agent-limits` skill) is the queue that prefix usually names:
  `queue.slots` in `~/.agents/resources.yml` caps how many heavy runs the host has at once (the first
  free `${XDG_CACHE_HOME:-~/.cache}/gatekeeper/gate.<n>.lock`, the files older packs used), and
  `queue.memory` holds a run while another one runs and free memory (the room left in the slice that
  caps it, else the host's) or swap is past its limit. `agent-limits` sets the prefix for the agent it
  starts when `queue` is set; without the launcher, a developer sets it in their shell.
- On a host, run any other suite, build or mutation run you start by hand behind the same prefix,
  `$GATEKEEPER_RUN_PREFIX <cmd>` (bare when it is unset), so it waits in the same queue as the gates.
  A parallel runner takes the `GATE_JOBS` the queue exports, never `-n auto` or a fixed count, since
  that many gates load the host at once and a larger share each would oversubscribe it. Lint stays
  outside the queue.
- A host child's brief may open `LOOP_HEAVY_LOCK=<path>`, one lock per lead: `heavy` takes it before
  the queue, so a lead's parallel workers run one heavy command at a time.
