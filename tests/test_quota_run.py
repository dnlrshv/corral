"""Pooled mode and ``corral quota run`` (docs/specs/quota-routing.md section 13)."""

from __future__ import annotations

import fcntl
import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from corral.cli import main as corral_main
from corral.execution.store import Store
from corral.quota import run as quota_run
from corral.quota.config import load_quota_config
from corral.quota.engine import EngineParams, Request, allocate
from corral.quota.schema import QuotaError
from corral.quota.store import QuotaStore

sys.path.insert(0, str(Path(__file__).parent))
from test_quota_engine import NOW, linear, states_for, write_config  # noqa: E402

FAKE = """#!{python}
import json, os, sys, time
from pathlib import Path
log = os.environ["FAKE_LOG"]
mode = os.environ.get("FAKE_{upper}", "ok")
if mode == "stall":
    time.sleep(60)
data = sys.stdin.buffer.read().decode() if not sys.stdin.isatty() else ""
prompt_file = Path(sys.argv[1]) if mode == "file" else None
with open(log, "a") as out:
    out.write(json.dumps({{"pool": "{pool}", "argv": sys.argv[1:], "stdin": data,
                          "cwd": os.getcwd(), "path": os.environ.get("PATH", ""),
                          "anthropic": os.environ.get("ANTHROPIC_API_KEY"),
                          "extra": os.environ.get("EXTRA_LOGIN"),
                          "prompt_file": ([prompt_file.read_bytes().decode(),
                                           prompt_file.stat().st_mode & 0o777] if prompt_file else None),
                          "config_dir": os.environ.get("CLAUDE_CONFIG_DIR")}}) + "\\n")
if mode == "hold":
    gate = Path(os.environ["FAKE_GATE"])
    while gate.exists():
        time.sleep(0.02)
if mode == "verbose-refuse":
    print("usage limit reached", file=sys.stderr)
    print("x" * 70_000, file=sys.stderr)
    sys.exit(2)
if mode == "refuse":
    print("Error: usage limit reached", file=sys.stderr); sys.exit(2)
if mode == "stdout":
    print("usage limit reached"); sys.exit(2)
if mode == "fail":
    sys.exit(5)
print("done")
"""


@pytest.fixture
def trusted_tmp_path(tmp_path):
    # CI's default pytest base is under world-writable /tmp. Use a private base
    # without weakening the executable ancestry checks the integration tests exercise.
    if any(path.stat().st_mode & 0o002 for path in tmp_path.parents):
        with tempfile.TemporaryDirectory(prefix="corral-quota-test-", dir=Path.home()) as root:
            yield Path(root).resolve()
    else:
        yield tmp_path


@pytest.fixture
def env(trusted_tmp_path, monkeypatch):
    """A git worktree, trusted fake CLIs, user config under XDG and a state dir."""
    tmp_path = trusted_tmp_path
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
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    monkeypatch.setenv("PYTHONPATH", str(Path(__file__).resolve().parents[1]))
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "should-be-stripped")
    monkeypatch.chdir(repo)
    from corral.quota import cli as quota_cli
    monkeypatch.setattr(quota_cli, "utc_now", lambda: NOW)

    def configure(extra_pools: str = "", mode: str = "pooled", alpha_launch: str | None = None,
                  beta_launch: str | None = None) -> None:
        # Use the default refusal window for real process launches. The boundary
        # test below drives the launcher's clock independently of process startup.
        alpha = alpha_launch or ("{argv: [fake-alpha], env: {CLAUDE_CONFIG_DIR: '~/.alt'}, "
                                 "refusal_patterns: ['usage limit']}")
        beta = beta_launch or "{argv: [fake-beta], refusal_patterns: ['usage limit']}"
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


def model_launch(**options):
    return json.dumps({"argv": ["fake-alpha", "--model", "{model}"],
                       "models": ["model-a", "model-b"], "requested_model": "model-a", **options})


def load_model_launch(tmp_path, launch):
    path = tmp_path / "quota.yaml"
    path.write_text(f"""schema_version: 1
accounts:
  a: {{home_contexts: [personal]}}
pools:
  alpha:
    account: a
    kind: subscription
    constraints: [a:weekly]
    collector: {{type: manual}}
    launch: {launch}
""")
    return load_quota_config(path).pools["alpha"].launch


@pytest.mark.parametrize("options", [
    {"models": "model-a"}, {"models": []}, {"models": None},
    {"models": ["model-a", "--unsafe"]}, {"models": ["model-a", "model-a"]},
    {"models": ["model-a", *[f"model-{i}" for i in range(64)]]},
    {"requested_model": None}, {"requested_model": "model-c"},
])
def test_mod_01_invalid_model_list_or_default(tmp_path, options):
    with pytest.raises(QuotaError):
        load_model_launch(tmp_path, model_launch(**options))


def test_mod_01_accepts_64_models_and_requires_a_default(tmp_path):
    models = ["model-a", *[f"model-{i}" for i in range(63)]]
    launch = json.loads(model_launch(models=models))
    assert load_model_launch(tmp_path, json.dumps(launch)).models == tuple(models)
    del launch["requested_model"]
    with pytest.raises(QuotaError, match="requested_model"):
        load_model_launch(tmp_path, json.dumps(launch))


@pytest.mark.parametrize("read_only", [False, True])
@pytest.mark.parametrize("argv", [
    ["fake-alpha"], ["fake-alpha", "{model}", "{model}"],
    ["fake-alpha", "--model={model}"], ["{model}", "fake-alpha"],
])
def test_mod_02_model_placeholder_must_be_one_whole_argument(tmp_path, read_only, argv):
    options = {"read_only": {"argv": argv}} if read_only else {"argv": argv}
    with pytest.raises(QuotaError, match=r"\{model\}"):
        load_model_launch(tmp_path, model_launch(**options))


@pytest.mark.parametrize("read_only", [False, True])
def test_mod_02_model_placeholder_requires_list(tmp_path, read_only):
    launch = {"argv": ["fake-alpha", "{model}"]}
    if read_only:
        launch = {"argv": ["fake-alpha"], "read_only": launch}
    with pytest.raises(QuotaError, match=r"\{model\}"):
        load_model_launch(tmp_path, json.dumps(launch))


@pytest.mark.parametrize("model, pin", [("model-c", []), ("model-b", ["--pin", "beta"])])
def test_mod_03_unsupported_model_exits_before_reserving(env, capsys, model, pin):
    env["configure"](alpha_launch=model_launch(),
                     beta_launch='{"argv": ["fake-beta"], "requested_model": "model-b"}')
    assert run_cli(env, "--model", model, *pin, "task") == 75
    error = capsys.readouterr().err
    assert model in error and ("pinned pool" if pin else "no pool") in error
    assert launches(env) == [] and store(env).assignments() == []


def test_mod_03_retry_never_uses_a_pool_without_the_model(env, monkeypatch):
    env["configure"](alpha_launch=model_launch(refusal_patterns=["usage limit"]))
    monkeypatch.setenv("FAKE_ALPHA", "refuse")
    assert run_cli(env, "--model", "model-b", "--replay-safe", "task") == 77
    assert [row["pool"] for row in launches(env)] == ["alpha"]
    assert len(store(env).assignments()) == 1


@pytest.mark.parametrize("read_only", [False, True])
@pytest.mark.parametrize("choice", [None, "model-b"])
def test_mod_04_launch_and_records_use_the_chosen_model(env, read_only, choice):
    argv = ["fake-alpha", "--model", "{model}", "{prompt}"]
    ro_argv = ["fake-alpha", "review", *argv[1:]]
    env["configure"](alpha_launch=model_launch(
        argv=argv, prompt_in_argv=True, read_only={"argv": ro_argv, "pass_env": ["FAKE_LOG"]}))
    result = env["tmp"] / "result.json"
    mode = ["--read-only"] if read_only else []
    selection = ["--model", choice] if choice else []
    assert run_cli(env, *mode, *selection, "--result-file", str(result), "{model}") == 0
    expected = choice or "model-a"
    (child,) = launches(env)
    prefix = ["review"] if read_only else []
    assert child["argv"] == [*prefix, "--model", expected, "{model}"]
    (record,) = store(env).runs()
    assert record["requested_model"] == json.loads(result.read_text())["requested_model"] == expected


@pytest.mark.parametrize("flag", ["--dry-run", "--preview-prompt"])
@pytest.mark.parametrize("choice", [None, "model-b"])
def test_mod_05_previews_name_the_model_without_changing_the_prompt(env, capsys, flag, choice):
    env["configure"](alpha_launch=model_launch())
    selection = ["--model", choice] if choice else []
    assert run_cli(env, "--pin", "alpha", *selection, flag, "task") == 0
    output = capsys.readouterr()
    assert (choice or "model-a") in output.err
    assert output.out == ("task" if flag == "--preview-prompt" else "")
    assert launches(env) == [] and store(env).assignments() == []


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
    assert "not retried (next pick: beta)" in capsys.readouterr().err
    assert len(store(env).assignments()) == 1                 # the preview never reserves
    # The cooled-down pool is blocked, so an unpinned run goes to beta.
    assert run_cli(env, "--", "task") == 0
    assert launches(env)[-1]["pool"] == "beta"


def test_replay_safe_retries_once_on_the_next_pool(env, monkeypatch):
    monkeypatch.setenv("FAKE_ALPHA", "refuse")
    monkeypatch.setenv("FAKE_BETA", "refuse")
    env["configure"](beta_launch="{argv: [fake-beta], refusal_patterns: ['nomatch']}")
    # Force the first pick to alpha by giving beta history; then alpha refuses -> retry on beta.
    store(env).reserve({"beta": 1}, job_id="previous", attempt=1, size=5, role=None,
                       at=NOW - timedelta(minutes=1), context="personal", params=EngineParams())
    code = run_cli(env, "--replay-safe", "--", "task")
    calls = [call["pool"] for call in launches(env)]
    assert calls == ["alpha", "beta"] and code == 2           # beta's (unclassified) failure
    rows = sorted((r for r in store(env).assignments() if r["job_id"] != "previous"),
                  key=lambda r: r["attempt"])
    assert [(r["attempt"], r["status"]) for r in rows] == [(1, "refused"), (2, "failed")]
    assert rows[0]["job_id"] == rows[1]["job_id"]


@pytest.mark.parametrize("mode, elapsed, code", [
    pytest.param("refuse", 0.5, 77, id="early-stderr"),
    pytest.param("refuse", 1.0, 77, id="at-cutoff"),
    pytest.param("refuse", 1.5, 2, id="late-stderr"),
    pytest.param("stdout", 0.5, 2, id="early-stdout"),
])
def test_refusal_window_uses_elapsed_time_and_stderr(env, monkeypatch, mode, elapsed, code):
    env["configure"](alpha_launch="{argv: [fake-alpha], refusal_patterns: ['usage limit'], early_exit_seconds: 1}")
    monkeypatch.setenv("FAKE_ALPHA", mode)
    # Record the launch at zero, then keep the stream and exit at the chosen
    # time. The subprocess, pipes and CLI lifecycle still run normally.
    ticks = iter((0.0,))
    monkeypatch.setattr(quota_run, "time", SimpleNamespace(
        monotonic=lambda: next(ticks, elapsed), sleep=time.sleep,
    ))
    assert run_cli(env, "--pin", "alpha", "--", "task") == code
    assert bool(store(env).cooldowns("alpha")) == (code == 77)


def test_early_stderr_does_not_make_a_late_exit_a_refusal(env):
    launch = load_quota_config(env["config"]).pools["alpha"].launch
    assert quota_run.matched_refusals(launch, 2, launch.early_exit_seconds + 1, b"usage limit reached", []) == ()


@pytest.mark.parametrize("source", ["banked", "expected"])
def test_dry_run_uses_reset_plans_without_bypassing_cooldowns(env, capsys, source):
    quota_store = store(env)
    for pool, constraint in [("alpha", "a:weekly"), ("beta", "b:weekly")]:
        for reading in linear(pool, constraint, 40, 1, 80, 10080):
            quota_store.append_observation(reading)

    def pick(pool):
        assert run_cli(env, "--dry-run", "--", "task") == 0
        assert f"would run on {pool} (pooled mode)" in capsys.readouterr().err

    pick("alpha")  # Equal capacity and usage, so the pool ID breaks the tie.
    earlier = NOW + timedelta(hours=20)
    if source == "banked":
        quota_store.bank_reset("beta", earlier, 1, NOW)
    else:
        quota_store.expect_reset("beta", earlier, NOW)
    pick("beta")
    quota_store.append_cooldown("beta", NOW + timedelta(minutes=15), NOW)
    pick("alpha")
    assert quota_store.assignments() == []
    assert launches(env) == []


def test_dry_run_launches_nothing(env, capsys):
    assert run_cli(env, "--dry-run", "--", "task") == 0
    assert not env["state"].exists()
    assert not (env["repo"] / ".git" / "corral-run.lock").exists()
    assert launches(env) == [] and store(env).assignments() == []
    assert "would run on" in capsys.readouterr().err


def test_untrusted_configuration_is_refused(env, monkeypatch):
    config = env["config"].with_name("corral.yaml")
    config.chmod(0o664)
    assert run_cli(env, "--", "task") == 75
    config.chmod(0o600)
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
    assert store(env).assignments() == []
    assert run_cli(env, "--no-wait", "--", "task") == 0


def test_advice_reports_launchable_without_commands(env, capsys):
    assert corral_main(["quota", "--config", str(env["config"].parent / "corral.yaml"),
                        "--state", str(env["state"]), "advise", "--format", "json"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["mode"] == "pooled"
    assert all(row["launchable"] is True for row in result["ranking"])
    assert "fake-alpha" not in json.dumps(result) and ".alt" not in json.dumps(result)



@pytest.mark.parametrize("kind", ["absolute", "relative", "symlink"])
def test_run_rejects_untrusted_executable_paths(env, kind):
    shim = env["repo"] / "fake"
    shim.write_text("#!/bin/sh\nexit 0\n")
    shim.chmod(0o755)
    (env["bin"] / "fake-linked").symlink_to(shim)
    name = {"absolute": str(shim), "relative": "../work/fake", "symlink": "fake-linked"}[kind]
    env["configure"](alpha_launch=f"{{argv: [{json.dumps(name)}]}}")
    assert run_cli(env, "--pin", "alpha", "--", "task") == 75
    assert not env["state"].exists()


def test_explicit_child_path_and_environment_still_apply_trust_and_stripping(env, monkeypatch):
    writable = env["tmp"] / "writable"
    writable.mkdir(mode=0o777)
    writable.chmod(0o777)
    monkeypatch.setenv("EXTRA_LOGIN", "inherited")
    path = os.pathsep.join(map(str, (env["repo"], writable, "")))
    launch = {"argv": [str(env["bin"] / "fake-alpha")], "env": {
        "PATH": path, "ANTHROPIC_API_KEY": "test-placeholder"},
        "strip_env": ["EXTRA_LOGIN"], "pass_env": ["EXTRA_LOGIN"]}
    env["configure"](alpha_launch=json.dumps(launch))
    assert run_cli(env, "--pin", "alpha", "--", "task") == 0
    (call,) = launches(env)
    assert call["path"] == os.devnull and call["anthropic"] is None
    assert call["extra"] == "inherited"


def test_run_does_not_use_caller_git_lookup_or_git_overrides(env, monkeypatch):
    git = env["bin"] / "git"
    git.write_text("#!/bin/sh\nexit 4\n")
    git.chmod(0o755)
    monkeypatch.setenv("GIT_DIR", str(env["tmp"] / "missing"))
    assert run_cli(env, "--dry-run", "--", "task") == 0


def test_unlaunchable_subscription_does_not_suppress_metered_overflow(env):
    env["configure"](alpha_launch="{argv: [nonexistent-corral-fixture]}")
    path = env["config"]
    path.write_text(path.read_text().replace(
        "    account: b\n    kind: subscription", "    account: b\n    kind: metered"))
    assert run_cli(env, "--", "task") == 0
    assert [call["pool"] for call in launches(env)] == ["beta"]


def test_run_requires_origin_and_enforces_policy_for_pins(env):
    path = env["config"]
    path.write_text(path.read_text().replace(
        "    account: a\n    kind:", "    account: a\n    repositories: {deny: ['OWNER-X/*']}\n    kind:"))
    assert run_cli(env, "--pin", "alpha", "--", "task") == 75
    assert run_cli(env, "--", "task") == 0
    assert [call["pool"] for call in launches(env)] == ["beta"]
    from corral.quota.advice import advise
    from corral.quota.config import load_quota_config

    result = advise(store(env), load_quota_config(path), NOW, pin="alpha", repo="owner-x/app")
    assert result["ranking"] == [] and result["alternatives"] == ["beta"]
    subprocess.run(["git", "remote", "remove", "origin"], check=True)
    assert run_cli(env, "--repo", "owner-x/app", "--", "task") == 75


def test_prompt_file_is_private_verbatim_and_removed(env, monkeypatch):
    prompt = env["tmp"] / "input.txt"
    prompt.write_bytes(b"first\r\nsecond\r\n")
    monkeypatch.setenv("FAKE_ALPHA", "file")
    env["configure"](alpha_launch="{argv: [fake-alpha, '{prompt_file}']}")
    assert run_cli(env, "--pin", "alpha", "--prompt-file", str(prompt)) == 0
    (call,) = launches(env)
    assert call["prompt_file"] == ["first\r\nsecond\r\n", 0o600] and call["stdin"] == ""
    assert not Path(call["argv"][0]).exists()
    assert run_cli(env, "--prompt-file", str(prompt), "--", "second source") == 75
    monkeypatch.delenv("FAKE_ALPHA")
    env["configure"](alpha_launch="{argv: [fake-alpha, '{prompt}'], prompt_in_argv: true}")
    assert run_cli(env, "--pin", "alpha", "--", "exact prompt") == 0
    assert launches(env)[-1]["argv"] == ["exact prompt"] and launches(env)[-1]["stdin"] == ""


def test_timeout_includes_blocked_stdin_and_spawn_failure_cancels(env, monkeypatch, capsys):
    monkeypatch.setenv("FAKE_ALPHA", "stall")
    prompt = env["tmp"] / "big-prompt"
    prompt.write_text("x" * 1_000_000)
    # Invoke via subprocess so this regression fails quickly even if timeout regresses.
    command = [sys.executable, "-m", "corral.cli", "quota", "--state", str(env["state"]), "run",
               "--pin", "alpha", "--timeout", "0.15", "--prompt-file", str(prompt)]
    result = subprocess.run(command, capture_output=True, text=True, timeout=15)
    assert result.returncode == 78 and "attempt 1" in result.stderr and "exceeded" in result.stderr

    shim = env["bin"] / "fake-alpha"
    shim.write_text("#!/nonexistent/interpreter\n")
    assert run_cli(env, "--pin", "alpha", "--", "task") == 76
    assert "attempt 1, job" in capsys.readouterr().err
    assert {r["status"] for r in store(env).assignments()} == {"failed", "cancelled"}


@pytest.mark.parametrize("args", [("--size", "0"), ("--size", "nan"), ("--timeout", "inf")])
def test_bad_sizes_and_timeouts_fail_without_reserving(env, args):
    assert run_cli(env, *args, "--", "task") == 75
    assert not env["state"].exists()


def test_early_refusal_before_long_stderr_is_not_lost(env, monkeypatch):
    monkeypatch.setenv("FAKE_ALPHA", "verbose-refuse")
    assert run_cli(env, "--pin", "alpha", "--", "task") == 77


def test_cooldown_is_local_and_new_live_reading_supersedes_it(env):
    from corral.quota.advice import advise
    from corral.quota.config import load_quota_config

    path = env["config"]
    path.write_text(path.read_text().replace("b:weekly", "a:weekly"))
    config = load_quota_config(path)
    quota_store = store(env)
    quota_store.append_cooldown("alpha", NOW + timedelta(minutes=15), NOW)
    now = NOW + timedelta(minutes=1)
    before = advise(quota_store, config, now)
    assert [row["pool"] for row in before["blocked"]] == ["alpha"]
    assert [row["pool"] for row in before["ranking"]] == ["beta"]

    for row in linear("alpha", "a:weekly", 50.0, 0.5, 100, 10080):
        quota_store.append_observation(row)
    assert [row["pool"] for row in advise(quota_store, config, now)["blocked"]] == ["alpha"]
    fresh = linear("alpha", "a:weekly", 50.0, 0.5, 100, 10080)[-1]
    fresh["observed_at"] = now.isoformat()
    quota_store.append_observation(fresh)
    assert advise(quota_store, config, now)["blocked"] == []


def test_worktree_wait_does_not_reserve_until_lock_and_linked_worktree_can_run(env, monkeypatch):
    repo = env["repo"]
    linked = env["tmp"] / "linked"
    subprocess.run(["git", "-c", "user.email=fixture@example.invalid", "-c", "user.name=Fixture",
                    "commit", "--allow-empty", "-qm", "fixture"], cwd=repo, check=True)
    subprocess.run(["git", "worktree", "add", "-q", "--detach", str(linked)], cwd=repo, check=True)
    gate = env["tmp"] / "gate"
    gate.touch()
    monkeypatch.setenv("FAKE_GATE", str(gate))
    command = [sys.executable, "-m", "corral.cli", "quota", "--state", str(env["state"]), "run"]
    first = subprocess.Popen([*command, "--pin", "alpha", "--", "hold"], cwd=repo,
                             env={**os.environ, "FAKE_ALPHA": "hold"})
    waiting = None
    crashed = False
    try:
        deadline = time.monotonic() + 20
        while not launches(env):
            assert first.poll() is None and time.monotonic() < deadline
            time.sleep(0.03)
        waiting_for_lock = env["tmp"] / "waiting-for-lock"
        waiter = [sys.executable, "-c", f"""
import fcntl
from pathlib import Path
from corral.cli import main

flock = fcntl.flock

def mark_wait(handle, operation):
    if operation == fcntl.LOCK_EX:
        Path({str(waiting_for_lock)!r}).touch()
    return flock(handle, operation)

fcntl.flock = mark_wait
raise SystemExit(main())
""", *command[3:], "--pin", "beta", "--", "wait"]
        waiting = subprocess.Popen(waiter, cwd=repo)
        deadline = time.monotonic() + 30
        while not waiting_for_lock.exists():
            assert waiting.poll() is None and time.monotonic() < deadline
            time.sleep(0.03)
        parallel = subprocess.run([*command, "--no-wait", "--pin", "beta", "--", "parallel"],
                                  cwd=linked, timeout=20)
        assert parallel.returncode == 0 and waiting.poll() is None
        assert len(store(env).assignments()) == 2
        assert [row["stdin"] for row in launches(env)] == ["hold", "parallel"]
        first.kill()
        crashed = True
        assert first.wait(timeout=15) == -signal.SIGKILL
        blocked = subprocess.run([*command, "--no-wait", "--", "locked"], cwd=repo, timeout=20)
        assert blocked.returncode == 75 and waiting.poll() is None
    finally:
        gate.unlink(missing_ok=True)
        for process in (first, waiting):
            if process is not None:
                try:
                    assert process.wait(timeout=15) == (-signal.SIGKILL if process is first and crashed else 0)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
                    raise
    assert [row["stdin"] for row in launches(env)] == ["hold", "parallel", "wait"]


def test_advice_holds_are_per_repo_and_mode_and_text_reports_mode(env, capsys):
    path = env["config"]
    path.write_text(path.read_text().replace(
        "accounts:", "contexts:\n  mode_by_repository: {owner-x/separate: separated}\naccounts:"))
    args = ["quota", "--state", str(env["state"]), "--config", str(path.with_name("corral.yaml")),
            "advise", "--format", "bundle"]

    def advice(repo):
        assert corral_main([*args, "--repo", repo, "--context", "personal"]) == 0
        return json.loads(capsys.readouterr().out)

    assert not advice("owner-x/app")["advice"]["held"]
    assert advice("owner-x/app")["advice"]["held"]
    assert not advice("owner-x/other")["advice"]["held"]
    result = advice("owner-x/separate")
    assert not result["advice"]["held"] and result["advice"]["mode"] == "separated"
    assert "separated mode" in result["text"]


# ----------------------------------------------------------------------------- refusal cooldown until reset


def _refusal_obs(pool: str, at_delta: timedelta, *constraints: tuple[str, str | None, int | None],
                 confidence: str = "live") -> dict:
    from corral.quota.schema import iso

    return {
        "schema_version": 1, "observed_at": iso(NOW + at_delta), "collector": "manual",
        "pool": pool, "kind": "subscription", "confidence": confidence, "diagnostic": None,
        "constraints": [{"id": cid, "pct_used": 99.0, "resets_at": resets, "window_minutes": window}
                        for cid, resets, window in constraints],
        "balance": None,
    }


def _configure_refusal_windows(env, patterns, *, cooldown_minutes: int = 15, shared: bool = False):
    beta_constraints = "[a:5h, b:weekly]" if shared else "[b:weekly]"
    launch = json.dumps({"argv": ["fake-alpha"], "refusal_patterns": patterns,
                         "cooldown_minutes": cooldown_minutes})
    text = f"""schema_version: 1
mode: pooled
default_context: personal
accounts:
  a: {{home_contexts: [personal]}}
  b: {{home_contexts: [org]}}
constraints:
  a:custom: {{window_minutes: 60}}
pools:
  alpha:
    account: a
    kind: subscription
    constraints: [a:5h, a:weekly, a:custom, a:monthly]
    collector: {{type: manual}}
    launch: {launch}
  beta:
    account: b
    kind: subscription
    constraints: {beta_constraints}
    collector: {{type: manual}}
    launch: {{argv: [fake-beta], refusal_patterns: ['usage limit']}}
"""
    env["config"].write_text(text)
    env["config"].chmod(0o600)


@pytest.mark.parametrize("bad, match", [
    ([{"pattern": "limit", "constraint": "b:weekly"}], "declared by the pool"),
    ([{"pattern": "limit", "constraint": "missing:5h"}], "declared by the pool"),
    ([{"pattern": "limit", "constraint": "a:monthly"}], "window_minutes"),
    ([{"pattern": "limit"}], "missing or unknown fields"),
    ([{"pattern": "limit", "constraint": "a:5h", "extra": 1}], "missing or unknown fields"),
    ([{"pattern": "[", "constraint": "a:5h"}], "invalid refusal pattern"),
    ([123], "strings or"),
    ([None], "strings or"),
])
def test_refusal_pattern_mapping_validation(tmp_path, bad, match):
    path = tmp_path / "quota.yaml"
    path.write_text(f"""schema_version: 1
accounts:
  a: {{home_contexts: [personal]}}
  b: {{home_contexts: [org]}}
pools:
  alpha:
    account: a
    kind: subscription
    constraints: [a:5h, a:monthly]
    collector: {{type: manual}}
    launch: {{argv: [fake-alpha], refusal_patterns: {json.dumps(bad)}}}
  beta:
    account: b
    kind: subscription
    constraints: [b:weekly]
    collector: {{type: manual}}
""")
    with pytest.raises(QuotaError, match=match):
        load_quota_config(path)


def test_refusal_pattern_round_trips_and_stays_hidden_in_advice(env, capsys):
    from corral.quota.config import RefusalPattern
    from corral.quota.read_only import read_only_config

    patterns = ["usage limit", {"pattern": "5-hour", "constraint": "a:5h"},
                {"pattern": "custom", "constraint": "a:custom"}]
    launch = json.dumps({"argv": ["fake-alpha"], "refusal_patterns": patterns,
                         "read_only": {"argv": ["fake-alpha", "--ro"]}})
    env["config"].write_text(f"""schema_version: 1
mode: pooled
default_context: personal
accounts:
  a: {{home_contexts: [personal]}}
constraints:
  a:custom: {{window_minutes: 60}}
pools:
  alpha:
    account: a
    kind: subscription
    constraints: [a:5h, a:custom]
    collector: {{type: manual}}
    launch: {launch}
""")
    env["config"].chmod(0o600)
    expected = (RefusalPattern("usage limit"), RefusalPattern("5-hour", "a:5h"),
                RefusalPattern("custom", "a:custom"))
    loaded = load_quota_config(env["config"])
    assert loaded.pools["alpha"].launch.refusal_patterns == expected
    assert read_only_config(loaded, None).pools["alpha"].launch.refusal_patterns == expected
    assert corral_main(["quota", "--config", str(env["config"].parent / "corral.yaml"),
                        "--state", str(env["state"]), "advise", "--format", "json"]) == 0
    out = capsys.readouterr().out
    assert json.loads(out)["ranking"][0]["launchable"] is True
    assert "5-hour" not in out and "refusal_patterns" not in out


def test_refusal_cooldown_string_entry_unchanged(env, monkeypatch):
    from corral.quota.schema import iso

    _configure_refusal_windows(env, ["usage limit"], cooldown_minutes=15)
    store(env).append_observation(_refusal_obs("alpha", timedelta(minutes=-5),
                                               ("a:5h", iso(NOW + timedelta(hours=3)), 300)))
    monkeypatch.setenv("FAKE_ALPHA", "refuse")
    assert run_cli(env, "--pin", "alpha", "--", "task") == 77
    (cooldown,) = store(env).cooldowns("alpha")
    assert cooldown["until"] == iso(NOW + timedelta(minutes=15))


def test_refusal_cooldown_uses_known_future_reset_and_stale_reading(env, monkeypatch):
    from corral.quota.schema import iso

    reset_at = NOW + timedelta(hours=3)
    _configure_refusal_windows(env, [{"pattern": "usage limit", "constraint": "a:5h"}],
                               cooldown_minutes=15, shared=True)
    # Stale reading from 4 hours earlier, followed by a newer reading with resets_at=None.
    quota_store = store(env)
    quota_store.append_observation(_refusal_obs("alpha", timedelta(hours=-4),
                                                ("a:5h", iso(reset_at), 300), confidence="stale"))
    quota_store.append_observation(_refusal_obs("alpha", timedelta(minutes=-10),
                                                ("a:5h", None, 300), confidence="stale"))
    monkeypatch.setenv("FAKE_ALPHA", "refuse")
    assert run_cli(env, "--pin", "alpha", "--", "task") == 77
    (cooldown,) = quota_store.cooldowns("alpha")
    assert cooldown["until"] == iso(reset_at)

    # Cooldown stays pool-local: beta sharing a:5h is not blocked, and a newer live reading ends alpha's pause.
    from corral.quota.advice import advise

    config = load_quota_config(env["config"])
    later = NOW + timedelta(minutes=1)
    assert [row["pool"] for row in advise(quota_store, config, later)["blocked"]] == ["alpha"]
    assert [row["pool"] for row in advise(quota_store, config, later)["ranking"]] == ["beta"]
    quota_store.append_observation(_refusal_obs("alpha", timedelta(minutes=1),
                                                ("a:5h", iso(reset_at), 300), confidence="live"))
    assert advise(quota_store, config, later)["blocked"] == []


@pytest.mark.parametrize("case, obs_list, expected_minutes", [
    ("no_reading", [], 15),
    ("past_reset", [(-10, -5, 300)], 15),
    ("equal_now", [(-10, 0, 300)], 15),
    ("too_distant", [(-10, 301, 300)], 15),
    ("window_boundary", [(-10, 300, 300)], 300),
    ("shorter_than_cooldown", [(-10, 5, 300)], 15),
    ("newer_past_does_not_reuse_older_future", [(-20, 120, 300), (-10, -5, 300)], 15),
])
def test_refusal_cooldown_fallbacks_and_bounds(env, monkeypatch, case, obs_list, expected_minutes):
    from corral.quota.schema import iso

    _configure_refusal_windows(env, [{"pattern": "usage limit", "constraint": "a:5h"}], cooldown_minutes=15)
    quota_store = store(env)
    for obs_min, reset_min, window in obs_list:
        quota_store.append_observation(_refusal_obs(
            "alpha", timedelta(minutes=obs_min), ("a:5h", iso(NOW + timedelta(minutes=reset_min)), window)))
    monkeypatch.setenv("FAKE_ALPHA", "refuse")
    assert run_cli(env, "--pin", "alpha", "--", "task") == 77
    (cooldown,) = quota_store.cooldowns("alpha")
    assert cooldown["until"] == iso(NOW + timedelta(minutes=expected_minutes)), case


def test_refusal_cooldown_several_matches_picks_latest_end(env, monkeypatch):
    from corral.quota.schema import iso

    five_h = NOW + timedelta(hours=2)
    weekly = NOW + timedelta(days=3)
    _configure_refusal_windows(env, [
        "usage limit",
        {"pattern": "limit reached", "constraint": "a:5h"},
        {"pattern": "usage", "constraint": "a:weekly"},
    ], cooldown_minutes=15)
    store(env).append_observation(_refusal_obs(
        "alpha", timedelta(minutes=-5),
        ("a:5h", iso(five_h), 300),
        ("a:weekly", iso(weekly), 10080),
    ))
    monkeypatch.setenv("FAKE_ALPHA", "refuse")
    assert run_cli(env, "--pin", "alpha", "--", "task") == 77
    (cooldown,) = store(env).cooldowns("alpha")
    assert cooldown["until"] == iso(weekly)


def test_refusal_cooldown_uses_only_the_matched_constraint(env, monkeypatch):
    from corral.quota.schema import iso

    five_h = NOW + timedelta(hours=2)
    _configure_refusal_windows(env, [
        {"pattern": "usage limit", "constraint": "a:5h"},
        {"pattern": "weekly limit", "constraint": "a:weekly"},
    ])
    store(env).append_observation(_refusal_obs(
        "alpha", timedelta(minutes=-5),
        ("a:5h", iso(five_h), 300), ("a:weekly", iso(NOW + timedelta(days=3)), 10080)))
    monkeypatch.setenv("FAKE_ALPHA", "refuse")
    assert run_cli(env, "--pin", "alpha", "--", "task") == 77
    (cooldown,) = store(env).cooldowns("alpha")
    assert cooldown["until"] == iso(five_h)


def test_refusal_cooldown_reads_a_shared_constraint_and_the_configured_window(env, monkeypatch):
    from corral.quota.schema import iso

    reset_at = NOW + timedelta(hours=2)
    _configure_refusal_windows(env, [{"pattern": "usage limit", "constraint": "a:5h"}], shared=True)
    # Only the other pool has a reading, and it does not carry the window length.
    store(env).append_observation(_refusal_obs("beta", timedelta(minutes=-5), ("a:5h", iso(reset_at), None)))
    monkeypatch.setenv("FAKE_ALPHA", "refuse")
    assert run_cli(env, "--pin", "alpha", "--", "task") == 77
    (cooldown,) = store(env).cooldowns("alpha")
    assert cooldown["until"] == iso(reset_at)


def test_refusal_cooldown_falls_back_on_an_unusable_stored_row(env):
    from corral.quota.run import refusal_cooldown_until
    from corral.quota.schema import iso

    _configure_refusal_windows(env, [{"pattern": "usage limit", "constraint": "a:5h"}])
    config = load_quota_config(env["config"])
    row = _refusal_obs("alpha", timedelta(minutes=-5), ("a:5h", iso(NOW + timedelta(hours=2)), "300"))
    until = refusal_cooldown_until(config, config.pools["alpha"].launch, {"a:5h"}, {"alpha": [row]}, NOW)
    assert until == NOW + timedelta(minutes=15)
