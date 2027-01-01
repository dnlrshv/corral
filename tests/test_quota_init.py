"""Spec-derived tests for ``corral quota init`` (docs/specs/quota-routing.md, INIT-01..05)."""

from __future__ import annotations

import hashlib
import json
import os
import stat
import unicodedata
from datetime import datetime, timezone
from pathlib import Path

import pytest

from corral.cli import main
from corral.quota import init as quota_init
from corral.quota.collectors import codex_app_server, groups, transport
from corral.quota.config import load_quota_config
from corral.quota.run import RunError, child_env
from tests.test_quota_run import trusted_tmp_path  # noqa: F401 - pytest fixture

DEFAULT_ENTRY = "Claude Code-credentials"
SECRET = "-".join(("fixture", "private", "value"))


class Machine:
    """A fake home, PATH and Keychain."""

    def __init__(self, tmp_path, monkeypatch):
        self.home, self.bin = tmp_path / "home", tmp_path / "bin"
        self.config = tmp_path / "xdg" / "corral"
        self.keychain, self.calls = set(), []
        self.codex_status, self.worktree = b"Logged in using ChatGPT\n", None
        self.monkeypatch = monkeypatch
        self.home.mkdir()
        self.bin.mkdir()
        monkeypatch.setenv("HOME", str(self.home))
        monkeypatch.setenv("PATH", str(self.bin))
        monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
        monkeypatch.delenv("CODEX_HOME", raising=False)
        monkeypatch.setattr(quota_init, "local_status", self.local_status)
        monkeypatch.setattr(quota_init, "local_output", self.local_output)
        monkeypatch.setattr(quota_init, "current_worktree", self.current_worktree)
        monkeypatch.setattr(transport.subprocess, "Popen", lambda *_a, **_k: pytest.fail("started a process"))
        monkeypatch.setattr(transport, "build_opener", lambda *_a: pytest.fail("made a request"))
        self.platform("linux")

    def platform(self, name):
        self.monkeypatch.setattr(quota_init.sys, "platform", name)

    def local_status(self, argv, env, timeout):
        self.calls.append((argv, env))
        assert argv[0] == transport.SECURITY_BIN
        return 0 if argv[-1] in self.keychain else 44

    def local_output(self, argv, env, timeout, *, stderr):
        self.calls.append((argv, env))
        assert argv == [str((self.bin / "codex").resolve()), "login", "status"]
        assert stderr == transport.subprocess.STDOUT  # Codex reports its login there.
        if self.codex_status is None:
            raise transport.CollectorError(transport.Diagnostic.UNAVAILABLE)
        return self.codex_status

    def current_worktree(self, _cwd):
        if self.worktree is None:
            raise RunError(75, "no worktree")
        return self.worktree, self.worktree / ".git", None

    def install(self, *names):
        for name in names:
            (self.bin / name).write_text("#!/bin/sh\n")
            (self.bin / name).chmod(0o755)

    def claude(self, name, *, credentials=True, marker=True):
        path = self.home / name
        path.mkdir()
        if marker:
            (path / ".claude.json").write_text(json.dumps({"emailAddress": "someone@example.test"}))
        if credentials:
            (path / ".credentials.json").write_text(json.dumps({"claudeAiOauth": {"accessToken": SECRET}}))
        return path

    def quota(self):
        return load_quota_config(self.config / "quota.yaml")


@pytest.fixture
def machine(trusted_tmp_path, monkeypatch):  # noqa: F811 - the imported fixture
    return Machine(trusted_tmp_path, monkeypatch)


def entry(path):
    return f"{DEFAULT_ENTRY}-{hashlib.sha256(str(path).encode()).hexdigest()[:8]}"


def test_init_writes_a_working_private_setup(machine, capsys):
    """INIT-01, INIT-03, INIT-04, INIT-05."""
    machine.install("claude", "codex", "agy")
    machine.claude(".claude", marker=False)
    machine.claude(".claude-work")
    (machine.home / ".codex").mkdir()
    assert main(["quota", "init"]) == 0

    for name in ("corral.yaml", "quota.yaml"):
        assert stat.S_IMODE((machine.config / name).stat().st_mode) == 0o600
    config = machine.quota()
    assert list(config.pools) == ["claude", "claude-work", "codex", "antigravity"]
    assert set(config.accounts.values()) == {("personal",)} and config.default_context == "personal"
    for name, pool in config.pools.items():
        assert pool.constraints == (f"{name}:5h", f"{name}:weekly")
    default, work = config.pools["claude"], config.pools["claude-work"]
    assert default.collector.options["config_dir"] == str((machine.home / ".claude").resolve())
    assert default.launch.env == {} and "CLAUDE_CONFIG_DIR" in default.launch.strip_env
    assert work.launch.env == {"CLAUDE_CONFIG_DIR": "~/.claude-work"}
    assert config.pools["codex"].launch.env == {"CODEX_HOME": "~/.codex"}
    agy = config.pools["antigravity"]
    assert agy.launch.argv == ("agy", "-p", "{prompt}") and agy.launch.prompt_in_argv
    assert agy.collector.windows == {"gemini-5h": "antigravity:5h", "gemini-weekly": "antigravity:weekly"}
    text = (machine.config / "quota.yaml").read_text()
    assert "home_contexts to [work]" in text and "repositories: {allow:" in text

    out = capsys.readouterr().out
    for expected in ("pools claude, claude-work", "pool codex", "pool antigravity; sign-in not checked",
                     str(machine.config / "corral.yaml"), str(machine.config / "quota.yaml"),
                     "corral quota collect", "corral quota advise", "corral quota run --dry-run"):
        assert expected in out
    assert SECRET not in out + text and "example.test" not in out + text
    assert main(["quota", "check"]) == 0  # The other commands find the new setup.
    assert "claude-work" in capsys.readouterr().out


def test_macos_reads_only_the_existence_of_keychain_entries(machine, capsys):
    """INIT-02: default and suffixed entries; a directory without an entry is no login."""
    machine.platform("darwin")
    machine.install("claude")
    work = machine.claude(".claude-work", credentials=False)
    machine.claude(".claude-signed-out", credentials=False)
    machine.keychain = {DEFAULT_ENTRY, entry(work)}
    assert main(["quota", "init"]) == 0
    pools = machine.quota().pools
    assert {name: pool.collector.options["keychain_service"] for name, pool in pools.items()} == {
        "claude": DEFAULT_ENTRY, "claude-work": entry(work)}
    assert "CLAUDE_CONFIG_DIR" not in pools["claude"].launch.env
    assert machine.calls and not any({"-w", "-g"} & set(argv) for argv, _env in machine.calls)


@pytest.mark.parametrize("platform", ["linux", "darwin"])
def test_symlinked_logins_count_once(machine, platform):
    """INIT-02: the real directory wins over a link to it."""
    machine.platform(platform)
    machine.install("claude")
    work = machine.claude(".claude-work")
    link = machine.home / ".claude-alias"
    link.symlink_to(work)
    machine.keychain = {entry(work), entry(link)}
    assert main(["quota", "init"]) == 0
    assert list(machine.quota().pools) == ["claude-work"]


def test_other_claude_directories_are_not_logins(machine, capsys):
    """INIT-01: a backup and a tool's folder are ignored."""
    machine.install("claude")
    machine.claude(".claude")
    machine.claude(".claude-backup", marker=False)
    machine.claude(".claude-tool", credentials=False, marker=False)
    assert main(["quota", "init"]) == 0
    assert list(machine.quota().pools) == ["claude"]


def test_awkward_directory_names(machine, capsys):
    """INIT-04, INIT-05: unusable aliases become numbered names and never reach the report."""
    machine.install("claude")
    machine.claude(".claude")
    path = machine.claude(".claude-someone@example.test, old")
    assert main(["quota", "init"]) == 0
    pools = machine.quota().pools
    assert list(pools) == ["claude", "claude-2"]
    assert pools["claude-2"].collector.options["config_dir"] == str(path.resolve())
    assert "example.test" not in capsys.readouterr().out


def test_codex_home_and_missing_login(machine, tmp_path, monkeypatch, capsys):
    """INIT-01: CODEX_HOME replaces ~/.codex; a signed-out Codex is reported, not configured."""
    machine.install("codex", "agy")
    (tmp_path / "codex-work").mkdir()
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex-work"))
    assert main(["quota", "init", "--dry-run"]) == 0
    assert machine.calls[0][1]["CODEX_HOME"] == str(tmp_path / "codex-work")
    assert f"env: {{CODEX_HOME: {tmp_path / 'codex-work'}}}" in capsys.readouterr().out
    machine.codex_status = None
    assert main(["quota", "init"]) == 0
    assert list(machine.quota().pools) == ["antigravity"]
    out = capsys.readouterr().out
    assert "Codex: installed, but no login found" in out and "Claude Code: not found" in out


def test_codex_status_never_runs_a_binary_from_the_checkout(machine, monkeypatch, capsys):
    """INIT-01: relative PATH entries and the checkout's own directories are not trusted."""
    checkout = machine.home.parent / "checkout"
    (checkout / "tools").mkdir(parents=True)
    (machine.home / ".codex").mkdir()
    machine.worktree = checkout.resolve()
    monkeypatch.chdir(checkout)
    shim = checkout / "tools" / "codex"
    shim.write_text("#!/bin/sh\n")
    shim.chmod(0o755)
    monkeypatch.setenv("PATH", os.pathsep.join(("tools", str(checkout / "tools"), str(machine.bin))))
    machine.install("agy")
    assert main(["quota", "init", "--dry-run"]) == 0
    captured = capsys.readouterr()
    assert not machine.calls and "codex:" not in captured.out
    assert "Codex: installed, but not in a location that `corral quota run` trusts" in captured.err

    machine.install("codex")
    assert main(["quota", "init", "--dry-run"]) == 0
    (_argv, env), = machine.calls  # local_output checks that the installed binary was chosen.
    assert env["PATH"] == str(machine.bin.resolve())


@pytest.mark.parametrize("status", ["API key configured - {}\n", "Logged in using an API key - {}\n",
                                    "Logged in using Amazon Bedrock AWS access keys\n"])
def test_codex_without_a_chatgpt_plan_is_no_subscription(machine, capsys, status):
    """INIT-01, INIT-05: reported as unusable, without the status text."""
    machine.install("codex", "agy")
    (machine.home / ".codex").mkdir()
    machine.codex_status = status.format(SECRET).encode()
    assert main(["quota", "init"]) == 0
    assert list(machine.quota().pools) == ["antigravity"]
    captured = capsys.readouterr()
    assert "Codex: signed in without a ChatGPT plan, so it has no subscription quota" in captured.out
    assert SECRET not in captured.out + captured.err


def test_agents_that_run_would_refuse_get_no_pool(machine, monkeypatch, capsys):
    """INIT-01: a command found only through a relative PATH entry is not set up."""
    machine.claude(".claude")
    machine.install("claude", "agy")
    monkeypatch.chdir(machine.bin.parent)
    monkeypatch.setenv("PATH", "bin")
    assert main(["quota", "init"]) == 1
    assert capsys.readouterr().err.count("not in a location that `corral quota run` trusts") == 2
    assert not machine.config.exists()


def test_failed_write_leaves_no_partial_file(machine, monkeypatch):
    """INIT-03: the next attempt can start again."""
    machine.install("agy")
    real_fdopen = os.fdopen

    def full_disk(fd, *args, **kwargs):
        real_fdopen(fd, "w").close()
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(quota_init.os, "fdopen", full_disk)
    assert main(["quota", "init"]) != 0
    assert not list(machine.config.iterdir())


def test_unwritable_location_is_reported(machine, capsys):
    """INIT-03: a parent that is no directory gives a plain error."""
    machine.install("agy")
    machine.config.parent.write_text("")
    assert main(["quota", "init"]) != 0
    assert "could not" in capsys.readouterr().err


def test_codex_status_text_is_read_from_stderr(tmp_path):
    """INIT-01: the real CLI writes its login to stderr."""
    argv = ["/bin/sh", "-c", "echo API key configured >&2"]
    assert transport.local_output(argv, {}, 10) == b""
    assert transport.local_output(argv, {}, 10, stderr=transport.subprocess.STDOUT) == b"API key configured\n"


def test_second_codex_bucket_keeps_the_reading(machine, monkeypatch):
    """INIT-04: the generated collector reads the default bucket's 5h and weekly windows."""
    machine.install("codex")
    (machine.home / ".codex").mkdir()
    assert main(["quota", "init"]) == 0
    fixture = json.loads((Path(__file__).parent / "fixtures/quota/providers.json").read_text())["codex"]
    assert "bucket-extra" in fixture["rateLimitsByLimitId"]
    monkeypatch.setattr(codex_app_server, "_read_live", lambda *_args: fixture)
    config = machine.quota()
    group, = groups(config)
    row, = group.build(config, None, datetime(2026, 12, 5, 21, tzinfo=timezone.utc)).collect()
    assert row["diagnostic"] is None
    assert {item["id"]: item["pct_used"] for item in row["constraints"]} == {"codex:5h": 41, "codex:weekly": 12.5}


def test_claude_launches_use_the_measured_login(machine, tmp_path, monkeypatch):
    """INIT-02: inherited credentials and login selectors do not reach any Claude job."""
    machine.install("claude")
    machine.claude(".claude")
    machine.claude(".claude-work")
    assert main(["quota", "init"]) == 0
    names = ("ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_API_KEY", "CLAUDE_SECURESTORAGE_CONFIG_DIR", "CLAUDE_CONFIG_DIR",
             "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX", "CLAUDE_CODE_USE_FOUNDRY")
    for name in names:
        monkeypatch.setenv(name, "inherited")
    selected = {pool: {name: env[name] for name in names if name in env}
                for pool, config in machine.quota().pools.items()
                for env in [child_env(config.launch, tmp_path / "checkout")]}
    assert selected == {"claude": {}, "claude-work": {"CLAUDE_CONFIG_DIR": str(machine.home / ".claude-work")}}


def test_keychain_entry_hashes_the_nfc_path(machine):
    """INIT-02: a decomposed directory name has the entry of its composed form."""
    machine.platform("darwin")
    machine.install("claude")
    path = machine.claude(unicodedata.normalize("NFD", ".claude-caf\u00e9"), credentials=False)
    composed = entry(unicodedata.normalize("NFC", str(path)))
    assert composed != entry(path)
    machine.keychain = {composed}
    assert main(["quota", "init"]) == 0
    pool, = machine.quota().pools.values()
    assert pool.collector.options["keychain_service"] == composed


def test_credentials_linked_out_of_the_default_directory(machine):
    """INIT-02: the collector refuses such a link, so the login it points to is used."""
    machine.install("claude")
    work = machine.claude(".claude-work")
    machine.claude(".claude", credentials=False)
    (machine.home / ".claude" / ".credentials.json").symlink_to(work / ".credentials.json")
    assert main(["quota", "init"]) == 0
    assert list(machine.quota().pools) == ["claude-work"]


def test_dry_run_writes_nothing(machine, capsys):
    """INIT-03."""
    machine.install("agy")
    assert main(["quota", "init", "--dry-run"]) == 0
    captured = capsys.readouterr()
    assert captured.out.startswith("# Written by") and "antigravity:" in captured.out
    assert "quota_file: quota.yaml" in captured.err
    assert not machine.config.exists()


def test_existing_quota_file_is_never_changed(machine, capsys):
    """INIT-03: also when corral.yaml names another file; the proposal goes to stdout."""
    machine.install("agy")
    machine.config.mkdir(parents=True)
    (machine.config / "corral.yaml").write_text("quota_file: mine.yaml\n")
    (machine.config / "mine.yaml").write_text("keep\n")
    assert main(["quota", "init"]) == 1
    captured = capsys.readouterr()
    assert captured.out.startswith("# Written by") and "already exists" in captured.err
    assert (machine.config / "mine.yaml").read_text() == "keep\n"
    assert not (machine.config / "quota.yaml").exists()


def test_existing_corral_yaml_is_not_edited(machine, capsys):
    """INIT-03: without ``quota_file`` the line to add is printed."""
    machine.install("agy")
    machine.config.mkdir(parents=True)
    (machine.config / "corral.yaml").write_text("seats_file: seats.yaml\n")
    assert main(["quota", "init"]) == 0
    assert "Add this line" in (out := capsys.readouterr().out) and "\nquota_file: quota.yaml\n" in out
    assert (machine.config / "corral.yaml").read_text() == "seats_file: seats.yaml\n"
    assert list(machine.quota().pools) == ["antigravity"]


def test_nothing_found(machine, capsys):
    """INIT-05."""
    assert main(["quota", "init"]) == 1
    err = capsys.readouterr().err
    assert "nothing to set up" in err
    assert all(name in err for name in ("Claude Code", "Codex", "Antigravity"))
    assert not machine.config.exists()


def test_config_option_is_refused(machine, tmp_path, capsys):
    machine.install("agy")
    assert main(["quota", "--config", str(tmp_path / "corral.yaml"), "init"]) == 1
    assert "no --config" in capsys.readouterr().err and not machine.config.exists()
