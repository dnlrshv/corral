"""Tests for corral.config (corral.yaml loading and defaults)."""

from __future__ import annotations

import textwrap
from pathlib import Path

import pytest

from corral.config import find_config_file, load_config


def test_defaults_when_no_config_file(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    cfg = load_config()
    assert cfg.preflight.model == "claude-haiku-5-5"
    assert cfg.preflight.effort == "low"
    assert cfg.source_path is None
    assert cfg.root == Path.cwd()
    assert cfg.codemap.output_dir == "code_map"
    assert cfg.codemap.scan_dirs == ["."]
    assert cfg.codemap.skip_dirs == [".venv", "data", "tests/fixtures", ".claude/worktrees"]
    assert cfg.lineage.output == "code_map/edges.parquet"
    assert cfg.lineage.output_configured is False
    assert cfg.lineage.pipeline_yaml == "config/data_pipeline.yaml"
    assert cfg.lineage.yaml_manifest_schema == {"sources": "table", "groups": "target_table"}
    assert cfg.lineage.config_loaders == {}
    assert cfg.lineage.config_loader_key_prefixes == {}
    assert cfg.hooks.surfaces == "surfaces.yaml"
    assert cfg.hooks.magic_numbers.constants is None
    assert cfg.hooks.magic_numbers.allowlist == ".magic-number-allowlist.yaml"
    assert cfg.hooks.magic_numbers.scan_dirs is None


def test_explicit_path_missing_raises(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        load_config(tmp_path / "absent.yaml")


def test_load_config_overrides(tmp_path: Path) -> None:
    config_path = tmp_path / "corral.yaml"
    config_path.write_text(
        textwrap.dedent(
            '''
            codemap:
              output_dir: generated/map
              scan_dirs: ["src", "scripts"]
              skip_dirs: ["vendor"]
            lineage:
              output: generated/map/edges.parquet
              pipeline_yaml: config/pipelines.yaml
              yaml_manifest_schema:
                ingestion_sources: table
              config_loaders:
                load_app_config: config/app.yaml
              config_loader_key_prefixes:
                load_metric_defs: metrics
            hooks:
              surfaces: policy/surfaces.yaml
              magic_numbers:
                constants: src/app/constants.py
                allowlist: config/magic-number-allowlist.yaml
                scan_dirs: ["src", "tools"]
            '''
        )
    )
    cfg = load_config(config_path)
    assert cfg.source_path == config_path.resolve()
    assert cfg.root == tmp_path
    assert cfg.codemap.output_dir == "generated/map"
    assert cfg.codemap.scan_dirs == ["src", "scripts"]
    assert cfg.codemap.skip_dirs == ["vendor"]
    assert cfg.lineage.output == "generated/map/edges.parquet"
    assert cfg.lineage.output_configured is True
    assert cfg.lineage.pipeline_yaml == "config/pipelines.yaml"
    assert cfg.lineage.yaml_manifest_schema == {"ingestion_sources": "table"}
    assert cfg.lineage.config_loaders == {"load_app_config": "config/app.yaml"}
    assert cfg.lineage.config_loader_key_prefixes == {"load_metric_defs": "metrics"}
    assert cfg.hooks.surfaces == "policy/surfaces.yaml"
    assert cfg.hooks.magic_numbers.constants == "src/app/constants.py"
    assert cfg.hooks.magic_numbers.allowlist == "config/magic-number-allowlist.yaml"
    assert cfg.hooks.magic_numbers.scan_dirs == ["src", "tools"]


def test_partial_config_keeps_defaults(tmp_path: Path) -> None:
    config_path = tmp_path / "corral.yaml"
    config_path.write_text("codemap:\n  output_dir: out\n")
    cfg = load_config(config_path)
    assert cfg.codemap.output_dir == "out"
    assert cfg.codemap.scan_dirs == ["."]
    assert cfg.lineage.config_loaders == {}


def test_find_config_file_walks_up(tmp_path: Path, monkeypatch) -> None:
    (tmp_path / "corral.yaml").write_text("codemap: {}\n")
    nested = tmp_path / "a" / "b"
    nested.mkdir(parents=True)
    monkeypatch.chdir(nested)
    assert find_config_file() == tmp_path / "corral.yaml"
    assert load_config().root == tmp_path


def test_bad_types_raise_value_error(tmp_path: Path) -> None:
    config_path = tmp_path / "corral.yaml"
    config_path.write_text("codemap:\n  scan_dirs: 'not-a-list'\n")
    with pytest.raises(ValueError, match="codemap.scan_dirs"):
        load_config(config_path)

    config_path.write_text("lineage:\n  config_loaders: [1, 2]\n")
    with pytest.raises(ValueError, match="lineage.config_loaders"):
        load_config(config_path)


def test_unknown_keys_are_ignored(tmp_path: Path) -> None:
    config_path = tmp_path / "corral.yaml"
    config_path.write_text("future_section:\n  anything: true\ncodemap:\n  unknown: 1\n")
    cfg = load_config(config_path)
    assert cfg.codemap.output_dir == "code_map"


def test_falsey_but_invalid_document_rejected(tmp_path: Path) -> None:
    config_path = tmp_path / "corral.yaml"
    for body in ("[]", "false", "0", "just a string"):
        config_path.write_text(body)
        with pytest.raises(ValueError, match="top level"):
            load_config(config_path)


def test_falsey_but_invalid_section_rejected(tmp_path: Path) -> None:
    config_path = tmp_path / "corral.yaml"
    for section in ("codemap", "lineage", "hooks"):
        for value in ("[]", "false", "0"):
            config_path.write_text(f"{section}: {value}\n")
            with pytest.raises(ValueError, match=section):
                load_config(config_path)


def test_empty_document_and_sections_still_default(tmp_path: Path) -> None:
    config_path = tmp_path / "corral.yaml"
    # An empty file and present-but-empty sections are legitimate.
    for body in ("", "codemap:\n", "codemap: {}\nlineage:\n"):
        config_path.write_text(body)
        cfg = load_config(config_path)
        assert cfg.codemap.output_dir == "code_map"
        assert cfg.lineage.output == "code_map/edges.parquet"


def test_bad_magic_number_config_types_raise(tmp_path: Path) -> None:
    config_path = tmp_path / "corral.yaml"
    config_path.write_text("hooks:\n  magic_numbers: []\n")
    with pytest.raises(ValueError, match="magic_numbers"):
        load_config(config_path)

    config_path.write_text("hooks:\n  magic_numbers:\n    constants: 42\n")
    with pytest.raises(ValueError, match="hooks.magic_numbers.constants"):
        load_config(config_path)


def test_retro_root_incident_floor_cannot_be_lowered(tmp_path: Path) -> None:
    config_path = tmp_path / "corral.yaml"
    config_path.write_text("retro:\n  evidence:\n    min_root_incidents: 1\n")
    with pytest.raises(ValueError, match=r"min_root_incidents must be >= 2"):
        load_config(config_path)


def test_preflight_max_tokens_default_is_generous(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert load_config().preflight.max_tokens == 16000


@pytest.mark.parametrize("value", [0, -1])
def test_preflight_max_tokens_must_be_positive(tmp_path, value):
    config = tmp_path / "corral.yaml"
    config.write_text(f"preflight: {{max_tokens: {value}}}\n")
    with pytest.raises(ValueError, match="preflight.max_tokens must be > 0"):
        load_config(config)


@pytest.mark.parametrize("value,expected", [("medium", "medium"), ("null", None), ("xhigh", "xhigh"), ("max", "max")])
def test_preflight_effort_override_and_null(tmp_path, value, expected):
    path = tmp_path / "corral.yaml"
    path.write_text(f"preflight: {{effort: {value}}}\n")
    assert load_config(path).preflight.effort == expected


@pytest.mark.parametrize("value", ["fast", "true", "false", "5", "[]", "{}"])
def test_preflight_effort_rejects_unknown_value(tmp_path, value):
    path = tmp_path / "corral.yaml"
    path.write_text(f"preflight: {{effort: {value}}}\n")
    with pytest.raises(ValueError, match="preflight.effort must be one of high, low, max, medium, xhigh, or null"):
        load_config(path)


def test_example_config_preflight_matches_defaults():
    cfg = load_config(Path(__file__).resolve().parents[1] / "corral.example.yaml")
    assert cfg.preflight.model == "claude-haiku-5-5"
    assert cfg.preflight.effort == "low"
    assert cfg.preflight.max_tokens == 16000



def test_retro_defaults_raise_output_and_timeouts(tmp_path, monkeypatch):
    from corral.retro.verification import DEFAULT_MAX_TOKENS, DEFAULT_VERIFICATION_TIMEOUT_S
    monkeypatch.chdir(tmp_path)
    config = load_config()
    assert config.retro.max_tokens == DEFAULT_MAX_TOKENS == 16000
    assert config.retro.verification_timeout_s == DEFAULT_VERIFICATION_TIMEOUT_S == 900
    assert config.retro.drafting_timeout_s == 900
    example = load_config(Path(__file__).resolve().parents[1] / "corral.example.yaml")
    assert example.retro.max_tokens == 16000
    assert example.retro.verification_timeout_s == example.retro.drafting_timeout_s == 900


def test_instructions_lint_config_defaults_and_overrides(tmp_path):
    from corral.instructions.config import instructions_config_from_mapping
    cfg = instructions_config_from_mapping({}).lint
    assert cfg.max_file_bytes == 1048576 and cfg.use_governance_globs
    cfg = instructions_config_from_mapping({'lint': {'extend_include': ['rules/**'], 'checks': {'double-bang': {'severity': 'info'}}}}).lint
    assert cfg.extend_include == ['rules/**']
    assert cfg.checks['double-bang'].severity == 'info'


@pytest.mark.parametrize('lint', [
    {'checks': {'absent': {}}},
    {'checks': {'retired-model-id': {'allow': ['[']}}},
    {'checks': {'double-bang': {'mystery': True}}},
    {'checks': {'double-bang': {'enabled': 1}}},
    {'checks': {'double-bang': {'severity_by_kind': {'bad': 'error'}}}},
    {'max_file_bytes': True}, {'min_severity': 'low'}, {'include': 'AGENTS.md'},
])
def test_instructions_lint_config_rejects_unknown_check_and_bad_regex(lint):
    from corral.instructions.config import instructions_config_from_mapping
    with pytest.raises(ValueError):
        instructions_config_from_mapping({'lint': lint})


def test_executor_brief_section_defaults(tmp_path):
    path = tmp_path / "corral.yaml"
    path.write_text("executor_brief: {}")
    cfg = load_config(path).executor_brief
    assert cfg.rules_file is None and cfg.legacy_objective == "warn" and cfg.max_prompt_chars is None
    path.write_text("executor_brief: {rules_file: rules.yaml, legacy_objective: refuse, max_prompt_chars: 12345}")
    cfg = load_config(path).executor_brief
    assert cfg.rules_file == "rules.yaml" and cfg.legacy_objective == "refuse" and cfg.max_prompt_chars == 12345


@pytest.mark.parametrize("section", ["legacy_objective: ignore", "max_prompt_chars: 0", "max_prompt_chars: -1", "max_prompt_chars: true", "max_prompt_chars: 1.5", "rules_file: []"])
def test_executor_brief_section_rejects_bad_policy_and_budget(tmp_path, section):
    path = tmp_path / "corral.yaml"
    path.write_text("executor_brief: {" + section + "}")
    with pytest.raises(ValueError, match="executor_brief"):
        load_config(path)
