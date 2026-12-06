"""The Claude Code advice hook template: fail-soft, per session, one advice call."""

import json
import os
import subprocess
import sys
from pathlib import Path

HOOK = Path(__file__).resolve().parents[1] / "templates" / "quota-advice-hook.py"
BUNDLE = {"advice": {"ranking": [{"pool": "pool-a", "share": 0.7}], "blocked": [], "warnings": [],
                     "expires_at": "2999-01-01T00:00:00Z"},
          "text": "Quota advice: pool-a ~70%"}


def fake_corral(tmp_path, bundle=BUNDLE, fail=False):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    log = tmp_path / "calls.log"
    script = bin_dir / "corral"
    body = "exit 3" if fail else f"cat <<'JSON'\n{json.dumps(bundle)}\nJSON"
    script.write_text(f"#!/bin/sh\necho \"$@\" >> {log}\n{body}\n")
    script.chmod(0o755)
    return bin_dir, log


def run(tmp_path, bin_dir, event, extra=None):
    env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}", "XDG_STATE_HOME": str(tmp_path / "xdg")}
    env.pop("CORRAL_QUOTA_HOOK_ARGS", None)
    if extra is not None:
        env["CORRAL_QUOTA_HOOK_ARGS"] = extra
    return subprocess.run([sys.executable, str(HOOK)], input=json.dumps(event), text=True,
                          capture_output=True, env=env, timeout=30)


def test_session_start_prints_and_prompts_print_only_on_change(tmp_path):
    bin_dir, log = fake_corral(tmp_path)
    start = run(tmp_path, bin_dir, {"hook_event_name": "SessionStart", "session_id": "s1"})
    assert start.returncode == 0 and "pool-a ~70%" in start.stdout
    same = run(tmp_path, bin_dir, {"hook_event_name": "UserPromptSubmit", "session_id": "s1"})
    assert same.returncode == 0 and same.stdout == ""
    other = run(tmp_path, bin_dir, {"hook_event_name": "UserPromptSubmit", "session_id": "s2"})
    assert "pool-a ~70%" in other.stdout              # another session is not suppressed
    assert log.read_text().count("--format bundle") == 3  # one advice call per hook run
    changed = {**BUNDLE, "advice": {**BUNDLE["advice"], "warnings": ["pool-b: no recent reading"]}}
    bin_dir, _ = fake_corral(tmp_path, changed)
    again = run(tmp_path, bin_dir, {"hook_event_name": "UserPromptSubmit", "session_id": "s1"})
    assert "pool-a" in again.stdout                    # a new warning counts as a change


def test_failure_is_silent(tmp_path):
    bin_dir, _ = fake_corral(tmp_path, fail=True)
    result = run(tmp_path, bin_dir, {"hook_event_name": "SessionStart"})
    assert result.returncode == 0 and result.stdout == "" and result.stderr == ""


def test_new_mode_is_printed_even_if_ranking_does_not_change(tmp_path):
    event = {"hook_event_name": "UserPromptSubmit", "session_id": "s1"}
    bin_dir, _ = fake_corral(tmp_path, {**BUNDLE, "advice": {**BUNDLE["advice"], "mode": "separated"}})
    assert run(tmp_path, bin_dir, event).stdout
    assert not run(tmp_path, bin_dir, event).stdout
    fake_corral(tmp_path, {**BUNDLE, "advice": {**BUNDLE["advice"], "mode": "pooled"},
                           "text": "Quota advice (pooled mode)"})
    assert "pooled mode" in run(tmp_path, bin_dir, event).stdout


def test_repo_comes_from_the_remote_path_only(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "remote", "add", "origin",
                    "https://user:secret-token@example.com/owner-x/name-y.git"], check=True)
    bin_dir, log = fake_corral(tmp_path)
    run(tmp_path, bin_dir, {"hook_event_name": "SessionStart", "cwd": str(repo)})
    calls = log.read_text()
    assert "--repo owner-x/name-y" in calls and "secret-token" not in calls
    run(tmp_path, bin_dir, {"hook_event_name": "SessionStart", "cwd": str(repo)}, extra="--context personal")
    assert "--context personal --repo owner-x/name-y" in log.read_text()


def test_local_path_origin_maps_to_repo(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "remote", "add", "origin", "/srv/git/acme/app.git"], check=True)
    bin_dir, log = fake_corral(tmp_path)
    run(tmp_path, bin_dir, {"hook_event_name": "SessionStart", "cwd": str(repo)})
    assert "--repo acme/app" in log.read_text()



def test_dot_dot_origin_is_not_a_repo(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "remote", "add", "origin", "../app.git"], check=True)
    bin_dir, log = fake_corral(tmp_path)
    run(tmp_path, bin_dir, {"hook_event_name": "SessionStart", "cwd": str(repo)})
    assert "--repo" not in log.read_text()


def test_an_earlier_deadline_is_printed_again(tmp_path):
    bin_dir, _ = fake_corral(tmp_path)
    run(tmp_path, bin_dir, {"hook_event_name": "SessionStart", "session_id": "s1"})
    sooner = {**BUNDLE, "advice": {**BUNDLE["advice"], "expires_at": "2998-01-01T00:00:00Z"}}
    bin_dir, _ = fake_corral(tmp_path, sooner)
    again = run(tmp_path, bin_dir, {"hook_event_name": "UserPromptSubmit", "session_id": "s1"})
    assert "pool-a" in again.stdout
