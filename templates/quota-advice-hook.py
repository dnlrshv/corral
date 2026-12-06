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
import shlex
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

TIMEOUT_S = 20


def _state_dir() -> Path:
    root = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    return Path(root) / "corral"


def _repo(cwd: str | None) -> str | None:
    if not cwd:
        return None
    try:
        url = subprocess.run(["git", "-C", cwd, "remote", "get-url", "origin"],
                             capture_output=True, text=True, timeout=5, check=True).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return None
    tail = url.rstrip("/").removesuffix(".git").replace(":", "/").split("/")
    return "/".join(tail[-2:]) if len(tail) >= 2 else None


def _advise(extra: list[str], repo: str | None, fmt: str) -> str:
    argv = ["corral", "quota", "advise", "--format", fmt, *extra]
    if repo and "--repo" not in argv and "--context" not in argv:
        argv += ["--repo", repo]
    return subprocess.run(argv, capture_output=True, text=True, timeout=TIMEOUT_S,
                          check=True).stdout


def main() -> int:
    try:
        event = json.loads(sys.stdin.read() or "{}")
    except ValueError:
        event = {}
    name = event.get("hook_event_name", "SessionStart")
    try:
        extra = shlex.split(os.environ.get("CORRAL_QUOTA_HOOK_ARGS", ""))
        repo = _repo(event.get("cwd"))
        advice = json.loads(_advise(extra, repo, "json"))
        ranking = [(row["pool"], round(row["share"], 2)) for row in advice["ranking"]]
        key = hashlib.sha256(f"{repo}|{extra}".encode()).hexdigest()[:16]
        cache = _state_dir() / f"quota-hook-{key}.json"
        if name == "UserPromptSubmit" and cache.is_file():
            old = json.loads(cache.read_text())
            expires = datetime.fromisoformat(old["expires_at"].replace("Z", "+00:00"))
            expired = datetime.now(timezone.utc) >= expires
            if old.get("ranking") == [list(item) for item in ranking] and not expired:
                return 0
        cache.parent.mkdir(parents=True, exist_ok=True)
        cache.write_text(json.dumps({"ranking": ranking, "expires_at": advice["expires_at"]}))
        print(_advise(extra, repo, "text").rstrip())
    except (OSError, ValueError, KeyError, subprocess.SubprocessError):
        return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
