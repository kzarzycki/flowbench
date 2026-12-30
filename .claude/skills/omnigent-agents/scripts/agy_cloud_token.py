#!/usr/bin/env python3
"""Keep agy's network secrets fresh in each Claude cloud environment that opts in to agy proxy auth (#4655).

    python3 scripts/agy_cloud_token.py [--checkout PATH]...

Docs: omnigent-agents' SKILL.md (agy proxy auth) and engineering-loop's references/cloud-worker.md (agy verifier in
the worker's VM, which states when it refreshes, what it pushes and its exit codes); tests in
omnigent/tests/test_agy_cloud_token.py.

Run on the host that holds the owner's agy login, every 30 minutes. Each `--checkout` (default: .) whose committed
`.claude/claude-cloud-environment.json` has `"agy_proxy_auth": true` names an environment, resolved as
`claude-cloud-env` resolves it (`claude_environments.environment_name`); every other checkout is skipped.

It reads the host's agy login (`~/.gemini/antigravity-cli/antigravity-oauth-token`: `auth_method`, `id_token_email`
and a Go oauth2 `token` object). Under `REFRESH_UNDER` left, it marks `token.expiry` past and runs `agy models`, which
refreshes an expired login, and puts the expiry back when no refresh happened. A token unchanged or under `PUSH_MIN`
left exits 1 before any secret changes. Then it replaces the bearer secret on each of `AGY_SECRET_HOSTS` in each
opted-in environment (`claude_cloud.Secrets.replace`). The token never reaches a command line, the output or an
error message. Exit 0 all updated, 1 the login or an environment failed, 2 no checkout opts in.

Standard library only, plus `agy`, `git` and `claude` (the Claude Code login, for the environment API).
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import shutil
import sys
import time
from collections.abc import Callable
from datetime import datetime
from pathlib import Path


def _cloud_run_scripts() -> Path:
    spec = importlib.util.spec_from_file_location(
        f"{__name__}_installed", Path(__file__).resolve().with_name("_installed.py")
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.installed("cloud-run")


def _load(name: str):
    path = Path(__file__).resolve().with_name(f"{name}.py")
    if (
        name == "claude_cloud"
    ):  # the cloud-run skill's (#4758), found as omnigent_agent.installed finds a sibling skill
        path = _cloud_run_scripts() / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"{__name__}_{name}", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


CC = _load("claude_cloud")
ENVS = CC.ENVS
LOOP = _load("loop_config")
Refused = ENVS.Refused
LOGIN = Path(".gemini/antigravity-cli/antigravity-oauth-token")  # under the home directory
# seconds left under which the login is refreshed: past the next 30-minute run
REFRESH_UNDER = 40 * 60
PUSH_MIN = 10 * 60  # seconds left under which a token is stale, never pushed
EXPIRED = "2000-01-01T00:00:00Z"  # a past `expiry`


def token_of(login: object) -> dict:
    """The login's `token` object, else {}."""
    token = login.get("token") if isinstance(login, dict) else None
    return token if isinstance(token, dict) else {}


def read_login(path: Path, say) -> tuple[dict, str, float]:
    """The login file, its access token and its expiry. Every token in it is handed to ``say`` first."""
    try:
        login = json.loads(path.read_text())
    except OSError:
        raise Refused(f"no agy login at ~/{LOGIN}: run `agy` on this host and sign in") from None
    except ValueError:
        raise Refused(f"~/{LOGIN} is not JSON: run `agy` on this host and sign in again") from None
    if not isinstance(login, dict):
        raise Refused(f"~/{LOGIN} is not an agy login: run `agy` on this host and sign in again")
    inner = token_of(login)
    for key in ("access_token", "refresh_token"):
        if isinstance(inner.get(key), str) and inner[key]:
            say.hide(inner[key])
    token = inner.get("access_token")
    if not isinstance(token, str) or not token:
        raise Refused(f"~/{LOGIN} holds no access token: run `agy` on this host and sign in again")
    try:
        expiry = datetime.fromisoformat(inner["expiry"]).timestamp()
    except (KeyError, ValueError, TypeError, OverflowError):
        raise Refused(
            f"~/{LOGIN} has no readable expiry, so its token can't be told fresh"
        ) from None
    return login, token, expiry


def mark_expired(path: Path, login: dict, token: str) -> None:
    """Rewrite the login with a past `token.expiry`, every other key as it is, in one atomic replace, so `agy models`
    refreshes it. A login agy changed meanwhile is left alone."""
    if token_of(json.loads(path.read_text())).get("access_token") != token:
        return
    write_login(path, {**login, "token": {**token_of(login), "expiry": EXPIRED}})


def unmark(path: Path, login: dict, token: str) -> None:
    """Put the login's own `token.expiry` back after a refresh that did not happen, only while the file still holds
    the marked version (``token`` with the past expiry), so a failed refresh leaves the host login as it was."""
    try:
        current = token_of(json.loads(path.read_text()))
    except (OSError, ValueError):
        return
    if current.get("access_token") == token and current.get("expiry") == EXPIRED:
        write_login(path, login)


def write_login(path: Path, login: dict) -> None:
    """``login`` at ``path`` in one atomic replace, mode 0600."""
    tmp = path.with_name(f".{path.name}.refresh")
    tmp.unlink(missing_ok=True)
    with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as out:
        json.dump(login, out)
    os.replace(tmp, path)


def fresh_token(
    home: Path,
    run: Callable[..., object],
    say,
    clock: Callable[[], float] = time.time,
) -> tuple[str, float]:
    """The host login's access token and its expiry, refreshed first when it has under ``REFRESH_UNDER`` left."""
    path = home / LOGIN
    login, token, before = read_login(path, say)
    if before - clock() >= REFRESH_UNDER:
        return token, before
    agy = shutil.which("agy", path=f"{home / '.local/bin'}{os.pathsep}{os.environ.get('PATH', '')}")
    if not agy:
        raise Refused(
            "the agy login needs a refresh and agy is not on this host's PATH: install agy"
        )
    mark_expired(path, login, token)
    try:
        done = run(
            agy,
            "models",
            check=False,
            env={**os.environ, "HOME": str(home), "AGY_CLI_FORCE_FILE_TOKEN_STORAGE": "1"},
        )
    except BaseException:
        unmark(path, login, token)
        raise
    _, new, expiry = read_login(path, say)
    left = expiry - clock()
    if new == token:
        unmark(path, login, token)
        left = before - clock()
    if new == token or left < PUSH_MIN:
        raise Refused(
            f"the host's agy login did not refresh (`agy models` exited {done.returncode},"  # type: ignore[attr-defined]
            f" {max(0, int(left // 60))} min left): run `agy` on this host and sign in again; no secret was changed"
        )
    return new, expiry


def configured_env(root: Path) -> tuple[str, str]:
    """The loop config's ``cloud.envs.<owner/repo>`` or ``cloud.env`` for the checkout at ``root`` (its files, else
    their committed text, and this host's setup), as ``omnigent_agent.py``'s ``configured_env`` reads it."""
    url = CC._run("git", "-C", str(root), "remote", "get-url", "origin", check=False).stdout.strip()
    parts = url.removesuffix(".git").replace(":", "/").rstrip("/").split("/")
    slug = "/".join(parts[-2:]) if len(parts) >= 2 else ""

    def read(rel: Path) -> str | None:
        if (root / rel).is_file():
            return (root / rel).read_text()
        return ENVS.committed(root, str(rel))

    try:
        config = LOOP.load_config(root, read=read)
    except LOOP.ConfigError as e:
        raise Refused(f"loop config: {e}") from None
    return LOOP.cloud_env(config, slug)


def opted_in(checkouts: list[str], say) -> list[tuple[str, str]]:
    """``(checkout, environment name)`` for each checkout whose committed definition opts in to agy proxy auth."""
    found: list[tuple[str, str]] = []
    for path in checkouts:
        root = CC.checkout(path)
        text = ENVS.committed(root, ENVS.DEFINITION)
        definition = ENVS.definition_of(text) if text is not None else {}
        if definition.get(ENVS.AGY_OPT_IN) is not True:
            say(f"{root}: {ENVS.DEFINITION} does not opt in to agy proxy auth: skipped")
            continue
        name, _ = ENVS.environment_name(definition, configured_env(root), CC.repo_name(root))
        if not name:
            raise Refused(
                f"{root} names no environment: set cloud.env (or cloud.envs.<owner/repo>) in its .agents/loop.yml"
            )
        found.append((str(root), name))
    return found


def refresh(
    checkouts: list[str],
    run: Callable[..., object] = CC._run,
    say=None,
    home: Path | None = None,
    clock: Callable[[], float] = time.time,
) -> int:
    say = say or CC.Out()
    try:
        targets = opted_in(checkouts or ["."], say)
        if not targets:
            say("no checkout opts in to agy proxy auth: nothing to refresh", err=True)
            return 2
        token, expiry = fresh_token(home or Path.home(), run, say, clock)
        auth = ENVS.headers(run, say.hide)
        envs = ENVS.environments(auth)
    except Refused as e:
        say(f"agy-cloud-token: {e}", err=True)
        return 1
    failed = []
    for root, name in targets:
        try:
            env = ENVS.named(envs, name)
            if env is None:
                raise Refused(f"no cloud environment named {name!r} on this host's claude login")
            secrets = CC.Secrets(auth, str(env["environment_id"]), ENVS.call)
            for host in ENVS.AGY_SECRET_HOSTS:
                secrets.replace(host, token)
            say(
                f"{name} ({env['environment_id']}): agy secrets set on {', '.join(ENVS.AGY_SECRET_HOSTS)},"
                f" token valid {int((expiry - clock()) // 60)} min"
            )
        except Refused as e:
            failed.append(name)
            say(f"agy-cloud-token: {name} (from {root}): {e}", err=True)
    if failed:
        say(f"agy-cloud-token: not updated: {', '.join(failed)}", err=True)
        return 1
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    p.add_argument(
        "--checkout",
        action="append",
        default=[],
        help="a checkout whose definition names an environment (repeatable; default: .)",
    )
    args = p.parse_args(argv)
    say = CC.Out()
    try:
        return refresh(args.checkout, say=say)
    except Exception as e:  # noqa: BLE001 - an unforeseen error is printed masked, never as a raw traceback
        say(f"agy-cloud-token: {type(e).__name__}: {e}", err=True)
        return 1


if __name__ == "__main__":
    sys.exit(main())
