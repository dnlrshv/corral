"""Read-only jobs and result files for ``corral quota run`` (spec 13.11).

A read-only job runs each pool's ``launch.read_only`` command instead of ``launch.argv``. The
limits on the worker's tools come from that command; Corral only makes sure that nothing else
is used, that the caller's environment stays behind, and that the worktree adds no instructions.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
from dataclasses import replace
from pathlib import Path

from corral.quota.config import LaunchConfig, QuotaConfig
from corral.quota.schema import QuotaError
from corral.rules.loader import inside_worktree

BASE_ENV = ("PATH", "HOME", "USER", "LOGNAME", "SHELL", "TMPDIR", "LANG", "TERM")
RESULT_FIELDS = (
    "job_id", "attempt", "pool", "role", "task_key", "harness", "tier", "read_only", "started_at",
    "ended_at", "end_reason", "exit_status", "requested_model", "requested_effort", "observed_model", "usage",
)


def read_only_config(config: QuotaConfig, pin: str | None) -> QuotaConfig:
    """The configuration a read-only job sees: only pools with ``launch.read_only``, each running
    that block, and repository rules off (RO-01, RO-02, RO-04)."""
    pools = {}
    for pid, pool in config.pools.items():
        block = pool.launch.read_only if pool.launch is not None else None
        launch = None if block is None else replace(
            pool.launch, argv=block.argv, env=block.env, pass_env=block.pass_env,
            output_format=block.output_format, read_only_job=True)
        pools[pid] = replace(pool, launch=launch)
    if all(pool.launch is None for pool in pools.values()):
        raise QuotaError("--read-only: no pool declares launch.read_only")
    if pin in pools and pools[pin].launch is None:
        raise QuotaError(f"--read-only: pool {pin} declares no launch.read_only")
    return replace(config, pools=pools, rules="personal" if config.rules == "all" else config.rules)


def inherited_env(launch: LaunchConfig) -> dict[str, str]:
    """The caller's variables a child starts from: all of them, or for a read-only job only the
    basic ones and those named in ``read_only.pass_env`` (RO-03)."""
    if not launch.read_only_job:
        return dict(os.environ)
    return {name: value for name, value in os.environ.items()
            if name in BASE_ENV or name.startswith("LC_") or name in launch.pass_env}


def refuse_paths_inside(worktree: Path, paths: dict[str, Path]) -> None:
    """RO-07: a hostile worktree must not supply Corral's own configuration or receive its result.
    ``paths`` are resolved."""
    for what, path in paths.items():
        if inside_worktree(path, worktree):
            raise QuotaError(f"--read-only: the {what} is inside the worktree")


def write_result(path: Path, row: dict) -> None:
    """RES-02: the final attempt as one JSON object, private, replacing any old file in one step."""
    temporary = None
    try:
        handle, temporary = tempfile.mkstemp(prefix=".corral-result-", dir=path.parent)
        with os.fdopen(handle, "w") as out:
            json.dump({key: row.get(key) for key in RESULT_FIELDS}, out)
            out.write("\n")
        os.replace(temporary, path)
        temporary = None
    except OSError:
        if temporary is not None:
            try:
                Path(temporary).unlink(missing_ok=True)
            except OSError:
                pass
        print("corral: warning: could not write the result file", file=sys.stderr)


__all__ = ["read_only_config", "inherited_env", "refuse_paths_inside", "write_result", "RESULT_FIELDS"]
