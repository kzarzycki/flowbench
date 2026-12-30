# TypeScript (`vitest` / `jest` + `fast-check`)

## Profile helper

Centralize `numRuns` and `seed` in one small test helper so PR runs stay deterministic (`pr` default), unknown `PBT_PROFILE` values fail closed instead of silently running `pr`, and `verify`/`nightly` draw fresh logged seeds with one-command replay via `PBT_PROFILE` / `PBT_SEED`:

```ts
import fc from "fast-check";

export type PbtProfile = "pr" | "verify" | "nightly";

const PROFILES: Record<PbtProfile, { numRuns: number; fixedSeed?: number }> = {
  pr: { numRuns: 75, fixedSeed: 42 },
  verify: { numRuns: 250 },
  nightly: { numRuns: 1000 },
};

export function pbtParams(profile?: PbtProfile): fc.Parameters<unknown> {
  const raw = profile ?? process.env.PBT_PROFILE ?? "pr";
  if (!(raw in PROFILES)) {
    throw new Error(`Unknown PBT_PROFILE=${JSON.stringify(raw)}; expected one of: ${Object.keys(PROFILES).join(", ")}`);
  }
  const cfg = PROFILES[raw as PbtProfile];
  const envSeed = process.env.PBT_SEED ? Number(process.env.PBT_SEED) : undefined;
  if (envSeed !== undefined && !Number.isInteger(envSeed)) {
    throw new Error(`Invalid PBT_SEED=${process.env.PBT_SEED}; expected an integer`);
  }
  const seed = envSeed ?? cfg.fixedSeed ?? Date.now();
  return { numRuns: cfg.numRuns, seed, endOnFailure: false };
}
```

Select profiles via `PBT_PROFILE` (defaulting to `"pr"` when unset):
- PR / local fast run: `vitest run --exclude '**/*.nightly.test.ts'` (fixed seed `42`, `numRuns: 75`, skips heavy stateful files).
- Verifier probe (PR property files only): `PBT_PROFILE=verify vitest run <pbt_files>` (fresh seed, `numRuns: 250`).
- Nightly deep run (including heavy stateful tests): `PBT_PROFILE=nightly vitest run` (fresh seed, `numRuns: 1000`).

## Replay and permanent regressions

- On failure, `fast-check` prints `{ seed, path }` and the shrunk counterexample; replay in one command with `PBT_PROFILE=<profile> PBT_SEED=<seed> vitest run <test_file>` (or pass `{ seed, path }` directly to `fc.assert`).
- Commit every shrunk counterexample as a dedicated `it("regression: ...", ...)` anchor test beside the property so it runs on every future PR.

## Heavy stateful tests

Keep `fc.commands` / model-based properties in `*.nightly.test.ts`, excluded from PR runs via `--exclude '**/*.nightly.test.ts'` and included in nightly runs so fast PR suites stay within the test budget.
