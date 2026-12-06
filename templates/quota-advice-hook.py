#!/usr/bin/env python3
"""Claude Code hook: inject current quota advice into the session (fail-soft).

SessionStart: always prints the advice. UserPromptSubmit: prints only when the
ranking changed or the previous advice expired, so prompts are not flooded.
Hook stdout is added to the model's context. Any error prints nothing and exits 0,
so a missing corral install or registry never blocks a session.

Settings (``.claude/settings.json``)::

    {"hooks": {
      "SessionStart": [{"hooks": [{"type": "command",
                                   "command": "python3 /path/to/quota-advice-hook.py"}]}],
      "UserPromptSubmit": [{"hooks": [{"type": "command",
                                       "command": "python3 /path/to/quota-advice-hook.py"}]}]
    }}

Optional environment: ``CORRAL_QUOTA_HOOK_ARGS`` (extra ``corral quota advise``
arguments, e.g. ``--config /path/corral.yaml --role implementation``).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

DEADLINE_S = 20
_REPO = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")


def _state_dir() -> Path:
    root = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    return Path(root) / "corral"


def _repo(cwd: str | None) -> str | None:
    """owner/name from the origin URL's path only (never its host or credentials)."""
    if not cwd:
        return None
    try:
        url = subprocess.run(["git", "-C", cwd, "remote", "get-url", "origin"],
                             capture_output=True, text=True, timeout=3, check=True).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return None
    if "://" in url:
        path = urlsplit(url).path
    elif ":" in url and not url.startswith(("/", ".")):   # scp-like: [user@]host:owner/name.git
        path = url.split(":", 1)[1]
    else:                                                  # a local path: /srv/git/owner/name.git
        path = url
    parts = path.strip("/").removesuffix(".git").split("/")
    if len(parts) < 2 or any(part in ("", ".", "..") for part in parts[-2:]):
        return None
    repo = "/".join(parts[-2:])
    return repo if _REPO.fullmatch(repo) else None


def _bundle(extra: list[str], repo: str | None) -> dict:
    argv = ["corral", "quota", "advise", "--format", "bundle", *extra]
    if repo and not any(arg == "--repo" or arg.startswith("--repo=") for arg in extra):
        argv += ["--repo", repo]
    out = subprocess.run(argv, capture_output=True, text=True, timeout=DEADLINE_S, check=True).stdout
    return json.loads(out)


def _signature(advice: dict) -> list:
    return [advice.get("mode"), [(row["pool"], round(row["share"], 2)) for row in advice["ranking"]],
            sorted((row["pool"], row["until"]) for row in advice["blocked"]), advice["warnings"]]


def main() -> int:
    try:
        event = json.loads(sys.stdin.read() or "{}")
    except ValueError:
        event = {}
    name = event.get("hook_event_name", "SessionStart")
    try:
        extra = shlex.split(os.environ.get("CORRAL_QUOTA_HOOK_ARGS", ""))
        repo = _repo(event.get("cwd"))
        bundle = _bundle(extra, repo)
        advice, text = bundle["advice"], bundle["text"]
        session = str(event.get("session_id") or os.getppid())
        key = hashlib.sha256(f"{session}|{repo}|{extra}".encode()).hexdigest()[:16]
        cache = _state_dir() / f"quota-hook-{key}.json"
        signature = json.loads(json.dumps(_signature(advice)))
        if name == "UserPromptSubmit" and cache.is_file():
            old = json.loads(cache.read_text())
            expires = datetime.fromisoformat(old["expires_at"].replace("Z", "+00:00"))
            sooner = datetime.fromisoformat(advice["expires_at"].replace("Z", "+00:00")) < expires
            if old.get("signature") == signature and datetime.now(timezone.utc) < expires \
                    and not sooner:
                return 0
        print(text.rstrip())
        sys.stdout.flush()
        cache.parent.mkdir(parents=True, exist_ok=True)
        temporary = cache.with_suffix(f".{os.getpid()}.tmp")
        temporary.write_text(json.dumps({"signature": signature, "expires_at": advice["expires_at"]}))
        os.replace(temporary, cache)
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
