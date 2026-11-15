"""Project configuration for corral.

corral reads its settings from a ``corral.yaml`` file, normally placed at
the repository root. Every key is optional; anything missing falls back to
the defaults defined here. See ``corral.example.yaml`` in the repository
root for a documented starting point.

Layout::

    codemap:
      output_dir: code_map
      scan_dirs: ["."]
      skip_dirs: [".venv", "data", "tests/fixtures", ".claude/worktrees"]
    lineage:
      output: code_map/edges.parquet
      pipeline_yaml: config/data_pipeline.yaml
      yaml_manifest_schema: {sources: table, groups: target_table}
      config_loaders: {}
      config_loader_key_prefixes: {}
    hooks:
      surfaces: surfaces.yaml
      magic_numbers:
        constants: null
        allowlist: .magic-number-allowlist.yaml
        # scan_dirs omitted: inherit codemap.scan_dirs
    preflight:
      gotchas: agent_memory/gotchas.json
      model: claude-haiku-5-5
      effort: low
      max_tokens: 16000
      quota_status_file: null
      output: null
      recognized_modules: null
      workflow_kinds: {}
    telemetry:
      spool_dir: null
      rollup_output_dir: agent_telemetry
      lookback_days: 7
      required_ci_contexts: ["lint", "test"]
    seats_file: seats.yaml
    quota_file: quota.yaml
    retro:
      drafter_seat: retro-drafter
      verifier_seats: [retro-verifier]
      require_distinct_provider: true
      verification_timeout_s: 900
      gotcha_unavailable_policy: proceed-unverified
      instruction_unavailable_policy: fail-closed
      repository: null
      issue_sink: stdout
      fixup_glob: null
      gotchas_path: agent_memory/gotchas.json
      refinements_path: agent_memory/refinements.jsonl
      confidence_threshold: 0.70
      max_tokens: 16000
      drafting_timeout_s: 900
      allowed_severities: [info, P2, P1, P0]
      severe_severities: []
      github:
        assignee: null
        gotcha_label: agent-gotcha
        timeout_s: 30
      evidence:
        min_root_incidents: 2
        max_candidates: 3
        ignored_title_patterns: ["weekly gotcha retrospective", "weekly agent rollup"]
        ignored_path_globs:
          ["CLAUDE.md", "AGENTS.md", "README.md", "CLAUDE/*", "wiki/*",
           "agent_telemetry/*", "agent_memory/gotchas.json"]
      bridge:
        memory_roots: []
        run_artifact_roots: []
      proposals:
        enabled: false
        max: 3
        min_incidents: 2
        target_globs: []
    governance:
      reviewer: null
      staleness:
        retain_rate: 0.20
        retain_days: 90
        retain_workflow_count: 2
        demote_rate: 0.10
        demote_days: 180
        min_sessions: 30
        demote_target_glob: null
    instructions:
      lint:
        include: [...]
        extend_include: []
        exclude: [...]
        use_governance_globs: true
        max_file_bytes: 1048576
        min_severity: warning
        checks: {}  # Per-check enabled, severity, severity_by_kind, exclude and options.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

import yaml

from corral.governance.config import GovernanceConfig, governance_config_from_mapping
from corral.instructions.config import InstructionsConfig, instructions_config_from_mapping
from corral.preflight.auth import (
    DEFAULT_PREFLIGHT_MODEL, DEFAULT_PREFLIGHT_EFFORT, PREFLIGHT_EFFORTS,
)
