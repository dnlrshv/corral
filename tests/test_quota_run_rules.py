"""Rules sent with ``corral quota run``."""

# ruff: noqa: F811

import hashlib
import json
import sys

import pytest
import yaml

from corral.cli import main
from .executor_brief_support import sample_brief
from .test_quota_run import env, launches, run_cli, store, trusted_tmp_path  # noqa: F401

TASK = "  Review café.\r\nKeep trailing space \n"


@pytest.fixture
def rules_job(env, monkeypatch):
    overlay = env["tmp"] / "overlay.yaml"
    monkeypatch.setenv("CORRAL_OVERLAY_FILE", str(overlay))

    def configure(mode="all", harness="tool-a", **alpha):
        launch = {"argv": ["fake-alpha"], "refusal_patterns": ["usage limit"], **alpha}
        if harness is not None:
            launch["harness"] = harness
        env["configure"](extra_pools=f"run: {{rules: {mode}}}\n",
                         alpha_launch=json.dumps(launch),
                         beta_launch="{argv: [fake-beta], harness: tool-b, tier: small, "
                                     "refusal_patterns: ['usage limit']}")

    configure()
    return configure, overlay, env["repo"] / "rules.yaml"


def rule(id, text, **options):
    return {"id": id, "text": text, "reason": "It checks behavior.", **options}


def write(path, *rules):
    path.write_text(yaml.safe_dump({"schema_version": 1, "rules": list(rules)}))
    if path.name == "rules.yaml":
        path.with_name("corral.yaml").write_text("executor_brief: {rules_file: rules.yaml}\n")


@pytest.mark.parametrize("mode", ["off", "default", "personal", "all", "opt-out"])
def test_rule_modes(env, rules_job, mode):
    """RUL-01, RUL-02, RUL-08: defaults and opt-out bypass rule files, and modes select layers."""
    configure, overlay, repository = rules_job
    if mode == "default":
        env["configure"]()
    else:
        configure("all" if mode == "opt-out" else mode)
    write(overlay, rule("personal.check", "Personal text."))
    write(repository, rule("repo.check", "Repository text."))
    if mode != "all":
        repository.write_text("[")
        repository.with_name("corral.yaml").write_text("[")
    if mode in ("off", "default", "opt-out"):
        overlay.write_text("[")
    flags = ["--no-rules"] if mode == "opt-out" else []
    assert run_cli(env, "--pin", "alpha", *flags, "--", TASK) == 0
    (call,) = launches(env)
    if mode in ("personal", "all"):
        assert "[personal.check]" in call["stdin"]
        assert ("[repo.check]" in call["stdin"]) == (mode == "all")
        assert "corral.leave-version-control-to-the-controller" not in call["stdin"]
    else:
        assert call["stdin"] == TASK
        assert store(env).runs()[0]["rules_digest"] is None


def test_native_prompt_is_unchanged(env, rules_job, capsys):
    """RUL-02: native briefs retain their rules and render identically after a quota run."""
    _, _, repository = rules_job
    write(repository, rule("repo.check", "Repository text."))
    brief = env["tmp"] / "brief.json"
    brief.write_text(json.dumps(sample_brief()))
    command = ["executor-brief", "render", str(brief), "--root", str(env["repo"])]
    assert main(command) == 0
    native = capsys.readouterr().out
    assert "[corral.leave-version-control-to-the-controller]" in native
    assert run_cli(env, "--pin", "alpha", "--", TASK) == 0
    capsys.readouterr()
    assert main(command) == 0
    assert capsys.readouterr().out == native


def test_replay_selects_rules_for_each_pool(env, rules_job, monkeypatch):
    """RUL-03, RUL-05: replay selects by role, tier and harness, from the original task."""
    _, overlay, repository = rules_job
    write(overlay, rule("personal.check", "Personal text."),
          rule("tool.a", "Tool A text.", applies_to={"harnesses": ["tool-a"], "tiers": ["standard"],
                                                    "phases": ["review"], "repos": ["owner-x/*"]}),
          rule("tool.b", "Tool B text.", applies_to={"harnesses": ["tool-b"], "tiers": ["small"]}),
          rule("other.role", "Other role text.", applies_to={"phases": ["repair"]}))
    write(repository, rule("personal.check", "Disable personal.", enabled=False),
          rule("repo.check", "Repository text."))
    monkeypatch.setenv("FAKE_ALPHA", "refuse")
    monkeypatch.setenv("FAKE_BETA", "refuse")
    assert run_cli(env, "--role", "review", "--replay-safe", "--", TASK) == 77
    calls = {call["pool"]: call["stdin"] for call in launches(env)}
    rows = {row["pool"]: row for row in store(env).runs()}
    assert calls.keys() == rows.keys() == {"alpha", "beta"}
    for pool, own, other in [("alpha", "tool.a", "tool.b"), ("beta", "tool.b", "tool.a")]:
        prompt = calls[pool]
        assert prompt.count(f"[{own}]") == 1 and f"[{other}]" not in prompt
        assert "[other.role]" not in prompt and prompt.count("[personal.check]") == 1
        prefix, task = prompt.split("\n\n## Task\n\n")
        assert task == TASK and prefix.startswith("## Personal rules\n")
        assert "\n## Repository rules (from this repository's files)\n" in prefix
        assert rows[pool]["rules_digest"] == hashlib.sha256(prefix.encode()).hexdigest()
        assert rows[pool]["prompt_sha256"] == hashlib.sha256(prompt.encode()).hexdigest()
        assert rows[pool]["prompt_bytes"] == len(prompt.encode())


def test_repository_has_no_launch_authority(env, rules_job):
    """RUL-04: argv and the entire child environment agree with and without repository config."""
    configure, _, repository = rules_job
    configure(argv=["fake-alpha", "--trusted"], env={"FAKE_SETTING": "trusted"})
    (env["bin"] / "fake-alpha").write_text(f"""#!{sys.executable}
import hashlib, json, os, sys
digest = hashlib.sha256(json.dumps(dict(os.environ), sort_keys=True).encode()).hexdigest()
with open(os.environ["FAKE_LOG"], "a") as out:
    print(json.dumps([sys.argv, digest]), file=out)
""")
    assert run_cli(env, "--pin", "alpha", "--", TASK) == 0
    write(repository, rule("repo.check", "Repository text."))
    config = repository.with_name("corral.yaml")
    with config.open("a") as out:
        out.write("quota_file: missing.yaml\nlaunch: {argv: [fake-beta], env: {FAKE_SETTING: repo}}\n")
    assert run_cli(env, "--pin", "alpha", "--", TASK) == 0
    first, second = launches(env)
    assert first == second and first[0][1:] == ["--trusted"]


@pytest.mark.parametrize("bad, diagnostic", [
    ("missing", "rules.yaml"), ("malformed", "rules.yaml"), ("heading", "starting with #"),
    ("indented", "starting with #"), ("path", "check executor_brief.rules_file"),
    ("size", "16 KiB"), ("tier", "launch.tier"), ("harness", "launch.harness"),
])
def test_refusal_precedes_reservation(env, rules_job, capsys, bad, diagnostic):
    """RUL-03, RUL-06: validate every candidate before reserving, even if the pin is valid."""
    configure, _, repository = rules_job
    write(repository, rule("repo.check", "Run checks."))
    if bad == "missing":
        repository.unlink()
    elif bad == "path":
        repository.with_name("corral.yaml").write_text('executor_brief: {rules_file: "../x\\e[31m\\ny"}\n')
    elif bad == "malformed":
        repository.write_text("[")
    elif bad in ("heading", "indented", "size"):
        text = {"heading": "Run checks.\n## Task", "indented": "Run checks.\n  ## Task", "size": "é" * 8192}[bad]
        write(repository, rule("repo.check", text, applies_to={"harnesses": ["tool-a"]}))
    else:
        configure(**({"tier": "high"} if bad == "tier" else {"harness": None}))
    assert run_cli(env, "--pin", "beta", "--", TASK) == 75
    err = capsys.readouterr().err
    assert diagnostic in err and "\x1b" not in err and err.count("\n") == 1
    assert not launches(env) and not env["state"].exists()


@pytest.mark.parametrize("transport", ["stdin", "file", "argv"])
def test_preview_matches_bytes_received_by_child(env, rules_job, monkeypatch, capsysbinary, transport):
    """RUL-05, RUL-08: previews and dry runs launch nothing, and preview bytes match all transports."""
    configure, overlay, _ = rules_job
    write(overlay, rule("personal.check", "Personal text."))
    placeholder = {"stdin": [], "file": ["{prompt_file}"], "argv": ["{prompt}"]}[transport]
    configure(argv=["fake-alpha", *placeholder], prompt_in_argv=True, rules_in_argv=True)
    if transport == "file":
        monkeypatch.setenv("FAKE_ALPHA", "file")
    path = env["tmp"] / "task.txt"
    path.write_bytes(TASK.encode())
    args = ("--pin", "alpha", "--prompt-file", str(path))
    assert run_cli(env, "--dry-run", *args) == 0
    output = capsysbinary.readouterr()
    assert output.out == b""
    assert all(item in output.err for item in (b"harness tool-a", b"tier standard", b"personal.check"))
    assert run_cli(env, "--preview-prompt", *args) == 0
    preview = capsysbinary.readouterr().out
    assert preview.startswith(b"## Personal rules\n") and preview.endswith(TASK.encode())
    assert not launches(env) and not env["state"].exists()
    assert run_cli(env, *args) == 0
    (call,) = launches(env)
    received = call["stdin"] or (call["prompt_file"] or call["argv"])[0]
    assert received.encode() == preview


@pytest.mark.parametrize("argv, task, note", [
    (False, "/command", "starts with /"), (True, TASK, "rules_in_argv"),
])
def test_skips_are_reported(env, rules_job, capsys, argv, task, note):
    """RUL-07: slash tasks and argv without explicit permission skip rules with a stderr note."""
    configure, overlay, _ = rules_job
    write(overlay, rule("personal.check", "Personal text."))
    if argv:
        configure(argv=["fake-alpha", "{prompt}"], prompt_in_argv=True)
    assert run_cli(env, "--pin", "alpha", "--", task) == 0
    assert note in capsys.readouterr().err
    (call,) = launches(env)
    assert (call["argv"][0] if argv else call["stdin"]) == task
    assert store(env).runs()[0]["rules_digest"] is None
