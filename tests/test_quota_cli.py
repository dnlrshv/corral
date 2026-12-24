import json
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from corral.cli import main
from corral.execution.store import Store
from corral.quota import cli
from corral.quota.collectors import transport
from corral.quota.schema import UTC, iso
from corral.quota.store import BANK, QuotaStore

NOW = datetime(2026, 12, 5, 21, tzinfo=UTC)
RESET = "2026-12-05T23:10:00Z"


@pytest.fixture
def project(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setattr(cli, "utc_now", lambda: NOW)
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "corral.yaml").write_text("quota_file: overlays/registry.yaml\n")
    overlay = repo / "overlays"
    overlay.mkdir()
    document = {
        "schema_version": 1, "accounts": {"acct-a": {"home_contexts": ["ctx-1"]}},
        "pools": {"pool-a": {
            "account": "acct-a", "kind": "subscription",
            "constraints": ["acct-a:5h", "acct-a:weekly"], "collector": {"type": "manual"},
        }},
    }

    def write(data=document):
        (overlay / "registry.yaml").write_text(json.dumps(data))

    write()
    child = repo / "child"
    child.mkdir()
    monkeypatch.chdir(child)
    return repo, tmp_path / "state/corral/controller.sqlite", document, write


def write_config(directory, document, pool):
    directory.mkdir(parents=True, exist_ok=True)
    config = directory / "corral.yaml"
    config.write_text("quota_file: quota.yaml\n")
    (directory / "quota.yaml").write_text(json.dumps(document | {
        "pools": {pool: document["pools"]["pool-a"]},
    }))
    return config


def test_quota_config_explicit_wins_over_user_and_repository(project, tmp_path, capsys):
    _, _, document, _ = project
    write_config(tmp_path / "xdg/corral", document, "pool-user")
    explicit = write_config(tmp_path / "explicit", document, "pool-explicit")
    assert main(["quota", "check", "--config", str(explicit)]) == 0
    assert capsys.readouterr().out == "pool-explicit ok\n"


def test_quota_config_user_wins_over_repository(project, tmp_path, capsys):
    _, _, document, _ = project
    write_config(tmp_path / "xdg/corral", document, "pool-user")
    assert main(["quota", "check"]) == 0
    assert capsys.readouterr().out == "pool-user ok\n"


def test_quota_config_repository_without_quota_file_does_not_block_user(
    project, tmp_path, monkeypatch, capsys,
):
    repo, _, document, _ = project
    (repo / "corral.yaml").write_text("{}\n")
    monkeypatch.delenv("XDG_CONFIG_HOME")
    write_config(tmp_path / "home/.config/corral", document, "pool-user")
    assert main(["quota", "check"]) == 0
    assert capsys.readouterr().out == "pool-user ok\n"


def test_quota_config_uses_nearest_repository_when_only_repository_configs_exist(
    project, tmp_path, capsys,
):
    _, _, document, _ = project
    write_config(tmp_path, document, "pool-outer")
    assert main(["quota", "check"]) == 0
    assert capsys.readouterr().out == "pool-a ok\n"


def test_quota_config_missing_reports_user_and_repository_search(project, tmp_path, capsys):
    repo, _, _, _ = project
    (repo / "corral.yaml").unlink()
    assert main(["quota", "check"]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert str(tmp_path / "xdg/corral/corral.yaml") in captured.err
    assert str(Path.cwd()) in captured.err
    assert "ancestors" in captured.err
    assert "--config" in captured.err


def test_quota_config_missing_explicit_quota_file_reports_paths_without_falling_back(
    project, tmp_path, capsys,
):
    explicit = tmp_path / "explicit.yaml"
    explicit.write_text("quota_file: missing.yaml\n# private comment\n")
    assert main(["quota", "check", "--config", str(explicit)]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert str(explicit) in captured.err
    assert str(tmp_path / "missing.yaml") in captured.err
    assert "--config" in captured.err
    assert "private comment" not in captured.err


def test_profile_pools_values_are_ignored_with_one_stderr_warning_and_clean_json(project, capsys):
    _, _, document, write = project
    pool = document["pools"]["pool-a"]
    pool["profile_pools"] = {"arbitrary": "value"}
    document["pools"]["pool-b"] = {**pool, "profile_pools": False}
    write()
    assert main(["quota", "snapshot", "--json"]) == 0
    captured = capsys.readouterr()
    assert json.loads(captured.out)["schema_version"] == 1
    assert len(captured.err.splitlines()) == 1
    assert "profile_pools is ignored and will be refused in a later release" in captured.err


def test_record_refusal_and_snapshot_local_store(project, capsys):
    _, db, _, _ = project
    assert main(["quota", "record", "pool-a", "acct-a:5h", "41", "--resets-at", RESET]) == 0
    assert main(["quota", "refusal", "pool-a", "--constraint", "acct-a:weekly", "--until", RESET]) == 0
    assert main(["quota", "snapshot", "--json"]) == 0
    result = json.loads(capsys.readouterr().out)
    derived = result["pools"][0].pop("derived")
    assert derived["blocked_until"] == RESET  # the refusal is active
    assert [item["id"] for item in derived["constraints"]] == ["acct-a:5h"]
    assert result == {
        "schema_version": 1, "as_of": "2026-12-05T21:00:00Z", "pools": [{
            "schema_version": 1, "observed_at": "2026-12-05T21:00:00Z", "collector": "manual",
            "pool": "pool-a", "kind": "subscription", "confidence": "live", "diagnostic": None,
            "constraints": [{
                "id": "acct-a:5h", "pct_used": 41, "resets_at": RESET, "window_minutes": 300,
            }],
            "balance": None, "age_seconds": 0, "effective_confidence": "live",
        }],
    }
    store = QuotaStore(Store(db))
    assert len(store.history("pool-a")) == 1
    assert store.refusals("pool-a") == [{
        "schema_version": 1, "observed_at": "2026-12-05T21:00:00Z", "pool": "pool-a",
        "constraint": "acct-a:weekly", "until": RESET,
    }]
    assert main(["quota", "snapshot"]) == 0
    assert "41% used" in capsys.readouterr().out


def test_snapshot_confidence_uses_config_and_fixed_time(project, monkeypatch, capsys):
    _, _, data, write = project
    write(data | {"engine": {
        "cached_after_minutes": 1, "stale_after_minutes": 2, "stale_label_after_minutes": 3,
        "unknown_after_hours": 0.1, "unvalidated": {"arbitrary": True},
    }})
    assert main(["quota", "record", "pool-a", "acct-a:5h", "100", "--resets-at", RESET]) == 0
    for minutes, label in [(0, "live"), (1, "cached"), (2, "estimated"), (3, "stale"), (6, "unknown")]:
        monkeypatch.setattr(cli, "utc_now", lambda: NOW + timedelta(minutes=minutes))
        assert main(["quota", "snapshot", "--json"]) == 0
        row, = json.loads(capsys.readouterr().out)["pools"]
        assert row["confidence"] == "live"
        assert row["effective_confidence"] == label
        assert row["age_seconds"] == minutes * 60
        assert row["constraints"][0]["pct_used"] == 100
        assert "provider_exhausted" not in row["constraints"][0]
        assert "blocked_until" not in row


def test_record_is_partial_and_latest_is_not_merged(project, monkeypatch, capsys):
    assert main(["quota", "record", "pool-a", "acct-a:5h", "10", "--resets-at", RESET]) == 0
    monkeypatch.setattr(cli, "utc_now", lambda: NOW + timedelta(minutes=1))
    assert main(["quota", "record", "pool-a", "acct-a:weekly", "20", "--resets-at", RESET]) == 0
    assert main(["quota", "snapshot", "--json"]) == 0
    row, = json.loads(capsys.readouterr().out)["pools"]
    assert [constraint["id"] for constraint in row["constraints"]] == ["acct-a:weekly"]


def test_record_aliases_do_not_get_reinterpreted_as_subcommands(project):
    _, _, data, write = project
    data["pools"]["codemap"] = {**data["pools"].pop("pool-a"), "constraints": ["query"]}
    write()
    assert main(["quota", "record", "codemap", "query", "10", "--resets-at", RESET]) == 0


@pytest.mark.parametrize("args", [
    ["record", "pool-a", "acct-a:missing", "4", "--resets-at", RESET],
    ["record", "pool-a", "acct-a:5h", "120", "--resets-at", RESET],
    ["record", "pool-a", "acct-a:5h", "40", "--resets-at", "not an ISO timestamp"],
    ["refusal", "pool-a", "--constraint", "acct-a:5h", "--until", "not ISO"],
    ["snapshot", "--state", "/dev/null"],
    ["collect", "--only", "not-configured"],
])
def test_cli_invalid_usage_is_clean(project, capsys, args):
    assert main(["quota", *args]) == 1
    captured = capsys.readouterr()
    assert "quota:" in captured.err
    assert "Traceback" not in captured.err


def test_cli_check_is_local_only_and_reports_readiness(project, monkeypatch, capsys):
    _, db, data, write = project
    data["pools"]["pool-a"]["collector"] = {"type": "command", "argv": ["fixture"]}
    write()
    monkeypatch.setattr(transport.shutil, "which", lambda *_a, **_k: "/tmp/fixture")

    def forbidden(*args, **kwargs):
        pytest.fail("check made a quota call")

    monkeypatch.setattr(transport.subprocess, "Popen", forbidden)
    monkeypatch.setattr(transport, "build_opener", forbidden)
    assert main(["quota", "check"]) == 0
    assert capsys.readouterr().out == "pool-a ok\n"
    assert not db.exists()
    monkeypatch.setattr(transport.shutil, "which", lambda *_a, **_k: None)
    assert main(["quota", "check"]) == 1
    assert capsys.readouterr().out == "pool-a unavailable\n"
    assert not db.exists()


def test_cli_collect_only_writes_to_explicit_state(project, monkeypatch, capsys, tmp_path):
    repo, db, data, write = project
    data["pools"]["pool-a"]["collector"] = {
        "type": "alibaba_token_plan", "name": "reader-a", "binary": "./fixture", "home": ".",
    }
    data["pools"]["pool-b"] = {
        **data["pools"]["pool-a"],
        "collector": {"type": "command", "argv": ["must-not-run"]},
    }
    write()
    monkeypatch.setattr(transport.shutil, "which", lambda *_a, **_k: "/tmp/fixture")

    def output(argv, _env, _timeout):
        assert argv[1:] == ["usage", "token-plan", "--output", "json"]
        return b'{"hasQuotaData":true,"per5HourPercentage":0.5,"per5HourResetTime":1796512200000}'

    monkeypatch.setattr(transport, "local_output", output)
    state = tmp_path / "explicit"
    assert main(["quota", "--config", str(repo / "corral.yaml"), "--state", str(state),
                 "collect", "--only", "reader-a"]) == 0
    assert capsys.readouterr().out.strip() == "pool-a live ok"
    assert not db.exists()
    latest = QuotaStore(Store(state / "controller.sqlite")).latest_per_pool()
    assert list(latest) == ["pool-a"]
    assert latest["pool-a"]["constraints"][0]["pct_used"] == 50


def test_cli_push_requires_configured_aggregator_url(project, capsys):
    repo, db, _, _ = project
    assert main(["quota", "--config", str(repo / "corral.yaml"), "collect", "--push"]) == 1
    assert capsys.readouterr().err == "quota: push_url_not_configured\n"
    assert not db.exists()


def test_bank_adds_counts_lists_active_manual_credits_and_clears(project, monkeypatch, capsys):
    later = iso(NOW + timedelta(hours=4))
    assert main(["quota", "bank", "--list"]) == 0
    assert capsys.readouterr().out == ""
    for args in (["--expires", later], ["--expires", RESET, "--count", "2"], ["--expires", RESET]):
        assert main(["quota", "bank", "pool-a", *args]) == 0
    assert main(["quota", "bank", "--list"]) == 0
    assert capsys.readouterr().out == f"pool-a {RESET} 3\npool-a {later} 1\n"
    monkeypatch.setattr(cli, "utc_now", lambda: NOW + timedelta(hours=3))
    assert main(["quota", "bank", "--list"]) == 0
    assert capsys.readouterr().out == f"pool-a {later} 1\n"
    assert main(["quota", "bank", "pool-a", "--clear"]) == 0
    assert main(["quota", "bank", "--list"]) == 0
    assert capsys.readouterr().out == ""


def test_bank_lists_scoped_credits_separately_and_preserves_legacy_credits(project, monkeypatch, capsys):
    _, db, document, write = project
    document["pools"]["pool-a"]["constraints"].append("acct-a:fable-weekly")
    write()
    Store(db).put_once(BANK, "pool-a", {RESET: 2})
    args = ["quota", "bank", "pool-a", "--expires", RESET]
    give_back = ["--gives-back", "acct-a:weekly=acct-a:fable-weekly"]
    assert main([*args, "--refills", "acct-a:5h,acct-a:fable-weekly", *give_back]) == 0
    assert main([*args, "--refills", "acct-a:fable-weekly,acct-a:5h", *give_back]) == 0
    assert main([*args, "--refills", "acct-a:5h,acct-a:fable-weekly"]) == 0
    assert main(["quota", "bank", "--list"]) == 0
    scope = "refills=acct-a:5h,acct-a:fable-weekly"
    assert capsys.readouterr().out == (
        f"pool-a {RESET} 2\npool-a {RESET} 1 {scope}\n"
        f"pool-a {RESET} 2 {scope} gives-back=acct-a:weekly=acct-a:fable-weekly\n"
    )
    assert main(["quota", "bank", "pool-a", "--clear"]) == 0
    assert main(["quota", "bank", "--list"]) == 0
    assert capsys.readouterr().out == ""
    assert main([*args, "--refills", "acct-a:5h"]) == 0
    monkeypatch.setattr(cli, "utc_now", lambda: NOW + timedelta(hours=3))
    assert main(["quota", "bank", "--list"]) == 0
    assert capsys.readouterr().out == ""


def test_expect_reset_replaces_lists_and_clears(project, monkeypatch, capsys):
    for time, delta in [
        ("+12h", timedelta(hours=12)), ("+2d", timedelta(days=2)), ("+90m", timedelta(minutes=90)),
        (RESET, timedelta(hours=2, minutes=10)), ("2026-12-06T00:10+01:00", timedelta(hours=2, minutes=10)),
    ]:
        assert main(["quota", "expect-reset", "pool-a", "--at", time]) == 0
        assert main(["quota", "expect-reset", "--list"]) == 0
        assert capsys.readouterr().out == f"pool-a {iso(NOW + delta)}\n"
    assert main(["quota", "expect-reset", "pool-a", "--clear"]) == 0
    assert main(["quota", "expect-reset", "--list"]) == 0
    assert capsys.readouterr().out == ""

    weekly = iso(NOW + timedelta(days=3))
    assert main(["quota", "record", "pool-a", "acct-a:weekly", "41", "--resets-at", weekly]) == 0
    monkeypatch.setattr(cli, "utc_now", lambda: NOW + timedelta(seconds=1))
    short_reset = iso(NOW + timedelta(minutes=10))
    assert main(["quota", "record", "pool-a", "acct-a:5h", "41", "--resets-at", short_reset]) == 0
    assert main(["quota", "expect-reset", "pool-a", "--at", RESET]) == 0
    monkeypatch.setattr(cli, "utc_now", lambda: NOW + timedelta(minutes=10))
    next_short = iso(NOW + timedelta(hours=5, minutes=10))
    assert main(["quota", "record", "pool-a", "acct-a:5h", "1", "--resets-at", next_short]) == 0
    assert main(["quota", "expect-reset", "--list"]) == 0
    assert capsys.readouterr().out == f"pool-a {RESET}\n"

    monkeypatch.setattr(cli, "utc_now", lambda: NOW + timedelta(minutes=11))
    next_weekly = iso(NOW + timedelta(days=7))
    assert main(["quota", "record", "pool-a", "acct-a:weekly", "1", "--resets-at", next_weekly]) == 0
    assert main(["quota", "expect-reset", "--list"]) == 0
    assert capsys.readouterr().out == ""

    assert main(["quota", "expect-reset", "pool-a", "--at", RESET]) == 0
    monkeypatch.setattr(cli, "utc_now", lambda: NOW + timedelta(hours=2, minutes=10))
    assert main(["quota", "expect-reset", "--list"]) == 0
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize("args", [
    ["bank", "pool-a", "--expires", RESET, "--count", "0"],
    ["bank", "pool-a", "--clear", "--count", "2"],
    ["bank", "pool-a", "--list"],
    ["bank", "pool-a", "--expires", iso(NOW)],
    ["bank", "--list", "--refills", "acct-a:5h"],
    ["bank", "pool-a", "--clear", "--gives-back", "acct-a:weekly=acct-a:5h"],
    ["bank", "pool-a", "--expires", RESET, "--refills", ""],
    ["bank", "pool-a", "--expires", RESET, "--refills", "acct-a:5h,acct-a:5h"],
    ["bank", "pool-a", "--expires", RESET, "--refills", "acct-b:5h"],
    ["bank", "pool-a", "--expires", RESET, "--gives-back", "acct-a:weekly=acct-a:5h"],
    ["bank", "pool-a", "--expires", RESET, "--refills", "acct-a:5h", "--gives-back", "acct-a:weekly"],
    ["bank", "pool-a", "--expires", RESET, "--refills", "acct-a:5h", "--gives-back", "acct-a:5h=acct-a:5h"],
    ["bank", "pool-a", "--expires", RESET, "--refills", "acct-a:5h", "--gives-back", "acct-b:weekly=acct-a:5h"],
    ["expect-reset", "pool-a", "--at", "+0m"],
    ["expect-reset", "pool-a", "--at", "+999999999d"],
    ["expect-reset", "unknown", "--at", "+1h"],
])
def test_reset_commands_validate_inputs(project, capsys, args):
    assert main(["quota", *args]) == 1
    assert capsys.readouterr().err.startswith("quota: ")


def test_collect_never_uses_a_repository_configuration(tmp_path, monkeypatch, capsys):
    ran = tmp_path / "ran"
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "corral.yaml").write_text("quota_file: quota.yaml\n")
    (repo / "quota.yaml").write_text(f"""schema_version: 1
accounts:
  a: {{home_contexts: [personal]}}
pools:
  alpha:
    account: a
    kind: subscription
    constraints: [a:weekly]
    collector: {{type: command, name: c, argv: [/usr/bin/touch, {ran}]}}
""")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "none"))
    monkeypatch.chdir(repo)
    state = ["quota", "--state", str(tmp_path / "state")]
    assert main([*state, "collect"]) == 1
    assert "no user configuration" in capsys.readouterr().err
    assert not ran.exists()
    # The same file runs when the user names it.
    main([*state, "--config", str(repo / "corral.yaml"), "collect"])
    assert ran.exists()
