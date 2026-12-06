"""``corral quota run``: delegate one task to the pool the quota engine picks (spec 13.3).

Launch commands are executable configuration, so they are read only from the user's own
configuration and only resolve to trusted executables (13.2, 13.6). The child acts as the
user, in the current git worktree, holding a per-worktree lock.
"""

from __future__ import annotations

import fcntl
import os
import re
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from datetime import timedelta
from pathlib import Path

from corral.quota.aging import Aging
from corral.quota.config import LaunchConfig, QuotaConfig, load_quota_config
from corral.quota.engine import EngineParams, Request, all_states, allocate, preference
from corral.quota.engine import resolve_context, routed_shares
from corral.quota.schema import QuotaError
from corral.quota.store import QuotaStore

EXIT_NO_POOL = 75
EXIT_SPAWN = 76
EXIT_REFUSED = 77
EXIT_TIMEOUT = 78
TAIL_BYTES = 64 * 1024
_REPO = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")


class RunError(Exception):
    def __init__(self, code: int, message: str):
        super().__init__(message)
        self.code = code


# ----------------------------------------------------------------------------- trust


def _safe_owner(path: Path) -> bool:
    """Configuration files: owned by the user (or root), not group- or world-writable."""
    info = path.stat()
    return info.st_uid in (os.getuid(), 0) and not info.st_mode & (stat.S_IWGRP | stat.S_IWOTH)


def _safe_exec_dir(path: Path) -> bool:
    """Executables and PATH entries: owned by the user or root and never world-writable;
    group-writable only when the user owns it (for example a Homebrew prefix)."""
    info = path.stat()
    if info.st_uid not in (os.getuid(), 0) or info.st_mode & stat.S_IWOTH:
        return False
    return not (info.st_mode & stat.S_IWGRP) or info.st_uid == os.getuid()


def trusted_config_path(explicit: Path | None) -> Path:
    """The user's own corral.yaml (13.6): ``--config`` or the XDG location, never discovery."""
    if explicit is not None:
        path = explicit.expanduser()
    else:
        root = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
        path = root / "corral" / "corral.yaml"
    if not path.is_file():
        raise RunError(EXIT_NO_POOL, f"no user configuration at {path}")
    return path.resolve()


def load_trusted_config(path: Path) -> QuotaConfig:
    import yaml

    if not _safe_owner(path):
        raise RunError(EXIT_NO_POOL, "configuration must be owned by you and not group/world-writable")
    try:
        document = yaml.safe_load(path.read_text()) or {}
    except (OSError, yaml.YAMLError):
        raise RunError(EXIT_NO_POOL, "could not read the user configuration") from None
    quota_file = (path.parent / Path(str(document.get("quota_file", "quota.yaml"))).expanduser()).resolve()
    if not quota_file.is_file() or not _safe_owner(quota_file):
        raise RunError(EXIT_NO_POOL, "quota file must exist, be owned by you and not group/world-writable")
    return load_quota_config(quota_file)


def trusted_path_entries(path_value: str, worktree: Path) -> list[str]:
    entries = []
    for raw in path_value.split(os.pathsep):
        if not raw or not os.path.isabs(raw):
            continue
        entry = Path(raw)
        try:
            real = entry.resolve(strict=True)
        except (OSError, RuntimeError):
            continue
        if real == worktree or worktree in real.parents:
            continue
        if all(_safe_exec_dir(p) for p in (real, *real.parents)):
            entries.append(str(real))
    return entries


def resolve_executable(name: str, trusted: list[str]) -> str:
    """Absolute path of a launch executable, only from trusted locations (13.2)."""
    candidates = [Path(name)] if os.path.isabs(name) else [Path(d) / name for d in trusted]
    for candidate in candidates:
        try:
            real = candidate.resolve(strict=True)
        except (OSError, RuntimeError):
            continue
        if real.is_file() and os.access(real, os.X_OK) and all(
                _safe_exec_dir(p) for p in (real, *real.parents)):
            return str(real)
    raise RunError(EXIT_NO_POOL, f"no trusted executable for {name!r}")


# ----------------------------------------------------------------------------- worktree


def current_worktree(cwd: Path) -> tuple[Path, Path, str | None]:
    """(top level, git dir, owner/name of origin) of the worktree containing ``cwd``."""
    def git(*args: str) -> str:
        return subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True,
                              timeout=10, check=True).stdout.strip()
    try:
        top = Path(git("rev-parse", "--show-toplevel")).resolve()
        git_dir = Path(git("rev-parse", "--absolute-git-dir")).resolve()
    except (OSError, subprocess.SubprocessError):
        raise RunError(EXIT_NO_POOL, "run must be started inside a git worktree") from None
    try:
        url = git("remote", "get-url", "origin")
    except (OSError, subprocess.SubprocessError):
        return top, git_dir, None
    if "://" in url:
        from urllib.parse import urlsplit
        path = urlsplit(url).path
    elif ":" in url and not url.startswith(("/", ".")):
        path = url.split(":", 1)[1]
    else:
        path = url
    parts = path.strip("/").removesuffix(".git").split("/")
    repo = "/".join(parts[-2:]) if len(parts) >= 2 else ""
    return top, git_dir, repo if _REPO.fullmatch(repo) and ".." not in repo.split("/") else None


class WorktreeLock:
    def __init__(self, git_dir: Path, wait: bool):
        self.path, self.wait, self.handle = git_dir / "corral-run.lock", wait, None

    def __enter__(self):
        self.handle = open(self.path, "a+")
        try:
            fcntl.flock(self.handle, fcntl.LOCK_EX | (0 if self.wait else fcntl.LOCK_NB))
        except BlockingIOError:
            self.handle.close()
            raise RunError(EXIT_NO_POOL, "another corral run holds this worktree (use a separate worktree)")
        return self

    def __exit__(self, *exc):
        fcntl.flock(self.handle, fcntl.LOCK_UN)
        self.handle.close()


# ----------------------------------------------------------------------------- launch


def child_env(launch: LaunchConfig, trusted: list[str]) -> dict[str, str]:
    env = dict(os.environ)
    for name in launch.strip_env:
        if name not in launch.pass_env:
            env.pop(name, None)
    env["PATH"] = os.pathsep.join(trusted)
    for key, value in launch.env.items():
        env[key] = os.path.expanduser(value)
    if "PATH" in launch.env:
        env["PATH"] = os.pathsep.join(trusted_path_entries(env["PATH"], Path("/nonexistent")))
    return env


def _tee(source, sink, tail: bytearray) -> None:
    for chunk in iter(lambda: source.read1(8192), b""):
        sink.write(chunk)
        sink.flush()
        tail.extend(chunk)
        del tail[:-TAIL_BYTES]


def launch_once(launch: LaunchConfig, executable: str, prompt: str, cwd: Path,
                env: dict[str, str], timeout: float | None) -> tuple[int, float, bytes]:
    """Run one attempt. Returns (exit status, seconds, stderr tail)."""
    argv = [executable, *launch.argv[1:]]
    prompt_file = None
    stdin_data: bytes | None = prompt.encode()
    if "{prompt_file}" in argv:
        handle, prompt_file = tempfile.mkstemp(prefix="corral-prompt-")
        os.fchmod(handle, 0o600)
        with os.fdopen(handle, "w") as out:
            out.write(prompt)
        argv = [prompt_file if item == "{prompt_file}" else item for item in argv]
        stdin_data = None
    elif "{prompt}" in argv:
        argv = [prompt if item == "{prompt}" else item for item in argv]
        stdin_data = None
    started = time.monotonic()
    tail = bytearray()
    try:
        proc = subprocess.Popen(argv, cwd=cwd, env=env, start_new_session=True,
                                stdin=subprocess.PIPE if stdin_data is not None else subprocess.DEVNULL,
                                stdout=None, stderr=subprocess.PIPE)
    except OSError:
        if prompt_file:
            os.unlink(prompt_file)
        raise RunError(EXIT_SPAWN, "the launch command could not be started") from None
    reader = threading.Thread(target=_tee, args=(proc.stderr, sys.stderr.buffer, tail), daemon=True)
    reader.start()
    try:
        if stdin_data is not None:
            try:
                proc.stdin.write(stdin_data)
                proc.stdin.close()
            except BrokenPipeError:
                pass
        try:
            code = proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            os.killpg(proc.pid, signal.SIGTERM)
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                os.killpg(proc.pid, signal.SIGKILL)
                proc.wait()
            raise RunError(EXIT_TIMEOUT, "the task exceeded --timeout") from None
    finally:
        reader.join(timeout=5)
        if prompt_file:
            os.unlink(prompt_file)
    return code, time.monotonic() - started, bytes(tail)


def early_refusal(launch: LaunchConfig, code: int, seconds: float, stderr_tail: bytes) -> bool:
    """A refusal before work began: quick non-zero exit with a refusal pattern on stderr."""
    if code == 0 or seconds > launch.early_exit_seconds:
        return False
    text = stderr_tail.decode("utf-8", "replace")
    return any(re.search(pattern, text, re.IGNORECASE) for pattern in launch.refusal_patterns)


# ----------------------------------------------------------------------------- command


def run(args, store: QuotaStore, now_fn) -> int:
    try:
        config = load_trusted_config(trusted_config_path(args.config))
        cwd = Path.cwd().resolve()
        top, git_dir, origin_repo = current_worktree(cwd)
        if args.repo and origin_repo and args.repo != origin_repo:
            raise RunError(EXIT_NO_POOL, "--repo does not match the current worktree")
        repo = args.repo or origin_repo
        prompt = Path(args.prompt_file).read_text() if args.prompt_file else " ".join(args.prompt)
        if not prompt.strip():
            raise RunError(EXIT_NO_POOL, "no prompt given")
        trusted = trusted_path_entries(os.environ.get("PATH", ""), top)
        request = Request(role=args.role, context=args.context, repo=repo)
        executables = {}
        for pid, pool in config.pools.items():
            if pool.launch is None or not pool.repositories.permits(repo) \
                    or preference(config, args.role, pid) <= 0:
                continue
            try:
                executables[pid] = resolve_executable(pool.launch.argv[0], trusted)
            except RunError:
                continue
        if args.pin and args.pin not in executables:
            raise RunError(EXIT_NO_POOL, "the pinned pool is not launchable or not allowed here")
        candidates = {args.pin} if args.pin else set(executables)
        if not candidates:
            raise RunError(EXIT_NO_POOL, "no launchable pool is allowed for this request")
        params = EngineParams.from_engine(config.engine)
        aging = Aging.from_engine(config.engine)
        from corral.quota.advice import histories

        job_id = uuid.uuid4().hex[:12]
        excluded: set[str] = set()
        attempt = 0
        while True:
            attempt += 1
            now = now_fn()
            obs, refusals, assignments = histories(store, config)
            cooldowns = {pid: store.cooldowns(pid) for pid in config.pools}
            states = all_states(config, obs, refusals, now, params, aging, cooldowns)
            context = resolve_context(config, request)
            shares = routed_shares(assignments, config.pools, params, context)
            allocation = allocate(config, states, now, params, request, shares,
                                  candidates=candidates - excluded)
            targets = allocation.raw
            if not targets:
                raise RunError(EXIT_NO_POOL if attempt == 1 else EXIT_REFUSED,
                               "no launchable pool is available"
                               + (f" (blocked: {', '.join(sorted(allocation.blocked))})"
                                  if allocation.blocked else ""))
            pool_id = store.reserve(targets, job_id=job_id, attempt=attempt, size=args.size,
                                    role=args.role, context=context, at=now, params=params,
                                    exclude=frozenset(excluded), write=not args.dry_run)
            if pool_id is None:
                raise RunError(EXIT_NO_POOL, "no pool has a positive target")
            launch = config.pools[pool_id].launch
            if args.dry_run:
                shown = [executables[pool_id], *("<prompt>" if a in ("{prompt}", "{prompt_file}") else a
                                                for a in launch.argv[1:])]
                print(f"corral: would run on {pool_id} ({allocation.mode} mode): {' '.join(shown)}",
                      file=sys.stderr)
                return 0
            env = child_env(launch, trusted)
            try:
                if args.shared_worktree:
                    code, seconds, tail = launch_once(launch, executables[pool_id], prompt, top,
                                                      env, args.timeout)
                else:
                    with WorktreeLock(git_dir, wait=not args.no_wait):
                        code, seconds, tail = launch_once(launch, executables[pool_id], prompt, top,
                                                          env, args.timeout)
            except RunError as exc:
                store.set_reservation_status(job_id, attempt, "cancelled" if exc.code == EXIT_SPAWN
                                             else "failed")
                raise
            if early_refusal(launch, code, seconds, tail):
                store.set_reservation_status(job_id, attempt, "refused")
                store.append_cooldown(pool_id, now_fn() + timedelta(minutes=launch.cooldown_minutes),
                                      now_fn())
                excluded.add(pool_id)
                if args.replay_safe and not args.pin and attempt < 2:
                    print(f"corral: {pool_id} refused (quota); retrying job {job_id}", file=sys.stderr)
                    continue
                print(f"corral: {pool_id} refused (quota); job {job_id} not retried "
                      "(pass --replay-safe to retry automatically)", file=sys.stderr)
                return EXIT_REFUSED
            store.set_reservation_status(job_id, attempt, "completed" if code == 0 else "failed")
            print(f"corral: ran on {pool_id} (attempt {attempt}, job {job_id}), exit {code}",
                  file=sys.stderr)
            return code
    except RunError as exc:
        print(f"corral: {exc}", file=sys.stderr)
        return exc.code
    except QuotaError as exc:
        print(f"corral: {exc}", file=sys.stderr)
        return EXIT_NO_POOL


def add_run_parser(commands, options) -> None:
    parser = commands.add_parser("run", help="Delegate one task to the pool the quota engine picks")
    parser.add_argument("--role")
    scope = parser.add_mutually_exclusive_group()
    scope.add_argument("--repo", help="owner/name; must match the current worktree")
    scope.add_argument("--context")
    parser.add_argument("--pin", help="Run on this pool (must be launchable and allowed)")
    parser.add_argument("--size", type=float, default=1.0, help="Relative job size (default 1)")
    parser.add_argument("--timeout", type=float, help="Seconds before the task is stopped")
    parser.add_argument("--replay-safe", action="store_true",
                        help="The task may run twice: retry once on a quota refusal")
    parser.add_argument("--dry-run", action="store_true", help="Show the pick; launch nothing")
    parser.add_argument("--no-wait", action="store_true",
                        help="Fail instead of waiting for another run in this worktree")
    parser.add_argument("--shared-worktree", action="store_true",
                        help="Read-only task: do not take the worktree lock")
    parser.add_argument("--prompt-file")
    parser.add_argument("prompt", nargs="*")
    options(parser)
    return parser


__all__ = ["run", "add_run_parser", "EXIT_NO_POOL", "EXIT_SPAWN", "EXIT_REFUSED", "EXIT_TIMEOUT"]
