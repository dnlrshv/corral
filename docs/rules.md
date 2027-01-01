# Executor rules

`corral rules show --root .` shows applicable rules and their source. Add
`--json` for structured output or `--repo`, `--tier`, `--phase` and `--harness`
to preview applicability. Executor briefs use the same rules; the existing
preflight brief remains a separate artifact.

Rules merge in order: packaged generic defaults, the repository file declared
by `executor_brief.rules_file` in `corral.yaml`, then the personal overlay.
The overlay lives outside the repository so personal instructions cannot be
committed as shared defaults. Set `CORRAL_OVERLAY_FILE`, or use
`$XDG_CONFIG_HOME/corral/overlay.yaml` (default `~/.config/corral/overlay.yaml`).
A missing overlay is normal; malformed files and overlays inside the workspace
are refused.

Put each principle in the layer that owns it:

| What | Where |
| --- | --- |
| True for anyone using Corral | Corral itself |
| True for one product: its risks, what is sensitive, how it is checked | That repository, for example `docs/SECURITY.md` and its rules file |
| True for you in every repository: how careful to be, when to ask | Your overlay |

The table says who owns a principle, not which one wins: on the same rule id the overlay
replaces the repository's record. A worker may also never see a layer. Quota runs send no
rules unless `run.rules` is set, and read-only jobs leave out repository rules, so put the
constraints a task depends on in its brief.

Each file uses this shape:

```yaml
schema_version: 1
rules:
  - id: project.verification
    text: Run the listed verification commands in the workspace.
    reason: Their paths are relative to the prepared checkout.
    applies_to:
      phases: [implementation, repair]
```

Records require an id, text and reason. Optional applicability lists are
`repos` (globs against the repository profile name or resolved workspace),
`tiers`, `phases` and `harnesses` (exact matches). Each non-empty list must
match for the rule to apply. Omitted or empty lists match anything.

A later record replaces an earlier record with the same id as a whole, keeping
its position. Set `enabled: false` on a complete record to remove that id.
An enabled record's `supersedes` list removes those ids. Remaining records keep
packaged, repository, overlay order. Duplicate ids in one file and unknown
record keys are errors; unknown top-level sections are preserved for other
consumers. Credential-shaped rule text is refused because rules enter prompts.

Repository paths cannot escape the workspace or cross symlinks. File digests
make the selected repository and overlay contents auditable.

Preview the selected rules with `corral rules show --root . --json`, or preview
their placement in a task with `corral executor-brief render task.json --root .`.
See the [executor-brief contract](executor-brief.md) for policy, launchd environment
configuration, prompt budgets and per-attempt records. A launch record includes
the merged rules digest, applicable records and repository/overlay file hashes,
so a repository rule change between generations is visible. A declared repository
file must exist because silently omitting it would hide a misspelled policy path.

Opt-in quota runs omit packaged rules, which assume a native controller.
Existing repository rules for native phases also apply to quota roles of the
same name. Use the `harnesses` filter to limit where a rule is sent, including
when a tool already reads the same instructions. [Quota run rules](quota.md#5-send-rules-with-each-job)

## Shared memory

Agents from different providers can share one memory. Connect a memory server such as
[Second Brain](https://github.com/pcristin/second-brain-mcp) to each agent over MCP, then
point every job to it with one rule in your overlay:

```yaml
schema_version: 1
rules:
  - id: personal.memory
    text: Look up past decisions in the second-brain MCP server before asking or guessing.
    reason: All my agents share that memory.
```

Quota runs send overlay rules only when `run.rules` is `personal` or `all` in `quota.yaml`.
Keep essential rules in the overlay itself, because some workers cannot reach the server.
