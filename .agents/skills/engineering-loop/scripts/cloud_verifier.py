#!/usr/bin/env python3
"""Run a Codex verifier inside a Claude cloud session's VM, on a login the host seeds once (references/cloud-worker.md).

On the host that starts cloud sessions:

    python3 scripts/cloud_verifier.py login            # once: a device login into a Codex home kept only for seeding
    python3 scripts/cloud_verifier.py seed [--env ID]...  # before starting a session whose VM will verify

In the VM, from the checkout:

    python3 <skill>/scripts/cloud_verifier.py verify --pr N --brief FILE [--harness codex|claude|agy] [--model M] [--effort E] [--requested UNIX_SECONDS]

On a host with no worker VM (route 1b), a Codex Cloud thread driven with the host's own login:

    python3 scripts/cloud_verifier.py thread --pr N --brief FILE [--model M] [--effort E] [--thread ID --env ID] [--head SHA]

`thread-exec --thread ID --env ID -- CMD` runs a command in a thread's VM without a model turn.
`thread` starts a thread, checks out the PR's head in its VM, sends the brief as a turn and writes the report (read
back from the thread's checkout, else its final message; one without a `SATISFIED:` line is not written) at the
brief's `- Report:` path. Exit 0 report written, 1 no report, 3 the verifier stopped on a question (written at `<report>.question`), 2 route 1b unusable (the endpoint is undocumented):
use route 2 or the host verifier. No token is sent to the VM.

No command prints a secret's value: each one (`$CODEX_AUTH_JSON` and the tokens it decodes to, the host's and the seed
home's login tokens, the Claude Code token, the thread route's token) is registered where it is read, and everything
on stdout and stderr, a traceback and the verifier's own output included, is printed with any run of 8 or more of a
secret's characters as `[secret]`. A refused seed is described by length, hash and days left
(`CODEX_AUTH_JSON: 2412 chars, sha256 3f2a9c1e`), which is enough to tell a missing, stale or refused one apart.

`login` runs `codex login --device-auth` with CODEX_HOME at the seed home (`$CODEX_CLOUD_HOME`, else
`~/.codex-cloud`), a login of its own for when the host's cannot be used.

`seed` stores a copy of a Codex login in the cloud environment, as the variable CODEX_AUTH_JSON (base64). It takes
the host's own login (`$CODEX_HOME`, else `~/.codex/auth.json`) when that is a ChatGPT login whose access token has
at least `--host-min-days` (default 1) left. When it has under `--host-refresh-days` left (default 3), it is first
refreshed in place, as the Codex CLI does, and written back to the host's `auth.json` in one atomic replace:
Codex processes on the host re-read that file before their own refresh and after a 401, and the CLI refreshes only
within 5 minutes of expiry, so a refresh days earlier never races one. A refused refresh exits 2, naming the host
login and `codex login` to run. Otherwise the host file is only read. Without a host login to use it uses the seed home's login and,
when its access token has under `--min-days` left (default 5 of its 10), refreshes it the way the Codex CLI does and
writes the new tokens back to the seed home, never to the host's file, however the two homes alias. Either copy carries no refresh token, so no VM can rotate a login, and
a VM whose copy has expired fails with a 401 instead of breaking the login for the others. It also adds OpenAI's hosts to the environment's allowed hosts. The environment is `--env`, given once per
environment to seed several in one run, else the checkout's `.claude/settings.local.json` pin
(`remote.defaultEnvironmentId`), read from the main checkout when run in a worktree. A variable is set when a session
starts, so seed before starting the session. Exit 2 means no login can be seeded: its text names the host login and
the seed home's, each missing or too short, or the refused refresh, and the owner runs `login` (or `codex login` on
the host) again. Exit 1 means an environment could not be seeded: each is still tried, and the failed ones are named.

To keep the host login and every environment fresh without the owner, run `seed --env A --env B` every 2 days as an
Omnigent scheduled task on the host that holds the login, on a small model, keeping the run (`sys_session_keep`)
when it exits non-zero, so a failure surfaces while the login still has days left.

`verify` installs the Codex CLI when the VM lacks it, writes the seeded login to `~/.codex/auth.json` when Codex is
not logged in, and refuses a tree with uncommitted changes, since a verifier reviews a pushed head only (files in the
report's own folder pass: a fresh clone ignores `tmp/loop/` only where the project's own .gitignore does). It checks
out the PR's head detached, so nothing the verifier does moves the worker's branch, runs `codex exec` on the brief with Codex's own sandbox
off (the VM is the sandbox, and the verifier needs Docker and the network), under an `AGENT_SIGNATURE=` line
naming the model and effort it was given, and posts the report as one comment on
the PR through REST, its closing `Head:`/`VERDICT:`/`SATISFIED:`/`Risk:` lines in view and the whole report folded under them (folding.py), with a folded footer of four lines, `Seconds: start|setup|review|post <n|unknown>`, and prints one
JSON line, `{"pass_seconds": {...}, "pr": N, "head": "..."}` (`null` for an unknown phase), then the comment's URL as
its last line. The phases, in whole seconds: `start`, from `--requested` (the unix time the carrier's lead asked for
the pass; without it `unknown`) to `verify`'s own start; `setup`, from there to the CLI's start (install, fetch,
checkout, the cleanliness checks); `review`, the CLI run; `post`, the comment's post, put in by one edit of the posted
comment (`Seconds: post unknown` until then; a failed edit is a warning on stderr, the comment stays as posted and the
exit code is unchanged). A phase that did not run prints `unknown`, never 0, and so does a `start` whose
`--requested` is later than `verify`'s start, since the two clocks then disagree. A pass that ran the CLI but posted
nothing (no report, a repeated question, a refused post) still prints its JSON line. The `thread` route records none: the
thread API reports no phase times. With `--harness claude` it runs
`claude -p` on the brief instead, in permission mode `bypassPermissions` for the same reason, on the session's own
Claude login (no install, no login step, no seeded variable), and keeps what it prints on stdout as the final
message; `--effort` is refused there (exit 2), since the CLI has no such flag. The report is the file the brief's
`- Report: <path>` line names (approvals.py brief), else the CLI's final message, else the file inside the checkout that message links; one without a `SATISFIED:` line is
not posted, and a report or question file counts only when this pass wrote it, so an earlier pass's file is never
posted again and none is deleted. A verifier that stops on a question (`<report>.question`, verifier.md) gets that file posted
instead, headed `## Verifier question`. It returns the checkout to where it was. When the verifier left
a change outside that folder, the script deletes and restores nothing, since git can't say which leftover hides an
older file: the checkout stays as it is, the changes are named on stderr, and the exit is 4.
Neither checkout replaces an ignored file: where one is in the way, the first is refused (exit 2) and the second
leaves the checkout as it is (exit 4).
Where the checkout of the PR's head itself shows changes (a submodule the PR moved, a file only the worker's branch
ignores), the pass is refused and the checkout returned (exit 2), since an edit to one of those could not be told
apart. A change is what `git status` shows: an edit to a file git ignores can't be seen and is not reported.
Exit 0 report posted, 1 the pass failed (the CLI failed, wrote no report, or the comment could not be posted), 2 a
precondition is missing and nothing was touched, 3 a question posted, 4 the checkout needs a look, whatever else the
pass did (a posted comment's URL is still printed).
The carrier session runs it detached and polls, since a foreground command in the VM stops at 10 minutes.

Standard library only, plus `gh`, `git` and `npm` (or `claude`, for `--harness claude`) in the VM and `codex` and
the Claude Code login on the host, read through orchestrating-agents' `scripts/claude_environments.py`, the one
client of the environment API.
"""

from __future__ import annotations

import argparse
import base64
import difflib
import hashlib
import importlib.util
import io
import itertools
import json
import os
import re
import shlex
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections.abc import Iterable, Mapping
from pathlib import Path

# importing the gatekeeper skill's folding.py would cache its bytecode in the installed skill folder, an untracked change there
sys.dont_write_bytecode = True

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _installed import installed

sys.path.insert(0, str(installed("gatekeeper")))
import events
import verifier_pass
from folding import fold

VAR = "CODEX_AUTH_JSON"
# agy's login (the Antigravity CLI) in a cloud VM is proxy auth: the environment opts in with this key in its definition
# (`.claude/claude-cloud-environment.json`), the VM holds a placeholder login with no Google token, and the cloud proxy
# puts the real bearer on agy's requests from the environment's network secrets, which a host refresher keeps fresh
# (omnigent-agents' `agy_cloud_token.py`).
AGY_OPT_IN = "agy_proxy_auth"
DEFINITION = ".claude/claude-cloud-environment.json"
# The login files, relative to the home directory: agy reads the first and also looks for the second.
AGY_FILES = (
    ".gemini/antigravity-cli/antigravity-oauth-token",
    ".config/antigravity/credential-user-scope",
)
# The placeholder login, in the shape agy writes (a `token` object of Go's oauth2 shape) and a live probe with agy
# 1.6.0 got a model reply with: an access token that authorises nothing, no `refresh_token` key (a placeholder one
# makes agy refresh first and fail with `invalid_grant`) and an expiry far enough out that agy never refreshes it.
AGY_PLACEHOLDER = {
    "auth_method": "consumer",
    "id_token_email": "proxy-auth@example.com",
    "token": {
        "access_token": "proxy-auth-placeholder",
        "token_type": "Bearer",
        "expiry": "2099-01-01T00:00:00Z",
    },
}
# the second login file's placeholder, as the probe had it (no newline)
AGY_PLACEHOLDER_SCOPE = "00000000000000000"
AGY_INSTALL = "curl -fsSL https://antigravity.google/cli/install.sh | bash"
# `agy -p` with no login runs until killed, so every run is bounded, under an hour's pass.
AGY_PRINT_TIMEOUT = "3300s"
HOSTS = ["chatgpt.com", "*.chatgpt.com", "auth.openai.com", "api.openai.com"]
# ponytail: the refresh call mirrors the Codex CLI's own (codex-rs/login/src/auth/manager.rs: the endpoint, the
# CLI's public client id, a JSON body), because the CLI only refreshes a token within 5 minutes of expiry and a
# seed has to refresh days earlier. If OpenAI changes the call, `seed` exits 2 and `login` starts over.
REFRESH_URL = "https://auth.openai.com/oauth/token"
CLIENT_ID = "app_EMoamEEZ73f0CkXaXp7hrann"


class Refused(Exception):
    """A precondition is missing; the message says what to do."""


class Redactor:
    """The secrets this run has read, and a text with every run of `MIN` or more of their characters masked."""

    MIN = 8

    def __init__(self) -> None:
        self.secrets: set[str] = set()
        self.grams: set[str] = set()

    def add(self, *values: object) -> None:
        for value in values:
            if isinstance(value, str) and len(value) >= self.MIN and value not in self.secrets:
                self.secrets.add(value)
                self.grams.update(value[i : i + self.MIN] for i in range(len(value) - self.MIN + 1))

    def login(self, auth: object) -> None:
        """Every token of a Codex login."""
        tokens = auth.get("tokens") if isinstance(auth, dict) else None
        self.add(*(tokens.values() if isinstance(tokens, dict) else ()))

    def agy(self, content: str) -> None:
        """A file of an `agy` login: every string in it that could be a secret when it is JSON (long, no whitespace,
        no `://`: a `scope` URL is no secret and masking it would break every link in a report), else the whole text,
        which is the secret."""
        try:
            auth = json.loads(content)
        except ValueError:
            self.add(content.strip(), *content.split())
            return

        def walk(node: object) -> None:
            if isinstance(node, str):
                if len(node) >= 16 and "://" not in node and not any(c.isspace() for c in node):
                    self.add(node)
            elif isinstance(node, dict):
                for v in node.values():
                    walk(v)
            elif isinstance(node, list):
                for v in node:
                    walk(v)

        walk(auth)

    def seed(self, value: str) -> None:
        """The seeded Codex variable and the tokens it decodes to, whatever state it is in."""
        self.add(value)
        try:
            decoded = json.loads(base64.b64decode(value))
            self.login(decoded)
        except ValueError:
            pass

    def __call__(self, text: str) -> str:
        out, i, n = [], 0, self.MIN
        while i < len(text):
            if text[i : i + n] in self.grams:
                end = i + n
                while end < len(text) and any(text[i : end + 1] in s for s in self.secrets):
                    end += 1
                out.append("[secret]")
                i = end
            else:
                out.append(text[i])
                i += 1
        return "".join(out)


REDACT = Redactor()


class Redacting(io.TextIOBase):
    """A stream that holds output to the end of each line and writes it redacted, so a secret split over two writes
    is still caught."""

    def __init__(self, stream) -> None:
        self.stream, self.held = stream, ""

    def write(self, s: str) -> int:
        *lines, self.held = (self.held + s).split("\n")
        if lines:
            self.stream.write("".join(REDACT(line) + "\n" for line in lines))
        return len(s)

    def flush(self) -> None:  # a partial line stays held: it may end in half a secret
        self.stream.flush()

    def end(self) -> None:
        if self.held:
            self.stream.write(REDACT(self.held))
            self.held = ""
        self.stream.flush()

    def __getattr__(self, name: str):
        return getattr(self.stream, name)


def describe(name: str, value: str) -> str:
    """A secret as the person debugging it can check it without seeing it."""
    return f"{name}: {len(value)} chars, sha256 {hashlib.sha256(value.encode()).hexdigest()[:8]}"


def seed_home() -> Path:
    return Path(os.environ.get("CODEX_CLOUD_HOME") or Path.home() / ".codex-cloud")


def run(*cmd: str, check: bool = True, **kw) -> subprocess.CompletedProcess:
    # errors=replace: a file name that is no UTF-8 must show in a status, not fail the read
    done = subprocess.run(cmd, capture_output=True, text=True, errors="replace", check=False, **kw)
    if check and done.returncode:
        raise Refused(
            f"`{' '.join(cmd)}` exited {done.returncode}: {(done.stderr or done.stdout).strip()[-600:]}"
        )
    return done


def expires_at(access_token: str) -> float:
    """The `exp` claim of a JWT, in epoch seconds."""
    payload = access_token.split(".")[1]
    return float(json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))["exp"])


def reader_copy(auth: dict) -> dict:
    """The login as a VM gets it: the same tokens without the refresh token."""
    return {**auth, "tokens": {**auth["tokens"], "refresh_token": ""}}


def post_json(url: str, body: dict | None, headers: dict) -> dict:
    req = urllib.request.Request(
        url,
        data=None if body is None else json.dumps(body).encode(),
        headers={"Content-Type": "application/json", **headers},
    )
    with urllib.request.urlopen(req, timeout=45) as resp:
        return json.load(resp)


# ── host: login and seed ─────────────────────────────────────────────────────────────────────────────────────────


def login() -> int:
    home = seed_home()
    home.mkdir(mode=0o700, parents=True, exist_ok=True)
    return subprocess.run(
        ["codex", "login", "--device-auth"],
        env={**os.environ, "CODEX_HOME": str(home)},
        check=False,
    ).returncode


def refreshed(
    auth: dict, who: str = "the seed login", fix: str = "run `cloud_verifier.py login`"
) -> dict:
    """The login with new tokens from OpenAI's auth service, as the Codex CLI's refresh makes them; a refusal names
    `who` was refused and the `fix`."""
    try:
        new = post_json(
            REFRESH_URL,
            {
                "client_id": CLIENT_ID,
                "grant_type": "refresh_token",
                "refresh_token": auth["tokens"]["refresh_token"],
            },
            {},
        )
    except urllib.error.HTTPError as e:
        # the body may echo credential material: report the status and the error code only
        try:
            code = json.loads(e.read()).get("error")
        except ValueError:
            code = None
        code = code.get("code") if isinstance(code, dict) else code
        raise Refused(f"the refresh of {who} was refused (HTTP {e.code}, {code}): {fix}")
    REDACT.add(*new.values())
    tokens = {**auth["tokens"], **{k: v for k, v in new.items() if k in auth["tokens"] and v}}
    return {
        **auth,
        "tokens": tokens,
        "last_refresh": time.strftime("%Y-%m-%dT%H:%M:%S.000000Z", time.gmtime()),
    }


def environments_client():
    """the cloud-run skill's claude.ai environment client (`claude_environments.py`), the one client of that API,
    loaded by path from the skill beside this one, which the loop's package installs with it."""
    path = installed("cloud-run") / "claude_environments.py"
    if not path.is_file():
        raise Refused(f"{path} is missing: install the cloud-run skill beside this one")
    spec = importlib.util.spec_from_file_location(f"{__name__}_claude_environments", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def claude_headers() -> dict:
    """Headers for Claude's environment API, on the Claude Code login this host already has."""
    client = environments_client()
    try:
        return client.headers(run=lambda *cmd, **kw: run(*cmd, **kw), secret=REDACT.add)
    except client.Refused as e:
        raise Refused(str(e)) from None


def configured_environment() -> str:
    """The id of the cloud environment the loop config names for this checkout's repository (`cloud.envs.<owner/repo>`,
    else `cloud.env`), resolved on this host's
    Claude login. None named is refused: `.claude/settings.local.json` is only the claude CLI's pin, never read back."""
    config_module = loop_config()
    root = run("git", "rev-parse", "--show-toplevel").stdout.strip()
    try:
        config = config_module.load_config(root)
    except config_module.ConfigError as e:
        raise Refused(f"loop config: {e}") from None
    url = run("git", "remote", "get-url", "origin", check=False).stdout.strip()
    found = re.search(r"[:/]([\w.-]+/[\w.-]+?)(?:\.git)?/?$", url)
    name, _ = config_module.cloud_env(config, found[1] if found else "")
    if not name:
        raise Refused(
            "no cloud environment: pass --env, or set cloud.env (or cloud.envs.<owner/repo>) in ~/.agents/loop.yml"
        )
    if name.startswith("env_"):
        return name
    client = environments_client()
    try:
        hit = client.named(client.environments(claude_headers()), name)
    except client.Refused as e:
        raise Refused(str(e)) from None
    if not hit:
        raise Refused(f"no cloud environment named {name!r} on this host's claude login")
    return str(hit["environment_id"])


def host_home() -> Path:
    return Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")


def replace_login(path: Path, auth: dict) -> None:
    """Write the login to `path` in one step: a `.tmp` beside it, mode 0600, then a replace, so a reader sees the old
    login or the new one, never half of one, and the new refresh token replaces the spent one at once."""
    tmp = path.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    os.fchmod(fd, 0o600)  # a `.tmp` left by an earlier run keeps its mode through O_CREAT
    with os.fdopen(fd, "w") as out:
        out.write(json.dumps(auth, indent=2))
    tmp.replace(path)


def host_login() -> tuple[dict | None, str]:
    """The host's own Codex login and, when it can't be used, why: a ChatGPT login with an access token."""
    path = host_home() / "auth.json"
    if not path.exists():
        return None, f"no host login at {path}"
    try:
        auth = json.loads(path.read_text())
        REDACT.login(auth)
        expires_at(auth["tokens"]["access_token"])
    except (ValueError, KeyError, IndexError, TypeError):
        return None, f"the host login at {path} is not a ChatGPT login with an access token"
    return auth, str(path)


def seed_login(min_days: float) -> dict:
    """The seed home's login, refreshed in place when it is running out."""
    path = seed_home() / "auth.json"
    if not path.exists():
        raise Refused(f"no seed login at {path}: run `cloud_verifier.py login`")
    auth = json.loads(path.read_text())
    REDACT.login(auth)
    if not (auth.get("tokens") or {}).get("refresh_token"):
        raise Refused(
            f"{path} is not a ChatGPT login with a refresh token: run `cloud_verifier.py login`"
        )
    if expires_at(auth["tokens"]["access_token"]) - time.time() < min_days * 86400:
        auth = refreshed(auth)
        replace_login(path, auth)
        print("refreshed the seed login")
    return auth


def days_left(auth: dict) -> float:
    return (expires_at(auth["tokens"]["access_token"]) - time.time()) / 86400


def seed(
    envs: list[str] | None,
    min_days: float,
    host_min_days: float = 1,
    host_refresh_days: float = 3,
) -> int:
    auth, where = host_login()
    if auth and days_left(auth) < host_refresh_days and not auth["tokens"].get("refresh_token"):
        # a scheduled run must not pass quietly on a login it cannot renew: fail while days remain
        raise Refused(
            f"the host login at {where} has under {host_refresh_days:g} days left and no refresh"
            " token to renew it: run `codex login` on this host, then seed again"
        )
    if auth and days_left(auth) < host_refresh_days:
        # the one deliberate write of the host's file: Codex on this host re-reads it before its own refresh
        auth = refreshed(
            auth,
            f"the host login at {where}",
            "run `codex login` on this host, then seed again",
        )
        replace_login(Path(where), auth)
        print(f"refreshed the host login at {where}")
    if auth and expires_at(auth["tokens"]["access_token"]) - time.time() >= host_min_days * 86400:
        print("using the host's Codex login (no refresh token stored)")
    else:
        if auth:
            where = f"the host login at {where} has under {host_min_days:g} days left"
        try:
            if seed_home().resolve() == host_home().resolve():
                # the fallback refreshes in place: never on the host's own file, however the two paths alias
                raise Refused("the seed home is the host's own Codex home, so it is not refreshed")
            auth = seed_login(min_days)
        except Refused as e:
            raise Refused(f"no usable Codex login: {where}; and {e}")
    headers = claude_headers()
    snapshot = base64.b64encode(snapshot_text().encode()).decode()
    failed = []
    for env in envs or [configured_environment()]:
        try:
            store(env, auth, headers, snapshot)
        except (
            Refused,
            OSError,
            ValueError,
            KeyError,
        ) as e:  # the next environment is still seeded
            print(f"cloud_verifier: seeding {env} failed: {e}", file=sys.stderr)
            failed.append(env)
    if failed:
        print(f"cloud_verifier: not seeded: {', '.join(failed)}", file=sys.stderr)
    return 1 if failed else 0


def store(env: str, auth: dict, headers: dict, snapshot: str = "") -> None:
    """Put the login's reader copy, OpenAI's hosts and the setup's loop config (`snapshot`, base64 of
    `loop_config.py export`, which a pass in the VM writes to ~/.agents/loop.yml) into one cloud environment."""
    url = f"{environments_client().base()}/v1/environment_providers/{env}"
    current = post_json(url, None, headers)
    config = current["config"]
    copy = base64.b64encode(json.dumps(reader_copy(auth)).encode()).decode()
    REDACT.add(copy)
    config["environment"] = {
        **(config.get("environment") or {}),
        VAR: copy,
        **({SNAPSHOT_VAR: snapshot} if snapshot else {}),
    }
    net = config.setdefault("network_config", {})
    net["allowed_hosts"] = sorted(set(net.get("allowed_hosts") or []) | set(HOSTS))
    post_json(
        url,
        {"name": current["name"], "description": current.get("description", ""), "config": config},
        headers,
    )
    print(
        f"seeded {current['name']} ({env}): the login there lasts {days_left(auth):.1f} more days"
    )


# the cloud environment's setup script, where the repo's .agents/loop.yml names none in `cloud.setup_script`
SETUP_SCRIPT = ".agents/scripts/cloud-setup.sh"
LOOP_YML = ".agents/loop.yml"
INCUBATING_SCRIPT_RE = re.compile(r"\(incubating\b|\bincubating:", re.IGNORECASE)


def is_incubating_script(text: str) -> bool:
    """True when the script's leading comment header marks it as an uncustomized incubating template."""
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#!"):
            continue
        if not line.startswith("#"):
            return False
        if INCUBATING_SCRIPT_RE.search(line):
            return True
    return False


def script_diff(live: str, wanted: str, from_label: str, to_label: str) -> str:
    """Unified diff between the live environment's init_script and the base branch's script."""
    from_lines = [f"{line}\n" for line in live.rstrip("\n").splitlines()]
    to_lines = [f"{line}\n" for line in wanted.rstrip("\n").splitlines()]
    return "".join(difflib.unified_diff(from_lines, to_lines, fromfile=from_label, tofile=to_label))


def base_ref(base: str | None = None) -> str | None:
    """The base branch's ref in this checkout: `base` when given, else origin's default branch (gatekeeper's
    events.default_branch: what origin says now, else the clone's recorded HEAD), else origin/main, else main; None
    when none exists (an explicit `base` that does not exist is refused)."""
    if base:
        if run("git", "rev-parse", "--verify", "-q", base, check=False).returncode:
            raise Refused(f"no base branch {base} in this checkout")
        return base
    default = events.default_branch(None)
    for ref in (f"origin/{default}" if default else "", "origin/main", "main"):
        if ref and run("git", "rev-parse", "--verify", "-q", ref, check=False).returncode == 0:
            return ref
    return None


def setup_script(script: str | None, base: str | None = None) -> tuple[str | None, str | None]:
    """The setup script's path and its text on the base branch: --script, else the base's .agents/loop.yml
    `cloud.setup_script`, else SETUP_SCRIPT. Returns (None, None) when `cloud.setup_script` is explicitly set to
    null or none (opted out) and no --script flag was given. Only a checkout with no base branch at all reads the
    working file; a script the base lacks is refused, never read from the working tree."""
    ref = base_ref(base)

    def blob(path: str) -> str | None:
        if ref is None:
            file = Path(run("git", "rev-parse", "--show-toplevel").stdout.strip()) / path
            return file.read_text() if file.is_file() else None
        shown = run("git", "show", f"{ref}:{path}", check=False)
        return shown.stdout if shown.returncode == 0 else None

    if script is None and (loop := blob(LOOP_YML)) is not None:
        config_module = loop_config()
        try:
            data = config_module.parse(loop, LOOP_YML)
        except config_module.ConfigError as e:
            raise Refused(str(e)) from None
        cloud = data.get("cloud") if isinstance(data, dict) else None
        if isinstance(cloud, dict) and "setup_script" in cloud:
            named = cloud["setup_script"]
            if named is None or (isinstance(named, str) and named.strip().lower() == "none"):
                return None, None
            script = named.strip() if isinstance(named, str) and named.strip() else None
    path = script or SETUP_SCRIPT
    if (text := blob(path)) is not None:
        return path, text
    where = f"base branch {ref}" if ref else "this checkout"
    raise Refused(f"no setup script: {path} is not on the {where}")


def same_script(a: str, b: str) -> bool:
    """Equal but for the trailing newlines a store may add or drop: every other byte counts, a space included."""
    return a.rstrip("\n") == b.rstrip("\n")


def env_sync(
    env: str | None,
    script: str | None,
    apply: bool,
    base: str | None = None,
    diff: bool = False,
    force: bool = False,
    landed: list[str] | None = None,
    landed_incomplete: bool = False,
) -> int:
    """Compare the environment's `init_script` with the base branch's setup script; 0 in sync (or applied, or opted
    out via `cloud.setup_script: null|none`), 1 stale (or an apply that did not read back), the Refused of a missing
    environment, login, script or guarded apply is exit 2.

    The base is `base`, else origin's HEAD, origin/main or main (the working file only in a checkout with none of
    them). The script is `script`, else the base's .agents/loop.yml `cloud.setup_script`, else SETUP_SCRIPT; one the
    base lacks is refused. Without `--apply`, a stale environment prints a unified diff before the summary line (and
    `--diff` requests the same dry-run diff explicitly, refused with `--apply`). An uncustomized incubating template
    script prints the diff without suggesting `--apply`, and `--apply` refuses it unless `--force` is passed. `apply`
    posts the base's file as `init_script` with every other config key as it was (as `store` does), reads it back and
    confirms. `land` runs this after a landing whose diff touches the script and never fails the landing on it. Only
    trailing newlines are ignored.

    `landed` (`--landed`, the files a landing changed, which `gatekeeper.py land` passes, since it reads no loop config,
    #4755) checks only a landing that touched the active script, or whose file list the forge cut short
    (`landed_incomplete`), and says nothing otherwise: an opted-out script, one the landing left alone or one the base
    lacks exits 0 silently, and an incubating template is skipped with one line, before any environment call."""
    if diff and apply:
        raise Refused("--diff and --apply cannot be used together")
    if landed is not None:
        try:
            path, wanted = setup_script(script, base)
        except Refused:
            return 0  # no setup script on the base: nothing the landing could have changed
        if path is None or wanted is None or (path not in landed and not landed_incomplete):
            return 0
        if is_incubating_script(wanted):
            print(
                f"skipped env-sync ({path} is marked incubating; customize it or set cloud.setup_script: null in"
                f" {LOOP_YML})"
            )
            return 0
        print(f"{path} changed:")
    else:
        path, wanted = setup_script(script, base)
    if path is None or wanted is None:
        if apply:
            raise Refused(
                f"cloud.setup_script is disabled in {LOOP_YML}; pass --script to override"
            )
        print(f"skipped: cloud.setup_script is disabled in {LOOP_YML}")
        return 0
    env = env or configured_environment()
    headers = claude_headers()
    url = f"{environments_client().base()}/v1/environment_providers/{env}"
    current = post_json(url, None, headers)
    config = current["config"]
    live = config.get("init_script") or ""
    if same_script(live, wanted):
        print(f"in sync: {current['name']} ({env}) runs {path} as the base branch has it")
        return 0
    incubating = is_incubating_script(wanted)
    if not apply:
        ref_label = base_ref(base) or "working-tree"
        rendered = script_diff(
            live, wanted, f"live:{current['name']} ({env})", f"{ref_label}:{path}"
        )
        if rendered:
            print(rendered, end="" if rendered.endswith("\n") else "\n")
        if incubating:
            print(
                f"environment setup differs: {current['name']} ({env}) runs another {path} than the base branch's,"
                f" and {path} is marked incubating; not suggesting --apply"
                f" (customize {path} or set cloud.setup_script: null in {LOOP_YML} to opt out)"
            )
            return 1
        command = shlex.join(
            [
                "python3",
                str(Path(__file__).resolve()),
                "env-sync",
                "--env",
                env,
                "--script",
                path,
                *(["--base", base] if base else []),
                "--apply",
            ]
        )
        print(
            f"environment setup is stale: {current['name']} ({env}) runs another {path} than the base branch's;"
            f" apply it with: {command}"
        )
        return 1
    if incubating and not force:
        raise Refused(
            f"{path} is marked incubating; customize it first or pass --force to overwrite {current['name']} ({env})"
        )
    post_json(
        url,
        {
            "name": current["name"],
            "description": current.get("description", ""),
            "config": {**config, "init_script": wanted},
        },
        headers,
    )
    back = post_json(url, None, headers)
    if not same_script(back["config"].get("init_script") or "", wanted):
        print(
            f"cloud_verifier: {env} did not keep the posted {path}: read back another",
            file=sys.stderr,
        )
        return 1
    print(f"applied: {current['name']} ({env}) now runs {path} as the base branch has it")
    return 0


# ── VM: verify ───────────────────────────────────────────────────────────────────────────────────────────────────


def ensure_codex() -> None:
    if not shutil.which("codex"):
        run("npm", "install", "-g", "-s", "@openai/codex")
    if run("codex", "login", "status", check=False).returncode == 0:
        return
    if not (seeded := os.environ.get(VAR)):
        raise Refused(
            f"Codex is not logged in and ${VAR} is not set: run `cloud_verifier.py seed` on the host, then start a new session"
        )
    try:
        left = (
            f"its access token has {days_left(json.loads(base64.b64decode(seeded))):.1f} days left"
        )
    except (ValueError, KeyError, IndexError, TypeError, AttributeError):
        raise Refused(
            f"${VAR} is not a base64 ChatGPT login ({describe(VAR, seeded)}): seed again on the host"
        ) from None
    home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    home.mkdir(mode=0o700, parents=True, exist_ok=True)
    auth = home / "auth.json"
    auth.touch(mode=0o600)
    auth.write_bytes(base64.b64decode(seeded))
    if run("codex", "login", "status", check=False).returncode:
        raise Refused(
            f"Codex does not accept the login in ${VAR} ({describe(VAR, seeded)}; {left}): seed again on the host"
        )


def agy_home(env: Mapping[str, str]) -> Path:
    return Path(env.get("HOME") or Path.home())


def agy_proxy_auth(root: Path | None = None) -> bool:
    """Whether the checkout's environment definition opts in to agy proxy auth (`"agy_proxy_auth": true`). A
    definition that is missing or unreadable opts in to nothing."""
    if root is None:
        found = run("git", "rev-parse", "--show-toplevel", check=False)
        if found.returncode:
            return False
        root = Path(found.stdout.strip())
    try:
        definition = json.loads((root / DEFINITION).read_text())
    except (OSError, ValueError):
        return False
    return isinstance(definition, dict) and definition.get(AGY_OPT_IN) is True


def agy_route(env: Mapping[str, str], root: Path | None = None) -> tuple[str, str]:
    """Where an agy verifier pass runs, the one choice every caller reads: `("same machine", "")` in a cloud VM whose
    environment opts in to proxy auth, or that already holds an agy login file; `("host", <one line>)` in a cloud VM
    with neither; and `("host", "")` outside the cloud, where a worker's own host runs the pass
    (`omnigent_agent.py start --harness agy --host`)."""
    if env.get("CLAUDE_CODE_REMOTE") != "true":
        return "host", ""
    if agy_proxy_auth(root) or (agy_home(env) / AGY_FILES[0]).is_file():
        return "same machine", ""
    return "host", (
        f"cloud_verifier: no agy login in this environment ({DEFINITION} has no `{AGY_OPT_IN}: true`"
        " and no login file is here): falling back to a host verifier"
        " (`omnigent_agent.py start --harness agy --host <name>`)"
    )


def ensure_agy(root: Path | None = None) -> None:
    """Install `agy` when the VM lacks it. With proxy auth, write the placeholder login where agy reads it (the
    proxy adds the real token outside the VM); otherwise a login file already here is used and redacted."""
    home = agy_home(os.environ)
    os.environ["PATH"] = f"{home / '.local/bin'}{os.pathsep}{os.environ.get('PATH', '')}"
    if not shutil.which("agy"):
        run("bash", "-c", f"set -o pipefail; {AGY_INSTALL}")
    path = home / AGY_FILES[0]
    if agy_proxy_auth(root):
        for name, content in zip(AGY_FILES, (json.dumps(AGY_PLACEHOLDER), AGY_PLACEHOLDER_SCOPE)):
            for part in reversed((home / name).relative_to(home).parents[:-1]):
                (home / part).mkdir(mode=0o700, exist_ok=True)  # a directory made here is 0700
            (home / name).parent.chmod(0o700)
            (home / name).unlink(missing_ok=True)
            with os.fdopen(
                os.open(home / name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w"
            ) as out:
                out.write(content)
        return
    for name in AGY_FILES:  # a login already in the VM is a secret
        if (home / name).is_file():
            REDACT.agy((home / name).read_text(errors="replace"))
    if not path.is_file():
        raise Refused(
            f"no {AGY_FILES[0]} in this VM and {DEFINITION} has no `{AGY_OPT_IN}: true`: opt the environment"
            " in to agy proxy auth (references/cloud-worker.md), or run the pass on a host"
        )


def report_path(brief: str) -> Path | None:
    """The brief's `- Report:` path. A report or question already there is an earlier pass's (the brief numbers a
    pass from the verdicts posted, so one not yet posted keeps its number): both move to the first free
    `<name>.earlier<n>.md` (and its `.question`), so this pass never overwrites them (#4018). A tracked one is the
    head's, never a pass's, and stays."""
    found = re.search(r"^- Report: (\S+)$", brief, re.MULTILINE)
    if not found:
        return None
    path = Path(found[1])
    left = [f for f in (path, question_of(path)) if f.exists() and not tracked(f)]
    if left:
        n = next(
            n
            for n in itertools.count(1)
            if not any(kept(f, n).exists() for f in (path, question_of(path)))
        )
        for f in left:
            f.rename(kept(f, n))
            print(
                f"{f} was an earlier pass's, not yet posted: kept at {kept(f, n)}", file=sys.stderr
            )
    return path


def tracked(file: Path) -> bool:
    return bool(run("git", "ls-files", "--", str(file), check=False).stdout.strip())


def question_of(report: Path) -> Path:
    return report.with_name(report.name + ".question")


def kept(file: Path, n: int) -> Path:
    """Where `report_path` keeps an earlier pass's report or question: `x.md` → `x.earlier<n>.md`, its question
    beside it."""
    if file.name.endswith(".question"):
        return question_of(kept(file.with_name(file.name.removesuffix(".question")), n))
    return file.with_suffix(f".earlier{n}{file.suffix}")


def set_aside(stale: str) -> str:
    """The shell that keeps a reused thread checkout's earlier untracked report and question under a new name, never
    deleted (#4018), so this pass reads back only what it wrote; a tracked file is the head's and stays in place."""
    return (
        f'for f in {stale} {stale}.question; do if test -e "$f"; then '
        f'if git -C "$(dirname -- "$f")" ls-files --error-unmatch -- ":(literal)$(basename -- "$f")" >/dev/null 2>&1; '
        f'then printf "tracked:%s\\n" "$f"; '
        f'else mv -- "$f" "$f.earlier-$(date +%s)-$$" || exit 1; fi; fi; done'
    )


def earlier_codex_pass(
    reviews: list[dict], comments: list[dict], head: str, logins: Iterable[str] = ()
) -> tuple[str, str] | None:
    """The (family, pass) of a Codex verifier pass already posted on `head`, else None, by gatekeeper's one predicate
    (verifier_pass.py, the same rules as its `passes()`: the heading first, a trusted author) so a review that only
    quotes a verdict is none (#2870, #3003)."""
    return verifier_pass.earlier_codex_pass(reviews, comments, head, logins, can_write)


def pass_history(pr: int) -> tuple[list[dict], list[dict]]:
    """The PR's reviews and issue comments through REST, as lists (anything else answers as none)."""
    both = []
    for path in ("pulls", "issues"):
        got = run(
            "gh",
            "api",
            "--paginate",
            f"repos/{{owner}}/{{repo}}/{path}/{pr}/{'reviews' if path == 'pulls' else 'comments'}",
        ).stdout
        both.append(json_arrays(got))
    return both[0], both[1]


def can_write(login: str) -> bool:
    """Whether `login` can write to the repo, by its collaborator permission; one GitHub can't answer can't."""
    got = run(
        "gh",
        "api",
        f"repos/{{owner}}/{{repo}}/collaborators/{login}/permission",
        "--jq",
        ".permission",
        check=False,
    )
    return got.returncode == 0 and verifier_pass.can_write(got.stdout)


def pass_logins(pr: int) -> set[str]:
    """The PR's author and the account running this: the logins whose Codex pass counts beside a writer's. One GitHub
    can't answer is no login, which only narrows what counts."""
    found = set()
    for path, owner in ((f"repos/{{owner}}/{{repo}}/pulls/{pr}", "user"), ("user", None)):
        try:
            got = json.loads(run("gh", "api", path).stdout)
            found.add((got[owner] if owner else got)["login"])
        except (Refused, ValueError, KeyError, TypeError):
            pass
    return found


BUDGET_LINE = re.compile(r"^- Budget: [1-9]\d* tool calls", re.MULTILINE)


def require_budget(brief: str) -> None:
    """Refuse a verifier brief with no `- Budget: N tool calls` line, which `loop.py brief` writes: without it a pass
    explores the tree and runs past the median several times over (#2989)."""
    if not BUDGET_LINE.search(brief):
        raise Refused(
            "the brief has no `- Budget: N tool calls` line: build it with `loop.py brief`, which adds one, or add the line"
        )


def refuse_repeat_codex_pass(pr: int, head: str) -> None:
    """The one place every Codex route (`verify`, `thread`) refuses a second pass on `head`, naming the first."""
    if again := earlier_codex_pass(*pass_history(pr), head, pass_logins(pr)):
        raise Refused(
            f"PR #{pr} head {head[:12]} already has a Codex verifier pass ({again[0]}, pass {again[1]}): a second pass on"
            " an unchanged head repeats it. Push a fix and verify the new head, or use another route"
        )


def json_arrays(text: str) -> list[dict]:
    """The objects in `gh api --paginate`'s output, one JSON array per page back to back; anything else is skipped."""
    items, at, decoder = [], 0, json.JSONDecoder()
    while at < len(text):
        if text[at].isspace():
            at += 1
            continue
        try:
            part, at = decoder.raw_decode(text, at)
        except ValueError:
            break
        items += [item for item in part if isinstance(item, dict)] if isinstance(part, list) else []
    return items


def signature(model: str | None, effort: str | None, harness: str = "codex") -> str:
    """`codex/<model>/<effort>` (`cc/...` for Claude) as orchestrating-agents' launcher writes it atop a brief
    (`<vendor>-6.1-<name>` is `<name>-6.1`, `<vendor>-<name>-5-5` is `<name>-5.5`, `medium` is `med`, `?` for the CLI's own
    default), so the report's `Verifier:` line names what ran."""
    short = re.sub(r"^(gpt|claude)-", "", model or "")
    if found := re.fullmatch(r"(\d+)[.-](\d+)-([a-z]+)", short):
        short = f"{found[3]}-{found[1]}.{found[2]}"
    elif found := re.fullmatch(r"([a-z]+)-(\d+)-(\d+)", short):
        short = f"{found[1]}-{found[2]}.{found[3]}"
    name = {"claude": "cc"}.get(harness, harness)
    return f"{name}/{short or '?'}/{ {'medium': 'med'}.get(effort or '', effort) or '?' }"


def changes(report: Path | None) -> list[tuple[str, str]]:
    """(status, path) of every uncommitted path but the pass's own: the report, its question and the untracked
    files in the report's folder, where the proof logs live and which a fresh clone ignores only where the project's
    .gitignore does. Run from the top of the checkout, since git names paths from there."""
    own, keep = None, None
    if report and not report.is_absolute():  # the report, its question, and any report_path kept
        own = re.compile(
            rf"{re.escape(report.with_suffix('').as_posix())}(?:\.earlier\d+)?{re.escape(report.suffix)}(?:\.question)?"
        )
        keep = f"{report.parent.as_posix()}/" if report.parent != Path() else None
    fields = iter(
        run("git", "status", "--porcelain", "-z", "--untracked-files=all").stdout.split("\0")
    )
    found = []
    for field in fields:
        if not field:
            continue
        status, path = field[:2], field[3:]
        if status[0] in "RC":
            next(fields, None)  # a rename's or copy's source follows as a field of its own
        if not (
            status == "??" and ((own and own.fullmatch(path)) or (keep and path.startswith(keep)))
        ):
            found.append((status, path))
    return found


def uncommitted(report: Path | None) -> str:
    return "\n".join(f"{status} {path}" for status, path in changes(report))


def showing(report: Path | None) -> str:
    """What git shows as changed, or why it could not say: a status that fails is a tree to look at, not a clean one."""
    try:
        return uncommitted(report)
    except Refused as e:
        return str(e)


def returned(was: str, report: Path | None) -> str:
    """Check out where the pass started: '' when the tree is back there and clean, else what stands in the way."""
    back = run("git", "checkout", "-q", "--no-overwrite-ignore", was, check=False)
    if back.returncode:
        return back.stderr.strip() or f"`git checkout {was}` exited {back.returncode}"
    return showing(report)  # clean there before the pass, so a change still showing is the pass's


def written(path: Path) -> int | None:
    """When the file was last written, or None when there is none."""
    return path.stat().st_mtime_ns if path.is_file() else None


def text(path: Path) -> str:
    """The file as it is, line ends included; a byte that is no UTF-8 is shown as such instead of failing the pass."""
    return path.read_bytes().decode("utf-8", "replace") if path.is_file() else ""


ANSWERED = re.compile(r"^## Answer to your question\s*$", re.MULTILINE)
NEW_IN_ANSWER = re.compile(r"^New in the answer:[ \t]*\S", re.MULTILINE)


def repeat_ask(brief: str, ask: str) -> str:
    """The reason a question is not handed to the lead, else "". A brief carrying the lead's marked answer section
    (`## Answer to your question`, lead.md) says this pass already had a question answered, so a new one must name
    what the answer made necessary on a `New in the answer:` line (verifier.md): without it the verifier left runs
    out of its first question, and each repeat costs another cloud run and wait in the host queue."""
    if ANSWERED.search(brief) and not NEW_IN_ANSWER.search(ask):
        return (
            "the brief carries the lead's answer to an earlier question, and the new question has no "
            "`New in the answer:` line, so it is not passed on; list every run the pass needs in one question "
            "(verifier.md), or name the log of the answer that made another necessary"
        )
    return ""


def linked_files(final: str) -> list[str]:
    """What the final message names as a file: markdown link targets, then bare paths ending in .md, each once."""
    found = re.findall(r"\]\(([^)\s]+)\)", final) + re.findall(
        r"(?<![\w/.:-])([\w./-]+\.md)\b", final
    )
    return [f for i, f in enumerate(found) if "://" not in f and f not in found[:i]]


def linked_report(final: str, root: Path) -> tuple[str, str] | None:
    """The first file the final message names, inside `root`, that holds a `SATISFIED:` line, with its path.
    A path that resolves outside `root` (an absolute one, `..`, a symlink out) is never read."""
    top = root.resolve()
    for name in linked_files(final):
        path = (top / name).resolve()
        if top in path.parents and path.is_file():
            body = text(path)
            if re.search(r"^SATISFIED:", body, re.MULTILINE):
                return str(path.relative_to(top)), body
    return None


RELAYED: list[str] = [""]  # the tail of what the last relayed CLI printed, for `child_usage`
SERVER_URL = "OMNIGENT_SERVER_URL"  # the Omnigent server's base URL; off unless the deployment sets it: usage leaves the VM only then
TOKENS = re.compile(r"(?:tokens used|total tokens)\D{0,12}([\d,]+)", re.IGNORECASE)
COST = re.compile(r"(?:total )?cost\D{0,6}\$\s*([\d.]+)", re.IGNORECASE)


def child_usage(harness: str, model: str | None, output: str) -> dict | None:
    """The usage `codex` or `agy` printed, as {harness, model, total_tokens, cost_usd?}; None when it printed none."""
    tokens = TOKENS.findall(output)
    if not tokens:
        return None
    got = {
        "harness": harness,
        "model": model or "?",
        "total_tokens": int(tokens[-1].replace(",", "")),
    }
    if cost := COST.findall(output):
        got["cost_usd"] = float(cost[-1])
    return got


def agy_result(raw: str) -> tuple[str, dict | None]:
    """`agy -p --output-format json`'s stdout as (final message, usage). Not JSON, or JSON without a message, the
    raw text is the message, so a plain-text run still reads as before. The key names are an `agy` reviewer's
    reading of its structured output (`usage.total_tokens`), not checked against a run."""
    try:
        doc = json.loads(raw)
    except ValueError:
        return raw, None
    if not isinstance(doc, dict):
        return raw, None
    message = next(
        (doc[k] for k in ("result", "response", "text", "output") if isinstance(doc.get(k), str)),
        raw,
    )
    use = doc.get("usage") if isinstance(doc.get("usage"), dict) else doc
    total = use.get("total_tokens") or use.get("totalTokens")
    if not isinstance(total, int):
        return message, None
    got = {"total_tokens": total}
    if isinstance(use.get("cost_usd"), (int, float)):
        got["cost_usd"] = float(use["cost_usd"])
    return message, got


def post_child_usage(usage: dict | None, parent: str | None = None, run: str | None = None) -> bool:
    """Post a child's usage to `POST /v1/sessions/{parent}/child-usage` on the server `$OMNIGENT_SERVER_URL` names,
    under its parent session (`$OMNIGENT_SESSION_ID`), and never fail the pass. The body is `key`, `harness` and
    optionally `model`, `input_tokens`, `output_tokens`, `total_tokens` and `cost_usd`; the header
    `X-Omnigent-Orchestration-Source` names the parent. `key` is stable per child run (`run` names it; else the
    usage itself), so a retry replaces its entry instead of adding a second."""
    base, parent = os.environ.get(SERVER_URL), parent or os.environ.get("OMNIGENT_SESSION_ID")
    counts = ("input_tokens", "output_tokens", "total_tokens", "cost_usd")
    if not (usage and base and parent and any(usage.get(n) is not None for n in counts)):
        return False  # the server refuses an entry with neither a count nor a cost (422)
    try:
        key = uuid.uuid5(uuid.NAMESPACE_URL, f"{parent}/{run or json.dumps(usage, sort_keys=True)}")
        body = {"key": str(key), "harness": usage["harness"]}
        for name in ("model", "input_tokens", "output_tokens", "total_tokens", "cost_usd"):
            if usage.get(name) not in (None, "?"):
                body[name] = usage[name]
        headers = {"X-Omnigent-Orchestration-Source": parent}
        if token := os.environ.get("OMNIGENT_RUNNER_TOKEN"):
            headers["Authorization"] = f"Bearer {token}"
        post_json(f"{base.rstrip('/')}/v1/sessions/{parent}/child-usage", body, headers)
    except (KeyError, OSError, ValueError) as e:
        print(f"cloud_verifier: child usage not posted: {e}", file=sys.stderr)
        return False
    return True


def relay_exec(cmd: list[str], brief: str, keep: Path | None = None) -> int:
    """Run a verifier CLI on the brief (stdin) without the seeded variable (Codex reads the auth.json `verify` wrote,
    Claude its own login), its output relayed line by line through this process's redacted stdout and stderr, so a
    verifier can neither read the variable nor print a token. With `keep`, what it prints on stdout (`claude -p`'s
    final message) is also written there, and its stderr is relayed apart, so a warning never joins the report."""
    env = {k: v for k, v in os.environ.items() if k != VAR}
    if cmd[0] == "agy":
        env["AGY_CLI_FORCE_FILE_TOKEN_STORAGE"] = "1"  # read the login files, no keyring
    child = subprocess.Popen(
        cmd,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE if keep else subprocess.STDOUT,
        text=True,
        errors="replace",
        env=env,
    )
    # no `with`: closing the pipe would wait on the relay thread, which waits on any descendant holding it
    assert child.stdin and child.stdout

    def feed() -> None:  # beside the relay, so neither pipe fills while the other waits
        try:
            child.stdin.write(brief)
            child.stdin.close()
        except OSError:  # the CLI exited before reading it all: its exit says so
            pass

    kept: list[str] = []

    def relay(stream, to, into: list[str] | None) -> None:
        for line in stream:
            to.write(line)
            to.flush()
            RELAYED[0] = (RELAYED[0] + line)[-4000:]
            if into is not None:
                into.append(line)

    # The streams are bound now, while `main` has the redactor in place: a line that arrives after
    # `main` has put the real streams back must still go through it.
    threads = [threading.Thread(target=feed, daemon=True)]
    threads.append(
        threading.Thread(
            target=relay, args=(child.stdout, sys.stdout, kept if keep else None), daemon=True
        )
    )
    if keep and child.stderr:
        threads.append(
            threading.Thread(target=relay, args=(child.stderr, sys.stderr, None), daemon=True)
        )
    for thread in threads:
        thread.start()
    RELAYED[0] = ""
    code = child.wait()
    # a background descendant of the CLI can hold the pipe open long after it exits: wait only briefly for the tail
    for thread in threads:
        thread.join(2)
    if keep:
        keep.write_text("".join(kept))
    return code


def codex_exec(cmd: list[str], brief: str) -> int:
    """Run Codex on the brief; it writes its final message to the file its `-o` names."""
    return relay_exec(cmd, brief)


def needs_a_look(why: str, what: str) -> None:
    print(
        f"cloud_verifier: {why}; look and put it back before the next pass:\n{what}",
        file=sys.stderr,
    )


PHASES = ("start", "setup", "review", "post")


def seconds(requested, began, started, ended) -> dict[str, int | None]:
    """A pass's phases in whole seconds, None for one that did not run or can't be seen: start (the lead's request to
    `verify`'s own start), setup (to the CLI's start), review (the CLI run) and post (known only after the post). A
    span that runs backwards is None too: `requested` comes from the lead's clock, so it means the two clocks
    disagree, and 0 would claim a start time nobody measured."""

    def span(a, b):
        return None if a is None or b is None or b < a else round(b - a)

    return {
        "start": span(requested, began),
        "setup": span(began, started),
        "review": span(started, ended),
        "post": None,
    }


def publish(pr: int, body: str, phases: dict[str, int | None]) -> str:
    """Post the body with a `Seconds:` footer (post unknown, since it is known only afterwards), put the post time
    into that one comment, then print the pass's JSON line and the comment's URL, the last line. A failed edit is a
    warning: the comment is posted, so the pass stands."""

    def footer(times: dict[str, int | None]) -> str:
        return "\n".join(
            f"Seconds: {n} {'unknown' if times[n] is None else times[n]}" for n in PHASES
        )

    plain = (
        REDACT(body.rstrip("\n")) + "\n\n"
    )  # every send below carries it: the edit must not undo post()'s masking

    def timed(times: dict[str, int | None]) -> str:
        # folded, so the visible part stays the report's summary; each `Seconds:` line still starts its own line
        return f"{plain}<details><summary>Timing</summary>\n\n{footer(times)}\n\n</details>\n"

    began = time.time()
    url, ident = post(pr, timed(phases))
    took = round(time.time() - began)
    try:
        if ident:
            run(
                "gh",
                "api",
                "-X",
                "PATCH",
                f"repos/{{owner}}/{{repo}}/issues/comments/{ident}",
                "-F",
                "body=@-",
                input=timed({**phases, "post": took}),
            )
            phases = {**phases, "post": took}  # the JSON line says what the comment says
    except (Refused, OSError, ValueError) as e:
        print(f"cloud_verifier: the post time was not added to the comment: {e}", file=sys.stderr)
    print(pass_line(pr, phases))
    print(url)
    return url


def show(pr: int, body: str, phases: dict[str, int | None]) -> str:
    """`verify --no-post`: print the report as it would have been posted, then the pass's JSON line, and post nothing,
    so a proof run of the verifier leaves no verdict-like comment on a PR. No URL exists: the empty string."""
    print(REDACT(body.rstrip("\n")))
    print(pass_line(pr, phases))
    return ""


HEAD = [""]  # the head the running pass reviews, for its JSON line


def pass_line(pr: int, phases: dict[str, int | None]) -> str:
    return json.dumps({"pass_seconds": phases, "pr": pr, "head": HEAD[0]})


def _load_events():
    """events.py, the sibling that writes a step's state as a git ref, or None when this file runs without it: an
    event reports the pass and is never part of it."""
    try:
        spec = importlib.util.spec_from_file_location(
            "loop_events", installed("gatekeeper") / "events.py"
        )
        assert spec and spec.loader
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module
    except Exception:  # noqa: BLE001 - absent or broken: the pass runs and writes no event
        return None


EVENTS = _load_events()


class PassEvent:
    """The `verifier` event (gatekeeper's events.md) of one pass, on the branch of the PR it reviews: `waiting` from the head's
    fetch, beaten every `beat` seconds while the review runs, then the end the pass set (`ok` for `SATISFIED: yes`,
    `failed` for anything else, `needs-owner` for a question). A write that fails never changes the pass."""

    def __init__(self) -> None:
        self.branch, self.state, self.url, self.question = "", "failed", "", None
        self.stop = threading.Event()
        self.beater: threading.Thread | None = None
        self.beat = float(EVENTS.BEATS["verifier"]) if EVENTS else 300.0

    def write(self, state: str, url: str = "", question: str | None = None) -> None:
        if EVENTS and self.branch:
            try:
                EVENTS.emit("verifier", self.branch, state, url=url, question=question)
            except Exception as e:  # noqa: BLE001
                print(f"cloud_verifier: verifier event not written: {e}", file=sys.stderr)

    def start(self, branch: str) -> None:
        self.branch = branch
        self.write("waiting")

        def beating() -> None:
            while not self.stop.wait(self.beat):
                self.write("waiting")

        self.beater = threading.Thread(target=beating, daemon=True)
        self.beater.start()

    def ended(self, body: str) -> None:
        """Set the end from the report's last `SATISFIED:` line: `ok` for yes, else `failed`."""
        said = re.findall(r"^SATISFIED:[ \t*_]*(\w+)", body, re.MULTILINE | re.IGNORECASE)
        self.state = "ok" if said and said[-1].lower() == "yes" else "failed"

    def finish(self) -> None:
        self.stop.set()
        if self.beater:  # a beat in flight lands before the end, never after it
            self.beater.join()
        self.write(self.state, self.url, self.question)


# scratch folders a pass made under the temp folder, removed when `verify` ends
SCRATCH: list[Path] = []


def verify(
    pr: int,
    brief_file: Path,
    model: str | None,
    effort: str | None,
    harness: str = "codex",
    requested: float | None = None,
    post: bool = True,
) -> int:
    """One pass (`review`) that writes its `verifier` event: an exception leaves the event `failed`, the default.
    With post=False (`--no-post`) the report is printed and no comment is posted."""
    event = PassEvent()
    try:
        return review(pr, brief_file, model, effort, harness, requested, event, post)
    finally:
        event.finish()
        while SCRATCH:  # the final-message folder `review` made: nothing reads it after the pass
            shutil.rmtree(SCRATCH.pop(), ignore_errors=True)


def review(
    pr: int,
    brief_file: Path,
    model: str | None,
    effort: str | None,
    harness: str,
    requested: float | None,
    event: PassEvent,
    post: bool = True,
) -> int:
    send = publish if post else show
    began = time.time()
    if harness == "claude" and effort:
        raise Refused("`--effort` is not Claude's: the claude CLI has no effort flag, so pass none")
    if harness == "agy":
        where, why = agy_route(os.environ)
        if where == "host":
            if why:
                print(why, file=sys.stderr)
            return 5
    brief = brief_file.read_text()
    require_budget(brief)
    if not brief.startswith("AGENT_SIGNATURE="):
        brief = f"AGENT_SIGNATURE={signature(model, effort, harness)}\n{brief}"
    os.chdir(run("git", "rev-parse", "--show-toplevel").stdout.strip())
    if harness == "codex":
        ensure_codex()
    if harness == "agy":
        ensure_agy()
    report = report_path(brief)
    question = question_of(report) if report else None
    SCRATCH.append(Path(tempfile.mkdtemp(prefix="cloud-verifier-")))
    final = SCRATCH[-1] / "final.md"
    if dirty := uncommitted(report):
        raise Refused(
            f"the tree has uncommitted changes, and a verifier reviews a pushed head only:\n{dirty[:600]}"
        )
    pull = json.loads(run("gh", "api", f"repos/{{owner}}/{{repo}}/pulls/{pr}").stdout)
    head, ref = pull["head"]["sha"], pull["head"]["ref"]
    HEAD[0] = head
    if harness == "codex":
        refuse_repeat_codex_pass(pr, head)
    if post:  # a proof run emits no loop event, which a lead waiting on this branch would take for a verdict
        event.start(ref)
    was = (
        run("git", "symbolic-ref", "-q", "--short", "HEAD", check=False).stdout.strip()
        or run("git", "rev-parse", "HEAD").stdout.strip()
    )
    if run("git", "rev-parse", "HEAD").stdout.strip() != head:
        run("git", "fetch", "-q", "origin", ref)
    # always detached, so a commit or a branch switch by the verifier never moves the worker's branch; and never
    # over an ignored file, which git's checkout replaces by default and the status above can't see
    went = run("git", "checkout", "-q", "--no-overwrite-ignore", "--detach", head, check=False)
    if went.returncode:
        why = went.stderr.strip() or f"exit {went.returncode}"
        if half := showing(report):  # it failed part way, as a filter or a full disk makes it
            needs_a_look(f"`git checkout {head}` failed part way ({why[-300:]})", half)
            return 4
        raise Refused(f"`git checkout {head}` was refused: {why[-600:]}")
    # The tree must be clean at the head too, so that any change after the pass is the verifier's. Comparing with
    # what the checkout itself shows (a submodule the PR moved, a file only the worker's branch ignores) would
    # miss an edit to one of those, so such a checkout is returned and refused instead.
    if shown := showing(report):
        if still := returned(was, report):
            needs_a_look("the checkout could not be returned", still)
            return 4
        raise Refused(
            "at the PR's head this checkout shows changes of its own, and a verifier reviews the pushed head only; "
            f"put them right (update a submodule, move a file aside) and run the pass again:\n{shown[:600]}"
        )
    if harness == "claude":
        # the VM is the sandbox, as for Codex below; the final message is what `-p` prints on stdout
        cmd = ["claude", "-p", "--permission-mode", "bypassPermissions", "--output-format", "text"]
        cmd += ["--model", model] if model else []
    elif harness == "agy":
        # the VM is the sandbox; `agy -p` ignores stdin, so the brief is its prompt argument (#3052), and the final
        # message is what `-p` prints
        cmd = [
            "agy",
            "-p",
            brief,
            "--dangerously-skip-permissions",
            "--print-timeout",
            AGY_PRINT_TIMEOUT,
            "--output-format",
            "json",
        ]
        cmd += ["--model", model] if model else []
        cmd += ["--effort", effort] if effort else []
    else:
        cmd = ["codex", "exec", "--dangerously-bypass-approvals-and-sandbox", "-o", str(final)]
        cmd += ["-m", model] if model else []
        cmd += ["-c", f"model_reasoning_effort={effort}"] if effort else []
    # an earlier pass's file is not this pass's answer: one counts only when this pass wrote it
    before = {p: written(p) for p in (report, question) if p}
    code, wrote, stuck, started, ended = 1, {}, "", None, None
    try:
        started = time.time()
        code = (
            relay_exec(cmd, brief, final)
            if harness in ("claude", "agy")
            else codex_exec([*cmd, "-"], brief)
        )
        ended = time.time()
        if (
            harness == "agy"
        ):  # JSON on stdout: the final message back into `final`, its usage posted
            message, found = agy_result(text(final))
            final.write_text(message)
            post_child_usage(
                found and {"harness": harness, "model": model or "?", **found},
                run=f"{harness}/{started}",
            )
        else:
            post_child_usage(child_usage(harness, model, RELAYED[0]), run=f"{harness}/{started}")
        print(f"{harness} exited {code} after {ended - started:.0f} s", flush=True)
        # read before the checkout back, which rewrites a report path that both commits track
        wrote = {
            p: text(p) for p in (report, question) if p and written(p) not in (None, before[p])
        }
        wrote[final] = text(final)
        # A verdict of its own in the report file, else in the final message, wins. Failing both, the CLI may have
        # written the report elsewhere and ended on a link to it: read it before the checkout goes back.
        if not re.search(r"^SATISFIED:", wrote.get(report, ""), re.MULTILINE):
            if re.search(r"^SATISFIED:", wrote[final], re.MULTILINE):
                wrote.pop(report, None)
            elif linked := linked_report(wrote[final], Path.cwd()):
                print(f"the report is read from {linked[0]}, which the final message names")
                wrote[final] = linked[1]
                wrote.pop(report, None)
    finally:
        # The script never deletes or restores a file: git can't say which leftover hides something older (an
        # ignored file, a folder with its own repository), so a tree the verifier changed stays as it is,
        # detached at the PR's head, for someone to look at.
        stuck = showing(report) or returned(was, report)
        if stuck:
            needs_a_look("the pass left the checkout changed, so it stays as it is", stuck)
    phases = seconds(requested, began, started, ended)
    ask, body = (
        wrote.get(question, ""),
        wrote.get(report, "").strip() and wrote[report] or wrote[final],
    )
    try:
        if not code and ask.strip() and (why := repeat_ask(brief, ask)):
            print(f"cloud_verifier: {why}", file=sys.stderr)
            print(pass_line(pr, phases))
            return 4 if stuck else 1
        if not code and ask.strip():
            # verifier.md: a verifier that needs something from the lead writes <report>.question and stops
            event.url = send(
                pr, fold("## Verifier question", ask.strip().splitlines()[0], ask), phases
            )
            event.state, event.question = "needs-owner", ask
            return 4 if stuck else 3
        if code or not re.search(r"^SATISFIED:", body, re.MULTILINE):
            print(
                f"no report with a SATISFIED: line ({harness} exit {code}); the last of what it wrote:\n{body[-1500:]}"
            )
            print(pass_line(pr, phases))
            return 4 if stuck else 1
        event.url = send(pr, folded_report(body), phases)
        event.ended(body)
    except (Refused, OSError, ValueError) as e:  # not posted, so a failed pass
        print(f"cloud_verifier: {e}", file=sys.stderr)
        print(pass_line(pr, phases))  # a failed pass's time counts too
        return 4 if stuck else 1
    return 4 if stuck else 0


# the lines a reader of the comment needs in view: the verdict, as omnigent_agent.py's verdict_outcome reads them
VERDICT_LINES = re.compile(r"^(?:Head|VERDICT|SATISFIED|Risk|Logic change):.*$", re.MULTILINE)


def folded_report(body: str) -> str:
    """The report as one comment: its closing `Head:`/`VERDICT:`/`SATISFIED:`/`Risk:` lines in view, the whole report
    folded below them (folding.py). A `## Verifier question` stays unfolded and first, as the lead's wait reads it."""
    last = {m.group(0).split(":")[0]: m.group(0).strip() for m in VERDICT_LINES.finditer(body)}
    if not last:
        return body
    return fold("## Verifier report", "\n".join(last.values()), body.strip())


def post(pr: int, body: str) -> tuple[str, str | None]:
    """Post one comment on the PR through REST (GraphQL answers 403 in the VM) and return its URL and id."""
    posted = run(
        "gh",
        "api",
        f"repos/{{owner}}/{{repo}}/issues/{pr}/comments",
        "-F",
        "body=@-",  # from stdin: a long report does not fit an argument
        "--jq",
        ".html_url, .id",
        input=REDACT(body),  # a verifier that printed a login must not publish it
    )
    url, _, ident = posted.stdout.strip().partition("\n")
    return url, ident.strip() or None


# ── host: a Codex Cloud thread as the verifier's machine (route 1b) ───────────────────────────────────────────────
# ponytail: the endpoint, its subprotocol login and the cloud-only fields of `thread/start` are read from the ChatGPT
# web app (docs/knowledge/codex-verifier-in-the-cloud.md, route 1b), so they can change without notice. Every
# surprise raises Unusable, `thread` exits 2 and the lead falls back to route 2 or a host verifier, never to no
# verifier. Upgrade path: OpenAI's access tokens for automation, if they cover Cloud threads.

WS_URL = os.environ.get("CODEX_CLOUD_WS", "wss://codex-cloud-backend.chatgpt.com/")
USAGE_URL = os.environ.get("CODEX_CLOUD_USAGE", "https://chatgpt.com/backend-api/wham/usage")


class Unusable(Refused):
    """Route 1b does not answer as the probe saw it: use route 2 or the host verifier."""


class Socket:
    """A WebSocket client of text frames, standard library only: just what a JSON-RPC conversation needs."""

    def __init__(self, url: str, token: str) -> None:
        u = urllib.parse.urlparse(url)
        raw = socket.create_connection(
            (u.hostname, u.port or (443 if u.scheme == "wss" else 80)), timeout=60
        )
        self.sock = (
            ssl.create_default_context().wrap_socket(raw, server_hostname=u.hostname)
            if u.scheme == "wss"
            else raw
        )
        key = base64.b64encode(os.urandom(16)).decode()
        self.sock.sendall(
            (
                f"GET {u.path or '/'} HTTP/1.1\r\nHost: {u.netloc}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\nOrigin: https://chatgpt.com\r\n"
                f"Sec-WebSocket-Protocol: codex-app-server, openai-bearer.{token}\r\n\r\n"
            ).encode()
        )
        head = b""
        while b"\r\n\r\n" not in head:
            more = self.sock.recv(4096)
            if not more:
                break
            head += more
        self.buf = head.partition(b"\r\n\r\n")[2]
        status = head.split(b"\r\n")[0].decode(errors="replace")
        if " 101 " not in status:
            raise Unusable(f"the endpoint refused the WebSocket: {status}")

    def need(self, n: int) -> bytes:
        while len(self.buf) < n:
            more = self.sock.recv(65536)
            if not more:
                raise Unusable("the endpoint closed the connection")
            self.buf += more
        out, self.buf = self.buf[:n], self.buf[n:]
        return out

    def send(self, obj: dict) -> None:
        data = json.dumps(obj).encode()
        mask = os.urandom(4)
        n = len(data)
        size = (
            bytes([0x80 | n])
            if n < 126
            else b"\xfe" + n.to_bytes(2, "big")
            if n < 65536
            else b"\xff" + n.to_bytes(8, "big")
        )
        self.sock.sendall(
            b"\x81" + size + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(data))
        )

    def recv(self) -> dict:
        text = b""
        while True:
            b0, b1 = self.need(2)
            n = b1 & 0x7F
            n = (
                int.from_bytes(self.need(2), "big")
                if n == 126
                else int.from_bytes(self.need(8), "big")
                if n == 127
                else n
            )
            data = self.need(n)
            op = b0 & 0x0F
            if op == 8:
                raise Unusable("the endpoint closed the connection")
            if (
                op == 9
            ):  # ping: answer with the same bytes (a client frame is masked; a zero mask is a valid one)
                self.sock.sendall(b"\x8a" + bytes([0x80 | len(data)]) + b"\0\0\0\0" + data)
            elif op in (0, 1):
                text += data
                if b0 & 0x80:
                    msg = json.loads(text)
                    if not isinstance(msg, dict):
                        raise Unusable(f"the endpoint sent {type(msg).__name__}, not an object")
                    return msg


class Rpc:
    def __init__(self, token: str) -> None:
        try:
            self.ws = Socket(WS_URL, token)
        except OSError as e:
            raise Unusable(f"no connection to {WS_URL}: {e}") from e
        self.n = 0
        self.notes: list[dict] = []
        self.call("initialize", {"clientInfo": {"name": "cloud_verifier", "version": "1"}})
        self.ws.send({"method": "initialized"})

    def call(self, method: str, params: dict) -> dict:
        self.n += 1
        self.ws.send({"id": self.n, "method": method, "params": params})
        while True:
            msg = self.ws.recv()
            if msg.get("id") == self.n and "method" not in msg:
                if "error" in msg:
                    raise Unusable(f"{method} failed: {str(msg['error'])[:300]}")
                return msg.get("result") or {}
            if "method" in msg:
                self.notes.append(msg)

    def until(self, method: str, timeout: float) -> dict:
        """The next notification named `method`, with every other one kept in `notes`."""
        end = time.time() + timeout
        while time.time() < end:
            for i, note in enumerate(self.notes):
                if note["method"] == method:
                    return self.notes.pop(i)
            self.ws.sock.settimeout(max(1.0, end - time.time()))
            try:
                self.notes.append(self.ws.recv())
            except TimeoutError:
                break
        raise Unusable(f"no {method} within {int(timeout)} s")


def host_token() -> str:
    auth, why = host_login()
    if not auth:
        raise Unusable(f"route 1b needs the host's own Codex login: {why}")
    if expires_at(auth["tokens"]["access_token"]) < time.time() + 600:
        raise Unusable("the host's Codex login has run out: run `codex login` on the host")
    return auth["tokens"]["access_token"]


def quota(token: str) -> str:
    """The weekly Codex allowance used, as the endpoint states it ('?' when it does not)."""
    try:
        req = urllib.request.Request(USAGE_URL, headers={"Authorization": f"Bearer {token}"})
        with urllib.request.urlopen(req, timeout=20) as resp:
            body = json.load(resp)
        return json.dumps(body.get("rate_limit", body))[:300]
    except (OSError, ValueError, AttributeError):
        return "?"


def thread_start(rpc: Rpc, model: str | None, effort: str | None) -> tuple[str, str]:
    cfg = {"model_reasoning_effort": effort} if effort else {}
    got = rpc.call(
        "thread/start",
        {
            "model": model,
            "config": cfg,
            "sandbox": "danger-full-access",
            "approvalPolicy": "never",
            "serviceName": "codex_cloud",
            "environments": [{"environmentConfigId": None}],
        },
    )
    try:
        thread = got["thread"]["id"]
    except (KeyError, TypeError) as e:
        raise Unusable(f"thread/start answered without a thread id: {str(got)[:200]}") from e
    return thread, next(iter(got["thread"].get("environments") or [{}]), {}).get(
        "environmentId", ""
    )


def thread_exec(rpc: Rpc, thread: str, env: str, command: str) -> tuple[int, str]:
    got = rpc.call(
        "command/exec",
        {"threadId": thread, "environmentId": env, "command": ["bash", "-lc", command]},
    )
    return int(got.get("exitCode", 1)), (got.get("stdout") or "") + (got.get("stderr") or "")


# how long a thread's checkout may take, and how often it is read: one exec is killed after about 10 s with exit 124
# and no output, shorter than a clone, so the clone runs detached and short execs read its done file (#3962)
CHECKOUT_LIMIT = 900
CHECKOUT_POLL = 5.0
CHECKOUT_STOP = 5.0  # seconds an earlier attempt gets to stop, inside one exec's 10


def thread_checkout(rpc: Rpc, thread: str, env: str, pr: int, repo: str, sha: str) -> str:
    """Check out `sha` at ~/pr<pr> in the thread's VM and return the checkout's path. A folder whose HEAD doesn't
    resolve, a clone an earlier exec's limit killed, is cloned again."""
    d = f"pr{pr}"
    # each attempt's own log and done file, so an earlier attempt that finishes late never answers for this one
    own, pid = f"~/.{d}.checkout.{uuid.uuid4().hex[:8]}", f"~/.{d}.checkout.pid"
    log, done = f"{own}.log", f"{own}.done"
    script = (
        f"cd ~ && (git -C {d} rev-parse -q --verify HEAD >/dev/null 2>&1 && test -e {d}/.git "
        f"|| {{ rm -rf {d} && gh repo clone {repo} {d} -- -q; }}) && cd {d} "
        f"&& git fetch -q origin {sha} && git checkout -q --detach {sha} && mkdir -p tmp/loop && pwd"
    )
    # the code is written aside and renamed, so a read never sees a done file without it
    run = shlex.quote(f"{{ {script}; }} >{log} 2>&1; echo $? >{own}.tmp && mv {own}.tmp {done}")
    # an earlier attempt is stopped first, and only while its pid still runs a checkout of this PR: a finished one's
    # pid may since belong to another process. If it won't stop, this one doesn't start, so two never write at once.
    # It has stopped once no process of its group, or the pid itself, is left but a zombie: `kill -0` counts a zombie,
    # and a VM whose PID 1 never reaps orphans (a claude-cloud VM's) keeps one for good (#4204).
    stop = (
        f'p=$(cat {pid} 2>/dev/null); if test -n "$p" && ps -o args= -p "$p" 2>/dev/null | grep -q "\\.{d}\\.checkout\\."; '
        f'then kill -- -"$p" 2>/dev/null || kill "$p" 2>/dev/null; i=0; '
        f"while ps -A -o pgid= -o pid= -o stat= 2>/dev/null | "
        f"awk -v p=\"$p\" '($1==p||$2==p)&&$3!~/^Z/{{f=1}}END{{exit !f}}'; do i=$((i+1)); "
        f'test $i -gt {int(CHECKOUT_STOP * 10)} && {{ echo "an earlier checkout (pid $p) did not stop"; exit 1; }}; '
        f"sleep 0.1; done; fi; "
    )
    code, said = thread_exec(
        rpc,
        thread,
        env,
        f"{stop}rm -f ~/.{d}.checkout.*; (setsid nohup bash -c {run} </dev/null >/dev/null 2>&1 & echo $! >{pid})",
    )
    if code:
        raise Unusable(f"could not start the checkout of {sha} in the thread's VM: {said[-300:]}")
    ends = time.monotonic() + CHECKOUT_LIMIT
    while True:
        code, said = thread_exec(
            rpc,
            thread,
            env,
            f"if test -f {done}; then c=$(cat {done}); tail -n 20 {log}; "
            f"case $c in ''|*[!0-9]*) exit 1;; esac; exit $c; fi; echo running",
        )
        if said.strip() != "running":
            break
        if time.monotonic() > ends:
            _, tail = thread_exec(rpc, thread, env, f"tail -n 20 {log}")
            raise Unusable(
                f"the checkout of {sha} in the thread's VM did not finish in {CHECKOUT_LIMIT} s: {tail[-300:]}"
            )
        time.sleep(CHECKOUT_POLL)
    if code:
        raise Unusable(f"the checkout of {sha} in the thread's VM failed: {said[-300:]}")
    return said.strip().splitlines()[-1]


def thread_turn(
    rpc: Rpc, thread: str, text: str, model: str | None, effort: str | None, timeout: float
) -> str:
    """Send a turn and return the thread's final message once the turn completes."""
    turn: dict = {
        "threadId": thread,
        "clientUserMessageId": str(uuid.uuid4()),
        "input": [{"type": "text", "text": text}],
        "approvalPolicy": "never",
        "sandboxPolicy": {
            "type": "dangerFullAccess"
        },  # the thread's VM is the sandbox; a verifier needs Docker and writes
    }
    if model:  # the endpoint refuses a null, and collaborationMode without a model: unset, the thread's default runs
        settings = {"model": model} | ({"reasoning_effort": effort} if effort else {})
        turn |= {"model": model, "collaborationMode": {"mode": "default", "settings": settings}}
    before = newest_item(rpc, thread)
    rpc.call("turn/addUserMessage", turn)
    done = rpc.until("turn/completed", timeout)
    status = ((done.get("params") or {}).get("turn") or {}).get("status", "completed")
    if status != "completed":
        raise Unusable(f"the turn ended as {status}")
    rpc.notes.clear()
    for item in thread_items(rpc, thread):
        if item["id"] == before:
            break
        if item.get("type") == "agentMessage":
            return item.get("text") or ""
    return ""  # nothing new from this turn: never an earlier turn's message


def thread_items(rpc: Rpc, thread: str) -> list[dict]:
    got = rpc.call("thread/items/list", {"threadId": thread, "limit": 30, "sortDirection": "desc"})
    return [x["item"] for x in got.get("data") or []]


def newest_item(rpc: Rpc, thread: str) -> str:
    return next(iter(thread_items(rpc, thread)), {}).get("id", "")


def thread_verify(
    pr: int,
    brief_file: Path,
    model: str | None,
    effort: str | None,
    thread: str | None,
    env: str,
    pending_head: str | None = None,
) -> int:
    """One thread pass (`thread_review`) that writes its `verifier` event: an exit without a report ends it `failed`."""
    event = PassEvent()
    try:
        return thread_review(pr, brief_file, model, effort, thread, env, pending_head, event)
    finally:
        event.finish()


def ship_proofs(rpc: Rpc, thread: str, env: str, brief: str, checkout: str) -> None:
    """Write each proof log the brief names into the VM's checkout at the same path, since `tmp/loop/` is ignored
    by git and a fresh clone lacks the worker's logs (#3954). Only a relative path with no `..`, to a file inside this
    checkout, is sent, so a brief can't carry a file from outside the worktree, and it is never written through a symlink in the
    VM's checkout, since a later pass reuses that checkout. The log goes base64, in chunks under the kernel's
    per-argument limit and in frames under 64 KiB, as the thread API has no upload. A failed write is Unusable,
    since a head gets one Codex pass and one that can't read its proof is wasted."""
    here = Path.cwd().resolve()
    for name in re.findall(r"^- Proof log: (\S+)", brief, re.MULTILINE):
        path = Path(name)
        if (
            path.is_absolute()
            or ".." in path.parts
            or not path.is_file()
            or not path.resolve().is_relative_to(here)
        ):
            continue
        data = base64.b64encode(path.read_bytes()).decode()
        dest = shlex.quote(f"{checkout}/{path.as_posix()}")
        # A later pass reuses the VM's checkout, so no part of the path in it may be a symlink: none is written through.
        parts = " ".join(
            shlex.quote(f"{checkout}/{Path(*path.parts[: k + 1]).as_posix()}")
            for k in range(len(path.parts))
        )
        inside = (
            f'for p in {parts}; do [ ! -L "$p" ] || {{ echo "$p is a symlink" >&2; exit 3; }}; done'
            f' && mkdir -p "$(dirname {dest})"'
        )
        steps = [f"{inside} && : > {dest}"] + [
            f"printf %s {data[at : at + 49152]} | base64 -d >> {dest}"
            for at in range(0, len(data), 49152)
        ]
        for step in steps:
            code, said = thread_exec(rpc, thread, env, step)
            if code:
                raise Unusable(
                    f"could not write the proof log {name} in the thread's VM: {said[-200:]}"
                )


def thread_review(
    pr: int,
    brief_file: Path,
    model: str | None,
    effort: str | None,
    thread: str | None,
    env: str,
    pending_head: str | None,
    event: PassEvent,
) -> int:
    """One pass on a Codex Cloud thread: clone the PR head (a later pass reuses the thread's checkout), run the brief,
    read the report back from the thread's checkout, else take its final message, and write it at the brief's path."""
    brief = brief_file.read_text()
    require_budget(brief)
    out = report_path(brief)
    # a report or question committed at the brief's path is the head's: this pass writes beside it, never over it
    local = (
        out
        if out and not (tracked(out) or tracked(question_of(out)))
        else Path(f"tmp/loop/pr{pr}-thread.md")
    )
    token = host_token()
    print(f"quota before: {quota(token)}")
    rpc = Rpc(token)
    head = run(
        "gh",
        "pr",
        "view",
        str(pr),
        "--json",
        "headRefOid,headRepository,headRepositoryOwner,headRefName",
        "--jq",
        '.headRefOid+" "+.headRepositoryOwner.login+"/"+.headRepository.name+" "+.headRefName',
    ).stdout.split()
    head[0] = pending_head or head[0]
    refuse_repeat_codex_pass(pr, head[0])  # before a thread is made for it
    if not thread:
        thread, env = thread_start(rpc, model, effort)
        print(f"thread {thread} env {env}")
    event.start(head[2])
    checkout = thread_checkout(rpc, thread, env, pr, head[1], head[0])
    kept_tracked: set[str] = set()
    if out:  # an earlier pass's report in a reused checkout is never this pass's
        stale = shlex.quote(f"{checkout}/{out}")
        code, said = thread_exec(rpc, thread, env, set_aside(stale))
        if code:
            raise Unusable(
                f"could not set the earlier report aside in the thread's VM: {said[-200:]}"
            )
        kept_tracked = {
            line.removeprefix("tracked:")
            for line in said.splitlines()
            if line.startswith("tracked:")
        }
    ship_proofs(rpc, thread, env, brief, checkout)
    final = thread_turn(
        rpc,
        thread,
        f"Your checkout is {checkout}, at the PR's head. Run from it.\n\n{brief}",
        model,
        effort,
        3600,
    )
    body = ""
    if out and f"{checkout}/{out}" not in kept_tracked:
        code, body = thread_exec(rpc, thread, env, f"cat {shlex.quote(checkout + '/' + str(out))}")
        body = body if not code else ""
    body = body.strip() or final.strip()
    if (
        "SATISFIED:" not in body and "SATISFIED:" in final
    ):  # the final message's own verdict beats a link
        body = final.strip()
    print(f"quota after: {quota(token)}")
    if (
        out and "SATISFIED:" not in body and f"{checkout}/{out}.question" not in kept_tracked
    ):  # a verifier that stops on a question writes `<report>.question` (verifier.md)
        code, asked = thread_exec(
            rpc, thread, env, f"cat {shlex.quote(checkout + '/' + str(out) + '.question')}"
        )
        if not code and asked.strip() and (why := repeat_ask(brief, asked)):
            print(f"cloud_verifier: {why}", file=sys.stderr)
            return 1
        if not code and asked.strip():
            question = question_of(local)
            question.parent.mkdir(parents=True, exist_ok=True)
            question.write_text(asked)
            print(question)
            event.state, event.url, event.question = "needs-owner", str(question), asked
            return 3
    if "SATISFIED:" not in body:
        # the final message may end on a link to a report written elsewhere in the checkout (never outside it)
        top = shlex.quote(checkout)
        for name in linked_files(final):
            code, got = thread_exec(
                rpc,
                thread,
                env,
                f'cd {top} && p=$(realpath -- {shlex.quote(name)}) && test -f "$p" '
                f'&& case "$p" in "$(realpath .)"/*) cat "$p";; *) exit 1;; esac',
            )
            if not code and re.search(r"^SATISFIED:", got, re.MULTILINE):
                print(f"the report is read from {name}, which the final message names")
                body = got
                break
    if "SATISFIED:" not in body:
        print(
            f"the verifier wrote no report with a SATISFIED: line; its last message: {final.strip()[-500:]}",
            file=sys.stderr,
        )
        return 1
    target = local
    target.parent.mkdir(parents=True, exist_ok=True)
    body = re.sub(
        r"\A\s*Verifier:[^\n]*\n", "", body
    )  # the signature is the command line's, not the model's own claim
    nth = re.search(r"pass (\d+)", brief)
    target.write_text(
        f"Verifier: {signature(model, effort)}, pass {nth[1] if nth else 1}\n\n{body.strip()}\n"
    )
    print(target)
    event.url = str(target)
    event.ended(body)
    return 0


def main(argv: list[str] | None = None) -> int:
    """Run one command with stdout and stderr redacted: a secret's value never reaches the output, even in a
    traceback, which is printed here (exit 1, as Python gives an uncaught one) rather than raised past the writer."""
    REDACT.seed(os.environ.get(VAR, ""))
    out, err = sys.stdout, sys.stderr
    sys.stdout, sys.stderr = wrapped = Redacting(out), Redacting(err)
    try:
        return command(argv)
    except Exception:  # noqa: BLE001 - printed in full below, only through the redactor
        traceback.print_exc()
        return 1
    finally:
        for stream in wrapped:
            stream.end()
        sys.stdout, sys.stderr = out, err


def loop_config():
    """the omnigent-agents skill's `loop_config.py`, the one resolver of the loop's operational config, loaded by path
    from the skill beside this one (`installed`), as `environments_client` is."""
    path = installed("omnigent-agents") / "loop_config.py"
    if not path.is_file():
        raise Refused(f"{path} is missing: install the omnigent-agents skill beside this one")
    spec = importlib.util.spec_from_file_location(f"{__name__}_loop_config", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# the setup's loop.yml for a cloud VM (`loop_config.py export`, base64), which `seed` puts in the environment and a
# pass in the VM writes to ~/.agents/loop.yml: the file is what the resolver reads, never this variable
SNAPSHOT_VAR = "AGENTS_LOOP_YML"
SNAPSHOT_HEAD = "# loop_config.py export"


def snapshot_text() -> str:
    """The setup's loop config as `loop_config.py export` prints it, for the cloud environment; a config that does not
    validate is refused, so a malformed one never reaches a VM."""
    config_module = loop_config()
    root = run("git", "rev-parse", "--show-toplevel", check=False).stdout.strip() or None
    try:
        text, dropped = config_module.export(config_module.load_config(root))
    except config_module.ConfigError as e:
        raise Refused(f"loop config: {e}") from None
    if dropped:
        print(
            f"cloud_verifier: left out of the VM's loop.yml: {', '.join(dropped)}", file=sys.stderr
        )
    return text


def materialize_snapshot(home: Path | None = None) -> Path | None:
    """Write `$AGENTS_LOOP_YML` (what `seed` stored) to ~/.agents/loop.yml in this VM, unless a loop.yml there is not
    an earlier snapshot (a host's own setup is never overwritten). The path written, else None."""
    if not (seeded := os.environ.get(SNAPSHOT_VAR)):
        return None
    try:
        text = base64.b64decode(seeded, validate=True).decode()
    except (ValueError, UnicodeDecodeError):
        raise Refused(f"${SNAPSHOT_VAR} is not a base64 loop.yml: seed again on the host") from None
    target = (home or Path.home()) / ".agents" / "loop.yml"
    if target.is_file() and not target.read_text().startswith(SNAPSHOT_HEAD):
        print(
            f"cloud_verifier: {target} is this machine's own, so ${SNAPSHOT_VAR} is not written",
            file=sys.stderr,
        )
        return None
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text)
    return target


def pr_risk(pr: int | None) -> str | None:
    """The PR's risk as the gatekeeper's `check rerun` rates it (what a `by_risk` entry matches), None unrated."""
    if not pr:
        return None
    done = subprocess.run(
        [
            "uv",
            "run",
            "-q",
            "--script",
            str(installed("gatekeeper") / "gatekeeper.py"),
            "check",
            "rerun",
            str(pr),
        ],
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
        timeout=120,
        check=False,
    )
    found = re.search(
        rf"^PR #{pr}: rerun: .*\(rated (low|medium|high|critical)\)", done.stdout, re.MULTILINE
    )
    return found[1] if found else None


def configured(args: argparse.Namespace) -> None:
    """Fill the model and effort a pass was not given from the loop config's `agents.verifier` (`loop_config.py`: the
    layers over each other, `by_risk` by the PR's rating), on the pass's harness: the entry's own where it runs that
    harness, else its `fallback` entry on it. A config that does not parse or validate is refused (exit 2), never
    passed over; a `verify` (the VM's pass) on which no model resolves is refused too, since the CLI's own default
    would spend the quota on a model nobody chose."""
    if args.command == "verify":
        materialize_snapshot()
    harness = getattr(args, "harness", None) or "codex"
    config_module = loop_config()
    here = os.getcwd()
    root = run("git", "rev-parse", "--show-toplevel", check=False).stdout.strip() or None
    try:  # read even when the flags name everything: a malformed config fails closed whatever the flags
        config = config_module.load_config(root)
    except config_module.ConfigError as e:
        raise Refused(f"loop config: {e}") from None
    if args.model and (args.effort or harness != "codex"):
        return
    got = config_module.resolve(config, "verifier", lambda: {"risk": pr_risk(args.pr)})
    model, effort, source = config_module.for_harness(got, harness)
    filled = (not args.model and model) or (harness != "claude" and not args.effort and effort)
    args.model = args.model or model
    if harness != "claude":  # the claude CLI takes no effort flag
        args.effort = args.effort or effort
    if args.command == "verify" and not args.model:
        raise Refused(
            f"no model resolves for {harness} in {here}: set agents.verifier.model (or a fallback entry on {harness})"
            " in ~/.agents/loop.yml, which `seed` puts in the VM, or pass --model"
        )
    if filled:
        print(
            f"model: {args.model or 'the harness default'}, effort: {args.effort or 'the harness default'}"
            f" (from {source}, unless flagged)",
            file=sys.stderr,
        )


def command(argv: list[str] | None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("login", help="device login into the seed home (host, once)")
    s = sub.add_parser(
        "seed", help="refresh the seed login and store a copy in the cloud environment (host)"
    )
    s.add_argument(
        "--env",
        action="append",
        help="environment id, once per environment; default: the one the loop config's cloud.env names",
    )
    s.add_argument(
        "--min-days",
        type=float,
        default=5,
        help="refresh the seed login when its access token has fewer days left",
    )
    s.add_argument(
        "--host-min-days",
        type=float,
        default=1,
        help="use the host's own login when its access token has at least this many days left",
    )
    s.add_argument(
        "--host-refresh-days",
        type=float,
        default=3,
        help="refresh the host's own login in place when its access token has fewer days left",
    )
    y = sub.add_parser(
        "env-sync",
        help="is the cloud environment's setup script the base branch's? --apply posts it (host)",
    )
    y.add_argument(
        "--env", help="environment id; default: the one the loop config's cloud.env names"
    )
    y.add_argument(
        "--script",
        help=f"the setup script's path; default: the loop config's cloud.setup_script, else {SETUP_SCRIPT}",
    )
    y.add_argument(
        "--base",
        help="the base branch's ref to read the script from; default: origin's HEAD, else origin/main",
    )
    y.add_argument(
        "--diff",
        action="store_true",
        help="print the unified diff between live and base scripts without applying (default without --apply)",
    )
    y.add_argument(
        "--apply", action="store_true", help="post the base branch's file, then read it back"
    )
    y.add_argument(
        "--force",
        action="store_true",
        help="allow --apply even when the base branch's script is marked incubating",
    )
    y.add_argument(
        "--landed",
        nargs="*",
        metavar="PATH",
        help="the files a landing changed: check only when they hold the active setup script, silently otherwise",
    )
    y.add_argument(
        "--landed-incomplete",
        action="store_true",
        help="with --landed: the forge listed only part of the landing's files, so check whatever they hold",
    )
    v = sub.add_parser(
        "verify", help="run a Codex or Claude verifier pass on the PR and post its report (VM)"
    )
    v.add_argument("--pr", type=int, required=True)
    v.add_argument("--brief", type=Path, required=True)
    v.add_argument(
        "--harness",
        choices=["codex", "claude", "agy"],
        default="codex",
        help="the verifier's harness, as the loop config names it: codex for a Claude-written PR, claude for a"
        " Codex-written one, agy when Codex has no quota (exit 5: no agy login here, use a host)",
    )
    v.add_argument("--model", help="the model id; the harness's own config decides when unset")
    v.add_argument(
        "--effort",
        help="Codex's reasoning effort, the harness's own config when unset; refused with --harness claude",
    )
    v.add_argument(
        "--requested",
        type=float,
        help="unix seconds the lead asked for the pass, for the footer's `Seconds: start`; unknown without it",
    )
    v.add_argument(
        "--no-post",
        action="store_true",
        help="a proof run: print the report and post no PR comment, so no verdict-like comment is left on the PR",
    )
    t = sub.add_parser(
        "thread",
        help="run a Codex verifier pass on a Codex Cloud thread, driven from this host (route 1b)",
    )
    t.add_argument("--pr", type=int, required=True)
    t.add_argument("--brief", type=Path, required=True)
    t.add_argument("--model")
    t.add_argument("--effort")
    t.add_argument(
        "--thread", help="a thread a pass before it started: the later pass runs on its machine"
    )
    t.add_argument(
        "--head", help="check out this commit instead of the PR's head (a pass on an earlier head)"
    )
    t.add_argument(
        "--env", default="", help="that thread's environment id, printed by its first pass"
    )
    x = sub.add_parser(
        "thread-exec", help="run a shell command in a thread's VM, without a model turn"
    )
    x.add_argument("--thread", required=True)
    x.add_argument("--env", required=True)
    x.add_argument("cmd", nargs=argparse.REMAINDER, help="the command, after --")
    args = parser.parse_args(argv)
    try:
        if args.command == "login":
            return login()
        if args.command == "seed":
            return seed(args.env, args.min_days, args.host_min_days, args.host_refresh_days)
        if args.command == "env-sync":
            return env_sync(
                args.env,
                args.script,
                args.apply,
                args.base,
                diff=args.diff,
                force=args.force,
                landed=args.landed,
                landed_incomplete=args.landed_incomplete,
            )
        if args.command == "thread-exec":
            code, said = thread_exec(
                Rpc(host_token()),
                args.thread,
                args.env,
                shlex.join(args.cmd[args.cmd[:1] == ["--"] :]),
            )
            print(said, end="")
            return code
        configured(args)
        if args.command == "thread":
            return thread_verify(
                args.pr, args.brief, args.model, args.effort, args.thread, args.env, args.head
            )
        return verify(
            args.pr,
            args.brief,
            args.model,
            args.effort,
            args.harness,
            args.requested,
            not args.no_post,
        )
    except (Refused, OSError, ValueError, KeyError, TypeError, AttributeError) as e:
        if not args.command.startswith("thread") and not isinstance(e, Refused):
            raise
        why = f"{e}" if isinstance(e, Refused) else f"unexpected answer from the endpoint: {e!r}"
        print(
            f"cloud_verifier: {why} (use route 2 or the host verifier)"
            if args.command.startswith("thread")
            else f"cloud_verifier: {why}",
            file=sys.stderr,
        )
        return 2


if __name__ == "__main__":
    sys.exit(main())
