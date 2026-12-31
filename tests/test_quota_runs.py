"""Attempt records, ``quota outcome`` and ``quota runs`` (docs/specs/quota-routing.md section 13.8)."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import sys
from datetime import timedelta
from pathlib import Path

import pytest

from corral.cli import main as corral_main
from corral.execution.store import Store
from corral.quota.engine import EngineParams
from corral.quota.schema import QuotaError, iso
from corral.quota.store import ASSIGNMENT, KEEP_RECORDS, RUN, QuotaStore

sys.path.insert(0, str(Path(__file__).parent))
from test_quota_engine import NOW  # noqa: E402
from test_quota_run import env, run_cli, store, trusted_tmp_path  # noqa: E402, F401

FIELDS = {
    "job_id", "attempt", "pool", "role", "context", "task_key", "harness", "tier", "read_only",
    "started_at", "ended_at", "end_reason", "exit_status", "prompt_bytes", "prompt_sha256", "rules_digest",
    "requested_model", "requested_effort", "observed_model", "usage", "outcomes",
}
LABELLED = ("{argv: [fake-alpha, --flag-secret], refusal_patterns: ['usage limit'], "
            "harness: tool-a, tier: high, requested_model: vendor/model-a, requested_effort: level-2}")


def quota(env, *args):  # noqa: F811
    return corral_main(["quota", "--state", str(env["state"]), *args])


def summary(env, capsys, *args):  # noqa: F811
    capsys.readouterr()
    assert quota(env, "runs", *args, "--format", "json") == 0
    return json.loads(capsys.readouterr().out)["groups"]


def seed(quota_store, job, *, pool="a", at=NOW, usage=None, **labels):
    """Record one attempt without launching anything."""
    row = dict.fromkeys(FIELDS) | {"job_id": job, "attempt": 1, "pool": pool, "started_at": iso(at),
                                   "usage": usage, "outcomes": []} | labels
    return quota_store.reserve({pool: 1.0}, job_id=job, attempt=1, size=1, role=None, context=None, at=at,
                               params=EngineParams(), run=lambda _: row)


@pytest.mark.parametrize("mode, args, code, reason, exit_status", [
    ("ok", (), 0, "completed", 0),
    ("fail", (), 5, "failed", 5),
    ("refuse", (), 77, "refused", 2),
    ("stall", ("--timeout", "0.2"), 78, "timeout", None),
    ("spawn", (), 76, "spawn_failure", None),
    ("interrupt", (), 130, "interrupted", None),
])
def test_each_ending_gives_one_complete_row(env, monkeypatch, mode, args, code, reason, exit_status):  # noqa: F811
    """REC-01, REC-02: one finished row per attempt, holding only the listed fields."""
    env["configure"](alpha_launch=LABELLED)
    monkeypatch.setenv("FAKE_ALPHA", mode)
    if mode == "spawn":
        (env["bin"] / "fake-alpha").write_text("#!/nonexistent/interpreter\n")
    if mode == "interrupt":
        def interrupted(*_args):
            raise KeyboardInterrupt
        monkeypatch.setattr("corral.quota.run.launch_once", interrupted)
    assert run_cli(env, "--pin", "alpha", "--role", "review", "--task-key", "change-42", *args, "--", "täsk") == code
    (row,) = store(env).runs()
    (reservation,) = store(env).assignments()
    assert row.keys() == FIELDS
    assert row["job_id"] == reservation["job_id"] and row["attempt"] == 1
    assert (row["end_reason"], row["exit_status"]) == (reason, exit_status)
    assert row["started_at"] == reservation["at"] and row["ended_at"]
    assert (row["pool"], row["role"], row["context"], row["task_key"]) == ("alpha", "review", "personal", "change-42")
    assert (row["harness"], row["tier"], row["read_only"]) == ("tool-a", "high", False)
    assert (row["requested_model"], row["requested_effort"]) == ("vendor/model-a", "level-2")
    assert row["prompt_bytes"] == 5 and row["prompt_sha256"] == hashlib.sha256("täsk".encode()).hexdigest()
    assert row["rules_digest"] is row["observed_model"] is row["usage"] is None and row["outcomes"] == []
    (key,) = store(env).store.records(RUN)
    assert key == f"{row['started_at']}!{row['job_id']}!1"


def test_retry_gives_a_row_per_attempt_and_dry_runs_and_early_failures_none(env, monkeypatch):  # noqa: F811
    """REC-01: every attempt has its own row; nothing is written before a reservation."""
    assert run_cli(env, "--task-key", "not a label", "--", "task") == 75
    assert run_cli(env, "--pin", "missing", "--", "task") == 75
    assert not env["state"].exists()
    store(env)
    assert run_cli(env, "--dry-run", "--", "task") == 0
    assert store(env).runs() == []
    monkeypatch.setenv("FAKE_ALPHA", "refuse")
    monkeypatch.setenv("FAKE_BETA", "refuse")
    assert run_cli(env, "--replay-safe", "--", "task") == 77
    rows = sorted(store(env).runs(), key=lambda row: row["attempt"])
    assert [(row["attempt"], row["end_reason"]) for row in rows] == [(1, "refused"), (2, "refused")]
    assert rows[0]["job_id"] == rows[1]["job_id"] and rows[0]["pool"] != rows[1]["pool"]


def test_no_content_reaches_the_store_and_new_state_is_private(env, monkeypatch):  # noqa: F811
    """REC-02: no prompt, answer, argv, environment, path or provider error text; a new state file is 0600."""
    env["configure"](alpha_launch=LABELLED)
    monkeypatch.setenv("EXTRA_LOGIN", "env-secret")
    for mode, code in (("stdout", 2), ("refuse", 77)):  # "usage limit" on stdout, then on stderr
        monkeypatch.setenv("FAKE_ALPHA", mode)
        assert run_cli(env, "--pin", "alpha", "--", "prompt-secret") == code
    assert len(store(env).runs()) == 2
    path = env["state"] / "controller.sqlite"
    assert path.stat().st_mode & 0o777 == 0o600
    raw = path.read_bytes()
    for secret in ("prompt-secret", "flag-secret", "env-secret", "usage limit", str(env["repo"]), "fake-alpha"):
        assert secret.encode() not in raw


def test_labels_must_be_safe(env):  # noqa: F811
    """REC-02: labels from the configuration pass the same check as every other alias."""
    env["configure"](alpha_launch="{argv: [fake-alpha], requested_model: 'someone@example.com'}")
    assert run_cli(env, "--pin", "alpha", "--", "task") == 75


def test_outcomes_append_and_the_last_one_counts(env, capsys):  # noqa: F811
    """REC-03: earlier outcomes stay, the latest counts, and exit 0 alone stays unknown."""
    assert run_cli(env, "--pin", "alpha", "--", "task") == 0
    job = store(env).runs()[0]["job_id"]
    (group,) = summary(env, capsys)
    assert group["outcomes"] == {"unknown": 1} and group["unknown_outcome_share"] == 1
    assert quota(env, "outcome", job, "1", "accepted") == 0
    assert quota(env, "outcome", job, "1", "rejected") == 0
    (row,) = store(env).runs()
    assert [item["outcome"] for item in row["outcomes"]] == ["accepted", "rejected"]
    assert all(item.keys() == {"at", "outcome"} for item in row["outcomes"])
    (group,) = summary(env, capsys)
    assert group["outcomes"] == {"rejected": 1} and group["unknown_outcome_share"] == 0
    assert quota(env, "outcome", job, "2", "accepted") == 1
    assert "no recorded run" in capsys.readouterr().err


def test_summary_groups_filters_and_sums(env, capsys):  # noqa: F811
    """REC-04: groups, filters, shares, and sums that name the number of runs behind them."""
    records = store(env)
    usage = dict.fromkeys(("fresh_input", "cached_input", "cache_writes", "output", "reasoning", "turns"))
    seed(records, "j1", usage=usage | {"output": 10, "fresh_input": 3}, requested_model="m-1", end_reason="completed")
    seed(records, "j2", usage=usage | {"output": 5}, requested_model="m-1", task_key="t", end_reason="failed")
    seed(records, "j3", requested_model="m-2", end_reason="completed")
    seed(records, "j4", pool="b", at=NOW - timedelta(days=20))
    (first, second) = summary(env, capsys, "--since", "14d", "--by", "pool,model")
    assert first["group"] == {"pool": "a", "model": "m-1"} and second["group"] == {"pool": "a", "model": "m-2"}
    assert first["n"] == 2 and first["end_reasons"] == {"completed": 1, "failed": 1}
    assert first["sums"] == {"output": {"sum": 15, "runs": 2}, "fresh_input": {"sum": 3, "runs": 1}}
    assert first["unknown_usage_share"] == 0 and second["unknown_usage_share"] == 1 and second["sums"] == {}
    assert [group["n"] for group in summary(env, capsys, "--task-key", "t")] == [1]
    assert [group["n"] for group in summary(env, capsys)] == [3, 1]
    assert quota(env, "runs", "--by", "pool,model") == 0
    line = capsys.readouterr().out.splitlines()[0]
    for part in ("pool=a model=m-1", "n=2", "completed 1, failed 1", "unknown 2", "output 15 (2 runs)",
                 "fresh_input 3 (1 runs)", "unknown usage 0%", "unknown outcome 100%"):
        assert part in line
    assert quota(env, "runs", "--by", "job_id") == 1


def test_empty_store_gives_an_empty_summary(env, capsys):  # noqa: F811
    """REC-04: no runs is an empty summary, not an error."""
    assert summary(env, capsys) == []
    assert quota(env, "runs") == 0
    assert capsys.readouterr().out == "No recorded runs.\n"


def test_retention_keeps_sixty_days_and_run_rows_do_not_change_routing(tmp_path):
    """REC-05: run and assignment rows go by age, never by count, and run rows never influence the picks."""
    recorded, plain = (QuotaStore(Store(tmp_path / name)) for name in ("recorded.sqlite", "plain.sqlite"))
    old, kept = (iso(NOW - KEEP_RECORDS + timedelta(minutes=m)) for m in (-1, 1))
    assignment = json.dumps({"pool": "elsewhere", "size": 1, "at": kept})
    with recorded.store.transaction() as db:
        db.executemany("INSERT INTO records VALUES(?,?,?)", [
            *((RUN, f"{kept}!{i:05d}!1", "{}") for i in range(6000)),
            (RUN, f"{old}!gone!1", "{}"), (ASSIGNMENT, f"{old}!gone!1", assignment),
            (ASSIGNMENT, f"{kept}!stays!1", assignment)])

    def picks(quota_store, run):
        return [quota_store.reserve({"a": 0.6, "b": 0.4}, job_id=f"j{i}", attempt=1, size=1, role=None, context=None,
                                    at=NOW + timedelta(seconds=i), params=EngineParams(), run=run) for i in range(10)]

    assert picks(recorded, lambda pool: {"pool": pool}) == picks(plain, None)
    keys = list(recorded.store.records(RUN))
    assert len(keys) == 6010 and keys[0].split("!")[1] == "00000" and "!j9!" in keys[-1]
    assert [key.split("!")[1] for key in recorded.store.records(ASSIGNMENT)] == ["stays", *(f"j{i}" for i in range(10))]


def test_finishing_an_attempt_touches_only_that_attempt(tmp_path):
    """A job ID that ends like another one, or another attempt number, is a different record."""
    quota_store = QuotaStore(Store(tmp_path / "state.sqlite"))
    for job in ("job", "x-job", "job-1"):
        seed(quota_store, job)
    quota_store.append_outcome("job", 1, "accepted", NOW)
    assert {row["job_id"]: len(row["outcomes"]) for row in quota_store.runs()} == {"job": 1, "x-job": 0, "job-1": 0}
    with pytest.raises(QuotaError):
        quota_store.append_outcome("job", 11, "accepted", NOW)


@pytest.mark.parametrize("mode, code", [("ok", 0), ("fail", 5), ("refuse", 77)])
def test_failed_final_write_keeps_the_status(env, monkeypatch, capsys, mode, code):  # noqa: F811
    """REC-06: a Store failure at the end prints a fixed warning and does not hide the result."""
    def broken(*_args, **_kwargs):
        raise sqlite3.OperationalError("secret detail")

    monkeypatch.setenv("FAKE_ALPHA", mode)
    monkeypatch.setattr(QuotaStore, "set_reservation_status", broken)
    assert run_cli(env, "--pin", "alpha", "--", "task") == code
    err = capsys.readouterr().err
    assert "warning: could not record the end of this run" in err and "secret detail" not in err
