"""Rules sent with a ``corral quota run`` task, from the layers in ``corral.rules``."""

from __future__ import annotations

from pathlib import Path

import yaml

from corral.quota.schema import QuotaError
from corral.rules import Layers, RuleRecord, load_layers

MAX_RULES_BYTES = 16 * 1024
_SECTIONS = (("overlay", "## Personal rules"),
             ("repo", "## Repository rules (from this repository's files)"))


def load_run_rules(mode: str, worktree: Path) -> Layers | None:
    """The layers for ``run.rules``: ``off`` reads nothing, ``personal`` only the user's overlay."""
    if mode == "off":
        return None
    try:
        rules_file = None
        if mode == "all":
            path = worktree / "corral.yaml"
            if path.exists():
                config = yaml.safe_load(path.read_bytes())
                if config is not None and not isinstance(config, dict):
                    raise ValueError("corral.yaml must be a mapping")
                brief = (config or {}).get("executor_brief")
                if brief is not None:
                    if not isinstance(brief, dict):
                        raise ValueError("corral.yaml: executor_brief must be a mapping")
                    rules_file = brief.get("rules_file")
                    if rules_file is not None and not isinstance(rules_file, str):
                        raise ValueError("corral.yaml: executor_brief.rules_file must be a string")
        return load_layers(workspace=worktree, repo_rules_file=rules_file)
    except yaml.YAMLError:
        raise QuotaError("rules refused: malformed corral.yaml") from None
    except (OSError, ValueError) as exc:
        # The message can quote a repository's text: keep it on one line, without escape codes.
        detail = "".join(char if char.isprintable() else "?" for char in str(exc))
        hint = "executor_brief.rules_file or your overlay" if mode == "all" else "your overlay"
        raise QuotaError(f"rules refused, check {hint}: {detail}") from None


def select_rules(layers: Layers | None, *, repo: str | None, worktree: Path, role: str | None,
                 harness: str | None, tier: str = "standard") -> tuple[RuleRecord, ...]:
    """The personal and repository rules for one pool. Call for every candidate before reserving."""
    if layers is None:
        return ()
    if harness is None:
        raise QuotaError("rules need launch.harness on every launchable pool")
    if tier not in ("small", "standard", "frontier"):
        raise QuotaError("rules need launch.tier to be small, standard or frontier")
    # The packaged rules assume a controller that commits for the worker.
    rules = tuple(rule for rule in layers.applicable(repo=repo, workspace=str(worktree), tier=tier,
                                                     phase=role or "", harness=harness)
                  if rule.source != "packaged")
    for rule in rules:
        if any(line.lstrip().startswith("#")
               for text in (rule.text, rule.reason) for line in text.splitlines()):
            raise QuotaError(f"rule {rule.id} has a line starting with #")
    if len(render_rules(rules).encode()) > MAX_RULES_BYTES:
        raise QuotaError("the rules for this task exceed 16 KiB")
    return rules


def render_rules(rules: tuple[RuleRecord, ...]) -> str:
    """The rule sections that precede the task, or an empty string."""
    sections = []
    for source, heading in _SECTIONS:
        lines = [f"- {rule.text} — because {rule.reason} [{rule.id}]"
                 for rule in rules if rule.source == source]
        if lines:
            sections.append("\n".join((heading, "", *lines)))
    return "\n\n".join(sections)


def render_prompt(rules: str, task: str) -> str:
    """The prompt to send: rules first, so repeated jobs share a cached beginning."""
    return f"{rules}\n\n## Task\n\n{task}" if rules else task


__all__ = ["load_run_rules", "select_rules", "render_rules", "render_prompt", "MAX_RULES_BYTES"]
