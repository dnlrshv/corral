"""Read-only jobs, ``--exclude``, ``--result-file`` and ``max_prompt_bytes`` (spec section 13.11)."""

# ruff: noqa: F811

import json
import os
import sqlite3
import subprocess
import sys
import time
from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path

import pytest

from corral.cli import main as corral_main
from corral.execution.store import Store
from corral.quota.engine import EngineParams

from .test_quota_engine import NOW
from .test_quota_run import FAKE, env, launches, run_cli, store, trusted_tmp_path  # noqa: F401
from .test_quota_run_output import CLAUDE, LIMIT, claude, encode
from .test_quota_run_rules import rule, write

TASK = "review the change"


def launch(pool, *, read_only=True, block=None, **options):
    """A launch whose normal and read-only commands differ by a flag the fake logs."""
    value = {"argv": [f"fake-{pool}", "--normal"], "refusal_patterns": ["usage limit"],
             "early_exit_seconds": 1, **options}
    if read_only:
        value["read_only"] = {"argv": [f"fake-{pool}", "--read-only"],
                              "pass_env": ["FAKE_LOG", f"FAKE_{pool.upper()}"], **(block or {})}
    return json.dumps(value)


def add_pool(env, pool, launch_text):
    script = env["bin"] / f"fake-{pool}"
    script.write_text(FAKE.format(python=sys.executable, pool=pool, upper=pool.upper()))
    script.chmod(0o755)
    return f"""  {pool}:
    account: a
    kind: subscription
    constraints: [a:weekly]
    collector: {{type: manual}}
    launch: {launch_text}
"""


def nothing_reserved(env):
    return not env["state"].exists() or store(env).assignments() == []


# ----------------------------------------------------------------------------- RO-01


def test_only_pools_with_a_read_only_block_are_candidates(env, capsys):
    """RO-01: without a launch.read_only block a pool is no candidate, also for a pin."""
    env["configure"](alpha_launch=launch("alpha"), beta_launch=launch("beta", read_only=False))
    for _ in range(4):
        assert run_cli(env, "--read-only", "--", TASK) == 0
    assert {call["pool"] for call in launches(env)} == {"alpha"}
    capsys.readouterr()
    assert run_cli(env, "--read-only", "--pin", "beta", "--", TASK) == 75
    assert "beta declares no launch.read_only" in capsys.readouterr().err
    assert len(store(env).assignments()) == 4


def test_no_read_only_pool_exits_before_reserving(env, capsys):
    """RO-01: with no read-only pool left, run exits 75 before reserving and says why."""
    assert run_cli(env, "--read-only", "--", TASK) == 75
    assert "no pool declares launch.read_only" in capsys.readouterr().err
    assert nothing_reserved(env) and launches(env) == []


def test_role_and_repository_checks_still_apply(env):
    """RO-01: role preferences and repository policies still exclude read-only pools."""
    env["configure"](alpha_launch=launch("alpha"), beta_launch=launch("beta"),
                     extra_pools="role_preferences: {review: {alpha: 0}}\n")
    assert run_cli(env, "--read-only", "--role", "review", "--pin", "alpha", "--", TASK) == 75
    path = env["config"]
    path.write_text(path.read_text().replace(
        "    account: b\n", "    account: b\n    repositories: {deny: ['owner-x/*']}\n"))
    assert run_cli(env, "--read-only", "--role", "review", "--", TASK) == 75
    assert nothing_reserved(env) and launches(env) == []


def test_retry_pick_respects_read_only_and_exclude(env, monkeypatch, tmp_path):
    """RO-01, RES-01, RES-02: a retry never moves to a pool without read_only or an excluded one."""
    gamma = add_pool(env, "gamma", launch("gamma"))
    env["configure"](alpha_launch=launch("alpha"), beta_launch=launch("beta", read_only=False),
                     extra_pools=gamma)
    monkeypatch.setenv("FAKE_ALPHA", "refuse")
    result = tmp_path / "result.json"
    code = run_cli(env, "--read-only", "--replay-safe", "--exclude", "gamma",
                   "--result-file", str(result), "--", TASK)
    assert code == 77 and [call["pool"] for call in launches(env)] == ["alpha"]
    row = json.loads(result.read_text())
    assert (row["pool"], row["attempt"], row["end_reason"]) == ("alpha", 1, "refused")
    # Without the exclusion the other read-only pool takes the job.
    assert run_cli(env, "--read-only", "--replay-safe", "--", TASK) == 0
    assert launches(env)[-1]["pool"] == "gamma"


# ----------------------------------------------------------------------------- RO-02


def test_read_only_argv_replaces_the_normal_command(env):
    """RO-02: a read-only job runs read_only.argv with its own executable; a normal job still runs launch.argv."""
    ro_script = env["bin"] / "fake-alpha-ro"
    ro_script.write_text(FAKE.format(python=sys.executable, pool="alpha-ro", upper="ALPHA"))
    ro_script.chmod(0o755)
    env["configure"](alpha_launch=launch("alpha", block={"argv": ["fake-alpha-ro", "--read-only"]}))
    assert run_cli(env, "--read-only", "--pin", "alpha", "--", TASK) == 0
    assert run_cli(env, "--pin", "alpha", "--", TASK) == 0
    assert [(call["pool"], call["argv"]) for call in launches(env)] == [
        ("alpha-ro", ["--read-only"]), ("alpha", ["--normal"])]


def test_read_only_argv_follows_the_trust_rules(env, monkeypatch):
    """RO-02: an executable found only inside the worktree is not trusted."""
    local = env["repo"] / "bin"
    local.mkdir()
    shim = local / "fake-local"
    shim.write_text("#!/bin/sh\necho unexpected\n")
    shim.chmod(0o755)
    monkeypatch.setenv("PATH", f"{local}{os.pathsep}{os.environ['PATH']}")
    env["configure"](alpha_launch=launch("alpha", block={"argv": ["fake-local"]}))
    assert run_cli(env, "--read-only", "--pin", "alpha", "--", TASK) == 75
    assert nothing_reserved(env)


@pytest.mark.parametrize("where, code", [("read_only", 77), ("launch", 1)])
def test_refusals_follow_the_read_only_output_format(env, where, code):
    """RO-02: quota refusals in JSON output are read with read_only.output_format."""
    sample = env["tmp"] / "sample"
    sample.write_bytes(encode(claude(is_error=True, result=LIMIT)))
    script = env["bin"] / "fake-alpha"
    script.write_text(f"#!{sys.executable}\nimport sys\nfrom pathlib import Path\nsys.stdin.buffer.read()\n"
                      f"sys.stdout.buffer.write(Path({str(sample)!r}).read_bytes())\nsys.exit(1)\n")
    block, options = ({"output_format": CLAUDE}, {}) if where == "read_only" else ({}, {"output_format": CLAUDE})
    env["configure"](alpha_launch=launch("alpha", block=block, refusal_patterns=[LIMIT], **options))
    assert run_cli(env, "--read-only", "--pin", "alpha", "--", TASK) == code


# ----------------------------------------------------------------------------- RO-03


def test_child_environment_is_exactly_the_listed_variables(env, monkeypatch):
    """RO-03: only the basic variables, read_only.env and read_only.pass_env reach the child;
    launch.env and launch.pass_env do not, strip_env still applies and PATH is trusted."""
    dump = env["tmp"] / "child-env.json"
    script = env["bin"] / "fake-env"
    script.write_text(f"#!{sys.executable}\nimport json, os, sys\n"
                      f"open({str(dump)!r}, 'w').write(json.dumps(dict(os.environ)))\n")
    script.chmod(0o755)
    writable = env["tmp"] / "writable"
    writable.mkdir(mode=0o777)
    writable.chmod(0o777)
    for name, value in {"CALLER_NORMAL": "n", "CALLER_READ": "r", "CALLER_OTHER": "o",
                        "LC_ALL": "C.UTF-8", "LANG": "C.UTF-8", "TERM": "dumb"}.items():
        monkeypatch.setenv(name, value)
    env["configure"](alpha_launch=json.dumps({
        "argv": ["fake-env"], "env": {"NORMAL_SET": "n"}, "pass_env": ["CALLER_NORMAL"],
        "strip_env": ["STRIPPED_SET"],
        "read_only": {"argv": ["fake-env"], "pass_env": ["CALLER_READ"], "env": {
            "READ_SET": "r", "STRIPPED_SET": "s", "ANTHROPIC_API_KEY": "fake-placeholder",
            "PATH": f"{writable}{os.pathsep}{env['bin']}"}}}))
    assert run_cli(env, "--read-only", "--pin", "alpha", "--", TASK) == 0
    child = json.loads(dump.read_text())
    child.pop("__CF_USER_TEXT_ENCODING", None)  # macOS adds this to every process it starts.
    basic = ("HOME", "USER", "LOGNAME", "SHELL", "TMPDIR", "LANG", "TERM")
    expected = {name: value for name, value in os.environ.items()
                if name in basic or name.startswith("LC_")}
    expected |= {"CALLER_READ": "r", "READ_SET": "r", "PATH": str(env["bin"].resolve())}
    assert child == expected


# ----------------------------------------------------------------------------- RO-04


@pytest.mark.parametrize("repository", ["rules", "malformed", "missing-rules-file"])
def test_repository_configuration_has_no_effect(env, monkeypatch, repository):
    """RO-04: with rules: all, a read-only job sends personal rules only and opens no repository file."""
    overlay = env["tmp"] / "overlay.yaml"
    monkeypatch.setenv("CORRAL_OVERLAY_FILE", str(overlay))
    write(overlay, rule("personal.check", "Personal text."))
    rules_file = env["repo"] / "rules.yaml"
    if repository == "rules":
        write(rules_file, rule("repo.check", "Repository text."))
        (env["repo"] / "corral.yaml").write_text("executor_brief: {rules_file: rules.yaml}\n")
    elif repository == "malformed":
        (env["repo"] / "corral.yaml").write_text("[")
    else:
        (env["repo"] / "corral.yaml").write_text("executor_brief: {rules_file: missing.yaml}\n")
    env["configure"](alpha_launch=launch("alpha", harness="tool-a"),
                     beta_launch=launch("beta", harness="tool-b"), extra_pools="run: {rules: all}\n")
    assert run_cli(env, "--read-only", "--pin", "alpha", "--", TASK) == 0
    assert run_cli(env, "--read-only", "--no-rules", "--pin", "alpha", "--", TASK) == 0
    first, second = (call["stdin"] for call in launches(env))
    assert "Personal text." in first and "Repository" not in first and first.endswith(TASK)
    assert second == TASK
    assert run_cli(env, "--pin", "alpha", "--", TASK) == (0 if repository == "rules" else 75)
    if repository == "rules":  # The same file does reach an ordinary job.
        assert "Repository text." in launches(env)[-1]["stdin"]


# ----------------------------------------------------------------------------- RO-05, RO-06


def test_read_only_job_does_not_take_the_worktree_lock(env):
    """RO-05: a read-only job without --no-wait finishes while another process holds the worktree lock."""
    env["configure"](alpha_launch=launch("alpha"))
    lock_path = env["repo"] / ".git" / "corral-run.lock"
    ready = env["tmp"] / "lock-ready"
    holder = subprocess.Popen([
        sys.executable, "-c",
        "import fcntl, sys, time; from pathlib import Path; "
        "f = open(sys.argv[1], 'a+'); fcntl.flock(f, fcntl.LOCK_EX); "
        "Path(sys.argv[2]).touch(); time.sleep(30)",
        str(lock_path), str(ready),
    ])
    try:
        deadline = time.monotonic() + 10
        while not ready.exists():
            assert holder.poll() is None and time.monotonic() < deadline
            time.sleep(0.02)
        assert run_cli(env, "--no-wait", "--pin", "alpha", "--", TASK) == 75
        ro = subprocess.run(
            [sys.executable, "-m", "corral.cli", "quota", "--state", str(env["state"]),
             "run", "--read-only", "--pin", "alpha", "--", TASK],
            cwd=env["repo"], timeout=10,
        )
        assert ro.returncode == 0
        assert holder.poll() is None
    finally:
        holder.kill()
        holder.wait()


def test_record_and_dry_run_show_read_only(env, capsys):
    """RO-06: the run record holds read_only: true and --dry-run says the job is read-only."""
    env["configure"](alpha_launch=launch("alpha"))
    assert run_cli(env, "--read-only", "--dry-run", "--pin", "alpha", "--", TASK) == 0
    assert "would run read-only on alpha" in capsys.readouterr().err
    assert run_cli(env, "--read-only", "--pin", "alpha", "--", TASK) == 0
    assert run_cli(env, "--pin", "alpha", "--", TASK) == 0
    assert sorted(row["read_only"] for row in store(env).runs()) == [False, True]


# ----------------------------------------------------------------------------- RO-07


@pytest.mark.parametrize("inside", ["user configuration", "quota file", "result file", "result symlink"])
def test_paths_inside_the_worktree_are_refused(env, capsys, inside):
    """RO-07: malformed configuration/quota inside, or result file/symlink inside, exits 75 before reserving."""
    env["configure"](alpha_launch=launch("alpha"))
    user_config = env["config"].with_name("corral.yaml")
    args = ["quota", "--state", str(env["state"])]
    result = env["tmp"] / "result.json"
    outside = env["tmp"] / "outside.json"
    if inside == "user configuration":
        moved = env["repo"] / "corral-user.yaml"
        moved.write_text("[")
        moved.chmod(0o600)
        args += ["--config", str(moved)]
    elif inside == "quota file":
        moved = env["repo"] / "quota.yaml"
        moved.write_text("[")
        moved.chmod(0o600)
        user_config.write_text(f"quota_file: {moved}\n")
    elif inside == "result symlink":
        outside.write_text("keep")
        result = env["repo"] / "result-link.json"
        result.symlink_to(outside)
    else:
        result = env["repo"] / "result.json"
    what = "result file" if inside == "result symlink" else inside
    code = corral_main([*args, "run", "--read-only", "--result-file", str(result), "--", TASK])
    assert code == 75 and f"the {what} is inside the worktree" in capsys.readouterr().err
    assert nothing_reserved(env) and launches(env) == []
    if inside == "result symlink":
        assert result.is_symlink() and outside.read_text() == "keep"
    elif inside == "result file":
        assert not result.exists()


def test_case_insensitive_worktree_spelling_is_refused(env, capsys):
    """RO-07: on a case-insensitive filesystem, an upper-case spelling of the worktree is refused."""
    upper_repo = Path(str(env["repo"]).upper())
    if str(upper_repo) == str(env["repo"]) or not (upper_repo.exists() and os.path.samefile(upper_repo, env["repo"])):
        pytest.skip("filesystem is case-sensitive")
    env["configure"](alpha_launch=launch("alpha"))
    result = upper_repo / "result.json"
    assert run_cli(env, "--read-only", "--result-file", str(result), "--", TASK) == 75
    assert "the result file is inside the worktree" in capsys.readouterr().err
    moved = upper_repo / "corral-user.yaml"
    moved.write_text("[")
    moved.chmod(0o600)
    code = corral_main(["quota", "--state", str(env["state"]), "--config", str(moved),
                        "run", "--read-only", "--", TASK])
    assert code == 75 and "the user configuration is inside the worktree" in capsys.readouterr().err
    assert nothing_reserved(env) and launches(env) == [] and not result.exists()


# ----------------------------------------------------------------------------- RES-01


def test_exclude_removes_pools_for_any_job(env, capsys):
    """RES-01: --exclude removes a pool; an unknown name or an excluded pin exits 75."""
    for _ in range(3):
        assert run_cli(env, "--exclude", "alpha", "--", TASK) == 0
    assert {call["pool"] for call in launches(env)} == {"beta"}
    assert run_cli(env, "--exclude", "alpha", "--exclude", "beta", "--", TASK) == 75
    assert run_cli(env, "--exclude", "nonexistent", "--", TASK) == 75
    assert "unknown pool" in capsys.readouterr().err
    assert run_cli(env, "--exclude", "alpha", "--pin", "alpha", "--", TASK) == 75
    assert "excluded" in capsys.readouterr().err
    assert len(store(env).assignments()) == 3


# ----------------------------------------------------------------------------- RES-02


@pytest.mark.parametrize("mode, args, code, reason, exit_status", [
    ("ok", (), 0, "completed", 0),
    ("refuse", (), 77, "refused", 2),
    ("stall", ("--timeout", "0.2"), 78, "timeout", None),
    ("spawn", (), 76, "spawn_failure", None),
    ("interrupt", (), 130, "interrupted", None),
])
def test_result_file_after_each_ending(env, monkeypatch, mode, args, code, reason, exit_status):
    """RES-02: a private result file with the listed fields replaces any old one after every ending."""
    env["configure"](alpha_launch=launch("alpha", harness="tool-a", requested_model="model-a"))
    monkeypatch.setenv("FAKE_ALPHA", mode)
    if mode == "spawn":
        (env["bin"] / "fake-alpha").write_text("#!/nonexistent/interpreter\n")
    if mode == "interrupt":
        def interrupted(*_args):
            raise KeyboardInterrupt
        monkeypatch.setattr("corral.quota.run.launch_once", interrupted)
    result = env["tmp"] / "result.json"
    result.write_text("old")
    result.chmod(0o644)
    old_link = env["tmp"] / "old-link.json"
    os.link(result, old_link)
    assert run_cli(env, "--read-only", "--pin", "alpha", "--role", "review", "--task-key", "change-1",
                   "--result-file", str(result), *args, "--", TASK) == code
    row = json.loads(result.read_text())
    (record,) = store(env).runs()
    expected_fields = (
        "job_id", "attempt", "pool", "role", "task_key", "harness", "tier", "read_only",
        "started_at", "ended_at", "end_reason", "exit_status", "requested_model",
        "requested_effort", "observed_model", "usage",
    )
    assert tuple(row) == expected_fields and result.stat().st_mode & 0o777 == 0o600
    assert old_link.read_text() == "old" and result.stat().st_ino != old_link.stat().st_ino
    assert row == {key: record[key] for key in expected_fields}
    assert (row["end_reason"], row["exit_status"], row["read_only"]) == (reason, exit_status, True)
    assert (row["pool"], row["role"], row["task_key"], row["harness"]) == ("alpha", "review", "change-1", "tool-a")
    assert [path.name for path in result.parent.iterdir() if path.name.startswith(".corral-result")] == []


def test_result_file_after_replay_safe_retry(env, monkeypatch):
    """RES-02: after a successful --replay-safe retry the result says attempt 2 and the second pool."""
    env["configure"](alpha_launch=launch("alpha"), beta_launch=launch("beta"))
    store(env).reserve({"beta": 1}, job_id="previous", attempt=1, size=5, role=None,
                       at=NOW - timedelta(minutes=1), context="personal", params=EngineParams())
    monkeypatch.setenv("FAKE_ALPHA", "refuse")
    result = env["tmp"] / "result.json"
    assert run_cli(env, "--read-only", "--replay-safe", "--result-file", str(result), "--", TASK) == 0
    assert [call["pool"] for call in launches(env)] == ["alpha", "beta"]
    row = json.loads(result.read_text())
    assert (row["attempt"], row["pool"], row["end_reason"], row["exit_status"]) == (2, "beta", "completed", 0)


def test_failed_reservation_commit_writes_no_result(env, monkeypatch):
    """RES-02: a failed reservation commit writes no result, and on retry keeps attempt 1."""
    env["configure"](alpha_launch=launch("alpha"), beta_launch=launch("beta"))
    real_transaction = Store.transaction
    fail_on: set[int] = {1}
    writes = 0

    @contextmanager
    def fail_on_write(self):
        nonlocal writes
        with real_transaction(self) as db:
            yield db
            if db.total_changes > 0:
                writes += 1
                if writes in fail_on:
                    raise sqlite3.OperationalError("commit failed")

    monkeypatch.setattr(Store, "transaction", fail_on_write)
    result = env["tmp"] / "result.json"
    assert run_cli(env, "--read-only", "--result-file", str(result), "--", TASK) == 75
    assert nothing_reserved(env) and launches(env) == [] and not result.exists()
    writes, fail_on = 0, {3}
    monkeypatch.setenv("FAKE_ALPHA", "refuse")
    assert run_cli(env, "--read-only", "--replay-safe", "--result-file", str(result), "--", TASK) == 75
    row = json.loads(result.read_text())
    assert (row["attempt"], row["pool"], row["end_reason"]) == (1, "alpha", "refused")


def test_unknown_tilde_user_in_result_file_exits_75(env):
    """RES-02: an unknown ~user in --result-file exits 75 before reserving."""
    assert run_cli(env, "--result-file", "~no-such-corral-user-xyz/result.json", "--", TASK) == 75
    assert nothing_reserved(env) and launches(env) == []


@pytest.mark.parametrize("args", [("--dry-run",), ("--pin", "nonexistent"), ("--size", "0")])
def test_no_result_file_without_a_reservation(env, args):
    """RES-02: a job that reserved nothing writes no result file."""
    result = env["tmp"] / "result.json"
    assert run_cli(env, "--result-file", str(result), *args, "--", TASK) in (0, 75)
    assert not result.exists()


def test_failed_result_write_keeps_the_status(env, capsys):
    """RES-02: a result file that cannot be written gives a warning and the same exit status."""
    result = env["tmp"] / "missing-dir" / "result.json"
    assert run_cli(env, "--pin", "alpha", "--result-file", str(result), "--", TASK) == 0
    assert "could not write the result file" in capsys.readouterr().err


# ----------------------------------------------------------------------------- RES-03


def test_prompt_larger_than_the_limit_skips_the_pool(env, capsys):
    """RES-03: a prompt over max_prompt_bytes (UTF-8 bytes) is never sent to that pool."""
    env["configure"](alpha_launch=launch("alpha", max_prompt_bytes=10))
    assert run_cli(env, "--pin", "alpha", "--", "é" * 5) == 0       # 10 bytes fit
    capsys.readouterr()
    assert run_cli(env, "--pin", "alpha", "--", "é" * 6) == 75      # 6 characters, 12 bytes
    err = capsys.readouterr().err
    assert "12 bytes" in err and "max_prompt_bytes of 10" in err
    for _ in range(3):
        assert run_cli(env, "--", "é" * 6) == 0
    assert [call["pool"] for call in launches(env)] == ["alpha", "beta", "beta", "beta"]
    assert run_cli(env, "--read-only", "--", "é" * 6) == 75         # beta has no read-only launch


def test_prompt_limit_counts_the_rules(env, monkeypatch):
    """RES-03: the limit applies to the delivered prompt, rules included."""
    overlay = env["tmp"] / "overlay.yaml"
    monkeypatch.setenv("CORRAL_OVERLAY_FILE", str(overlay))
    write(overlay, rule("personal.check", "Personal text."))
    env["configure"](alpha_launch=launch("alpha", harness="tool-a", max_prompt_bytes=len(TASK) + 10),
                     extra_pools="run: {rules: personal}\n")
    assert run_cli(env, "--pin", "alpha", "--", TASK) == 75
    assert run_cli(env, "--pin", "alpha", "--no-rules", "--", TASK) == 0


@pytest.mark.parametrize("bad", ["max_prompt_bytes: 0", "max_prompt_bytes: 1.5",
                                 "read_only: {env: {}}", "read_only: {argv: [x], refusal_patterns: []}"])
def test_invalid_keys_are_refused(env, bad):
    """RO-02, RES-03: malformed read_only blocks and limits make the configuration invalid."""
    env["configure"](alpha_launch=f"{{argv: [fake-alpha], {bad}}}")
    assert run_cli(env, "--pin", "beta", "--", TASK) == 75
    assert launches(env) == []
