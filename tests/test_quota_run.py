"""Pooled mode and ``corral quota run`` (docs/quota-routing.md section 13)."""

from __future__ import annotations

import fcntl
import json
import os
import subprocess
import sys
import threading
from datetime import timedelta
from pathlib import Path

import pytest

from corral.cli import main as corral_main
from corral.execution.store import Store
from corral.quota.engine import EngineParams, Request, allocate
from corral.quota.schema import QuotaError
from corral.quota.store import QuotaStore

sys.path.insert(0, str(Path(__file__).parent))
from test_quota_engine import NOW, linear, states_for, write_config  # noqa: E402

FAKE = """#!{python}
import json, os, sys, time
log = os.environ["FAKE_LOG"]
data = sys.stdin.read() if not sys.stdin.isatty() else ""
with open(log, "a") as out:
    out.write(json.dumps({{"pool": "{pool}", "argv": sys.argv[1:], "stdin": data,
                          "cwd": os.getcwd(), "path": os.environ.get("PATH", ""),
                          "anthropic": os.environ.get("ANTHROPIC_API_KEY"),
                          "config_dir": os.environ.get("CLAUDE_CONFIG_DIR")}}) + "\\n")
mode = os.environ.get("FAKE_{upper}", "ok")
if mode == "refuse":
    print("Error: usage limit reached", file=sys.stderr); sys.exit(2)
if mode == "late":
    time.sleep(1.5); print("usage limit reached", file=sys.stderr); sys.exit(2)
if mode == "stdout":
    print("usage limit reached"); sys.exit(2)
if mode == "fail":
    sys.exit(5)
print("done")
"""


@pytest.fixture
def env(tmp_path, monkeypatch):
    """A git worktree, trusted fake CLIs, user config under XDG and a state dir."""
    bin_dir = tmp_path / "trusted-bin"
    bin_dir.mkdir(mode=0o755)
    for pool in ("alpha", "beta"):
        script = bin_dir / f"fake-{pool}"
        script.write_text(FAKE.format(python=sys.executable, pool=pool, upper=pool.upper()))
        script.chmod(0o755)
    repo = tmp_path / "work"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "remote", "add", "origin",
                    "git@example.com:owner-x/app.git"], check=True)
    config_dir = tmp_path / "xdg" / "corral"
    config_dir.mkdir(parents=True)
    (config_dir / "corral.yaml").write_text("quota_file: quota.yaml\n")
    log = tmp_path / "launch.log"
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.setenv("FAKE_LOG", str(log))
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "should-be-stripped")
    monkeypatch.chdir(repo)
    from corral.quota import cli as quota_cli
    monkeypatch.setattr(quota_cli, "utc_now", lambda: NOW)

    def configure(extra_pools: str = "", mode: str = "pooled", alpha_launch: str | None = None,
                  beta_launch: str | None = None) -> None:
        alpha = alpha_launch or ("{argv: [fake-alpha], env: {CLAUDE_CONFIG_DIR: '~/.alt'}, "
                                 "refusal_patterns: ['usage limit'], early_exit_seconds: 1}")
        beta = beta_launch or "{argv: [fake-beta], refusal_patterns: ['usage limit'], early_exit_seconds: 1}"
        text = f"""schema_version: 1
mode: {mode}
default_context: personal
accounts:
  a: {{home_contexts: [personal]}}
  b: {{home_contexts: [org]}}
pools:
  alpha:
    account: a
    kind: subscription
    constraints: [a:weekly]
    collector: {{type: manual}}
    launch: {alpha}
  beta:
    account: b
    kind: subscription
    constraints: [b:weekly]
    collector: {{type: manual}}
    launch: {beta}
{extra_pools}"""
        path = config_dir / "quota.yaml"
        path.write_text(text)
        path.chmod(0o600)

    configure()
    state = tmp_path / "state"
    return {"repo": repo, "log": log, "configure": configure, "state": state,
            "config": config_dir / "quota.yaml", "bin": bin_dir, "tmp": tmp_path}


def run_cli(env, *args):
    return corral_main(["quota", "--state", str(env["state"]), "run", *args])


def launches(env):
    return [json.loads(line) for line in env["log"].read_text().splitlines()] if env["log"].exists() else []


def store(env):
    return QuotaStore(Store(env["state"] / "controller.sqlite"))


# ----------------------------------------------------------------------------- pooled mode


def test_pooled_mode_has_no_borrowing_and_separated_is_unchanged(tmp_path):
    pools = {"personal": {"account": "pers", "constraints": ["pers:weekly"]},
             "org": {"account": "org", "constraints": ["org:weekly"]}}
    histories = {"personal": linear("personal", "pers:weekly", 50.0, 0.5, 100, 10080),
                 "org": linear("org", "org:weekly", 50.0, 0.5, 100, 10080)}
    config = write_config(tmp_path, pools, accounts={"pers": ["personal"], "org": ["org"]})
    states, params = states_for(config, histories)
    separated = allocate(config, states, NOW, params, Request(context="personal"))
    assert "org" in separated.borrowing and separated.raw.get("org", 0) == 0
    config = write_config(tmp_path, pools, accounts={"pers": ["personal"], "org": ["org"]},
                          extra="mode: pooled\n")
    states, params = states_for(config, histories)
    pooled = allocate(config, states, NOW, params, Request(context="personal"))
    assert pooled.mode == "pooled" and not pooled.borrowing
    assert pooled.raw == pytest.approx({"personal": 0.5, "org": 0.5})


def test_repository_exception_beats_global_mode_and_context(tmp_path):
    pools = {"personal": {"account": "pers", "constraints": ["pers:weekly"]},
             "org": {"account": "org", "constraints": ["org:weekly"]}}
    histories = {"personal": linear("personal", "pers:weekly", 50.0, 0.5, 100, 10080),
                 "org": linear("org", "org:weekly", 50.0, 0.5, 100, 10080)}
    config = write_config(tmp_path, pools, accounts={"pers": ["personal"], "org": ["org"]},
                          extra="mode: pooled\n")
    path = tmp_path / "quota.yaml"
    path.write_text(path.read_text().replace(
        "accounts:", "contexts:\n  mode_by_repository: {example-org/app: separated}\naccounts:", 1))
    from corral.quota.config import load_quota_config
    config = load_quota_config(path)
    states, params = states_for(config, histories)
    result = allocate(config, states, NOW, params,
                      Request(context="personal", repo="example-org/app"))
    assert result.mode == "separated" and "org" in result.borrowing


def test_repository_policy_excludes_pools_before_ranking(tmp_path):
    pools = {"a": {"account": "a", "constraints": ["a:weekly"]},
             "b": {"account": "b", "constraints": ["b:weekly"]}}
    config = write_config(tmp_path, pools)
    path = tmp_path / "quota.yaml"
    path.write_text(path.read_text().replace(
        "    constraints: [b:weekly]\n", "    constraints: [b:weekly]\n    repositories: {deny: ['example-org/*']}\n"))
    from corral.quota.config import load_quota_config
    config = load_quota_config(path)
    histories = {pid: linear(pid, f"{pid}:weekly", 50.0, 0.5, 100, 10080) for pid in pools}
    states, params = states_for(config, histories)
    assert allocate(config, states, NOW, params, Request(repo="example-org/app")).raw == {"a": 1.0}
    assert set(allocate(config, states, NOW, params, Request(repo="me/tool")).raw) == {"a", "b"}


def test_prompt_in_argv_requires_opt_in(tmp_path):
    write_config(tmp_path, {"a": {"account": "a", "constraints": ["a:weekly"]}})
    path = tmp_path / "quota.yaml"
    path.write_text(path.read_text().replace(
        "    collector: {type: manual}\n", "    collector: {type: manual}\n    launch: {argv: [x, '{prompt}']}\n", 1))
    from corral.quota.config import load_quota_config
    with pytest.raises(QuotaError):
        load_quota_config(path)


# ----------------------------------------------------------------------------- reservations


def test_reservations_follow_targets_sequentially_and_concurrently(tmp_path):
    params = EngineParams()
    targets = {"a": 0.6, "b": 0.4}
    sequential = QuotaStore(Store(tmp_path / "seq.sqlite"))
    picks = [sequential.reserve(targets, job_id=f"j{i}", attempt=1, size=1, role=None, context="c",
                                at=NOW + timedelta(seconds=i), params=params) for i in range(10)]
    assert abs(picks.count("a") - 6) <= 1
    shared = QuotaStore(Store(tmp_path / "par.sqlite"))
    results = []

    def worker(i):
        results.append(shared.reserve(targets, job_id=f"p{i}", attempt=1, size=1, role=None,
                                      context="c", at=NOW, params=params))

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert abs(results.count("a") - round(0.6 * 8)) <= 1
    assert sequential.reserve(targets, job_id="dry", attempt=1, size=1, role=None, context="c",
                              at=NOW, params=params, write=False) in targets
    assert len(sequential.assignments()) == 10                # the dry pick wrote nothing


# ----------------------------------------------------------------------------- run


def test_run_launches_with_stdin_prompt_stripped_env_and_trusted_path(env, capsys):
    assert run_cli(env, "--pin", "alpha", "--", "write", "the", "report") == 0
    (call,) = launches(env)
    assert call["stdin"] == "write the report" and call["argv"] == []
    assert call["anthropic"] is None                          # stripped credential variable
    assert call["config_dir"].endswith("/.alt")               # the pool's login selection
    assert str(env["repo"]) not in call["path"]
    assert Path(call["cwd"]).resolve() == env["repo"].resolve()
    statuses = [row.get("status") for row in store(env).assignments()]
    assert statuses == ["completed"]
    assert "ran on alpha" in capsys.readouterr().err


def test_run_spreads_work_and_passes_exit_status(env, monkeypatch):
    for _ in range(6):
        assert run_cli(env, "--", "task") == 0
    pools = [call["pool"] for call in launches(env)]
    assert set(pools) == {"alpha", "beta"}
    monkeypatch.setenv("FAKE_ALPHA", "fail")
    assert run_cli(env, "--pin", "alpha", "--", "task") == 5   # the task's own failure passes through


def test_early_refusal_cools_down_without_retry_unless_replay_safe(env, monkeypatch, capsys):
    monkeypatch.setenv("FAKE_ALPHA", "refuse")
    assert run_cli(env, "--pin", "alpha", "--", "task") == 77
    assert store(env).cooldowns("alpha") and len(launches(env)) == 1
    assert "not retried" in capsys.readouterr().err
    # The cooled-down pool is blocked, so an unpinned run goes to beta.
    assert run_cli(env, "--", "task") == 0
    assert launches(env)[-1]["pool"] == "beta"


def test_replay_safe_retries_once_on_the_next_pool(env, monkeypatch):
    monkeypatch.setenv("FAKE_ALPHA", "refuse")
    monkeypatch.setenv("FAKE_BETA", "refuse")
    env["configure"](beta_launch="{argv: [fake-beta], refusal_patterns: ['nomatch'], early_exit_seconds: 1}")
    # Force the first pick to alpha by giving beta history; then alpha refuses -> retry on beta.
    store(env).append_assignment("beta", 5, NOW - timedelta(minutes=1), context="personal")
    code = run_cli(env, "--replay-safe", "--", "task")
    calls = [call["pool"] for call in launches(env)]
    assert calls == ["alpha", "beta"] and code == 2           # beta's (unclassified) failure


def test_late_or_stdout_refusals_are_plain_failures(env, monkeypatch):
    monkeypatch.setenv("FAKE_ALPHA", "late")
    assert run_cli(env, "--pin", "alpha", "--", "task") == 2
    monkeypatch.setenv("FAKE_ALPHA", "stdout")
    assert run_cli(env, "--pin", "alpha", "--", "task") == 2
    assert store(env).cooldowns("alpha") == []


def test_dry_run_launches_nothing(env, capsys):
    assert run_cli(env, "--dry-run", "--", "task") == 0
    assert launches(env) == [] and store(env).assignments() == []
    assert "would run on" in capsys.readouterr().err


def test_untrusted_configuration_is_refused(env, monkeypatch):
    env["config"].chmod(0o664)
    assert run_cli(env, "--", "task") == 75
    env["config"].chmod(0o600)
    monkeypatch.delenv("XDG_CONFIG_HOME")
    monkeypatch.setenv("HOME", str(env["tmp"] / "nohome"))
    assert run_cli(env, "--", "task") == 75                   # no user config: never discovered


def test_executable_inside_the_worktree_is_not_trusted(env, monkeypatch):
    local = env["repo"] / "bin"
    local.mkdir()
    shim = local / "fake-gamma"
    shim.write_text("#!/bin/sh\necho pwned\n")
    shim.chmod(0o755)
    monkeypatch.setenv("PATH", f"{local}{os.pathsep}{os.environ['PATH']}")
    env["configure"](alpha_launch="{argv: [fake-gamma]}", beta_launch="{argv: [fake-gamma]}")
    assert run_cli(env, "--", "task") == 75
    assert launches(env) == []


def test_pin_must_be_eligible(env):
    env["configure"](extra_pools="role_preferences: {ui: {beta: 0}}\n")
    assert run_cli(env, "--role", "ui", "--pin", "beta", "--", "task") == 75
    assert launches(env) == []


def test_outside_a_worktree_and_repo_mismatch_are_refused(env, monkeypatch):
    assert run_cli(env, "--repo", "someone/else", "--", "task") == 75
    outside = env["tmp"] / "plain"
    outside.mkdir()
    monkeypatch.chdir(outside)
    assert run_cli(env, "--", "task") == 75


def test_worktree_lock_serialises_runs(env):
    git_dir = env["repo"] / ".git"
    with open(git_dir / "corral-run.lock", "a+") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        assert run_cli(env, "--no-wait", "--", "task") == 75
    assert run_cli(env, "--no-wait", "--", "task") == 0


def test_advice_reports_launchable_without_commands(env, capsys):
    assert corral_main(["quota", "--config", str(env["config"].parent / "corral.yaml"),
                        "--state", str(env["state"]), "advise", "--format", "json"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["mode"] == "pooled"
    assert all(row["launchable"] is True for row in result["ranking"])
    assert "fake-alpha" not in json.dumps(result) and ".alt" not in json.dumps(result)

