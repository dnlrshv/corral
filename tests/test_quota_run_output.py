import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from corral.quota.run_output import read_errors, read_output

sys.path.insert(0, str(Path(__file__).parent))
from test_quota_run import env, store, trusted_tmp_path  # noqa: E402, F401

CLAUDE, CODEX, AGY, QWEN = "claude-json-v1", "codex-jsonl-v1", "agy-json-v1", "qwen-json-v1"


def claude(usage=None, **changes):
    return {
        "type": "result", "subtype": "success", "is_error": False, "num_turns": 3, "result": "Done.\n",
        "session_id": "session-a",
        "usage": {
            "input_tokens": 2, "cache_creation_input_tokens": 20880, "cache_read_input_tokens": 12581,
            "output_tokens": 1137, "output_tokens_details": {"thinking_tokens": 1106}, **(usage or {}),
        },
        "modelUsage": {"model-a": {"inputTokens": 2}}, **changes,
    }


def message(text="Done.", phase="final_answer"):
    return {"type": "item.completed",
            "item": {"id": "item_0", "type": "agent_message", "text": text, "phase": phase}}


def completed(**usage):
    return {"type": "turn.completed", "usage": {
        "input_tokens": 14432, "cached_input_tokens": 11392, "cache_write_input_tokens": 0,
        "output_tokens": 46, "reasoning_output_tokens": 25, **usage,
    }}


def codex(*events):
    return [{"type": "thread.started", "thread_id": "thread-a"}, {"type": "turn.started"}, *events]


def agy(usage=None, **changes):
    return {
        "conversation_id": "conversation-a", "status": "SUCCESS", "response": "Done.",
        "duration_seconds": 2.5, "num_turns": 1,
        "usage": {"input_tokens": 10031, "output_tokens": 318, "thinking_tokens": 297,
                  "cache_read_tokens": 0, "total_tokens": 10349, **(usage or {})}, **changes,
    }


def qwen(**changes):
    return [
        {"type": "system", "subtype": "init", "uuid": "u0", "session_id": "s1", "cwd": "/work/repo",
         "tools": ["read_file"], "mcp_servers": [], "model": "model-q", "permission_mode": "yolo",
         "slash_commands": [], "qwen_code_version": "0.24.4", "agents": []},
        {"type": "assistant", "uuid": "u1", "session_id": "s1", "parent_tool_use_id": None,
         "message": {"model": "model-q", "usage": {"input_tokens": 1000, "output_tokens": 90,
                     "cache_read_input_tokens": 0, "total_tokens": 1090}, "content": []}},
        {"type": "user", "uuid": "u2", "session_id": "s1", "parent_tool_use_id": None,
         "message": {"content": [{"type": "tool_result", "tool_use_id": "t1", "content": "File content"}]}},
        {"type": "assistant", "uuid": "u3", "session_id": "s1", "parent_tool_use_id": None,
         "message": {"model": "model-q", "usage": {"input_tokens": 1200, "output_tokens": 10,
                     "cache_read_input_tokens": 900, "total_tokens": 1210}, "content": []}},
        {"type": "result", "subtype": "success", "uuid": "u4", "session_id": "s1", "is_error": False,
         "duration_ms": 9785, "duration_api_ms": 8833, "num_turns": 2, "result": "# Heading",
         "permission_denials": [],
         "usage": {"input_tokens": 2200, "output_tokens": 100, "cache_read_input_tokens": 900,
                   "total_tokens": 2300},
         "stats": {"models": {"model-q": {
             "api": {"totalRequests": 2, "totalErrors": 0, "totalLatencyMs": 8785},
             "tokens": {"prompt": 2200, "candidates": 100, "total": 2300, "cached": 900, "thoughts": 40},
         }}, "tools": {}, "files": {}}, **changes},
    ]


def encode(value):
    rows = value if isinstance(value, list) else [value]
    return "".join(json.dumps(row) + "\n" for row in rows).encode()


def fake_output(env, raw, output_format, *, after="", argv=(), **launch):  # noqa: F811
    sample = env["tmp"] / "sample"
    sample.write_bytes(raw)
    (env["bin"] / "fake-alpha").write_text(
        f"#!{sys.executable}\n"
        "import os, signal, sys, time\nfrom pathlib import Path\n"
        f"assert sys.argv[1:] == {list(argv)!r}\n"
        "sys.stdin.buffer.read()\n"
        f"sys.stdout.buffer.write(Path({str(sample)!r}).read_bytes())\n"
        "sys.stdout.buffer.flush()\n" + after)
    launch["argv"] = ["fake-alpha", *argv]
    if output_format is not None:
        launch["output_format"] = output_format
    env["configure"](alpha_launch=json.dumps(launch))


def command(env, *args):  # noqa: F811
    return [sys.executable, "-m", "corral.cli", "quota", "--state", str(env["state"]),
            "run", "--pin", "alpha", *args, "--", "task"]


def run(env, *args, **kwargs):  # noqa: F811
    return subprocess.run(command(env, *args), timeout=45, **kwargs)


@pytest.mark.parametrize("name, sample, expected, model, code", [
    (CLAUDE, claude(), (2, 12581, 20880, 1137, 1106, 3), "model-a", 5),
    (CODEX, codex(message(), completed()), (3040, 11392, 0, 46, 25, None), None, 0),
    (AGY, agy(), (10031, 0, None, 318, 297, None), None, 0),
    (AGY, agy({"input_tokens": 100, "cache_read_tokens": 900}), (100, 900, None, 318, 297, None), None, 0),
])
def test_measured_run(env, name, sample, expected, model, code):  # noqa: F811
    """USE-01, USE-02, USE-03, USE-04: print the answer, record counts, and preserve exit status."""
    fake_output(env, encode(sample), name, after=f"sys.exit({code})\n", argv=("--fake-json",))
    result = run(env, capture_output=True)
    assert result.returncode == code and result.stdout == b"Done.\n"
    (row,) = store(env).runs()
    assert row["exit_status"] == code and row["observed_model"] == model
    assert row["usage"] == dict(zip(("fresh_input", "cached_input", "cache_writes", "output", "reasoning", "turns"),
                                    expected, strict=True))


def test_raw_output_is_visible_during_launch(env):  # noqa: F811
    """USE-01: inherited stdout reaches the caller before the child exits."""
    raw = encode(agy())
    visible = env["tmp"] / "stdout"
    fake_output(env, raw, None, after=f"""
deadline = time.monotonic() + 30
while Path({str(visible)!r}).stat().st_size < {len(raw)} and time.monotonic() < deadline:
    time.sleep(0.01)
assert Path({str(visible)!r}).stat().st_size == {len(raw)}
""")
    with visible.open("wb") as stdout:
        result = run(env, stdout=stdout, stderr=subprocess.PIPE)
    assert result.returncode == 0 and visible.read_bytes() == raw
    assert store(env).runs()[0]["usage"] is None


def test_oversized_output_passes_through_raw(env):  # noqa: F811
    """USE-02: more than 8 MiB is printed as it is, without usage."""
    raw = encode(agy(response="x" * (8 * 1024 * 1024)))
    fake_output(env, raw, AGY)
    result = run(env, capture_output=True)
    assert result.returncode == 0 and result.stdout == raw
    assert store(env).runs()[0]["usage"] is None


def test_tool_that_does_not_wait_for_a_pipe_loses_nothing(env):  # noqa: F811
    """USE-02: Node-based tools write to a pipe without blocking and exit with the rest unsent."""
    answer = "x" * 300_000
    fake_output(env, b"", AGY, after=(
        "os.set_blocking(1, False)\n"
        f"os.write(1, {encode(agy(response=answer))!r})\nos._exit(0)\n"))
    result = run(env, capture_output=True)
    assert result.returncode == 0 and result.stdout.decode() == answer + "\n"
    assert store(env).runs()[0]["usage"]["output"] == 318


@pytest.mark.parametrize("name", ["fake-format", ["agy-json-v1"]])
def test_unknown_format_is_rejected(env, name):  # noqa: F811
    """USE-01: launch.output_format accepts only the named formats."""
    fake_output(env, b"", name)
    assert run(env, capture_output=True).returncode == 75
    assert not env["state"].exists()


@pytest.mark.parametrize("name", [None, AGY])
def test_refusal_still_uses_stderr(env, name):  # noqa: F811
    """USE-02: capturing stdout preserves stderr and the classification of a quick exit."""
    raw = b"unstructured stdout\n" * 8192
    fake_output(env, raw, name, refusal_patterns=["^usage limit$"], after=(
        "print('usage limit', file=sys.stderr)\nsys.exit(2)\n"))
    result = run(env, capture_output=True)
    assert result.returncode == 77 and result.stdout == raw
    assert result.stderr.splitlines()[0] == b"usage limit"
    (row,) = store(env).runs()
    assert (row["exit_status"], row["end_reason"], row["usage"]) == (2, "refused", None)


LIMIT = "You have reached your usage limit."


@pytest.mark.parametrize("name, sample, child, code", [
    (CLAUDE, claude(is_error=True, result=LIMIT), 1, 77),
    (CLAUDE, claude(is_error=True, result=LIMIT), 0, 77),
    (CODEX, codex({"type": "error", "message": LIMIT}), 1, 77),
    (CODEX, codex({"type": "turn.failed", "error": {"message": LIMIT}}), 1, 77),
    (CODEX, codex(message(LIMIT, "commentary"), {"type": "error", "message": "Model not found."}), 1, 1),
    (CLAUDE, claude(result=LIMIT), 1, 1),
    # QWN-06. Wrapped once more so encode() writes the event array as one JSON document.
    (QWEN, [qwen(is_error=True, result=LIMIT)], 0, 77),
    (QWEN, [qwen(result=LIMIT)], 1, 1),
])
def test_refusal_inside_json_output(env, name, sample, child, code):  # noqa: F811
    """USE-05: a refusal in the tool's error field counts, the same words in its answer do not."""
    fake_output(env, encode(sample), name, refusal_patterns=["^You have reached your usage limit.$"],
                after=f"sys.exit({child})\n")
    assert run(env, capture_output=True).returncode == code
    assert store(env).runs()[0]["end_reason"] == ("refused" if code == 77 else "failed")
    assert bool(store(env).cooldowns("alpha")) == (code == 77)


@pytest.mark.parametrize("name, raw, after, args, code, reason", [
    (AGY, b'{"status":\xff', "", (), 0, "completed"),
    (CODEX, encode(codex(message(), completed(), completed())), "", (), 0, "completed"),
])
def test_raw_fallback(env, name, raw, after, args, code, reason):  # noqa: F811
    """USE-04: unexpected or stopped output passes through once with unknown usage."""
    fake_output(env, raw, name, after=after)
    result = run(env, *args, capture_output=True)
    assert result.returncode == code and result.stdout == raw
    (row,) = store(env).runs()
    assert row["end_reason"] == reason and row["usage"] is row["observed_model"] is None


@pytest.mark.parametrize("reason, code", [("timeout", 78), ("interrupted", 130)])
def test_raw_fallback_on_stop(env, reason, code):  # noqa: F811
    raw = encode(claude())
    captured = env["tmp"] / "stdout-captured"
    if reason == "timeout":
        # Advance beyond the timeout only after the full output is written.
        args = ("--timeout", "1")
        after = f"Path({str(captured)!r}).touch()\ntime.sleep(30)\n"
    else:
        args = ()
        after = "os.kill(os.getppid(), signal.SIGINT)\ntime.sleep(30)\n"
    fake_output(env, raw, CLAUDE, after=after)
    bootstrap = f"""
import signal
import time
from pathlib import Path
from types import SimpleNamespace
from corral.cli import main
from corral.quota import run

captured = Path({str(captured)!r})

if {reason == "timeout"!r}:
    run.time = SimpleNamespace(monotonic=lambda: 2.0 if captured.exists() else 0.0, sleep=time.sleep)
else:
    signal.signal(signal.SIGINT, signal.default_int_handler)
raise SystemExit(main())
"""
    result = subprocess.run([sys.executable, "-c", bootstrap, *command(env, *args)[3:]],
                            capture_output=True, timeout=45)
    assert result.returncode == code and result.stdout == raw
    (row,) = store(env).runs()
    assert row["end_reason"] == reason and row["usage"] is row["observed_model"] is None


def test_slow_caller_gets_the_whole_answer(env):  # noqa: F811
    """USE-02: a caller that reads slowly does not lose output."""
    answer = "x" * 60_000
    fake_output(env, b"", AGY, after=(
        "sys.stderr.write('e' * 120_000)\nsys.stderr.flush()\n"
        f"sys.stdout.write({json.dumps(agy(response=answer))!r})\n"))
    visible = env["tmp"] / "stdout"
    with visible.open("wb") as stdout, subprocess.Popen(command(env), stdout=stdout, stderr=subprocess.PIPE) as process:
        while process.stderr.read1(8192):
            time.sleep(0.05)
    assert visible.read_text() == answer + "\n" and process.returncode == 0
    assert store(env).runs()[0]["usage"]["output"] == 318


def test_caller_that_stops_reading_keeps_the_status(env):  # noqa: F811
    """USE-02: a closed stdout does not change the child's exit status."""
    fake_output(env, encode(agy()), AGY, after="sys.exit(5)\n")
    reader, writer = os.pipe()
    os.close(reader)
    try:
        assert run(env, stdout=writer, stderr=subprocess.PIPE).returncode == 5
    finally:
        os.close(writer)


def test_codex_prints_last_final_answer():
    """USE-03: select the last final answer and skip commentary."""
    sample = codex(message("First."), message("Last."), message("Working.", "commentary"), completed())
    assert read_output(CODEX, encode(sample)).answer == "Last."


@pytest.mark.parametrize("models", [{}, {"model-a": {}, "model-b": {}}])
def test_claude_model_needs_exactly_one_entry(models):
    """USE-03: report an observed model only when modelUsage identifies one."""
    assert read_output(CLAUDE, encode(claude(modelUsage=models))).observed_model is None


def test_missing_optional_counts_are_null():
    """USE-04: missing optional counts are null."""
    sample = agy() | {"usage": {"input_tokens": 2, "output_tokens": 5}}
    assert read_output(AGY, encode(sample)).usage == {
        "fresh_input": 2, "cached_input": None, "cache_writes": None,
        "output": 5, "reasoning": None, "turns": None,
    }


@pytest.mark.parametrize("name, sample", [
    (CLAUDE, claude(is_error=True)),
    (AGY, agy(status="ERROR")),
    (AGY, agy(response="")),
    (AGY, agy({"cache_read_tokens": None})),
    (AGY, agy({"input_tokens": True})),
    (CODEX, codex(message(), completed(input_tokens=1, cached_input_tokens=2))),
])
def test_unexpected_values(name, sample):
    """USE-03, USE-04: unexpected statuses, empty answers and bad counts are rejected."""
    assert read_output(name, encode(sample)) is None


def test_qwen_measured_run(env):  # noqa: F811
    """QWN-01 through QWN-05: accept the format and record the final result."""
    fake_output(env, json.dumps(qwen(), indent=2).encode(), QWEN, argv=("--output-format", "json"))
    result = run(env, capture_output=True)
    assert result.returncode == 0 and result.stdout == b"# Heading\n"
    (row,) = store(env).runs()
    assert row["observed_model"] == "model-q"
    assert row["usage"] == {
        "fresh_input": 1300, "cached_input": 900, "cache_writes": None,
        "output": 100, "reasoning": 40, "turns": 2,
    }


def test_qwen_missing_optional_counts():
    """QWN-04: missing cache, thoughts and turns are null."""
    sample = qwen(usage={"input_tokens": 2200, "output_tokens": 100}, stats={"models": {"model-q": {"tokens": {}}}})
    del sample[-1]["num_turns"]
    assert read_output(QWEN, json.dumps(sample).encode()).usage == {
        "fresh_input": 2200, "cached_input": None, "cache_writes": None,
        "output": 100, "reasoning": None, "turns": None,
    }


@pytest.mark.parametrize("sample", [
    pytest.param(qwen(usage={"input_tokens": 10, "cache_read_input_tokens": 11, "output_tokens": 1}),
                 id="cache-exceeds-input"),
    pytest.param([*qwen(), {"type": "user"}], id="result-not-last"),
    pytest.param([*qwen(), qwen()[-1]], id="two-results"),
    pytest.param(qwen()[:-1], id="no-result"),
    pytest.param(qwen(is_error=True, result=LIMIT), id="error-result"),
    pytest.param(qwen(subtype="error"), id="non-success-subtype"),
    pytest.param(qwen()[-1], id="not-an-array"),
    pytest.param([None, *qwen()], id="non-object-event"),
])
def test_qwen_raw_fallback(env, sample):  # noqa: F811
    """QWN-02, QWN-03, QWN-04, QWN-06: unexpected output passes through raw."""
    raw = json.dumps(sample).encode()
    fake_output(env, raw, QWEN)
    result = run(env, capture_output=True)
    assert result.returncode == 0 and result.stdout == raw
    (row,) = store(env).runs()
    assert row["usage"] is row["observed_model"] is None


@pytest.mark.parametrize("sample, expected", [
    (qwen(is_error=True, result=LIMIT), [LIMIT]),
    (qwen(is_error=False, result=LIMIT), []),
    (qwen(is_error=True, result=123), []),
    ([*qwen(is_error=True, result=LIMIT), {"type": "user"}], []),
])
def test_qwen_read_errors(sample, expected):
    """QWN-02, QWN-06: match refusal patterns against a valid array's final error string."""
    assert read_errors(QWEN, json.dumps(sample).encode()) == expected


@pytest.mark.parametrize("init_model, stats_model, expected", [
    ("model-init", "model-stats", "model-init"),
    ("unsafe model", "model-stats", "model-stats"),
    ("unsafe model", "unsafe model", None),
])
def test_qwen_observed_model(init_model, stats_model, expected):
    """QWN-05: prefer a safe init alias and keep counts even without a safe alias."""
    sample = qwen(stats={"models": {stats_model: {"tokens": {"thoughts": 40}}}})
    sample[0]["model"] = init_model
    measured = read_output(QWEN, json.dumps(sample).encode())
    assert measured.observed_model == expected
    assert measured.usage["fresh_input"] == 1300
    assert measured.usage["reasoning"] == 40
