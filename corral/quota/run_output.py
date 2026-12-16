"""Strict readers for a tool's own JSON output: the final answer and its token counts."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from corral.quota.schema import QuotaError, load_json, safe_alias


@dataclass(frozen=True)
class RunOutput:
    answer: str
    usage: dict[str, int | None]
    observed_model: str | None = None


def read_output(output_format: str, raw: bytes | bytearray) -> RunOutput | None:
    """Return None when anything is unexpected; the caller then prints the raw bytes."""
    try:
        return FORMATS[output_format](raw)
    except (QuotaError, UnicodeError):
        return None


def read_errors(output_format: str, raw: bytes | bytearray) -> list[str]:
    """The tool's own error messages. These tools report some only on stdout in JSON mode."""
    try:
        if output_format == "claude-json-v1":
            row = _object(load_json(raw, limit=len(raw)))
            messages = [row.get("result")] if row.get("is_error") is True else []
        elif output_format == "codex-jsonl-v1":
            events = [_object(load_json(line, limit=len(line))) for line in raw.splitlines()]
            messages = [event.get("message") for event in events if event.get("type") == "error"]
            messages += [_object(event.get("error")).get("message")
                         for event in events if event.get("type") == "turn.failed"]
        else:
            messages = []
    except QuotaError:
        return []
    return [text for text in messages if isinstance(text, str)]


def _claude(raw: bytes | bytearray) -> RunOutput:
    row = _object(load_json(raw, limit=len(raw)))
    _require(row.get("type") == "result" and row.get("subtype") == "success" and row.get("is_error") is False)
    usage = _object(row.get("usage"))
    return RunOutput(_answer(row.get("result")), _usage(
        fresh_input=_count(usage, "input_tokens"),
        cached_input=_optional(usage, "cache_read_input_tokens"),
        cache_writes=_optional(usage, "cache_creation_input_tokens"),
        output=_count(usage, "output_tokens"),
        reasoning=_optional(_object(usage.get("output_tokens_details", {})), "thinking_tokens"),
        turns=_optional(row, "num_turns"),
    ), _only_model(_object(row.get("modelUsage", {}))))


def _codex(raw: bytes | bytearray) -> RunOutput:
    events = [_object(load_json(line, limit=len(line))) for line in raw.splitlines()]
    completed = [event for event in events if event.get("type") == "turn.completed"]
    _require(len(completed) == 1)
    items = [_object(event.get("item")) for event in events if event.get("type") == "item.completed"]
    answers = [item.get("text") for item in items
               if item.get("type") == "agent_message" and item.get("phase") == "final_answer"]
    _require(bool(answers))
    usage = _object(completed[0].get("usage"))
    cached = _count(usage, "cached_input_tokens")  # Required: input_tokens includes it.
    fresh = _count(usage, "input_tokens") - cached
    _require(fresh >= 0)
    return RunOutput(_answer(answers[-1]), _usage(
        fresh_input=fresh,
        cached_input=cached,
        cache_writes=_optional(usage, "cache_write_input_tokens"),
        output=_count(usage, "output_tokens"),
        reasoning=_optional(usage, "reasoning_output_tokens"),
    ))


def _agy(raw: bytes | bytearray) -> RunOutput:
    row = _object(load_json(raw, limit=len(raw)))
    _require(row.get("status") == "SUCCESS")
    usage = _object(row.get("usage"))
    return RunOutput(_answer(row.get("response")), _usage(
        fresh_input=_count(usage, "input_tokens"),  # Excludes cache, so cached may be larger.
        cached_input=_optional(usage, "cache_read_tokens"),
        output=_count(usage, "output_tokens"),
        reasoning=_optional(usage, "thinking_tokens"),
    ))  # num_turns stays out: the tool reports 1 however many requests it made.


FORMATS: dict[str, Callable[[bytes | bytearray], RunOutput]] = {
    "claude-json-v1": _claude,
    "codex-jsonl-v1": _codex,
    "agy-json-v1": _agy,
}


def _usage(*, fresh_input: int, output: int, cached_input: int | None = None, cache_writes: int | None = None,
           reasoning: int | None = None, turns: int | None = None) -> dict[str, int | None]:
    return {"fresh_input": fresh_input, "cached_input": cached_input, "cache_writes": cache_writes,
            "output": output, "reasoning": reasoning, "turns": turns}


def _require(expected: bool) -> None:
    if not expected:
        raise QuotaError("unexpected tool output")


def _object(value: Any) -> dict:
    _require(isinstance(value, dict))
    return value


def _answer(value: Any) -> str:
    _require(isinstance(value, str) and bool(value.strip()))
    value.encode()  # Reject unpaired surrogates before trying to print the answer.
    return value


def _count(row: dict, name: str) -> int:
    value = row.get(name)
    _require(type(value) is int and value >= 0)
    return value


def _optional(row: dict, name: str) -> int | None:
    return _count(row, name) if name in row else None


def _only_model(models: dict) -> str | None:
    if len(models) != 1:
        return None
    try:
        return safe_alias(next(iter(models)))
    except QuotaError:
        return None  # An unusual label is left out; the answer and counts still stand.
