"""Shared helpers for bus, gate, panel, proxy and role-prompt.

These run INSIDE the container. The project config and the role/skill library
are mounted read-only, so an agent can't weaken its own gates.
"""

from __future__ import annotations

import fnmatch
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import NoReturn

SBX_ROOT = Path(os.environ.get("SBX_ROOT") or "/opt/sbx")  # roles/, skills/, bin/ (from claude-sandbox)
SBX_PROJECT = Path(
    os.environ.get("SBX_PROJECT") or "/etc/sbx/project"
)  # config + per-role notes (from $SBX_HOME/<name>/project)


# ---- basics -----------------------------------------------------------------


def die(message: str) -> NoReturn:
    """Print '<program>: <message>' to stderr and exit 1."""
    print(f"{os.path.basename(sys.argv[0])}: {message}", file=sys.stderr)
    sys.exit(1)


def now() -> str:
    """UTC timestamp for logs and messages, e.g. 2026-10-30T09:27:51Z."""
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def stamp() -> str:
    """Compact UTC timestamp for file names, e.g. 20261030T092751Z."""
    return time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())


def split_lines(text: str) -> list[str]:
    """Split text into lines the way line-oriented shell tools see them."""
    if not text:
        return []
    lines = text.split("\n")
    if text.endswith("\n"):
        lines.pop()
    return lines


def read_text(path: Path, default: str = "") -> str:
    """A file's content with trailing newlines removed (like "$(cat file)"), or default."""
    try:
        return path.read_text().rstrip("\n")
    except OSError:
        return default


def sh(*cmd: str, stdin: str | None = None, quiet: bool = False, check: bool = True) -> str:
    """Run a command and return its stdout without trailing newlines.

    stderr goes to the terminal (or nowhere with quiet=True). With check=True a
    failing command ends this program with the command's exit code, as 'set -e'
    did in the shell versions.
    """
    proc = subprocess.run(
        cmd,
        input=stdin,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL if quiet else None,
    )
    if check and proc.returncode != 0:
        sys.exit(proc.returncode)
    return proc.stdout.rstrip("\n")


def succeeds(*cmd: str) -> bool:
    """Run a command silently; True if it exited 0."""
    return subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0


def git(*args: str, quiet: bool = False, check: bool = True) -> str:
    return sh("git", *args, quiet=quiet, check=check)


# ---- project config ---------------------------------------------------------
# "key = value" lines; '#' starts a full-line comment; a key may repeat (e.g.
# several 'check' lines). conf_all returns every value, conf_get the first.
#
# Profiles: <project>/config is the sandbox's base config; a task may also have
# a profile (recorded in its bus state by 'sbx tdd/agent --profile'), whose file
# <project>/profiles/<profile>.config is layered on top: a key the profile sets
# replaces the base's values for that key, except the ADDITIVE_KEYS, whose values
# add to the base's. Tasks without a profile see the base config alone. The host
# (sbx) merges the same way, with these same functions.

ADDITIVE_KEYS = ("env", "protected", "scratch")
PROFILE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
CONFIG_LINE = re.compile(r"^\s*([A-Za-z0-9_.-]+)\s*=\s*(.*)$")


def parse_config(text: str) -> list[tuple[str, str]]:
    """(key, value) pairs in file order; comments and other lines skipped."""
    pairs = []
    for line in split_lines(text):
        m = CONFIG_LINE.match(line)
        if m:
            pairs.append((m.group(1), m.group(2).rstrip()))
    return pairs


def merge_config(base: list[tuple[str, str]], profile: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """The profile's keys replace the base's, except ADDITIVE_KEYS, which add (profile last, so it wins)."""
    replaced = {key for key, _ in profile if key not in ADDITIVE_KEYS}
    return [(k, v) for k, v in base if k not in replaced] + profile


def profile_file(project: Path, profile: str) -> Path:
    return project / "profiles" / f"{profile}.config"


def task_profile() -> str:
    """The current task's profile (<bus>/state/profile), or '' (none, or not in a task's worktree)."""
    bus = find_bus_dir()
    return read_text(bus / "state" / "profile") if bus else ""


def config_pairs() -> list[tuple[str, str]]:
    """The effective config: the base, with the task's profile (if any) layered on."""
    base = parse_config(read_text(SBX_PROJECT / "config"))
    profile = task_profile()
    if not profile:
        return base
    path = profile_file(SBX_PROJECT, profile)
    if not path.is_file():
        die(f"task profile '{profile}' but no {path}")
    return merge_config(base, parse_config(path.read_text()))


def config_label() -> str:
    """Where the config comes from, for messages."""
    profile = task_profile()
    base = f"{SBX_PROJECT}/config"
    return f"{base} + {profile_file(SBX_PROJECT, profile)}" if profile else base


def conf_all(key: str) -> list[str]:
    return [value for k, value in config_pairs() if k == key]


def conf_get(key: str, default: str = "") -> str:
    values = conf_all(key)
    return (values[0] if values else "") or default


ENV_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def conf_env() -> dict[str, str]:
    """The config's 'env = NAME=value' lines (repeatable), for the gate's commands."""
    env = {}
    for item in conf_all("env"):
        key, sep, value = item.partition("=")
        if not sep or not ENV_NAME.match(key.strip()):
            die(f"config 'env = {item}': expected NAME=value")
        env[key.strip()] = value
    return env


# ---- project root -----------------------------------------------------------
# Config 'root': the directory, relative to the repo, where the project's own
# tools run (e.g. 'contracts' for a Foundry project in contracts/). The gate runs
# build/test/check/test_only there and hands them paths relative to it; atlas
# extracts and traces there. Path patterns in the config stay repo-relative.


def project_root() -> str:
    """The config's 'root' ('' = the repo root), without leading/trailing slashes."""
    return conf_get("root", "").strip().strip("/")


def project_cwd() -> Path:
    """The worktree's project root directory; dies if it doesn't exist."""
    top = Path(git("rev-parse", "--show-toplevel"))
    root = project_root()
    path = top / root if root else top
    if not path.is_dir():
        die(f"config 'root = {root}' but {path} doesn't exist")
    return path


def from_root(path: str) -> str:
    """A repo-relative path as the project's tools see it (relative to 'root')."""
    root = project_root()
    return os.path.relpath(path, root) if root else path


def to_repo(path: str) -> str:
    """A root-relative path back to repo-relative."""
    root = project_root()
    return os.path.normpath(os.path.join(root, path)) if root else path


# ---- runs that ran nothing ----------------------------------------------------
# A test runner that matches no test usually exits 0 ('forge test --match-path
# <wrong path>' prints "No tests found" and succeeds), which would let a gate pass
# on nothing. Config 'no_tests' (repeatable) lists the output that means "ran no
# tests"; the defaults cover forge, pytest, vitest and jest.

NO_TESTS_DEFAULT = [
    "No tests found",
    "No tests to run",
    "no tests ran",
    "No test files found",
    "No tests found, exiting",
]


def ran_no_tests(output: str) -> str:
    """The 'no tests' marker found in <output>, or ''."""
    for marker in conf_all("no_tests") or NO_TESTS_DEFAULT:
        if marker and marker in output:
            return marker
    return ""


# ---- task and bus location --------------------------------------------------


def task_name() -> str:
    """The task is the worktree's name (.worktrees/<task>); sbx agent also exports SBX_TASK."""
    if os.environ.get("SBX_TASK"):
        return os.environ["SBX_TASK"]
    top = subprocess.run(
        ["git", "rev-parse", "--show-toplevel"], text=True, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL
    )
    if top.returncode != 0:
        die("not in a git worktree")
    top_dir = top.stdout.rstrip("\n")
    return os.path.basename(top_dir) if "/.worktrees/" in top_dir else "main"


_bus_dirs: dict[tuple[str, str], Path | None] = {}


def find_bus_dir() -> Path | None:
    """<clone>/.git/sbx/<task>, or None outside a git worktree.

    Bus state lives in the shared git dir: every worktree of the clone sees it,
    git ignores it, and it survives container restarts (it's on the clone).
    """
    key = (os.getcwd(), os.environ.get("SBX_TASK", ""))
    if key not in _bus_dirs:
        common = subprocess.run(
            ["git", "rev-parse", "--path-format=absolute", "--git-common-dir"],
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        _bus_dirs[key] = Path(common.stdout.rstrip("\n")) / "sbx" / task_name() if common.returncode == 0 else None
    return _bus_dirs[key]


def bus_dir() -> Path:
    bus = find_bus_dir()
    if bus is None:
        die("not in a git worktree")
    return bus


# ---- task state (one small file per key under <bus>/state/) -----------------


def state_get(name: str, default: str = "") -> str:
    """A state value; <default> only when it was never set (a set-but-empty value stays empty)."""
    try:
        return (bus_dir() / "state" / name).read_text().rstrip("\n")
    except OSError:
        return default


def state_set(name: str, value: str) -> None:
    state = bus_dir() / "state"
    state.mkdir(parents=True, exist_ok=True)
    tmp = state / f"{name}.tmp"
    tmp.write_text(value + "\n")
    os.replace(tmp, state / name)


def log_event(message: str) -> None:
    """Append a timestamped line to the task's event log (<bus>/log)."""
    bus = bus_dir()
    bus.mkdir(parents=True, exist_ok=True)
    with open(bus / "log", "a") as log:
        log.write(f"{now()} {message}\n")


# ---- path classes, from the config ------------------------------------------
# Patterns ending in '/' are prefixes; the rest are globs ('*' matches across '/').


def matches_any(path: str, key: str) -> bool:
    for value in conf_all(key):
        for pattern in value.split():
            if pattern.endswith("/"):
                if path.startswith(pattern):
                    return True
            elif fnmatch.fnmatchcase(path, pattern):
                return True
    return False


def is_test_path(path: str) -> bool:
    """A path the tester owns (config 'test_paths'): tests, fixtures, test helpers."""
    return matches_any(path, "test_paths")


def is_runnable_test(path: str) -> bool:
    """A test path that 'test_only' can run (config 'test_files').

    Test paths also hold fixtures and helpers, possibly in another stack (a
    Solidity fixture under a Python project's tests). Only the files matching
    'test_files' are handed to 'test_only'; with no 'test_files' set, every test
    path is.
    """
    if not is_test_path(path):
        return False
    if not any(v.strip() for v in conf_all("test_files")):
        return True
    return matches_any(path, "test_files")


def is_protected(path: str) -> bool:
    return matches_any(path, "protected")


def is_scratch(path: str) -> bool:
    return matches_any(path, "scratch")


def changed_paths(base: str = "") -> list[str]:
    """Paths the gate judges: committed since <base> (if given) plus anything
    dirty or untracked, minus scratch paths (agent notes, reports)."""
    paths = set()
    if base:
        paths.update(split_lines(git("diff", "--name-only", "--no-renames", base, "HEAD", check=False)))
    status = git("status", "--porcelain", "--untracked-files=all", check=False)
    paths.update(line[3:] for line in split_lines(status))
    return [p for p in sorted(paths) if p and not is_scratch(p)]
