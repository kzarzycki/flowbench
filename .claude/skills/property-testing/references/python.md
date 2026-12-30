# Python (`pytest` + `Hypothesis`)

## Profiles and seed logging in `conftest.py`

Register all three profiles once in the repo's `conftest.py` with `pr` as the default when unset (`derandomize=True` keeps PR CI flake-free). When `verify` or `nightly` runs without an explicit `--hypothesis-seed`, generate one seed on the controller, propagate it to any `pytest-xdist` workers via `pytest_configure_node`, and print the one-command replay in `pytest_terminal_summary` (which `-q` keeps):

```python
import secrets
import pytest
from hypothesis import HealthCheck, Verbosity, settings

settings.register_profile(
    "pr",
    max_examples=75,
    derandomize=True,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow],
)
settings.register_profile(
    "verify",
    max_examples=250,
    derandomize=False,
    deadline=None,
    print_blob=True,
)
settings.register_profile(
    "nightly",
    max_examples=1000,
    derandomize=False,
    deadline=None,
    print_blob=True,
    verbosity=Verbosity.normal,
)
settings.load_profile("pr")


def pytest_configure(config) -> None:
    profile = getattr(config.option, "hypothesis_profile", None) or "pr"
    if profile not in ("verify", "nightly"):
        return
    seed = getattr(config.option, "hypothesis_seed", None)
    if seed is None:
        workerinput = getattr(config, "workerinput", None)
        seed = workerinput["pbt_seed"] if workerinput and "pbt_seed" in workerinput else secrets.randbits(64)
        config.option.hypothesis_seed = seed
    config._pbt_seed = seed
    config._pbt_profile = profile


@pytest.hookimpl(optionalhook=True)
def pytest_configure_node(node) -> None:
    seed = getattr(node.config, "_pbt_seed", None)
    if seed is not None:
        node.workerinput["pbt_seed"] = seed


def pytest_terminal_summary(terminalreporter, exitstatus, config) -> None:
    seed = getattr(config, "_pbt_seed", None)
    if seed is not None:
        profile = getattr(config, "_pbt_profile", "nightly")
        terminalreporter.write_line(
            f"PBT profile={profile} seed={seed} — replay: "
            f"pytest --hypothesis-profile={profile} --hypothesis-seed={seed}"
        )
```

Select profiles via pytest flags (avoiding ad-hoc environment reads):
- PR / local fast run: `pytest -m "not slow"` (loads `pr` by default)
- Verifier fresh-seed probe (PR property files only): `pytest --hypothesis-profile=verify <pbt_files>`
- Nightly deep run (including heavy stateful tests): `pytest --hypothesis-profile=nightly`

## Replay and permanent regressions

- Replay any failing `verify` or `nightly` run with the logged seed line: `pytest --hypothesis-profile=<profile> --hypothesis-seed=<seed> <test_file>::<test_name>`.
- Pin every shrunk counterexample as a permanent `@example(...)` right above `@given(...)` so it executes on every future PR regardless of seed:

```python
@example(raw="")
@given(st.text())
def test_roundtrip(raw: str) -> None:
    assert decode(encode(raw)) == raw
```

## Heavy stateful tests

Register the `slow` marker in `pyproject.toml` (`markers = ["slow: heavy stateful or nightly-only tests"]`) and mark `RuleBasedStateMachine` or slow model-based properties with `@pytest.mark.slow` (with a short reason). Pass `-m "not slow"` on PR runs so fast PR suites skip them, and run without `-m "not slow"` in nightly so nightly exercises them.
