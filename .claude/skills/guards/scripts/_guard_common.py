"""What the ``guards`` package's push guards (``push_merge_guard.py``, ``hold_guard.py``) and its Claude Code
hooks share: finding the gated repository, splitting a shell command into its simple commands, the base branch,
git's ``pre-push`` ref rows, each guard's own switch (``push_merge: off``, ``poll_loop: off``) and its ignored branches (both in ``.agents/guards.yml``). Stdlib only, Python 3.9+, so git's own hook runs it with
no ``uv`` and no PyYAML. The guards' docs are the guards skill's SKILL.md, Push guards."""

from __future__ import annotations

import fnmatch
import json
import os
import re
import shlex
import subprocess
from pathlib import Path

# a gated repository: the gatekeeper's policy at its root, which the git hooks and these guards activate on
GATEKEEPER_FILE = Path(".gatekeeper.yml")
# legacy Markdown policy files that are no longer read since v0.37.44 (#4039, #4188): their presence without
# `.gatekeeper.yml` fails closed so a consumer bumping its pin without migrating never silently loses gating
LEGACY_GATEKEEPER_FILES = (
    Path("docs/agents/gatekeeper.md"),
    Path("docs/agents/loop.md"),
)
# a developer's own instructions at the repo root. The prose line `Engineering loop: off` in one is read by nothing
# since #4595 (a choice lives in YAML): a guard that finds it stays on and says what to write (retired_line_notice)
LOCAL_INSTRUCTIONS = ("AGENTS.local.md", "CLAUDE.local.md")
# the retired line is a line of its own: a mention of it inside a sentence (``Never set `Engineering loop: off` ...``) is none
LOOP_OFF = re.compile(r"^[ \t]*Engineering loop:[ \t]*off[ \t]*$", re.IGNORECASE | re.MULTILINE)
RETIRED_LINE = (
    "`Engineering loop: off` is no longer read (#4595), so this guard stays on: turn the loop off with"
    " `workflow.enabled: false` in your loop config, and this guard off with `{key}: off` in"
    " .agents/guards.local.yml (see https://github.com/kzarzycki/agent-skills/blob/main/MIGRATING.md"
    "#the-loop-and-each-guard-have-a-switch-of-their-own-4595-part-d-of-611)."
)
HOST_RUN = "LOOP_HOST_RUN"
ASSIGNMENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=")
SEPARATORS = {"&&", "||", ";", "|", "&", "|&", ";;", "(", ")", "\n"}
HEREDOC = re.compile(r"<<-?[ \t]*(['\"]?)([A-Za-z_][\w.-]*)\1")
# words a segment's real command follows: shell keywords and grouping, and wrappers that run the
# rest of the line as it is
KEYWORDS = {"if", "then", "else", "elif", "do", "while", "until", "!", "{", "}", "nohup", "exec"}
# wrappers that run the command after their own options, by the options that take a value
WRAPPERS = {
    "env": {"-u", "--unset", "-C", "--chdir"},
    "time": {"-f", "--format", "-o", "--output"},
    "sudo": {"-u", "-g", "-C", "-D", "-h", "-p", "-r", "-t", "-U", "-T", "--user", "--group"},
    "xargs": {"-n", "-I", "-P", "-L", "-d", "-a", "-s", "-E", "--max-args", "--max-procs"},
    "timeout": {"-s", "--signal", "-k", "--kill-after"},
}
SHELLS = {"bash", "sh", "zsh", "dash"}
SHELL_DEPTH = 3  # nested ``sh -c`` strings judged; deeper ones are allowed
# seconds origin may take to say its default branch, inside a Claude hook's 10 s budget
ASK_ORIGIN = 4
ZERO_OID = "0" * 40
REMOTE = re.compile(r"github\.com[:/]+([^/\s]+/[^/\s]+?)(?:\.git)?/?$")
# `git push` options that take the next word as their value, so it is no remote or refspec
PUSH_VALUED = {"-o", "--push-option", "--repo", "--receive-pack", "--exec", "--upload-pack"}
# git's options that come before its subcommand and take the next word as their value
GIT_VALUED = {
    "-C",
    "-c",
    "--git-dir",
    "--work-tree",
    "--namespace",
    "--config-env",
    "--exec-path",
    "--super-prefix",
}
# how far up the process tree a hook run under pre-commit looks for the `git push` that started it
PARENT_HOPS = 16
# git `-c` / env config entries that only affect which remote/refs a push selects (never run external programs/hooks)
SAFE_PUSH_CONFIG = re.compile(
    r"^(?:push\.default|remote\.pushdefault|remote\.[^=]+\.(?:push|pushurl|url|mirror)"
    r"|branch\.[^=]+\.(?:remote|pushremote|merge))=",
    re.IGNORECASE,
)
# Safe push-selection config captured before clear_git_env() drops GIT_CONFIG_COUNT / GIT_CONFIG_PARAMETERS
INHERITED_COUNT_CONFIG: list[str] = []
INHERITED_PARAM_CONFIG: list[str] = []


def repo_root(cwd: Path) -> Path | None:
    """The nearest directory at or above ``cwd`` holding ``.git`` (a checkout or a worktree)."""
    for path in (cwd, *cwd.parents):
        if (path / ".git").exists():
            return path
    return None


def gated_repo(cwd: Path) -> Path | None:
    """The repository root when it is gated: it has ``.gatekeeper.yml`` at its root; else None."""
    root = repo_root(cwd)
    return root if root is not None and (root / GATEKEEPER_FILE).is_file() else None


def legacy_gated_files(cwd: Path) -> list[Path]:
    """Legacy Markdown policy files present at ``cwd``'s repo root when ``.gatekeeper.yml`` is absent (#4188)."""
    root = repo_root(cwd)
    if root is None or (root / GATEKEEPER_FILE).is_file():
        return []
    return [p for p in LEGACY_GATEKEEPER_FILES if (root / p).is_file()]


def legacy_layout_refusal(guard: str, files: list[Path]) -> str:
    """Fail-closed refusal naming the legacy Markdown files and the migration path (#4188)."""
    found = ", ".join(p.as_posix() for p in files)
    return (
        f"{guard}: refused, found legacy policy file(s) ({found}) without `{GATEKEEPER_FILE}`: "
        "since v0.37.44 the pack reads policy only from `.gatekeeper.yml` and `.agents/loop.yml`, "
        "so this repo would otherwise run ungated (fail-open). "
        "Migrate to `.gatekeeper.yml` + `.agents/loop.yml` (update via Copier from "
        "project-templates >= v0.21.0-dev.3, or follow gatekeeper's policy.md migration steps) "
        "and remove the legacy Markdown files."
    )


def main_checkout(root: Path) -> Path | None:
    """The main checkout of the linked worktree at ``root`` (its ``.git`` file names
    ``<main>/.git/worktrees/<name>``), else None. Read from the file, with no subprocess."""
    try:
        text = (root / ".git").read_text(errors="replace") if (root / ".git").is_file() else ""
    except OSError:
        return None
    found = re.match(r"gitdir:[ \t]*(.+?)[ \t]*$", text.strip())
    if not found:
        return None
    gitdir = Path(found[1])
    gitdir = gitdir if gitdir.is_absolute() else Path(os.path.normpath(root / gitdir))
    return (
        gitdir.parents[2] if gitdir.parent.name == "worktrees" and len(gitdir.parents) > 2 else None
    )


def retired_line_found(cwd: Path) -> bool:
    """Whether ``Engineering loop: off`` stands in ``AGENTS.local.md`` or ``CLAUDE.local.md`` at the checkout's root
    (in a linked worktree, also at its main checkout's). Nothing acts on it (#4595); a guard asks only to say so."""
    root = repo_root(cwd)
    if root is None:
        return False
    for base in dict.fromkeys(r for r in (root, main_checkout(root)) if r is not None):
        for name in LOCAL_INSTRUCTIONS:
            try:
                if LOOP_OFF.search((base / name).read_text(errors="replace")):
                    return True
            except OSError:
                continue
    return False


def retired_line_notice(cwd: Path, key: str) -> str:
    """The one line a refusal of the guard whose switch is ``key`` adds when the retired prose line stands in ``cwd``'s
    checkout, else ``""``."""
    return RETIRED_LINE.format(key=key) if retired_line_found(cwd) else ""


def with_retired_notice(refusal: str, cwd: Path, key: str) -> str:
    """``refusal``, then ``retired_line_notice`` on a line of its own when there is one."""
    notice = retired_line_notice(cwd, key) if refusal else ""
    return f"{refusal}\n{notice}" if notice else refusal


# the guards' settings files, highest layer first under a root: this checkout's, then the repo's; this machine's and the
# setup's follow under the home directory (guards_layers)
# a value the guards can't read for sure (a file that is no YAML, a key of another shape): the guard stays on
UNREAD = "\0unread"
# a plain YAML scalar the line reader takes as a name; one starting with an indicator, or holding `: ` or ` #`, it
# leaves to YAML (UNREAD)
PLAIN = re.compile(r"[^\s\-?:,\[\]{}#&*!|>'\"%@`][^\n]*")
# plain scalars YAML reads as no string (a boolean, a null), which PyYAML's read refuses as a glob: UNREAD here too
YAML_WORDS = {"true", "false", "yes", "no", "on", "off", "y", "n", "null", "~"}


GUARDS_LOCAL_YML = Path(".agents") / "guards.local.yml"
GUARDS_YML = Path(".agents") / "guards.yml"


def guards_layers(root: Path) -> list[Path]:
    """The guards' settings files for the checkout ``root``, highest layer first: this checkout's, the repo's, this
    machine's, the setup's. A linked worktree has no copy of the untracked ``guards.local.yml``, so its main
    checkout's comes next after its own."""
    home = Path.home()
    main = main_checkout(root)
    local = [root / GUARDS_LOCAL_YML] + ([main / GUARDS_LOCAL_YML] if main is not None else [])
    return [*local, root / GUARDS_YML, home / GUARDS_LOCAL_YML, home / GUARDS_YML]


def head_branch(root: Path) -> str | None:
    """The branch checked out at the checkout or linked worktree ``root``, read from its own ``HEAD`` file (a
    worktree's is under the gitdir its ``.git`` file names) with no subprocess; None when HEAD is detached or
    unreadable."""
    dotgit = root / ".git"
    try:
        if dotgit.is_file():
            found = re.match(
                r"gitdir:[ \t]*(.+?)[ \t]*$", dotgit.read_text(errors="replace").strip()
            )
            if not found:
                return None
            gitdir = Path(found[1])
            gitdir = gitdir if gitdir.is_absolute() else Path(os.path.normpath(root / gitdir))
        else:
            gitdir = dotgit
        head = (gitdir / "HEAD").read_text(errors="replace").strip()
    except OSError:
        return None
    prefix = "ref: refs/heads/"
    return head[len(prefix) :] if head.startswith(prefix) and len(head) > len(prefix) else None


def ignore_branches_of(text: str, load=None):
    """``ignore_branches`` in a guards.yml's ``text``: its list of globs, None where it sets none, UNREAD where it
    can't be read for sure (the guard stays on). Read by ``load``, a YAML loader the caller brings (a hook's
    PyYAML, where it is installed), else by ``_ignore_branches_by_line``, so this module imports only the standard
    library."""
    if load is None:
        return _ignore_branches_by_line(text)
    try:
        data = load(text)
    except Exception:  # noqa: BLE001  (no YAML, or a loader's own error: unread, so the guard stays on)
        return UNREAD
    if data is None:
        return None
    if not isinstance(data, dict):
        return UNREAD
    found = data.get("ignore_branches")
    if found is None:
        return None
    ok = isinstance(found, list) and all(isinstance(p, str) and p.strip() for p in found)
    return found if ok else UNREAD


def _uncommented(value: str) -> str:
    return re.sub(r"(?:^|[ \t]+)#.*$", "", value).strip()


def _scalar(value: str):
    """One list item as YAML reads it, quoted or plain, else UNREAD."""
    if len(value) > 1 and value[0] == value[-1] and value[0] in "'\"":
        inner = value[1:-1]
        return inner if inner.strip() and not re.search(r"['\"\\]", inner) else UNREAD
    typed = value.lower() in YAML_WORDS or re.fullmatch(r"[-+.\d_eE:]+", value)
    return value if PLAIN.fullmatch(value) and ": " not in value and not typed else UNREAD


def _flow_list(value: str):
    """A one-line ``[a, "b"]`` list, else UNREAD."""
    found = re.fullmatch(r"\[([^\[\]{}]*)\]", value)
    if not found:
        return UNREAD
    if not found[1].strip():
        return []
    items = [_scalar(item.strip()) for item in found[1].split(",")]
    return UNREAD if any(item is UNREAD for item in items) else items


def _ignore_branches_by_line(text: str):
    """Top-level ``ignore_branches`` without PyYAML: the forms a person writes (``- <glob>`` rows or a ``[...]``
    list); any other shape is UNREAD, so this reader is never looser than YAML."""
    lines = text.splitlines()
    tops = [at for at, line in enumerate(lines) if re.match(r"^ignore_branches:", line)]
    if len(tops) > 1 or any(re.match(r"^[\[{]", line) for line in lines):
        return UNREAD  # a key set twice, or a file that is no map: YAML's to read
    for at in tops:
        value = _uncommented(lines[at][len("ignore_branches:") :])
        if value.startswith("["):
            return _flow_list(value)
        if value:
            return UNREAD
        found = []
        for sub in lines[at + 1 :]:
            if not sub.strip() or sub.lstrip().startswith("#"):
                continue
            if re.match(r"\S", sub) and not sub.startswith("-"):
                break  # the next key
            entry = re.match(r"^[ \t]*-(?:[ \t]+(.*))?$", sub)
            if not entry:
                return UNREAD
            glob = _scalar(_uncommented(entry[1] or ""))
            if glob is UNREAD:
                return UNREAD
            found.append(glob)
        return found or None
    return None


def ignore_patterns(root: Path, load=None) -> list[str]:
    """``ignore_branches`` as the highest guards.yml layer that sets it gives it (``[]`` in a higher layer clears a
    lower one's list); none when no layer sets it, or when a file the guard reads can't be read for sure (fails closed:
    a guard stays on rather than going off on a guess). ``load`` as ignore_branches_of takes it."""
    for path in guards_layers(root):
        try:
            text = path.read_text(errors="replace")
        except OSError:
            continue
        found = ignore_branches_of(text, load)
        if found is None:
            continue
        return [] if found is UNREAD else list(found)
    return []


def branch_ignored(cwd: Path, branch: str | None = None, load=None) -> bool:
    """Whether ``ignore_branches`` in ``.agents/guards.yml`` (ignore_patterns) names ``branch``, by default the one
    checked out where ``cwd`` is (head_branch), as a ``fnmatch`` glob (``spike/*``): the guards that read it
    (poll_loop_guard, push_merge_guard) leave work on such a branch alone. A detached HEAD is never ignored. ``load``
    as ignore_branches_of takes it."""
    root = repo_root(cwd)
    if root is None:
        return False
    name = branch if branch is not None else head_branch(root)
    if not name:
        return False
    return any(fnmatch.fnmatchcase(name, pattern) for pattern in ignore_patterns(root, load))


def _switch_value(value):
    """One switch's value as a loader or the line reader gives it: True where it is off, False where it is on, UNREAD
    otherwise. YAML 1.1 reads a bare ``off`` as False and ``on`` as True, so those count as the words."""
    if value is False:
        return True
    if value is True:
        return False
    if isinstance(value, str):
        word = value.strip().lower()
        return True if word == "off" else False if word == "on" else UNREAD
    return UNREAD


def switch_of(text: str, key: str, load=None):
    """``key`` (a guard's switch, ``push_merge`` or ``poll_loop``) in a guards.yml's ``text``: True where it says
    ``off``, False where it says ``on``, None where the file doesn't set it, UNREAD where it can't be read for sure.
    Read by ``load`` as ignore_branches_of takes it, else line by line."""
    if load is None:
        return _switch_by_line(text, key)
    try:
        data = load(text)
    except Exception:  # noqa: BLE001  (no YAML, or a loader's own error: unread)
        return UNREAD
    if data is None:
        return None
    if not isinstance(data, dict):
        return UNREAD
    if key not in data:
        return None
    return _switch_value(data[key])


def _switch_by_line(text: str, key: str):
    """Top-level ``key: off`` or ``on`` without PyYAML; any other shape is UNREAD, so this reader is never looser than
    YAML."""
    lines = text.splitlines()
    tops = [at for at, line in enumerate(lines) if re.match(rf"^{re.escape(key)}[ \t]*:", line)]
    if len(tops) > 1 or any(re.match(r"^[\[{]", line) for line in lines):
        return UNREAD  # a key set twice, or a file that is no map: YAML's to read
    if not tops:
        return None
    value = _uncommented(lines[tops[0]].split(":", 1)[1])
    if len(value) > 1 and value[0] == value[-1] and value[0] in "'\"":
        value = value[1:-1]
    return _switch_value(value)


def guard_off(cwd: Path, key: str, load=None) -> bool:
    """Whether the guard whose switch is ``key`` is off at ``cwd``'s checkout: the highest guards.yml layer that sets
    it says ``off``. A layer it can't read for sure keeps the guard on (a higher layer that sets it still decides first).
    Each guard follows only its own key; the hold and secret guards have none."""
    root = repo_root(cwd)
    if root is None:
        return False
    for path in guards_layers(root):
        try:
            text = path.read_text(errors="replace")
        except OSError:
            continue
        found = switch_of(text, key, load)
        if found is None:
            continue
        return found is True
    return False


def drop_heredocs(command: str) -> str:
    """``command`` without its here-documents' bodies, which are data, not commands."""
    out: list[str] = []
    ending: str | None = None
    for line in command.split("\n"):
        if ending is not None:
            if line.strip() == ending:
                ending = None
            continue
        out.append(line)
        if found := HEREDOC.search(line.replace("<<<", "   ")):
            ending = found.group(2)
    return "\n".join(out)


def _strip_shell_comments(text: str) -> str:
    """Drop POSIX shell ``#`` comments starting at word boundaries while preserving ``#`` inside words and quotes."""
    out: list[str] = []
    in_single = in_double = escaped = False
    word_start = True
    i, n = 0, len(text)
    while i < n:
        ch = text[i]
        if escaped:
            out.append(ch)
            escaped = False
            word_start = False
        elif in_single:
            out.append(ch)
            if ch == "'":
                in_single = False
            word_start = False
        elif in_double:
            out.append(ch)
            if ch == "\\":
                escaped = True
            elif ch == '"':
                in_double = False
            word_start = False
        elif ch == "\\" and i + 1 < n:
            out.append(ch)
            escaped = True
            word_start = False
        elif ch == "'":
            out.append(ch)
            in_single = True
            word_start = False
        elif ch == '"':
            out.append(ch)
            in_double = True
            word_start = False
        elif ch == "#" and word_start:
            while i < n and text[i] != "\n":
                i += 1
            if i < n:
                out.append("\n")
            word_start = True
        else:
            out.append(ch)
            word_start = ch in " \t\r\n;&|()"
        i += 1
    return "".join(out)


def segments(command: str) -> list[list[str]]:
    """The words of each simple command in ``command``, split at ``&&``, ``||``, ``;``, ``|``,
    ``&``, a newline and parentheses. Raises ValueError on a quote it can't close."""
    lex = shlex.shlex(
        _strip_shell_comments(drop_heredocs(command)),
        posix=True,
        punctuation_chars="();<>|&\n",
    )
    lex.whitespace = " \t\r"
    lex.whitespace_split = True
    lex.commenters = ""
    parts: list[list[str]] = [[]]
    target = False  # the next word is a redirection's file, no argument
    for token in lex:
        if token in SEPARATORS or (token and set(token) <= set(";&|\n")):
            parts.append([])
            target = False
        elif token and set(token) <= set("<>&") and set(token) & set("<>"):
            if parts[-1] and parts[-1][-1].isdigit():  # the 2 of 2>file
                parts[-1].pop()
            target = True
        elif target:  # the file, or the 1 of 2>&1
            target = False
        else:
            parts[-1].append(token)
    return [p for p in parts if p]


def chdir(here: Path | None, target: str | None) -> Path | None:
    """The directory ``cd <target>`` moves to from ``here``; None when it can't be known (no
    target, ``-``, a variable or a substitution), and then nothing after it is judged."""
    if here is None or not target or target == "-" or "$" in target or "`" in target:
        return None
    path = Path(os.path.expanduser(target))
    if str(path).startswith("~"):
        return None
    return Path(os.path.normpath(path if path.is_absolute() else here / path))


def strip_leading(words: list[str], here: Path | None) -> tuple[list[str], bool, Path | None]:
    """The words after a segment's leading ``cd <dir>``, env assignments, shell keywords (``if``,
    ``then``, ``do``, ``!``, ``{`` and the like), ``nohup``, ``exec``, ``command`` and the wrappers
    in ``WRAPPERS`` with their options (and ``timeout``'s duration); whether a
    ``LOOP_HOST_RUN=<reason>`` assignment was among them; and the directory the rest runs in."""
    host = False
    i = 0
    while i < len(words):
        word = words[i]
        if ASSIGNMENT.match(word):
            name, _, value = word.partition("=")
            host |= name == HOST_RUN and bool(value.strip())
            i += 1
        elif word == "cd":
            here = chdir(here, words[i + 1] if i + 1 < len(words) else None)
            i += 2
        elif word in KEYWORDS:
            i += 1
        elif word == "command":  # ``command -v`` leaves ``-v`` first, which is no run
            i += 1
            while i < len(words) and words[i] == "-p":
                i += 1
        elif word in WRAPPERS:
            valued = WRAPPERS[word]
            i += 1
            while i < len(words) and words[i].startswith("-") and words[i] != "-":
                if words[i] == "--":
                    i += 1
                    break
                i += 2 if words[i] in valued else 1
            if word == "timeout":
                i += 1  # the duration
        else:
            break
    return words[i:], host, here


def shell_string(words: list[str]) -> str | None:
    """The command string of ``bash|sh|zsh|dash [options] -c <string>``, else None."""
    if not words or Path(words[0]).name not in SHELLS:
        return None
    i = 1
    while i < len(words) and words[i][:1] in "-+":
        word = words[i]
        if not word.startswith("--") and "c" in word[1:]:
            return words[i + 1] if i + 1 < len(words) else None
        i += 2 if word in ("-o", "+o") else 1
    return None


def git(cwd: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", str(cwd), *args], capture_output=True, text=True, timeout=8, check=False
    )


def run(cwd: Path, *argv: str) -> subprocess.CompletedProcess:
    return subprocess.run(argv, cwd=cwd, capture_output=True, text=True, timeout=8, check=False)


# the bases one guard run has read, by (checkout, remote, cfg_opts); a guard's main() turns it on (``{}``), so a run
# asks a remote for its default branch once however many refs it judges, and a library caller reads afresh each time
BASES: dict[tuple[str, str, tuple[str, ...]], str | None] | None = None


def _raw_remote_urls(
    cwd: Path, remote: str, cfg_opts: tuple[str, ...] | list[str] = ()
) -> tuple[str | None, str | None]:
    """Raw configured ``(pushurl, url)`` for ``remote`` from git config (honouring safe ``-c`` ``cfg_opts``)."""
    # POSIX ERE (git config --get-regexp does not accept Python's non-capturing `(?:...)`)
    escaped = re.sub(r"([.^$*+?()[\]{}|\\])", r"\\\1", remote)
    pat = rf"^remote\.{escaped}\.(push)?url$"
    out = run(cwd, "git", *cfg_opts, "config", "--get-regexp", pat)
    pushurl = fetchurl = None
    if out.returncode == 0 and out.stdout.strip():
        for line in out.stdout.splitlines():
            key, _, val = line.partition(" ")
            low = key.lower()
            if low.endswith(".pushurl"):
                pushurl = val.strip()
            elif low.endswith(".url"):
                fetchurl = val.strip()
    return pushurl, fetchurl


def _effective_url(
    cwd: Path, remote: str, *, push: bool, cfg_opts: tuple[str, ...] | list[str] = ()
) -> str | None:
    """Git's effective URL for ``remote`` (expanding ``insteadOf`` / ``pushInsteadOf`` and honouring ``cfg_opts``)."""
    argv = ("remote", "get-url", "--push", remote) if push else ("remote", "get-url", remote)
    out = run(cwd, "git", *cfg_opts, *argv)
    return (out.stdout.strip() or None) if out.returncode == 0 else None


def base_ref(
    cwd: Path,
    remote: str = "origin",
    url: str | None = None,
    cfg_opts: tuple[str, ...] | list[str] = (),
) -> str | None:
    """``<remote>/<default branch>`` of the remote a push goes to (``origin`` unless named): the branch the remote
    says its HEAD is now (``git ls-remote --symref``), else, when it can't be reached or names none, its ``HEAD`` as
    the clone recorded it, else its ``main``; the remote-tracking branch of that name, or ``origin``'s where the
    remote has none (a URL, or a remote never fetched). None when no such ref answers. The remote is asked first,
    since ``git fetch`` never moves the recorded one, so a clone made while the default was another branch would judge
    against that branch (#3197). The remote is asked where pushes go: ``url`` (the one git hands a hook), else git's
    effective push URL (``pushurl`` / ``pushInsteadOf`` / ``-c``), else the remote itself. Read once per guard run
    (``BASES``)."""
    opts = tuple(cfg_opts)
    key = (str(cwd), f"{remote} {url or ''}", opts)
    if BASES is not None and key in BASES:
        return BASES[key]
    target = url or _effective_url(cwd, remote, push=True, cfg_opts=opts)
    found = _base_ref(cwd, remote, target, cfg_opts=opts)
    if BASES is not None:
        BASES[key] = found
    return found


def _git_noninteractive(cwd: Path, *argv: str) -> subprocess.CompletedProcess | None:
    """Run ``git -C <cwd> <argv>`` detached from any terminal with prompts disabled and ``ASK_ORIGIN`` timeout."""
    try:
        return subprocess.run(
            ["git", "-C", str(cwd), *argv],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=ASK_ORIGIN,
            check=False,
            start_new_session=True,
            env={**os.environ, "GIT_TERMINAL_PROMPT": "0", "SSH_ASKPASS_REQUIRE": "never"},
        )
    except (OSError, subprocess.TimeoutExpired):
        return None


def _base_ref(
    cwd: Path,
    remote: str,
    target: str | None = None,
    cfg_opts: tuple[str, ...] | list[str] = (),
) -> str | None:
    said = _git_noninteractive(cwd, *cfg_opts, "ls-remote", "--symref", target or remote, "HEAD")
    asked = (
        re.search(r"^ref: refs/heads/(\S+)\tHEAD$", said.stdout, re.MULTILINE)
        if said is not None and said.returncode == 0
        else None
    )
    names = list(dict.fromkeys(r for r in (remote, "origin") if "/" not in r and ":" not in r))
    if asked:
        branch = asked[1]
        held = [
            r
            for r in names
            if git(cwd, "rev-parse", "--verify", "-q", f"refs/remotes/{r}/{branch}").returncode == 0
        ]
        return f"{(held or names or ['origin'])[0]}/{branch}"
    for name in names:
        head = git(cwd, "symbolic-ref", "--short", f"refs/remotes/{name}/HEAD")
        if head.returncode == 0 and head.stdout.strip():
            return head.stdout.strip()
        if git(cwd, "rev-parse", "--verify", "-q", f"refs/remotes/{name}/main").returncode == 0:
            return f"{name}/main"
    return None


def repo_of(
    cwd: Path,
    remote: str = "origin",
    url: str | None = None,
    cfg_opts: tuple[str, ...] | list[str] = (),
) -> str | None:
    """``owner/name`` on GitHub of the remote a push goes to (``origin`` unless named), where its pushes land: ``url``
    (the one git hands a hook), else git's effective push URL (``pushurl`` / ``pushInsteadOf`` / ``insteadOf`` /
    ``-c``), falling back to the raw configured URL only when ``insteadOf`` rewrote the same GitHub URL rather than a
    push-only override pointing at a non-GitHub destination; else the remote itself when the push names a URL; else
    None."""
    if url:
        cleaned = url.strip()
        if match := REMOTE.search(cleaned):
            return match[1]
        pushurl, fetchurl = _raw_remote_urls(cwd, remote, cfg_opts=cfg_opts)
        if pushurl:
            return match[1] if (match := REMOTE.search(pushurl)) else None
        eff_fetch = _effective_url(cwd, remote, push=False, cfg_opts=cfg_opts)
        if eff_fetch and eff_fetch == cleaned and fetchurl and (match := REMOTE.search(fetchurl)):
            return match[1]
        return None
    eff_push = _effective_url(cwd, remote, push=True, cfg_opts=cfg_opts)
    if eff_push and (match := REMOTE.search(eff_push)):
        return match[1]
    pushurl, fetchurl = _raw_remote_urls(cwd, remote, cfg_opts=cfg_opts)
    if pushurl:
        return match[1] if (match := REMOTE.search(pushurl)) else None
    eff_fetch = _effective_url(cwd, remote, push=False, cfg_opts=cfg_opts)
    if eff_push and eff_fetch and eff_push != eff_fetch:
        return None  # pushInsteadOf redirected push to a non-GitHub target
    if fetchurl and (match := REMOTE.search(fetchurl)):
        return match[1]
    match = REMOTE.search(remote)
    return match[1] if match else None


def parse_repo_spec(spec: str | None) -> str | None:
    """``owner/name`` from a ``gh`` repo flag / ``GH_REPO`` value (``owner/name``, ``github.com/owner/name``, or URL)."""
    if not spec:
        return None
    cleaned = spec.strip()
    if match := REMOTE.search(cleaned):
        return match[1]
    if re.fullmatch(r"[^/\s]+/[^/\s]+", cleaned):
        return cleaned.removesuffix(".git")
    return None


def fetch_repo_of(cwd: Path, remote: str = "origin") -> str | None:
    """``owner/name`` on GitHub of ``remote``'s fetch URL (ignoring ``pushurl``/``pushInsteadOf``), for PR target lookup."""
    eff_fetch = _effective_url(cwd, remote, push=False)
    if eff_fetch and (match := REMOTE.search(eff_fetch)):
        return match[1]
    _pushurl, fetchurl = _raw_remote_urls(cwd, remote)
    if fetchurl and (match := REMOTE.search(fetchurl)):
        return match[1]
    return None


def gh_default_repo(cwd: Path) -> str | None:
    """The repository ``gh pr create`` targets when no ``-R``/``GH_REPO`` override is set: the remote marked
    ``remote.<r>.gh-resolved=base``, else ``origin``'s fetch URL, else ``repo_of(cwd)``."""
    out = run(cwd, "git", "config", "--get-regexp", r"^remote\..*\.gh-resolved$")
    if out.returncode == 0:
        for line in out.stdout.splitlines():
            key, _, val = line.partition(" ")
            if val.strip() == "base":
                rem = key.removeprefix("remote.").removesuffix(".gh-resolved")
                if repo := fetch_repo_of(cwd, rem):
                    return repo
    return fetch_repo_of(cwd, "origin") or repo_of(cwd)


def api(cwd: Path, path: str, *fields: str):
    """``gh api -X GET <path>``'s JSON, else None (``gh`` missing, offline, refused or unparsable)."""
    try:
        out = run(cwd, "gh", "api", "-X", "GET", path, *fields)
    except (OSError, subprocess.TimeoutExpired):
        return None
    try:
        return json.loads(out.stdout) if out.returncode == 0 else None
    except ValueError:
        return None


def open_pulls(cwd: Path, repo: str, branch: str):
    """The open PRs whose head is ``branch`` of ``repo``, as ``gh api`` lists them; None when that can't be read."""
    owner = repo.split("/")[0]
    return api(cwd, f"repos/{repo}/pulls", "-f", f"head={owner}:{branch}", "-f", "state=open")


def current_branch(cwd: Path) -> str | None:
    """The branch checked out in ``cwd``; None when HEAD is detached or unreadable. Reads the full symbolic ref so a
    tag sharing the branch name never yields ``heads/<name>``."""
    out = git(cwd, "symbolic-ref", "-q", "HEAD")
    ref = out.stdout.strip() if out.returncode == 0 else ""
    return ref.removeprefix("refs/heads/") if ref.startswith("refs/heads/") else None


def git_subcommand(rest: list[str]) -> tuple[str | None, list[str], Path | None]:
    """``(subcommand, args, -C dir)`` when ``rest`` runs ``git``, else ``(None, [], None)``."""
    if not rest or Path(rest[0]).name != "git":
        return None, [], None
    i, where = 1, None
    while i < len(rest) and rest[i].startswith("-"):
        if rest[i] == "-C" and i + 1 < len(rest):
            nxt = Path(rest[i + 1])
            where = nxt if where is None or nxt.is_absolute() else where / nxt
            i += 2
        else:
            i += 2 if rest[i] in GIT_VALUED else 1
    if i >= len(rest):
        return None, [], where
    return rest[i], rest[i + 1 :], where


def git_config_opts(rest: list[str]) -> list[str]:
    """Safe push-selection ``-c <k=v>`` options passed to ``git`` before its subcommand (``SAFE_PUSH_CONFIG`` only,
    so no command-executing option like ``core.sshCommand`` is ever forwarded into a probe)."""
    if not rest or Path(rest[0]).name != "git":
        return []
    opts: list[str] = []
    i = 1
    while i < len(rest) and rest[i].startswith("-"):
        word = rest[i]
        if word == "-c" and i + 1 < len(rest):
            if SAFE_PUSH_CONFIG.match(rest[i + 1]):
                opts.extend(["-c", rest[i + 1]])
            i += 2
        elif word.startswith("-c") and len(word) > 2:
            if SAFE_PUSH_CONFIG.match(word[2:]):
                opts.extend(["-c", word[2:]])
            i += 1
        elif word == "-C" and i + 1 < len(rest):
            i += 2
        else:
            i += 2 if word in GIT_VALUED else 1
    return opts


def git_push_call(argv: list[str]) -> tuple[list[str], list[str]] | None:
    """``(safe -c opts, push args)`` when ``argv`` runs ``git push`` (past git's own options), else None."""
    subcmd, args, _where = git_subcommand(argv)
    if subcmd != "push":
        return None
    return git_config_opts(argv), args


def git_push_args(argv: list[str]) -> list[str] | None:
    """The arguments after ``push`` when ``argv`` runs ``git push`` (past git's own options), else None."""
    found = git_push_call(argv)
    return found[1] if found is not None else None


def _parent(pid: int) -> tuple[int, list[str]] | None:
    """``(parent pid, argv)`` of process ``pid``: from ``/proc`` on Linux, else ``ps`` (whose argv loses its quoting);
    None when neither can tell."""
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
        argv = Path(f"/proc/{pid}/cmdline").read_bytes().decode(errors="replace").split("\0")
        return int(stat.rsplit(")", 1)[1].split()[1]), [a for a in argv if a]
    except (OSError, ValueError, IndexError):
        pass
    try:
        out = subprocess.run(
            ["ps", "-o", "ppid=,args=", "-p", str(pid)],
            capture_output=True,
            text=True,
            timeout=4,
            check=False,
        )
        ppid, _, args = out.stdout.strip().partition(" ")
        return (int(ppid), args.split()) if out.returncode == 0 else None
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None


def ancestor_push_call() -> tuple[list[str], list[str]] | None:
    """``(safe -c opts, push args)`` of the ``git push`` this process runs under, found up its parent processes
    (pre-commit, the hook's shell). None when no ancestor within ``PARENT_HOPS`` is a ``git push``."""
    pid = os.getppid()
    for _ in range(PARENT_HOPS):
        if pid <= 1 or (found := _parent(pid)) is None:
            return None
        parent, argv = found
        if (call := git_push_call(argv)) is not None:
            return call
        pid = parent
    return None


def _config_get(cwd: Path, *keys: str, cfg_opts: tuple[str, ...] | list[str] = ()) -> str | None:
    """Git's effective (last-wins) value of the first set scalar config key in ``keys``, honouring safe ``-c``
    ``cfg_opts`` so command-line overrides win over stored repository config."""
    for key in keys:
        out = git(cwd, *cfg_opts, "config", "--get", key)
        if out.returncode == 0 and out.stdout.strip():
            return out.stdout.strip()
    return None


def _config(cwd: Path, *keys: str, cfg_opts: tuple[str, ...] | list[str] = ()) -> list[str]:
    """Every value of the first multi-valued git config key in ``keys`` that is set here (honouring safe ``-c``
    ``cfg_opts``)."""
    for key in keys:
        out = git(cwd, *cfg_opts, "config", "--get-all", key)
        if out.returncode == 0 and out.stdout.strip():
            return out.stdout.split("\n")[:-1]
    return []


def _refs(cwd: Path, prefix: str = "refs/heads") -> list[tuple[str, str]]:
    """``(refname, commit oid)`` of every ref under ``prefix`` that resolves to a commit (peeling annotated tags)."""
    out = git(
        cwd,
        "for-each-ref",
        "--format=%(refname) %(if)%(*objectname)%(then)%(*objectname)%(else)%(objectname)%(end) "
        "%(if)%(*objecttype)%(then)%(*objecttype)%(else)%(objecttype)%(end)",
        prefix,
    )
    rows: list[tuple[str, str]] = []
    for line in out.stdout.splitlines():
        parts = line.split(" ")
        if len(parts) == 3 and parts[2] == "commit":
            rows.append((parts[0], parts[1]))
    return rows


def _local_branches(cwd: Path) -> list[tuple[str, str]]:
    """``(refname, oid)`` of every local branch."""
    return _refs(cwd, "refs/heads")


def norm_head(ref: str) -> str:
    """Normalize Git's ``@`` shorthand for ``HEAD`` (including ``@^...`` / ``@~...``)."""
    if ref == "@":
        return "HEAD"
    if ref.startswith(("@^", "@~")):
        return "HEAD" + ref[1:]
    return ref


def full_ref(name: str) -> str:
    return name if name.startswith("refs/") else f"refs/heads/{name}"


_full = full_ref


def _commit(cwd: Path, rev: str) -> str:
    """The commit ``rev`` names here, else ""."""
    return git(cwd, "rev-parse", "--verify", "-q", f"{rev}^{{commit}}").stdout.strip()


def _matching(cwd: Path, remote: str) -> list[tuple[str, str, str]]:
    """The rows of a matching push (the refspec ``:``, ``push.default=matching``): each local branch the remote has by
    name, read from its remote-tracking branches (their names only: a cached commit says nothing of the remote now)."""
    out = git(cwd, "for-each-ref", "--format=%(refname)", f"refs/remotes/{remote}")
    tracked = {ref.split("/", 3)[3] for ref in out.stdout.split() if ref.count("/") >= 3}
    return [
        (ref, oid, ref)
        for ref, oid in _local_branches(cwd)
        if ref.removeprefix("refs/heads/") in tracked
    ]


class _Push:
    """A ``git push``'s arguments, read: the remote it names (``--repo`` or the first word), its refspecs, and whether
    it sends every branch (``--all``, ``--branches``, ``--mirror``), the tags (``--tags``) or deletes (``--delete``)."""

    def __init__(self) -> None:
        self.remote: str | None = None
        self.refspecs: list[str] = []
        self.every = self.tags = self.delete = False


def _push_words(args: list[str]) -> _Push:
    push, words, named, i = _Push(), [], None, 0
    while i < len(args):
        word = args[i]
        if word == "--":
            words += args[i + 1 :]
            break
        flag, eq, value = word.partition("=")
        if flag in ("--all", "--branches", "--mirror"):
            push.every = True
        elif flag == "--tags":
            push.tags = True
        elif flag in ("--delete", "-d"):
            push.delete = True
        elif flag == "--repo":
            named = value if eq else (args[i + 1] if i + 1 < len(args) else None)
        if word in PUSH_VALUED:
            i += 2
            continue
        if not word.startswith("-"):
            words.append(word)
        i += 1
    push.remote = named or (words[0] if words else None)
    push.refspecs = words if named else words[1:]
    return push


def push_remote(
    args: list[str],
    cwd: Path,
    head: str | None = None,
    cfg_opts: tuple[str, ...] | list[str] = (),
) -> str:
    """The remote ``git push <args>`` sends to: the one it names (``--repo``, its first word), else the checked-out
    branch's ``pushRemote``, ``remote.pushDefault``, the branch's ``remote``, else ``origin`` when configured (or the
    sole configured remote when ``origin`` is absent), else ``origin``."""
    named = _push_words(args).remote
    if named:
        return named
    head = head if head is not None else current_branch(cwd)
    keys = (f"branch.{head}.pushRemote", "remote.pushDefault", f"branch.{head}.remote")
    if configured := _config_get(cwd, *keys, cfg_opts=cfg_opts):
        return configured
    out = run(cwd, "git", *cfg_opts, "remote")
    remotes = (
        [r.strip() for r in out.stdout.splitlines() if r.strip()] if out.returncode == 0 else []
    )
    if len(remotes) == 1:
        return remotes[0]
    return "origin"


# the update flags of `git push --porcelain` whose refs a push sends: a fast-forward, a forced update, a new ref
UPDATES = {" ", "+", "*"}


# `git push` options a probe may pass on: they choose the refs a push sends
PROBE_SELECT = {
    "--all",
    "--branches",
    "--mirror",
    "--tags",
    "--follow-tags",
    "-f",
    "--force",
    "--force-if-includes",
}
# `git push` options a probe reads and drops: they change no ref a push sends, nor where it goes
PROBE_DROP = {
    "-u",
    "--set-upstream",
    "-q",
    "--quiet",
    "-v",
    "--verbose",
    "--porcelain",
    "--dry-run",
    "-n",
    "--no-verify",
    "--verify",
    "--prune",
    "--atomic",
    "--no-atomic",
    "--signed",
    "--no-signed",
    "--progress",
    "--no-progress",
    "-4",
    "--ipv4",
    "-6",
    "--ipv6",
}


def probe_args(args: list[str]) -> list[str] | None:
    """The arguments of a ``git push --dry-run`` that asks what ``git push <args>`` sends and can't send anything
    itself: the ref-choosing options among ``args`` (``PROBE_SELECT``, ``--force-with-lease``), then ``--dry-run
    --porcelain --no-verify``, then ``--`` and the remote and refspecs, so git reads none of them as an option. None
    when ``args`` hold an option outside the known ones (``--no-dry-run``, ``--receive-pack``, a typo), which a probe
    never passes on."""
    select: list[str] = []
    words: list[str] = []
    named: str | None = None
    i = 0
    while i < len(args):
        word = args[i]
        flag, eq, value = word.partition("=")
        if word == "--":
            words += args[i + 1 :]
            break
        if word in PROBE_SELECT or flag == "--force-with-lease":
            select.append(word)
        elif word in PROBE_DROP:
            pass
        elif flag == "--repo" or word in ("-o", "--push-option") or flag == "--push-option":
            if flag == "--repo":
                named = value if eq else (args[i + 1] if i + 1 < len(args) else None)
            i += 1 if eq else 2
            continue
        elif word.startswith("-"):
            return None
        else:
            words.append(word)
        i += 1
    if named:
        words = [named, *words]
    return [*select, "--dry-run", "--porcelain", "--no-verify", "--", *words]


def _is_mirror(cwd: Path, remote: str, cfg_opts: tuple[str, ...] | list[str] = ()) -> bool:
    """Whether ``remote.<remote>.mirror`` is effectively true (honouring safe ``-c`` ``cfg_opts``)."""
    out = git(cwd, *cfg_opts, "config", "--bool", "--get", f"remote.{remote}.mirror")
    return out.returncode == 0 and out.stdout.strip().lower() == "true"


def _map_remote_push(full_src: str, push_specs: list[str]) -> list[str]:
    """Remote destinations mapped from ``full_src`` by configured ``remote.<r>.push`` refspecs (exact or ``*``
    wildcard), matching Git's rule when a command names a source without ``:<dst>`` (e.g. ``git push origin aaa`` with
    ``remote.origin.push=refs/heads/aaa:refs/heads/pr``)."""
    mapped: list[str] = []
    for spec in push_specs:
        bare = spec.lstrip("+")
        psrc, pcolon, pdst = bare.partition(":")
        if not pcolon or not psrc or not pdst:
            continue
        if "*" in psrc and "*" in pdst:
            pbefore, _, pafter = _full(psrc).partition("*")
            dbefore, _, dafter = _full(pdst).partition("*")
            if (
                full_src.startswith(pbefore)
                and full_src.endswith(pafter)
                and len(full_src) >= len(pbefore) + len(pafter)
            ):
                middle = full_src[len(pbefore) : len(full_src) - len(pafter)]
                mapped.append(f"{dbefore}{middle}{dafter}")
        elif "*" not in psrc and "*" not in pdst and _full(psrc) == full_src:
            mapped.append(_full(pdst))
    return mapped


ABBREV_REF_PREFIXES = ("heads/", "tags/", "remotes/")


def _has_abbrev_dest(spec: str) -> bool:
    """Whether ``spec`` names an abbreviated destination ref (e.g. ``HEAD:heads/pr``) that Git matches against the
    remote's advertised ``refs/<dst>`` before falling back to ``refs/heads/<dst>``."""
    _src, colon, dst = spec.lstrip("+").partition(":")
    return bool(colon and dst.startswith(ABBREV_REF_PREFIXES))


def _resolve_remote_dest(
    cwd: Path,
    remote: str,
    dst: str,
    cfg_opts: tuple[str, ...] | list[str] = (),
) -> str:
    """Resolve destination ``dst`` to its full remote ref, matching abbreviated ``heads/<name>`` / ``tags/<name>`` /
    ``remotes/<name>`` against the remote's advertised ``refs/<dst>`` (or local tracking/branch refs when offline)."""
    if dst.startswith(ABBREV_REF_PREFIXES):
        candidate = f"refs/{dst}"
        target = _effective_url(cwd, remote, push=True, cfg_opts=cfg_opts) or remote
        said = _git_noninteractive(cwd, *cfg_opts, "ls-remote", target, candidate)
        if said is not None and said.returncode == 0:
            for line in said.stdout.splitlines():
                parts = line.split("\t", 1)
                if len(parts) == 2 and parts[1].strip() == candidate:
                    return candidate
            return _full(dst)
        if dst.startswith("heads/"):
            short = dst.removeprefix("heads/")
            if _commit(cwd, f"refs/remotes/{remote}/{short}") or _commit(
                cwd, f"refs/heads/{short}"
            ):
                return candidate
    return _full(dst)


def needs_remote(args: list[str], cwd: Path, cfg_opts: tuple[str, ...] | list[str] = ()) -> bool:
    """Whether which refs ``git push <args>`` actually updates depends on the remote's refs: every branch (``--all``,
    ``--branches``, ``--mirror``, or ``remote.<r>.mirror=true``), a matching, wildcard, or abbreviated-namespace
    refspec (``:``, ``+:``, ``*``, ``heads/...``), multiple refspecs (where one named branch may already match the
    remote while another advances), or no refspec where the remote's ``push`` refspec has ``:``/``*``/multiple entries
    or ``push.default`` is ``matching``. A single named branch push doesn't, and is read from the arguments with no
    network."""
    parsed = _push_words(args)
    if parsed.every:
        return True
    specs = parsed.refspecs
    if not specs:
        remote = push_remote(args, cwd, cfg_opts=cfg_opts)
        if _is_mirror(cwd, remote, cfg_opts=cfg_opts):
            return True
        specs = _config(cwd, f"remote.{remote}.push", cfg_opts=cfg_opts)
        if not specs:
            return (_config_get(cwd, "push.default", cfg_opts=cfg_opts) or "simple") == "matching"
    if len(specs) > 1:
        return True
    return any(spec.lstrip("+") == ":" or "*" in spec or _has_abbrev_dest(spec) for spec in specs)


def dry_run_rows(
    args: list[str], cwd: Path, cfg_opts: tuple[str, ...] | list[str] = ()
) -> list[tuple[str, str, str]] | None:
    """The rows ``git push <args>`` would send, as git itself works them out: a ``git push --dry-run --porcelain
    --no-verify`` (``probe_args``, which never passes on an option it doesn't know) against the live remote, keeping
    only the refs it would update (a fast-forward, a forced update, a new ref) and leaving out what is up to date,
    rejected or deleted; a caller judges the branches among them. None when the arguments hold an unknown option or
    git gives no answer (the remote unreachable, a timeout), so the caller resolves the push from the arguments."""
    probe = probe_args(args)
    if probe is None:
        return None
    out = _git_noninteractive(cwd, *cfg_opts, "push", *probe)
    if out is None:
        return None
    lines = out.stdout.splitlines()
    if not any(line.startswith("To ") for line in lines) or "Done" not in lines:
        return None
    rows = []
    for line in lines:
        flag, tab, rest = line[:1], line[1:2], line[2:]
        if tab != "\t" or flag not in UPDATES:
            continue
        src, _, dst = rest.split("\t", 1)[0].partition(":")
        rows.append(
            (src, _commit(cwd, src), dst)
        )  # a tag's row too: the guards judge branches alone
    return rows


def resolve_push_targets(
    args: list[str],
    cwd: Path,
    checkout: tuple[str | None, str] | None = None,
    cfg_opts: tuple[str, ...] | list[str] = (),
) -> list[tuple[str, str, str]] | None:
    """``(local ref, local oid, remote ref)`` for each branch ``git push <args>`` run in ``cwd`` updates, as git's own
    ``pre-push`` rows name them: each refspec (``<src>:<dst>``, a bare ``<name>``, ``HEAD``, ``:`` for the matching
    branches, a ``*`` pattern over matching source refs), ``--all``/``--branches``/``--mirror`` as every local branch,
    and with no refspec the remote's ``push`` refspecs, else ``push.default`` (``matching``; ``upstream`` to the
    branch's configured merge ref). ``checkout`` is ``(branch, rev)`` of what ``HEAD`` is, for a command that switches
    or creates/resets a branch first; by default the branch checked out in ``cwd``. A deletion (``:<dst>``), a
    destination among the tags and ``--delete`` update no branch, whatever the source (a tag may update a branch); a
    source naming no commit keeps its branch with the oid "" (git's push fails there; a Claude hook judging the command
    first still names the branch), and an unnameable destination (``x:HEAD``, a detached ``HEAD``) has the remote ref
    "". Every row is kept, since a remote-tracking branch is a cache that can't prove the remote unchanged. None when
    ``push.default`` (``simple``, ``current``) sends the checked-out branch to its own name, which a caller names
    itself."""
    parsed = _push_words(args)
    if parsed.delete:
        return []
    head, head_rev = checkout if checkout is not None else (current_branch(cwd), "HEAD")
    sim_branch = f"refs/heads/{head}" if checkout is not None and head else None
    sim_oid = _commit(cwd, head_rev) if sim_branch is not None else ""
    remote = push_remote(args, cwd, head, cfg_opts=cfg_opts)
    refspecs, every = parsed.refspecs, parsed.every
    if not refspecs and not every and _is_mirror(cwd, remote, cfg_opts=cfg_opts):
        every = True
    if every:
        branches = dict(_local_branches(cwd))
        if sim_branch is not None:
            branches[sim_branch] = sim_oid
        rows: list[tuple[str, str, str]] = [(ref, oid, ref) for ref, oid in branches.items()]
    else:
        rows = []
    if not refspecs and not every and parsed.tags:
        return []  # --tags alone pushes tags, no branch
    remote_push: list[str] | None = None
    if not refspecs and not every:
        remote_push = _config(cwd, f"remote.{remote}.push", cfg_opts=cfg_opts)
        refspecs = remote_push
        if not refspecs:
            mode = _config_get(cwd, "push.default", cfg_opts=cfg_opts) or "simple"
            if mode == "nothing":
                return []
            if mode == "matching":
                refspecs = [":"]
            elif mode in ("upstream", "tracking"):
                merge = (
                    _config_get(cwd, f"branch.{head}.merge", cfg_opts=cfg_opts) or ""
                    if head
                    else ""
                )
                if not merge and head and head_rev.startswith("refs/remotes/"):
                    merge = f"refs/heads/{head}"
                local = f"refs/heads/{head}" if head else "HEAD"
                return [
                    (
                        local,
                        _commit(cwd, head_rev),
                        merge if merge.startswith("refs/heads/") else "",
                    )
                ]
            else:
                return None
    for spec in refspecs:
        bare = spec.lstrip("+")
        if bare == ":":
            rows += _matching(cwd, remote)
            continue
        src, colon, dst = bare.partition(":")
        if not src:
            continue  # a deletion
        src = norm_head(src)
        if colon:
            dst = norm_head(dst)
        if not colon:
            is_sim = sim_branch is not None and src in (head, sim_branch)
            short_tag = (
                not is_sim
                and not src.startswith("refs/")
                and src != "HEAD"
                and not _commit(cwd, f"refs/heads/{src}")
                and bool(_commit(cwd, f"refs/tags/{src}"))
            )
            if "*" not in src:
                if src == "HEAD":
                    local_ref = f"refs/heads/{head}" if head else "HEAD"
                    oid = _commit(cwd, head_rev)
                elif is_sim and sim_branch is not None:
                    local_ref, oid = sim_branch, sim_oid
                elif short_tag:
                    local_ref, oid = f"refs/tags/{src}", _commit(cwd, f"refs/tags/{src}")
                else:
                    local_ref, oid = _full(src), _commit(cwd, src)
                if parsed.refspecs and src != "HEAD" and local_ref.startswith("refs/"):
                    if remote_push is None:
                        remote_push = _config(cwd, f"remote.{remote}.push", cfg_opts=cfg_opts)
                    if mapped := _map_remote_push(local_ref, remote_push):
                        for target_ref in mapped:
                            if target_ref.startswith("refs/heads/"):
                                rows.append((local_ref, oid, target_ref))
                        continue
                if short_tag:
                    continue  # unmapped `git push origin v1` pushes the tag v1
            elif short_tag:
                continue
            dst = src
        if dst.startswith("refs/tags/"):
            continue
        if "*" in src:
            before, _, after = _full(src).partition("*")
            dst_before, _, dst_after = _full(dst).partition("*")
            if not dst_before.startswith("refs/heads/") and dst_before not in ("refs/", "refs"):
                continue
            scope = before.rsplit("/", 1)[0] if "/" in before else "refs/heads"
            candidates = dict(_refs(cwd, scope or "refs"))
            if sim_branch is not None and sim_branch.startswith(scope or "refs"):
                candidates[sim_branch] = sim_oid
            for ref, oid in candidates.items():
                if (
                    ref.startswith(before)
                    and ref.endswith(after)
                    and len(ref) >= len(before) + len(after)
                ):
                    middle = ref[len(before) : len(ref) - len(after)]
                    target_ref = f"{dst_before}{middle}{dst_after}"
                    if target_ref.startswith("refs/heads/"):
                        rows.append((ref, oid, target_ref))
            continue
        if src == "HEAD":
            local, oid = (f"refs/heads/{head}" if head else "HEAD"), _commit(cwd, head_rev)
        elif src.startswith(("HEAD^", "HEAD~")):
            local, oid = src, _commit(cwd, head_rev + src[4:])
        elif sim_branch is not None and src in (head, sim_branch):
            local, oid = sim_branch, sim_oid
        else:
            local, oid = _full(src), _commit(cwd, src)
        if dst == "HEAD":
            remote_ref = "" if colon or not head else f"refs/heads/{head}"
        else:
            remote_ref = _resolve_remote_dest(cwd, remote, dst, cfg_opts=cfg_opts)
        if remote_ref.startswith("refs/tags/"):
            continue
        rows.append((local, oid, remote_ref))
    return rows


def _spec_uses_head(spec: str) -> bool:
    """Whether ``spec`` references ``HEAD`` or ``@`` in either its source or destination."""
    bare = spec.lstrip("+")
    if bare == ":":
        return False
    src, _colon, dst = bare.partition(":")
    for part in (norm_head(src), norm_head(dst)):
        if part == "HEAD" or part.startswith(("HEAD^", "HEAD~")):
            return True
    return False


def _push_independent_of_head(
    args: list[str],
    cwd: Path,
    checkout: tuple[str | None, str],
    cfg_opts: tuple[str, ...] | list[str] = (),
) -> bool:
    """Whether ``git push <args>`` selects the same remote and refs regardless of which existing branch/commit is
    checked out, so ``dry_run_rows`` stays valid after a plain ``switch``/``checkout`` that mutates no branch tips."""
    remote_sim = push_remote(args, cwd, head=checkout[0], cfg_opts=cfg_opts)
    remote_cur = push_remote(args, cwd, head=None, cfg_opts=cfg_opts)
    if remote_sim != remote_cur:
        return False
    parsed = _push_words(args)
    if parsed.every:
        return True
    if parsed.refspecs:
        return not any(_spec_uses_head(spec) for spec in parsed.refspecs)
    if _is_mirror(cwd, remote_sim, cfg_opts=cfg_opts):
        return True
    remote_specs = _config(cwd, f"remote.{remote_sim}.push", cfg_opts=cfg_opts)
    if remote_specs:
        return not any(_spec_uses_head(spec) for spec in remote_specs)
    return (_config_get(cwd, "push.default", cfg_opts=cfg_opts) or "simple") == "matching"


def checkout_mutates_refs(target: tuple[str, str | None], resolved: tuple[str | None, str]) -> bool:
    """Whether a ``checkout``/``switch`` ``target`` creates or resets a local branch (``-b/-B/-c/-C`` or remote-only
    DWIM creation), as opposed to switching to an already-existing local branch or commit."""
    return target[1] is not None or (
        resolved[0] is not None and resolved[1].startswith("refs/remotes/")
    )


def push_rows(
    args: list[str],
    cwd: Path,
    checkout: tuple[str | None, str] | None = None,
    fresh: bool = True,
    cfg_opts: tuple[str, ...] | list[str] = (),
) -> list[tuple[str, str, str]]:
    """The ``(local ref, oid, remote ref)`` rows a ``git push <args>`` in ``cwd`` sends: git's own answer
    (``dry_run_rows``) when it depends on the remote's refs (``needs_remote``), no earlier step mutated branch tips
    (``fresh``), and either nothing moved ``HEAD`` or the push is independent of ``HEAD``; else, or when git can't
    answer, the rows read from the arguments (``resolve_push_targets``), and where ``push.default`` sends the
    checked-out branch to its own name, that row (an unnameable "" when detached)."""
    probe = (
        fresh
        and needs_remote(args, cwd, cfg_opts=cfg_opts)
        and (checkout is None or _push_independent_of_head(args, cwd, checkout, cfg_opts=cfg_opts))
    )
    if probe and (rows := dry_run_rows(args, cwd, cfg_opts=cfg_opts)) is not None:
        return rows
    rows = resolve_push_targets(args, cwd, checkout, cfg_opts=cfg_opts)
    if rows is not None:
        return rows
    head, head_rev = checkout if checkout is not None else (current_branch(cwd), "HEAD")
    oid = _commit(cwd, head_rev)
    return (
        [(f"refs/heads/{head}" if head else "HEAD", oid, f"refs/heads/{head}" if head else "")]
        if oid
        else []
    )


def checkout_target(subcmd: str, args: list[str]) -> tuple[str, str | None] | None:
    """Where ``git checkout`` / ``git switch`` moves HEAD: ``(branch or commit, None)``, or for a branch it creates
    (``-b``/``-B``, ``-c``/``-C``) ``(new branch, its start point)``, the start point ``HEAD`` when none is named; None
    when it moves nowhere it can name."""
    created = {"-b", "-B"} if subcmd == "checkout" else {"-c", "-C", "--create", "--force-create"}
    new = next((args[i + 1] for i, a in enumerate(args[:-1]) if a in created), None)
    valued = created | {"--orphan", "--conflict"}
    pos = positional(args, valued, stop_at_dashdash=True)
    if new is not None:
        return new, pos[0] if pos else "HEAD"
    if not pos:
        return ("HEAD", None) if any(a in ("-d", "--detach") for a in args) else None
    if pos[0] == "-":
        return None
    return pos[0], None


def positional(args: list[str], valued: set[str], *, stop_at_dashdash: bool = False) -> list[str]:
    """Positional arguments in ``args``, skipping flags and the values of options in ``valued``."""
    out: list[str] = []
    i = 0
    while i < len(args):
        arg = args[i]
        if arg == "--":
            if not stop_at_dashdash:
                out.extend(args[i + 1 :])
            break
        if arg in valued:
            i += 2
            continue
        if arg.startswith("-"):
            i += 1
            continue
        out.append(arg)
        i += 1
    return out


def _dwim_remote_ref(cwd: Path, target: str) -> str | None:
    """The remote-tracking ref git's ``switch``/``checkout`` DWIM creates local branch ``target`` from (matching
    slashes in branch names too): the unique ``refs/remotes/<remote>/<target>``, or ``checkout.defaultRemote``'s when
    more than one remote carries it. None when ``target`` already resolves locally (e.g. a tag, SHA, or
    ``origin/...``) or no unique match exists."""
    if not target or target == "HEAD" or _commit(cwd, target):
        return None
    remotes = [r for r in git(cwd, "remote").stdout.splitlines() if r] or ["origin"]
    matches = [
        (r, f"refs/remotes/{r}/{target}")
        for r in remotes
        if _commit(cwd, f"refs/remotes/{r}/{target}")
    ]
    if len(matches) == 1:
        return matches[0][1]
    if len(matches) > 1:
        default = _config_get(cwd, "checkout.defaultRemote") or ""
        return next((ref for r, ref in matches if r == default), None)
    return None


def advance_checkout(
    cwd: Path, prev: tuple[str | None, str] | None, move: tuple[str, str | None]
) -> tuple[str | None, str]:
    """Update a command's simulated ``(branch, rev)`` checkout after another ``checkout``/``switch`` ``move``:
    a checkout or new branch whose implicit or explicit start point names ``HEAD`` (or the previous simulated branch
    name) starts at ``prev``'s simulated commit rather than on-disk ``HEAD``."""
    target, start = move
    target = norm_head(target)
    if start is not None:
        start = norm_head(start)
    if prev is not None:
        prev_names = {"HEAD"}
        if prev[0]:
            prev_names.update((prev[0], f"refs/heads/{prev[0]}"))
        if start is not None:
            if start in prev_names:
                start = prev[1]
            elif start.startswith("HEAD") and len(start) > 4 and start[4] in "^~":
                start = prev[1] + start[4:]
        else:
            if target in prev_names:
                return prev
            if target.startswith("HEAD") and len(target) > 4 and target[4] in "^~":
                return None, prev[1] + target[4:]
    return simulated_checkout(cwd, (target, start))


def simulated_checkout(cwd: Path, move: tuple[str, str | None] | None) -> tuple[str | None, str]:
    """``(branch, rev)`` of ``HEAD`` once a command's ``checkout``/``switch`` made ``move`` (``checkout_target``): a branch
    it creates at its start point, a local branch by name, one git creates from a remote-tracking branch of that name
    (DWIM, including names with ``/``), a commit with no branch; with no move, the branch checked out in ``cwd``."""
    if move is None:
        return current_branch(cwd), "HEAD"
    target, start = move
    if start is not None:
        return target, start
    if _commit(cwd, f"refs/heads/{target}"):
        return target, f"refs/heads/{target}"
    if (remote_ref := _dwim_remote_ref(cwd, target)) is not None:
        return target, remote_ref
    return None, target


def pushed_refs(text: str, cwd: Path | None = None) -> list[tuple[str, str, str]]:
    """``(local ref, local oid, remote ref)`` for each row git's ``pre-push`` hook feeds on stdin
    (``<local ref> <local oid> <remote ref> <remote oid>``), skipping deletions (an all-zero local oid) and
    anything malformed. Run through the ``pre-commit`` framework, which eats that stdin and exports
    ``PRE_COMMIT_LOCAL_BRANCH``, ``PRE_COMMIT_REMOTE_BRANCH`` and (not on a new-branch push)
    ``PRE_COMMIT_TO_REF`` instead, the one pushed ref comes from those (#3880)."""
    rows = []
    for line in text.splitlines():
        parts = line.split()
        if len(parts) == 4 and set(parts[1]) != {"0"}:
            rows.append((parts[0], parts[1], parts[2]))
    if rows or not os.environ.get("PRE_COMMIT"):
        return rows
    local_ref = os.environ.get("PRE_COMMIT_LOCAL_BRANCH", "").strip()
    remote_ref = os.environ.get("PRE_COMMIT_REMOTE_BRANCH", "").strip()
    oid = os.environ.get("PRE_COMMIT_TO_REF", "").strip()
    if not local_ref:
        return []
    if not oid and cwd is not None:
        oid = git(cwd, "rev-parse", "--verify", "-q", f"{local_ref}^{{commit}}").stdout.strip()
    if not oid or set(oid) == {"0"}:
        return []
    exported = (local_ref, oid, remote_ref or local_ref)
    return (recovered_rows(cwd, exported) if cwd is not None else None) or [exported]


def recovered_rows(cwd: Path, exported: tuple[str, str, str]) -> list[tuple[str, str, str]] | None:
    """Every ref the push sends, under pre-commit, which hands a hook only the first (``exported``): the rows of the
    ancestor ``git push``'s arguments (``ancestor_push_call``, preserving safe ``-c`` / env push-selection config):
    git's own dry run of them (``dry_run_rows``), else the rows read from them (``resolve_push_targets``). None, so
    the caller keeps ``exported`` alone, when no ancestor is a ``git push``, neither dry-run nor local resolution
    produces rows (for example, a single-branch default that pre-commit already exported), or the resolved rows do
    not include ``exported``'s destination (that push is not the one this hook runs for)."""
    call = ancestor_push_call()
    if call is None:
        return None
    argv_cfg, args = call
    cfg_opts = [*INHERITED_COUNT_CONFIG, *(argv_cfg or INHERITED_PARAM_CONFIG)]
    rows = (
        dry_run_rows(args, cwd, cfg_opts=cfg_opts)
        if needs_remote(args, cwd, cfg_opts=cfg_opts)
        else None
    )
    rows = rows if rows is not None else resolve_push_targets(args, cwd, cfg_opts=cfg_opts)
    if not rows or exported[2] not in {remote_ref for _local, _oid, remote_ref in rows}:
        return None
    return rows


def hook_remote(argv: list[str]) -> str:
    """The remote a ``pre-push`` hook's push goes to: pre-commit's ``PRE_COMMIT_REMOTE_NAME``, else the first argument
    git hands its hook (``<remote name> <url>``) after the guard's own flags, else ``origin``."""
    named = os.environ.get("PRE_COMMIT_REMOTE_NAME", "").strip()
    words = [a for a in argv if not a.startswith("--")]
    return named or (words[0] if words else "origin")


def hook_url(argv: list[str]) -> str | None:
    """The URL a ``pre-push`` hook's push goes to: pre-commit's ``PRE_COMMIT_REMOTE_URL``, else the second argument git
    hands its hook (``<remote name> <url>``) after the guard's own flags; None when neither says."""
    named = os.environ.get("PRE_COMMIT_REMOTE_URL", "").strip()
    words = [a for a in argv if not a.startswith("--")]
    return named or (words[1] if len(words) > 1 else None)


# the git commands that move a branch tip: after one earlier in a command, the refs a later push sends are no longer
# what they are now, so it is read from its arguments, never from a probe of the current refs
TIP_CHANGERS = {"commit", "merge", "pull", "rebase", "cherry-pick", "revert", "reset", "am"}


def remember_bases() -> None:
    """Read each remote's default branch once for the rest of this guard run (``BASES``)."""
    global BASES
    BASES = {}


def _capture_inherited_push_config() -> None:
    """Snapshot safe push-selection entries (``SAFE_PUSH_CONFIG``) from ``GIT_CONFIG_COUNT`` and
    ``GIT_CONFIG_PARAMETERS`` before ``clear_git_env()`` pops them, so pre-commit recovery keeps command-level
    ``-c push.default=...`` / ``-c remote.<r>.push=...`` settings."""
    INHERITED_COUNT_CONFIG.clear()
    INHERITED_PARAM_CONFIG.clear()
    try:
        count = int(os.environ.get("GIT_CONFIG_COUNT", "0"))
    except ValueError:
        count = 0
    for idx in range(max(0, count)):
        k = os.environ.get(f"GIT_CONFIG_KEY_{idx}", "")
        v = os.environ.get(f"GIT_CONFIG_VALUE_{idx}", "")
        entry = f"{k}={v}"
        if k and SAFE_PUSH_CONFIG.match(entry):
            INHERITED_COUNT_CONFIG.extend(["-c", entry])
    raw = os.environ.get("GIT_CONFIG_PARAMETERS", "").strip()
    if raw:
        try:
            parts = shlex.split(raw)
        except ValueError:
            parts = []
        for entry in parts:
            if SAFE_PUSH_CONFIG.match(entry):
                INHERITED_PARAM_CONFIG.extend(["-c", entry])


def clear_git_env() -> None:
    """Drop the repository-local variables git exports to a hook (``GIT_DIR``, ``GIT_INDEX_FILE``, ...), so
    a linked worktree's hook run neither corrupts nor misreads the main checkout; snapshots safe push-selection
    config first so pre-commit row recovery honours command-level ``-c`` push settings."""
    _capture_inherited_push_config()
    if not any(k.startswith("GIT_") for k in os.environ):
        return
    try:
        out = subprocess.run(
            ["git", "rev-parse", "--local-env-vars"],
            capture_output=True,
            text=True,
            timeout=8,
            check=False,
        )
        names = out.stdout.split() if out.returncode == 0 else []
    except (OSError, subprocess.TimeoutExpired):
        names = []
    for name in names or ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_PREFIX"):
        os.environ.pop(name, None)
