---
name: property-testing
description: Write property-based tests for high-leverage invariants using a deterministic PR/verify/nightly profile contract and stack-specific references loaded on demand.
---

# Property Testing

Test universal invariants over generated inputs where edge-case permutations hide bugs, keeping PR runs fast and deterministic.

## When to use properties vs. examples

- **Use properties** on parsers, serializers, state machines, policy/gate rules, financial or math invariants, and sync/merge/idempotency logic.
- **Balance with example tests:** where a strong property covers the input space, replace repetitive edge-case permutations with the property plus 2–3 readable anchor examples and every shrunk bug regression. Keep example and acceptance tests unchanged for CRUD, UI, wiring, exact error copy, and concrete behavioral specs.

## Strength ladder (aim high)

`no crash` → `type preservation` → `invariant` → `idempotence` → `roundtrip / oracle`

Prefer the highest rung the domain supports; `no crash` alone catches only exceptions, not wrong answers.

## Two vacuous forms to reject

- **Tautology:** restating the implementation inside the assertion proves nothing because the test shares the bug.
- **Vacuity:** over-filtering generated inputs (heavy `assume`/preconditions) skips the interesting cases; construct valid inputs with domain generators instead.

## Determinism, placement, and regressions

- **Three profiles:**
  - `pr` (default when unset): fixed seed, ~50–100 examples, tens of milliseconds, so PR and merge-queue runs stay flake-free.
  - `verify`: fresh seed, ~200–300 examples, run only on the PR's property test files as a pre-merge adversarial probe.
  - `nightly`: deep fresh logged seed, 500–1,000+ examples, printing a one-command seed replay on failure.
- **Placement:** co-locate property tests beside the module's tests so affected-test selection runs them only when covered code changes.
- **Heavy stateful tests:** mark long-running stateful or model-based properties nightly-only so PR suites stay within the test budget.
- **Regressions:** whenever a property finds a bug, commit the shrunk counterexample as a permanent regression example/test so it runs on every future PR.

## Stack references

Read **only** the reference for the stack you are editing; skip the others to avoid cross-stack noise.

| Stack | Read when |
|---|---|
| [references/python.md](references/python.md) | Editing Python (`pytest` + `Hypothesis`) |
| [references/typescript.md](references/typescript.md) | Editing TypeScript / JavaScript (`vitest` or `jest` + `fast-check`) |
| [references/swift.md](references/swift.md) | Editing modern Swift 6+ (`swift-testing`) |
