"""``corral quota init``: write a quota setup for the agents installed on this machine (spec 9.1)."""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
import unicodedata
from dataclasses import dataclass
from pathlib import Path

import yaml

from corral.quota.collectors.base import CollectorError
from corral.quota.collectors.transport import (
    SECURITY_BIN, binary_ready, environment, local_output, local_status,
)
from corral.quota.config import parse_quota_config, user_config_path
from corral.quota.run import RunError, current_worktree, resolve_executable, trusted_path_entries
from corral.quota.schema import QuotaError, safe_alias

GUIDE = "https://github.com/dnlrshv/corral/blob/main/docs/quota.md"
KEYCHAIN_SERVICE = "Claude Code-credentials"
_CHECK_TIMEOUT_S = 10.0
# Each of these, if inherited, makes Claude Code use another login or provider than the one
# measured.
# `run` already removes ANTHROPIC_API_KEY and CLAUDE_CODE_OAUTH_TOKEN.
_CLAUDE_STRIP = ("ANTHROPIC_AUTH_TOKEN, CLAUDE_SECURESTORAGE_CONFIG_DIR, CLAUDE_CODE_USE_BEDROCK, "
                 "CLAUDE_CODE_USE_VERTEX, CLAUDE_CODE_USE_FOUNDRY")
_PLAIN_PATH = re.compile(r"~?/[A-Za-z0-9_./-]+")
_HEADER = f"""\
# Written by `corral quota init`. All settings: {GUIDE}
schema_version: 1
default_context: personal
# For a work account, set its home_contexts to [work], map your work repositories:
# contexts: {{repositories: {{example-org/app: work}}}}
# and, to keep every other repository off it, add this to its pool:
#   repositories: {{allow: ["example-org/*"]}}
"""


@dataclass(frozen=True)
class Login:
    pool: str
    collector: str  # YAML flow mappings
    launch: str
    note: str = ""


def _pool_name(directory: Path, agent: str, taken: set[str]) -> str:
    """The directory name, or a numbered agent name when that is no usable alias."""
    name = directory.name.lstrip(".")
    try:
        safe_alias(f"{name}:weekly")
    except QuotaError:
        name = agent
    if not name.startswith(agent):
        name = agent
    base, number = name, 2
    while name in taken:
        name, number = f"{base}-{number}", number + 1
    taken.add(name)
    return name


def _path(path: Path) -> str:
    """A path as a YAML scalar, with ``~`` for the home directory."""
    home = Path.home()
    text = f"~/{path.relative_to(home)}" if path != home and path.is_relative_to(home) else str(path)
    return text if _PLAIN_PATH.fullmatch(text) else json.dumps(text, ensure_ascii=False)


def _keychain_has(service: str) -> bool:
    # Without -w or -g, `security` reports the entry but never reads its secret.
    return local_status([SECURITY_BIN, "find-generic-password", "-s", service],
                        environment(), _CHECK_TIMEOUT_S) == 0


def _claude(_binary: str, _trusted: list[str]) -> list[Login]:
    home, mac = Path.home(), sys.platform == "darwin"
    default = home / ".claude"
    # Claude Code keeps .claude.json inside a custom directory; a backup or a tool's folder has none.
    custom = [path for path in home.glob(".claude*") if path != default and (path / ".claude.json").is_file()]
    found, seen, taken = [], set(), set()
    for path in [default, *sorted(custom, key=lambda path: (path.is_symlink(), path.name))]:
        credentials = path / ".credentials.json"
        identity = (path if mac else credentials).resolve()
        if identity in seen:
            continue
        service = KEYCHAIN_SERVICE
        if path != default:
            # Claude Code hashes the NFC form, whatever form the file system returns.
            service += "-" + hashlib.sha256(unicodedata.normalize("NFC", str(path)).encode()).hexdigest()[:8]
        # The collector refuses a credential file that links out of its directory.
        if not (_keychain_has(service) if mac else
                credentials.is_file() and identity.is_relative_to(path.resolve())):
            continue
        seen.add(identity)
        source = f'keychain_service: "{service}"' if mac else f"config_dir: {_path(path)}"
        # Setting CLAUDE_CONFIG_DIR, even to ~/.claude, selects another Keychain entry. Removing it
        # keeps the default login the default when `run` is called from a custom login's session.
        env = (f"strip_env: [CLAUDE_CONFIG_DIR, {_CLAUDE_STRIP}]" if path == default
               else f"env: {{CLAUDE_CONFIG_DIR: {_path(path)}}}, strip_env: [{_CLAUDE_STRIP}]")
        found.append(Login(_pool_name(path, "claude", taken), f"{{type: claude-oauth-usage, {source}}}",
                           f"{{argv: [claude, -p], {env}}}"))
    return found


def _codex(binary: str, trusted: list[str]) -> list[Login] | str:
    path = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").expanduser().absolute()
    if not path.is_dir():
        return []
    try:
        # Codex reports its login on stderr. The text can hold part of an API key: never print it.
        status = local_output([binary, "login", "status"],
                              environment(extra={"CODEX_HOME": str(path), "PATH": os.pathsep.join(trusted)}),
                              _CHECK_TIMEOUT_S, stderr=subprocess.STDOUT)
    except CollectorError:
        return []
    if b"chatgpt" not in status.lower():
        return "signed in without a ChatGPT plan, so it has no subscription quota to route by (sign in with `codex login`)"
    pool = _pool_name(path, "codex", set())
    # Codex can report further buckets with windows of the same length, so the windows are named.
    return [Login(pool, f"{{type: codex-app-server, config_dir: {_path(path)}, "
                        f'windows: {{codex/5h: "{pool}:5h", codex/weekly: "{pool}:weekly"}}}}',
                  f'{{argv: [codex, exec, "-"], env: {{CODEX_HOME: {_path(path)}}}}}')]


def _antigravity(_binary: str, _trusted: list[str]) -> list[Login]:
    # agy reports a second group of limits for third-party models, so the windows are named. It
    # takes the prompt only as an argument, and has no local command that reports its login.
    return [Login("antigravity",
                  '{type: antigravity-agy, home: "~", '
                  'windows: {gemini-5h: "antigravity:5h", gemini-weekly: "antigravity:weekly"}}',
                  '{argv: [agy, -p, "{prompt}"], prompt_in_argv: true}  # process lists show the prompt',
                  "; sign-in not checked")]


_AGENTS = (
    ("Claude Code", "claude", _claude, "claude auth login"),
    ("Codex", "codex", _codex, "codex login"),
    ("Antigravity", "agy", _antigravity, "agy login"),
)


def _render(logins: list[Login]) -> str:
    lines = [_HEADER + "accounts:"]
    lines += [f"  {login.pool}: {{home_contexts: [personal]}}" for login in logins]
    lines.append("pools:")
    for login in logins:
        lines += [f"  {login.pool}:", f"    account: {login.pool}", "    kind: subscription",
                  f"    constraints: [{login.pool}:5h, {login.pool}:weekly]",
                  f"    collector: {login.collector}", f"    launch: {login.launch}"]
    return "\n".join(lines) + "\n"


def _quota_file(config: Path) -> tuple[Path, bool]:
    """Where the quota file belongs, and whether an existing corral.yaml lacks ``quota_file``."""
    if not config.exists():
        return config.parent / "quota.yaml", False
    try:
        document = yaml.safe_load(config.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError, yaml.YAMLError):
        raise QuotaError(f"could not read {config}") from None
    document = {} if document is None else document
    if not isinstance(document, dict) or not isinstance(document.get("quota_file", ""), str):
        raise QuotaError(f"invalid configuration in {config}")
    name = document.get("quota_file", "quota.yaml")
    return config.resolve().parent / Path(name).expanduser(), "quota_file" not in document


def _write_new(path: Path, text: str) -> None:
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        # O_EXCL: never replace a file, also not one that appeared since the check.
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                handle.write(text)
        except OSError:
            path.unlink(missing_ok=True)  # Half a file would block the next attempt.
            raise
    except OSError:
        raise QuotaError(f"could not write {path}") from None


def init(*, dry_run: bool) -> int:
    found, report = [], []
    try:
        worktree = current_worktree(Path.cwd())[0]
    except RunError:
        worktree = Path(os.devnull)  # Not in a checkout: nothing lies inside this path.
    trusted = trusted_path_entries(os.environ.get("PATH", ""), worktree)
    for label, binary, detect, sign_in in _AGENTS:
        if not binary_ready(binary):
            report.append(f"{label}: not found (`{binary}` is not on PATH)")
            continue
        try:
            executable = resolve_executable(binary, trusted, worktree)
        except RunError:
            report.append(f"{label}: installed, but not in a location that `corral quota run` trusts")
            continue
        if isinstance(logins := detect(executable, trusted), str):
            report.append(f"{label}: {logins}")
        elif logins:
            found += logins
            report.append(f"{label}: found, pool{'s' * (len(logins) > 1)} "
                          f"{', '.join(login.pool for login in logins)}{logins[0].note}")
        else:
            report.append(f"{label}: installed, but no login found (sign in with `{sign_in}`)")
    if not found:
        print("\n".join(report), file=sys.stderr)
        print("quota: nothing to set up. init supports Claude Code, Codex and Antigravity; "
              f"for other tools see {GUIDE}", file=sys.stderr)
        return 1

    config = user_config_path()
    target, missing_line = _quota_file(config)
    text = _render(found)
    parse_quota_config(text.encode(), target.parent)
    exists = os.path.lexists(target)
    # When the proposed file goes to stdout, everything else goes to stderr.
    out = sys.stderr if exists or dry_run else sys.stdout
    print("\n".join(report), file=out)
    if missing_line:
        print(f"Add this line to {config}:\nquota_file: quota.yaml", file=out)
    if exists:
        print(f"quota: {target} already exists and was not changed. Proposed file on stdout.", file=sys.stderr)
        print(text, end="")
        return 1
    new_config = not config.exists()
    if dry_run:
        if new_config:
            print(f"Would write {config}:\nquota_file: quota.yaml", file=out)
        print(f"Would write {target} (on stdout)", file=out)
        print(text, end="")
        return 0
    if new_config:
        _write_new(config, "quota_file: quota.yaml\n")
        print(f"Wrote {config}")
    _write_new(target, text)
    print(f"Wrote {target}\n\nNext:\n  corral quota collect\n  corral quota advise\n"
          '  corral quota run --dry-run -- "Review the last commit"   # in a git checkout')
    return 0
