"""``corral quota run``: delegate one task to the pool the quota engine picks (spec 13.3).

Launch commands are executable configuration, so they are read only from the user's own
configuration and only resolve to trusted executables (13.2, 13.6). The child acts as the
user, in the current git worktree, holding a per-worktree lock. A ``--read-only`` job runs
the pool's ``launch.read_only`` command instead (13.11, ``corral.quota.read_only``).
"""

from __future__ import annotations

import fcntl
import hashlib
import os
import re
import selectors
import signal
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
import uuid
from contextlib import nullcontext
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit

from corral.quota.advice import HISTORY_LIMIT
from corral.quota.aging import Aging
from corral.quota.config import MODEL_PLACEHOLDER, REPOSITORY, LaunchConfig, QuotaConfig, RefusalPattern
from corral.quota.config import load_quota_config, user_config_path
from corral.quota.engine import EngineParams, Request, _item, _window, all_states, allocate, constraint_histories
from corral.quota.engine import effective_mode, preference, resolve_context, routed_shares, with_cooldowns
from corral.quota.read_only import inherited_env, read_only_config, refuse_paths_inside, write_result
from corral.quota.run_output import RunOutput, read_errors, read_output
from corral.quota.run_rules import load_run_rules, render_prompt, render_rules, select_rules
from corral.quota.schema import QuotaError, iso, number, safe_alias, timestamp
from corral.quota.store import QuotaStore, open_store, pick_pool
from corral.rules import RuleRecord
from corral.rules.loader import inside_worktree

EXIT_NO_POOL = 75
EXIT_SPAWN = 76
EXIT_REFUSED = 77
EXIT_TIMEOUT = 78
MAX_STDOUT = 8 * 1024 * 1024


class RunError(Exception):
    def __init__(self, code: int, message: str):
        super().__init__(message)
        self.code = code


# ----------------------------------------------------------------------------- trust


def _safe_owner(path: Path) -> bool:
    """Configuration files: owned by the user, not group- or world-writable."""
    info = path.stat()
    return info.st_uid == os.getuid() and not info.st_mode & (stat.S_IWGRP | stat.S_IWOTH)


def _safe_exec_dir(path: Path) -> bool:
    """Executables and PATH entries: owned by the user or root and never world-writable;
    group-writable only when the user owns it (for example a Homebrew prefix)."""
    info = path.stat()
    if info.st_uid not in (os.getuid(), 0) or info.st_mode & stat.S_IWOTH:
        return False
    return not (info.st_mode & stat.S_IWGRP) or info.st_uid == os.getuid()


def trusted_config_path(explicit: Path | None) -> Path:
    """The user's own corral.yaml (13.6): ``--config`` or the XDG location, never discovery."""
    path = explicit.expanduser() if explicit is not None else user_config_path()
    if not path.is_file():
        raise RunError(EXIT_NO_POOL, f"no user configuration at {path}")
    return path.resolve()


def trusted_quota_file(path: Path) -> Path:
    """The quota file named by the user's own corral.yaml, after the ownership checks (13.6)."""
    import yaml

    if not _safe_owner(path):
        raise RunError(EXIT_NO_POOL, "configuration must be owned by you and not group/world-writable")
    try:
        document = yaml.safe_load(path.read_text())
        if document is None:
            document = {}
    except (OSError, ValueError, RecursionError, yaml.YAMLError):
        raise RunError(EXIT_NO_POOL, "could not read the user configuration") from None
    if not isinstance(document, dict) or not isinstance(document.get("quota_file", "quota.yaml"), str):
        raise RunError(EXIT_NO_POOL, "invalid user configuration")
    quota_file = (path.parent / Path(document.get("quota_file", "quota.yaml")).expanduser()).resolve()
    if not quota_file.is_file() or not _safe_owner(quota_file):
        raise RunError(EXIT_NO_POOL, "quota file must exist, be owned by you and not group/world-writable")
    return quota_file


def trusted_path_entries(path_value: str, worktree: Path) -> list[str]:
    entries = []
    for raw in path_value.split(os.pathsep):
        if not raw or not os.path.isabs(raw):
            continue
        entry = Path(raw)
        try:
            real = entry.resolve(strict=True)
            if real.is_dir() and not inside_worktree(entry, worktree) and not inside_worktree(real, worktree) \
                    and all(_safe_exec_dir(p) for p in (real, *real.parents)):
                entries.append(str(real))
        except (OSError, RuntimeError):
            continue
    return entries


def resolve_executable(name: str, trusted: list[str], worktree: Path) -> str:
    """Absolute path of a launch executable, only from trusted locations (13.2)."""
    if not os.path.isabs(name) and ("/" in name or name in (".", "..")):
        raise RunError(EXIT_NO_POOL, "launch executable must be an absolute path or bare name")
    candidates = [Path(name)] if os.path.isabs(name) else [Path(d) / name for d in trusted]
    for candidate in candidates:
        try:
            real = candidate.resolve(strict=True)
            if not inside_worktree(candidate, worktree) and not inside_worktree(real, worktree) \
                    and real.is_file() and os.access(real, os.X_OK) \
                    and all(_safe_exec_dir(p) for p in (real, *real.parents)):
                return str(real)
        except (OSError, RuntimeError):
            continue
    raise RunError(EXIT_NO_POOL, "no trusted launch executable")


# ----------------------------------------------------------------------------- worktree


def current_worktree(cwd: Path) -> tuple[Path, Path, str | None]:
    """(top level, git dir, owner/name of origin) of the worktree containing ``cwd``."""
    def git(*args: str) -> str:
        # The worktree is not known yet. Do not run a git shim from the caller's PATH
        # or let inherited Git overrides redirect discovery to a different repository.
        env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
        env["PATH"] = os.defpath
        return subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True,
                              timeout=10, check=True, env=env).stdout.strip()
    try:
        top, git_dir = (Path(value).resolve() for value in
                        git("rev-parse", "--show-toplevel", "--absolute-git-dir").rsplit("\n", 1))
    except (OSError, ValueError, subprocess.SubprocessError):
        raise RunError(EXIT_NO_POOL, "run must be started inside a git worktree") from None
    try:
        url = git("remote", "get-url", "origin")
    except (OSError, subprocess.SubprocessError):
        return top, git_dir, None
    if "://" in url:
        try:
            path = urlsplit(url).path
        except ValueError:
            return top, git_dir, None
    elif ":" in url and not url.startswith(("/", ".")):
        path = url.split(":", 1)[1]
    else:
        path = url
    parts = path.strip("/").removesuffix(".git").split("/")
    repo = "/".join(parts[-2:]) if len(parts) >= 2 else ""
    valid = REPOSITORY.fullmatch(repo) and not {".", ".."}.intersection(parts[-2:])
    return top, git_dir, repo if valid else None


class WorktreeLock:
    def __init__(self, git_dir: Path, wait: bool):
        self.path, self.wait, self.handle = git_dir / "corral-run.lock", wait, None

    def __enter__(self):
        try:
            fd = os.open(self.path, os.O_CREAT | os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
            self.handle = os.fdopen(fd, "rb")
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise OSError("not a regular lock file")
            fcntl.flock(self.handle, fcntl.LOCK_EX | (0 if self.wait else fcntl.LOCK_NB))
        except BlockingIOError:
            if self.handle is not None:
                self.handle.close()
            raise RunError(EXIT_NO_POOL, "another corral run holds this worktree (use a separate worktree)") from None
        except (OSError, KeyboardInterrupt) as exc:
            if self.handle is not None:
                self.handle.close()
            if isinstance(exc, KeyboardInterrupt):
                raise
            raise RunError(EXIT_NO_POOL, "could not lock the worktree") from None
        return self

    def __exit__(self, *exc):
        self.handle.close()


# ----------------------------------------------------------------------------- launch


def child_env(launch: LaunchConfig, worktree: Path) -> dict[str, str]:
    env = inherited_env(launch)
    env.update({key: os.path.expanduser(value) for key, value in launch.env.items()})
    for name in launch.strip_env:
        if name not in launch.pass_env:
            env.pop(name, None)
    # An empty PATH denotes the current directory on POSIX. A non-directory
    # disables helper lookups when every real entry has been rejected.
    trusted = trusted_path_entries(env.get("PATH", ""), worktree)
    env["PATH"] = os.pathsep.join(trusted) if trusted else os.devnull
    return env


def _kill_group(proc: subprocess.Popen) -> None:
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    proc.wait()


def _write_stdout(data: bytes | bytearray) -> None:
    try:
        sys.stdout.buffer.write(data)
        sys.stdout.buffer.flush()
    except BrokenPipeError:
        # The caller stopped reading: keep draining, and keep Python's own final flush from
        # replacing the exit status.
        with open(os.devnull, "wb") as devnull:
            os.dup2(devnull.fileno(), sys.stdout.fileno())
    except (OSError, AttributeError):
        pass


def _leftover(pipe):
    """What a finished child left in its pipe, without waiting for a descendant that holds it."""
    if pipe is None or pipe.closed:
        return
    os.set_blocking(pipe.fileno(), False)
    try:
        for _ in range(128):  # 1 MiB, more than a pipe holds
            if not (chunk := os.read(pipe.fileno(), 8192)):
                return
            yield chunk
    except BlockingIOError:
        pass


def _stream(proc: subprocess.Popen, data: bytes | None, started: float, timeout: float | None,
            early: float, output: bytearray | None) -> tuple[int, float, bytes]:
    """Feed stdin and drain the output pipes while monitoring the deadline."""
    pending = memoryview(data or b"")
    captured = bytearray()
    ended = None

    def take(chunk: bytes) -> None:
        nonlocal output
        if output is not None and len(output) + len(chunk) <= MAX_STDOUT:
            output.extend(chunk)
            return
        if output is not None:
            chunk = bytes(output) + chunk
            output.clear()  # Before writing, so that an interrupt cannot print it again.
            output = None
        _write_stdout(chunk)

    with selectors.DefaultSelector() as selector:
        selector.register(proc.stderr, selectors.EVENT_READ)
        if proc.stdout is not None:
            selector.register(proc.stdout, selectors.EVENT_READ)
        if proc.stdin is not None:
            os.set_blocking(proc.stdin.fileno(), False)
            selector.register(proc.stdin, selectors.EVENT_WRITE)
        while True:
            code = proc.poll()
            now = time.monotonic()
            if code is not None:
                if ended is None:
                    ended = now
                # A background descendant may still hold the pipe. Drain output already
                # in flight without waiting indefinitely for a descendant's EOF.
                if (proc.stderr.closed and (proc.stdout is None or proc.stdout.closed)) or now >= ended + 0.2:
                    break
            elif timeout is not None and now - started >= timeout:
                raise RunError(EXIT_TIMEOUT, "the task exceeded --timeout")
            delay = 0.05
            if ended is not None:
                delay = 0
            elif timeout is not None:
                delay = min(delay, timeout - (now - started))
            events = selector.select(delay) if selector.get_map() else []
            if not events and ended is not None:
                break
            if not selector.get_map():
                time.sleep(delay)
            for key, event in events:
                if event == selectors.EVENT_WRITE:
                    try:
                        pending = pending[os.write(key.fd, pending):]
                    except BrokenPipeError:
                        pending = pending[len(pending):]
                    except BlockingIOError:
                        continue
                    if not pending:
                        selector.unregister(key.fileobj)
                        key.fileobj.close()
                else:
                    chunk = os.read(key.fd, 8192)
                    if not chunk:
                        selector.unregister(key.fileobj)
                        key.fileobj.close()
                        continue
                    if key.fileobj is proc.stdout:
                        take(chunk)
                        continue
                    if (ended or now) - started <= early:
                        captured.extend(chunk)
                    try:
                        sys.stderr.buffer.write(chunk)
                        sys.stderr.buffer.flush()
                    except (OSError, AttributeError):
                        pass  # Keep draining even if the caller closed stderr.
    for chunk in _leftover(proc.stdout):  # A slow caller may have used up the drain time above.
        take(chunk)
    return code, ended - started, bytes(captured)


def launch_once(launch: LaunchConfig, executable: str, prompt: str, cwd: Path,
                env: dict[str, str], timeout: float | None,
                lock_fd: int | None) -> tuple[int, float, bytes, list[str], RunOutput | None]:
    """Run one attempt and report its status, duration, early stderr, reported errors and measured output."""
    prompt_file = None
    output = bytearray() if launch.output_format is not None else None
    stdin_data: bytes | None = prompt.encode()
    substitutions = {}
    if launch.requested_model is not None:
        substitutions[MODEL_PLACEHOLDER] = launch.requested_model
    try:
        try:
            if "{prompt_file}" in launch.argv:
                handle, prompt_file = tempfile.mkstemp(prefix="corral-prompt-")
                with os.fdopen(handle, "wb") as out:
                    out.write(stdin_data)
                substitutions["{prompt_file}"] = prompt_file
                stdin_data = None
            elif "{prompt}" in launch.argv:
                substitutions["{prompt}"] = prompt
                stdin_data = None
            argv = [executable, *(substitutions.get(item, item) for item in launch.argv[1:])]
            started = time.monotonic()
            proc = subprocess.Popen(argv, cwd=cwd, env=env, start_new_session=True,
                                    # A live worker keeps the lock even if Corral dies.
                                    pass_fds=() if lock_fd is None else (lock_fd,),
                                    stdin=subprocess.PIPE if stdin_data is not None else subprocess.DEVNULL,
                                    stdout=subprocess.PIPE if output is not None else None, stderr=subprocess.PIPE)
        except (OSError, ValueError):
            raise RunError(EXIT_SPAWN, "the launch command could not be started") from None
        with proc:
            try:
                code, seconds, stderr = _stream(proc, stdin_data, started, timeout,
                                               launch.early_exit_seconds if launch.refusal_patterns else 0, output)
                measured = read_output(launch.output_format, output) if output and code != -signal.SIGINT else None
            except BaseException:
                _kill_group(proc)
                if output:
                    _write_stdout(output)
                for chunk in _leftover(proc.stdout):
                    _write_stdout(chunk)
                raise
            if measured is not None:
                answer = measured.answer if measured.answer.endswith("\n") else measured.answer + "\n"
                _write_stdout(answer.encode())
            elif output:
                _write_stdout(output)
            errors = read_errors(launch.output_format, output) if output and measured is None else []
            return code, seconds, stderr, errors, measured
    finally:
        if prompt_file:
            Path(prompt_file).unlink(missing_ok=True)


def matched_refusals(launch: LaunchConfig, code: int, seconds: float, stderr: bytes,
                     errors: list[str]) -> tuple[RefusalPattern, ...]:
    """The refusal patterns matched before work began: a quick exit with errors."""
    if code < 0 or seconds > launch.early_exit_seconds:
        return ()
    # Stderr of a successful run proves nothing, but a reported error does, even with exit 0.
    texts = [*errors, stderr.decode("utf-8", "replace")] if code else errors
    return tuple(entry for entry in launch.refusal_patterns
                 if any(re.search(entry.pattern, text, re.IGNORECASE) for text in texts))


def _latest_reset(config: QuotaConfig, rows: list[dict], constraint_id: str, now: datetime) -> datetime | None:
    """Reset time from the newest reading that has one, if after now and within its window length."""
    for observation in reversed(rows):
        item = _item(observation, constraint_id)
        if item.get("resets_at") is None:
            continue
        resets_at = timestamp(item["resets_at"])
        window = _window(config, item)
        if window is not None and now < resets_at <= now + timedelta(minutes=window):
            return resets_at
        return None
    return None


def refusal_cooldown_until(config: QuotaConfig, launch: LaunchConfig, constraints: set[str],
                           histories: dict[str, list[dict]], now: datetime) -> datetime:
    """When a pool-local cooldown after an early refusal ends (spec 13.3)."""
    until = now + timedelta(minutes=launch.cooldown_minutes)
    try:
        ordered = constraint_histories(histories, now)
        resets = [_latest_reset(config, ordered.get(cid, []), cid, now) for cid in constraints]
    except (ValueError, OverflowError, KeyError, TypeError):
        return until                    # an unusable stored row must not lose the end of the run
    return max([until, *(moment for moment in resets if moment is not None)])


# ----------------------------------------------------------------------------- command


def _status(pool: str, attempt: int, job_id: str, outcome: str) -> None:
    print(f"corral: ran on {pool} (attempt {attempt}, job {job_id}), {outcome}", file=sys.stderr)


def _run_row(launch: LaunchConfig, pool: str, job_id: str, attempt: int, prompt: str,
             started_at: str, rules: str, **labels: str | None) -> dict:
    """A new attempt record: labels, sizes and digests, never content (REC-02)."""
    data = prompt.encode()
    return {
        "job_id": job_id, "attempt": attempt, "pool": pool, **labels,
        "harness": launch.harness, "read_only": launch.read_only_job,
        "started_at": started_at, "ended_at": None, "end_reason": None, "exit_status": None,
        "prompt_bytes": len(data), "prompt_sha256": hashlib.sha256(data).hexdigest(),
        "rules_digest": hashlib.sha256(rules.encode()).hexdigest() if rules else None,
        "requested_model": launch.requested_model, "requested_effort": launch.requested_effort,
        "observed_model": None, "usage": None, "outcomes": [],
    }


def _skip_rules(launch: LaunchConfig, rules: tuple[RuleRecord, ...], task: str) -> str | None:
    """Why rules are not sent to this pool, or None."""
    if rules:
        if task.startswith("/"):
            return "task starts with /"
        if "{prompt}" in launch.argv and not launch.rules_in_argv:
            return "launch.rules_in_argv is required to send rules on the command line"
    return None


def _delivered(launch: LaunchConfig, rules: tuple[RuleRecord, ...], task: str) -> str:
    return render_prompt("" if _skip_rules(launch, rules, task) else render_rules(rules), task)


def _delegate(args, config: QuotaConfig, request: Request, executables: dict[str, str],
              rules: dict[str, tuple[RuleRecord, ...]], store: QuotaStore | None,
              task: str, task_key: str | None, top: Path,
              lock_fd: int | None, now_fn, reserved: dict) -> int:
    """Pick, reserve and launch. ``reserved`` receives the record of the latest reserved attempt."""
    params = EngineParams.from_engine(config.engine)
    aging = Aging.from_engine(config.engine)
    context = resolve_context(config, request)
    if context is not None:
        safe_alias(context)
    job_id = uuid.uuid4().hex[:12]
    excluded: set[str] = set()
    preview = args.dry_run or args.preview_prompt

    def skip_rules(pid: str) -> str | None:
        return _skip_rules(config.pools[pid].launch, rules.get(pid, ()), task)

    def selected_launch(pid: str) -> LaunchConfig:
        launch = config.pools[pid].launch
        return launch if args.model is None else replace(launch, requested_model=args.model)

    def pick(attempt: int, pin: str | None, *, write: bool) -> str | None:
        now = now_fn()
        obs = {pid: store.history(pid, limit=HISTORY_LIMIT) for pid in config.pools} if store else {}
        refusals = {pid: store.refusals(pid) for pid in config.pools} if store else {}
        banked = store.banked_resets() if store else {}
        expected = store.expected_resets() if store else {}
        base_states = all_states(config, obs, refusals, now, params, aging,
                                 banked=banked, expected=expected)
        candidates = set(executables) - excluded

        def targets(assignments, db):
            cooldowns = {pid: store.cooldowns(pid, db=db) for pid in candidates} if store else {}
            states = with_cooldowns(base_states, obs, cooldowns, now)
            eligible = {pid for pid in candidates if not states[pid].blocked_until}
            shares = routed_shares(assignments, eligible, params, context)
            scope = Request(role=request.role, context=context, repo=request.repo, pin=pin)
            return allocate(config, states, now, params, scope, shares, candidates=candidates).raw

        if store is None:
            return pick_pool(targets([], None), {})

        pending: dict = {}

        def run_row(pid):
            launch = selected_launch(pid)
            prefix = "" if skip_rules(pid) else render_rules(rules.get(pid, ()))
            pending.clear()
            pending.update(_run_row(launch, pid, job_id, attempt, render_prompt(prefix, task), iso(now), prefix,
                                    role=request.role, context=context, task_key=task_key,
                                    tier=launch.tier or ("standard" if pid in rules else None)))
            return dict(pending)

        pool_id = store.reserve(targets, job_id=job_id, attempt=attempt, size=args.size,
                                role=request.role, context=context, at=now, params=params, write=write,
                                run=run_row)
        if write and pool_id is not None:
            reserved.clear()
            reserved.update(pending)
        return pool_id

    def finish(attempt: int, status: str, reason: str, exit_status: int | None = None, *,
               refused: tuple[LaunchConfig, tuple[RefusalPattern, ...]] | None = None,
               measured: RunOutput | None = None) -> bool:
        now = now_fn()
        ending = {"ended_at": iso(now), "end_reason": reason, "exit_status": exit_status,
                  "usage": measured.usage if measured else None,
                  "observed_model": measured.observed_model if measured else None}
        reserved.update(ending)
        try:
            cooldown = None
            if refused is not None:
                launch_used, matches = refused
                constraints = {entry.constraint for entry in matches if entry.constraint is not None}
                histories = ({pid: store.history(pid, limit=HISTORY_LIMIT)
                              for pid, pool in config.pools.items()
                              if constraints.intersection(pool.constraints)} if constraints else {})
                cooldown = (refusal_cooldown_until(config, launch_used, constraints, histories, now), now)
            store.set_reservation_status(job_id, attempt, status, cooldown=cooldown, run=ending)
        except (OSError, sqlite3.Error):
            print("corral: warning: could not record the end of this run", file=sys.stderr)
            return False
        return True

    for attempt in (1, 2):
        pool_id = pick(attempt, request.pin, write=not preview)
        if pool_id is None:
            if attempt == 2:
                return EXIT_REFUSED
            raise RunError(EXIT_NO_POOL, "no launchable pool is available")
        launch = selected_launch(pool_id)
        skip = skip_rules(pool_id)
        selected = () if skip else rules.get(pool_id, ())
        if skip:
            print(f"corral: skipping rules on {pool_id}: {skip}", file=sys.stderr)
        model = launch.requested_model if launch.models else None
        if args.preview_prompt:
            if model is not None:
                print(f"corral: requested model {model}", file=sys.stderr)
            sys.stdout.buffer.write(render_prompt(render_rules(selected), task).encode())
            return 0
        if args.dry_run:
            ids = ", ".join(rule.id for rule in selected) or "none"
            kind = "read-only " if launch.read_only_job else ""
            model_hint = f", model {model}" if model is not None else ""
            print(f"corral: would run {kind}on {pool_id} ({effective_mode(config, request)} mode), "
                  f"harness {launch.harness or 'none'}, tier {launch.tier or 'standard'}{model_hint}, rules {ids}",
                  file=sys.stderr)
            return 0
        prompt = render_prompt(render_rules(selected), task)
        try:
            code, seconds, stderr, errors, measured = launch_once(
                launch, executables[pool_id], prompt, top, child_env(launch, top), args.timeout, lock_fd)
        except RunError as exc:
            if exc.code == EXIT_SPAWN:
                finish(attempt, "cancelled", "spawn_failure")
            else:
                finish(attempt, "failed", "timeout")
            _status(pool_id, attempt, job_id, str(exc))
            return exc.code
        except KeyboardInterrupt:
            finish(attempt, "failed", "interrupted")
            _status(pool_id, attempt, job_id, "interrupted")
            return 130
        except (OSError, ValueError):
            finish(attempt, "failed", "failed")
            _status(pool_id, attempt, job_id, "could not finish reading the launch result")
            return EXIT_SPAWN
        matches = matched_refusals(launch, code, seconds, stderr, errors)
        if matches:
            if not finish(attempt, "refused", "refused", code, refused=(launch, matches), measured=measured):
                # The Store is unusable, so neither a retry nor a next pick is possible.
                _status(pool_id, attempt, job_id, "quota refusal, not retried")
                return EXIT_REFUSED
            excluded.add(pool_id)
            if args.replay_safe and not request.pin and attempt == 1:
                _status(pool_id, attempt, job_id, "quota refusal, retrying if another pool is available")
                continue
            next_pool = pick(attempt + 1, None, write=False)
            _status(pool_id, attempt, job_id, f"quota refusal, not retried (next pick: {next_pool or 'none'})")
            return EXIT_REFUSED
        status = code if code >= 0 else 128 - code
        ending = "completed" if code == 0 else "failed"
        finish(attempt, ending, ending, status, measured=measured)
        _status(pool_id, attempt, job_id, f"exit {status}")
        return status
    return EXIT_REFUSED


def _resolve_result_file(raw: str) -> Path:
    try:
        expanded = Path(raw).expanduser()
    except RuntimeError:
        raise RunError(EXIT_NO_POOL, "could not expand --result-file") from None
    if not expanded.name or expanded.name in (".", ".."):
        raise RunError(EXIT_NO_POOL, "invalid --result-file path")
    return expanded.parent.resolve() / expanded.name


def run(args, db_path: Path, now_fn) -> int:
    try:
        if args.read_only:
            top, git_dir, repo = current_worktree(Path.cwd().resolve())
            config_path = trusted_config_path(args.config)
            refuse_paths_inside(top, {"user configuration": config_path})
            quota_file = trusted_quota_file(config_path)
            refuse_paths_inside(top, {"quota file": quota_file})
            result_file = _resolve_result_file(args.result_file) if args.result_file else None
            if result_file is not None:
                refuse_paths_inside(top, {"result file": result_file})
            config = read_only_config(load_quota_config(quota_file), args.pin)
        else:
            config_path = trusted_config_path(args.config)
            quota_file = trusted_quota_file(config_path)
            config = load_quota_config(quota_file)
            top, git_dir, repo = current_worktree(Path.cwd().resolve())
            result_file = _resolve_result_file(args.result_file) if args.result_file else None
        unknown = [name for name in args.exclude if name not in config.pools]
        if unknown or args.pin in args.exclude:
            raise RunError(EXIT_NO_POOL, "--exclude names an unknown pool" if unknown
                           else "the pinned pool is excluded")
        if repo is None:
            raise RunError(EXIT_NO_POOL, "could not identify the current worktree's origin repository")
        if args.repo and args.repo.casefold() != repo.casefold():
            raise RunError(EXIT_NO_POOL, "--repo does not match the current worktree")
        if args.prompt_file and args.prompt:
            raise RunError(EXIT_NO_POOL, "give either --prompt-file or a positional prompt")
        prompt = Path(args.prompt_file).read_bytes().decode() if args.prompt_file else " ".join(args.prompt)
        if not prompt.strip():
            raise RunError(EXIT_NO_POOL, "no prompt given")
        QuotaStore.assignment_size(args.size)
        if args.timeout is not None and not 0 < number(args.timeout):
            raise RunError(EXIT_NO_POOL, "--timeout must be positive")
        role = safe_alias(args.role) if args.role is not None else None
        context = safe_alias(args.context) if args.context is not None else None
        task_key = safe_alias(args.task_key) if args.task_key is not None else None
        model_pools = set(config.pools)
        if args.model is not None:
            model = safe_alias(args.model)
            model_pools = {pid for pid, pool in config.pools.items() if pool.launch and model in pool.launch.models}
            if args.pin and args.pin not in model_pools:
                raise RunError(EXIT_NO_POOL, f"the pinned pool does not list model {model}")
            if not model_pools:
                raise RunError(EXIT_NO_POOL, f"no pool for this job lists model {model}")
        request = Request(role=role, context=context, repo=repo, pin=args.pin)
        preview = args.dry_run or args.preview_prompt
        unlocked = preview or args.shared_worktree or args.read_only
        lock = nullcontext() if unlocked else WorktreeLock(git_dir, not args.no_wait)
        # Do not reserve against stale state while waiting for another job in this worktree.
        with lock as acquired:
            trusted = trusted_path_entries(os.environ.get("PATH", ""), top)
            executables = {}
            for pid, pool in config.pools.items():
                if (pool.launch is None or pid not in model_pools or pid in args.exclude
                        or not pool.repositories.permits(repo) or preference(config, role, pid) <= 0):
                    continue
                try:
                    executables[pid] = resolve_executable(pool.launch.argv[0], trusted, top)
                except RunError:
                    continue
            if args.pin and args.pin not in executables:
                raise RunError(EXIT_NO_POOL, "the pinned pool is not launchable or not allowed here")
            if not executables:
                raise RunError(EXIT_NO_POOL, "no launchable pool is allowed for this request")
            layers = load_run_rules("off" if args.no_rules else config.rules, top)
            rules = {}
            if layers is not None:
                for pid in executables:
                    launch = config.pools[pid].launch
                    rules[pid] = select_rules(layers, repo=repo, worktree=top, role=role,
                                              harness=launch.harness, tier=launch.tier or "standard")
            for pid in list(executables):  # RES-03: a harness that cuts long prompts gets none.
                limit = config.pools[pid].launch.max_prompt_bytes
                if limit is None:
                    continue
                size = len(_delivered(config.pools[pid].launch, rules.get(pid, ()), prompt).encode())
                if size > limit:
                    message = f"the prompt is {size} bytes, over {pid}'s max_prompt_bytes of {limit}"
                    if pid == args.pin:
                        raise RunError(EXIT_NO_POOL, message)
                    print(f"corral: skipping {pid}: {message}", file=sys.stderr)
                    del executables[pid]
            if not executables:
                raise RunError(EXIT_NO_POOL, "no launchable pool is allowed for this request")
            store = None
            if not preview or db_path.exists():
                store = QuotaStore(open_store(db_path, read_only=preview))
            lock_fd = None if acquired is None else acquired.handle.fileno()
            reserved: dict = {}
            try:
                return _delegate(args, config, request, executables, rules, store, prompt, task_key,
                                 top, lock_fd, now_fn, reserved)
            finally:
                if result_file is not None and reserved:  # RES-02: only a job that reserved a pool.
                    write_result(result_file, reserved)
    except RunError as exc:
        print(f"corral: {exc}", file=sys.stderr)
        return exc.code
    except QuotaError as exc:
        print(f"corral: {exc}", file=sys.stderr)
        return EXIT_NO_POOL
    except (OSError, ValueError, RuntimeError, sqlite3.Error):
        print("corral: could not read the prompt, configuration or local Store", file=sys.stderr)
        return EXIT_NO_POOL
    except KeyboardInterrupt:
        print("corral: interrupted", file=sys.stderr)
        return 130


def add_run_parser(commands):
    parser = commands.add_parser("run", help="Delegate one task to the pool the quota engine picks")
    parser.add_argument("--role")
    scope = parser.add_mutually_exclusive_group()
    scope.add_argument("--repo", help="owner/name; must match the current worktree")
    scope.add_argument("--context")
    parser.add_argument("--pin", help="Run on this pool (must be launchable and allowed)")
    parser.add_argument("--model", metavar="NAME", help="Run only on a pool that lists this model")
    parser.add_argument("--size", type=float, default=1.0, help="Relative job size (default 1)")
    parser.add_argument("--task-key", help="Your own label for the task, kept in the run record")
    parser.add_argument("--timeout", type=float, help="Seconds before the task is stopped")
    parser.add_argument("--replay-safe", action="store_true",
                        help="The task may run twice: retry once on a quota refusal")
    preview = parser.add_mutually_exclusive_group()
    preview.add_argument("--dry-run", action="store_true", help="Show the pick and rules; launch nothing")
    preview.add_argument("--preview-prompt", action="store_true", help="Print the prompt; launch nothing")
    parser.add_argument("--no-rules", action="store_true", help="Skip rules for this job")
    parser.add_argument("--no-wait", action="store_true",
                        help="Fail instead of waiting for another run in this worktree")
    parser.add_argument("--shared-worktree", action="store_true",
                        help="Read-only task: do not take the worktree lock")
    parser.add_argument("--read-only", action="store_true",
                        help="Run only pools' launch.read_only commands, with a minimal environment")
    parser.add_argument("--exclude", action="append", default=[], metavar="POOL",
                        help="Never run on this pool (repeatable)")
    parser.add_argument("--result-file", help="Write the final attempt's record here as JSON")
    parser.add_argument("--prompt-file")
    parser.add_argument("prompt", nargs="*")
    return parser


__all__ = ["run", "add_run_parser", "EXIT_NO_POOL", "EXIT_SPAWN", "EXIT_REFUSED", "EXIT_TIMEOUT"]
